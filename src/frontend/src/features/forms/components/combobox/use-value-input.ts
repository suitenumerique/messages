import { useState } from "react";

type UseValueInputParams = {
    /** Splits what is typed or pasted into values. */
    splitValues: (text: string) => string[],
    valueValidator?: (value: string) => boolean,
    /** Canonicalizes an accepted value. */
    canonical: (value: string) => string,
    /** Adds the chips coming out of the input. */
    addValues: (values: string[]) => void,
    /** Tells the search the suggestions follow. */
    onInputChange?: (value: string) => void,
};

/**
 * What the input of a combobox holds, and the values coming out of it as
 * chips: on a blur or Tab, at once when pasted.
 */
export const useValueInput = ({ splitValues, valueValidator, canonical, addValues, onInputChange }: UseValueInputParams) => {
    const [inputValue, setInputValue] = useState("");

    /** The valid values `text` holds, canonicalized, and the rest of it. */
    const parse = (text: string): [string[], string] => {
        const values = splitValues(text).filter((item) => item.trim().length > 0);
        const validValues = valueValidator ? values.filter((item) => valueValidator(item)) : values;
        const invalidValues = values.filter((item) => !validValues.includes(item));
        // Rejected values go back into the input verbatim so the user can fix
        // what they actually typed; only accepted ones are canonicalized.
        return [validValues.map(canonical), validValues.length === 0 ? text : invalidValues.join(", ")];
    };

    /** Changes what the input holds, and the search the suggestions follow. */
    const changeInputValue = (value: string) => {
        setInputValue(value);
        onInputChange?.(value);
    };

    /**
     * Turns the values `text` holds into chips, the rest left in the input.
     * Returns false when no value comes out of it, leaving the input as is.
     */
    const commitValues = (text: string) => {
        const [values, rest] = parse(text);
        if (values.length === 0) return false;
        addValues(values);
        changeInputValue(rest);
        return true;
    };

    /**
     * Adds what is pasted, merged with the text of the input around the
     * caret: the values coming out of it as chips at once, the rest left in
     * the input. Returns false when no value comes out, the text being a
     * start of value to type on.
     */
    const pasteValues = (pasted: string, start = inputValue.length, end = start) =>
        commitValues(inputValue.slice(0, start) + pasted + inputValue.slice(end));

    return { inputValue, changeInputValue, commitValues, pasteValues };
};
