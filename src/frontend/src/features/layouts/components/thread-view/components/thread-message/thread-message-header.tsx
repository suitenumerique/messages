import { useCallback, useMemo } from "react";
import { useTranslation } from "react-i18next";
import { Tooltip } from "@/features/ui/components/tooltip";
import { IconType, IconSize, UserAvatar } from "@gouvfr-lasuite/ui-components";
import { MessageDeliveryStatusChoices, MessageRecipient } from "@/features/api/gen/models";
import { Badge } from "@/features/ui/components/badge";
import { ContactChip, ContactChipDeliveryStatus, ContactChipDeliveryAction } from "@/features/ui/components/contact-chip";
import { DateHelper } from "@/features/utils/date-helper";
import { useMailboxContext } from "@/features/providers/mailbox";
import { ThreadMessageHeaderProps } from "./types";
import ThreadMessageActions from "./thread-message-actions";
import ThreadMessageRecipients from "./thread-message-recipients";
import { ThreadMessageBanners } from "./thread-message-banners";
import { useAuth } from "@/features/auth";
import { Edit, Error as ErrorIcon } from "@gouvfr-lasuite/ui-components/icons";
import { Icon } from "@/features/ui/components/icon";

const ThreadMessageHeader = ({
    message,
    banners,
    draftMessage,
    isLatest,
    isFolded,
    canSendMessages,
    canRetry,
    hasSeveralRecipients,
    onToggleFold,
    onSetReplyFormMode,
    onUpdateRecipientStatus,
}: ThreadMessageHeaderProps) => {
    const { t, i18n } = useTranslation();
    const { user } = useAuth();
    const { selectedMailbox } = useMailboxContext();

    // Marks the sender chip, next to the banner telling why (see
    // useMessageStateBanners).
    const senderAuth = message.stmsg_headers?.['sender-auth'];
    const isUnverifiedSender = senderAuth === 'none';
    const isForgedSender = senderAuth === 'fail';
    const isWeakSender = senderAuth === 'weak';

    const isUserSender = useMemo(() => {
        if (!message.is_sender) return false;
        if (!message.sender_user) return true;
        if (message.sender_user.email === selectedMailbox?.email) return true;
        return false;
    }, [message.is_sender, message.sender_user, selectedMailbox?.email, user?.id]);

    const senderUserName = useMemo(() => {
        if (message.is_sender && message.sender_user && selectedMailbox?.email !== message.sender_user.email) {
            if (user?.id === message.sender_user.id) return t('You')
            return message.sender_user.full_name ?? message.sender_user.email;
        }
        return undefined;
    }, [message.is_sender, message.sender_user, selectedMailbox?.email, user?.id, t])

    const getRecipientDeliveryStatus = useCallback((recipient: MessageRecipient): ContactChipDeliveryStatus | undefined => {
        // If the message has just been sent, it has no delivery status but for the sender it is useful to show that the message is being delivered
        if (message.is_sender && recipient.delivery_status === null && !message.is_draft) {
            return { status: 'delivering', timestamp: null, message: null };
        }
        switch (recipient.delivery_status) {
            case MessageDeliveryStatusChoices.failed:
                return { status: 'undelivered', timestamp: recipient.retry_at, message: recipient.delivery_message };
            case MessageDeliveryStatusChoices.retry:
                return { status: 'delivering', timestamp: recipient.retry_at, message: recipient.delivery_message };
            case MessageDeliveryStatusChoices.cancelled:
                return { status: 'cancelled', timestamp: recipient.retry_at, message: recipient.delivery_message };
            // `sent` (external) and `internal` (same-instance) are both
            // terminal "delivered" states — keep them together. Dropping the
            // `internal` case would silently render internal mail as "no
            // status". See MessageDeliveryStatusChoices on the backend.
            case MessageDeliveryStatusChoices.sent:
            case MessageDeliveryStatusChoices.internal:
                return { status: 'delivered', timestamp: recipient.delivered_at, message: recipient.delivery_message };
            default:
                return undefined;
        }
    }, [message.is_sender, message.is_draft]);

    // Sort recipients by delivery status: failed first, then retry/null, then others
    const sortRecipientsByDeliveryStatus = useCallback((recipients: readonly MessageRecipient[]) => {
        return [...recipients].sort((a, b) => {
            const getPriority = (r: MessageRecipient) => {
                if (r.delivery_status === MessageDeliveryStatusChoices.failed) return 0;
                if (r.delivery_status === MessageDeliveryStatusChoices.retry || r.delivery_status === null) return 1;
                return 2;
            };
            return getPriority(a) - getPriority(b);
        });
    }, []);

    const sortedTo = useMemo(() => sortRecipientsByDeliveryStatus(message.to), [message.to, sortRecipientsByDeliveryStatus]);
    const sortedCc = useMemo(() => sortRecipientsByDeliveryStatus(message.cc), [message.cc, sortRecipientsByDeliveryStatus]);
    const sortedBcc = useMemo(() => sortRecipientsByDeliveryStatus(message.bcc), [message.bcc, sortRecipientsByDeliveryStatus]);

    // Get delivery actions for a recipient based on their current status
    const getRecipientDeliveryActions = useCallback(({ id: recipientId, delivery_status: recipientDeliveryStatus }: MessageRecipient): ContactChipDeliveryAction[] | undefined => {
        if (!onUpdateRecipientStatus) return undefined;

        const actions: ContactChipDeliveryAction[] = [];

        // FAILED -> can retry (if allowed) or dismiss
        if (canRetry && recipientDeliveryStatus === MessageDeliveryStatusChoices.failed) {
            actions.push({
                label: t('Retry'),
                onClick: () => onUpdateRecipientStatus(recipientId, 'retry'),
            });
        }
        // RETRY or FAILED -> can cancel
        if (recipientDeliveryStatus === MessageDeliveryStatusChoices.retry || recipientDeliveryStatus === MessageDeliveryStatusChoices.failed) {
            actions.push({
                label: t('Cancel'),
                onClick: () => onUpdateRecipientStatus(recipientId, 'cancelled'),
            });
        }

        return actions.length > 0 ? actions : undefined;
    }, [onUpdateRecipientStatus, canRetry, t]);

    return (
        <header className="thread-message__header">
            <button
                className="thread-message__header-toggle"
                onClick={onToggleFold}
                disabled={isLatest}
                aria-hidden={isLatest}
                aria-label={isFolded ? t('Unfold message') : t('Fold message')}
                title={isFolded ? t('Unfold message') : t('Fold message')}
            />
            <div>
                {/* Under the fold toggle as the rest of the header, so that a
                    click on a banner folds or unfolds the message too. */}
                <ThreadMessageBanners banners={banners} />
                <div className="thread-message__header-content">
                    <div className="thread-message__header-content-avatar">
                        {message.is_unread && <span className="thread-message__read-indicator" aria-hidden="true" />}
                        <UserAvatar fullName={message.sender.name || message.sender.email} />
                    </div>
                    <div className="thread-message__header-content-info">
                        <div className="thread-message__header-rows">
                            <div className="thread-message__header-column thread-message__header-column--left flex-row flex-align-center">
                                <ContactChip
                                    className="thread-message__sender-chip"
                                    contact={message.sender}
                                    isUser={isUserSender}
                                    senderUserName={senderUserName}
                                    status={isForgedSender ? 'forged' : isWeakSender ? 'weak' : isUnverifiedSender ? 'unverified' : undefined}
                                    displayOnlyFullName={isFolded}
                                />
                            </div>
                            <div className="thread-message__header-column thread-message__header-column--right flex-row flex-align-center">
                                <div className="thread-message__metadata">
                                    <div className="flex-row">
                                        {message.is_spam && (
                                            <Tooltip placement="bottom" content={t('This message has been reported as spam.')}>
                                                <Badge aria-label={t('Spam')} variant="tertiary" color="warning">
                                                    <Icon icon={ErrorIcon} size={IconSize.X_SMALL} />
                                                </Badge>
                                            </Tooltip>
                                        )}
                                        {(message.is_draft || draftMessage) && (
                                            <Tooltip placement="bottom" content={t('This message has a draft')}>
                                                <Badge aria-label={t('Draft')} variant="tertiary" color="neutral">
                                                    <Icon icon={Edit} size={IconSize.X_SMALL} />
                                                </Badge>
                                            </Tooltip>
                                        )}
                                        {message.attachments.length > 0 && (
                                            <Tooltip placement="bottom" content={t('This message has {{count}} attachments', { count: message.attachments.length, defaultValue_one: 'This message has one attachment' })}>
                                                <Badge
                                                    aria-label={t('{{count}} attachments', { count: message.attachments.length })}
                                                    color="neutral"
                                                    variant="tertiary"
                                                >
                                                    <Icon type={IconType.FILLED} name="attachment" size={IconSize.SMALL} />
                                                </Badge>
                                            </Tooltip>
                                        )}
                                    </div>
                                    {message.created_at && (
                                        <p className="thread-message__date">
                                            {t('{{date}} at {{time}}', {
                                                date: DateHelper.formatDate(message.created_at, i18n.resolvedLanguage, false),
                                                time: new Date(message.created_at).toLocaleString(i18n.resolvedLanguage, {
                                                    minute: '2-digit',
                                                    hour: '2-digit',
                                                })
                                            })}
                                        </p>
                                    )}
                                </div>
                                <ThreadMessageActions
                                    message={message}
                                    isFolded={isFolded}
                                    isLatest={isLatest}
                                    canSendMessages={canSendMessages}
                                    hasSeveralRecipients={hasSeveralRecipients}
                                    onSetReplyFormMode={onSetReplyFormMode}
                                    onToggleFold={onToggleFold}
                                />
                            </div>
                        </div>
                        {!isFolded && (
                            <div className="thread-message__header-rows">
                                <div className="thread-message__header-column thread-message__header-column--left">
                                    <ThreadMessageRecipients
                                        to={sortedTo}
                                        cc={sortedCc}
                                        bcc={sortedBcc}
                                        replyTo={message.reply_to}
                                        getDeliveryStatus={getRecipientDeliveryStatus}
                                        getDeliveryActions={getRecipientDeliveryActions}
                                    />
                                </div>
                            </div>
                        )}
                    </div>
                </div>
                {
                    isFolded && message.snippet && (
                        <div className="thread-message__header-rows thread-message__header-rows--snippet">
                            <p className="thread-message__snippet">{message.snippet}</p>
                        </div>
                    )
                }
            </div>
        </header>
    );
};

export default ThreadMessageHeader;
