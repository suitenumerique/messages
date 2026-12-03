"""Tests for the refused recipients action in AdminMailDomainViewSet."""
# pylint: disable=redefined-outer-name, unused-argument

from unittest import mock

from django.urls import reverse

import pytest
from rest_framework import status

from core import factories
from core.enums import MailDomainAccessRoleChoices
from core.services import refused_recipients
from core.services.refused_recipients import record_refused_recipients

pytestmark = pytest.mark.django_db


@pytest.fixture
def domain():
    """The domain administered in these tests."""
    return factories.MailDomainFactory(name="example.com")


@pytest.fixture
def admin(domain):
    """An admin of ``domain``."""
    user = factories.UserFactory()
    factories.MailDomainAccessFactory(
        user=user, maildomain=domain, role=MailDomainAccessRoleChoices.ADMIN
    )
    return user


def _url(domain):
    return reverse(
        "admin-maildomains-refused-recipients", kwargs={"maildomain_pk": domain.pk}
    )


@pytest.mark.redis
def test_an_admin_lists_the_refused_recipients(
    api_client, admin, domain, redis_cache, settings
):
    """The list comes with the limits it was kept under."""
    settings.MESSAGES_REFUSED_RECIPIENTS_RETENTION_DAYS = 30
    settings.MESSAGES_REFUSED_RECIPIENTS_MAX_PER_DOMAIN = 1000
    with mock.patch.object(refused_recipients, "_now", return_value=1_800_000_000):
        record_refused_recipients(
            ["old@example.com"],
            {"sender": "alice@sender.example", "client_address": "192.0.2.1"},
        )
        api_client.force_authenticate(user=admin)

        response = api_client.get(_url(domain))

    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert {k: v for k, v in data.items() if k != "results"} == {
        "enabled": True,
        "retention_days": 30,
        "max_entries": 1000,
    }
    (entry,) = data["results"]
    assert entry["address"] == "old@example.com"
    assert entry["count"] == 1
    assert entry["first_seen"] == "2027-01-15"
    assert entry["last_seen"] == 1_800_000_000
    assert entry["last_sender"] == "alice@sender.example"
    assert entry["last_ip"] == "192.0.2.1"


def test_without_redis_the_list_is_empty_and_says_so(api_client, admin, domain):
    """The test settings use a LocMem cache."""
    api_client.force_authenticate(user=admin)

    response = api_client.get(_url(domain))

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["enabled"] is False
    assert response.json()["results"] == []


@pytest.mark.redis
def test_a_superuser_lists_any_domain(api_client, domain, redis_cache):
    """Without an access of their own on the domain."""
    record_refused_recipients(["old@example.com"])
    api_client.force_authenticate(user=factories.UserFactory(is_superuser=True))

    response = api_client.get(_url(domain))

    assert response.status_code == status.HTTP_200_OK
    assert [e["address"] for e in response.json()["results"]] == ["old@example.com"]


@pytest.mark.parametrize("role", [None, MailDomainAccessRoleChoices.ADMIN])
def test_a_user_who_does_not_administer_the_domain_is_refused(api_client, domain, role):
    """With no access at all, or as the admin of another domain."""
    user = factories.UserFactory()
    if role:
        factories.MailDomainAccessFactory(
            user=user, maildomain=factories.MailDomainFactory(), role=role
        )
    api_client.force_authenticate(user=user)

    response = api_client.get(_url(domain))

    assert response.status_code in (
        status.HTTP_403_FORBIDDEN,
        status.HTTP_404_NOT_FOUND,
    )


def test_an_anonymous_user_is_refused(api_client, domain):
    """Not authenticated, not listed."""
    response = api_client.get(_url(domain))

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
