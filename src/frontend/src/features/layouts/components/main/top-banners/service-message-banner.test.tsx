import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ConfigRetrieve200SERVICEMESSAGE } from "@/features/api/gen/models/config_retrieve200_servicemessag_e";
import { SERVICE_MESSAGE_DISMISSED_KEY } from "@/features/config/constants";

let serviceMessage: ConfigRetrieve200SERVICEMESSAGE | undefined;

vi.mock("react-i18next", () => ({
    useTranslation: () => ({ i18n: { resolvedLanguage: "en-US" } }),
}));

vi.mock("@/features/providers/config", () => ({
    useConfig: () => ({ SERVICE_MESSAGE: serviceMessage, BASE_LANGUAGE: "en-US" }),
}));

import { CunninghamProvider } from "@gouvfr-lasuite/ui-components";
import { BannerHelper } from "@/features/utils/banner-helper";
import { ServiceMessageBanner } from "./service-message-banner";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const buildServiceMessage = (
    overrides: Partial<ConfigRetrieve200SERVICEMESSAGE> = {},
): ConfigRetrieve200SERVICEMESSAGE => ({
    id: crypto.randomUUID(),
    variant: "warning",
    message: { "en-us": "Maintenance tonight" },
    is_dismissible: true,
    ...overrides,
});

describe("ServiceMessageBanner", () => {
    let container: HTMLDivElement;
    let root: Root;

    const render = () => {
        act(() => {
            root.render(
                <CunninghamProvider>
                    <ServiceMessageBanner />
                </CunninghamProvider>,
            );
        });
    };

    // A new root mimics the banner mounted again by a page load.
    const remount = () => {
        act(() => root.unmount());
        root = createRoot(container);
        render();
    };

    const banner = () => container.querySelector(".c__header-banner");
    const closeButton = () => container.querySelector<HTMLButtonElement>(".c__header-banner__close");

    beforeEach(() => {
        localStorage.clear();
        container = document.createElement("div");
        document.body.appendChild(container);
        root = createRoot(container);
    });

    afterEach(() => {
        act(() => root.unmount());
        container.remove();
        vi.useRealTimers();
    });

    it("stays hidden without a service message", () => {
        serviceMessage = undefined;
        render();

        expect(banner()).toBeNull();
    });

    it("remembers in this browser that it has been closed", () => {
        serviceMessage = buildServiceMessage();
        render();
        expect(banner()?.textContent).toContain("Maintenance tonight");

        act(() => closeButton()?.click());

        expect(banner()).toBeNull();
        expect(localStorage.getItem(SERVICE_MESSAGE_DISMISSED_KEY)).toBe(
            `service-message:${serviceMessage.id}`,
        );
        remount();
        expect(banner()).toBeNull();
    });

    it("stays hidden when closed during a previous page load", () => {
        serviceMessage = buildServiceMessage();
        localStorage.setItem(SERVICE_MESSAGE_DISMISSED_KEY, `service-message:${serviceMessage.id}`);
        render();

        expect(banner()).toBeNull();
    });

    it("is displayed again once its dismissal is forgotten, as on logout", () => {
        serviceMessage = buildServiceMessage();
        localStorage.setItem(SERVICE_MESSAGE_DISMISSED_KEY, `service-message:${serviceMessage.id}`);

        BannerHelper.clearServiceMessageDismissal();
        render();

        expect(banner()).not.toBeNull();
    });

    it("is displayed again once the message changed", () => {
        localStorage.setItem(SERVICE_MESSAGE_DISMISSED_KEY, `service-message:${crypto.randomUUID()}`);
        serviceMessage = buildServiceMessage();
        render();

        expect(banner()).not.toBeNull();
    });

    it("hides when closed from another tab", () => {
        serviceMessage = buildServiceMessage();
        render();
        expect(banner()).not.toBeNull();

        localStorage.setItem(SERVICE_MESSAGE_DISMISSED_KEY, `service-message:${serviceMessage.id}`);
        act(() => {
            window.dispatchEvent(new StorageEvent("storage", { key: SERVICE_MESSAGE_DISMISSED_KEY }));
        });

        expect(banner()).toBeNull();
    });

    it("cannot be closed when it is not dismissible, even if closed before", () => {
        serviceMessage = buildServiceMessage({ is_dismissible: false });
        localStorage.setItem(SERVICE_MESSAGE_DISMISSED_KEY, `service-message:${serviceMessage.id}`);
        render();

        expect(banner()).not.toBeNull();
        expect(closeButton()).toBeNull();
    });

    it("is displayed within its dates only, while the page stays open", () => {
        vi.useFakeTimers();
        vi.setSystemTime(new Date("2026-12-01T19:58:00Z"));
        serviceMessage = buildServiceMessage({
            starts_at: "2026-12-01T20:00:00Z",
            ends_at: "2026-12-01T20:03:00Z",
        });
        // One act per minute, as React schedules the next check once rendered.
        const advanceMinutes = (minutes: number) => {
            for (let minute = 0; minute < minutes; minute++) {
                act(() => vi.advanceTimersByTime(60 * 1000));
            }
        };
        render();
        expect(banner()).toBeNull();

        advanceMinutes(2);
        expect(banner()).not.toBeNull();

        advanceMinutes(3);
        expect(banner()).toBeNull();
    });
});
