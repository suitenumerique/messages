import { DragEvent, PointerEvent, RefObject, useCallback, useId, useRef, useState } from "react";
import { isEmulatedChipDrag, useChipTouchDrag } from "./use-chip-touch-drag";
import { followMouseChipDrag, setChipDragCount } from "./chip-drag-preview";
import { isSameOrder, unique } from "../values";

const chipDragType = (group: string) => `application/x-combobox-chip-${group}`;

/** Where a dragged chip would land: its index, and the caret's box. */
export type ChipDropSpot = { index: number, left: number, top: number, height: number };

/**
 * The chips being dragged in this page, if any. The dragged values can only
 * be read on drop: this tells a field beforehand that the chips come from
 * itself, to be reordered there, and tells the source on `dragend` that
 * another field took them. The drop effect cannot tell the latter: an
 * editor accepts any drag, so chips dropped in the message body would read
 * as moved.
 */
let draggedChips: { sourceId: string, values: string[], dropped: boolean } | null = null;
// Written here only: a component may not change what lies outside of it.
const startChipDrag = (sourceId: string, values: string[]) => {
    draggedChips = { sourceId, values, dropped: false };
};
const markChipsDropped = () => {
    if (draggedChips) draggedChips.dropped = true;
};
/** Ends the drag, telling which chips another field took, if any. */
const endChipDrag = (): string[] => {
    const taken = draggedChips?.dropped ? draggedChips.values : [];
    draggedChips = null;
    return taken;
};

/** The values a chip drag carries, listed on its start. */
const readDraggedValues = (data: string): string[] => {
    try {
        const values: unknown = JSON.parse(data);
        return Array.isArray(values) ? values.filter((value): value is string => typeof value === "string") : [];
    } catch {
        return [];
    }
};

/** Where a reordering drop at `index` leaves the chips `moved`: gathered there, in their order. */
const gatherAt = (values: string[], moved: string[], index: number) => {
    const isMoved = (value: string) => moved.includes(value);
    return [
        ...values.slice(0, index).filter((value) => !isMoved(value)),
        ...values.filter(isMoved),
        ...values.slice(index).filter((value) => !isMoved(value)),
    ];
};

/** Tells whether a drag, React's or the DOM's, carries a chip of `group`. */
export const isComboBoxChipDrag = (event: { dataTransfer: DataTransfer | null }, group: string) =>
    !!event.dataTransfer?.types.includes(chipDragType(group));

type UseChipDragAndDropParams = {
    /** The group the chips move within, if they move at all. */
    dragGroup?: string,
    disabled?: boolean,
    /** The chips, by value, in their order. */
    values: string[],
    /** `silent` when another field tells the change instead. */
    onValuesChange: (values: string[], options?: { silent?: boolean }) => void,
    canonical: (value: string) => string,
    /** The chips selected together, which a drag of one of them takes along. */
    selectedValues: string[],
    clearSelection: () => void,
    /** The row holding the chips, where they drop. */
    valueRowRef: RefObject<HTMLDivElement | null>,
    inputRef: RefObject<HTMLInputElement | null>,
};

/**
 * Lets the chips of a combobox be dragged, with a mouse or after a long
 * press, the selected ones together: to reorder them, or into another
 * combobox of the same group, which moves them there.
 */
export const useChipDragAndDrop = ({
    dragGroup,
    disabled,
    values,
    onValuesChange,
    canonical,
    selectedValues,
    clearSelection,
    valueRowRef,
    inputRef,
}: UseChipDragAndDropParams) => {
    const fieldId = useId();
    const pointerTypeRef = useRef("");
    // Android took the focus from the input on a long press on one of its
    // chips: the drag that follows gives it back.
    const blurredByTouchRef = useRef(false);
    // Where a chip dragged over the field would land, shown by a caret.
    const [dropSpot, setDropSpot] = useState<ChipDropSpot | null>(null);
    // The chips dragged from this field, faded where they were.
    const [draggedValues, setDraggedValues] = useState<string[]>([]);
    const touchDrag = useChipTouchDrag({ enabled: !!dragGroup && !disabled });
    // Stable, as the input's native focus listener is bound with it.
    const handleInputFocus = useCallback(() => {
        blurredByTouchRef.current = false;
    }, []);

    const acceptsDrop = (event: DragEvent) => !!dragGroup && !disabled && isComboBoxChipDrag(event, dragGroup);
    /** The chips once dropped at `index`, when they come from this field. */
    const reorderedFor = (index: number) => (
        draggedChips?.sourceId === fieldId ? gatherAt(values, draggedChips.values, index) : null
    );
    /**
     * Where a chip dropped at the pointer would land: before the first chip
     * the pointer is before, on its line or above it, else after the last
     * one. The caret sits halfway in the gap, positioned rather than laid
     * out: it would otherwise push the chips around, and the spot with them.
     */
    const locateDrop = (event: DragEvent): ChipDropSpot | null => {
        const row = valueRowRef.current;
        if (!row) return null;
        const rowRect = row.getBoundingClientRect();
        const gap = parseFloat(getComputedStyle(row).columnGap) || 0;
        const chips = Array.from(row.querySelectorAll(".c__combobox__chip"));
        for (let index = 0; index < chips.length; index++) {
            const rect = chips[index].getBoundingClientRect();
            const isAboveLine = event.clientY < rect.top;
            const isBeforeMiddle = event.clientY <= rect.bottom && event.clientX < rect.left + rect.width / 2;
            if (isAboveLine || isBeforeMiddle) {
                return { index, left: rect.left - rowRect.left - gap / 2, top: rect.top - rowRect.top, height: rect.height };
            }
        }
        const last = chips.at(-1)?.getBoundingClientRect();
        if (last) {
            return { index: chips.length, left: last.right - rowRect.left + gap / 2, top: last.top - rowRect.top, height: last.height };
        }
        const input = inputRef.current?.getBoundingClientRect();
        return { index: 0, left: (input?.left ?? rowRect.left) - rowRect.left, top: (input?.top ?? rowRect.top) - rowRect.top, height: input?.height ?? rowRect.height };
    };

    /** For the element the chips drop on. */
    const dropHandlers = dragGroup ? {
        onDragOver: (event: DragEvent) => {
            if (!acceptsDrop(event)) return;
            event.preventDefault();
            event.dataTransfer.dropEffect = "move";
            const located = locateDrop(event);
            // Where the chips dragged from this field would stay, nothing moves.
            const reordered = located && reorderedFor(located.index);
            const spot = reordered && isSameOrder(reordered, values) ? null : located;
            // Fired continuously while hovering: only a new spot re-renders.
            setDropSpot((current) => (
                current && spot && current.index === spot.index && current.left === spot.left && current.top === spot.top
                    ? current
                    : spot
            ));
        },
        onDragLeave: (event: DragEvent) => {
            if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
                setDropSpot(null);
            }
        },
        onDrop: (event: DragEvent) => {
            setDropSpot(null);
            if (!acceptsDrop(event)) return;
            event.preventDefault();
            const dropped = readDraggedValues(event.dataTransfer.getData(chipDragType(dragGroup)));
            if (dropped.length === 0) return;
            const index = locateDrop(event)?.index ?? values.length;
            const reordered = reorderedFor(index);
            if (reordered) {
                // Reordered within this field: the source keeps them.
                if (!isSameOrder(reordered, values)) onValuesChange(reordered);
                return;
            }
            markChipsDropped();
            onValuesChange(unique([...values.slice(0, index), ...dropped.map(canonical), ...values.slice(index)]));
        },
    } : {};

    /** What the chip `value` gets to be dragged. */
    const getChipDragProps = (value: string) => (dragGroup && !disabled ? {
        draggable: true,
        onPointerDown: (event: PointerEvent) => {
            pointerTypeRef.current = event.pointerType;
        },
        onDragStart: (event: DragEvent) => {
            // A browser starts its own touch drag on the hold alone, unevenly
            // across browsers: a finger goes through the drag emulated after
            // a long press instead (see useChipTouchDrag).
            if (pointerTypeRef.current === "touch" && !isEmulatedChipDrag(event.nativeEvent)) {
                event.preventDefault();
                return;
            }
            // A selected chip takes the other selected ones along, in their
            // order; another one goes alone, ending the selection.
            const isSelected = selectedValues.includes(value);
            const dragged = isSelected ? selectedValues : [value];
            if (!isSelected) clearSelection();
            event.dataTransfer.setData(chipDragType(dragGroup), JSON.stringify(dragged));
            event.dataTransfer.effectAllowed = "move";
            startChipDrag(fieldId, dragged);
            setChipDragCount(event.nativeEvent, dragged.length);
            setDraggedValues(dragged);
            // A finger's drag moves its copy itself (see useChipTouchDrag).
            if (!isEmulatedChipDrag(event.nativeEvent)) followMouseChipDrag(event.currentTarget, event.nativeEvent);
        },
        onDragEnd: () => {
            setDraggedValues([]);
            const taken = endChipDrag();
            if (taken.length > 0) {
                // Moved: the field taking them tells they were added there.
                onValuesChange(values.filter((kept) => !taken.includes(kept)), { silent: true });
                clearSelection();
            }
            // Otherwise, what was being typed would stay in the input, a later
            // blur no longer making recipients of it.
            if (blurredByTouchRef.current) {
                blurredByTouchRef.current = false;
                inputRef.current?.focus();
            }
        },
    } : {});

    return {
        dropSpot,
        draggedValues,
        dropHandlers,
        getChipDragProps,
        /** For the element holding the chips. */
        chipTouchHandlers: touchDrag.chipTouchHandlers,
        /**
         * Whether a finger holds a chip: Android takes the focus away from
         * the input on its own long press, a blur to ignore.
         */
        isTouchingChip: touchDrag.isTouchingChip,
        /** The input lost the focus to a finger on a chip: the drag gives it back. */
        handleInputBlurByTouch: () => {
            if (touchDrag.isTouchingChip()) blurredByTouchRef.current = true;
        },
        /** The input has the focus again: nothing to give back. */
        handleInputFocus,
    };
};
