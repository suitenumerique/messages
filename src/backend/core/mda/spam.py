"""Direction-agnostic spam-scanning primitives.

The rspamd ``/checkv2`` call and the hardcoded header-match rules live here,
independent of any pipeline, so both the inbound pipeline and (in the future)
outbound submission can scan a message. This module deliberately does NOT
interpret the rspamd action into a verdict/decision — that mapping is
direction-specific (inbound routes to Junk/defer/drop; outbound will block the
send), so it stays with each caller (see ``inbound_pipeline._make_rspamd_step``).
"""

# pylint: disable=broad-exception-caught

import logging
import re
from typing import Any, Callable, Dict, Optional, Tuple

import requests
from jmap_email import has_header
from jmap_email.types import JmapEmail

from core.mda.sender_trust.backends.base import SenderTrust
from core.mda.utils import headers_blocks

logger = logging.getLogger(__name__)


# Rule ``action`` -> normalized verdict token. ``spam``/``reject`` route to
# Junk; ``ham``/``no action`` force-deliver, skipping the later spam steps;
# ``inbox`` keeps the message out of Junk but still lets rspamd scan it (its
# Junk verdict becomes a "likely spam" banner, unless the antivirus raised it);
# ``drop`` discards the message with no Message row (maps to ``Decision.DROP``
# in the pipeline).
_RULE_ACTION_ALIASES = {
    "spam": "spam",
    "reject": "spam",
    "ham": "ham",
    "no action": "ham",
    "inbox": "inbox",
    "drop": "drop",
}


def _normalize_rule_action(action: Any) -> Optional[str]:
    """Normalize a rule's ``action`` to ``"spam"`` / ``"ham"`` / ``"inbox"`` /
    ``"drop"``.

    An empty/absent action defaults to ``"spam"``; an unrecognized action
    yields ``None`` so the caller skips the rule rather than guessing.
    """
    if action is None or (isinstance(action, str) and not action.strip()):
        return "spam"
    if not isinstance(action, str):
        return None
    return _RULE_ACTION_ALIASES.get(action.strip().lower())


def _rule_verdict(rule: Dict[str, Any], idx: int) -> Optional[str]:
    """Normalized action of a matching rule, ``None`` (logged) if unknown."""
    verdict = _normalize_rule_action(rule.get("action"))
    if verdict is None:
        logger.warning("Unknown action in spam rule #%d — skipping", idx)
    return verdict


def _arc_verdict_matches(
    condition: Any, arc: Optional[Dict[str, Any]], idx: int
) -> bool:
    """Whether an ``arc_verdict`` rule condition holds.

    The verdict is binary: ``"trusted"`` (valid chain sealed by an allowlisted
    sealer) or ``"untrusted"`` (everything else — no chain, an unlisted sealer,
    or a chain that failed to validate).

    A ``dnsfail`` result (a key lookup that didn't complete) is *indeterminate*
    and matches **neither** verdict: such a message claiming a trusted sealer is
    held for retry by the arc pipeline step before the rules run, and in
    best-effort mode (empty allowlist) it falls through unverified rather than
    being gated on a transient DNS error. An absent ``arc`` result (couldn't
    compute) likewise never matches — we never gate on what we couldn't decide.
    """
    cond = str(condition).strip().lower()
    if cond not in ("trusted", "untrusted"):
        logger.warning(
            "Unknown arc_verdict %r in spam rule #%d — skipping", condition, idx
        )
        return False
    if arc is None or arc.get("dnsfail"):
        return False
    trusted = bool(arc.get("trusted"))
    return trusted if cond == "trusted" else not trusted


def _sender_trust_matches(
    condition: Any,
    resolve: Optional[Callable[[], Optional[SenderTrust]]],
    idx: int,
) -> bool:
    """Whether a ``sender_trust`` rule condition holds.

    ``resolve`` looks the trust up, and is only called once a rule with a
    valid condition is reached, so a message an earlier rule decided costs no
    authentication check nor lookup. A trust it could not decide (``None``:
    the lookup failed, or the message is a widget submission) matches no
    condition, like an ARC ``dnsfail``.
    """
    cond = str(condition).strip().lower()
    if cond not in {level.value for level in SenderTrust}:
        # The rule position only: ``spam_config`` carries credentials, so its
        # values never reach the logs.
        logger.warning(
            "Unknown sender_trust condition in spam rule #%d — skipping", idx
        )
        return False
    if resolve is None:
        return False
    trust = resolve()
    return trust is not None and trust == cond


def check_hardcoded_rules(
    parsed_email: JmapEmail,
    spam_config: Dict[str, Any],
    arc: Optional[Dict[str, Any]] = None,
    sender_trust: Optional[Callable[[], Optional[SenderTrust]]] = None,
) -> Optional[str]:
    """Apply the per-domain ``rules`` list; return the first matching rule's
    normalized action — ``"spam"`` (Junk), ``"ham"`` (deliver), ``"inbox"``
    (no Junk over the spam score, still scanned) or ``"drop"`` (discard) — or
    ``None`` if nothing matched.

    Rules are evaluated in list order (first match wins) and are of three
    kinds:
      - ``header_match`` / ``header_match_regex``: matched only against headers
        from trusted relay blocks (see ``trusted_relays``).
      - ``arc_verdict``: matched against the pre-computed ``arc`` relay-trust
        result (``trusted`` / ``untrusted``). The caller must pass ``arc``; a
        rule referencing it when none was computed simply never matches.
      - ``sender_trust``: matched against the recipient mailbox's trust in the
        sender (``trusted`` / ``unknown``), looked up on demand through the
        ``sender_trust`` callable. Without one, such a rule never matches.
    """
    rules = spam_config.get("rules", [])
    for idx, rule in enumerate(rules):
        if not isinstance(rule, dict):
            continue

        # ARC relay-trust condition — evaluated against the pre-computed
        # crypto/DNS result, not the header blocks.
        arc_condition = rule.get("arc_verdict")
        if arc_condition:
            if _arc_verdict_matches(arc_condition, arc, idx):
                verdict = _rule_verdict(rule, idx)
                if verdict is not None:
                    return verdict
            continue

        trust_condition = rule.get("sender_trust")
        if trust_condition:
            if _sender_trust_matches(trust_condition, sender_trust, idx):
                verdict = _rule_verdict(rule, idx)
                if verdict is not None:
                    return verdict
            continue

        header_match = rule.get("header_match") or rule.get("header_match_regex")
        if not header_match:
            continue
        if ":" not in header_match:
            # Log the rule position, not its raw value: ``spam_config``
            # also carries spam-service credentials, so we never echo
            # values read from it into logs.
            logger.warning(
                "Invalid header_match format (missing colon) in spam rule #%d", idx
            )
            continue
        key, raw_value = header_match.split(":", 1)
        key = key.lower().strip()
        # For a literal ``header_match`` we compare case-insensitively by
        # lowercasing both sides. For ``header_match_regex`` we must NOT
        # lowercase the pattern (it would change semantics, e.g. ``\D``→``\d``);
        # the regex is matched against the original header value with
        # ``re.IGNORECASE`` instead.
        is_regex = not rule.get("header_match")
        pattern = raw_value.strip()
        value = pattern.lower()

        # ``Return-Path`` is baked into block 0 by the MDA from the *envelope*
        # MAIL FROM, which is unauthenticated (a spammer sets it freely at SMTP
        # time; the widget uses a raw form field) and unverified at this layer
        # (no SPF/DMARC). Matching it as a trusted header would let a spoofed
        # sender satisfy an ``action: ham`` allowlist and bypass the spam
        # steps, so it is never eligible for a hardcoded-rule match.
        if key == "return-path":
            logger.warning(
                "Ignoring spam rule #%d: 'return-path' is a spoofable envelope "
                "value and cannot be used as a trusted header_match",
                idx,
            )
            continue

        # Existence check first; the trusted value is read from the
        # Received-bounded blocks below.
        if not has_header(parsed_email, key):
            continue

        # Trust window is "block 0 (our MTA's Received + headers above it)
        # + N upstream relay blocks". Default 0: a sender can prepend
        # their own Received lines (landing in block 1+), so trusting
        # those by default would let them forge an allowlist match.
        # Slicing beyond list length is fine — yields all blocks.
        trusted_relays = spam_config.get("trusted_relays", 0)
        blocks_to_check = trusted_relays + 1
        found_value = None
        for block in headers_blocks(parsed_email)[:blocks_to_check]:
            if key in block and block[key]:
                # Blocks are ordered most-recent → oldest; first match wins.
                found_value = block[key][0]
                break
        if found_value is None:
            continue

        header_value_original = (
            found_value if isinstance(found_value, str) else str(found_value)
        ).strip()
        if not is_regex:
            is_match = header_value_original.lower() == value
        else:  # header_match_regex
            try:
                is_match = (
                    re.fullmatch(pattern, header_value_original, re.IGNORECASE)
                    is not None
                )
            except re.error:
                # Skip a malformed rule rather than aborting the whole spam
                # check. Log the rule position only, never the value —
                # ``spam_config`` may carry secrets.
                logger.warning("Invalid regex in spam rule #%d — skipping", idx)
                continue
        if is_match:
            verdict = _rule_verdict(rule, idx)
            if verdict is not None:
                return verdict
    return None


def call_rspamd(
    raw_data: bytes,
    spam_config: Dict[str, Any],
    envelope: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[str], Optional[str], Optional[Dict[str, Any]]]:
    """POST raw RFC-822 bytes to rspamd's ``/checkv2``.

    The SMTP ``envelope`` (MAIL FROM, RCPT TO, connecting IP / HELO / rDNS)
    is forwarded via rspamd's documented scan headers
    (``From``/``Rcpt``/``IP``/``Helo``/``Hostname``, and
    ``TLS-Version``/``TLS-Cipher`` when the session was encrypted) so envelope-based checks
    — SPF, DNS RBLs, the Return-Path-vs-From mismatch symbols — score against
    the real peer. Without them rspamd sees an empty envelope and SPF/RBL
    degrade to no-ops.

    Returns ``(action, error_message, result_dict)``. ``action`` is the raw
    rspamd action string (e.g. "no action", "add header", "reject", …) — this
    function does NOT interpret it; the whole action → verdict/decision mapping
    lives with each caller. ``action`` is ``None`` when rspamd is not
    configured or on error (the ``error_message`` channel distinguishes the
    two); errors are swallowed so a flaky rspamd never blocks delivery.
    """
    url = spam_config.get("rspamd_url")
    if not url:
        logger.debug("SPAM_CONFIG.rspamd_url not configured, skipping rspamd")
        return None, None, None

    headers = {"Content-Type": "message/rfc822"}
    auth = spam_config.get("rspamd_auth")
    if auth:
        headers["Authorization"] = auth

    # Forward the SMTP envelope as rspamd scan headers. Only send the fields
    # we actually have (widget/internal mail carry no HELO/rDNS); an empty
    # value would read as a genuinely empty envelope and skew scoring. HELO
    # and hostname are attacker-influenced, so strip CR/LF to prevent header
    # injection into the rspamd request.
    #
    # Sent as UTF-8 bytes: an SMTPUTF8 address is UTF-8 on the wire, and a str
    # header value is encoded as latin-1 by http.client, which raises on
    # anything outside it. That exception read as an rspamd outage and held
    # the message for the whole deferral window. ``replace`` because a HELO can
    # carry bytes that are not UTF-8 at all.
    for header_name, envelope_key in (
        ("From", "mail_from"),
        ("Rcpt", "rcpt_to"),
        ("IP", "ip"),
        ("Helo", "helo"),
        ("Hostname", "hostname"),
        # Absent for a session in clear: rspamd then knows there was no TLS.
        ("TLS-Version", "tls_version"),
        ("TLS-Cipher", "tls_cipher"),
    ):
        value = (envelope or {}).get(envelope_key)
        if value:
            cleaned = str(value).replace("\r", "").replace("\n", "")
            headers[header_name] = cleaned.encode("utf-8", "replace")

    try:
        response = requests.post(
            f"{url}/checkv2", data=raw_data, headers=headers, timeout=10
        )
        response.raise_for_status()
        result = response.json()
    except (requests.exceptions.RequestException, ValueError) as exc:
        # Network failures, non-2xx (raise_for_status), and a non-JSON
        # body (ValueError covers JSONDecodeError) all funnel here. We
        # don't let a flaky rspamd block delivery — surface the error via the
        # error_message channel and let the caller decide (the inbound step
        # RETRYs rather than failing open).
        logger.exception("Error calling rspamd: %s", exc)
        # Return a stable, sanitized token (exception class name only) — the
        # full detail is logged locally above; the message can carry the
        # endpoint URL / other details and is echoed downstream.
        return None, type(exc).__name__, None
    except Exception as exc:
        logger.exception("Unexpected error calling rspamd: %s", exc)
        return None, type(exc).__name__, None

    if not isinstance(result, dict):
        logger.warning("rspamd returned non-object body: %r", result)
        return None, "rspamd returned non-object body", None

    action = result.get("action", "")
    score = result.get("score", 0.0)
    logger.info("Rspamd: action=%s score=%.2f", action, score)
    return action, None, result
