import { useEffect, useRef, useState } from "react";
import { AdminImportRun, ImportRun, MaildomainsImportsListStatusItem, mailboxesImportsRetrieve } from "@/features/api/gen";
import { ImportHelper } from "@/features/utils/import-helper";
import { STATUS_CANCELLED } from "@/features/utils/import-helper/constants";

/**
 * Runs that just left the list because they ended in a status it does not
 * show, with their final state. Without them a run at 99% would vanish
 * between two polls, leaving the admin to guess how it ended. They stay until
 * the admin changes page, filter or search (`scopeKey`), or acts on them
 * (`dismiss`).
 *
 * `rows` is undefined while the list loads or still shows the rows of the
 * previous scope: those must not be compared with the new scope's.
 */
export const useJustEndedRuns = (
    rows: AdminImportRun[] | undefined,
    scopeKey: string,
    shownStatuses: MaildomainsImportsListStatusItem[],
) => {
    const [endedRuns, setEndedRuns] = useState<AdminImportRun[]>([]);
    const previousRowsRef = useRef<AdminImportRun[]>([]);
    // A fresh object per scope: answers about runs of a scope left since are
    // dropped, even when the admin came back to the same scope meanwhile.
    const scopeRef = useRef({ key: scopeKey });

    useEffect(() => {
        if (scopeRef.current.key !== scopeKey) {
            scopeRef.current = { key: scopeKey };
            previousRowsRef.current = rows ?? [];
            setEndedRuns([]);
            return;
        }
        if (!rows) return;
        const previousRows = previousRowsRef.current;
        previousRowsRef.current = rows;

        const currentIds = new Set(rows.map((row) => row.id));
        const vanished = previousRows.filter(
            (row) => !currentIds.has(row.id) && ImportHelper.isProgressing(row.status),
        );
        if (vanished.length === 0) return;
        const scope = scopeRef.current;

        // A vanished run may also have been cancelled, forgotten, or pushed to
        // the next page: only one that ended out of the shown statuses is kept.
        Promise.all(
            vanished.map(async (row) => {
                if (!row.mailbox) return null;
                try {
                    const response = await mailboxesImportsRetrieve(row.mailbox, row.id);
                    return { ...row, ...(response.data as ImportRun) };
                } catch {
                    return null;
                }
            }),
        ).then((runs) => {
            if (scopeRef.current !== scope) return;
            const ended = runs.filter(
                (run): run is AdminImportRun =>
                    run !== null &&
                    ImportHelper.isTerminal(run.status) &&
                    run.status !== STATUS_CANCELLED &&
                    !shownStatuses.includes(ImportHelper.getListStatus(run)),
            );
            if (ended.length === 0) return;
            setEndedRuns((previous) => [
                ...ended,
                ...previous.filter((run) => !ended.some(({ id }) => id === run.id)),
            ]);
        });
    }, [rows, scopeKey, shownStatuses]);

    const dismiss = (id: string) =>
        setEndedRuns((previous) => previous.filter((run) => run.id !== id));

    return { endedRuns, dismiss };
};
