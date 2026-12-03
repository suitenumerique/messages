import { describe, expect, it, vi } from "vitest";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { CunninghamProvider } from "@gouvfr-lasuite/ui-components";
import { EmailAddress, MessageRecipient } from "@/features/api/gen/models";
import ThreadMessageRecipients from "./thread-message-recipients";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

// Translations load over HTTP, which suspends `useTranslation` forever in
// jsdom; the keys are enough to tell the groups apart. `t` must keep its
// identity across renders, as the real one does: the recipient groups are
// memoized on it and each new group triggers a new measuring pass.
vi.mock("react-i18next", () => {
    const t = (key: string) => key;
    return { useTranslation: () => ({ t }) };
});

// jsdom has no layout: every item measures 0px, so the collapsed line keeps
// them all and the observer only has to exist.
vi.stubGlobal("ResizeObserver", class {
    observe() {}
    unobserve() {}
    disconnect() {}
});

const recipient = (id: string, email: string): MessageRecipient => ({
    id,
    contact: { id: `contact-${id}`, name: null, email },
    delivery_status: null,
    delivery_message: null,
    retry_at: null,
    delivered_at: null,
});

const render = async (replyTo: EmailAddress[]) => {
    const getDeliveryStatus = vi.fn<(recipient: MessageRecipient) => undefined>(() => undefined);
    const container = document.createElement("div");
    document.body.appendChild(container);
    await act(async () => {
        createRoot(container).render(
            <CunninghamProvider>
                <ThreadMessageRecipients
                    to={[recipient("1", "bob@example.com")]}
                    cc={[]}
                    bcc={[]}
                    replyTo={replyTo}
                    getDeliveryStatus={getDeliveryStatus}
                    getDeliveryActions={() => undefined}
                />
            </CunninghamProvider>
        );
    });
    return { container, getDeliveryStatus };
};

const getLines = (container: HTMLElement) =>
    Array.from(container.querySelectorAll(".thread-message__recipients-item")).map((item) =>
        item.textContent?.replace(/ /g, " ").trim()
    );

describe("ThreadMessageRecipients", () => {
    it("lists the Reply-To addresses after the recipients", async () => {
        const { container, getDeliveryStatus } = await render([
            { name: "Help Desk", email: "support@example.org" },
            { name: null, email: "other@example.net" },
        ]);

        expect(getLines(container)).toEqual([
            "To: bob@example.com",
            "Reply to: support@example.org,",
            "other@example.net",
        ]);
        // The message was never delivered to a Reply-To address: no status.
        expect(new Set(getDeliveryStatus.mock.calls.map(([entry]) => entry.id))).toEqual(new Set(["1"]));
    });

    it("shows no Reply to group without Reply-To addresses", async () => {
        const { container } = await render([]);

        expect(getLines(container)).toEqual(["To: bob@example.com"]);
    });
});
