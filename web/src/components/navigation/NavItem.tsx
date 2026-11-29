import { NavLink } from "react-router-dom";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { isDesktop } from "react-device-detect";
import { TooltipPortal } from "@radix-ui/react-tooltip";
import { NavData } from "@/types/navigation";
import { IconType } from "react-icons";
import { cn } from "@/lib/utils";
import { useTranslation } from "react-i18next";
import {
  ID_CHAT,
  ID_CLASSIFICATION,
  ID_EXPLORE,
  ID_EXPORT,
  ID_FACE_LIBRARY,
  ID_LIVE,
  ID_PLAYGROUND,
  ID_REVIEW,
  ID_TRACKING_CLIPS,
} from "@/hooks/use-navigation";

// HUD navigation (B02 to B08, B14): the rail item is a chamfered block with an
// icon over a short mono label, active = action fill plus an orange notch on
// the rail edge; the bottom bar item is icon plus label with an orange marker
// on the top edge when active. NavLink sets aria-current="page".
const variants = {
  primary: "hf hf--2 hud-nav-item",
  secondary: "hud-bbar__item min-w-0 flex-1 self-stretch",
};

type NavItemProps = {
  className?: string;
  item: NavData;
  Icon: IconType;
  onClick?: () => void;
  large?: boolean;
};

export default function NavItem({
  className,
  item,
  Icon,
  onClick,
  large,
}: NavItemProps) {
  const { t } = useTranslation(["common"]);
  if (item.enabled == false) {
    return;
  }

  const variant = item.variant ?? "primary";
  const title = t(item.title);
  // short visible label for the rail and bottom bar (H03); the full title
  // stays the accessible name and tooltip
  const shortLabels: Record<number, string> = {
    [ID_LIVE]: t("hud.nav.live"),
    [ID_REVIEW]: t("hud.nav.review"),
    [ID_EXPLORE]: t("hud.nav.explore"),
    [ID_EXPORT]: t("hud.nav.export"),
    [ID_FACE_LIBRARY]: t("hud.nav.faces"),
    [ID_TRACKING_CLIPS]: t("hud.nav.clips"),
    [ID_CLASSIFICATION]: t("hud.nav.classify"),
    [ID_CHAT]: t("hud.nav.chat"),
    [ID_PLAYGROUND]: t("hud.nav.playground"),
  };
  const label = shortLabels[item.id] ?? title;

  const content = (
    <NavLink
      to={item.url}
      onClick={onClick}
      aria-label={title}
      className={({ isActive }) =>
        cn(variants[variant], isActive && "is-active", className)
      }
    >
      {variant == "primary" && (
        <span className="hud-nav-item__notch" aria-hidden="true" />
      )}
      <Icon className={large ? "size-6" : "size-5"} aria-hidden="true" />
      <span
        className="hud-nav-item__label max-w-full px-0.5"
        aria-hidden="true"
      >
        {label}
      </span>
    </NavLink>
  );

  if (isDesktop) {
    return (
      <Tooltip>
        {/* a plain wrapper as trigger keeps the link the only focus stop;
            NavLink's className callback cannot be merged by Slot */}
        <TooltipTrigger asChild>
          <span className="flex">{content}</span>
        </TooltipTrigger>
        <TooltipPortal>
          <TooltipContent side="right">
            <p>{title}</p>
          </TooltipContent>
        </TooltipPortal>
      </Tooltip>
    );
  }

  return content;
}
