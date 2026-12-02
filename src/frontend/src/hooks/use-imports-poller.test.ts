import { describe, expect, it } from "vitest";
import { createImportsPoller } from "./use-imports-poller";

type Run = NonNullable<Parameters<ReturnType<typeof createImportsPoller>>[0]>[number];

const importing = (id: string, overrides: Partial<Run> = {}): Run => ({
    id,
    status: "running",
    last_used_at: "2026-12-01T10:00:00Z",
    success_count: 3,
    failure_count: 0,
    ...overrides,
});
const queued = (id: string) => importing(id, { status: "pending", last_used_at: null, success_count: 0 });
const starting = (id: string) => importing(id, { success_count: 0 });

/** The query state of a list that last answered with data at `dataUpdatedAt`. */
const answeredAt = (dataUpdatedAt: number) => ({ dataUpdatedAt, errorUpdatedAt: 0 });

/**
 * Feeds the poller one new answer of the list per call. A failed answer, as
 * in React Query, keeps the last data and only moves `errorUpdatedAt`.
 */
const answering = (poll: ReturnType<typeof createImportsPoller>, scopeKey = "scope") => {
    let clock = 0;
    let dataUpdatedAt = 0;
    let errorUpdatedAt = 0;
    return (runs: Run[], { failed = false } = {}) => {
        clock += 1;
        if (failed) errorUpdatedAt = clock;
        else dataUpdatedAt = clock;
        return poll(runs, { dataUpdatedAt, errorUpdatedAt }, scopeKey);
    };
};

describe("createImportsPoller", () => {
    it("stops once no run progresses", () => {
        const next = answering(createImportsPoller(60_000));

        expect(next([importing("a", { status: "completed" })])).toBe(false);
    });

    it("polls at the steady pace while runs import", () => {
        const next = answering(createImportsPoller(60_000));

        expect(next([importing("a")])).toBe(60_000);
    });

    it("polls fast while a run starts, then at the steady pace if it is slow to", () => {
        const next = answering(createImportsPoller(60_000));

        const intervals = Array.from({ length: 14 }, () => next([starting("a")]));

        expect(intervals.slice(0, 12)).toEqual(Array(12).fill(5_000));
        expect(intervals.slice(12)).toEqual([60_000, 60_000]);
    });

    it("gives no burst to the runs already in line on the first answer", () => {
        const next = answering(createImportsPoller(60_000));

        expect(next([queued("a")])).toBe(60_000);
    });

    it("bursts when a run joins the line", () => {
        const next = answering(createImportsPoller(60_000));
        next([queued("a")]);

        expect(next([queued("a"), queued("b")])).toBe(5_000);
    });

    it("bursts when a worker claims a run that waited in line", () => {
        const next = answering(createImportsPoller(60_000));
        next([queued("a")]);

        expect(next([starting("a")])).toBe(5_000);
    });

    it("leaves the burst once the run imports", () => {
        const next = answering(createImportsPoller(60_000));
        next([starting("a")]);

        expect(next([importing("a")])).toBe(60_000);
    });

    it("counts each answer once, however often it is asked", () => {
        const poll = createImportsPoller(60_000);
        for (let updatedAt = 1; updatedAt <= 12; updatedAt += 1) {
            poll([starting("a")], answeredAt(updatedAt), "scope");
            poll([starting("a")], answeredAt(updatedAt), "scope");
        }

        expect(poll([starting("a")], answeredAt(12), "scope")).toBe(5_000);
        expect(poll([starting("a")], answeredAt(13), "scope")).toBe(60_000);
    });

    it("counts failed answers too, so that a failing list leaves its burst", () => {
        const next = answering(createImportsPoller(60_000));
        next([starting("a")]);

        const intervals = Array.from({ length: 13 }, () => next([starting("a")], { failed: true }));

        expect(intervals.slice(0, 11)).toEqual(Array(11).fill(5_000));
        expect(intervals.slice(11)).toEqual([60_000, 60_000]);
    });

    it("waits for a first answer before taking what is in line", () => {
        const poll = createImportsPoller(60_000);

        expect(poll(undefined, answeredAt(0), "scope")).toBe(false);
        expect(poll([queued("a")], answeredAt(1), "scope")).toBe(60_000);
    });

    it("starts over on another scope", () => {
        const poll = createImportsPoller(60_000);
        poll([], answeredAt(1), "page-1");

        expect(poll([queued("a")], answeredAt(2), "page-2")).toBe(60_000);
    });
});
