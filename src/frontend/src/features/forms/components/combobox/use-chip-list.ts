import { KeyboardEvent, RefObject, useCallback, useRef, useState } from "react";

/** Whether a key pressed in `input` would act on what lies before its caret. */
const reachesBeforeCaret = (event: KeyboardEvent, input: HTMLInputElement) =>
    !event.shiftKey && !event.metaKey && !event.ctrlKey && !event.altKey
    && (input.value === "" || (input.selectionStart === 0 && input.selectionEnd === 0));

/** The keys moving to the chip before or after, in a row that may wrap. */
const STEPS: Partial<Record<string, number>> = { ArrowLeft: -1, ArrowUp: -1, ArrowRight: 1, ArrowDown: 1 };

type UseChipListParams = {
    /** The chips, by value, in their order. Each value is there once. */
    values: string[],
    onValuesChange: (values: string[]) => void,
    inputRef: RefObject<HTMLInputElement | null>,
};

/**
 * The chips of a combobox, known by their value: the focused one, the keys
 * and clicks over them, and the way to them from the input. A grid of rows
 * for assistive technologies, which the arrows move through: the input
 * stays the only tab stop of the field.
 */
export const useChipList = ({ values, onValuesChange, inputRef }: UseChipListParams) => {
    const chipRefs = useRef(new Map<string, HTMLElement>());
    // The chip the keyboard is on, the only one in the tab order.
    const [activeValue, setActiveValue] = useState<string | null>(null);

    // A chip gone (removed) is not active any more.
    const active = activeValue !== null && values.includes(activeValue) ? activeValue : null;

    const focusChip = (value: string) => {
        setActiveValue(value);
        chipRefs.current.get(value)?.focus();
    };
    const focusInput = () => {
        setActiveValue(null);
        inputRef.current?.focus();
    };

    /** Removes chips, the focus going to the chip `next`, else to the input. */
    const remove = (removed: string[], next: string | null = null) => {
        onValuesChange(values.filter((value) => !removed.includes(value)));
        if (next !== null) focusChip(next);
        else focusInput();
    };

    /**
     * The keys over a chip. The arrows, Home and End go to another chip,
     * Delete and Backspace remove it.
     */
    const handleChipKeyDown = (event: KeyboardEvent, value: string) => {
        const index = values.indexOf(value);
        const step = STEPS[event.key];
        if (step !== undefined || event.key === "Home" || event.key === "End") {
            event.preventDefault();
            // From the first chip, round to the last one; past the last one,
            // back to the input.
            const next = event.key === "Home" ? values[0]
                : event.key === "End" ? values.at(-1)
                : values.at(index + (step ?? 0));
            if (next === undefined) focusInput();
            else focusChip(next);
        } else if (event.key === "Backspace" || event.key === "Delete") {
            event.preventDefault();
            // As in a text: Backspace goes back to the chip before, Delete on
            // to the one after, else to the one before.
            const next = event.key === "Backspace"
                ? values[index - 1]
                : values[index + 1] ?? values[index - 1];
            remove([value], next ?? null);
        }
    };

    /**
     * From the input, the way to the chips. Before the caret lies the last
     * chip: Backspace and ArrowLeft go there.
     */
    const handleInputKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
        const last = values[values.length - 1];
        if (last === undefined) return;
        if ((event.key === "Backspace" || event.key === "ArrowLeft") && reachesBeforeCaret(event, event.currentTarget)) {
            event.preventDefault();
            focusChip(last);
        }
    };

    /** What a chip gets: its row in the grid, its focus, its keys and clicks. */
    const getChipProps = (value: string) => ({
        ref: (element: HTMLDivElement | null) => {
            if (!element) return;
            chipRefs.current.set(value, element);
            return () => {
                chipRefs.current.delete(value);
            };
        },
        role: "row",
        // The active chip only: the field is a single tab stop.
        tabIndex: value === active ? 0 : -1,
        onKeyDown: (event: KeyboardEvent) => handleChipKeyDown(event, value),
        onClick: () => focusChip(value),
    });

    /** The focus is in the input, or out of the field: no chip is active any more. */
    const deactivate = useCallback(() => setActiveValue(null), []);

    return {
        getChipProps,
        handleInputKeyDown,
        deactivate,
        remove,
        focusInput,
    };
};
