import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { focusManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ADMIN_IMPORTS_POLL_INTERVAL } from "@/hooks/use-imports-poller";
import { ImportsTabLabel } from "./imports-tab-label";

const fetchAPI = vi.fn();

vi.mock("@/features/api/fetch-api", () => ({
    fetchAPI: (...args: unknown[]) => fetchAPI(...args),
}));

vi.mock("react-i18next", () => ({
    useTranslation: () => ({ t: (key: string) => key }),
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let inProgress = 0;

const statsCalls = () =>
    fetchAPI.mock.calls.filter(([url]) => String(url).includes("/imports/stats/")).length;

describe("ImportsTabLabel", () => {
    let container: HTMLDivElement;
    let root: Root;
    let queryClient: QueryClient;

    const advance = async (ms: number) => {
        await act(async () => {
            await vi.advanceTimersByTimeAsync(ms);
            await Promise.allSettled(queryClient.getQueryCache().getAll().map((query) => query.promise));
        });
        await act(() => vi.advanceTimersByTimeAsync(1));
    };

    const render = async () => {
        await act(async () => {
            root.render(
                <QueryClientProvider client={queryClient}>
                    <ImportsTabLabel maildomainId="domain-1" />
                </QueryClientProvider>,
            );
        });
        await advance(0);
    };

    beforeEach(() => {
        vi.useFakeTimers();
        inProgress = 1;
        fetchAPI.mockReset();
        fetchAPI.mockImplementation(async () => ({
            status: 200,
            data: { in_progress: inProgress, failed: 0, completed: 0 },
            headers: new Headers(),
        }));
        // The application's defaults: no refetch on focus, which would
        // otherwise refetch the stats as soon as the tab shows again.
        queryClient = new QueryClient({
            defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
        });
        container = document.createElement("div");
        document.body.appendChild(container);
        root = createRoot(container);
    });

    afterEach(() => {
        act(() => root.unmount());
        container.remove();
        queryClient.clear();
        focusManager.setFocused(undefined);
        vi.useRealTimers();
    });

    it("polls the stats while imports are in progress", async () => {
        await render();
        await advance(ADMIN_IMPORTS_POLL_INTERVAL);

        expect(statsCalls()).toBe(2);
    });

    it("does not poll the stats while no import is in progress", async () => {
        inProgress = 0;
        await render();
        await advance(ADMIN_IMPORTS_POLL_INTERVAL * 3);

        expect(statsCalls()).toBe(1);
    });

    it("does not poll the stats from a hidden tab", async () => {
        await render();
        act(() => focusManager.setFocused(false));

        await advance(ADMIN_IMPORTS_POLL_INTERVAL * 3);
        expect(statsCalls()).toBe(1);

        act(() => focusManager.setFocused(true));
        await advance(ADMIN_IMPORTS_POLL_INTERVAL);
        expect(statsCalls()).toBe(2);
    });
});
