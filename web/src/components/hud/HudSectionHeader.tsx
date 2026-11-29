import { cn } from "@/lib/utils";
import { ReactNode } from "react";

type HudSectionHeaderProps = {
  /** visible section label, upper case through CSS (the string is unchanged) */
  label: ReactNode;
  /** optional index code shown before the label, for example "01" */
  code?: string;
  /** optional mono count or meta shown after the label */
  meta?: ReactNode;
  /** optional controls at the end of the row */
  actions?: ReactNode;
  as?: "h2" | "h3" | "h4" | "div";
  /** page variant: display face for the label */
  page?: boolean;
  className?: string;
};

/**
 * HUD section header (library `.sh`, direction motif 6): index code, mono caps
 * label, a hairline with an end cap and a short solid end block. The rule and
 * end block are decorative.
 */
export function HudSectionHeader({
  label,
  code,
  meta,
  actions,
  as: Heading = "h3",
  page = false,
  className,
}: HudSectionHeaderProps) {
  return (
    <div className={cn("hud-sh", page && "hud-sh--page", className)}>
      {code && (
        <span className="hud-sh__code" aria-hidden="true">
          {code}
        </span>
      )}
      <Heading className="hud-sh__label">{label}</Heading>
      {meta && (
        <span className="shrink-0 font-mono text-xs text-muted-foreground">
          {meta}
        </span>
      )}
      <span className="hud-sh__rule" aria-hidden="true" />
      <span className="hud-sh__end" aria-hidden="true" />
      {actions && <div className="hud-sh__actions">{actions}</div>}
    </div>
  );
}
