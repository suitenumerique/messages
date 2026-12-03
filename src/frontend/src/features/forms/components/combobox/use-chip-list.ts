import { KeyboardEvent, MouseEvent, RefObject, useCallback, useRef, useState } from "react";
import EventHelper from "@/features/utils/event-helper";

/** Copies chips as a list a field splits again on paste. Tells whether it worked. */
const copyValues = async (values: string[]) => {
    try {
        await navigator.clipboard.writeText(values.join(", "));
        return true;
    } catch {
        // Refused, or no clipboard at all out of a secure context.
        return false;
    }
};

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
 * The chips of a combobox, known by their value: the focused one, those
 * selected together, the keys and clicks over them, and the way to them from
 * the input. A grid of rows for assistive technologies, which the arrows
 * move through: the input stays the only tab stop of the field.
 */
export const useChipList = ({ values, onValuesChange, inputRef }: UseChipListParams) => {
    const chipRefs = useRef(new Map<string, HTMLElement>());
    // The chip the keyboard is on, the one a shortcut applies to without a
    // selection. Changed by a click or the keyboard, not by the focus a mouse
    // press gives: a Ctrl+click adds to the chip focused before it.
    const [activeValue, setActiveValue] = useState<string | null>(null);
    // Chips selected together, for the clipboard, removal and drags. A range
    // extends from the anchor.
    const [selection, setSelection] = useState<string[]>([]);
    const anchorRef = useRef<string | null>(null);

    // A chip gone (removed, dragged away) is neither active nor selected.
    const active = activeValue !== null && values.includes(activeValue) ? activeValue : null;
    const selectedValues = values.filter((value) => selection.includes(value));

    const focusChip = (value: string) => {
        setActiveValue(value);
        chipRefs.current.get(value)?.focus();
    };
    const focusInput = () => {
        setActiveValue(null);
        inputRef.current?.focus();
    };
    const clearSelection = () => {
        setSelection([]);
        anchorRef.current = null;
    };
    /** The anchor of a range, while its chip is there. */
    const currentAnchor = () => (
        anchorRef.current !== null && values.includes(anchorRef.current) ? anchorRef.current : null
    );
    const selectRange = (from: string, to: string) => {
        const [start, end] = [values.indexOf(from), values.indexOf(to)].sort((a, b) => a - b);
        setSelection(values.slice(start, end + 1));
    };
    const selectAll = () => {
        anchorRef.current = values[0] ?? null;
        setSelection(values);
    };
    /** Goes to the chip `value`, selected alone, as a click does. */
    const selectAlone = (value: string) => {
        anchorRef.current = value;
        setSelection([value]);
        focusChip(value);
    };
    /** Adds the chip `value` to the selection, or takes it out. */
    const toggle = (value: string) => {
        anchorRef.current = value;
        setSelection(selectedValues.includes(value)
            ? selectedValues.filter((selected) => selected !== value)
            : [...selectedValues, value]);
    };

    /** Removes chips, the chip `next` selected then, else the focus back to the input. */
    const remove = (removed: string[], next: string | null = null) => {
        onValuesChange(values.filter((value) => !removed.includes(value)));
        clearSelection();
        if (next !== null) selectAlone(next);
        else focusInput();
    };

    /** What a shortcut on the chip `value` applies to: the selected chips, else it alone. */
    const actedOn = (value: string) => (selectedValues.length > 0 ? selectedValues : [value]);

    /**
     * The keys over a chip. The arrows, Home and End go to another chip,
     * selected alone; with Cmd or Ctrl, they leave the selection as it is, for
     * Space to add the chip reached to it. Shift extends the selection.
     */
    const handleChipKeyDown = (event: KeyboardEvent, value: string) => {
        const index = values.indexOf(value);
        const key = event.key.toLowerCase();
        const shortcut = EventHelper.hasPrimaryModifier(event);
        const step = STEPS[event.key];
        if (shortcut && (key === "c" || key === "x")) {
            event.preventDefault();
            const copied = actedOn(value);
            void copyValues(copied).then((done) => {
                // Cut chips that did not reach the clipboard would be lost.
                if (done && key === "x") remove(copied);
            });
        } else if (shortcut && key === "a") {
            event.preventDefault();
            selectAll();
        } else if (event.key === " ") {
            event.preventDefault();
            if (event.shiftKey) {
                const anchor = currentAnchor() ?? value;
                anchorRef.current = anchor;
                selectRange(anchor, value);
            } else {
                toggle(value);
            }
        } else if (event.shiftKey && step !== undefined) {
            event.preventDefault();
            const next = values[Math.min(Math.max(index + step, 0), values.length - 1)];
            const anchor = currentAnchor() ?? value;
            anchorRef.current = anchor;
            selectRange(anchor, next);
            focusChip(next);
        } else if (step !== undefined || event.key === "Home" || event.key === "End") {
            event.preventDefault();
            // From the first chip, round to the last one; past the last one,
            // back to the input.
            const next = event.key === "Home" ? values[0]
                : event.key === "End" ? values.at(-1)
                : values.at(index + (step ?? 0));
            if (next === undefined) {
                clearSelection();
                focusInput();
            } else if (shortcut) {
                focusChip(next);
            } else {
                selectAlone(next);
            }
        } else if (event.key === "Backspace" || event.key === "Delete") {
            event.preventDefault();
            // Other chips selected go together, back to the input.
            if (selectedValues.some((selected) => selected !== value)) {
                remove(selectedValues);
                return;
            }
            // As in a text: Backspace goes back to the chip before, Delete on
            // to the one after, else to the one before.
            const next = event.key === "Backspace"
                ? values[index - 1]
                : values[index + 1] ?? values[index - 1];
            remove([value], next ?? null);
        } else if (event.key === "Escape" && selectedValues.length > 0) {
            // Only the selection ends, not a modal holding the field.
            event.stopPropagation();
            clearSelection();
        }
    };

    const handleChipClick = (event: MouseEvent, value: string) => {
        if (event.shiftKey) {
            const anchor = currentAnchor() ?? active ?? value;
            anchorRef.current = anchor;
            selectRange(anchor, value);
        } else if (EventHelper.hasPrimaryModifier(event)) {
            // Without a selection, the focused chip counts as selected.
            const current = selectedValues.length > 0 ? selectedValues : active !== null ? [active] : [];
            setSelection(current.includes(value) ? current.filter((selected) => selected !== value) : [...current, value]);
            anchorRef.current = value;
        } else {
            // Selected alone, as in a list of files: shown as what the
            // shortcuts apply to.
            setSelection([value]);
            anchorRef.current = value;
        }
        focusChip(value);
    };

    /**
     * From the input, the way to the chips. Before the caret lies the last
     * chip: Backspace and ArrowLeft go there, Shift+ArrowLeft too from an
     * empty input, selecting it as a click does. Ctrl+A there selects them all.
     */
    const handleInputKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
        const input = event.currentTarget;
        const last = values[values.length - 1];
        if (last === undefined) return;
        if (input.value === "" && EventHelper.hasPrimaryModifier(event) && event.key.toLowerCase() === "a") {
            event.preventDefault();
            selectAll();
            focusChip(last);
        } else if (
            (input.value === "" && event.shiftKey && event.key === "ArrowLeft")
            || ((event.key === "Backspace" || event.key === "ArrowLeft") && reachesBeforeCaret(event, input))
        ) {
            event.preventDefault();
            selectAlone(last);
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
        "aria-selected": selectedValues.includes(value),
        onKeyDown: (event: KeyboardEvent) => handleChipKeyDown(event, value),
        onClick: (event: MouseEvent) => handleChipClick(event, value),
    });

    /** The focus is in the input, or out of the field: no chip is active any more. */
    const deactivate = useCallback(() => setActiveValue(null), []);

    return {
        selectedValues,
        getChipProps,
        handleInputKeyDown,
        clearSelection,
        deactivate,
        remove,
        focusInput,
    };
};
