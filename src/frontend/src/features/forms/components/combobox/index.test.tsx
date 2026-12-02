import { afterEach, describe, expect, it, vi } from "vitest";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { CunninghamProvider } from "@gouvfr-lasuite/ui-components";
import { ComboBox } from ".";
import MailHelper from "@/features/utils/mail-helper";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

/**
 * Types `text` in `input` as a user would. Assigning `input.value` directly
 * goes through the setter React tracks, which then sees no change and never
 * calls onChange.
 */
const typeInto = async (input: HTMLInputElement, text: string) => {
    const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
    await act(async () => {
        setValue.call(input, text);
        input.dispatchEvent(new Event("input", { bubbles: true }));
    });
};

// Translations load over HTTP, which suspends `useTranslation` forever in
// jsdom; the labels themselves are not what is under test here.
vi.mock("react-i18next", () => ({
    useTranslation: () => ({ t: (key: string) => key }),
}));

const WARNING = "Accented characters before the @: delivery is not guaranteed.";

type RenderOptions = {
    getItemWarning?: (value: string) => string | undefined;
    className?: string;
    variant?: "floating" | "inline";
    actions?: React.ReactNode;
};

const render = async ({ getItemWarning, className, variant, actions }: RenderOptions = {}) => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    await act(async () => {
        createRoot(container).render(
            <CunninghamProvider>
                <ComboBox
                    label="To"
                    options={[]}
                    value={["josé@example.com", "john@example.com"]}
                    getItemWarning={getItemWarning}
                    className={className}
                    variant={variant}
                    actions={actions}
                />
            </CunninghamProvider>
        );
    });
    return container;
};

describe("ComboBox chip warnings", () => {
    it("marks only the chips the warning callback flags", async () => {
        const container = await render({ getItemWarning: (value) => (value.startsWith("josé") ? WARNING : undefined) });

        const chips = Array.from(container.querySelectorAll(".c__combobox__chip"));
        expect(chips).toHaveLength(2);
        expect(chips[0].classList.contains("c__combobox__chip--warning")).toBe(true);
        expect(chips[1].classList.contains("c__combobox__chip--warning")).toBe(false);

        // The warning is exposed to assistive technologies, not only as a
        // hover tooltip: touch devices have no hover.
        const marker = chips[0].querySelector('[role="img"]');
        expect(marker?.getAttribute("aria-label")).toBe(WARNING);
        expect(chips[1].querySelector('[role="img"]')).toBeNull();
    });

    it("keeps its root classes when given a className", async () => {
        const container = await render({ className: "extra" });

        const root = container.querySelector(".c__combobox");
        expect(root).not.toBeNull();
        expect(root?.classList.contains("extra")).toBe(true);
    });

    it("puts the label in the inline grid column and renders the actions", async () => {
        const container = await render({ variant: "inline", actions: <button type="button" data-testid="cc-toggle" /> });

        const root = container.querySelector(".c__combobox");
        expect(root?.classList.contains("c__field--inline")).toBe(true);
        // The label must be a direct child of the field to land in the
        // left column of the ui-kit inline grid, and stay associated with
        // the input.
        const label = root?.querySelector(":scope > label");
        expect(label?.textContent).toBe("To");
        const input = root?.querySelector("input:not([type=hidden])");
        expect(label?.getAttribute("for")).toBe(input?.getAttribute("id"));
        expect(root?.querySelector(".labelled-box")).toBeNull();
        expect(root?.querySelector(".c__select__inner__actions [data-testid=cc-toggle]")).not.toBeNull();
    });

    it("renders plain chips without a warning callback", async () => {
        const container = await render();

        expect(container.querySelectorAll(".c__combobox__chip")).toHaveLength(2);
        expect(container.querySelector(".c__combobox__chip--warning")).toBeNull();
    });
});

describe("ComboBox chips", () => {
    const ALICE = "alice@example.com";
    const BOB = "bob@example.com";
    const CAROL = "carol@example.com";

    const mounted: { root: Root, container: HTMLElement }[] = [];
    afterEach(() => {
        act(() => {
            mounted.splice(0).forEach(({ root, container }) => {
                root.unmount();
                container.remove();
            });
        });
    });

    const renderChips = async (value: string[] = []) => {
        const onChange = vi.fn();
        const onInputChange = vi.fn();
        const container = document.createElement("div");
        document.body.appendChild(container);
        const root = createRoot(container);
        mounted.push({ root, container });
        await act(async () => {
            root.render(
                <CunninghamProvider>
                    <ComboBox
                        label="To"
                        options={[]}
                        defaultValue={value}
                        onChange={onChange}
                        onInputChange={onInputChange}
                        valueValidator={MailHelper.isValidEmail}
                    />
                </CunninghamProvider>
            );
        });
        onChange.mockClear();
        const input = container.querySelector<HTMLInputElement>("input:not([type=hidden])")!;
        const chips = () => Array.from(container.querySelectorAll<HTMLElement>(".c__combobox__chip"));
        return { container, input, onChange, onInputChange, chips };
    };

    const press = (target: Element | null, init: KeyboardEventInit) => {
        const event = new KeyboardEvent("keydown", { bubbles: true, cancelable: true, ...init });
        act(() => {
            target!.dispatchEvent(event);
        });
        return event;
    };
    const click = (target: Element, init: MouseEventInit = {}) => {
        act(() => {
            target.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, ...init }));
        });
    };

    it("makes recipients of what was typed on blur, searching what is left", async () => {
        const { input, onChange, onInputChange } = await renderChips();
        await act(async () => {
            input.focus();
        });
        await typeInto(input, `${ALICE} nope`);

        await act(async () => {
            input.blur();
        });

        expect(onChange).toHaveBeenLastCalledWith([ALICE]);
        expect(input.value).toBe("nope");
        expect(onInputChange).toHaveBeenLastCalledWith("nope");
    });

    it("exposes the chips as a grid of rows, the input staying the only tab stop", async () => {
        const { container, chips, input } = await renderChips([ALICE, BOB]);

        const grid = container.querySelector('[role="grid"]')!;
        expect(document.getElementById(grid.getAttribute("aria-labelledby")!)?.textContent).toBe("To");
        expect(chips().map((chip) => chip.getAttribute("role"))).toEqual(["row", "row"]);
        expect(chips()[0].getAttribute("aria-label")).toBe(ALICE);
        expect(document.getElementById(chips()[0].getAttribute("aria-describedby")!)?.textContent)
            .toBe("Press Delete or Backspace to remove.");
        // The keyboard removes the chip itself.
        expect(chips()[0].querySelector("button")!.tabIndex).toBe(-1);
        expect(chips().map((chip) => chip.tabIndex)).toEqual([-1, -1]);
        expect(input.tabIndex).toBe(0);

        click(chips()[1]);
        expect(chips().map((chip) => chip.tabIndex)).toEqual([-1, 0]);
    });

    it("goes back to the chip before on Backspace, on to the one after on Delete", async () => {
        const { chips, onChange } = await renderChips([ALICE, BOB, CAROL]);
        click(chips()[1]);

        press(document.activeElement, { key: "Delete" });
        expect(onChange).toHaveBeenLastCalledWith([ALICE, CAROL]);
        expect(document.activeElement?.getAttribute("aria-label")).toBe(CAROL);

        press(document.activeElement, { key: "Backspace" });
        expect(onChange).toHaveBeenLastCalledWith([ALICE]);
        // The chip before, the first one too.
        expect(document.activeElement?.getAttribute("aria-label")).toBe(ALICE);
    });

    it("moves between the chips with the arrows, Home and End, then on to the input", async () => {
        const { chips, input } = await renderChips([ALICE, BOB, CAROL]);
        click(chips()[0]);

        press(document.activeElement, { key: "ArrowLeft" });
        expect(document.activeElement).toBe(chips()[2]);
        press(document.activeElement, { key: "Home" });
        expect(document.activeElement).toBe(chips()[0]);
        press(document.activeElement, { key: "End" });
        expect(document.activeElement).toBe(chips()[2]);
        press(document.activeElement, { key: "ArrowRight" });

        expect(document.activeElement).toBe(input);
        expect(chips().map((chip) => chip.tabIndex)).toEqual([-1, -1, -1]);
    });

    it("moves with the arrows up and down too", async () => {
        const { chips } = await renderChips([ALICE, BOB, CAROL]);
        click(chips()[0]);

        press(document.activeElement, { key: "ArrowDown" });
        expect(document.activeElement).toBe(chips()[1]);
        press(document.activeElement, { key: "ArrowUp" });
        expect(document.activeElement).toBe(chips()[0]);
    });

    it("reaches the last chip from the input only from the start of its text", async () => {
        const { chips, input } = await renderChips([ALICE, BOB]);
        await act(async () => {
            input.focus();
        });
        await typeInto(input, "car");

        press(input, { key: "Backspace" });
        expect(document.activeElement).toBe(input);
        input.setSelectionRange(0, 0);
        press(input, { key: "ArrowLeft" });

        expect(document.activeElement).toBe(chips()[1]);
    });

    it("removes a chip from its button, back to the input", async () => {
        const { chips, input, onChange } = await renderChips([ALICE, BOB]);

        await act(async () => {
            chips()[0].querySelector<HTMLButtonElement>(".c__combobox__chip__clear")!.click();
        });

        expect(onChange).toHaveBeenLastCalledWith([BOB]);
        expect(document.activeElement).toBe(input);
    });

    it("forgets the focused chip once the focus leaves the field", async () => {
        const { chips } = await renderChips([ALICE, BOB]);
        click(chips()[1]);
        const outside = document.createElement("button");
        document.body.appendChild(outside);

        await act(async () => {
            outside.focus();
        });

        expect(chips().map((chip) => chip.tabIndex)).toEqual([-1, -1]);
        outside.remove();
    });
});

describe("ComboBox controlled value", () => {
    const ALICE = "alice@example.com";
    const BOB = "bob@example.com";
    const lowerCase = (value: string) => value.toLowerCase();

    const mounted: { root: Root, container: HTMLElement }[] = [];
    afterEach(() => {
        act(() => {
            mounted.splice(0).forEach(({ root, container }) => {
                root.unmount();
                container.remove();
            });
        });
    });

    const renderControlled = async (value: string[]) => {
        const onChange = vi.fn();
        const container = document.createElement("div");
        document.body.appendChild(container);
        const root = createRoot(container);
        mounted.push({ root, container });
        const renderWith = async (next: string[]) => {
            await act(async () => {
                root.render(
                    <CunninghamProvider>
                        <ComboBox label="To" options={[]} value={next} onChange={onChange} valueTransformer={lowerCase} />
                    </CunninghamProvider>
                );
            });
        };
        await renderWith(value);
        const chips = () => Array.from(container.querySelectorAll(".c__combobox__chip"))
            .map((chip) => chip.getAttribute("aria-label"));
        return { container, onChange, renderWith, chips };
    };

    it("shows the value it is given, and asks for changes", async () => {
        const { container, onChange, renderWith, chips } = await renderControlled([ALICE, BOB]);
        expect(onChange).not.toHaveBeenCalled();

        await act(async () => {
            container.querySelector<HTMLButtonElement>(".c__combobox__chip__clear")!.click();
        });

        expect(onChange).toHaveBeenLastCalledWith([BOB]);
        // Until the value given changes.
        expect(chips()).toEqual([ALICE, BOB]);
        await renderWith([BOB]);
        expect(chips()).toEqual([BOB]);
    });

    it("reports a value given as its chips show it", async () => {
        const { onChange, chips } = await renderControlled(["Alice@Example.com", ALICE, BOB]);

        expect(chips()).toEqual([ALICE, BOB]);
        expect(onChange).toHaveBeenCalledTimes(1);
        expect(onChange).toHaveBeenLastCalledWith([ALICE, BOB]);
    });
});

describe("ComboBox picked options", () => {
    const ALICE = "alice@example.com";
    // The same objects on every render, as a memoized list would give, and
    // a label that is no address.
    const OPTIONS = [{ label: "Alice", value: ALICE }];

    const mounted: { root: Root, container: HTMLElement }[] = [];
    afterEach(() => {
        act(() => {
            mounted.splice(0).forEach(({ root, container }) => {
                root.unmount();
                container.remove();
            });
        });
    });

    const renderField = async () => {
        const onChange = vi.fn();
        const onInputChange = vi.fn();
        const container = document.createElement("div");
        document.body.appendChild(container);
        const root = createRoot(container);
        mounted.push({ root, container });
        await act(async () => {
            root.render(
                <CunninghamProvider>
                    <ComboBox
                        label="To"
                        options={OPTIONS}
                        onChange={onChange}
                        onInputChange={onInputChange}
                        valueValidator={MailHelper.isValidEmail}
                    />
                </CunninghamProvider>
            );
        });
        const input = container.querySelector<HTMLInputElement>("input:not([type=hidden])")!;
        await act(async () => {
            input.focus();
        });
        return { container, input, onChange, onInputChange };
    };

    const pressKey = async (input: HTMLInputElement, init: KeyboardEventInit) => {
        await act(async () => {
            input.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, cancelable: true, ...init }));
        });
    };
    const pickFirst = async (input: HTMLInputElement) => {
        await pressKey(input, { key: "ArrowDown" });
        await pressKey(input, { key: "Enter" });
    };

    it("empties the input once an option is picked, whatever its label", async () => {
        const { input, onChange, onInputChange } = await renderField();
        await typeInto(input, "ali");

        await pickFirst(input);

        expect(onChange).toHaveBeenLastCalledWith([ALICE]);
        expect(input.value).toBe("");
        expect(onInputChange).toHaveBeenLastCalledWith("");
    });

    it("picks an option again once its chip is removed", async () => {
        const { container, input, onChange } = await renderField();
        await pickFirst(input);
        await act(async () => {
            container.querySelector<HTMLButtonElement>(".c__combobox__chip__clear")!.click();
        });
        expect(onChange).toHaveBeenLastCalledWith([]);

        await pickFirst(input);

        expect(onChange).toHaveBeenLastCalledWith([ALICE]);
    });

    it("clears the input with Escape once the menu is closed", async () => {
        const { input, onInputChange } = await renderField();
        await typeInto(input, "ali");

        await pressKey(input, { key: "Escape" });
        expect(input.value).toBe("ali");
        await pressKey(input, { key: "Escape" });

        expect(input.value).toBe("");
        expect(onInputChange).toHaveBeenLastCalledWith("");
    });
});
