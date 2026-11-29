"""Tests for per-user unread internal comments (UserEvent IM).

Covers the fan-out on comment creation, the ``has_unread_im`` thread filter,
serializer fields and stats counter, and the ``read`` acknowledgement action.
"""

from django.urls import reverse
from django.utils import timezone

import pytest
from rest_framework import status

from core import enums, factories, models
from core.services import thread_events as thread_events_service

pytestmark = pytest.mark.django_db


def _events_url(thread_id):
    return reverse("thread-event-list", kwargs={"thread_id": thread_id})


def _event_url(thread_id, event_id):
    return reverse(
        "thread-event-detail", kwargs={"thread_id": thread_id, "id": event_id}
    )


def _read_url(thread_id, event_id):
    return reverse("thread-event-read", kwargs={"thread_id": thread_id, "id": event_id})


def _add_user(mailbox, role=enums.MailboxRoleChoices.EDITOR):
    user = factories.UserFactory()
    factories.MailboxAccessFactory(mailbox=mailbox, user=user, role=role)
    return user


@pytest.fixture(name="shared")
def fixture_shared():
    """A thread in a shared mailbox (author + colleague) also shared with another mailbox."""
    mailbox = factories.MailboxFactory()
    author = _add_user(mailbox, role=enums.MailboxRoleChoices.ADMIN)
    colleague = _add_user(mailbox)
    thread = factories.ThreadFactory()
    factories.ThreadAccessFactory(
        mailbox=mailbox, thread=thread, role=enums.ThreadAccessRoleChoices.EDITOR
    )

    other_mailbox = factories.MailboxFactory()
    viewer = _add_user(other_mailbox, role=enums.MailboxRoleChoices.VIEWER)
    factories.ThreadAccessFactory(
        mailbox=other_mailbox,
        thread=thread,
        role=enums.ThreadAccessRoleChoices.VIEWER,
    )

    outsider = factories.UserFactory()
    return {
        "mailbox": mailbox,
        "other_mailbox": other_mailbox,
        "thread": thread,
        "author": author,
        "colleague": colleague,
        "viewer": viewer,
        "outsider": outsider,
    }


def _post_comment(api_client, user, thread, content="Hello team", mentions=None):
    api_client.force_authenticate(user=user)
    data = {"content": content}
    if mentions is not None:
        data["mentions"] = mentions
    response = api_client.post(
        _events_url(thread.id), {"type": "im", "data": data}, format="json"
    )
    assert response.status_code == status.HTTP_201_CREATED
    return models.ThreadEvent.objects.get(pk=response.data["id"])


def _im_user_ids(thread_event):
    return set(
        models.UserEvent.objects.filter(
            thread_event=thread_event, type=enums.UserEventTypeChoices.IM
        ).values_list("user_id", flat=True)
    )


class TestUnreadImFanOut:
    """Posting a comment creates one unread IM row per reader but the author."""

    def test_every_reader_but_the_author_is_notified(self, api_client, shared):
        """Colleagues on the same shared mailbox and other mailboxes are notified."""
        event = _post_comment(api_client, shared["author"], shared["thread"])

        assert _im_user_ids(event) == {shared["colleague"].id, shared["viewer"].id}
        assert not models.UserEvent.objects.filter(
            thread_event=event, read_at__isnull=False
        ).exists()

    def test_mentioned_reader_gets_both_mention_and_im(self, api_client, shared):
        """A mention does not replace the unread-comment row, it adds to it."""
        colleague = shared["colleague"]
        event = _post_comment(
            api_client,
            shared["author"],
            shared["thread"],
            content="Hey @[Colleague]",
            mentions=[{"id": str(colleague.id), "name": "Colleague"}],
        )

        types = set(
            models.UserEvent.objects.filter(
                thread_event=event, user=colleague
            ).values_list("type", flat=True)
        )
        assert types == {
            enums.UserEventTypeChoices.MENTION,
            enums.UserEventTypeChoices.IM,
        }

    def test_editing_a_comment_does_not_notify_again(self, api_client, shared):
        """An edit keeps the existing rows and their read state."""
        event = _post_comment(api_client, shared["author"], shared["thread"])
        models.UserEvent.objects.filter(
            thread_event=event, user=shared["colleague"]
        ).update(read_at=timezone.now())

        response = api_client.patch(
            _event_url(shared["thread"].id, event.id),
            {"data": {"content": "Edited"}},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        assert (
            models.UserEvent.objects.filter(
                thread_event=event, type=enums.UserEventTypeChoices.IM
            ).count()
            == 2
        )
        assert (
            models.UserEvent.objects.get(
                thread_event=event,
                user=shared["colleague"],
                type=enums.UserEventTypeChoices.IM,
            ).read_at
            is not None
        )

    def test_deleting_a_comment_removes_the_rows(self, api_client, shared):
        """Unread rows go away with their comment."""
        event = _post_comment(api_client, shared["author"], shared["thread"])

        response = api_client.delete(_event_url(shared["thread"].id, event.id))
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not models.UserEvent.objects.filter(
            type=enums.UserEventTypeChoices.IM
        ).exists()

    def test_authorless_comment_notifies_every_reader(self, shared):
        """Without an author (e.g. a webhook), nobody is excluded."""
        event = factories.ThreadEventFactory(
            thread=shared["thread"], author=None, type=enums.ThreadEventTypeChoices.IM
        )

        thread_events_service.notify_im_readers(thread_event=event)

        assert _im_user_ids(event) == {
            shared["author"].id,
            shared["colleague"].id,
            shared["viewer"].id,
        }

    def test_non_im_event_notifies_nobody(self, shared):
        """Only internal comments are notified."""
        event = factories.ThreadEventFactory(
            thread=shared["thread"],
            author=shared["author"],
            type=enums.ThreadEventTypeChoices.ASSIGN,
            data={
                "assignees": [{"id": str(shared["colleague"].id), "name": "Colleague"}]
            },
        )

        assert thread_events_service.notify_im_readers(thread_event=event) == []
        assert not _im_user_ids(event)


class TestThreadHasUnreadIm:
    """``has_unread_im`` on the thread list, as field, filter and stat."""

    def _list(self, api_client, user, mailbox, **params):
        api_client.force_authenticate(user=user)
        response = api_client.get(
            reverse("threads-list"), {"mailbox_id": str(mailbox.id), **params}
        )
        assert response.status_code == status.HTTP_200_OK
        return response.data["results"]

    def test_field_is_per_user(self, api_client, shared):
        """The reader sees the flag; the author, on the same mailbox, does not."""
        _post_comment(api_client, shared["author"], shared["thread"])

        [row] = self._list(api_client, shared["colleague"], shared["mailbox"])
        assert row["has_unread_im"] is True

        [row] = self._list(api_client, shared["author"], shared["mailbox"])
        assert row["has_unread_im"] is False

    def test_reading_clears_only_for_the_reader(self, api_client, shared):
        """One colleague reading the comment leaves it unread for the others."""
        event = _post_comment(api_client, shared["author"], shared["thread"])

        api_client.force_authenticate(user=shared["colleague"])
        response = api_client.patch(_read_url(shared["thread"].id, event.id))
        assert response.status_code == status.HTTP_204_NO_CONTENT

        [row] = self._list(api_client, shared["colleague"], shared["mailbox"])
        assert row["has_unread_im"] is False
        [row] = self._list(api_client, shared["viewer"], shared["other_mailbox"])
        assert row["has_unread_im"] is True

    def test_filter(self, api_client, shared):
        """``has_unread_im=1`` keeps only threads with an unread comment for the user."""
        _post_comment(api_client, shared["author"], shared["thread"])
        quiet_thread = factories.ThreadFactory()
        factories.ThreadAccessFactory(
            mailbox=shared["mailbox"],
            thread=quiet_thread,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )

        rows = self._list(
            api_client, shared["colleague"], shared["mailbox"], has_unread_im="1"
        )
        assert [r["id"] for r in rows] == [str(shared["thread"].id)]

        rows = self._list(
            api_client, shared["colleague"], shared["mailbox"], has_unread_im="0"
        )
        assert [r["id"] for r in rows] == [str(quiet_thread.id)]

        assert not self._list(
            api_client, shared["author"], shared["mailbox"], has_unread_im="1"
        )

    def test_stats(self, api_client, shared):
        """The stats endpoint counts threads with unread comments for the user."""
        _post_comment(api_client, shared["author"], shared["thread"])

        api_client.force_authenticate(user=shared["colleague"])
        response = api_client.get(
            reverse("threads-stats"),
            {"mailbox_id": str(shared["mailbox"].id), "stats_fields": "has_unread_im"},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.data["has_unread_im"] == 1

    def test_stats_rejects_unread_variant(self, api_client, shared):
        """``has_unread_im_unread`` is meaningless and refused like the mention one."""
        api_client.force_authenticate(user=shared["colleague"])
        response = api_client.get(
            reverse("threads-stats"),
            {
                "mailbox_id": str(shared["mailbox"].id),
                "stats_fields": "has_unread_im_unread",
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestThreadEventRead:
    """PATCH /threads/{thread_id}/events/{id}/read/ and the per-event flag."""

    def test_event_flag(self, api_client, shared):
        """Each event tells the requesting user whether they have seen it."""
        _post_comment(api_client, shared["author"], shared["thread"])

        api_client.force_authenticate(user=shared["colleague"])
        response = api_client.get(_events_url(shared["thread"].id))
        assert [e["has_unread_im"] for e in response.data] == [True]

        api_client.force_authenticate(user=shared["author"])
        response = api_client.get(_events_url(shared["thread"].id))
        assert [e["has_unread_im"] for e in response.data] == [False]

    def test_read_marks_mention_and_im(self, api_client, shared):
        """One call acknowledges both the mention and the unread comment."""
        colleague = shared["colleague"]
        event = _post_comment(
            api_client,
            shared["author"],
            shared["thread"],
            content="Hey @[Colleague]",
            mentions=[{"id": str(colleague.id), "name": "Colleague"}],
        )

        api_client.force_authenticate(user=colleague)
        response = api_client.patch(_read_url(shared["thread"].id, event.id))
        assert response.status_code == status.HTTP_204_NO_CONTENT

        assert not models.UserEvent.objects.filter(
            thread_event=event, user=colleague, read_at__isnull=True
        ).exists()
        # The other reader is untouched.
        assert models.UserEvent.objects.filter(
            thread_event=event, user=shared["viewer"], read_at__isnull=True
        ).exists()

    def test_read_is_idempotent(self, api_client, shared):
        """A second call keeps the first read timestamp."""
        event = _post_comment(api_client, shared["author"], shared["thread"])

        api_client.force_authenticate(user=shared["viewer"])
        api_client.patch(_read_url(shared["thread"].id, event.id))
        first = models.UserEvent.objects.get(
            thread_event=event, user=shared["viewer"]
        ).read_at
        response = api_client.patch(_read_url(shared["thread"].id, event.id))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert (
            models.UserEvent.objects.get(
                thread_event=event, user=shared["viewer"]
            ).read_at
            == first
        )

    def test_read_without_thread_access_forbidden(self, api_client, shared):
        """A user who cannot read the thread cannot touch its events."""
        event = _post_comment(api_client, shared["author"], shared["thread"])

        api_client.force_authenticate(user=shared["outsider"])
        response = api_client.patch(_read_url(shared["thread"].id, event.id))
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_read_unauthenticated(self, api_client, shared):
        """Anonymous requests are rejected."""
        event = factories.ThreadEventFactory(thread=shared["thread"], author=None)
        response = api_client.patch(_read_url(shared["thread"].id, event.id))
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )
