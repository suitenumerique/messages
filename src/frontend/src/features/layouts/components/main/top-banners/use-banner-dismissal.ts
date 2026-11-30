import { useCallback, useSyncExternalStore } from "react";
import { BannerHelper } from "@/features/utils/banner-helper";

// Kept outside React state: the layout holding the banners is remounted when
// navigating between the mailbox, the admin and the home page, and a dismissed
// banner must not come back meanwhile, even when it cannot be stored.
const dismissedBanners = new Set<string>();
const listeners = new Set<() => void>();

const subscribe = (listener: () => void) => {
  listeners.add(listener);
  // A banner dismissed from another tab is hidden in this one too.
  window.addEventListener("storage", listener);
  return () => {
    listeners.delete(listener);
    window.removeEventListener("storage", listener);
  };
};

type BannerDismissalOptions = {
  /**
   * localStorage key remembering the dismissal across page loads. It holds the
   * last dismissed banner id only, so a banner with a new id is displayed.
   */
  storageKey?: string;
};

/**
 * Track whether the banner identified by `bannerId` has been dismissed, during
 * the current page session or, with a `storageKey`, in this browser.
 */
export const useBannerDismissal = (
  bannerId: string | undefined,
  { storageKey }: BannerDismissalOptions = {},
) => {
  const isDismissed = useSyncExternalStore(
    subscribe,
    () =>
      bannerId !== undefined &&
      (dismissedBanners.has(bannerId) ||
        (storageKey !== undefined && BannerHelper.readDismissedBanner(storageKey) === bannerId)),
  );

  const dismiss = useCallback(() => {
    if (!bannerId) return;
    dismissedBanners.add(bannerId);
    if (storageKey) BannerHelper.persistDismissedBanner(storageKey, bannerId);
    listeners.forEach((listener) => listener());
  }, [bannerId, storageKey]);

  return { isDismissed, dismiss };
};
