import { SERVICE_MESSAGE_DISMISSED_KEY } from "@/features/config/constants";

/**
 * Helper class for the banners displayed on top of the app.
 */
export class BannerHelper {
    /**
     * Read the id of the banner last dismissed under `storageKey` in this browser.
     *
     * @param storageKey - localStorage key holding the dismissal
     * @returns The dismissed banner id, or null when there is none or the storage is blocked
     */
    static readDismissedBanner(storageKey: string): string | null {
        try {
            return localStorage.getItem(storageKey);
        } catch {
            return null;
        }
    }

    /**
     * Remember `bannerId` as the banner dismissed under `storageKey` in this
     * browser, replacing the previous one.
     *
     * @param storageKey - localStorage key holding the dismissal
     * @param bannerId - Id of the dismissed banner
     */
    static persistDismissedBanner(storageKey: string, bannerId: string): void {
        try {
            localStorage.setItem(storageKey, bannerId);
        } catch {
            // The banner stays hidden until the next page load only.
        }
    }

    /** Display the service message again in this browser if it has been closed. */
    static clearServiceMessageDismissal(): void {
        try {
            localStorage.removeItem(SERVICE_MESSAGE_DISMISSED_KEY);
        } catch {
            // Same tolerance as `MailboxHelper.clearLastActiveMailbox`: storage failures never block logout.
        }
    }
}
