import { useTranslation } from "react-i18next";
import { HeaderBanner } from "@gouvfr-lasuite/ui-components";
import { SERVICE_MESSAGE_DISMISSED_KEY } from "@/features/config/constants";
import { useConfig } from "@/features/providers/config";
import { I18nHelper } from "@/features/utils/i18n-helper";
import { useIsWithinPeriod } from "@/hooks/use-is-within-period";
import { useBannerDismissal } from "./use-banner-dismissal";

/**
 * Service message configured from the Django admin (site configuration),
 * displayed within its optional dates. Closing it hides it in this browser
 * until the message changes, which renews its id.
 */
export const ServiceMessageBanner = () => {
  const { SERVICE_MESSAGE, BASE_LANGUAGE } = useConfig();
  const { i18n } = useTranslation();
  const isWithinPeriod = useIsWithinPeriod(SERVICE_MESSAGE?.starts_at, SERVICE_MESSAGE?.ends_at);
  const { isDismissed, dismiss } = useBannerDismissal(
    SERVICE_MESSAGE ? `service-message:${SERVICE_MESSAGE.id}` : undefined,
    { storageKey: SERVICE_MESSAGE_DISMISSED_KEY },
  );

  if (!SERVICE_MESSAGE || !isWithinPeriod) return null;
  const isDismissible = SERVICE_MESSAGE.is_dismissible;
  if (isDismissible && isDismissed) return null;

  const language = i18n.resolvedLanguage ?? BASE_LANGUAGE;
  const label = I18nHelper.pickTranslation(SERVICE_MESSAGE.message, language, BASE_LANGUAGE);
  if (!label) return null;

  const link = SERVICE_MESSAGE.link;
  const linkLabel = link && I18nHelper.pickTranslation(link.label, language, BASE_LANGUAGE);

  return (
    <HeaderBanner
      label={label}
      color={SERVICE_MESSAGE.variant}
      ctaProps={
        link && linkLabel
          ? { label: linkLabel, href: link.url, target: "_blank", rel: "noopener noreferrer" }
          : undefined
      }
      onClose={isDismissible ? dismiss : undefined}
    />
  );
};
