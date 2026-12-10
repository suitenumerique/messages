"""Tests for MTA API endpoints."""

# pylint: disable=too-many-positional-arguments,too-many-lines

import datetime
import hashlib
import json
import logging
from unittest.mock import ANY, patch

from django.conf import settings
from django.core.signals import request_finished
from django.db import close_old_connections
from django.test import override_settings

import jwt
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from core import enums, factories, models
from core.api.viewsets.inbound import mta as mta_views
from core.api.viewsets.inbound.mta import (
    ENVELOPED_CONTENT_TYPE,
    _received_header,
    _split_enveloped_body,
)
from core.mda.inbound import DeliveryUnavailable
from core.services.refused_recipients import list_refused_recipients

# The view's trace header carries the time of ingest, so the tests that compare
# stored bytes exactly run with it replaced by this line. ``TestReceivedHeader``
# covers the real one.
TRACE = b"Received: from test-trace;\r\n\tThu, 01 Jan 2026 00:00:00 +0000\r\n"


@pytest.fixture(autouse=True)
def fixture_fixed_trace():
    """Make the view prepend ``TRACE`` instead of a header with today's date."""
    with patch(
        "core.api.viewsets.inbound.mta._received_header",
        return_value=TRACE.decode(),
    ):
        yield


class TestReceivedHeader:
    """The ``Received`` header written for the hop into our MTA."""

    NOW = datetime.datetime(2026, 11, 11, 15, 4, 5, tzinfo=datetime.timezone.utc)
    DATE = "Wed, 11 Nov 2026 15:04:05 +0000"

    def test_a_session_in_clear(self):
        """ESMTP, no ``tls`` clause: how a reader knows it was not encrypted."""
        header = _received_header(
            {
                "client_helo": "mx.sender.example",
                "client_address": "203.0.113.9",
                "client_hostname": None,
                "protocol": "ESMTP",
                "tls_version": None,
                "tls_cipher": None,
                "server_name": "mx1.ours.example",
                "mta_session": "9bf92de8",
            },
            self.NOW,
        )
        assert header == (
            "Received: from mx.sender.example ([203.0.113.9])\r\n"
            "\tby mx1.ours.example with ESMTP id 9bf92de8;\r\n"
            f"\t{self.DATE}\r\n"
        )

    def test_an_encrypted_session_names_its_cipher_and_version(self):
        """ESMTPS, the ``tls`` clause, and the version in a comment."""
        header = _received_header(
            {
                "client_helo": "mx.sender.example",
                "client_address": "2001:db8::9",
                "protocol": "ESMTPS",
                "tls_version": "TLSv1.3",
                "tls_cipher": "TLS_AES_256_GCM_SHA384",
                "server_name": "mx1.ours.example",
                "mta_session": "9bf92de8",
            },
            self.NOW,
        )
        assert header == (
            "Received: from mx.sender.example ([IPv6:2001:db8::9])\r\n"
            "\tby mx1.ours.example with ESMTPS id 9bf92de8"
            " tls TLS_AES_256_GCM_SHA384 (TLSv1.3);\r\n"
            f"\t{self.DATE}\r\n"
        )

    def test_an_old_tls_version_is_visible_as_such(self):
        """Encrypted, with a version a reader can judge."""
        header = _received_header(
            {
                "client_helo": "old.sender.example",
                "client_address": "203.0.113.9",
                "protocol": "ESMTPS",
                "tls_version": "TLSv1",
                "tls_cipher": "ECDHE-RSA-AES256-SHA",
            },
            self.NOW,
        )
        assert "with ESMTPS tls ECDHE-RSA-AES256-SHA (TLSv1);" in header

    def test_the_reverse_name_is_shown_when_the_mta_has_one(self):
        """The Postfix milter resolves it; pymta does not."""
        header = _received_header(
            {
                "client_helo": "client.helo",
                "client_hostname": "client.hostname",
                "client_address": "127.1.2.3",
            },
            self.NOW,
        )
        assert header.startswith(
            "Received: from client.helo (client.hostname [127.1.2.3]);\r\n"
        )

    @pytest.mark.parametrize(
        "metadata",
        [
            {},
            {"client_helo": "mail.example.com"},
            {"client_address": "not-an-address", "client_helo": None},
            {"client_helo": 5, "protocol": ["ESMTP"], "tls_cipher": {"a": 1}},
        ],
    )
    def test_missing_or_malformed_fields_are_left_out(self, metadata):
        """Never a KeyError, and never a field that was not checked."""
        header = _received_header(metadata, self.NOW)
        helo = metadata.get("client_helo")
        expected = helo if isinstance(helo, str) else "unknown"
        assert header == f"Received: from {expected};\r\n\t{self.DATE}\r\n"

    @pytest.mark.parametrize(
        "field",
        [
            "client_helo",
            "client_hostname",
            "client_address",
            "protocol",
            "tls_version",
            "tls_cipher",
            "server_name",
            "mta_session",
        ],
    )
    @pytest.mark.parametrize(
        "value",
        [
            "x\r\nX-Injected: 1",
            "x\nFrom: ceo@ours.example",
            "x; Mon, 1 Jan 1990 00:00:00 +0000",
            "x) by forged (y",
            "x\x00y",
            "x\ty",
            "a" * 5000,
        ],
    )
    def test_no_field_can_add_a_line_or_restructure_the_header(self, field, value):
        """Every field is checked here, whatever the calling MTA validated."""
        metadata = {
            "client_helo": "mx.sender.example",
            "client_address": "203.0.113.9",
            "protocol": "ESMTP",
            "server_name": "mx1.ours.example",
            "mta_session": "9bf92de8",
        }
        metadata[field] = value
        header = _received_header(metadata, self.NOW)

        # Three physical lines at most, each a folded continuation, and one
        # header once parsed.
        lines = header.split("\r\n")
        assert lines[-1] == "" and len(lines) <= 4
        assert all(line.startswith("\t") for line in lines[1:-1])
        assert "\n" not in header.replace("\r\n", "") and "\x00" not in header
        assert header.count(";") == 1 and header.endswith(f";\r\n\t{self.DATE}\r\n")
        assert "forged (" not in header
        assert len(header) < 1000


@pytest.fixture(name="api_client")
def fixture_api_client():
    """Return an API client."""
    return APIClient()


@pytest.fixture(name="sample_email")
def fixture_sample_email():
    """Return a sample email in RFC822 format."""
    return b"""From: sender@example.com
To: recipient@example.com
Subject: Test Email

This is a test email body.
"""


@pytest.fixture(name="html_email")
def fixture_html_email():
    """Return a sample email with HTML content."""
    return b"""From: sender@example.com
To: recipient@example.com
Subject: HTML Test Email
Content-Type: text/html; charset="UTF-8"

<html><body><h1>Test HTML Email</h1><p>This is a <b>formatted</b> email.</p></body></html>
"""


@pytest.fixture(name="multipart_email")
def fixture_multipart_email():
    """Return a multipart email with both text and HTML parts."""
    return b"""From: sender@example.com
To: recipient@example.com
Subject: Multipart Test Email
MIME-Version: 1.0
Content-Type: multipart/alternative; boundary="boundary-string"

--boundary-string
Content-Type: text/plain; charset="UTF-8"

This is the plain text version.

--boundary-string
Content-Type: text/html; charset="UTF-8"

<html><body><h1>Multipart Email</h1><p>This is the <b>HTML version</b>.</p></body></html>

--boundary-string--
"""


@pytest.fixture(name="formatted_email")
def fixture_formatted_email():
    """Return a sample email with formatted From/To addresses."""
    return b"""From: John Doe <sender@example.com>
To: Jane Smith <recipient@example.com>, Another User <user2@example.com>
Subject: Email with Formatted Addresses

Testing formatted email addresses.
"""


@pytest.fixture(name="valid_jwt_token")
def fixture_valid_jwt_token():
    """Return a valid JWT token for the sample email."""

    def _get_jwt_token(body, metadata):
        body_hash = hashlib.sha256(body).hexdigest()
        payload = {
            "body_hash": body_hash,
            "exp": datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=30),
            **metadata,
        }
        return jwt.encode(payload, settings.MDA_API_SECRET, algorithm="HS256")

    return _get_jwt_token


@pytest.fixture(name="jwt_token_without_exp")
def fixture_jwt_token_without_exp():
    """Return a valid JWT token for the sample email without exp."""

    def _get_jwt_token(body, metadata):
        body_hash = hashlib.sha256(body).hexdigest()
        payload = {
            "body_hash": body_hash,
            **metadata,
        }
        return jwt.encode(payload, settings.MDA_API_SECRET, algorithm="HS256")

    return _get_jwt_token


@pytest.mark.django_db
class TestMTAInboundEmail:
    """Test the MTA inbound email endpoint."""

    @patch("core.api.viewsets.inbound.mta.deliver_inbound_message")
    @patch("core.api.viewsets.inbound.mta.parse_email")
    @pytest.mark.django_db
    def test_valid_email_submission(
        self,
        mock_parse,
        mock_deliver,
        api_client: APIClient,
        sample_email,
        valid_jwt_token,
    ):
        """Test submitting a valid email calls the delivery service correctly."""
        parsed_email_mock = {
            "subject": "Test Email",
            "from": [{"email": "sender@example.com"}],
            "to": [],
        }
        mock_parse.return_value = parsed_email_mock
        mock_deliver.return_value = True

        mailbox = factories.MailboxFactory()
        email = f"{mailbox.local_part}@{mailbox.domain.name}"

        recipients = [email, "another@example.com"]
        token = valid_jwt_token(sample_email, {"original_recipients": recipients})

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=sample_email,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"status": "ok", "delivered": len(recipients)}

        # The MTA path bakes an authoritative Return-Path (envelope MAIL FROM;
        # "<>" for the null sender here) onto the bytes before parsing.
        mock_parse.assert_called_once_with(
            b"Return-Path: <>\r\n" + TRACE + sample_email
        )

        assert mock_deliver.call_count == len(recipients)
        # Each recipient gets the SMTP envelope (origin=mta + per-recipient
        # RCPT TO); the SMTP fields default to "" when the MTA omits them.
        for rcpt in recipients:
            mock_deliver.assert_any_call(
                rcpt,
                ANY,
                b"Return-Path: <>\r\n" + TRACE + sample_email,
                envelope={
                    "origin": "mta",
                    "mail_from": "",
                    "ip": "",
                    "helo": "",
                    "hostname": "",
                    "rcpt_to": rcpt,
                },
                raise_unavailable=True,
            )

        first_call_args = mock_deliver.call_args_list[0][0]
        second_call_args = mock_deliver.call_args_list[1][0]
        assert first_call_args[1]["subject"] == "Test Email"
        assert second_call_args[1]["subject"] == "Test Email"

    @patch("core.mda.inbound.process_inbound_message_task.delay")
    def test_multi_recipient_delivery_shares_one_blob(
        self, _mock_delay, api_client, valid_jwt_token
    ):
        """One body delivered to N recipients dedups to a single blob — E2E
        through the MTA endpoint.

        The endpoint fans one ``deliver`` (N ``original_recipients``, one body)
        out to N ``InboundMessage`` rows; blob-at-ingest dedups the identical
        bytes by content hash to ONE blob, while each row keeps its own
        per-recipient RCPT envelope. Nothing duplicated, nothing in plaintext.
        """
        mailboxes = [factories.MailboxFactory() for _ in range(3)]
        recipients = [f"{m.local_part}@{m.domain.name}" for m in mailboxes]
        raw = b"From: sender@example.com\r\nSubject: shared\r\n\r\nbody"
        token = valid_jwt_token(raw, {"original_recipients": recipients})

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=raw,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_200_OK
        rows = list(models.InboundMessage.objects.all())
        assert len(rows) == 3
        assert len({r.blob_id for r in rows}) == 1  # one shared blob
        assert {r.envelope["rcpt_to"] for r in rows} == set(recipients)

    @patch("core.mda.inbound.process_inbound_message_task.delay")
    def test_one_mailbox_named_in_two_spellings_gets_one_delivery(
        self, _mock_delay, api_client, valid_jwt_token
    ):
        """``Bob@`` and ``bob@`` are one mailbox, so one delivery.

        The MTA compares recipients as sent and forwards both. The message
        here has no Message-ID: nothing later would recognise the second
        delivery as a duplicate.
        """
        mailbox = factories.MailboxFactory(local_part="bob")
        other = factories.MailboxFactory()
        domain = mailbox.domain.name
        recipients = [
            f"bob@{domain}",
            f"Bob@{domain.upper()}",
            f"{other.local_part}@{other.domain.name}",
            f"BOB@{domain}",
        ]
        raw = b"From: sender@example.com\r\nSubject: no message id\r\n\r\nbody"
        token = valid_jwt_token(raw, {"original_recipients": recipients})

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=raw,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"status": "ok", "delivered": 2}
        rows = models.InboundMessage.objects.all()
        # In the spelling given first.
        assert sorted(r.envelope["rcpt_to"] for r in rows) == sorted(
            [recipients[0], recipients[2]]
        )

    @patch("core.api.viewsets.inbound.mta.deliver_inbound_message")
    @patch("core.api.viewsets.inbound.mta.parse_email")
    def test_forged_return_path_stripped_and_rewritten(
        self, mock_parse, mock_deliver, api_client, valid_jwt_token
    ):
        """A sender-supplied Return-Path is stripped and replaced with our
        authoritative one (the real envelope MAIL FROM) at ingest."""
        mock_parse.return_value = {"subject": "t"}
        mock_deliver.return_value = True
        forged = (
            b"Return-Path: <evil@attacker.test>\r\n"
            b"From: s@example.com\r\nSubject: t\r\n\r\nbody"
        )
        token = valid_jwt_token(
            forged,
            {
                "original_recipients": ["rcpt@example.com"],
                "sender": "real@example.com",
            },
        )

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=forged,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_200_OK
        baked = mock_parse.call_args[0][0]
        # Our authoritative Return-Path is first; the forged one is gone.
        assert baked.startswith(b"Return-Path: <real@example.com>\r\n")
        assert b"evil@attacker.test" not in baked
        # The MAIL FROM also reaches the envelope for the pipeline.
        assert mock_deliver.call_args[1]["envelope"]["mail_from"] == "real@example.com"

    @patch("core.api.viewsets.inbound.mta.deliver_inbound_message")
    @patch("core.api.viewsets.inbound.mta.parse_email")
    def test_return_path_of_a_long_sender_keeps_its_brackets(
        self, mock_parse, mock_deliver, api_client, valid_jwt_token
    ):
        """The MTA accepts senders longer than the header is allowed to be:
        the address is cut, not the bracket that closes it."""
        mock_parse.return_value = {"subject": "t"}
        mock_deliver.return_value = True
        sender = "bounce+" + "x" * 300 + "@example.com"
        body = b"From: s@example.com\r\nSubject: t\r\n\r\nbody"
        token = valid_jwt_token(
            body, {"original_recipients": ["rcpt@example.com"], "sender": sender}
        )

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=body,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_200_OK
        first_line = mock_parse.call_args[0][0].split(b"\r\n", 1)[0]
        assert first_line == b"Return-Path: <" + sender[:254].encode() + b">"

    @patch("core.api.viewsets.inbound.mta.deliver_inbound_message")
    @patch("core.api.viewsets.inbound.mta.parse_email")
    def test_partial_client_metadata_is_no_error(
        self, mock_parse, mock_deliver, api_client, valid_jwt_token
    ):
        """Regression: ``client_helo`` present but ``client_hostname`` /
        ``client_address`` absent must not raise a KeyError. The trace is
        written from what there is (see ``TestReceivedHeader``)."""
        mock_parse.return_value = {"subject": "t"}
        mock_deliver.return_value = True
        raw = b"From: s@example.com\r\nSubject: t\r\n\r\nbody"
        token = valid_jwt_token(
            raw,
            {
                "original_recipients": ["rcpt@example.com"],
                "sender": "real@example.com",
                "client_helo": "mail.example.com",
                # client_hostname / client_address deliberately omitted.
            },
        )

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=raw,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_200_OK
        baked = mock_parse.call_args[0][0]
        assert baked.startswith(b"Return-Path: <real@example.com>\r\n" + TRACE)

    @patch("core.api.viewsets.inbound.mta.deliver_inbound_message")
    @patch("core.api.viewsets.inbound.mta.parse_email")
    def test_email_parse_failure(
        self,
        mock_parse,
        mock_deliver,
        api_client: APIClient,
        sample_email,
        valid_jwt_token,
    ):
        """Test that if email parsing fails, a 400 is returned."""
        mock_parse.return_value = None

        email = "recipient@example.com"
        token = valid_jwt_token(sample_email, {"original_recipients": [email]})

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=sample_email,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {"status": "error", "detail": "Failed to parse email"}
        # The MTA path bakes an authoritative Return-Path (envelope MAIL FROM;
        # "<>" for the null sender here) onto the bytes before parsing.
        mock_parse.assert_called_once_with(
            b"Return-Path: <>\r\n" + TRACE + sample_email
        )
        mock_deliver.assert_not_called()  # Delivery should not be attempted

    @patch("core.api.viewsets.inbound.mta.deliver_inbound_message")
    @patch("core.api.viewsets.inbound.mta.parse_email")
    def test_delivery_partial_failure(
        self,
        mock_parse,
        mock_deliver,
        api_client: APIClient,
        sample_email,
        valid_jwt_token,
    ):
        """Test that if some deliveries fail, a 207 is returned."""
        parsed_email_mock = {"subject": "Test"}
        mock_parse.return_value = parsed_email_mock

        recipients = ["success@example.com", "fail@example.com"]
        # Make deliver return False for the second recipient
        mock_deliver.side_effect = [True, False]  # First succeeds, second fails

        token = valid_jwt_token(sample_email, {"original_recipients": recipients})

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=sample_email,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_207_MULTI_STATUS
        # Check the specific response structure
        expected_results = {
            "success@example.com": "Success",
            "fail@example.com": "Failed",
        }
        assert response.json() == {
            "status": "partial_success",
            "delivered": 1,
            "failed": 1,
            "results": expected_results,
        }
        # The MTA path bakes an authoritative Return-Path (envelope MAIL FROM;
        # "<>" for the null sender here) onto the bytes before parsing.
        mock_parse.assert_called_once_with(
            b"Return-Path: <>\r\n" + TRACE + sample_email
        )
        assert mock_deliver.call_count == 2  # Called for both recipients

    @patch("core.api.viewsets.inbound.mta.deliver_inbound_message")
    @patch("core.api.viewsets.inbound.mta.parse_email")
    def test_delivery_total_failure(
        self,
        mock_parse,
        mock_deliver,
        api_client: APIClient,
        sample_email,
        valid_jwt_token,
    ):
        """Test that if all deliveries fail, a 500 is returned."""
        parsed_email_mock = {"subject": "Test"}
        mock_parse.return_value = parsed_email_mock
        mock_deliver.return_value = False  # Fails for all calls

        recipients = ["fail1@example.com", "fail2@example.com"]
        token = valid_jwt_token(sample_email, {"original_recipients": recipients})

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=sample_email,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        expected_results = {
            "fail1@example.com": "Failed",
            "fail2@example.com": "Failed",
        }
        assert response.json() == {
            "status": "error",
            "detail": "Failed to deliver message to any recipient",
            "results": expected_results,
        }
        # The MTA path bakes an authoritative Return-Path (envelope MAIL FROM;
        # "<>" for the null sender here) onto the bytes before parsing.
        mock_parse.assert_called_once_with(
            b"Return-Path: <>\r\n" + TRACE + sample_email
        )
        assert mock_deliver.call_count == 2  # Called for both

    @pytest.mark.parametrize(
        "outcomes, expected_status, expected_body_status",
        [
            # An outage answers 503 without "status": "error", which is what
            # the MTA counts toward its circuit breaker.
            ([DeliveryUnavailable(), DeliveryUnavailable()], 503, "unavailable"),
            ([False, DeliveryUnavailable()], 503, "unavailable"),
            ([True, DeliveryUnavailable()], 207, "partial_success"),
        ],
    )
    @patch("core.api.viewsets.inbound.mta.deliver_inbound_message")
    def test_delivery_failed_by_an_outage(  # pylint: disable=too-many-arguments
        self,
        mock_deliver,
        api_client: APIClient,
        sample_email,
        valid_jwt_token,
        outcomes,
        expected_status,
        expected_body_status,
    ):
        """A delivery our own outage failed is told apart from the others."""
        mock_deliver.side_effect = outcomes
        recipients = ["a@example.com", "b@example.com"]
        token = valid_jwt_token(sample_email, {"original_recipients": recipients})

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=sample_email,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == expected_status
        assert response.json()["status"] == expected_body_status
        assert response.json()["results"]["b@example.com"] == "Unavailable"
        assert mock_deliver.call_args.kwargs["raise_unavailable"] is True

    def test_invalid_content_type(
        self, api_client: APIClient, sample_email, valid_jwt_token
    ):
        """Test that submitting with an incorrect content type fails (415)."""
        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=sample_email,  # Data format doesn't matter if content type rejected
            content_type="application/json",
            HTTP_AUTHORIZATION=(
                f"Bearer {valid_jwt_token(sample_email, {'original_recipients': ['recipient@example.com']})}"
            ),
        )
        # Assert 415 Unsupported Media Type due to strict check
        assert response.status_code == status.HTTP_415_UNSUPPORTED_MEDIA_TYPE

    def test_missing_auth_header(self, api_client: APIClient, sample_email):
        """Test that submitting without an authorization header fails."""
        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=sample_email,
            content_type="message/rfc822",
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_invalid_jwt_token(self, api_client: APIClient, sample_email):
        """Test that submitting with an invalid JWT token fails."""
        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=sample_email,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION="Bearer invalid_token",
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_invalid_jwt_token_without_exp(
        self, api_client: APIClient, sample_email, jwt_token_without_exp
    ):
        """Test that submitting with an invalid JWT token fails."""

        http_token = jwt_token_without_exp(
            sample_email, {"original_recipients": ["recipient@example.com"]}
        )
        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=sample_email,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {http_token}",
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_mismatched_body_hash(
        self, api_client: APIClient, sample_email, valid_jwt_token
    ):
        """Test that submitting with a JWT token whose hash doesn't match the body fails."""
        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=sample_email + b"\n one more line",
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=(
                f"Bearer {valid_jwt_token(sample_email, {'original_recipients': ['recipient@example.com']})}"
            ),
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    @override_settings(MAX_INCOMING_EMAIL_SIZE=1024)  # Set a small limit (1 KB)
    def test_incoming_email_size_limit_exceeded(
        self, api_client: APIClient, valid_jwt_token
    ):
        """Test that incoming emails exceeding the size limit are rejected."""
        # Create a large email body (2 KB) that exceeds the limit
        large_email_body = (
            b"From: sender@example.com\r\n"
            b"To: recipient@example.com\r\n"
            b"Subject: Large Email Test\r\n"
            b"\r\n" + b"x" * 2048  # Large body content
        )

        recipients = ["recipient@example.com"]
        token = valid_jwt_token(large_email_body, {"original_recipients": recipients})

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=large_email_body,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        # Should fail with 413 Request Entity Too Large
        assert response.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
        assert response.json()["status"] == "error"
        assert "exceeds maximum allowed size" in response.json()["detail"]

    @override_settings(MAX_INCOMING_EMAIL_SIZE=10240)  # Set limit to 10 KB
    def test_incoming_email_within_size_limit(
        self, api_client: APIClient, valid_jwt_token
    ):
        """Test that incoming emails within the size limit are accepted."""
        mailbox = factories.MailboxFactory()
        email = f"{mailbox.local_part}@{mailbox.domain.name}"

        # Create an email body (5 KB) that is within the limit
        email_body = (
            f"From: sender@example.com\r\n"
            f"To: {email}\r\n"
            f"Subject: Normal Email Test\r\n"
            f"\r\n"
        ).encode("utf-8") + b"x" * 5000

        recipients = [email]
        token = valid_jwt_token(email_body, {"original_recipients": recipients})

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=email_body,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        # Should succeed
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"status": "ok", "delivered": 1}


def _enveloped(envelope, message: bytes) -> bytes:
    """An enveloped deliver body: the envelope as one JSON line, then the message."""
    return json.dumps(envelope).encode() + b"\n" + message


class TestMTAEnvelopedDelivery:
    """The deliver form that carries the SMTP envelope in the body.

    The legacy form (envelope in the JWT claims) is what every other test in
    this file uses, so both stay covered.
    """

    URL = "/api/v1.0/inbound/mta/deliver/"

    def _post(self, api_client, valid_jwt_token, body, claims=None):
        return api_client.post(
            self.URL,
            data=body,
            content_type=ENVELOPED_CONTENT_TYPE,
            HTTP_AUTHORIZATION=f"Bearer {valid_jwt_token(body, claims or {})}",
        )

    @patch("core.api.viewsets.inbound.mta.deliver_inbound_message")
    @patch("core.api.viewsets.inbound.mta.parse_email")
    @pytest.mark.django_db
    def test_envelope_is_read_from_the_body(
        self, mock_parse, mock_deliver, api_client, sample_email, valid_jwt_token
    ):
        """Same outcome as the legacy form, with no envelope claim in the token."""
        mock_parse.return_value = {"subject": "Test Email", "from": [], "to": []}
        mock_deliver.return_value = True
        recipients = ["first@example.com", "second@example.com"]
        envelope = {
            "sender": "sender@example.org",
            "original_recipients": recipients,
            "client_address": "192.0.2.10",
            "client_port": "54321",
            "client_hostname": None,
            "client_helo": "mx.example.org",
            "size": str(len(sample_email)),
        }

        response = self._post(
            api_client, valid_jwt_token, _enveloped(envelope, sample_email)
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"status": "ok", "delivered": 2}
        # The message is what follows the envelope line, and nothing else.
        stored = b"Return-Path: <sender@example.org>\r\n" + TRACE + sample_email
        mock_parse.assert_called_once_with(stored)
        for rcpt in recipients:
            mock_deliver.assert_any_call(
                rcpt,
                ANY,
                stored,
                envelope={
                    "origin": "mta",
                    "mail_from": "sender@example.org",
                    "ip": "192.0.2.10",
                    "helo": "mx.example.org",
                    "hostname": "",
                    "rcpt_to": rcpt,
                },
                raise_unavailable=True,
            )

    @patch("core.api.viewsets.inbound.mta.deliver_inbound_message")
    @patch("core.api.viewsets.inbound.mta.parse_email")
    @pytest.mark.django_db
    def test_a_large_envelope_stays_out_of_the_header(
        self, mock_parse, mock_deliver, api_client, sample_email, valid_jwt_token
    ):
        """100 long recipients do not fit in a header; here the token stays small."""
        mock_parse.return_value = {"subject": "x", "from": [], "to": []}
        mock_deliver.return_value = True
        recipients = [f"{'r' * 60}{i:03d}@{'d' * 240}.example" for i in range(100)]
        body = _enveloped(
            {"sender": "s@example.org", "original_recipients": recipients},
            sample_email,
        )
        token = valid_jwt_token(body, {"mta_session": "abcdef12"})
        assert len(json.dumps(recipients)) > 8190
        assert len(token) < 500

        response = api_client.post(
            self.URL,
            data=body,
            content_type=ENVELOPED_CONTENT_TYPE,
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert mock_deliver.call_count == 100

    @patch("core.api.viewsets.inbound.mta.deliver_inbound_message")
    @patch("core.api.viewsets.inbound.mta.parse_email")
    @pytest.mark.django_db
    def test_claims_do_not_override_the_body_envelope(
        self, mock_parse, mock_deliver, api_client, sample_email, valid_jwt_token
    ):
        """In this form the claims carry no envelope; a stray one is ignored."""
        mock_parse.return_value = {"subject": "x", "from": [], "to": []}
        mock_deliver.return_value = True
        body = _enveloped({"original_recipients": ["body@example.com"]}, sample_email)

        response = self._post(
            api_client,
            valid_jwt_token,
            body,
            claims={"original_recipients": ["claim@example.com"]},
        )

        assert response.status_code == status.HTTP_200_OK
        assert [call.args[0] for call in mock_deliver.call_args_list] == [
            "body@example.com"
        ]

    @pytest.mark.parametrize(
        "body",
        [
            b"no newline at all",
            b"not json\nSubject: x\r\n\r\nbody\r\n",
            b'["a@example.com"]\nSubject: x\r\n\r\nbody\r\n',
            b'{"sender": "s@example.org"}\nSubject: x\r\n\r\nbody\r\n',
            b'{"original_recipients": "a@example.com"}\nSubject: x\r\n\r\nbody\r\n',
            b'{"original_recipients": [1, 2]}\nSubject: x\r\n\r\nbody\r\n',
        ],
    )
    @patch("core.api.viewsets.inbound.mta.deliver_inbound_message")
    def test_a_malformed_envelope_defers_instead_of_bouncing(
        self, mock_deliver, api_client, valid_jwt_token, body
    ):
        """A 5xx makes the MTA answer 451; a 400 would bounce the mail for our bug."""
        response = self._post(api_client, valid_jwt_token, body)

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        mock_deliver.assert_not_called()

    def test_the_token_is_bound_to_the_envelope(
        self, api_client, sample_email, valid_jwt_token
    ):
        """``body_hash`` covers the envelope line, so it cannot be swapped."""
        signed = _enveloped({"original_recipients": ["a@example.com"]}, sample_email)
        sent = _enveloped({"original_recipients": ["b@example.com"]}, sample_email)

        response = api_client.post(
            self.URL,
            data=sent,
            content_type=ENVELOPED_CONTENT_TYPE,
            HTTP_AUTHORIZATION=f"Bearer {valid_jwt_token(signed, {})}",
        )

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    @patch("core.api.viewsets.inbound.mta.deliver_inbound_message")
    @patch("core.api.viewsets.inbound.mta.parse_email")
    @pytest.mark.django_db
    def test_the_size_limit_counts_the_message_only(
        self, mock_parse, mock_deliver, api_client, valid_jwt_token
    ):
        """A big envelope must not push a message that fits over the limit."""
        mock_parse.return_value = {"subject": "x", "from": [], "to": []}
        mock_deliver.return_value = True
        message = b"Subject: x\r\n\r\n" + b"a" * 100 + b"\r\n"
        recipients = [f"user{i}@example.com" for i in range(50)]

        with override_settings(MAX_INCOMING_EMAIL_SIZE=len(message)):
            response = self._post(
                api_client,
                valid_jwt_token,
                _enveloped({"original_recipients": recipients}, message),
            )

        assert response.status_code == status.HTTP_200_OK


@pytest.mark.django_db
class TestMTACheckRecipients:
    """Test the MTA check recipients endpoint."""

    def test_check_recipients(self, api_client, valid_jwt_token):
        """Test checking recipients with valid JWT token."""

        # Create a recipient maildomain
        maildomain = models.MailDomain.objects.create(name="validdomain.com")
        models.Mailbox.objects.create(local_part="recipient", domain=maildomain)

        body = json.dumps(
            {
                "addresses": [
                    "recipient@validdomain.com",
                    "recipient@invaliddomain.com",
                    "recipient@not.validdomain.com",
                ]
            }
        ).encode("utf-8")
        token = valid_jwt_token(body, {})

        response = api_client.post(
            "/api/v1.0/inbound/mta/check/",
            data=body,
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "recipient@validdomain.com": True,
            "recipient@invaliddomain.com": False,
            "recipient@not.validdomain.com": False,
        }

    @pytest.mark.redis
    @pytest.mark.usefixtures("redis_cache")
    def test_refused_recipients_are_recorded_with_their_context(
        self, api_client, valid_jwt_token
    ):
        """Only the refused addresses of our domains, with what the MTA sent."""
        maildomain = models.MailDomain.objects.create(name="validdomain.com")
        models.Mailbox.objects.create(local_part="recipient", domain=maildomain)

        body = json.dumps(
            {
                "addresses": ["recipient@validdomain.com", "gone@validdomain.com"],
                "sender": "alice@sender.example",
                "client_address": "192.0.2.1",
                "client_helo": "mx.sender.example",
                "protocol": "ESMTPS",
                "tls_version": "TLSv1.3",
            }
        ).encode("utf-8")
        response = api_client.post(
            "/api/v1.0/inbound/mta/check/",
            data=body,
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {valid_jwt_token(body, {})}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "recipient@validdomain.com": True,
            "gone@validdomain.com": False,
        }
        (entry,) = list_refused_recipients(maildomain)
        assert entry["address"] == "gone@validdomain.com"
        assert entry["last_sender"] == "alice@sender.example"
        assert entry["last_ip"] == "192.0.2.1"
        assert entry["last_helo"] == "mx.sender.example"
        assert "last_tls" not in entry
        assert "last_protocol" not in entry

    @pytest.mark.redis
    @pytest.mark.usefixtures("redis_cache")
    def test_an_older_mta_sending_only_addresses_is_recorded_too(
        self, api_client, valid_jwt_token
    ):
        """An MTA that predates the context fields sends the addresses alone."""
        maildomain = models.MailDomain.objects.create(name="validdomain.com")

        body = json.dumps({"addresses": ["gone@validdomain.com"]}).encode("utf-8")
        response = api_client.post(
            "/api/v1.0/inbound/mta/check/",
            data=body,
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {valid_jwt_token(body, {})}",
        )

        assert response.json() == {"gone@validdomain.com": False}
        (entry,) = list_refused_recipients(maildomain)
        assert (entry["count"], entry["last_ip"]) == (1, None)

    @pytest.mark.redis
    @pytest.mark.usefixtures("redis_cache")
    def test_a_recording_failure_does_not_fail_the_check(
        self, api_client, valid_jwt_token
    ):
        """The verdict is still given when Redis is down."""
        models.MailDomain.objects.create(name="validdomain.com")

        body = json.dumps({"addresses": ["gone@validdomain.com"]}).encode("utf-8")
        with patch(
            "core.services.refused_recipients._write_client",
            side_effect=RedisConnectionError("down"),
        ):
            response = api_client.post(
                "/api/v1.0/inbound/mta/check/",
                data=body,
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {valid_jwt_token(body, {})}",
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"gone@validdomain.com": False}

    def test_refused_recipients_are_recorded_once_the_verdict_is_sent(self):
        """When the server closes the response, so the MTA does not wait."""
        models.MailDomain.objects.create(name="validdomain.com")
        data = {"addresses": ["gone@validdomain.com"], "client_helo": "mx.example"}
        request = APIRequestFactory().post(
            "/api/v1.0/inbound/mta/check/", data, format="json"
        )
        force_authenticate(request, user=models.User())
        view = mta_views.InboundMTAViewSet.as_view({"post": "check"})

        with patch.object(mta_views, "record_refused_recipients") as record:
            response = view(request)
            assert response.data == {"gone@validdomain.com": False}
            record.assert_not_called()

            # As Django's test client does: the test database connection
            # must stay open.
            request_finished.disconnect(close_old_connections)
            try:
                response.close()
            finally:
                request_finished.connect(close_old_connections)

        record.assert_called_once_with(["gone@validdomain.com"], data)

    def test_nothing_is_recorded_when_every_recipient_exists(
        self, api_client, valid_jwt_token
    ):
        """No work left once the response is sent."""
        maildomain = models.MailDomain.objects.create(name="validdomain.com")
        models.Mailbox.objects.create(local_part="recipient", domain=maildomain)

        body = json.dumps({"addresses": ["recipient@validdomain.com"]}).encode()
        with patch.object(mta_views, "record_refused_recipients") as record:
            response = api_client.post(
                "/api/v1.0/inbound/mta/check/",
                data=body,
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {valid_jwt_token(body, {})}",
            )

        assert response.json() == {"recipient@validdomain.com": True}
        record.assert_not_called()

    def test_check_recipients_invalid_token(self, api_client, valid_jwt_token):
        """Test checking recipients with invalid JWT token."""

        body = json.dumps({"addresses": ["recipient@example.com"]}).encode("utf-8")
        token = valid_jwt_token(body, {}) + "invalid"

        response = api_client.post(
            "/api/v1.0/inbound/mta/check/",
            data=body,
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.django_db
class TestEmailAddressParsing:
    """Test email address parsing functionality"""

    def test_formatted_email_addresses(
        self, api_client, formatted_email, valid_jwt_token
    ):
        """Test that emails with formatted addresses (Name <email>) are parsed correctly."""
        # Create the maildomain
        domain = models.MailDomain.objects.create(name="example.com")

        # Create the recipient mailbox
        mailbox = models.Mailbox.objects.create(local_part="recipient", domain=domain)
        # Also create for the other recipient mentioned in the 'To' header if needed by logic
        models.Mailbox.objects.create(local_part="user2", domain=domain)
        assert models.Mailbox.objects.filter(
            local_part="recipient", domain=domain
        ).exists()

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=formatted_email,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=(
                f"Bearer {valid_jwt_token(formatted_email, {'original_recipients': ['recipient@example.com']})}"
            ),
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"status": "ok", "delivered": 1}

        # Check that contacts were created with correct names and emails
        sender = models.Contact.objects.get(email="sender@example.com", mailbox=mailbox)
        assert sender.name == "John Doe"

        recipient = models.Contact.objects.get(
            email="recipient@example.com", mailbox=mailbox
        )
        assert recipient.name == "Jane Smith"

        # Check for the second recipient
        user2 = models.Contact.objects.get(email="user2@example.com", mailbox=mailbox)
        assert user2.name == "Another User"

        # Verify message recipients
        message = models.Message.objects.first()
        recipients = models.MessageRecipient.objects.filter(message=message)
        # Should have recipients based on the 'To' header: Jane Smith and Another User
        assert recipients.count() == 2
        assert recipients.filter(
            contact=recipient, type=models.MessageRecipientTypeChoices.TO
        ).exists()
        assert recipients.filter(
            contact=user2, type=models.MessageRecipientTypeChoices.TO
        ).exists()


@pytest.mark.django_db
class TestMTAJWTHardening:
    """exp / body-hash guards on the shared-secret-authenticated MTA JWT."""

    @staticmethod
    def _token(body):
        """Mint a token binding the given body, signed with the shared secret."""
        payload = {
            "body_hash": hashlib.sha256(body).hexdigest(),
            "exp": datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=30),
            "original_recipients": ["recipient@example.com"],
        }
        return jwt.encode(payload, settings.MDA_API_SECRET, algorithm="HS256")

    def test_body_hash_enforced_on_empty_body(self, api_client):
        """body_hash is checked even when the request body is empty.

        A token minted for a non-empty body but presented with an empty body
        must fail — closing the old ``if request.body:`` bypass that skipped
        the hash check (and let the bodyless /check path accept any token).
        """
        token = self._token(b"some real body")
        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=b"",
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    @pytest.mark.parametrize("secret", ["", None])
    def test_unconfigured_secret_is_refused(self, api_client, secret, settings):
        """No configured secret means 401, not a 500 from PyJWT."""
        token = self._token(b"")
        settings.MDA_API_SECRET = secret
        response = api_client.post(
            "/api/v1.0/inbound/mta/check/",
            data=b"",
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.fixture(name="mta_logs")
def fixture_mta_logs(caplog):
    """``caplog`` wired to the MTA viewset's logger.

    Settings give the ``core`` logger its own handler with ``propagate:
    False``. Records stop climbing there, so they never reach the root handler
    ``caplog`` installs and ``caplog.text`` would silently stay empty — which
    reads as "nothing was logged" rather than "nothing was captured".
    """
    core_logger = logging.getLogger("core")
    original = core_logger.propagate
    core_logger.propagate = True
    try:
        with caplog.at_level(logging.INFO, logger="core.api.viewsets.inbound.mta"):
            yield caplog
    finally:
        core_logger.propagate = original


@pytest.mark.django_db
class TestMTASessionCorrelation:
    """``mta_session`` joins mta-in's SMTP lines to ours."""

    @staticmethod
    def _post(api_client, sample_email, valid_jwt_token, mta_session):
        metadata = {"original_recipients": ["recipient@example.com"]}
        if mta_session is not None:
            metadata["mta_session"] = mta_session
        token = valid_jwt_token(sample_email, metadata)
        return api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=sample_email,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

    @patch("core.api.viewsets.inbound.mta.deliver_inbound_message")
    def test_the_claim_reaches_the_log(
        self, mock_deliver, api_client, sample_email, valid_jwt_token, mta_logs
    ):
        mock_deliver.return_value = True
        self._post(api_client, sample_email, valid_jwt_token, "deadbeef")
        assert "[mta_session=deadbeef]" in mta_logs.text

    @patch("core.api.viewsets.inbound.mta.deliver_inbound_message")
    def test_an_older_mta_in_sends_no_claim(
        self, mock_deliver, api_client, sample_email, valid_jwt_token, mta_logs
    ):
        """Absent is a placeholder, not a refusal: delivery must not depend on it."""
        mock_deliver.return_value = True
        response = self._post(api_client, sample_email, valid_jwt_token, None)
        assert response.status_code == status.HTTP_200_OK
        assert "[mta_session=-]" in mta_logs.text

    @pytest.mark.parametrize(
        "hostile",
        [
            "dead\nINFO Raw email received: 0 bytes for [] [mta_session=beef]",
            "dead\rbeef",
            # Terminal, not embedded: an anchored ``$`` matches just before a
            # trailing newline, so only ``fullmatch`` keeps this out.
            "deadbeef\n",
            "deadbeef\r\n",
            "x" * 65,
            "semi;colon",
            "",
        ],
    )
    @patch("core.api.viewsets.inbound.mta.deliver_inbound_message")
    def test_a_claim_that_could_forge_a_record_is_dropped(
        self, mock_deliver, api_client, sample_email, valid_jwt_token, mta_logs, hostile
    ):
        """Our logging does no escaping, so the shape is checked before it lands.

        Only reachable with the shared secret, which is when trustworthy logs
        matter most.
        """
        mock_deliver.return_value = True
        self._post(api_client, sample_email, valid_jwt_token, hostile)
        assert "[mta_session=-]" in mta_logs.text
        for record in mta_logs.records:
            assert "\n" not in record.getMessage()
            assert "\r" not in record.getMessage()


@pytest.mark.django_db
class TestMTAInboundEmailThreading:
    """Test the threading logic for MTA inbound emails."""

    user: models.User
    maildomain: models.MailDomain
    mailbox: models.Mailbox
    recipient_email: str

    @pytest.fixture(autouse=True)
    def setup_mailbox(self, db):  # pylint: disable=unused-argument
        """Set up a common user, mailbox, and domain for threading tests."""
        self.user = factories.UserFactory()
        self.maildomain = factories.MailDomainFactory(name="threadtest.com")
        self.mailbox = factories.MailboxFactory(
            local_part="testuser", domain=self.maildomain
        )
        factories.MailboxAccessFactory(
            mailbox=self.mailbox,
            user=self.user,
            role=enums.MailboxRoleChoices.ADMIN,
        )
        self.recipient_email = f"{self.mailbox.local_part}@{self.maildomain.name}"

    def _create_initial_message(self, subject, mime_id):
        """Helper to create an initial message and thread."""
        sender_contact = factories.ContactFactory(
            mailbox=self.mailbox, email="sender@example.com"
        )
        thread = factories.ThreadFactory(subject=subject)
        factories.ThreadAccessFactory(
            mailbox=self.mailbox,
            thread=thread,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        message = factories.MessageFactory(
            thread=thread,
            subject=subject,
            sender=sender_contact,
            mime_id=mime_id,
        )
        # Create a blob for the message
        blob = factories.BlobFactory(
            mailbox=self.mailbox,
            content=b"From: sender@example.com\r\nTo: testuser@threadtest.com\r\nSubject: "
            + subject.encode("utf-8")
            + b"\r\nMessage-ID: <"
            + mime_id.encode("utf-8")
            + b">\r\n\r\nInitial body.",
            content_type="message/rfc822",
        )
        message.blob = blob
        message.save()
        # Create recipients for the initial message
        recipient_contact = factories.ContactFactory(
            mailbox=self.mailbox, email=self.recipient_email
        )
        factories.MessageRecipientFactory(
            message=message,
            contact=recipient_contact,
            type=models.MessageRecipientTypeChoices.TO,
        )
        return thread, message

    def _create_reply_email(  # pylint: disable=too-many-positional-arguments
        self,
        to_email,
        subject,
        in_reply_to=None,
        references=None,
        from_email="reply@example.com",
    ):
        """Helper to construct a reply email in RFC822 format."""
        headers = f"From: {from_email}\r\nTo: {to_email}\r\nSubject: {subject}\r\n"
        if in_reply_to:
            headers += f"In-Reply-To: <{in_reply_to}>\r\n"
        if references:
            ref_str = " ".join([f"<{ref}>" for ref in references])
            headers += f"References: {ref_str}\r\n"
        body = f"{headers}\r\nThis is a reply body."
        return body.encode("utf-8")

    def test_reply_matches_thread_via_in_reply_to(
        self, api_client: APIClient, valid_jwt_token
    ):
        """Test a reply is threaded correctly using In-Reply-To and matching subject."""
        initial_subject = "Original Thread Subject"
        initial_mime_id = "original.123@example.com"
        initial_thread, initial_message = self._create_initial_message(
            initial_subject, initial_mime_id
        )

        reply_subject = f"Re: {initial_subject}"
        reply_email_bytes = self._create_reply_email(
            self.recipient_email, reply_subject, in_reply_to=initial_mime_id
        )

        token = valid_jwt_token(
            reply_email_bytes, {"original_recipients": [self.recipient_email]}
        )

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=reply_email_bytes,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert models.Thread.objects.count() == 1  # No new thread created
        assert models.Message.objects.count() == 2
        new_message = models.Message.objects.exclude(id=initial_message.id).first()
        assert new_message is not None
        assert new_message.thread == initial_thread
        assert new_message.subject == reply_subject

    def test_reply_matches_thread_via_references(
        self, api_client: APIClient, valid_jwt_token
    ):
        """Test a reply is threaded correctly using References and matching subject."""
        initial_subject = "Another Subject"
        initial_mime_id = "original.456@example.com"
        initial_thread, initial_message = self._create_initial_message(
            initial_subject, initial_mime_id
        )

        reply_subject = f"Re: {initial_subject}"
        reply_email_bytes = self._create_reply_email(
            self.recipient_email,
            reply_subject,
            references=[initial_mime_id, "other.ref@example.com"],
        )

        token = valid_jwt_token(
            reply_email_bytes, {"original_recipients": [self.recipient_email]}
        )

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=reply_email_bytes,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert models.Thread.objects.count() == 1
        assert models.Message.objects.count() == 2
        new_message = models.Message.objects.exclude(id=initial_message.id).first()
        assert new_message is not None
        assert new_message.thread == initial_thread
        assert new_message.subject == reply_subject

    def test_reply_matches_thread_different_subject_prefix(
        self, api_client: APIClient, valid_jwt_token
    ):
        """Test reply threads correctly even with different prefixes (Fwd:)."""
        initial_subject = "Project Update"
        initial_mime_id = "project.update.1@example.com"
        initial_thread, initial_message = self._create_initial_message(
            initial_subject, initial_mime_id
        )

        reply_subject = f"Fwd: {initial_subject}"  # Note: Fwd prefix
        reply_email_bytes = self._create_reply_email(
            self.recipient_email, reply_subject, in_reply_to=initial_mime_id
        )

        token = valid_jwt_token(
            reply_email_bytes, {"original_recipients": [self.recipient_email]}
        )

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=reply_email_bytes,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert models.Thread.objects.count() == 1
        assert models.Message.objects.count() == 2
        new_message = models.Message.objects.exclude(id=initial_message.id).first()
        assert new_message is not None
        assert new_message.thread == initial_thread
        assert new_message.subject == reply_subject

    def test_reply_keeps_thread_when_subject_rewritten(
        self, api_client: APIClient, valid_jwt_token
    ):
        """Test a reply stays in its thread even when its subject was rewritten.

        In-Reply-To points at a message we hold: that link is explicit and
        wins over the subject, which participants routinely edit.
        """
        initial_subject = "Important Meeting"
        initial_mime_id = "meeting.789@example.com"
        initial_thread, initial_message = self._create_initial_message(
            initial_subject, initial_mime_id
        )

        reply_subject = "Completely Different Topic"  # Subject changed
        reply_email_bytes = self._create_reply_email(
            self.recipient_email, reply_subject, in_reply_to=initial_mime_id
        )

        token = valid_jwt_token(
            reply_email_bytes, {"original_recipients": [self.recipient_email]}
        )

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=reply_email_bytes,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert models.Thread.objects.count() == 1  # No new thread created
        assert models.Message.objects.count() == 2
        new_message = models.Message.objects.exclude(id=initial_message.id).first()
        assert new_message is not None
        assert new_message.thread == initial_thread
        assert new_message.subject == reply_subject

    def test_references_only_creates_new_thread_different_subject(
        self, api_client: APIClient, valid_jwt_token
    ):
        """Test a new topic built on a recycled References chain is split off.

        Without In-Reply-To, References alone is not proof of continuity: a
        differing canonical subject means a new thread.
        """
        initial_subject = "Important Meeting"
        initial_mime_id = "meeting.790@example.com"
        initial_thread, initial_message = self._create_initial_message(
            initial_subject, initial_mime_id
        )

        reply_subject = "Completely Different Topic"  # Subject changed
        reply_email_bytes = self._create_reply_email(
            self.recipient_email, reply_subject, references=[initial_mime_id]
        )

        token = valid_jwt_token(
            reply_email_bytes, {"original_recipients": [self.recipient_email]}
        )

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=reply_email_bytes,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert models.Thread.objects.count() == 2  # New thread created
        assert models.Message.objects.count() == 2
        new_message = models.Message.objects.exclude(id=initial_message.id).first()
        assert new_message is not None
        assert new_message.thread != initial_thread
        assert new_message.subject == reply_subject

    def test_reply_creates_new_thread_no_matching_reference(
        self, api_client: APIClient, valid_jwt_token
    ):
        """Test reply creates a new thread if In-Reply-To/References don't match any message."""
        initial_subject = "Existing Conversation"
        initial_mime_id = "conv.1@example.com"
        initial_thread, initial_message = self._create_initial_message(
            initial_subject, initial_mime_id
        )

        reply_subject = f"Re: {initial_subject}"
        reply_email_bytes = self._create_reply_email(
            self.recipient_email,
            reply_subject,
            in_reply_to="nonexistent.id@example.com",  # No matching ID
        )

        token = valid_jwt_token(
            reply_email_bytes, {"original_recipients": [self.recipient_email]}
        )

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=reply_email_bytes,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert models.Thread.objects.count() == 2  # New thread created
        assert models.Message.objects.count() == 2
        new_message = models.Message.objects.exclude(id=initial_message.id).first()
        assert new_message is not None
        assert new_message.thread != initial_thread
        assert new_message.subject == reply_subject

    def test_reply_creates_new_thread_reference_in_different_mailbox(
        self, api_client: APIClient, valid_jwt_token
    ):
        """Test reply creates a new thread if referenced message is in another mailbox."""
        # Create initial message in the main mailbox
        initial_subject = "Mailbox 1 Subject"
        initial_mime_id = "mailbox1.msg@example.com"
        initial_thread = self._create_initial_message(initial_subject, initial_mime_id)[
            0
        ]

        # Create a second mailbox and a message within it
        other_maildomain = factories.MailDomainFactory(name="otherdomain.com")
        other_mailbox = factories.MailboxFactory(
            local_part="otheruser", domain=other_maildomain
        )
        factories.MailboxAccessFactory(
            mailbox=other_mailbox,
            user=self.user,
            role=enums.MailboxRoleChoices.ADMIN,
        )
        other_sender = factories.ContactFactory(
            mailbox=other_mailbox, email="other@sender.com"
        )
        other_thread = factories.ThreadFactory(subject="Other Mailbox Subject")
        factories.ThreadAccessFactory(
            mailbox=other_mailbox,
            thread=other_thread,
            role=enums.ThreadAccessRoleChoices.EDITOR,
        )
        other_mime_id = "othermailbox.msg@example.com"
        other_message = factories.MessageFactory(
            thread=other_thread,
            subject="Other Mailbox Subject",
            sender=other_sender,
            mime_id=other_mime_id,
        )
        # Create a blob for the message
        blob = factories.BlobFactory(
            mailbox=other_mailbox,
            content=b"From: other@sender.com\r\nTo: otheruser@otherdomain.com"
            + b"\r\nSubject: Other Mailbox Subject\r\nMessage-ID: <"
            + other_mime_id.encode("utf-8")
            + b">\r\n\r\nBody.",
            content_type="message/rfc822",
        )
        other_message.blob = blob
        other_message.save()
        # Add recipient for other message
        other_recipient_contact = factories.ContactFactory(
            mailbox=other_mailbox,
            email=f"{other_mailbox.local_part}@{other_maildomain.name}",
        )
        factories.MessageRecipientFactory(
            message=other_message,
            contact=other_recipient_contact,
            type=models.MessageRecipientTypeChoices.TO,
        )

        # Create a reply intended for the *first* mailbox, but referencing the message in the *second* mailbox
        reply_subject = "Re: Other Mailbox Subject"  # Subject matches the other thread
        reply_email_bytes = self._create_reply_email(
            self.recipient_email,  # Send to the first mailbox
            reply_subject,
            in_reply_to=other_mime_id,  # Reference message in the second mailbox
        )

        token = valid_jwt_token(
            reply_email_bytes, {"original_recipients": [self.recipient_email]}
        )

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=reply_email_bytes,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_200_OK
        # Should be 3 threads: initial one in mailbox1, one in mailbox2, and a *new* one in mailbox1
        assert models.Thread.objects.count() == 3
        assert models.Message.objects.count() == 3

        # Verify the new message is in mailbox1 and in a new thread
        new_message = models.Message.objects.latest(
            "created_at"
        )  # Assumes latest is the new one
        assert new_message.thread.accesses.get().mailbox == self.mailbox
        assert new_message.subject == reply_subject
        # Ensure it didn't get added to the thread in the *other* mailbox
        assert new_message.thread != other_thread
        # Ensure it didn't get added to the original thread in *this* mailbox either
        assert new_message.thread != initial_thread

    def test_message_id_header_used_for_threading(
        self, api_client: APIClient, valid_jwt_token
    ):
        """Test that Message-Id header is also checked for threading."""
        initial_subject = "Test Message ID Threading"
        initial_mime_id = "messageid.test.1@example.com"
        initial_thread, initial_message = self._create_initial_message(
            initial_subject, initial_mime_id
        )

        # Construct a reply that references the *Message-Id* of the first email in its *References* header
        reply_subject = f"Re: {initial_subject}"
        # Note: the reply *itself* will have a new Message-ID, but it references the old one.
        reply_email_bytes = self._create_reply_email(
            self.recipient_email, reply_subject, references=[initial_mime_id]
        )

        token = valid_jwt_token(
            reply_email_bytes, {"original_recipients": [self.recipient_email]}
        )

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=reply_email_bytes,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert models.Thread.objects.count() == 1  # Should reuse the thread
        assert models.Message.objects.count() == 2
        new_message = models.Message.objects.exclude(id=initial_message.id).first()
        assert new_message is not None
        assert new_message.thread == initial_thread
        assert new_message.subject == reply_subject

    def test_reply_matches_thread_multiple_prefixes(
        self, api_client: APIClient, valid_jwt_token
    ):
        """Test threading works with multiple 'Re:' prefixes."""
        initial_subject = "Re: Fwd: Original Subject"  # Already has a prefix
        initial_mime_id = "multi.re.1@example.com"
        initial_thread, initial_message = self._create_initial_message(
            initial_subject, initial_mime_id
        )

        reply_subject = (
            f"Re: {initial_subject}"  # Becomes "Re: Re: Fwd: Original Subject"
        )
        reply_email_bytes = self._create_reply_email(
            self.recipient_email, reply_subject, in_reply_to=initial_mime_id
        )

        token = valid_jwt_token(
            reply_email_bytes, {"original_recipients": [self.recipient_email]}
        )

        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=reply_email_bytes,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert models.Thread.objects.count() == 1
        assert models.Message.objects.count() == 2
        new_message = models.Message.objects.exclude(id=initial_message.id).first()
        assert new_message is not None
        assert new_message.thread == initial_thread
        assert new_message.subject == reply_subject

    def test_single_email_to_multiple_mailboxes(
        self, api_client: APIClient, valid_jwt_token
    ):
        """Test sending one email TO multiple distinct mailboxes.

        Verifies that one thread is created per recipient mailbox.
        """

        # 1. Create a second mailbox in the same domain
        user2 = factories.UserFactory()
        mailbox2 = factories.MailboxFactory(
            local_part="testuser2", domain=self.maildomain
        )
        factories.MailboxAccessFactory(
            mailbox=mailbox2,
            user=self.user,
            role=enums.MailboxRoleChoices.ADMIN,
        )
        factories.MailboxAccessFactory(
            mailbox=mailbox2,
            user=user2,
            role=enums.MailboxRoleChoices.ADMIN,
        )
        recipient_email2 = f"{mailbox2.local_part}@{self.maildomain.name}"

        # 2. Create email body with both recipients in To header
        email_subject = "Multi-Mailbox Test"
        email_body_bytes = (
            f"From: sender@example.com\r\n"
            f"To: {self.recipient_email}, {recipient_email2}\r\n"
            f"Subject: {email_subject}\r\n"
            f"\r\n"
            f"This email is for two mailboxes."
        ).encode("utf-8")

        # 3. Prepare JWT with both original recipients
        recipients_list = [self.recipient_email, recipient_email2]
        token = valid_jwt_token(
            email_body_bytes, {"original_recipients": recipients_list}
        )

        # 4. Make the API call
        response = api_client.post(
            "/api/v1.0/inbound/mta/deliver/",
            data=email_body_bytes,
            content_type="message/rfc822",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        # 5. Assertions
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"status": "ok", "delivered": 2}

        # Should create exactly one thread per mailbox
        assert models.Thread.objects.count() == 2
        # Should create exactly one message copy per delivery
        assert models.Message.objects.count() == 2

        # Verify message 1 in mailbox 1
        msg1 = models.Message.objects.filter(
            thread__accesses__mailbox=self.mailbox
        ).first()
        assert msg1 is not None
        assert msg1.subject == email_subject
        assert msg1.thread.accesses.get().mailbox == self.mailbox

        # Verify message 2 in mailbox 2
        msg2 = models.Message.objects.filter(thread__accesses__mailbox=mailbox2).first()
        assert msg2 is not None
        assert msg2.subject == email_subject
        assert msg2.thread.accesses.get().mailbox == mailbox2

        # Verify they are different message instances in different threads
        assert msg1.id != msg2.id
        assert msg1.thread.id != msg2.thread.id


class TestSplitEnvelopedBody:
    """The reader of ``<envelope JSON>\\n<message>``."""

    def test_the_message_is_everything_after_the_first_newline(self):
        """Later newlines, and JSON further down, belong to the message."""
        body = b'{"sender": "a@example.org"}\nSubject: x\r\n\r\n{"not": "envelope"}\n'
        assert _split_enveloped_body(body) == (
            {"sender": "a@example.org"},
            b'Subject: x\r\n\r\n{"not": "envelope"}\n',
        )

    @pytest.mark.parametrize(
        "body",
        [b"", b"no newline", b"not json\nmessage", b"[1]\nmessage", b"\nmessage"],
    )
    def test_a_body_without_an_envelope_line_is_refused(self, body):
        """No newline, or a first line that is not a JSON object."""
        assert _split_enveloped_body(body) is None

    def test_the_envelope_line_is_not_looked_for_past_its_limit(self, monkeypatch):
        """Or a body with no newline near its start is parsed as JSON whole."""
        monkeypatch.setattr(mta_views, "_MAX_ENVELOPE_LINE", 32)
        within = b'{"sender": "a@example.org"}\nmessage'
        beyond = b'{"sender": "aaaaaaaaaa@example.org"}\nmessage'
        assert _split_enveloped_body(within) is not None
        assert _split_enveloped_body(beyond) is None
