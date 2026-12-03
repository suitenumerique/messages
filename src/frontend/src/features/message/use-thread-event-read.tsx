import { useCallback } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useMailboxContext } from "@/features/providers/mailbox";
import { getMailboxThreadsListQueryKeyPrefix } from "@/features/providers/mailbox-cache";
import { threadsEventsReadPartialUpdate } from "@/features/api/gen/thread-events/thread-events";

type UseThreadEventReadReturn = {
    markEventsRead: (threadEventIds: string[]) => void;
};

/**
 * Hook to acknowledge thread events (internal comments) as read for the
 * current user, for a given thread.
 *
 * One `PATCH .../events/{id}/read/` acknowledges both the unread comment
 * (UserEvent IM, which drives the unread-comment dot of the thread list) and
 * the unread mention (UserEvent MENTION) the event may carry for the user.
 *
 * The thread id is bound at init time because the backend endpoint is
 * nested under `/threads/{thread_id}/events/`, and because a given caller
 * (typically the thread view) is always scoped to a single thread. The
 * endpoint is unitary (PATCH per ThreadEvent); this hook fans out to N
 * parallel calls when the intersection observer batches several events in
 * the same debounce window.
 *
 * Cache strategy (invalidation-only, no optimistic updates):
 *   1. Stats cache → invalidated on settle so the sidebar badge reflects
 *      the server-authoritative count.
 *   2. Thread list cache → invalidated on settle so threads lose their
 *      unread-comment dot and leave the has_unread_im=1 / has_unread_mention=1
 *      filters once nothing unread remains.
 *
 * We deliberately avoid optimistic updates on stats. The mailbox stats
 * cache is multi-keyed (one entry per folder filter under
 * `['threads', 'stats', mailboxId]`), so any `setQueriesData` here would
 * fan out to folder counters that must not be touched. Keeping this flow
 * invalidation-only is simpler and stays consistent with how the rest of
 * the app treats the stats cache (see `invalidateThreadsStats`).
 *
 * The thread events cache is also deliberately NOT touched. Keeping
 * `has_unread_mention=true` on the currently displayed thread events means
 * the "Mentioned" badge stays visible for the whole thread session, giving
 * the user time to actually notice why the thread was flagged. The cache
 * gets refreshed naturally on the next refetch (thread switch + return,
 * window refocus, manual refresh), at which point the badge disappears.
 */
const useThreadEventRead = (threadId: string): UseThreadEventReadReturn => {
    const { selectedMailbox, invalidateThreadsStats } = useMailboxContext();
    const queryClient = useQueryClient();

    const markEventsRead = useCallback((threadEventIds: string[]) => {
        if (!threadEventIds.length) return;

        Promise.all(
            threadEventIds.map((id) =>
                threadsEventsReadPartialUpdate(threadId, id),
            ),
        )
            .catch(() => {
                // Swallow: the invalidation below will reconcile with the
                // server state, so a transient PATCH failure is self-healing
                // on the next refetch.
            })
            .finally(() => {
                invalidateThreadsStats();
                queryClient.invalidateQueries({ queryKey: getMailboxThreadsListQueryKeyPrefix(selectedMailbox?.id) });
            });
    }, [threadId, selectedMailbox?.id, queryClient, invalidateThreadsStats]);

    return { markEventsRead };
};

export default useThreadEventRead;
