import { UserAuthForm } from "@/components/auth/AuthForm";
import Logo from "@/components/Logo";
import { HudCircuit, HudOrbit } from "@/components/hud/HudDecor";
import { ThemeProvider } from "@/context/theme-provider";
import "@/utils/i18n";
import { LanguageProvider } from "@/context/language-provider";
import { useTranslation } from "react-i18next";

// HUD login screen (S13, B28): orbit linework, circuit traces and blue frame
// blocks around a chamfered panel; all decoration is aria-hidden
function LoginScreen() {
  const { t } = useTranslation(["common", "components/auth"]);

  return (
    <main className="hud-login flex h-dvh w-full items-center justify-center overflow-y-auto p-4">
      <HudOrbit className="hud-login__orbit" />
      <HudCircuit className="hud-login__circuit hidden md:block" />
      <div
        className="hud-login__frame hud-login__frame--tl hidden md:block"
        aria-hidden="true"
      />
      <div
        className="hud-login__frame hud-login__frame--br hidden md:block"
        aria-hidden="true"
      />
      <div className="hf hud-login__panel flex w-full max-w-[400px] flex-col gap-5 p-6 md:p-8">
        <span className="hud-plus hud-plus--tr" aria-hidden="true" />
        <span className="hud-plus hud-plus--br" aria-hidden="true" />
        <span className="hud-plus hud-plus--bl" aria-hidden="true" />
        <div className="flex items-center gap-3">
          <div className="hf hud-login__mark" aria-hidden="true">
            <Logo className="size-7" />
          </div>
          <div className="min-w-0">
            <h1 className="hud-login__name">{t("hud.productName")}</h1>
            <p className="mt-1 font-mono text-[11px] uppercase tracking-[0.14em] text-muted-foreground">
              {t("hud.productTagline")}
            </p>
          </div>
        </div>
        <div className="hud-sh" aria-hidden="true">
          <span className="hud-sh__code">01</span>
          <span className="hud-sh__label">
            {t("form.login", { ns: "components/auth" })}
          </span>
          <span className="hud-sh__rule" />
          <span className="hud-sh__end" />
        </div>
        <UserAuthForm />
      </div>
    </main>
  );
}

function LoginPage() {
  return (
    <ThemeProvider
      defaultTheme="dark"
      storageKey="frigate-ui-theme-v2"
      legacyStorageKey="frigate-ui-theme"
    >
      <LanguageProvider>
        <LoginScreen />
      </LanguageProvider>
    </ThemeProvider>
  );
}

export default LoginPage;
