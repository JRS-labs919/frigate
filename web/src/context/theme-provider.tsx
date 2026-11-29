import { createContext, useContext, useEffect, useMemo, useState } from "react";

type Theme = "dark" | "light" | "system";
type ActiveTheme = Exclude<Theme, "system">;
type ColorScheme =
  | "theme-blue"
  | "theme-green"
  | "theme-nord"
  | "theme-red"
  | "theme-high-contrast"
  | "theme-default";

// eslint-disable-next-line react-refresh/only-export-components
export const colorSchemes: ColorScheme[] = [
  "theme-blue",
  "theme-green",
  "theme-nord",
  "theme-red",
  "theme-high-contrast",
  "theme-default",
];

// Helper function to generate friendly color scheme names
// eslint-disable-next-line react-refresh/only-export-components
export const friendlyColorSchemeName = (className: string): string => {
  const words = className.split("-").slice(1); // Exclude the first word (e.g., 'theme')
  return "menu.theme." + words.join("");
};

type ThemeProviderProps = {
  children: React.ReactNode;
  defaultTheme?: Theme;
  defaultColorScheme?: ColorScheme;
  storageKey?: string;
  /** Older storage key whose color scheme is carried over once. Its theme is
   * ignored so the new default theme applies to existing browsers. */
  legacyStorageKey?: string;
};

type ThemeProviderState = {
  theme: Theme;
  systemTheme?: Theme;
  colorScheme: ColorScheme;
  setTheme: (theme: Theme) => void;
  setColorScheme: (colorScheme: ColorScheme) => void;
};

const initialState: ThemeProviderState = {
  theme: "dark",
  systemTheme: undefined,
  colorScheme: "theme-default",
  setTheme: () => null,
  setColorScheme: () => null,
};

const ThemeProviderContext = createContext<ThemeProviderState>(initialState);

function updateThemeMetaTags(theme: ActiveTheme): void {
  const isDark = theme === "dark";
  const metaDefinitions = [
    // bg-alt of the HUD tokens, the color of the rail and status strip
    { name: "theme-color", content: isDark ? "#090D17" : "#E9ECF6" },
    {
      name: "apple-mobile-web-app-status-bar-style",
      content: isDark ? "black" : "default",
    },
  ];

  for (const { name, content } of metaDefinitions) {
    const tags = document.head.querySelectorAll<HTMLMetaElement>(
      `meta[name="${name}"]`,
    );
    const matchingTags =
      tags.length > 0
        ? Array.from(tags)
        : [document.head.appendChild(document.createElement("meta"))];

    for (const tag of matchingTags) {
      tag.name = name;
      tag.content = content;
    }
  }
}

export function ThemeProvider({
  children,
  defaultTheme = "light",
  defaultColorScheme = "theme-default",
  storageKey = "frigate-ui-theme-v3",
  legacyStorageKey,
  ...props
}: ThemeProviderProps) {
  const [theme, setTheme] = useState<Theme>(() => {
    try {
      const storedData = JSON.parse(localStorage.getItem(storageKey) || "{}");
      return storedData.theme || defaultTheme;
    } catch (error) {
      // eslint-disable-next-line no-console
      console.error("Error parsing theme data from storage:", error);
      return defaultTheme;
    }
  });

  const [colorScheme, setColorScheme] = useState<ColorScheme>(() => {
    try {
      const stored = localStorage.getItem(storageKey);
      const legacy =
        stored === null && legacyStorageKey
          ? localStorage.getItem(legacyStorageKey)
          : null;
      const storedData = JSON.parse(stored || legacy || "{}");
      return storedData.colorScheme === "default"
        ? defaultColorScheme
        : storedData.colorScheme || defaultColorScheme;
    } catch (error) {
      // eslint-disable-next-line no-console
      console.error("Error parsing color scheme data from storage:", error);
      return defaultColorScheme;
    }
  });

  const [systemPrefersDark, setSystemPrefersDark] = useState(
    () => window.matchMedia("(prefers-color-scheme: dark)").matches,
  );

  useEffect(() => {
    const mediaQuery = window.matchMedia("(prefers-color-scheme: dark)");
    const handleChange = () => setSystemPrefersDark(mediaQuery.matches);
    mediaQuery.addEventListener("change", handleChange);
    return () => mediaQuery.removeEventListener("change", handleChange);
  }, []);

  const systemTheme = useMemo<ActiveTheme | undefined>(() => {
    if (theme !== "system") return undefined;
    return systemPrefersDark ? "dark" : "light";
  }, [theme, systemPrefersDark]);

  useEffect(() => {
    //localStorage.removeItem(storageKey);
    //console.log(localStorage.getItem(storageKey));
    const root = window.document.documentElement;

    root.classList.remove("light", "dark", "system", ...colorSchemes);

    root.classList.add(theme, colorScheme);

    const activeTheme: ActiveTheme =
      systemTheme ?? (theme === "system" ? "light" : theme);

    updateThemeMetaTags(activeTheme);

    // the HUD tokens (themes/hud-tokens.css) key their dark values on
    // data-theme, so mirror the active theme there as well
    root.dataset.theme = activeTheme;

    if (systemTheme) {
      root.classList.add(systemTheme);
      return;
    }

    root.classList.add(theme);
  }, [theme, colorScheme, systemTheme]);

  const value = {
    theme,
    systemTheme,
    colorScheme,
    setTheme: (theme: Theme) => {
      localStorage.setItem(storageKey, JSON.stringify({ theme, colorScheme }));
      setTheme(theme);
    },
    setColorScheme: (colorScheme: ColorScheme) => {
      localStorage.setItem(storageKey, JSON.stringify({ theme, colorScheme }));
      setColorScheme(colorScheme);
    },
  };

  return (
    <ThemeProviderContext {...props} value={value}>
      {children}
    </ThemeProviderContext>
  );
}

// eslint-disable-next-line react-refresh/only-export-components
export const useTheme = () => {
  const context = useContext(ThemeProviderContext);

  if (context === undefined)
    throw new Error("useTheme must be used within a ThemeProvider");

  return context;
};
