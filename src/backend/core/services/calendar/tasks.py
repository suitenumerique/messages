"""Celery tasks for CalDAV calendar operations."""

import hashlib
import random
import time
import uuid
from contextlib import contextmanager
from typing import Any, Dict

from django.conf import settings
from django.core.cache import cache

from celery.exceptions import SoftTimeLimitExceeded
from celery.utils.log import get_task_logger
from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from sentry_sdk import capture_exception

from core.enums import ChannelTypes
from core.models import Channel
from core.services.calendar.reply import parse_reply
from core.services.calendar.service import (
    CalDAVError,
    CalDAVService,
    CalDAVTransientError,
)

from messages.celery_app import app as celery_app

logger = get_task_logger(__name__)

# Generic, user-facing error wording. The exception text is logged + sent to
# Sentry for diagnosis, but is never surfaced to the API client — exception
# strings can include the CalDAV server URL, internal hostnames, or other
# details we do not want to render in a toast.
_RSVP_FAILURE = "Failed to send the RSVP."
_ADD_FAILURE = "Failed to add the event to the calendar."
_APPLY_REPLY_FAILURE = "Failed to apply the inbound RSVP reply."

# Seconds. The apply task stops then, before its lock ends.
_APPLY_REPLY_TIME_LIMIT = 240
# Seconds. The lock of a worker that stops in the middle of a reply ends then.
_APPLY_REPLY_LOCK_TTL = 300
# Seconds. A task that finds the lock busy stops waiting for it then. The
# state of the reply order must stay longer, see REPLY_RETRY_TIME.
_APPLY_REPLY_LOCK_WAIT_LIMIT = 3600
# Seconds. The longest delay before the next try for a busy lock.
_APPLY_REPLY_LOCK_MAX_DELAY = 60


def _get_caldav_service(channel_id: str | None, user_email: str):
    """Build a CalDAVService from a channel ID or instance-level config.

    ``user_email`` is the requesting user's OIDC identity email — NOT
    the acting mailbox's email. It is the Basic Auth username for the
    instance-level path because the calendars CalDAV provider keys
    principals on the OIDC ``email`` claim. Per-channel auth is
    self-contained so the email is ignored there.
    """
    if channel_id:
        # Only resolve active channels: a paused CalDAV channel must not
        # sync, so it raises DoesNotExist here just like an unknown id.
        channel = Channel.objects.get(
            id=channel_id, type=ChannelTypes.CALDAV, is_active=True
        )
        return CalDAVService.from_channel(channel)

    return CalDAVService.from_instance_config(user_email)


@celery_app.task(bind=True)
def calendar_rsvp_task(
    self,  # pylint: disable=unused-argument
    channel_id: str | None,
    user_email: str,
    ics_data: str,
    response: str,
    attendee_email: str,
    calendar_id: str | None = None,
) -> Dict[str, Any]:
    """
    Respond to a calendar event via CalDAV (RSVP).

    Args:
        channel_id: UUID of the CalDAV channel, or None for instance config
        user_email: Requesting user's OIDC identity email (Basic Auth user
            for instance config — addresses the user's principal on the
            CalDAV server, which keys on the OIDC email claim).
        ics_data: Raw ICS content
        response: ACCEPTED, DECLINED, or TENTATIVE
        attendee_email: Email of the responding attendee in the .ics
            ATTENDEE list (the mailbox address the invitation was sent
            to — this is what iTIP matches on, NOT the user's OIDC email).
        calendar_id: Optional specific calendar URL to use
    """
    try:
        service = _get_caldav_service(channel_id, user_email)
    except Channel.DoesNotExist as e:
        # Race: the row existed when the viewset enqueued the task, gone
        # by the time the worker ran. Worth a Sentry breadcrumb so we
        # can see if this happens at any volume.
        capture_exception(e)
        logger.warning(
            "CalDAV channel %s vanished between enqueue and execute", channel_id
        )
        return {
            "status": "FAILURE",
            "result": None,
            "error": "CalDAV channel not found.",
        }
    except ValueError as e:
        # Configuration error (URL/password missing). User-facing message
        # is intentionally generic; full detail is on the worker logs.
        logger.warning("CalDAV service unavailable: %s", e)
        return {
            "status": "FAILURE",
            "result": None,
            "error": "CalDAV service is not configured.",
        }

    try:
        service.respond_to_event(
            ics_data=ics_data,
            response=response,
            attendee_email=attendee_email,
            calendar_id=calendar_id,
        )

        return {
            "status": "SUCCESS",
            "result": {"response": response},
            "error": None,
        }
    except CalDAVError as e:
        # CalDAVError is the protocol-shaped error the service raises for
        # known failure modes (no attendee match, SSRF-blocked URL, 4xx/5xx
        # from server). Its message is safe to surface — it is composed
        # by us, not by ``requests`` or the upstream — and is informative
        # to the user (e.g. "Mailbox is not an attendee of this event").
        logger.warning("RSVP failed: %s", e)
        return {
            "status": "FAILURE",
            "result": None,
            "error": str(e),
        }
    except Exception:  # pylint: disable=broad-exception-caught
        # Anything else is unexpected. Stack to Sentry, generic copy to
        # the client — raw ``str(e)`` from ``requests``/``icalendar`` can
        # leak the CalDAV URL or other internal details.
        logger.exception("Error responding to calendar event")
        return {
            "status": "FAILURE",
            "result": None,
            "error": _RSVP_FAILURE,
        }


# The cache holds the lock and the order of the replies. Redis can stop for
# a time, like the CalDAV server.
_APPLY_REPLY_RETRY_ERRORS = (
    CalDAVTransientError,
    SoftTimeLimitExceeded,
    ConnectionInterrupted,
    RedisConnectionError,
    RedisTimeoutError,
)


class _ReplyLockBusy(Exception):
    """Another task applies a reply to the same event."""


def _apply_reply_lock_key(organizer_email: str, ics_data: str, attendee: str) -> str:
    """Return the cache key of the lock for the event of a reply."""
    reply, _reason = parse_reply(ics_data, attendee)
    uid = reply.uid if reply else ""
    digest = hashlib.sha256(f"{organizer_email}\n{uid}".encode()).hexdigest()
    return f"calendar_apply_reply_lock:{digest}"


@contextmanager
def _apply_reply_lock(key: str, wait: float = 0):
    """Let one task at a time apply a reply to one event.

    Two replies for one event can arrive in the same second. Google sends one
    email for the series and one for each changed occurrence. SabreDAV does
    not make ``If-Match`` atomic: two writes that overlap both succeed, and the
    second write removes the answer of the first one.

    The time limit of the task is shorter than the lock, so the lock does not
    end while its task runs.

    Raises _ReplyLockBusy when another task still holds the lock after
    ``wait`` seconds.
    """
    token = uuid.uuid4().hex
    deadline = time.monotonic() + wait
    while not cache.add(key, token, _APPLY_REPLY_LOCK_TTL):
        if time.monotonic() >= deadline:
            raise _ReplyLockBusy
        time.sleep(0.2)
    try:
        yield
    finally:
        # A worker pool without time limits can let the lock end first. Then
        # the lock belongs to another task: do not remove it.
        if cache.get(key) == token:
            cache.delete(key)


def _lock_busy_delay(waited: float) -> float:
    """Return the seconds before the next try for a busy lock.

    The delay grows with the time already waited, up to a limit. Half of it
    is random, so the tasks that wait do not all try again together.
    """
    delay = min(_APPLY_REPLY_LOCK_MAX_DELAY, max(2.0, waited))
    return delay / 2 + random.uniform(0, delay / 2)  # noqa: S311


# ignore_result: this task is fire-and-forget from the inbound hook (never
# polled), and its args carry the raw REPLY ICS + addresses — keeping them out
# of the result backend avoids persisting that content there.
#
# Nothing applies the reply again later, so a transient CalDAV failure must not
# lose it. The task retries five times, with delays that grow up to 8 minutes.
@celery_app.task(
    bind=True,
    ignore_result=True,
    autoretry_for=_APPLY_REPLY_RETRY_ERRORS,
    retry_backoff=30,
    retry_backoff_max=600,
    max_retries=5,
    soft_time_limit=_APPLY_REPLY_TIME_LIMIT,
    time_limit=_APPLY_REPLY_TIME_LIMIT + 30,
)
def calendar_apply_reply_task(
    self,
    channel_id: str | None,
    user_email: str,
    ics_data: str,
    attendee_email: str,
    organizer_email: str | None = None,
    received_at: float | None = None,
    lock_wait_since: float | None = None,
) -> Dict[str, Any]:
    """
    Apply an inbound iTIP ``METHOD:REPLY`` to the organizer's calendar.

    Mirror of ``calendar_rsvp_task`` for the reverse direction. Trust gating
    happens in the inbound task before enqueue.

    Args:
        channel_id: UUID of the CalDAV channel, or None for instance config.
        user_email: The organizer mailbox's CalDAV principal email (OIDC
            identity / Basic Auth user for instance config).
        ics_data: Raw REPLY ICS content.
        attendee_email: The authenticated sender (From) — the only ATTENDEE
            ``apply_reply`` may modify.
        organizer_email: The recipient mailbox address; only a stored copy whose
            ORGANIZER matches it is updated.
        received_at: The time when the mailbox received the reply, in seconds.
            A retry does not apply the reply after a newer one.
        lock_wait_since: The time when the task first found the lock busy, in
            seconds, or None.
    """
    try:
        service = _get_caldav_service(channel_id, user_email)
    except Channel.DoesNotExist as e:
        capture_exception(e)
        logger.warning(
            "CalDAV channel %s vanished between enqueue and execute", channel_id
        )
        return {
            "status": "FAILURE",
            "result": None,
            "error": "CalDAV channel not found.",
        }
    except ValueError as e:
        logger.warning("CalDAV service unavailable: %s", e)
        return {
            "status": "FAILURE",
            "result": None,
            "error": "CalDAV service is not configured.",
        }

    # An eager task cannot queue itself again: apply_async runs it at once and
    # ignores the delay. It has no worker slot to keep free, so it waits for
    # the lock. The lock ends after its TTL.
    eager = getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False)
    try:
        key = _apply_reply_lock_key(
            organizer_email or user_email, ics_data, attendee_email
        )
        with _apply_reply_lock(key, _APPLY_REPLY_LOCK_TTL if eager else 0):
            result = service.apply_reply(
                ics_data=ics_data,
                attendee_email=attendee_email,
                organizer_email=organizer_email,
                received_at=received_at,
            )
        return {
            "status": "SUCCESS",
            "result": result,
            "error": None,
        }
    except _ReplyLockBusy:
        now = time.time()
        since = lock_wait_since or now
        if eager or now - since > _APPLY_REPLY_LOCK_WAIT_LIMIT:
            logger.warning("Apply-reply stopped: the lock stayed busy")
            return {
                "status": "FAILURE",
                "result": None,
                "error": _APPLY_REPLY_FAILURE,
            }
        # Not ``self.retry``: a busy lock must not use the CalDAV retries.
        # The new task keeps their count, so it does not reset them either.
        calendar_apply_reply_task.apply_async(
            kwargs={
                "channel_id": channel_id,
                "user_email": user_email,
                "ics_data": ics_data,
                "attendee_email": attendee_email,
                "organizer_email": organizer_email,
                "received_at": received_at,
                "lock_wait_since": since,
            },
            countdown=_lock_busy_delay(now - since),
            retries=self.request.retries,
        )
        return {"status": "PENDING", "result": None, "error": None}
    except _APPLY_REPLY_RETRY_ERRORS:
        raise
    except CalDAVError as e:
        logger.warning(
            "Apply-reply failed for channel %s: HTTP %s", channel_id, e.status_code
        )
        # Not ``str(e)``: it has the URL of the resource, and Celery logs and
        # publishes the result of a task.
        return {
            "status": "FAILURE",
            "result": None,
            "error": _APPLY_REPLY_FAILURE,
        }
    except Exception as e:  # pylint: disable=broad-exception-caught
        capture_exception(e)
        logger.exception("Error applying inbound iTIP REPLY")
        return {
            "status": "FAILURE",
            "result": None,
            "error": _APPLY_REPLY_FAILURE,
        }


@celery_app.task(bind=True)
def calendar_add_event_task(
    self,  # pylint: disable=unused-argument
    channel_id: str | None,
    user_email: str,
    ics_data: str,
    calendar_id: str | None = None,
) -> Dict[str, Any]:
    """
    Add a calendar event to a CalDAV calendar.

    Args:
        channel_id: UUID of the CalDAV channel, or None for instance config
        user_email: Requesting user's OIDC identity email (Basic Auth user
            for instance config). The event is stored on a calendar owned
            by this user's CalDAV principal, not on the mailbox's.
        ics_data: Raw ICS content
        calendar_id: Optional specific calendar URL to use
    """
    try:
        service = _get_caldav_service(channel_id, user_email)
    except Channel.DoesNotExist as e:
        # Race: the row existed when the viewset enqueued the task, gone
        # by the time the worker ran. Worth a Sentry breadcrumb so we
        # can see if this happens at any volume.
        capture_exception(e)
        logger.warning(
            "CalDAV channel %s vanished between enqueue and execute", channel_id
        )
        return {
            "status": "FAILURE",
            "result": None,
            "error": "CalDAV channel not found.",
        }
    except ValueError as e:
        # Configuration error (URL/password missing). User-facing message
        # is intentionally generic; full detail is on the worker logs.
        logger.warning("CalDAV service unavailable: %s", e)
        return {
            "status": "FAILURE",
            "result": None,
            "error": "CalDAV service is not configured.",
        }

    try:
        service.add_event(ics_data=ics_data, calendar_id=calendar_id)

        return {
            "status": "SUCCESS",
            "result": {"added": True},
            "error": None,
        }
    except CalDAVError as e:
        # See ``calendar_rsvp_task`` — CalDAVError messages are
        # user-composed and safe to surface.
        logger.warning("Add-event failed: %s", e)
        return {
            "status": "FAILURE",
            "result": None,
            "error": str(e),
        }
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception("Error adding calendar event")
        return {
            "status": "FAILURE",
            "result": None,
            "error": _ADD_FAILURE,
        }
