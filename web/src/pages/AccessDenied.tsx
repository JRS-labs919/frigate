import Heading from "@/components/ui/heading";
import { HudEmptyIcon } from "@/components/hud/HudDecor";
import { useEffect } from "react";
import { useTranslation } from "react-i18next";
import { FaExclamationTriangle } from "react-icons/fa";

export default function AccessDenied() {
  const { t } = useTranslation(["common"]);
  useEffect(() => {
    document.title = t("accessDenied.documentTitle");
  }, [t]);

  return (
    <div className="relative isolate flex min-h-full flex-col items-center justify-center gap-3 overflow-hidden text-center">
      <HudEmptyIcon>
        <FaExclamationTriangle className="size-8 text-hud-warning" />
      </HudEmptyIcon>
      <Heading as="h2" className="hud-empty__title">
        {t("accessDenied.title")}
      </Heading>
      <p className="text-muted-foreground">{t("accessDenied.desc")}</p>
    </div>
  );
}
