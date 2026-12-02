import type { ImportRun } from "@/features/api/gen/models/import_run";
import { MaildomainsImportsListStatusItem as ListStatus } from "@/features/api/gen/models/maildomains_imports_list_status_item";
import {
    DEFAULT_IMPORT_LIST_STATUSES,
    IMPORT_LIST_STATUSES,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_RUNNING,
} from "./constants";

type ImportStatus = string | null | undefined;

/**
 * Helper class for import runs: where a run stands, and how the domain
 * imports list files and filters it.
 */
export class ImportHelper {
    /**
     * True once a run can no longer make progress (the one terminal-status
     * list, shared by the imports grids and the header progress indicator).
     */
    static isTerminal(status: ImportStatus): boolean {
        return status === STATUS_COMPLETED || status === STATUS_FAILED || status === STATUS_CANCELLED;
    }

    /**
     * True while a run is working through its source. A continuous run between
     * two polls reads "completed", so it does not count.
     */
    static isProgressing(status: ImportStatus): boolean {
        return status === STATUS_PENDING || status === STATUS_RUNNING;
    }

    /** True while a run waits in line: no worker has claimed it yet. */
    static isQueued(run: Pick<ImportRun, "status" | "last_used_at">): boolean {
        return run.status === STATUS_PENDING && !run.last_used_at;
    }

    /**
     * True while a worker gets a run going (reads its archive, reaches its
     * server) and no message went through yet.
     */
    static isStarting(
        run: Pick<ImportRun, "status" | "last_used_at" | "success_count" | "failure_count">,
    ): boolean {
        return (
            ImportHelper.isProgressing(run.status) &&
            !ImportHelper.isQueued(run) &&
            run.success_count + run.failure_count === 0
        );
    }

    /** True when `statuses` are the default list statuses, in any order. */
    static isDefaultListStatuses(statuses: ListStatus[]): boolean {
        return (
            statuses.length === DEFAULT_IMPORT_LIST_STATUSES.length &&
            DEFAULT_IMPORT_LIST_STATUSES.every((status) => statuses.includes(status))
        );
    }

    /**
     * The list statuses held by a comma-separated URL value, in display order.
     *
     * @returns the default list statuses when the value holds none
     */
    static parseListStatuses(value: unknown): ListStatus[] {
        const picked = typeof value === "string" ? value.split(",") : [];
        const statuses = IMPORT_LIST_STATUSES.filter((status) => picked.includes(status));
        return statuses.length > 0 ? statuses : DEFAULT_IMPORT_LIST_STATUSES;
    }

    /** The list status of a run, as the domain imports list files it. */
    static getListStatus(run: { status: string | null; is_active: boolean }): ListStatus {
        if (run.status === STATUS_FAILED) return ListStatus.failed;
        return run.is_active ? ListStatus.in_progress : ListStatus.completed;
    }
}

export default ImportHelper;
