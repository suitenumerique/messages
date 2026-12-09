/** A value whose texts were normalized once by `StringHelper.toSearchable`. */
export type Searchable<T> = {
    value: T;
    texts: string[];
};

/** How well a value matches a search, the best first. */
const SEARCH_RANK = {
    TEXT_START: 0,
    WORD_START: 1,
    INSIDE_A_WORD: 2,
} as const;

/**
 * Helper class for string operations.
 */
export class StringHelper {
    /**
     * Lowercase a string and remove accents to ease string comparison for search purposes.
     * Also replaces common ligatures (e.g., œ → oe, æ → ae, ß → ss).
     */
    static normalizeForSearch(str: string) {
        const ligatureMap: Record<string, string> = {
            'œ': 'oe',
            'æ': 'ae',
            'ß': 'ss',
        };
        return str
            .toLowerCase()
            .replace(/[œŒæÆß]/g, match => ligatureMap[match] || match)
            .normalize("NFD").replace(/[\u0300-\u036f]/g, "");
    }

    /**
     * Prepare a value to be searched by `search`, its texts normalized once
     * rather than on each search.
     * @param value The value the search returns.
     * @param texts The texts it is searched by, such as a name and an address.
     * @returns The value along with its normalized texts.
     */
    static toSearchable<T>(value: T, ...texts: (string | null | undefined)[]): Searchable<T> {
        return {
            value,
            texts: texts.flatMap((text) => text ? [StringHelper.normalizeForSearch(text)] : []),
        };
    }

    /**
     * Search values by every word of a query, case and accents aside, the best
     * matches first: a text starting with the query, then every word of the
     * query starting a word of a text, then the others. The given order holds
     * among matches as good.
     * @param searchables The values to search, as `toSearchable` prepared them.
     * @param query The query typed.
     * @returns The values matching every word of the query, the best ones first.
     */
    static search<T>(searchables: Searchable<T>[], query: string): T[] {
        const words = StringHelper.normalizeForSearch(query).split(/\s+/).filter(Boolean);
        if (words.length === 0) return searchables.map(({ value }) => value);
        const wholeQuery = words.join(" ");
        return searchables
            .flatMap(({ value, texts }) => {
                if (!words.every((word) => texts.some((text) => text.includes(word)))) return [];
                return [{ value, rank: StringHelper.rankSearchMatch(texts, words, wholeQuery) }];
            })
            .sort((a, b) => a.rank - b.rank)
            .map(({ value }) => value);
    }

    private static rankSearchMatch(texts: string[], words: string[], wholeQuery: string) {
        if (texts.some((text) => text.startsWith(wholeQuery))) return SEARCH_RANK.TEXT_START;
        if (words.every((word) => texts.some((text) => StringHelper.startsAWord(text, word)))) {
            return SEARCH_RANK.WORD_START;
        }
        return SEARCH_RANK.INSIDE_A_WORD;
    }

    // Words are told apart by anything but a letter or a digit: spaces, but
    // also the dots, dashes or @ of an address.
    private static startsAWord(text: string, word: string) {
        for (let index = text.indexOf(word); index !== -1; index = text.indexOf(word, index + 1)) {
            if (index === 0 || !/[\p{L}\p{N}]/u.test(text[index - 1])) return true;
        }
        return false;
    }
}

export default StringHelper;
