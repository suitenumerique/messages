import { useTranslation } from "react-i18next";
import { Restore } from "@gouvfr-lasuite/ui-components/icons";
import { Message } from "@/features/api/gen/models";
import useTrash from "@/features/message/use-trash";
import { useMailboxContext } from "@/features/providers/mailbox";
import { Icon } from "@/features/ui/components/icon";
import useAbility, { Abilities } from "@/hooks/use-ability";
import { ThreadMessageBannerItem } from "./thread-message-banners";

/**
 * Banners telling what the message itself went through: trashed, sender
 * authentication, unreadable content, skipped safety checks, suspected spam.
 */
export const useMessageStateBanners = (message: Message): ThreadMessageBannerItem[] => {
    const { t } = useTranslation();
    const { selectedThread } = useMailboxContext();
    const { markAsUntrashed } = useTrash();
    // Untrash is a shared-state mutation — only offer it to users who have
    // full edit rights on the thread.
    const canEditThread = useAbility(Abilities.CAN_EDIT_THREAD, selectedThread ?? null);

    // 'none' = we couldn't verify the sender (missing DKIM, no upstream auth
    // data); 'fail' = explicit DMARC disavowal from the sender's domain, i.e.
    // almost certainly a forgery; 'weak' = the sender's domain signed it, but
    // with a key too short to trust.
    const senderAuth = message.stmsg_headers?.['sender-auth'];
    // The stored message exists but the server cannot turn it back into
    // content, so every field renders blank.
    const isUnreadable = Boolean(message.stmsg_headers?.['unreadable']);
    // A processing step (a blocking integration/webhook, spam check, …)
    // failed repeatedly, so the message was force-delivered without it once
    // the inbound deferral window expired.
    const processingFailed = Boolean(message.stmsg_headers?.['processing-failed']);
    // Spam scanning flagged the message as probable spam but below the Junk
    // threshold, so it was delivered to the inbox with a graded marker
    // ('possible' < 'likely').
    const suspectedSpam = message.stmsg_headers?.['spam'];

    const banners: ThreadMessageBannerItem[] = [];
    if (message.is_trashed) {
        banners.push({
            key: "trashed",
            type: "info",
            icon: <Icon icon={Restore} />,
            actions: canEditThread ? [{
                label: t('Restore'),
                onClick: () => markAsUntrashed({ messageIds: [message.id] }),
            }] : undefined,
            children: <p>{t('This message is in the trash.')}</p>,
        });
    }
    if (senderAuth === 'fail') {
        banners.push({
            key: "forged-sender",
            type: "error",
            children: <p>{t("This message failed sender authentication and is likely a forgery. Do not trust it.")}</p>,
        });
    }
    if (senderAuth === 'none') {
        banners.push({
            key: "unverified-sender",
            type: "warning",
            children: <p>{t("This contact's identity could not be verified. Proceed with caution.")}</p>,
        });
    }
    if (senderAuth === 'weak') {
        banners.push({
            key: "weak-sender",
            type: "warning",
            children: <p>{t("The sender's domain uses a signing key too weak to prove this message comes from it. Proceed with caution.")}</p>,
        });
    }
    if (isUnreadable) {
        banners.push({
            key: "unreadable",
            type: "error",
            children: <p>{t("This message could not be read and cannot be displayed. Its content is still stored and support can retrieve it.")}</p>,
        });
    }
    if (processingFailed) {
        banners.push({
            key: "processing-failed",
            type: "error",
            children: <p>{t("This message was delivered without our usual safety checks. Please review it with caution.")}</p>,
        });
    }
    if (suspectedSpam === 'possible' || suspectedSpam === 'likely') {
        banners.push({
            key: "suspected-spam",
            type: "warning",
            children: <p>{suspectedSpam === 'likely'
                ? t("This message is likely spam. Review it with caution.")
                : t("This message may be spam. Review it with caution.")}</p>,
        });
    }
    return banners;
};
