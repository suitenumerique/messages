"""Tests for the SiteConfiguration model."""

from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.contrib.sites.models import Site
from django.core.exceptions import ValidationError

import pytest

from core import models

pytestmark = pytest.mark.django_db


def build_configuration(**kwargs):
    """Build a site configuration bound to the current site."""
    return models.SiteConfiguration(
        site=Site.objects.get(pk=settings.SITE_ID), **kwargs
    )


def test_models_site_configuration_defaults():
    """A fresh configuration has no service message."""
    configuration = build_configuration()
    configuration.save()

    assert configuration.service_message_enabled is False
    assert configuration.service_message_variant == "brand"
    assert configuration.service_message_dismissible is True
    assert configuration.service_message_revision is not None
    assert configuration.get_service_message() is None


def test_models_site_configuration_one_per_site():
    """A site holds a single configuration."""
    build_configuration().save()

    with pytest.raises(ValidationError, match="site"):
        build_configuration().save()


@pytest.mark.parametrize(
    "service_message",
    [
        {"xx-xx": "Unknown language"},
        {"en-us": 42},
        ["en-us", "Not an object"],
    ],
)
def test_models_site_configuration_invalid_translations(service_message):
    """Translations must map configured language codes to text."""
    with pytest.raises(ValidationError) as excinfo:
        build_configuration(service_message=service_message).save()

    assert "service_message" in excinfo.value.message_dict


@pytest.mark.parametrize("service_message", [{}, {"en-us": "  "}])
def test_models_site_configuration_enabled_requires_message(service_message):
    """An enabled service message must have some text to display."""
    with pytest.raises(ValidationError) as excinfo:
        build_configuration(
            service_message_enabled=True, service_message=service_message
        ).save()

    assert excinfo.value.message_dict == {
        "service_message": ["A message is required to enable it."]
    }


def test_models_site_configuration_link_requires_label():
    """A link needs a label as the banner renders it as a button."""
    with pytest.raises(ValidationError) as excinfo:
        build_configuration(
            service_message_link_url="https://status.example.com"
        ).save()

    assert excinfo.value.message_dict == {
        "service_message_link_label": ["A label is required for the link."]
    }


def test_models_site_configuration_get_service_message():
    """The service message keeps non-blank translations only."""
    configuration = build_configuration(
        service_message_enabled=True,
        service_message_variant="warning",
        service_message={"en-us": " Maintenance tonight ", "fr-fr": ""},
        service_message_link_url="https://status.example.com",
        service_message_link_label={"en-us": "Status", "fr-fr": "Statut"},
    )
    configuration.save()

    assert configuration.get_service_message() == {
        "id": str(configuration.service_message_revision),
        "variant": "warning",
        "message": {"en-us": "Maintenance tonight"},
        "is_dismissible": True,
        "link": {
            "url": "https://status.example.com",
            "label": {"en-us": "Status", "fr-fr": "Statut"},
        },
    }


def test_models_site_configuration_get_service_message_without_link():
    """The link is omitted when no URL is configured."""
    configuration = build_configuration(
        service_message_enabled=True,
        service_message={"fr-fr": "Maintenance ce soir"},
        service_message_dismissible=False,
    )
    configuration.save()

    assert configuration.get_service_message() == {
        "id": str(configuration.service_message_revision),
        "variant": "brand",
        "message": {"fr-fr": "Maintenance ce soir"},
        "is_dismissible": False,
    }


START = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
END = START + timedelta(hours=2)


@pytest.mark.parametrize("ends_at", [START, START - timedelta(minutes=1)])
def test_models_site_configuration_end_after_start(ends_at):
    """The service message must end after it starts."""
    with pytest.raises(ValidationError) as excinfo:
        build_configuration(
            service_message_starts_at=START, service_message_ends_at=ends_at
        ).save()

    assert excinfo.value.message_dict == {
        "service_message_ends_at": ["The end must be after the start."]
    }


def test_models_site_configuration_get_service_message_scheduled():
    """A scheduled service message is returned with its dates until it ends,
    including before its start so that open pages display it on time."""
    configuration = build_configuration(
        service_message_enabled=True,
        service_message={"en-us": "Maintenance tonight"},
        service_message_starts_at=START,
        service_message_ends_at=END,
    )
    configuration.save()

    for now in (START - timedelta(days=1), START, END - timedelta(seconds=1)):
        assert configuration.get_service_message(now=now) == {
            "id": str(configuration.service_message_revision),
            "variant": "brand",
            "message": {"en-us": "Maintenance tonight"},
            "is_dismissible": True,
            "starts_at": START,
            "ends_at": END,
        }
    assert configuration.get_service_message(now=END) is None
    assert configuration.get_service_message(now=END + timedelta(days=1)) is None


@pytest.fixture(name="published_configuration")
def fixture_published_configuration():
    """A saved configuration with an enabled service message."""
    configuration = build_configuration(
        service_message_enabled=True,
        service_message={"en-us": "Maintenance tonight"},
        service_message_starts_at=START,
        service_message_ends_at=END,
    )
    configuration.save()
    return configuration


@pytest.mark.parametrize(
    "changes",
    [
        {"service_message": {"en-us": "Maintenance tonight, until 11pm"}},
        {"service_message_variant": "error"},
        {
            "service_message_link_url": "https://status.example.com",
            "service_message_link_label": {"en-us": "Status"},
        },
        {
            "service_message_starts_at": START + timedelta(days=7),
            "service_message_ends_at": END + timedelta(days=7),
        },
        {"service_message_starts_at": None},
    ],
)
def test_models_site_configuration_revision_renewed(published_configuration, changes):
    """Changing the service message renews its revision, so that it is
    displayed again to the users who closed it."""
    revision = published_configuration.service_message_revision

    for field, value in changes.items():
        setattr(published_configuration, field, value)
    published_configuration.save()

    published_configuration.refresh_from_db()
    assert published_configuration.service_message_revision != revision


def test_models_site_configuration_revision_renewed_when_enabled_again(
    published_configuration,
):
    """Enabling the service message again publishes a new revision, e.g. for
    a maintenance happening again with the same text."""
    published_configuration.service_message_enabled = False
    published_configuration.save()
    revision = published_configuration.service_message_revision

    published_configuration.service_message_enabled = True
    published_configuration.save()

    assert published_configuration.service_message_revision != revision


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"service_message_ends_at": END + timedelta(hours=1)},
        {"service_message_ends_at": None},
        {"service_message_dismissible": False},
    ],
)
def test_models_site_configuration_revision_kept(published_configuration, changes):
    """Extending the service message or changing whether it can be closed
    keeps its revision: users who closed it do not see it again."""
    revision = published_configuration.service_message_revision

    for field, value in changes.items():
        setattr(published_configuration, field, value)
    published_configuration.save()

    published_configuration.refresh_from_db()
    assert published_configuration.service_message_revision == revision
