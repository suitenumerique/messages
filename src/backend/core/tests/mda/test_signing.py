"""Tests for DKIM signing functionality."""

# pylint: disable=too-many-lines

import base64
import email
import re
from collections import Counter
from unittest.mock import patch

from django.test import override_settings

import dkim
import pytest
from cryptography.hazmat.primitives import serialization
from dkim import sign as dkim_sign
from dkim import verify as dkim_verify
from dkim.util import parse_tag_value

from core.enums import DKIMAlgorithmChoices
from core.mda import signing
from core.mda.raw_mime import remove_mime_headers
from core.mda.signing import generate_dkim_key, sign_message_dkim, verify_message_dkim
from core.models import DKIMKey, Mailbox, MailDomain
from core.services.dns.resolver import (
    DNSSECValidationError,
    InvalidNameError,
    NoAnswerError,
    NXDOMAINError,
    ResolutionTimeoutError,
    ServfailError,
)
from core.tests.dns_answers import txt_answer, txt_answer_chunked


@pytest.mark.django_db
def test_generate_dkim_key():
    """Test the generate_dkim_key function."""
    # Test default parameters (RSA 2048)
    private_key_str, public_key_str = generate_dkim_key()

    assert private_key_str.startswith("-----BEGIN PRIVATE KEY-----")
    assert private_key_str.endswith("-----END PRIVATE KEY-----\n")
    assert public_key_str  # Should have public key

    # Test with custom key size
    private_key_str_4096, public_key_str_4096 = generate_dkim_key(key_size=4096)
    assert private_key_str_4096.startswith("-----BEGIN PRIVATE KEY-----")
    assert public_key_str_4096  # Should have public key

    # Test unsupported algorithm
    with pytest.raises(ValueError):
        generate_dkim_key(algorithm=DKIMAlgorithmChoices.ED25519)


@pytest.mark.django_db
def test_sign_message_dkim_success():
    """Test that sign_message_dkim generates a valid signature."""
    # Generate a test private key using our function
    private_key_pem_str, public_key_str = generate_dkim_key(
        key_size=1024
    )  # Smaller key for faster tests

    # Create a mail domain
    mail_domain = MailDomain.objects.create(name="example.com")

    # Create a mailbox
    Mailbox.objects.create(
        local_part="test",
        domain=mail_domain,
    )

    # Create a DKIM key associated with the domain
    dkim_key = DKIMKey.objects.create(
        selector="testselector",
        private_key=private_key_pem_str,
        public_key=public_key_str,
        key_size=1024,
        is_active=True,
        domain=mail_domain,
    )

    raw_message = b"From: test@example.com\r\nTo: recipient@other.com\r\nSubject: Test DKIM\r\n\r\nHello World!\r\n"

    signature_header_bytes = sign_message_dkim(raw_message, mail_domain)

    assert signature_header_bytes is not None
    assert signature_header_bytes.startswith(b"DKIM-Signature:")
    assert b"d=example.com" in signature_header_bytes
    assert b"s=testselector" in signature_header_bytes

    # Verify the signature using the public key from the DKIMKey model
    full_message_signed = signature_header_bytes + b"\r\n" + raw_message

    def get_dns_txt(fqdn, **kwargs):
        # Mock DNS lookup for the public key
        if fqdn == b"testselector._domainkey.example.com.":
            # Use the public key stored in the model
            return f"v=DKIM1; k=rsa; p={dkim_key.public_key}".encode()
        return None

    assert dkim_verify(full_message_signed, dnsfunc=get_dns_txt)


@pytest.mark.django_db
def test_verify_message_dkim_returns_signing_domain():
    """verify_message_dkim returns the validated signature's d= domain.

    Callers rely on the returned domain (not a bare bool) to enforce
    From/DKIM alignment, so the contract is exercised end to end here with a
    mocked DNS resolver serving the public key.
    """
    private_key_pem_str, public_key_str = generate_dkim_key(key_size=1024)
    mail_domain = MailDomain.objects.create(name="example.com")
    Mailbox.objects.create(local_part="test", domain=mail_domain)
    DKIMKey.objects.create(
        selector="testselector",
        private_key=private_key_pem_str,
        public_key=public_key_str,
        key_size=1024,
        is_active=True,
        domain=mail_domain,
    )

    raw_message = (
        b"From: test@example.com\r\nTo: recipient@other.com\r\n"
        b"Subject: Test DKIM\r\n\r\nHello World!\r\n"
    )
    signature_header_bytes = sign_message_dkim(raw_message, mail_domain)
    full_message_signed = signature_header_bytes + b"\r\n" + raw_message

    # A record over 255 octets (any 2048-bit key) is served split across
    # character-strings. Split it mid-key here: reassembly must join the
    # chunks with no separator.
    record = f"v=DKIM1; k=rsa; p={public_key_str}"
    answer = txt_answer_chunked([record[:100], record[100:]])
    with patch("core.mda.signing.dkim_dns_txt", return_value=answer):
        assert verify_message_dkim(full_message_signed) == "example.com"


LENGTH_SIGNED = (
    b"From: test@example.com\r\nTo: recipient@other.com\r\n"
    b"Subject: Hello\r\nContent-Type: text/plain\r\n\r\nHello\r\n"
)


def _verify_with_body_length(message):
    """Sign ``LENGTH_SIGNED`` with l=, then verify it on ``message``."""
    private_key, public_key = generate_dkim_key(key_size=1024)
    signature = dkim_sign(
        LENGTH_SIGNED,
        b"testselector",
        b"example.com",
        private_key.encode(),
        include_headers=[b"from", b"to", b"subject"],
        length=True,
    )
    answer = txt_answer(f"v=DKIM1; k=rsa; p={public_key}")
    with patch("core.mda.signing.dkim_dns_txt", return_value=answer):
        return verify_message_dkim(signature + message)


def test_verify_message_dkim_accepts_a_body_length_of_the_whole_body():
    """A signature with l= proves the body when l= covers all of it."""
    assert _verify_with_body_length(LENGTH_SIGNED) == "example.com"


def test_verify_message_dkim_rejects_content_after_the_body_length():
    """A signature with l= does not prove the parts after the signed bytes."""
    # Content-Type is not signed, so a third party can change it.
    forged = LENGTH_SIGNED.replace(
        b"Content-Type: text/plain",
        b'Content-Type: multipart/mixed; boundary="added"',
    ) + (
        b"--added\r\nContent-Type: text/calendar\r\n\r\n"
        b"BEGIN:VCALENDAR\r\nMETHOD:REPLY\r\nEND:VCALENDAR\r\n--added--\r\n"
    )
    assert _verify_with_body_length(forged) is None


@pytest.mark.django_db
def test_verify_message_dkim_ignores_unrelated_txt_at_selector():
    """An unrelated TXT beside the key must not block verification.

    Selector names commonly carry a domain-verification token as well. The
    ambiguity guard counts DKIM *key records*, not every TXT at the name, so
    a good key alongside a token still verifies.
    """
    private_key_pem_str, public_key_str = generate_dkim_key(key_size=1024)
    mail_domain = MailDomain.objects.create(name="example.com")
    Mailbox.objects.create(local_part="test", domain=mail_domain)
    DKIMKey.objects.create(
        selector="testselector",
        private_key=private_key_pem_str,
        public_key=public_key_str,
        key_size=1024,
        is_active=True,
        domain=mail_domain,
    )

    raw_message = (
        b"From: test@example.com\r\nTo: recipient@other.com\r\n"
        b"Subject: Test DKIM\r\n\r\nHello World!\r\n"
    )
    signature_header_bytes = sign_message_dkim(raw_message, mail_domain)
    full_message_signed = signature_header_bytes + b"\r\n" + raw_message

    answer = txt_answer(
        "google-site-verification=abc123",
        f"v=DKIM1; k=rsa; p={public_key_str}",
    )
    with patch("core.mda.signing.dkim_dns_txt", return_value=answer):
        assert verify_message_dkim(full_message_signed) == "example.com"


@pytest.mark.django_db
def test_verify_message_dkim_require_dnssec_refuses_insecure_answer():
    """With ``require_dnssec``, an unvalidated answer is not a usable key."""
    private_key_pem_str, public_key_str = generate_dkim_key(key_size=1024)
    mail_domain = MailDomain.objects.create(name="example.com")
    Mailbox.objects.create(local_part="test", domain=mail_domain)
    DKIMKey.objects.create(
        selector="testselector",
        private_key=private_key_pem_str,
        public_key=public_key_str,
        key_size=1024,
        is_active=True,
        domain=mail_domain,
    )

    raw_message = (
        b"From: test@example.com\r\nTo: recipient@other.com\r\n"
        b"Subject: Test DKIM\r\n\r\nHello World!\r\n"
    )
    signature_header_bytes = sign_message_dkim(raw_message, mail_domain)
    full_message_signed = signature_header_bytes + b"\r\n" + raw_message

    insecure = txt_answer(f"v=DKIM1; k=rsa; p={public_key_str}", secure=False)
    with patch("core.mda.signing.dkim_dns_txt", return_value=insecure):
        assert verify_message_dkim(full_message_signed, require_dnssec=True) is None
        # The same answer without the flag is the default, and the default is
        # what the inbound path uses: most sending zones are still unsigned.
        assert verify_message_dkim(full_message_signed) == "example.com"

    secure = txt_answer(f"v=DKIM1; k=rsa; p={public_key_str}", secure=True)
    with patch("core.mda.signing.dkim_dns_txt", return_value=secure):
        assert verify_message_dkim(full_message_signed, require_dnssec=True) == (
            "example.com"
        )


@pytest.mark.django_db
def test_verify_message_dkim_refuses_two_key_records():
    """Two actual key records at one selector stay ambiguous, so verification fails."""
    private_key_pem_str, public_key_str = generate_dkim_key(key_size=1024)
    _other_private, other_public = generate_dkim_key(key_size=1024)
    mail_domain = MailDomain.objects.create(name="example.com")
    Mailbox.objects.create(local_part="test", domain=mail_domain)
    DKIMKey.objects.create(
        selector="testselector",
        private_key=private_key_pem_str,
        public_key=public_key_str,
        key_size=1024,
        is_active=True,
        domain=mail_domain,
    )

    raw_message = (
        b"From: test@example.com\r\nTo: recipient@other.com\r\n"
        b"Subject: Test DKIM\r\n\r\nHello World!\r\n"
    )
    signature_header_bytes = sign_message_dkim(raw_message, mail_domain)
    full_message_signed = signature_header_bytes + b"\r\n" + raw_message

    answer = txt_answer(
        f"v=DKIM1; k=rsa; p={public_key_str}",
        f"v=DKIM1; k=rsa; p={other_public}",
    )
    with patch("core.mda.signing.dkim_dns_txt", return_value=answer):
        assert verify_message_dkim(full_message_signed) is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error,expected_log",
    [
        (NXDOMAINError("s._domainkey.example.com", "TXT"), "No DKIM key record"),
        (NoAnswerError("s._domainkey.example.com", "TXT"), "No DKIM key record"),
        # SERVFAIL says the lookup did not complete, not that the record is
        # absent: the line check_single_record draws. Grouping it with
        # NXDOMAIN logged "no such record" about a question never answered.
        (ServfailError("s._domainkey.example.com", "TXT"), "did not complete"),
        (ResolutionTimeoutError("s._domainkey.example.com", "TXT"), "did not complete"),
    ],
)
def test_verify_message_dkim_reports_settled_and_transient_apart(error, expected_log):
    """Both fail the verification, but they are not the same failure."""
    private_key_pem_str, public_key_str = generate_dkim_key(key_size=1024)
    mail_domain = MailDomain.objects.create(name="example.com")
    DKIMKey.objects.create(
        selector="testselector",
        private_key=private_key_pem_str,
        public_key=public_key_str,
        key_size=1024,
        is_active=True,
        domain=mail_domain,
    )
    raw_message = (
        b"From: test@example.com\r\nTo: recipient@other.com\r\n"
        b"Subject: Test DKIM\r\n\r\nHello World!\r\n"
    )
    signature_header_bytes = sign_message_dkim(raw_message, mail_domain)
    full_message_signed = signature_header_bytes + b"\r\n" + raw_message

    # Asserted on the logger rather than caplog: the "core" loggers do not
    # propagate to root, so caplog never sees them.
    with (
        patch("core.mda.signing.dkim_dns_txt", side_effect=error),
        patch.object(signing.logger, "warning") as mock_warning,
    ):
        assert verify_message_dkim(full_message_signed) is None

    logged = " ".join(str(call.args[0]) for call in mock_warning.call_args_list)
    assert expected_log in logged


@pytest.mark.django_db
def test_verify_message_dkim_invalid_returns_none():
    """A message whose signature does not validate yields None (falsy)."""
    # Unsigned message -> no DKIM-Signature header -> cannot verify.
    raw_message = b"From: test@example.com\r\nSubject: Test\r\n\r\nBody\r\n"
    assert verify_message_dkim(raw_message) is None


@pytest.mark.django_db
def test_verify_message_dkim_body_hash_mismatch_is_not_reported_to_sentry():
    """A rewritten body is routine inbound, not something to page anyone about.

    ``DKIM.verify`` does not catch its own exceptions, so dkimpy's
    ValidationError("body hash mismatch") reaches our handler. Every mailing
    list that appends a footer produces one, on every message it relays.
    """
    private_key_pem_str, public_key_str = generate_dkim_key(key_size=1024)
    mail_domain = MailDomain.objects.create(name="example.com")
    DKIMKey.objects.create(
        selector="testselector",
        private_key=private_key_pem_str,
        public_key=public_key_str,
        key_size=1024,
        is_active=True,
        domain=mail_domain,
    )
    raw_message = (
        b"From: test@example.com\r\nTo: recipient@other.com\r\n"
        b"Subject: Test DKIM\r\n\r\nHello World!\r\n"
    )
    signature_header_bytes = sign_message_dkim(raw_message, mail_domain)
    # A list footer appended after signing: the body hash no longer matches.
    tampered = (
        signature_header_bytes + b"\r\n" + raw_message + b"-- \r\nSent via list\r\n"
    )

    answer = txt_answer(f"v=DKIM1; k=rsa; p={public_key_str}")
    with (
        patch("core.mda.signing.dkim_dns_txt", return_value=answer),
        patch("core.mda.signing.capture_exception") as mock_capture,
    ):
        assert verify_message_dkim(tampered) is None

    mock_capture.assert_not_called()


@pytest.mark.django_db
def test_sign_message_dkim_no_dkim_key():
    """Test that signing is skipped if domain has no DKIM key configured."""
    # Create a mail domain without DKIM key
    mail_domain = MailDomain.objects.create(name="example.com")
    DKIMKey.objects.first().delete()

    raw_message = b"From: test@otherdomain.com\r\nSubject: Test\r\n\r\nBody"
    signature_header_bytes = sign_message_dkim(raw_message, mail_domain)
    assert signature_header_bytes is None


@pytest.mark.django_db
def test_sign_message_dkim_inactive_key():
    """Test that signing is skipped if DKIM key is inactive."""

    # Create mail domain and mailbox
    mail_domain = MailDomain.objects.create(name="example.com")
    dkim_key = mail_domain.get_active_dkim_key()
    assert dkim_key is not None
    assert dkim_key.is_active is True

    dkim_key.is_active = False
    dkim_key.save()

    raw_message = b"From: test@example.com\r\nSubject: Test\r\n\r\nBody"
    signature_header_bytes = sign_message_dkim(raw_message, mail_domain)
    assert signature_header_bytes is None


@pytest.mark.django_db
def test_sign_message_dkim_picks_most_recent_active():
    """Test that signing picks the most recent active DKIM key."""
    # Create mail domain and mailbox
    mail_domain = MailDomain.objects.create(name="example.com")
    Mailbox.objects.create(
        local_part="test",
        domain=mail_domain,
    )

    # Create first (older) DKIM key
    old_private_key, old_public_key = generate_dkim_key(key_size=1024)
    DKIMKey.objects.create(
        selector="old",
        private_key=old_private_key,
        public_key=old_public_key,
        key_size=1024,
        is_active=True,
        domain=mail_domain,
    )

    # Create second (newer) DKIM key
    new_private_key, new_public_key = generate_dkim_key(key_size=1024)
    DKIMKey.objects.create(
        selector="new",
        private_key=new_private_key,
        public_key=new_public_key,
        key_size=1024,
        is_active=True,
        domain=mail_domain,
    )

    raw_message = b"From: test@example.com\r\nSubject: Test\r\n\r\nBody"
    signature_header_bytes = sign_message_dkim(raw_message, mail_domain)

    # Should use the newer key
    assert signature_header_bytes is not None
    assert b"s=new" in signature_header_bytes


@pytest.mark.django_db
def test_mailbox_generate_dkim_key():
    """Test the generate_dkim_key method with auto-generated private key."""
    # Create a mail domain
    mail_domain = MailDomain.objects.create(name="example.com")

    # Generate DKIM key using the domain method
    dkim_key = mail_domain.generate_dkim_key(selector="auto")

    # Verify the key was created correctly
    assert dkim_key.selector == "auto"
    assert dkim_key.algorithm == DKIMAlgorithmChoices.RSA  # default
    assert dkim_key.key_size == 2048  # default
    assert dkim_key.is_active is True
    assert dkim_key.private_key.startswith("-----BEGIN PRIVATE KEY-----")
    assert dkim_key.domain == mail_domain
    assert dkim_key.public_key  # Should have a public key

    # Test that signing now works
    raw_message = b"From: test@example.com\r\nSubject: Test\r\n\r\nBody"
    signature_header_bytes = sign_message_dkim(raw_message, mail_domain)

    assert signature_header_bytes is not None
    assert b"s=auto" in signature_header_bytes

    # Make sure the DKIM key is encrypted in the DB.
    raw_key = list(
        DKIMKey.objects.raw(
            "SELECT private_key as pik,id from messages_dkimkey WHERE selector='auto'"
        )
    )[0].pik
    assert raw_key is not None
    assert raw_key != dkim_key.private_key
    assert "BEGIN PRIVATE KEY" not in raw_key


@pytest.mark.django_db
def test_mailbox_generate_dkim_key_custom_parameters():
    """Test the generate_dkim_key method with custom parameters."""
    # Create a mail domain
    mail_domain = MailDomain.objects.create(name="example.com")

    # Generate DKIM key with custom parameters
    dkim_key = mail_domain.generate_dkim_key(
        selector="custom",
        key_size=4096,
    )

    # Verify the key was created correctly
    assert dkim_key.selector == "custom"
    assert dkim_key.algorithm == DKIMAlgorithmChoices.RSA
    assert dkim_key.key_size == 4096
    assert dkim_key.is_active is True
    assert dkim_key.private_key.startswith("-----BEGIN PRIVATE KEY-----")
    assert dkim_key.domain == mail_domain
    assert dkim_key.public_key  # Should have a public key


@pytest.mark.django_db
def test_dkim_key_get_dns_record_value():
    """Test the get_dns_record_value method on DKIMKey."""
    # Create a mail domain and mailbox
    mail_domain = MailDomain.objects.create(name="example.com")

    # Generate DKIM key
    dkim_key = mail_domain.generate_dkim_key(selector="test")

    # Test DNS record generation
    dns_value = dkim_key.get_dns_record_value()
    assert dns_value.startswith("v=DKIM1; k=rsa; p=")
    assert dkim_key.public_key in dns_value


@pytest.mark.django_db
def test_mail_domain_get_active_dkim_key():
    """Test the get_active_dkim_key method on MailDomain."""
    # Create a mail domain
    mail_domain = MailDomain.objects.create(name="example.com")

    dkim_key = mail_domain.get_active_dkim_key()
    assert dkim_key is not None
    assert dkim_key.is_active is True

    dkim_key.is_active = False
    dkim_key.save()

    dkim_key = mail_domain.get_active_dkim_key()
    assert dkim_key is None

    dkim_key = mail_domain.generate_dkim_key(selector="test")
    assert dkim_key is not None

    # Should return the key
    active_key = mail_domain.get_active_dkim_key()
    assert active_key == dkim_key

    # Create an inactive key
    inactive_private_key, inactive_public_key = generate_dkim_key(key_size=1024)
    inactive_key = DKIMKey.objects.create(
        selector="inactive",
        private_key=inactive_private_key,
        public_key=inactive_public_key,
        key_size=1024,
        is_active=True,
        domain=mail_domain,
    )
    inactive_key.is_active = False
    inactive_key.save()

    # Should still return the active key
    active_key = mail_domain.get_active_dkim_key()
    assert active_key == dkim_key


@pytest.mark.django_db
def test_sign_message_dkim_failure_raises():
    """A domain with an active key that cannot sign must not send unsigned."""
    mail_domain = MailDomain.objects.create(name="example.com")
    assert mail_domain.get_active_dkim_key() is not None
    with (
        patch.object(signing.DKIM, "sign", side_effect=ValueError("bad key")),
        pytest.raises(signing.DKIMSigningError),
    ):
        sign_message_dkim(b"From: test@example.com\r\n\r\nBody", mail_domain)


# --- verify_dkim_signatures ---------------------------------------------------

_MESSAGE = (
    b"From: test@example.com\r\nTo: recipient@other.com\r\n"
    b"Subject: Test DKIM\r\n\r\nHello World!\r\n"
)


@pytest.fixture(scope="module")
def _keys():
    """Two 1024-bit key pairs, generated once (RSA generation is slow)."""
    return [generate_dkim_key(key_size=1024) for _ in range(2)]


def _sign(message, domain, private_key, selector="s1"):
    header = dkim_sign(
        message=message,
        selector=selector.encode(),
        domain=domain.encode(),
        privkey=private_key.encode(),
        include_headers=[b"From", b"To", b"Subject"],
    )
    return header + message


def _key_dns(keys_by_name):
    """``dkim_dns_txt`` stand-in: {fqdn: public key | exception}."""

    def _lookup(fqdn, **_):
        value = keys_by_name.get(fqdn, NXDOMAINError(fqdn, "TXT"))
        if isinstance(value, Exception):
            raise value
        return txt_answer(f"v=DKIM1; k=rsa; p={value}")

    return _lookup


def test_verify_dkim_signatures_unsigned():
    assert signing.verify_dkim_signatures(_MESSAGE) == []


def test_verify_dkim_signatures_reports_every_signature(_keys):
    """An ESP signature on top must not hide the author domain's own."""
    (author_private, author_public), (esp_private, esp_public) = _keys
    message = _sign(_MESSAGE, "example.com", author_private)
    message = _sign(message, "esp.example.net", esp_private)
    dns = _key_dns(
        {
            "s1._domainkey.example.com": author_public,
            "s1._domainkey.esp.example.net": esp_public,
        }
    )
    with patch("core.mda.signing.dkim_dns_txt", side_effect=dns):
        results = signing.verify_dkim_signatures(message)
    assert results == [
        signing.DKIMSignatureResult("esp.example.net", "pass"),
        signing.DKIMSignatureResult("example.com", "pass"),
    ]


def test_verify_dkim_signatures_wrong_key_is_fail(_keys):
    (private, _), (_, other_public) = _keys
    message = _sign(_MESSAGE, "example.com", private)
    dns = _key_dns({"s1._domainkey.example.com": other_public})
    with patch("core.mda.signing.dkim_dns_txt", side_effect=dns):
        results = signing.verify_dkim_signatures(message)
    assert results == [signing.DKIMSignatureResult("example.com", "fail")]


def test_verify_dkim_signatures_no_key_published_is_fail(_keys):
    (private, _), _ = _keys
    message = _sign(_MESSAGE, "example.com", private)
    with patch("core.mda.signing.dkim_dns_txt", side_effect=_key_dns({})):
        results = signing.verify_dkim_signatures(message)
    assert results == [signing.DKIMSignatureResult("example.com", "fail")]


@pytest.mark.parametrize(
    "error",
    [
        ServfailError("s1._domainkey.example.com", "TXT"),
        ResolutionTimeoutError("s1._domainkey.example.com", "TXT"),
        DNSSECValidationError("s1._domainkey.example.com", "TXT", "RRSIG expired"),
    ],
)
def test_verify_dkim_signatures_incomplete_lookup_is_temperror(_keys, error):
    """A DNS outage must not read as a broken signature. Neither must bogus
    DNSSEC: it is not the owner's key, but no proof of an absent one."""
    (private, _), _ = _keys
    message = _sign(_MESSAGE, "example.com", private)
    dns = _key_dns({"s1._domainkey.example.com": error})
    with patch("core.mda.signing.dkim_dns_txt", side_effect=dns):
        results = signing.verify_dkim_signatures(message)
    assert results == [signing.DKIMSignatureResult("example.com", "temperror")]


def test_verify_dkim_signatures_tampered_body_is_fail(_keys):
    (private, public), _ = _keys
    message = _sign(_MESSAGE, "example.com", private).replace(b"Hello", b"Hullo")
    dns = _key_dns({"s1._domainkey.example.com": public})
    with patch("core.mda.signing.dkim_dns_txt", side_effect=dns):
        results = signing.verify_dkim_signatures(message)
    assert results == [signing.DKIMSignatureResult("example.com", "fail")]


def test_verify_dkim_signatures_malformed_header_is_permerror():
    message = b"DKIM-Signature: v=1; d=example.com; garbage\r\n" + _MESSAGE
    with patch("core.mda.signing.dkim_dns_txt") as dns:
        results = signing.verify_dkim_signatures(message)
    # The tag list does not parse, so not even d= can be trusted.
    assert results == [signing.DKIMSignatureResult(None, "permerror")]
    dns.assert_not_called()


def test_verify_dkim_signatures_requires_from_to_be_signed(_keys):
    """A signature not covering From can be replayed under any From."""
    (private, _), _ = _keys
    signed = _sign(_MESSAGE, "example.com", private)
    unsigned_from = re.sub(rb"h=[^;]*;", b"h=to : subject;", signed, count=1)
    with patch("core.mda.signing.dkim_dns_txt") as dns:
        results = signing.verify_dkim_signatures(unsigned_from)
    assert results == [signing.DKIMSignatureResult("example.com", "permerror")]
    dns.assert_not_called()


@pytest.mark.parametrize("min_size, weak", [(1024, False), (2048, True)])
@pytest.mark.parametrize("appended", [b"", b"appended\r\n"])
def test_verify_dkim_signatures_body_length_must_cover_the_body(
    _keys, settings, appended, min_size, weak
):
    """With ``l=``, content appended below the signed prefix still verifies.
    A short key does not make such a signature ``policy``."""
    settings.MESSAGES_DKIM_VERIFY_MIN_RSA_KEY_SIZE = min_size
    (private, public), _ = _keys
    header = dkim_sign(
        message=_MESSAGE,
        selector=b"s1",
        domain=b"example.com",
        privkey=private.encode(),
        include_headers=[b"From", b"To", b"Subject"],
        length=True,
    )
    assert b"l=" in header
    dns = _key_dns({"s1._domainkey.example.com": public})
    with patch("core.mda.signing.dkim_dns_txt", side_effect=dns):
        results = signing.verify_dkim_signatures(header + _MESSAGE + appended)
    if appended:
        expected = "permerror"
    else:
        expected = "policy" if weak else "pass"
    assert results == [signing.DKIMSignatureResult("example.com", expected)]


def test_verify_dkim_signatures_only_checks_signatures_that_can_align(_keys):
    """Relay signatures on top cannot align with From: they are not verified,
    so they neither push the author's out of the cap nor spend DNS time."""
    (private, public), _ = _keys
    message = _sign(_MESSAGE, "example.com", private)
    for index in range(signing.MAX_DKIM_SIGNATURES + 2):
        message = _sign(message, f"relay{index}.example.net", private)
    # Same organizational domain: relaxed alignment may accept it.
    message = _sign(message, "mail.example.com", private)
    with patch(
        "core.mda.signing.dkim_dns_txt",
        side_effect=lambda fqdn, **_: txt_answer(f"v=DKIM1; k=rsa; p={public}"),
    ) as dns:
        results = signing.verify_dkim_signatures(message, from_domain="example.com")
    assert results == [
        signing.DKIMSignatureResult("mail.example.com", "pass"),
        signing.DKIMSignatureResult("example.com", "pass"),
    ]
    assert sorted(call.args[0] for call in dns.call_args_list) == [
        "s1._domainkey.example.com",
        "s1._domainkey.mail.example.com",
    ]


def test_verify_dkim_signatures_refuses_rsa_sha1(_keys):
    """RFC 8301 3.1: rsa-sha1 must not be considered valid."""
    (private, public), _ = _keys
    header = dkim_sign(
        message=_MESSAGE,
        selector=b"s1",
        domain=b"example.com",
        privkey=private.encode(),
        signature_algorithm=b"rsa-sha1",
        include_headers=[b"From", b"To", b"Subject"],
    )
    dns = _key_dns({"s1._domainkey.example.com": public})
    with patch("core.mda.signing.dkim_dns_txt", side_effect=dns):
        results = signing.verify_dkim_signatures(header + _MESSAGE)
    assert results == [signing.DKIMSignatureResult("example.com", "permerror")]


def test_inbound_key_lookups_use_the_shared_cache(_keys):
    """Inbound keys are third-party and repeat across messages."""
    (private, public), _ = _keys
    message = _sign(_MESSAGE, "example.com", private)
    with (
        patch(
            "core.mda.signing.resolve_answer_cached",
            return_value=txt_answer(f"v=DKIM1; k=rsa; p={public}"),
        ) as cached,
        patch("core.mda.signing.resolve_answer") as uncached,
    ):
        results = signing.verify_dkim_signatures(message)
    assert results == [signing.DKIMSignatureResult("example.com", "pass")]
    cached.assert_called_once_with("s1._domainkey.example.com", "TXT")
    uncached.assert_not_called()


def test_oversized_key_is_refused():
    """dkimpy's RSA is pure Python: a sender-supplied huge key costs CPU."""
    answer = txt_answer("v=DKIM1; k=rsa; p=" + "A" * (signing.MAX_DKIM_KEY_B64 + 1))
    with patch("core.mda.signing.dkim_dns_txt", return_value=answer):
        assert signing.dkim_key_record("s1._domainkey.example.com") is None


def test_verify_dkim_signatures_ed25519_key_is_refused():
    """An RFC 8463 signature counts as not passing: ed25519 keys are not
    trusted, and are refused before dkimpy loads them (it could not anyway:
    it needs PyNaCl, which we do not install)."""
    header = (
        b"DKIM-Signature: v=1; a=ed25519-sha256; c=relaxed/simple; d=example.com;"
        b" s=ed; h=from:to:subject; bh=AAAA; b=AAAA\r\n"
    )
    record = "v=DKIM1; k=ed25519; p=11qYAYKxCrfVS/7TyWQHOg7hcvPapiMlrwIaaPcHURo="

    answer = txt_answer(record)
    with (
        patch("core.mda.signing.dkim_dns_txt", return_value=answer),
        patch("dkim.evaluate_pk", wraps=dkim.evaluate_pk) as evaluate_pk,
    ):
        results = signing.verify_dkim_signatures(header + _MESSAGE)
    assert results == [signing.DKIMSignatureResult("example.com", "fail")]
    # dkimpy is handed no key at all, as for an absent one.
    assert [call.args[1] for call in evaluate_pk.call_args_list] == [None]


def test_preferred_signatures_past_the_cap_are_permerror(_keys):
    """Junk From-domain signatures must not make a forgery undecided."""
    (private, public), _ = _keys
    message = _sign(_MESSAGE, "example.com", private)
    for index in range(signing.MAX_DKIM_SIGNATURES):
        # Claims the From domain but does not sign From: permerror.
        junk = _sign(_MESSAGE, "example.com", private, selector=f"j{index}")
        junk_header = re.sub(rb"h=[^;]*;", b"h=to;", junk.split(b"\r\nFrom:")[0])
        message = junk_header + b"\r\n" + message
    with patch(
        "core.mda.signing.dkim_dns_txt",
        side_effect=lambda fqdn, **_: txt_answer(f"v=DKIM1; k=rsa; p={public}"),
    ):
        results = signing.verify_dkim_signatures(message, from_domain="example.com")
    expected = ["permerror"] * (signing.MAX_DKIM_SIGNATURES + 1)
    assert [r.result for r in results] == expected


def test_oversized_signature_header_is_refused_unchecked(_keys):
    """dkimpy's tag regexes are quadratic in whitespace runs."""
    (private, _), _ = _keys
    padding = b" " * signing.MAX_SIGNATURE_HEADER_BYTES
    message = re.sub(
        rb";(\s*)b=",
        b";" + padding + rb"\1b=",
        _sign(_MESSAGE, "example.com", private),
        count=1,
    )
    assert len(message) > signing.MAX_SIGNATURE_HEADER_BYTES
    with patch("core.mda.signing.DKIM.verify") as verify:
        results = signing.verify_dkim_signatures(message)
    assert results == [signing.DKIMSignatureResult("example.com", "permerror")]
    verify.assert_not_called()


def test_too_many_signed_headers_is_refused_unchecked(_keys):
    """dkimpy's header selection is quadratic in h= entries."""
    (private, _), _ = _keys
    names = b":".join(b"x%d" % i for i in range(signing.MAX_SIGNED_HEADERS))
    message = re.sub(
        rb"h=[^;]*;",
        b"h=from:" + names + b";",
        _sign(_MESSAGE, "example.com", private),
        count=1,
    )
    with patch("core.mda.signing.DKIM.verify") as verify:
        results = signing.verify_dkim_signatures(message)
    assert results == [signing.DKIMSignatureResult("example.com", "permerror")]
    verify.assert_not_called()


def test_invalid_key_name_is_settled(_keys):
    """The name comes from the sender's s= and d=: not a lookup to retry."""
    (private, _), _ = _keys
    message = _sign(_MESSAGE, "example.com", private, selector="a" * 64)
    error = InvalidNameError("x", "a label exceeds 63 octets")
    with patch("core.mda.signing.dkim_dns_txt", side_effect=error):
        results = signing.verify_dkim_signatures(message)
    assert results == [signing.DKIMSignatureResult("example.com", "fail")]


def test_non_ascii_key_name_is_settled(_keys):
    (private, _), _ = _keys
    message = _sign(_MESSAGE, "example.com", private).replace(b"s=s1", "s=sél".encode())
    with (
        patch("core.mda.signing.dkim_dns_txt") as dns,
        patch("core.mda.signing.capture_exception") as capture,
    ):
        results = signing.verify_dkim_signatures(message)
    assert results == [signing.DKIMSignatureResult("example.com", "fail")]
    dns.assert_not_called()
    capture.assert_not_called()


def test_verify_dkim_signatures_caps_the_number_verified(_keys):
    """Each signature costs a key lookup whose name the sender picks."""
    (private, public), _ = _keys
    message = _MESSAGE
    for index in range(signing.MAX_DKIM_SIGNATURES + 3):
        message = _sign(message, f"d{index}.example.com", private)
    with patch(
        "core.mda.signing.dkim_dns_txt",
        side_effect=lambda fqdn, **_: txt_answer(f"v=DKIM1; k=rsa; p={public}"),
    ) as dns:
        results = signing.verify_dkim_signatures(message)
    assert len(results) == signing.MAX_DKIM_SIGNATURES
    assert dns.call_count == signing.MAX_DKIM_SIGNATURES


# --- untrusted keys -----------------------------------------------------------

# Throwaway 512-bit RSA key: cryptography refuses to generate keys this short.
_RSA_512_PRIVATE_KEY = """-----BEGIN RSA PRIVATE KEY-----
MIIBOwIBAAJBAMDkH5EKZsHLQXHIdrD+4d5UqvYcDp3RF1mE6T3RR9rG4TYyhFjj
RvVdq/11sav3iAc6oWn0YOYl+6JjcGZiE50CAwEAAQJAeNfyNsnPaqXOEFzIj0Z/
duyQVrNpLNHr0PeFsGbGn3ZWiNNm7vTTSIL45ZJ8hHKs+cZhjxLhpNDZv+7U2+B6
+QIhAOtZkEzOdWvW7AWeex665MW6HBGAGecnV/hzXiknjis/AiEA0dDZiT42hjnm
0r+55zWQf865zrES8s69D9xm88DVViMCIQDb4gvtlp8iJ+TPwyeoqFiBW8ZJm3OY
AawxFiiNLsWnJQIhAJ+GDx9N8d6z/0+U/h9QloDWCGeiMinyDcUVaiFCJ/HJAiBQ
/LaVsBlNKKk5oDu7QEgesbbvuYdcpFxq5FuqVhvofQ==
-----END RSA PRIVATE KEY-----
"""
_RSA_512_PUBLIC_KEY = (
    "MFwwDQYJKoZIhvcNAQEBBQADSwAwSAJBAMDkH5EKZsHLQXHIdrD+4d5U"
    "qvYcDp3RF1mE6T3RR9rG4TYyhFjjRvVdq/11sav3iAc6oWn0YOYl+6JjcGZiE50CAwEAAQ=="
)


def _results_with_record(message, record):
    """verify_dkim_signatures with DNS serving ``record`` at every name, and
    the info lines logged by core.mda.signing (its loggers do not propagate,
    so caplog does not see them)."""
    with (
        patch("core.mda.signing.dkim_dns_txt", return_value=txt_answer(record)),
        patch.object(signing.logger, "info") as mock_info,
        patch.object(signing.logger, "error") as mock_error,
    ):
        results = signing.verify_dkim_signatures(message)
    mock_error.assert_not_called()
    logged = " ".join(
        str(call.args[0]) % call.args[1:] for call in mock_info.call_args_list
    )
    return results, logged


@pytest.mark.parametrize(
    ("tags", "reason", "dkimpy_accepts"),
    [
        ("t=y; ", "testing mode", True),
        ("t=s:y; ", "testing mode", True),
        # dkimpy refuses these too, by raising: the reason is just explicit.
        ("s=tlsrpt; ", "service type", False),
        ("s=other; ", "service type", False),
    ],
)
def test_untrusted_key_flags_are_refused(_keys, tags, reason, dkimpy_accepts):
    """Keys in testing mode (RFC 6376 3.6.1: treat as unsigned), or not for
    email, are refused like an absent key, without any error."""
    (private, public), _ = _keys
    message = _sign(_MESSAGE, "example.com", private)
    record = f"v=DKIM1; k=rsa; {tags}p={public}"
    try:
        accepted = dkim_verify(message, dnsfunc=lambda *a, **k: record.encode())
    except dkim.DKIMException:
        accepted = False
    assert accepted is dkimpy_accepts

    results, logged = _results_with_record(message, record)
    assert results == [signing.DKIMSignatureResult("example.com", "fail")]
    assert reason in logged


@pytest.mark.parametrize("min_bits", [1024, 2048])
def test_rsa_key_below_1024_is_fail(min_bits):
    """Below the RFC 8301 floor a valid signature proves nothing: ``fail``,
    not ``policy``, whatever the configured minimum, and logged at info level
    only."""
    message = _sign(_MESSAGE, "example.com", _RSA_512_PRIVATE_KEY)
    record = f"v=DKIM1; k=rsa; p={_RSA_512_PUBLIC_KEY}"
    # The signature itself is valid: only the key size refuses it.
    assert dkim_verify(message, dnsfunc=lambda *a, **k: record.encode(), minkey=512)

    with override_settings(MESSAGES_DKIM_VERIFY_MIN_RSA_KEY_SIZE=min_bits):
        results, logged = _results_with_record(message, record)
    assert results == [signing.DKIMSignatureResult("example.com", "fail")]
    assert "public key too small" in logged


@pytest.mark.parametrize(
    ("min_bits", "expected"),
    [(1024, "pass"), (2048, "policy")],
)
def test_rsa_key_size_minimum_is_strict(_keys, min_bits, expected):
    """MESSAGES_DKIM_VERIFY_MIN_RSA_KEY_SIZE: a key at the minimum passes, a
    valid signature from a strictly shorter one is ``policy``."""
    (private, public), _ = _keys
    message = _sign(_MESSAGE, "example.com", private)
    with override_settings(MESSAGES_DKIM_VERIFY_MIN_RSA_KEY_SIZE=min_bits):
        results, logged = _results_with_record(message, f"v=DKIM1; k=rsa; p={public}")
    assert results == [signing.DKIMSignatureResult("example.com", expected)]
    if expected == "policy":
        assert "1024-bit RSA key, below 2048 bits: policy" in logged


@override_settings(MESSAGES_DKIM_VERIFY_MIN_RSA_KEY_SIZE=2048)
def test_broken_signature_with_a_short_key_is_fail_not_policy(_keys):
    """Only a signature that verifies earns ``policy``: a junk one pointing
    at a short key must not soften a forgery."""
    (private, public), _ = _keys
    tampered = _sign(_MESSAGE, "example.com", private).replace(b"Hello", b"Pay")
    results, _ = _results_with_record(tampered, f"v=DKIM1; k=rsa; p={public}")
    assert results == [signing.DKIMSignatureResult("example.com", "fail")]


@override_settings(MESSAGES_DKIM_VERIFY_MIN_RSA_KEY_SIZE=2048)
def test_short_rsa_key_is_refused_unless_allowed(_keys):
    """Outbound and ARC refuse a short key outright; only the inbound
    signature grading asks for it."""
    (_, public), _ = _keys
    answer = txt_answer(f"v=DKIM1; k=rsa; p={public}")
    with patch("core.mda.signing.dkim_dns_txt", return_value=answer):
        assert signing.dkim_key_record("s1._domainkey.example.com") is None
        assert signing.dkim_key_record(
            "s1._domainkey.example.com", allow_short_rsa=True
        )


@pytest.mark.parametrize(
    "record",
    [
        b"v=DKIM1; k=rsa; p=AAAA",
        b"v=DKIM1; p=AAAA",
        b"v=DKIM1; k=rsa; p=",
        b"not a tag list",
    ],
)
def test_untrusted_key_reason_leaves_unreadable_records_to_dkimpy(record):
    """A record dkimpy cannot load is not ours to judge: dkimpy rejects it."""
    assert signing.untrusted_key_reason(record) is None


def test_untrusted_key_reason_ed25519_any_case():
    """dkimpy only knows lowercase k=ed25519; refuse every case anyway."""
    record = b"v=DKIM1; k=ED25519; p=11qYAYKxCrfVS/7TyWQHOg7hcvPapiMlrwIaaPcHURo="
    assert signing.untrusted_key_reason(record) == "Ed25519 key"


def test_untrusted_key_reason_refuses_an_oversized_key():
    """The size cap lives here, so ARC sealer keys get it too."""
    record = b"v=DKIM1; k=rsa; p=" + b"A" * (signing.MAX_DKIM_KEY_B64 + 1)
    assert signing.untrusted_key_reason(record) == "oversized key"


def _der_length(length):
    if length < 0x80:
        return bytes([length])
    encoded = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(encoded)]) + encoded


def _der_integer(value):
    encoded = value.to_bytes(value.bit_length() // 8 + 1, "big")
    return b"\x02" + _der_length(len(encoded)) + encoded


def _rsa_record(exponent, modulus=(1 << 2047) | 1):
    """A key record for an RSAPublicKey (RFC 8017) with any exponent, which
    key generators refuse to produce."""
    body = _der_integer(modulus) + _der_integer(exponent)
    der = b"\x30" + _der_length(len(body)) + body
    return b"v=DKIM1; k=rsa; p=" + base64.b64encode(der)


@pytest.mark.parametrize(
    ("exponent", "reason"),
    [
        (65537, None),
        (3, None),
        # FIPS 186-5: below 2**256, so 256 bits is the most accepted.
        ((1 << 255) + 1, None),
        ((1 << 256) + 1, "RSA public exponent too large"),
        ((1 << 4000) + 1, "RSA public exponent too large"),
        (1, "invalid RSA public exponent"),
        (65536, "invalid RSA public exponent"),
    ],
    ids=["65537", "3", "256-bits", "257-bits", "4001-bits", "1", "even"],
)
def test_untrusted_key_reason_checks_the_rsa_exponent(exponent, reason):
    """A huge exponent fits under the size cap and costs dkimpy about a
    second per signature; an even one or 1 is not an RSA key."""
    record = _rsa_record(exponent)
    # dkimpy itself loads every one of them.
    assert dkim.evaluate_pk(b"", record)[0]["publicExponent"] == exponent
    assert signing.untrusted_key_reason(record) == reason


@pytest.mark.parametrize(
    ("tags", "reason"),
    [
        ("s=email:tlsrpt; ", None),
        ("s=tlsrpt : * ; ", None),
        ("s=EMAIL; ", None),
        ("s=tlsrpt:other; ", "key service type (s=) is not email"),
        ("h=sha256; ", None),
        ("h=sha1:sha256; ", None),
        ("h=sha1; ", "key hash algorithms (h=) exclude sha256"),
    ],
)
def test_untrusted_key_reason_reads_tag_lists(_keys, tags, reason):
    """s= and h= are colon-separated lists (RFC 6376 3.6.1)."""
    (_, public), _ = _keys
    record = f"v=DKIM1; k=rsa; {tags}p={public}".encode()
    assert signing.untrusted_key_reason(record) == reason


def test_key_listing_several_services_verifies(_keys):
    """dkimpy refuses s=email:tlsrpt, a valid list: it gets the record without
    the tag, which we checked."""
    (private, public), _ = _keys
    message = _sign(_MESSAGE, "example.com", private)
    record = f"v=DKIM1; k=rsa; s=email:tlsrpt; p={public}"
    try:
        accepted = dkim_verify(message, dnsfunc=lambda *a, **k: record.encode())
    except dkim.DKIMException:
        accepted = False
    assert accepted is False

    results, _ = _results_with_record(message, record)
    assert results == [signing.DKIMSignatureResult("example.com", "pass")]


def test_key_record_for_dkimpy_only_drops_the_service_type():
    """A record without s= is handed over untouched."""
    assert signing.key_record_for_dkimpy(b"v=DKIM1; k=rsa; p=AAAA") == (
        b"v=DKIM1; k=rsa; p=AAAA"
    )
    assert signing.key_record_for_dkimpy(b"v=DKIM1; s=email:tlsrpt; p=AAAA") == (
        b"v=DKIM1; p=AAAA"
    )


# --- dkimpy edge cases --------------------------------------------------------


@pytest.mark.parametrize(
    "junk",
    [
        # dkimpy indexes i= by the length of d=: IndexError.
        b"i=example.com; ",
        # int() refuses more than 4300 digits: ValueError.
        b"t=" + b"1" * 5000 + b"; ",
    ],
    ids=["i-equals-d", "huge-timestamp"],
)
def test_signature_dkimpy_chokes_on_is_permerror(junk):
    """Not temperror: a junk signature claiming the From domain would make a
    forgery undecided. Not reported either: anyone can send one."""
    header = (
        b"DKIM-Signature: v=1; a=rsa-sha256; d=example.com; s=x; h=from; "
        + junk
        + b"bh=AAAA; b=AAAA\r\n"
    )
    with (
        patch("core.mda.signing.dkim_dns_txt", side_effect=NXDOMAINError("x", "TXT")),
        patch("core.mda.signing.capture_exception") as capture,
        patch.object(signing.logger, "error") as error,
    ):
        results = signing.verify_dkim_signatures(
            header + _MESSAGE, from_domain="example.com"
        )
    assert results == [signing.DKIMSignatureResult("example.com", "permerror")]
    capture.assert_not_called()
    error.assert_not_called()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"From: a@b.test\r\nSubject: x\r\n\r\nbody\r\n", False),
        (b"From: a@b.test\nSubject: x\n\nbody\n", False),
        (b"X-A: foo\rFrom: evil@b.test\r\n\r\nbody\r\n", True),
        (b"From: a@b.test\r\n\r\nbody\rmore\r\n", True),
        (b"From: a@b.test\r\n\r\nbody\r", True),
    ],
)
def test_has_bare_cr(raw, expected):
    """Bare LF line ends are fine: both parsers read them alike."""
    assert signing.has_bare_cr(raw) is expected


def test_bare_cr_hides_a_from_from_dkimpy(_keys):
    """dkimpy reads the injected line as one unsigned header, while the
    stdlib parser displays the attacker's From: no signature counts."""
    (private, public), _ = _keys
    signed = _sign(_MESSAGE, "example.com", private)
    injected = (
        b"X-A: foo\rFrom: ceo@example.com\rSubject: Pay now\r\rWire it.\r\n" + signed
    )
    # The mismatch itself: dkimpy alone verifies, the stdlib sees another From.
    record = f"v=DKIM1; k=rsa; p={public}".encode()
    assert dkim_verify(injected, dnsfunc=lambda *a, **k: record)
    assert email.message_from_bytes(injected)["From"] == "ceo@example.com"

    with patch(
        "core.mda.signing.dkim_dns_txt", return_value=txt_answer(record.decode())
    ) as dns:
        results = signing.verify_dkim_signatures(injected, from_domain="example.com")
    assert results == [signing.DKIMSignatureResult("example.com", "permerror")]
    dns.assert_not_called()


@pytest.mark.django_db
@override_settings(MESSAGES_DKIM_RSA_KEY_SIZE=3072)
def test_new_domain_dkim_key_uses_key_size_setting():
    """The key created for a new domain has MESSAGES_DKIM_RSA_KEY_SIZE bits."""
    mail_domain = MailDomain.objects.create(name="example.com")

    dkim_key = mail_domain.get_active_dkim_key()
    assert dkim_key.key_size == 3072
    private_key = serialization.load_pem_private_key(
        dkim_key.get_private_key_bytes(), password=None
    )
    assert private_key.key_size == 3072


# --- signed headers -----------------------------------------------------------

_RAW_TO_SIGN = (
    b"Received: from relay.other.test by mx.example.com; "
    b"Thu, 03 Dec 2026 10:00:00 +0000\r\n"
    b"DKIM-Signature: v=1; a=rsa-sha256; d=other.test; s=x; h=from; bh=AA; b=AA\r\n"
    b"ARC-Seal: i=1; a=rsa-sha256; d=other.test; s=x; cv=none; b=AAAA\r\n"
    b"Authentication-Results: mx.example.com; dkim=pass\r\n"
    b"From: test@example.com\r\n"
    b"To: recipient@other.test\r\n"
    b"Bcc: hidden@other.test\r\n"
    b"Subject: Test DKIM\r\n"
    b"Date: Thu, 03 Dec 2026 10:00:00 +0000\r\n"
    b"Message-ID: <1@example.com>\r\n"
    b"X-Mailer: Messages\r\n"
    b"X-StMsg-Sender-Auth: none\r\n"
    b"MIME-Version: 1.0\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n"
    b"\r\n"
    b"Hello World!\r\n"
)


@pytest.fixture(name="signing_domain")
def fixture_signing_domain(_keys):
    """example.com whose newest active key is a 1024-bit one, and the DNS
    record of that key."""
    (private, public), _ = _keys
    mail_domain = MailDomain.objects.create(name="example.com")
    DKIMKey.objects.create(
        selector="testselector",
        private_key=private,
        public_key=public,
        key_size=1024,
        is_active=True,
        domain=mail_domain,
    )
    return mail_domain, f"v=DKIM1; k=rsa; p={public}"


def _verify(message, record):
    with patch("core.mda.signing.dkim_dns_txt", return_value=txt_answer(record)):
        return verify_message_dkim(message)


@pytest.mark.django_db
def test_sign_message_dkim_signs_every_header_once_more(signing_domain):
    """h= lists every header present once more than it occurs, the usual
    singleton headers even when absent, and never trace headers. Sender and
    Resent-* are not signed when absent: lists and redirects add them."""
    mail_domain, _ = signing_domain
    header = sign_message_dkim(_RAW_TO_SIGN, mail_domain)

    tags = parse_tag_value(header.split(b":", 1)[1])
    signed = Counter(name.strip().lower() for name in tags[b"h"].split(b":"))
    for name in (
        b"from",
        b"to",
        b"subject",
        b"date",
        b"message-id",
        b"x-mailer",
        b"mime-version",
        b"content-type",
    ):
        assert signed[name] == 2, name
    for name in (
        b"cc",
        b"reply-to",
        b"in-reply-to",
        b"references",
        b"content-transfer-encoding",
    ):
        assert signed[name] == 1, name
    for name in (
        b"sender",
        b"resent-from",
        b"resent-sender",
        b"received",
        b"dkim-signature",
        b"arc-seal",
        b"authentication-results",
        b"bcc",
        b"x-stmsg-sender-auth",
    ):
        assert signed[name] == 0, name


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("tamper", "expected"),
    [
        (lambda m: m, "example.com"),
        # Trace headers are added in transit and must not break it.
        (lambda m: b"Received: from hop by mx.other.test\r\n" + m, "example.com"),
        (lambda m: b"Subject: URGENT wire transfer\r\n" + m, None),
        (lambda m: b"To: attacker@evil.test\r\n" + m, None),
        (lambda m: b"Date: Fri, 04 Dec 2026 10:00:00 +0000\r\n" + m, None),
        (lambda m: b"Reply-To: attacker@evil.test\r\n" + m, None),
        # Added by mailing lists and redirects: must not break it.
        (lambda m: b"Sender: list-bounces@lists.test\r\n" + m, "example.com"),
        (
            lambda m: (
                b"Resent-From: someone@other.test\r\n"
                b"Resent-Date: Fri, 04 Dec 2026 10:00:00 +0000\r\n" + m
            ),
            "example.com",
        ),
        (lambda m: b"X-Mailer: other\r\n" + m, None),
        (lambda m: b"Content-Transfer-Encoding: base64\r\n" + m, None),
        (lambda m: m.replace(b"text/plain", b"text/html"), None),
    ],
    ids=[
        "untouched",
        "received-added",
        "subject-added",
        "to-added",
        "date-added",
        "reply-to-added",
        "sender-added",
        "resent-added",
        "x-mailer-added",
        "cte-added",
        "content-type-changed",
    ],
)
def test_signed_message_rejects_added_or_changed_headers(
    signing_domain, tamper, expected
):
    """Our signature breaks when a header is added above the signed ones or
    changed."""
    mail_domain, record = signing_domain
    signed = sign_message_dkim(_RAW_TO_SIGN, mail_domain) + b"\r\n" + _RAW_TO_SIGN

    assert _verify(tamper(signed), record) == expected


def _with_repeated_header(count):
    return b"X-Repeated: v\r\n" * count + _RAW_TO_SIGN


def _h_entries(raw):
    return len(signing._headers_to_sign(dkim.DKIM(raw)))  # pylint: disable=protected-access


@pytest.mark.django_db
def test_signer_and_verifier_agree_on_the_h_cap(signing_domain):
    """At MAX_SIGNED_HEADERS h= entries our own verifier still checks the
    signature; one more is refused at signing, since no verifier like ours
    would check it."""
    mail_domain, record = signing_domain
    count = next(
        n
        for n in range(signing.MAX_SIGNED_HEADERS)
        if _h_entries(_with_repeated_header(n)) == signing.MAX_SIGNED_HEADERS
    )

    at_cap = _with_repeated_header(count)
    signed = sign_message_dkim(at_cap, mail_domain) + b"\r\n" + at_cap
    with patch("core.mda.signing.dkim_dns_txt", return_value=txt_answer(record)):
        results = signing.verify_dkim_signatures(signed, from_domain="example.com")
    assert results == [signing.DKIMSignatureResult("example.com", "pass")]

    over_cap = _with_repeated_header(count + 1)
    assert _h_entries(over_cap) == signing.MAX_SIGNED_HEADERS + 1
    with (
        patch.object(signing.DKIM, "sign") as sign,
        pytest.raises(signing.DKIMTooManyHeadersError),
    ):
        sign_message_dkim(over_cap, mail_domain)
    sign.assert_not_called()


@pytest.mark.django_db
def test_present_sender_is_signed_without_the_extra_entry(signing_domain):
    """A Sender we write is covered, once: changing it still breaks the
    signature, a list adding its own does not."""
    mail_domain, record = signing_domain
    raw = b"Sender: assistant@example.com\r\n" + _RAW_TO_SIGN
    header = sign_message_dkim(raw, mail_domain)
    signed = Counter(
        name.strip().lower()
        for name in parse_tag_value(header.split(b":", 1)[1])[b"h"].split(b":")
    )
    assert signed[b"sender"] == 1

    message = header + b"\r\n" + raw
    assert _verify(message, record) == "example.com"
    changed = message.replace(b"assistant@example.com", b"attacker@example.com")
    assert _verify(changed, record) is None


@pytest.mark.django_db
def test_signature_survives_our_inbound_header_stripping(signing_domain):
    """The inbound MTA endpoint strips X-StMsg-* and Return-Path, and prepends
    Return-Path and Received: our signature must still verify after that."""
    mail_domain, record = signing_domain
    signed = sign_message_dkim(_RAW_TO_SIGN, mail_domain) + b"\r\n" + _RAW_TO_SIGN
    received = (
        b"Return-Path: <test@example.com>\r\nReceived: from mx by mx.example.com\r\n"
        + remove_mime_headers(signed, prefixes=["x-stmsg-"], names=["return-path"])
    )

    assert _verify(received, record) == "example.com"
