# pylint: disable=too-many-lines
"""Tests for the Thread API list endpoint."""

from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from django.utils import timezone

import pytest
from rest_framework import status

from core import enums
from core.api import serializers
from core.api.viewsets.thread import ThreadViewSet
from core.factories import (
    ContactFactory,
    LabelFactory,
    MailboxAccessFactory,
    MailboxFactory,
    MailDomainFactory,
    MessageFactory,
    MessageRecipientFactory,
    ThreadAccessFactory,
    ThreadEventFactory,
    ThreadFactory,
    UserEventFactory,
    UserFactory,
)
from core.models import MailboxAccess, Thread

pytestmark = pytest.mark.django_db

API_URL = reverse("threads-list")


@pytest.fixture(autouse=True)
def _deterministic_clock(monotonic_now):
    """Thread ordering and read/unread compare ``auto_now_add`` stamps.

    Module-wide, so a new test cannot quietly opt out.
    """


# --- Tests for thread ordering ---


def test_list_threads_default_ordering_by_messaged_at(api_client):
    """Test that threads are ordered by messaged_at descending by default."""
    user = UserFactory()
    api_client.force_authenticate(user=user)
    mailbox = MailboxFactory(users_read=[user])
    now = timezone.now()

    thread_old = ThreadFactory(messaged_at=now - timedelta(hours=2), has_messages=True)
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread_old,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )

    thread_recent = ThreadFactory(
        messaged_at=now - timedelta(hours=1), has_messages=True
    )
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread_recent,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )

    response = api_client.get(API_URL, {"mailbox_id": str(mailbox.id)})
    assert response.status_code == status.HTTP_200_OK
    result_ids = [r["id"] for r in response.data["results"]]
    assert result_ids == [str(thread_recent.id), str(thread_old.id)]


def test_list_threads_draft_only_thread_not_first(api_client):
    """Test that a draft-only thread (messaged_at=NULL) does not appear before
    threads with actual messages. The Coalesce fallback to draft_messaged_at
    should position it according to its draft creation time."""
    user = UserFactory()
    api_client.force_authenticate(user=user)
    mailbox = MailboxFactory(users_read=[user])
    now = timezone.now()

    # Thread with a regular message (messaged_at=now-1h)
    thread_with_message = ThreadFactory(
        messaged_at=now - timedelta(hours=1), has_messages=True
    )
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread_with_message,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )

    # Thread with only a draft (messaged_at=NULL, draft_messaged_at=now-2h)
    thread_draft_only = ThreadFactory(
        messaged_at=None,
        draft_messaged_at=now - timedelta(hours=2),
        has_draft=True,
        has_messages=True,
    )
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread_draft_only,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )

    response = api_client.get(API_URL, {"mailbox_id": str(mailbox.id)})
    assert response.status_code == status.HTTP_200_OK
    result_ids = [r["id"] for r in response.data["results"]]
    # messaged_at(1h ago) > draft_messaged_at(2h ago) → regular thread first
    assert result_ids == [str(thread_with_message.id), str(thread_draft_only.id)]


def test_list_threads_draft_only_ordered_by_draft_date(api_client):
    """Test that among draft-only threads, the most recent draft comes first."""
    user = UserFactory()
    api_client.force_authenticate(user=user)
    mailbox = MailboxFactory(users_read=[user])
    now = timezone.now()

    thread_old_draft = ThreadFactory(
        messaged_at=None,
        draft_messaged_at=now - timedelta(hours=2),
        has_draft=True,
        has_messages=True,
    )
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread_old_draft,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )

    thread_recent_draft = ThreadFactory(
        messaged_at=None,
        draft_messaged_at=now - timedelta(hours=1),
        has_draft=True,
        has_messages=True,
    )
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread_recent_draft,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )

    response = api_client.get(API_URL, {"mailbox_id": str(mailbox.id)})
    assert response.status_code == status.HTTP_200_OK
    result_ids = [r["id"] for r in response.data["results"]]
    assert result_ids == [str(thread_recent_draft.id), str(thread_old_draft.id)]


def test_list_threads_has_messages_filter_ordering(api_client):
    """Test that has_messages=1 returns threads ordered correctly, with
    draft-only threads positioned by their draft date, not at the top."""
    user = UserFactory()
    api_client.force_authenticate(user=user)
    mailbox = MailboxFactory(users_read=[user])
    now = timezone.now()

    # Thread with regular message (recent)
    thread_recent_msg = ThreadFactory(
        messaged_at=now - timedelta(minutes=30), has_messages=True
    )
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread_recent_msg,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )

    # Thread with only a draft (oldest)
    thread_draft = ThreadFactory(
        messaged_at=None,
        draft_messaged_at=now - timedelta(hours=2),
        has_draft=True,
        has_messages=True,
    )
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread_draft,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )

    # Thread with regular message (old)
    thread_old_msg = ThreadFactory(
        messaged_at=now - timedelta(hours=1), has_messages=True
    )
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread_old_msg,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )

    response = api_client.get(
        API_URL, {"mailbox_id": str(mailbox.id), "has_messages": "1"}
    )
    assert response.status_code == status.HTTP_200_OK
    result_ids = [r["id"] for r in response.data["results"]]
    # Expected: recent msg (30min), old msg (1h), draft (2h)
    assert result_ids == [
        str(thread_recent_msg.id),
        str(thread_old_msg.id),
        str(thread_draft.id),
    ]


def test_list_threads_view_specific_ordering(api_client):
    """Test that view-specific filters use their dedicated ordering field."""
    user = UserFactory()
    api_client.force_authenticate(user=user)
    mailbox = MailboxFactory(users_read=[user])
    now = timezone.now()

    # Thread with an old messaged_at but recent draft
    thread_a = ThreadFactory(
        messaged_at=now - timedelta(hours=2),
        draft_messaged_at=now,
        has_draft=True,
        has_messages=True,
    )
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread_a,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )

    # Thread with a less recent draft
    thread_b = ThreadFactory(
        messaged_at=None,
        draft_messaged_at=now - timedelta(hours=1),
        has_draft=True,
        has_messages=True,
    )
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread_b,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )

    # has_draft=1 should order by draft_messaged_at desc
    response = api_client.get(
        API_URL, {"mailbox_id": str(mailbox.id), "has_draft": "1"}
    )
    assert response.status_code == status.HTTP_200_OK
    result_ids = [r["id"] for r in response.data["results"]]
    # thread_a draft_messaged_at(now) > thread_b draft_messaged_at(1h ago)
    assert result_ids == [str(thread_a.id), str(thread_b.id)]


def test_delete_thread_route_is_not_exposed(api_client):
    """A thread editor cannot hard-delete a thread through ``DELETE /threads/<id>/``.

    Permanent deletion only goes through ``core.services.trashbin`` (cutoff
    sweep, ``TRASHBIN_ALLOW_EMPTY``-gated empty action, draft bulk delete), so
    the route must not exist, even for a trashed thread.
    """
    user = UserFactory()
    api_client.force_authenticate(user=user)
    mailbox = MailboxFactory()
    MailboxAccessFactory(
        mailbox=mailbox, user=user, role=enums.MailboxRoleChoices.ADMIN
    )
    thread = ThreadFactory()
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )
    MessageFactory(thread=thread, is_trashed=True)
    thread.update_stats()

    url = reverse("threads-detail", kwargs={"pk": str(thread.id)})
    response = api_client.delete(f"{url}?mailbox_id={mailbox.id}&has_trashed=1")
    assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED
    assert Thread.objects.filter(pk=thread.pk).exists()


def test_refresh_summary_viewer_forbidden(api_client):
    """A viewer cannot trigger the AI summary regeneration — it mutates
    `thread.summary`. The endpoint is covered by `HasThreadEditAccess`
    via `ThreadViewSet.get_permissions`.
    """
    user = UserFactory()
    api_client.force_authenticate(user=user)
    mailbox = MailboxFactory(users_read=[user])  # VIEWER mailbox role
    thread = ThreadFactory(summary="initial")
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )
    MessageFactory(thread=thread)

    url = reverse("threads-refresh-summary", kwargs={"pk": str(thread.id)})
    response = api_client.post(url)
    assert response.status_code == status.HTTP_403_FORBIDDEN

    thread.refresh_from_db()
    assert thread.summary == "initial"  # untouched


@pytest.mark.parametrize(
    "field",
    ["is_trashed", "is_spam"],
)
def test_retrieve_thread_ignores_trashed_and_spam_filters(api_client, field):
    """Deep-link sharing must work regardless of a thread's spam/trashed state.

    The list endpoint excludes trashed and spam threads by default, but the
    retrieve endpoint deliberately bypasses these filters: the user already
    holds permission via ThreadAccess, and a shared URL must keep working
    even after the thread has been marked spam or moved to trash.
    """
    user = UserFactory()
    api_client.force_authenticate(user=user)
    mailbox = MailboxFactory(users_read=[user])
    thread = ThreadFactory()
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread,
        role=enums.ThreadAccessRoleChoices.VIEWER,
    )
    MessageFactory(thread=thread, **{field: True})
    thread.update_stats()
    assert getattr(thread, field) is True

    url = reverse("threads-detail", kwargs={"pk": str(thread.id)})
    response = api_client.get(url)
    assert response.status_code == status.HTTP_200_OK
    assert response.json()["id"] == str(thread.id)


def test_retrieve_thread_without_access_returns_404(api_client):
    """A user without ThreadAccess must get 404, even via the retrieve bypass.

    The deep-link retrieve endpoint intentionally ignores the spam/trashed
    filters, so we double-check here that this relaxation does not leak
    threads to unauthorized users: the ThreadAccess permission check is
    the only thing standing between a shared URL and a stranger.
    """
    user = UserFactory()
    api_client.force_authenticate(user=user)
    MailboxFactory(users_read=[user])  # user has a mailbox, but no access to the thread
    other_thread = ThreadFactory()
    MessageFactory(thread=other_thread)

    url = reverse("threads-detail", kwargs={"pk": str(other_thread.id)})
    response = api_client.get(url)
    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_list_threads_success(api_client):
    """Test listing threads successfully."""
    user = UserFactory()
    api_client.force_authenticate(user=user)
    mailbox1 = MailboxFactory(users_read=[user])
    mailbox2 = MailboxFactory(users_read=[user])
    other_mailbox = MailboxFactory()  # User doesn't have access

    # Create threads
    thread1 = ThreadFactory(messaged_at=timezone.now())
    ThreadAccessFactory(
        mailbox=mailbox1,
        thread=thread1,
        role=enums.ThreadAccessRoleChoices.EDITOR,
        # read_at is None → unread
    )
    MessageFactory(thread=thread1)
    thread2 = ThreadFactory(messaged_at=timezone.now())
    access2 = ThreadAccessFactory(
        mailbox=mailbox2,
        thread=thread2,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )
    MessageFactory(thread=thread2)
    thread3 = ThreadFactory()
    ThreadAccessFactory(
        mailbox=other_mailbox,
        thread=thread3,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )

    # Update counters after creating messages
    thread1.update_stats()
    thread2.update_stats()

    # Set read_at after update_stats so it's >= messaged_at
    access2.read_at = timezone.now()
    access2.save(update_fields=["read_at"])

    response = api_client.get(API_URL)
    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] == 2  # Only accessible threads
    assert len(response.data["results"]) == 2

    # Check has_unread with mailbox_id (per-mailbox annotation)
    response = api_client.get(API_URL, {"mailbox_id": str(mailbox1.id)})
    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] == 1
    assert response.data["results"][0]["id"] == str(thread1.id)
    assert response.data["results"][0]["has_unread"] is True

    response = api_client.get(API_URL, {"mailbox_id": str(mailbox2.id)})
    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] == 1
    assert response.data["results"][0]["id"] == str(thread2.id)
    assert response.data["results"][0]["has_unread"] is False


def test_list_threads_messages_count_excludes_drafts_and_trashed(api_client):
    """`active_messages_count` counts the same messages the snippet is derived from.

    The badge sits next to the snippet in the thread list, so both must
    describe the same set: drafts and trashed messages are excluded, while
    `messages` keeps returning every ID for the thread view.
    """
    user = UserFactory()
    api_client.force_authenticate(user=user)
    mailbox = MailboxFactory(users_read=[user])

    thread = ThreadFactory()
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )
    MessageFactory(thread=thread)
    MessageFactory(thread=thread)
    MessageFactory(thread=thread, is_draft=True)
    MessageFactory(thread=thread, is_trashed=True)
    thread.update_stats()

    response = api_client.get(API_URL, {"mailbox_id": str(mailbox.id)})

    assert response.status_code == status.HTTP_200_OK
    result = response.data["results"][0]
    assert result["active_messages_count"] == 2
    # The ID list is untouched: the thread view still needs every message.
    assert len(result["messages"]) == 4


def test_retrieve_thread_messages_count_without_prefetch(api_client):
    """The no-prefetch fallback must agree with the prefetched path.

    Code paths that build a thread outside the annotated queryset (the
    ``split`` action, for instance) have no ``_ordered_messages`` cache, so
    the count falls back to a filtered ``COUNT`` query.
    """
    user = UserFactory()
    mailbox = MailboxFactory(users_read=[user])
    thread = ThreadFactory()
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )
    MessageFactory(thread=thread)
    MessageFactory(thread=thread, is_draft=True)
    thread.update_stats()

    data = serializers.ThreadSerializer(Thread.objects.get(id=thread.id)).data

    assert data["active_messages_count"] == 1


def test_list_threads_unauthorized(api_client):
    """Test listing threads without authentication."""
    response = api_client.get(API_URL)
    assert response.status_code == status.HTTP_401_UNAUTHORIZED


def test_list_threads_no_access(api_client):
    """Test listing threads when user has no mailbox access."""
    user = UserFactory()
    api_client.force_authenticate(user=user)
    # Create threads in mailboxes the user doesn't have access to
    mailbox1 = MailboxFactory()
    thread1 = ThreadFactory()
    ThreadAccessFactory(
        mailbox=mailbox1,
        thread=thread1,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )

    response = api_client.get(API_URL)
    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] == 0
    assert len(response.data["results"]) == 0


# --- Tests for counter-based filters ---


# has_unread filter has been removed - use all_unread in stats instead


def test_list_threads_filter_has_trashed(api_client):
    """Test filtering threads by has_trashed=1."""
    user = UserFactory()
    api_client.force_authenticate(user=user)
    mailbox = MailboxFactory(users_read=[user])
    # Thread 1: Has trashed messages
    thread1 = ThreadFactory()
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread1,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )
    MessageFactory(thread=thread1, is_trashed=True)
    # Thread 2: No trashed messages
    thread2 = ThreadFactory()
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread2,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )
    MessageFactory(thread=thread2, is_trashed=False)
    # Thread 3: Has spam but no trashed message
    thread3 = ThreadFactory()
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread3,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )
    MessageFactory(thread=thread3, is_trashed=False, is_spam=True)

    # Thread 4: Has spam and trashed message
    thread4 = ThreadFactory()
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread4,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )
    MessageFactory(thread=thread4, is_trashed=True, is_spam=True)

    thread1.update_stats()
    thread2.update_stats()
    thread3.update_stats()
    thread4.update_stats()

    # Spam messages should be included in the results for trashed threads look up
    response = api_client.get(API_URL, {"has_trashed": "1"})
    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] == 2
    thread_ids = [t["id"] for t in response.data["results"]]
    assert str(thread1.id) in thread_ids
    assert str(thread4.id) in thread_ids

    # Spam messages should not be included in the results for non-trashed threads look up
    response = api_client.get(API_URL, {"has_trashed": "0"})
    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] == 1
    assert response.data["results"][0]["id"] == str(thread2.id)


def test_list_threads_filter_has_starred(api_client):
    """Test filtering threads by has_starred=1 (mailbox-scoped via ThreadAccess.starred_at)."""
    user = UserFactory()
    api_client.force_authenticate(user=user)
    mailbox = MailboxFactory(users_read=[user])
    # Thread 1: Starred for this mailbox
    thread1 = ThreadFactory()
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread1,
        role=enums.ThreadAccessRoleChoices.EDITOR,
        starred_at=timezone.now(),
    )
    MessageFactory(thread=thread1)
    # Thread 2: Not starred
    thread2 = ThreadFactory()
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread2,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )
    MessageFactory(thread=thread2)

    response = api_client.get(
        API_URL, {"has_starred": "1", "mailbox_id": str(mailbox.id)}
    )
    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] == 1
    assert response.data["results"][0]["id"] == str(thread1.id)

    response = api_client.get(
        API_URL, {"has_starred": "0", "mailbox_id": str(mailbox.id)}
    )
    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] == 1
    assert response.data["results"][0]["id"] == str(thread2.id)

    # Shared thread: starred for mailbox but not for mailbox2
    mailbox2 = MailboxFactory(users_read=[user])
    shared_thread = ThreadFactory()
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=shared_thread,
        role=enums.ThreadAccessRoleChoices.EDITOR,
        starred_at=timezone.now(),
    )
    ThreadAccessFactory(
        mailbox=mailbox2,
        thread=shared_thread,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )
    MessageFactory(thread=shared_thread)

    # mailbox should see the shared thread as starred
    response = api_client.get(
        API_URL, {"has_starred": "1", "mailbox_id": str(mailbox.id)}
    )
    assert response.status_code == status.HTTP_200_OK
    starred_ids = {r["id"] for r in response.data["results"]}
    assert str(shared_thread.id) in starred_ids

    # mailbox2 should NOT see the shared thread as starred
    response = api_client.get(
        API_URL, {"has_starred": "1", "mailbox_id": str(mailbox2.id)}
    )
    assert response.status_code == status.HTTP_200_OK
    starred_ids = {r["id"] for r in response.data["results"]}
    assert str(shared_thread.id) not in starred_ids

    # mailbox2 should see the shared thread as unstarred
    response = api_client.get(
        API_URL, {"has_starred": "0", "mailbox_id": str(mailbox2.id)}
    )
    assert response.status_code == status.HTTP_200_OK
    unstarred_ids = {r["id"] for r in response.data["results"]}
    assert str(shared_thread.id) in unstarred_ids


def test_list_threads_filter_combined(api_client):
    """Test filtering threads by combining filters (starred is mailbox-scoped)."""
    user = UserFactory()
    api_client.force_authenticate(user=user)
    mailbox = MailboxFactory(users_read=[user])
    # Thread 1: Not starred, not trashed
    thread1 = ThreadFactory()
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread1,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )
    MessageFactory(thread=thread1, is_trashed=False)
    # Thread 2: Has trashed message, not starred
    thread2 = ThreadFactory()
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread2,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )
    MessageFactory(thread=thread2, is_trashed=True)
    # Thread 3: Starred, not trashed
    thread3 = ThreadFactory()
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread3,
        role=enums.ThreadAccessRoleChoices.EDITOR,
        starred_at=timezone.now(),
    )
    MessageFactory(thread=thread3, is_trashed=False)
    # Thread 4: Starred AND has trashed messages
    thread4 = ThreadFactory()
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread4,
        role=enums.ThreadAccessRoleChoices.EDITOR,
        starred_at=timezone.now(),
    )
    MessageFactory(thread=thread4, is_trashed=False)
    MessageFactory(thread=thread4, is_trashed=True)

    # Thread 5 : Is spam not trashed
    thread5 = ThreadFactory()
    ThreadAccessFactory(
        mailbox=mailbox,
        thread=thread5,
        role=enums.ThreadAccessRoleChoices.EDITOR,
    )
    MessageFactory(thread=thread5, is_spam=True, is_trashed=False)

    for t in [thread1, thread2, thread3, thread4, thread5]:
        t.update_stats()

    params = {"mailbox_id": str(mailbox.id)}

    # Filter: has_starred=1 AND has_trashed=1 (thread is starred AND has trashed messages)
    response = api_client.get(
        API_URL, {**params, "has_starred": "1", "has_trashed": "1"}
    )
    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] == 1
    assert response.data["results"][0]["id"] == str(thread4.id)

    # Filter: has_starred=1 AND has_trashed=0 (thread is starred, no trashed messages)
    response = api_client.get(
        API_URL, {**params, "has_starred": "1", "has_trashed": "0"}
    )
    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] == 1
    assert response.data["results"][0]["id"] == str(thread3.id)

    # Filter: has_starred=0 AND has_trashed=0 (thread not starred, no trashed messages)
    response = api_client.get(
        API_URL, {**params, "has_starred": "0", "has_trashed": "0"}
    )
    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] == 1
    thread_ids = [t["id"] for t in response.data["results"]]
    assert str(thread1.id) in thread_ids

    # Filter: has_starred=0 AND has_trashed=1 (thread not starred, has trashed messages)
    response = api_client.get(
        API_URL, {**params, "has_starred": "0", "has_trashed": "1"}
    )
    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] == 1
    assert response.data["results"][0]["id"] == str(thread2.id)

    # Filter: has_spam=1 AND has_trashed=0 (thread has spam non-trashed messages, no trashed messages)
    response = api_client.get(API_URL, {"is_spam": "1", "has_trashed": "0"})
    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] == 1
    assert response.data["results"][0]["id"] == str(thread5.id)

    # Filter: has_spam=1 AND has_trashed=0 (thread has spam non-trashed messages, no trashed messages)
    response = api_client.get(API_URL, {"is_spam": "1", "has_trashed": "0"})
    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] == 1
    assert response.data["results"][0]["id"] == str(thread5.id)

    # Filter: has_spam=1 AND has_trashed=1 (thread has spam non-trashed messages, no trashed messages)
    response = api_client.get(API_URL, {"is_spam": "1", "has_trashed": "1"})
    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] == 0


# pylint: disable=too-many-public-methods
@pytest.mark.django_db
class TestThreadStatsAPI:
    """Test the GET /threads/stats/ endpoint."""

    @pytest.fixture
    def url(self):
        """Return the URL for the stats endpoint."""
        return reverse("threads-stats")

    def test_stats_no_filters(self, api_client, url):
        """Test retrieving stats with no filters."""
        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory(users_read=[user])

        # Create some threads with varying boolean flags
        thread1 = ThreadFactory(
            has_messages=True,
            has_trashed=False,
            has_draft=True,
            has_sender=True,
        )
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread1,
            role=enums.ThreadAccessRoleChoices.EDITOR,
            starred_at=timezone.now(),
        )

        thread2 = ThreadFactory(
            has_messages=True,
            has_trashed=True,
            has_draft=False,
            has_sender=True,
        )
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread2,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )

        # Thread in another mailbox (should be excluded)
        other_mailbox = MailboxFactory()
        other_thread = ThreadFactory()
        ThreadAccessFactory(
            mailbox=other_mailbox,
            thread=other_thread,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )

        response = api_client.get(
            url,
            {
                "mailbox_id": str(mailbox.id),
                "stats_fields": "has_messages,has_trashed,has_draft,has_starred,has_sender",
            },
        )

        assert response.status_code == 200
        assert response.data == {
            "has_messages": 2,  # Both threads have has_messages=True
            "has_trashed": 1,  # Only thread2 has has_trashed=True
            "has_draft": 1,  # Only thread1 has has_draft=True
            "has_starred": 1,  # Only thread1 is starred
            "has_sender": 2,  # Both threads have has_sender=True
        }

    def test_stats_with_mailbox_filter(self, api_client, url):
        """Test retrieving stats filtered by mailbox."""
        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory(users_read=[user])

        mailbox2 = MailboxFactory()
        MailboxAccessFactory(user=user, mailbox=mailbox2)

        thread1 = ThreadFactory(has_messages=True)
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread1,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        thread2 = ThreadFactory(has_messages=True)
        ThreadAccessFactory(
            mailbox=mailbox2,
            thread=thread2,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        response = api_client.get(
            url, {"mailbox_id": str(mailbox.id), "stats_fields": "has_messages"}
        )

        assert response.status_code == 200
        assert response.data == {"has_messages": 1}

    def test_stats_with_flag_filter(self, api_client, url):
        """Test retrieving stats filtered by flags (e.g., has_starred=1)."""

        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory(users_read=[user])

        # Starred thread
        thread1 = ThreadFactory(has_messages=True)
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread1,
            role=enums.ThreadAccessRoleChoices.EDITOR,
            starred_at=timezone.now(),
        )
        # Not starred thread
        thread2 = ThreadFactory(has_messages=True)
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread2,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )

        response = api_client.get(
            url,
            {
                "has_starred": "1",
                "stats_fields": "has_messages",
                "mailbox_id": str(mailbox.id),
            },
        )

        assert response.status_code == 200
        # Should only count the starred thread
        assert response.data == {"has_messages": 1}

    def test_stats_with_zero_flag_filter(self, api_client, url):
        """Test retrieving stats filtered by flags with zero count (e.g., has_trashed=0)."""

        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory(users_read=[user])

        # Not trashed thread
        thread1 = ThreadFactory(has_trashed=False, has_messages=True)
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread1,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        # Trashed thread
        thread2 = ThreadFactory(has_trashed=True, has_messages=True)
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread2,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )

        response = api_client.get(
            url, {"has_trashed": "0", "stats_fields": "has_messages"}
        )

        assert response.status_code == 200
        # Should only count the non-trashed thread
        assert response.data == {"has_messages": 1}

        response = api_client.get(url, {"stats_fields": "has_messages"})

        assert response.status_code == 200
        # Get all threads
        assert response.data == {"has_messages": 2}

    def test_stats_excludes_spam_and_trashed_by_default(self, api_client, url):
        """Stats must apply the same spam/trash defaults as the list endpoint.

        Otherwise every sidebar badge over-counts: spam and trashed threads
        contribute to the number while the folder they point at hides them.
        """
        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory(users_read=[user])

        for thread in [
            ThreadFactory(has_messages=True),
            ThreadFactory(has_messages=True, is_spam=True),
            ThreadFactory(has_messages=True, is_trashed=True),
        ]:
            ThreadAccessFactory(
                mailbox=mailbox,
                thread=thread,
                role=enums.ThreadAccessRoleChoices.EDITOR,
            )

        response = api_client.get(
            url, {"mailbox_id": str(mailbox.id), "stats_fields": "has_messages"}
        )

        assert response.status_code == 200
        assert response.data == {"has_messages": 1}

    def test_stats_counts_spam_when_explicitly_requested(self, api_client, url):
        """The Spam folder passes ``is_spam=1``, so its own count is preserved."""
        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory(users_read=[user])

        for thread in [
            ThreadFactory(has_messages=True),
            ThreadFactory(has_messages=True, is_spam=True),
        ]:
            ThreadAccessFactory(
                mailbox=mailbox,
                thread=thread,
                role=enums.ThreadAccessRoleChoices.EDITOR,
            )

        response = api_client.get(
            url,
            {
                "mailbox_id": str(mailbox.id),
                "is_spam": "1",
                "stats_fields": "has_messages",
            },
        )

        assert response.status_code == 200
        assert response.data == {"has_messages": 1}

    def test_stats_counts_trashed_when_explicitly_requested(self, api_client, url):
        """The Trash folder passes ``has_trashed=1``, so its own count is preserved."""
        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory(users_read=[user])

        for thread in [
            ThreadFactory(has_messages=True),
            ThreadFactory(has_messages=True, has_trashed=True, is_trashed=True),
        ]:
            ThreadAccessFactory(
                mailbox=mailbox,
                thread=thread,
                role=enums.ThreadAccessRoleChoices.EDITOR,
            )

        response = api_client.get(
            url,
            {
                "mailbox_id": str(mailbox.id),
                "has_trashed": "1",
                "stats_fields": "has_messages",
            },
        )

        assert response.status_code == 200
        assert response.data == {"has_messages": 1}

    def test_stats_specific_fields(self, api_client, url):
        """Test retrieving stats for specific fields."""

        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory(users_read=[user])

        thread = ThreadFactory(has_messages=True, has_draft=True)
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )

        response = api_client.get(url, {"stats_fields": "has_draft"})

        assert response.status_code == 200
        assert response.data == {"has_draft": 1}
        assert "has_messages" not in response.data

    def test_stats_with_identical_labels_different_mailboxes(self, api_client, url):
        """Test that stats with identical label slugs in different mailboxes work correctly."""
        user = UserFactory()
        api_client.force_authenticate(user=user)

        # Create two mailboxes with user access
        mailbox1 = MailboxFactory()
        mailbox2 = MailboxFactory()
        mailbox1.accesses.create(user=user, role=enums.MailboxRoleChoices.EDITOR)
        mailbox2.accesses.create(user=user, role=enums.MailboxRoleChoices.EDITOR)

        # Create identical labels in both mailboxes
        label1_mbx1 = LabelFactory(name="Work", mailbox=mailbox1)
        label1_mbx2 = LabelFactory(name="Work", mailbox=mailbox2)

        # Create threads in each mailbox with the respective labels
        thread1_mbx1 = ThreadFactory(
            has_messages=True,
            has_active=True,
            active_messaged_at=timezone.now(),
            messaged_at=timezone.now(),
        )
        ThreadAccessFactory(
            mailbox=mailbox1,
            thread=thread1_mbx1,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        thread1_mbx1.labels.add(label1_mbx1)

        thread1_mbx2 = ThreadFactory(
            has_messages=True,
            has_active=True,
            active_messaged_at=timezone.now(),
            messaged_at=timezone.now(),
        )
        ThreadAccessFactory(
            mailbox=mailbox2,
            thread=thread1_mbx2,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        thread1_mbx2.labels.add(label1_mbx2)

        # Test stats with label_slug filter without mailbox_id
        # all_unread checks across all user's mailboxes
        response = api_client.get(
            url,
            {
                "label_slug": label1_mbx1.slug,  # Same slug as label1_mbx2
                "stats_fields": "all,all_unread",
            },
        )

        assert response.status_code == 200
        # Should count threads from both mailboxes since user has access to both
        assert response.data["all"] == 2
        assert response.data["all_unread"] == 2

        # Test stats with label_slug and mailbox_id filter - should return only threads from that mailbox
        response = api_client.get(
            url,
            {
                "label_slug": label1_mbx1.slug,
                "mailbox_id": str(mailbox1.id),
                "stats_fields": "all,all_unread",
            },
        )

        assert response.status_code == 200
        # Should count only threads from mailbox1
        assert response.data["all"] == 1
        assert response.data["all_unread"] == 1

    def test_stats_with_identical_labels_hierarchical_different_mailboxes(
        self, api_client, url
    ):
        """Test that stats with identical hierarchical label slugs in different mailboxes work correctly."""
        user = UserFactory()
        api_client.force_authenticate(user=user)

        # Create two mailboxes with user access
        mailbox1 = MailboxFactory()
        mailbox2 = MailboxFactory()
        mailbox1.accesses.create(user=user, role=enums.MailboxRoleChoices.EDITOR)
        mailbox2.accesses.create(user=user, role=enums.MailboxRoleChoices.EDITOR)

        # Create identical hierarchical labels in both mailboxes
        # Mailbox1: Work/Projects
        label1_mbx1 = LabelFactory(name="Work", mailbox=mailbox1)
        child1_mbx1 = LabelFactory(name="Work/Projects", mailbox=mailbox1)

        # Mailbox2: Work/Projects (same structure)
        label1_mbx2 = LabelFactory(name="Work", mailbox=mailbox2)
        child1_mbx2 = LabelFactory(name="Work/Projects", mailbox=mailbox2)

        # Create threads with both parent and child labels
        thread1_mbx1 = ThreadFactory(has_messages=True)
        ThreadAccessFactory(
            mailbox=mailbox1,
            thread=thread1_mbx1,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        thread1_mbx1.labels.add(label1_mbx1)  # Add parent label
        thread1_mbx1.labels.add(child1_mbx1)  # Add child label

        thread1_mbx2 = ThreadFactory(has_messages=True)
        ThreadAccessFactory(
            mailbox=mailbox2,
            thread=thread1_mbx2,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        thread1_mbx2.labels.add(label1_mbx2)  # Add parent label
        thread1_mbx2.labels.add(child1_mbx2)  # Add child label

        # Test stats with child label_slug filter (no mailbox_id → unread = 0)
        response = api_client.get(
            url,
            {
                "label_slug": child1_mbx1.slug,  # Same slug as child1_mbx2
                "stats_fields": "all,all_unread",
            },
        )

        assert response.status_code == 200
        # Should count threads from both mailboxes
        assert response.data["all"] == 2
        assert response.data["all_unread"] == 0

        # Test stats with parent label_slug filter (no mailbox_id → unread = 0)
        response = api_client.get(
            url,
            {
                "label_slug": label1_mbx1.slug,  # Same slug as label1_mbx2
                "stats_fields": "all,all_unread",
            },
        )

        assert response.status_code == 200
        # Should count threads from both mailboxes (parent labels)
        assert response.data["all"] == 2
        assert response.data["all_unread"] == 0

    def test_stats_with_label_slug_no_access(self, api_client, url):
        """Test that stats with label_slug filter respects user access permissions."""
        user = UserFactory()
        api_client.force_authenticate(user=user)

        # Create mailbox with user access
        mailbox1 = MailboxFactory()
        mailbox1.accesses.create(user=user, role=enums.MailboxRoleChoices.EDITOR)

        # Create mailbox without user access
        mailbox2 = MailboxFactory()

        # Create identical labels in both mailboxes
        label1_mbx1 = LabelFactory(name="Work", mailbox=mailbox1)
        label1_mbx2 = LabelFactory(name="Work", mailbox=mailbox2)

        # Create threads with these labels
        thread1_mbx1 = ThreadFactory(has_messages=True)
        ThreadAccessFactory(
            mailbox=mailbox1,
            thread=thread1_mbx1,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        thread1_mbx1.labels.add(label1_mbx1)

        thread1_mbx2 = ThreadFactory(has_messages=True)
        ThreadAccessFactory(
            mailbox=mailbox2,
            thread=thread1_mbx2,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        thread1_mbx2.labels.add(label1_mbx2)

        # Test stats with label_slug filter - should only return accessible threads
        # No mailbox_id → unread = 0
        response = api_client.get(
            url,
            {
                "label_slug": label1_mbx1.slug,  # Same slug as label1_mbx2
                "stats_fields": "all,all_unread",
            },
        )

        assert response.status_code == 200
        # Should count only threads from mailbox1 (user has access)
        assert response.data["all"] == 1
        assert response.data["all_unread"] == 0

    def test_stats_no_matching_threads(self, api_client, url):
        """Test retrieving stats when no threads match the filters."""

        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory(users_read=[user])

        thread = ThreadFactory(has_trashed=True)  # Trashed
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )

        response = api_client.get(
            url,
            {
                "has_trashed": "0",
                "stats_fields": "has_messages",
            },  # Filter for non-trashed
        )

        assert response.status_code == 200
        assert response.data == {"has_messages": 0}

    def test_stats_all_and_all_unread(self, api_client, url):
        """Test the special 'all' and 'all_unread' stats fields."""
        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory(users_read=[user])

        # Create threads with different unread states
        thread1 = ThreadFactory(
            has_messages=True,
            has_active=True,
            active_messaged_at=timezone.now(),
            messaged_at=timezone.now(),
        )
        thread2 = ThreadFactory(
            has_messages=True,
            has_active=True,
            active_messaged_at=timezone.now(),
            messaged_at=timezone.now(),
        )
        thread3 = ThreadFactory(
            has_active=True,
            active_messaged_at=timezone.now(),
            messaged_at=timezone.now(),
        )

        for thread in [thread1, thread2, thread3]:
            ThreadAccessFactory(
                mailbox=mailbox,
                thread=thread,
                role=enums.ThreadAccessRoleChoices.EDITOR,
            )

        # Mark thread2 as read
        access2 = thread2.accesses.get(mailbox=mailbox)
        access2.read_at = timezone.now()
        access2.save(update_fields=["read_at"])

        response = api_client.get(
            url,
            {"stats_fields": "all,all_unread", "mailbox_id": str(mailbox.id)},
        )

        assert response.status_code == 200
        assert response.data == {
            "all": 3,  # All 3 threads
            "all_unread": 2,  # thread1 and thread3 are unread
        }

    def test_stats_unread_variants(self, api_client, url):
        """Test the '_unread' variants of stats fields."""
        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory(users_read=[user])

        # Create threads with different combinations of flags and unread status
        # thread1: unread (messaged_at set, no read_at), starred
        thread1 = ThreadFactory(
            has_sender=True,
            is_spam=False,
            has_active=True,
            active_messaged_at=timezone.now(),
            messaged_at=timezone.now(),
        )
        # thread2: read (messaged_at set, read_at set), starred
        thread2 = ThreadFactory(
            has_sender=True,
            is_spam=False,
            has_active=True,
            active_messaged_at=timezone.now(),
            messaged_at=timezone.now(),
        )
        # thread3: not unread (no messaged_at despite no read_at), not starred
        thread3 = ThreadFactory(
            has_sender=False,
            is_spam=True,
            has_active=False,
        )

        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread1,
            role=enums.ThreadAccessRoleChoices.EDITOR,
            starred_at=timezone.now(),
        )
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread2,
            role=enums.ThreadAccessRoleChoices.EDITOR,
            starred_at=timezone.now(),
        )
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread3,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )

        # Mark thread2 as read
        access2 = thread2.accesses.get(mailbox=mailbox)
        access2.read_at = timezone.now()
        access2.save(update_fields=["read_at"])

        response = api_client.get(
            url,
            {
                "mailbox_id": str(mailbox.id),
                "stats_fields": (
                    "has_starred,"
                    "has_starred_unread,"
                    "has_sender,"
                    "has_sender_unread,"
                    "has_active,"
                    "has_active_unread"
                ),
            },
        )

        assert response.status_code == 200
        assert response.data == {
            "has_starred": 2,  # thread1 and thread2 are starred
            "has_starred_unread": 1,  # Only thread1 is starred AND unread
            "has_sender": 2,  # thread1 and thread2 have has_sender=True
            "has_sender_unread": 1,  # Only thread1 is sender AND unread
            # thread3 is spam: excluded from the default scope, exactly as the
            # list excludes it.
            "has_active": 2,  # thread1 and thread2 have has_active=True
            "has_active_unread": 1,  # Only thread1 is active AND unread
        }

    def test_stats_with_filters_and_unread_variants(self, api_client, url):
        """Test stats with query filters combined with unread variants."""
        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory(users_read=[user])

        # Create threads with different combinations
        # thread1: unread, starred
        thread1 = ThreadFactory(
            has_sender=True,
            has_active=True,
            active_messaged_at=timezone.now(),
            messaged_at=timezone.now(),
        )
        # thread2: read, starred
        thread2 = ThreadFactory(
            has_sender=True,
            has_active=True,
            active_messaged_at=timezone.now(),
            messaged_at=timezone.now(),
        )
        # thread3: unread, not starred
        thread3 = ThreadFactory(
            has_sender=True,
            has_active=True,
            active_messaged_at=timezone.now(),
            messaged_at=timezone.now(),
        )

        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread1,
            role=enums.ThreadAccessRoleChoices.EDITOR,
            starred_at=timezone.now(),
        )
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread2,
            role=enums.ThreadAccessRoleChoices.EDITOR,
            starred_at=timezone.now(),
        )
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread3,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )

        # Mark thread2 as read
        access2 = thread2.accesses.get(mailbox=mailbox)
        access2.read_at = timezone.now()
        access2.save(update_fields=["read_at"])

        # Filter for only starred threads and get unread counts
        response = api_client.get(
            url,
            {
                "mailbox_id": str(mailbox.id),
                "has_starred": "1",
                "stats_fields": "all,all_unread,has_sender_unread",
            },
        )

        assert response.status_code == 200
        assert response.data == {
            "all": 2,  # thread1 and thread2 are starred
            "all_unread": 1,  # Only thread1 is starred AND unread
            "has_sender_unread": 1,  # Only thread1 is starred, sender, AND unread
        }

    def test_stats_missing_stats_fields(self, api_client, url):
        """Test request without the required 'stats_fields' parameter."""

        user = UserFactory()
        api_client.force_authenticate(user=user)
        MailboxFactory(users_read=[user])

        response = api_client.get(url)
        assert response.status_code == 400
        assert "Missing 'stats_fields' query parameter" in response.data["detail"]

    def test_stats_invalid_stats_field(self, api_client, url):
        """Test request with an invalid field in 'stats_fields'."""

        user = UserFactory()
        api_client.force_authenticate(user=user)
        MailboxFactory(users_read=[user])

        response = api_client.get(url, {"stats_fields": "has_messages,invalid_field"})
        assert response.status_code == 400
        assert (
            "Invalid field requested in stats_fields: invalid_field"
            in response.data["detail"]
        )

    def test_stats_rejects_is_spam(self, api_client, url):
        """`is_spam` is not countable: spam is scoped through the query param."""

        user = UserFactory()
        api_client.force_authenticate(user=user)
        MailboxFactory(users_read=[user])

        response = api_client.get(url, {"stats_fields": "all_unread,is_spam"})
        assert response.status_code == 400
        assert (
            "Invalid field requested in stats_fields: is_spam"
            in response.data["detail"]
        )

    def test_stats_empty_stats_fields(self, api_client, url):
        """Test request with an empty 'stats_fields' parameter."""

        user = UserFactory()
        api_client.force_authenticate(user=user)
        MailboxFactory(users_read=[user])

        response = api_client.get(url, {"stats_fields": ""})
        assert response.status_code == 400
        assert "Missing 'stats_fields' query parameter" in response.data["detail"]

    @pytest.mark.parametrize("stats_fields", [None, "", "invalid_field", "all"])
    def test_stats_checks_mailbox_access_before_stats_fields(
        self, api_client, url, stats_fields
    ):
        """A mailbox the user cannot access is refused, whatever the fields."""

        user = UserFactory()
        api_client.force_authenticate(user=user)
        other_mailbox = MailboxFactory(users_read=[UserFactory()])
        params = {"mailbox_id": str(other_mailbox.id)}
        if stats_fields is not None:
            params["stats_fields"] = stats_fields

        response = api_client.get(url, params)

        assert response.status_code == 403
        assert response.data["detail"] == "You do not have access to this mailbox."

    def test_stats_anonymous_user(self, api_client, url):
        """Test stats endpoint with anonymous user."""

        user = UserFactory()
        mailbox = MailboxFactory(users_read=[user])

        thread = ThreadFactory(has_trashed=True)  # Trashed
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )

        response = api_client.get(url)
        assert response.status_code == 401

    def test_filter_threads_by_has_delivery_pending(self, api_client):
        """Test filtering threads by has_delivery_pending flag."""
        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory()
        MailboxAccessFactory(
            mailbox=mailbox,
            user=user,
            role=enums.MailboxRoleChoices.VIEWER,
        )

        # Thread with delivering message and failed delivery
        thread_delivering = ThreadFactory(
            has_delivery_pending=True, has_delivery_failed=True
        )
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread_delivering,
            role=enums.ThreadAccessRoleChoices.VIEWER,
        )

        # Thread without delivering message
        thread_ok = ThreadFactory(has_delivery_pending=False, has_delivery_failed=False)
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread_ok,
            role=enums.ThreadAccessRoleChoices.VIEWER,
        )

        # Filter for has_delivery_pending=1
        response = api_client.get(reverse("threads-list"), {"has_delivery_pending": 1})
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        thread_ids = [t["id"] for t in results]
        assert str(thread_delivering.id) in thread_ids
        assert str(thread_ok.id) not in thread_ids

        # Check that serializer includes delivery fields
        delivering_thread_data = next(
            t for t in results if t["id"] == str(thread_delivering.id)
        )
        assert delivering_thread_data["has_delivery_pending"] is True
        assert delivering_thread_data["has_delivery_failed"] is True

        # Filter for has_delivery_pending=0
        response = api_client.get(reverse("threads-list"), {"has_delivery_pending": 0})
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        thread_ids = [t["id"] for t in results]
        assert str(thread_ok.id) in thread_ids
        assert str(thread_delivering.id) not in thread_ids

        # Check delivery fields for non-delivering thread
        ok_thread_data = next(t for t in results if t["id"] == str(thread_ok.id))
        assert ok_thread_data["has_delivery_pending"] is False
        assert ok_thread_data["has_delivery_failed"] is False

    def test_stats_with_none_delivery_status(self, api_client, url):
        """Test that None delivery_status (sending) sets has_delivery_pending=True."""
        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory()
        MailboxAccessFactory(
            mailbox=mailbox,
            user=user,
            role=enums.MailboxRoleChoices.VIEWER,
        )

        thread = ThreadFactory()
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread,
            role=enums.ThreadAccessRoleChoices.VIEWER,
        )
        message = MessageFactory(
            thread=thread,
            is_sender=True,
            is_draft=False,
            is_trashed=False,
        )
        # Create recipient with None status (initial state when sending)
        MessageRecipientFactory(
            message=message,
            delivery_status=None,
        )
        thread.update_stats()

        response = api_client.get(
            url,
            {"stats_fields": "has_delivery_pending"},
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"has_delivery_pending": 1}

    def test_stats_with_cancelled_status_not_delivering(self, api_client, url):
        """Test that CANCELLED status does not count as delivering."""
        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory()
        MailboxAccessFactory(
            mailbox=mailbox,
            user=user,
            role=enums.MailboxRoleChoices.VIEWER,
        )

        thread = ThreadFactory()
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread,
            role=enums.ThreadAccessRoleChoices.VIEWER,
        )
        message = MessageFactory(
            thread=thread,
            is_sender=True,
            is_draft=False,
            is_trashed=False,
        )
        # Create recipient with CANCELLED status
        MessageRecipientFactory(
            message=message,
            delivery_status=enums.MessageDeliveryStatusChoices.CANCELLED,
        )
        thread.update_stats()

        response = api_client.get(
            url,
            {"stats_fields": "has_delivery_pending"},
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"has_delivery_pending": 0}

    def test_stats_mixed_delivery_statuses(self, api_client, url):
        """Test stats with mixed delivery statuses."""
        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory()
        MailboxAccessFactory(
            mailbox=mailbox,
            user=user,
            role=enums.MailboxRoleChoices.VIEWER,
        )

        thread = ThreadFactory()
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread,
            role=enums.ThreadAccessRoleChoices.VIEWER,
        )
        message = MessageFactory(
            thread=thread,
            is_sender=True,
            is_draft=False,
            is_trashed=False,
        )

        # SENT_EXTERNAL - should not affect flags
        MessageRecipientFactory(
            message=message,
            delivery_status=enums.MessageDeliveryStatusChoices.SENT_EXTERNAL,
        )
        # SENT_INTERNAL - delivered-class, should behave identically (no flags)
        MessageRecipientFactory(
            message=message,
            delivery_status=enums.MessageDeliveryStatusChoices.SENT_INTERNAL,
        )
        # FAILED - should set has_delivery_failed
        MessageRecipientFactory(
            message=message,
            delivery_status=enums.MessageDeliveryStatusChoices.FAILED,
        )
        # CANCELLED - should not affect flags
        MessageRecipientFactory(
            message=message,
            delivery_status=enums.MessageDeliveryStatusChoices.CANCELLED,
        )
        thread.update_stats()

        response = api_client.get(
            url,
            {"stats_fields": "has_delivery_pending"},
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"has_delivery_pending": 1}


# TODO: merge first tests below with the ones above
@pytest.mark.django_db
class TestThreadListAPI:
    """Test the GET /threads/ endpoint."""

    @pytest.fixture
    def url(self):
        """Return the URL for the list endpoint."""
        return reverse("threads-list")

    def test_list_threads_success(self, api_client, url):
        """Test listing threads successfully."""
        authenticated_user = UserFactory()
        api_client.force_authenticate(user=authenticated_user)

        domain = MailDomainFactory(name="example.com")
        # Create first mailbox with authenticated user access
        cantine_mailbox = MailboxFactory(
            users_read=[authenticated_user], local_part="cantine", domain=domain
        )
        cantine_mailbox.contact = ContactFactory(
            email=str(cantine_mailbox), mailbox=cantine_mailbox
        )
        cantine_mailbox.save()
        # Create first thread with an access for cantine_mailbox
        thread1 = ThreadFactory()
        ThreadAccessFactory(
            mailbox=cantine_mailbox,
            thread=thread1,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        # Create two messages for the first thread
        MessageFactory(thread=thread1)
        MessageFactory(thread=thread1)

        # Create second mailbox with authenticated user access
        tresorie_mailbox = MailboxFactory(
            users_read=[authenticated_user], local_part="tresorie", domain=domain
        )
        tresorie_mailbox.contact = ContactFactory(
            email=str(tresorie_mailbox), mailbox=tresorie_mailbox
        )
        tresorie_mailbox.save()

        # Create second thread with an access for mailbox2
        thread2 = ThreadFactory()
        access2 = ThreadAccessFactory(
            mailbox=tresorie_mailbox,
            thread=thread2,
            role=enums.ThreadAccessRoleChoices.VIEWER,
        )
        # Create three messages for the second thread
        MessageFactory(thread=thread2)
        MessageFactory(thread=thread2)
        MessageFactory(thread=thread2)

        # Create other thread for mailbox2
        thread3 = ThreadFactory()
        ThreadAccessFactory(
            mailbox=tresorie_mailbox,
            thread=thread3,
            role=enums.ThreadAccessRoleChoices.VIEWER,
        )

        # Create other thread for mailbox3 with no access for authenticated user
        mailbox3 = MailboxFactory()
        thread4 = ThreadFactory()
        ThreadAccessFactory(
            mailbox=mailbox3,
            thread=thread4,
            role=enums.ThreadAccessRoleChoices.VIEWER,
        )

        # Check that all threads for the authenticated user are returned
        response = api_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert response.data["count"] == 3
        assert len(response.data["results"]) == 3

        # Check data for one thread (content depends on serializer)
        thread_ids = [t["id"] for t in response.data["results"]]
        assert str(thread1.id) in thread_ids
        assert str(thread2.id) in thread_ids
        assert str(thread3.id) in thread_ids
        assert str(thread4.id) not in thread_ids
        # no filter by mailbox should return None for user_role
        assert response.data["results"][0]["user_role"] is None

        # Test filtering by mailbox
        # TODO: test with django_assert_num_queries
        response = api_client.get(url, {"mailbox_id": str(tresorie_mailbox.id)})
        assert response.status_code == status.HTTP_200_OK
        assert response.data["count"] == 2
        thread_ids = [t["id"] for t in response.data["results"]]
        assert str(thread1.id) not in thread_ids
        assert str(thread2.id) in thread_ids
        assert str(thread3.id) in thread_ids
        assert response.data["results"][0]["user_role"] == "viewer"
        # check that the accesses are returned
        assert len(response.data["results"][0]["accesses"]) == 1
        access = response.data["results"][1]["accesses"][0]
        assert access["id"] == str(access2.id)
        assert access["mailbox"]["id"] == str(access2.mailbox.id)
        assert access["mailbox"]["email"] == str(access2.mailbox)
        assert access["mailbox"]["name"] == access2.mailbox.contact.name
        assert access["role"] == enums.ThreadAccessRoleChoices(access2.role).label
        assert access["mailbox"]["id"] == str(access2.mailbox.id)
        assert access["mailbox"]["email"] == str(access2.mailbox)
        assert access["mailbox"]["name"] == access2.mailbox.contact.name
        assert access["role"] == enums.ThreadAccessRoleChoices(access2.role).label

    def test_list_threads_unauthorized(self, api_client, url):
        """Test listing threads without authentication."""
        response = api_client.get(url)
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_list_threads_no_access(self, api_client, url):
        """Test listing threads when user has no mailbox access."""
        # Test filtering by mailbox that user doesn't have access to
        mailbox = MailboxFactory()
        user = UserFactory()
        api_client.force_authenticate(user=user)
        response = api_client.get(url, {"mailbox_id": str(mailbox.id)})
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_list_should_not_update_mailbox_access_accessed_after_30_minutes(
        self, api_client, url
    ):
        """Test listing threads should not update accessed_at if last access was less than 60 minutes ago."""
        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory(users_read=[user])
        MailboxAccess.objects.filter(user=user, mailbox=mailbox).update(
            accessed_at=timezone.now() - timedelta(minutes=30)
        )

        api_client.get(url, {"mailbox_id": str(mailbox.id)})
        access_datetime1 = MailboxAccess.objects.get(
            user=user, mailbox=mailbox
        ).accessed_at
        assert (timezone.now() - access_datetime1) > timedelta(minutes=30)

    def test_list_should_update_mailbox_access_accessed_after_more_than_60_minutes(
        self, api_client, url
    ):
        """Test listing threads should not update accessed_at if last access was less than 60 minutes ago."""
        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory(users_read=[user])
        MailboxAccess.objects.filter(user=user, mailbox=mailbox).update(
            accessed_at=timezone.now() - timedelta(minutes=61)
        )

        before = timezone.now()
        api_client.get(url, {"mailbox_id": str(mailbox.id)})
        access_datetime1 = MailboxAccess.objects.get(
            user=user, mailbox=mailbox
        ).accessed_at
        # Updated by this request (not "within a second": a busy run is slower).
        assert before <= access_datetime1 <= timezone.now()

    def test_list_for_other_user_should_update_mailbox_access_accessed_at(
        self, api_client, url
    ):
        """Test listing threads when user has no mailbox access."""
        # Test filtering by mailbox that user doesn't have access to
        user1 = UserFactory()
        user2 = UserFactory()
        api_client.force_authenticate(user=user1)
        mailbox = MailboxFactory(users_read=[user1])
        mailbox = MailboxFactory(users_read=[user2])

        api_client.get(url, {"mailbox_id": str(mailbox.id)})

        assert (
            MailboxAccess.objects.get(user=user2, mailbox=mailbox).accessed_at is None
        )

    @override_settings(OPENSEARCH_HOSTS=["http://opensearch:9200"])
    def test_list_threads_without_mailbox_id_should_not_return_inaccessible_threads(
        self, api_client, url
    ):
        """A user searching without mailbox_id should not see threads they
        have no access to. This tests the OpenSearch hydration path which
        must enforce ThreadAccess-based access control."""
        user = UserFactory()
        other_user = UserFactory()
        api_client.force_authenticate(user=user)

        # Create a mailbox and thread only accessible by the other user
        other_mailbox = MailboxFactory(users_read=[other_user])
        other_thread = ThreadFactory()
        ThreadAccessFactory(
            mailbox=other_mailbox,
            thread=other_thread,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        MessageFactory(thread=other_thread)

        # Create a mailbox and thread accessible by our user
        user_mailbox = MailboxFactory(users_read=[user])
        user_thread = ThreadFactory()
        ThreadAccessFactory(
            mailbox=user_mailbox,
            thread=user_thread,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        MessageFactory(thread=user_thread)

        # Mock OpenSearch to return both threads (as if it had no access control)
        with mock.patch("core.api.viewsets.thread.search_threads") as mock_search:
            mock_search.return_value = {
                "threads": [
                    {"id": str(other_thread.id)},
                    {"id": str(user_thread.id)},
                ],
                "total": 2,
            }

            response = api_client.get(url, {"search": "test query"})

        assert response.status_code == status.HTTP_200_OK
        result_ids = [r["id"] for r in response.data["results"]]
        # The user should only see their own thread, not the other user's
        assert str(user_thread.id) in result_ids
        assert str(other_thread.id) not in result_ids

    def test_list_threads_with_other_user_mailbox_id_should_be_forbidden(
        self, api_client, url
    ):
        """A user searching with another user's mailbox_id should get a 403,
        matching the behavior of get_queryset() for the non-search path."""
        user = UserFactory()
        other_user = UserFactory()
        api_client.force_authenticate(user=user)

        # Create a mailbox only accessible by the other user
        other_mailbox = MailboxFactory(users_read=[other_user])
        other_thread = ThreadFactory()
        ThreadAccessFactory(
            mailbox=other_mailbox,
            thread=other_thread,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        MessageFactory(thread=other_thread)

        # Mock OpenSearch to return the thread
        with mock.patch("core.api.viewsets.thread.search_threads") as mock_search:
            mock_search.return_value = {
                "threads": [{"id": str(other_thread.id)}],
                "total": 1,
            }

            response = api_client.get(
                url,
                {"search": "test query", "mailbox_id": str(other_mailbox.id)},
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN

    @override_settings(OPENSEARCH_HOSTS=["http://opensearch:9200"])
    def test_search_reads_state_of_the_listed_mailbox_on_shared_threads(
        self, api_client, url
    ):
        """Unread and starred come from the listed mailbox access only, even
        when the thread is shared with mailboxes in another state.

        The serialized values alone cannot catch a join on every access: the
        grouping sorts the listed mailbox state last and the hydration keeps
        the last row of each thread. The row count of the hydration does.
        """
        user = UserFactory()
        api_client.force_authenticate(user=user)
        mailbox = MailboxFactory(users_read=[user])
        other_mailbox = MailboxFactory(users_read=[user])
        now = timezone.now()
        threads = ThreadFactory.create_batch(5, messaged_at=now, has_messages=True)
        for thread in threads:
            ThreadAccessFactory(
                mailbox=mailbox, thread=thread, read_at=None, starred_at=now
            )
            ThreadAccessFactory(
                mailbox=other_mailbox,
                thread=thread,
                read_at=now + timedelta(minutes=1),
                starred_at=None,
            )

        annotate = ThreadViewSet._annotate_thread_permissions

        def search(listed_mailbox):
            hydrated = []

            def spy_annotate(*args):
                hydrated.append(annotate(*args))
                return hydrated[-1]

            with (
                mock.patch("core.api.viewsets.thread.search_threads") as mock_search,
                mock.patch.object(
                    ThreadViewSet,
                    "_annotate_thread_permissions",
                    side_effect=spy_annotate,
                ),
            ):
                mock_search.return_value = {
                    "threads": [{"id": str(thread.id)} for thread in threads],
                    "total": len(threads),
                }
                response = api_client.get(
                    url, {"search": "test", "mailbox_id": str(listed_mailbox.id)}
                )
            assert response.status_code == status.HTTP_200_OK
            assert hydrated[0].count() == len(threads)
            assert [r["id"] for r in response.data["results"]] == [
                str(thread.id) for thread in threads
            ]
            return {
                (r["has_unread"], r["has_starred"]) for r in response.data["results"]
            }

        assert search(mailbox) == {(True, True)}
        assert search(other_mailbox) == {(False, False)}

    @override_settings(OPENSEARCH_HOSTS=["http://opensearch:9200"])
    def test_search_without_mailbox_id_scopes_to_accessible_mailboxes(
        self, api_client, url
    ):
        """A search with no mailbox_id must be scoped to the user's own
        mailboxes — never run cluster-wide (which would leak hit-totals /
        content-existence across every mailbox)."""
        user = UserFactory()
        api_client.force_authenticate(user=user)

        mbx_a = MailboxFactory(users_read=[user])
        mbx_b = MailboxFactory(users_read=[user])
        # A mailbox the user cannot access — must not be in the search scope.
        MailboxFactory(users_read=[UserFactory()])

        with mock.patch("core.api.viewsets.thread.search_threads") as mock_search:
            mock_search.return_value = {"threads": [], "total": 0}
            response = api_client.get(url, {"search": "test query"})

        assert response.status_code == status.HTTP_200_OK
        passed_mailbox_ids = mock_search.call_args.kwargs["mailbox_ids"]
        # Scoped to exactly the user's accessible mailboxes, and never None.
        assert passed_mailbox_ids is not None
        assert set(passed_mailbox_ids) == {str(mbx_a.id), str(mbx_b.id)}

    @override_settings(OPENSEARCH_HOSTS=["http://opensearch:9200"])
    def test_search_without_mailbox_id_and_no_access_passes_empty_scope(
        self, api_client, url
    ):
        """A user with no mailbox access searches an empty scope (not the whole
        cluster). The viewset passes [] — which search_threads treats as
        'no results' rather than 'all mailboxes'."""
        user = UserFactory()
        api_client.force_authenticate(user=user)
        # Some other user's mailbox exists, but ours has none.
        MailboxFactory(users_read=[UserFactory()])

        with mock.patch("core.api.viewsets.thread.search_threads") as mock_search:
            mock_search.return_value = {"threads": [], "total": 0}
            response = api_client.get(url, {"search": "test query"})

        assert response.status_code == status.HTTP_200_OK
        assert mock_search.call_args.kwargs["mailbox_ids"] == []

    @pytest.mark.parametrize("hosts", [[], [""]])
    def test_search_without_opensearch_hosts_skips_opensearch(
        self, api_client, url, hosts
    ):
        """An empty OPENSEARCH_URL must not break the search endpoint."""
        user = UserFactory()
        api_client.force_authenticate(user=user)

        with (
            override_settings(OPENSEARCH_HOSTS=hosts),
            mock.patch("core.api.viewsets.thread.search_threads") as mock_search,
        ):
            response = api_client.get(url, {"search": "test query"})

        assert response.status_code == status.HTTP_200_OK
        mock_search.assert_not_called()


class TestThreadListEventsCount:
    """Test that ThreadSerializer exposes events_count on the list endpoint.

    This count drives the frontend refetch-on-new-event effect in MailboxProvider.
    """

    @pytest.fixture
    def url(self):
        """Return the URL for the list endpoint."""
        return reverse("threads-list")

    @staticmethod
    def _setup_user_with_thread(user=None):
        """Create a user with an admin mailbox and an editor thread access."""
        user = user or UserFactory()
        mailbox = MailboxFactory()
        MailboxAccessFactory(
            mailbox=mailbox,
            user=user,
            role=enums.MailboxRoleChoices.ADMIN,
        )
        thread = ThreadFactory()
        ThreadAccessFactory(
            mailbox=mailbox,
            thread=thread,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        return user, mailbox, thread

    def test_list_threads_events_count_zero_when_no_events(self, api_client, url):
        """A thread without any ThreadEvent should expose events_count == 0."""
        user, mailbox, thread = self._setup_user_with_thread()
        api_client.force_authenticate(user=user)

        response = api_client.get(url, {"mailbox_id": str(mailbox.id)})

        assert response.status_code == status.HTTP_200_OK
        payload = next(t for t in response.data["results"] if t["id"] == str(thread.id))
        assert payload["events_count"] == 0

    def test_list_threads_events_count_matches_thread_events(self, api_client, url):
        """events_count should equal the number of ThreadEvents attached to the thread."""
        user, mailbox, thread = self._setup_user_with_thread()
        api_client.force_authenticate(user=user)

        ThreadEventFactory(thread=thread, author=user)
        ThreadEventFactory(thread=thread, author=user)
        ThreadEventFactory(thread=thread, author=user)

        response = api_client.get(url, {"mailbox_id": str(mailbox.id)})

        assert response.status_code == status.HTTP_200_OK
        payload = next(t for t in response.data["results"] if t["id"] == str(thread.id))
        assert payload["events_count"] == 3

    def test_list_threads_events_count_distinct_per_thread(self, api_client, url):
        """events_count must use distinct counting to avoid JOIN multiplication.

        The queryset joins on accesses__mailbox, so without ``distinct=True`` the
        count would be multiplied by the number of ThreadAccess rows. Guard against
        regressions by creating several accesses and expecting the raw event count.
        """
        user, mailbox, thread = self._setup_user_with_thread()
        api_client.force_authenticate(user=user)

        # Add two extra accesses on the same thread from other mailboxes the user
        # also has access to, to force multiple JOIN rows.
        for _ in range(2):
            extra_mailbox = MailboxFactory()
            MailboxAccessFactory(
                mailbox=extra_mailbox,
                user=user,
                role=enums.MailboxRoleChoices.ADMIN,
            )
            ThreadAccessFactory(
                mailbox=extra_mailbox,
                thread=thread,
                role=enums.ThreadAccessRoleChoices.EDITOR,
            )

        ThreadEventFactory(thread=thread, author=user)
        ThreadEventFactory(thread=thread, author=user)

        response = api_client.get(url, {"mailbox_id": str(mailbox.id)})

        assert response.status_code == status.HTTP_200_OK
        payload = next(t for t in response.data["results"] if t["id"] == str(thread.id))
        assert payload["events_count"] == 2


class TestThreadListQueryCount:
    """Regression guard for N+1 queries on the thread list endpoint.

    ``ThreadSerializer`` exposes nested fields (accesses, messages, labels,
    user_role, assigned_users) that each used to trigger one or more SQL
    queries per thread. The viewset now attaches matching prefetches so the
    query count stays constant regardless of the number of threads listed.
    """

    @pytest.fixture
    def url(self):
        """Return the URL for the list endpoint."""
        return reverse("threads-list")

    def _setup(
        self,
        thread_count,
        with_labels=False,
        with_assignees=False,
        with_messages=False,
    ):
        """Provision a user + mailbox with ``thread_count`` threads."""
        user = UserFactory()
        mailbox = MailboxFactory()
        MailboxAccessFactory(
            mailbox=mailbox,
            user=user,
            role=enums.MailboxRoleChoices.ADMIN,
        )
        label = LabelFactory(mailbox=mailbox) if with_labels else None
        assignee = UserFactory() if with_assignees else None
        for _ in range(thread_count):
            thread = ThreadFactory()
            ThreadAccessFactory(
                mailbox=mailbox,
                thread=thread,
                role=enums.ThreadAccessRoleChoices.EDITOR,
            )
            if with_messages:
                MessageFactory(thread=thread)
                MessageFactory(thread=thread, is_draft=True)
                MessageFactory(thread=thread, is_trashed=True)
            if label is not None:
                label.threads.add(thread)
            if assignee is not None:
                event = ThreadEventFactory(thread=thread, author=user)
                UserEventFactory(
                    user=assignee,
                    thread=thread,
                    thread_event=event,
                    type=enums.UserEventTypeChoices.ASSIGN,
                )
        return user, mailbox

    @staticmethod
    def _count_queries(api_client, user, mailbox, url):
        """Return the number of SQL queries emitted by the list call."""
        api_client.force_authenticate(user=user)
        with CaptureQueriesContext(connection) as ctx:
            response = api_client.get(url, {"mailbox_id": str(mailbox.id)})
        assert response.status_code == status.HTTP_200_OK
        return len(ctx.captured_queries)

    def test_base_fields_are_prefetched(self, api_client, url):
        """With only accesses/messages, query count is constant across thread counts."""
        user_1, mailbox_1 = self._setup(1)
        queries_1 = self._count_queries(api_client, user_1, mailbox_1, url)

        user_5, mailbox_5 = self._setup(5)
        queries_5 = self._count_queries(api_client, user_5, mailbox_5, url)

        assert queries_5 == queries_1, (
            f"Expected constant query count (N+1 regression?), "
            f"got 1→{queries_1} vs 5→{queries_5}"
        )

    def test_message_flags_are_prefetched(self, api_client, url):
        """Threads carrying messages must not scale queries with N either.

        ``test_base_fields_are_prefetched`` provisions threads with no
        messages, so it never exercises the per-message field reads.
        ``get_active_messages_count`` reads ``is_draft``/``is_trashed`` on every
        prefetched row: were they missing from the prefetch ``only()``, each
        read would emit its own deferred-field query.
        """
        user_1, mailbox_1 = self._setup(1, with_messages=True)
        queries_1 = self._count_queries(api_client, user_1, mailbox_1, url)

        user_5, mailbox_5 = self._setup(5, with_messages=True)
        queries_5 = self._count_queries(api_client, user_5, mailbox_5, url)

        assert queries_5 == queries_1, (
            f"Expected constant query count with messages "
            f"(deferred-field N+1 on is_draft/is_trashed?), "
            f"got 1→{queries_1} vs 5→{queries_5}"
        )

    def test_labels_and_assignees_prefetched(self, api_client, url):
        """Adding labels + assignees on every thread must not scale queries with N."""
        user_1, mailbox_1 = self._setup(1, with_labels=True, with_assignees=True)
        queries_1 = self._count_queries(api_client, user_1, mailbox_1, url)

        user_5, mailbox_5 = self._setup(5, with_labels=True, with_assignees=True)
        queries_5 = self._count_queries(api_client, user_5, mailbox_5, url)

        assert queries_5 == queries_1, (
            f"Expected constant query count with labels+assignees "
            f"(N+1 regression on prefetch chain?), "
            f"got 1→{queries_1} vs 5→{queries_5}"
        )


class TestTrashbinFoldersLeaveOutViewerThreads:
    """Trash and Spam only list the threads the mailbox holds as an editor.

    Trash and spam are message flags shared by every mailbox of a thread: a
    thread shared as a viewer lands in the trashbin as soon as an editor bins
    it, yet the mailbox can neither empty nor restore it.
    """

    FOLDERS = [
        pytest.param(
            {"has_trashed": "1"}, {"has_trashed": True, "is_trashed": True}, id="trash"
        ),
        pytest.param({"is_spam": "1"}, {"is_spam": True}, id="spam"),
    ]

    @staticmethod
    def _setup(thread_flags, user=None):
        """A mailbox holding one binned thread as an editor and one as a viewer.

        The user only reads the mailbox: the folders go by the mailbox's thread
        access role, not by the user's own mailbox role.
        """
        user = user or UserFactory()
        mailbox = MailboxFactory(users_read=[user])
        threads = {}
        for name, role in [
            ("editor", enums.ThreadAccessRoleChoices.EDITOR),
            ("viewer", enums.ThreadAccessRoleChoices.VIEWER),
        ]:
            threads[name] = ThreadFactory(
                subject=name, has_messages=True, **thread_flags
            )
            ThreadAccessFactory(mailbox=mailbox, thread=threads[name], role=role)
        return user, mailbox, threads

    @pytest.mark.parametrize("folder_params,thread_flags", FOLDERS)
    def test_list_leaves_out_viewer_threads(
        self, api_client, folder_params, thread_flags
    ):
        """The folder lists the editor thread only."""
        user, mailbox, threads = self._setup(thread_flags)
        api_client.force_authenticate(user=user)

        response = api_client.get(
            API_URL, {"mailbox_id": str(mailbox.id), **folder_params}
        )

        assert response.status_code == status.HTTP_200_OK
        assert [t["id"] for t in response.data["results"]] == [
            str(threads["editor"].id)
        ]

    @pytest.mark.parametrize("folder_params,thread_flags", FOLDERS)
    def test_stats_leave_out_viewer_threads(
        self, api_client, folder_params, thread_flags
    ):
        """The folder count matches what the folder lists."""
        user, mailbox, _ = self._setup(thread_flags)
        api_client.force_authenticate(user=user)

        response = api_client.get(
            reverse("threads-stats"),
            {"mailbox_id": str(mailbox.id), "stats_fields": "all", **folder_params},
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data == {"all": 1}

    @pytest.mark.parametrize("folder_params,thread_flags", FOLDERS)
    def test_editor_access_through_another_mailbox_does_not_count(
        self, api_client, folder_params, thread_flags
    ):
        """The editor role must be held by the listed mailbox itself."""
        user, mailbox, threads = self._setup(thread_flags)
        other_mailbox = MailboxFactory(users_read=[user])
        ThreadAccessFactory(
            mailbox=other_mailbox,
            thread=threads["viewer"],
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        api_client.force_authenticate(user=user)

        response = api_client.get(
            API_URL, {"mailbox_id": str(mailbox.id), **folder_params}
        )

        assert [t["id"] for t in response.data["results"]] == [
            str(threads["editor"].id)
        ]

    def test_other_folders_keep_viewer_threads(self, api_client):
        """Outside the trashbin, a thread shared as a viewer is still listed."""
        user, mailbox, threads = self._setup({})
        api_client.force_authenticate(user=user)

        response = api_client.get(API_URL, {"mailbox_id": str(mailbox.id)})

        assert {t["id"] for t in response.data["results"]} == {
            str(threads["editor"].id),
            str(threads["viewer"].id),
        }

    @override_settings(OPENSEARCH_HOSTS=["http://opensearch:9200"])
    @pytest.mark.parametrize(
        "params,expected",
        [
            pytest.param({"search": "test"}, {"editor", "viewer"}, id="inbox"),
            pytest.param(
                {"search": "test", "has_trashed": "1"}, {"editor"}, id="trash-folder"
            ),
            pytest.param(
                {"search": "test", "is_spam": "1"}, {"editor"}, id="spam-folder"
            ),
            pytest.param({"search": "test in:trash"}, {"editor"}, id="in-trash"),
            pytest.param({"search": "test in:spam"}, {"editor"}, id="in-spam"),
        ],
    )
    def test_search_leaves_out_viewer_threads(self, api_client, params, expected):
        """The index does not know the roles, the database check drops them."""
        user, mailbox, threads = self._setup({})
        api_client.force_authenticate(user=user)

        with mock.patch("core.api.viewsets.thread.search_threads") as mock_search:
            mock_search.return_value = {
                "threads": [{"id": str(thread.id)} for thread in threads.values()],
                "total": 2,
            }
            response = api_client.get(
                API_URL, {"mailbox_id": str(mailbox.id), **params}
            )

        assert response.status_code == status.HTTP_200_OK
        assert {t["subject"] for t in response.data["results"]} == expected
