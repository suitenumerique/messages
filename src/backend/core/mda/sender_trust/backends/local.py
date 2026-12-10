"""Local sender trust backend, computed from the mailbox's own sent messages."""

from __future__ import annotations

from typing import TYPE_CHECKING

from core import models
from core.mda.addresses import normalize_address, split_address
from core.mda.sender_trust.backends.base import SenderTrust, SenderTrustBackend

if TYPE_CHECKING:
    from core.models import Mailbox


class LocalSenderTrustBackend(SenderTrustBackend):
    """Trust a sender the mailbox has already written to.

    A sent message (not a draft) with the sender among its To/Cc/Bcc
    recipients is the evidence: a spammer can make us *receive* anything,
    but not make the mailbox write to them. A ``Contact`` alone proves
    nothing, since one is created for every inbound sender.

    Recipient contacts belong to the mailbox that sent the message, so
    ``contact__mailbox`` scopes the lookup to what this mailbox sent.

    Writing back to a spammer (an "unsubscribe" or "stop" reply, an answer
    to a phishing mail) is no relationship: a sent message flagged as spam,
    or sitting in a conversation that still holds spam, is ignored. Flagging
    the conversation as spam therefore withdraws the trust it gave.

    An auto-reply is ignored too: nobody wrote it, and it answers whatever
    reached the inbox, undetected spam included.
    """

    def get_sender_trust(self, mailbox: Mailbox, sender_email: str) -> SenderTrust:
        """Trust ``sender_email`` if ``mailbox`` has written to it.

        ``Contact.email`` keeps the form it was typed in (casing, Unicode
        domain), so the canonical forms are compared in Python. The database
        only narrows the candidates: its case-insensitive match also folds
        non-ASCII letters (``ſam`` matches ``sam``), which must grant no trust.
        """
        parts = split_address(sender_email)
        if parts is None:
            return SenderTrust.UNKNOWN
        written_to = (
            models.MessageRecipient.objects.filter(
                contact__mailbox=mailbox,
                contact__email__istartswith=f"{parts[0]}@",
                message__is_sender=True,
                message__is_draft=False,
                message__is_auto_reply=False,
                message__is_spam=False,
                message__thread__is_spam=False,
            )
            .values_list("contact__email", flat=True)
            .distinct()
        )
        has_written_to = any(
            normalize_address(email) == sender_email for email in written_to
        )
        return SenderTrust.TRUSTED if has_written_to else SenderTrust.UNKNOWN
