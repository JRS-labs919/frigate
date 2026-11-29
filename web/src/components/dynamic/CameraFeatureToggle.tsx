import { IconType } from "react-icons";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { isDesktop } from "react-device-detect";
import { cn } from "@/lib/utils";
import ActivityIndicator from "../indicators/activity-indicator";

// HUD icon toggles (B20): chamfered 40 px buttons, on = action fill plus a
// tick under the icon, off = outlined; the overlay variant keeps a dark
// backing so it reads on video. The titles are state-dependent action labels
// ("Disable detect"), so the state is not doubled with aria-pressed; it is
// shown by fill plus tick and exposed as data-active for tests.
const variants = {
  primary: "",
  overlay: "hud-itog--overlay",
};

type CameraFeatureToggleProps = {
  className?: string;
  variant?: "primary" | "overlay";
  isActive: boolean;
  Icon: IconType;
  title: string;
  onClick?: () => void;
  disabled?: boolean;
  loading?: boolean;
};

export default function CameraFeatureToggle({
  className = "",
  variant = "primary",
  isActive,
  Icon,
  title,
  onClick,
  disabled = false,
  loading = false,
}: CameraFeatureToggleProps) {
  const pressed = !disabled && isActive;

  const content = (
    <button
      type="button"
      data-feature-toggle=""
      data-active={pressed ? "true" : "false"}
      aria-label={title}
      disabled={disabled}
      onClick={disabled ? undefined : onClick}
      className={cn(
        "hf hf--2 hud-itog flex size-10 flex-col items-center justify-center",
        variants[variant],
        pressed && "is-on",
        disabled && "is-disabled",
        "focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-hud-focus",
        className,
      )}
    >
      {loading ? (
        <ActivityIndicator className="size-5" />
      ) : (
        <Icon className="size-5" aria-hidden="true" />
      )}
      <span className="hud-itog__tick" aria-hidden="true" />
    </button>
  );

  if (isDesktop) {
    return (
      <Tooltip>
        <TooltipTrigger asChild>
          {disabled ? <span className="inline-flex">{content}</span> : content}
        </TooltipTrigger>
        <TooltipContent side="bottom">
          <p>{title}</p>
        </TooltipContent>
      </Tooltip>
    );
  }

  return content;
}
