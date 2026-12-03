import { Button, IconType } from "@gouvfr-lasuite/ui-components";
import { Tooltip } from "@/features/ui/components/tooltip";
import { Icon } from "@/features/ui/components/icon";
import clsx from "clsx";
import { HTMLAttributes, Ref, useId } from "react";
import { useTranslation } from "react-i18next";

type ChipProps = HTMLAttributes<HTMLDivElement> & {
    ref?: Ref<HTMLDivElement>;
    label: string;
    onRemove: () => void;
    // Short warning attached to this value. Rendered as an icon in the chip
    // and read out to assistive technologies; the tooltip shown while the
    // chip is hovered or focused is a desktop bonus only, the surrounding
    // field is expected to carry the text where hover does not exist (touch
    // devices).
    warning?: string;
}

/** A row of the chip grid (see useChipList), of a single cell. */
export const Chip = ({ label, onRemove, warning, className, "aria-describedby": describedBy, ...props }: ChipProps) => {
    const { t } = useTranslation();
    const warningId = useId();

    const chip = (
        <div
            className={clsx("c__combobox__chip", { "c__combobox__chip--warning": warning }, className)}
            // Named after its value alone: the warning and how to remove it
            // come as its description.
            aria-label={label}
            aria-describedby={clsx(warning && warningId, describedBy) || undefined}
            {...props}
        >
            <div role="gridcell" className="c__combobox__chip__cell">
                {warning && (
                    <span id={warningId} className="c__combobox__chip__warning" role="img" aria-label={warning}>
                        <Icon name="warning" type={IconType.OUTLINED} />
                    </span>
                )}
                <span className="c__combobox__chip__label">{label}</span>
                <Button
                    className="c__combobox__chip__clear"
                    onClick={(e) => {
                        e.stopPropagation();
                        onRemove();
                    }}
                    color="neutral"
                    variant="tertiary"
                    size="small"
                    // The keyboard removes the chip itself, with Delete or
                    // Backspace: the field stays a single tab stop.
                    tabIndex={-1}
                    icon={<Icon name="close" />}
                    aria-label={t("Remove {{value}}", { value: label })}
                />
            </div>
        </div>
    );

    if (!warning) return chip;
    // The tooltip trigger takes over the `ref` of its child, and the chip's
    // ref belongs to the chip list (keyboard navigation between chips):
    // anchor the tooltip on a wrapper so both keep working.
    return (
        <Tooltip content={warning} placement="top">
            <span className="c__combobox__chip__tooltip-anchor">{chip}</span>
        </Tooltip>
    );
}
