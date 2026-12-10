"""Tests for the core.mda.inbound module."""

# pylint: disable=too-many-lines

import datetime
import time
from datetime import timedelta
from email.utils import format_datetime
from unittest.mock import patch

from django.db.utils import DataError, InterfaceError, OperationalError
from django.test import override_settings
from django.utils import timezone

import pytest
from jmap_email import parse_email
from kombu.exceptions import OperationalError as BrokerError

from core import enums, factories, models
from core.mda.inbound import DeliveryUnavailable, deliver_inbound_message
from core.mda.inbound_create import (
    _SUBJECT_NOISE_RE,
    _canonicalize_subject,
    _create_message_from_inbound,
    _message_date,
    _record_divergent_rcpt,
    _record_transport_security,
    _sent_at_utc,
    find_thread_for_message,
    sender_may_thread,
)
from core.mda.inbound_tasks import process_inbound_messages_queue_task


class TestCanonicalizeSubject:
    """What two messages must share to be considered the same topic."""

    @pytest.mark.parametrize(
        "subject",
        [
            "Q3 invoice",
            "Re: Q3 invoice",
            "RE:Q3 invoice",  # mobile clients omit the space
            "Re: Re: Fwd: Q3 invoice",
            "AW: Q3 invoice",  # German
            "SV: Q3 invoice",  # Danish / Norwegian / Swedish
            "Antw: Q3 invoice",  # Dutch, four letters
            "Doorst: Q3 invoice",  # Dutch forward, six
            "Odp: Q3 invoice",  # Polish
            "YNT: Q3 invoice",  # Turkish
            "Rép : Q3 invoice",  # French, accented, spaced colon
            "Re[2]: Q3 invoice",  # Lotus / older Outlook
            "Re [2] : Q3 invoice",
            "[dev] Q3 invoice",  # RFC 8621 names [List-Tag]
            "Re: [dev] Q3 invoice",
            "[dev] Re: Q3 invoice",
            "Q3   invoice",  # RFC 8621 compares ignoring white space
            "  Q3 invoice  ",
        ],
    )
    def test_all_spellings_of_one_topic_agree(self, subject):
        assert _canonicalize_subject(subject) == _canonicalize_subject("Q3 invoice")

    def test_case_is_folded_including_accents(self):
        """A subject is prose, not an identity: Unicode folding is wanted."""
        assert _canonicalize_subject("RÉUNION") == _canonicalize_subject("réunion")

    @pytest.mark.parametrize("other", ["Q4 invoice", "Q3 invoices", "invoice Q3", ""])
    def test_different_topics_stay_apart(self, other):
        assert _canonicalize_subject(other) != _canonicalize_subject("Q3 invoice")

    @pytest.mark.parametrize(
        "all_noise", ["Re:", "Re: Re:", "[dev]", "Fwd:", "AW:", "Re: [dev]"]
    )
    def test_never_strips_to_nothing(self, all_noise):
        """RFC 5256 2.1: otherwise every all-prefix subject equals every other,
        and equals a message with no subject at all."""
        assert _canonicalize_subject(all_noise) != ""

    def test_all_noise_subjects_stay_distinct(self):
        canonical = {_canonicalize_subject(s) for s in ("Re:", "[dev]", "Fwd:", "AW:")}
        assert len(canonical) == 4

    def test_pathological_subject_is_cheap(self):
        """A sender-built subject of thousands of prefixes stays linear."""
        start = time.monotonic()
        _canonicalize_subject("a:" * 50_000 + "x")
        assert time.monotonic() - start < 0.5

    def test_noise_pattern_does_not_backtrack_on_spaces(self):
        """A prefix word, then a long run of spaces and no colon."""
        start = time.monotonic()
        assert _SUBJECT_NOISE_RE.match("antw" + " " * 60_000) is None
        assert time.monotonic() - start < 0.5

    @pytest.mark.parametrize("absent", [None, "", "   "])
    def test_an_absent_subject_is_empty_and_matches_only_another(self, absent):
        assert _canonicalize_subject(absent) == ""
        assert _canonicalize_subject(absent) != _canonicalize_subject("Re:")


class TestSenderMayThread:
    """``MESSAGES_THREADING_MIN_SENDER_AUTH`` against ``postmark["auth"]``."""

    @pytest.mark.parametrize(
        ("minimum", "verdict", "allowed"),
        [
            ("forged", "fail", True),
            ("forged", "none", True),
            ("forged", None, True),
            ("unverified", "fail", False),
            ("unverified", "none", True),
            ("unverified", None, True),
            ("verified", "fail", False),
            ("verified", "none", False),
            ("verified", None, True),
            # A weak signature ranks like an unverified sender, never verified.
            ("forged", "weak", True),
            ("unverified", "weak", True),
            ("verified", "weak", False),
        ],
    )
    def test_threshold(self, settings, minimum, verdict, allowed):
        settings.MESSAGES_THREADING_MIN_SENDER_AUTH = minimum
        assert sender_may_thread(verdict) is allowed

    def test_default_refuses_only_forged(self):
        """The shipped default: unverified mail (most unsigned mail) threads."""
        assert sender_may_thread("none") is True
        assert sender_may_thread("fail") is False


class TestRecordDivergentRcpt:
    """``postmark["rcpt_to"]`` is written only when the envelope RCPT diverges
    from the visible MIME To/Cc — the BCC / alias / catch-all signal."""

    def _parsed(self, to=None, cc=None):
        return {"to": to or [], "cc": cc or []}

    def test_rcpt_in_to_not_recorded(self):
        """RCPT present in To → not recorded (happy path)."""
        postmark = {}
        _record_divergent_rcpt(
            postmark,
            "user@example.com",
            self._parsed(to=[{"email": "user@example.com"}]),
        )
        assert "rcpt_to" not in postmark

    def test_rcpt_in_cc_not_recorded(self):
        """RCPT present in Cc (case-insensitively) → not recorded."""
        postmark = {}
        _record_divergent_rcpt(
            postmark,
            "User@Example.com",
            self._parsed(cc=[{"email": "user@example.com"}]),
        )
        assert "rcpt_to" not in postmark

    def test_bcc_recipient_recorded(self):
        """RCPT absent from To/Cc (BCC / alias) → recorded."""
        postmark = {}
        _record_divergent_rcpt(
            postmark,
            "hidden@example.com",
            self._parsed(to=[{"email": "list@example.com"}]),
        )
        assert postmark["rcpt_to"] == "hidden@example.com"

    def test_empty_rcpt_is_noop(self):
        """An empty RCPT is a no-op (nothing to record)."""
        postmark = {}
        _record_divergent_rcpt(postmark, "", self._parsed())
        assert not postmark


class TestRecordTransportSecurity:
    """``postmark["tls"]`` is written only when a message did not arrive over
    modern TLS."""

    @pytest.mark.parametrize(
        ("envelope", "expected"),
        [
            # In clear: the MTA reports an empty version.
            ({"origin": "mta", "tls_version": "", "tls_cipher": ""}, {"tls": "none"}),
            # Encrypted with a deprecated protocol version.
            (
                {"origin": "mta", "tls_version": "TLSv1", "tls_cipher": "AES256-SHA"},
                {"tls": "old"},
            ),
            ({"origin": "mta", "tls_version": "TLSv1.0"}, {"tls": "old"}),
            ({"origin": "mta", "tls_version": "TLSv1.1"}, {"tls": "old"}),
            ({"origin": "mta", "tls_version": "SSLv3"}, {"tls": "old"}),
            # The normal case stores nothing.
            ({"origin": "mta", "tls_version": "TLSv1.2"}, {}),
            ({"origin": "mta", "tls_version": "TLSv1.3"}, {}),
            # Through an MTA that did not say: neither a claim nor silence.
            ({"origin": "mta", "ip": "203.0.113.9"}, {"tls": "unknown"}),
            # Not SMTP at all: no session to qualify, whatever the keys say.
            ({"origin": "widget", "ip": "203.0.113.9"}, {}),
            ({"origin": "widget", "tls_version": ""}, {}),
            ({"tls_version": "TLSv1"}, {}),
            ({"origin": "internal"}, {}),
            ({"origin": "import"}, {}),
            ({}, {}),
        ],
    )
    def test_marker(self, envelope, expected):
        """One marker for clear, one for old TLS, nothing otherwise."""
        postmark = {}
        _record_transport_security(postmark, envelope)
        assert postmark == expected


@pytest.mark.django_db
class TestFindThread:
    """Unit tests for the find_thread_for_message helper."""

    mailbox = None

    @pytest.fixture(autouse=True)
    def setup_mailbox(self):
        """Create a mailbox for testing thread finding."""
        self.mailbox = factories.MailboxFactory()

    @pytest.mark.parametrize(
        "role",
        [
            enums.ThreadAccessRoleChoices.EDITOR,
            enums.ThreadAccessRoleChoices.VIEWER,
        ],
    )
    def test_find_by_references_and_subject(self, role):
        """Thread found via References header and matching normalized subject."""
        initial_mime_id = "original.123@example.com"
        initial_subject = "Original Thread Subject"
        initial_thread = factories.ThreadFactory(subject=initial_subject)
        factories.ThreadAccessFactory(
            mailbox=self.mailbox,
            thread=initial_thread,
            role=role,
        )
        factories.MessageFactory(
            thread=initial_thread, mime_id=initial_mime_id, subject=initial_subject
        )

        # Parsed email data for the incoming reply
        parsed_reply = {
            "subject": f"Re: {initial_subject}",
            "references": ["other.ref@example.com", initial_mime_id],
            "from": [{"email": "replier@a.com"}],
        }

        found_thread = find_thread_for_message(parsed_reply, self.mailbox)
        assert found_thread == initial_thread

    @pytest.mark.parametrize(
        "role",
        [
            enums.ThreadAccessRoleChoices.EDITOR,
            enums.ThreadAccessRoleChoices.VIEWER,
        ],
    )
    def test_find_by_in_reply_to_and_subject(self, role):
        """Thread found via In-Reply-To header and matching normalized subject."""
        initial_subject = "Another Subject"
        initial_mime_id = "original.456@example.com"
        initial_thread = factories.ThreadFactory(subject=initial_subject)
        factories.ThreadAccessFactory(
            mailbox=self.mailbox,
            thread=initial_thread,
            role=role,
        )
        factories.MessageFactory(
            thread=initial_thread, mime_id=initial_mime_id, subject=initial_subject
        )

        parsed_reply = {
            "subject": f"Fwd: {initial_subject}",  # Different prefix, should still match
            "inReplyTo": [initial_mime_id],
            "from": [{"email": "replier@a.com"}],
        }

        found_thread = find_thread_for_message(parsed_reply, self.mailbox)
        assert found_thread == initial_thread

    @pytest.mark.parametrize(
        "role",
        [
            enums.ThreadAccessRoleChoices.EDITOR,
            enums.ThreadAccessRoleChoices.VIEWER,
        ],
    )
    def test_references_only_with_different_subject_returns_none(self, role):
        """References alone + an unrelated subject → no thread.

        Some MUAs recycle the References chain when starting a new topic from
        an old message, so that header on its own is not proof of continuity.
        """
        initial_subject = "Meeting Request"
        initial_mime_id = "meeting.abc@example.com"
        initial_thread = factories.ThreadFactory(subject=initial_subject)
        factories.ThreadAccessFactory(
            mailbox=self.mailbox,
            thread=initial_thread,
            role=role,
        )
        factories.MessageFactory(
            thread=initial_thread, mime_id=initial_mime_id, subject=initial_subject
        )

        # Reply has reference, but completely different subject
        parsed_reply = {
            "subject": "Totally Unrelated Topic",
            "references": [initial_mime_id],
            "from": [{"email": "replier@a.com"}],
        }

        # Create a new thread
        found_thread = find_thread_for_message(parsed_reply, self.mailbox)
        assert found_thread is None

    def test_find_by_in_reply_to_with_rewritten_subject(self):
        """In-Reply-To wins over a subject rewritten mid-conversation.

        Real-world case: the third message of a conversation replies to the
        second one but its subject was edited, which used to start a brand
        new thread on the delivery path.
        """
        first_mime_id = "first.789@example.com"
        second_mime_id = "second.789@example.com"
        initial_thread = factories.ThreadFactory(subject="Original topic")
        factories.ThreadAccessFactory(
            mailbox=self.mailbox,
            thread=initial_thread,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        factories.MessageFactory(
            thread=initial_thread, mime_id=first_mime_id, subject="Original topic"
        )
        factories.MessageFactory(
            thread=initial_thread, mime_id=second_mime_id, subject="Re: Original topic"
        )

        parsed_reply = {
            "subject": "Re: Renamed topic",
            "inReplyTo": [second_mime_id],
            "references": [first_mime_id, second_mime_id],
            "from": [{"email": "replier@a.com"}],
        }

        found_thread = find_thread_for_message(parsed_reply, self.mailbox)
        assert found_thread == initial_thread

    def test_find_by_references_without_space_after_prefix(self):
        """A ``Re:`` prefix with no space after the colon still canonicalizes."""
        initial_subject = "Quarterly report"
        initial_mime_id = "report.001@example.com"
        initial_thread = factories.ThreadFactory(subject=initial_subject)
        factories.ThreadAccessFactory(
            mailbox=self.mailbox,
            thread=initial_thread,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        factories.MessageFactory(
            thread=initial_thread, mime_id=initial_mime_id, subject=initial_subject
        )

        parsed_reply = {
            "subject": f"Re:{initial_subject}",
            "references": [initial_mime_id],
            "from": [{"email": "replier@a.com"}],
        }

        found_thread = find_thread_for_message(parsed_reply, self.mailbox)
        assert found_thread == initial_thread

    @pytest.mark.parametrize(
        "role",
        [
            enums.ThreadAccessRoleChoices.EDITOR,
            enums.ThreadAccessRoleChoices.VIEWER,
        ],
    )
    def test_no_match_returns_none(self, role):
        """No thread found if no matching references exist."""
        initial_thread = factories.ThreadFactory(
            subject="Some Thread"
        )  # Existing thread
        factories.ThreadAccessFactory(
            mailbox=self.mailbox,
            thread=initial_thread,
            role=role,
        )

        parsed_reply = {
            "subject": "Re: Some Thread",
            "references": ["nonexistent.ref@example.com"],
            "inReplyTo": ["another.nonexistent@example.com"],
            "from": [{"email": "replier@a.com"}],
        }

        found_thread = find_thread_for_message(parsed_reply, self.mailbox)
        assert found_thread is None

    @pytest.mark.parametrize(
        "role",
        [
            enums.ThreadAccessRoleChoices.EDITOR,
            enums.ThreadAccessRoleChoices.VIEWER,
        ],
    )
    def test_reference_in_different_mailbox(self, role):
        """No thread found if referenced message is in a different mailbox."""
        initial_subject = "My Mailbox Subject"
        initial_mime_id = "mine.xyz@example.com"
        initial_thread = factories.ThreadFactory(subject=initial_subject)
        factories.ThreadAccessFactory(
            mailbox=self.mailbox,
            thread=initial_thread,
            role=role,
        )
        factories.MessageFactory(
            thread=initial_thread, mime_id=initial_mime_id, subject=initial_subject
        )

        # Create a message in another mailbox with the same mime_id (unlikely but for test)
        other_mailbox = factories.MailboxFactory()
        other_thread = factories.ThreadFactory(subject="Other Subject")
        factories.ThreadAccessFactory(
            mailbox=other_mailbox,
            thread=other_thread,
            role=role,
        )
        factories.MessageFactory(
            thread=other_thread, mime_id=initial_mime_id, subject="Other Subject"
        )

        parsed_reply = {
            "subject": f"Re: {initial_subject}",
            "references": [initial_mime_id],
            "from": [{"email": "replier@a.com"}],
        }

        # Should find the thread in *our* mailbox
        found_thread = find_thread_for_message(parsed_reply, self.mailbox)
        assert found_thread == initial_thread

    @pytest.mark.parametrize(
        "role",
        [
            enums.ThreadAccessRoleChoices.EDITOR,
            enums.ThreadAccessRoleChoices.VIEWER,
        ],
    )
    def test_no_references_returns_none(self, role):
        """No thread found if the incoming email has no reference headers."""
        initial_thread = factories.ThreadFactory(subject="Some Thread")
        factories.ThreadAccessFactory(
            mailbox=self.mailbox,
            thread=initial_thread,
            role=role,
        )

        parsed_new_email = {
            "subject": "Brand New Topic",
            # No In-Reply-To or References
            "from": [{"email": "new@a.com"}],
        }
        found_thread = find_thread_for_message(parsed_new_email, self.mailbox)
        assert found_thread is None

    @pytest.mark.parametrize(
        ("minimum", "verdict", "threads"),
        [
            ("unverified", "fail", False),
            ("unverified", "none", True),
            ("verified", "none", False),
            ("forged", "fail", True),
        ],
    )
    def test_sender_auth_threshold(self, settings, minimum, verdict, threads):
        """Below the threshold, sender-chosen headers place nothing."""
        settings.MESSAGES_THREADING_MIN_SENDER_AUTH = minimum
        parent_mime_id = "q3.thread@example.com"
        thread = factories.ThreadFactory(subject="Q3 invoice")
        factories.ThreadAccessFactory(
            mailbox=self.mailbox,
            thread=thread,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        factories.MessageFactory(
            thread=thread, mime_id=parent_mime_id, subject="Q3 invoice"
        )
        reply = {
            "subject": "Re: Q3 invoice",
            "inReplyTo": [parent_mime_id],
            "from": [{"email": "colleague@example.com"}],
        }

        # Same message threads normally when the sender is not in doubt.
        assert find_thread_for_message(reply, self.mailbox) == thread
        found = find_thread_for_message(reply, self.mailbox, sender_auth=verdict)
        assert found == (thread if threads else None)


@pytest.mark.django_db
class TestDeliverInboundMessage:
    """Unit tests for the deliver_inbound_message function."""

    @pytest.fixture
    def sample_parsed_email(self):
        """Sample parsed JMAP Email object for testing delivery."""
        return {
            "subject": "Delivery Test Subject",
            "from": [{"name": "Test Sender", "email": "sender@test.com"}],
            "to": [{"name": "Recipient Name", "email": "recipient@deliver.test"}],
            "cc": [],
            "bcc": [],
            "textBody": [{"content": "Test body content."}],
            "messageId": ["test.delivery.1@example.com"],
            "sentAt": timezone.now().isoformat(),
        }

    @pytest.fixture
    def raw_email_data(self):
        """Minimal raw MIME matching ``sample_parsed_email`` — the thread
        snippet is re-derived by parsing this stored blob, so it must be a
        real message rather than an opaque placeholder."""
        return (
            b"From: Test Sender <sender@test.com>\r\n"
            b"To: Recipient Name <recipient@deliver.test>\r\n"
            b"Subject: Delivery Test Subject\r\n"
            b"Message-ID: <test.delivery.1@example.com>\r\n"
            b"\r\n"
            b"Test body content."
        )

    @pytest.fixture
    def target_mailbox(self):
        """Create a mailbox for testing delivery."""
        domain = factories.MailDomainFactory(name="deliver.test")
        return factories.MailboxFactory(local_part="recipient", domain=domain)

    @patch("core.mda.inbound_create.find_thread_for_message")
    def test_basic_delivery_new_thread(
        self, mock_find_thread, target_mailbox, sample_parsed_email, raw_email_data
    ):
        """Test successful delivery creating a new thread and contacts."""
        mock_find_thread.return_value = None  # Simulate no existing thread found
        recipient_addr = f"{target_mailbox.local_part}@{target_mailbox.domain.name}"

        assert models.Thread.objects.count() == 0
        assert models.Contact.objects.count() == 0
        assert models.Message.objects.count() == 0

        success = deliver_inbound_message(
            recipient_addr, sample_parsed_email, raw_email_data, is_import=True
        )

        assert success is True
        mock_find_thread.assert_called_once_with(
            sample_parsed_email, target_mailbox, sender_auth=None
        )

        assert models.Thread.objects.count() == 1
        assert models.Message.objects.count() == 1
        # Sender + Recipient contacts created associated with the target mailbox
        assert models.Contact.objects.count() == 2

    @patch("core.mda.inbound_create.find_thread_for_message")
    def test_sender_auth_verdict_reaches_threading(
        self, mock_find_thread, target_mailbox, sample_parsed_email, raw_email_data
    ):
        """The pipeline's ``postmark["auth"]`` gates thread lookup."""
        mock_find_thread.return_value = None
        _create_message_from_inbound(
            recipient_email=str(target_mailbox),
            parsed_email=sample_parsed_email,
            raw_data=raw_email_data,
            mailbox=target_mailbox,
            postmark={"auth": "fail"},
        )
        mock_find_thread.assert_called_once_with(
            sample_parsed_email, target_mailbox, sender_auth="fail"
        )

        thread = models.Thread.objects.first()
        access = thread.accesses.first()
        assert access.mailbox == target_mailbox
        assert thread.subject == sample_parsed_email["subject"]
        assert thread.snippet == "Test body content."

        message = models.Message.objects.first()
        assert message.thread == thread
        assert message.subject == sample_parsed_email["subject"]
        assert message.sender.email == "sender@test.com"
        assert message.sender.name == "Test Sender"
        assert message.sender.mailbox == target_mailbox
        assert message.blob.get_content() == raw_email_data
        assert message.mime_id == sample_parsed_email["messageId"][0]

        # Inbound message from another sender: thread should be unread
        assert access.read_at is None

        assert message.recipients.count() == 1
        msg_recipient = message.recipients.first()
        assert msg_recipient.type == models.MessageRecipientTypeChoices.TO
        assert msg_recipient.contact.email == "recipient@deliver.test"
        assert msg_recipient.contact.name == "Recipient Name"
        assert msg_recipient.contact.mailbox == target_mailbox

    def test_divergent_envelope_rcpt_recorded_in_postmark(self, target_mailbox):
        """Regression: the divergence check must see the *envelope* RCPT TO,
        not the canonical mailbox address. A BCC/alias delivery (RCPT not in
        the visible To/Cc) is the only record of how the mail was addressed, so
        it lands in ``postmark["rcpt_to"]``. Passing the canonical address here
        (the pre-fix bug) would always match To and silently drop it."""
        recipient_addr = f"{target_mailbox.local_part}@{target_mailbox.domain.name}"
        alias = f"bcc-victim@{target_mailbox.domain.name}"
        raw = (
            b"From: sender@test.com\r\n"
            b"To: " + recipient_addr.encode() + b"\r\n"
            b"Subject: Divergent rcpt\r\n"
            b"Message-ID: <divergent.rcpt.1@example.com>\r\n\r\nbody"
        )
        blob = models.Blob.objects.create_blob(
            content=raw, content_type="message/rfc822"
        )

        success = deliver_inbound_message(
            recipient_addr,
            parse_email(raw),
            raw,
            envelope={
                "origin": "mta",
                "mail_from": "sender@test.com",
                "rcpt_to": alias,
            },
            blob=blob,
        )

        assert success is True
        message = models.Message.objects.get(mime_id="divergent.rcpt.1@example.com")
        assert message.postmark["rcpt_to"] == alias

    def test_matching_envelope_rcpt_leaves_postmark_null(self, target_mailbox):
        """When the envelope RCPT is one of the visible To addresses and the
        session used modern TLS (the happy path), nothing is recorded and
        ``postmark`` stays NULL."""
        recipient_addr = f"{target_mailbox.local_part}@{target_mailbox.domain.name}"
        raw = (
            b"From: sender@test.com\r\n"
            b"To: " + recipient_addr.encode() + b"\r\n"
            b"Subject: Matching rcpt\r\n"
            b"Message-ID: <matching.rcpt.1@example.com>\r\n\r\nbody"
        )
        blob = models.Blob.objects.create_blob(
            content=raw, content_type="message/rfc822"
        )

        success = deliver_inbound_message(
            recipient_addr,
            parse_email(raw),
            raw,
            envelope={
                "origin": "mta",
                "mail_from": "sender@test.com",
                "rcpt_to": recipient_addr,
                "tls_version": "TLSv1.3",
            },
            blob=blob,
        )

        assert success is True
        message = models.Message.objects.get(mime_id="matching.rcpt.1@example.com")
        assert message.postmark is None

    @pytest.mark.parametrize(
        "role",
        [
            enums.ThreadAccessRoleChoices.EDITOR,
            enums.ThreadAccessRoleChoices.VIEWER,
        ],
    )
    @patch("core.mda.inbound_create.find_thread_for_message")
    def test_basic_delivery_existing_thread(
        self,
        mock_find_thread,
        target_mailbox,
        sample_parsed_email,
        raw_email_data,
        role,
    ):  # pylint: disable=too-many-positional-arguments
        """Test successful delivery adding message to an existing thread."""
        existing_thread = factories.ThreadFactory()
        factories.ThreadAccessFactory(
            mailbox=target_mailbox,
            thread=existing_thread,
            role=role,
        )
        mock_find_thread.return_value = existing_thread
        recipient_addr = f"{target_mailbox.local_part}@{target_mailbox.domain.name}"

        assert models.Thread.objects.count() == 1
        assert models.Message.objects.count() == 0

        success = deliver_inbound_message(
            recipient_addr, sample_parsed_email, raw_email_data, is_import=True
        )

        assert success is True
        mock_find_thread.assert_called_once_with(
            sample_parsed_email, target_mailbox, sender_auth=None
        )
        assert models.Thread.objects.count() == 1  # No new thread
        assert models.Message.objects.count() == 1
        message = models.Message.objects.first()
        assert message.thread == existing_thread

        # Reply from another sender: thread should remain unread
        access = existing_thread.accesses.get(mailbox=target_mailbox)
        assert access.read_at is None

    @override_settings(MESSAGES_ACCEPT_ALL_EMAILS=True)
    def test_mailbox_creation_enabled(self, sample_parsed_email, raw_email_data):
        """Test mailbox is created automatically when MESSAGES_ACCEPT_ALL_EMAILS is True."""
        recipient_addr = "newuser@autocreate.test"
        assert not models.Mailbox.objects.filter(
            local_part="newuser", domain__name="autocreate.test"
        ).exists()

        success = deliver_inbound_message(
            recipient_addr, sample_parsed_email, raw_email_data, is_import=True
        )

        assert success is True
        assert models.Mailbox.objects.filter(
            local_part="newuser", domain__name="autocreate.test"
        ).exists()
        assert models.Message.objects.count() == 1  # Check message was delivered

    @override_settings(MESSAGES_ACCEPT_ALL_EMAILS=False)
    def test_mailbox_creation_disabled(self, sample_parsed_email, raw_email_data):
        """Test delivery fails if mailbox doesn't exist and auto-creation is off."""
        recipient_addr = "nonexistent@disabled.test"
        assert not models.Mailbox.objects.filter(
            local_part="nonexistent", domain__name="disabled.test"
        ).exists()

        success = deliver_inbound_message(
            recipient_addr, sample_parsed_email, raw_email_data, is_import=True
        )

        assert success is False
        assert not models.Mailbox.objects.filter(
            local_part="nonexistent", domain__name="disabled.test"
        ).exists()
        assert models.Message.objects.count() == 0

    def test_contact_creation(
        self, target_mailbox, sample_parsed_email, raw_email_data
    ):
        """Test that sender and recipient contacts are created correctly."""
        recipient_addr = f"{target_mailbox.local_part}@{target_mailbox.domain.name}"
        sample_parsed_email["to"] = [{"name": "Test Recip", "email": recipient_addr}]
        sample_parsed_email["cc"] = [{"name": "CC Contact", "email": "cc@example.com"}]
        sender_email = sample_parsed_email["from"][0]["email"]

        assert not models.Contact.objects.filter(
            email=sender_email, mailbox=target_mailbox
        ).exists()
        assert not models.Contact.objects.filter(
            email=recipient_addr, mailbox=target_mailbox
        ).exists()
        assert not models.Contact.objects.filter(
            email="cc@example.com", mailbox=target_mailbox
        ).exists()

        success = deliver_inbound_message(
            recipient_addr, sample_parsed_email, raw_email_data, is_import=True
        )

        assert success is True
        assert models.Contact.objects.filter(
            email=sender_email, mailbox=target_mailbox
        ).exists()
        assert models.Contact.objects.filter(
            email=recipient_addr, mailbox=target_mailbox
        ).exists()
        assert models.Contact.objects.filter(
            email="cc@example.com", mailbox=target_mailbox
        ).exists()
        assert models.MessageRecipient.objects.count() == 2  # TO and CC

    def test_invalid_sender_email_validation(
        self, target_mailbox, sample_parsed_email, raw_email_data
    ):
        """Test delivery uses fallback sender if From address is invalid."""
        recipient_addr = f"{target_mailbox.local_part}@{target_mailbox.domain.name}"
        sample_parsed_email["from"] = [
            {"name": "Invalid Sender", "email": "invalid-email-format"},
        ]

        success = deliver_inbound_message(
            recipient_addr, sample_parsed_email, raw_email_data, is_import=True
        )

        assert success is True  # Should still succeed using fallback
        message = models.Message.objects.first()
        assert message is not None
        fallback_sender_email = f"invalid-sender@{target_mailbox.domain.name}"
        assert message.sender.email == fallback_sender_email
        assert message.sender.name == "Invalid Sender Address"
        assert models.Contact.objects.filter(
            email=fallback_sender_email, mailbox=target_mailbox
        ).exists()

    def test_no_sender_email(self, target_mailbox, sample_parsed_email, raw_email_data):
        """Test delivery uses fallback sender if From header is missing."""
        recipient_addr = f"{target_mailbox.local_part}@{target_mailbox.domain.name}"
        del sample_parsed_email["from"]  # Remove From header

        success = deliver_inbound_message(
            recipient_addr, sample_parsed_email, raw_email_data, is_import=True
        )

        assert success is True
        message = models.Message.objects.first()
        assert message is not None
        fallback_sender_email = f"unknown-sender@{target_mailbox.domain.name}"
        assert message.sender.email == fallback_sender_email
        assert message.sender.name == "Unknown Sender"
        assert models.Contact.objects.filter(
            email=fallback_sender_email, mailbox=target_mailbox
        ).exists()

    def test_invalid_recipient_email_skipped(
        self, target_mailbox, sample_parsed_email, raw_email_data
    ):
        """Test that recipients with invalid email formats are skipped."""
        recipient_addr = f"{target_mailbox.local_part}@{target_mailbox.domain.name}"
        sample_parsed_email["to"] = [
            {"name": "Valid Recip", "email": recipient_addr},
            {"name": "Invalid Recip", "email": "bad-email"},  # Invalid
        ]
        sample_parsed_email["cc"] = [
            {"name": "Another Invalid", "email": "@no-localpart.com"},  # Invalid
        ]

        success = deliver_inbound_message(
            recipient_addr, sample_parsed_email, raw_email_data, is_import=True
        )

        assert success is True  # Delivery succeeds overall
        message = models.Message.objects.first()
        assert message is not None
        # Only the valid recipient should have a MessageRecipient link
        assert message.recipients.count() == 1
        assert message.recipients.first().contact.email == recipient_addr
        # Check contacts were not created for invalid emails
        assert not models.Contact.objects.filter(email="bad-email").exists()
        assert not models.Contact.objects.filter(email="@no-localpart.com").exists()

    def test_email_exchange_single_thread(self):
        """Test a multi-step email exchange results in one thread per mailbox."""
        # Setup mailboxes
        domain = factories.MailDomainFactory(name="exchange.test")
        mailbox1 = factories.MailboxFactory(local_part="user1", domain=domain)
        mailbox2 = factories.MailboxFactory(local_part="user2", domain=domain)
        addr1 = str(mailbox1)
        addr2 = str(mailbox2)

        # 1. user1 -> user2
        subject = "Conversation Starter"
        parsed_email_1 = {
            "subject": subject,
            "from": [{"name": "User One", "email": addr1}],
            "to": [{"name": "User Two", "email": addr2}],
            "textBody": [{"content": "Hello User Two!"}],
            "messageId": ["msg1.part1@exchange.test"],
            "sentAt": timezone.now().isoformat(),
        }
        raw_email_1 = b"Raw for message 1"

        success1 = deliver_inbound_message(
            addr2, parsed_email_1, raw_email_1, is_import=True
        )
        assert success1 is True
        assert models.Thread.objects.filter(accesses__mailbox=mailbox1).count() == 0
        assert models.Thread.objects.filter(accesses__mailbox=mailbox2).count() == 1
        thread2 = models.Thread.objects.get(accesses__mailbox=mailbox2)
        assert thread2.messages.count() == 1
        assert thread2.subject == subject
        message1 = thread2.messages.first()
        assert message1.mime_id == parsed_email_1["messageId"][0]

        # mailbox2 received a message from someone else: thread should be unread
        access2 = thread2.accesses.get(mailbox=mailbox2)
        assert access2.read_at is None

        # 2. user2 -> user1 (Reply)
        parsed_email_2 = {
            "subject": f"Re: {subject}",
            "from": [{"name": "User Two", "email": addr2}],
            "to": [{"name": "User One", "email": addr1}],
            "textBody": [{"content": "Hi User One, thanks!"}],
            "messageId": ["msg2.part2.reply@exchange.test"],
            "inReplyTo": [message1.mime_id],  # Link to previous message
            "references": [message1.mime_id],
            "sentAt": timezone.now().isoformat(),
        }
        raw_email_2 = b"Raw for message 2"

        success2 = deliver_inbound_message(
            addr1, parsed_email_2, raw_email_2, is_import=True
        )
        assert success2 is True
        assert models.Thread.objects.filter(accesses__mailbox=mailbox1).count() == 1
        assert models.Thread.objects.filter(accesses__mailbox=mailbox2).count() == 1
        thread1 = models.Thread.objects.get(accesses__mailbox=mailbox1)
        assert thread1.messages.count() == 1
        message2 = thread1.messages.first()
        assert message2.mime_id == parsed_email_2["messageId"][0]
        assert thread1.subject == f"Re: {subject}"

        # mailbox1 received a reply: thread should be unread
        access1 = thread1.accesses.get(mailbox=mailbox1)
        assert access1.read_at is None

        # 3. user1 -> user2 (Reply to Reply)
        parsed_email_3 = {
            "subject": f"Re: {subject}",
            "from": [{"name": "User One", "email": addr1}],
            "to": [{"name": "User Two", "email": addr2}],
            "textBody": [{"content": "You are welcome!"}],
            "messageId": ["msg3.part3.rereply@exchange.test"],
            "inReplyTo": [message2.mime_id],  # Link to user2's reply
            "references": [message1.mime_id, message2.mime_id],  # Full chain
            "sentAt": timezone.now().isoformat(),
        }
        raw_email_3 = b"Raw for message 3"

        success3 = deliver_inbound_message(
            addr2, parsed_email_3, raw_email_3, is_import=True
        )
        assert success3 is True
        # Counts should remain 1 thread per mailbox
        assert models.Thread.objects.filter(accesses__mailbox=mailbox1).count() == 1
        assert models.Thread.objects.filter(accesses__mailbox=mailbox2).count() == 1

        # Verify message3 landed in thread2
        thread1.refresh_from_db()
        thread2.refresh_from_db()
        assert thread1.messages.count() == 1  # Still just message 2
        assert thread2.messages.count() == 2  # Now message 1 and message 3
        message3 = thread2.messages.exclude(id=message1.id).first()
        assert thread2.subject == subject  # Make sure the original subject is kept
        assert message3.mime_id == parsed_email_3["messageId"][0]

    def test_smtp_exchange_single_thread_with_rewritten_subject(self, target_mailbox):
        """A reply whose subject was edited still lands in the same thread.

        Delivery path only (no import): this is the case that used to split a
        conversation in two, since the subject was required to match even when
        In-Reply-To pointed at a message we already held.
        """
        recipient_addr = f"{target_mailbox.local_part}@{target_mailbox.domain.name}"

        def _raw(subject: str, mime_id: str, headers: bytes = b"") -> bytes:
            return (
                b"From: sender@test.com\r\n"
                b"To: " + recipient_addr.encode() + b"\r\n"
                b"Subject: " + subject.encode() + b"\r\n"
                b"Message-ID: <" + mime_id.encode() + b">\r\n" + headers + b"\r\nbody"
            )

        raw_1 = _raw("Initial topic", "exchange.1@example.com")
        assert deliver_inbound_message(recipient_addr, parse_email(raw_1), raw_1)

        raw_2 = _raw(
            "Re: Initial topic",
            "exchange.2@example.com",
            b"In-Reply-To: <exchange.1@example.com>\r\n"
            b"References: <exchange.1@example.com>\r\n",
        )
        assert deliver_inbound_message(recipient_addr, parse_email(raw_2), raw_2)

        # Third message: same reply chain, but the subject was rewritten.
        raw_3 = _raw(
            "Re: Renamed topic",
            "exchange.3@example.com",
            b"In-Reply-To: <exchange.2@example.com>\r\n"
            b"References: <exchange.1@example.com> <exchange.2@example.com>\r\n",
        )
        assert deliver_inbound_message(recipient_addr, parse_email(raw_3), raw_3)

        threads = models.Thread.objects.filter(accesses__mailbox=target_mailbox)
        assert threads.count() == 1
        assert threads.get().messages.count() == 3

    def test_deliver_message_with_empty_subject(self, target_mailbox, raw_email_data):
        """Test delivery of message with empty subject."""
        recipient_addr = f"{target_mailbox.local_part}@{target_mailbox.domain.name}"

        # Create parsed email with empty subject
        parsed_email_empty_subject = {
            "subject": "",  # Empty subject
            "from": [{"name": "Test Sender", "email": "sender@test.com"}],
            "to": [{"name": "Recipient Name", "email": recipient_addr}],
            "cc": [],
            "bcc": [],
            "textBody": [{"content": "Test body content."}],
            "messageId": ["test.empty.subject@example.com"],
            "sentAt": timezone.now().isoformat(),
        }

        success = deliver_inbound_message(
            recipient_addr,
            parsed_email_empty_subject,
            raw_email_data,
            is_import=True,
        )

        assert success is True
        assert models.Message.objects.count() == 1
        assert models.Thread.objects.count() == 1

        message = models.Message.objects.first()
        thread = models.Thread.objects.first()

        # Verify message and thread have empty subject
        assert message.subject == ""
        assert thread.subject == ""
        assert message.thread == thread
        assert str(message) == "(no subject)"
        assert str(thread) == "(no subject)"

    def test_deliver_message_with_null_subject(self, target_mailbox, raw_email_data):
        """Test delivery of message with null subject."""
        recipient_addr = f"{target_mailbox.local_part}@{target_mailbox.domain.name}"

        # Create parsed email with null subject
        parsed_email_null_subject = {
            "subject": None,  # Null subject
            "from": [{"name": "Test Sender", "email": "sender@test.com"}],
            "to": [{"name": "Recipient Name", "email": recipient_addr}],
            "cc": [],
            "bcc": [],
            "textBody": [{"content": "Test body content."}],
            "messageId": ["test.null.subject@example.com"],
            "sentAt": timezone.now().isoformat(),
        }

        success = deliver_inbound_message(
            recipient_addr,
            parsed_email_null_subject,
            raw_email_data,
            is_import=True,
        )

        assert success is True
        assert models.Message.objects.count() == 1
        assert models.Thread.objects.count() == 1

        message = models.Message.objects.first()
        thread = models.Thread.objects.first()

        # Verify message and thread have null subject
        assert message.subject is None
        assert thread.subject is None
        assert message.thread == thread
        assert str(message) == "(no subject)"
        assert str(thread) == "(no subject)"

    def test_deliver_message_without_subject_field(
        self, target_mailbox, raw_email_data
    ):
        """Test delivery of message without subject field."""
        recipient_addr = f"{target_mailbox.local_part}@{target_mailbox.domain.name}"

        # Create parsed email without subject field
        parsed_email_no_subject = {
            # No subject field
            "from": [{"name": "Test Sender", "email": "sender@test.com"}],
            "to": [{"name": "Recipient Name", "email": recipient_addr}],
            "cc": [],
            "bcc": [],
            "textBody": [{"content": "Test body content."}],
            "messageId": ["test.no.subject@example.com"],
            "sentAt": timezone.now().isoformat(),
        }

        success = deliver_inbound_message(
            recipient_addr,
            parsed_email_no_subject,
            raw_email_data,
            is_import=True,
        )

        assert success is True
        assert models.Message.objects.count() == 1
        assert models.Thread.objects.count() == 1

        message = models.Message.objects.first()
        thread = models.Thread.objects.first()

        # Verify message and thread have null subject (default behavior)
        assert message.subject is None
        assert thread.subject is None
        assert message.thread == thread
        assert str(message) == "(no subject)"
        assert str(thread) == "(no subject)"

    def test_deliver_message_with_very_long_subject(
        self, target_mailbox, raw_email_data
    ):
        """Test delivery of message with subject exceeding max_length gets truncated."""
        recipient_addr = f"{target_mailbox.local_part}@{target_mailbox.domain.name}"

        # Create parsed email with very long subject
        long_subject = "A" * 256  # Exceeds max_length of 255
        parsed_email_long_subject = {
            "subject": long_subject,
            "from": [{"name": "Test Sender", "email": "sender@test.com"}],
            "to": [{"name": "Recipient Name", "email": recipient_addr}],
            "cc": [],
            "bcc": [],
            "textBody": [{"content": "Test body content."}],
            "messageId": ["test.long.subject@example.com"],
            "sentAt": timezone.now().isoformat(),
        }

        # This should now succeed with truncated subject
        success = deliver_inbound_message(
            recipient_addr,
            parsed_email_long_subject,
            raw_email_data,
            is_import=True,
        )
        assert success is True
        assert models.Message.objects.count() == 1
        assert models.Thread.objects.count() == 1

        # Verify the subject was truncated to 255 characters
        message = models.Message.objects.first()
        thread = models.Thread.objects.first()

        assert len(message.subject) == 255
        assert len(thread.subject) == 255
        assert message.subject == "A" * 255  # Truncated version
        assert thread.subject == "A" * 255  # Truncated version
        assert (
            message.subject == thread.subject
        )  # Both should be the same truncated value

    def test_thread_subject_consistency_with_empty_subject(
        self, target_mailbox, raw_email_data
    ):
        """Test that thread subject is consistent when messages have empty subjects."""
        recipient_addr = f"{target_mailbox.local_part}@{target_mailbox.domain.name}"

        # First message with empty subject
        parsed_email_1 = {
            "subject": "",
            "from": [{"name": "Sender 1", "email": "sender1@test.com"}],
            "to": [{"name": "Recipient", "email": recipient_addr}],
            "textBody": [{"content": "First message."}],
            "messageId": ["msg1.empty@example.com"],
            "sentAt": timezone.now().isoformat(),
        }

        success1 = deliver_inbound_message(
            recipient_addr, parsed_email_1, raw_email_data, is_import=True
        )
        assert success1 is True

        # Second message with empty subject (should join same thread)
        parsed_email_2 = {
            "subject": "",
            "from": [{"name": "Sender 2", "email": "sender2@test.com"}],
            "to": [{"name": "Recipient", "email": recipient_addr}],
            "textBody": [{"content": "Second message."}],
            "messageId": ["msg2.empty@example.com"],
            "inReplyTo": ["msg1.empty@example.com"],
            "sentAt": timezone.now().isoformat(),
        }

        success2 = deliver_inbound_message(
            recipient_addr, parsed_email_2, raw_email_data, is_import=True
        )
        assert success2 is True

        # Verify both messages are in the same thread with empty subject
        assert models.Thread.objects.count() == 1
        thread = models.Thread.objects.first()
        assert thread.subject == ""
        assert thread.messages.count() == 2

        messages = thread.messages.all()
        assert messages[0].subject == ""
        assert messages[1].subject == ""

    @patch("core.mda.inbound_create.logger")
    def test_duplicate_recipients_handled_gracefully(
        self, mock_logger, target_mailbox, raw_email_data
    ):
        """Test that duplicate recipients don't cause errors during import.

        When the same email appears multiple times in recipients (e.g., in TO twice,
        or in both TO and CC), the code should handle it gracefully using get_or_create
        instead of failing with a uniqueness constraint violation.
        """

        recipient_addr = f"{target_mailbox.local_part}@{target_mailbox.domain.name}"

        # Email with duplicate recipient in TO list
        parsed_email_with_duplicates = {
            "subject": "Test Duplicate Recipients",
            "from": [{"name": "Sender", "email": "sender@test.com"}],
            "to": [
                {"name": "Recipient", "email": "duplicate@test.com"},
                {
                    "name": "Recipient Again",
                    "email": "duplicate@test.com",
                },  # Duplicate!
            ],
            "cc": [
                {
                    "name": "CC Recipient",
                    "email": "duplicate@test.com",
                },  # Same email in CC!
            ],
            "bcc": [],
            "textBody": [{"content": "Test with duplicates."}],
            "messageId": ["test.duplicates@example.com"],
            "sentAt": timezone.now().isoformat(),
        }

        # Should succeed without raising ValidationError
        success = deliver_inbound_message(
            recipient_addr,
            parsed_email_with_duplicates,
            raw_email_data,
            is_import=True,
        )

        assert success is True
        assert models.Message.objects.count() == 1

        message = models.Message.objects.first()
        # Should have only 2 recipients (not 3), since duplicates are handled
        # One for TO (first occurrence) and one for CC (different type)
        assert message.recipients.count() == 2

        # Verify we have one TO and one CC recipient
        to_recipients = message.recipients.filter(
            type=models.MessageRecipientTypeChoices.TO
        )
        cc_recipients = message.recipients.filter(
            type=models.MessageRecipientTypeChoices.CC
        )
        assert to_recipients.count() == 1
        assert cc_recipients.count() == 1

        # Both should reference the same contact
        assert to_recipients.first().contact.email == "duplicate@test.com"
        assert cc_recipients.first().contact.email == "duplicate@test.com"
        assert to_recipients.first().contact == cc_recipients.first().contact

        # Verify no error/warning logs about recipient creation failures
        # With get_or_create, duplicates are handled silently without logging errors
        # With create(), we would see "Validation error creating recipient contact/link" logs
        warning_calls = [
            call
            for call in mock_logger.warning.call_args_list
            if "recipient contact/link" in str(call).lower()
        ]
        error_calls = [
            call
            for call in mock_logger.error.call_args_list
            if "recipient contact/link" in str(call).lower()
        ]
        assert not warning_calls, (
            f"Expected no warning logs for recipient creation, but got: {warning_calls}"
        )
        assert not error_calls, (
            f"Expected no error logs for recipient creation, but got: {error_calls}"
        )


def _utc(*args):
    return datetime.datetime(*args, tzinfo=datetime.UTC)


class TestSentAtUtc:
    """``_sent_at_utc`` turns any ``sentAt`` into a UTC datetime PostgreSQL
    accepts and Python can read back, or None."""

    @pytest.mark.parametrize(
        ("sent_at", "expected"),
        [
            ("2026-11-09T18:30:11+00:00", _utc(2026, 11, 9, 18, 30, 11)),
            ("2026-11-09T18:30:11Z", _utc(2026, 11, 9, 18, 30, 11)),
            ("2026-11-09T18:30:11+02:00", _utc(2026, 11, 9, 16, 30, 11)),
            # Past PostgreSQL's ±15:59 but accepted by Python.
            ("2026-11-09T18:30:11+16:00", _utc(2026, 11, 9, 2, 30, 11)),
            ("2026-11-09T18:30:11-16:00", _utc(2026, 11, 10, 10, 30, 11)),
            ("2026-11-09T18:30:11+23:59", _utc(2026, 11, 8, 18, 31, 11)),
            ("2026-11-09T18:30:11-23:59", _utc(2026, 11, 10, 18, 29, 11)),
            # Sub-minute offset.
            ("2026-11-09T18:30:11+05:30:15", _utc(2026, 11, 9, 12, 59, 56)),
            # No offset: assumed UTC.
            ("2026-11-09T18:30:11", _utc(2026, 11, 9, 18, 30, 11)),
            # Edges of the calendar that stay in range once in UTC.
            ("0001-01-01T00:00:00-05:00", _utc(1, 1, 1, 5, 0, 0)),
            ("9999-12-31T23:59:59+05:00", _utc(9999, 12, 31, 18, 59, 59)),
            ("0001-01-01T00:00:00+00:00", _utc(1, 1, 1, 0, 0, 0)),
            (
                "9999-12-31T23:59:59.999999+00:00",
                _utc(9999, 12, 31, 23, 59, 59, 999999),
            ),
        ],
    )
    def test_normalized_to_utc(self, sent_at, expected):
        """The instant is kept and the offset is UTC."""
        result = _sent_at_utc(sent_at)
        assert result == expected
        assert result.utcoffset() == timedelta(0)

    @pytest.mark.parametrize(
        "sent_at",
        [
            # Out of datetime's range once in UTC.
            "9999-12-31T23:59:59-16:00",
            "9999-12-31T23:59:59-00:01",
            "0001-01-01T00:00:00+16:00",
            "0001-01-01T00:00:00+00:01",
            # Unparseable or absent.
            "2026-11-09T18:30:11+24:00",
            "not a date",
            "",
            None,
            12345,
        ],
    )
    def test_unusable_returns_none(self, sent_at):
        """Out-of-range or invalid values give None instead of raising."""
        assert _sent_at_utc(sent_at) is None

    def test_datetime_instance(self):
        """A datetime (not a string) is converted the same way."""
        value = datetime.datetime(
            2026, 11, 9, 18, 30, 11, tzinfo=datetime.timezone(timedelta(hours=16))
        )
        assert _sent_at_utc(value) == _utc(2026, 11, 9, 2, 30, 11)
        overflow = datetime.datetime.max.replace(
            tzinfo=datetime.timezone(timedelta(hours=-16))
        )
        assert _sent_at_utc(overflow) is None


_NOW = _utc(2026, 11, 17, 12, 0, 0)
_RECEIVED = (
    "from mx.example.com (mx.example.com [192.0.2.1])\r\n"
    "\tby mail.example.org with ESMTPS id abc\r\n"
    "\tfor <user@example.org>; {}"
)


def _email(sent_at, *received):
    headers = [{"name": "Received", "value": _RECEIVED.format(r)} for r in received]
    return {"sentAt": sent_at, "headers": headers}


class TestMessageDate:
    """``_message_date`` is the ``sent_at`` stored: the ``Date:`` when usable
    and not in the future, else for an import its server's reception date,
    else ``now``."""

    @pytest.mark.parametrize("is_import", [False, True])
    @pytest.mark.parametrize(
        ("sent_at", "expected"),
        [
            ("2026-11-17T12:00:00+00:00", _NOW),
            (
                "2026-11-17T11:59:59.999999+00:00",
                _utc(2026, 11, 17, 11, 59, 59, 999999),
            ),
            # After ``now`` in local time, before it in UTC.
            ("2026-11-17T13:00:00+16:00", _utc(2026, 11, 16, 21, 0, 0)),
            ("0001-01-01T00:00:00+00:00", _utc(1, 1, 1, 0, 0, 0)),
        ],
    )
    def test_date_kept(self, sent_at, expected, is_import):
        """``now`` itself and anything before it are kept, even with a
        ``Received:`` that says otherwise."""
        parsed = _email(sent_at, "Mon, 09 Nov 2026 18:30:11 +0000")
        assert _message_date(parsed, _NOW, is_import=is_import) == expected

    @pytest.mark.parametrize(
        "sent_at",
        [
            "2026-11-17T12:00:00.000001+00:00",
            "2026-11-18T12:00:00+00:00",
            "2099-01-01T00:00:00+00:00",
            "9999-12-31T23:59:59.999999+00:00",
            # Before ``now`` in local time, after it in UTC.
            "2026-11-17T11:00:00-16:00",
            # Unusable.
            "9999-12-31T23:59:59-05:00",
            "not a date",
            None,
        ],
    )
    def test_delivery_uses_now(self, sent_at):
        """A delivery with a future or unusable date is dated now, whatever
        its ``Received:`` (which a sender could write too)."""
        parsed = _email(sent_at, "Mon, 09 Nov 2026 18:30:11 +0000")
        result = _message_date(parsed, _NOW, is_import=False)
        assert result == _NOW
        assert result.utcoffset() == timedelta(0)

    @pytest.mark.parametrize(
        "sent_at",
        ["2099-01-01T00:00:00+00:00", "9999-12-31T23:59:59-05:00", "garbage", None],
    )
    def test_import_uses_topmost_received(self, sent_at):
        """An import with a future or unusable date is dated by the topmost
        ``Received:``, the hop that reached the recipient's own server."""
        parsed = _email(
            sent_at,
            "Mon, 09 Nov 2026 18:30:11 +0100 (CET)",
            "Mon, 09 Nov 2026 17:00:00 +0000",
        )
        assert _message_date(parsed, _NOW, is_import=True) == _utc(
            2026, 11, 9, 17, 30, 11
        )

    @pytest.mark.parametrize(
        "received",
        [
            # In the future, out of range, unparseable, without a date.
            ["Fri, 01 Jan 2099 00:00:00 +0000"],
            ["Fri, 31 Dec 9999 23:59:59 -0500"],
            ["not a date"],
            [],
        ],
    )
    def test_import_without_usable_received_uses_now(self, received):
        """No usable ``Received:`` either: the import time."""
        parsed = _email("2099-01-01T00:00:00+00:00", *received)
        assert _message_date(parsed, _NOW, is_import=True) == _NOW

    def test_received_without_date(self):
        """A ``Received:`` with no ``;`` part has no date."""
        parsed = {
            "sentAt": None,
            "headers": [{"name": "Received", "value": "from somewhere"}],
        }
        assert _message_date(parsed, _NOW, is_import=True) == _NOW


@pytest.mark.django_db
class TestDeliverExtremeSentAt:
    """End to end: a message whose ``Date:`` or ``sentAt`` is at the edge of
    what Python or PostgreSQL accept is delivered, not left in the queue, and
    can be read back from the database."""

    @pytest.fixture
    def recipient_addr(self):
        """Address of a freshly created mailbox."""
        domain = factories.MailDomainFactory(name="deliver.test")
        mailbox = factories.MailboxFactory(local_part="recipient", domain=domain)
        return f"{mailbox.local_part}@{domain.name}"

    @staticmethod
    def _raw(recipient_addr, date_header):
        return (
            b"From: sender@test.com\r\n"
            b"To: " + recipient_addr.encode() + b"\r\n"
            b"Date: " + date_header.encode() + b"\r\n"
            b"Subject: Extreme date\r\n"
            b"Message-ID: <extreme.date@example.com>\r\n\r\nbody"
        )

    @staticmethod
    def _reload():
        # A fresh query: values Python cannot represent fail here, not on save.
        return models.Message.objects.get(mime_id="extreme.date@example.com")

    @pytest.mark.parametrize(
        ("date_header", "expected"),
        [
            ("Mon, 09 Nov 2026 18:30:11 +1600", _utc(2026, 11, 9, 2, 30, 11)),
            ("Mon, 09 Nov 2026 18:30:11 -1600", _utc(2026, 11, 10, 10, 30, 11)),
            ("Mon, 09 Nov 2026 18:30:11 +2359", _utc(2026, 11, 8, 18, 31, 11)),
            ("Mon, 09 Nov 2026 18:30:11 -2359", _utc(2026, 11, 10, 18, 29, 11)),
        ],
    )
    def test_date_header_extreme_offset(self, recipient_addr, date_header, expected):
        """An offset PostgreSQL rejects is stored as the same instant in UTC."""
        raw = self._raw(recipient_addr, date_header)
        assert deliver_inbound_message(recipient_addr, parse_email(raw), raw) is True
        assert self._reload().sent_at == expected

    @pytest.mark.parametrize(
        "date_header",
        [
            # Overflows datetime once in UTC. With -0500 PostgreSQL would
            # store year 10000, which Python cannot read back.
            "Fri, 31 Dec 9999 23:59:59 -1600",
            "Fri, 31 Dec 9999 23:59:59 -0500",
            # Rejected by the parser.
            "Mon, 09 Nov 2026 18:30:11 +9999",
        ],
    )
    def test_date_header_unusable_falls_back_to_now(self, recipient_addr, date_header):
        """Like a missing ``Date:``, the delivery time is used."""
        raw = self._raw(recipient_addr, date_header)
        before = timezone.now()
        assert deliver_inbound_message(recipient_addr, parse_email(raw), raw) is True
        message = self._reload()
        assert before <= message.sent_at <= timezone.now()
        assert message.sent_at <= message.created_at

    @pytest.mark.parametrize(
        "ahead",
        [timedelta(minutes=5), timedelta(days=20), timedelta(days=365 * 50)],
    )
    def test_date_header_in_future_clamped(self, recipient_addr, ahead):
        """A future ``Date:`` is stored as the delivery time."""
        date_header = format_datetime(timezone.now() + ahead)
        raw = self._raw(recipient_addr, date_header)
        before = timezone.now()
        assert deliver_inbound_message(recipient_addr, parse_email(raw), raw) is True
        message = self._reload()
        assert before <= message.sent_at <= timezone.now()
        assert message.sent_at <= message.created_at
        # The claimed date is still in the stored message.
        assert date_header.encode() in message.blob.get_content()

    def test_date_header_in_past_kept(self, recipient_addr):
        """A past ``Date:`` is stored as is (to the second, as sent)."""
        sent = (timezone.now() - timedelta(days=3)).replace(microsecond=0)
        raw = self._raw(recipient_addr, format_datetime(sent))
        assert deliver_inbound_message(recipient_addr, parse_email(raw), raw) is True
        assert self._reload().sent_at == sent

    @pytest.mark.parametrize(
        ("sent_at", "expected"),
        [
            ("2026-11-09T18:30:11+16:00", _utc(2026, 11, 9, 2, 30, 11)),
            ("0001-01-01T00:00:00-05:00", _utc(1, 1, 1, 5, 0, 0)),
            # In the future: clamped.
            ("9999-12-31T23:59:59+05:00", None),
            ("2099-01-01T00:00:00+00:00", None),
            # Year 0 in UTC: PostgreSQL would store it, Python could not
            # read it back.
            ("0001-01-01T00:00:00+05:00", None),
            # Year 10000 in UTC.
            ("9999-12-31T23:59:59-05:00", None),
        ],
    )
    def test_import_sent_at(self, recipient_addr, sent_at, expected):
        """Imports pass ``sentAt`` as is and also set ``created_at`` from it.
        None means the import time."""
        raw = self._raw(recipient_addr, "Mon, 09 Nov 2026 18:30:11 +0000")
        parsed = parse_email(raw)
        parsed["sentAt"] = sent_at
        before = timezone.now()
        assert (
            deliver_inbound_message(recipient_addr, parsed, raw, is_import=True) is True
        )
        message = self._reload()
        if expected is None:
            assert before <= message.sent_at <= timezone.now()
        else:
            assert message.sent_at == expected
        assert message.created_at == message.sent_at

    @pytest.mark.parametrize(
        "date_header",
        ["Fri, 01 Jan 2099 00:00:00 +0000", "Fri, 31 Dec 9999 23:59:59 -0500"],
    )
    def test_import_with_bad_date_uses_received(self, recipient_addr, date_header):
        """An archived message with a forged or broken ``Date:`` is dated by
        its server's reception, not the import time that would make it the
        newest of the mailbox."""
        raw = (
            b"Received: from mx.example.com (mx.example.com [192.0.2.1])\r\n"
            b"\tby mail.example.org with ESMTPS id abc\r\n"
            b"\tfor <" + recipient_addr.encode() + b">;"
            b" Mon, 09 Nov 2026 18:30:11 +0100 (CET)\r\n"
            b"Received: from sender.example.com by mx.example.com;"
            b" Fri, 01 Jan 2099 00:00:00 +0000\r\n"
        ) + self._raw(recipient_addr, date_header)
        assert deliver_inbound_message(
            recipient_addr, parse_email(raw), raw, is_import=True
        )
        message = self._reload()
        assert message.sent_at == _utc(2026, 11, 9, 17, 30, 11)
        assert message.created_at == message.sent_at
        assert message.thread.messaged_at == message.sent_at

    def test_import_starred_at_is_the_latest_starred_message(self, recipient_addr):
        """Like a re-import, two starred messages of a thread leave
        ``starred_at`` at the later one, whatever their import order."""
        later = (
            b"From: sender@test.com\r\n"
            b"To: " + recipient_addr.encode() + b"\r\n"
            b"Date: Tue, 10 Nov 2026 10:00:00 +0000\r\n"
            b"Subject: Re: Extreme date\r\n"
            b"Message-ID: <extreme.date.later@example.com>\r\n"
            b"In-Reply-To: <extreme.date@example.com>\r\n\r\nlater"
        )
        earlier = self._raw(recipient_addr, "Mon, 09 Nov 2026 18:30:11 +0000")
        for raw in (earlier, later):
            assert deliver_inbound_message(
                recipient_addr,
                parse_email(raw),
                raw,
                is_import=True,
                imap_labels=["Starred"],
            )
        access = self._reload().thread.accesses.get()
        assert access.starred_at == _utc(2026, 11, 10, 10, 0, 0)

    def test_import_in_future_does_not_hide_new_mail(self, recipient_addr):
        """A read message imported with a future date must not set ``read_at``
        or the thread dates in the future, which would show later mail in
        the thread as read and pin the thread at the top."""
        raw = self._raw(recipient_addr, "Fri, 01 Jan 2099 00:00:00 +0000")
        assert deliver_inbound_message(
            recipient_addr,
            parse_email(raw),
            raw,
            is_import=True,
            imap_flags=["\\Seen"],
        )
        message = self._reload()
        thread = message.thread
        access = thread.accesses.get()
        now = timezone.now()
        assert access.read_at is not None
        assert access.read_at <= now
        assert thread.messaged_at <= now

        reply = (
            b"From: sender@test.com\r\n"
            b"To: " + recipient_addr.encode() + b"\r\n"
            b"Subject: Re: Extreme date\r\n"
            b"Message-ID: <extreme.date.reply@example.com>\r\n"
            b"In-Reply-To: <extreme.date@example.com>\r\n\r\nreply"
        )
        assert deliver_inbound_message(recipient_addr, parse_email(reply), reply)
        reply_message = models.Message.objects.get(
            mime_id="extreme.date.reply@example.com"
        )
        assert reply_message.thread_id == thread.id
        access.refresh_from_db()
        assert reply_message.created_at > access.read_at


@pytest.mark.django_db
class TestInboundAutoreplyIntegration:
    """Test that deliver_inbound_message correctly calls try_send_autoreply."""

    @pytest.fixture
    def target_mailbox(self):
        """Create a mailbox for testing delivery."""
        domain = factories.MailDomainFactory(name="autoreply-integ.test")
        return factories.MailboxFactory(local_part="recipient", domain=domain)

    @pytest.fixture
    def sample_parsed_email(self):
        """Sample parsed email data."""
        return {
            "subject": "Autoreply Integration Test",
            "from": [{"name": "Sender", "email": "sender@test.com"}],
            "to": [{"name": "Recipient", "email": "recipient@autoreply-integ.test"}],
            "cc": [],
            "bcc": [],
            "textBody": [{"content": "Hello"}],
            "messageId": ["autoreply.integ.1@example.com"],
            "sentAt": timezone.now().isoformat(),
        }

    @patch("core.mda.autoreply.try_send_autoreply")
    def test_autoreply_called_on_internal_delivery(
        self, mock_try_autoreply, target_mailbox
    ):
        """try_send_autoreply fires for internal deliveries.

        Internal mail now runs through the inbound pipeline task, which
        re-parses the raw bytes, so we feed real MIME (not a placeholder).
        The autoreply is dispatched from the task after message creation.
        """
        recipient_addr = f"{target_mailbox.local_part}@{target_mailbox.domain.name}"
        raw = (
            b"From: sender@test.com\r\n"
            b"To: " + recipient_addr.encode() + b"\r\n"
            b"Subject: Autoreply Test\r\n"
            b"Message-ID: <autoreply.integ.1@example.com>\r\n\r\nHello"
        )
        # Internal delivery references the sender's committed blob, just
        # like outbound.send_message does.
        blob = models.Blob.objects.create_blob(
            content=raw, content_type="message/rfc822"
        )

        result = deliver_inbound_message(
            recipient_addr,
            parse_email(raw),
            raw,
            envelope={
                "origin": "internal",
                "mail_from": "sender@test.com",
                "rcpt_to": recipient_addr,
            },
            blob=blob,
        )

        assert result is True
        mock_try_autoreply.assert_called_once()
        args = mock_try_autoreply.call_args[0]
        assert args[0] == target_mailbox
        assert isinstance(args[2], models.Message)

    @patch("core.mda.autoreply.try_send_autoreply")
    def test_autoreply_not_called_on_import(
        self, mock_try_autoreply, target_mailbox, sample_parsed_email
    ):
        """try_send_autoreply is NOT called for imports."""
        recipient_addr = f"{target_mailbox.local_part}@{target_mailbox.domain.name}"

        result = deliver_inbound_message(
            recipient_addr,
            sample_parsed_email,
            b"raw data",
            is_import=True,
        )

        assert result is True
        mock_try_autoreply.assert_not_called()

    @override_settings(MESSAGES_ACCEPT_ALL_EMAILS=False)
    @patch("core.mda.autoreply.try_send_autoreply")
    def test_autoreply_not_called_on_failed_delivery(
        self, mock_try_autoreply, sample_parsed_email
    ):
        """try_send_autoreply is NOT called when delivery fails."""
        result = deliver_inbound_message(
            "nonexistent@nonexistent-domain.invalid",
            sample_parsed_email,
            b"raw data",
            is_import=True,
        )

        assert result is False
        mock_try_autoreply.assert_not_called()


@pytest.mark.django_db
class TestInboundDedupIdempotency:
    """Inbound message creation is idempotent per (mailbox, mime_id).

    The advisory-locked critical section in ``_create_message_from_inbound``
    rechecks for an existing message before inserting, so two deliveries that
    race (or an async retry) with the same Message-ID can't produce duplicate
    Message rows or two parallel Threads.
    """

    def _parsed(self, mime_id):
        return {
            "subject": "Dedup Test",
            "from": [{"name": "Sender", "email": "sender@test.com"}],
            "to": [{"name": "Rcpt", "email": "recipient@deliver.test"}],
            "textBody": [{"content": "Body."}],
            "messageId": [mime_id],
            "sentAt": timezone.now().isoformat(),
        }

    def test_same_mime_id_creates_single_message(self):
        """The same MIME Message-ID delivered twice yields a single message."""
        mailbox = factories.MailboxFactory()
        parsed = self._parsed("dup.race.1@example.com")
        raw = b"raw mime bytes"

        first = _create_message_from_inbound(
            recipient_email=str(mailbox),
            parsed_email=parsed,
            raw_data=raw,
            mailbox=mailbox,
        )
        second = _create_message_from_inbound(
            recipient_email=str(mailbox),
            parsed_email=parsed,
            raw_data=raw,
            mailbox=mailbox,
        )

        assert first is not None
        # Second call is deduped to the existing message, not a new row.
        assert second is not None
        assert second.id == first.id
        assert (
            models.Message.objects.filter(
                mime_id="dup.race.1@example.com",
                thread__accesses__mailbox=mailbox,
            ).count()
            == 1
        )
        # And no second (parallel) thread was created.
        assert models.Thread.objects.filter(accesses__mailbox=mailbox).count() == 1

    def test_without_a_message_id_a_redelivery_is_a_second_message(self):
        """Known gap, pinned so that closing it is a visible change.

        Dedup is keyed on the Message-ID. A message that has none is stored
        again each time the MTA redelivers it, which it does after any 4xx
        (partial delivery, a timeout, a shutdown mid-delivery). Only the
        import path falls back to the content hash.
        """
        mailbox = factories.MailboxFactory()
        parsed = self._parsed("unused")
        parsed["messageId"] = []
        raw = b"raw mime bytes, no Message-ID"

        for _ in range(2):
            assert _create_message_from_inbound(
                recipient_email=str(mailbox),
                parsed_email=parsed,
                raw_data=raw,
                mailbox=mailbox,
            )

        assert (
            models.Message.objects.filter(thread__accesses__mailbox=mailbox).count()
            == 2
        )


@pytest.mark.django_db
class TestInboundSpamConversation:
    """A thread is spam as soon as one of its messages is.

    Each message keeps its own spam verdict, so the conversation still tells
    which message is spam.
    """

    parent_mime_id = "parent.spam@example.com"

    def _thread(self, mailbox, **message_flags):
        thread = factories.ThreadFactory(subject="Hello")
        factories.ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        parent = factories.MessageFactory(
            thread=thread, mime_id=self.parent_mime_id, subject="Hello", **message_flags
        )
        thread.update_stats()
        return thread, parent

    def _deliver_reply(self, mailbox, is_spam=False):
        return _create_message_from_inbound(
            recipient_email=str(mailbox),
            parsed_email={
                "subject": "Re: Hello",
                "from": [{"name": "Sender", "email": "sender@test.com"}],
                "to": [{"name": "Rcpt", "email": str(mailbox)}],
                "textBody": [{"content": "Reply."}],
                "messageId": ["reply.spam@example.com"],
                "inReplyTo": [self.parent_mime_id],
                "sentAt": timezone.now().isoformat(),
            },
            raw_data=b"raw mime bytes",
            mailbox=mailbox,
            is_spam=is_spam,
        )

    def test_spam_reply_sends_the_thread_to_spam(self):
        """A spam reply never hides inside a conversation listed in the inbox."""
        mailbox = factories.MailboxFactory()
        thread, parent = self._thread(mailbox)
        assert thread.is_spam is False

        reply = self._deliver_reply(mailbox, is_spam=True)

        assert reply.thread_id == thread.id
        thread.refresh_from_db()
        assert thread.is_spam is True
        parent.refresh_from_db()
        assert parent.is_spam is False

    def test_clean_reply_keeps_a_spam_thread_in_spam(self):
        """A follow-up the spam filter let through cannot pull the thread out."""
        mailbox = factories.MailboxFactory()
        thread, _parent = self._thread(mailbox, is_spam=True, trashed_at=timezone.now())

        reply = self._deliver_reply(mailbox, is_spam=False)

        assert reply.thread_id == thread.id
        reply.refresh_from_db()
        assert reply.is_spam is False
        thread.refresh_from_db()
        assert thread.is_spam is True


@pytest.mark.django_db
class TestDeliveryUnavailable:
    """An outage of ours is told apart from a delivery that failed otherwise."""

    RAW = b"Subject: x\r\nMessage-ID: <outage.1@example.com>\r\n\r\nbody\r\n"
    PARSED = {"subject": "x", "messageId": ["outage.1@example.com"]}

    @pytest.fixture
    def recipient(self):
        """The address of an existing mailbox."""
        mailbox = factories.MailboxFactory()
        return f"{mailbox.local_part}@{mailbox.domain.name}"

    @pytest.mark.parametrize(
        "target, error",
        [
            ("core.mda.inbound.check_local_recipient", OperationalError("down")),
            ("core.mda.inbound.check_local_recipient", InterfaceError("closed")),
            ("core.models.InboundMessage.objects.create", OperationalError("down")),
        ],
    )
    def test_an_outage_raises_when_asked_to(self, recipient, target, error):
        """The database failing is reported as an outage."""
        with patch(target, side_effect=error):
            with pytest.raises(DeliveryUnavailable):
                deliver_inbound_message(
                    recipient, self.PARSED, self.RAW, raise_unavailable=True
                )
            # Callers that did not ask keep the boolean.
            assert deliver_inbound_message(recipient, self.PARSED, self.RAW) is False

    @pytest.mark.parametrize(
        "target, error",
        [
            ("core.mda.inbound.check_local_recipient", ValueError("bug")),
            ("core.models.InboundMessage.objects.create", DataError("bad value")),
        ],
    )
    def test_another_failure_stays_a_plain_failure(self, recipient, target, error):
        """An error a message could cause must not read as an outage."""
        with patch(target, side_effect=error):
            assert (
                deliver_inbound_message(
                    recipient, self.PARSED, self.RAW, raise_unavailable=True
                )
                is False
            )

    def test_an_outage_during_the_duplicate_lookup(self, recipient):
        """Raised as an outage when asked to, unchanged otherwise."""
        error = OperationalError("down")
        with patch("core.models.Message.objects.filter", side_effect=error):
            with pytest.raises(DeliveryUnavailable) as raised:
                deliver_inbound_message(
                    recipient, self.PARSED, self.RAW, raise_unavailable=True
                )
            assert raised.value.__cause__ is error
            with pytest.raises(OperationalError):
                deliver_inbound_message(recipient, self.PARSED, self.RAW)
        with patch("core.models.Message.objects.filter", side_effect=DataError("x")):
            with pytest.raises(DataError):
                deliver_inbound_message(
                    recipient, self.PARSED, self.RAW, raise_unavailable=True
                )

    @pytest.mark.parametrize("error", [BrokerError("no broker"), ValueError("bug")])
    def test_a_failed_dispatch_is_still_a_delivery(self, recipient, error):
        """The row is saved, and the sweep dispatches what the view could not."""
        with patch(
            "core.mda.inbound.process_inbound_message_task.delay", side_effect=error
        ):
            assert (
                deliver_inbound_message(
                    recipient, self.PARSED, self.RAW, raise_unavailable=True
                )
                is True
            )
        row = models.InboundMessage.objects.get()
        # Old enough, the sweep takes it.
        models.InboundMessage.objects.filter(pk=row.pk).update(
            created_at=timezone.now() - timedelta(minutes=6),
            updated_at=timezone.now() - timedelta(minutes=6),
        )
        with patch(
            "core.mda.inbound_tasks.process_inbound_message_task.delay"
        ) as dispatch:
            process_inbound_messages_queue_task()
        dispatch.assert_called_once_with(str(row.pk))
