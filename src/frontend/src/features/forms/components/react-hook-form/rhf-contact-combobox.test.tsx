import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { FormProvider, useForm } from "react-hook-form";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ContextMenuProvider, CunninghamProvider } from "@gouvfr-lasuite/ui-components";
import { getContactsListQueryKey, type ContactSuggestion } from "@/features/api/gen";
import { HIDE_SUGGESTION_CONFIRMED_KEY } from "@/features/config/constants";
import MailHelper from "@/features/utils/mail-helper";
import { RhfContactComboBox } from "./rhf-contact-combobox";

const confirmationModal = vi.fn();

vi.mock("react-i18next", () => ({
    useTranslation: () => ({ t: (key: string) => key }),
    Trans: ({ i18nKey, values }: { i18nKey: string, values: Record<string, string> }) => (
        <>{[i18nKey, ...Object.values(values)].join(" ")}</>
    ),
}));

vi.mock("@gouvfr-lasuite/ui-components", async (importOriginal) => ({
    ...(await importOriginal<typeof import("@gouvfr-lasuite/ui-components")>()),
    useModals: () => ({ confirmationModal }),
}));

// The mailbox the message is written from, not the one open in the app.
const FROM = { id: "from-mailbox", email: "shared@example.com" };
const BOB = "bob@example.com";
const CAROL = "carol@example.com";

const contact = (email: string, overrides: Partial<ContactSuggestion> = {}): ContactSuggestion => ({
    id: `${MailHelper.splitEmail(email)?.[0]}-id`,
    name: null,
    email,
    is_suggested: true,
    can_change_suggestion: true,
    ...overrides,
});

const json = (status: number, body: unknown) => new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
});

/** The contacts the server holds: changed by a PATCH, returned by the list. */
let serverContacts: ContactSuggestion[] = [];
const applyPatch = (url: string, init?: RequestInit) => {
    const { is_suggested } = JSON.parse(String(init?.body));
    serverContacts = serverContacts.map((listed) => (
        url.includes(`/contacts/${listed.id}/`) ? { ...listed, is_suggested } : listed
    ));
    return json(200, serverContacts.find((listed) => url.includes(`/contacts/${listed.id}/`)));
};
/** How the server answers a PATCH, by default by applying it. */
let answerPatch = async (url: string, init?: RequestInit) => applyPatch(url, init);
/** Holds the next PATCH until released: applied, or refused. */
const holdPatch = () => {
    let release: (accepted: boolean) => void = () => {};
    answerPatch = (url, init) => new Promise((resolve) => {
        release = (accepted) => resolve(accepted ? applyPatch(url, init) : json(500, { detail: "Server error" }));
    });
    return (accepted: boolean) => release(accepted);
};

/** How the server answers the list, by default at once. */
let answerList = async () => json(200, serverContacts);

const fetchMock = vi.fn(async (url: string, init?: RequestInit) => (
    init?.method === "PATCH" ? answerPatch(url, init) : answerList()
));
const patches = () => fetchMock.mock.calls
    .filter(([, init]) => init?.method === "PATCH")
    .map(([url, init]) => ({ url, body: JSON.parse(String(init?.body)) }));
// The contact lists fetched: i18n loads its translations through the same
// `fetch`, whenever its initialization gets to it. The API is called on its
// own origin.
const listRequests = () => fetchMock.mock.calls
    .filter(([url, init]) => (
        init?.method !== "PATCH" && new URL(url, window.location.origin).pathname === "/api/v1.0/contacts/"
    ))
    .map(([url]) => url);

const Form = ({ children }: { children: ReactNode }) => {
    const form = useForm({ defaultValues: { to: [] } });
    return <FormProvider {...form}>{children}</FormProvider>;
};

const pressKey = async (input: HTMLInputElement, init: KeyboardEventInit) => {
    await act(async () => {
        input.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, cancelable: true, ...init }));
    });
};
const toggleHighlighted = (input: HTMLInputElement) => pressKey(input, { key: "Delete", shiftKey: true });

const typeInto = async (input: HTMLInputElement, text: string) => {
    const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
    await act(async () => {
        setValue.call(input, text);
        input.dispatchEvent(new Event("input", { bubbles: true }));
    });
};

/** Lets the pending requests and the query cache notifications through. */
const settle = () => act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 10));
});

const suggestedEmails = () => Array.from(document.querySelectorAll('[role="option"]'))
    .map((option) => option.textContent ?? "");

/** What the modal would display of `node`. */
const textOf = async (node: ReactNode) => {
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => {
        root.render(<>{node}</>);
    });
    const text = container.textContent;
    act(() => root.unmount());
    return text;
};

const mounted: { root: Root, container: HTMLElement }[] = [];

const renderField = async (contacts: ContactSuggestion[]) => {
    serverContacts = contacts;
    const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    // Listed for the mailbox written from only: fresh, so not fetched again.
    queryClient.setQueryData(getContactsListQueryKey({ mailbox_id: FROM.id }), {
        data: contacts,
        status: 200,
        headers: new Headers(),
    });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    mounted.push({ root, container });
    await act(async () => {
        root.render(
            <QueryClientProvider client={queryClient}>
            <CunninghamProvider>
            <ContextMenuProvider>
                <Form>
                    <RhfContactComboBox name="to" label="To" mailbox={FROM} />
                </Form>
            </ContextMenuProvider>
            </CunninghamProvider>
            </QueryClientProvider>
        );
    });
    const input = container.querySelector<HTMLInputElement>("input:not([type=hidden])")!;
    await act(async () => {
        input.focus();
    });
    await pressKey(input, { key: "ArrowDown" });
    return { input };
};

describe("RhfContactComboBox", () => {
    beforeEach(() => {
        vi.stubGlobal("fetch", fetchMock);
        answerPatch = async (url, init) => applyPatch(url, init);
        answerList = async () => json(200, serverContacts);
        confirmationModal.mockResolvedValue("yes");
        sessionStorage.clear();
    });

    afterEach(() => {
        act(() => {
            mounted.splice(0).forEach(({ root, container }) => {
                root.unmount();
                container.remove();
            });
        });
        vi.clearAllMocks();
        vi.restoreAllMocks();
        vi.unstubAllGlobals();
    });

    it("suggests the contacts of the mailbox the message is written from", async () => {
        await renderField([contact(BOB)]);

        expect(suggestedEmails()).toEqual([expect.stringContaining(BOB)]);
        // Any other mailbox would have had its own list fetched.
        expect(listRequests()).toEqual([]);
    });

    it("searches every word in the name or the address, case and accents aside, the ones starting with it first", async () => {
        const LEGER = "leger@example.org";
        const { input } = await renderField([
            contact(BOB, { name: "Bob Léger" }),
            contact(CAROL, { name: "Carol Martin" }),
            contact(LEGER, { name: "Ana" }),
        ]);

        await typeInto(input, "LÉGER");
        expect(suggestedEmails()).toEqual([expect.stringContaining(LEGER), expect.stringContaining(BOB)]);
        await typeInto(input, "leger  bob");
        expect(suggestedEmails()).toEqual([expect.stringContaining(BOB)]);
    });

    it("asks to confirm hiding once a session, for the mailbox written from", async () => {
        const { input } = await renderField([contact(BOB), contact(CAROL)]);

        await toggleHighlighted(input);
        expect(confirmationModal).toHaveBeenCalledTimes(1);
        expect(await textOf(confirmationModal.mock.calls[0][0].children)).toContain(FROM.email);
        await settle();

        await pressKey(input, { key: "ArrowDown" });
        await toggleHighlighted(input);
        await settle();

        expect(confirmationModal).toHaveBeenCalledTimes(1);
        expect(patches()).toEqual([
            { url: expect.stringMatching(`/contacts/bob-id/\\?mailbox_id=${FROM.id}$`), body: { is_suggested: false } },
            { url: expect.stringMatching(`/contacts/carol-id/\\?mailbox_id=${FROM.id}$`), body: { is_suggested: false } },
        ]);
    });

    it("hides the suggestion before the server answers", async () => {
        const release = holdPatch();
        const { input } = await renderField([contact(BOB), contact(CAROL)]);

        await toggleHighlighted(input);
        await settle();

        expect(suggestedEmails()).toEqual([expect.stringContaining(CAROL)]);
        release(true);
        await settle();
        expect(suggestedEmails()).toEqual([expect.stringContaining(CAROL)]);
    });

    it("suggests it again when the server refuses to hide it", async () => {
        const release = holdPatch();
        const { input } = await renderField([contact(BOB), contact(CAROL)]);
        await toggleHighlighted(input);
        await settle();
        expect(suggestedEmails()).toEqual([expect.stringContaining(CAROL)]);
        // Back without waiting for the whole list.
        answerList = () => new Promise(() => {});

        release(false);
        await settle();

        expect(suggestedEmails()).toEqual([
            expect.stringContaining(BOB),
            expect.stringContaining(CAROL),
        ]);
    });

    it("keeps the list as the server answered, without fetching it again", async () => {
        const { input } = await renderField([contact(BOB), contact(CAROL)]);

        await toggleHighlighted(input);
        await settle();

        expect(patches()).toHaveLength(1);
        expect(listRequests()).toEqual([]);
        expect(suggestedEmails()).toEqual([expect.stringContaining(CAROL)]);
    });

    it("shows an address of the domain again through the contact the mailbox got for it", async () => {
        const AGENT = "agent@example.com";
        // Hiding an address of the domain gives the mailbox a contact of its own.
        answerPatch = async (_url, init) => json(200, contact(AGENT, {
            id: "own-agent-id",
            is_suggested: JSON.parse(String(init?.body)).is_suggested,
        }));
        const { input } = await renderField([contact(AGENT, { id: "domain-agent-id" })]);

        await toggleHighlighted(input);
        await settle();
        await typeInto(input, "agent");
        await pressKey(input, { key: "ArrowDown" });
        await toggleHighlighted(input);
        await settle();

        expect(patches()).toEqual([
            { url: expect.stringMatching(`/contacts/domain-agent-id/\\?mailbox_id=${FROM.id}$`), body: { is_suggested: false } },
            { url: expect.stringMatching(`/contacts/own-agent-id/\\?mailbox_id=${FROM.id}$`), body: { is_suggested: true } },
        ]);
        expect(suggestedEmails()).toEqual([expect.stringContaining(AGENT)]);
        expect(listRequests()).toEqual([]);
    });

    it("suggests again only the contact the server refused to hide", async () => {
        const DAVE = "dave@example.com";
        const releaseBob = holdPatch();
        const { input } = await renderField([contact(BOB), contact(CAROL), contact(DAVE)]);
        await toggleHighlighted(input);
        await settle();
        answerPatch = async (url, init) => applyPatch(url, init);
        await pressKey(input, { key: "ArrowDown" });
        await toggleHighlighted(input);
        await settle();
        expect(suggestedEmails()).toEqual([expect.stringContaining(CAROL)]);

        releaseBob(false);
        await settle();

        expect(suggestedEmails()).toEqual([
            expect.stringContaining(BOB),
            expect.stringContaining(CAROL),
        ]);
    });

    it("hides nothing when the confirmation is declined, and asks again", async () => {
        confirmationModal.mockResolvedValue("no");
        const { input } = await renderField([contact(BOB)]);

        await toggleHighlighted(input);
        await pressKey(input, { key: "ArrowDown" });
        await toggleHighlighted(input);

        expect(confirmationModal).toHaveBeenCalledTimes(2);
        expect(patches()).toEqual([]);
        expect(suggestedEmails()).toEqual([expect.stringContaining(BOB)]);
    });

    it("asks every time when the browser refuses to remember it", async () => {
        const { getItem, setItem } = Storage.prototype;
        const blocked = (key: string) => {
            if (key === HIDE_SUGGESTION_CONFIRMED_KEY) throw new Error("Storage blocked");
        };
        vi.spyOn(Storage.prototype, "getItem").mockImplementation(function (this: Storage, key) {
            blocked(key);
            return getItem.call(this, key);
        });
        vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (this: Storage, key, value) {
            blocked(key);
            setItem.call(this, key, value);
        });
        const { input } = await renderField([contact(BOB), contact(CAROL)]);

        await toggleHighlighted(input);
        await settle();
        await pressKey(input, { key: "ArrowDown" });
        await toggleHighlighted(input);
        await settle();

        expect(confirmationModal).toHaveBeenCalledTimes(2);
        expect(patches()).toHaveLength(2);
    });

    it("shows a hidden suggestion again at once, for the mailbox written from, without asking", async () => {
        const release = holdPatch();
        const { input } = await renderField([contact(BOB, { is_suggested: false })]);
        // Hidden suggestions only come up for a search no other one matches.
        await typeInto(input, "bob");
        expect(document.querySelector('[role="group"]')).not.toBeNull();
        await pressKey(input, { key: "ArrowDown" });

        await toggleHighlighted(input);
        await settle();

        expect(confirmationModal).not.toHaveBeenCalled();
        expect(patches()).toEqual([
            { url: expect.stringMatching(`/contacts/bob-id/\\?mailbox_id=${FROM.id}$`), body: { is_suggested: true } },
        ]);
        // Among the suggestions already, no longer in the hidden section.
        expect(document.querySelector('[role="group"]')).toBeNull();
        expect(suggestedEmails()).toEqual([expect.stringContaining(BOB)]);
        release(true);
        await settle();
    });
});
