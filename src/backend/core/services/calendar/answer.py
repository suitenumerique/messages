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
    DATE_CONFLICT = (
        "The calendar has another version of a date of this event. "
        "Answer it in the calendar."
    )


def _components(cal, name):
    return [c for c in cal.subcomponents if c.name == name]


def _sequence(vevent):
    try:
        return int(vevent.get("SEQUENCE", 0))
    except (TypeError, ValueError):
        return 0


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


def _date_of(vevent):
    """Return the value and TZID of the RECURRENCE-ID, or None for a master.

    RANGE is not part of the date: it changes the scope of the exception,
    not the date that it replaces.
    """
    return _written(vevent)[:2] if "RECURRENCE-ID" in vevent else None


def _keep_answer(vevent, old, identity):
    """Copy the PARTSTAT and RSVP of ``identity`` from ``old`` to ``vevent``."""
    olds = attendees_of(old, identity)
    news = attendees_of(vevent, identity)
    if not olds or not news:
        return
    for name in ("PARTSTAT", "RSVP"):
        if name in olds[0].params:
            news[0].params[name] = olds[0].params[name]
        else:
            news[0].params.pop(name, None)


def _apply_update(stored, invitation, identity, events, vevents):
    """Replace the events and timezones of ``stored`` with the invitation's.

    Each new event keeps the VALARM components of the stored event of the
    same date. A date with the same SEQUENCE did not change, so it also
    keeps the answer of ``identity``. A date with a higher SEQUENCE takes
    the answer of the invitation.

    Returns ``DATE_CONFLICT``, with no change, when a stored date has a
    higher SEQUENCE than the same date in the invitation, or when the
    invitation does not have a stored date. In the first case the updates
    came out of order. In the second case the organizer removed the date,
    or moved it after the invitation. Each date has its own SEQUENCE, so a
    comparison with the master cannot tell the two apart. A mix of the two
    versions is not safe either: the new rules of a TZID or the new RRULE
    can move a kept date.
    """
    pairs = [(v, e) for v in vevents for e in events if _date_of(e) == _date_of(v)]
    if any(_sequence(old) > _sequence(vevent) for vevent, old in pairs):
        return AnswerRefusal.DATE_CONFLICT
    dates = {_date_of(v) for v in vevents}
    if any(_date_of(e) not in dates for e in events):
        return AnswerRefusal.DATE_CONFLICT
    for vevent, old in pairs:
        vevent.subcomponents += _components(old, "VALARM")
        if _date_of(vevent) is not None and _sequence(old) == _sequence(vevent):
            _keep_answer(vevent, old, identity)
    stored.subcomponents = (
        _components(invitation, "VTIMEZONE")
        + [c for c in stored.subcomponents if c.name not in ("VTIMEZONE", "VEVENT")]
        + vevents
    )
    return None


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

    - An invitation with a master and a higher SEQUENCE than the master of
      the copy is an update. Its events and timezones replace the ones of
      the copy, see ``_apply_update``. Each event keeps the VALARM
      components of its date. An exception that did not change keeps its
      answer. A date of the copy that is newer or that the invitation does
      not have refuses the update.
    - Else an invitation with a master is an answer to the series, also
      when it has exceptions. The answer goes to the master of the copy
      only.
    - An invitation without a master is an answer to one date. The answer
      goes to the exception of this date in the copy only. The copy must
      have it, with the same RECURRENCE-ID as written. An invitation with
      a higher SEQUENCE than this exception is refused: the copy shares
      its timezones with the series, so the update can move other dates.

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
        if _sequence(vevents[0]) > _sequence(target):
            return AnswerRefusal.DATE_CONFLICT
        if not _set_answer(target, identity, partstat):
            return AnswerRefusal.NOT_INVITED
    elif stored_master is None:
        return AnswerRefusal.NO_SERIES
    elif _sequence(master) > _sequence(stored_master):
        reason = _apply_update(stored, invitation, identity, events, vevents)
        if reason:
            return reason
    elif not _set_answer(stored_master, identity, partstat):
        return AnswerRefusal.NOT_INVITED

    for event in _components(stored, "VEVENT"):
        organizer = event.get("ORGANIZER")
        if organizer is not None and organizer.params.get("SCHEDULE-AGENT") == "CLIENT":
            organizer.params.pop("SCHEDULE-AGENT")
    return None
