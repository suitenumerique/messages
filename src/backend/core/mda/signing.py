"""Handles DKIM signing and verification of email messages."""

import base64
import logging
import re
from collections import Counter
from dataclasses import dataclass

from django.conf import settings

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from dkim import DKIM, DKIMException, MessageFormatError, evaluate_pk
from dkim.canonicalization import CanonicalizationPolicy
from dkim.util import InvalidTagValueList, parse_tag_value
from sentry_sdk import capture_exception

from core.enums import DKIMAlgorithmChoices
from core.mda.addresses import ascii_lower, organizational_domain
from core.services.dns.records import parse_dkim_tags
from core.services.dns.resolver import (
    Answer,
    DNSSECError,
    InvalidNameError,
    NoAnswerError,
    NXDOMAINError,
    ResolutionTimeoutError,
    ResolverError,
    ServfailError,
    resolve_answer,
    resolve_answer_cached,
)

logger = logging.getLogger(__name__)

# Per-signature DKIM results (RFC 8601 2.7.1 vocabulary).
DKIM_PASS = "pass"  # noqa: S105 (auth-result token, not a password)
DKIM_FAIL = "fail"
DKIM_TEMPERROR = "temperror"
DKIM_PERMERROR = "permerror"
# Verifies, but with an RSA key below MESSAGES_DKIM_VERIFY_MIN_RSA_KEY_SIZE:
# "not acceptable to the ADMD", in RFC 8601 terms.
DKIM_POLICY = "policy"

# Signatures verified per message. Each costs one key lookup whose name the
# sender chooses, and real mail carries one to three (author, ESP, list).
MAX_DKIM_SIGNATURES = 5
# Base64 length of the largest public key accepted (8192-bit RSA fits).
MAX_DKIM_KEY_B64 = 1500
# FIPS 186-5 bounds the RSA public exponent below 2**256. A larger one still
# fits under MAX_DKIM_KEY_B64 and costs dkimpy about a second per signature.
MAX_RSA_EXPONENT_BITS = 256
# dkimpy's tag regexes are quadratic in whitespace runs, and its header
# selection in h= entries times message headers. Real signatures are ~1 KB
# with a few dozen h= entries. rspamd allows 1000 entries, too slow in Python.
MAX_SIGNATURE_HEADER_BYTES = 8192
MAX_SIGNED_HEADERS = 200


def signature_too_costly(header_value: bytes, tags: dict | None) -> str | None:
    """Why a DKIM-Signature or ARC header is refused unverified, if it is."""
    if len(header_value) > MAX_SIGNATURE_HEADER_BYTES:
        return "header too large"
    if tags and tags.get(b"h", b"").count(b":") >= MAX_SIGNED_HEADERS:
        return "too many h= entries"
    return None


def _tag_list(value: bytes) -> set[bytes]:
    """The entries of a colon-separated tag value (RFC 6376 3.6.1)."""
    return {entry.strip().lower() for entry in value.split(b":")}


def untrusted_key_reason(record: bytes, allow_short_rsa: bool = False) -> str | None:
    """Why a published DKIM key must not be trusted, if it must not.

    - Too costly: base64 longer than ``MAX_DKIM_KEY_B64``, or an RSA public
      exponent over ``MAX_RSA_EXPONENT_BITS`` bits. dkimpy's RSA is pure
      Python and the key is the sender's.
    - An RSA public exponent that is even or below 3: not an RSA key.
    - Ed25519 (``k=ed25519``, RFC 8463): 256-bit curves are suspected to be
      weakened (NSA post-quantum advisory, December 2026).
    - RSA shorter than ``MESSAGES_DKIM_VERIFY_MIN_RSA_KEY_SIZE`` bits, unless
      ``allow_short_rsa``: the caller then judges the signature itself.
    - Testing mode (``t=y``): RFC 6376 3.6.1 says to treat the mail like
      unsigned mail.
    - A service type list (``s=``) without ``*`` or ``email``.
    - A hash algorithm list (``h=``) without ``sha256``, the only one we
      accept in a signature.

    Read with dkimpy's own parser and key loader, so the key judged is the
    one dkimpy would verify with. A record dkimpy cannot read is left to it.
    """
    try:
        tags = parse_tag_value(record)
    except InvalidTagValueList:
        return None
    if len(tags.get(b"p", b"")) > MAX_DKIM_KEY_B64:
        return "oversized key"
    if tags.get(b"k", b"rsa").lower() == b"ed25519":
        return "Ed25519 key"
    if b"y" in _tag_list(tags.get(b"t", b"")):
        return "key in testing mode (t=y)"
    if not _tag_list(tags.get(b"s", b"*")) & {b"*", b"email"}:
        return "key service type (s=) is not email"
    if b"h" in tags and b"sha256" not in _tag_list(tags[b"h"]):
        return "key hash algorithms (h=) exclude sha256"
    try:
        pk, key_size, key_tag, _ = evaluate_pk(b"", key_record_for_dkimpy(record))
    except Exception:  # pylint: disable=broad-exception-caught
        return None
    if key_tag != b"rsa":
        return None
    exponent = pk["publicExponent"]
    if exponent.bit_length() > MAX_RSA_EXPONENT_BITS:
        return "RSA public exponent too large"
    if exponent < 3 or exponent % 2 == 0:
        return "invalid RSA public exponent"
    min_size = settings.MESSAGES_DKIM_VERIFY_MIN_RSA_KEY_SIZE
    if key_size < min_size and not allow_short_rsa:
        return f"{key_size}-bit RSA key, below {min_size} bits"
    return None


def key_record_for_dkimpy(record: bytes) -> bytes:
    """``record`` as dkimpy must read it, once ``untrusted_key_reason`` accepted it.

    dkimpy only accepts an ``s=`` of exactly ``*``, ``email`` or ``tlsrpt``,
    not a list such as ``email:tlsrpt``, which RFC 6376 3.6.1 allows. The
    tag, already checked, is dropped.
    """
    try:
        tags = parse_tag_value(record)
    except InvalidTagValueList:
        return record
    if b"s" not in tags:
        return record
    return b"; ".join(
        name + b"=" + value for name, value in tags.items() if name != b"s"
    )


_BARE_CR_RE = re.compile(rb"\r(?!\n)")


def has_bare_cr(raw_mime_message: bytes) -> bool:
    """Whether the message holds a CR not followed by LF (RFC 5322 2.3 forbids it).

    dkimpy ends a line only at LF, while the stdlib parser that displays the
    message also ends one at a lone CR. They would read different headers: a
    From that dkimpy reads as part of an unsigned header's value would be
    displayed while the signature verifies.
    """
    return _BARE_CR_RE.search(raw_mime_message) is not None


def dkim_dns_txt(fqdn: str, cached: bool = False) -> Answer:
    """Look up a DKIM key record.

    The single seam tests patch, so they intercept one named function instead
    of reaching into the resolver. ``cached`` goes through the shared cache,
    for third-party keys at inbound volume.
    """
    if cached:
        return resolve_answer_cached(fqdn, "TXT")
    return resolve_answer(fqdn, "TXT")


class DKIMSigningError(Exception):
    """Signing failed for a domain that has an active DKIM key.

    Distinct from "this domain isn't set up for DKIM", which legitimately
    sends unsigned mail. Here the domain's DNS advertises a key we then failed
    to use, so the send must not proceed.
    """


class DKIMTooManyHeadersError(DKIMSigningError):
    """The message has more header fields than a signature may list.

    Verifiers refuse an ``h=`` over ``MAX_SIGNED_HEADERS`` entries (ours
    does, see ``signature_too_costly``): a signature listing more would not
    verify, so the message is refused rather than sent unverifiable.
    """


class DKIMKeyLookupIncomplete(Exception):
    """A key lookup did not complete, so the key's state is unknown.

    Not a ``DKIMException`` on purpose: dkimpy catches those and reports a
    plain verification failure, which would read a DNS outage as a broken
    signature.
    """


def dkim_key_record(
    name,
    require_dnssec: bool = False,
    cached: bool = False,
    allow_short_rsa: bool = False,
) -> bytes | None:
    """The DKIM key record at ``name``, in dkimpy's ``dnsfunc`` shape.

    Returns ``None`` for a settled answer holding no usable key. Raises
    :class:`DKIMKeyLookupIncomplete` when the lookup did not complete.
    ``allow_short_rsa`` returns an RSA key below the trusted size anyway (see
    ``untrusted_key_reason``), for a caller that grades the signature.
    """
    try:
        fqdn = name.decode("ascii") if isinstance(name, bytes) else name
    except UnicodeDecodeError:
        logger.warning("Refusing non-ASCII DKIM key name %r", name)
        return None
    fqdn = fqdn.rstrip(".")
    try:
        answer = dkim_dns_txt(fqdn, cached=cached)
    except (NXDOMAINError, NoAnswerError):
        logger.warning("No DKIM key record published at %s", fqdn)
        return None
    except InvalidNameError as exc:
        # Built from the signature's own s= and d=: settled, not undecided.
        logger.warning("Invalid DKIM key name %s: %s", fqdn, exc)
        return None
    except DNSSECError as exc:
        # Bogus data on the selector's zone (or a CNAME target's) is not the
        # owner's key, but it does not mean "no key" either: reading it so
        # would let p=reject mark legitimate mail forged. Unknown, like a
        # validating stub's SERVFAIL (same reasoning as core.mda.spf).
        logger.warning("DNSSEC validation failed for DKIM record %s", fqdn)
        raise DKIMKeyLookupIncomplete(str(exc)) from exc
    except (ServfailError, ResolutionTimeoutError) as exc:
        logger.warning(
            "DKIM key lookup for %s did not complete, key state unknown", fqdn
        )
        raise DKIMKeyLookupIncomplete(str(exc)) from exc
    except ResolverError as exc:
        logger.warning("DNS lookup failed for %s: %s", fqdn, exc)
        raise DKIMKeyLookupIncomplete(str(exc)) from exc

    if require_dnssec and not answer.secure:
        logger.warning(
            "Refusing DKIM key lookup for %s: answer is not DNSSEC-secure", fqdn
        )
        return None

    # Only actual key records count: a selector name commonly carries
    # unrelated TXT (a domain-verification token). ``p`` is the
    # discriminator, not ``v``: RFC 6376 3.6.1 makes v= optional but p=
    # required, and ``parse_dkim_tags`` accepts any ``tag=value`` string.
    key_records = [
        v
        for v in answer.text_values()
        if (tags := parse_dkim_tags(v)) is not None and "p" in tags
    ]
    # A selector must publish exactly one key. Picking one of several at the
    # resolver's ordering whim could pick an attacker's.
    if len(key_records) > 1:
        logger.warning(
            "DKIM selector %s publishes %d key records; refusing to guess "
            "which one is the key",
            fqdn,
            len(key_records),
        )
        return None
    if not key_records:
        return None
    record = key_records[0].encode("utf-8", "surrogateescape")
    # Refused like an absent key: the signature counts as not passing, so a
    # junk signature pointing at such a key cannot make a forgery undecided.
    reason = untrusted_key_reason(record, allow_short_rsa=allow_short_rsa)
    if reason:
        logger.info("Untrusted DKIM key at %s: %s", fqdn, reason)
        return None
    return key_record_for_dkimpy(record)


def generate_dkim_key(
    algorithm: DKIMAlgorithmChoices = DKIMAlgorithmChoices.RSA, key_size: int = 2048
) -> tuple[str, str]:
    """Generate a new DKIM key pair.

    Args:
        algorithm: The signing algorithm (DKIMAlgorithmChoices)
        key_size: The key size in bits (e.g., 2048, 4096 for RSA)

    Returns:
        Tuple of (private_key_pem, public_key_base64)

    Raises:
        ValueError: If the algorithm is not supported
    """

    if algorithm != DKIMAlgorithmChoices.RSA:
        raise ValueError(
            f"Unsupported algorithm: {algorithm}. Only RSA is currently supported."
        )

    # Generate RSA private key
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=key_size)

    # Convert private key to PEM format
    private_key_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")

    # Extract public key for DNS records
    public_key_der = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    public_key_b64 = base64.b64encode(public_key_der).decode("ascii")

    return private_key_pem, public_key_b64


# Never signed: headers each hop adds or rewrites. Signing them would break
# the signature in transit (RFC 6376 section 5.4). dkimpy's own "should not
# sign" list (Received, Return-Path, Bcc, ...) is excluded too.
_NEVER_SIGNED = frozenset(
    {
        b"received",
        b"return-path",
        b"received-spf",
        b"authentication-results",
        b"arc-seal",
        b"arc-message-signature",
        b"arc-authentication-results",
        b"dkim-signature",
    }
)

# Signed even when absent: adding one later breaks the signature.
_ALWAYS_SIGNED = (
    b"from",
    b"reply-to",
    b"to",
    b"cc",
    b"subject",
    b"date",
    b"message-id",
    b"in-reply-to",
    b"references",
    b"mime-version",
    b"content-type",
    b"content-transfer-encoding",
)

# Signed as they occur, without the extra entry: a mailing list adds Sender
# and a redirect adds the Resent-* set (RFC 5322 3.6.6), both without
# otherwise touching the message, which would then fail DMARC downstream.
_NOT_OVERSIGNED = frozenset(
    {
        b"sender",
        b"resent-date",
        b"resent-from",
        b"resent-sender",
        b"resent-to",
        b"resent-cc",
        b"resent-bcc",
        b"resent-message-id",
    }
)


def _headers_to_sign(dkim_obj: DKIM) -> list[bytes]:
    """The ``h=`` list: every header field present, and ``_ALWAYS_SIGNED``.

    Each name is listed once more than it occurs (oversigning, RFC 6376
    section 8.15), except ``_NOT_OVERSIGNED``. The extra entry signs the
    absence of another instance, so adding one, for example a second
    Subject, breaks the signature.
    """
    counts = Counter(name.lower() for name, _ in dkim_obj.headers)
    for name in _ALWAYS_SIGNED:
        counts.setdefault(name, 0)
    excluded = _NEVER_SIGNED | dkim_obj.should_not_sign
    return [
        name
        for name, count in counts.items()
        # Our inbound MTA endpoint strips X-StMsg-* headers, which would
        # break the signature for recipients on this instance.
        if name not in excluded and not name.startswith(b"x-stmsg-")
        for _ in range(count if name in _NOT_OVERSIGNED else count + 1)
    ]


def sign_message_dkim(raw_mime_message: bytes, maildomain) -> bytes | None:
    """Sign a raw MIME message with DKIM.

    Uses the most recent active DKIM key for the domain.
    Only signs if the domain has an active DKIM key configured.

    Args:
        raw_mime_message: The raw bytes of the MIME message.
        maildomain: The MailDomain object with DKIM key.

    Returns:
        The DKIM-Signature header bytes if signed, otherwise None.
    """
    domain = maildomain.name

    # Find the most recent active DKIM key for this domain
    dkim_key = maildomain.get_active_dkim_key()

    if not dkim_key:
        logger.warning(
            "Domain %s has no active DKIM key configured, skipping DKIM signing", domain
        )
        return None

    try:
        dkim_private_key = dkim_key.get_private_key_bytes()

        dkim_obj = DKIM(raw_mime_message)
        include_headers = _headers_to_sign(dkim_obj)
        if len(include_headers) > MAX_SIGNED_HEADERS:
            raise DKIMTooManyHeadersError(
                f"{len(include_headers)} h= entries, over {MAX_SIGNED_HEADERS}"
            )
        signature = dkim_obj.sign(
            selector=dkim_key.selector.encode("ascii"),
            domain=domain.encode("ascii"),
            privkey=dkim_private_key,
            include_headers=include_headers,
            canonicalize=(b"relaxed", b"simple"),
        )
        # sign returns the "DKIM-Signature: ..." line with a trailing CRLF;
        # keep only the value.
        signature_header = (
            signature.split(b"\r\n\r\n", 1)[0].split(b"DKIM-Signature:")[1].strip()
        )
        logger.info(
            "Successfully signed message for domain %s with selector %s",
            domain,
            dkim_key.selector,
        )
        return b"DKIM-Signature: " + signature_header
    except DKIMTooManyHeadersError as e:
        logger.warning("Refusing to sign for domain %s: %s", domain, e)
        raise
    except Exception as e:  # pylint: disable=broad-exception-caught
        # Fail closed. The domain HAS an active key, so its DNS advertises a
        # DKIM policy and receivers will treat unsigned mail from it as
        # suspect (quarantined or dropped at a DMARC-enforcing receiver).
        logger.error("Error during DKIM signing for domain %s: %s", domain, e)
        raise DKIMSigningError(
            f"DKIM signing failed for domain {domain} which has an active key"
        ) from e


def _covers_whole_body(dkim_obj: DKIM) -> bool:
    """Tell if the verified signature covers every byte of the body.

    With a body length tag, ``l=``, the signature covers only the first
    bytes of the canonicalized body. Anyone can add unsigned content after
    them, and the signature still passes. A signature with ``l=`` is
    authentic only when ``l=`` is the length of the whole canonicalized
    body.
    """
    fields = dkim_obj.signature_fields
    length = fields.get(b"l")
    if length is None:
        return True
    policy = CanonicalizationPolicy.from_c_value(fields.get(b"c", b"simple/simple"))
    return int(length) == len(policy.canonicalize_body(dkim_obj.body))


def verify_message_dkim(
    raw_mime_message: bytes, require_dnssec: bool = False
) -> str | None:
    """Verify the first DKIM signature on a raw MIME message using public DNS.

    Args:
        raw_mime_message: The raw bytes of the MIME message with DKIM signature.
        require_dnssec: Refuse a key whose lookup was not DNSSEC-secure. Only
            meaningful with the ``recursive`` resolver backend; the ``system``
            backend never reports an answer as secure.

    Returns:
        The signing domain (the signature's ``d=`` tag, lowercased) if the DKIM
        signature is valid, otherwise ``None``. A valid signature only proves
        that *some* domain signed the message; alignment with From: is the
        caller's job.
    """

    def get_dns_txt(fqdn, **kwargs):  # pylint: disable=unused-argument
        try:
            return dkim_key_record(fqdn, require_dnssec=require_dnssec)
        except DKIMKeyLookupIncomplete:
            return None

    try:
        # Driven through the DKIM object (not the module-level ``verify``) so
        # we can read back the ``d=`` of the signature that validated.
        dkim_obj = DKIM(raw_mime_message)
        if not dkim_obj.verify(dnsfunc=get_dns_txt):
            return None
        if not _covers_whole_body(dkim_obj):
            return None
        signing_domain = dkim_obj.domain
        if not signing_domain:
            return None
        return ascii_lower(signing_domain.decode("ascii", "replace").rstrip("."))

    except DKIMException as e:
        # ``DKIM.verify`` raises for a message, signature or key it cannot
        # make sense of. Inbound that is routine (a list footer breaking the
        # body hash, a malformed signature), so logged and never reported.
        logger.info("DKIM signature did not validate: %s", e)
        return None
    except Exception as e:  # pylint: disable=broad-exception-caught
        # Not DNS (classified in ``dkim_key_record``) and not dkimpy rejecting
        # the message, so this is our own code misbehaving.
        logger.error("Error during DKIM verification: %s", e, exc_info=True)
        capture_exception(e)
        return None


@dataclass(frozen=True)
class DKIMSignatureResult:
    """Outcome of one DKIM-Signature header."""

    domain: str | None
    result: str


def _signature_tags(header_value: bytes) -> dict | None:
    try:
        return parse_tag_value(header_value)
    except Exception:  # pylint: disable=broad-exception-caught
        return None


def _signature_domain(tags: dict | None) -> str | None:
    domain = (tags or {}).get(b"d")
    if not domain:
        return None
    return ascii_lower(domain.decode("ascii", "replace").strip().rstrip(".")) or None


def _unacceptable_signature(tags: dict) -> str | None:
    """Why a signature that may well verify must still not count, if it must not.

    - ``h=`` without From: the signature does not bind the identity DMARC
      aligns on, so it can be replayed under any From (RFC 6376 5.4 makes
      signing From mandatory; dkimpy only enforces it when signing).
    - ``a=rsa-sha1``: RFC 8301 3.1 forbids treating it as valid.
    """
    signed = [h.strip().lower() for h in tags.get(b"h", b"").split(b":") if h.strip()]
    if b"from" not in signed:
        return "h= does not sign From"
    if tags.get(b"a", b"").strip().lower() == b"rsa-sha1":
        return "rsa-sha1 not accepted"
    return None


def verify_dkim_signatures(
    raw_mime_message: bytes,
    max_signatures: int = MAX_DKIM_SIGNATURES,
    from_domain: str | None = None,
) -> list[DKIMSignatureResult]:
    """Verify the DKIM-Signatures of a message, up to ``max_signatures``.

    DMARC passes on *any* aligned passing signature (RFC 7489 4.2), so a
    message signed by both an ESP and the author domain must not be judged on
    the topmost signature alone. With ``from_domain``, only signatures whose
    ``d=`` shares its organizational domain are verified: no other can align,
    even in relaxed mode (RFC 7489 3.1.1). Each costs a key lookup, so
    checking the others would only let them spend the DNS budget before the
    DMARC lookup. Those past the cap are reported ``permerror`` unchecked.

    Results per RFC 8601 2.7.1: ``pass``, ``fail`` (signature or key does not
    verify, including no key published or a key ``untrusted_key_reason``
    refuses), ``policy`` (verifies, but with an RSA key below
    ``MESSAGES_DKIM_VERIFY_MIN_RSA_KEY_SIZE``), ``temperror`` (key lookup did
    not complete) and ``permerror`` (signature header unusable, too costly to
    check, or unacceptable: see ``_unacceptable_signature`` and
    ``_covers_whole_body``; or the message holds a bare CR, see
    ``has_bare_cr``). An empty list means unsigned.
    """
    try:
        dkim_obj = DKIM(raw_mime_message)
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.info("Message could not be parsed for DKIM: %s", e)
        return []

    signatures = [
        value for name, value in dkim_obj.headers if name.lower() == b"dkim-signature"
    ]
    parsed = [_signature_tags(value) for value in signatures]
    candidates = list(range(len(signatures)))
    if from_domain:
        organization = organizational_domain(from_domain)
        candidates = [
            idx
            for idx in candidates
            if (domain := _signature_domain(parsed[idx]))
            and organizational_domain(domain) == organization
        ]
        if len(candidates) < len(signatures):
            logger.info(
                "%d DKIM signature(s) not verified: their domain cannot align with %s",
                len(signatures) - len(candidates),
                from_domain,
            )

    if candidates and has_bare_cr(raw_mime_message):
        logger.info("Message holds a bare CR: no DKIM signature counted")
        return [
            DKIMSignatureResult(_signature_domain(parsed[idx]), DKIM_PERMERROR)
            for idx in candidates
        ]

    results: list[DKIMSignatureResult] = []
    for idx in candidates[:max_signatures]:
        tags = parsed[idx]
        domain = _signature_domain(tags)
        reason = signature_too_costly(signatures[idx], tags)
        if not reason and tags is None:
            reason = "tag list does not parse"
        reason = reason or _unacceptable_signature(tags)
        if reason:
            # Decided without any key lookup.
            logger.info("DKIM signature %d (d=%s) not counted: %s", idx, domain, reason)
            results.append(DKIMSignatureResult(domain, DKIM_PERMERROR))
            continue
        try:
            ok = dkim_obj.verify(idx=idx, dnsfunc=_dkimpy_dnsfunc)
        except DKIMKeyLookupIncomplete:
            results.append(DKIMSignatureResult(domain, DKIM_TEMPERROR))
            continue
        except MessageFormatError as e:
            # The signature header itself does not parse.
            logger.info("DKIM signature %d unusable: %s", idx, e)
            results.append(DKIMSignatureResult(domain, DKIM_PERMERROR))
            continue
        except DKIMException as e:
            # Raised for a signature that does not verify (body hash mismatch,
            # bad key, missing tags): RFC 8601 "fail".
            logger.info("DKIM signature %d (d=%s) did not verify: %s", idx, domain, e)
            results.append(DKIMSignatureResult(domain, DKIM_FAIL))
            continue
        except Exception as e:  # pylint: disable=broad-exception-caught
            # dkimpy raises more than DKIMException on a malformed signature
            # (IndexError when i= equals d=, ValueError on a t= of thousands
            # of digits, binascii.Error on bad base64). Not temperror: a junk
            # signature claiming the From domain would make a forgery
            # undecided. Not reported either: anyone can send one.
            logger.info(
                "DKIM signature %d (d=%s) unusable: %s: %s",
                idx,
                domain,
                type(e).__name__,
                e,
            )
            results.append(DKIMSignatureResult(domain, DKIM_PERMERROR))
            continue
        if ok and not _covers_whole_body(dkim_obj):
            logger.info(
                "DKIM signature %d (d=%s) not counted: l= is not the whole body",
                idx,
                domain,
            )
            results.append(DKIMSignatureResult(domain, DKIM_PERMERROR))
            continue
        min_size = settings.MESSAGES_DKIM_VERIFY_MIN_RSA_KEY_SIZE
        if ok and dkim_obj.ktag == b"rsa" and dkim_obj.keysize < min_size:
            logger.info(
                "DKIM signature %d (d=%s) verifies with a %d-bit RSA key, "
                "below %d bits: policy",
                idx,
                domain,
                dkim_obj.keysize,
                min_size,
            )
            results.append(DKIMSignatureResult(domain, DKIM_POLICY))
            continue
        results.append(DKIMSignatureResult(domain, DKIM_PASS if ok else DKIM_FAIL))
    if len(candidates) > max_signatures:
        logger.info(
            "Message carries %d DKIM signatures to verify; only %d were",
            len(candidates),
            max_signatures,
        )
        if from_domain:
            # Not temperror: junk signatures claiming the From domain would
            # then turn a DMARC fail into undecided. No real sender signs
            # this often.
            results.extend(
                DKIMSignatureResult(_signature_domain(parsed[idx]), DKIM_PERMERROR)
                for idx in candidates[max_signatures:]
            )
    return results


def _dkimpy_dnsfunc(name, **kwargs):  # pylint: disable=unused-argument
    # Short RSA keys are let through to tell a valid signature (``policy``)
    # from a broken one. dkimpy still refuses anything below 1024 bits.
    return dkim_key_record(name, cached=True, allow_short_rsa=True)
