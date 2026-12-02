/** Each value once, where it first comes. */
export const unique = (values: string[]) => Array.from(new Set(values));

/** Whether two lists hold the same values, in the same order. */
export const isSameOrder = (values: string[], others: string[]) =>
    values.length === others.length && values.every((value, index) => value === others[index]);
