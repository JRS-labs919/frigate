import Logo from "../Logo";
import NavItem from "./NavItem";
import { CameraGroupSelector } from "../filter/CameraGroupSelector";
import { Link, useMatch } from "react-router-dom";
import GeneralSettings from "../menu/GeneralSettings";
import AccountSettings from "../menu/AccountSettings";
import useNavigation from "@/hooks/use-navigation";
import { baseUrl } from "@/api/baseUrl";
import { useMemo } from "react";
import { useTranslation } from "react-i18next";

function Sidebar() {
  const basePath = useMemo(() => new URL(baseUrl).pathname, []);

  const isRootMatch = useMatch("/");
  const isBasePathMatch = useMatch(basePath);

  const navbarLinks = useNavigation();
  const { t } = useTranslation(["common"]);

  return (
    <aside className="hud-rail absolute inset-y-0 left-0 z-10 flex w-[72px] flex-col items-center overflow-hidden">
      <span tabIndex={0} className="sr-only" />
      <Link
        to="/"
        aria-label={t("hud.home")}
        className="hf hf--br hud-rail__logo"
      >
        <span className="hud-rail__logo-tag" aria-hidden="true" />
        <Logo className="size-8" />
      </Link>
      <svg
        className="hud-trace hud-rail__trace"
        viewBox="0 0 72 22"
        aria-hidden="true"
      >
        <path d="M44 0 V8 L52 16 H62" />
        <rect className="cap" x="60" y="14" width="4" height="4" />
      </svg>
      {/* the item list scrolls if it has to; the bottom group stays pinned (Q01) */}
      <div className="scrollbar-container scrollbar-hidden flex min-h-0 w-full flex-1 flex-col items-center overflow-y-auto overflow-x-hidden pt-1">
        <nav
          aria-label={t("hud.mainNavigation")}
          className="flex w-full flex-col items-center gap-1"
        >
          {navbarLinks.map((item) => {
            const showCameraGroups =
              (isRootMatch || isBasePathMatch) && item.id === 1;

            return (
              <div key={item.id} className="flex flex-col items-center">
                <NavItem item={item} Icon={item.icon} />
                {showCameraGroups && (
                  <>
                    <div className="hud-rail__divider" aria-hidden="true" />
                    <CameraGroupSelector />
                    <div className="hud-rail__divider" aria-hidden="true" />
                  </>
                )}
              </div>
            );
          })}
        </nav>
      </div>
      <div className="mb-8 flex shrink-0 flex-col items-center gap-1 border-t border-border pb-2 pt-2">
        <GeneralSettings />
        <AccountSettings />
      </div>
    </aside>
  );
}

export default Sidebar;
