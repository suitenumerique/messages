import { Field, LabelledBox, SelectProps } from "@gouvfr-lasuite/ui-components";
import clsx from "clsx";
import { useCombobox } from "downshift"
import { ReactNode, useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { Chip } from "./chip";
import { Button, Option } from "@gouvfr-lasuite/ui-components";
import { Icon } from "@/features/ui/components/icon";
import { useTranslation } from "react-i18next";
import { Popover } from "react-aria-components";
import { ComboBoxOptionAction, useOptionActions } from "./use-option-actions";
import { useValueInput } from "./use-value-input";
import { useChipList } from "./use-chip-list";
import { isSameOrder, unique } from "./values";
import { useChipDragAndDrop } from "./drag/use-chip-drag-and-drop";
import { CHIP_DRAGGING_CLASS } from "./drag/chip-drag-preview";

export type { ComboBoxOptionAction } from "./use-option-actions";
export { isComboBoxChipDrag } from "./drag/use-chip-drag-and-drop";

// react-aria lowers it to the room left on the side the menu opens to.
const MENU_MAX_HEIGHT = 320;

/** The value an option stands for. */
const optionValue = (option: Option) => option.value || option.label;

const splitOnSeparators = (text: string) => text.split(/[,;\s]/);

export type ComboBoxProps =  {
    onInputChange?: (value: string) => void;
    /** The chips, by value, when the field is controlled. */
    value?: string[],
    /** The chips the field starts with, when it is not controlled. */
    defaultValue?: string[],
    /** Called with the values of the chips as they change. */
    onChange?: (value: string[]) => void,
    valueValidator?: (value: string) => boolean,
    /**
     * Canonicalizes a value on its way in, from any source: typed, pasted,
     * picked from the menu, or restored from a saved draft. Applied before
     * the chip is built so what the user sees is what gets submitted.
     */
    valueTransformer?: (value: string) => string,
    /**
     * Splits what is typed or pasted into values, by default on commas,
     * semicolons and whitespace. Pasted values become chips at once.
     */
    splitValues?: (text: string) => string[],
    /**
     * Short warning to attach to a selected value (rendered on its chip).
     * Return nothing for values that need no warning.
     */
    getItemWarning?: (value: string) => string | undefined,
    /**
     * Action offered on a menu option: a button for a mouse, a shortcut for
     * the keyboard, a context menu opened by a long press for a finger (see
     * `useOptionActions`). The focus goes back to the input once it resolves,
     * as it may have opened a modal. Return nothing for options without
     * action.
     */
    getOptionAction?: (option: Option) => ComboBoxOptionAction | undefined,
    /**
     * Options offered under their own title once no main option is left to
     * offer, and picked the same way: `limit` of them at most, once the
     * values already picked are left out.
     */
    fallbackSection?: { title: string, options: Option[], limit?: number },
    /**
     * Lets the chips be dragged, with a mouse or after a long press, the
     * selected ones together: to reorder them, or into another combobox of
     * the same group, which moves them there, also when it belongs to another
     * form of the page. From another browser window, the chips are copied:
     * that window cannot learn of the drop.
     */
    dragGroup?: string,
    /**
     * "floating" (default) animates the label above the value, like the
     * ui-kit Select. "inline" puts the label in a left column and the field
     * in a right column, on the same grid as the ui-kit inline fields.
     */
    variant?: "floating" | "inline",
    /**
     * Controls rendered at the end of the value row, after the clear
     * button (e.g. buttons toggling related fields).
     */
    actions?: ReactNode,
    autoFocus?: boolean,
} & Omit<SelectProps, 'value' | 'defaultValue' | 'onChange' | 'variant'>;

export const ComboBox = (props: ComboBoxProps) => {
    const { t } = useTranslation();
    const [inputFocused, setInputFocused] = useState(false);
    const inputRef = useRef<HTMLInputElement>(null);
    const wrapperRef = useRef<HTMLDivElement>(null);
    // `className` is merged into the root classes below instead of being
    // spread, otherwise a caller-provided value would replace `c__combobox`.
    const { valueTransformer, splitValues = splitOnSeparators, getItemWarning, getOptionAction, fallbackSection, dragGroup, className, variant = "floating", actions, ...fieldProps } = props;
    const fallbackSectionTitleId = useId();
    const removeHintId = useId();
    const valueRowRef = useRef<HTMLDivElement>(null);
    const inline = variant === "inline";
    const canonical = useCallback(
        (value: string): string => (valueTransformer ? valueTransformer(value) : value),
        [valueTransformer]
    );
    // Controlled through `value`, else kept here from `defaultValue` on.
    const [uncontrolledValues, setUncontrolledValues] = useState(props.defaultValue ?? []);
    const receivedValues = props.value ?? uncontrolledValues;
    /**
     * The chips: one per canonical value, first occurrence wins.
     *
     * Two entries that differ only by what the transformer folds (case, say)
     * become the same value once transformed, so without this a restored
     * value renders duplicate chips and `onChange` reports the same value
     * twice.
     */
    const values = useMemo(() => unique(receivedValues.map(canonical)), [receivedValues, canonical]);
    // What a change of the chips adds and removes, told to assistive
    // technologies: the focus may stay in the input meanwhile (Tab, paste).
    const [announcement, setAnnouncement] = useState("");
    // A live region only tells a change of its text: the same message twice
    // in a row gets a trailing space every other time.
    const announcedTwiceRef = useRef(false);
    const announceChange = (previous: string[], next: string[]) => {
        const added = next.filter((value) => !previous.includes(value));
        const removed = previous.filter((value) => !next.includes(value));
        const messages: string[] = [];
        if (added.length === 1) messages.push(t("{{value}} added", { value: added[0] }));
        else if (added.length > 1) messages.push(t("{{count}} items added", { count: added.length }));
        if (removed.length === 1) messages.push(t("{{value}} removed", { value: removed[0] }));
        else if (removed.length > 1) messages.push(t("{{count}} items removed", { count: removed.length }));
        if (messages.length === 0) return;
        announcedTwiceRef.current = !announcedTwiceRef.current;
        setAnnouncement(messages.join(" ") + (announcedTwiceRef.current ? " " : ""));
    };
    /** Replaces the chips. `silent` when another field tells the change instead. */
    const changeValues = (next: string[], { silent = false }: { silent?: boolean } = {}) => {
        if (props.value === undefined) setUncontrolledValues(next);
        props.onChange?.(next);
        if (!silent) announceChange(values, next);
    };
    /** Adds chips after the others, a value already there staying where it is. */
    const addValues = (added: string[]) => changeValues(unique([...values, ...added.map(canonical)]));
    const chipList = useChipList({ values, onValuesChange: changeValues, inputRef });
    const chipDrag = useChipDragAndDrop({
        dragGroup,
        disabled: props.disabled,
        values,
        onValuesChange: changeValues,
        canonical,
        selectedValues: chipList.selectedValues,
        clearSelection: chipList.clearSelection,
        valueRowRef,
        inputRef,
    });
    const { inputValue, changeInputValue, commitValues, pasteValues } = useValueInput({
        splitValues,
        valueValidator: props.valueValidator,
        canonical,
        addValues,
        onInputChange: props.onInputChange,
    });
    const withoutSelected = useCallback((options: Option[]): Option[] => {
        // Compare on the transformed value: an option whose value differs
        // only by what the transformer canonicalizes (e.g. case) would
        // otherwise stay offered after being picked, and could be added a
        // second time.
        const selected = new Set(values);
        return options.filter(option => {
            const raw = option.value ?? option.label;
            // An option carrying no string value cannot match a selected chip.
            return typeof raw !== 'string' || !selected.has(canonical(raw));
        });
    }, [values, canonical]);
    // Limit the options list to 10 items to avoid performance issues
    const filteredOptions = useMemo(
        () => withoutSelected(props.options).slice(0, 10),
        [props.options, withoutSelected]
    );
    // Judged after the selected chips are left out: main options that are all
    // picked already leave nothing to offer.
    const fallbackOptions = useMemo(
        () => filteredOptions.length > 0 ? [] : withoutSelected(fallbackSection?.options ?? []).slice(0, fallbackSection?.limit),
        [filteredOptions.length, fallbackSection?.options, fallbackSection?.limit, withoutSelected]
    );
    // Downshift numbers the options of both sections in a single sequence.
    const menuItems = useMemo(
        () => [...filteredOptions, ...fallbackOptions],
        [filteredOptions, fallbackOptions]
    );
    const showLabelAsPlaceholder = values.length === 0 && !inputValue && !inputFocused;

    // Before useCombobox, whose state reducer asks it whether to ignore a
    // blur, also while React replays that reducer during render. `openMenu`
    // only runs once an action is done, long after this render.
    const optionActions = useOptionActions({
        getOptionAction,
        menuItems,
        inputRef,
        openMenu: () => openMenu(),
    });
    // Android takes the focus away from the input on its own long press, on
    // a chip as on an option.
    const ignoresInputBlur = () => optionActions.ignoresInputBlur() || chipDrag.isTouchingChip();
    /** Turns an option into a chip, the input emptied for the next one. */
    const pickOption = (option: Option) => {
        // An option may carry a value the transformer would change (e.g. its
        // case): added like typed input, canonicalized.
        addValues([optionValue(option)]);
        changeInputValue('');
    };

    const {
        getInputProps,
        getItemProps,
        getMenuProps,
        getLabelProps,
        isOpen,
        highlightedIndex,
        closeMenu,
        openMenu,
    } = useCombobox(
        {
            items: menuItems,
            itemToString: (item) => item?.label || item?.value || '',
            // A picked option becomes a chip: downshift would otherwise write
            // its label in the input, and keep it as picked, so that picking
            // it again once its chip is removed would change nothing.
            selectedItem: null,
            inputValue,
            stateReducer: (state, { type, changes }) => {
                if (type === useCombobox.stateChangeTypes.InputBlur) {
                    if (ignoresInputBlur()) return state;
                    // Leaving the input picks no option, unlike downshift's
                    // default: the first one is highlighted on its own. Tab
                    // completes before the focus would leave (see onKeyDown).
                    return { ...changes, selectedItem: state.selectedItem, inputValue: state.inputValue };
                }
                return changes;
            },
            onSelectedItemChange: ({ selectedItem }) => {
                if (selectedItem) pickOption(selectedItem);
            },
            defaultHighlightedIndex: 0,
            onIsOpenChange: ({ isOpen }) => {
                if (!isOpen) optionActions.stopBrowsing();
            },
            // Typing goes through onChange, a picked option through
            // onSelectedItemChange: only Escape on a closed menu is left,
            // which clears the input.
            onInputValueChange: ({ type, inputValue: newInputValue }) => {
                if (type === useCombobox.stateChangeTypes.InputKeyDownEscape) changeInputValue(newInputValue);
            },
        }
    );
    // Downshift keeps the menu open, its first option highlighted, while
    // nothing is offered: shown then only when it has options, and told so
    // to assistive technologies, pointed to no missing option.
    const isMenuShown = isOpen && (inputFocused || optionActions.keepsMenuDisplayed) && menuItems.length > 0;
    const inputProps = getInputProps({
        ref: inputRef,
        size: 4,
        "aria-expanded": isMenuShown,
        ...(!isMenuShown && { "aria-activedescendant": "" }),
        onBlurCapture: () => {
            if (!ignoresInputBlur()) commitValues(inputValue);
            else chipDrag.handleInputBlurByTouch();
        },
        onChange: (e) => {
            // Synchronously update the input value
            // This is important to avoid cursor jumping to the end of the input
            // https://dev.to/kwirke/solving-caret-jumping-in-react-inputs-36ic
            changeInputValue((e.target as HTMLInputElement).value);
            optionActions.stopBrowsing();
        },
        onPaste: (e) => {
            const input = e.currentTarget as HTMLInputElement;
            const start = input.selectionStart ?? inputValue.length;
            if (pasteValues(e.clipboardData.getData("text/plain"), start, input.selectionEnd ?? start)) {
                e.preventDefault();
            }
        },
        onKeyDown: (e) => {
            // The focus stays in the input, out of reach of the
            // action buttons: the action of the option reached with
            // the arrows gets a shortcut, announced on the option.
            optionActions.handleKeyDown(e, { isMenuOpen: isOpen, highlightedIndex });
            chipList.handleInputKeyDown(e);
            if (e.key === 'Tab') {
                // What is typed becomes chips, else the suggestion completes
                // it: the focus stays to type the next one. With nothing to
                // complete, Tab moves on.
                const highlighted = isOpen ? menuItems[highlightedIndex] : undefined;
                const completes = !e.shiftKey && highlighted !== undefined
                    // Not the option highlighted on its own over an empty input.
                    && (inputValue.length > 0 || optionActions.isBrowsing());
                if (inputValue.length > 0 && commitValues(inputValue)) {
                    e.preventDefault();
                    e.stopPropagation();
                } else if (completes) {
                    e.preventDefault();
                    e.stopPropagation();
                    pickOption(highlighted);
                    closeMenu();
                }
            }
        },
    });

    // Pasted on a chip, it goes to the input.
    const handleChipPaste = (event: React.ClipboardEvent) => {
        event.preventDefault();
        const pasted = event.clipboardData.getData("text/plain");
        if (!pasteValues(pasted)) changeInputValue(inputValue + pasted);
        chipList.clearSelection();
        chipList.focusInput();
    };

    const labelProps = getLabelProps();
    const renderMenuItem = (item: Option, index: number) => {
        const { itemProps: actionItemProps, button: actionButton } = optionActions.getOptionActionProps(item, index);
        return (
            <li
                className={clsx("c__combobox__menu__item", {
                    "c__combobox__menu__item--highlight": highlightedIndex === index,
                })}
                key={item.value}
                {...getItemProps({item, index})}
                data-option-index={index}
                {...actionItemProps}
            >
                {item.render?.() || <span>{item.label}</span>}
                {actionButton}
            </li>
        );
    };
    const valueRow = (
        <div className="c__combobox__value" ref={valueRowRef} {...chipDrag.chipTouchHandlers}>
            {chipDrag.dropSpot && (
                <span
                    className="c__combobox__drop-caret"
                    aria-hidden="true"
                    style={{ left: chipDrag.dropSpot.left, top: chipDrag.dropSpot.top, height: chipDrag.dropSpot.height }}
                />
            )}
            {values.map((value) => (
                <input key={value} type="hidden" name={props.name} value={value} />
            ))}
            {values.length > 0 && (
                <div
                    role="grid"
                    aria-labelledby={labelProps.id}
                    aria-multiselectable="true"
                    className="c__combobox__chips"
                >
                    {values.map((value) => (
                        <Chip
                            key={value}
                            {...chipList.getChipProps(value)}
                            {...chipDrag.getChipDragProps(value)}
                            onPaste={handleChipPaste}
                            aria-describedby={removeHintId}
                            className={clsx({
                                "c__combobox__chip--selected": chipList.selectedValues.includes(value),
                                [CHIP_DRAGGING_CLASS]: chipDrag.draggedValues.includes(value),
                            })}
                            label={value}
                            warning={getItemWarning?.(value)}
                            onRemove={() => chipList.remove([value])}
                        />
                    ))}
                </div>
            )}
            <span id={removeHintId} hidden>{t("Press Delete or Backspace to remove.")}</span>
            <span className="c__combobox__input" data-value={inputValue}>
                <input {...inputProps} />
            </span>
        </div>
    );
    // Clicks on the actions must not bubble to the wrapper, which would
    // steal the focus back to this input.
    const actionsRow = (
        <div className="c__select__inner__actions" onClick={(e) => e.stopPropagation()}>
            {props.clearable && !props.disabled && values.length > 0 && (
                <Button
                  variant="tertiary"
                  size="nano"
                  aria-label={t('Clear selected items')}
                  className="c__select__inner__actions__clear"
                  onClick={() => chipList.remove(values)}
                  icon={<Icon name="close" />}
                  type="button"
                />
            )}
            {actions}
        </div>
    );
    const { deactivate: deactivateChips } = chipList;
    const { handleInputFocus: forgetTouchBlur } = chipDrag;

    // A value received that the transformer changes, or that holds a value
    // twice (a restored draft, say), is reported as the chips show it: what
    // is submitted is what is shown.
    useEffect(() => {
        if (!isSameOrder(values, receivedValues)) props.onChange?.(values);
    }, [values, receivedValues]);

    // Native listeners, as React drops the focus events fired during a commit:
    // react-modal gives the focus back to the input while unmounting, so a
    // React onFocus would never tell the menu it may open again.
    useEffect(() => {
        const input = inputRef.current;
        if (!input) return;
        const handleFocus = () => {
            forgetTouchBlur();
            setInputFocused(true);
            deactivateChips();
        };
        const handleBlur = () => setInputFocused(false);
        input.addEventListener("focus", handleFocus);
        input.addEventListener("blur", handleBlur);
        return () => {
            input.removeEventListener("focus", handleFocus);
            input.removeEventListener("blur", handleBlur);
        };
    }, [deactivateChips, forgetTouchBlur]);

    useEffect(() => {
        if (props.autoFocus) inputRef.current?.focus();
    }, [props.autoFocus]);

    return (
        <Field className={clsx("c__combobox", {
            "c__combobox--disabled": props.disabled,
            "c__combobox--error": props.state === "error",
            "c__combobox--success": props.state === "success",
            "c__combobox--inline": inline,
            // Same grid as the ui-kit inline fields: the label below lands
            // in the left column, the wrapper and footer in the right one.
            "c__field--inline": inline,
        }, className)} {...fieldProps}>
            {inline && props.label && (
                <label
                    className={clsx("c__combobox__label", {
                        "c__combobox__label--disabled": props.disabled,
                        "c__offscreen": props.hideLabel,
                    })}
                    htmlFor={labelProps.htmlFor}
                    id={labelProps.id}
                >
                    {props.label}
                </label>
            )}
            <div className="c__combobox__wrapper" ref={wrapperRef} onClick={(event) => {
                // A chip takes the focus of its click. Elsewhere, a click
                // ends their selection and goes to the input.
                if ((event.target as Element).closest(".c__combobox__chip")) return;
                chipList.clearSelection();
                inputRef.current?.focus();
            }} onBlur={(event) => {
                // Out of the field, no chip stays selected, nor active.
                if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
                    chipList.clearSelection();
                    chipList.deactivate();
                }
            }} {...chipDrag.dropHandlers}>
                {inline ? (
                    <>
                        {valueRow}
                        {actionsRow}
                    </>
                ) : (
                    <LabelledBox
                        label={props.label}
                        labelAsPlaceholder={showLabelAsPlaceholder}
                        htmlFor={labelProps.htmlFor}
                        labelId={labelProps.id}
                        hideLabel={props.hideLabel}
                        disabled={props.disabled}
                    >
                        {valueRow}
                        {actionsRow}
                    </LabelledBox>
                )}
                {/* Portaled so the menu is not clipped by a scrolling ancestor
                    (e.g. a compose window) and can flip above the field.
                    Non-modal: the focus stays in the input, downshift drives
                    the menu. react-aria closes it when an ancestor of the
                    field scrolls, as it does not follow the field. */}
                <Popover
                    className="c__combobox__popover"
                    triggerRef={wrapperRef}
                    isOpen={isMenuShown}
                    onOpenChange={(open) => { if (!open) closeMenu(); }}
                    isNonModal
                    placement="bottom start"
                    maxHeight={MENU_MAX_HEIGHT}
                >
                    <ul
                        className="c__combobox__menu"
                        {...getMenuProps(optionActions.menuTouchHandlers, { suppressRefError: true })}
                    >
                        {filteredOptions.map((item, index) => renderMenuItem(item, index))}
                        {fallbackSection && fallbackOptions.length > 0 && (
                            // Pressing the title must not move the focus out of the input.
                            <li role="presentation" className="c__combobox__menu__section" onMouseDown={(e) => e.preventDefault()}>
                                <span id={fallbackSectionTitleId} className="c__combobox__menu__section__title">
                                    {fallbackSection.title}
                                </span>
                                <ul role="group" aria-labelledby={fallbackSectionTitleId} className="c__combobox__menu__section__options">
                                    {fallbackOptions.map((item, index) => renderMenuItem(item, filteredOptions.length + index))}
                                </ul>
                            </li>
                        )}
                    </ul>
                </Popover>
            </div>
            {/* Always rendered: a live region only tells a change of its content. */}
            <span role="status" aria-live="polite" className="c__offscreen">{announcement}</span>
        </Field>
    )
}
