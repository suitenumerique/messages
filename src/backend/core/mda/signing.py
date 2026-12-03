"""Handles DKIM signing and verification of email messages."""

import base64
import logging

import dns.resolver
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from dkim import DKIM
from dkim import sign as dkim_sign
from dkim.canonicalization import CanonicalizationPolicy

from core.enums import DKIMAlgorithmChoices
from core.mda.addresses import ascii_lower

logger = logging.getLogger(__name__)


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

        signature = dkim_sign(
            message=raw_mime_message,
            selector=dkim_key.selector.encode("ascii"),
            domain=domain.encode("ascii"),
            privkey=dkim_private_key,
            include_headers=[
                b"To",
                b"Cc",
                b"From",
                b"Subject",
                b"Message-ID",
                b"Reply-To",
                b"In-Reply-To",
                b"References",
                b"Date",
            ],
            canonicalize=(b"relaxed", b"simple"),
        )
        # dkim_sign returns the full message including the signature header,
        # we only want the header itself.
        signature_header = (
            signature.split(b"\r\n\r\n", 1)[0].split(b"DKIM-Signature:")[1].strip()
        )
        logger.info(
            "Successfully signed message for domain %s with selector %s",
            domain,
            dkim_key.selector,
        )
        return b"DKIM-Signature: " + signature_header
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("Error during DKIM signing for domain %s: %s", domain, e)
        return None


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


def verify_message_dkim(raw_mime_message: bytes) -> str | None:
    """Verify a DKIM signature on a raw MIME message using public DNS.

    This verifies that the DKIM signature will pass validation when the receiving
    server checks it via DNS, ensuring the signature is valid and the DNS records
    are correctly configured.

    Args:
        raw_mime_message: The raw bytes of the MIME message with DKIM signature.

    Returns:
        The signing domain (the signature's ``d=`` tag, lowercased) if the DKIM
        signature is valid, otherwise ``None``. Returning the domain rather than
        a bare bool lets callers enforce identifier alignment against the From:
        header — a valid signature only proves that *some* domain signed the
        message, not that the visible From: address is authentic (that is
        DMARC's job). Callers that only care whether *any* valid signature
        exists can treat the result as truthy/falsy.
    """
    try:
        # Create a DNS function that performs actual DNS lookups
        def get_dns_txt(fqdn, **kwargs):
            # Convert FQDN to string if it's bytes
            fqdn_str = fqdn.decode("ascii") if isinstance(fqdn, bytes) else fqdn
            # Remove trailing dot if present
            if fqdn_str.endswith("."):
                fqdn_str = fqdn_str[:-1]

            try:
                # Query DNS for TXT records
                answers = dns.resolver.resolve(fqdn_str, "TXT", lifetime=10)
                # Combine all TXT record strings (TXT records can be split across multiple strings)
                txt_values = []
                for answer in answers:
                    # answer.strings is a list of bytes, join them
                    txt_value = b"".join(answer.strings)
                    txt_values.append(txt_value)

                # Return the first TXT record value (DKIM should only have one)
                if txt_values:
                    return txt_values[0]
            except (
                dns.resolver.NXDOMAIN,
                dns.resolver.NoAnswer,
                dns.resolver.NoNameservers,
            ):
                # Domain or record doesn't exist
                logger.warning("DNS lookup error for %s", fqdn_str)
                return None
            except dns.resolver.Timeout:
                logger.warning("DNS timeout while looking up DKIM record: %s", fqdn_str)
                return None

            return None

        # Verify the DKIM signature using public DNS. We drive the DKIM object
        # directly (rather than the module-level ``verify`` helper) so we can
        # read back the ``d=`` domain of the signature that validated: ``verify``
        # records it on ``self.domain``.
        dkim_obj = DKIM(raw_mime_message)
        if not dkim_obj.verify(dnsfunc=get_dns_txt):
            return None
        if not _covers_whole_body(dkim_obj):
            return None
        signing_domain = dkim_obj.domain
        if not signing_domain:
            return None
        return ascii_lower(signing_domain.decode("ascii", "replace").rstrip("."))

    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("Error during DKIM verification: %s", e, exc_info=True)
        return None
