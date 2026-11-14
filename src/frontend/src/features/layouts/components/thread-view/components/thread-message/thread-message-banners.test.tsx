import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { Message } from "@/features/api/gen/models";
import { BannerProps } from "@/features/ui/components/banner";
import { sortBannersBySeverity, ThreadMessageBannerItem, ThreadMessageBanners } from "./thread-message-banners";
import { useMessageStateBanners } from "./use-message-state-banners";

vi.mock("react-i18next", () => ({
    useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock("@/features/ui/components/banner", () => ({
    Banner: ({ type, children }: BannerProps) => <div data-type={type}>{children}</div>,
}));
vi.mock("@/features/ui/components/icon", () => ({ Icon: () => null }));
vi.mock("@/features/message/use-trash", () => ({
    default: () => ({ markAsUntrashed: vi.fn() }),
}));
vi.mock("@/features/providers/mailbox", () => ({
    useMailboxContext: () => ({ selectedThread: null }),
}));
vi.mock("@/hooks/use-ability", () => ({
    default: () => true,
    Abilities: { CAN_EDIT_THREAD: "can_edit_thread" },
}));

const banner = (key: string, type: ThreadMessageBannerItem["type"]): ThreadMessageBannerItem =>
    ({ key, type, children: key });

describe("sortBannersBySeverity", () => {
    it("should put the most severe first, keeping the given order within a severity", () => {
        const banners = [
            banner("trashed", "info"),
            banner("spam", "warning"),
            banner("forged", "error"),
            banner("images", "neutral"),
            banner("unverified", "warning"),
            banner("unreadable", "error"),
        ];
        expect(sortBannersBySeverity(banners).map(({ key }) => key))
            .toEqual(["forged", "unreadable", "spam", "unverified", "trashed", "images"]);
    });
});

describe("ThreadMessageBanners", () => {
    it("should render nothing without banners", () => {
        expect(renderToStaticMarkup(<ThreadMessageBanners banners={[]} />)).toBe("");
    });

    it("should stack the banners in their given order", () => {
        const html = renderToStaticMarkup(
            <ThreadMessageBanners banners={[banner("forged", "error"), banner("trashed", "info")]} />
        );
        expect(html).toBe(
            '<div class="thread-message__banners"><div data-type="error">forged</div><div data-type="info">trashed</div></div>'
        );
    });
});

describe("useMessageStateBanners", () => {
    const getBannerKeys = (overrides: Partial<Message>): string[] => {
        const message = {
            id: "message-id",
            is_trashed: false,
            stmsg_headers: {},
            ...overrides,
        } as Message;
        let keys: string[] = [];
        const Probe = () => {
            keys = useMessageStateBanners(message).map(({ key }) => key);
            return null;
        };
        renderToStaticMarkup(<Probe />);
        return keys;
    };

    it("should show no banner for a plain message", () => {
        expect(getBannerKeys({})).toEqual([]);
    });

    it("should show every state the message is in, so that they stack", () => {
        expect(getBannerKeys({
            is_trashed: true,
            stmsg_headers: { "sender-auth": "none", spam: "likely", "processing-failed": "true" },
        })).toEqual(["trashed", "unverified-sender", "processing-failed", "suspected-spam"]);
    });

    it("should tell a forged sender from an unverified one", () => {
        expect(getBannerKeys({ stmsg_headers: { "sender-auth": "fail" } })).toEqual(["forged-sender"]);
    });

    it("should tell a sender signing with a weak key", () => {
        expect(getBannerKeys({ stmsg_headers: { "sender-auth": "weak" } })).toEqual(["weak-sender"]);
    });
});
