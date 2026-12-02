import { useTranslation } from "react-i18next";
import { keepPreviousData, useQueryClient } from "@tanstack/react-query";
import { Column, usePagination } from "@gouvfr-lasuite/ui-components";
import {
    AdminImportRun,
    MailDomainAdmin,
    MaildomainsImportsListStatusItem as ListStatus,
    getMailboxesImportsListQueryKey,
    getMaildomainsImportsListQueryKey,
    getMaildomainsImportsStatsRetrieveQueryKey,
    useMaildomainsImportsList,
} from "@/features/api/gen";
import { ImportsDataGrid } from "@/features/layouts/components/mailbox-settings/imports-view/imports-data-grid";
import { ImportHelper } from "@/features/utils/import-helper";
import { IMPORT_LIST_STATUSES } from "@/features/utils/import-helper/constants";
import { ADMIN_IMPORTS_POLL_INTERVAL, useImportsPoller } from "@/hooks/use-imports-poller";
import { usePagesCountSync } from "@/hooks/use-pages-count-sync";
import { useJustEndedRuns } from "./use-just-ended-runs";

type AdminImportsDataGridProps = {
    domain: MailDomainAdmin;
    pagination: ReturnType<typeof usePagination>;
    searchQuery: string;
    statuses: ListStatus[];
};

/** The imports of every mailbox of a domain, kept live while one progresses. */
export const AdminImportsDataGrid = ({ domain, pagination, searchQuery, statuses }: AdminImportsDataGridProps) => {
    const { t } = useTranslation();
    const queryClient = useQueryClient();
    const trimmedQuery = searchQuery.trim();
    const scopeKey = [domain.id, pagination.page, statuses.join(","), trimmedQuery].join("|");
    const poll = useImportsPoller(ADMIN_IMPORTS_POLL_INTERVAL);
    const { data, isLoading, isPlaceholderData, error } = useMaildomainsImportsList(
        domain.id,
        {
            page: pagination.page,
            status: statuses,
            ...(trimmedQuery ? { q: trimmedQuery } : {}),
        },
        {
            query: {
                placeholderData: keepPreviousData,
                refetchInterval: (query) =>
                    poll(query.state.data?.data.results, query.state, scopeKey),
            },
            // Background status poll: let foreground requests win the wire.
            request: { priority: "low" },
        },
    );
    const rows = data?.data.results;
    const { endedRuns, dismiss } = useJustEndedRuns(
        isPlaceholderData ? undefined : rows,
        scopeKey,
        statuses,
    );
    const listedIds = new Set((rows ?? []).map((row) => row.id));
    const displayedRows = [
        ...endedRuns.filter((run) => !listedIds.has(run.id)),
        ...(rows ?? []),
    ];
    let emptyPlaceholderLabel = t("No import matches these filters");
    if (!trimmedQuery && statuses.length === IMPORT_LIST_STATUSES.length) {
        emptyPlaceholderLabel = t("No imports yet");
    } else if (!trimmedQuery && ImportHelper.isDefaultListStatuses(statuses)) {
        emptyPlaceholderLabel = t("No import in progress or failed");
    }

    // Any action outdates the final state kept for a just-ended run: the
    // refreshed list tells where the run stands now.
    const handleRowChange = (row: AdminImportRun) => {
        dismiss(row.id);
        return Promise.all([
            queryClient.invalidateQueries({
                queryKey: getMaildomainsImportsListQueryKey(domain.id),
                exact: false,
            }),
            queryClient.invalidateQueries({
                queryKey: getMaildomainsImportsStatsRetrieveQueryKey(domain.id),
            }),
            row.mailbox && queryClient.invalidateQueries({
                queryKey: getMailboxesImportsListQueryKey(row.mailbox),
                exact: false,
            }),
        ]);
    };

    const leadingColumns: Column<AdminImportRun>[] = [
        {
            id: "mailbox",
            headerName: t("Mailbox"),
            renderCell: ({ row }) => (
                <div className="admin-imports__mailbox">
                    <strong>{row.mailbox_details.email}</strong>
                    {row.created_by && (
                        <span className="admin-imports__launcher">
                            {t("Started by {{name}}", {
                                name: row.created_by.full_name || row.created_by.email,
                            })}
                        </span>
                    )}
                </div>
            ),
        },
    ];

    usePagesCountSync(pagination, isPlaceholderData ? undefined : data?.data.count);

    return (
        <ImportsDataGrid
            rows={displayedRows}
            isLoading={isLoading}
            isError={!!error}
            onRowChange={handleRowChange}
            leadingColumns={leadingColumns}
            pagination={pagination}
            emptyPlaceholderLabel={emptyPlaceholderLabel}
        />
    );
};
