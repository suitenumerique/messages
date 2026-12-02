import { describe, expect, it } from "vitest";
import { DEFAULT_IMPORT_LIST_STATUSES } from "./constants";
import { ImportHelper } from "./index";

type Run = Parameters<typeof ImportHelper.isStarting>[0];

const importing = (overrides: Partial<Run> = {}): Run => ({
    status: "running",
    last_used_at: "2026-12-01T10:00:00Z",
    success_count: 3,
    failure_count: 0,
    ...overrides,
});

describe("ImportHelper", () => {
    describe("isQueued and isStarting", () => {
        it.each([
            ["a run no worker claimed yet", importing({ status: "pending", last_used_at: null, success_count: 0 }), true, false],
            ["a claimed run with no message through yet", importing({ success_count: 0 }), false, true],
            ["a claimed pending run", importing({ status: "pending", success_count: 0 }), false, true],
            ["a run importing", importing(), false, false],
            ["a run that failed early", importing({ status: "failed", success_count: 0 }), false, false],
        ])("tells %s", (_, run, expectedQueued, expectedStarting) => {
            expect(ImportHelper.isQueued(run)).toBe(expectedQueued);
            expect(ImportHelper.isStarting(run)).toBe(expectedStarting);
        });
    });

    describe("parseListStatuses", () => {
        it("reads the comma-separated statuses in display order", () => {
            expect(ImportHelper.parseListStatuses("completed,in_progress")).toEqual(["in_progress", "completed"]);
        });

        it("ignores unknown or repeated statuses", () => {
            expect(ImportHelper.parseListStatuses("failed,active,failed")).toEqual(["failed"]);
        });

        it.each([undefined, "", "all", 42])("falls back to the default statuses for %s", (value) => {
            expect(ImportHelper.parseListStatuses(value)).toEqual(DEFAULT_IMPORT_LIST_STATUSES);
        });
    });

    describe("isDefaultListStatuses", () => {
        it.each([
            [["failed", "in_progress"], true],
            [["in_progress"], false],
            [["in_progress", "failed", "completed"], false],
        ] as const)("tells whether %o are the default statuses", (statuses, expected) => {
            expect(ImportHelper.isDefaultListStatuses([...statuses])).toBe(expected);
        });
    });

    describe("getListStatus", () => {
        it.each([
            [{ status: "running", is_active: true }, "in_progress"],
            [{ status: "completed", is_active: true }, "in_progress"],
            [{ status: "failed", is_active: true }, "failed"],
            [{ status: "failed", is_active: false }, "failed"],
            [{ status: "completed", is_active: false }, "completed"],
        ])("files %o as %s", (run, expected) => {
            expect(ImportHelper.getListStatus(run)).toBe(expected);
        });
    });
});
