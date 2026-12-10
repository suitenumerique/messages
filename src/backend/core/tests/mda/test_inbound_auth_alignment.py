"""Tests for the From-alignment check of inbound sender authentication."""

# pylint: disable=missing-function-docstring

import pytest
from jmap_email import parse_email

from core.mda.inbound_auth import (
    VERDICT_FORGED,
    VERDICT_UNVERIFIED,
    check_inbound_authentication,
    dmarc_checked,
    from_is_authenticated,
)

RAW_EMAIL = (
    b"From: sender@example.com\r\n"
    b"To: rcpt@example.com\r\n"
    b"Subject: Test\r\n"
    b"Message-ID: <abc@example.com>\r\n"
    b"\r\n"
    b"Body\r\n"
)


class TestFromIsAuthenticated:
    """A verified verdict proves the From domain only with alignment."""

    PARSED = parse_email(RAW_EMAIL)  # From: sender@example.com

    @pytest.mark.parametrize("config", [{}, {"inbound_auth": ""}])
    def test_disabled_is_not_authenticated(self, config):
        assert from_is_authenticated(self.PARSED, config, None) is False

    def test_unknown_mode_is_not_authenticated(self):
        # check_inbound_authentication returns None for a typo. That is not
        # a proof.
        config = {"inbound_auth": "nativ"}
        assert from_is_authenticated(self.PARSED, config, None) is False

    @pytest.mark.parametrize("verdict", [VERDICT_UNVERIFIED, VERDICT_FORGED])
    def test_unverified_or_forged_is_not_authenticated(self, verdict):
        config = {"inbound_auth": "native"}
        assert from_is_authenticated(self.PARSED, config, verdict) is False

    def test_native_verified_is_authenticated(self):
        config = {"inbound_auth": "native"}
        assert from_is_authenticated(self.PARSED, config, None) is True

    def test_rspamd_dkim_of_another_domain_without_dmarc(self):
        # The From domain has no DMARC policy and another domain signed the
        # message: an unaligned signature proves nothing about the From.
        config = {"inbound_auth": "rspamd"}
        rspamd = {
            "symbols": {
                "R_DKIM_ALLOW": {"options": ["attacker.example:s=mail"]},
                "DMARC_NA": {"score": 0},
            }
        }
        assert (
            check_inbound_authentication(RAW_EMAIL, self.PARSED, config, rspamd)
            == "none"
        )
        assert from_is_authenticated(self.PARSED, config, None, rspamd) is False

    def test_rspamd_dkim_without_options(self):
        config = {"inbound_auth": "rspamd"}
        rspamd = {"symbols": {"R_DKIM_ALLOW": {"score": 0.1}}}
        assert from_is_authenticated(self.PARSED, config, None, rspamd) is False

    def test_rspamd_dmarc_pass(self):
        config = {"inbound_auth": "rspamd"}
        rspamd = {
            "symbols": {
                "R_DKIM_ALLOW": {"options": ["esp.example:s=mail"]},
                "DMARC_POLICY_ALLOW": {"score": -0.5},
            }
        }
        assert from_is_authenticated(self.PARSED, config, None, rspamd) is True

    def test_rspamd_dkim_of_the_from_domain(self):
        config = {"inbound_auth": "rspamd"}
        rspamd = {
            "symbols": {
                "R_DKIM_ALLOW": {
                    "options": ["esp.example:s=mail", "Example.COM:s=2026"]
                },
                "DMARC_NA": {"score": 0},
            }
        }
        assert from_is_authenticated(self.PARSED, config, None, rspamd) is True

    def test_rspamd_dkim_of_a_subdomain_is_not_aligned(self):
        config = {"inbound_auth": "rspamd"}
        rspamd = {"symbols": {"R_DKIM_ALLOW": {"options": ["mail.example.com:s=a"]}}}
        assert from_is_authenticated(self.PARSED, config, None, rspamd) is False

    def test_authentication_results_needs_dmarc_pass(self):
        config = {"inbound_auth": "authentication-results"}
        dkim_only = {
            "headers": [
                {"name": "Authentication-Results", "value": "mx; dkim=pass"},
                {"name": "Received", "value": "from hop0"},
            ]
        }
        with_dmarc = {
            "headers": [
                {
                    "name": "Authentication-Results",
                    "value": "mx; dkim=pass; dmarc=pass",
                },
                {"name": "Received", "value": "from hop0"},
            ]
        }
        assert from_is_authenticated(dkim_only, config, None) is False
        assert from_is_authenticated(with_dmarc, config, None) is True

    def test_arc_needs_dmarc_pass_from_a_trusted_sealer(self):
        config = {"inbound_auth": "arc", "trusted_arc_sealers": ["relay.example"]}
        arc = {
            "trusted": True,
            "sealer": "relay.example",
            "aar": "i=2; mx; dkim=pass; dmarc=pass",
            "dnsfail": False,
        }
        assert from_is_authenticated({}, config, None, arc=arc) is True
        assert (
            from_is_authenticated(
                {}, config, None, arc={**arc, "aar": "i=2; mx; dkim=pass"}
            )
            is False
        )
        assert from_is_authenticated({}, config, None, arc=None) is False


class TestDmarcChecked:
    """A DMARC result exists only when a check gave one."""

    PARSED = parse_email(RAW_EMAIL)
    ARC = {
        "trusted": True,
        "sealer": "relay.example",
        "aar": "i=2; mx; dmarc=none",
        "dnsfail": False,
    }

    @pytest.mark.parametrize("config", [{}, {"inbound_auth": "native"}])
    def test_no_dmarc_check(self, config):
        assert dmarc_checked(self.PARSED, config) is False

    @pytest.mark.parametrize(
        "mode, expected", [("native", True), ("rspamd", False), ("", False)]
    )
    def test_only_the_native_mode_reads_the_native_result(self, mode, expected):
        config = {"inbound_auth": mode}
        native = {"dmarc_checked": True}
        assert dmarc_checked(self.PARSED, config, native=native) is expected

    @pytest.mark.parametrize(
        "symbols, expected",
        [
            ({"DMARC_POLICY_ALLOW": {}}, True),
            ({"DMARC_NA": {}}, True),
            ({"DMARC_NA": {"options": ["example.com"]}}, True),
            ({"DMARC_NA": {"options": ["Duplicate From header"]}}, False),
            ({"DMARC_NA": {"options": ["No domain in From header"]}}, False),
            ({"DMARC_NA": {"options": ["No From header"]}}, False),
            (
                {"DMARC_POLICY_SOFTFAIL": {"options": ["x : No valid DKIM", "none"]}},
                True,
            ),
            # A failed p=quarantine policy, sampled out by pct.
            (
                {
                    "DMARC_POLICY_SOFTFAIL": {
                        "options": ["x : No valid DKIM", "quarantine", "sampled_out"]
                    }
                },
                False,
            ),
            ({"DMARC_POLICY_SOFTFAIL": {}}, False),
            ({"DMARC_POLICY_REJECT": {}}, True),
            ({"DMARC_DNSFAIL": {}}, False),
            ({"DMARC_BAD_POLICY": {}}, False),
            ({"R_DKIM_NA": {}}, False),
        ],
    )
    def test_rspamd(self, symbols, expected):
        config = {"inbound_auth": "rspamd"}
        assert dmarc_checked(self.PARSED, config, {"symbols": symbols}) is expected

    def test_rspamd_without_result(self):
        assert dmarc_checked(self.PARSED, {"inbound_auth": "rspamd"}, None) is False

    def test_arc_needs_a_trusted_seal(self):
        config = {"inbound_auth": "arc", "trusted_arc_sealers": ["relay.example"]}
        assert dmarc_checked({}, config, arc=self.ARC) is True
        assert dmarc_checked({}, config, arc={**self.ARC, "trusted": False}) is False
        assert (
            dmarc_checked({}, config, arc={**self.ARC, "aar": "i=2; mx; dkim=none"})
            is False
        )
        assert dmarc_checked({}, config, arc=None) is False

    @pytest.mark.parametrize("result", ["temperror", "permerror"])
    def test_an_undecided_result_is_not_a_result(self, result):
        value = f"mx; dmarc={result}"
        arc = {**self.ARC, "aar": f"i=2; {value}"}
        config = {"inbound_auth": "arc", "trusted_arc_sealers": ["relay.example"]}
        assert dmarc_checked({}, config, arc=arc) is False
        parsed = {"headers": [{"name": "Authentication-Results", "value": value}]}
        config = {"inbound_auth": "authentication-results"}
        assert dmarc_checked(parsed, config) is False

    def test_authentication_results_needs_a_trusted_header(self):
        config = {"inbound_auth": "authentication-results"}
        with_dmarc = {
            "headers": [
                {"name": "Authentication-Results", "value": "mx; dmarc=none"},
                {"name": "Received", "value": "from hop0"},
            ]
        }
        without_dmarc = {
            "headers": [
                {"name": "Authentication-Results", "value": "mx; dkim=none"},
                {"name": "Received", "value": "from hop0"},
            ]
        }
        assert dmarc_checked(with_dmarc, config) is True
        assert dmarc_checked(without_dmarc, config) is False
        assert dmarc_checked({"headers": []}, config) is False
