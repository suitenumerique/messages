import { IconType, Spinner } from "@gouvfr-lasuite/ui-components";
import { Button, useModals } from "@gouvfr-lasuite/ui-components";
import { Tooltip } from "@/features/ui/components/tooltip";
import { clsx } from "clsx";
import { useCallback, useEffect, useMemo, useState, useRef, forwardRef, useImperativeHandle } from "react";
import { FormProvider, useForm, useWatch } from "react-hook-form";
import { useTranslation } from "react-i18next";
import z from "zod";
import { zodResolver } from "@hookform/resolvers/zod";
import { Attachment, DraftMessageRequestRequest, draftCreateResponse200, getContactsListQueryKey, Mailbox, Message, sendCreateResponse200, Thread, useDraftCreate, useDraftUpdate2, useMessagesDestroy, useSendCreate, ThreadAccessRoleChoices } from "@/features/api/gen";
import { useQueryClient } from "@tanstack/react-query";
import { MessageComposer, MessageComposerHandle, QuoteType } from "@/features/forms/components/message-composer";
import { useMailboxContext } from "@/features/providers/mailbox";
import MailHelper, { SUBJECT_MAX_LENGTH, UNICODE_EMAIL_REGEX } from "@/features/utils/mail-helper";
import { RhfInput, RhfSelect } from "../react-hook-form";
import { addToast, ToasterItem } from "@/features/ui/components/toaster";
import { toast } from "react-toastify";
import { useSentBox } from "@/features/providers/sent-box";
import { useLocation, useNavigate } from "@tanstack/react-router";
import { useDropzone } from "react-dropzone";
import { AttachmentBucket, AttachmentUploader } from "./attachment-uploader";
import { DropZone } from "./dropzone";
import { RhfContactComboBox } from "../react-hook-form/rhf-contact-combobox";
import { isComboBoxChipDrag } from "../combobox";
import useAbility, { Abilities } from "@/hooks/use-ability";
import i18n from "@/features/i18n/initI18n";
import { DropdownButton } from "@/features/ui/components/dropdown-button";
import { PREFER_SEND_MODE_KEY, PreferSendMode } from "@/features/config/constants";
import { DraftSaveStatus } from "./draft-save-status";
import { isFocusMoveWithinToolbar } from "@/features/blocknote/toolbar-focus";
import { useUrlSearchParams } from "@/hooks/use-url-search-params";
import { useConfig } from "@/features/providers/config";
import { DriveAttachmentPicker, DriveFile } from "./drive-attachment-picker";
import { useAttachments } from "@/features/forms/hooks/use-attachments";
import { MessageComposerHelper } from "@/features/utils/composer-helper";
import { Icon } from "@/features/ui/components/icon";
import { Banner } from "@/features/ui/components/banner";
import { AttachFile, Send, Trash, Warning } from "@gouvfr-lasuite/ui-components/icons";

export type MessageFormMode = "new" | "reply" | "reply_all" | "forward";

interface MessageFormProps {
    // For reply mode
    draftMessage?: Message;
    parentMessage?: Message;
    mode?: MessageFormMode;
    // For new message mode
    showSubject?: boolean;
    // Pins the form to a mailbox/thread independent of the current selection,
    // so a floating or popped-out compose surface keeps its original context
    // while the user navigates elsewhere. `threadOverride: null` means
    // "explicitly no thread"; `undefined` falls back to the selected thread.
    mailboxOverride?: Mailbox;
    threadOverride?: Thread | null;
    // Disables the navigation side effects (thread unselection, redirect on
    // sender change) that only make sense when the form lives in the main
    // mailbox view.
    standalone?: boolean;
    // "compact" is designed for small surfaces (floating compose window): the
    // composer becomes the main flexible element, permanent helper texts are
    // dropped and attachments are managed from the footer toolbar.
    variant?: "default" | "compact";
    onClose?: () => void;
    onSuccess?: () => void;
    // Allow to notify parent when the draft is deleting
    onDeletableChange?: (deletable: boolean) => void;
    // Allow to notify parent when the form is submitting
    onSubmittingChange?: (isSubmitting: boolean) => void;
    onDraftChange?: (draft: Message | undefined) => void;
    onSubjectChange?: (subject: string) => void;
    // `isPending` is true while the draft is being transferred to `senderId`,
    // which reverts to the previous sender if the transfer fails.
    onSenderChange?: (senderId: string, isPending: boolean) => void;
}

// Zod schema for form validation. Shares MailHelper's pattern so the combobox
// and the form agree: an accented address is accepted here and warned about
// below, rather than being reported as a plain syntax error.
const emailArraySchema = z.array(
    z.email({ pattern: UNICODE_EMAIL_REGEX, error: i18n.t("The email {{email}} is invalid.") })
);
const attachmentSchema = z.object({
    blobId: z.string(), // Can be UUID or msg_{messageId}_{index} format
    name: z.string(),
    cid: z.string().optional().nullable(),
    size: z.number().optional(), // Size in bytes, present for inline images
});
const driveAttachmentSchema = z.object({
    id: z.string(),
    name: z.string(),
    url: z.url(),
    type: z.string(),
    size: z.number(),
    created_at: z.string(),
});
const messageFormSchema = z.object({
    from: z.string().nonempty({ error: i18n.t("Mailbox is required.") }),
    to: emailArraySchema,
    cc: emailArraySchema.optional(),
    bcc: emailArraySchema.optional(),
    subject: z.string().trim(),
    messageDraftBody: z.string().optional().readonly(),
    attachments: z.array(attachmentSchema).optional(),
    driveAttachments: z.array(driveAttachmentSchema).optional(),
    signatureId: z.string().optional().nullable(),
});

export type MessageFormValues = z.infer<typeof messageFormSchema>;

// Imperative handle so a parent (e.g. the draft compose surface header) can
// trigger the form's coordinated draft deletion instead of duplicating its
// autosave-aware logic.
export type MessageFormHandle = {
    deleteDraft: () => Promise<void>;
    // Deletes the draft without asking for confirmation. The surrounding
    // surface (e.g. the floating window close flow) owns the confirmation UX.
    discardDraft: (options?: { notify?: boolean }) => Promise<void>;
    saveDraftNow: () => Promise<string | undefined>;
    ensureDraftId: () => Promise<string | undefined>;
    hasUnsavedContent: () => boolean;
    // Whether the user actually touched this form since it mounted: a draft
    // save was attempted (saves only trigger on user-caused dirtiness) or
    // dirty fields are pending. Programmatic changes (signature application,
    // BlockNote normalization) never count — see withProgrammaticChange in
    // the composer. Drives the draft-window recycling.
    wasUserEdited: () => boolean;
    getDraftId: () => string | undefined;
    // Submits the form exactly like its internal Send button (validation
    // and permission checks included), for external send CTAs such as the
    // mobile sheet header. `archive` overrides the preferred send mode for
    // this send only.
    requestSend: (options?: { archive?: boolean }) => void;
    getPreferredSendMode: () => PreferSendMode;
    setPreferredSendMode: (mode: PreferSendMode) => void;
};

const DRAFT_TOAST_ID = "MESSAGE_FORM_DRAFT_TOAST";
// Shared by the recipient fields of every composer: a recipient can be
// dragged from one field to another, also of another composer.
const RECIPIENTS_DRAG_GROUP = "recipients";

export const MessageForm = forwardRef<MessageFormHandle, MessageFormProps>(({
    parentMessage,
    mode = "new",
    draftMessage,
    mailboxOverride,
    threadOverride,
    standalone = false,
    variant = "default",
    onClose,
    onSuccess,
    onDeletableChange,
    onSubmittingChange,
    onDraftChange,
    onSubjectChange,
    onSenderChange,
}, ref) => {
    const { t } = useTranslation();
    const navigate = useNavigate();
    const location = useLocation();
    const searchParams = useUrlSearchParams();
    const config = useConfig();
    const modals = useModals();
    const composerRef = useRef<MessageComposerHandle>(null);
    const footerRef = useRef<HTMLElement>(null);
    const [draft, setDraftState] = useState<Message | undefined>(draftMessage);
    const {
      selectedMailbox,
      selectedThread,
      mailboxes,
      messages,
      removeMessages,
      patchMessages,
      invalidateMailbox,
      invalidateThreadList,
      invalidateThreadsStats,
      unselectThread,
      unpinThreads,
      pinThreads
    } = useMailboxContext();
    // Synchronous mirror of `draft`. `saveDraftInner` may be re-entered (via
    // composer onChange firing right after `ensureDraft` resolves) before
    // React commits the previous setDraft, so the closure-captured `draft`
    // would be stale and we'd POST a second time instead of PATCH.
    const draftRef = useRef<Message | undefined>(draftMessage);
    const setDraft = (next: Message | undefined) => {
        draftRef.current = next;
        setDraftState(next);
        onDraftChange?.(next);
    };
    const effectiveMailbox = mailboxOverride ?? selectedMailbox;
    const effectiveThread = threadOverride === undefined ? selectedThread : threadOverride;
    const [preferredSendMode, setPreferredSendMode] = useState<PreferSendMode>(() => {
        if (mode === 'new') return PreferSendMode.SEND;
        return localStorage.getItem(PREFER_SEND_MODE_KEY) as PreferSendMode ?? PreferSendMode.SEND;
    });
    const saveDraftPromiseRef = useRef<Promise<string | undefined> | null>(null);
    // Whether a draft save was attempted since mount. Set before the mutation
    // fires (a failed save still means user content diverged from the server),
    // it survives the form.reset that clears dirtyFields — see wasUserEdited.
    const hasSavedSinceMountRef = useRef(false);
    // Blocks any non-forced draft save, and any second send, from the moment a
    // send starts until it fails (a successful send leaves it set: the
    // message is no longer a draft). A draft PUT racing the send rewrites the
    // recipients of a message already being delivered server-side. A ref (not
    // state) so the guard is visible
    // synchronously from the autosave timer and saveDraftInner, and survives
    // the re-arms done by saveDraftInner's finally and the [draft] effect.
    const isSendingRef = useRef(false);
    // Second send guard, for the "Send anyway?" confirmation which runs before
    // isSendingRef is set: that one also locks autosave, which must keep
    // running while the user hesitates.
    const isConfirmingSendRef = useRef(false);
    const [isSubmitting, setIsSubmitting] = useState(false);
    const [isTransferringSender, setIsTransferringSender] = useState(false);
    // Synchronous mirror of `isTransferringSender` for handleSubmit: the send
    // CTAs living outside the form (mobile sheet header) cannot see the
    // disabled send button, and a send fired mid-transfer would target a
    // draft whose mailbox is still undecided.
    const isTransferringSenderRef = useRef(false);
    // Screen reader counterpart of the sender transfer feedback: the spinner
    // and the "From" field reverting on failure are visual only.
    const [senderTransferAnnouncement, setSenderTransferAnnouncement] = useState("");
    const [currentTime, setCurrentTime] = useState(new Date());
    const autoSaveTimerRef = useRef<NodeJS.Timeout | null>(null);
    const saveDraftRef = useRef<() => void>(() => {});
    const compact = variant === "compact";
    const quoteType: QuoteType | undefined = mode !== "new" ? (mode === "forward" ? "forward" : "reply") : undefined;
    const hideSubjectField = Boolean(draftMessage?.parent_id ?? parentMessage);
    // For replies/forwards, only allow sending from a mailbox that has access to the thread.
    const availableMailboxes = useMemo(() => {
        if (!mailboxes) return [];
        if (mode === "new" || !effectiveThread) return mailboxes;
        const allowedMailboxIds = new Set(effectiveThread.accesses.filter(access => access.role === ThreadAccessRoleChoices.editor).map((access) => access.mailbox.id));
        return mailboxes.filter((mailbox) => allowedMailboxIds.has(mailbox.id));
    }, [mailboxes, mode, effectiveThread]);
    const defaultSenderId = availableMailboxes.find((mailbox) => {
        if (draft?.sender) return draft.sender.email === mailbox.email;
        return effectiveMailbox?.id === mailbox.id;
    })?.id ?? availableMailboxes[0]?.id;
    // Effective sender used by reply prefills: defaultSenderId can diverge from
    // selectedMailbox after the availableMailboxes filter, so recipient filters
    // and the "reply to self" branch must align on the chosen sender.
    const replySenderEmail =
        draft?.sender?.email ??
        availableMailboxes.find((mailbox) => mailbox.id === defaultSenderId)?.email ??
        effectiveMailbox?.email;
    const hideFromField = defaultSenderId && availableMailboxes.length === 1;
    const { addQueuedMessage } = useSentBox();
    const queryClient = useQueryClient();

    const getMailboxOptions = () => {
        return availableMailboxes.map((mailbox) => ({
            label: mailbox.email,
            value: mailbox.id
        }));
    }

    const isReplySender = useCallback(
        (email: string) => !!replySenderEmail && MailHelper.isSameAddress(email, replySenderEmail),
        [replySenderEmail]
    );

    const toRecipients = useMemo(() => {
        if (draft) return draft.to.map(({ contact }) => contact.email);
        if (!mode.startsWith("reply") || !parentMessage) return [];

        if (mode === "reply_all") {
            return MailHelper.uniqueAddresses([
                ...MailHelper.getReplyAddresses(parentMessage, replySenderEmail),
                ...parentMessage.to.map(({ contact }) => contact.email)
            ].filter((email) => !isReplySender(email)));
        }
        // If the sender is replying to himself, we can consider that it prefers
        // to reply to the message recipient.
        if (isReplySender(parentMessage.sender.email)) {
            if (parentMessage.to.length > 0) {
                return parentMessage.to.map(({ contact }) => contact.email);
            }
            if (parentMessage.cc.length > 0) {
                return parentMessage.cc.map(({ contact }) => contact.email);
            }
            if (parentMessage.bcc.length > 0) {
                return parentMessage.bcc.map(({ contact }) => contact.email);
            }
        }
        return MailHelper.getReplyAddresses(parentMessage, replySenderEmail);
    }, [parentMessage, mode, draft, replySenderEmail, isReplySender]);

    const ccRecipients = useMemo(() => {
        if (draft) return draft.cc.map(({ contact }) => contact.email);
        if (mode === "reply_all" && parentMessage) {
            // A mailing list often stands both in the Reply-To, hence in To,
            // and in the Cc.
            return MailHelper.dedupeRecipients({
                to: toRecipients,
                cc: parentMessage.cc
                    .map(({ contact }) => contact.email)
                    .filter((email) => !isReplySender(email)),
            }).cc;
        }
        return [];
    }, [parentMessage, mode, draft, isReplySender, toRecipients]);

    const [showCCField, setShowCCField] = useState(ccRecipients.length > 0);
    const [showBCCField, setShowBCCField] = useState((draftMessage?.bcc?.length ?? 0) > 0);

    const getDefaultSubject = () => {
        if (draft?.subject) return draft.subject
        if (parentMessage) {
            if (mode === "forward") return MailHelper.prefixSubjectIfNeeded(parentMessage.subject ?? "", "Fwd:");
            if (mode.startsWith("reply")) return MailHelper.prefixSubjectIfNeeded(parentMessage.subject ?? "", "Re:");
        }

        return '';
    }

    const getDefaultAttachments = () => {
        let attachments: Attachment[] = [];
        if (draft?.attachments) attachments = [...draft.attachments];
        if (mode === "forward" && parentMessage?.attachments) attachments = [...parentMessage.attachments];
        return attachments;
    }

    const formDefaultValues = useMemo(() => {
        const [draftBody, draftDriveAttachments] = MailHelper.extractDriveAttachmentsFromDraft(draft?.draftBody ?? '');
        return {
            from: defaultSenderId ?? '',
            to: toRecipients,
            cc: ccRecipients,
            bcc: draft?.bcc?.map(({ contact }) => contact.email) ?? [],
            subject: getDefaultSubject(),
            messageDraftBody: draftBody,
            attachments: getDefaultAttachments(),
            driveAttachments: draftDriveAttachments,
            signatureId: draft?.signature?.id,
        }
    }, [draft, defaultSenderId, toRecipients, ccRecipients, parentMessage, mode])

    // The template the user started from, frozen at mount. `formDefaultValues`
    // tracks `draft`, so it absorbs every autosave: comparing against it made
    // saved content read as "nothing was written", and closing a window then
    // silently deleted a perfectly good draft.
    const initialFormValuesRef = useRef(formDefaultValues);

    const form = useForm({
        resolver: zodResolver(messageFormSchema),
        mode: "onBlur",
        reValidateMode: "onBlur",
        shouldFocusError: false,
        defaultValues: formDefaultValues,
    });

    // The hidden "cc" and "bcc" fields a recipient drag opened, to close
    // again if left empty.
    const revealedByChipDragRef = useRef(new Set<"cc" | "bcc">());

    const currentToRecipients = useWatch({
        control: form.control,
        name: "to",
    }) || [];

    const currentCcRecipients = useWatch({
        control: form.control,
        name: "cc",
    }) || [];

    const currentBccRecipients = useWatch({
        control: form.control,
        name: "bcc",
    }) || [];

    const currentSenderId = useWatch({
        control: form.control,
        name: "from",
    });
    const currentSubject = useWatch({
        control: form.control,
        name: "subject",
    });
    const currentSender = mailboxes?.find((mailbox) => mailbox.id === currentSenderId);
    const canEditCurrentThread = useAbility(Abilities.CAN_EDIT_THREAD, effectiveThread);
    const canEditThread = mode === "new" ? true : canEditCurrentThread;
    const canSendMessages = useAbility(Abilities.CAN_SEND_MESSAGES, currentSender!) && canEditThread;
    const canWriteMessages = useAbility(Abilities.CAN_WRITE_MESSAGES, currentSender!) && canEditThread;
    const canChangeSender = !draft || canWriteMessages;
    // Same gate as the in-form delete button below: requires write rights on the
    // sender mailbox AND edit rights on the thread, and an existing draft.
    const canDeleteDraft = canWriteMessages && !!draft;

    const initialAttachments = useMemo((): (Attachment | DriveFile)[] => {
        // Include parent message attachments when forwarding
        const forwardedAttachments = (mode === "forward" && !draft && parentMessage?.attachments)
            ? parentMessage.attachments
            : [];
        const [, draftDriveAttachments] = MailHelper.extractDriveAttachmentsFromDraft(draft?.draftBody ?? '');
        return [...(draft?.attachments ?? []), ...forwardedAttachments, ...(draftDriveAttachments ?? [])];
    }, [draft, mode, parentMessage]);

    const attachmentHook = useAttachments({
        mailboxId: currentSenderId,
        initialAttachments,
        form,
        onChange: () => saveDraftRef.current(),
        maxAttachmentSize: config.MAX_OUTGOING_ATTACHMENT_SIZE,
    });
    // The send reads the attachments from the saved draft: a file still
    // uploading would silently be left out of the message.
    const isUploadingAttachments = attachmentHook.uploadingQueue.length > 0;

    // Form-level drop target for the compact variant: the permanent uploader
    // block is gone, so the whole form surface accepts dropped files and the
    // footer paperclip button opens the file picker. No `maxSize`: the hook
    // enforces the limit with feedback, see AttachmentUploader.
    const formDropzone = useDropzone({
        onDrop: (acceptedFiles) => attachmentHook.uploadFiles(acceptedFiles),
        disabled: !compact || !canWriteMessages,
        noClick: true,
        noKeyboard: true,
    });

    const totalRecipients = useMemo(() => {
        return (currentToRecipients?.length || 0) + (currentCcRecipients?.length || 0) + (currentBccRecipients?.length || 0);
    }, [currentToRecipients, currentCcRecipients, currentBccRecipients]);

    const showRecipientLimitWarning = useMemo(() => {
        const maxRecipients = config.MAX_RECIPIENTS_PER_MESSAGE;
        return maxRecipients > 0 && totalRecipients > maxRecipients;
    }, [config.MAX_RECIPIENTS_PER_MESSAGE, totalRecipients]);
    const recipientLimitText = showRecipientLimitWarning
        ? t("{{count}} recipients out of {{max}} max: shorten the list to send.", { count: totalRecipients, max: config.MAX_RECIPIENTS_PER_MESSAGE })
        : undefined;
    // The limit is counted across To, Cc and Bcc: every field holding
    // recipients carries the error and its explanation, an empty one has
    // nothing to shorten.
    const getRecipientLimitItems = (recipients: string[]): string[] =>
        recipientLimitText && recipients.length > 0 ? [recipientLimitText] : [];
    const getRecipientLimitState = (recipients: string[]) =>
        showRecipientLimitWarning && recipients.length > 0 ? "error" : undefined;

    const allRecipients = useMemo(
        () => [...currentToRecipients, ...currentCcRecipients, ...currentBccRecipients],
        [currentToRecipients, currentCcRecipients, currentBccRecipients]
    );

    // Accented recipients split into two very different cases, so they get two
    // different warnings. An accented domain always sends (the server IDNA-encodes
    // it). An accented local part needs SMTPUTF8 (RFC 6531) from the receiving
    // server, which has no fallback: it either supports it or the message is
    // undeliverable there. The backend fails the whole SMTP transaction in that
    // case rather than splitting it, so one accented address can cost the send.
    const accentedLocalPartRecipients = useMemo(
        () => allRecipients.filter(MailHelper.hasNonAsciiLocalPart, MailHelper),
        [allRecipients]
    );
    const hasOtherRecipients = allRecipients.length > accentedLocalPartRecipients.length;

    // Per-recipient notice, shown on the chip and under the field. Kept to one
    // short line on purpose: it has to fit a phone screen and the docked
    // compose window without eating the writing area. The full explanation
    // is only given at send time, where the user has a decision to make.
    const getRecipientWarning = (email: string): string | undefined => {
        if (MailHelper.hasNonAsciiLocalPart(email)) return t("Accented characters before the @: delivery is not guaranteed.");
        if (MailHelper.hasNonAsciiDomain(email)) return t("Accented characters after the @: the address will be converted on send.");
        return undefined;
    };
    // One line per kind of warning rather than per address: the marked chips
    // already say which addresses are concerned.
    const getRecipientWarnings = (recipients: string[]): string[] =>
        [...new Set(recipients.map(getRecipientWarning).filter((warning): warning is string => !!warning))];
    // Field footer: validation errors first (one per invalid address), then
    // the warnings.
    const getRecipientTextItems = (name: "to" | "cc" | "bcc", recipients: string[]): string[] => {
        const errors = form.formState.errors[name];
        const errorItems = Array.isArray(errors)
            ? errors.map((error, index) => t(error!.message as string, { email: recipients[index] }))
            : [];
        return [...errorItems, ...getRecipientWarnings(recipients)];
    };

    // The message being answered. An inline draft of the thread view comes
    // without it, so it is looked up among the messages of the thread.
    const repliedMessage = useMemo(() => {
        if (mode === "forward") return undefined;
        if (parentMessage) return parentMessage;
        if (!draft?.parent_id) return undefined;
        return messages?.find((message) => message.id === draft.parent_id);
    }, [mode, parentMessage, draft?.parent_id, messages]);
    // Only an unverified sender gets a warning: replying to the Reply-To an
    // authenticated domain chose is the daily case of contact forms and
    // mailing lists, and a warning on each of them would soon go unread.
    const suspiciousReplyToAddresses = useMemo(
        () => repliedMessage ? MailHelper.getSuspiciousReplyToAddresses(repliedMessage).map(({ email }) => email) : [],
        [repliedMessage]
    );
    const isSuspiciousReplyToAddress = (email: string) =>
        suspiciousReplyToAddresses.some((address) => MailHelper.isSameAddress(address, email));
    const suspiciousReplyToRecipients = MailHelper.uniqueAddresses(allRecipients.filter(isSuspiciousReplyToAddress));
    const showReplyToWarning = suspiciousReplyToRecipients.length > 0;
    // Also marks the chip, so the address the banner warns about stands out
    // among the recipients.
    const getRecipientChipWarning = (email: string): string | undefined => {
        if (isSuspiciousReplyToAddress(email)) return t("Reply address requested by the message, not the sender's.");
        return getRecipientWarning(email);
    };
    const replyToSenderInstead = () => {
        if (!repliedMessage) return;
        const senderEmail = repliedMessage.sender.email;
        (["to", "cc", "bcc"] as const).forEach((name) => {
            const recipients = form.getValues(name) ?? [];
            const kept = recipients.filter((email) => !isSuspiciousReplyToAddress(email));
            if (kept.length !== recipients.length) form.setValue(name, kept, { shouldDirty: true });
        });
        const { to, cc = [], bcc = [] } = form.getValues();
        if (![...to, ...cc, ...bcc].some((email) => MailHelper.isSameAddress(email, senderEmail))) {
            form.setValue("to", [senderEmail, ...to], { shouldDirty: true });
        }
        void saveDraftRef.current();
    };

    // Everything the user should reconsider before the message leaves,
    // asked once in a single confirmation.
    const getSendWarnings = (data: MessageFormValues): string[] => {
        const warnings: string[] = [];
        if (MailHelper.areAttachmentsMentionedInDraft(data.messageDraftBody ?? "") && attachmentHook.attachments.length === 0) {
            warnings.push(t("Did you forget an attachment?"));
        }
        if (accentedLocalPartRecipients.length > 0) {
            warnings.push(
                t("{{addresses}} contains accented characters before the @ sign. We will try to send it, but mail servers that do not support internationalized addresses will reject it. Check the spelling with your recipient.", { addresses: accentedLocalPartRecipients.join(', ') })
                + (hasOtherRecipients ? ' ' + t("If it is rejected, the other recipients of this message may not receive it either.") : '')
            );
        }
        return warnings;
    };

    const messageMutation = useSendCreate({
        mutation: {
            onError: () => startAutoSave(),
            onSettled: () => {
                setIsSubmitting(false);
                form.clearErrors();
                toast.dismiss(DRAFT_TOAST_ID);
            },
            onSuccess: async (response, variables) => {
                const data = (response as sendCreateResponse200).data;
                // The backend un-drafts the message synchronously before queuing
                // the SMTP task. Reflect that optimistically so the thread renders
                // it as a sending message right away instead of keeping the draft
                // form open until the background refetch lands.
                const sentThreadId = draft?.thread_id ?? effectiveThread?.id;
                if (sentThreadId) {
                    patchMessages(sentThreadId, (message) =>
                        message.id === variables.data.messageId
                            ? { ...message, is_draft: false }
                            : message
                    );
                }
                addQueuedMessage(data.task_id);
                // Its recipients are now suggested, whatever mailbox sent it.
                // Not refetched right away: this composer is about to close,
                // the next one will refetch the stale list when it mounts.
                queryClient.invalidateQueries({ queryKey: getContactsListQueryKey(), refetchType: "none" });
                onSuccess?.();
            }
        }
    });

    // Only surfaced on draft creation. Subsequent updates are intentionally
    // silent: the in-form "saved at" label already conveys the save state, and
    // a toast flashing on every autosave is more distracting than informative.
    const notifyDraftCreated = () => {
        addToast(
            <ToasterItem type="info">
                <span>{t("Draft saved")}</span>
            </ToasterItem>,
            {
                toastId: DRAFT_TOAST_ID
            }
        );
    }

    const draftCreateMutation = useDraftCreate({
        mutation: {
            onSuccess: (response) => {
                const message = (response as draftCreateResponse200).data;
                // Patch + pin so a thread that just acquired a draft stays
                // accurate even when filtered out of the next refetch (e.g.
                // marked-as-read while viewing "unread"): mergePinnedThreads
                // would otherwise re-insert the cached version with
                // `has_draft: false` and the drafts filter would miss it.
                if (message.thread_id) {
                    pinThreads([message.thread_id], (thread) => ({
                        ...thread,
                        has_draft: true,
                        draft_messaged_at: message.created_at,
                    }));
                }
                invalidateMailbox();
                invalidateThreadsStats();
                notifyDraftCreated();
            }
        }
    });

    const draftUpdateMutation = useDraftUpdate2();


    const deleteMessageMutation = useMessagesDestroy();
    const isDeletingDraft = deleteMessageMutation.isPending;
    const isSubmittingMessage = isSubmitting || messageMutation.isPending;

    const deleteDraftCore = async (messageId: string, { notify = true } = {}) => {
        await saveDraftPromiseRef.current;
        stopAutoSave();

        // A detached compose window carries no thread context, but the draft
        // itself knows which thread it created. Both are needed below, and
        // reading them now matters: `setDraft(undefined)` clears the ref.
        const threadId = effectiveThread?.id ?? draftRef.current?.thread_id ?? undefined;
        // Without a thread we know the draft is the only message of the thread
        // it created, so its deletion removes that thread from the list.
        const isSingleMessage = effectiveThread
            ? effectiveThread.messages.length === 1
            : true;
        try {
            await deleteMessageMutation.mutateAsync({ id: messageId });
        } catch {
            startAutoSave();
            return;
        }
        onClose?.();
        setDraft(undefined);
        if (threadId) {
            removeMessages(threadId, [messageId]);
            // The thread may exit the active filter (e.g. drafts) once
            // its only draft is gone. Drop any pin so the next refetch
            // is authoritative — draft creation pins it, and a pin left
            // behind keeps the deleted draft listed whatever the refetch says.
            unpinThreads([threadId]);
        }
        if (isSingleMessage) {
            invalidateThreadList();
            if (!standalone) unselectThread();
        } else {
            invalidateMailbox();
            // Unselect the thread if we are in the draft view
            if (!standalone && searchParams.get('has_draft') === '1') {
                unselectThread();
            }
        }
        invalidateThreadsStats();
        if (notify) {
            addToast(
                <ToasterItem type="info">
                    <span>{t("Draft deleted")}</span>
                </ToasterItem>
            );
        }
    }

    /**
     * "Delete" on a form whose draft never showed up: the autosave may be
     * materializing it right now, and closing on the spot would leave that
     * draft behind as an orphan.
     */
    const handleDiscardUnsaved = async () => {
        await saveDraftPromiseRef.current;
        const id = draftRef.current?.id;
        if (id) await deleteDraftCore(id, { notify: false });
        else onClose?.();
    }

    const handleDeleteMessage = async (messageId: string) => {
        const decision = await modals.deleteConfirmationModal({
            title: t("Delete draft"),
            children: t("Are you sure you want to delete this draft? This action cannot be undone."),
        });
        if (decision !== 'delete') return;
        await deleteDraftCore(messageId);
    }

    useImperativeHandle(ref, () => ({
        deleteDraft: async () => {
            // The draft may still be materializing (first autosave in
            // flight): reading the id before it lands would leave an orphan.
            await saveDraftPromiseRef.current;
            const id = draftRef.current?.id;
            if (id) void handleDeleteMessage(id);
        },
        discardDraft: async (options) => {
            await saveDraftPromiseRef.current;
            const id = draftRef.current?.id;
            if (id) await deleteDraftCore(id, options);
        },
        saveDraftNow: async () => {
            // saveDraftInner hands back the in-flight save as is: edits made
            // since it started (or during a sender transfer) would be lost
            // on close. The second pass flushes them, and is a no-op when
            // nothing changed.
            await saveDraftPromiseRef.current;
            return saveDraftInner(false);
        },
        ensureDraftId: () => ensureDraft(),
        hasUnsavedContent: () =>
            hasUserDraftContent(form.getValues())
            || (!!draftRef.current && Object.keys(form.formState.dirtyFields).length > 0),
        wasUserEdited: () =>
            hasSavedSinceMountRef.current
            || Object.keys(form.formState.dirtyFields).length > 0,
        getDraftId: () => draftRef.current?.id,
        requestSend: (options) => {
            void form.handleSubmit(() => handleSubmit({
                archive: options?.archive ?? (preferredSendMode === PreferSendMode.SEND_AND_ARCHIVE),
            }))();
        },
        getPreferredSendMode: () => preferredSendMode,
        setPreferredSendMode,
    }));

    useEffect(() => {
        onDeletableChange?.(canDeleteDraft);
    }, [canDeleteDraft, onDeletableChange]);

    useEffect(() => {
        onSubmittingChange?.(isSubmittingMessage);
    }, [isSubmittingMessage, onSubmittingChange]);

    useEffect(() => {
        onSubjectChange?.(currentSubject ?? "");
    }, [currentSubject, onSubjectChange]);

    useEffect(() => {
        if (currentSenderId) onSenderChange?.(currentSenderId, isTransferringSender);
    }, [currentSenderId, isTransferringSender, onSenderChange]);

    /**
     * If the user changes the message sender, the draft is recreated in the
     * new mailbox, then the old one is deleted. Once the new draft is
     * created, we need to redirect the user to the new draft view. Returns
     * the new draft id.
     *
     * The "From" field shows the new sender upfront. Creating first keeps
     * that optimistic display revertible: if the creation fails, the old
     * draft is untouched and the field goes back to its mailbox.
     */
    const handleChangeSender = async (
        currentDraft: Message,
        data: DraftMessageRequestRequest,
        previousSenderId: string | undefined,
    ): Promise<string> => {
        isTransferringSenderRef.current = true;
        setIsTransferringSender(true);
        setSenderTransferAnnouncement(t("Transferring the draft…"));
        let newDraft: Message;
        try {
            const response = await draftCreateMutation.mutateAsync({ data });
            newDraft = response.data as Message;
            // The success toast takes over the announcement.
            setSenderTransferAnnouncement("");
        } catch (error) {
            // The global mutation handler already toasts the reason.
            if (previousSenderId) {
                form.resetField("from", { defaultValue: previousSenderId });
                const previousSender = mailboxes?.find((mailbox) => mailbox.id === previousSenderId);
                setSenderTransferAnnouncement(t("The draft could not be transferred. Sender restored to {{email}}.", {
                    email: previousSender?.email,
                }));
            }
            throw error;
        } finally {
            isTransferringSenderRef.current = false;
            setIsTransferringSender(false);
        }
        try {
            await deleteMessageMutation.mutateAsync({ id: currentDraft.id });
            const previousThreadId = currentDraft.thread_id;
            if (previousThreadId) {
                removeMessages(previousThreadId, [currentDraft.id]);
                // Draft creation pinned the old thread: a pin left behind
                // keeps the deleted draft listed whatever the refetch says.
                // A reply transferred within a shared thread stays in that
                // thread, whose pin now belongs to the new draft.
                if (previousThreadId !== newDraft.thread_id) unpinThreads([previousThreadId]);
            }
            invalidateThreadList();
            invalidateThreadsStats();
        } catch (error) {
            // The draft now lives in the new mailbox: the old copy is left
            // behind in the drafts list, from where the user can delete it.
            console.warn("Error while deleting the transferred draft:", error);
        }
        addToast(
            <ToasterItem type="info">
                <span>{t("Draft transferred to another mailbox")}</span>
            </ToasterItem>,
        );

        // Standalone surfaces (floating window, pop-out) keep their own
        // context: swap the draft in place instead of navigating.
        if (standalone || location.pathname.includes("new")) {
            setDraft(newDraft);
            return newDraft.id;
        }
        const mailboxId = data.senderId;
        const threadId = newDraft.thread_id;
        if (threadId) {
            navigate({ to: '/mailbox/$mailboxId/thread/$threadId', params: { mailboxId, threadId }, search: { has_draft: '1' }, replace: true });
        }
        return newDraft.id;
    }

    /**
     * Auto-save draft every 30 seconds
     */
    const startAutoSave = () => {
        // No autosave while a send is in flight (see isSendingRef).
        if (isSendingRef.current) return;
        // Clear existing timer
        if (autoSaveTimerRef.current) {
            clearInterval(autoSaveTimerRef.current);
        }

        // Start new timer
        autoSaveTimerRef.current = setInterval(() => {
            form.handleSubmit(saveDraft)();
        }, 30000); // 30 seconds
    };

    const stopAutoSave = () => {
        if (autoSaveTimerRef.current) {
            clearInterval(autoSaveTimerRef.current);
            autoSaveTimerRef.current = null;
        }
    };

    /**
     * Whether the form holds genuine user content worth persisting as a draft.
     * Recipients alone do not trigger creation by design: only a subject, body
     * or attachment does.
     *
     * Everything is measured against the template the form started from, not
     * against zero, so reply/forward behave like a new message: the prefilled
     * "Re:"/"Fwd:" subject and the attachments carried over from a forwarded
     * message do not, on their own, create a draft. The body is checked through
     * the editor blocks (not its raw length), and `hasUserBodyContent` ignores
     * the auto-inserted signature and quoted-message blocks — so a pristine
     * composer counts as empty in every mode.
     *
     * The reference is the mount-time snapshot, never the live
     * `formDefaultValues`: the latter follows `draft`, so each autosave would
     * move the goalposts and make written content look like an empty form.
     */
    const hasUserDraftContent = (data: MessageFormValues): boolean => {
        const initialValues = initialFormValuesRef.current;
        const subjectChanged =
            data.subject.trim() !== (initialValues.subject ?? "").trim();
        const initialAttachmentCount =
            (initialValues.attachments?.length ?? 0) +
            (initialValues.driveAttachments?.length ?? 0);
        const currentAttachmentCount =
            (data.attachments?.length ?? 0) + (data.driveAttachments?.length ?? 0);
        return (
            subjectChanged
            || currentAttachmentCount > initialAttachmentCount
            || MessageComposerHelper.hasUserBodyContent(data.messageDraftBody)
        )
    }

    /**
     * Update or create a draft message if any field to change.
     * When `force` is true, save unconditionally: bypass the content and
     * dirtiness checks as well as the send lock (used by ensureDraft and by
     * the send flow, which awaits the save before firing).
     * Returns the draft id on success.
     */
    const saveDraftInner = async (force = false): Promise<string | undefined> => {
        if (isSendingRef.current && !force) return draft?.id;
        if (saveDraftPromiseRef.current) return saveDraftPromiseRef.current;

        const data = form.getValues();
        if (!canWriteMessages) return draft?.id;

        // Once a draft exists, keep the reactive behavior (save on any dirty
        // field, plus the 30s timer). Before a draft exists, only create one
        // when the user has actually entered content: relying on `dirtyFields`
        // here is unreliable — it lags behind the synchronous form values,
        // hence the "save only on the second blur" bug.
        const saveDraftNeeded = force || (
            draftRef.current
                ? Object.keys(form.formState.dirtyFields).length > 0
                : hasUserDraftContent(data)
        )

        if (!saveDraftNeeded) {
            return draft?.id;
        }
        hasSavedSinceMountRef.current = true;

        const payload = {
            to: data.to,
            cc: data.cc ?? [],
            bcc: data.bcc ?? [],
            subject: data.subject,
            senderId: data.from,
            parentId: parentMessage?.id ?? draft?.parent_id,
            draftBody: MailHelper.attachDriveAttachmentsToDraft(data.messageDraftBody, data.driveAttachments),
            attachments: data.attachments,
            signatureId: data.signatureId ?? null,
        }

        const promise = (async () => {
            let response;
            try {
                stopAutoSave();
                const isDirtyFrom = !!form.formState.dirtyFields.from;
                // Read before the reset below moves the defaults to the new
                // sender: the transfer reverts to it on failure.
                const previousSenderId = form.formState.defaultValues?.from;
                form.reset(form.getValues(), { keepSubmitCount: true, keepDirty: false, keepValues: true, keepDefaultValues: false });
                // Read the latest draft from the ref rather than the state:
                // a previous saveDraftInner call may have just created the
                // draft without React having committed setDraft yet.
                const currentDraft = draftRef.current;
                if (!currentDraft) {
                    response = await draftCreateMutation.mutateAsync({
                        data: payload,
                    });
                } else if (isDirtyFrom) {
                    return await handleChangeSender(currentDraft, payload, previousSenderId);
                } else {
                    response = await draftUpdateMutation.mutateAsync({
                        messageId: currentDraft.id,
                        data: payload,
                    });
                }

                const newDraft = response.data as Message;
                setDraft(newDraft);
                return newDraft.id;
            } catch (error) {
                console.warn("Error in saveDraft:", error);
                return draftRef.current?.id;
            } finally {
                saveDraftPromiseRef.current = null;
                // Only resume the periodic auto-save once a draft actually
                // exists; an empty new-message form must not be polled.
                if (draftRef.current) startAutoSave();
            }
        })();

        saveDraftPromiseRef.current = promise;
        return promise;
    }

    const saveDraft = () => saveDraftInner(false);

    /**
     * Ensure a draft exists server-side and reflects the form, creating or
     * flushing it if necessary. Returns the draft id.
     *
     * Callers hand the draft over to another surface (pop-out tab) which
     * loads it by id: an in-flight or pending save must land first, or that
     * surface starts from the pre-edit body and its own autosave writes it
     * back over the edits.
     */
    const ensureDraft = async (): Promise<string | undefined> => {
        // Without a draft, force the creation even for an empty form; with
        // one, the regular path awaits the running save or flushes the dirty
        // fields, and is a no-op when nothing changed.
        return saveDraftInner(!draftRef.current);
    }

    saveDraftRef.current = form.handleSubmit(saveDraft);

    /**
     * Send the draft message
     */
    const handleSubmit = async ({ archive }: { archive: boolean }) => {
        // One send per draft: the send CTAs living outside the form (mobile
        // sheet header) stay enabled while a send is in flight, so a second
        // tap would POST /send/ for a message the first one already
        // un-drafted, which the backend rejects with a 404.
        if (isSendingRef.current || isConfirmingSendRef.current || isTransferringSenderRef.current) return;
        const data = form.getValues();

        // recipients are optional to save the draft but required to send the message
        // so we have to manually check that at least one recipient is present.
        const hasNoRecipients = data.to.length === 0 && (data.cc?.length ?? 0) === 0 && (data.bcc?.length ?? 0) === 0;
        if (hasNoRecipients) {
            form.setError("to", { message: t("At least one recipient is required.") });
            return;
        }
        // Same gate as the disabled send button, for the send CTAs living
        // outside the form (mobile sheet header) which cannot see it.
        if (showRecipientLimitWarning || isUploadingAttachments) return;
        if (!canSendMessages || !composerRef.current) return;

        // Asked before the send flow starts (draft materialization, autosave
        // lock), so declining has nothing to undo.
        const sendWarnings = getSendWarnings(data);
        if (sendWarnings.length > 0) {
            isConfirmingSendRef.current = true;
            try {
                const decision = await modals.confirmationModal({
                    titleIcon: <Icon icon={Warning} />,
                    title: t("Send anyway?"),
                    children: (
                        <ul className="message-form__send-warnings">
                            {sendWarnings.map((warning) => (
                                <li key={warning}>{warning}</li>
                            ))}
                        </ul>
                    ),
                });
                if (decision !== "yes") return;
            } finally {
                isConfirmingSendRef.current = false;
            }
        }

        setIsSubmitting(true);
        // Block autosave for the whole send: the ref also guards
        // startAutoSave against the re-arms performed by saveDraftInner's
        // finally and the [draft] effect during the awaits below.
        isSendingRef.current = true;
        stopAutoSave();

        const abortSend = () => {
            isSendingRef.current = false;
            setIsSubmitting(false);
            if (draftRef.current) startAutoSave();
        };

        try {
            // Wait for any in-progress draft save to complete. It may predate
            // the last edits, hence the unconditional flush right after.
            await saveDraftPromiseRef.current;

            // The send payload only carries the body: subject, recipients and
            // attachments are read server-side from the stored draft. Push the
            // form as-is (creating the draft if needed) rather than trusting a
            // blur-triggered save to have run: on touch devices, tapping Send
            // does not blur the field being edited, so a subject typed right
            // before sending never reached the server and the message left
            // without it.
            const messageId = await saveDraftInner(true);
            // A sender changed right before sending is transferred by the save
            // above. When the transfer fails, the "From" field is restored and
            // the draft stays in the previous mailbox: let the user decide
            // rather than sending from a mailbox they did not pick.
            if (!messageId || form.getValues("from") !== data.from) {
                abortSend();
                return;
            }

            // Generate HTML and text body from the editor at send time to avoid
            // calling blocksToMarkdownLossy on every keystroke (which creates real
            // <img> DOM elements and triggers unwanted blob download requests).
            const { htmlBody, textBody } = await composerRef.current.exportContent();

            // A blur-triggered save may have started while we awaited above;
            // let it settle so no draft PUT is in flight when the send fires.
            await saveDraftPromiseRef.current;
            // Send (and "send and archive") moves the thread out of the drafts
            // filter — and possibly out of the inbox when archived. Drop the
            // pin upfront so the eventual refetch is authoritative.
            const draftThreadId = draft?.thread_id ?? effectiveThread?.id;
            if (draftThreadId) unpinThreads([draftThreadId]);
            messageMutation.mutate({
                data: {
                    messageId,
                    senderId: data.from,
                    htmlBody: MailHelper.attachDriveAttachmentsToHtmlBody(htmlBody, data.driveAttachments),
                    textBody: MailHelper.attachDriveAttachmentsToTextBody(textBody, data.driveAttachments),
                    archive,
                }
            }, {
                // No onSuccess release of isSendingRef: the message is no
                // longer a draft, so any later save or send of this form
                // would 404 until the surface unmounts it.
                // The draft stays open when the send fails server-side;
                // resume the autosave loop blocked for the send.
                onError: abortSend,
            });
        } catch (error) {
            console.warn("Error in handleSubmit:", error);
            abortSend();
        }
    };

    /**
     * Prevent the Enter key press to trigger onClick on input children (like file input)
     */
    const handleKeyDown = (event: React.KeyboardEvent) => {
        if (event.key !== 'Enter') return;
        const target = event.target as HTMLElement;
        if (target.isContentEditable || target.tagName === 'TEXTAREA') return;
        event.preventDefault();
    }

    // The periodic auto-save only runs while a draft exists. Before that, the
    // draft is created on demand from real user content, not on a timer.
    useEffect(() => {
        if (draft) startAutoSave();
        else stopAutoSave();
        return () => stopAutoSave();
    }, [draft]);

    // The composer toolbar sticks to the bottom of the scrolling surface,
    // above the compact variant's sticky footer. That footer's height
    // depends on its content (save-time label, safe area…), so it is
    // measured and handed to the stylesheet as --form-footer-height.
    useEffect(() => {
        const footer = footerRef.current;
        const form = footer?.closest<HTMLElement>(".message-form");
        if (!compact || !footer || !form) return;
        const update = () => form.style.setProperty("--form-footer-height", `${footer.offsetHeight}px`);
        update();
        const observer = new ResizeObserver(update);
        // border-box: the safe-area inset is padding, which leaves the
        // content box untouched when it changes (device rotation).
        observer.observe(footer, { box: "border-box" });
        return () => {
            observer.disconnect();
            form.style.removeProperty("--form-footer-height");
        };
    }, [compact]);

    // Update current time every 15 seconds for relative time display
    useEffect(() => {
        const timeUpdateInterval = setInterval(() => {
            setCurrentTime(new Date());
        }, 15000); // 15 seconds

        return () => {
            clearInterval(timeUpdateInterval);
        };
    }, []);

    useEffect(() => {
        if (!showCCField && form.formState.errors?.cc) {
            form.resetField("cc");
            form.clearErrors("cc");
        }
    }, [showCCField])

    useEffect(() => {
        if (!showBCCField && form.formState.errors?.bcc) {
            form.resetField("bcc");
            form.clearErrors("bcc");
        }
    }, [showBCCField])

    // A recipient drag, from this composer or another, opens the hidden
    // "cc" and "bcc" fields to be dropped in. A frame later, as Chrome
    // cancels a drag whose start changes the page around it.
    useEffect(() => {
        if (!canWriteMessages) return;
        const onDragStart = (event: DragEvent) => {
            if (!isComboBoxChipDrag(event, RECIPIENTS_DRAG_GROUP)) return;
            const revealed = revealedByChipDragRef.current;
            if (!showCCField) revealed.add("cc");
            if (!showBCCField) revealed.add("bcc");
            requestAnimationFrame(() => {
                if (revealed.has("cc")) setShowCCField(true);
                if (revealed.has("bcc")) setShowBCCField(true);
            });
        };
        document.addEventListener("dragstart", onDragStart);
        return () => document.removeEventListener("dragstart", onDragStart);
    }, [canWriteMessages, showCCField, showBCCField]);

    // A field the drag opened closes again once it ends, if left empty: after
    // the field the chip landed in reported its new value.
    useEffect(() => {
        const onDragEnd = () => {
            const revealed = Array.from(revealedByChipDragRef.current);
            revealedByChipDragRef.current.clear();
            if (revealed.length === 0) return;
            setTimeout(() => {
                revealed.forEach((field) => {
                    if ((form.getValues(field) ?? []).length > 0) return;
                    (field === "cc" ? setShowCCField : setShowBCCField)(false);
                });
            });
        };
        document.addEventListener("dragend", onDragEnd);
        return () => document.removeEventListener("dragend", onDragEnd);
    }, [form]);

    useEffect(() => {
        localStorage.setItem(PREFER_SEND_MODE_KEY, preferredSendMode);
    }, [preferredSendMode])

    const formElementProps = {
        className: clsx("message-form", { "message-form--compact": compact }),
        onSubmit: form.handleSubmit(() => handleSubmit({ archive: preferredSendMode === PreferSendMode.SEND_AND_ARCHIVE })),
        onBlur: (event: React.FocusEvent<HTMLFormElement>) => {
            // Tabbing across the composer toolbar is not a field blur: nothing
            // new to save, and the save's re-render would throw the focus back
            // to the toolbar's first button (see isFocusMoveWithinToolbar).
            if (isFocusMoveWithinToolbar(event)) return;
            void form.handleSubmit(saveDraft)();
        },
        onKeyDown: handleKeyDown,
    };

    const sendControl = (
        <span className="form-footer__send">
            <DropdownButton
                variant="primary"
                disabled={!canSendMessages || isSubmittingMessage || showRecipientLimitWarning || isUploadingAttachments || isDeletingDraft || isTransferringSender}
                icon={isSubmittingMessage ? <Spinner size="sm" /> : undefined}
                type="submit"
                dropdownOptions={[
                    ...(mode !== 'new' ? [{
                        label: preferredSendMode === PreferSendMode.SEND_AND_ARCHIVE ? t("Send") : t("Send and archive"),
                        icon: preferredSendMode === PreferSendMode.SEND_AND_ARCHIVE
                            ? <Icon icon={Send} />
                            : <Icon name={"send_and_archive"} type={IconType.OUTLINED} />,
                        callback: form.handleSubmit(() => handleSubmit({ archive: preferredSendMode !== PreferSendMode.SEND_AND_ARCHIVE })),
                        showSeparator: true,
                    }, {
                        label: t("Use \"Send and archive\" by default"),
                        icon: <Icon name={preferredSendMode === PreferSendMode.SEND_AND_ARCHIVE ? "check_box" : "check_box_outline_blank"} type={IconType.OUTLINED} />,
                        callback: () => setPreferredSendMode(preferredSendMode === PreferSendMode.SEND_AND_ARCHIVE ? PreferSendMode.SEND : PreferSendMode.SEND_AND_ARCHIVE)
                    }] : [])
                ]}
            >
                {preferredSendMode === PreferSendMode.SEND_AND_ARCHIVE && t("Send and archive")}
                {preferredSendMode === PreferSendMode.SEND && t("Send")}
            </DropdownButton>
        </span>
    );

    return (
        <FormProvider {...form}>
            {/* The dropzone props are spread first: with `noKeyboard`,
                getRootProps nulls out any onBlur/onKeyDown handed to it,
                which would silently kill the blur-triggered draft save. */}
            <form {...(compact ? { ...formDropzone.getRootProps(), ...formElementProps } : formElementProps)}>
                {compact && (
                    <>
                        <DropZone isHidden={!formDropzone.isDragActive} />
                        <input {...formDropzone.getInputProps()} aria-hidden={true} />
                    </>
                )}
                {showReplyToWarning && (
                    <div className="message-form__banners">
                        <Banner
                            type="warning"
                            compact
                            actions={canWriteMessages ? [{
                                label: t("Reply to the sender instead"),
                                // Inside the form: the default "submit" type would send the message.
                                type: "button",
                                onClick: replyToSenderInstead,
                            }] : undefined}
                        >
                            <p>
                                {t("The sender could not be verified and gave another address for replies. Make sure you trust this address before sending.", {
                                    count: suspiciousReplyToRecipients.length,
                                })}
                            </p>
                        </Banner>
                    </div>
                )}
                <div className={clsx("form-field-row", { 'form-field-row--hidden': hideFromField })}>
                    <RhfSelect
                        name="from"
                        options={getMailboxOptions()}
                        label={t("From")}
                        variant="inline"
                        clearable={false}
                        disabled={!canChangeSender || isTransferringSender}
                        compact
                        fullWidth
                        text={form.formState.errors.from && t(form.formState.errors.from.message as string)}
                    />
                    {isTransferringSender && (
                        <div className="form-field-row__spinner" aria-hidden="true">
                            <Spinner size="sm" />
                        </div>
                    )}
                </div>
                {/* Always rendered: a live region only announces changes to its content. */}
                <span role="status" aria-live="polite" className="c__offscreen">
                    {senderTransferAnnouncement}
                </span>
                <div className="form-field-row">
                    <RhfContactComboBox
                        mailbox={currentSender}
                        name="to"
                        dragGroup={RECIPIENTS_DRAG_GROUP}
                        label={t("To")}
                        variant="inline"
                        autoFocus={mode === "forward"}
                        text={form.formState.errors.to && !Array.isArray(form.formState.errors.to) ? form.formState.errors.to.message : undefined}
                        textItems={[...getRecipientLimitItems(currentToRecipients), ...getRecipientTextItems("to", currentToRecipients)]}
                        state={getRecipientLimitState(currentToRecipients)}
                        warning={getRecipientWarnings(currentToRecipients).length > 0}
                        getItemWarning={getRecipientChipWarning}
                        disabled={!canWriteMessages}
                        actions={
                            <div className="form-field-options">
                                <Button tabIndex={-1} type="button" size="nano" variant={showCCField ? "bordered" : "tertiary"} onClick={() => setShowCCField(!showCCField)} disabled={!canWriteMessages}>{t("cc")}</Button>
                                <Button tabIndex={-1} type="button" size="nano" variant={showBCCField ? "bordered" : "tertiary"} onClick={() => setShowBCCField(!showBCCField)} disabled={!canWriteMessages}>{t("bcc")}</Button>
                            </div>
                        }
                        fullWidth
                        clearable
                    />
                </div>

                {showCCField && (
                    <div className="form-field-row">
                        <RhfContactComboBox
                            mailbox={currentSender}
                            name="cc"
                            dragGroup={RECIPIENTS_DRAG_GROUP}
                            label={t("Cc")}
                            variant="inline"
                            text={form.formState.errors.cc && !Array.isArray(form.formState.errors.cc) ? t(form.formState.errors.cc.message as string) : undefined}
                            textItems={[...getRecipientLimitItems(currentCcRecipients), ...getRecipientTextItems("cc", currentCcRecipients)]}
                            state={getRecipientLimitState(currentCcRecipients)}
                            warning={getRecipientWarnings(currentCcRecipients).length > 0}
                            getItemWarning={getRecipientChipWarning}
                            disabled={!canWriteMessages}
                            fullWidth
                            clearable
                        />
                    </div>
                )}

                {showBCCField && (
                    <div className="form-field-row">
                        <RhfContactComboBox
                            mailbox={currentSender}
                            name="bcc"
                            dragGroup={RECIPIENTS_DRAG_GROUP}
                            label={t("Bcc")}
                            variant="inline"
                            text={form.formState.errors.bcc && !Array.isArray(form.formState.errors.bcc) ? t(form.formState.errors.bcc.message as string) : undefined}
                            textItems={[...getRecipientLimitItems(currentBccRecipients), ...getRecipientTextItems("bcc", currentBccRecipients)]}
                            state={getRecipientLimitState(currentBccRecipients)}
                            warning={getRecipientWarnings(currentBccRecipients).length > 0}
                            getItemWarning={getRecipientChipWarning}
                            disabled={!canWriteMessages}
                            fullWidth
                            clearable
                        />
                    </div>
                )}

                <div className={clsx("form-field-row", { 'form-field-row--hidden': hideSubjectField })}>
                    <RhfInput
                        name="subject"
                        label={t("Subject")}
                        variant="inline"
                        maxLength={SUBJECT_MAX_LENGTH}
                        text={form.formState.errors.subject && form.formState.errors.subject.message}
                        disabled={!canWriteMessages}
                        fullWidth
                    />
                </div>

                <div className="form-field-row form-field-row--composer">
                    <MessageComposer
                        ref={composerRef}
                        mailboxId={form.getValues('from')}
                        defaultValue={form.getValues('messageDraftBody')}
                        fullWidth
                        state={form.formState.errors?.messageDraftBody ? "error" : "default"}
                        text={form.formState.errors?.messageDraftBody?.message}
                        quotedMessage={quoteType ? parentMessage : undefined}
                        quoteType={quoteType}
                        disabled={!canWriteMessages}
                        draft={draft}
                        submitDraft={form.handleSubmit(saveDraft)}
                        ensureDraft={ensureDraft}
                        blockNoteOptions={{ autofocus: canWriteMessages && mode !== "forward" ? "end" : undefined }}
                        uploadInlineImage={attachmentHook.uploadInlineImage}
                        uploadFiles={attachmentHook.uploadFiles}
                        onDriveAttachmentPick={attachmentHook.addDriveFiles}
                        removeInlineImage={attachmentHook.removeInlineImage}
                        attachments={attachmentHook.attachments}
                    />
                </div>

                {compact ? (
                    <AttachmentBucket
                        attachments={attachmentHook.attachments}
                        uploadingQueue={attachmentHook.uploadingQueue}
                        failedQueue={attachmentHook.failedQueue}
                        onRemove={attachmentHook.removeAttachment}
                        onRemoveFailedUpload={attachmentHook.removeFailedUpload}
                        onRetry={attachmentHook.retryUpload}
                        disabled={!canWriteMessages}
                    />
                ) : (
                    <AttachmentUploader
                        attachments={attachmentHook.attachments}
                        uploadingQueue={attachmentHook.uploadingQueue}
                        failedQueue={attachmentHook.failedQueue}
                        onUploadFiles={attachmentHook.uploadFiles}
                        onRemove={attachmentHook.removeAttachment}
                        onRemoveFailedUpload={attachmentHook.removeFailedUpload}
                        onRetry={attachmentHook.retryUpload}
                        onDriveAttachmentPick={attachmentHook.addDriveFiles}
                        disabled={!canWriteMessages}
                        maxAttachmentSize={attachmentHook.maxAttachmentSize}
                    />
                )}

                <footer className="form-footer" ref={footerRef}>
                    <div className="form-footer__column">
                    {/* A disabled button gets no pointer events, so the
                        tooltip explaining the block hangs on a wrapper. */}
                    {recipientLimitText ? (
                        <Tooltip content={recipientLimitText} placement="top">
                            {sendControl}
                        </Tooltip>
                    ) : sendControl}
                    {!draft && onClose && (
                        <Tooltip content={t("Delete")}>
                            <Button
                                type="button"
                                variant="tertiary"
                                className="form-footer__delete"
                                onClick={() => void handleDiscardUnsaved()}
                                aria-label={t("Delete")}
                                icon={<Icon icon={Trash} />}
                            />
                        </Tooltip>
                    )}
                    {
                        canDeleteDraft && (
                            <Tooltip content={t("Delete draft")} placement="top">
                                <Button
                                    type="button"
                                    variant="tertiary"
                                    className="form-footer__delete"
                                    onClick={() => handleDeleteMessage(draft.id)}
                                    aria-label={t("Delete draft")}
                                    icon={<Icon icon={Trash} />}
                                />
                            </Tooltip>
                        )
                    }
                    {compact && (
                        <>
                            <Tooltip content={t("Add attachments")} placement="top">
                                <Button
                                    type="button"
                                    variant="tertiary"
                                    onClick={formDropzone.open}
                                    disabled={!canWriteMessages}
                                    aria-label={t("Add attachments")}
                                    icon={<Icon icon={AttachFile} />}
                                />
                            </Tooltip>
                            <DriveAttachmentPicker onPick={attachmentHook.addDriveFiles} disabled={!canWriteMessages} variant="tertiary" />
                        </>
                    )}
                    </div>
                    <div className="form-footer__column">
                    <DraftSaveStatus
                        className="form-footer__save-time"
                        savedAt={draft?.updated_at}
                        isSaving={draftCreateMutation.isPending || draftUpdateMutation.isPending}
                        now={currentTime}
                    />
                    </div>
                </footer>
            </form>
        </FormProvider>
    );
});

MessageForm.displayName = "MessageForm";
