import { useMemo } from "react";
import { Trans, useTranslation } from "react-i18next";
import { SimpleDataGrid, SortModel, Spinner } from "@gouvfr-lasuite/ui-components";

import { MailDomainAdmin, RefusedRecipient, useMaildomainsRefusedRecipientsRetrieve } from "@/features/api/gen";
import { useAdminMailDomain } from "@/features/providers/admin-maildomain";
import { AdminPageContent } from "../page-content";
import { Banner } from "@/features/ui/components/banner";
import { EmptyCell } from "@/features/ui/components/empty-cell";
import { Tooltip } from "@/features/ui/components/tooltip";
import { DateHelper } from "@/features/utils/date-helper";

type RefusedRecipientRow = RefusedRecipient & { id: string };

const PAGINATION = { pageSize: 50 };
const SORT_MODEL: SortModel = [{ field: "count", sort: "desc" }];

type RefusedRecipientsDataGridProps = {
    domain: MailDomainAdmin;
};

const RefusedRecipientsDataGrid = ({ domain }: RefusedRecipientsDataGridProps) => {
    const { t, i18n } = useTranslation();
    const { data, isLoading, error } = useMaildomainsRefusedRecipientsRetrieve(domain.id);
    const response = data?.data;
    const rows = useMemo<RefusedRecipientRow[]>(
        () => (response?.results ?? []).map((entry) => ({ ...entry, id: entry.address })),
        [response],
    );

    if (isLoading) {
        return (
            <div className="admin-data-grid">
                <Banner type="info" icon={<Spinner />}>
                    {t("Loading refused recipients...")}
                </Banner>
            </div>
        );
    }

    if (error || !response) {
        return (
            <div className="admin-data-grid">
                <Banner type="error">
                    {t("Error while loading refused recipients")}
                </Banner>
            </div>
        );
    }

    if (!response.enabled) {
        return (
            <div className="admin-data-grid">
                <Banner type="info">
                    {t("Refused recipients are not recorded on this instance.")}
                </Banner>
            </div>
        );
    }

    const formatTimestamp = (seconds: number) =>
        DateHelper.formatDateTime(new Date(seconds * 1000).toISOString(), i18n.resolvedLanguage);

    const columns = [
        {
            field: "address",
            headerName: t("Address"),
            renderCell: ({ row }: { row: RefusedRecipientRow }) => <strong>{row.address}</strong>,
        },
        {
            field: "count",
            headerName: t("Attempts"),
            size: 100,
            renderCell: ({ row }: { row: RefusedRecipientRow }) => row.count,
        },
        {
            field: "last_seen",
            headerName: t("Last attempt"),
            size: 180,
            renderCell: ({ row }: { row: RefusedRecipientRow }) => (
                <Tooltip
                    content={t("First attempt: {{date}}", { date: formatTimestamp(row.first_seen) })}
                    placement="top"
                >
                    <span>{formatTimestamp(row.last_seen)}</span>
                </Tooltip>
            ),
        },
        {
            id: "last_sender",
            headerName: t("Last sender"),
            enableSorting: false,
            renderCell: ({ row }: { row: RefusedRecipientRow }) =>
                row.last_sender ?? <EmptyCell />,
        },
        {
            id: "last_client",
            headerName: t("Last sending server"),
            enableSorting: false,
            renderCell: ({ row }: { row: RefusedRecipientRow }) => {
                if (!row.last_ip && !row.last_helo) return <EmptyCell />;
                const name = row.last_hostname ?? row.last_helo;
                return (
                    <div className="refused-recipients__client">
                        <span>{row.last_ip ?? "?"}</span>
                        {name && <span className="refused-recipients__client-name">{name}</span>}
                    </div>
                );
            },
        },
        {
            field: "source_count",
            headerName: t("Sending networks"),
            size: 140,
            renderCell: ({ row }: { row: RefusedRecipientRow }) => (
                <Tooltip
                    content={t("Distinct IPv4 addresses or IPv6 /64 networks that tried this address")}
                    placement="top"
                >
                    <span>
                        {row.source_count >= response.max_sources
                            ? `${response.max_sources}+`
                            : row.source_count}
                    </span>
                </Tooltip>
            ),
        },
    ];

    return (
        <div className="admin-data-grid">
            <div className="refused-recipients__intro">
                <Banner type="info">
                    <Trans
                        i18nKey="Addresses of <strong>{{domain}}</strong> for which incoming mail was refused because no mailbox exists, over the last {{days}} days. After a migration, an address here that receives mail from known senders may be a mailbox that still has to be created. The others are usually robots trying common or random addresses."
                        values={{ domain: domain.name, days: response.retention_days }}
                        components={{ strong: <strong /> }}
                    />
                </Banner>
                {rows.length >= response.max_entries && (
                    <Banner type="warning">
                        {t("Only the {{max}} most recently refused addresses are kept.", { max: response.max_entries })}
                    </Banner>
                )}
            </div>
            <SimpleDataGrid
                columns={columns}
                rows={rows}
                defaultPaginationParams={PAGINATION}
                defaultSortModel={SORT_MODEL}
                emptyPlaceholderLabel={t("No refused recipients")}
            />
        </div>
    );
};

export const AdminRefusedRecipientsViewPageContent = () => {
    const { selectedMailDomain } = useAdminMailDomain();

    return (
        <AdminPageContent>
            <RefusedRecipientsDataGrid domain={selectedMailDomain!} />
        </AdminPageContent>
    );
};
