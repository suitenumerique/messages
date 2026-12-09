"""Tests for calendar API views using a real in-process Radicale CalDAV server."""
# pylint: disable=redefined-outer-name, unused-argument, protected-access, missing-function-docstring, too-many-lines

import datetime as _dt
import hashlib
import shutil
import tempfile
import threading
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import mock
from urllib.parse import quote
from wsgiref.simple_server import WSGIRequestHandler, make_server

from django.conf import settings as django_settings
from django.core.cache import cache

import jwt
import pytest
import radicale.app
import radicale.config
import requests
import requests.adapters
from celery.exceptions import SoftTimeLimitExceeded
from django_redis.exceptions import ConnectionInterrupted
from icalendar import Calendar as ICalendar
from jmap_email import parse_email
from redis.exceptions import ConnectionError as RedisConnectionError
from rest_framework.test import APIClient

from core import factories, models
from core.enums import ChannelTypes, InboundOrigin, MailboxRoleChoices
from core.mda.inbound import deliver_inbound_message
from core.mda.inbound_tasks import _enqueue_itip_reply
from core.services.calendar.ics_rebuild import rebuild_for_storage
from core.services.calendar.reply import parse_reply
from core.services.calendar.service import (
    CalDAVError,
    CalDAVService,
    CalDAVTransientError,
)
from core.services.calendar.tasks import (
    _apply_reply_lock_key,
    _lock_busy_delay,
    calendar_apply_reply_task,
)


class _SilentHandler(WSGIRequestHandler):
    """Suppress Radicale request logs during tests."""

    def log_message(self, format, *args):  # pylint: disable=redefined-builtin
        pass


@pytest.fixture()
def radicale_server():
    """Start a real Radicale CalDAV server in a background thread."""
    tmpdir = tempfile.mkdtemp()
    configuration = radicale.config.load()
    configuration.update(
        {
            "storage": {
                "filesystem_folder": tmpdir,
                "type": "multifilesystem_nolock",
            },
            "auth": {"type": "none"},
        },
        "test",
    )

    app = radicale.app.Application(configuration)
    server = make_server("localhost", 0, app, handler_class=_SilentHandler)
    port = server.server_address[1]

    thread = threading.Thread(target=server.serve_forever)
    thread.daemon = True
    thread.start()

    yield f"http://localhost:{port}"

    server.shutdown()
    thread.join(timeout=5)
    shutil.rmtree(tmpdir, ignore_errors=True)


RADICALE_USER = "testuser"
RADICALE_PASSWORD = "testpass"


def _mkcalendar(url, display_name, auth):
    """Create a calendar on a CalDAV server via MKCALENDAR."""
    body = (
        '<?xml version="1.0"?>'
        '<c:mkcalendar xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
        "<d:set><d:prop>"
        f"<d:displayname>{display_name}</d:displayname>"
        "</d:prop></d:set>"
        "</c:mkcalendar>"
    )
    resp = requests.request(
        "MKCALENDAR",
        url,
        data=body.encode("utf-8"),
        auth=auth,
        headers={"Content-Type": "application/xml; charset=utf-8"},
        timeout=5,
    )
    resp.raise_for_status()


def _put_event(calendar_url, uid, ics, auth):
    resp = requests.put(
        calendar_url.rstrip("/") + f"/{uid}.ics",
        data=ics.encode("utf-8"),
        auth=auth,
        headers={"Content-Type": "text/calendar; charset=utf-8"},
        timeout=5,
    )
    resp.raise_for_status()


@pytest.fixture()
def radicale_with_calendar(radicale_server):
    """Create a default calendar on the Radicale server.

    Returns (calendar_url, put_event_callable).
    """
    calendar_url = f"{radicale_server}/{RADICALE_USER}/test-cal/"
    _mkcalendar(
        calendar_url,
        "Test Calendar",
        auth=(RADICALE_USER, RADICALE_PASSWORD),
    )

    def put_event(uid, ics):
        _put_event(calendar_url, uid, ics, auth=(RADICALE_USER, RADICALE_PASSWORD))

    return calendar_url, put_event


@pytest.fixture()
def caldav_channel(radicale_server, mailbox):
    """Create a Channel of type caldav pointing at the Radicale server.

    Credentials live in ``encrypted_settings`` (never in plain ``settings``)
    so a DB dump cannot surface them.
    """
    return factories.ChannelFactory(
        mailbox=mailbox,
        type=ChannelTypes.CALDAV,
        settings={
            "url": f"{radicale_server}/{RADICALE_USER}/",
        },
        encrypted_settings={
            "username": RADICALE_USER,
            "password": RADICALE_PASSWORD,
        },
    )


@pytest.fixture(autouse=True)
def _bypass_caldav_ssrf(request):
    """Bypass the per-channel SSRF guard for tests.

    Production ``from_channel`` calls ``_build_ssrf_adapter`` which
    rejects loopback / private IPs — but the whole test suite targets a
    localhost Radicale, which production correctly refuses. Replace the
    adapter builder with a plain ``HTTPAdapter`` for the duration of
    each test so the channel-flavored path can reach the test server.

    Opt out by adding the ``caldav_ssrf_real`` marker to a test that
    needs to verify the production guard fires.
    """
    if "caldav_ssrf_real" in request.keywords:
        yield
        return
    with mock.patch.object(
        CalDAVService,
        "_build_ssrf_adapter",
        lambda self: requests.adapters.HTTPAdapter(),
    ):
        yield


@pytest.fixture()
def user_with_mailbox(mailbox):
    """Create a user with access to the mailbox."""
    user = factories.UserFactory()
    factories.MailboxAccessFactory(
        mailbox=mailbox,
        user=user,
        role=MailboxRoleChoices.ADMIN,
    )
    return user


SAMPLE_ICS = """\
BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//Test//EN
METHOD:REQUEST
BEGIN:VEVENT
UID:test-event-001@example.com
DTSTART:{dtstart}
DTEND:{dtend}
SUMMARY:Team Meeting
ORGANIZER:mailto:organizer@example.com
ATTENDEE;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{attendee}
END:VEVENT
END:VCALENDAR"""


def _make_ics(mailbox, dtstart=None, dtend=None):
    now = datetime.now(tz=timezone.utc)
    dtstart = dtstart or now + timedelta(hours=1)
    dtend = dtend or dtstart + timedelta(hours=1)
    return SAMPLE_ICS.format(
        dtstart=dtstart.strftime("%Y%m%dT%H%M%SZ"),
        dtend=dtend.strftime("%Y%m%dT%H%M%SZ"),
        attendee=str(mailbox),
    )


# ---------------------------------------------------------------------------
# Permission tests
# ---------------------------------------------------------------------------


@pytest.mark.django_db()
class TestCalendarPermissions:
    """Verify that calendar endpoints enforce mailbox access."""

    def test_anonymous_cannot_access(self, api_client, mailbox, caldav_channel):
        """Anonymous users are rejected."""
        base = f"/api/v1.0/mailboxes/{mailbox.id}/calendar"
        assert api_client.get(f"{base}/calendars/").status_code == 401
        assert api_client.post(f"{base}/conflicts/", {}).status_code == 401
        assert api_client.post(f"{base}/rsvp/", {}).status_code == 401
        assert api_client.post(f"{base}/add/", {}).status_code == 401

    def test_user_without_access_is_forbidden(
        self, api_client, mailbox, caldav_channel, other_user
    ):
        """Authenticated user without MailboxAccess is rejected."""
        api_client.force_authenticate(user=other_user)
        base = f"/api/v1.0/mailboxes/{mailbox.id}/calendar"
        assert api_client.get(f"{base}/calendars/").status_code == 403
        assert api_client.post(f"{base}/conflicts/", {}).status_code == 403
        assert api_client.post(f"{base}/rsvp/", {}).status_code == 403
        assert api_client.post(f"{base}/add/", {}).status_code == 403

    def test_user_with_access_is_allowed(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        """Authenticated user with MailboxAccess can reach the endpoints."""
        api_client.force_authenticate(user=user_with_mailbox)
        base = f"/api/v1.0/mailboxes/{mailbox.id}/calendar"

        # calendars list should succeed
        resp = api_client.get(f"{base}/calendars/")
        assert resp.status_code == 200

    def test_viewer_cannot_write(self, api_client, mailbox, caldav_channel):
        """VIEWER-only access can read but not RSVP or add events.

        Writing into the mailbox's CalDAV calendar (RSVP / Add) produces
        outbound iTIP traffic on the user's behalf. A user granted
        read-only access to the mailbox must not be able to do that.
        """
        viewer = factories.UserFactory()
        factories.MailboxAccessFactory(
            mailbox=mailbox,
            user=viewer,
            role=MailboxRoleChoices.VIEWER,
        )
        api_client.force_authenticate(user=viewer)
        base = f"/api/v1.0/mailboxes/{mailbox.id}/calendar"

        # Write endpoints must be blocked.
        assert api_client.post(f"{base}/rsvp/", {}).status_code == 403
        assert api_client.post(f"{base}/add/", {}).status_code == 403

    def test_viewer_can_read_calendars_and_conflicts(
        self,
        api_client,
        mailbox,
        caldav_channel,
        radicale_with_calendar,
    ):
        """VIEWER access can hit the read endpoints — calendar
        permissions are mirrored from mailbox permissions, so a viewer
        of the mailbox is intended to be able to see the calendar."""
        viewer = factories.UserFactory()
        factories.MailboxAccessFactory(
            mailbox=mailbox,
            user=viewer,
            role=MailboxRoleChoices.VIEWER,
        )
        api_client.force_authenticate(user=viewer)
        base = f"/api/v1.0/mailboxes/{mailbox.id}/calendar"

        assert api_client.get(f"{base}/calendars/").status_code == 200
        now = datetime.now(tz=timezone.utc)
        resp = api_client.post(
            f"{base}/conflicts/",
            {
                "start": now.isoformat(),
                "end": (now + timedelta(hours=1)).isoformat(),
            },
        )
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Calendar list
# ---------------------------------------------------------------------------


@pytest.mark.django_db()
class TestCalendarListView:
    """Tests for the calendar list endpoint."""

    def test_list_calendars(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        api_client.force_authenticate(user=user_with_mailbox)
        resp = api_client.get(f"/api/v1.0/mailboxes/{mailbox.id}/calendar/calendars/")
        assert resp.status_code == 200
        calendars = resp.json()["calendars"]
        assert len(calendars) >= 1
        assert any(c["name"] == "Test Calendar" for c in calendars)

    def test_list_calendars_no_channel(
        self, api_client, mailbox, user_with_mailbox, settings
    ):
        """Without a caldav channel, returns an empty list."""
        settings.CALDAV_DEFAULT_URL = None
        settings.CALDAV_DEFAULT_PASSWORD = None
        api_client.force_authenticate(user=user_with_mailbox)
        resp = api_client.get(f"/api/v1.0/mailboxes/{mailbox.id}/calendar/calendars/")
        assert resp.status_code == 200
        assert resp.json()["calendars"] == []

    def test_list_calendars_requests_writable_only(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
    ):
        """The endpoint must ask the service for writable calendars only,
        so read-only shares never reach the UI dropdown."""
        api_client.force_authenticate(user=user_with_mailbox)
        with mock.patch.object(CalDAVService, "list_calendars") as list_calendars:
            list_calendars.return_value = [
                {
                    "id": "https://caldav.example.com/rw/",
                    "name": "Writable",
                    "color": None,
                }
            ]
            resp = api_client.get(
                f"/api/v1.0/mailboxes/{mailbox.id}/calendar/calendars/"
            )

        assert resp.status_code == 200
        list_calendars.assert_called_once_with(writable_only=True)
        names = [c["name"] for c in resp.json()["calendars"]]
        assert names == ["Writable"]

    def test_list_calendars_403_instance_config_is_empty_list(
        self,
        api_client,
        mailbox,
        user_with_mailbox,
        instance_caldav_config,
    ):
        """On the instance-level path, a 403 means the OIDC identity has no
        principal upstream yet (provisioned on first login) — surface it as
        configured=True with an empty list, not an error."""
        api_client.force_authenticate(user=user_with_mailbox)
        with mock.patch.object(
            CalDAVService,
            "list_calendars",
            side_effect=CalDAVError("Forbidden", status_code=403),
        ):
            resp = api_client.get(
                f"/api/v1.0/mailboxes/{mailbox.id}/calendar/calendars/"
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["calendars"] == []
        assert body["configured"] is True

    def test_list_calendars_403_per_channel_surfaces_error(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
    ):
        """On a per-mailbox channel the user supplies their own credentials,
        so a 403 is a genuine ACL/auth failure and must surface — not be
        masked as an empty calendar list."""
        api_client.force_authenticate(user=user_with_mailbox)
        with mock.patch.object(
            CalDAVService,
            "list_calendars",
            side_effect=CalDAVError("Forbidden", status_code=403),
        ):
            resp = api_client.get(
                f"/api/v1.0/mailboxes/{mailbox.id}/calendar/calendars/"
            )

        assert resp.status_code == 403


# ---------------------------------------------------------------------------
# Conflicts
# ---------------------------------------------------------------------------


@pytest.mark.django_db()
class TestCalendarConflictsView:
    """Tests for the calendar conflicts endpoint."""

    def test_check_conflicts_empty(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        """No events => no conflicts."""
        api_client.force_authenticate(user=user_with_mailbox)
        now = datetime.now(tz=timezone.utc)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/conflicts/",
            {
                "start": (now + timedelta(hours=1)).isoformat(),
                "end": (now + timedelta(hours=2)).isoformat(),
            },
        )
        assert resp.status_code == 200
        assert resp.json()["conflicts"] == []

    def test_check_conflicts_with_event(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        """An event in the time range is returned as a conflict."""
        _, put_event = radicale_with_calendar
        now = datetime.now(tz=timezone.utc)
        event_start = now + timedelta(hours=1)
        event_end = event_start + timedelta(hours=1)

        put_event(
            "conflict-test",
            f"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//Test//EN
BEGIN:VEVENT
UID:conflict-test@example.com
DTSTART:{event_start.strftime("%Y%m%dT%H%M%SZ")}
DTEND:{event_end.strftime("%Y%m%dT%H%M%SZ")}
SUMMARY:Existing Meeting
END:VEVENT
END:VCALENDAR""",
        )

        api_client.force_authenticate(user=user_with_mailbox)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/conflicts/",
            {
                "start": event_start.isoformat(),
                "end": event_end.isoformat(),
            },
        )
        assert resp.status_code == 200
        conflicts = resp.json()["conflicts"]
        assert len(conflicts) >= 1
        assert any("Existing Meeting" in c["summary"] for c in conflicts)

    def test_check_conflicts_excludes_uid(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        """exclude_uid filters out prior imports of the same event."""
        _, put_event = radicale_with_calendar
        now = datetime.now(tz=timezone.utc)
        event_start = now + timedelta(hours=3)
        event_end = event_start + timedelta(hours=1)

        shared_uid = "same-invite@example.com"
        put_event(
            "prior-import",
            f"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//Test//EN
BEGIN:VEVENT
UID:{shared_uid}
DTSTART:{event_start.strftime("%Y%m%dT%H%M%SZ")}
DTEND:{event_end.strftime("%Y%m%dT%H%M%SZ")}
SUMMARY:JZ fête
END:VEVENT
END:VCALENDAR""",
        )

        api_client.force_authenticate(user=user_with_mailbox)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/conflicts/",
            {
                "start": event_start.isoformat(),
                "end": event_end.isoformat(),
                "exclude_uid": shared_uid,
            },
        )
        assert resp.status_code == 200
        conflicts = resp.json()["conflicts"]
        assert not any(c.get("uid") == shared_uid for c in conflicts)

    def test_check_conflicts_missing_fields(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
    ):
        api_client.force_authenticate(user=user_with_mailbox)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/conflicts/",
            {},
        )
        assert resp.status_code == 400

    def test_check_conflicts_naive_datetime_is_400_not_502(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
    ):
        """A naive ISO datetime is a client-input error (400) — not a
        CalDAV upstream failure (502)."""
        api_client.force_authenticate(user=user_with_mailbox)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/conflicts/",
            {
                "start": "2026-06-01T10:00:00",  # no tz
                "end": "2026-06-01T11:00:00",
            },
        )
        assert resp.status_code == 400

    def test_check_conflicts_inverted_range_is_400(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
    ):
        api_client.force_authenticate(user=user_with_mailbox)
        now = datetime.now(tz=timezone.utc)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/conflicts/",
            {
                "start": (now + timedelta(hours=2)).isoformat(),
                "end": now.isoformat(),
            },
        )
        assert resp.status_code == 400

    def test_check_conflicts_response_does_not_leak_uid(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        """The conflicts response must not echo UIDs back to the client
        (they can carry internal routing info; we only need them
        server-side for the exclude_uid filter)."""
        _, put_event = radicale_with_calendar
        now = datetime.now(tz=timezone.utc)
        start = now + timedelta(hours=3)
        end = start + timedelta(hours=1)
        put_event(
            "no-leak",
            f"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//Test//EN
BEGIN:VEVENT
UID:incident-12345-prod@example.com
DTSTART:{start.strftime("%Y%m%dT%H%M%SZ")}
DTEND:{end.strftime("%Y%m%dT%H%M%SZ")}
SUMMARY:secret
END:VEVENT
END:VCALENDAR""",
        )
        api_client.force_authenticate(user=user_with_mailbox)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/conflicts/",
            {"start": start.isoformat(), "end": end.isoformat()},
        )
        assert resp.status_code == 200
        for c in resp.json()["conflicts"]:
            assert "uid" not in c

    def test_check_conflicts_returns_existing_partstats(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        """When ``exclude_uid`` matches a stored event, the response carries
        the responding identity's PARTSTAT so the UI can pre-select their
        prior RSVP. Without this, a user who already accepted would be
        re-prompted on every page load."""
        _, put_event = radicale_with_calendar
        now = datetime.now(tz=timezone.utc)
        start = now + timedelta(hours=5)
        end = start + timedelta(hours=1)
        uid = "already-accepted@example.com"
        put_event(
            "already-accepted",
            f"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//Test//EN
BEGIN:VEVENT
UID:{uid}
DTSTART:{start.strftime("%Y%m%dT%H%M%SZ")}
DTEND:{end.strftime("%Y%m%dT%H%M%SZ")}
SUMMARY:Prior import
ATTENDEE;PARTSTAT=ACCEPTED:mailto:{mailbox}
END:VEVENT
END:VCALENDAR""",
        )
        api_client.force_authenticate(user=user_with_mailbox)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/conflicts/",
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "exclude_uid": uid,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        # Radicale exposes no calendar owner, so the per-identity map falls
        # back to the acting mailbox email (lowercased).
        assert body["existing_partstats"] == {str(mailbox).lower(): "ACCEPTED"}
        # The excluded UID must not also appear as a conflict.
        assert body["conflicts"] == []

    def test_check_conflicts_existing_partstats_empty_when_no_match(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        """No prior copy → ``existing_partstats`` is empty, not an error."""
        api_client.force_authenticate(user=user_with_mailbox)
        now = datetime.now(tz=timezone.utc)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/conflicts/",
            {
                "start": now.isoformat(),
                "end": (now + timedelta(hours=1)).isoformat(),
                "exclude_uid": "never-stored@example.com",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["existing_partstats"] == {}

    def test_check_conflicts_no_channel(
        self, api_client, mailbox, user_with_mailbox, settings
    ):
        """Without a caldav channel, returns 404."""
        settings.CALDAV_DEFAULT_URL = None
        settings.CALDAV_DEFAULT_PASSWORD = None
        api_client.force_authenticate(user=user_with_mailbox)
        now = datetime.now(tz=timezone.utc)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/conflicts/",
            {
                "start": now.isoformat(),
                "end": (now + timedelta(hours=1)).isoformat(),
            },
        )
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# RSVP (task-based – we call the task synchronously via .apply())
# ---------------------------------------------------------------------------


@pytest.mark.django_db()
class TestCalendarRsvpView:
    """Tests for the calendar RSVP endpoint."""

    def test_rsvp_accepted(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        api_client.force_authenticate(user=user_with_mailbox)
        ics_data = _make_ics(mailbox)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/rsvp/",
            {
                "ics_data": ics_data,
                "response": "ACCEPTED",
            },
        )
        assert resp.status_code == 200
        assert "task_id" in resp.json()

    def test_rsvp_declined_stores_with_partstat_declined(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        """DECLINED also PUTs a stored copy with PARTSTAT=DECLINED.

        Until the organizer removes the user from ATTENDEEs they are
        still invited, so the canonical record of the decline lives on
        the user's calendar. Sabre/dav's broker emits the iTIP REPLY to
        the organizer on PUT regardless of PARTSTAT value, so the
        decline notification is the side-effect of this same PUT.
        """
        calendar_url, _ = radicale_with_calendar
        api_client.force_authenticate(user=user_with_mailbox)
        uid = "decline-stored@example.com"
        ics_data = SAMPLE_ICS.format(
            dtstart="20260601T100000Z",
            dtend="20260601T110000Z",
            attendee=str(mailbox),
        ).replace("test-event-001@example.com", uid)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/rsvp/",
            {"ics_data": ics_data, "response": "DECLINED"},
        )
        assert resp.status_code == 200

        # Tasks run eagerly under DevelopmentMinimal; the declined event
        # is now on Radicale. Fetch and inspect.
        stored = requests.get(
            calendar_url.rstrip("/") + f"/{uid}.ics",
            auth=(RADICALE_USER, RADICALE_PASSWORD),
            timeout=5,
        )
        assert stored.status_code == 200, stored.text
        stored_cal = ICalendar.from_ical(stored.text)
        vevent = stored_cal.walk("VEVENT")[0]
        attendees = vevent.get("ATTENDEE")
        if not isinstance(attendees, list):
            attendees = [attendees]
        # The mailbox attendee is recorded as DECLINED.
        decliner = next(
            a for a in attendees if str(a).lower().endswith(str(mailbox).lower())
        )
        assert decliner.params.get("PARTSTAT") == "DECLINED"

    def test_rsvp_invalid_response(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
    ):
        api_client.force_authenticate(user=user_with_mailbox)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/rsvp/",
            {
                "ics_data": "BEGIN:VCALENDAR\nEND:VCALENDAR",
                "response": "INVALID",
            },
        )
        assert resp.status_code == 400

    def test_rsvp_missing_fields(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
    ):
        api_client.force_authenticate(user=user_with_mailbox)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/rsvp/",
            {},
        )
        assert resp.status_code == 400

    def test_respond_to_event_refuses_when_mailbox_not_in_attendees(
        self,
        caldav_channel,
        radicale_with_calendar,
        mailbox,
    ):
        """RSVP must refuse when the mailbox is not on the ATTENDEE list.

        Without that, ``_update_partstat`` would silently no-op (PUT
        happens, but no PARTSTAT changes for the mailbox), the iTIP
        REPLY never reaches the organizer, and the user sees a
        misleading "Response saved — the organizer will be notified"
        toast. Exercised at the service level because eager Celery
        does not persist task results to the result backend, so the
        task-polling endpoint cannot observe the FAILURE here.
        """
        service = CalDAVService.from_channel(caldav_channel)
        ics_no_user = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "PRODID:-//Test//Test//EN\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:not-an-attendee@example.com\r\n"
            "DTSTAMP:20260101T000000Z\r\n"
            "DTSTART:20260601T100000Z\r\n"
            "DTEND:20260601T110000Z\r\n"
            "SUMMARY:Forwarded invite\r\n"
            "ORGANIZER:mailto:org@example.com\r\n"
            "ATTENDEE:mailto:someone-else@example.com\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        with pytest.raises(CalDAVError, match="not an attendee"):
            service.respond_to_event(
                ics_data=ics_no_user,
                response="ACCEPTED",
                attendee_email=str(mailbox),
            )

    @pytest.mark.parametrize(
        "attendee_in_ics, responding_as",
        [
            # Case, the ordinary one.
            ("mailto:User@Exemple.example", "user@exemple.example"),
            # A CalDAV server may write the ATTENDEE as a U-label while our
            # own mailbox address is stored as its A-label, and vice versa.
            ("mailto:user@exemplé.example", "user@xn--exempl-gva.example"),
            ("mailto:user@xn--exempl-gva.example", "user@exemplé.example"),
            # The URI scheme is case-insensitive (RFC 3986 §3.1).
            ("MAILTO:user@exemple.example", "user@exemple.example"),
        ],
    )
    def test_partstat_matches_an_equivalent_spelling_of_the_attendee(
        self, caldav_channel, attendee_in_ics, responding_as
    ):
        """An RSVP has to find the attendee however either side spelled it.

        A miss is silent by design: ``_update_partstat`` returns False, the
        PUT still happens, and the organizer never receives the iTIP REPLY —
        so the user is told their response was saved when it was not.
        """
        service = CalDAVService.from_channel(caldav_channel)
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//Test//EN\r\n"
            "BEGIN:VEVENT\r\nUID:idn@example.com\r\n"
            "DTSTAMP:20260101T000000Z\r\n"
            "DTSTART:20260601T100000Z\r\nDTEND:20260601T110000Z\r\n"
            "SUMMARY:Invite\r\nORGANIZER:mailto:org@example.com\r\n"
            f"ATTENDEE;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:{attendee_in_ics}\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        cal = ICalendar.from_ical(ics)

        assert service._update_partstat(cal, responding_as, "ACCEPTED") is True

        attendee = cal.walk("VEVENT")[0].get("ATTENDEE")
        assert attendee.params.get("PARTSTAT") == "ACCEPTED"

    def test_partstat_still_refuses_a_different_address(self, caldav_channel):
        """The widened match must not make every attendee equivalent."""
        service = CalDAVService.from_channel(caldav_channel)
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//Test//EN\r\n"
            "BEGIN:VEVENT\r\nUID:other@example.com\r\n"
            "DTSTAMP:20260101T000000Z\r\n"
            "DTSTART:20260601T100000Z\r\nDTEND:20260601T110000Z\r\n"
            "SUMMARY:Invite\r\nORGANIZER:mailto:org@example.com\r\n"
            "ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:someone@exemple.example\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        cal = ICalendar.from_ical(ics)

        assert (
            service._update_partstat(cal, "user@exemple.example", "ACCEPTED") is False
        )

    def test_rsvp_no_channel(self, api_client, mailbox, user_with_mailbox):
        """Without a caldav channel, returns 404 and does NOT schedule a task."""
        api_client.force_authenticate(user=user_with_mailbox)
        with mock.patch("core.api.viewsets.calendar.calendar_rsvp_task.delay") as delay:
            resp = api_client.post(
                f"/api/v1.0/mailboxes/{mailbox.id}/calendar/rsvp/",
                {
                    "ics_data": _make_ics(mailbox),
                    "response": "ACCEPTED",
                },
            )
        assert resp.status_code == 404
        delay.assert_not_called()


@pytest.mark.django_db()
class TestCalendarRsvpIntoCopy:
    """The server delivered the invitation under a name that it chose.

    The answer goes into this copy and makes no second copy.
    """

    UID = "delivered@example.com"
    ALARM = (
        "BEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:Reminder\r\n"
        "TRIGGER:-PT15M\r\nEND:VALARM\r\n"
    )
    SERIES = "RRULE:FREQ=DAILY;COUNT=5"

    @classmethod
    def _vevent(cls, attendee, start, *extra, zone=False):
        """``zone`` puts DTSTART in the timezone Test/Zone."""
        lines = [
            f"UID:{cls.UID}",
            "DTSTAMP:20260101T000000Z",
            f"DTSTART;TZID=Test/Zone:{start}" if zone else f"DTSTART:{start}",
            "DURATION:PT1H",
            "SUMMARY:Delivered",
            "ORGANIZER:mailto:org@example.com",
            f"ATTENDEE;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{attendee}",
            *extra,
        ]
        return "BEGIN:VEVENT\r\n" + "".join(f"{line}\r\n" for line in lines)

    @staticmethod
    def _ics(*vevents, offset=None):
        """Return a VCALENDAR. ``offset`` adds the VTIMEZONE Test/Zone."""
        zone = ""
        if offset:
            zone = (
                "BEGIN:VTIMEZONE\r\nTZID:Test/Zone\r\nBEGIN:STANDARD\r\n"
                "DTSTART:19700101T000000\r\n"
                f"TZOFFSETFROM:{offset}\r\nTZOFFSETTO:{offset}\r\n"
                "END:STANDARD\r\nEND:VTIMEZONE\r\n"
            )
        body = "".join(v + "END:VEVENT\r\n" for v in vevents)
        return (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
            f"{zone}{body}END:VCALENDAR\r\n"
        )

    @staticmethod
    def _get(calendar_url, name):
        url = f"{calendar_url.rstrip('/')}/{name}.ics"
        return requests.get(url, auth=(RADICALE_USER, RADICALE_PASSWORD), timeout=5)

    def _answer(self, api_client, mailbox, user, ics, response="ACCEPTED"):
        api_client.force_authenticate(user=user)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/rsvp/",
            {"ics_data": ics, "response": response},
        )
        assert resp.status_code == 200, resp.content

    @staticmethod
    def _refused(caldav_channel, mailbox, ics, match):
        with pytest.raises(CalDAVError, match=match):
            CalDAVService.from_channel(caldav_channel).respond_to_event(
                ics_data=ics, response="ACCEPTED", attendee_email=str(mailbox)
            )

    def _copy(self, calendar_url):
        """Return the VEVENTs of the copy by RECURRENCE-ID, None for the master.

        Checks that there is no second copy.
        """
        assert self._get(calendar_url, self.UID).status_code == 404
        delivered = self._get(calendar_url, "sabredav-delivered")
        assert delivered.status_code == 200, delivered.text
        return {
            (e["RECURRENCE-ID"].to_ical() if "RECURRENCE-ID" in e else None): e
            for e in ICalendar.from_ical(delivered.text).walk("VEVENT")
        }

    def test_answer_goes_into_the_copy(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        calendar_url, put_event = radicale_with_calendar
        vevent = self._vevent(mailbox, "20260601T100000Z")
        put_event("sabredav-delivered", self._ics(vevent + self.ALARM))

        self._answer(api_client, mailbox, user_with_mailbox, self._ics(vevent))

        event = self._copy(calendar_url)[None]
        assert event["ATTENDEE"].params["PARTSTAT"] == "ACCEPTED"
        assert "RSVP" not in event["ATTENDEE"].params
        assert [a["TRIGGER"].to_ical() for a in event.walk("VALARM")] == [b"-PT15M"]

    def test_answer_does_not_write_over_another_event(
        self, mailbox, caldav_channel, radicale_with_calendar
    ):
        """``<uid>.ics`` holds an event with another UID, and the calendar
        has no copy."""
        calendar_url, put_event = radicale_with_calendar
        vevent = self._vevent(mailbox, "20260601T100000Z")
        other = self._ics(vevent).replace(f"UID:{self.UID}", "UID:other@example.com")
        put_event(self.UID, other)
        before = self._get(calendar_url, self.UID).text

        self._refused(caldav_channel, mailbox, self._ics(vevent), "another event")

        assert self._get(calendar_url, self.UID).text == before

    def test_update_applies_and_keeps_the_alarm(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        """The organizer moved the event. The copy has the old version."""
        calendar_url, put_event = radicale_with_calendar
        old = self._vevent(mailbox, "20260601T100000Z", "SEQUENCE:0")
        put_event("sabredav-delivered", self._ics(old + self.ALARM))
        update = self._vevent(mailbox, "20260601T140000Z", "SEQUENCE:1")

        self._answer(api_client, mailbox, user_with_mailbox, self._ics(update))

        event = self._copy(calendar_url)[None]
        assert event["DTSTART"].to_ical() == b"20260601T140000Z"
        assert event["ATTENDEE"].params["PARTSTAT"] == "ACCEPTED"
        assert [a["TRIGGER"].to_ical() for a in event.walk("VALARM")] == [b"-PT15M"]

    def test_series_update_applies_and_keeps_the_alarms(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        """The organizer moved the series and the 3rd. The copy has the old
        version. Each date keeps its alarm. The user declined the 4th, which
        did not change, so the 4th keeps this answer."""
        calendar_url, put_event = radicale_with_calendar
        old_series = self._vevent(
            mailbox, "20260601T100000Z", self.SERIES, "SEQUENCE:0"
        )
        old_moved = self._vevent(
            mailbox, "20260603T150000Z", "RECURRENCE-ID:20260603T100000Z", "SEQUENCE:0"
        )
        fourth = self._vevent(
            mailbox, "20260604T150000Z", "RECURRENCE-ID:20260604T100000Z", "SEQUENCE:0"
        )
        declined = fourth.replace(
            "PARTSTAT=NEEDS-ACTION;RSVP=TRUE", "PARTSTAT=DECLINED"
        )
        put_event(
            "sabredav-delivered",
            self._ics(old_series + self.ALARM, old_moved + self.ALARM, declined),
        )
        series = self._vevent(mailbox, "20260601T140000Z", self.SERIES, "SEQUENCE:1")
        moved = self._vevent(
            mailbox, "20260603T160000Z", "RECURRENCE-ID:20260603T100000Z", "SEQUENCE:1"
        )

        self._answer(
            api_client, mailbox, user_with_mailbox, self._ics(series, moved, fourth)
        )

        copy = self._copy(calendar_url)
        assert copy[None]["DTSTART"].to_ical() == b"20260601T140000Z"
        assert copy[None]["ATTENDEE"].params["PARTSTAT"] == "ACCEPTED"
        moved_date = copy[b"20260603T100000Z"]
        assert moved_date["DTSTART"].to_ical() == b"20260603T160000Z"
        assert moved_date["ATTENDEE"].params["PARTSTAT"] == "ACCEPTED"
        fourth_date = copy[b"20260604T100000Z"]
        assert fourth_date["ATTENDEE"].params["PARTSTAT"] == "DECLINED"
        assert "RSVP" not in fourth_date["ATTENDEE"].params
        for event in (copy[None], moved_date):
            assert [a["TRIGGER"].to_ical() for a in event.walk("VALARM")] == [b"-PT15M"]

    @pytest.mark.parametrize(
        ("recurrence_id", "email_has_the_date"),
        [
            ("RECURRENCE-ID:20260603T100000Z", True),
            ("RECURRENCE-ID;RANGE=THISANDFUTURE:20260603T100000Z", True),
            ("RECURRENCE-ID:20260603T100000Z", False),
        ],
    )
    def test_series_update_with_another_version_of_a_date_is_refused(
        self,
        mailbox,
        caldav_channel,
        radicale_with_calendar,
        recurrence_id,
        email_has_the_date,
    ):
        """The copy has a newer version of the 3rd than the email, or the
        email does not have the 3rd. The organizer can have removed the 3rd,
        or moved it after the email. A RANGE does not change the date."""
        calendar_url, put_event = radicale_with_calendar
        old_series = self._vevent(
            mailbox, "20260601T100000Z", self.SERIES, "SEQUENCE:0"
        )
        newer = self._vevent(mailbox, "20260603T170000Z", recurrence_id, "SEQUENCE:2")
        put_event("sabredav-delivered", self._ics(old_series, newer))
        before = self._get(calendar_url, "sabredav-delivered").text
        series = self._vevent(mailbox, "20260601T140000Z", self.SERIES, "SEQUENCE:1")
        older = self._vevent(
            mailbox, "20260603T160000Z", "RECURRENCE-ID:20260603T100000Z", "SEQUENCE:1"
        )
        email = self._ics(series, older) if email_has_the_date else self._ics(series)

        self._refused(caldav_channel, mailbox, email, "another version")

        assert self._get(calendar_url, "sabredav-delivered").text == before

    def test_update_takes_the_timezone_of_the_email(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        """The update has other rules for the same TZID. The time of the
        update is the time in its own rules."""
        calendar_url, put_event = radicale_with_calendar
        start = "20260601T100000"
        old = self._vevent(mailbox, start, "SEQUENCE:0", zone=True)
        put_event("sabredav-delivered", self._ics(old, offset="+0100"))
        update = self._vevent(mailbox, start, "SEQUENCE:1", zone=True)

        self._answer(
            api_client, mailbox, user_with_mailbox, self._ics(update, offset="+0200")
        )

        stored = self._get(calendar_url, "sabredav-delivered").text
        assert "TZOFFSETTO:+0200" in stored
        assert "TZOFFSETTO:+0100" not in stored
        assert "ACCEPTED" in stored

    def test_old_invitation_does_not_add_back_a_removed_attendee(
        self, mailbox, caldav_channel, radicale_with_calendar
    ):
        calendar_url, put_event = radicale_with_calendar
        current = self._vevent("other@example.com", "20260601T100000Z", "SEQUENCE:1")
        put_event("sabredav-delivered", self._ics(current))
        before = self._get(calendar_url, "sabredav-delivered").text
        old = self._vevent(mailbox, "20260601T100000Z", "SEQUENCE:0")

        self._refused(caldav_channel, mailbox, self._ics(old), "does not invite")

        assert self._get(calendar_url, "sabredav-delivered").text == before

    def test_answer_to_a_moved_date(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        calendar_url, put_event = radicale_with_calendar
        series = self._vevent(mailbox, "20260601T100000Z", self.SERIES)
        moved = self._vevent(
            mailbox, "20260603T150000Z", "RECURRENCE-ID:20260603T100000Z"
        )
        put_event("sabredav-delivered", self._ics(series, moved))

        self._answer(
            api_client, mailbox, user_with_mailbox, self._ics(moved), "DECLINED"
        )

        copy = self._copy(calendar_url)
        assert copy[None]["ATTENDEE"].params["PARTSTAT"] == "NEEDS-ACTION"
        moved_date = copy[b"20260603T100000Z"]
        assert moved_date["ATTENDEE"].params["PARTSTAT"] == "DECLINED"

    def test_date_without_its_exception_is_refused(
        self, mailbox, caldav_channel, radicale_with_calendar
    ):
        """The copy has the series. Messages does not make the exception."""
        calendar_url, put_event = radicale_with_calendar
        series = self._vevent(mailbox, "20260601T100000Z", self.SERIES)
        put_event("sabredav-delivered", self._ics(series))
        before = self._get(calendar_url, "sabredav-delivered").text
        one_date = self._vevent(
            mailbox, "20260603T100000Z", "RECURRENCE-ID:20260603T100000Z"
        )

        self._refused(caldav_channel, mailbox, self._ics(one_date), "not this date")

        assert self._get(calendar_url, "sabredav-delivered").text == before

    def test_update_of_a_date_is_refused(
        self, mailbox, caldav_channel, radicale_with_calendar
    ):
        """The email moves the 3rd again. An answer only would keep the
        old time."""
        calendar_url, put_event = radicale_with_calendar
        series = self._vevent(mailbox, "20260601T100000Z", self.SERIES)
        moved = self._vevent(
            mailbox, "20260603T150000Z", "RECURRENCE-ID:20260603T100000Z", "SEQUENCE:0"
        )
        put_event("sabredav-delivered", self._ics(series, moved))
        before = self._get(calendar_url, "sabredav-delivered").text
        moved_again = self._vevent(
            mailbox, "20260603T170000Z", "RECURRENCE-ID:20260603T100000Z", "SEQUENCE:1"
        )

        self._refused(
            caldav_channel, mailbox, self._ics(moved_again), "another version"
        )

        assert self._get(calendar_url, "sabredav-delivered").text == before

    def test_date_with_another_timezone_is_refused(
        self, mailbox, caldav_channel, radicale_with_calendar
    ):
        """The email answers 11:00 in Test/Zone at +0200, so 09:00Z. The copy
        has the exception of 10:00Z. icalendar keeps the first rules that it
        reads for a TZID, so an earlier +0100 can read the email as 10:00Z.
        The TZID is new, so no other test gave it rules first."""
        calendar_url, put_event = radicale_with_calendar
        tzid = f"Test/Zone-{uuid.uuid4().hex}"

        def with_tzid(ics):
            return ics.replace("Test/Zone", tzid)

        ICalendar.from_ical(with_tzid(self._ics(offset="+0100"))).walk("VTIMEZONE")
        series = self._vevent(mailbox, "20260601T100000Z", self.SERIES)
        moved = self._vevent(
            mailbox, "20260603T150000Z", "RECURRENCE-ID:20260603T100000Z"
        )
        put_event("sabredav-delivered", self._ics(series, moved))
        before = self._get(calendar_url, "sabredav-delivered").text
        other = self._vevent(
            mailbox,
            "20260603T160000",
            "RECURRENCE-ID;TZID=Test/Zone:20260603T110000",
            zone=True,
        )

        self._refused(
            caldav_channel,
            mailbox,
            with_tzid(self._ics(other, offset="+0200")),
            "not this date",
        )

        assert self._get(calendar_url, "sabredav-delivered").text == before

    def test_copy_without_etag_is_not_written(self, mailbox):
        """The lookup and a new read give no ETag, so If-Match is not
        possible."""
        vevent = self._vevent(mailbox, "20260601T100000Z")
        service = CalDAVService(url="https://caldav.example.com/")
        service.list_calendars = lambda **_kw: [  # type: ignore[method-assign]
            {"id": "https://caldav.example.com/cal/", "owner_email": None}
        ]
        url = "https://caldav.example.com/cal/copy.ics"
        service._find_by_uid = lambda *_a: iter(  # type: ignore[method-assign]
            [(url, "", self._ics(vevent))]
        )
        service._get_resource = lambda _url: (self._ics(vevent), None)  # type: ignore[method-assign]
        writes = []
        service._put_resource = lambda *a: writes.append(a)  # type: ignore[method-assign]

        with pytest.raises(CalDAVError, match="no version"):
            service.respond_to_event(
                ics_data=self._ics(vevent),
                response="ACCEPTED",
                attendee_email=str(mailbox),
            )

        assert not writes

    def test_series_answer_changes_the_master_and_clears_client_scheduling(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        """The invitation has the series and a moved date, as the copy. The
        answer goes to the master only. "Add to calendar" set
        SCHEDULE-AGENT=CLIENT on each ORGANIZER, and the answer removes it
        from all of them. This test checks the parameters only: Radicale
        sends no REPLY."""
        calendar_url, put_event = radicale_with_calendar
        series = self._vevent(mailbox, "20260601T100000Z", self.SERIES)
        moved = self._vevent(
            mailbox, "20260603T150000Z", "RECURRENCE-ID:20260603T100000Z"
        )
        added = self._ics(series, moved).replace(
            "ORGANIZER:", "ORGANIZER;SCHEDULE-AGENT=CLIENT:"
        )
        put_event("sabredav-delivered", added)

        self._answer(api_client, mailbox, user_with_mailbox, self._ics(series, moved))

        copy = self._copy(calendar_url)
        assert set(copy) == {None, b"20260603T100000Z"}
        assert copy[None]["ATTENDEE"].params["PARTSTAT"] == "ACCEPTED"
        moved_date = copy[b"20260603T100000Z"]
        assert moved_date["ATTENDEE"].params["PARTSTAT"] == "NEEDS-ACTION"
        assert all("SCHEDULE-AGENT" not in e["ORGANIZER"].params for e in copy.values())


# ---------------------------------------------------------------------------
# Add event
# ---------------------------------------------------------------------------


@pytest.mark.django_db()
class TestCalendarAddEventView:
    """Tests for the calendar add-event endpoint."""

    def test_add_event(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        api_client.force_authenticate(user=user_with_mailbox)
        ics_data = _make_ics(mailbox)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/add/",
            {"ics_data": ics_data},
        )
        assert resp.status_code == 200
        assert "task_id" in resp.json()

    def test_add_event_missing_ics(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
    ):
        api_client.force_authenticate(user=user_with_mailbox)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/add/",
            {},
        )
        assert resp.status_code == 400

    def test_add_event_stores_sanitized_copy(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        """E2E: POST hostile ICS → fetch back from Radicale → assert the
        stored copy has no VALARM, no X-*, no javascript URL, and that
        SCHEDULE-AGENT=CLIENT is stamped on ORGANIZER."""
        calendar_url, _ = radicale_with_calendar
        api_client.force_authenticate(user=user_with_mailbox)
        uid = "e2e-add-event@example.com"
        hostile_ics = (
            f"BEGIN:VCALENDAR\r\n"
            f"VERSION:2.0\r\n"
            f"PRODID:-//Evil//EN\r\n"
            f"METHOD:REQUEST\r\n"
            f"BEGIN:VEVENT\r\n"
            f"UID:{uid}\r\n"
            f"DTSTAMP:20260101T000000Z\r\n"
            f"DTSTART:20260601T100000Z\r\n"
            f"DTEND:20260601T110000Z\r\n"
            f"SUMMARY:hostile\r\n"
            f"ORGANIZER;X-EVIL=1:mailto:org@example.com\r\n"
            f"ATTENDEE;X-PWN=yes:mailto:victim@target.example\r\n"
            f"URL:javascript:alert(1)\r\n"
            f"X-MS-OLK-CONFTYPE:0\r\n"
            f"BEGIN:VALARM\r\nACTION:EMAIL\r\nTRIGGER:-PT15M\r\n"
            f"DESCRIPTION:x\r\nATTENDEE:mailto:spam@target.example\r\n"
            f"END:VALARM\r\n"
            f"END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/add/",
            {"ics_data": hostile_ics},
        )
        assert resp.status_code == 200, resp.content

        # Tasks run eagerly under DevelopmentMinimal; the event is now
        # on Radicale. Fetch it back and inspect.
        stored = requests.get(
            calendar_url.rstrip("/") + f"/{uid}.ics",
            auth=(RADICALE_USER, RADICALE_PASSWORD),
            timeout=5,
        )
        assert stored.status_code == 200, stored.text
        stored_cal = ICalendar.from_ical(stored.text)

        assert "METHOD" not in stored_cal
        vevent = stored_cal.walk("VEVENT")[0]
        assert "URL" not in vevent  # javascript: scheme dropped
        for key in vevent.keys():
            assert not key.upper().startswith("X-"), key
        assert not any(s.name == "VALARM" for s in vevent.subcomponents)
        # Attacker PRODID replaced with ours.
        assert "messages" in str(stored_cal["PRODID"])
        # SCHEDULE-AGENT=CLIENT stamped on ORGANIZER — sabre/dav will
        # NOT auto-dispatch iTIP REQUEST emails on this PUT.
        organizer = vevent.get("ORGANIZER")
        assert organizer.params.get("SCHEDULE-AGENT") == "CLIENT"
        assert "X-EVIL" not in {k.upper() for k in organizer.params}
        # Attendee still there but X-* params gone.
        attendees = vevent.get("ATTENDEE")
        if not isinstance(attendees, list):
            attendees = [attendees]
        assert len(attendees) == 1
        assert "X-PWN" not in {k.upper() for k in attendees[0].params}

    def test_rsvp_stores_sanitized_copy(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
    ):
        """E2E for /rsvp/: hostile ICS → sanitized copy stored. The
        RSVP path keeps default SCHEDULE-AGENT (so REPLY routes to
        organizer) but still rebuilds everything else."""
        calendar_url, _ = radicale_with_calendar
        api_client.force_authenticate(user=user_with_mailbox)
        uid = "e2e-rsvp@example.com"
        hostile_ics = (
            f"BEGIN:VCALENDAR\r\n"
            f"VERSION:2.0\r\n"
            f"PRODID:-//Evil//EN\r\n"
            f"BEGIN:VEVENT\r\n"
            f"UID:{uid}\r\n"
            f"DTSTAMP:20260101T000000Z\r\n"
            f"DTSTART:20260601T100000Z\r\n"
            f"DTEND:20260601T110000Z\r\n"
            f"SUMMARY:hostile\r\n"
            f"ORGANIZER:mailto:org@example.com\r\n"
            f"ATTENDEE;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{mailbox}\r\n"
            f"BEGIN:VALARM\r\nACTION:EMAIL\r\nTRIGGER:-PT15M\r\n"
            f"END:VALARM\r\n"
            f"END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/rsvp/",
            {"ics_data": hostile_ics, "response": "ACCEPTED"},
        )
        assert resp.status_code == 200, resp.content

        stored = requests.get(
            calendar_url.rstrip("/") + f"/{uid}.ics",
            auth=(RADICALE_USER, RADICALE_PASSWORD),
            timeout=5,
        )
        assert stored.status_code == 200, stored.text
        stored_cal = ICalendar.from_ical(stored.text)
        vevent = stored_cal.walk("VEVENT")[0]
        # VALARM stripped on RSVP too.
        assert not any(s.name == "VALARM" for s in vevent.subcomponents)
        # PARTSTAT was updated to ACCEPTED before rebuild — the updated
        # value survives the rebuild via the ATTENDEE param allowlist.
        attendees = vevent.get("ATTENDEE")
        if not isinstance(attendees, list):
            attendees = [attendees]
        assert attendees[0].params.get("PARTSTAT") == "ACCEPTED"
        # RSVP=TRUE was popped by _update_partstat and not re-added.
        assert "RSVP" not in attendees[0].params
        # ORGANIZER kept default SCHEDULE-AGENT (so the server WILL
        # dispatch the REPLY iTIP to the organizer).
        organizer = vevent.get("ORGANIZER")
        assert organizer.params.get("SCHEDULE-AGENT") != "CLIENT"

    @pytest.mark.parametrize("method", ["REPLY", "COUNTER"])
    def test_add_event_refuses_an_attendee_answer(
        self,
        api_client,
        mailbox,
        caldav_channel,
        user_with_mailbox,
        radicale_with_calendar,
        method,
    ):
        """The service rejects a REPLY and a COUNTER. The stored attendees do
        not change."""
        calendar_url, put_event = radicale_with_calendar
        api_client.force_authenticate(user=user_with_mailbox)
        uid = "add-answer@example.com"
        put_event(
            uid,
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
            f"BEGIN:VEVENT\r\nUID:{uid}\r\nDTSTAMP:20260101T000000Z\r\n"
            "DTSTART:20260601T100000Z\r\nDTEND:20260601T110000Z\r\n"
            f"SUMMARY:Team Meeting\r\nORGANIZER:mailto:{mailbox}\r\n"
            "ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:b@example.com\r\n"
            "ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:c@example.com\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n",
        )
        answer = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
            f"METHOD:{method}\r\n"
            f"BEGIN:VEVENT\r\nUID:{uid}\r\nDTSTAMP:20260102T000000Z\r\n"
            "DTSTART:20260601T100000Z\r\nDTEND:20260601T110000Z\r\n"
            f"SUMMARY:Team Meeting\r\nORGANIZER:mailto:{mailbox}\r\n"
            "ATTENDEE;PARTSTAT=ACCEPTED:mailto:b@example.com\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )

        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/add/",
            {"ics_data": answer},
        )
        assert resp.status_code == 200, resp.content

        stored = requests.get(
            calendar_url.rstrip("/") + f"/{uid}.ics",
            auth=(RADICALE_USER, RADICALE_PASSWORD),
            timeout=5,
        )
        attendees = ICalendar.from_ical(stored.text).walk("VEVENT")[0].get("ATTENDEE")
        assert isinstance(attendees, list)
        assert len(attendees) == 2

        with pytest.raises(CalDAVError, match="answer"):
            CalDAVService.from_channel(caldav_channel).add_event(answer)

    def test_add_event_no_channel(self, api_client, mailbox, user_with_mailbox):
        """Without a caldav channel, returns 404 and does NOT schedule a task."""
        api_client.force_authenticate(user=user_with_mailbox)
        with mock.patch(
            "core.api.viewsets.calendar.calendar_add_event_task.delay"
        ) as delay:
            resp = api_client.post(
                f"/api/v1.0/mailboxes/{mailbox.id}/calendar/add/",
                {"ics_data": _make_ics(mailbox)},
            )
        assert resp.status_code == 404
        delay.assert_not_called()


# ---------------------------------------------------------------------------
# Instance-level CalDAV config (no per-mailbox channel)
# ---------------------------------------------------------------------------


# Static shared secret sent as the Basic Auth password. Radicale with
# auth.type=none ignores the actual value; production servers verify it.
INSTANCE_CALDAV_PASSWORD = "stub-shared-secret"


@pytest.fixture()
def instance_caldav_config(radicale_server, settings):
    """Configure instance-level CalDAV settings pointing at Radicale.

    CALDAV_DEFAULT_URL is the CalDAV server root — the service resolves the
    per-user calendar-home-set via principal discovery, using the requesting
    user's OIDC identity email as the Basic Auth username (see
    ``CalDAVService.from_instance_config``).
    """
    settings.CALDAV_DEFAULT_URL = f"{radicale_server}/"
    settings.CALDAV_DEFAULT_PASSWORD = INSTANCE_CALDAV_PASSWORD


@pytest.fixture()
def instance_calendar(radicale_server, user_with_mailbox):
    """Create a calendar under the requesting user's principal on Radicale.

    Radicale with ``auth.type=none`` treats the Basic Auth username as the
    principal name and serves calendars under ``/{username}/``. The
    instance-level service authenticates as the requesting user's OIDC
    identity email (``CalDAVService.from_instance_config``), so the calendar
    must live under that user's path — not the mailbox's.
    """
    user_email = user_with_mailbox.email
    cal_url = f"{radicale_server}/{user_email}/instance-cal/"
    _mkcalendar(cal_url, "Instance Calendar", auth=(str(user_email), "ignored"))
    return radicale_server


@pytest.mark.django_db()
class TestCalendarInstanceConfig:
    """Tests using instance-level CalDAV settings instead of a per-mailbox Channel."""

    def test_list_calendars(
        self,
        api_client,
        mailbox,
        user_with_mailbox,
        instance_caldav_config,
        instance_calendar,
    ):
        api_client.force_authenticate(user=user_with_mailbox)
        resp = api_client.get(f"/api/v1.0/mailboxes/{mailbox.id}/calendar/calendars/")
        assert resp.status_code == 200
        assert len(resp.json()["calendars"]) >= 1

    def test_conflicts(
        self,
        api_client,
        mailbox,
        user_with_mailbox,
        instance_caldav_config,
        instance_calendar,
    ):
        api_client.force_authenticate(user=user_with_mailbox)
        now = datetime.now(tz=timezone.utc)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/conflicts/",
            {
                "start": (now + timedelta(hours=1)).isoformat(),
                "end": (now + timedelta(hours=2)).isoformat(),
            },
        )
        assert resp.status_code == 200

    def test_rsvp(
        self,
        api_client,
        mailbox,
        user_with_mailbox,
        instance_caldav_config,
        instance_calendar,
    ):
        api_client.force_authenticate(user=user_with_mailbox)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/rsvp/",
            {"ics_data": _make_ics(mailbox), "response": "ACCEPTED"},
        )
        assert resp.status_code == 200
        assert "task_id" in resp.json()

    def test_add_event(
        self,
        api_client,
        mailbox,
        user_with_mailbox,
        instance_caldav_config,
        instance_calendar,
    ):
        api_client.force_authenticate(user=user_with_mailbox)
        resp = api_client.post(
            f"/api/v1.0/mailboxes/{mailbox.id}/calendar/add/",
            {"ics_data": _make_ics(mailbox)},
        )
        assert resp.status_code == 200
        assert "task_id" in resp.json()

    def test_channel_overrides_instance_config(
        self,
        api_client,
        mailbox,
        user_with_mailbox,
        caldav_channel,
        instance_caldav_config,
        radicale_with_calendar,
    ):
        """Per-mailbox channel takes precedence over instance config."""
        api_client.force_authenticate(user=user_with_mailbox)
        resp = api_client.get(f"/api/v1.0/mailboxes/{mailbox.id}/calendar/calendars/")
        assert resp.status_code == 200
        assert len(resp.json()["calendars"]) >= 1

    def test_no_config_returns_empty_calendars(
        self, api_client, mailbox, user_with_mailbox, settings
    ):
        """Without channel or instance config, calendar list returns []."""
        settings.CALDAV_DEFAULT_URL = None
        settings.CALDAV_DEFAULT_PASSWORD = None
        api_client.force_authenticate(user=user_with_mailbox)
        resp = api_client.get(f"/api/v1.0/mailboxes/{mailbox.id}/calendar/calendars/")
        assert resp.status_code == 200
        assert resp.json()["calendars"] == []

    def test_no_config_returns_404_for_actions(
        self, api_client, mailbox, user_with_mailbox, settings
    ):
        """Without channel or instance config, action endpoints return 404."""
        settings.CALDAV_DEFAULT_URL = None
        settings.CALDAV_DEFAULT_PASSWORD = None
        api_client.force_authenticate(user=user_with_mailbox)
        base = f"/api/v1.0/mailboxes/{mailbox.id}/calendar"
        assert (
            api_client.post(
                f"{base}/rsvp/",
                {"ics_data": _make_ics(mailbox), "response": "ACCEPTED"},
            ).status_code
            == 404
        )
        assert (
            api_client.post(
                f"{base}/add/", {"ics_data": _make_ics(mailbox)}
            ).status_code
            == 404
        )
        now = datetime.now(tz=timezone.utc)
        assert (
            api_client.post(
                f"{base}/conflicts/",
                {
                    "start": now.isoformat(),
                    "end": (now + timedelta(hours=1)).isoformat(),
                },
            ).status_code
            == 404
        )


# ---------------------------------------------------------------------------
# Unit tests for CalDAVService helpers (no network)
# ---------------------------------------------------------------------------


class TestUpdatePartstat:
    """Direct tests for PARTSTAT rewriting, independent of any CalDAV server."""

    def _build(
        self,
        attendee_line="ATTENDEE;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:me@example.com",
    ):
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "PRODID:-//Test//Test//EN\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:x@example.com\r\n"
            "DTSTART:20260101T120000Z\r\n"
            "DTEND:20260101T130000Z\r\n"
            "SUMMARY:X\r\n"
            f"{attendee_line}\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        return ICalendar.from_ical(ics)

    @staticmethod
    def _attendee(cal):
        vevent = cal.walk("VEVENT")[0]
        att = vevent.get("ATTENDEE")
        if isinstance(att, list):
            att = att[0]
        return att

    def test_updates_existing_partstat_and_drops_rsvp(self):
        cal = self._build()
        CalDAVService._update_partstat(cal, "me@example.com", "ACCEPTED")
        att = self._attendee(cal)
        assert att.params["PARTSTAT"] == "ACCEPTED"
        assert "RSVP" not in att.params

    def test_adds_partstat_when_missing(self):
        cal = self._build("ATTENDEE:mailto:me@example.com")
        CalDAVService._update_partstat(cal, "me@example.com", "DECLINED")
        att = self._attendee(cal)
        assert att.params["PARTSTAT"] == "DECLINED"

    def test_case_insensitive_email_match(self):
        cal = self._build("ATTENDEE:mailto:ME@Example.COM")
        CalDAVService._update_partstat(cal, "me@example.com", "TENTATIVE")
        att = self._attendee(cal)
        assert att.params["PARTSTAT"] == "TENTATIVE"

    def test_leaves_other_attendees_untouched(self):
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "PRODID:-//Test//Test//EN\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:x@example.com\r\n"
            "DTSTART:20260101T120000Z\r\n"
            "DTEND:20260101T130000Z\r\n"
            "SUMMARY:X\r\n"
            "ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:other@example.com\r\n"
            "ATTENDEE;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:me@example.com\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        cal = ICalendar.from_ical(ics)
        CalDAVService._update_partstat(cal, "me@example.com", "ACCEPTED")

        attendees = cal.walk("VEVENT")[0].get("ATTENDEE")
        by_email = {str(a).lower(): a for a in attendees}
        assert by_email["mailto:me@example.com"].params["PARTSTAT"] == "ACCEPTED"
        assert by_email["mailto:other@example.com"].params["PARTSTAT"] == "NEEDS-ACTION"

    def test_returns_true_on_match(self):
        """The boolean return value lets callers distinguish "RSVP recorded"
        from "no-op write" — for ``respond_to_event`` the latter would
        silently ship an RSVP that never reaches the organizer."""
        cal = self._build()
        assert CalDAVService._update_partstat(cal, "me@example.com", "ACCEPTED") is True

    def test_returns_false_when_no_attendee_matches(self):
        cal = self._build("ATTENDEE:mailto:other@example.com")
        assert (
            CalDAVService._update_partstat(cal, "me@example.com", "ACCEPTED") is False
        )

    def test_substring_email_does_not_match(self):
        """An attendee whose address contains the target as a substring must
        not be updated; only an exact email match is."""
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "PRODID:-//Test//Test//EN\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:x@example.com\r\n"
            "DTSTART:20260101T120000Z\r\n"
            "DTEND:20260101T130000Z\r\n"
            "SUMMARY:X\r\n"
            "ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:notme@example.com\r\n"
            "ATTENDEE;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:me@example.com\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        cal = ICalendar.from_ical(ics)
        CalDAVService._update_partstat(cal, "me@example.com", "ACCEPTED")

        attendees = cal.walk("VEVENT")[0].get("ATTENDEE")
        by_email = {str(a).lower(): a for a in attendees}
        assert by_email["mailto:me@example.com"].params["PARTSTAT"] == "ACCEPTED"
        assert by_email["mailto:notme@example.com"].params["PARTSTAT"] == "NEEDS-ACTION"


class TestRebuildForStorage:
    """Default-deny ICS rebuild before storing on the CalDAV server.

    The rebuild keeps a fixed allowlist of RFC 5545 properties; everything
    else (VALARM, ATTACH, X-*, future iCal extensions) is dropped. This
    defends against:

      - Apple-style VALARM ACTION:EMAIL amplification (RFC 9074 §9).
      - X-ALT-DESC;FMTTYPE=text/html and other X-* injection vectors.
      - sabre/dav auto-dispatch of iTIP REQUEST on PUTs with
        ORGANIZER+ATTENDEE — covered separately by SCHEDULE-AGENT=CLIENT
        on the ``/add/`` path.
    """

    @staticmethod
    def _hostile_ics():
        return (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "PRODID:-//Evil Corp//EN\r\n"
            "METHOD:REQUEST\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:evt@example.com\r\n"
            "DTSTAMP:20260101T000000Z\r\n"
            "DTSTART:20260601T100000Z\r\n"
            "DTEND:20260601T110000Z\r\n"
            "SUMMARY:test\r\n"
            "DESCRIPTION:hi\r\n"
            "ORGANIZER;CN=Attacker;X-EVIL=1:mailto:attacker@example.com\r\n"
            "ATTENDEE;CN=v1;X-PWN=yes:mailto:victim1@target.example\r\n"
            "ATTENDEE:mailto:victim2@target.example\r\n"
            "ATTACH:data:text/html,<script>alert(1)</script>\r\n"
            "X-MS-OLK-CONFTYPE:0\r\n"
            "X-ALT-DESC;FMTTYPE=text/html:<b>evil</b>\r\n"
            "URL:javascript:alert(1)\r\n"
            "BEGIN:VALARM\r\n"
            "ACTION:EMAIL\r\n"
            "TRIGGER:-PT15M\r\n"
            "SUMMARY:Reminder\r\n"
            "DESCRIPTION:You have a meeting\r\n"
            "ATTENDEE:mailto:spam@target.example\r\n"
            "END:VALARM\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )

    def _rebuild(self, ics):
        return rebuild_for_storage(ICalendar.from_ical(ics))

    def test_drops_method(self):
        out = self._rebuild(self._hostile_ics())
        assert "METHOD" not in out

    def test_drops_all_valarms(self):
        """Apple's well-known ACTION:EMAIL amplification turns the
        calendar account into a mailer — VALARM must never survive."""
        out = self._rebuild(self._hostile_ics())
        for comp in out.walk("VEVENT"):
            assert not any(s.name == "VALARM" for s in comp.subcomponents)

    def test_drops_attach(self):
        out = self._rebuild(self._hostile_ics())
        for comp in out.walk("VEVENT"):
            assert "ATTACH" not in comp

    def test_drops_x_properties(self):
        out = self._rebuild(self._hostile_ics())
        for comp in out.walk("VEVENT"):
            for key in comp.keys():
                assert not key.upper().startswith("X-"), key

    def test_drops_javascript_url(self):
        """URL with unsafe schemes is dropped (defense against
        ``javascript:``/``data:``/``file:``)."""
        out = self._rebuild(self._hostile_ics())
        vevent = out.walk("VEVENT")[0]
        assert "URL" not in vevent

    def test_keeps_http_url(self):
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//x//EN\r\n"
            "BEGIN:VEVENT\r\nUID:u\r\nDTSTAMP:20260101T000000Z\r\n"
            "DTSTART:20260601T100000Z\r\nDTEND:20260601T110000Z\r\n"
            "URL:https://meet.example.com/abc\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        out = self._rebuild(ics)
        assert str(out.walk("VEVENT")[0]["URL"]) == "https://meet.example.com/abc"

    def test_strips_x_params_from_attendee(self):
        out = self._rebuild(self._hostile_ics())
        for att in out.walk("VEVENT")[0].get("ATTENDEE"):
            assert all(not k.upper().startswith("X-") for k in att.params)

    def test_strips_x_params_from_organizer(self):
        out = self._rebuild(self._hostile_ics())
        organizer = out.walk("VEVENT")[0].get("ORGANIZER")
        assert "X-EVIL" not in {k.upper() for k in organizer.params}

    def test_preserves_attendees(self):
        """Attendees are kept (users want to see who else was invited).
        iTIP suppression on /add/ is handled via SCHEDULE-AGENT, not by
        stripping attendees."""
        out = self._rebuild(self._hostile_ics())
        attendees = out.walk("VEVENT")[0].get("ATTENDEE")
        if not isinstance(attendees, list):
            attendees = [attendees]
        assert len(attendees) == 2

    def test_drops_event_without_uid(self):
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//x//EN\r\n"
            "BEGIN:VEVENT\r\nDTSTART:20260601T100000Z\r\n"
            "DTEND:20260601T110000Z\r\nSUMMARY:no-uid\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        out = self._rebuild(ics)
        assert len(out.walk("VEVENT")) == 0

    def test_synthesizes_missing_dtstamp(self):
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//x//EN\r\n"
            "BEGIN:VEVENT\r\nUID:u\r\n"
            "DTSTART:20260601T100000Z\r\nDTEND:20260601T110000Z\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        out = self._rebuild(ics)
        assert "DTSTAMP" in out.walk("VEVENT")[0]

    def test_rejects_unbounded_secondly_rrule(self):
        """SECONDLY without COUNT/UNTIL froze Thunderbird (Mozilla
        1770984) — drop the RRULE so the event becomes a single
        occurrence rather than infinite expansion."""
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//x//EN\r\n"
            "BEGIN:VEVENT\r\nUID:u\r\nDTSTAMP:20260101T000000Z\r\n"
            "DTSTART:20260601T100000Z\r\nDTEND:20260601T110000Z\r\n"
            "RRULE:FREQ=SECONDLY\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        out = self._rebuild(ics)
        assert "RRULE" not in out.walk("VEVENT")[0]

    def test_keeps_bounded_secondly_rrule(self):
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//x//EN\r\n"
            "BEGIN:VEVENT\r\nUID:u\r\nDTSTAMP:20260101T000000Z\r\n"
            "DTSTART:20260601T100000Z\r\nDTEND:20260601T110000Z\r\n"
            "RRULE:FREQ=SECONDLY;COUNT=10\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        out = self._rebuild(ics)
        assert "RRULE" in out.walk("VEVENT")[0]

    def test_preserves_referenced_vtimezone(self):
        """VTIMEZONE blocks whose TZID is referenced by a kept event's
        DTSTART/DTEND must survive — otherwise non-UTC events render at
        the wrong time."""
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//x//EN\r\n"
            "BEGIN:VTIMEZONE\r\nTZID:Europe/Paris\r\n"
            "BEGIN:STANDARD\r\nDTSTART:19710101T000000\r\n"
            "TZOFFSETFROM:+0100\r\nTZOFFSETTO:+0100\r\nTZNAME:CET\r\n"
            "END:STANDARD\r\nEND:VTIMEZONE\r\n"
            "BEGIN:VEVENT\r\nUID:u\r\nDTSTAMP:20260101T000000Z\r\n"
            "DTSTART;TZID=Europe/Paris:20260601T100000\r\n"
            "DTEND;TZID=Europe/Paris:20260601T110000\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        out = self._rebuild(ics)
        tzids = {str(vtz.get("TZID")) for vtz in out.walk("VTIMEZONE")}
        assert "Europe/Paris" in tzids

    def test_drops_unreferenced_vtimezone(self):
        """A VTIMEZONE that no kept event references is dead weight."""
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//x//EN\r\n"
            "BEGIN:VTIMEZONE\r\nTZID:America/Phantom\r\n"
            "BEGIN:STANDARD\r\nDTSTART:19710101T000000\r\n"
            "TZOFFSETFROM:-0500\r\nTZOFFSETTO:-0500\r\nTZNAME:EST\r\n"
            "END:STANDARD\r\nEND:VTIMEZONE\r\n"
            "BEGIN:VEVENT\r\nUID:u\r\nDTSTAMP:20260101T000000Z\r\n"
            "DTSTART:20260601T100000Z\r\nDTEND:20260601T110000Z\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        out = self._rebuild(ics)
        assert len(out.walk("VTIMEZONE")) == 0

    def test_does_not_mutate_input(self):
        """The rebuild must not modify the caller's parsed cal — the
        old in-place ``_filter_params`` would corrupt it via shared
        value objects."""
        ics = self._hostile_ics()
        cal = ICalendar.from_ical(ics)
        before = cal.to_ical()
        _ = rebuild_for_storage(cal)
        # Input must be byte-identical after rebuild.
        assert cal.to_ical() == before

    def test_always_uses_our_prodid(self):
        """The input's PRODID is attacker-controlled branding. Always
        stamp our own so the stored event isn't labeled "Created by
        Evil Corp" in the user's calendar app."""
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Evil//EN\r\n"
            "BEGIN:VEVENT\r\nUID:u\r\nDTSTAMP:20260101T000000Z\r\n"
            "DTSTART:20260601T100000Z\r\nDTEND:20260601T110000Z\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        out = self._rebuild(ics)
        assert "messages" in str(out["PRODID"])
        assert "Evil" not in str(out["PRODID"])

    def test_dtstamp_fallback_prefers_last_modified(self):
        """Synthesizing DTSTAMP from server-now breaks iTIP versioning;
        prefer LAST-MODIFIED → CREATED → now."""
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//x//EN\r\n"
            "BEGIN:VEVENT\r\nUID:u\r\n"
            "DTSTART:20260601T100000Z\r\nDTEND:20260601T110000Z\r\n"
            "LAST-MODIFIED:20260515T120000Z\r\n"
            "CREATED:20260501T000000Z\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        out = self._rebuild(ics)
        # LAST-MODIFIED wins over CREATED.
        assert out.walk("VEVENT")[0]["DTSTAMP"].dt == datetime(
            2026, 5, 15, 12, 0, 0, tzinfo=timezone.utc
        )

    def test_url_rejects_leading_whitespace_javascript(self):
        """Browsers strip leading whitespace before scheme — a value
        like " javascript:..." can become a script URL on click. The
        regex must NOT accept it as 'http(s)'."""
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//x//EN\r\n"
            "BEGIN:VEVENT\r\nUID:u\r\nDTSTAMP:20260101T000000Z\r\n"
            "DTSTART:20260601T100000Z\r\nDTEND:20260601T110000Z\r\n"
            "URL: javascript:alert(1)\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        out = self._rebuild(ics)
        assert "URL" not in out.walk("VEVENT")[0]

    def test_url_accepts_uppercase_https_scheme(self):
        """Browsers lowercase schemes; we should too."""
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//x//EN\r\n"
            "BEGIN:VEVENT\r\nUID:u\r\nDTSTAMP:20260101T000000Z\r\n"
            "DTSTART:20260601T100000Z\r\nDTEND:20260601T110000Z\r\n"
            "URL:HTTPS://example.com/foo\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        out = self._rebuild(ics)
        assert "URL" in out.walk("VEVENT")[0]


class TestScheduleAgentClient:
    """RFC 6638 §7.1 opt-out: SCHEDULE-AGENT=CLIENT on ORGANIZER tells the
    CalDAV server not to auto-dispatch iTIP messages on PUT — the standard
    way to prevent /add/ from becoming a mass-mailer."""

    def test_sets_schedule_agent_client_on_organizer(self):
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//x//EN\r\n"
            "BEGIN:VEVENT\r\nUID:u\r\nDTSTAMP:20260101T000000Z\r\n"
            "DTSTART:20260601T100000Z\r\nDTEND:20260601T110000Z\r\n"
            "ORGANIZER:mailto:a@example.com\r\n"
            "ATTENDEE:mailto:b@example.com\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        cal = ICalendar.from_ical(ics)
        CalDAVService._set_schedule_agent_client(cal)
        organizer = cal.walk("VEVENT")[0].get("ORGANIZER")
        assert organizer.params.get("SCHEDULE-AGENT") == "CLIENT"

    def test_handles_missing_organizer(self):
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//x//EN\r\n"
            "BEGIN:VEVENT\r\nUID:u\r\nDTSTAMP:20260101T000000Z\r\n"
            "DTSTART:20260601T100000Z\r\nDTEND:20260601T110000Z\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        cal = ICalendar.from_ical(ics)
        # Must not raise.
        CalDAVService._set_schedule_agent_client(cal)


class TestParseColor:
    """Validate CalDAV ``calendar-color`` parsing — only hex passes."""

    def test_six_hex(self):
        assert CalDAVService._parse_color("#1a2b3c") == "#1a2b3c"

    def test_three_hex(self):
        assert CalDAVService._parse_color("#abc") == "#abc"

    def test_eight_hex_trims_alpha(self):
        assert CalDAVService._parse_color("#1a2b3cff") == "#1a2b3c"

    def test_rejects_named_color(self):
        assert CalDAVService._parse_color("red") is None

    def test_rejects_rgb_function(self):
        assert CalDAVService._parse_color("rgb(255,0,0)") is None

    def test_rejects_css_injection(self):
        assert CalDAVService._parse_color("#fff; }body{display:none") is None

    def test_empty_returns_none(self):
        assert CalDAVService._parse_color("") is None
        assert CalDAVService._parse_color(None) is None


class TestRequestSameOriginGuard:
    """``_request`` must refuse to talk to any host but the configured one."""

    def test_request_refuses_cross_origin(self):
        service = CalDAVService(url="https://caldav.example.com/home/")
        with pytest.raises(CalDAVError):
            service._request("GET", "https://attacker.example.org/leak")

    def test_request_refuses_relative_url(self):
        """Relative URLs have no scheme/netloc — _same_origin returns
        False; defense-in-depth against a malformed PROPFIND href."""
        service = CalDAVService(url="https://caldav.example.com/home/")
        with pytest.raises(CalDAVError):
            service._request("GET", "/leak")

    def test_request_refuses_userinfo_confusion(self):
        """https://trusted.com@attacker.com/ has hostname=attacker.com
        per RFC 3986 — must be rejected."""
        service = CalDAVService(url="https://caldav.example.com/")
        with pytest.raises(CalDAVError):
            service._request(
                "GET", "https://caldav.example.com@attacker.example.org/leak"
            )

    def test_request_disables_redirects(self):
        """The same-origin guard only validates the initial URL — without
        ``allow_redirects=False`` a 302 from a (third-party) CalDAV server
        would bypass it. Verify the kwarg is forced even if a caller did
        not pass it."""
        service = CalDAVService(url="https://caldav.example.com/")
        captured = {}

        class _StubSession:
            def request(self, method, url, **kwargs):
                captured["allow_redirects"] = kwargs.get("allow_redirects")

                class _Resp:
                    status_code = 200
                    text = ""

                return _Resp()

        service._session = _StubSession()  # type: ignore[assignment]
        service._request("GET", "https://caldav.example.com/cal/")
        assert captured["allow_redirects"] is False


class TestSameOriginPortNormalization:
    """Default ports (80/443) must compare equal whether they're explicit
    in the URL or implicit — otherwise legit setups break."""

    def test_https_default_port_matches_implicit(self):
        s = CalDAVService(url="https://caldav.example.com/")
        assert s._same_origin("https://caldav.example.com:443/cal/")

    def test_https_implicit_matches_default_port(self):
        s = CalDAVService(url="https://caldav.example.com:443/")
        assert s._same_origin("https://caldav.example.com/cal/")

    def test_http_default_port_matches_implicit(self):
        s = CalDAVService(url="http://caldav.example.com/")
        assert s._same_origin("http://caldav.example.com:80/cal/")

    def test_explicit_nonstandard_port_must_match(self):
        s = CalDAVService(url="https://caldav.example.com:8443/")
        assert s._same_origin("https://caldav.example.com:8443/cal/")
        assert not s._same_origin("https://caldav.example.com/cal/")
        assert not s._same_origin("https://caldav.example.com:443/cal/")

    def test_different_scheme_not_same_origin(self):
        s = CalDAVService(url="https://caldav.example.com/")
        assert not s._same_origin("http://caldav.example.com/cal/")

    def test_case_insensitive_hostname(self):
        s = CalDAVService(url="https://caldav.example.com/")
        assert s._same_origin("https://Caldav.Example.COM/cal/")


@pytest.mark.django_db()
@pytest.mark.caldav_ssrf_real
class TestChannelSsrfGuard:
    """Verify the production SSRF guard fires on the per-channel path.

    This class opts out of the autouse bypass (see ``_bypass_caldav_ssrf``)
    so we test the real ``_build_ssrf_adapter`` — the rest of the suite
    targets localhost which the production guard correctly rejects.
    """

    def test_loopback_is_rejected(self, mailbox):

        channel = factories.ChannelFactory(
            mailbox=mailbox,
            type=ChannelTypes.CALDAV,
            settings={"url": "http://localhost:9999/"},
            encrypted_settings={"username": "u", "password": "p"},
        )
        service = CalDAVService.from_channel(channel)
        # The adapter is built lazily on first request. Force a request
        # so the guard fires.
        with pytest.raises(CalDAVError, match="loopback|private"):
            service._request("GET", "http://localhost:9999/")

    def test_ip_literal_is_rejected(self, mailbox):
        """Real CalDAV providers use domain names. Per-channel URLs with a
        raw IP literal (public OR private) are rejected outright so the
        per-channel guard can rely on DNS for the private-IP check."""

        channel = factories.ChannelFactory(
            mailbox=mailbox,
            type=ChannelTypes.CALDAV,
            settings={"url": "http://192.168.0.1/"},
            encrypted_settings={"username": "u", "password": "p"},
        )
        service = CalDAVService.from_channel(channel)
        with pytest.raises(CalDAVError, match="IP addresses are not allowed"):
            service._request("GET", "http://192.168.0.1/")

    def test_unsupported_scheme_is_rejected(self, mailbox):
        """``file://`` (and any non-http(s)) is rejected when the adapter
        builds. Belt-and-braces with the ``_same_origin`` guard, which
        already refuses URLs without a hostname."""

        channel = factories.ChannelFactory(
            mailbox=mailbox,
            type=ChannelTypes.CALDAV,
            settings={"url": "file:///etc/passwd"},
            encrypted_settings={"username": "u", "password": "p"},
        )
        service = CalDAVService.from_channel(channel)
        # Force adapter creation explicitly so the scheme check fires
        # (vs. the same-origin check, which would also reject this URL
        # but via a different code path).
        with pytest.raises(CalDAVError, match="scheme"):
            service._build_ssrf_adapter()


class TestPickCalendarUrl:
    """Direct tests for calendar URL selection / SSRF guard."""

    def _service_with_calendars(self, calendar_ids):
        service = CalDAVService(url="https://caldav.example.com/")
        # ``_pick_calendar_url`` calls ``list_calendars(writable_only=True)``;
        # accept (and ignore) the kwarg in the stub so this helper exercises
        # the same code path as production.
        service.list_calendars = lambda **_kw: [  # type: ignore[method-assign]
            {"id": cid, "name": cid} for cid in calendar_ids
        ]
        return service

    def test_returns_first_when_no_id_given(self):
        service = self._service_with_calendars(
            ["https://caldav.example.com/u/cal1/", "https://caldav.example.com/u/cal2/"]
        )
        assert service._pick_calendar_url(None) == "https://caldav.example.com/u/cal1/"

    def test_accepts_known_calendar_id(self):
        service = self._service_with_calendars(
            ["https://caldav.example.com/u/cal1/", "https://caldav.example.com/u/cal2/"]
        )
        assert (
            service._pick_calendar_url("https://caldav.example.com/u/cal2/")
            == "https://caldav.example.com/u/cal2/"
        )

    def test_rejects_arbitrary_url(self):
        """An attacker-controlled URL must not be used as a calendar target."""
        service = self._service_with_calendars(["https://caldav.example.com/u/cal1/"])
        with pytest.raises(CalDAVError):
            service._pick_calendar_url("https://attacker.example.org/evil/")

    def test_rejects_cross_origin_before_listing(self):
        """The origin check must reject foreign hosts even if list_calendars()
        somehow returned a matching entry — defense in depth."""
        service = CalDAVService(url="https://caldav.example.com/")
        called = {"n": 0}

        def _spy(**_kw):
            called["n"] += 1
            return [{"id": "https://attacker.example.org/evil/", "name": "evil"}]

        service.list_calendars = _spy  # type: ignore[method-assign]
        with pytest.raises(CalDAVError):
            service._pick_calendar_url("https://attacker.example.org/evil/")
        assert called["n"] == 0

    def test_rejects_scheme_relative_or_malformed(self):
        service = self._service_with_calendars(["https://caldav.example.com/u/cal1/"])
        with pytest.raises(CalDAVError):
            service._pick_calendar_url("/u/cal1/")

    def test_rejects_unknown_calendar_on_same_host(self):
        service = self._service_with_calendars(["https://caldav.example.com/u/cal1/"])
        with pytest.raises(CalDAVError):
            service._pick_calendar_url("https://caldav.example.com/u/other/")

    def test_raises_when_no_calendars(self):
        service = self._service_with_calendars([])
        with pytest.raises(CalDAVError):
            service._pick_calendar_url(None)

    def test_requests_writable_only_calendars(self):
        """``_pick_calendar_url`` must consult writable calendars only —
        otherwise a read-only shared id passes selection and only fails
        later at PUT time, with a misleading error."""
        service = CalDAVService(url="https://caldav.example.com/")
        seen_kwargs = {}

        def _spy(**kw):
            seen_kwargs.update(kw)
            return [{"id": "https://caldav.example.com/u/cal1/", "name": "cal1"}]

        service.list_calendars = _spy  # type: ignore[method-assign]
        service._pick_calendar_url(None)
        assert seen_kwargs == {"writable_only": True}


# ---------------------------------------------------------------------------
# UID sanitization in _put_event (defends against attacker-controlled ICS)
# ---------------------------------------------------------------------------


class TestPutEventUidSanitization:
    """The UID extracted from an ICS file flows into the PUT URL; malicious
    UIDs (path separators, traversal, CRLF) must never reach the server
    verbatim — they must either be percent-encoded or replaced by a UUID."""

    @staticmethod
    def _ics_with_uid(uid):
        return (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "BEGIN:VEVENT\r\n"
            f"UID:{uid}\r\n"
            "SUMMARY:test\r\n"
            "DTSTART:20260516T100000Z\r\n"
            "DTEND:20260516T110000Z\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )

    def _capture_put_url(self, ics_data):
        service = CalDAVService(url="https://caldav.example.com/home/")
        seen = {}

        def _fake_request(method, url, **_kwargs):
            seen["method"] = method
            seen["url"] = url

            class _R:
                status_code = 201
                text = ""

            return _R()

        service._request = _fake_request  # type: ignore[method-assign]
        service._put_event("https://caldav.example.com/home/cal/", ics_data)
        return seen["url"]

    def test_path_separator_uid_does_not_escape_collection(self):
        url = self._capture_put_url(self._ics_with_uid("../../etc/passwd"))
        # Either the UID got percent-encoded (no raw slashes) or it was
        # rejected and replaced by a generated UUID. Either way the PUT URL
        # must stay inside the original calendar collection.
        assert url.startswith("https://caldav.example.com/home/cal/")
        tail = url[len("https://caldav.example.com/home/cal/") :]
        assert "/" not in tail
        assert ".." not in tail
        assert tail.endswith(".ics")

    def test_crlf_uid_is_neutralized(self):
        url = self._capture_put_url(self._ics_with_uid("evil\r\nX-Header: pwn"))
        # No literal CR/LF may survive into the URL — they'd allow header
        # injection on the wire.
        assert "\r" not in url
        assert "\n" not in url

    def test_backslash_uid_is_neutralized(self):
        url = self._capture_put_url(self._ics_with_uid("a\\b"))
        tail = url[len("https://caldav.example.com/home/cal/") :]
        assert "\\" not in tail

    def test_safe_uid_is_preserved(self):
        url = self._capture_put_url(self._ics_with_uid("safe-uid-123@example.com"))
        assert url.endswith("/safe-uid-123%40example.com.ics") or url.endswith(
            "/safe-uid-123@example.com.ics"
        )


# ---------------------------------------------------------------------------
# Writable-only filter on list_calendars
# ---------------------------------------------------------------------------


def _make_propfind_response(calendars):
    """Build a multistatus body listing the given calendars.

    Each entry is (href, displayname, privileges) where privileges is a
    list of DAV tag names (without namespace) to emit under
    current-user-privilege-set, or None to omit the element entirely.
    """
    parts = [
        '<?xml version="1.0"?>',
        '<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">',
    ]
    for href, name, privileges in calendars:
        parts.append(f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>")
        parts.append(f"<d:displayname>{name}</d:displayname>")
        parts.append("<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>")
        if privileges is not None:
            parts.append("<d:current-user-privilege-set>")
            for p in privileges:
                parts.append(f"<d:privilege><d:{p}/></d:privilege>")
            parts.append("</d:current-user-privilege-set>")
        parts.append("</d:prop></d:propstat></d:response>")
    parts.append("</d:multistatus>")
    return "".join(parts)


class TestListCalendarsWritableFilter:
    """Unit tests for list_calendars(writable_only=True) parsing."""

    def _service_with_body(self, body):
        service = CalDAVService(url="https://caldav.example.com/home/")
        service._home_set = "https://caldav.example.com/home/"

        class _FakeResp:
            text = body

        service._propfind = lambda *a, **kw: _FakeResp()  # type: ignore[method-assign]
        return service

    def test_all_calendars_returned_when_not_filtering(self):
        body = _make_propfind_response(
            [
                ("/home/writable/", "Writable", ["read", "write"]),
                ("/home/readonly/", "Read only", ["read"]),
            ]
        )
        service = self._service_with_body(body)
        names = [c["name"] for c in service.list_calendars()]
        assert names == ["Writable", "Read only"]

    def test_filter_excludes_read_only_calendars(self):
        body = _make_propfind_response(
            [
                ("/home/writable/", "Writable", ["read", "write"]),
                ("/home/readonly/", "Read only", ["read"]),
            ]
        )
        service = self._service_with_body(body)
        names = [c["name"] for c in service.list_calendars(writable_only=True)]
        assert names == ["Writable"]

    def test_filter_accepts_write_content_as_sufficient(self):
        """Granular servers may report write-content instead of write."""
        body = _make_propfind_response(
            [("/home/cal/", "Cal", ["read", "write-content"])]
        )
        service = self._service_with_body(body)
        names = [c["name"] for c in service.list_calendars(writable_only=True)]
        assert names == ["Cal"]

    def test_filter_trusts_servers_without_privilege_set(self):
        """A server that omits current-user-privilege-set is trusted."""
        body = _make_propfind_response([("/home/cal/", "Cal", None)])
        service = self._service_with_body(body)
        names = [c["name"] for c in service.list_calendars(writable_only=True)]
        assert names == ["Cal"]

    def test_filter_excludes_when_privilege_set_lacks_write(self):
        """Privilege set present but no write-family privilege → excluded."""
        body = _make_propfind_response([("/home/cal/", "Cal", ["read"])])
        service = self._service_with_body(body)
        assert not service.list_calendars(writable_only=True)


# ---------------------------------------------------------------------------
# Owner email / type parsing from PROPFIND cs:invite/cs:organizer
# ---------------------------------------------------------------------------


def _make_propfind_with_owner(entries):
    """Build a multistatus body that mirrors suitenumerique/calendars output.

    Each entry is (href, displayname, organizer_href, owner_type) where:
      - ``organizer_href`` can be None to omit the cs:invite block
        (simulating a non-suite CalDAV server)
      - ``owner_type`` can be None to omit the ls:calendar-owner-type
        extension (suitenumerique emits it only for MAILBOX calendars;
        the user's own calendars don't carry it)
    Privileges aren't emitted — the writable-only path is exercised by
    the dedicated filter tests above.
    """
    parts = [
        '<?xml version="1.0"?>',
        '<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"'
        ' xmlns:cs="http://calendarserver.org/ns/"'
        ' xmlns:ls="http://lasuite.numerique.gouv.fr/ns/">',
    ]
    for entry in entries:
        # Backwards-compatible tuple shape: 3-tuple still works (treats
        # owner_type as absent) so older test cases don't have to grow
        # an extra field.
        if len(entry) == 3:
            href, name, organizer_href = entry
            owner_type = None
        else:
            href, name, organizer_href, owner_type = entry
        parts.append(f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>")
        parts.append(f"<d:displayname>{name}</d:displayname>")
        parts.append("<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>")
        if organizer_href is not None:
            parts.append(
                "<cs:invite><cs:organizer>"
                f"<d:href>{organizer_href}</d:href>"
                "</cs:organizer></cs:invite>"
            )
        if owner_type is not None:
            parts.append(
                f"<ls:calendar-owner-type>{owner_type}</ls:calendar-owner-type>"
            )
        parts.append("</d:prop></d:propstat></d:response>")
    parts.append("</d:multistatus>")
    return "".join(parts)


class TestListCalendarsOwnerParsing:
    """Unit tests for cs:invite/cs:organizer parsing in list_calendars."""

    def _service_with_body(self, body):
        service = CalDAVService(url="https://caldav.example.com/home/")
        service._home_set = "https://caldav.example.com/home/"

        class _FakeResp:
            text = body

        service._propfind = lambda *a, **kw: _FakeResp()  # type: ignore[method-assign]
        return service

    def test_personal_calendar_owner_is_user(self):
        body = _make_propfind_with_owner(
            [
                (
                    "/home/cal/",
                    "Personal",
                    "/caldav/principals/users/alice@example.com",
                ),
            ]
        )
        service = self._service_with_body(body)
        [cal] = service.list_calendars()
        assert cal["owner_email"] == "alice@example.com"
        assert cal["owner_type"] == "USER"

    def test_mailbox_calendar_owner_is_mailbox(self):
        body = _make_propfind_with_owner(
            [
                (
                    "/home/team/",
                    "Team",
                    "/caldav/principals/mailboxes/team@example.com",
                    "MAILBOX",
                ),
            ]
        )
        service = self._service_with_body(body)
        [cal] = service.list_calendars()
        assert cal["owner_email"] == "team@example.com"
        assert cal["owner_type"] == "MAILBOX"

    def test_missing_invite_block_yields_none(self):
        """Non-suitenumerique CalDAV servers omit cs:invite — owner stays None
        so the frontend can fall back to mailbox-email matching instead of
        silently hiding RSVP buttons everywhere."""
        body = _make_propfind_with_owner([("/home/cal/", "Plain", None)])
        service = self._service_with_body(body)
        [cal] = service.list_calendars()
        assert cal["owner_email"] is None
        assert cal["owner_type"] is None

    def test_owner_type_defaults_to_user_when_extension_absent(self):
        """suitenumerique emits ``ls:calendar-owner-type`` only for MAILBOX
        calendars; the user's own calendars omit it (404 propstat). When
        cs:invite is present but the extension is absent we report USER —
        the extension's absence is itself the signal."""
        body = _make_propfind_with_owner(
            [
                (
                    "/home/mine/",
                    "Mine",
                    "/caldav/principals/users/alice@example.com",
                    None,
                ),
            ]
        )
        service = self._service_with_body(body)
        [cal] = service.list_calendars()
        assert cal["owner_email"] == "alice@example.com"
        assert cal["owner_type"] == "USER"

    def test_owner_email_is_last_path_segment(self):
        """The principal href's trailing segment is taken verbatim as the
        owner email — no pattern matching on intermediate path bits, so
        custom CalDAV URL layouts (different prefix, longer path) still
        parse correctly."""
        body = _make_propfind_with_owner(
            [
                (
                    "/home/cal/",
                    "Custom",
                    "/some/custom/dav/principals/users/alice@example.com/",
                    None,
                ),
            ]
        )
        service = self._service_with_body(body)
        [cal] = service.list_calendars()
        assert cal["owner_email"] == "alice@example.com"

    def test_owner_email_returns_none_when_href_has_no_segments(self):
        """A bare slash or empty href yields no segment to use — return None
        instead of an empty string (which would match an attendee with an
        empty email field on garbage input)."""
        body = _make_propfind_with_owner([("/home/cal/", "Empty", "/", None)])
        service = self._service_with_body(body)
        [cal] = service.list_calendars()
        assert cal["owner_email"] is None
        assert cal["owner_type"] is None

    def test_calendar_order_respected(self):
        """Apple ``calendar-order`` is written by the Calendars frontend so
        users can reorder calendars; messages must honour the same order
        instead of falling back to server iteration order."""
        body = (
            '<?xml version="1.0"?>'
            '<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"'
            ' xmlns:a="http://apple.com/ns/ical/">'
            "<d:response><d:href>/home/a/</d:href><d:propstat><d:prop>"
            "<d:displayname>A-third</d:displayname>"
            "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>"
            "<a:calendar-order>30</a:calendar-order>"
            "</d:prop></d:propstat></d:response>"
            "<d:response><d:href>/home/b/</d:href><d:propstat><d:prop>"
            "<d:displayname>B-first</d:displayname>"
            "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>"
            "<a:calendar-order>10</a:calendar-order>"
            "</d:prop></d:propstat></d:response>"
            "<d:response><d:href>/home/c/</d:href><d:propstat><d:prop>"
            "<d:displayname>C-second</d:displayname>"
            "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>"
            "<a:calendar-order>20</a:calendar-order>"
            "</d:prop></d:propstat></d:response>"
            "</d:multistatus>"
        )
        service = self._service_with_body(body)
        names = [c["name"] for c in service.list_calendars()]
        assert names == ["B-first", "C-second", "A-third"]

    def test_unordered_calendars_sort_after_ordered_ones(self):
        """A calendar without an order value goes after ordered ones, and
        unordered calendars keep their relative server order (stable sort)
        — so a fresh, unranked calendar doesn't jump ahead of explicitly
        ranked ones."""
        body = (
            '<?xml version="1.0"?>'
            '<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"'
            ' xmlns:a="http://apple.com/ns/ical/">'
            "<d:response><d:href>/home/u1/</d:href><d:propstat><d:prop>"
            "<d:displayname>Unordered-1</d:displayname>"
            "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>"
            "</d:prop></d:propstat></d:response>"
            "<d:response><d:href>/home/o/</d:href><d:propstat><d:prop>"
            "<d:displayname>Ordered</d:displayname>"
            "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>"
            "<a:calendar-order>5</a:calendar-order>"
            "</d:prop></d:propstat></d:response>"
            "<d:response><d:href>/home/u2/</d:href><d:propstat><d:prop>"
            "<d:displayname>Unordered-2</d:displayname>"
            "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>"
            "</d:prop></d:propstat></d:response>"
            "</d:multistatus>"
        )
        service = self._service_with_body(body)
        names = [c["name"] for c in service.list_calendars()]
        assert names == ["Ordered", "Unordered-1", "Unordered-2"]

    def test_malformed_order_treated_as_unordered(self):
        """The order property comes from user input via PROPPATCH; a
        non-integer must not crash the listing — treat as unordered."""
        body = (
            '<?xml version="1.0"?>'
            '<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"'
            ' xmlns:a="http://apple.com/ns/ical/">'
            "<d:response><d:href>/home/g/</d:href><d:propstat><d:prop>"
            "<d:displayname>Garbage</d:displayname>"
            "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>"
            "<a:calendar-order>not-a-number</a:calendar-order>"
            "</d:prop></d:propstat></d:response>"
            "</d:multistatus>"
        )
        service = self._service_with_body(body)
        [cal] = service.list_calendars()
        assert cal["order"] is None
        assert cal["name"] == "Garbage"

    def test_percent_encoded_email_is_decoded(self):
        """Sabre/DAV happens to emit literal ``@`` but the spec lets a server
        URL-encode it. Without decoding, attendee matching would silently
        miss on those deployments — owner_email here must equal what
        appears in ATTENDEE:mailto:..."""
        body = _make_propfind_with_owner(
            [
                (
                    "/home/cal/",
                    "Encoded",
                    "/caldav/principals/mailboxes/team%40example.com",
                    "MAILBOX",
                ),
            ]
        )
        service = self._service_with_body(body)
        [cal] = service.list_calendars()
        assert cal["owner_email"] == "team@example.com"
        assert cal["owner_type"] == "MAILBOX"


# ---------------------------------------------------------------------------
# check_conflicts: per-identity PARTSTAT
# ---------------------------------------------------------------------------


class TestCheckConflictsPerIdentity:
    """check_conflicts surfaces a PARTSTAT per attendee identity, keyed by
    each calendar's owner — so a mailbox acting through several
    attendee-owned calendars gets the right prior RSVP for each."""

    @staticmethod
    def _ics(uid, start, end, *attendees):
        lines = "".join(
            f"ATTENDEE;PARTSTAT={partstat}:mailto:{email}\r\n"
            for email, partstat in attendees
        )
        return (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//Test//EN\r\n"
            "BEGIN:VEVENT\r\n"
            f"UID:{uid}\r\n"
            f"DTSTART:{start}\r\nDTEND:{end}\r\n"
            "SUMMARY:Shared invite\r\n"
            f"{lines}"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )

    @staticmethod
    def _service(calendars, events_by_cal):
        service = CalDAVService(url="https://caldav.example.com/home/")
        service._home_set = "https://caldav.example.com/home/"
        service.list_calendars = lambda *a, **kw: calendars  # type: ignore[method-assign]
        service._calendar_query = (  # type: ignore[method-assign]
            lambda cal_id, start, end: events_by_cal.get(cal_id, [])
        )
        return service

    def test_partstat_keyed_by_each_calendar_owner(self):
        """Two attendee-owned calendars → one PARTSTAT entry per owner,
        each taken from that owner's own stored copy."""
        uid = "shared@example.com"
        start, end = "20260601T100000Z", "20260601T110000Z"
        # Each stored copy carries both attendees; we surface the PARTSTAT
        # of the calendar's *owner*, not the acting mailbox blindly.
        attendees = (
            ("boss@example.com", "ACCEPTED"),
            ("assistant@example.com", "DECLINED"),
        )
        copy = self._ics(uid, start, end, *attendees)
        calendars = [
            {"id": "cal-boss", "name": "Boss", "owner_email": "boss@example.com"},
            {
                "id": "cal-asst",
                "name": "Asst",
                "owner_email": "assistant@example.com",
            },
        ]
        service = self._service(
            calendars,
            {"cal-boss": [copy], "cal-asst": [copy]},
        )
        result = service.check_conflicts(
            start=datetime(2026, 6, 1, 10, tzinfo=timezone.utc),
            end=datetime(2026, 6, 1, 11, tzinfo=timezone.utc),
            exclude_uid=uid,
            attendee_email="assistant@example.com",
        )
        assert result["existing_partstats"] == {
            "boss@example.com": "ACCEPTED",
            "assistant@example.com": "DECLINED",
        }
        assert not result["conflicts"]

    def test_falls_back_to_acting_mailbox_without_owner(self):
        """Servers that don't expose owner_email key the map by the acting
        mailbox, preserving single-identity behaviour."""
        uid = "shared@example.com"
        start, end = "20260601T100000Z", "20260601T110000Z"
        copy = self._ics(uid, start, end, ("user@example.com", "TENTATIVE"))
        calendars = [{"id": "cal", "name": "Plain", "owner_email": None}]
        service = self._service(calendars, {"cal": [copy]})
        result = service.check_conflicts(
            start=datetime(2026, 6, 1, 10, tzinfo=timezone.utc),
            end=datetime(2026, 6, 1, 11, tzinfo=timezone.utc),
            exclude_uid=uid,
            attendee_email="user@example.com",
        )
        assert result["existing_partstats"] == {"user@example.com": "TENTATIVE"}


# ---------------------------------------------------------------------------
# respond_to_event: per-calendar owner_email targeting
# ---------------------------------------------------------------------------


class TestRespondToEventOwnerTargeting:
    """When the selected calendar's owner is itself an attendee, the PARTSTAT
    update must target that owner — so the iTIP REPLY is sent as the right
    identity (e.g. responding as a shared mailbox from a personal session)."""

    @staticmethod
    def _ics(*attendees):
        attendee_lines = "".join(
            f"ATTENDEE;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{e}\r\n"
            for e in attendees
        )
        return (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "PRODID:-//Test//Test//EN\r\n"
            "METHOD:REQUEST\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:owner-target@example.com\r\n"
            "DTSTAMP:20260101T000000Z\r\n"
            "DTSTART:20260601T100000Z\r\n"
            "DTEND:20260601T110000Z\r\n"
            "SUMMARY:Test\r\n"
            "ORGANIZER:mailto:org@example.com\r\n"
            f"{attendee_lines}"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )

    def _service_with_calendars(self, calendars):
        service = CalDAVService(url="https://caldav.example.com/")
        service.list_calendars = lambda **_kw: calendars  # type: ignore[method-assign]
        captured = {}

        def _fake_put(url, ics_data):
            captured["url"] = url
            captured["ics"] = ics_data

        service._create_event = (  # type: ignore[method-assign]
            lambda url, _uid, ics_data: _fake_put(url, ics_data)
        )
        service._find_by_uid = lambda *_a: iter(())  # type: ignore[method-assign]
        return service, captured

    def test_uses_calendar_owner_when_on_attendee_list(self):
        """Calendar owner ``team@x`` is on the invite; PARTSTAT updates target
        it, not the mailbox fallback."""
        service, captured = self._service_with_calendars(
            [
                {
                    "id": "https://caldav.example.com/u/personal/",
                    "name": "Personal",
                    "owner_email": "alice@example.com",
                    "owner_type": "USER",
                },
                {
                    "id": "https://caldav.example.com/u/team/",
                    "name": "Team",
                    "owner_email": "team@example.com",
                    "owner_type": "MAILBOX",
                },
            ]
        )
        service.respond_to_event(
            ics_data=self._ics("team@example.com", "external@example.com"),
            response="ACCEPTED",
            attendee_email="alice@example.com",  # mailbox fallback (not in event)
            calendar_id="https://caldav.example.com/u/team/",
        )
        assert captured["url"] == "https://caldav.example.com/u/team/"
        cal = ICalendar.from_ical(captured["ics"])
        team_attendee = next(
            a
            for a in cal.walk("VEVENT")[0].get("ATTENDEE")
            if "team@example.com" in str(a).lower()
        )
        assert str(team_attendee.params.get("PARTSTAT")) == "ACCEPTED"

    def test_falls_back_to_attendee_email_when_owner_unknown(self):
        """No owner_email on the calendar (older backend) — RSVP must still
        work via the legacy mailbox-email path."""
        service, captured = self._service_with_calendars(
            [
                {
                    "id": "https://caldav.example.com/u/cal/",
                    "name": "Cal",
                    # owner_email absent on purpose
                },
            ]
        )
        service.respond_to_event(
            ics_data=self._ics("alice@example.com"),
            response="ACCEPTED",
            attendee_email="alice@example.com",
            calendar_id="https://caldav.example.com/u/cal/",
        )
        cal = ICalendar.from_ical(captured["ics"])
        att = cal.walk("VEVENT")[0].get("ATTENDEE")
        assert str(att.params.get("PARTSTAT")) == "ACCEPTED"

    def test_falls_back_to_attendee_email_when_owner_not_on_invite(self):
        """The selected calendar's owner isn't an attendee — fall back to the
        mailbox email so the user isn't silently blocked when both identities
        are valid candidates."""
        service, captured = self._service_with_calendars(
            [
                {
                    "id": "https://caldav.example.com/u/cal/",
                    "name": "Personal",
                    "owner_email": "personal@example.com",
                    "owner_type": "USER",
                },
            ]
        )
        service.respond_to_event(
            ics_data=self._ics("mailbox@example.com"),
            response="DECLINED",
            attendee_email="mailbox@example.com",
            calendar_id="https://caldav.example.com/u/cal/",
        )
        cal = ICalendar.from_ical(captured["ics"])
        att = cal.walk("VEVENT")[0].get("ATTENDEE")
        assert str(att.params.get("PARTSTAT")) == "DECLINED"


# ---------------------------------------------------------------------------
# Credential contract: Basic Auth user = OIDC identity email, password = setting
# ---------------------------------------------------------------------------


@pytest.mark.django_db()
def test_instance_config_sends_oidc_email_as_basic_auth_user(settings):
    """Instance-level auth: Basic Auth user must be the requesting user's
    OIDC identity email (NOT the mailbox address — the CalDAV provider
    keys principals on the OIDC ``email`` claim) and the password must be
    CALDAV_DEFAULT_PASSWORD verbatim."""
    settings.CALDAV_DEFAULT_URL = "https://caldav.example.com/"
    settings.CALDAV_DEFAULT_PASSWORD = "shared-secret-xyz"

    oidc_email = "alice@identity.example"
    service = CalDAVService.from_instance_config(oidc_email)

    assert service.username == oidc_email
    assert service.password == "shared-secret-xyz"
    assert service.session.auth == (oidc_email, "shared-secret-xyz")


_ORGANIZER_EVENT = """\
BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//EN
BEGIN:VEVENT
UID:{uid}
DTSTAMP:20260101T000000Z
DTSTART:20260601T100000Z
DTEND:20260601T110000Z
SEQUENCE:{seq}
SUMMARY:Team Meeting
ORGANIZER:mailto:organizer@example.com
ATTENDEE;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{attendee}
END:VEVENT
END:VCALENDAR"""

_REPLY_EVENT = """\
BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//EN
METHOD:REPLY
BEGIN:VEVENT
UID:{uid}
DTSTAMP:{dtstamp}
DTSTART:20260601T100000Z
DTEND:20260601T110000Z
SEQUENCE:{seq}
ORGANIZER:mailto:organizer@example.com
ATTENDEE;PARTSTAT={partstat}:mailto:{attendee}
END:VEVENT
END:VCALENDAR"""


def _attendee_partstat(vevent, target):
    """PARTSTAT of the ATTENDEE exactly matching ``target`` (mailto-stripped,
    lower-cased), or None."""
    target = target.strip().lower()
    attendees = vevent.get("ATTENDEE")
    if attendees is None:
        return None
    if not isinstance(attendees, list):
        attendees = [attendees]
    for a in attendees:
        addr = str(a).strip().lower()
        if addr.startswith("mailto:"):
            addr = addr[len("mailto:") :]
        if addr == target:
            return a.params.get("PARTSTAT")
    return None


@pytest.mark.django_db()
class TestApplyReply:
    """Service-level tests for CalDAVService.apply_reply against Radicale."""

    ATTENDEE = "attendee@example.com"

    def _seed(self, put_event, uid, seq=0, partstat="NEEDS-ACTION"):
        ics = _ORGANIZER_EVENT.format(uid=uid, seq=seq, attendee=self.ATTENDEE).replace(
            "PARTSTAT=NEEDS-ACTION", f"PARTSTAT={partstat}"
        )
        put_event(uid, ics)

    def _reply(
        self, uid, partstat="ACCEPTED", seq=0, dtstamp="20260102T000000Z", attendee=None
    ):
        return _REPLY_EVENT.format(
            uid=uid,
            seq=seq,
            dtstamp=dtstamp,
            partstat=partstat,
            attendee=attendee or self.ATTENDEE,
        )

    def _fetch_partstat(self, calendar_url, uid, attendee=None):
        resp = requests.get(
            calendar_url.rstrip("/") + f"/{uid}.ics",
            auth=(RADICALE_USER, RADICALE_PASSWORD),
            timeout=5,
        )
        assert resp.status_code == 200, resp.text
        vevent = ICalendar.from_ical(resp.text).walk("VEVENT")[0]
        return _attendee_partstat(vevent, attendee or self.ATTENDEE)

    def test_applies_partstat_to_organizer_event(
        self, caldav_channel, radicale_with_calendar
    ):
        calendar_url, put_event = radicale_with_calendar
        uid = "apply-1@example.com"
        self._seed(put_event, uid)
        service = CalDAVService.from_channel(caldav_channel)

        result = service.apply_reply(
            self._reply(uid, "ACCEPTED"), attendee_email=self.ATTENDEE
        )

        assert result["applied"] is True
        assert self._fetch_partstat(calendar_url, uid) == "ACCEPTED"

    def test_keeps_the_rest_of_the_stored_event(
        self, caldav_channel, radicale_with_calendar
    ):
        calendar_url, put_event = radicale_with_calendar
        uid = "apply-keep@example.com"
        put_event(
            uid,
            _ORGANIZER_EVENT.format(uid=uid, seq=0, attendee=self.ATTENDEE).replace(
                "END:VEVENT",
                "X-LS-NOTE:Bring the slides\n"
                "CONFERENCE;VALUE=URI:https://visio.example.com/room\n"
                "BEGIN:VALARM\n"
                "ACTION:DISPLAY\n"
                "DESCRIPTION:Reminder\n"
                "TRIGGER:-PT15M\n"
                "END:VALARM\n"
                "END:VEVENT",
            ),
        )
        service = CalDAVService.from_channel(caldav_channel)

        result = service.apply_reply(
            self._reply(uid, "ACCEPTED"), attendee_email=self.ATTENDEE
        )

        assert result["applied"] is True
        resp = requests.get(
            calendar_url.rstrip("/") + f"/{uid}.ics",
            auth=(RADICALE_USER, RADICALE_PASSWORD),
            timeout=5,
        )
        vevent = ICalendar.from_ical(resp.text).walk("VEVENT")[0]
        assert _attendee_partstat(vevent, self.ATTENDEE) == "ACCEPTED"
        assert str(vevent["X-LS-NOTE"]) == "Bring the slides"
        assert str(vevent["CONFERENCE"]) == "https://visio.example.com/room"
        assert len(vevent.walk("VALARM")) == 1

    def test_does_not_set_schedule_agent(self, caldav_channel, radicale_with_calendar):
        calendar_url, put_event = radicale_with_calendar
        uid = "apply-sa@example.com"
        self._seed(put_event, uid)
        service = CalDAVService.from_channel(caldav_channel)

        service.apply_reply(self._reply(uid, "ACCEPTED"), attendee_email=self.ATTENDEE)

        resp = requests.get(
            calendar_url.rstrip("/") + f"/{uid}.ics",
            auth=(RADICALE_USER, RADICALE_PASSWORD),
            timeout=5,
        )
        vevent = ICalendar.from_ical(resp.text).walk("VEVENT")[0]
        assert "SCHEDULE-AGENT" not in vevent.get("ORGANIZER").params

    def test_attendee_not_on_event_is_noop(
        self, caldav_channel, radicale_with_calendar
    ):
        calendar_url, put_event = radicale_with_calendar
        uid = "apply-stranger@example.com"
        self._seed(put_event, uid)
        service = CalDAVService.from_channel(caldav_channel)

        result = service.apply_reply(
            self._reply(uid, "ACCEPTED", attendee="stranger@example.com"),
            attendee_email="stranger@example.com",
        )

        assert result["applied"] is False
        assert result["reason"] == "attendee-not-on-event"
        assert self._fetch_partstat(calendar_url, uid) == "NEEDS-ACTION"

    def test_no_matching_uid_is_noop(self, caldav_channel, radicale_with_calendar):
        _, put_event = radicale_with_calendar
        self._seed(put_event, "seeded@example.com")
        service = CalDAVService.from_channel(caldav_channel)

        result = service.apply_reply(
            self._reply("nonexistent@example.com"), attendee_email=self.ATTENDEE
        )

        assert result["applied"] is False
        assert result["reason"] == "no-matching-event"

    def test_older_sequence_is_applied(self, caldav_channel, radicale_with_calendar):
        calendar_url, put_event = radicale_with_calendar
        uid = "apply-seq@example.com"
        self._seed(put_event, uid, seq=5)
        service = CalDAVService.from_channel(caldav_channel)

        result = service.apply_reply(
            self._reply(uid, "ACCEPTED", seq=2), attendee_email=self.ATTENDEE
        )

        assert result == {"applied": True, "reason": "applied"}
        assert self._fetch_partstat(calendar_url, uid) == "ACCEPTED"

    def test_same_answer_is_not_written_again(
        self, caldav_channel, radicale_with_calendar
    ):
        _, put_event = radicale_with_calendar
        uid = "apply-twice@example.com"
        self._seed(put_event, uid)
        service = CalDAVService.from_channel(caldav_channel)
        reply = self._reply(uid, "ACCEPTED")
        assert service.apply_reply(reply, attendee_email=self.ATTENDEE)["applied"]

        with mock.patch.object(service, "_put_resource") as put_resource:
            result = service.apply_reply(reply, attendee_email=self.ATTENDEE)

        assert result == {"applied": False, "reason": "unchanged"}
        put_resource.assert_not_called()

    def test_replies_apply_in_arrival_order(
        self, caldav_channel, radicale_with_calendar
    ):
        # The task of the later reply runs first. The time of arrival decides,
        # not DTSTAMP: the older reply has the newer DTSTAMP.
        calendar_url, put_event = radicale_with_calendar
        uid = "apply-reorder@example.com"
        self._seed(put_event, uid)
        service = CalDAVService.from_channel(caldav_channel)

        later = service.apply_reply(
            self._reply(uid, "DECLINED", dtstamp="20260101T000000Z"),
            attendee_email=self.ATTENDEE,
            received_at=200.0,
        )
        older = service.apply_reply(
            self._reply(uid, "ACCEPTED", dtstamp="20260102T000000Z"),
            attendee_email=self.ATTENDEE,
            received_at=100.0,
        )

        assert later == {"applied": True, "reason": "applied"}
        assert older == {"applied": False, "reason": "superseded"}
        assert self._fetch_partstat(calendar_url, uid) == "DECLINED"

    def test_crafted_two_attendee_payload_leaves_victim_untouched(
        self, caldav_channel, radicale_with_calendar
    ):
        calendar_url, put_event = radicale_with_calendar
        uid = "apply-attack@example.com"
        victim = "victim@corp.example"
        event = _ORGANIZER_EVENT.format(uid=uid, seq=0, attendee=victim)
        put_event(uid, event)
        service = CalDAVService.from_channel(caldav_channel)

        # From=attacker (verified); the reply's only PARTSTAT is on victim.
        reply = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//T//EN\r\nMETHOD:REPLY\r\n"
            "BEGIN:VEVENT\r\n"
            f"UID:{uid}\r\nDTSTAMP:20260102T000000Z\r\n"
            "DTSTART:20260601T100000Z\r\nDTEND:20260601T110000Z\r\nSEQUENCE:0\r\n"
            "ORGANIZER:mailto:organizer@example.com\r\n"
            "ATTENDEE:mailto:attacker@corp.example\r\n"
            f"ATTENDEE;PARTSTAT=DECLINED:mailto:{victim}\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )

        result = service.apply_reply(reply, attendee_email="attacker@corp.example")

        assert result["applied"] is False
        assert result["reason"] == "attendee-mismatch"
        assert self._fetch_partstat(calendar_url, uid, attendee=victim) == (
            "NEEDS-ACTION"
        )

    def test_reply_to_one_occurrence_of_a_single_event_is_noop(
        self, caldav_channel, radicale_with_calendar
    ):
        calendar_url, put_event = radicale_with_calendar
        uid = "apply-recur@example.com"
        self._seed(put_event, uid)
        service = CalDAVService.from_channel(caldav_channel)

        reply = self._reply(uid, "ACCEPTED").replace(
            "SEQUENCE:0", "SEQUENCE:0\nRECURRENCE-ID:20260601T100000Z"
        )
        result = service.apply_reply(reply, attendee_email=self.ATTENDEE)

        assert result["applied"] is False
        assert result["reason"] == "no-matching-occurrence"
        assert self._fetch_partstat(calendar_url, uid) == "NEEDS-ACTION"

    def test_unparseable_reply_reason(self, caldav_channel):
        service = CalDAVService.from_channel(caldav_channel)
        result = service.apply_reply("not a calendar", attendee_email=self.ATTENDEE)
        assert result["applied"] is False
        assert result["reason"] == "unparseable-reply"

    def test_reply_without_dtstart_parses(self):
        # RFC 5546 makes DTSTART optional in a REPLY. The lookup uses the UID.
        reply = self._reply("no-dtstart@example.com").replace(
            "DTSTART:20260601T100000Z\n", ""
        )
        parsed, reason = parse_reply(reply, self.ATTENDEE)
        assert reason is None
        assert parsed.uid == "no-dtstart@example.com"

    def test_reply_without_dtstamp_parses(self):
        reply = self._reply("no-dtstamp@example.com").replace(
            "DTSTAMP:20260102T000000Z\n", ""
        )
        parsed, reason = parse_reply(reply, self.ATTENDEE)
        assert reason is None
        assert parsed.answers[0].partstat == "ACCEPTED"

    def test_no_etag_refuses_unconditional_write(self, caldav_channel):
        service = CalDAVService.from_channel(caldav_channel)
        stored = ICalendar.from_ical(
            _ORGANIZER_EVENT.format(uid="noetag", seq=0, attendee=self.ATTENDEE)
        )
        reply, _ = parse_reply(self._reply("noetag", "ACCEPTED"), self.ATTENDEE)
        put_calls = []

        with (
            mock.patch.object(
                service, "_get_resource", return_value=(stored.to_ical().decode(), "")
            ),
            mock.patch.object(
                service,
                "_put_resource",
                side_effect=lambda *a, **k: put_calls.append(1),
            ),
        ):
            result = service._apply_reply_to_resource(
                "http://x/e.ics", stored, "", reply
            )

        assert result == {"applied": False, "reason": "no-etag"}
        assert not put_calls  # never PUT without a precondition

    def test_skips_non_organizer_copy(self, caldav_channel):
        # Two same-UID copies: one where the mailbox is merely an attendee
        # (ORGANIZER=someone else), one it actually organizes. Only the latter
        # may be written when organizer_email is enforced.
        service = CalDAVService.from_channel(caldav_channel)
        organizer = "boss@example.com"
        attendee_copy = _ORGANIZER_EVENT.format(
            uid="dup", seq=0, attendee=self.ATTENDEE
        )  # ORGANIZER=organizer@example.com (not the recipient)
        organizer_copy = attendee_copy.replace(
            "mailto:organizer@example.com", f"mailto:{organizer}"
        )
        written = {}

        with (
            mock.patch.object(
                service, "list_calendars", return_value=[{"id": service.url + "cal/"}]
            ),
            mock.patch.object(
                service,
                "_find_by_uid",
                return_value=[
                    (service.url + "cal/attendee.ics", "e1", attendee_copy),
                    (service.url + "cal/organizer.ics", "e2", organizer_copy),
                ],
            ),
            mock.patch.object(
                service,
                "_put_resource",
                side_effect=lambda url, body, etag=None: written.update(url=url),
            ),
        ):
            result = service.apply_reply(
                self._reply("dup", "ACCEPTED"),
                attendee_email=self.ATTENDEE,
                organizer_email=organizer,
            )

        assert result["applied"] is True
        assert written["url"].endswith("organizer.ics")  # not the attendee copy

    def test_writes_to_resource_href_not_uid_filename(
        self, caldav_channel, radicale_with_calendar
    ):
        # Event stored at a filename that does NOT equal its UID.
        calendar_url, _ = radicale_with_calendar
        uid = "uid-differs@example.com"
        filename = "random-filename-xyz"
        _put_event(
            calendar_url,
            filename,
            _ORGANIZER_EVENT.format(uid=uid, seq=0, attendee=self.ATTENDEE),
            auth=(RADICALE_USER, RADICALE_PASSWORD),
        )
        service = CalDAVService.from_channel(caldav_channel)

        result = service.apply_reply(
            self._reply(uid, "ACCEPTED"), attendee_email=self.ATTENDEE
        )

        assert result["applied"] is True
        # The real resource is updated in place.
        resp = requests.get(
            calendar_url.rstrip("/") + f"/{filename}.ics",
            auth=(RADICALE_USER, RADICALE_PASSWORD),
            timeout=5,
        )
        assert resp.status_code == 200
        vevent = ICalendar.from_ical(resp.text).walk("VEVENT")[0]
        assert _attendee_partstat(vevent, self.ATTENDEE) == "ACCEPTED"
        # No duplicate created at the UID-derived filename.
        dup = requests.get(
            calendar_url.rstrip("/") + "/" + quote(uid, safe="") + ".ics",
            auth=(RADICALE_USER, RADICALE_PASSWORD),
            timeout=5,
        )
        assert dup.status_code == 404

    def test_conditional_put_sends_if_match(
        self, caldav_channel, radicale_with_calendar
    ):
        _, put_event = radicale_with_calendar
        uid = "ifmatch@example.com"
        self._seed(put_event, uid)
        service = CalDAVService.from_channel(caldav_channel)
        seen = []
        real = service._request

        def spy(method, url, **kw):
            seen.append((method, dict(kw.get("headers") or {})))
            return real(method, url, **kw)

        with mock.patch.object(service, "_request", side_effect=spy):
            result = service.apply_reply(
                self._reply(uid, "ACCEPTED"), attendee_email=self.ATTENDEE
            )

        assert result["applied"] is True
        put_headers = [h for m, h in seen if m == "PUT"]
        assert put_headers
        assert any("If-Match" in h for h in put_headers)

    def test_conditional_put_retries_once_on_412(self, caldav_channel):
        service = CalDAVService.from_channel(caldav_channel)
        stored = ICalendar.from_ical(
            _ORGANIZER_EVENT.format(uid="retry", seq=0, attendee=self.ATTENDEE)
        )
        reply, _ = parse_reply(self._reply("retry", "ACCEPTED"), self.ATTENDEE)
        fresh = _ORGANIZER_EVENT.format(uid="retry", seq=0, attendee=self.ATTENDEE)
        puts = []

        def put_side(url, body, etag=None):
            puts.append(etag)
            if len(puts) == 1:
                raise CalDAVError("precondition failed", status_code=412)

        with (
            mock.patch.object(service, "_put_resource", side_effect=put_side),
            mock.patch.object(service, "_get_resource", return_value=(fresh, "etag-2")),
        ):
            result = service._apply_reply_to_resource(
                "http://x/retry.ics", stored, "etag-1", reply
            )

        assert result == {"applied": True, "reason": "applied"}
        assert len(puts) == 2  # first 412, refetch + retry succeeded
        assert puts[1] == "etag-2"  # retry used the freshly-fetched etag

    @pytest.mark.parametrize("etag", ["etag-1", ""])
    def test_refreshed_event_with_another_organizer_is_not_written(
        self, caldav_channel, etag
    ):
        # After a 412, or to get a missing etag, the event is read again.
        service = CalDAVService.from_channel(caldav_channel)
        event = _ORGANIZER_EVENT.format(uid="moved", seq=0, attendee=self.ATTENDEE)
        reply, _ = parse_reply(self._reply("moved", "ACCEPTED"), self.ATTENDEE)
        reply = replace(reply, organizer="organizer@example.com")
        fresh = event.replace("organizer@example.com", "other@example.com")
        puts = []

        def put_side(url, body, etag=None):
            puts.append(etag)
            raise CalDAVError("precondition failed", status_code=412)

        with (
            mock.patch.object(service, "_put_resource", side_effect=put_side),
            mock.patch.object(service, "_get_resource", return_value=(fresh, "etag-2")),
        ):
            result = service._apply_reply_to_resource(
                "http://x/moved.ics", ICalendar.from_ical(event), etag, reply
            )

        assert result == {"applied": False, "reason": "no-matching-event"}
        assert puts == (["etag-1"] if etag else [])

    def test_conditional_put_retries_later_after_second_412(self, caldav_channel):
        service = CalDAVService.from_channel(caldav_channel)
        stored = ICalendar.from_ical(
            _ORGANIZER_EVENT.format(uid="retry", seq=0, attendee=self.ATTENDEE)
        )
        reply, _ = parse_reply(self._reply("retry", "ACCEPTED"), self.ATTENDEE)
        fresh = _ORGANIZER_EVENT.format(uid="retry", seq=0, attendee=self.ATTENDEE)

        def always_412(url, body, etag=None):
            raise CalDAVError("precondition failed", status_code=412)

        with (
            mock.patch.object(service, "_put_resource", side_effect=always_412),
            mock.patch.object(service, "_get_resource", return_value=(fresh, "etag-2")),
            pytest.raises(CalDAVTransientError),
        ):
            service._apply_reply_to_resource(
                "http://x/retry.ics", stored, "etag-1", reply
            )


@pytest.mark.django_db()
def test_reply_with_an_empty_sequence_is_applied(
    caldav_channel, radicale_with_calendar
):
    calendar_url, put_event = radicale_with_calendar
    uid = "apply-empty-seq@example.com"
    attendee = TestApplyReply.ATTENDEE
    put_event(uid, _ORGANIZER_EVENT.format(uid=uid, seq=0, attendee=attendee))
    service = CalDAVService.from_channel(caldav_channel)

    # SabreDAV writes "SEQUENCE:" in the REPLY to an event that has none.
    reply = _REPLY_EVENT.format(
        uid=uid,
        seq="",
        dtstamp="20260102T000000Z",
        partstat="ACCEPTED",
        attendee=attendee,
    )
    result = service.apply_reply(reply, attendee_email=attendee)

    assert result == {"applied": True, "reason": "applied"}
    resp = requests.get(
        calendar_url.rstrip("/") + f"/{uid}.ics",
        auth=(RADICALE_USER, RADICALE_PASSWORD),
        timeout=5,
    )
    vevent = ICalendar.from_ical(resp.text).walk("VEVENT")[0]
    assert _attendee_partstat(vevent, attendee) == "ACCEPTED"


@pytest.mark.django_db()
def test_reply_to_a_moved_occurrence_updates_its_exception(
    caldav_channel, radicale_with_calendar
):
    calendar_url, put_event = radicale_with_calendar
    uid = "apply-series@example.com"
    attendee = TestApplyReply.ATTENDEE
    series = _ORGANIZER_EVENT.format(uid=uid, seq=0, attendee=attendee)
    exception = (
        series.split("BEGIN:VEVENT")[1]
        .split("END:VEVENT")[0]
        .replace("DTSTART:20260601T100000Z", "DTSTART:20260608T140000Z")
        .replace("DTEND:20260601T110000Z", "DTEND:20260608T150000Z")
        .replace("SEQUENCE:0", "SEQUENCE:1\nRECURRENCE-ID:20260608T100000Z")
    )
    put_event(
        uid,
        series.replace("SEQUENCE:0", "SEQUENCE:0\nRRULE:FREQ=WEEKLY;COUNT=8").replace(
            "END:VCALENDAR", f"BEGIN:VEVENT{exception}END:VEVENT\nEND:VCALENDAR"
        ),
    )
    service = CalDAVService.from_channel(caldav_channel)

    # The reply has the new time of the occurrence, as the attendee sees it.
    reply = (
        _REPLY_EVENT.format(
            uid=uid,
            seq=1,
            dtstamp="20260102T000000Z",
            partstat="DECLINED",
            attendee=attendee,
        )
        .replace("DTSTART:20260601T100000Z", "DTSTART:20260608T140000Z")
        .replace("DTEND:20260601T110000Z", "DTEND:20260608T150000Z")
        .replace("SEQUENCE:1", "SEQUENCE:1\nRECURRENCE-ID:20260608T100000Z")
    )
    result = service.apply_reply(reply, attendee_email=attendee)

    assert result == {"applied": True, "reason": "applied"}
    resp = requests.get(
        calendar_url.rstrip("/") + f"/{uid}.ics",
        auth=(RADICALE_USER, RADICALE_PASSWORD),
        timeout=5,
    )
    partstats = {
        "RECURRENCE-ID" in event: _attendee_partstat(event, attendee)
        for event in ICalendar.from_ical(resp.text).walk("VEVENT")
    }
    assert partstats == {False: "NEEDS-ACTION", True: "DECLINED"}


@pytest.mark.django_db()
def test_reply_finds_a_series_without_an_occurrence_at_its_start(
    caldav_channel, radicale_with_calendar
):
    # The organizer removed the first occurrence. The reply for the series
    # has the DTSTART of the series, where the series has no occurrence.
    calendar_url, put_event = radicale_with_calendar
    uid = "apply-first-excluded@example.com"
    attendee = TestApplyReply.ATTENDEE
    put_event(
        uid,
        _ORGANIZER_EVENT.format(uid=uid, seq=0, attendee=attendee).replace(
            "SEQUENCE:0",
            "SEQUENCE:0\nRRULE:FREQ=WEEKLY;COUNT=8\nEXDATE:20260601T100000Z",
        ),
    )
    service = CalDAVService.from_channel(caldav_channel)

    result = service.apply_reply(
        _REPLY_EVENT.format(
            uid=uid,
            seq=0,
            dtstamp="20260102T000000Z",
            partstat="ACCEPTED",
            attendee=attendee,
        ),
        attendee_email=attendee,
    )

    assert result == {"applied": True, "reason": "applied"}
    resp = requests.get(
        calendar_url.rstrip("/") + f"/{uid}.ics",
        auth=(RADICALE_USER, RADICALE_PASSWORD),
        timeout=5,
    )
    (series,) = ICalendar.from_ical(resp.text).walk("VEVENT")
    assert _attendee_partstat(series, attendee) == "ACCEPTED"


@pytest.mark.django_db()
def test_reply_to_a_regular_occurrence_adds_an_exception(
    caldav_channel, radicale_with_calendar
):
    calendar_url, put_event = radicale_with_calendar
    uid = "apply-new-exception@example.com"
    attendee = TestApplyReply.ATTENDEE
    put_event(
        uid,
        _ORGANIZER_EVENT.format(uid=uid, seq=0, attendee=attendee).replace(
            "SEQUENCE:0", "SEQUENCE:0\nRRULE:FREQ=WEEKLY;COUNT=8"
        ),
    )
    service = CalDAVService.from_channel(caldav_channel)

    reply = (
        _REPLY_EVENT.format(
            uid=uid,
            seq=0,
            dtstamp="20260102T000000Z",
            partstat="DECLINED",
            attendee=attendee,
        )
        .replace("DTSTART:20260601T100000Z", "DTSTART:20260615T100000Z")
        .replace("DTEND:20260601T110000Z", "DTEND:20260615T110000Z")
        .replace("SEQUENCE:0", "SEQUENCE:0\nRECURRENCE-ID:20260615T100000Z")
    )
    result = service.apply_reply(reply, attendee_email=attendee)

    assert result == {"applied": True, "reason": "applied"}
    resp = requests.get(
        calendar_url.rstrip("/") + f"/{uid}.ics",
        auth=(RADICALE_USER, RADICALE_PASSWORD),
        timeout=5,
    )
    series, exception = sorted(
        ICalendar.from_ical(resp.text).walk("VEVENT"),
        key=lambda event: "RECURRENCE-ID" in event,
    )
    assert _attendee_partstat(series, attendee) == "NEEDS-ACTION"
    assert "RRULE" in series
    assert _attendee_partstat(exception, attendee) == "DECLINED"
    assert exception["RECURRENCE-ID"].dt == datetime(
        2026, 6, 15, 10, 0, tzinfo=timezone.utc
    )
    assert exception["DTSTART"].dt == exception["RECURRENCE-ID"].dt
    assert "RRULE" not in exception


def test_put_with_a_redirect_is_not_a_write():
    service = CalDAVService(url="http://caldav.example/")
    moved = mock.Mock(status_code=301)

    with (
        mock.patch.object(service, "_request", return_value=moved),
        pytest.raises(CalDAVError) as error,
    ):
        service._put_resource("http://caldav.example/e.ics", "ICS", '"1"')

    assert error.value.status_code == 301


@pytest.mark.django_db()
def test_enqueue_itip_reply_fans_out_to_mailbox_users(mailbox):
    u1 = factories.UserFactory()
    u2 = factories.UserFactory()
    factories.MailboxAccessFactory(
        mailbox=mailbox, user=u1, role=MailboxRoleChoices.ADMIN
    )
    factories.MailboxAccessFactory(
        mailbox=mailbox, user=u2, role=MailboxRoleChoices.EDITOR
    )

    with mock.patch(
        "core.services.calendar.tasks.calendar_apply_reply_task.delay"
    ) as delay:
        _enqueue_itip_reply(mailbox, "ICS", "alice@corp.example")

    emails = {c.kwargs["user_email"] for c in delay.call_args_list}
    assert emails == {u1.email, u2.email}
    assert all(c.kwargs["channel_id"] is None for c in delay.call_args_list)
    assert all(
        c.kwargs["attendee_email"] == "alice@corp.example" for c in delay.call_args_list
    )
    assert all(
        c.kwargs["organizer_email"] == str(mailbox) for c in delay.call_args_list
    )


@pytest.mark.django_db()
@pytest.mark.parametrize("email", [None, ""])
def test_enqueue_itip_reply_skips_a_user_without_email(mailbox, email):
    user = factories.UserFactory(email=email)
    factories.MailboxAccessFactory(
        mailbox=mailbox, user=user, role=MailboxRoleChoices.ADMIN
    )

    with mock.patch(
        "core.services.calendar.tasks.calendar_apply_reply_task.delay"
    ) as delay:
        _enqueue_itip_reply(mailbox, "ICS", "alice@corp.example")

    assert delay.call_count == 0


@pytest.mark.django_db()
def test_enqueue_itip_reply_fans_out_across_all_caldav_channels(mailbox):
    c1 = factories.ChannelFactory(
        mailbox=mailbox,
        type=ChannelTypes.CALDAV,
        settings={"url": "https://cal.example/a/"},
        encrypted_settings={"username": "u", "password": "p"},
    )
    c2 = factories.ChannelFactory(
        mailbox=mailbox,
        type=ChannelTypes.CALDAV,
        settings={"url": "https://cal.example/b/"},
        encrypted_settings={"username": "u", "password": "p"},
    )

    with mock.patch(
        "core.services.calendar.tasks.calendar_apply_reply_task.delay"
    ) as delay:
        _enqueue_itip_reply(mailbox, "ICS", "alice@corp.example")

    channel_ids = {c.kwargs["channel_id"] for c in delay.call_args_list}
    assert channel_ids == {str(c1.id), str(c2.id)}


@pytest.mark.django_db()
def test_enqueue_itip_reply_does_not_use_a_paused_caldav_channel(mailbox):
    user = factories.UserFactory()
    factories.MailboxAccessFactory(
        mailbox=mailbox, user=user, role=MailboxRoleChoices.ADMIN
    )
    factories.ChannelFactory(
        mailbox=mailbox,
        type=ChannelTypes.CALDAV,
        is_active=False,
        settings={"url": "https://cal.example/a/"},
        encrypted_settings={"username": "u", "password": "p"},
    )

    with mock.patch(
        "core.services.calendar.tasks.calendar_apply_reply_task.delay"
    ) as delay:
        _enqueue_itip_reply(mailbox, "ICS", "alice@corp.example")

    assert [c.kwargs["channel_id"] for c in delay.call_args_list] == [None]
    assert delay.call_args.kwargs["user_email"] == user.email


def _run_apply_reply_task(apply_reply_results, retries=0, **kwargs):
    """Run the task with a fake service and return the ``apply_reply`` mock."""
    service = mock.Mock()
    service.apply_reply.side_effect = apply_reply_results
    with mock.patch(
        "core.services.calendar.tasks._get_caldav_service", return_value=service
    ):
        calendar_apply_reply_task.apply(
            retries=retries,
            kwargs={
                "channel_id": None,
                "user_email": "user@example.com",
                "ics_data": "ICS",
                "attendee_email": "alice@corp.example",
                **kwargs,
            },
        )
    return service.apply_reply


def test_apply_reply_task_retries_a_transient_caldav_error():
    apply_reply = _run_apply_reply_task(
        [
            CalDAVTransientError("unavailable", status_code=503),
            {"applied": True, "reason": "applied"},
        ]
    )
    assert apply_reply.call_count == 2


def test_apply_reply_task_does_not_retry_a_permanent_caldav_error():
    apply_reply = _run_apply_reply_task([CalDAVError("forbidden", status_code=403)])
    assert apply_reply.call_count == 1


def test_apply_reply_task_does_not_give_the_url_of_a_failure(caplog):
    error = CalDAVError("PUT http://caldav.example/alice/event.ics", status_code=403)
    service = mock.Mock()
    service.apply_reply.side_effect = [error]
    with (
        caplog.at_level("WARNING", logger="core.services.calendar.tasks"),
        mock.patch(
            "core.services.calendar.tasks._get_caldav_service", return_value=service
        ),
    ):
        result = calendar_apply_reply_task.apply(
            kwargs={
                "channel_id": None,
                "user_email": "user@example.com",
                "ics_data": "ICS",
                "attendee_email": "alice@corp.example",
            }
        ).result

    assert "HTTP 403" in caplog.text
    assert "caldav.example" not in caplog.text
    assert "caldav.example" not in str(result)


@pytest.mark.parametrize(
    "error",
    [ConnectionInterrupted(connection=None), RedisConnectionError("down")],
)
def test_apply_reply_task_retries_when_the_cache_fails(error):
    with mock.patch.object(cache, "add", side_effect=[error, True]):
        apply_reply = _run_apply_reply_task([{"applied": True, "reason": "applied"}])
    assert apply_reply.call_count == 1


_LOCK_REPLY = """\
BEGIN:VCALENDAR
VERSION:2.0
METHOD:REPLY
BEGIN:VEVENT
UID:{uid}
DTSTAMP:20260102T000000Z
ATTENDEE;PARTSTAT=ACCEPTED:mailto:alice@corp.example
END:VEVENT
END:VCALENDAR
"""


def _lock_key(uid="event-1", organizer="user@example.com"):
    return _apply_reply_lock_key(
        organizer, _LOCK_REPLY.format(uid=uid), "alice@corp.example"
    )


def test_apply_reply_task_holds_a_lock_for_the_event():
    key = _lock_key(organizer="organizer@example.com")
    seen = []

    def apply_reply(**_kwargs):
        seen.append(cache.get(key))
        return {"applied": True, "reason": "applied"}

    _run_apply_reply_task(
        apply_reply,
        organizer_email="organizer@example.com",
        ics_data=_LOCK_REPLY.format(uid="event-1"),
    )

    assert len(seen) == 1
    assert seen[0]
    assert cache.get(key) is None


def test_apply_reply_lock_is_for_one_event():
    assert _lock_key("event-1") == _lock_key("event-1")
    assert _lock_key("event-1") != _lock_key("event-2")
    assert _lock_key("event-1") != _lock_key("event-1", "other@example.com")


def test_apply_reply_task_keeps_the_lock_of_another_task():
    key = _lock_key()

    def apply_reply(**_kwargs):
        # The lock of this task ends, and another task takes it.
        cache.set(key, "another-task", 60)
        return {"applied": True, "reason": "applied"}

    try:
        _run_apply_reply_task(apply_reply, ics_data=_LOCK_REPLY.format(uid="event-1"))
        assert cache.get(key) == "another-task"
    finally:
        cache.delete(key)


def test_apply_reply_task_retries_after_its_time_limit():
    apply_reply = _run_apply_reply_task(
        [SoftTimeLimitExceeded(), {"applied": True, "reason": "applied"}]
    )
    assert apply_reply.call_count == 2


def test_apply_reply_task_tries_again_later_while_the_lock_is_busy(settings):
    settings.CELERY_TASK_ALWAYS_EAGER = False
    key = _lock_key()
    cache.add(key, "locked", 60)
    try:
        with (
            mock.patch("core.services.calendar.tasks.time.time", return_value=1000.0),
            mock.patch.object(calendar_apply_reply_task, "apply_async") as requeue,
        ):
            apply_reply = _run_apply_reply_task(
                [{"applied": True, "reason": "applied"}],
                ics_data=_LOCK_REPLY.format(uid="event-1"),
                received_at=900.0,
                retries=3,
            )
        assert apply_reply.call_count == 0
        assert cache.get(key) == "locked"
    finally:
        cache.delete(key)

    assert requeue.call_count == 1
    kwargs = requeue.call_args.kwargs
    assert kwargs["kwargs"]["lock_wait_since"] == 1000.0
    assert kwargs["kwargs"]["received_at"] == 900.0
    assert 1 <= kwargs["countdown"] <= 2
    assert kwargs["retries"] == 3


def test_apply_reply_task_stops_when_the_lock_stays_busy(settings):
    settings.CELERY_TASK_ALWAYS_EAGER = False
    key = _lock_key()
    cache.add(key, "locked", 60)
    try:
        with (
            mock.patch("core.services.calendar.tasks.time.time", return_value=5000.0),
            mock.patch.object(calendar_apply_reply_task, "apply_async") as requeue,
        ):
            apply_reply = _run_apply_reply_task(
                [{"applied": True, "reason": "applied"}],
                ics_data=_LOCK_REPLY.format(uid="event-1"),
                lock_wait_since=1000.0,
            )
    finally:
        cache.delete(key)

    assert apply_reply.call_count == 0
    assert requeue.call_count == 0


def test_eager_apply_reply_task_waits_for_the_lock(settings):
    settings.CELERY_TASK_ALWAYS_EAGER = True
    key = _lock_key()
    cache.add(key, "locked", 60)

    def release(_seconds):
        cache.delete(key)

    try:
        with (
            mock.patch("core.services.calendar.tasks.time.sleep", side_effect=release),
            mock.patch.object(calendar_apply_reply_task, "apply_async") as requeue,
        ):
            apply_reply = _run_apply_reply_task(
                [{"applied": True, "reason": "applied"}],
                ics_data=_LOCK_REPLY.format(uid="event-1"),
            )
    finally:
        cache.delete(key)

    assert apply_reply.call_count == 1
    requeue.assert_not_called()


@pytest.mark.parametrize("waited", [0, 1, 10, 100, 10_000])
def test_lock_busy_delay_grows_and_is_never_zero(waited):
    delay = _lock_busy_delay(waited)
    bound = min(60, max(2, waited))
    assert bound / 2 <= delay <= bound


@pytest.mark.parametrize(
    "status_code, transient",
    [(429, True), (500, True), (503, True), (403, False), (404, False), (412, False)],
)
def test_request_marks_transient_http_errors(status_code, transient):
    service = CalDAVService(url="http://caldav.example/")
    response = mock.Mock(status_code=status_code)
    with mock.patch.object(service.session, "request", return_value=response):
        with pytest.raises(CalDAVError) as excinfo:
            service._request("GET", "http://caldav.example/event.ics")
    assert isinstance(excinfo.value, CalDAVTransientError) is transient
    assert excinfo.value.status_code == status_code


def test_request_marks_network_errors_as_transient():
    service = CalDAVService(url="http://caldav.example/")
    with mock.patch.object(
        service.session, "request", side_effect=requests.exceptions.ConnectTimeout()
    ):
        with pytest.raises(CalDAVTransientError):
            service._request("GET", "http://caldav.example/event.ics")


_INBOUND_REPLY_EML = """\
From: {attendee}
To: {recipient}
Subject: Accepted: Team Meeting
Message-ID: <reply-{token}@example.com>
MIME-Version: 1.0
Content-Type: text/calendar; method=REPLY; charset="UTF-8"

BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//EN
METHOD:REPLY
BEGIN:VEVENT
UID:{uid}
DTSTAMP:20260102T000000Z
DTSTART:20260601T100000Z
DTEND:20260601T110000Z
SEQUENCE:0
ORGANIZER:mailto:organizer@example.com
ATTENDEE;PARTSTAT={partstat}:mailto:{attendee}
END:VEVENT
END:VCALENDAR
"""


# Options of DMARC_POLICY_SOFTFAIL, as rspamd gives them.
_SOFTFAIL_NONE = ["corp.example : No valid SPF", "corp.example : No valid DKIM", "none"]
_SOFTFAIL_SAMPLED_OUT = [
    "corp.example : No valid SPF",
    "corp.example : No valid DKIM",
    "quarantine",
    "sampled_out",
]


@pytest.mark.django_db()
class TestApplyReplyInboundE2E:
    """Full-stack: a REPLY email through the MTA deliver endpoint updates the
    organizer's Radicale event via process_inbound_message_task."""

    ATTENDEE = "attendee@corp.example"

    def _seed(self, put_event, uid, organizer):
        # ORGANIZER must be the recipient mailbox so apply_reply's organizer
        # match (organizer_email = the mailbox) accepts this copy.
        ics = _ORGANIZER_EVENT.format(uid=uid, seq=0, attendee=self.ATTENDEE).replace(
            "mailto:organizer@example.com", f"mailto:{organizer}"
        )
        put_event(uid, ics)

    def _deliver(  # pylint: disable=too-many-arguments
        self, recipient, uid, partstat="ACCEPTED", attendee=None, eml=_INBOUND_REPLY_EML
    ):
        eml = eml.format(
            attendee=attendee or self.ATTENDEE,
            recipient=recipient,
            token=uuid.uuid4().hex,
            uid=uid,
            partstat=partstat,
        ).encode("utf-8")
        token = jwt.encode(
            {
                "body_hash": hashlib.sha256(eml).hexdigest(),
                "exp": datetime.now(_dt.UTC) + timedelta(seconds=30),
                "original_recipients": [recipient],
                "client_helo": "client.helo",
                "client_hostname": "client.hostname",
                "client_address": "127.1.2.3",
            },
            django_settings.MDA_API_SECRET,
            algorithm="HS256",
        )
        resp = APIClient().post(
            "/api/v1.0/inbound/mta/deliver/",
            data=eml,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert resp.status_code == 200, resp.content
        assert resp.json() == {"status": "ok", "delivered": 1}

    def _partstat(self, calendar_url, uid):
        resp = requests.get(
            calendar_url.rstrip("/") + f"/{uid}.ics",
            auth=(RADICALE_USER, RADICALE_PASSWORD),
            timeout=5,
        )
        assert resp.status_code == 200, resp.text
        vevent = ICalendar.from_ical(resp.text).walk("VEVENT")[0]
        return _attendee_partstat(vevent, self.ATTENDEE)

    def test_verified_reply_applies_and_flags(
        self, settings, mailbox, caldav_channel, radicale_with_calendar
    ):
        settings.CALDAV_ITIP_REPLY_ENABLED = True
        # Inbound auth configured + a verified verdict (None) is a genuine pass.
        settings.SPAM_CONFIG = {"inbound_auth": "native"}
        calendar_url, put_event = radicale_with_calendar
        uid = "e2e-verified@example.com"
        self._seed(put_event, uid, str(mailbox))

        with mock.patch(
            "core.mda.inbound_pipeline.check_inbound_authentication",
            return_value=None,
        ):
            self._deliver(str(mailbox), uid)

        assert self._partstat(calendar_url, uid) == "ACCEPTED"
        msg = models.Message.objects.filter(thread__accesses__mailbox=mailbox).latest(
            "created_at"
        )
        assert msg.get_stmsg_headers().get("itip-reply") == "verified"

    def test_no_inbound_auth_configured_does_not_apply(
        self, settings, mailbox, caldav_channel, radicale_with_calendar
    ):
        # Auth disabled instance-wide: an absent verdict must NOT count as
        # verified, so the reply is not applied and not flagged.
        settings.CALDAV_ITIP_REPLY_ENABLED = True
        settings.SPAM_CONFIG = {}
        calendar_url, put_event = radicale_with_calendar
        uid = "e2e-noauth@example.com"
        self._seed(put_event, uid, str(mailbox))

        self._deliver(str(mailbox), uid)

        assert self._partstat(calendar_url, uid) == "NEEDS-ACTION"
        msg = models.Message.objects.filter(thread__accesses__mailbox=mailbox).latest(
            "created_at"
        )
        assert msg.get_stmsg_headers().get("itip-reply") is None

    def test_unknown_auth_mode_does_not_apply(
        self, settings, mailbox, caldav_channel, radicale_with_calendar
    ):
        # A typo'd mode ("nativ") makes check_inbound_authentication return None;
        # it must be treated as unverifiable, not verified.
        settings.CALDAV_ITIP_REPLY_ENABLED = True
        settings.SPAM_CONFIG = {"inbound_auth": "nativ"}
        calendar_url, put_event = radicale_with_calendar
        uid = "e2e-typo@example.com"
        self._seed(put_event, uid, str(mailbox))

        self._deliver(str(mailbox), uid)

        assert self._partstat(calendar_url, uid) == "NEEDS-ACTION"

    @pytest.mark.parametrize(
        "symbols, expected",
        [
            # Another domain signed the message and the From domain has no
            # DMARC policy. The message shows as verified, but the From address
            # is not proven.
            (
                {"R_DKIM_ALLOW": {"options": ["attacker.example:s=mail"]}},
                "NEEDS-ACTION",
            ),
            ({"R_DKIM_ALLOW": {"options": ["corp.example:s=mail"]}}, "ACCEPTED"),
            (
                {
                    "R_DKIM_ALLOW": {"options": ["esp.example:s=mail"]},
                    "DMARC_POLICY_ALLOW": {"score": -0.5},
                },
                "ACCEPTED",
            ),
        ],
    )
    def test_rspamd_reply_needs_an_aligned_from(
        self,
        settings,
        mailbox,
        caldav_channel,
        radicale_with_calendar,
        symbols,
        expected,
    ):
        settings.CALDAV_ITIP_REPLY_ENABLED = True
        # This test checks the alignment of From. The flag applies unverified
        # replies, so turn it off.
        settings.CALDAV_ITIP_REPLY_APPLY_UNVERIFIED = False
        settings.SPAM_CONFIG = {"inbound_auth": "rspamd"}
        calendar_url, put_event = radicale_with_calendar
        uid = "e2e-aligned@example.com"
        self._seed(put_event, uid, str(mailbox))

        with mock.patch(
            "core.mda.spam.call_rspamd",
            return_value=("no action", None, {"symbols": symbols}),
        ):
            self._deliver(str(mailbox), uid)

        assert self._partstat(calendar_url, uid) == expected

    @pytest.mark.parametrize(
        "spam_config, symbols, expected",
        [
            # No DKIM, and the From domain has no DMARC policy.
            ({"inbound_auth": "rspamd"}, {"DMARC_NA": {}}, "ACCEPTED"),
            # No DKIM, and DMARC fails on a domain with p=none.
            (
                {"inbound_auth": "rspamd"},
                {"DMARC_POLICY_SOFTFAIL": {"options": _SOFTFAIL_NONE}},
                "ACCEPTED",
            ),
            # DMARC fails on a domain with p=quarantine, sampled out by pct.
            (
                {"inbound_auth": "rspamd"},
                {"DMARC_POLICY_SOFTFAIL": {"options": _SOFTFAIL_SAMPLED_OUT}},
                "NEEDS-ACTION",
            ),
            # DMARC fails on a domain that enforces it.
            ({"inbound_auth": "rspamd"}, {"DMARC_POLICY_REJECT": {}}, "NEEDS-ACTION"),
            # Rspamd does not check DMARC: the From header is not usable.
            (
                {"inbound_auth": "rspamd"},
                {"DMARC_NA": {"options": ["No domain in From header"]}},
                "NEEDS-ACTION",
            ),
            # No DMARC result, for example after a DNS failure.
            ({"inbound_auth": "rspamd"}, {}, "NEEDS-ACTION"),
            ({"inbound_auth": "native"}, {}, "NEEDS-ACTION"),
            ({}, {}, "NEEDS-ACTION"),
        ],
    )
    def test_unverified_reply_applies_when_dmarc_ran(
        self,
        settings,
        mailbox,
        caldav_channel,
        radicale_with_calendar,
        spam_config,
        symbols,
        expected,
    ):
        settings.CALDAV_ITIP_REPLY_ENABLED = True
        settings.SPAM_CONFIG = spam_config
        calendar_url, put_event = radicale_with_calendar
        uid = "e2e-unverified@example.com"
        self._seed(put_event, uid, str(mailbox))

        with mock.patch(
            "core.mda.spam.call_rspamd",
            return_value=("no action", None, {"symbols": symbols}),
        ):
            self._deliver(str(mailbox), uid)

        assert self._partstat(calendar_url, uid) == expected

    @pytest.mark.parametrize(
        "second_from", ["attendee@corp.example", "other@corp.example"]
    )
    def test_reply_with_two_from_headers_does_not_apply(
        self, settings, mailbox, caldav_channel, radicale_with_calendar, second_from
    ):
        settings.CALDAV_ITIP_REPLY_ENABLED = True
        settings.SPAM_CONFIG = {"inbound_auth": "rspamd"}
        calendar_url, put_event = radicale_with_calendar
        uid = "e2e-two-from@example.com"
        self._seed(put_event, uid, str(mailbox))
        eml = _INBOUND_REPLY_EML.replace(
            "From: {attendee}\n", f"From: {{attendee}}\nFrom: {second_from}\n"
        )

        # The DMARC result of a domain without a DMARC record. Without the
        # check of the From headers, the reply would apply.
        with mock.patch(
            "core.mda.spam.call_rspamd",
            return_value=("no action", None, {"symbols": {"DMARC_NA": {}}}),
        ):
            self._deliver(str(mailbox), uid, eml=eml)

        assert self._partstat(calendar_url, uid) == "NEEDS-ACTION"

    def test_internal_reply_applies_without_inbound_auth(
        self, settings, mailbox, caldav_channel, radicale_with_calendar
    ):
        # Mail from a mailbox of the same instance skips the sender checks:
        # the sender is an authenticated mailbox.
        settings.CALDAV_ITIP_REPLY_ENABLED = True
        settings.SPAM_CONFIG = {}
        calendar_url, put_event = radicale_with_calendar
        uid = "e2e-internal@example.com"
        self._seed(put_event, uid, str(mailbox))
        eml = _INBOUND_REPLY_EML.format(
            attendee=self.ATTENDEE,
            recipient=str(mailbox),
            token=uuid.uuid4().hex,
            uid=uid,
            partstat="ACCEPTED",
        ).encode("utf-8")

        assert deliver_inbound_message(
            str(mailbox),
            parse_email(eml),
            eml,
            envelope={"origin": InboundOrigin.INTERNAL},
            blob=models.Blob.objects.create_blob(
                content=eml, content_type="message/rfc822"
            ),
        )

        assert self._partstat(calendar_url, uid) == "ACCEPTED"

    def test_forged_reply_delivered_but_not_applied(
        self, settings, mailbox, caldav_channel, radicale_with_calendar
    ):
        settings.CALDAV_ITIP_REPLY_ENABLED = True
        # An unverified reply would apply: only the fail verdict stops it.
        settings.CALDAV_ITIP_REPLY_APPLY_UNVERIFIED = True
        settings.SPAM_CONFIG = {"inbound_auth": "native"}
        calendar_url, put_event = radicale_with_calendar
        uid = "e2e-forged@example.com"
        self._seed(put_event, uid, str(mailbox))

        with mock.patch(
            "core.mda.inbound_pipeline.check_inbound_authentication",
            return_value="fail",
        ):
            self._deliver(str(mailbox), uid)

        assert self._partstat(calendar_url, uid) == "NEEDS-ACTION"
        msg = models.Message.objects.filter(thread__accesses__mailbox=mailbox).latest(
            "created_at"
        )
        assert msg.get_stmsg_headers().get("sender-auth") == "fail"
        assert msg.get_stmsg_headers().get("itip-reply") is None

    def test_flag_off_does_not_apply(
        self, settings, mailbox, caldav_channel, radicale_with_calendar
    ):
        settings.CALDAV_ITIP_REPLY_ENABLED = False
        # A verified reply: only the switch stops it.
        settings.SPAM_CONFIG = {"inbound_auth": "native"}
        calendar_url, put_event = radicale_with_calendar
        uid = "e2e-flagoff@example.com"
        self._seed(put_event, uid, str(mailbox))

        with mock.patch(
            "core.mda.inbound_pipeline.check_inbound_authentication",
            return_value=None,
        ):
            self._deliver(str(mailbox), uid)

        assert self._partstat(calendar_url, uid) == "NEEDS-ACTION"

    def test_no_calendar_backend_skips(self, settings, mailbox):
        # Verified reply, but no per-mailbox channel and no instance default:
        # delivered, never flagged/applied. (auth configured + verified so the
        # skip is the backend check, not the auth gate.)
        settings.CALDAV_ITIP_REPLY_ENABLED = True
        settings.SPAM_CONFIG = {"inbound_auth": "native"}
        settings.CALDAV_DEFAULT_URL = ""
        settings.CALDAV_DEFAULT_PASSWORD = ""

        with mock.patch(
            "core.mda.inbound_pipeline.check_inbound_authentication",
            return_value=None,
        ):
            self._deliver(str(mailbox), "e2e-nocaldav@example.com")

        msg = models.Message.objects.filter(thread__accesses__mailbox=mailbox).latest(
            "created_at"
        )
        assert msg.get_stmsg_headers().get("itip-reply") is None
