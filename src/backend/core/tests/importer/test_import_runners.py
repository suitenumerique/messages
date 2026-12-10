"""End-to-end tests for the four unified import runners.

These call the per-format runners in the ``mbox``/``eml``/``pst``/``imap``
modules directly (the same functions ``run_import_task`` dispatches to),
exercising real delivery, dedup, resume watermarks and is_sender/draft handling
against real sample archives and a mocked IMAP server.
"""

# pylint: disable=redefined-outer-name, unused-argument

import socket
from unittest.mock import MagicMock, patch

from django.core.files.storage import storages

import pytest
from jmap_email import parse_email

from core import enums, factories, models
from core.services.importer.channel import (
    create_import_channel,
    mark_finished,
    read_state,
    record_progress,
)
from core.services.importer.eml import run_eml
from core.services.importer.imap import IMAPFolderSelectError, run_imap
from core.services.importer.labels import compute_labels_and_flags
from core.services.importer.mbox import (
    _mbox_plan,
    run_mbox,
    strip_message_separator,
    unescape_from_lines,
)
from core.services.importer.pst import run_pst
from core.services.importer.tasks import run_import_task
from core.services.importer.utils import TransientImportError, deliver

pytestmark = pytest.mark.django_db


@pytest.fixture
def user():
    return factories.UserFactory()


@pytest.fixture
def mailbox():
    return factories.MailboxFactory()


def _upload_to_s3(content, file_key):
    """Upload raw content to the message-imports S3 bucket (real object storage)."""
    storage = storages["message-imports"]
    s3_client = storage.connection.meta.client
    s3_client.put_object(Bucket=storage.bucket_name, Key=file_key, Body=content)
    return file_key, storage, s3_client


def _upload_file_to_s3(path, file_key):
    """Upload a sample resource file to the message-imports S3 bucket."""
    with open(path, "rb") as f:
        content = f.read()
    return _upload_to_s3(content, file_key)


def _upload_pst_to_s3(filename):
    """Upload a test PST file to the message-imports S3 bucket."""
    storage = storages["message-imports"]
    s3_client = storage.connection.meta.client
    with open(f"core/tests/resources/{filename}", "rb") as f:
        content = f.read()
    file_key = f"test-pst-{filename}"
    s3_client.put_object(
        Bucket=storage.bucket_name,
        Key=file_key,
        Body=content,
        ContentType="application/vnd.ms-outlook",
    )
    return file_key, storage, s3_client


def _eml_bytes(
    *, frm, to="someone@elsewhere.com", subject="Hello", message_id="<m1@x>"
):
    return (
        f"From: {frm}\r\n"
        f"To: {to}\r\n"
        f"Subject: {subject}\r\n"
        f"Message-ID: {message_id}\r\n"
        "Date: Mon, 26 May 2025 20:13:44 +0200\r\n"
        "\r\n"
        "body\r\n"
    ).encode()


# --- run_eml --------------------------------------------------------------


class TestRunEml:
    def test_delivers_one_message(self, mailbox, user):
        key = "runner-eml/message.eml"
        _, storage, s3_client = _upload_file_to_s3(
            "core/tests/resources/message.eml", key
        )
        try:
            channel = create_import_channel(
                recipient=mailbox,
                user=user,
                source_type=enums.ImportSource.EML.value,
                file_key=key,
            )
            success, failure, total = run_eml(channel, {})
            assert (success, failure, total) == (1, 0, 1)
            message = models.Message.objects.get(channel=channel)
            # Import bodies go straight to the object-storage tier — a bulk
            # archive must not park its bytes in Postgres awaiting offload.
            assert (
                message.blob.storage_location
                == enums.BlobStorageLocationChoices.OBJECT_STORAGE
            )
            assert message.blob.raw_content is None
            assert message.blob.get_content()  # readable through the tier
        finally:
            s3_client.delete_object(Bucket=storage.bucket_name, Key=key)

    def test_from_equal_to_mailbox_marks_sender(self, mailbox, user):
        key = "runner-eml/sent.eml"
        _, storage, s3_client = _upload_to_s3(
            _eml_bytes(frm=str(mailbox), message_id="<sent@x>"), key
        )
        try:
            channel = create_import_channel(
                recipient=mailbox,
                user=user,
                source_type=enums.ImportSource.EML.value,
                file_key=key,
            )
            success, failure, total = run_eml(channel, {})
            assert (success, failure, total) == (1, 0, 1)
            message = models.Message.objects.get(channel=channel)
            assert message.is_sender is True
        finally:
            s3_client.delete_object(Bucket=storage.bucket_name, Key=key)

    def test_undeliverable_eml_counts_failure(self, mailbox, user):
        """A file deliver() rejects (jmap parses almost anything, so the
        reliable trigger is empty content) must land in ``failure`` — not
        crash, not report success."""
        key = "runner-eml/empty.eml"
        _, storage, s3_client = _upload_to_s3(b"", key)
        try:
            channel = create_import_channel(
                recipient=mailbox,
                user=user,
                source_type=enums.ImportSource.EML.value,
                file_key=key,
            )
            success, failure, total = run_eml(channel, {})
            assert (success, failure, total) == (0, 1, 1)
            assert not models.Message.objects.filter(channel=channel).exists()
        finally:
            s3_client.delete_object(Bucket=storage.bucket_name, Key=key)

    def test_oversized_eml_fails_run_with_explanatory_error(
        self, mailbox, user, settings
    ):
        """The size pre-check fails the whole run with a human-readable error
        (not a silent failure_count=1 on a COMPLETED run)."""
        settings.MAX_INCOMING_EMAIL_SIZE = 16
        key = "runner-eml/oversized.eml"
        _, storage, s3_client = _upload_to_s3(b"x" * 64, key)
        try:
            channel = create_import_channel(
                recipient=mailbox,
                user=user,
                source_type=enums.ImportSource.EML.value,
                file_key=key,
            )
            result = run_import_task(str(channel.id))
            assert result["status"] == "FAILURE"
            channel.refresh_from_db()
            run = channel.settings["import"]
            assert run["status"] == enums.ImportStatus.FAILED.value
            assert "File too large" in run["error"]
        finally:
            s3_client.delete_object(Bucket=storage.bucket_name, Key=key)

    def test_resume_with_cursor_is_noop(self, mailbox, user):
        key = "runner-eml/noop.eml"
        _, storage, s3_client = _upload_to_s3(_eml_bytes(frm="sender@example.com"), key)
        try:
            channel = create_import_channel(
                recipient=mailbox,
                user=user,
                source_type=enums.ImportSource.EML.value,
                file_key=key,
            )
            # A cursor >= 1 means the single eml was already delivered: the
            # runner returns the cached counts and delivers nothing new.
            success, failure, total = run_eml(
                channel, {"cursor": 1, "success": 1, "failure": 0}
            )
            assert (success, failure, total) == (1, 0, 1)
            assert models.Message.objects.filter(channel=channel).count() == 0
        finally:
            s3_client.delete_object(Bucket=storage.bucket_name, Key=key)

    def test_same_message_lands_in_two_mailboxes(self, user):
        """Cross-mailbox: dedup is per-mailbox, so the same message imported
        into two mailboxes yields one message in each."""
        mailbox_a = factories.MailboxFactory()
        mailbox_b = factories.MailboxFactory()
        key = "runner-eml/cross.eml"
        _, storage, s3_client = _upload_to_s3(
            _eml_bytes(frm="sender@example.com", message_id="<cross@x>"), key
        )
        try:
            for box in (mailbox_a, mailbox_b):
                channel = create_import_channel(
                    recipient=box,
                    user=user,
                    source_type=enums.ImportSource.EML.value,
                    file_key=key,
                )
                assert run_eml(channel, {})[0] == 1

            assert models.Message.objects.count() == 2
            assert (
                models.Message.objects.filter(
                    thread__accesses__mailbox=mailbox_a
                ).count()
                == 1
            )
            assert (
                models.Message.objects.filter(
                    thread__accesses__mailbox=mailbox_b
                ).count()
                == 1
            )
        finally:
            s3_client.delete_object(Bucket=storage.bucket_name, Key=key)


class TestDeliverGuards:
    """deliver() is the only source of per-item ``failure`` counts: its two
    rejection branches must actually reject."""

    def test_oversized_message_is_rejected(self, mailbox, user, settings):
        settings.MAX_INCOMING_EMAIL_SIZE = 8
        channel = create_import_channel(
            recipient=mailbox,
            user=user,
            source_type=enums.ImportSource.MBOX.value,
            file_key="k",
        )
        assert deliver(b"x" * 64, mailbox, channel) is False
        assert not models.Message.objects.filter(channel=channel).exists()

    def test_unparseable_message_is_rejected(self, mailbox, user):
        """jmap's parser is lenient (binary junk still yields a body-only
        message); empty bytes are the case it genuinely refuses."""
        channel = create_import_channel(
            recipient=mailbox,
            user=user,
            source_type=enums.ImportSource.MBOX.value,
            file_key="k",
        )
        assert deliver(b"", mailbox, channel) is False
        assert not models.Message.objects.filter(channel=channel).exists()


# --- run_mbox -------------------------------------------------------------


class TestRunMbox:
    def test_imports_every_message(self, mailbox, user):
        key = "runner-mbox/messages.mbox"
        _, storage, s3_client = _upload_file_to_s3(
            "core/tests/resources/messages.mbox", key
        )
        try:
            channel = create_import_channel(
                recipient=mailbox,
                user=user,
                source_type=enums.ImportSource.MBOX.value,
                file_key=key,
            )
            success, failure, total = run_mbox(channel, {})
            assert total == 3
            assert success == 3
            assert failure == 0
            assert models.Message.objects.filter(channel=channel).count() == 3
        finally:
            s3_client.delete_object(Bucket=storage.bucket_name, Key=key)

    def test_resume_delivers_only_remaining_without_duplicates(self, mailbox, user):
        key = "runner-mbox/resume.mbox"
        _, storage, s3_client = _upload_file_to_s3(
            "core/tests/resources/messages.mbox", key
        )
        try:
            channel = create_import_channel(
                recipient=mailbox,
                user=user,
                source_type=enums.ImportSource.MBOX.value,
                file_key=key,
            )
            # Resume as if the first two messages were already delivered: only
            # the last one (plan index 2) should be imported now.
            success, _failure, total = run_mbox(
                channel, {"cursor": 2, "success": 2, "failure": 0}
            )
            assert total == 3
            assert success == 3  # 2 carried over + 1 delivered now
            assert models.Message.objects.filter(channel=channel).count() == 1

            # A full re-run must not create duplicates (dedup by mime_id).
            run_mbox(channel, {})
            assert models.Message.objects.filter(channel=channel).count() == 3
        finally:
            s3_client.delete_object(Bucket=storage.bucket_name, Key=key)

    def test_plan_ordering_is_stable(self, mailbox, user):
        key = "runner-mbox/plan.mbox"
        _, storage, s3_client = _upload_file_to_s3(
            "core/tests/resources/messages.mbox", key
        )
        try:
            plan = _mbox_plan(key)
            assert plan == _mbox_plan(key)
            # Each locator is a distinct, well-formed byte range (the plan is
            # date-ordered, so offsets need not be monotonic — but a duplicate
            # or inverted range would corrupt the resume cursor's message set).
            starts = [item["start"] for item in plan]
            assert len(set(starts)) == len(starts) == 3
            assert all(item["end"] >= item["start"] for item in plan)
        finally:
            s3_client.delete_object(Bucket=storage.bucket_name, Key=key)


class TestMozillaStatusImport:
    """Reading Thunderbird's own flags out of an mbox it wrote."""

    @staticmethod
    def _mbox(status):
        return (
            b"From - Mon Jan  1 00:00:00 2024\r\n"
            b"X-Mozilla-Status: " + status + b"\r\n"
            b"X-Mozilla-Status2: 00000000\r\n"
            b"From: sender@example.com\r\n"
            b"To: someone@example.com\r\n"
            b"Subject: From Thunderbird\r\n"
            b"Message-ID: <moz-" + status + b"@example.com>\r\n"
            b"Date: Mon, 1 Jan 2024 00:00:00 +0000\r\n"
            b"\r\n"
            b"body\r\n"
            b"\r\n"
        )

    def _import(self, mailbox, user, status):
        key = f"runner-mbox/moz-{status.decode()}.mbox"
        _, storage, s3_client = _upload_to_s3(self._mbox(status), key)
        try:
            channel = create_import_channel(
                recipient=mailbox,
                user=user,
                source_type=enums.ImportSource.MBOX.value,
                file_key=key,
            )
            assert run_mbox(channel, {}) == (1, 0, 1)
            message = models.Message.objects.get(channel=channel)
            return models.ThreadAccess.objects.get(
                thread=message.thread, mailbox=mailbox
            )
        finally:
            s3_client.delete_object(Bucket=storage.bucket_name, Key=key)

    def test_read_and_marked_are_applied(self, mailbox, user):
        """0x0001 Read | 0x0004 Marked. A Thunderbird mbox carries this state
        nowhere else: it writes no X-Keywords and no labels."""
        access = self._import(mailbox, user, b"0005")
        assert access.read_at is not None
        assert access.starred_at is not None

    def test_unset_flags_leave_the_message_unread(self, mailbox, user):
        access = self._import(mailbox, user, b"0000")
        assert access.read_at is None
        assert access.starred_at is None

    def test_unparseable_status_is_ignored(self, mailbox, user):
        access = self._import(mailbox, user, b"zzzz")
        assert access.read_at is None
        assert access.starred_at is None

    @staticmethod
    def _flags(raw, imap_labels=None, imap_flags=None):
        _labels, flags = compute_labels_and_flags(
            parse_email(raw), imap_labels, imap_flags
        )
        return flags

    def test_label_headers_win_over_mozilla_status(self):
        """Takeout and our own exports carry the mailbox state in X-Gmail-Labels.
        An X-Mozilla-Status next to it came with the message from its sender
        (Mozilla bug 196749), wherever it sits, and must not override it."""
        raw = (
            b"X-Mozilla-Status: 0005\r\n"
            b"X-Gmail-Labels: Inbox, Unread\r\n"
            b"From: sender@example.com\r\n"
            b"Subject: s\r\n"
            b"Message-ID: <sent-status@example.com>\r\n"
            b"\r\n"
            b"body\r\n"
        )
        flags = self._flags(raw)
        assert flags["is_unread"] is True
        assert "_starred" not in flags

    @pytest.mark.parametrize("value", [b"", b" ", b'""'])
    def test_empty_label_header_still_wins_over_mozilla_status(self, value):
        """The header is there: its writer describes the state, with no label."""
        raw = (
            b"X-Mozilla-Status: 0005\r\n"
            b"X-Gmail-Labels:" + value + b"\r\n"
            b"From: sender@example.com\r\n"
            b"Subject: s\r\n"
            b"Message-ID: <empty-labels@example.com>\r\n"
            b"\r\n"
            b"body\r\n"
        )
        flags = self._flags(raw)
        assert "is_unread" not in flags
        assert "_starred" not in flags

    @pytest.mark.parametrize("header", [b"X-Gmail-Labels: Opened\r\n", b""])
    @pytest.mark.parametrize(
        ("imap_labels", "imap_flags", "is_sender"),
        [
            (["Sent"], ["\\Flagged"], False),
            (["INBOX"], ["\\Flagged"], True),
            (["INBOX"], ["\\Draft"], False),
            (["Unread"], ["\\Flagged"], True),
        ],
    )
    def test_imap_sent_mail_and_drafts_are_read_as_before(
        self, header, imap_labels, imap_flags, is_sender
    ):
        """For sources reporting flags themselves, a read-state label in the
        message changes nothing: sent mail and drafts are read."""
        raw = (
            header + b"From: sender@example.com\r\n"
            b"Subject: s\r\nMessage-ID: <imap-read@example.com>\r\n\r\nbody\r\n"
        )
        _labels, flags = compute_labels_and_flags(
            parse_email(raw), imap_labels, imap_flags, is_sender=is_sender
        )
        assert flags["is_unread"] is False

    @pytest.mark.parametrize("value", [b"-1", b"0x05", b"0_05", b"05", b"00005"])
    def test_status_must_be_four_hex_digits(self, value):
        """Thunderbird writes, and reads, exactly 4 hex digits."""
        raw = self._mbox(value).split(b"\r\n", 1)[1]
        flags = self._flags(raw)
        assert "is_unread" not in flags
        assert "_starred" not in flags

    def test_only_the_first_status_counts_even_when_empty(self):
        """A later copy came with the message: an empty first one does not
        hand the decision over to it."""
        raw = (
            b"X-Mozilla-Status:\r\n"
            b"From: sender@example.com\r\n"
            b"X-Mozilla-Status: 0005\r\n"
            b"Subject: s\r\n"
            b"Message-ID: <empty-status@example.com>\r\n"
            b"\r\n"
            b"body\r\n"
        )
        flags = self._flags(raw)
        assert "is_unread" not in flags
        assert "_starred" not in flags

    def test_pop3_account_headers_before_the_status(self):
        """Thunderbird's POP3 code writes X-Account-Key and X-UIDL before its
        status (nsPop3Sink.cpp), so the status is not the first header."""
        raw = (
            b"X-Account-Key: account2\r\n"
            b"X-UIDL: 0000abcd\r\n"
            b"X-Mozilla-Status: 0005\r\n"
            b"X-Mozilla-Status2: 00000000\r\n"
            b"From: sender@example.com\r\n"
            b"Subject: s\r\n"
            b"Message-ID: <pop3-status@example.com>\r\n"
            b"\r\n"
            b"body\r\n"
        )
        flags = self._flags(raw)
        assert flags["is_unread"] is False
        assert flags["_starred"] is True

    def test_imap_flags_win_even_when_empty(self):
        """An unread, unflagged IMAP message has no flags at all: the server is
        still authoritative, the header is not consulted."""
        raw = self._mbox(b"0005").split(b"\r\n", 1)[1]
        flags = self._flags(raw, imap_labels=["INBOX"], imap_flags=[])
        assert flags.get("is_unread", True) is True
        assert "_starred" not in flags
        flags = self._flags(raw, imap_labels=["INBOX"], imap_flags=["\\Seen"])
        assert flags["is_unread"] is False
        assert "_starred" not in flags


class TestUnescapeFromLines:
    """Reversing the mbox "From " escaping (mboxrd read rule)."""

    def test_strips_exactly_one_marker(self):
        assert (
            unescape_from_lines(
                b"Body\n>From here\n>>From quoted\n>>>From twice quoted\n"
            )
            == b"Body\nFrom here\n>From quoted\n>>From twice quoted\n"
        )

    def test_leaves_everything_else_alone(self):
        content = (
            b"From: someone@example.com\n"
            b"\n"
            b"From here, unescaped by the writer\n"
            b"> From with a space after the marker\n"
            b"not at line start: >From x\n"
            b">Fromage\n"
        )
        assert unescape_from_lines(content) == content

    def test_handles_crlf_line_endings(self):
        assert (
            unescape_from_lines(b"Body\r\n>From here\r\n") == b"Body\r\nFrom here\r\n"
        )


class TestStripMessageSeparator:
    """Dropping the blank line that separates two mbox messages."""

    def test_strips_one_blank_line(self):
        assert strip_message_separator(b"Body\n\n") == b"Body\n"
        assert strip_message_separator(b"Body\r\n\r\n") == b"Body\r\n"

    def test_keeps_a_body_that_ends_on_a_blank_line(self):
        # "Body\n" + an empty last body line + the separator
        assert strip_message_separator(b"Body\n\n\n") == b"Body\n\n"

    def test_leaves_content_without_a_separator_alone(self):
        assert strip_message_separator(b"Body\n") == b"Body\n"
        assert strip_message_separator(b"Body") == b"Body"


# --- run_pst --------------------------------------------------------------


class TestRunPst:
    def test_sample_pst_imports_message(self, mailbox, user):
        file_key, storage, s3_client = _upload_pst_to_s3("sample.pst")
        try:
            channel = create_import_channel(
                recipient=mailbox,
                user=user,
                source_type=enums.ImportSource.PST.value,
                file_key=file_key,
            )
            success, failure, total = run_pst(channel, {})
            assert total == 1
            assert success == 1
            assert failure == 0

            message = models.Message.objects.get(channel=channel)
            assert message.sender.email == "from@domain.com"
            recipient_emails = sorted(r.contact.email for r in message.recipients.all())
            assert "to1@domain.com" in recipient_emails
            assert "cc1@domain.com" in recipient_emails
        finally:
            s3_client.delete_object(Bucket=storage.bucket_name, Key=file_key)

    def test_resume_from_cursor_delivers_only_remaining(self, mailbox, user):
        """PST resume: the deterministic plan + positional cursor mean a resumed
        run only delivers messages past the cursor."""
        file_key, storage, s3_client = _upload_pst_to_s3("Outlook.pst")
        try:
            channel = create_import_channel(
                recipient=mailbox,
                user=user,
                source_type=enums.ImportSource.PST.value,
                file_key=file_key,
            )
            success, failure, total = run_pst(
                channel, {"cursor": 7, "success": 7, "failure": 0}
            )
            assert (success, failure, total) == (14, 0, 14)
            # Only the 7 messages past the cursor were actually delivered.
            assert models.Message.objects.filter(channel=channel).count() == 7
        finally:
            s3_client.delete_object(Bucket=storage.bucket_name, Key=file_key)

    def test_unreadable_pst_fails_run_with_dedicated_marker(self, mailbox, user):
        """A corrupt/garbage PST must fail the run with the ``PST_UNREADABLE``
        marker in the durable error — the import modal matches that marker to
        show its dedicated "retrying will not help" message."""
        file_key, storage, s3_client = _upload_to_s3(
            b"this is not a pst file" * 1024, "test-pst-garbage.pst"
        )
        try:
            channel = create_import_channel(
                recipient=mailbox,
                user=user,
                source_type=enums.ImportSource.PST.value,
                file_key=file_key,
            )
            result = run_import_task(str(channel.id))
            assert result["status"] == "FAILURE"
            channel.refresh_from_db()
            run = channel.settings["import"]
            assert run["status"] == enums.ImportStatus.FAILED.value
            assert "PST_UNREADABLE" in run["error"]
        finally:
            s3_client.delete_object(Bucket=storage.bucket_name, Key=file_key)

    def test_outlook_pst_marks_sent_folder_as_sender(self, mailbox, user):
        file_key, storage, s3_client = _upload_pst_to_s3("Outlook.pst")
        try:
            channel = create_import_channel(
                recipient=mailbox,
                user=user,
                source_type=enums.ImportSource.PST.value,
                file_key=file_key,
            )
            success, failure, total = run_pst(channel, {})
            # 8 Inbox + 6 Sent Items; Calendar/Contacts/Tasks skipped.
            assert total == 14
            assert success > 0
            assert failure == 0

            subjects = list(
                models.Message.objects.filter(channel=channel).values_list(
                    "subject", flat=True
                )
            )
            assert "Multiple attachments" in subjects

            # Exactly the 6 Sent-Items messages are marked as sent by the
            # mailbox — and the 8 Inbox ones are not.
            assert (success, failure) == (14, 0)
            assert (
                models.Message.objects.filter(channel=channel, is_sender=True).count()
                == 6
            )
            assert (
                models.Message.objects.filter(channel=channel, is_sender=False).count()
                == 8
            )
        finally:
            s3_client.delete_object(Bucket=storage.bucket_name, Key=file_key)


# --- run_imap -------------------------------------------------------------


def _imap_channel(mailbox, user, username="test@example.com"):
    return create_import_channel(
        recipient=mailbox,
        user=user,
        source_type=enums.ImportSource.IMAP.value,
        imap_credentials={
            "imap_server": "imap.example.com",
            "imap_port": 993,
            "username": username,
            "password": "password123",
            "use_ssl": True,
        },
    )


def _patch_imap(uid_map, folders=("INBOX",), uidvalidity=1):
    """Patch the IMAP helpers run_imap imports.

    ``uid_map`` maps folder -> {uid: (flags, raw_bytes)}.
    Returns a list of patchers the caller enters via ExitStack-like ``with``.
    """
    search = {folder: sorted(uid_map.get(folder, {})) for folder in folders}

    def _uid_search_all(_conn, folder, since_uid=0):
        return [u for u in search.get(folder, []) if u > since_uid]

    def _uid_fetch(_conn, uid):
        for per_folder in uid_map.values():
            if uid in per_folder:
                return per_folder[uid]
        raise AssertionError(f"unexpected uid {uid}")

    return [
        patch("core.services.importer.imap.IMAPConnectionManager"),
        patch(
            "core.services.importer.imap.get_selectable_folders",
            return_value=dict.fromkeys(folders, "/"),
        ),
        patch(
            "core.services.importer.imap.create_folder_mapping",
            return_value={f: f for f in folders},
        ),
        patch(
            "core.services.importer.imap.get_folder_uidvalidity",
            return_value=uidvalidity,
        ),
        # run_imap re-selects each folder before its fetch pass (the planning
        # pass leaves the last-searched folder selected).
        patch(
            "core.services.importer.imap.select_imap_folder",
            return_value=True,
        ),
        patch(
            "core.services.importer.imap.uid_search_all",
            side_effect=_uid_search_all,
        ),
        patch(
            "core.services.importer.imap.uid_fetch_message",
            side_effect=_uid_fetch,
        ),
    ]


def _run_with_patches(patchers, fn):
    entered = [p.start() for p in patchers]
    try:
        return fn()
    finally:
        for p in patchers:
            p.stop()
        del entered


class TestRunImap:
    def test_delivers_messages_and_writes_watermark(self, mailbox, user):
        msg1 = _eml_bytes(frm="sender@example.com", subject="One", message_id="<i1@x>")
        msg2 = _eml_bytes(frm="sender@example.com", subject="Two", message_id="<i2@x>")
        uid_map = {"INBOX": {1: (["\\Seen"], msg1), 2: (["\\Seen"], msg2)}}
        channel = _imap_channel(mailbox, user)

        patchers = _patch_imap(uid_map)
        success, failure, total = _run_with_patches(
            patchers, lambda: run_imap(channel, {})
        )
        assert (success, failure, total) == (2, 0, 2)
        assert models.Message.objects.filter(channel=channel).count() == 2

        # Per-folder UID watermark is written to the live Redis state — and
        # ONLY there: folder names are remote-controlled, so the watermark must
        # never bloat the durable channel row (eviction just means a re-scan).
        state = read_state(channel.id)
        assert state["folders"]["INBOX"] == {"uidvalidity": 1, "last_uid": 2}
        channel.refresh_from_db()
        assert "folders" not in channel.settings["import"]

    @staticmethod
    def _import_dotted_folder(channel, folder):
        """Import one message from ``folder``, listed by a server nesting its
        folders on ``.``, with the real LIST parsing and folder mapping."""
        raw = _eml_bytes(frm="s@example.com", subject="One", message_id="<n1@x>")
        patchers = _patch_imap({folder: {1: ([], raw)}}, folders=(folder,))
        manager = MagicMock()
        manager.__enter__.return_value.list.return_value = (
            "OK",
            [f'(\\HasNoChildren) "." "{folder}"'.encode()],
        )
        patchers[:3] = [
            patch(
                "core.services.importer.imap.IMAPConnectionManager",
                return_value=manager,
            )
        ]
        result = _run_with_patches(patchers, lambda: run_imap(channel, {}))
        assert result == (1, 0, 1)
        return models.Message.objects.get(channel=channel)

    @pytest.mark.parametrize(
        "folder",
        [
            "Archive.Label.Sous Label",
            "INBOX.Archive.Label.Sous Label",
            "INBOX.INBOX.Archive.Label.Sous Label",
        ],
    )
    def test_folder_hierarchy_becomes_nested_labels(self, mailbox, user, folder):
        """A server nesting its folders on another delimiter than ``/`` yields
        a label tree, not one flat label named after the whole path."""
        message = self._import_dotted_folder(_imap_channel(mailbox, user), folder)

        assert set(mailbox.labels.values_list("name", flat=True)) == {
            "Archive",
            "Archive/Label",
            "Archive/Label/Sous Label",
        }
        assert [label.name for label in message.thread.labels.all()] == [
            "Archive/Label/Sous Label"
        ]

    @pytest.mark.parametrize("prefix", ["", "INBOX.", "INBOX.INBOX."])
    @pytest.mark.parametrize(
        ("name", "flag"),
        [
            ("Drafts", "is_draft"),
            ("Sent", "is_sender"),
            ("Trash", "is_trashed"),
            ("Junk", "is_spam"),
        ],
    )
    def test_special_folder_sets_the_message_flag(
        self, mailbox, user, prefix, name, flag
    ):
        """Special folders are recognized wherever the server roots them, and
        leave no label behind."""
        message = self._import_dotted_folder(
            _imap_channel(mailbox, user), f"{prefix}{name}"
        )

        assert {
            field
            for field in ("is_draft", "is_sender", "is_trashed", "is_spam")
            if getattr(message, field)
        } == {flag}
        assert not mailbox.labels.exists()

    def test_transient_fetch_failure_does_not_advance_watermark(self, mailbox, user):
        """A fetch that raises must leave the watermark below the failed UID (so
        a resume retries it — no silent loss) and surface a TransientImportError."""
        msg1 = _eml_bytes(frm="s@example.com", subject="One", message_id="<t1@x>")
        uid_map = {"INBOX": {1: (["\\Seen"], msg1), 2: (["\\Seen"], b"unused")}}

        def _flaky_fetch(_conn, uid):
            if uid == 2:
                raise TimeoutError("fetch blip")
            return uid_map["INBOX"][uid]

        channel = _imap_channel(mailbox, user)
        patchers = _patch_imap(uid_map)
        # Swap the fetch patcher for our flaky one (it's the last in the list).
        patchers[-1] = patch(
            "core.services.importer.imap.uid_fetch_message",
            side_effect=_flaky_fetch,
        )
        with pytest.raises(TransientImportError):
            _run_with_patches(patchers, lambda: run_imap(channel, {}))

        # uid 1 was delivered; the watermark stopped at 1, NOT 2.
        assert models.Message.objects.filter(channel=channel).count() == 1
        state = read_state(channel.id)
        assert state["folders"]["INBOX"]["last_uid"] == 1

    def test_missing_uidvalidity_imports_with_full_rescan(self, mailbox, user):
        """A folder whose STATUS fails (no UIDVALIDITY) is still imported —
        with a full re-scan each run, deduped instead of silently skipped."""
        msg1 = _eml_bytes(frm="s@example.com", subject="One", message_id="<u1@x>")
        msg2 = _eml_bytes(frm="s@example.com", subject="Two", message_id="<u2@x>")
        uid_map = {"INBOX": {1: (["\\Seen"], msg1), 2: ([], msg2)}}

        channel = _imap_channel(mailbox, user)
        success, failure, total = _run_with_patches(
            _patch_imap(uid_map, uidvalidity=None), lambda: run_imap(channel, {})
        )
        assert (success, failure, total) == (2, 0, 2)
        assert models.Message.objects.filter(channel=channel).count() == 2

        # Second run: the watermark can't be trusted without UIDVALIDITY, so
        # everything is re-scanned — and deduped down to zero new messages.
        state = read_state(channel.id)
        success, failure, total = _run_with_patches(
            _patch_imap(uid_map, uidvalidity=None),
            lambda: run_imap(channel, state),
        )
        assert models.Message.objects.filter(channel=channel).count() == 2

    def test_second_run_with_watermark_adds_nothing(self, mailbox, user):
        msg1 = _eml_bytes(frm="sender@example.com", subject="One", message_id="<j1@x>")
        msg2 = _eml_bytes(frm="sender@example.com", subject="Two", message_id="<j2@x>")
        uid_map = {"INBOX": {1: (["\\Seen"], msg1), 2: (["\\Seen"], msg2)}}
        channel = _imap_channel(mailbox, user)

        _run_with_patches(_patch_imap(uid_map), lambda: run_imap(channel, {}))
        assert models.Message.objects.filter(channel=channel).count() == 2

        # Resume with the prior watermark: uid_search returns the same UIDs but
        # all are <= last_uid, so nothing new is fetched and total is unchanged.
        prior = {
            "folders": {"INBOX": {"uidvalidity": 1, "last_uid": 2}},
            "success": 2,
            "failure": 0,
            "total": 2,
        }
        success, failure, total = _run_with_patches(
            _patch_imap(uid_map), lambda: run_imap(channel, prior)
        )
        assert (success, failure, total) == (2, 0, 2)
        assert models.Message.objects.filter(channel=channel).count() == 2

    def test_duplicate_recipients_are_deduplicated(self, mailbox, user):
        raw = (
            "From: sender@example.com\r\n"
            "To: recipient@example.com, recipient@example.com\r\n"
            "Cc: cc@example.com, cc@example.com\r\n"
            "Subject: Dupes\r\n"
            "Message-ID: <dupes@x>\r\n"
            "Date: Mon, 26 May 2025 20:13:44 +0200\r\n"
            "\r\n"
            "body\r\n"
        ).encode()
        uid_map = {"INBOX": {1: (["\\Seen"], raw)}}
        channel = _imap_channel(mailbox, user)

        success, _failure, _total = _run_with_patches(
            _patch_imap(uid_map), lambda: run_imap(channel, {})
        )
        assert success == 1
        message = models.Message.objects.get(channel=channel)
        emails = [r.contact.email for r in message.recipients.all()]
        assert len(emails) == len(set(emails))
        assert (
            message.recipients.filter(type=enums.MessageRecipientTypeChoices.TO).count()
            == 1
        )
        assert (
            message.recipients.filter(type=enums.MessageRecipientTypeChoices.CC).count()
            == 1
        )

    def test_draft_flag_leaves_recipients_unsent(self, mailbox, user):
        raw = (
            "From: sender@example.com\r\n"
            "To: r1@example.com, r2@example.com\r\n"
            "Cc: cc@example.com\r\n"
            "Subject: Draft Message\r\n"
            "Message-ID: <draft@x>\r\n"
            "Date: Mon, 26 May 2025 20:13:44 +0200\r\n"
            "\r\n"
            "draft body\r\n"
        ).encode()
        uid_map = {"INBOX": {1: (["\\Draft"], raw)}}
        channel = _imap_channel(mailbox, user)

        _run_with_patches(_patch_imap(uid_map), lambda: run_imap(channel, {}))
        message = models.Message.objects.get(channel=channel)
        assert message.is_draft is True
        recipients = message.recipients.all()
        assert recipients.count() == 3
        for recipient in recipients:
            assert recipient.delivery_status is None

    def test_non_draft_recipients_are_marked_sent(self, mailbox, user):
        raw = _eml_bytes(
            frm="sender@example.com",
            to="recipient@example.com",
            subject="Regular",
            message_id="<regular@x>",
        )
        uid_map = {"INBOX": {1: (["\\Seen"], raw)}}
        channel = _imap_channel(mailbox, user)

        _run_with_patches(_patch_imap(uid_map), lambda: run_imap(channel, {}))
        message = models.Message.objects.get(channel=channel)
        assert message.is_draft is False
        recipient = message.recipients.get()
        assert (
            recipient.delivery_status
            == enums.MessageDeliveryStatusChoices.SENT_EXTERNAL
        )

    def test_reselect_failure_is_permanent_not_silent(self, mailbox, user):
        """A folder that fails to re-select before its fetch pass must raise
        (permanent) rather than be skipped: skipping would let a oneshot run
        end COMPLETED with the folder's mail silently missing forever, and a
        transient error would hide the refusal behind the stall budget."""
        raw = _eml_bytes(frm="sender@example.com", subject="X", message_id="<rs@x>")
        uid_map = {"INBOX": {1: ([], raw)}}
        channel = _imap_channel(mailbox, user)

        def run():
            with patch(
                "core.services.importer.imap.select_imap_folder",
                return_value=False,
            ):
                with pytest.raises(IMAPFolderSelectError):
                    run_imap(channel, {})

        _run_with_patches(_patch_imap(uid_map), run)
        # Nothing delivered, watermark untouched: the retry loses nothing.
        assert not models.Message.objects.filter(channel=channel).exists()

    def _run_with_unselectable(self, channel, uid_map, *, may_hold_mail):
        """Run with ``dovecot.sieve`` listed but refused at SELECT, as Dovecot
        does when its mbox root is the home directory."""
        folders = ("INBOX", "dovecot.sieve")
        patchers = [
            p
            for p in _patch_imap(uid_map, folders=folders)
            if p.attribute != "uid_search_all"
        ]
        search = {f: sorted(uid_map.get(f, {})) for f in folders}

        def _uid_search_all(_conn, folder, since_uid=0):
            if folder == "dovecot.sieve":
                raise IMAPFolderSelectError(f"Cannot select IMAP folder {folder}")
            return [u for u in search[folder] if u > since_uid]

        patchers += [
            patch(
                "core.services.importer.imap.uid_search_all",
                side_effect=_uid_search_all,
            ),
            patch(
                "core.services.importer.imap.folder_may_hold_mail",
                return_value=may_hold_mail,
            ),
        ]
        return _run_with_patches(patchers, lambda: run_imap(channel, {}))

    def test_unselectable_folder_without_mail_is_skipped(self, mailbox, user):
        """A listed entry the server refuses to SELECT and reports no message
        for (e.g. a Sieve script) must not fail the whole import."""
        raw = _eml_bytes(frm="sender@example.com", subject="X", message_id="<ds@x>")
        uid_map = {"INBOX": {1: ([], raw)}}
        channel = _imap_channel(mailbox, user)

        result = self._run_with_unselectable(channel, uid_map, may_hold_mail=False)
        assert result == (1, 0, 1)
        assert models.Message.objects.filter(channel=channel).count() == 1
        state = read_state(channel.id)
        assert "dovecot.sieve" not in state["folders"]
        assert state["skipped_folders"] == ["dovecot.sieve"]
        assert state["skipped_folders_count"] == 1

    def test_skipped_folders_are_reset_each_pass(self, mailbox, user):
        """Each pass re-plans every folder: a folder skipped by a previous
        pass must not stay reported once it no longer is."""
        raw = _eml_bytes(frm="sender@example.com", subject="X", message_id="<rp@x>")
        uid_map = {"INBOX": {1: ([], raw)}}
        channel = _imap_channel(mailbox, user)
        record_progress(
            channel.id, success=0, failure=0, skipped_folders=["dovecot.sieve"]
        )

        _run_with_patches(_patch_imap(uid_map), lambda: run_imap(channel, {}))
        assert read_state(channel.id)["skipped_folders"] == []

    def test_unselectable_folder_with_mail_stays_permanent(self, mailbox, user):
        """When STATUS reports messages, skipping would silently lose them:
        the refused SELECT still fails the run."""
        raw = _eml_bytes(frm="sender@example.com", subject="X", message_id="<dm@x>")
        uid_map = {"INBOX": {1: ([], raw)}}
        channel = _imap_channel(mailbox, user)

        with pytest.raises(IMAPFolderSelectError, match="dovecot.sieve"):
            self._run_with_unselectable(channel, uid_map, may_hold_mail=True)
        assert not models.Message.objects.filter(channel=channel).exists()

    def test_pass_failing_before_planning_ends_reports_no_stale_folders(
        self, mailbox, user
    ):
        """A pass that fails while planning must not leave the previous pass's
        skipped folders in the failed run's durable snapshot."""
        uid_map = {"INBOX": {}}
        channel = _imap_channel(mailbox, user)
        record_progress(channel.id, success=0, failure=0, skipped_folders=["Old"])

        with pytest.raises(IMAPFolderSelectError):
            self._run_with_unselectable(channel, uid_map, may_hold_mail=True)
        mark_finished(
            channel, status=enums.ImportStatus.FAILED.value, success=0, failure=0
        )
        channel.refresh_from_db()
        assert not channel.settings["import"]["skipped_folders"]

    def test_connection_error_is_transient(self, mailbox, user):
        """A connect-time network failure (DNS, socket timeout) is exactly as
        transient as a mid-run fetch failure: it must map to
        TransientImportError (retry budget) rather than terminally FAILING —
        and permanently disabling — a continuous poller over one blip."""
        channel = _imap_channel(mailbox, user)
        with patch("core.services.importer.imap.IMAPConnectionManager") as mgr:
            mgr.return_value.__enter__.side_effect = socket.gaierror("dns down")
            with pytest.raises(TransientImportError):
                run_imap(channel, {})


# --- _collect_pst_plan cancellation -----------------------------------------


def test_collect_pst_plan_propagates_cancel():
    """The cancel raised by beat()/on_progress during the PST pre-scan must
    unwind the run — not be swallowed by the corrupt-folder except blocks,
    which would keep the worker scanning (and holding the run lock) for the
    rest of the archive."""
    from core.services.importer import pst as pst_module
    from core.services.importer.channel import ImportCancelled

    folder = MagicMock()
    folder.number_of_sub_messages = 3
    folder.number_of_sub_folders = 0
    folder.name = "Inbox"
    root = MagicMock()
    root.number_of_sub_folders = 1
    root.get_sub_folder.return_value = folder

    def cancelling_beat():
        raise ImportCancelled()

    with (
        patch.object(pst_module, "_find_ipm_subtree", return_value=root),
        patch.object(pst_module, "build_well_known_folder_map", return_value={}),
        patch.object(pst_module, "_is_email_folder", return_value=True),
        patch.object(
            pst_module, "_get_folder_type", return_value=pst_module.FOLDER_TYPE_NORMAL
        ),
    ):
        with pytest.raises(ImportCancelled):
            pst_module._collect_pst_plan(MagicMock(), {}, on_progress=cancelling_beat)
