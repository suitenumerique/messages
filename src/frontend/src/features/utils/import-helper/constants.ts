import { MaildomainsImportsListStatusItem as ListStatus } from "@/features/api/gen/models/maildomains_imports_list_status_item";

// Backend import statuses (Channel.settings["import"]["status"] / Redis).
export const STATUS_PENDING = "pending";
export const STATUS_RUNNING = "running";
export const STATUS_COMPLETED = "completed";
export const STATUS_FAILED = "failed";
export const STATUS_CANCELLED = "cancelled";

/** The statuses a domain's imports are filtered by, in display order. */
export const IMPORT_LIST_STATUSES: ListStatus[] = [
    ListStatus.in_progress,
    ListStatus.failed,
    ListStatus.completed,
];

/** What a domain admin still has to watch. */
export const DEFAULT_IMPORT_LIST_STATUSES: ListStatus[] = [
    ListStatus.in_progress,
    ListStatus.failed,
];
