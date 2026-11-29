import { useTheme } from "@/context/theme-provider";
import { useEffect, useState } from "react";

export type HudColors = {
  action: string;
  link: string;
  accent: string;
  warning: string;
  danger: string;
  success: string;
  text: string;
  muted: string;
  border: string;
  borderStrong: string;
  surface: string;
};

const VARS: Record<keyof HudColors, string> = {
  action: "--color-action",
  link: "--color-link",
  accent: "--color-accent",
  warning: "--color-warning",
  danger: "--color-danger",
  success: "--color-success",
  text: "--color-text",
  muted: "--color-text-muted",
  border: "--color-border",
  borderStrong: "--color-border-strong",
  surface: "--color-surface",
};

/**
 * Resolved HUD token colors for libraries that need literal color strings
 * (ApexCharts). Recomputed when the theme or color scheme changes; the
 * values come from themes/hud-tokens.css, never from literals in code.
 */
function readColors(): HudColors {
  const style = getComputedStyle(document.documentElement);
  const out = {} as HudColors;
  (Object.keys(VARS) as (keyof HudColors)[]).forEach((key) => {
    out[key] = style.getPropertyValue(VARS[key]).trim();
  });
  return out;
}

export function useHudColors(): HudColors {
  const { theme, systemTheme, colorScheme } = useTheme();
  const [colors, setColors] = useState<HudColors>(readColors);

  useEffect(() => {
    // the theme provider updates the root attributes in its own effect, which
    // runs after this one, so read the variables on the next frame
    const id = window.requestAnimationFrame(() => setColors(readColors()));
    return () => window.cancelAnimationFrame(id);
  }, [theme, systemTheme, colorScheme]);

  return colors;
}
