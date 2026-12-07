import {
    IcsEvent,
    IcsAttendee,
    IcsDuration,
    IcsRecurrenceRule,
} from "ts-ics";
import { Contact } from "@/features/api/gen/models";
import MailHelper from "@/features/utils/mail-helper";

/**
 * Convert an ICS duration to milliseconds
 */
export function durationToMs(d: IcsDuration): number {
    let ms = 0;
    if (d.weeks) ms += d.weeks * 7 * 86400000;
    if (d.days) ms += d.days * 86400000;
    if (d.hours) ms += d.hours * 3600000;
    if (d.minutes) ms += d.minutes * 60000;
    if (d.seconds) ms += d.seconds * 1000;
    return ms;
}

/**
 * Return the offset of `timeZone` from UTC at `date`, in milliseconds.
 *
 * Throws a RangeError when the browser does not know `timeZone`.
 */
function zoneOffsetMs(date: Date, timeZone: string): number {
    const parts = Object.fromEntries(
        new Intl.DateTimeFormat("en-US", {
            timeZone,
            hourCycle: "h23",
            year: "numeric",
            month: "numeric",
            day: "numeric",
            hour: "numeric",
            minute: "numeric",
            second: "numeric",
        })
            .formatToParts(date)
            .map((part) => [part.type, Number(part.value)]),
    );
    const wallClock = Date.UTC(
        parts.year, parts.month - 1, parts.day, parts.hour, parts.minute, parts.second,
    );
    return wallClock - (date.getTime() - date.getUTCMilliseconds());
}

/**
 * Compute the end Date from an event that may use end or duration.
 *
 * RFC 5545 section 3.8.5.3: the days and weeks of a DURATION are nominal,
 * so they keep the wall-clock time of the start zone across a DST change.
 * The other parts are exact. Without a known zone, all parts are exact.
 */
export function getEventEnd(event: IcsEvent | undefined): Date | undefined {
    if (!event) return undefined;
    if (event.end) return event.end.date;
    if (!event.duration || !event.start) return undefined;
    const start = event.start.date;
    const end = new Date(start.getTime() + durationToMs(event.duration));
    const zone = event.start.local?.timezone;
    if (!zone || !(event.duration.weeks || event.duration.days)) return end;
    const nominalMs = ((event.duration.weeks ?? 0) * 7 + (event.duration.days ?? 0)) * 86400000;
    const exactMs = durationToMs(event.duration) - nominalMs;
    try {
        // The wall-clock time after the days, written as if it were UTC.
        const wallClock = start.getTime() + zoneOffsetMs(start, zone) + nominalMs;
        const isValid = (offset: number) =>
            zoneOffsetMs(new Date(wallClock - offset), zone) === offset;
        const before = zoneOffsetMs(new Date(wallClock - 86400000), zone);
        const after = zoneOffsetMs(new Date(wallClock + 86400000), zone);
        // Like Python with fold=0: a skipped or a repeated time takes the
        // offset from before the change.
        const offset = isValid(after) && !isValid(before) ? after : before;
        return new Date(wallClock - offset + exactMs);
    } catch {
        return end;
    }
}

/**
 * Of two VEVENTs sharing a UID, return the one that best represents the
 * series: prefer the master (no RECURRENCE-ID — it carries the RRULE), and
 * otherwise the earlier start.
 */
function pickSeriesRepresentative(a: IcsEvent, b: IcsEvent): IcsEvent {
    const aIsMaster = !a.recurrenceId;
    const bIsMaster = !b.recurrenceId;
    if (aIsMaster !== bIsMaster) return aIsMaster ? a : b;
    const aStart = a.start?.date?.getTime() ?? Infinity;
    const bStart = b.start?.date?.getTime() ?? Infinity;
    return aStart <= bStart ? a : b;
}

/**
 * Collapse a calendar's VEVENTs into one entry per recurrence set.
 *
 * A recurring invite is transmitted as several VEVENTs sharing a single UID:
 * a master event carrying the RRULE plus one VEVENT per modified occurrence,
 * each tagged with RECURRENCE-ID. Rendering them verbatim shows the same
 * meeting several times over. Keep one representative per UID — the master
 * when present (it describes the whole series), otherwise the earliest
 * occurrence. First-seen order is preserved, and UID-less events (which can't
 * be grouped) are each kept as-is.
 */
export function collapseRecurringEvents(events: IcsEvent[]): IcsEvent[] {
    const byKey = new Map<string, IcsEvent>();
    events.forEach((event, index) => {
        const key = event.uid || `__no-uid-${index}`;
        const existing = byKey.get(key);
        byKey.set(key, existing ? pickSeriesRepresentative(existing, event) : event);
    });
    return [...byKey.values()];
}

export { TextHelper } from "@/features/utils/text-helper";

/**
 * Return the guest who proposes a new time in an iTIP COUNTER.
 *
 * The proposer is the only attendee who is not the organizer. When the
 * message lists several guests, the proposer is unknown.
 */
export function findCounterProposer(event: IcsEvent): IcsAttendee | undefined {
    const organizer = event.organizer?.email
        ? MailHelper.asciiLower(event.organizer.email)
        : undefined;
    const guests = (event.attendees ?? []).filter(
        (a) => a.email && MailHelper.asciiLower(a.email) !== organizer,
    );
    return guests.length === 1 ? guests[0] : undefined;
}

/**
 * Detect all-day events by checking if start/end are both at midnight.
 * Checks both local and UTC midnight because ICS VALUE=DATE fields are
 * represented as UTC midnight by ts-ics, while dates constructed in local
 * time (e.g. from timezone-aware events) may be local midnight.
 */
export function isAllDayEvent(start: Date, end?: Date): boolean {
    const isMidnight = (d: Date) =>
        (d.getHours() === 0 && d.getMinutes() === 0 && d.getSeconds() === 0) ||
        (d.getUTCHours() === 0 && d.getUTCMinutes() === 0 && d.getUTCSeconds() === 0);
    if (!isMidnight(start)) return false;
    if (!end) return false;
    return isMidnight(end);
}

/**
 * Return a DATE value or a floating DATE-TIME as the same wall-clock time in
 * local time.
 *
 * ts-ics gives these values as if they were UTC. A local format of that
 * instant shows another time, and west of UTC another day.
 */
export function floatingToLocal(value: Date): Date {
    return new Date(
        value.getUTCFullYear(),
        value.getUTCMonth(),
        value.getUTCDate(),
        value.getUTCHours(),
        value.getUTCMinutes(),
        value.getUTCSeconds(),
    );
}

/**
 * Tell if the property `name` of the first VEVENT is a floating DATE-TIME:
 * no TZID and no "Z". After parsing, ts-ics does not keep this.
 */
export function isFloatingDateTime(icsContent: string, name: string): boolean {
    const unfolded = icsContent.replace(/\r?\n[ \t]/g, "");
    // A VTIMEZONE also has DTSTART lines, so start at the VEVENT.
    const vevent = unfolded.slice(Math.max(unfolded.search(/^BEGIN:VEVENT/im), 0));
    const line = new RegExp(`^${name}((?:;[^:\\r\\n]*)?):([^\\r\\n]*)$`, "im").exec(vevent);
    if (!line) return false;
    return !/;TZID=/i.test(line[1]) && /T\d{6}$/i.test(line[2].trim());
}

/**
 * Format a date range for display, handling all-day events and same-day events.
 *
 * Without `allDay`, the range is all-day when it starts and ends at midnight.
 * A timed event from midnight to midnight then shows as all-day, so give the
 * flag when the source knows it.
 */
export function formatEventDateRange(
    start: Date,
    end: Date | undefined,
    language: string,
    allDay: boolean = isAllDayEvent(start, end),
): string {
    const dateFormatter = new Intl.DateTimeFormat(language, {
        weekday: "long",
        year: "numeric",
        month: "long",
        day: "numeric",
    });

    if (allDay) {
        const startDate = dateFormatter.format(start);
        if (!end) return startDate;
        // The ICS end date is exclusive. Subtract one calendar day, not 24 hours,
        // because a day is 23 hours long across a DST change. The end is at
        // local midnight or at UTC midnight: subtract the day in that time.
        const adjustedEnd = new Date(end);
        if (end.getHours() === 0) {
            adjustedEnd.setDate(adjustedEnd.getDate() - 1);
        } else {
            adjustedEnd.setUTCDate(adjustedEnd.getUTCDate() - 1);
        }
        if (start.toDateString() === adjustedEnd.toDateString()) {
            return startDate; // Single all-day event
        }
        return `${startDate} – ${dateFormatter.format(adjustedEnd)}`;
    }

    const timeFormatter = new Intl.DateTimeFormat(language, {
        hour: "numeric",
        minute: "2-digit",
    });

    const startDate = dateFormatter.format(start);
    const startTime = timeFormatter.format(start);

    if (!end) {
        return `${startDate} ${startTime}`;
    }

    const endTime = timeFormatter.format(end);
    const sameDay = start.toDateString() === end.toDateString();

    if (sameDay) {
        return `${startDate}, ${startTime} – ${endTime}`;
    }

    return `${startDate} ${startTime} – ${dateFormatter.format(end)} ${endTime}`;
}

/**
 * Format a recurrence rule into a human-readable string
 */
export function formatRecurrenceRule(
    rule: IcsRecurrenceRule,
    t: (key: string, options?: Record<string, unknown>) => string,
    language: string,
): string {
    const interval = rule.interval || 1;

    let text: string;
    if (interval === 1) {
        switch (rule.frequency) {
            case "DAILY": text = t("Daily"); break;
            case "WEEKLY": text = t("Weekly"); break;
            case "MONTHLY": text = t("Monthly"); break;
            case "YEARLY": text = t("Yearly"); break;
            default: text = t("Recurring");
        }
    } else {
        switch (rule.frequency) {
            case "DAILY": text = t("Every {{count}} days", { count: interval }); break;
            case "WEEKLY": text = t("Every {{count}} weeks", { count: interval }); break;
            case "MONTHLY": text = t("Every {{count}} months", { count: interval }); break;
            case "YEARLY": text = t("Every {{count}} years", { count: interval }); break;
            default: text = t("Recurring");
        }
    }

    if (rule.count) {
        text += ` · ${t("{{count}} occurrences", { count: rule.count })}`;
    } else if (rule.until) {
        const dateFormatter = new Intl.DateTimeFormat(language, {
            dateStyle: "long",
        });
        text += ` · ${t("until {{date}}", { date: dateFormatter.format(rule.until.date) })}`;
    }

    return text;
}

/**
 * Get the appropriate icon and label for an attendee's participation status
 */
export function getAttendeeStatusInfo(
    partstat: IcsAttendee["partstat"],
    t: (key: string) => string,
): { icon: string; label: string; className: string } {
    switch (partstat) {
        case "ACCEPTED":
            return {
                icon: "check_circle",
                label: t("Accepted"),
                className: "calendar-invite__attendee-status--accepted",
            };
        case "DECLINED":
            return {
                icon: "cancel",
                label: t("Declined"),
                className: "calendar-invite__attendee-status--declined",
            };
        case "TENTATIVE":
            return {
                icon: "help",
                label: t("Tentative"),
                className: "calendar-invite__attendee-status--tentative",
            };
        case "DELEGATED":
            return {
                icon: "forward",
                label: t("Delegated"),
                className: "calendar-invite__attendee-status--delegated",
            };
        case "NEEDS-ACTION":
        default:
            return {
                icon: "schedule",
                label: t("Awaiting response"),
                className: "calendar-invite__attendee-status--pending",
            };
    }
}

/**
 * Create a Contact-like object from ICS attendee/organizer data for ContactChip
 */
export function createContactFromAttendee(
    attendee: { email: string; name?: string },
): Contact {
    return {
        id: `calendar-${attendee.email}`,
        email: attendee.email,
        name: attendee.name || null,
    };
}
