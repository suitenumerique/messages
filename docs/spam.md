# Spam & sender-authentication processing

This document describes how Messages classifies inbound mail as spam or forged,
how that classification is configured (globally or per mail domain), how it can
be extended (native rspamd, header rules, custom webhooks, or an upstream MX
gateway), and how the results are surfaced to users.

## Overview

Every externally-received message runs through an **inbound pipeline** before it
is delivered. The pipeline is assembled per recipient mailbox and, for external
mail, runs these steps in order:

1. **Before-spam webhooks** (`message.inbound`) — user/integration webhooks that
   may drop, defer, or pre-decide the spam verdict.
2. **ARC** — holds (`RETRY`) a message whose *trusted* ARC seal couldn't be
   verified because of a DNS failure (only when `trusted_arc_sealers` is set).
   See [ARC relay-trust](#arc-relay-trust).
3. **Hardcoded rules** — deterministic `header_match` rules **and** `arc_verdict`
   relay-trust rules from config.
4. **rspamd** — native `/checkv2` scan.
5. **Inbound authentication**: DKIM/DMARC verdict (SPF feeds DMARC).
6. **After-spam webhooks** (`message.delivering`, then `message.delivered`).

Each step returns a `Decision` (`CONTINUE` / `RETRY` / `DROP`) and may set the
spam verdict. The verdict is a tri-state `ctx.is_spam`: `None` (undecided) until
a step decides it; **the last decisive step wins**, and the hardcoded-rules and
rspamd steps are skipped entirely once a verdict already exists. This lets a
before-spam webhook, an internal-origin short-circuit, or a header rule pre-empt
rspamd.

Two distinct outcomes are produced:

- **`is_spam` (boolean)** — routes the message to the **Junk** view and
  suppresses auto-reply and push notifications. Set only by high-confidence
  signals (rspamd `quarantine`/`reject`, a matching `spam` rule, or a webhook
  override).
- **Graded UI markers** (`postmark["spam"]` = `"possible"` / `"likely"`) — the
  message still lands in the inbox but shows a "may be / likely spam" banner.

Internal mailbox-to-mailbox mail and selfcheck probes are trusted: the task
pre-sets `is_spam = False` and the pipeline omits the spam and auth steps
(webhooks still fire, so consumers can't tell the difference).

> Implementation: `core/mda/inbound_pipeline.py` (pipeline), `core/mda/spam.py`
> (rspamd + rules), `core/mda/inbound_auth.py` (DKIM/DMARC),
> `core/mda/inbound_tasks.py` (task wrapper). Webhooks are documented in
> [webhooks.md](./webhooks.md).

## rspamd native integration

Messages talks to rspamd over HTTP. The reference deployment ships an **MPA**
container (rspamd engine + nginx proxy, see `src/mpa/`) that exposes the
`/checkv2` endpoint.

On each external message, `call_rspamd()` POSTs the raw RFC-822 bytes to
`{rspamd_url}/checkv2` (`Content-Type: message/rfc822`, 10 s timeout), optionally
with an `Authorization` header, and forwards the SMTP envelope as rspamd scan
headers (`From`→`mail_from`, `Rcpt`→`rcpt_to`, `IP`→`ip`, `Helo`→`helo`,
`Hostname`→`hostname`) so rspamd can evaluate SPF, reputation, etc.

Messages **does not interpret the rspamd score**. It reads back rspamd's
`action` and maps it to a delivery outcome. This is the single source of truth
for that mapping:

| rspamd `action`            | Outcome                                                        |
|----------------------------|---------------------------------------------------------------|
| `no action`                | Deliver to inbox, not spam                                     |
| `greylist`, `soft reject`  | `RETRY` — held and re-tried (temporary defer, see below)      |
| `add header`               | Deliver to inbox, UI marker `spam = "possible"`               |
| `rewrite subject`          | Deliver to inbox, UI marker `spam = "likely"`                 |
| `quarantine`, `reject`     | `is_spam = True` → **Junk** (reject can't be honored at SMTP time, so it lands in Junk) |
| `discard`                  | `DROP` — accepted and silently blackholed, no bounce          |
| unknown / unmapped         | Deliver to inbox                                               |

If rspamd is **not configured** (`rspamd_url` absent), the step is a no-op and
the verdict is left to other steps. If rspamd is configured but **errors or is
unreachable**, the message is **held for `RETRY` (fail-closed, never
fail-open)** rather than delivered unchecked — see deferral below.

DKIM/DMARC symbols from the same `/checkv2` response are reused by the inbound
authentication step (below) when it runs in `rspamd` mode, so a message is only
scanned once.

## Configuration: global and per-domain

Spam behavior is driven by a single `SPAM_CONFIG` dictionary.

- **Global** — the `SPAM_CONFIG` Django setting (env var `SPAM_CONFIG`, a
  JSON/dict value, default `{}`).
- **Per mail domain** — a `MailDomain` may override any subset of keys via
  `MailDomain.custom_settings["SPAM_CONFIG"]`. Resolution is a shallow
  key-by-key merge over the global config:

  ```python
  spam_config = settings.SPAM_CONFIG.copy()
  if maildomain.custom_settings and "SPAM_CONFIG" in maildomain.custom_settings:
      spam_config.update(maildomain.custom_settings["SPAM_CONFIG"])
  ```

  (`MailDomain.get_spam_config()`, resolved at delivery time from the recipient
  mailbox's domain.)

There is **no per-mailbox spam configuration** — the effective scope is
global → mail domain. (A future enhancement could add a per-mailbox layer.)

### `SPAM_CONFIG` keys

| Key              | Type   | Meaning |
|------------------|--------|---------|
| `rspamd_url`     | string | Base URL of the rspamd HTTP endpoint (`/checkv2` is appended). Omit to disable rspamd. |
| `rspamd_auth`    | string | Optional value for the `Authorization` header sent to rspamd. |
| `inbound_auth`   | string | Sender-auth backend: `native`, `rspamd`, `arc`, or `authentication-results`. Omit/empty to disable DKIM/DMARC checks. |
| `inbound_auth_shadow` | string | A second sender-auth backend evaluated and logged only, for comparison (see [Shadow evaluation](#shadow-evaluation)). |
| `trusted_relays` | int    | Number of sender-side `Received`/`Authentication-Results` blocks to trust, counting from the boundary our own MTA prepends. Default `0` (trust only our own hop). Raise this when a fixed upstream gateway sits in front. Not used by `inbound_auth: "arc"`. |
| `trusted_arc_sealers` | list | ARC sealer `d=` allowlist. **Fail closed: `[]` (or absent) trusts nothing** — you must list your sealers. Used by `inbound_auth: "arc"` and by `arc_verdict` rules, and enables the ARC `RETRY`-on-DNS-failure hold (see [ARC relay-trust](#arc-relay-trust)). |
| `rules`          | list   | Ordered rules — `header_match` / `header_match_regex` **or** `arc_verdict` trust conditions — with action `spam` / `ham` / `drop` (see below). |

### Related settings

| Setting                             | Default        | Meaning |
|-------------------------------------|----------------|---------|
| `SPAM_CONFIG`                       | `{}`           | Global spam config dict (above). |
| `MESSAGES_INBOUND_DEFERRAL_MAX_AGE` | `172800` (48h) | Max time a message may be held on `RETRY` before it is force-delivered flagged (see deferral). |

> Note: there are no dedicated `RSPAMD_*` env vars — the rspamd URL and auth
> live inside `SPAM_CONFIG` (`rspamd_url`, `rspamd_auth`).

## Sender authentication (DKIM / DMARC)

The inbound-auth step produces a **sender-auth verdict** independent of the spam
verdict, stored in `postmark["auth"]` and surfaced in the UI (below):

- `fail` → the message is a likely **forgery** (DMARC fail).
- `none` → the sender's identity **could not be verified** (DKIM not passing,
  no enforceable DMARC).
- `weak` (`native` only) → the From domain **signed it with a key too weak to
  trust**: an aligned signature verifies, but only with an RSA key below
  `MESSAGES_DKIM_VERIFY_MIN_RSA_KEY_SIZE`.
- verified → nothing recorded (no banner).

The backend is selected by `SPAM_CONFIG["inbound_auth"]`:

- **`native`**: full local DKIM + SPF + DMARC evaluation, no rspamd needed.
  See [Native mode](#native-mode-dkim--spf--dmarc).
- **`rspamd`** — read DKIM/DMARC **symbols** from the rspamd `/checkv2` result
  (reusing the spam-step scan).
- **`arc`** — read `dkim=`/`dmarc=` from the `ARC-Authentication-Results` that a
  **trusted sealer** cryptographically sealed (RFC 8617). Plaintext headers are
  never read; an unsealed or untrusted-sealed message is `none`. See
  [ARC relay-trust](#arc-relay-trust).
- **`authentication-results`** — parse `dkim=`/`dmarc=` from the
  `Authentication-Results` header(s) added by trusted upstream relays (bounded
  by `trusted_relays`). Use this when an upstream MX gateway already does
  authentication.

### rspamd symbol → outcome (mode `rspamd`)

| Check | Symbols → `pass`        | Symbols → `fail`                                                             | Symbols → `undecided` | Symbols → `none`          |
|-------|-------------------------|------------------------------------------------------------------------------|-----------------------|---------------------------|
| DKIM  | `R_DKIM_ALLOW`, aligned | `R_DKIM_REJECT`, `R_DKIM_PERMFAIL`, `R_DKIM_TEMPFAIL`, `DKIM_INVALID`         |                       | `R_DKIM_NA`, `DKIM_NA`, unaligned `R_DKIM_ALLOW` |
| DMARC | `DMARC_POLICY_ALLOW`    | `DMARC_POLICY_REJECT`, `DMARC_POLICY_QUARANTINE`                              | `DMARC_DNSFAIL`, `DMARC_BAD_POLICY` | `DMARC_NA` |

In `arc` and `authentication-results` modes, `dmarc=temperror` and
`dmarc=permerror` are `undecided`.

DMARC: `fail` wins over `undecided`, which wins over `pass`, which wins over
`none`. DKIM is `pass` when one
valid signature **aligns** with the `From:` domain (relaxed: same
organizational domain), whatever other signatures say: a mailing list breaking
an extra signature must not hide the author's. The signing domain is read from
the `R_DKIM_ALLOW` options in `rspamd` mode, and from the `header.d` (or
`header.i`) of the same `dkim=pass` result in `arc` and
`authentication-results` modes; a pass with no signing domain is not aligned.

In `rspamd` and `authentication-results` modes, which DKIM keys are trusted
is the upstream verifier's call, not `MESSAGES_DKIM_VERIFY_MIN_RSA_KEY_SIZE`:
rspamd accepts ed25519 keys, RSA keys of 1024 bits or more, and keys in
testing mode (`t=y`) or for any service type (`s=`), with no option to change
that.

Final rule (every backend): a DMARC `fail` yields **forged** (`auth = "fail"`);
otherwise an aligned signature that only verifies with a short RSA key yields
**weak** (`auth = "weak"`, native mode); otherwise if DMARC is `undecided` or
DKIM is not an aligned `pass`, **unverified** (`auth = "none"`); otherwise
verified. A DMARC lookup that
failed, or a broken record, is not a forgery, but it does not tell us the
`adkim` the domain asks for. A message with several `From:` domains, or a
repeated header field that may occur only once (`From:`, `Sender:`,
`Reply-To:`, `To:`, `Cc:`, `Bcc:`, `Subject:`, `Date:`, `Message-ID:`,
`In-Reply-To:`, `References:`, `MIME-Version:`, `Content-Type:`,
`Content-Transfer-Encoding:`), is never verified: the UI shows the first
field, while a DKIM signature covers the last one. Apart from `From:`, the
From domain is still evaluated, so a DMARC fail still shows as forged.

> **SPF is not surfaced as a standalone verdict.** It feeds DMARC (natively in
> `native` mode, inside rspamd in `rspamd` mode). The user-facing auth verdict
> is DKIM + DMARC only.

### Native mode (DKIM + SPF + DMARC)

Everything is computed in the backend; every DNS lookup goes through the
resolver selected by `DNS_RESOLVER_BACKEND` (see [env.md](./env.md#dns-resolution)).

- **DKIM**: only `DKIM-Signature`s whose `d=` shares the From domain's
  organizational domain are verified: no other can align, and each costs a
  key lookup that would eat into the DNS budget before the DMARC lookup. Up
  to 5 of them per message; those past the cap are reported `permerror`
  unchecked, so junk signatures cannot make a forgery undecided. Each yields
  `pass` /
  `fail` / `temperror` (key lookup did not complete, or its DNSSEC
  validation failed: bogus data is not the owner's key, but no proof of an
  absent one either) / `policy` / `permerror`. Only RSA keys are trusted. An
  ed25519 key (RFC 8463; a local policy following the December 2026 NSA
  post-quantum advisory), an RSA key
  below 1024 bits (RFC 8301), a key in testing mode (`t=y`, RFC 6376 3.6.1),
  one whose `s=` lists neither `*` nor `email`, one whose `h=` excludes
  `sha256`, a key over 8192-bit RSA size, or an RSA public exponent that is
  even, below 3 or over 256 bits (verification is pure Python) is
  refused like an absent key: the
  signature is `fail`, so a junk signature pointing at such a key cannot make
  a forgery undecided. An RSA key from 1024 bits up to
  `MESSAGES_DKIM_VERIFY_MIN_RSA_KEY_SIZE` (excluded) is still checked: a
  signature that verifies with it is `policy` (RFC 8601: not acceptable to
  us), one that does not is `fail`. A signature is `permerror` without any key
  lookup when its header does not parse, when `h=` does not sign `From` (it
  could be replayed under any From), when it uses `rsa-sha1` (RFC 8301), or
  when it is too
  costly for dkimpy to check: a header over 8 KB or more than 200 `h=`
  entries (rspamd allows 1000, too slow in Python). It is `permerror` too
  when it verifies but its `l=` does not cover the whole body (the rest is
  unsigned), when dkimpy chokes on it in a way it does not report as a failed
  signature, and every signature is when the message holds a CR not
  followed by LF: dkimpy and the parser that displays the message would
  then read different headers. A selector that cannot
  form a DNS name (non-ASCII, label over 63 octets) is `fail`, not
  `temperror`. Key lookups go through the shared DNS
  cache. The DKIM outcome is `pass` only for a passing signature whose `d=`
  **aligns** with
  the `From:` domain, in the `adkim` mode the From domain's DMARC record asks
  for (relaxed by default: same organizational domain, per the Public Suffix
  List). A `From:` with several distinct domains, or a repeated header field
  that may occur once, is never verified (RFC 7489 6.6.1).
- **SPF**: RFC 7208 `check_host()` on the SMTP envelope: client IP, MAIL FROM
  (or HELO for a null sender). Evaluated only for mail our MTA received
  (`origin == "mta"`), and **skipped when `trusted_relays` > 0**: the SMTP peer is
  then the upstream gateway, not the sender. The `exp` modifier is never
  fetched. Limits are enforced as `permerror` (30 DNS-querying terms like
  rspamd, where RFC 7208 says 10, so a record rspamd passes is not called
  forged after switching; 2 terms with a void lookup, an `mx` term counting
  once however many of its hosts lack an address; 10 MX hosts). SPF stops
  starting lookups after 20 s (`temperror`);
  the whole native evaluation (DKIM, SPF, DMARC) stops starting lookups
  after `DNS_RESOLVER_INBOUND_AUTH_BUDGET` (30 s), so a slow nameserver holds a
  worker for at most that plus one `DNS_RESOLVER_MAX_RESOLUTION_TIME`. A
  lookup SPF tolerates failing (a `ptr` name) still ends in `temperror` once
  that budget is spent. ARC is verified apart (see
  [ARC relay-trust](#arc-relay-trust)), bounded by its own cap of 8 key
  lookups. Names built from a macro that changes with each message
  (`%{s}`, `%{l}`, `%{i}`, `%{p}`, `%{h}`) bypass the shared DNS cache.
  SPF only runs when it can change the verdict: the From domain enforces
  quarantine or reject, no aligned DKIM signature passed or is `temperror`, and
  the MAIL FROM (or HELO) domain aligns with From. Otherwise it is skipped and
  shows as `spf=None` in the `Native auth:` log line.
- **DMARC**: RFC 7489, policy discovered at `_dmarc.<From domain>`, then at
  its organizational domain (where `sp` applies). Passes on an aligned passing
  DKIM signature **or** an aligned SPF `pass` (`aspf`).

| DMARC evaluation | Native DMARC outcome |
|---|---|
| aligned DKIM or SPF pass | `pass` |
| fail, requested policy `quarantine` / `reject` | `fail` → **forged** |
| fail, requested policy `none` (or an invalid or missing `p`, or an invalid `sp` / `np`: RFC 9989 4.10) | `none` |
| no aligned pass, but an aligned `policy` signature (verifies with a short RSA key) | `undecided` → **weak** (the domain signed it, we do not trust its key) |
| undecided: the policy lookup, or an aligned signature's key lookup, did not complete; aligned SPF is `temperror` (a `permerror` is not temporary, RFC 7489 6.6.2, as in rspamd); SPF was not evaluated (no SMTP peer, or `trusted_relays` > 0) | `undecided` → **unverified** (never forged on something we could not establish) |
| no DMARC record, or more than one | none: DKIM alone decides |

The requested policy is deterministic: `pct` below 100 and RFC 9989's `t=y` are
read as "not selected", i.e. the next weaker policy (`reject` → `quarantine`,
`quarantine` → `none`). So `p=reject; pct=10` still flags, `p=quarantine; pct=50`
does not.

A DMARC pass through aligned SPF alone, with no aligned DKIM signature, is
shown as `none` (unverified), not verified: the final rule above wants DKIM,
the same as in `rspamd` mode.

> **These two choices are provisional** and may evolve once native mode has
> been compared with rspamd on real traffic (see
> [Shadow evaluation](#shadow-evaluation)).

**Forwarded mail.** Mailing lists and forwarders break SPF by design and DKIM
often, so legitimate forwarded mail from a `p=reject` domain fails DMARC on
arrival (most lists rewrite `From:` to avoid exactly this). When
`trusted_arc_sealers` is set, a `dmarc=pass` sealed by a trusted sealer
overrides the forgery verdict (RFC 7489 6.7, "trusted forwarder"): the message
is then `none` (unverified) rather than forged. The sealed
`ARC-Authentication-Results` must carry exactly one `dmarc=` result, and its
`header.from` must be our From domain. The chain is verified once per message,
by the pipeline's ARC step, whenever its outermost sealer is on the allowlist;
the override only reads it for a message that would otherwise be forged.

**DNS volume.** SPF, DMARC and inbound DKIM key answers are about third-party
senders, so they are cached in Redis for their TTL, capped by
`DNS_RESOLVER_CACHE_MAX_TTL` (default 300 s); NXDOMAIN/NODATA for
`DNS_RESOLVER_CACHE_NEGATIVE_TTL` (60 s); SERVFAIL and timeouts for
`DNS_RESOLVER_CACHE_FAILURE_TTL` (30 s, RFC 9520), except a timeout cut short
by `DNS_RESOLVER_INBOUND_AUTH_BUDGET`. The outbound check of our own DKIM key
is not cached.

### Shadow evaluation

`SPAM_CONFIG["inbound_auth_shadow"]` names a second mode evaluated after the
primary one. Its verdict is only logged, never stored or shown:

```
Inbound auth shadow: message=<id> rspamd=verified native=fail MISMATCH
```

Use it to compare `native` against `rspamd` on real traffic before switching
(`{"inbound_auth": "rspamd", "inbound_auth_shadow": "native"}`). A shadow
error is logged and does not affect delivery.

## ARC relay-trust

[ARC](https://datatracker.ietf.org/doc/html/rfc8617) (Authenticated Received
Chain) lets an intermediary that observed a message's original authentication
**cryptographically seal** that observation, so a downstream receiver can trust
it even after forwarding breaks SPF/DKIM. Messages uses ARC two ways, both keyed
off one allowlist, `trusted_arc_sealers`:

- **`trusted_arc_sealers`** — the `d=` domains whose seals we trust (subdomains
  match). **Fail closed:** `[]` (or absent) trusts *nothing* — anyone can
  produce a valid ARC seal, so you must list the sealers you trust. Trust is
  granted only when the chain is `cv=pass` **and** the outermost sealer is on
  the allowlist. The sealer is the outermost `ARC-Seal` `d=`, and the
  `ARC-Message-Signature` of that instance must carry the same `d=`: only the
  seal covers the `ARC-Authentication-Results`, so a trusted AMS under
  someone else's seal vouches for nothing (as in rspamd). ARC headers over
  8 KB are refused unverified, and so is a message holding a CR not followed
  by LF. Sealer keys follow the DKIM key rules of native mode (no ed25519,
  `MESSAGES_DKIM_VERIFY_MIN_RSA_KEY_SIZE`, no testing mode, size and exponent
  caps): a refused key leaves the chain untrusted, without a hold.

The result is a **binary verdict** (`core/mda/arc.py`):

| `arc_verdict` | Meaning |
|---|---|
| `trusted` | `cv=pass` **and** sealed by an allowlisted sealer |
| `untrusted` | everything else — no ARC chain, a chain from an unlisted sealer, or a chain that fails to validate |

> **We only verify seals we could trust.** If the allowlist is empty, or the
> message's outermost sealer is not on it, the chain is `untrusted` regardless of
> validity, so we skip crypto + DNS entirely. Attacker-controlled mail (which
> never names a trusted sealer) therefore triggers **zero** DNS traffic, and a
> forged chain claiming a trusted sealer is capped at 20 instances before we
> refuse to verify.

**1. As a sender-auth verdict** (`inbound_auth: "arc"`) — `dkim`/`dmarc` are read
from the trusted sealer's sealed `ARC-Authentication-Results`; untrusted/unsealed
→ `none`. See [Sender authentication](#sender-authentication-dkim--dmarc).

**2. As a gating rule** — an `arc_verdict` rule acts on the verdict:

```jsonc
{ "arc_verdict": "untrusted", "action": "drop" }   // discard (no Message)
{ "arc_verdict": "untrusted", "action": "spam" }   // route to Junk
{ "arc_verdict": "trusted",   "action": "ham"  }   // allowlist trusted mail
```

Rules are evaluated in list order (first match wins), so an `arc_verdict` rule
composes with the header rules in the same `rules` list. A `dnsfail` (below) is
indeterminate and matches **neither** verdict.

### DNS failures hold, they don't fail open

`dnsfail` is an **internal, transient** signal — never an `arc_verdict` value. A
key-record lookup that doesn't complete (timeout / SERVFAIL) is
**indeterminate**, not a forgery. A *settled* answer (NXDOMAIN, NODATA, a name
that cannot be formed, a selector with no key record) is not held: the seal can
never validate, so it is `untrusted` at once. At most 8 key lookups are made
per message; past that, lookups are refused as "no key". Because we only
verify seals from a listed sealer, a `dnsfail` only ever arises for a message
**claiming one of your trusted sealers**. Such a message is held for retry
(`Decision.RETRY`) by the `arc` pipeline step — never delivered unverified,
never dropped. The hold is bounded by `MESSAGES_INBOUND_DEFERRAL_MAX_AGE` (48h
default). **Past the window** the seal is deemed unresolvable (our own relay's
DNS works, so a key that never resolved for 48h is treated as bogus) and
reclassified to a definite `untrusted` verdict — so the `arc_verdict` rules then
apply (an `untrusted` → `drop`/`spam` rule fires) rather than force-delivering it.

> **Widget submissions are exempt.** Messages from a widget channel's web form
> carry no seal by construction, so the arc step and `arc_verdict` rules skip
> them — an `untrusted` → `drop` rule never discards first-party form traffic.
> (rspamd and `header_match` rules still apply.) If no widget channel exists,
> no widget-origin mail exists in the first place.

> **Fail closed:** an empty `trusted_arc_sealers` trusts nothing — with
> `inbound_auth: "arc"` every message is then `none` (unverified), and an
> `arc_verdict: "untrusted"` rule matches every non-widget message (widget
> submissions stay exempt, per above). **Populate the allowlist**
> (it may list several sealers, e.g. an external relay plus an internal gateway)
> to actually trust anything.

> **Single-relay assumption:** the sealed `ARC-Authentication-Results` is read
> from the **outermost** ARC instance — correct for one trusted relay in front of
> you. With two or more sealing hops the outermost AAR reflects the *last* hop's
> re-evaluation (which may show `dkim=fail` for legitimately forwarded mail),
> collapsing to `none` rather than recovering the origin verdict from an inner
> instance. This fails safe (never a false "verified") and is a deliberate
> limitation, not a bug.

### Examples

Public MX, accept only trusted-ARC-sealed mail, junk the rest:

```jsonc
{
  "inbound_auth": "arc",
  "trusted_arc_sealers": ["relay.example"],
  "rules": [{ "arc_verdict": "untrusted", "action": "spam" }],
  "rspamd_url": "http://rspamd:11334/checkv2"
}
```

Third-party MX relay, ARC mandatory + honor the relay's `X-Spam` verdict. The
relay is your published MX: it scans mail, ARC-seals it (`d=relay.thirdparty.example`),
stamps `X-Spam-*` headers, then forwards to your MTA.

```jsonc
{
  // Sender-auth banner comes from the relay's sealed results.
  "inbound_auth": "arc",
  "trusted_arc_sealers": ["relay.thirdparty.example"],

  // The relay adds one hop in front of our MTA, so its X-Spam / Received
  // headers land in block 1. Trust block 0+1 (raise if it chains more hops).
  "trusted_relays": 1,

  "rules": [
    // 1. ARC mandatory: discard anything the relay didn't seal. First, so
    //    unsealed mail dies before any of its headers are trusted.
    { "arc_verdict": "untrusted", "action": "drop" },
    // 2. Honor the relay's verdict — safe because rule 1 guarantees every
    //    surviving message came through the relay.
    { "header_match": "X-Spam-Flag: YES", "action": "spam" }
  ]
  // No rspamd_url: the relay already scans.
}
```

Because `trusted_arc_sealers` is non-empty, a DNS failure verifying the relay's
seal **holds** the message (RETRY) instead of dropping it — a relay-DNS outage
never silently discards legitimate mail. Prefer `"action": "spam"` over `"drop"`
in rule 1 while validating the setup, then tighten to `drop`.

## Hardcoded rules

`SPAM_CONFIG["rules"]` is an ordered list of deterministic rules, evaluated
before rspamd. The first matching rule decides the verdict. Each rule has exactly
one condition plus an `action`:

| Field                | Meaning |
|----------------------|---------|
| `header_match`       | Literal `Header-Name: value` (case-insensitive). Must contain a colon. |
| `header_match_regex` | Regex alternative, full-match, case-insensitive. |
| `arc_verdict`        | ARC relay-trust condition — `trusted` / `untrusted` (see [ARC relay-trust](#arc-relay-trust)). |
| `action`             | `spam` / `reject` → mark spam; `ham` / `no action` → mark not-spam; `drop` → discard the message (no `Message` row). Default `spam`. |

Header rules honor `trusted_relays`: only headers within the trusted window (the
most recent `trusted_relays + 1` header blocks, newest first) are considered, so
a spammer can't forge a header that an upstream you trust would have stripped or
overwritten. The `Return-Path` header is always ignored (spoofable envelope
value). `arc_verdict` conditions ignore `trusted_relays` — they use the
cryptographic chain, not header position.

This is the primary mechanism for **honoring the verdict of an upstream filter**
(next section).

## Upstream / edge MX filtering ("en amont")

Many deployments put a dedicated anti-spam gateway **in front of** Messages at
the MX edge — it scans mail before it ever reaches a mailbox and typically
stamps its verdict into a header (e.g. `X-Spam-Flag: YES`) and/or adds its own
`Authentication-Results`. Messages accommodates this without any native scanning
of its own:

1. **Trust the gateway's position.** Set `trusted_relays` to the number of hops
   the gateway adds, so its headers fall inside the trusted window and forged
   copies from further upstream are ignored.
2. **Honor its spam verdict** with a hardcoded rule, e.g.:

   ```json
   {
     "SPAM_CONFIG": {
       "trusted_relays": 1,
       "rules": [
         { "header_match_regex": "X-Spam-Flag:\\s*YES", "action": "spam" }
       ]
     }
   }
   ```

   (Set globally or per mail domain, e.g. only for domains whose MX points at the
   gateway.)
3. **Honor its authentication results** by setting
   `inbound_auth: "authentication-results"` so the gateway's DKIM/DMARC checks
   drive the sender-auth verdict instead of re-checking locally.

You can run an upstream gateway **and** rspamd together (defense in depth):
header rules run first and short-circuit rspamd when they match, so the gateway's
decision takes precedence and rspamd only scores what the gateway passed through.

## Custom spam processor via webhooks

Webhooks can fully **replace or override** the built-in spam decision — see
[webhooks.md](./webhooks.md) for the general webhook contract; this section
covers the spam-specific behavior.

A **blocking** webhook (`message.inbound` or `message.delivering`) may return a
`2xx` JSON body containing:

```json
{ "is_spam": true }
```

which sets `ctx.is_spam` to that boolean. Only a real JSON boolean is honored;
any other value means "no opinion".

Phase determines the semantics:

- **`message.inbound` (before-spam)** runs *before* the header-rules and rspamd
  steps. Because those steps skip once a verdict exists, a before-spam webhook
  that sets `is_spam` **pre-empts rspamd entirely** — i.e. it becomes your
  spam processor.
- **`message.delivering` (after-spam)** runs *after* rspamd, so it **overrides**
  the verdict rspamd produced.
- **`message.delivered` (after-spam, fire-and-forget)** is non-blocking; its
  response is ignored and it cannot influence the verdict. It receives the final
  `is_spam` value for logging/sync.

The webhook payload carries the pending verdict in the `X-StMsg-Is-Spam` header
(`pending` while undecided during the before-spam phase, else `true`/`false`).
The response body may also drive other actions (`action: "drop"`, labels,
assignment, `skip_autoreply`, etc.) — see [webhooks.md](./webhooks.md).

Webhook channels are scoped **global / maildomain / mailbox** and must have
`Channel.is_active = True` to fire. Blocking-webhook results (including the
`is_spam` override) are cached for the deferral window and replayed on retry, so
a rspamd outage that forces a `RETRY` doesn't re-invoke an already-successful
before-spam webhook.

## What happens to a spam message

Once `is_spam = True`:

- **Foldering** — spam is a boolean flag on the message/thread, not a separate
  folder. The thread list excludes spam by default; the **Junk** view is the
  same list with `is_spam=1`. The flag is set per message, so a conversation
  tells which of its messages are spam, but a thread is spam as soon as one of
  its untrashed messages is: a spam reply sends its whole conversation to Junk,
  and a clean follow-up does not pull it back out until the spam is purged or
  trashed. A message both spam and trashed sits in Trash alone. Spam messages
  are excluded from "active" counters/timestamps. `is_spam` is indexed for search
  and filtering. It is independent of `is_trashed`.
- **Auto-reply suppressed** — `should_send_autoreply()` returns early for spam
  (never vacation-reply to spam), including any message landing in a spam
  conversation.
- **Push notifications suppressed** — no push is enqueued for a message landing
  in a spam conversation.
- **Permanent deletion** — spam sits in the trashbin and is purged message by
  message: "Empty spam" removes the spam messages of the threads listed in the
  Junk view, and the nightly sweep removes each spam message older than
  `TRASHBIN_CUTOFF_DAYS` (see `core/services/trashbin.py`). A message nobody
  flagged is never purged with its conversation: once the conversation holds no
  more spam, it leaves Junk and goes back to the folders of those messages.

### Deferral & "processing failed"

`RETRY` outcomes (rspamd `greylist`/`soft reject`, rspamd/webhook errors, or a
non-2xx blocking webhook) hold the message and re-try it on the inbound queue
(roughly every 5 minutes). If a message is still failing after
`MESSAGES_INBOUND_DEFERRAL_MAX_AGE` (default 48 h), it is **force-delivered**
with `is_spam = False`, auto-reply skipped, and stamped
`postmark["processing"] = "fail"` — which surfaces the "delivered without our
usual safety checks" banner (below). This guarantees mail is never lost to a
persistently failing rspamd/webhook dependency, at the cost of one un-checked
delivery.

## User-facing warnings in the reading UI

The reading view shows up to four banners, derived from the message's
`stmsg_headers` (a serializer projection of the internal `Message.postmark`
JSONField; legacy `X-StMsg-*` MIME headers are also merged for old messages).

> Naming note: "postmark" here is an **internal per-delivery pipeline record**
> (`Message.postmark`), not the Postmark email SaaS.

| Banner | Severity | `stmsg_headers` trigger | Text |
|--------|----------|-------------------------|------|
| **Forged sender** | error | `sender-auth == "fail"` | "This message failed sender authentication and is likely a forgery. Do not trust it." |
| **Unverified sender** | warning | `sender-auth == "none"` | "This contact's identity could not be verified. Proceed with caution." |
| **Weak signature** | warning | `sender-auth == "weak"` | "The sender's domain uses a signing key too weak to prove this message comes from it. Proceed with caution." |
| **Processing failed** | error | `processing-failed` truthy | "This message was delivered without our usual safety checks. Please review it with caution." |
| **Suspected spam** | warning | `spam == "likely"` / `"possible"` | "This message is likely spam…" / "This message may be spam. Review it with caution." |

The sender chip also shows an icon + tooltip: a `warning` icon for unverified
and weak senders, and a `gpp_bad` icon for forged senders.

### How each warning maps to the pipeline

| Banner            | Source signal | Produced by |
|-------------------|---------------|-------------|
| Forged / Unverified sender | `postmark["auth"]` = `fail` / `none` | Inbound-auth step (DKIM/DMARC) — for mode `rspamd`, from the symbol table above |
| Suspected spam    | `postmark["spam"]` = `possible` / `likely` | rspamd **action** `add header` → possible, `rewrite subject` → likely |
| Processing failed | `postmark["processing"]` = `fail` | Deferral-window expiry force-delivery (any persistently failing step) |

Note the two-tier design: rspamd's mid-confidence actions (`add header`,
`rewrite subject`) produce an **inbox banner**, while its high-confidence actions
(`quarantine`, `reject`) set `is_spam` and route to **Junk** with no banner.

## User "report as spam" action

Users with edit rights can flag a message or a whole thread as spam (or un-flag
it) via the flag API (`spam` flag). Flagging a thread sets `is_spam` on every
one of its messages; flagging a message sets it on that message alone
(cascading to its draft children). Thread stats are recomputed, moving the
thread in/out of the Junk view: it leaves Junk once none of its untrashed
messages is spam.

The reading UI reports either a single received message (its menu) or the
whole thread, and only removes the report for the whole thread: the thread
banner and action bar un-flag every message at once. Spam is shown per
conversation, except for the attachments of a reported message. A single message
can also be moved to the trash from its menu, even in Junk: if it was the last
spam of its thread, the thread leaves Junk.

> **Gap:** this action is purely local foldering — it does **not** send any
> feedback to rspamd (no `learnspam`/`learnham`/`fuzzy` training call exists in
> the backend). Wiring the report-as-spam / not-spam actions into rspamd's learn
> endpoints is tracked as a future enhancement (issue #509).

## Not yet implemented / future work

- **rspamd learn feedback** from the report-as-spam button (#509).
- **Per-mailbox** spam configuration (currently global → maildomain only).
- **SPF** as a standalone user-visible verdict (it feeds DMARC; the surfaced
  auth verdict is DKIM + DMARC).
- **RFC 9989** DNS Tree Walk for organizational-domain discovery, and its
  `np` / `psd` tags (native mode uses the Public Suffix List, like rspamd).

## Implementation map

| Area | File |
|------|------|
| Pipeline assembly, rspamd action mapping, deferral constants | `core/mda/inbound_pipeline.py` |
| rspamd `/checkv2` client, hardcoded header rules | `core/mda/spam.py` |
| DKIM/DMARC verdict, rspamd symbol table, AR parsing | `core/mda/inbound_auth.py` |
| Native SPF (`check_host()`) | `core/mda/spf.py` |
| Native DMARC discovery and evaluation | `core/mda/dmarc.py` |
| DKIM signing and per-signature verification | `core/mda/signing.py` |
| DNS resolver backends and shared answer cache | `core/services/dns/resolver.py` |
| Task wrapper, internal/selfcheck short-circuit, force-delivery | `core/mda/inbound_tasks.py` |
| Webhook dispatch, phases, `is_spam` override, result cache | `core/mda/dispatch_webhooks.py` |
| `SPAM_CONFIG` resolution (`get_spam_config`) | `core/models.py` (`MailDomain`) |
| `is_spam` flag, `postmark` field, `stmsg_headers` projection | `core/models.py` (`Message`/`Thread`) |
| Spam / Junk view filtering | `core/api/viewsets/thread.py` |
| Report-as-spam flag action | `core/api/viewsets/flag.py` |
| UI warning banners | `src/frontend/.../thread-message/thread-message-header.tsx` |
| rspamd engine + proxy container | `src/mpa/` |
