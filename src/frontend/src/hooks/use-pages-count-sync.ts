import { useEffect } from "react";
import { usePagination } from "@gouvfr-lasuite/ui-components";

/**
 * Keeps a pagination in step with the total count of its paginated list.
 *
 * The pages count is set again whenever it was cleared (by a new search or
 * filter), even if the next response counts as many items as the previous
 * one. When the list shrinks below the current page, it moves back to the
 * last page.
 *
 * @param pagination the pagination of the list
 * @param count the number of items in the list, `undefined` while unknown. Pass
 *   `undefined` for placeholder data as well, since it counts the previous list.
 */
export const usePagesCountSync = (
    pagination: ReturnType<typeof usePagination>,
    count: number | undefined,
) => {
    const { page, pageSize, pagesCount, setPage, setPagesCount } = pagination;

    useEffect(() => {
        if (count === undefined) return;
        const nextPagesCount = Math.max(1, Math.ceil(count / pageSize));
        if (pagesCount !== nextPagesCount) setPagesCount(nextPagesCount);
        if (page > nextPagesCount) setPage(nextPagesCount);
    }, [count, page, pageSize, pagesCount, setPage, setPagesCount]);
};
