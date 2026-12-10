"""Handles outbound email delivery logic: composing and sending messages."""
# pylint: disable=broad-exception-caught, too-many-lines

import datetime
import json
import logging
from typing import Any, Optional

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
from django.utils import timezone

import rest_framework as drf
from jmap_email import (
    ComposeError,
    compose_email,
    find_header,
    first_address_email,
    parse_email,
    sent_at_to_datetime,
)

from core import models
from core.enums import InboundOrigin, MessageDeliveryStatusChoices
from core.mda.addresses import (
    address_domain,
    envelope_address,
    normalize_address,
    normalize_domain,
)
from core.mda.inbound import check_local_recipient, deliver_inbound_message
from core.mda.inline_images import (
    extract_inline_images_html,
    extract_inline_images_text,
)
from core.mda.outbound_direct import send_message_via_mx
from core.mda.replies import is_forward_subject, make_forward, make_reply
from core.mda.signing import (
    DKIMSigningError,
    DKIMTooManyHeadersError,
    sign_message_dkim,
    verify_message_dkim,
)
from core.mda.smtp import send_smtp_mail
from core.mda.utils import compose_options_for, current_sent_at
from core.services.blob_gc import schedule_for_gc
from core.services.dns.check import check_spf_status
from core.services.ssrf import (
    SSRFResolutionError,
    SSRFValidationError,
    validate_hostname,
)
from core.services.throttle import check_and_increment_throttle
from core.utils import ThreadStatsUpdateDeferrer

logger = logging.getLogger(__name__)

RETRY_INTERVALS = [
    datetime.timedelta(minutes=15),
    datetime.timedelta(minutes=30),
    datetime.timedelta(minutes=45),
    datetime.timedelta(minutes=60),
    datetime.timedelta(hours=2),
    datetime.timedelta(hours=4),
    datetime.timedelta(hours=8),
    datetime.timedelta(hours=12),
    datetime.timedelta(hours=18),
    datetime.timedelta(hours=24),
    datetime.timedelta(hours=36),
    datetime.timedelta(hours=48),
]


def validate_mime_size(mime_size: int, message_id: str) -> None:
    """Raise a ValidationError if *mime_size* exceeds the outgoing MIME limit."""
    max_total_size = settings.MAX_OUTGOING_BODY_SIZE + (
        settings.MAX_OUTGOING_ATTACHMENT_SIZE * 1.4
    )
    if mime_size > max_total_size:
        mime_mb = mime_size / (1024 * 1024)
        max_mb = max_total_size / (1024 * 1024)

        logger.error(
            "MIME for message %s exceeds size limit: %d bytes (%.1f MB) > %d bytes (%.0f MB)",
            message_id,
            mime_size,
            mime_mb,
            max_total_size,
            max_mb,
        )

        raise drf.exceptions.ValidationError(
            {
                "message": (
                    "The email (%(mime_size)s MB) exceeds the maximum allowed "
                    "size of %(max_size)s MB."
                )
                % {
                    "mime_size": f"{mime_mb:.1f}",
                    "max_size": f"{max_mb:.0f}",
                }
            }
        )


def _dkim_signing_validation_error(
    message, exc: DKIMSigningError
) -> drf.exceptions.ValidationError:
    """The 400 both send paths raise when an active DKIM key could not sign."""
    if isinstance(exc, DKIMTooManyHeadersError):
        return drf.exceptions.ValidationError(
            {"message": "This message has too many header fields to be signed."}
        )
    logger.exception("DKIM signing failed for message %s", message.id)
    return drf.exceptions.ValidationError(
        {
            "message": (
                "This domain has a DKIM key that could not be used to sign "
                "the message. Sending unsigned would fail DMARC at the "
                "recipient, so the message was not sent."
            )
        }
    )


def validate_attachments_size(total_size: int, message_id: str) -> None:
    """Raise a ValidationError if *total_size* exceeds the outgoing limit."""
    if total_size > settings.MAX_OUTGOING_ATTACHMENT_SIZE:
        max_mb = settings.MAX_OUTGOING_ATTACHMENT_SIZE / (1024 * 1024)

        logger.error(
            "Total attachment size for message %s exceeds configured limit of %d bytes (%.0f MB)",
            message_id,
            settings.MAX_OUTGOING_ATTACHMENT_SIZE,
            max_mb,
        )

        raise drf.exceptions.ValidationError(
            {
                "message": (
                    f"Total attachment size exceeds the {max_mb:.0f} MB limit. "
                    "Please remove or reduce attachments."
                )
            }
        )


# When a message has no To recipient, emit a "To:" header using empty-group
# syntax (RFC 4356 §3). A missing To header is a common anti-spam negative
# signal (and resembles a DKIM-replay shape), so this keeps such sends —
# typically Bcc-only — looking legitimate without disclosing anyone.
UNDISCLOSED_RECIPIENTS_TO_HEADER = b"To: undisclosed-recipients:;"


def build_xmailer_value() -> str:
    """Return the X-Mailer header value: product name plus running release.

    A present X-Mailer is a small positive deliverability signal (its absence
    reads as bulk/templated mail to some filters, e.g. iCloud). Like other MUAs
    (e.g. Open-Xchange's "Open-Xchange Mailer vX.Y.Z-RevN"), this identifies the
    software, not the deployment — so the product name is fixed and the running
    release appended when available.
    """
    if settings.RELEASE != "NA":
        return f"{settings.MDA_HEADER_XMAILER} {settings.RELEASE}"
    return settings.MDA_HEADER_XMAILER


def sender_domain_is_aligned(message, mailbox) -> bool:
    """Whether the From domain matches the domain DKIM will sign with.

    DMARC checks the From domain against the signature's ``d=``, which comes
    from ``mailbox.domain.name``, so a From on another domain goes out
    misaligned and fails DMARC at every enforcing receiver.

    Compares domains, not owning mailboxes: ``Contact.mailbox`` is the address
    book a contact lives in, not the identity it represents, and two mailboxes
    on one MailDomain align while owning different contacts.

    A message with no sender, or no address on either side, has nothing to
    misalign and is reported aligned.
    """
    if message.sender_id is None:
        return True
    sender = message.sender
    signing_domain = mailbox.domain.name
    if not sender.email or not signing_domain:
        return True
    return normalize_domain(address_domain(sender.email)) == normalize_domain(
        signing_domain
    )


def enforce_sender_domain_alignment(message, mailbox) -> None:
    """Refuse to send a message whose From cannot align with its signature.

    A safety net: no current path reaches it with a misaligned sender. The
    composed path has already made From the sending mailbox
    (``_realign_sender_with_sending_mailbox``), and the raw MIME submit
    endpoint refuses any From but the mailbox itself.

    Gated on ``MESSAGES_DKIM_VERIFY_OUTGOING`` ("our outgoing mail must
    authenticate"): alignment is the same question as re-verifying the
    signature, asked earlier. Without the setting this only logs.
    """
    if sender_domain_is_aligned(message, mailbox):
        return
    sender_domain = normalize_domain(address_domain(message.sender.email))
    signing_domain = normalize_domain(mailbox.domain.name)
    logger.error(
        "Refusing to send message %s: From domain %s but DKIM d=%s (mailbox %s)",
        message.id,
        sender_domain,
        signing_domain,
        mailbox.id,
    )
    if not settings.MESSAGES_DKIM_VERIFY_OUTGOING:
        return
    raise drf.exceptions.ValidationError(
        {
            "message": (
                f"This message says it is from {sender_domain} but would be "
                f"signed for {signing_domain}, so it would fail DMARC at the "
                "recipient. Send it from a mailbox on the From domain."
            )
        }
    )


def _realign_sender_with_sending_mailbox(message, mailbox_sender) -> None:
    """Make the From the mailbox actually sending, so the signature aligns.

    A draft carries the contact of the mailbox it was composed in, while the
    sending mailbox is chosen at send time (``senderId``) and may be another
    one the user can send from on the same thread. The sending mailbox wins,
    on the same domain too: drafting only needs an edit role, so keeping the
    draft's From would let an editor send as a mailbox they may not send as.
    Only the composed path may do this: a raw MIME submission carries a From
    we were not asked to write.
    """
    if message.sender_id is not None and normalize_address(
        message.sender.email or ""
    ) == normalize_address(str(mailbox_sender)):
        return
    sender_contact, _created = models.Contact.objects.get_or_create(
        email=str(mailbox_sender),
        mailbox=mailbox_sender,
        defaults={
            "name": mailbox_sender.contact.name if mailbox_sender.contact else ""
        },
    )
    logger.info(
        "Message %s sent from mailbox %s: From set to %s",
        message.id,
        mailbox_sender.id,
        sender_contact.email,
    )
    message.sender = sender_contact
    message.save(update_fields=["sender"])


def _quote_sent_at(claimed, stored: datetime.datetime) -> datetime.datetime:
    """The date to show in the quote header of a reply to a message.

    The sender's own ``Date:`` when it is the instant we stored, which keeps
    their offset as mail clients show it. Otherwise the stored ``sent_at``,
    which is in range and not after delivery: a forged future or unreadable
    ``Date:`` is not quoted.
    """
    parsed = sent_at_to_datetime(claimed)
    return parsed if parsed is not None and parsed == stored else stored


def compose_and_sign_mime(
    message: models.Message,
    mailbox: models.Mailbox,
    text_body: str,
    html_body: str,
    attachments: list | None = None,
    prepend_headers: list | None = None,
    signature: Optional[models.MessageTemplate] = None,
    user: Optional[models.User] = None,
) -> bytes:
    """Compose and DKIM-sign an outbound email; return the raw MIME bytes.

    Pure-Python work — no DB writes, no Blob INSERT — so callers can run
    this outside any surrounding ``transaction.atomic`` block. The
    Message instance is mutated in memory (``mime_id``,
    ``has_attachments``) but not saved here; the caller persists.

    The signature is inserted between the new content and the quoted
    original so recipients see it in the expected position.
    """
    # 0. From comes from ``message.sender``, the signature from
    #    ``mailbox.domain``: refuse a pair that cannot align.
    enforce_sender_domain_alignment(message, mailbox)

    # 1. Append signature (before quoting so it sits between reply and quote)
    text_body, html_body, inline_attachments = (
        append_signature_and_extract_inline_images(
            text_body,
            html_body,
            signature=signature,
            mailbox=mailbox,
            user=user,
            message=message,
        )
    )

    # 2. Embed reply/forward quote
    if message.parent:
        parent_parsed = message.parent.get_parsed_data()
        if parent_parsed and message.parent.sent_at:
            parent_parsed = {
                **parent_parsed,
                "sentAt": _quote_sent_at(
                    parent_parsed.get("sentAt"), message.parent.sent_at
                ),
            }
        if parent_parsed:
            if is_forward_subject(message.subject):
                nested_data = make_forward(
                    original_message=parent_parsed,
                    body_text=text_body,
                    body_html=html_body,
                    include_original=True,
                )
            else:
                nested_data = make_reply(
                    original_message=parent_parsed,
                    body_text=text_body,
                    body_html=html_body,
                    include_original=True,
                )
            if nested_data.get("textBody"):
                text_body = nested_data["textBody"][0]["content"]
            if nested_data.get("htmlBody"):
                html_body = nested_data["htmlBody"][0]["content"]

    # 3. Merge inline attachments from signature with caller-provided attachments
    all_attachments = list(attachments or [])
    caller_size = sum(a.get("size", 0) for a in all_attachments)
    for img in inline_attachments:
        caller_size += img["size"]
        all_attachments.append(img)
        validate_attachments_size(caller_size, message.id)

    # 4. Compose MIME
    message.mime_id = message.generate_mime_id()

    recipients_by_type = {
        kind: [{"name": c.name, "email": c.email} for c in contacts]
        for kind, contacts in message.get_all_recipient_contacts().items()
    }

    mime_data = {
        "from": [{"name": message.sender.name, "email": message.sender.email}],
        "sentAt": current_sent_at(),
        "to": recipients_by_type.get(models.MessageRecipientTypeChoices.TO, []),
        "cc": recipients_by_type.get(models.MessageRecipientTypeChoices.CC, []),
        "subject": message.subject,
        "textBody": [{"content": text_body}] if text_body else [],
        "htmlBody": [{"content": html_body}] if html_body else [],
        "messageId": [message.mime_id] if message.mime_id else None,
    }

    # Advertise the sending application via X-Mailer (see build_xmailer_value).
    mime_data["headers"] = [{"name": "X-Mailer", "value": build_xmailer_value()}]

    if all_attachments:
        mime_data["attachments"] = all_attachments
    message.has_attachments = bool(all_attachments)

    # Bcc is excluded on purpose: it never reaches the header block, so an
    # EAI Bcc recipient constrains only its own SMTP transaction rather than
    # forcing 8-bit headers on every hop of the message.
    raw_mime = compose_email(
        mime_data,
        in_reply_to=message.parent.mime_id if message.parent else None,
        prepend_headers=prepend_headers,
        options=compose_options_for(
            [
                entry["email"]
                for field in ("from", "to", "cc")
                for entry in mime_data[field]
            ]
        ),
    )

    # Bcc/Cc-only send: the composed MIME has no To header. Add the empty-group
    # placeholder before signing so it is covered by DKIM.
    if not mime_data["to"]:
        raw_mime = UNDISCLOSED_RECIPIENTS_TO_HEADER + b"\r\n" + raw_mime

    dkim_header = sign_message_dkim(raw_mime, mailbox.domain)
    if dkim_header:
        raw_mime = dkim_header + b"\r\n" + raw_mime

    return raw_mime


def append_signature_and_extract_inline_images(
    text_body: str,
    html_body: str,
    signature: Optional[models.MessageTemplate] = None,
    mailbox: Optional[models.Mailbox] = None,
    user: Optional[models.User] = None,
    message: Optional[models.Message] = None,
) -> tuple[str, str, list]:
    """Append signature to bodies and extract base64 images as inline CID attachments.

    Returns (text_body, html_body, inline_attachments).
    """
    if signature:
        try:
            rendered = signature.render_template(
                mailbox=mailbox, user=user, message=message
            )
            if rendered:
                text_body = (
                    text_body + "\n" + rendered["text_body"]
                    if text_body
                    else rendered["text_body"]
                )
                html_body = (
                    html_body + rendered["html_body"]
                    if html_body
                    else rendered["html_body"]
                )
        except Exception as e:
            logger.error(
                "Failed to render signature %s: %s",
                signature.id,
                e,
            )

    known_images: dict[str, str] = {}
    raw_images = []

    if text_body:
        text_body, text_images = extract_inline_images_text(
            text_body, known_images=known_images
        )
        raw_images.extend(text_images)

    if html_body:
        html_body, html_images = extract_inline_images_html(
            html_body, known_images=known_images
        )
        raw_images.extend(html_images)

    # ``extract_inline_images_*`` already returns the JMAP / composer
    # attachment shape (``type`` key, etc.). Set ``disposition="inline"``
    # on each entry so the composer wraps in ``multipart/related`` and
    # emits the ``cid`` Content-ID header.
    inline_attachments = [{**img, "disposition": "inline"} for img in raw_images]

    return text_body, html_body, inline_attachments


def prepare_outbound_message(
    mailbox_sender: models.Mailbox,
    message: models.Message,
    text_body: str,
    html_body: str,
    user: Optional[models.User] = None,
    raw_mime: Optional[bytes] = None,
) -> bool:
    """Prepare a Message for outbound delivery: compose (or accept raw) MIME,
    sign with DKIM, create a blob, and mark the message as non-draft.

    When ``raw_mime`` is provided (e.g. from a raw MIME submission),
    the MIME composition step is skipped and the raw bytes are used directly.
    Validation, throttling, DKIM signing, and blob creation still apply.

    This part is called synchronously from the API view.
    """

    # Enforce per-message recipient limit (to + cc + bcc)
    recipient_count = message.recipients.count()
    max_recipients = settings.MAX_RECIPIENTS_PER_MESSAGE
    if recipient_count > max_recipients:
        raise drf.exceptions.ValidationError(
            {
                "message": (
                    "Too many recipients: %(count)s (maximum is %(max)s). "
                    "Please reduce the number of recipients before sending."
                )
                % {"count": recipient_count, "max": max_recipients}
            }
        )

    # Throttle external recipients per mailbox/maildomain
    # ThrottleLimitExceeded propagates to the DRF exception handler (HTTP 429)
    check_and_increment_throttle(
        mailbox=mailbox_sender,
        maildomain=mailbox_sender.domain,
        message=message,
    )

    if raw_mime is not None:
        # Raw MIME path: caller already has the body. Sign first
        # (CPU work, outside any DB transaction), then take a tight
        # atomic for just the Blob INSERT + FK-establishing save —
        # this keeps the per-sha advisory lock taken inside
        # ``create_blob`` held for ms, not for the duration of DKIM.
        # Caller-supplied MIME may also lack a To header (e.g. Bcc-only); add
        # the placeholder before signing. ``parse_email`` returns None on
        # unparseable input (already rejected upstream by the submit view).
        parsed = parse_email(raw_mime)
        if parsed is not None:
            if not find_header(parsed, "to"):
                raw_mime = UNDISCLOSED_RECIPIENTS_TO_HEADER + b"\r\n" + raw_mime
            # Mirror the composed-body path: advertise the sending application
            # via X-Mailer so raw submissions get the same deliverability
            # signal. Prepend before signing so it's covered by DKIM, but keep a
            # caller-supplied X-Mailer instead of duplicating the header.
            if not find_header(parsed, "x-mailer"):
                raw_mime = (
                    f"X-Mailer: {build_xmailer_value()}".encode() + b"\r\n" + raw_mime
                )
        # Refused rather than realigned: we did not write this From.
        enforce_sender_domain_alignment(message, mailbox_sender)
        try:
            signed_mime = _sign_mime(mailbox_sender, raw_mime)
        except DKIMSigningError as exc:
            raise _dkim_signing_validation_error(message, exc) from exc
        validate_mime_size(len(signed_mime), message.id)
        message.sender_user = user
        with transaction.atomic():
            message.blob = models.Blob.objects.create_blob(
                content=signed_mime, content_type="message/rfc822"
            )
            _finalize_sent_message(mailbox_sender, message)
        return True

    # --- Web/API path: compose MIME from text/html body --- #

    # Before anything reads ``message.sender``: the mailbox chosen at send
    # time signs, so it is the one the From must name.
    _realign_sender_with_sending_mailbox(message, mailbox_sender)

    # TODO: Fetch MIME IDs of "references" from the thread
    # references = message.thread.messages.exclude(id=message.id).order_by("-created_at").all()

    # Insert the validated signature
    validated_signature = mailbox_sender.get_validated_signature(
        message.signature.id if message.signature else None
    )
    if message.signature != validated_signature:
        message.signature = validated_signature
        message.save(update_fields=["signature"])

    # Add attachments if present and ensure they don't exceed the limit
    attachments = []
    total_attachment_size = 0

    if message.attachments.exists():
        for attachment in message.attachments.select_related("blob").all():
            # Get the blob data
            blob = attachment.blob
            total_attachment_size += blob.size

            # Add the attachment to the MIME data
            # Use inline disposition if attachment has a Content-ID (for inline images)
            attachments.append(
                {
                    "content": blob.get_content(),  # Decompressed binary content
                    "type": blob.content_type,  # MIME type
                    "name": attachment.name,  # Original filename
                    "disposition": "inline" if attachment.cid else "attachment",
                    "cid": attachment.cid,  # Content-ID for inline images
                    "size": blob.size,  # Size in bytes
                }
            )
            validate_attachments_size(total_attachment_size, message.id)

    # Compose + DKIM-sign outside any DB transaction so the per-sha
    # advisory lock taken inside ``create_blob`` isn't held while we
    # do CPU-bound MIME assembly + RSA signing. Validate size before
    # the blob INSERT so an oversize message never creates an orphan
    # row that the GC sweep would have to collect.
    try:
        signed_mime = compose_and_sign_mime(
            message,
            mailbox_sender,
            text_body,
            html_body,
            attachments=attachments or None,
            signature=message.signature,
            user=user,
        )
        validate_mime_size(len(signed_mime), message.id)

        draft_blob_id = message.draft_blob_id
        message.sender_user = user
        with transaction.atomic():
            message.blob = models.Blob.objects.create_blob(
                content=signed_mime, content_type="message/rfc822"
            )
            # ``has_attachments`` is set by ``compose_and_sign_mime``
            # (includes inline signature images), so we do not
            # overwrite it here.
            _finalize_sent_message(
                mailbox_sender,
                message,
                extra_update_fields=("mime_id", "has_attachments"),
            )

            # Drop draft body + attachment-row references now that
            # the message has been finalized; the GC sweep will
            # collect any orphan blobs.
            if draft_blob_id:
                message.draft_blob = None
                message.save(update_fields=["draft_blob"])
                schedule_for_gc(draft_blob_id)
            # Each Attachment is owned 1:1 by this Message via FK;
            # bulk-delete them. The post_delete signal fires for
            # each row and schedules its blob_id for the GC sweep.
            message.attachments.all().delete()
    except drf.exceptions.ValidationError:
        raise
    except DKIMSigningError as exc:
        # Ahead of the broad handler below, which would hide it as a generic
        # compose failure.
        raise _dkim_signing_validation_error(message, exc) from exc
    except ComposeError:
        # A draft the composer refuses (unrepresentable address,
        # undecodable attachment) is the caller's to turn into a 4xx —
        # swallowing it into ``False`` would surface as a 500. Re-raising
        # before the broad handler also keeps the raw addr-spec embedded
        # in the exception message out of logger.exception/Sentry.
        raise
    except Exception:
        logger.exception("Failed to compose MIME for message %s", message.id)
        return False

    return True


def _sign_mime(mailbox_sender: models.Mailbox, raw_mime: bytes) -> bytes:
    """DKIM-sign raw MIME bytes and return the signed bytes.

    Pure-Python; no DB writes. Run outside ``transaction.atomic`` so
    the RSA signing isn't done with the per-sha advisory lock held.
    """
    dkim_signature_header: Optional[bytes] = sign_message_dkim(
        raw_mime_message=raw_mime, maildomain=mailbox_sender.domain
    )
    if dkim_signature_header:
        return dkim_signature_header + b"\r\n" + raw_mime
    return raw_mime


def _finalize_sent_message(
    mailbox_sender: models.Mailbox,
    message: models.Message,
    extra_update_fields: tuple = (),
) -> None:
    """Finalize an outbound message once its blob is attached: clear draft
    state, stamp timestamps, save, mark the thread as read for the sender,
    and refresh thread stats."""
    message.is_draft = False
    message.draft_blob = None
    message.created_at = timezone.now()
    message.updated_at = timezone.now()

    update_fields = [
        "updated_at",
        "blob",
        "is_draft",
        "sender_user",
        "draft_blob",
        "created_at",
        *extra_update_fields,
    ]
    message.save(update_fields=update_fields)

    models.ThreadAccess.objects.filter(
        thread=message.thread,
        mailbox=mailbox_sender,
    ).update(read_at=message.created_at)

    # Writing to a hidden contact shows it is wanted again. A bulk update skips
    # save(), and with it the `auto_now` of `updated_at`.
    models.Contact.objects.filter(messages__message=message, is_suggested=False).update(
        is_suggested=True, updated_at=timezone.now()
    )

    message.thread.update_stats(source_message=message)


def _save_recipient_status(
    recipient: models.MessageRecipient, update_fields: list
) -> None:
    """Persist a recipient's delivery outcome, tolerating concurrent deletion.

    The row can vanish while the worker is on the wire (a draft rewrite
    racing the send used to do this); losing one status write must not
    crash the whole delivery. A plain ``save`` is kept — not a queryset
    UPDATE — so the post_save signals (thread stats, search reindex)
    still fire on success. The savepoint keeps the surrounding
    transaction usable when the row is gone (a 0-row UPDATE marks the
    atomic block for rollback), and ``ValidationError`` covers the
    variant where a concurrent rewrite already recreated an identical
    row (``validate_unique`` collision on the stale instance).

    Only the vanished-row case is absorbed. If the row still exists, the
    write failed for another reason (deadlock, statement timeout, dropped
    connection). It is tried once more, since a delivered recipient left at
    a NULL status is handed to ``retry_messages_task``, which re-enters
    ``send_message`` and delivers the same email a second time. A second
    failure is re-raised, for the caller to log as an error.
    """
    try:
        with transaction.atomic():
            recipient.save(update_fields=update_fields)
    except (DatabaseError, ValidationError):
        if models.MessageRecipient.objects.filter(pk=recipient.pk).exists():
            try:
                with transaction.atomic():
                    recipient.save(update_fields=update_fields)
                return
            except (DatabaseError, ValidationError):
                pass
            logger.error(
                "Failed to persist status %s of recipient row %s of message %s",
                recipient.delivery_status,
                recipient.pk,
                recipient.message_id,
            )
            raise
        logger.warning(
            "Recipient row %s of message %s vanished during delivery; "
            "status %s not recorded",
            recipient.pk,
            recipient.message_id,
            recipient.delivery_status,
        )


def send_message(message: models.Message, force_mta_out: bool = False):
    """Send an existing Message, internally or externally.

    This part is called asynchronously from the celery worker.
    """

    # Refuse to send messages that are draft, not senders, or flagged spam.
    # The spam guard is defence-in-depth: any code path that mints an
    # is_sender=True message on a spam-flagged record (today none, but the
    # invariant must hold for future paths) cannot exfiltrate it via the
    # outbound pipeline.
    if message.is_draft:
        raise ValueError("Cannot send a draft message")
    if not message.is_sender:
        raise ValueError("Cannot send a message we are not sender of")
    if message.is_spam:
        raise ValueError("Cannot send a message flagged as spam")

    # Create a unique lock key for this message to prevent double sends
    lock_key = f"send_message_lock:{message.id}"
    lock_timeout = 1800  # 30 minutes timeout for the lock

    # Try to acquire the lock
    if not cache.add(lock_key, "locked", lock_timeout):
        logger.warning(
            "Message %s is already being sent by another worker, skipping duplicate send",
            message.id,
        )
        return

    try:
        # Use context manager to batch thread stats updates for all delivery status changes
        with ThreadStatsUpdateDeferrer.defer():
            blob_content = message.blob.get_content()
            parsed_email = parse_email(blob_content)
            if parsed_email is None:
                logger.error("Failed to parse email for message %s", message.id)
                # Mark all recipients as failed
                for recipient in message.recipients.all():
                    recipient.delivery_status = MessageDeliveryStatusChoices.FAILED
                    recipient.delivery_message = "Internal error: failed to parse email"
                    _save_recipient_status(
                        recipient, ["delivery_status", "delivery_message"]
                    )
                return

            if first_address_email(parsed_email.get("from")) != message.sender.email:
                raise ValueError("Mailbox email does not match the raw message sender")

            # The first attempt only: a retry must not move the date shown
            # as sent, nor restart the manual retry age limit.
            if message.sent_at is None:
                message.sent_at = timezone.now()
                message.save(update_fields=["sent_at"])

            # Include all recipients in the envelope that have not been delivered yet, including BCC
            envelope_to = {
                recipient.contact.email: recipient
                for recipient in message.recipients.select_related("contact").all()
                if recipient.delivery_status
                in {
                    None,
                    MessageDeliveryStatusChoices.RETRY,
                }
                and (recipient.retry_at is None or recipient.retry_at <= timezone.now())
            }

            def _mark_delivered(
                recipient_email: str,
                delivered: bool,
                internal: bool,
                error: Optional[str] = None,
                retry: Optional[bool] = False,
                smtp_host: Optional[str] = None,
                proxy_host: Optional[str] = None,
            ) -> None:
                status = "delivered" if delivered else "failed"
                relay = smtp_host if not internal else "internal"

                logger.info(
                    (
                        "module=core.mda.outbound.send_message "
                        "message_id=%s to=%s from=%s "
                        "relay=%s socks=%s status=%s error=%s"
                    ),
                    message.id,
                    recipient_email,
                    message.sender.email,
                    relay,
                    proxy_host or "nil",
                    status,
                    json.dumps(error or "nil"),
                )
                recipient = envelope_to[recipient_email]
                if delivered:
                    # TODO also update message.updated_at?
                    recipient.delivered_at = timezone.now()
                    recipient.delivery_message = None
                    # Same-instance delivery gets its own SENT_INTERNAL
                    # status, distinct from external SENT_EXTERNAL, so the
                    # internal/external split stays visible in the data and
                    # metrics. Both render as "delivered" to the user.
                    #
                    # FOOTGUN: SENT_INTERNAL is a second "delivered"-class
                    # status alongside SENT_EXTERNAL. Any "did it send?" check
                    # written as ``== SENT_EXTERNAL`` / ``!= SENT_EXTERNAL``
                    # must also accept SENT_INTERNAL or it silently mishandles
                    # internal mail (see the note on
                    # ``MessageDeliveryStatusChoices`` and the
                    # ``force_mta_out`` guard in ``mda/selfcheck.py``).
                    recipient.delivery_status = (
                        MessageDeliveryStatusChoices.SENT_INTERNAL
                        if internal
                        else MessageDeliveryStatusChoices.SENT_EXTERNAL
                    )
                    status_fields = [
                        "delivered_at",
                        "delivery_message",
                        "delivery_status",
                    ]
                elif retry and recipient.retry_count < len(RETRY_INTERVALS):
                    recipient.retry_at = (
                        timezone.now() + RETRY_INTERVALS[recipient.retry_count]
                    )
                    recipient.retry_count += 1
                    recipient.delivery_status = MessageDeliveryStatusChoices.RETRY
                    recipient.delivery_message = error
                    status_fields = [
                        "retry_at",
                        "retry_count",
                        "delivery_status",
                        "delivery_message",
                    ]
                else:
                    recipient.delivery_status = MessageDeliveryStatusChoices.FAILED
                    recipient.delivery_message = error
                    status_fields = ["delivery_status", "delivery_message"]

                _save_recipient_status(recipient, status_fields)

            external_recipients = set()
            for recipient_email in envelope_to:
                # ``MESSAGES_ALLOW_INTERNAL_DELIVERY=False`` forces local
                # recipients out through the MTA instead of the internal fast
                # path. ``check_local_recipient`` stays first so its
                # create-if-missing side effect is unchanged either way (the
                # mailbox still needs to exist to receive the MTA round-trip).
                if (
                    check_local_recipient(recipient_email, create_if_missing=True)
                    and not force_mta_out
                    and settings.MESSAGES_ALLOW_INTERNAL_DELIVERY
                ):
                    try:
                        # Reference the sender's already-committed blob so
                        # the queue row carries the encrypted bytes, not a
                        # second plaintext copy. ``delivered`` here means
                        # "handed off to the recipient's inbound queue" —
                        # the recipient's webhook outcome plays out on their
                        # side and never feeds back into the sender's status.
                        #
                        # DESIGN TRADEOFF (intentional): the sender's recipient
                        # is marked SENT_INTERNAL on handoff, before the
                        # recipient pipeline actually creates (or DROPs) the
                        # Message. So "delivered" is really "accepted for
                        # delivery" — it can be a white lie if a recipient-side
                        # blocking webhook DROPs the message or creation fails.
                        # We deliberately do NOT add a QUEUED status that later
                        # resolves to SENT_INTERNAL / FAILED, because doing it
                        # honestly needs a cross-mailbox callback we don't have:
                        # the recipient's inbound finalizer would have to reach
                        # back and update THIS sender's MessageRecipient. That
                        # means threading the sender's MessageRecipient id
                        # through InboundMessage (a new nullable FK), new
                        # QUEUED->SENT_INTERNAL/FAILED transitions in the
                        # delivery-status state machine, a frontend "pending"
                        # rendering, and a new metrics label. Same-instance
                        # delivery lands in milliseconds, so the gain is a
                        # sub-second "queued" flicker that only matters in the
                        # rare recipient-DROP/failure case. If that accuracy is
                        # ever needed, build it as a focused follow-up with the
                        # callback above — not as a status flip here.
                        delivered = deliver_inbound_message(
                            recipient_email,
                            parsed_email,
                            blob_content,
                            envelope={
                                "origin": InboundOrigin.INTERNAL,
                                "mail_from": message.sender.email,
                                "rcpt_to": recipient_email,
                            },
                            blob=message.blob,
                        )
                        _mark_delivered(recipient_email, delivered, True)
                    except Exception as e:
                        logger.error(
                            "Failed to deliver internal message to %s: %s",
                            recipient_email,
                            e,
                        )
                        _mark_delivered(recipient_email, False, True, str(e), False)

                else:
                    external_recipients.add(recipient_email)

            if external_recipients:
                # Check SPF include chain if enabled (only for external recipients)
                if settings.MESSAGES_SPF_CHECK_OUTGOING:
                    sender_domain = message.sender.mailbox.domain
                    if not check_spf_status(sender_domain):
                        error_msg = f"SPF check failed for domain {sender_domain.name}"
                        logger.warning(
                            "SPF check failed for message %s (domain: %s), marking recipients for retry",
                            message.id,
                            sender_domain.name,
                        )
                        for recipient_email in external_recipients:
                            _mark_delivered(
                                recipient_email, False, False, error_msg, True
                            )
                        return

                # Verify DKIM signature if enabled (only for external recipients)
                if settings.MESSAGES_DKIM_VERIFY_OUTGOING:
                    sender_domain = message.sender.mailbox.domain

                    # The signature must be ours: a raw MIME submission may
                    # carry another domain's valid one, which aligns nothing.
                    signing_domain = verify_message_dkim(
                        blob_content,
                        require_dnssec=settings.MESSAGES_DKIM_VERIFY_OUTGOING_REQUIRE_DNSSEC,
                    )
                    if signing_domain is None or normalize_domain(
                        signing_domain
                    ) != normalize_domain(sender_domain.name):
                        error_msg = (
                            f"DKIM verification failed for domain {sender_domain.name}"
                        )
                        logger.warning(
                            "DKIM verification failed for message %s (domain: %s, "
                            "valid signature from: %s), marking recipients for retry",
                            message.id,
                            sender_domain.name,
                            signing_domain,
                        )
                        for recipient_email in external_recipients:
                            _mark_delivered(
                                recipient_email, False, False, error_msg, True
                            )
                        return
                    logger.info(
                        "DKIM verification successful for message %s (domain: %s)",
                        message.id,
                        sender_domain.name,
                    )

                statuses = None
                try:
                    statuses = send_outbound_message(
                        external_recipients, message, blob_content
                    )
                except Exception as e:  # pylint: disable=broad-exception-caught
                    logger.error(
                        "Failed to send outbound message: %s", e, exc_info=True
                    )

                if statuses is None:
                    # The send itself failed before the MTA reported anything:
                    # nothing was accepted, retry everyone.
                    for recipient_email in external_recipients:
                        _mark_delivered(
                            recipient_email,
                            False,
                            False,
                            "Internal error while delivering",
                            True,
                        )
                else:
                    # ``statuses`` is the authoritative MTA outcome. Record
                    # each entry independently: one malformed entry must not
                    # abort the others, and above all must not flip a
                    # recipient the MTA already accepted back to RETRY — the
                    # retry task would send the same email a second time.
                    for recipient_email, status in statuses.items():
                        try:
                            _mark_delivered(
                                recipient_email,
                                status["delivered"],
                                False,
                                status.get("error"),
                                status.get("retry", False),
                                status.get("smtp_host"),
                                status.get("proxy_host"),
                            )
                        except Exception:  # pylint: disable=broad-exception-caught
                            logger.exception(
                                "Failed to record delivery status of a "
                                "recipient of message %s",
                                message.id,
                            )
                    # Recipients the MTA never reported on: outcome unknown,
                    # retry them.
                    for recipient_email in external_recipients - set(statuses):
                        _mark_delivered(
                            recipient_email,
                            False,
                            False,
                            "Internal error while delivering",
                            True,
                        )
    finally:
        # Always release the lock when done
        cache.delete(lock_key)


def send_outbound_message(
    recipient_emails: set[str], message: models.Message, mime_data: bytes
) -> dict[str, Any]:
    """Send an existing Message object, direct to MX or via an SMTP relay."""

    return send_outbound_email(
        recipient_emails,
        message.sender.email,
        mime_data,
        message.sender.mailbox.domain.custom_settings or {},
    )


def send_outbound_email(
    recipient_emails: set[str],
    envelope_from: str,
    mime_data: bytes,
    custom_settings: dict[str, Any],
) -> dict[str, Any]:
    """Send an existing email, direct to MX or via an SMTP relay.

    Envelope addresses are converted to their SMTP wire form here (IDNA
    A-label domain, local part untouched) and the returned statuses are
    mapped back to the caller's original strings, which is what the
    ``MessageRecipient`` rows are keyed on.
    """

    mta_out_mode = custom_settings.get("MTA_OUT_MODE") or settings.MTA_OUT_MODE

    # No wire form at all (malformed, or a non-ASCII domain with no IDNA
    # encoding) fails here, before any connection. A non-ASCII local part is
    # not in that category — only the hop's SMTPUTF8 support decides that.
    #
    # One wire form can have several originals (``user@Example.com`` and
    # ``user@example.com`` fold together), so the map back is one-to-many:
    # a recipient left without a status reads as "outcome unknown" upstream
    # and gets the message re-sent.
    wire_addresses: dict[str, list[str]] = {}
    statuses: dict[str, Any] = {}
    for email in recipient_emails:
        wire = envelope_address(email)
        if wire is None:
            statuses[email] = {
                "delivered": False,
                "error": (
                    "This address cannot be used on the wire: it is malformed, "
                    "or its domain has no standard (IDNA) encoding"
                ),
                "retry": False,
            }
        else:
            wire_addresses.setdefault(wire, []).append(email)

    # The sender is one of our own mailboxes, whose domain is already an
    # A-label, but route it through the same conversion so a hand-built
    # ``envelope_from`` (management command, self-check) can't slip through.
    wire_from = envelope_address(envelope_from)
    if wire_from is None:
        # Domain only: this message reaches logger.error(exc_info=True) in
        # send_message, and the local part is PII (same convention as the
        # send_mail command and the widget view).
        raise ValueError(
            f"Sender address has no SMTP wire form, domain "
            f"{address_domain(envelope_from)!r}"
        )

    if not wire_addresses:
        return statuses

    def _to_original(sent_statuses: dict[str, Any]) -> dict[str, Any]:
        """Re-key MTA statuses from wire form back to the caller's strings."""
        for wire, status in sent_statuses.items():
            for original in wire_addresses.get(wire, [wire]):
                statuses[original] = status
        return statuses

    def _fail_all(error: str, retry: bool) -> dict[str, Any]:
        return _to_original(
            {
                wire: {"delivered": False, "error": error, "retry": retry}
                for wire in wire_addresses
            }
        )

    # Use direct MX delivery
    if mta_out_mode == "direct":
        return _to_original(
            send_message_via_mx(wire_from, set(wire_addresses), mime_data)
        )

    if mta_out_mode == "relay":
        domain_relay_host = custom_settings.get("MTA_OUT_RELAY_HOST")
        mta_out_smtp_host = domain_relay_host or settings.MTA_OUT_RELAY_HOST
        mta_out_smtp_username = (
            custom_settings.get("MTA_OUT_RELAY_USERNAME")
            or settings.MTA_OUT_RELAY_USERNAME
        )
        mta_out_smtp_password = (
            custom_settings.get("MTA_OUT_RELAY_PASSWORD")
            or settings.MTA_OUT_RELAY_PASSWORD
        )
        if not mta_out_smtp_host:
            raise ValueError("MTA_OUT_RELAY_HOST is not configured")

        relay_hostname = mta_out_smtp_host.split(":")[0]
        relay_ip = None
        if domain_relay_host:
            # The deployment relay is trusted (often internal, e.g. mta-out).
            # A per-domain relay gets the SSRF check of direct MX delivery and
            # is dialed on the checked IP (no DNS rebinding), IPv4 first.
            try:
                relay_ips = validate_hostname(relay_hostname, allow_ip_literal=True)
            except SSRFResolutionError:
                # DNS may recover: leave it to the retry schedule.
                logger.warning("Unable to resolve per-domain relay %r", relay_hostname)
                return _fail_all(
                    "Unable to resolve the outbound relay of this domain", True
                )
            except SSRFValidationError as exc:
                # A configuration error no retry will fix: fail right away.
                logger.error(
                    "Refusing per-domain relay %r: %s. Add it to "
                    "SSRF_ALLOWED_HOSTS if it is intentionally internal.",
                    relay_hostname,
                    exc,
                )
                return _fail_all(
                    "The outbound relay of this domain is not allowed", False
                )
            relay_ip = next((ip for ip in relay_ips if ":" not in ip), relay_ips[0])

        return _to_original(
            send_smtp_mail(
                smtp_host=relay_hostname,
                smtp_ip=relay_ip,
                smtp_port=int(
                    (mta_out_smtp_host or "").split(":")[1]
                    if ":" in mta_out_smtp_host
                    else 587
                ),
                envelope_from=wire_from,
                recipient_emails=set(wire_addresses),
                message_content=mime_data,
                smtp_username=mta_out_smtp_username,
                smtp_password=mta_out_smtp_password,
                smtp_tls_security_level=settings.MTA_OUT_RELAY_TLS_SECURITY_LEVEL,
            )
        )

    raise ValueError(f"Invalid MTA out mode: {mta_out_mode}")
