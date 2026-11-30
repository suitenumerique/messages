import { useEffect, useState } from "react";

// Pages stay open for days: check again at least every minute rather than
// trusting a single long timer, which fires late after the computer slept
// and overflows past ~24.8 days.
const MAX_CHECK_DELAY = 60 * 1000;

/**
 * Whether the current time is within a period, kept up to date when the
 * period starts or ends while the page is open.
 *
 * @param startsAt - ISO date the period starts at (included), unbounded when undefined
 * @param endsAt - ISO date the period ends at (excluded), unbounded when undefined
 * @returns true when the current time is within the period
 */
export const useIsWithinPeriod = (startsAt?: string, endsAt?: string) => {
  const [now, setNow] = useState(() => Date.now());
  const start = startsAt ? Date.parse(startsAt) : undefined;
  const end = endsAt ? Date.parse(endsAt) : undefined;
  const upcomingBounds = [start, end].filter(
    (bound): bound is number => bound !== undefined && bound > now,
  );
  const nextBound = upcomingBounds.length ? Math.min(...upcomingBounds) : undefined;

  useEffect(() => {
    if (nextBound === undefined) return;
    const timeout = setTimeout(
      () => setNow(Date.now()),
      Math.min(nextBound - now, MAX_CHECK_DELAY),
    );
    return () => clearTimeout(timeout);
  }, [nextBound, now]);

  return (start === undefined || start <= now) && (end === undefined || now < end);
};
