import { Field, LabelledBox, SelectProps } from "@gouvfr-lasuite/ui-components";
import clsx from "clsx";
import { useCombobox } from "downshift"
import { ReactNode, useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { Chip } from "./chip";
import { Button, Option } from "@gouvfr-lasuite/ui-components";
import { Icon } from "@/features/ui/components/icon";
import { useTranslation } from "react-i18next";
import { Popover } from "react-aria-components";
import { useValueInput } from "./use-value-input";
import { useChipList } from "./use-chip-list";
import { isSameOrder, unique } from "./values";

// react-aria lowers it to the room left on the side the menu opens to.
const MENU_MAX_HEIGHT = 320;

/** The value an option stands for. */
const optionValue = (option: Option) => option.value || option.label;

const splitOnSeparators = (text: string) => text.split(/[,; ]/);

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
     * Short warning to attach to a selected value (rendered on its chip).
     * Return nothing for values that need no warning.
     */
    getItemWarning?: (value: string) => string | undefined,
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
    const { valueTransformer, getItemWarning, className, variant = "floating", actions, ...fieldProps } = props;
    const removeHintId = useId();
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
    /** Replaces the chips. */
    const changeValues = (next: string[]) => {
        if (props.value === undefined) setUncontrolledValues(next);
        props.onChange?.(next);
    };
    /** Adds chips after the others, a value already there staying where it is. */
    const addValues = (added: string[]) => changeValues(unique([...values, ...added.map(canonical)]));
    const chipList = useChipList({ values, onValuesChange: changeValues, inputRef });
    const { inputValue, changeInputValue, commitValues } = useValueInput({
        splitValues: splitOnSeparators,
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
    const showLabelAsPlaceholder = values.length === 0 && !inputValue && !inputFocused;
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
    } = useCombobox(
        {
            items: filteredOptions,
            itemToString: (item) => item?.label || item?.value || '',
            // A picked option becomes a chip: downshift would otherwise write
            // its label in the input, and keep it as picked, so that picking
            // it again once its chip is removed would change nothing.
            selectedItem: null,
            inputValue,
            onSelectedItemChange: ({ selectedItem }) => {
                if (selectedItem) pickOption(selectedItem);
            },
            defaultHighlightedIndex: 0,
            // Typing goes through onChange, a picked option through
            // onSelectedItemChange: only Escape on a closed menu is left,
            // which clears the input.
            onInputValueChange: ({ type, inputValue: newInputValue }) => {
                if (type === useCombobox.stateChangeTypes.InputKeyDownEscape) changeInputValue(newInputValue);
            },
        }
    );
    const inputProps = getInputProps({
        ref: inputRef,
        size: 4,
        onBlurCapture: () => {
            commitValues(inputValue);
        },
        onFocus: () => {
            setInputFocused(true);
            chipList.deactivate();
        },
        onBlur: () => {
            setInputFocused(false);
        },
        onChange: (e) => {
            // Synchronously update the input value
            // This is important to avoid cursor jumping to the end of the input
            // https://dev.to/kwirke/solving-caret-jumping-in-react-inputs-36ic
            changeInputValue((e.target as HTMLInputElement).value);
        },
        onKeyDown: (e) => {
            chipList.handleInputKeyDown(e);
            if (e.key === 'Tab') {
                if (inputValue.length > 0) {
                    const created = commitValues(inputValue);
                    if (created) {
                        e.preventDefault();
                        e.stopPropagation();
                    }
                }
            }
        },
    });

    const labelProps = getLabelProps();
    const valueRow = (
        <div className="c__combobox__value">
            {values.map((value) => (
                <input key={value} type="hidden" name={props.name} value={value} />
            ))}
            {values.length > 0 && (
                <div
                    role="grid"
                    aria-labelledby={labelProps.id}
                    className="c__combobox__chips"
                >
                    {values.map((value) => (
                        <Chip
                            key={value}
                            {...chipList.getChipProps(value)}
                            aria-describedby={removeHintId}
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

    // A value received that the transformer changes, or that holds a value
    // twice (a restored draft, say), is reported as the chips show it: what
    // is submitted is what is shown.
    useEffect(() => {
        if (!isSameOrder(values, receivedValues)) props.onChange?.(values);
    }, [values, receivedValues]);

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
                // goes to the input.
                if ((event.target as Element).closest(".c__combobox__chip")) return;
                inputRef.current?.focus();
            }} onBlur={(event) => {
                // Out of the field, no chip stays active.
                if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
                    chipList.deactivate();
                }
            }}>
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
                    isOpen={isOpen && inputFocused && filteredOptions.length > 0}
                    onOpenChange={(open) => { if (!open) closeMenu(); }}
                    isNonModal
                    placement="bottom start"
                    maxHeight={MENU_MAX_HEIGHT}
                >
                    <ul className="c__combobox__menu" {...getMenuProps({}, { suppressRefError: true })}>
                        {filteredOptions.map((item, index) => (
                            <li
                                className={clsx("c__combobox__menu__item", {
                                    "c__combobox__menu__item--highlight": highlightedIndex === index,
                                })}
                                key={item.value}
                                {...getItemProps({item, index})}
                            >
                                {item.render?.() || <span>{item.label}</span>}
                            </li>
                        ))}
                    </ul>
                </Popover>
            </div>
        </Field>
    )
}
