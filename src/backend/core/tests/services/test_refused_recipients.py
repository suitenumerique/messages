"""Tests for the refused recipients store."""
# pylint: disable=redefined-outer-name, unused-argument, protected-access

from unittest import mock

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from core import factories
from core.services import refused_recipients
from core.services.refused_recipients import (
    list_refused_recipients,
    record_refused_recipients,
)
from core.utils import get_redis_client

pytestmark = [pytest.mark.django_db, pytest.mark.redis]

DAY = 86400
RLO = "\N{RIGHT-TO-LEFT OVERRIDE}"
# 2027-01-15 08:00 UTC.
NOW = 1_800_000_000

CONTEXT = {
    "sender": "alice@sender.example",
    "client_address": "192.0.2.1",
    "client_helo": "mx.sender.example",
    "client_hostname": "mx.sender.example",
}


@pytest.fixture
def domain(redis_cache):
    """A managed domain, with Redis as the default cache."""
    return factories.MailDomainFactory(name="example.com")


@pytest.fixture
def clock():
    """Pin the clock the store reads."""
    with mock.patch.object(refused_recipients, "_now", return_value=NOW) as now:
        yield now


def _entry_key(domain, local_part):
    return f"refused_rcpt:{{{domain.id}}}:{local_part}"


def test_a_refusal_is_listed_with_its_context(domain, clock):
    """Every field the MTA sent comes back, under its domain."""
    record_refused_recipients(["old@example.com"], CONTEXT)

    assert list_refused_recipients(domain) == [
        {
            "address": "old@example.com",
            "count": 1,
            "last_seen": NOW,
            "last_sender": "alice@sender.example",
            "last_ip": "192.0.2.1",
            "last_helo": "mx.sender.example",
            "last_hostname": "mx.sender.example",
        }
    ]


def test_a_refusal_without_context_is_recorded(domain):
    """What an MTA older than the context fields sends."""
    record_refused_recipients(["old@example.com"])

    (entry,) = list_refused_recipients(domain)
    assert entry["count"] == 1
    assert entry["last_sender"] is None
    assert entry["last_ip"] is None


def test_attempts_add_up_and_the_last_context_replaces_the_previous(domain, clock):
    """The context is the last attempt's, never a mix of several."""
    record_refused_recipients(["old@example.com"], CONTEXT)
    clock.return_value += 60
    record_refused_recipients(["old@example.com"], {"client_address": "198.51.100.7"})

    (entry,) = list_refused_recipients(domain)
    assert entry["count"] == 2
    assert entry["last_seen"] == NOW + 60
    assert entry["last_ip"] == "198.51.100.7"
    # Not kept from the first attempt: it did not come with this one.
    assert entry["last_sender"] is None
    assert entry["last_helo"] is None


def test_attempts_are_counted_over_a_sliding_window_of_days(
    domain, clock, settings, redis_cache
):
    """Today and the 29 days before it, for a 30-day retention."""
    settings.MESSAGES_REFUSED_RECIPIENTS_RETENTION_DAYS = 30
    today = NOW // DAY
    record_refused_recipients(["old@example.com"])
    record_refused_recipients(["old@example.com"])
    clock.return_value += 10 * DAY
    record_refused_recipients(["old@example.com"])

    (entry,) = list_refused_recipients(domain)
    assert entry["count"] == 3

    # The first day has left the window: not counted, even before a write.
    clock.return_value = NOW + 30 * DAY
    (entry,) = list_refused_recipients(domain)
    assert entry["count"] == 1

    # And the next refusal removes it.
    record_refused_recipients(["old@example.com"])
    assert sorted(redis_cache.hkeys(_entry_key(domain, "old"))) == [
        f"c:{today + 10}".encode(),
        f"c:{today + 30}".encode(),
    ]
    (entry,) = list_refused_recipients(domain)
    assert entry["count"] == 2


def test_an_ipv4_mapped_address_is_kept_as_ipv4(domain):
    """As the IPv4 sender it is."""
    record_refused_recipients(
        ["old@example.com"], {"client_address": "::ffff:192.0.2.1"}
    )

    (entry,) = list_refused_recipients(domain)
    assert entry["last_ip"] == "192.0.2.1"


def test_an_unparsable_client_address_is_dropped(domain):
    """The refusal is still recorded."""
    record_refused_recipients(["old@example.com"], {"client_address": "not an ip"})

    (entry,) = list_refused_recipients(domain)
    assert (entry["count"], entry["last_ip"]) == (1, None)


def test_the_null_sender_is_told_apart_from_no_sender(domain):
    """A bounce has an empty MAIL FROM, an older MTA sends none."""
    record_refused_recipients(["bounce@example.com"], {"sender": ""})
    record_refused_recipients(["unknown@example.com"], {})

    entries = {e["address"]: e for e in list_refused_recipients(domain)}
    assert entries["bounce@example.com"]["last_sender"] == "<>"
    assert entries["unknown@example.com"]["last_sender"] is None


def test_the_sender_loses_unsafe_characters_and_length(domain):
    """Control and bidi characters, and anything past 128 bytes."""
    record_refused_recipients(
        ["old@example.com"],
        {"sender": f"evil\r\n{RLO}moc.elgoog@" + "é" * 100 + "\ud800"},
    )

    (entry,) = list_refused_recipients(domain)
    assert entry["last_sender"] == "evil???moc.elgoog@" + "é" * 55
    assert len(entry["last_sender"].encode()) == 128


def test_a_sender_that_is_not_a_string_is_dropped(domain):
    """The refusal is still recorded."""
    record_refused_recipients(["old@example.com"], {"sender": 42})

    (entry,) = list_refused_recipients(domain)
    assert (entry["count"], entry["last_sender"]) == (1, None)


@pytest.mark.parametrize(
    "helo",
    ["mx.sender.example", "[192.0.2.1]", "[IPv6:2001:db8::1]", "WIN-7BQ2_X"],
)
def test_a_helo_naming_a_host_is_kept(domain, helo):
    """A domain or an address literal, or close to one."""
    record_refused_recipients(["old@example.com"], {"client_helo": helo})

    (entry,) = list_refused_recipients(domain)
    assert entry["last_helo"] == helo


@pytest.mark.parametrize(
    "helo",
    [f"{RLO}moc.elgoog.xm", "mx.example\r\nX: 1", "mx example", "a" * 129, "", 42],
)
def test_any_other_helo_is_dropped(domain, helo):
    """The client chooses it, and it would be shown as is."""
    record_refused_recipients(["old@example.com"], {"client_helo": helo})

    (entry,) = list_refused_recipients(domain)
    assert (entry["count"], entry["last_helo"]) == (1, None)


def test_the_hostname_postfix_sends_without_reverse_dns_is_dropped(domain):
    """The milter passes "unknown" then."""
    record_refused_recipients(["old@example.com"], {"client_hostname": "unknown"})

    (entry,) = list_refused_recipients(domain)
    assert entry["last_hostname"] is None


def test_spellings_of_one_address_are_one_entry(domain):
    """Folded as the mailbox lookup folds them."""
    record_refused_recipients(["Old@Example.COM", "old@example.com"])

    (entry,) = list_refused_recipients(domain)
    assert entry["address"] == "old@example.com"
    # One RCPT check naming it twice is one attempt.
    assert entry["count"] == 1


def test_addresses_outside_our_domains_or_malformed_are_ignored(domain):
    """Including a local part longer than RFC 5321 allows, or that could not
    be a mailbox and would be shown as is."""
    other = factories.MailDomainFactory(name="other.example")
    record_refused_recipients(
        [
            "someone@unmanaged.example",
            "no-domain",
            None,
            "x" * 65 + "@example.com",
            f"{RLO}dlo@example.com",
            "a\x00b@example.com",
            "\ud800@example.com",
            "ok@other.example",
        ]
    )

    assert not list_refused_recipients(domain)
    assert [e["address"] for e in list_refused_recipients(other)] == [
        "ok@other.example"
    ]


def test_the_list_is_most_recent_first(domain, clock):
    """By last refusal, not by first."""
    record_refused_recipients(["first@example.com"])
    clock.return_value += 1
    record_refused_recipients(["second@example.com"])
    clock.return_value += 1
    record_refused_recipients(["first@example.com"])

    assert [e["address"] for e in list_refused_recipients(domain)] == [
        "first@example.com",
        "second@example.com",
    ]


def test_the_least_recently_refused_are_dropped_beyond_the_cap(
    domain, clock, settings, redis_cache
):
    """A robot spraying addresses cannot grow the domain's keys forever."""
    settings.MESSAGES_REFUSED_RECIPIENTS_MAX_PER_DOMAIN = 2
    for name in ("a", "b", "c"):
        record_refused_recipients([f"{name}@example.com"])
        clock.return_value += 1

    assert [e["address"] for e in list_refused_recipients(domain)] == [
        "c@example.com",
        "b@example.com",
    ]
    # Its details go with it.
    assert not redis_cache.exists(_entry_key(domain, "a"))
    assert redis_cache.exists(_entry_key(domain, "b"))


def test_an_address_leaves_the_list_with_its_last_day(
    domain, clock, settings, redis_cache
):
    """Hidden at once, out of the index at the next write, and its key expires."""
    settings.MESSAGES_REFUSED_RECIPIENTS_RETENTION_DAYS = 1
    record_refused_recipients(["old@example.com"])
    # Until the end of the day: 16 hours after 08:00 UTC.
    for key in (_entry_key(domain, "old"), f"refused_rcpt:{{{domain.id}}}"):
        assert 0 < redis_cache.ttl(key) <= 16 * 3600

    clock.return_value += 16 * 3600
    # Not listed even before the next write removes it from the index.
    assert not list_refused_recipients(domain)

    record_refused_recipients(["new@example.com"])
    assert [e["address"] for e in list_refused_recipients(domain)] == [
        "new@example.com"
    ]
    assert redis_cache.zrange(f"refused_rcpt:{{{domain.id}}}", 0, -1) == [b"new"]


def test_another_domain_does_not_see_the_entries(domain):
    """Entries are keyed by domain."""
    other = factories.MailDomainFactory(name="other.example")
    record_refused_recipients(["old@example.com"])

    assert not list_refused_recipients(other)


@pytest.mark.parametrize(
    "setting",
    [
        "MESSAGES_REFUSED_RECIPIENTS_RETENTION_DAYS",
        "MESSAGES_REFUSED_RECIPIENTS_MAX_PER_DOMAIN",
    ],
)
def test_zero_disables_the_recording(domain, settings, redis_cache, setting):
    """Nothing is written to Redis."""
    setattr(settings, setting, 0)
    record_refused_recipients(["old@example.com"], CONTEXT)

    assert not refused_recipients.is_enabled()
    assert not redis_cache.keys("refused_rcpt:*")
    assert not list_refused_recipients(domain)


def test_without_redis_nothing_is_recorded():
    """The test settings use a LocMem cache."""
    domain = factories.MailDomainFactory(name="example.com")
    with (
        mock.patch.object(refused_recipients, "_write_client") as write_client,
        mock.patch.object(refused_recipients, "get_redis_client") as read_client,
    ):
        record_refused_recipients(["old@example.com"], CONTEXT)
        assert not list_refused_recipients(domain)
    write_client.assert_not_called()
    read_client.assert_not_called()


def test_writes_give_up_quickly_when_redis_is_slow(domain, settings):
    """On the cache's Redis, with a short timeout of their own."""
    client = refused_recipients._write_client(settings.CACHES["default"]["LOCATION"])
    kwargs = client.connection_pool.connection_kwargs

    assert kwargs["socket_timeout"] == kwargs["socket_connect_timeout"] == 0.5
    assert kwargs["db"] == get_redis_client().connection_pool.connection_kwargs["db"]


def test_a_redis_failure_does_not_raise(domain, caplog):
    """It would otherwise defer every RCPT to an unknown address."""
    with mock.patch.object(
        refused_recipients,
        "_write_client",
        side_effect=RedisConnectionError("down"),
    ):
        record_refused_recipients(["old@example.com"], CONTEXT)

    assert "refused recipients not recorded" in caplog.text


def test_an_unexpected_failure_does_not_raise(domain, caplog):
    """Logged with its traceback instead."""
    with mock.patch.object(
        refused_recipients, "_write_client", side_effect=RuntimeError("bug")
    ):
        record_refused_recipients(["old@example.com"], CONTEXT)

    assert "Failed to record refused recipients" in caplog.text
