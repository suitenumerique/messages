import { Fragment, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { EmailAddress, MessageRecipient } from "@/features/api/gen/models";
import { ContactChip, ContactChipDeliveryStatus, ContactChipDeliveryAction } from "@/features/ui/components/contact-chip";
import { Button } from "@gouvfr-lasuite/ui-components";

// A Reply-To address is no recipient: the message was not delivered to it,
// so it carries no delivery status.
type RecipientEntry =
    | { key: string; recipient: MessageRecipient }
    | { key: string; address: EmailAddress };

type RecipientGroup = {
    key: 'to' | 'cc' | 'bcc' | 'reply_to';
    label: string;
    entries: readonly RecipientEntry[];
};

type RecipientLineItem = {
    group: RecipientGroup['key'];
    label: string;
    entry: RecipientEntry;
    isGroupStart: boolean;
    hasComma: boolean;
};

type ThreadMessageRecipientsProps = {
    to: readonly MessageRecipient[];
    cc: readonly MessageRecipient[];
    bcc: readonly MessageRecipient[];
    replyTo: readonly EmailAddress[];
    getDeliveryStatus: (recipient: MessageRecipient) => ContactChipDeliveryStatus | undefined;
    getDeliveryActions: (recipient: MessageRecipient) => ContactChipDeliveryAction[] | undefined;
};

const toEntries = (recipients: readonly MessageRecipient[]): RecipientEntry[] =>
    recipients.map((recipient) => ({ key: recipient.id, recipient }));

/**
 * Recipients of a message, Apple Mail style: a single collapsed line
 * "To: a, b Copy: c and X more" by default. Clicking "and X more" expands to
 * the full grouped list (To / Copy / BCC / Reply to on separate rows).
 *
 * The collapsed line cannot be laid out with CSS alone because the exact
 * overflow count must be displayed: a first render pass draws every recipient
 * in a single hidden-overflow row to measure item widths, then only the items
 * fitting next to the "and X more" button are kept. Widths are cached and the
 * visible count is recomputed on container resize.
 */
const ThreadMessageRecipients = ({
    to,
    cc,
    bcc,
    replyTo,
    getDeliveryStatus,
    getDeliveryActions,
}: ThreadMessageRecipientsProps) => {
    const { t } = useTranslation();
    const [isExpanded, setIsExpanded] = useState(false);
    // null = measuring pass: render every item to capture their widths.
    const [visibleCount, setVisibleCount] = useState<number | null>(null);
    const containerRef = useRef<HTMLDivElement | null>(null);
    const itemRefs = useRef<(HTMLSpanElement | null)[]>([]);
    const ghostMoreRef = useRef<HTMLSpanElement | null>(null);
    const itemWidthsRef = useRef<number[] | null>(null);
    const moreWidthRef = useRef(0);

    const groups = useMemo<RecipientGroup[]>(() => [
        { key: 'to' as const, label: t('To: '), entries: toEntries(to) },
        { key: 'cc' as const, label: t('Copy: '), entries: toEntries(cc) },
        { key: 'bcc' as const, label: t('BCC: '), entries: toEntries(bcc) },
        { key: 'reply_to' as const, label: t('Reply to: '), entries: replyTo.map((address, index) => ({ key: `${index}-${address.email}`, address })) },
    ].filter((group) => group.entries.length > 0), [to, cc, bcc, replyTo, t]);

    const items = useMemo<RecipientLineItem[]>(() => groups.flatMap((group) =>
        group.entries.map((entry, index) => ({
            group: group.key,
            label: group.label,
            entry,
            isGroupStart: index === 0,
            hasComma: index < group.entries.length - 1,
        }))
    ), [groups]);

    const renderChip = (entry: RecipientEntry) => 'recipient' in entry ? (
        <ContactChip
            contact={entry.recipient.contact}
            status={getDeliveryStatus(entry.recipient)}
            deliveryActions={getDeliveryActions(entry.recipient)}
            displayOnlyEmail
        />
    ) : (
        <ContactChip contact={entry.address} displayOnlyEmail />
    );

    const computeVisibleCount = (containerWidth: number): number => {
        const widths = itemWidthsRef.current;
        if (!widths) return items.length;
        let usedWidth = 0;
        let count = 0;
        while (count < widths.length && usedWidth + widths[count] <= containerWidth) {
            usedWidth += widths[count];
            count += 1;
        }
        if (count >= widths.length) return widths.length;
        // Free up room for the "and X more" button, but always keep one recipient.
        while (count > 1 && usedWidth + moreWidthRef.current > containerWidth) {
            count -= 1;
            usedWidth -= widths[count];
        }
        return Math.max(count, 1);
    };

    // Recipients changed: cached widths are stale, trigger a new measuring pass.
    useLayoutEffect(() => {
        itemWidthsRef.current = null;
        setVisibleCount(null);
    }, [items]);

    useLayoutEffect(() => {
        if (isExpanded || visibleCount !== null) return;
        const container = containerRef.current;
        if (!container) return;
        itemWidthsRef.current = items.map((_, index) => itemRefs.current[index]?.offsetWidth ?? 0);
        moreWidthRef.current = ghostMoreRef.current?.offsetWidth ?? 0;
        setVisibleCount(computeVisibleCount(container.clientWidth));
    });

    useEffect(() => {
        if (isExpanded) return undefined;
        const container = containerRef.current;
        if (!container) return undefined;
        const observer = new ResizeObserver(() => {
            if (itemWidthsRef.current) {
                setVisibleCount(computeVisibleCount(container.clientWidth));
            }
        });
        observer.observe(container);
        return () => observer.disconnect();
    }, [isExpanded, items]);

    // Web fonts loading after the first paint change text metrics: re-measure once ready.
    useEffect(() => {
        let cancelled = false;
        document.fonts?.ready.then(() => {
            if (cancelled) return;
            itemWidthsRef.current = null;
            setVisibleCount(null);
        });
        return () => { cancelled = true; };
    }, []);

    if (items.length === 0) return null;

    if (isExpanded) {
        return (
            <div className="thread-message__recipients">
                <dl className="thread-message__correspondents">
                    {groups.map((group) => (
                        <Fragment key={group.key}>
                            <dt>{group.label}</dt>
                            <dd className="recipient-chip-list">
                                {group.entries.map((entry) => (
                                    <Fragment key={`${group.key}-${entry.key}`}>
                                        {renderChip(entry)}
                                    </Fragment>
                                ))}
                            </dd>
                        </Fragment>
                    ))}
                </dl>
                <Button
                    color="neutral"
                    variant="tertiary"
                    size="small"
                    type="button"
                    className="thread-message__recipients-toggle"
                    aria-expanded
                    onClick={() => setIsExpanded(false)}
                >
                    {t('Hide')}
                </Button>
            </div>
        );
    }

    const isMeasuring = visibleCount === null;
    const renderedItems = isMeasuring ? items : items.slice(0, visibleCount);
    const hiddenCount = items.length - renderedItems.length;

    return (
        <div className="thread-message__recipients">
            <div className="thread-message__recipients-line" ref={containerRef}>
                {renderedItems.map((item, index) => (
                    <span
                        key={`${item.group}-${item.entry.key}`}
                        ref={(element) => { itemRefs.current[index] = element; }}
                        className="thread-message__recipients-item"
                    >
                        {item.isGroupStart && (
                            <span className="thread-message__recipients-label">{item.label}</span>
                        )}
                        {renderChip(item.entry)}
                        {item.hasComma && !(hiddenCount > 0 && index === renderedItems.length - 1) && (
                            <span className="thread-message__recipients-separator">,&nbsp;</span>
                        )}
                    </span>
                ))}
                {!isMeasuring && hiddenCount > 0 && (
                    <Button
                        color="neutral"
                        variant="tertiary"
                        type="button"
                        size="nano"
                        className="thread-message__recipients-more"
                        aria-expanded={false}
                        onClick={() => setIsExpanded(true)}
                    >
                        {t('and {{count}} more', { count: hiddenCount })}
                    </Button>
                )}
                {isMeasuring && (
                    <span
                        ref={ghostMoreRef}
                        className="thread-message__recipients-more thread-message__recipients-more--ghost"
                        aria-hidden
                    >
                        {t('and {{count}} more', { count: items.length })}
                    </span>
                )}
            </div>
        </div>
    );
};

export default ThreadMessageRecipients;
