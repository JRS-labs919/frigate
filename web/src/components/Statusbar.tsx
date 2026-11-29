import { useEmbeddingsReindexProgress } from "@/api/ws";
import {
  StatusBarMessagesContext,
  StatusMessage,
} from "@/context/statusbar-provider";
import useStats, { useAutoFrigateStats } from "@/hooks/use-stats";
import { cn } from "@/lib/utils";
import type { ProfilesApiResponse } from "@/types/profile";
import { getProfileColor } from "@/utils/profileColors";
import { useIsAdmin } from "@/hooks/use-is-admin";
import { Fragment, useContext, useEffect, useMemo, useState } from "react";
import { FrigateConfig } from "@/types/frigateConfig";
import { use24HourTime } from "@/hooks/use-date-utils";
import { useTranslation } from "react-i18next";
import useSWR from "swr";

import { FaCheck } from "react-icons/fa";
import { IoIosWarning } from "react-icons/io";
import { Link } from "react-router-dom";

export default function Statusbar() {
  const { t } = useTranslation(["views/system"]);
  const isAdmin = useIsAdmin();

  const { messages, addMessage, clearMessages } = useContext(
    StatusBarMessagesContext,
  )!;

  const stats = useAutoFrigateStats();

  const cpuPercent = useMemo(() => {
    const systemCpu = stats?.cpu_usages["frigate.full_system"]?.cpu;

    if (!systemCpu || systemCpu == "0.0") {
      return null;
    }

    return parseInt(systemCpu);
  }, [stats]);

  const { potentialProblems } = useStats(stats);

  useEffect(() => {
    clearMessages("stats");
    potentialProblems.forEach((problem) => {
      addMessage(
        "stats",
        problem.text,
        problem.color,
        undefined,
        problem.relevantLink,
      );
    });
  }, [potentialProblems, addMessage, clearMessages]);

  const { data: profilesData } = useSWR<ProfilesApiResponse>("profiles");

  const activeProfile = useMemo(() => {
    if (!profilesData?.active_profile || !profilesData.profiles) return null;
    const info = profilesData.profiles.find(
      (p) => p.name === profilesData.active_profile,
    );
    const allNames = profilesData.profiles.map((p) => p.name).sort();
    return {
      name: profilesData.active_profile,
      friendlyName: info?.friendly_name ?? profilesData.active_profile,
      color: getProfileColor(profilesData.active_profile, allNames),
    };
  }, [profilesData]);

  const { payload: reindexState } = useEmbeddingsReindexProgress();

  useEffect(() => {
    if (reindexState) {
      clearMessages("embeddings-reindex");

      if (reindexState.status === "indexing") {
        addMessage(
          "embeddings-reindex",
          t("stats.reindexingEmbeddings", {
            processed: Math.floor(
              (reindexState.processed_objects / reindexState.total_objects) *
                100,
            ),
          }),
        );
      } else if (reindexState.status === "failed") {
        addMessage("embeddings-reindex", t("stats.reindexEmbeddingsFailed"));
      }
    }
  }, [reindexState, addMessage, clearMessages, t]);

  const readoutLevel = (value: number) =>
    value < 50 ? "" : value < 80 ? "hud-readout--warn" : "hud-readout--error";

  return (
    <footer
      aria-label={t("hud.statusStrip", { ns: "common" })}
      className="hud-status absolute bottom-0 left-0 right-0 z-10 w-full justify-between"
    >
      <div className="flex h-full min-w-0 shrink items-center gap-3 overflow-hidden">
        {cpuPercent && (
          <Link
            to="/system#general"
            className={cn("hud-readout", readoutLevel(cpuPercent))}
          >
            <span className="hud-mk" aria-hidden="true" />
            <span className="hud-readout__k">CPU</span>
            <span className="hud-readout__v">{cpuPercent}%</span>
          </Link>
        )}
        {Object.entries(stats?.gpu_usages || {}).map(([name, stats]) => {
          if (name == "error-gpu") {
            return;
          }

          let gpuTitle;
          switch (name) {
            case "amd-vaapi":
              gpuTitle = "AMD GPU";
              break;
            case "intel-gpu":
              gpuTitle = "Intel GPU";
              break;
            case "rockchip":
              gpuTitle = "Rockchip GPU";
              break;
            default:
              gpuTitle = name;
              break;
          }

          const gpu = parseInt(stats.gpu);

          if (isNaN(gpu)) {
            return;
          }

          return (
            <Fragment key={name}>
              <span className="hud-status__sep" aria-hidden="true" />
              <Link
                to="/system#general"
                className={cn("hud-readout", readoutLevel(gpu))}
              >
                <span className="hud-mk" aria-hidden="true" />
                <span className="hud-readout__k">{gpuTitle}</span>
                <span className="hud-readout__v">{gpu}%</span>
              </Link>
            </Fragment>
          );
        })}
        {activeProfile && (
          <>
            <span className="hud-status__sep" aria-hidden="true" />
            {isAdmin ? (
              <Link to="/settings?page=profiles" className="hud-readout">
                <span
                  className={cn(
                    "size-2 shrink-0 rounded-full",
                    activeProfile.color.dot,
                  )}
                  aria-hidden="true"
                />
                <span className="max-w-[150px] truncate">
                  {activeProfile.friendlyName}
                </span>
              </Link>
            ) : (
              <div className="hud-readout">
                <span
                  className={cn(
                    "size-2 shrink-0 rounded-full",
                    activeProfile.color.dot,
                  )}
                  aria-hidden="true"
                />
                <span className="max-w-[150px] truncate">
                  {activeProfile.friendlyName}
                </span>
              </div>
            )}
          </>
        )}
      </div>
      <div className="flex h-full min-w-0 shrink-0 items-center gap-3">
        <div
          role="status"
          aria-live="polite"
          className="no-scrollbar flex h-full min-w-0 max-w-[50vw] items-center gap-3 overflow-x-auto"
        >
          {Object.entries(messages).length === 0 ? (
            <div className="hud-smsg hud-smsg--ok">
              <FaCheck className="size-3" aria-hidden="true" />
              {t("stats.healthy")}
            </div>
          ) : (
            Object.entries(messages).map(([key, messageArray]) => (
              <div key={key} className="flex h-full items-center gap-3">
                {messageArray.map(({ text, color, link }: StatusMessage) => {
                  const message = (
                    <>
                      <IoIosWarning
                        className={`size-4 ${color || "text-danger"}`}
                        aria-hidden="true"
                      />
                      <span className={color || "text-danger"}>{text}</span>
                    </>
                  );

                  if (link) {
                    return (
                      <Link
                        key={text}
                        to={link}
                        className="hud-smsg whitespace-nowrap"
                      >
                        {message}
                      </Link>
                    );
                  } else {
                    return (
                      <div key={text} className="hud-smsg whitespace-nowrap">
                        {message}
                      </div>
                    );
                  }
                })}
              </div>
            ))
          )}
        </div>
        <StatusClock />
      </div>
    </footer>
  );
}

// HUD status strip clock (B12 to B13 area): time in mono semibold, date muted,
// following the configured timezone and 12/24 hour preference
function StatusClock() {
  const { t, i18n } = useTranslation(["common"]);
  const { data: config } = useSWR<FrigateConfig>("config", {
    revalidateOnFocus: false,
  });
  const is24Hour = use24HourTime(config);
  const [now, setNow] = useState(() => new Date());

  useEffect(() => {
    const id = window.setInterval(() => setNow(new Date()), 1000);
    return () => window.clearInterval(id);
  }, []);

  const timezone = config?.ui?.timezone || undefined;

  const { time, date } = useMemo(() => {
    const locale = i18n.language || undefined;
    try {
      return {
        time: new Intl.DateTimeFormat(locale, {
          hour: "2-digit",
          minute: "2-digit",
          second: "2-digit",
          hour12: !is24Hour,
          timeZone: timezone,
        }).format(now),
        date: new Intl.DateTimeFormat(locale, {
          weekday: "short",
          day: "numeric",
          month: "short",
          timeZone: timezone,
        }).format(now),
      };
    } catch {
      return { time: now.toLocaleTimeString(), date: "" };
    }
  }, [now, is24Hour, timezone, i18n.language]);

  return (
    <div
      className="hud-clock shrink-0"
      role="timer"
      aria-label={t("hud.systemTime")}
      aria-live="off"
    >
      <time className="hud-clock__t" dateTime={now.toISOString()}>
        {time}
      </time>
      <span className="hud-clock__d">{date}</span>
    </div>
  );
}
