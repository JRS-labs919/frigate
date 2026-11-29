import { useTheme } from "next-themes";
import { Toaster as Sonner } from "sonner";

type ToasterProps = React.ComponentProps<typeof Sonner>;

const Toaster = ({ ...props }: ToasterProps) => {
  const { theme = "system" } = useTheme();

  return (
    <Sonner
      theme={theme as ToasterProps["theme"]}
      className="toaster group"
      // HUD toast (B27): raised panel, strong line, status stripe and status
      // colored title; error toasts also get a red line
      style={
        {
          "--normal-bg": "var(--color-surface-raised)",
          "--normal-border": "var(--color-border-strong)",
          "--normal-text": "var(--color-text)",
          "--success-bg": "var(--color-surface-raised)",
          "--success-border": "var(--color-border-strong)",
          "--success-text": "var(--color-text)",
          "--warning-bg": "var(--color-surface-raised)",
          "--warning-border": "var(--color-border-strong)",
          "--warning-text": "var(--color-text)",
          "--error-bg": "var(--color-surface-raised)",
          "--error-border": "var(--color-danger)",
          "--error-text": "var(--color-text)",
          "--info-bg": "var(--color-surface-raised)",
          "--info-border": "var(--color-border-strong)",
          "--info-text": "var(--color-text)",
          "--border-radius": "var(--radius-sm)",
        } as React.CSSProperties
      }
      toastOptions={{
        classNames: {
          toast:
            "group toast hud-toast !pr-9 !shadow-[inset_3px_0_0_var(--st),0_8px_16px_var(--color-shadow)]",
          title: "font-semibold",
          description: "group-[.toast]:text-muted-foreground",
          actionButton:
            "group-[.toast]:bg-selected group-[.toast]:text-selected-foreground",
          cancelButton:
            "group-[.toast]:bg-muted group-[.toast]:text-muted-foreground",
          // close control inside the top-right corner, visible in both themes
          closeButton:
            "!left-auto !right-1 !top-1 !size-6 !translate-x-0 !translate-y-0 !rounded-sm !border-0 !bg-transparent !text-muted-foreground hover:!bg-foreground/10 hover:!text-foreground [&_svg]:!size-3.5",
        },
      }}
      {...props}
    />
  );
};

export { Toaster };
