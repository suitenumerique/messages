import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SERVICE_MESSAGE_DISMISSED_KEY } from "@/features/config/constants";
import { BannerHelper } from ".";

describe("BannerHelper", () => {
    beforeEach(() => {
        localStorage.clear();
    });

    afterEach(() => {
        vi.restoreAllMocks();
    });

    it("round-trips the last dismissed banner", () => {
        expect(BannerHelper.readDismissedBanner("banner-key")).toBeNull();

        BannerHelper.persistDismissedBanner("banner-key", "banner-1");
        BannerHelper.persistDismissedBanner("banner-key", "banner-2");

        expect(BannerHelper.readDismissedBanner("banner-key")).toBe("banner-2");
    });

    it("clears the service message dismissal", () => {
        BannerHelper.persistDismissedBanner(SERVICE_MESSAGE_DISMISSED_KEY, "service-message:1");

        BannerHelper.clearServiceMessageDismissal();

        expect(BannerHelper.readDismissedBanner(SERVICE_MESSAGE_DISMISSED_KEY)).toBeNull();
    });

    it("tolerates a storage that throws", () => {
        const failure = new DOMException("The operation is insecure.", "SecurityError");
        vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw failure; });
        vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw failure; });
        vi.spyOn(Storage.prototype, "removeItem").mockImplementation(() => { throw failure; });

        expect(() => BannerHelper.persistDismissedBanner("banner-key", "banner-1")).not.toThrow();
        expect(BannerHelper.readDismissedBanner("banner-key")).toBeNull();
        expect(() => BannerHelper.clearServiceMessageDismissal()).not.toThrow();
    });
});
