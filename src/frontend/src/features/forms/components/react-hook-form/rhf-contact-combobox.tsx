import { ContactSuggestion, contactsListResponse, getContactsListQueryKey, Mailbox, useContactsList, useContactsPartialUpdate } from "@/features/api/gen";
import { ComboBox, ComboBoxProps } from "../combobox";
import { useMemo, useState } from "react";
import { ModalSize, Option, UserRow, useModals } from "@gouvfr-lasuite/ui-components";
import { Hide, Show } from "@gouvfr-lasuite/ui-components/icons";
import { Controller, useFormContext } from "react-hook-form";
import MailHelper from "@/features/utils/mail-helper";
import { StringHelper } from "@/features/utils/string-helper";
import clsx from "clsx";
import { useQueryClient } from "@tanstack/react-query";
import { Trans, useTranslation } from "react-i18next";
import { Icon } from "@/features/ui/components/icon";
import { HIDE_SUGGESTION_CONFIRMED_KEY } from "@/features/config/constants";

type RhfContactComboBoxProps = Omit<ComboBoxProps, 'options'> & {
    name: string;
    // The mailbox the message is written from: its contacts are suggested,
    // and hidden or shown for everyone using it.
    mailbox: Pick<Mailbox, "id" | "email"> | undefined;
    // Colours the field footer as a warning (Cunningham's Field only knows
    // error / success); the items themselves come through `textItems`.
    warning?: boolean;
};

type ContactsListQueryKey = ReturnType<typeof getContactsListQueryKey>;

const CONTACTS_STALE_TIME = 5 * 60 * 1000;
const HIDDEN_SUGGESTIONS_LIMIT = 5;

// Hiding a suggestion stands for everyone using the mailbox: told once a
// session, unless the browser refuses to remember it.
const isHidingConfirmed = () => {
    try {
        return sessionStorage.getItem(HIDE_SUGGESTION_CONFIRMED_KEY) !== null;
    } catch {
        return false;
    }
};
const rememberHidingConfirmed = () => {
    try {
        sessionStorage.setItem(HIDE_SUGGESTION_CONFIRMED_KEY, "true");
    } catch {
        // Asked again next time.
    }
};

const toOption = (contact: ContactSuggestion): Option => ({
    label: contact.email,
    value: contact.email,
    render: () => (
        <UserRow
            fullName={contact.name || undefined}
            email={contact.email}
        />
    ),
});

export const RhfContactComboBox = ({ warning = false, mailbox, ...props }: RhfContactComboBoxProps) => {
    const { t } = useTranslation();
    const modals = useModals();
    const { control, setValue } = useFormContext();
    const [searchQuery, setSearchQuery] = useState("");
    const queryClient = useQueryClient();
    const contactsQuery = useContactsList({ mailbox_id: mailbox?.id }, {
        query: {
            enabled: !!mailbox?.id,
            // The whole list is fetched at once, so it is not worth refetching
            // on every composer opening or tab focus. Sending a message, the
            // only way to add a suggestion, invalidates it.
            staleTime: CONTACTS_STALE_TIME,
        }
    });
    const updateListedContact = (
        queryKey: ContactsListQueryKey,
        id: string,
        update: (contact: ContactSuggestion) => ContactSuggestion,
    ) => {
        queryClient.setQueryData<contactsListResponse>(queryKey, (list) => list && {
            ...list,
            data: list.data.map((contact) => contact.id === id ? update(contact) : contact),
        });
    };
    // Hidden or shown at once, then replaced by the contact the server answers
    // with: the whole list is not fetched again for it. Only that contact gets
    // back to its previous state if the server refuses, another one hidden
    // meanwhile staying hidden.
    const updateContactMutation = useContactsPartialUpdate({
        mutation: {
            onMutate: async ({ id, data, params }) => {
                const queryKey = getContactsListQueryKey({ mailbox_id: params?.mailbox_id });
                await queryClient.cancelQueries({ queryKey });
                const previous = queryClient.getQueryData<contactsListResponse>(queryKey)
                    ?.data.find((contact) => contact.id === id);
                updateListedContact(queryKey, id, (contact) => ({
                    ...contact,
                    is_suggested: data.is_suggested ?? contact.is_suggested,
                }));
                return { queryKey, previous };
            },
            // Hiding an address of the domain gives the mailbox a contact of
            // its own for it, under another id.
            onSuccess: ({ data: updated }, { id }, context) => {
                updateListedContact(context.queryKey, id, () => updated);
            },
            onError: (_error, { id }, context) => {
                const previous = context?.previous;
                if (previous) updateListedContact(context.queryKey, id, () => previous);
            },
        },
    });
    // The whole list is fetched once and searched here, for suggestions that
    // come up as the user types. Searched as the server does: every word, in
    // the name or the address, case and accents aside.
    const contacts = useMemo(
        () => {
            const contacts = contactsQuery.data?.data || [];
            const words = StringHelper.normalizeForSearch(searchQuery).split(/\s+/).filter(Boolean);
            if (words.length === 0) return contacts;
            return contacts.filter((contact) => {
                const name = StringHelper.normalizeForSearch(contact.name ?? "");
                const email = StringHelper.normalizeForSearch(contact.email);
                return words.every((word) => name.includes(word) || email.includes(word));
            });
        },
        [contactsQuery.data?.data, searchQuery]
    );

    const contactsOptions = useMemo(
        () => contacts.filter(contact => contact.is_suggested).map(toOption),
        [contacts]
    );

    // Hidden suggestions only show up when searched for, and the combobox
    // offers them only once no other suggestion matches: a few of them, once
    // the recipients already there are left out.
    const hiddenOptions = useMemo(
        () => searchQuery
            ? contacts.filter(contact => !contact.is_suggested).map(toOption)
            : [],
        [contacts, searchQuery]
    );

    const contactsByEmail = useMemo(
        () => new Map(contacts.map(contact => [contact.email, contact])),
        [contacts]
    );

    // For the mailbox the suggestion is listed for: an address of its domain
    // is only hidden or shown for it through that one.
    const setSuggested = (contact: ContactSuggestion, from: Pick<Mailbox, "id">, isSuggested: boolean) => {
        updateContactMutation.mutate({
            id: contact.id,
            data: { is_suggested: isSuggested },
            params: { mailbox_id: from.id },
        });
    };

    const hideContact = async (contact: ContactSuggestion, from: Pick<Mailbox, "id" | "email">) => {
        if (!isHidingConfirmed()) {
            const decision = await modals.confirmationModal({
                titleIcon: <Icon icon={Hide} />,
                title: t("Hide this suggestion?"),
                size: ModalSize.MEDIUM,
                children: (
                    <p>
                        <Trans
                            i18nKey="{{email}} <strong>will no longer be suggested to the people using {{mailbox}}</strong>. It will be suggested again if you write to it."
                            values={{ email: contact.email, mailbox: from.email }}
                        />
                    </p>
                ),
            });
            if (decision !== "yes") return;
            rememberHidingConfirmed();
        }
        setSuggested(contact, from, false);
    };

    const getOptionAction: ComboBoxProps["getOptionAction"] = (option) => {
        const contact = option.value ? contactsByEmail.get(option.value) : undefined;
        if (!mailbox || !contact?.can_change_suggestion) return undefined;
        if (contact.is_suggested) {
            return {
                label: t("Hide from suggestions", { email: contact.email }),
                icon: <Icon icon={Hide} />,
                onAction: () => hideContact(contact, mailbox),
            };
        }
        return {
            label: t("Show in suggestions", { email: contact.email }),
            icon: <Icon icon={Show} />,
            onAction: () => setSuggested(contact, mailbox, true),
        };
    };

    return (
        <Controller
            control={control}
            name={props.name}
            render={({ field, fieldState }) => {
                // A caller-provided error state (e.g. a limit computed across
                // several fields) must win over the field's own validation.
                const hasError = !!fieldState.error || props.state === "error";
                return (
                <ComboBox
                    {...field}
                    {...props}
                    className={clsx(props.className, { "c__combobox--warning": warning })}
                    clearable
                    state={hasError ? "error" : "default"}
                    aria-invalid={hasError}
                    value={field.value}
                    valueValidator={MailHelper.isValidEmail}
                    splitValues={MailHelper.splitAddressList}
                    valueTransformer={MailHelper.normalizeEmailDomain}
                    onChange={(value) => setValue(props.name, value, { shouldDirty: true })}
                    onInputChange={(value) => setSearchQuery(value.trim())}
                    options={contactsOptions}
                    fallbackSection={{ title: t("Hidden suggestions"), options: hiddenOptions, limit: HIDDEN_SUGGESTIONS_LIMIT }}
                    getOptionAction={getOptionAction}
                />
                );
            }}
        />
    )
}
