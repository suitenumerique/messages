"""Answer of an attendee in the stored copy of an invitation."""

from enum import StrEnum

from core.services.calendar.attendees import attendees_of


class AnswerRefusal(StrEnum):
    """Why an answer cannot go into the copy. The value is for the user."""

    NOT_INVITED = "The event in the calendar does not invite this mailbox."
    NO_SERIES = "The calendar has only some dates of this event."
    SEVERAL_DATES = (
        "The invitation is for several dates. Answer each date in the calendar."
    )
    NO_DATE = (
        "The calendar has the series but not this date. Answer it in the calendar."
    )
    AMBIGUOUS_DATE = "The calendar has this date more than one time."


def _components(cal, name):
    return [c for c in cal.subcomponents if c.name == name]


def _sequence(vevent):
    try:
        return int(vevent.get("SEQUENCE", 0))
    except (TypeError, ValueError):
        return 0


def _is_single(vevent):
    return not any(name in vevent for name in ("RECURRENCE-ID", "RRULE", "RDATE"))


def _set_answer(vevent, identity, partstat):
    """Set the PARTSTAT of ``identity`` and remove RSVP. False if not invited."""
    attendees = attendees_of(vevent, identity)
    if not attendees:
        return False
    params = attendees[0].params
    params["PARTSTAT"] = partstat
    params.pop("RSVP", None)
    return True


def _written(vevent):
    recurrence_id = vevent["RECURRENCE-ID"]
    params = recurrence_id.params
    return recurrence_id.to_ical(), params.get("TZID"), params.get("RANGE")


def _find_date(events, date):
    """Return the exception of ``date``, or the reason why there is not one.

    An exception matches when its RECURRENCE-ID has the same value, TZID
    and RANGE as written. The TZID refers to a VTIMEZONE of each calendar,
    and the email can have other rules, so a match by instant can find
    another date. A RANGE also changes the later dates, so it must match.
    """
    written = _written(date)
    matches = [
        e
        for e in events
        if e.get("RECURRENCE-ID") is not None and _written(e) == written
    ]
    if len(matches) > 1:
        return None, AnswerRefusal.AMBIGUOUS_DATE
    if not matches:
        return None, AnswerRefusal.NO_DATE
    return matches[0], None


def merge_answer(stored, invitation, identity, partstat):
    """Put the answer of ``identity`` into ``stored``, the copy in the calendar.

    ``invitation`` is the answered event from the email. ``stored`` changes
    in place. Returns None, or the ``AnswerRefusal`` when ``stored`` does
    not change.

    - A single event takes the details and the timezones of the invitation
      only when the invitation has a higher SEQUENCE. It keeps its VALARM
      components. Else only the PARTSTAT changes.
    - An invitation with a master is an answer to the series, also when it
      has exceptions. The answer goes to the master of the copy only.
    - An invitation without a master is an answer to one date. The answer
      goes to the exception of this date in the copy only. The copy must
      have it, with the same RECURRENCE-ID as written.

    ``SCHEDULE-AGENT=CLIENT`` also goes away from each ORGANIZER, in the
    master and in the exceptions. "Add to calendar" sets it. Without it, a
    server with scheduling can send the REPLY.
    """
    vevents = _components(invitation, "VEVENT")
    events = _components(stored, "VEVENT")
    master = next((v for v in vevents if "RECURRENCE-ID" not in v), None)
    stored_master = next((e for e in events if "RECURRENCE-ID" not in e), None)

    if master is None:
        if len(vevents) != 1:
            return AnswerRefusal.SEVERAL_DATES
        target, reason = _find_date(events, vevents[0])
        if reason:
            return reason
        if not _set_answer(target, identity, partstat):
            return AnswerRefusal.NOT_INVITED
    elif (
        len(vevents) == 1
        and len(events) == 1
        and _is_single(master)
        and _is_single(events[0])
        and _sequence(master) > _sequence(events[0])
    ):
        # An update that the copy does not have. The copy keeps its alarms.
        # The new event uses the timezones of the email. No other event of
        # the copy uses the old timezones.
        master.subcomponents += _components(events[0], "VALARM")
        stored.subcomponents = _components(invitation, "VTIMEZONE") + [
            master if c is events[0] else c
            for c in stored.subcomponents
            if c.name != "VTIMEZONE"
        ]
    elif stored_master is None:
        return AnswerRefusal.NO_SERIES
    elif not _set_answer(stored_master, identity, partstat):
        return AnswerRefusal.NOT_INVITED

    for event in _components(stored, "VEVENT"):
        organizer = event.get("ORGANIZER")
        if organizer is not None and organizer.params.get("SCHEDULE-AGENT") == "CLIENT":
            organizer.params.pop("SCHEDULE-AGENT")
    return None
