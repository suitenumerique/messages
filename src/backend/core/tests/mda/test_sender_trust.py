"""Tests for the sender trust backends and the ``sender_trust`` spam rules."""

import logging
from unittest.mock import Mock, patch

from django.test import override_settings
from django.utils import timezone

import pytest
from jmap_email import parse_email

from core import enums, factories
from core.mda.addresses import normalize_address
from core.mda.inbound_pipeline import (
    Decision,
    InboundContext,
    build_inbound_pipeline,
    run_inbound_pipeline,
)
from core.mda.sender_trust.backends.base import (
    SenderTrust,
    SenderTrustUnavailableError,
)
from core.mda.sender_trust.backends.local import LocalSenderTrustBackend
from core.mda.spam import check_hardcoded_rules

SENDER = "friend@partner.example"
RSPAMD_URL = "http://rspamd:11334"
TRUSTED_TO_INBOX = {"sender_trust": "trusted", "action": "inbox"}
# rspamd symbols of a message the domain of ``SENDER`` signed.
SENDER_DOMAIN_SIGNED = {"R_DKIM_ALLOW": {"options": ["partner.example:s=sel"]}}
UNKNOWN_TO_SPAM = {"sender_trust": "unknown", "action": "spam"}


def _write_to(
    mailbox,
    email,
    recipient_type=enums.MessageRecipientTypeChoices.TO,
    is_draft=False,
    is_auto_reply=False,
):
    """Record a message sent by ``mailbox`` with ``email`` as a recipient."""
    message = factories.MessageFactory(
        sender=factories.ContactFactory(mailbox=mailbox, email=str(mailbox)),
        is_sender=True,
        is_draft=is_draft,
        is_auto_reply=is_auto_reply,
    )
    factories.MessageRecipientFactory(
        message=message,
        contact=factories.ContactFactory(mailbox=mailbox, email=email),
        type=recipient_type,
    )
    return message


@pytest.mark.django_db
class TestLocalSenderTrustBackend:
    """A sender is trusted once the mailbox has written to them."""

    @pytest.mark.parametrize(
        "recipient_type",
        [
            enums.MessageRecipientTypeChoices.TO,
            enums.MessageRecipientTypeChoices.CC,
            enums.MessageRecipientTypeChoices.BCC,
        ],
    )
    def test_trusted_after_writing_to_sender(self, recipient_type):
        """To, Cc and Bcc all count as writing to the sender."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, SENDER, recipient_type=recipient_type)

        trust = LocalSenderTrustBackend().get_sender_trust(mailbox, SENDER)

        assert trust == SenderTrust.TRUSTED

    def test_unknown_when_only_received_from_sender(self):
        """Receiving creates a Contact, which must not be enough."""
        mailbox = factories.MailboxFactory()
        received = factories.MessageFactory(
            sender=factories.ContactFactory(mailbox=mailbox, email=SENDER),
            is_sender=False,
        )
        # The sender also Cc'd themselves on the received message.
        factories.MessageRecipientFactory(
            message=received,
            contact=factories.ContactFactory(mailbox=mailbox, email=SENDER),
            type=enums.MessageRecipientTypeChoices.CC,
        )

        trust = LocalSenderTrustBackend().get_sender_trust(mailbox, SENDER)

        assert trust == SenderTrust.UNKNOWN

    def test_unknown_for_unsent_draft(self):
        """A draft was never sent: the sender never heard from the mailbox."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, SENDER, is_draft=True)

        trust = LocalSenderTrustBackend().get_sender_trust(mailbox, SENDER)

        assert trust == SenderTrust.UNKNOWN

    def test_unknown_when_only_auto_replied_to_sender(self):
        """An auto-reply answers whatever reached the inbox, spam included."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, SENDER, is_auto_reply=True)

        trust = LocalSenderTrustBackend().get_sender_trust(mailbox, SENDER)

        assert trust == SenderTrust.UNKNOWN

    def test_unknown_when_another_mailbox_wrote_to_sender(self):
        """Trust is per mailbox, never shared across mailboxes."""
        mailbox = factories.MailboxFactory()
        _write_to(factories.MailboxFactory(), SENDER)

        trust = LocalSenderTrustBackend().get_sender_trust(mailbox, SENDER)

        assert trust == SenderTrust.UNKNOWN

    def test_unknown_when_reply_flagged_as_spam(self):
        """Flagging the conversation as spam flags the reply too."""
        mailbox = factories.MailboxFactory()
        reply = _write_to(mailbox, SENDER)
        reply.is_spam = True
        reply.save()

        trust = LocalSenderTrustBackend().get_sender_trust(mailbox, SENDER)

        assert trust == SenderTrust.UNKNOWN

    def test_unknown_when_reply_sits_in_a_spam_conversation(self):
        """Only the received message was flagged: the reply answered spam."""
        mailbox = factories.MailboxFactory()
        reply = _write_to(mailbox, SENDER)
        factories.MessageFactory(
            thread=reply.thread,
            sender=factories.ContactFactory(mailbox=mailbox, email=SENDER),
            is_spam=True,
        )
        reply.thread.update_stats()

        trust = LocalSenderTrustBackend().get_sender_trust(mailbox, SENDER)

        assert reply.thread.is_spam is True
        assert trust == SenderTrust.UNKNOWN

    def test_contact_casing_is_ignored(self):
        """``Contact.email`` keeps the casing it was typed with."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, "Friend@Partner.Example")

        trust = LocalSenderTrustBackend().get_sender_trust(mailbox, SENDER)

        assert trust == SenderTrust.TRUSTED

    @pytest.mark.parametrize(
        "written_to,sender",
        [
            # U+0131 LATIN SMALL LETTER DOTLESS I upper-cases to "I".
            ("friend@partner.example", "fr\u0131end@partner.example"),
            # U+017F LATIN SMALL LETTER LONG S upper-cases to "S".
            ("sam@partner.example", "\u017fam@partner.example"),
        ],
    )
    def test_unicode_case_folding_grants_no_trust(self, written_to, sender):
        """A look-alike address only matches under a Unicode case folding."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, written_to)

        trust = LocalSenderTrustBackend().get_sender_trust(
            mailbox, normalize_address(sender)
        )

        assert trust == SenderTrust.UNKNOWN

    def test_unicode_domain_matches_its_a_label(self):
        """The sender arrives as an A-label, the contact as it was typed."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, "Bob@München.example")

        trust = LocalSenderTrustBackend().get_sender_trust(
            mailbox, normalize_address("bob@münchen.example")
        )

        assert trust == SenderTrust.TRUSTED


class TestSenderTrustRules:
    """The ``sender_trust`` condition of the rules engine."""

    PARSED = parse_email(b"From: friend@partner.example\r\nSubject: hi\r\n\r\nbody")

    @pytest.mark.parametrize(
        "condition,trust,matches",
        [
            ("trusted", SenderTrust.TRUSTED, True),
            ("trusted", SenderTrust.UNKNOWN, False),
            ("unknown", SenderTrust.UNKNOWN, True),
            ("unknown", SenderTrust.TRUSTED, False),
            (" Trusted ", SenderTrust.TRUSTED, True),
            # Undecided (lookup failed, widget): matches no condition.
            ("trusted", None, False),
            ("unknown", None, False),
        ],
    )
    def test_condition_matches_the_trust(self, condition, trust, matches):
        """The condition is compared with the looked-up trust level."""
        cfg = {"rules": [{"sender_trust": condition, "action": "inbox"}]}

        verdict = check_hardcoded_rules(self.PARSED, cfg, sender_trust=lambda: trust)

        assert verdict == ("inbox" if matches else None)

    def test_never_matches_without_a_lookup(self):
        """A caller that cannot look the trust up (e.g. outbound) skips it."""
        cfg = {"rules": [UNKNOWN_TO_SPAM]}

        assert check_hardcoded_rules(self.PARSED, cfg) is None

    def test_invalid_condition_is_skipped(self, caplog):
        """A typo in the condition never triggers a lookup nor a verdict."""
        resolve = Mock(return_value=SenderTrust.TRUSTED)
        cfg = {"rules": [{"sender_trust": "friend", "action": "ham"}]}

        with caplog.at_level(logging.WARNING):
            verdict = check_hardcoded_rules(self.PARSED, cfg, sender_trust=resolve)

        assert verdict is None
        resolve.assert_not_called()
        assert "Unknown sender_trust condition in spam rule #0" in caplog.text
        assert "friend" not in caplog.text

    def test_looked_up_only_when_reached(self):
        """A message an earlier rule decided costs no lookup."""
        resolve = Mock(return_value=SenderTrust.TRUSTED)
        cfg = {
            "rules": [
                {"header_match": "Subject: hi", "action": "drop"},
                TRUSTED_TO_INBOX,
            ]
        }

        verdict = check_hardcoded_rules(self.PARSED, cfg, sender_trust=resolve)

        assert verdict == "drop"
        resolve.assert_not_called()

    def test_inbox_action_on_any_rule(self):
        """``inbox`` is a first-class action, not only for sender trust."""
        cfg = {"rules": [{"header_match": "Subject: hi", "action": "inbox"}]}

        assert check_hardcoded_rules(self.PARSED, cfg) == "inbox"


@pytest.mark.django_db
class TestSenderTrustPipeline:
    """``sender_trust`` rules through the real inbound pipeline."""

    SPAM_CONFIG = {
        "rspamd_url": RSPAMD_URL,
        "inbound_auth": "native",
        "rules": [TRUSTED_TO_INBOX],
    }

    def _ctx(self, mailbox, spam_config=None, from_addresses=None, envelope=None):
        if from_addresses is None:
            from_addresses = [{"email": SENDER, "name": "Friend"}]
        return InboundContext(
            mailbox=mailbox,
            inbound_message=Mock(
                id="i1",
                created_at=timezone.now(),
                is_internal=False,
                envelope=envelope or {},
            ),
            recipient_email=str(mailbox),
            raw_data=b"raw",
            parsed_email={"from": from_addresses},
            spam_config=self.SPAM_CONFIG if spam_config is None else spam_config,
        )

    def _config(self, *rules, **overrides):
        return {**self.SPAM_CONFIG, "rules": list(rules), **overrides}

    def _run(self, ctx, action, auth_verdict=None, symbols=None):
        """Run the real pipeline with rspamd answering ``action``."""
        result = {"action": action}
        if symbols:
            result["symbols"] = symbols
        with (
            patch(
                "core.mda.spam.call_rspamd",
                return_value=(action, None, result),
            ) as mock_rspamd,
            patch(
                "core.mda.inbound_pipeline.check_inbound_authentication",
                return_value=auth_verdict,
            ) as mock_auth,
        ):
            decision, step = run_inbound_pipeline(build_inbound_pipeline(ctx), ctx)
        return decision, step, mock_rspamd, mock_auth

    @staticmethod
    def _spy_lookup(**kwargs):
        """Spy on the backend lookup, keeping its answer unless overridden."""
        kwargs.setdefault("side_effect", LocalSenderTrustBackend.get_sender_trust)
        return patch.object(
            LocalSenderTrustBackend, "get_sender_trust", autospec=True, **kwargs
        )

    def test_step_order(self):
        """Sender trust lives in the rules: no step of its own."""
        ctx = self._ctx(factories.MailboxFactory())

        names = [step.name for step in build_inbound_pipeline(ctx)]

        assert names == ["arc", "hardcoded_rules", "rspamd", "inbound_auth"]

    @pytest.mark.parametrize("action", ["reject", "quarantine"])
    def test_inbox_rule_keeps_a_trusted_sender_out_of_junk(self, action):
        """A Junk verdict becomes an inbox delivery with a banner."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, SENDER)
        ctx = self._ctx(mailbox)

        decision, _step, _rspamd, _auth = self._run(ctx, action)

        assert decision == Decision.CONTINUE
        assert ctx.keep_out_of_junk is True
        assert ctx.is_spam is False
        assert ctx.postmark["spam"] == "likely"

    def test_antivirus_reject_still_goes_to_junk(self):
        """The antivirus forces ``reject`` whatever the score: no exception."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, SENDER)
        ctx = self._ctx(mailbox)

        decision, _step, _rspamd, _auth = self._run(
            ctx,
            "reject",
            symbols={"CLAM_VIRUS": {"score": 0.0, "options": ["Eicar-Signature"]}},
        )

        assert decision == Decision.CONTINUE
        assert ctx.keep_out_of_junk is True
        assert ctx.is_spam is True
        assert "spam" not in ctx.postmark

    def test_unknown_sender_goes_to_junk(self):
        """Without a relationship, rspamd decides as usual."""
        ctx = self._ctx(factories.MailboxFactory())

        decision, _step, _rspamd, _auth = self._run(ctx, "reject")

        assert decision == Decision.CONTINUE
        assert ctx.keep_out_of_junk is False
        assert ctx.is_spam is True
        assert "spam" not in ctx.postmark

    @pytest.mark.parametrize(
        "action,decision,is_spam,marker",
        [
            ("no action", Decision.CONTINUE, False, None),
            ("add header", Decision.CONTINUE, False, "possible"),
            ("discard", Decision.DROP, None, None),
            ("greylist", Decision.RETRY, None, None),
            ("soft reject", Decision.RETRY, None, None),
        ],
    )
    def test_inbox_only_lifts_the_junk_verdict(self, action, decision, is_spam, marker):
        """Every other rspamd action (antivirus discard included) still applies."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, SENDER)
        ctx = self._ctx(mailbox)

        result, _step, _rspamd, _auth = self._run(ctx, action)

        assert result == decision
        assert ctx.is_spam is is_spam
        assert ctx.postmark.get("spam") == marker

    def test_ham_rule_skips_rspamd(self):
        """The operator may prefer to bypass rspamd for a trusted sender."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, SENDER)
        ctx = self._ctx(
            mailbox,
            spam_config=self._config({"sender_trust": "trusted", "action": "ham"}),
        )

        _decision, _step, mock_rspamd, _auth = self._run(ctx, "reject")

        mock_rspamd.assert_not_called()
        assert ctx.is_spam is False

    def test_unknown_rule_junks_strangers_only(self):
        """A strict allowlist: only known correspondents reach rspamd."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, SENDER)
        spam_config = self._config(UNKNOWN_TO_SPAM)
        stranger = self._ctx(
            mailbox,
            spam_config=spam_config,
            from_addresses=[{"email": "stranger@elsewhere.example"}],
        )
        friend = self._ctx(mailbox, spam_config=spam_config)

        _decision, _step, stranger_rspamd, _auth = self._run(stranger, "no action")
        _decision, _step, friend_rspamd, _auth = self._run(friend, "no action")

        stranger_rspamd.assert_not_called()
        assert stranger.is_spam is True
        friend_rspamd.assert_called_once()
        assert friend.is_spam is False

    @pytest.mark.parametrize(
        "spam_config,auth_verdict",
        [
            # inbound_auth disabled records no verdict, like a verified sender.
            ({"rspamd_url": RSPAMD_URL, "rules": [UNKNOWN_TO_SPAM]}, None),
            ({**SPAM_CONFIG, "rules": [UNKNOWN_TO_SPAM]}, "none"),
            ({**SPAM_CONFIG, "rules": [UNKNOWN_TO_SPAM]}, "fail"),
        ],
    )
    def test_unauthenticated_sender_is_unknown(self, spam_config, auth_verdict):
        """A From address nobody vouched for could be forged."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, SENDER)
        ctx = self._ctx(mailbox, spam_config=spam_config)

        with self._spy_lookup() as mock_lookup:
            self._run(ctx, "no action", auth_verdict=auth_verdict)

        mock_lookup.assert_not_called()
        assert ctx.is_spam is True

    def test_auth_checked_once(self):
        """The rule needs the verdict early, the auth step then reuses it."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, SENDER)
        ctx = self._ctx(mailbox)

        _decision, _step, _rspamd, mock_auth = self._run(
            ctx, "reject", auth_verdict="none"
        )

        mock_auth.assert_called_once()
        assert ctx.postmark["auth"] == "none"
        assert ctx.is_spam is True

    def test_several_rules_share_one_lookup(self):
        """Each ``sender_trust`` rule reads the same lookup."""
        ctx = self._ctx(
            factories.MailboxFactory(),
            spam_config=self._config(TRUSTED_TO_INBOX, UNKNOWN_TO_SPAM),
        )

        with self._spy_lookup() as mock_lookup:
            self._run(ctx, "no action")

        mock_lookup.assert_called_once()
        assert ctx.is_spam is True

    def test_decided_verdict_not_looked_up(self):
        """An internal-origin pre-set or a before-spam webhook already decided."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, SENDER)
        ctx = self._ctx(mailbox)
        ctx.is_spam = True

        with self._spy_lookup() as mock_lookup:
            _decision, _step, mock_rspamd, _auth = self._run(ctx, "no action")

        mock_lookup.assert_not_called()
        mock_rspamd.assert_not_called()
        assert ctx.is_spam is True

    @pytest.mark.parametrize(
        "from_addresses",
        [
            [],
            [{"email": SENDER}, {"email": "other@partner.example"}],
        ],
    )
    def test_no_single_from_is_unknown(self, from_addresses):
        """No From, or several, leaves no single identity to trust."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, SENDER)
        ctx = self._ctx(
            mailbox,
            spam_config=self._config(UNKNOWN_TO_SPAM),
            from_addresses=from_addresses,
        )

        with self._spy_lookup() as mock_lookup:
            self._run(ctx, "no action")

        mock_lookup.assert_not_called()
        assert ctx.is_spam is True

    def test_from_address_is_normalized(self):
        """The From casing does not matter."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, SENDER)
        ctx = self._ctx(mailbox, from_addresses=[{"email": "FRIEND@Partner.Example"}])

        self._run(ctx, "reject")

        assert ctx.keep_out_of_junk is True
        assert ctx.is_spam is False

    @pytest.mark.parametrize(
        "error", [SenderTrustUnavailableError("down"), RuntimeError("boom")]
    )
    def test_backend_failure_matches_no_rule(self, error):
        """A failing backend never holds, junks nor trusts the message."""
        ctx = self._ctx(
            factories.MailboxFactory(),
            spam_config=self._config(TRUSTED_TO_INBOX, UNKNOWN_TO_SPAM),
        )

        with self._spy_lookup(side_effect=error):
            decision, _step, _rspamd, _auth = self._run(ctx, "no action")

        assert decision == Decision.CONTINUE
        assert ctx.keep_out_of_junk is False
        assert ctx.is_spam is False

    def test_widget_submission_matches_no_rule(self):
        """A web form is unauthenticated by construction: exempt, like ARC."""
        ctx = self._ctx(
            factories.MailboxFactory(),
            spam_config=self._config(UNKNOWN_TO_SPAM),
            envelope={"origin": enums.InboundOrigin.WIDGET},
        )

        with self._spy_lookup() as mock_lookup:
            self._run(ctx, "no action")

        mock_lookup.assert_not_called()
        assert ctx.is_spam is False

    def test_warns_when_a_rule_lacks_inbound_auth(self, caplog):
        """Without inbound_auth every sender is unknown: tell the operator."""
        ctx = self._ctx(
            factories.MailboxFactory(),
            spam_config={"rspamd_url": RSPAMD_URL, "rules": [TRUSTED_TO_INBOX]},
        )

        with caplog.at_level(logging.WARNING):
            build_inbound_pipeline(ctx)

        assert "sender_trust rule without inbound_auth" in caplog.text

    def test_no_warning_without_a_sender_trust_rule(self, caplog):
        """No sender_trust rule, nothing to warn about."""
        ctx = self._ctx(
            factories.MailboxFactory(), spam_config={"rspamd_url": RSPAMD_URL}
        )

        with caplog.at_level(logging.WARNING):
            build_inbound_pipeline(ctx)

        assert "sender_trust" not in caplog.text

    def test_rspamd_auth_mode_calls_rspamd_once(self):
        """The rule fetches the result for the auth check, rspamd reuses it."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, SENDER)
        ctx = self._ctx(
            mailbox, spam_config=self._config(TRUSTED_TO_INBOX, inbound_auth="rspamd")
        )

        decision, _step, mock_rspamd, _auth = self._run(
            ctx, "reject", symbols=SENDER_DOMAIN_SIGNED
        )

        assert decision == Decision.CONTINUE
        assert mock_rspamd.call_count == 1
        assert ctx.is_spam is False
        assert ctx.postmark["spam"] == "likely"

    @pytest.mark.parametrize(
        "symbols,trusted",
        [
            # Another domain signed a From of a domain without DMARC: the
            # verdict is verified, yet anyone could have sent it.
            ({"R_DKIM_ALLOW": {"options": ["attacker.example:s=sel"]}}, False),
            # The From domain signed the message itself.
            (SENDER_DOMAIN_SIGNED, True),
            # DMARC passes: the signature is aligned with the From domain.
            (
                {
                    "R_DKIM_ALLOW": {"options": ["attacker.example:s=sel"]},
                    "DMARC_POLICY_ALLOW": {},
                },
                True,
            ),
        ],
    )
    def test_from_domain_must_have_sent_the_message(self, symbols, trusted):
        """A verified verdict alone does not prove who sent the From."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, SENDER)
        ctx = self._ctx(
            mailbox, spam_config=self._config(TRUSTED_TO_INBOX, inbound_auth="rspamd")
        )

        self._run(ctx, "reject", symbols=symbols)

        assert ctx.from_authenticated is trusted
        assert ctx.keep_out_of_junk is trusted
        assert ctx.is_spam is not trusted

    def test_rspamd_outage_matches_no_rule(self):
        """An unanswered auth check is no evidence: held for retry, not junked."""
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, SENDER)
        ctx = self._ctx(
            mailbox,
            spam_config=self._config(UNKNOWN_TO_SPAM, inbound_auth="rspamd"),
        )

        with (
            self._spy_lookup() as mock_lookup,
            patch(
                "core.mda.spam.call_rspamd",
                return_value=(None, "ConnectionError", None),
            ),
        ):
            decision, step = run_inbound_pipeline(build_inbound_pipeline(ctx), ctx)

        mock_lookup.assert_not_called()
        assert (decision, step) == (Decision.RETRY, "rspamd")
        assert ctx.is_spam is None

    def test_transient_rspamd_failure_is_retried(self):
        """One failed call holds the message: no verdict is drawn from it.

        Calling rspamd again in the same attempt could succeed, and would junk
        the correspondent the rule could not recognize, under an "unverified
        sender" banner the failed call left behind.
        """
        mailbox = factories.MailboxFactory()
        _write_to(mailbox, SENDER)
        ctx = self._ctx(
            mailbox, spam_config=self._config(TRUSTED_TO_INBOX, inbound_auth="rspamd")
        )

        with patch(
            "core.mda.spam.call_rspamd",
            side_effect=[
                (None, "ReadTimeout", None),
                ("reject", None, {"action": "reject", "symbols": SENDER_DOMAIN_SIGNED}),
            ],
        ) as mock_rspamd:
            decision, step = run_inbound_pipeline(build_inbound_pipeline(ctx), ctx)

        mock_rspamd.assert_called_once()
        assert (decision, step) == (Decision.RETRY, "rspamd")
        assert ctx.is_spam is None
        assert "auth" not in ctx.postmark

    @pytest.mark.parametrize(
        "global_rules,domain_rules,kept_out_of_junk",
        [
            # The domain opts in although the instance does not.
            ([], [TRUSTED_TO_INBOX], True),
            # The domain opts out although the instance opts in.
            ([TRUSTED_TO_INBOX], [], False),
        ],
    )
    def test_mail_domain_overrides_the_global_rules(
        self, global_rules, domain_rules, kept_out_of_junk
    ):
        """``rules`` follows the per-domain ``SPAM_CONFIG`` merge."""
        mailbox = factories.MailboxFactory()
        mailbox.domain.custom_settings = {"SPAM_CONFIG": {"rules": domain_rules}}
        mailbox.domain.save()
        _write_to(mailbox, SENDER)

        with override_settings(SPAM_CONFIG=self._config(*global_rules)):
            spam_config = mailbox.domain.get_spam_config()
        ctx = self._ctx(mailbox, spam_config=spam_config)
        self._run(ctx, "reject")

        assert ctx.keep_out_of_junk is kept_out_of_junk
        assert ctx.is_spam is not kept_out_of_junk
