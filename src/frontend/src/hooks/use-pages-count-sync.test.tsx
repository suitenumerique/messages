import { act, useEffect } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { usePagination } from "@gouvfr-lasuite/ui-components";
import { usePagesCountSync } from "./use-pages-count-sync";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let latest: ReturnType<typeof usePagination>;
const report = (pagination: ReturnType<typeof usePagination>) => {
    latest = pagination;
};

const Probe = ({ count }: { count: number | undefined }) => {
    const pagination = usePagination({ pageSize: 20 });
    usePagesCountSync(pagination, count);
    useEffect(() => report(pagination));
    return null;
};

describe("usePagesCountSync", () => {
    let container: HTMLDivElement;
    let root: Root;

    const render = (count: number | undefined) =>
        act(() => {
            root.render(<Probe count={count} />);
        });

    beforeEach(() => {
        container = document.createElement("div");
        document.body.appendChild(container);
        root = createRoot(container);
    });

    afterEach(() => {
        act(() => root.unmount());
        container.remove();
    });

    it("leaves the pages count unset while the count is unknown", () => {
        render(undefined);

        expect(latest.pagesCount).toBeUndefined();
    });

    it("sets the pages count from the count", () => {
        render(41);

        expect(latest.pagesCount).toBe(3);
    });

    it("counts one page for an empty list", () => {
        render(0);

        expect(latest.pagesCount).toBe(1);
    });

    it("sets the pages count again once cleared, for an unchanged count", () => {
        render(30);
        act(() => latest.setPagesCount(undefined));

        expect(latest.pagesCount).toBe(2);
    });

    it("moves back to the last page when the list shrinks below the current one", () => {
        render(30);
        act(() => latest.setPage(2));
        render(19);

        expect(latest.pagesCount).toBe(1);
        expect(latest.page).toBe(1);
    });

    it("stays on the current page while the count is unknown", () => {
        render(30);
        act(() => latest.setPage(2));
        render(undefined);

        expect(latest.page).toBe(2);
        expect(latest.pagesCount).toBe(2);
    });
});
