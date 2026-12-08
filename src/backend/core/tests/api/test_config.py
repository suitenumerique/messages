"""
Test config API endpoints in the messages core app.
"""

from datetime import UTC, datetime

from django.conf import settings
from django.contrib.sites.models import Site
from django.test import override_settings
from django.utils import timezone

import pytest
from rest_framework.status import (
    HTTP_200_OK,
)
from rest_framework.test import APIClient

from core import factories, models

pytestmark = pytest.mark.django_db


@override_settings(
    LANGUAGES=[["en-us", "English"], ["fr-fr", "French"], ["de-de", "German"]],
    LANGUAGE_CODE="en-us",
    AI_API_KEY=None,
    AI_BASE_URL=None,
    AI_MODEL=None,
    FEATURE_AI_SUMMARY=False,
    FEATURE_AI_AUTOLABELS=False,
    FEATURE_MAILBOX_ADMIN_CHANNELS=[],
    FEATURE_MAILDOMAIN_CREATE=True,
    FEATURE_MAILDOMAIN_MANAGE_ACCESSES=True,
    FEATURE_THREAD_SPLIT=True,
    FEATURE_THREAD_SNIPPET=True,
    FEATURE_MAILDOMAIN_MANAGE_TOTP=False,
    DRIVE_CONFIG={"base_url": None, "app_name": "Drive"},
    MAX_OUTGOING_ATTACHMENT_SIZE=20971520,  # 20MB
    MAX_OUTGOING_BODY_SIZE=5242880,  # 5MB
    MAX_RECIPIENTS_PER_MESSAGE=42,
    MAX_TEMPLATE_IMAGE_SIZE=2097152,  # 2MB
    IMAGE_PROXY_ENABLED=False,
    MESSAGE_TRUSTED_LINK_DOMAINS=[],
    MESSAGES_MANUAL_RETRY_MAX_AGE=86400,  # 1 day in seconds
    TRASHBIN_CUTOFF_DAYS=30,
    FRONTEND_SILENT_LOGIN_ENABLED=True,
    RELEASE="1.2.3",
    PUSH_ENABLED=False,
    PUSH_VAPID_PRIVATE_KEY=None,
    PUSH_VAPID_PUBLIC_KEY=None,
    FRONTEND_THEME_CONFIG=None,
    FEATURE_CLIENTBRIDGE=False,
)
@pytest.mark.parametrize("is_authenticated", [False, True])
def test_api_config(is_authenticated):
    """Anonymous users should be allowed to get the configuration."""
    client = APIClient()

    if is_authenticated:
        user = factories.UserFactory()
        client.force_login(user)

    response = client.get("/api/v1.0/config/")
    assert response.status_code == HTTP_200_OK
    assert response.json() == {
        "ENVIRONMENT": "test",
        "RELEASE": "1.2.3",
        "LANGUAGES": [["en-us", "English"], ["fr-fr", "French"], ["de-de", "German"]],
        "LANGUAGE_CODE": "en-us",
        "AI_ENABLED": False,
        "FEATURE_AI_SUMMARY": False,
        "FEATURE_AI_AUTOLABELS": False,
        "FEATURE_MAILBOX_ADMIN_CHANNELS": [],
        "FEATURE_MAILDOMAIN_CREATE": True,
        "FEATURE_MAILDOMAIN_MANAGE_ACCESSES": True,
        "FEATURE_THREAD_SPLIT": True,
        "FEATURE_THREAD_SNIPPET": True,
        "FEATURE_MAILDOMAIN_MANAGE_TOTP": False,
        "SCHEMA_CUSTOM_ATTRIBUTES_USER": {},
        "SCHEMA_CUSTOM_ATTRIBUTES_MAILDOMAIN": {},
        "MAX_OUTGOING_ATTACHMENT_SIZE": 20971520,
        "MAX_RECIPIENTS_PER_MESSAGE": 42,
        "MAX_TEMPLATE_IMAGE_SIZE": 2097152,
        "IMAGE_PROXY_ENABLED": False,
        "MESSAGE_TRUSTED_LINK_DOMAINS": [],
        "MESSAGES_MANUAL_RETRY_MAX_AGE": 86400,
        "TRASHBIN_CUTOFF_DAYS": 30,
        "FRONTEND_SILENT_LOGIN_ENABLED": True,
        "PUSH_ENABLED": False,
    }
    # Optional settings left unconfigured must be omitted, not null nor
    # defaulted: the frontend falls back on its deprecated NEXT_PUBLIC_*
    # variables when a key is absent, so sending a backend default here
    # would silently override them.
    assert "SENTRY_DSN" not in response.json()
    assert "DRIVE" not in response.json()
    assert "FRONTEND_THEME_CONFIG" not in response.json()
    assert "FRONTEND_FORCED_DEFAULT_LANGUAGE" not in response.json()
    assert "FRONTEND_MULTIPART_UPLOAD_CHUNK_SIZE_MB" not in response.json()
    assert "FRONTEND_HELP_CENTER_URL" not in response.json()
    assert "FRONTEND_FEEDBACK_WIDGET_CONFIG" not in response.json()
    assert "FRONTEND_LAGAUFRE_WIDGET_CONFIG" not in response.json()
    assert "MOBILE_OTA_MANIFEST_URL" not in response.json()
    assert "PUSH_VAPID_PUBLIC_KEY" not in response.json()
    assert "PUSH_VAPID_PRIVATE_KEY" not in response.json()
    assert "SERVICE_MESSAGE" not in response.json()


@override_settings(
    DRIVE_CONFIG={
        "base_url": "http://localhost:8902",
        "sdk_url": "/sdk",
        "api_url": "/api/v1.0",
        "file_url": "/explorer/items/files",
        "preview_url": "/media/preview/item",
        "app_name": "Drive App",
    }
)
def test_api_config_with_external_services():
    """If Drive external service is configured, it should be included in the configuration."""
    client = APIClient()

    response = client.get("/api/v1.0/config/")
    assert response.status_code == HTTP_200_OK
    assert response.json().get("DRIVE") == {
        "sdk_url": "http://localhost:8902/sdk",
        "api_url": "http://localhost:8902/api/v1.0",
        "file_url": "http://localhost:8902/explorer/items/files",
        "preview_url": "http://localhost:8902/media/preview/item",
        "app_name": "Drive App",
    }


@override_settings(
    SENTRY_DSN="https://public@sentry.example.com/1",
    FRONTEND_THEME_CONFIG={"theme": "dsfr", "terms_of_service_url": "https://tos"},
    FRONTEND_FORCED_DEFAULT_LANGUAGE=False,
    FRONTEND_MULTIPART_UPLOAD_CHUNK_SIZE_MB=50,
    FRONTEND_HELP_CENTER_URL="https://help.example.com",
    FRONTEND_FEEDBACK_WIDGET_CONFIG={
        "api_url": "https://feedback.example.com",
        "path": "https://feedback.example.com/static/",
        "channel": "support",
        "home_channel": "home",
    },
    FRONTEND_LAGAUFRE_WIDGET_CONFIG={
        "api_url": "https://lagaufre.example.com",
        "path": "https://lagaufre.example.com/static/",
    },
    MOBILE_OTA_MANIFEST_URL="https://static.example.com/ota/channels/prod/manifest.json",
)
def test_api_config_frontend_settings():
    """Frontend settings configured on the backend should be exposed as-is."""
    response = APIClient().get("/api/v1.0/config/")
    assert response.status_code == HTTP_200_OK
    config = response.json()
    assert config["SENTRY_DSN"] == "https://public@sentry.example.com/1"
    assert config["FRONTEND_THEME_CONFIG"] == {
        "theme": "dsfr",
        "terms_of_service_url": "https://tos",
    }
    # An explicit False must be sent: the backend value takes precedence
    # over the frontend fallbacks, even when it equals their default.
    assert config["FRONTEND_FORCED_DEFAULT_LANGUAGE"] is False
    assert config["FRONTEND_MULTIPART_UPLOAD_CHUNK_SIZE_MB"] == 50
    assert config["FRONTEND_HELP_CENTER_URL"] == "https://help.example.com"
    assert config["FRONTEND_FEEDBACK_WIDGET_CONFIG"]["channel"] == "support"
    assert config["FRONTEND_LAGAUFRE_WIDGET_CONFIG"]["api_url"] == (
        "https://lagaufre.example.com"
    )
    assert config["MOBILE_OTA_MANIFEST_URL"] == (
        "https://static.example.com/ota/channels/prod/manifest.json"
    )


@override_settings(MESSAGE_TRUSTED_LINK_DOMAINS=["gouv.fr", "*.example.com"])
def test_api_config_trusted_link_domains():
    """The trusted-link-domains allowlist should be exposed to the frontend."""
    response = APIClient().get("/api/v1.0/config/")
    assert response.status_code == HTTP_200_OK
    assert response.json()["MESSAGE_TRUSTED_LINK_DOMAINS"] == [
        "gouv.fr",
        "*.example.com",
    ]


@override_settings(
    FEATURE_MAILDOMAIN_MANAGE_TOTP=True,
    KEYCLOAK_TOTP_ROLE_ID=None,
    IDENTITY_PROVIDER="keycloak",
)
def test_api_config_totp_flag_is_effective_not_raw():
    """Frontend must not see TOTP enabled when the backend can't enforce it.

    The raw ``FEATURE_MAILDOMAIN_MANAGE_TOTP`` flag is True here, but a
    missing role id means the backend cannot actually carry out toggles —
    so the config endpoint must report False.
    """
    response = APIClient().get("/api/v1.0/config/")
    assert response.status_code == HTTP_200_OK
    assert response.json()["FEATURE_MAILDOMAIN_MANAGE_TOTP"] is False


def test_api_config_service_message_disabled():
    """A disabled service message should be omitted."""
    models.SiteConfiguration.objects.create(
        site=Site.objects.get(pk=settings.SITE_ID),
        service_message={"en-us": "Maintenance tonight"},
    )

    response = APIClient().get("/api/v1.0/config/")
    assert response.status_code == HTTP_200_OK
    assert "SERVICE_MESSAGE" not in response.json()


@pytest.mark.parametrize("is_authenticated", [False, True])
def test_api_config_service_message(is_authenticated):
    """An enabled service message should be exposed to every user."""
    client = APIClient()
    if is_authenticated:
        client.force_login(factories.UserFactory())

    configuration = models.SiteConfiguration.objects.create(
        site=Site.objects.get(pk=settings.SITE_ID),
        service_message_enabled=True,
        service_message_variant="error",
        service_message={"en-us": "Incoming emails are delayed", "fr-fr": ""},
        service_message_link_url="https://status.example.com",
        service_message_link_label={"en-us": "Status page"},
    )

    response = client.get("/api/v1.0/config/")
    assert response.status_code == HTTP_200_OK
    assert response.json()["SERVICE_MESSAGE"] == {
        "id": str(configuration.service_message_revision),
        "variant": "error",
        "message": {"en-us": "Incoming emails are delayed"},
        "is_dismissible": True,
        "link": {
            "url": "https://status.example.com",
            "label": {"en-us": "Status page"},
        },
    }


def test_api_config_service_message_scheduled():
    """An upcoming service message should be exposed with its dates, for the
    frontend to display it within them."""
    configuration = models.SiteConfiguration.objects.create(
        site=Site.objects.get(pk=settings.SITE_ID),
        service_message_enabled=True,
        service_message={"en-us": "Maintenance tonight"},
        service_message_dismissible=False,
        service_message_starts_at=datetime(2100, 1, 1, 20, 0, tzinfo=UTC),
        service_message_ends_at=datetime(2100, 1, 1, 22, 0, tzinfo=UTC),
    )

    response = APIClient().get("/api/v1.0/config/")
    assert response.status_code == HTTP_200_OK
    assert response.json()["SERVICE_MESSAGE"] == {
        "id": str(configuration.service_message_revision),
        "variant": "brand",
        "message": {"en-us": "Maintenance tonight"},
        "is_dismissible": False,
        "starts_at": "2100-01-01T20:00:00Z",
        "ends_at": "2100-01-01T22:00:00Z",
    }


def test_api_config_service_message_ended():
    """A service message whose end has passed should be omitted."""
    models.SiteConfiguration.objects.create(
        site=Site.objects.get(pk=settings.SITE_ID),
        service_message_enabled=True,
        service_message={"en-us": "Maintenance tonight"},
        service_message_ends_at=timezone.now(),
    )

    response = APIClient().get("/api/v1.0/config/")
    assert response.status_code == HTTP_200_OK
    assert "SERVICE_MESSAGE" not in response.json()
