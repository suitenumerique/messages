"""Recipients refused at RCPT time, kept in Redis per mail domain.

Shown in the domain admin panel, mainly so that after a migration an admin
can spot addresses that still receive mail but were not recreated. Robots
trying common or random addresses show up too.

Refusals are counted over a sliding window of
``MESSAGES_REFUSED_RECIPIENTS_RETENTION_DAYS`` UTC days, today included. The
keys of a domain share a ``{domain_id}`` hash tag, so they sit on one Redis
Cluster slot:

- ``refused_rcpt:{<domain_id>}``: sorted set, local part -> last refusal
  (unix seconds). The domain's entries, capped at
  ``MESSAGES_REFUSED_RECIPIENTS_MAX_PER_DOMAIN`` (least recently refused
  dropped first).
- ``refused_rcpt:{<domain_id>}:<local part>``: hash, ``c:<day>`` -> refusals
  on that day (days since the epoch), plus the last attempt: ``sender``,
  ``ip``, ``helo``, ``hostname``.

Every key expires when its last refusal leaves the window. This is a best
effort view, like any cache: concurrent writes can drop more entries than the
cap requires, or lose a refusal recorded while its entry is dropped.
"""

import functools
import ipaddress
import logging
import re
import time
import unicodedata

from django.conf import settings

import redis
from redis.exceptions import RedisError

from core import models
from core.mda.addresses import ascii_lower, normalize_domain, split_address
from core.utils import get_redis_client

logger = logging.getLogger(__name__)

# RFC 5321 section 4.5.3.1.1. A longer local part cannot be a mailbox.
_MAX_LOCAL_PART = 64
_MAX_FIELD_BYTES = 128
# Control, format (bidi overrides...), surrogate and line separator characters.
_UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
# A domain or an address literal (RFC 5321 section 4.1.3). Anything else is
# dropped: the client chooses it and it is shown as is.
_HOST_RE = re.compile(rf"[A-Za-z0-9._:\[\]-]{{1,{_MAX_FIELD_BYTES}}}")
# Recording happens on the MTA's recipient checks: fail fast rather than
# hold a worker when Redis is slow.
_WRITE_TIMEOUT = 0.5

_DAY = 86400
_DAY_FIELD_PREFIX = "c:"
_CONTEXT_FIELDS = ("sender", "ip", "helo", "hostname")


def _now() -> int:
    return int(time.time())


def _index_key(domain_id) -> str:
    return f"refused_rcpt:{{{domain_id}}}"


def _entry_key(domain_id, local_part: str) -> str:
    return f"{_index_key(domain_id)}:{local_part}"


def _window(now: int) -> tuple[int, int]:
    """Today and the first day of the window, in days since the epoch."""
    today = now // _DAY
    return today, today - settings.MESSAGES_REFUSED_RECIPIENTS_RETENTION_DAYS + 1


@functools.cache
def _write_client(location: str) -> redis.Redis:
    return redis.Redis.from_url(
        location,
        socket_timeout=_WRITE_TIMEOUT,
        socket_connect_timeout=_WRITE_TIMEOUT,
    )


def is_enabled() -> bool:
    """True when refusals are recorded: Redis cache and non-zero limits."""
    backend = settings.CACHES.get("default", {}).get("BACKEND", "")
    return (
        "django_redis" in backend
        and settings.MESSAGES_REFUSED_RECIPIENTS_RETENTION_DAYS > 0
        and settings.MESSAGES_REFUSED_RECIPIENTS_MAX_PER_DOMAIN > 0
    )


def _is_unsafe(char: str) -> bool:
    return unicodedata.category(char) in _UNSAFE_CATEGORIES


def _clean(value) -> str | None:
    """A free text field as kept: unsafe characters replaced, capped in bytes."""
    if not isinstance(value, str) or not value:
        return None
    value = "".join("?" if _is_unsafe(c) else c for c in value[:_MAX_FIELD_BYTES])
    return value.encode()[:_MAX_FIELD_BYTES].decode(errors="ignore")


def _clean_host(value) -> str | None:
    if isinstance(value, str) and _HOST_RE.fullmatch(value):
        return value
    return None


def _parse_ip(value) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not isinstance(value, str):
        return None
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if address.version == 6 and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def record_refused_recipients(addresses, context: dict | None = None) -> None:
    """Record ``addresses`` as refused, under the domains we manage.

    ``context`` is what the MTA told about the attempt, every field optional:
    ``sender`` (MAIL FROM), ``client_address``, ``client_helo``,
    ``client_hostname``. An MTA older than these fields sends none of them.

    Addresses on a domain we do not manage are ignored. Never raises: a Redis
    failure must not turn into a refused recipient check.
    """
    if not is_enabled():
        return
    try:
        _record(addresses, context or {})
    except RedisError as exc:
        logger.warning(
            "Redis unavailable, refused recipients not recorded (%s)",
            type(exc).__name__,
        )
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception("Failed to record refused recipients")


def _record(addresses, context: dict) -> None:
    by_domain: dict[str, set[str]] = {}
    for address in addresses:
        if not isinstance(address, str):
            continue
        parts = split_address(address)
        if parts is None:
            continue
        local_part = ascii_lower(parts[0].strip())
        if len(local_part) > _MAX_LOCAL_PART or any(map(_is_unsafe, local_part)):
            continue
        by_domain.setdefault(normalize_domain(parts[1]), set()).add(local_part)
    if not by_domain:
        return

    domain_ids = dict(
        models.MailDomain.objects.filter(name__in=by_domain).values_list("name", "id")
    )
    if not domain_ids:
        return

    client_ip = _parse_ip(context.get("client_address"))
    sender = context.get("sender")
    hostname = _clean_host(context.get("client_hostname"))
    last = {
        # The null sender (a bounce) is worth telling apart from no sender.
        "sender": "<>" if sender == "" else _clean(sender),
        "ip": str(client_ip) if client_ip else None,
        "helo": _clean_host(context.get("client_helo")),
        # What Postfix sends when the client has no reverse DNS.
        "hostname": None if hostname == "unknown" else hostname,
    }
    present = {field: value for field, value in last.items() if value is not None}
    # Removed rather than kept from an earlier attempt.
    absent = [field for field, value in last.items() if value is None]

    now = _now()
    today, first_day = _window(now)
    retention = settings.MESSAGES_REFUSED_RECIPIENTS_RETENTION_DAYS
    # Until today leaves the window.
    ttl = (today + retention) * _DAY - now
    # The previous refusal of a key that still exists is inside the window
    # (the key expires otherwise), and it already removed the days before its
    # own window: what left the window since then is within these.
    stale_days = [
        f"{_DAY_FIELD_PREFIX}{day}" for day in range(first_day - retention, first_day)
    ]
    max_entries = settings.MESSAGES_REFUSED_RECIPIENTS_MAX_PER_DOMAIN

    client = _write_client(settings.CACHES["default"]["LOCATION"])
    for domain_name, domain_id in domain_ids.items():
        index = _index_key(domain_id)
        pipe = client.pipeline(transaction=False)
        for local_part in sorted(by_domain[domain_name]):
            key = _entry_key(domain_id, local_part)
            pipe.hincrby(key, f"{_DAY_FIELD_PREFIX}{today}", 1)
            pipe.hdel(key, *stale_days)
            if present:
                pipe.hset(key, mapping=present)
            if absent:
                pipe.hdel(key, *absent)
            pipe.expire(key, ttl)
            pipe.zadd(index, {local_part: now})
        pipe.zremrangebyscore(index, "-inf", f"({first_day * _DAY}")
        pipe.expire(index, ttl)
        pipe.zcard(index)
        size = pipe.execute()[-1]

        if size > max_entries:
            dropped = client.zpopmin(index, size - max_entries)
            if dropped:
                client.delete(
                    *(_entry_key(domain_id, member.decode()) for member, _ in dropped)
                )


def list_refused_recipients(maildomain) -> list[dict]:
    """The refused recipients of ``maildomain``, most recently refused first."""
    if not is_enabled():
        return []
    _, first_day = _window(_now())
    client = get_redis_client()
    members = client.zrevrangebyscore(
        _index_key(maildomain.id), "+inf", first_day * _DAY, withscores=True
    )
    if not members:
        return []
    pipe = client.pipeline(transaction=False)
    for member, _ in members:
        pipe.hgetall(_entry_key(maildomain.id, member.decode()))

    results = []
    for (member, last_seen), raw in zip(members, pipe.execute(), strict=True):
        entry = {field.decode(): value.decode() for field, value in raw.items()}
        count = sum(
            int(value)
            for field, value in entry.items()
            if field.startswith(_DAY_FIELD_PREFIX)
            and int(field[len(_DAY_FIELD_PREFIX) :]) >= first_day
        )
        # Expired or dropped since the index was read.
        if not count:
            continue
        results.append(
            {
                "address": f"{member.decode()}@{maildomain.name}",
                "count": count,
                "last_seen": int(last_seen),
                **{f"last_{field}": entry.get(field) for field in _CONTEXT_FIELDS},
            }
        )
    return results
