import { Banner, BannerProps, BannerType } from "@/features/ui/components/banner";

export type ThreadMessageBannerItem = Omit<BannerProps, "compact" | "fullWidth"> & {
    key: string;
};

const SEVERITY_ORDER: readonly BannerType[] = ["error", "warning", "info", "neutral"];

/**
 * `banners` from the most severe to the least, in their given order within
 * a same severity.
 */
export const sortBannersBySeverity = (banners: readonly ThreadMessageBannerItem[]): ThreadMessageBannerItem[] =>
    [...banners].sort((a, b) => SEVERITY_ORDER.indexOf(a.type) - SEVERITY_ORDER.indexOf(b.type));

type ThreadMessageBannersProps = {
    banners: readonly ThreadMessageBannerItem[];
};

/**
 * The banners of a message card, stacked at its top from edge to edge. The
 * card takes the color of the first one, the most severe once sorted (see
 * sortBannersBySeverity), so that both read as one block.
 */
export const ThreadMessageBanners = ({ banners }: ThreadMessageBannersProps) => {
    if (banners.length === 0) return null;

    return (
        <div className="thread-message__banners">
            {banners.map(({ key, ...props }) => (
                <Banner key={key} fullWidth {...props} />
            ))}
        </div>
    );
};
