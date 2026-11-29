import { baseUrl } from "@/api/baseUrl";
import { EmptyCard } from "@/components/card/EmptyCard";
import { HudSectionHeader } from "@/components/hud/HudSectionHeader";
import ActivityIndicator from "@/components/indicators/activity-indicator";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button, buttonVariants } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogTitle,
} from "@/components/ui/dialog";
import Heading from "@/components/ui/heading";
import { useDateLocale } from "@/hooks/use-date-locale";
import { useTimezone } from "@/hooks/use-date-utils";
import { FrigateConfig } from "@/types/frigateConfig";
import { TrackingClip } from "@/types/trackingClip";
import {
  formatSecondsToDuration,
  formatUnixTimestampToDateTime,
} from "@/utils/dateUtil";
import axios from "axios";
import { useCallback, useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { LuClapperboard, LuDownload, LuTrash2 } from "react-icons/lu";
import { toast } from "sonner";
import useSWR from "swr";

/** Clip length as minutes and seconds, for example 1:07. */
function clockDuration(seconds: number) {
  const total = Math.round(seconds);
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

function clipUrl(clip: TrackingClip, file = clip.file) {
  return `${baseUrl}api/tracking_clips/${clip.day}/${encodeURIComponent(file)}`;
}

export default function TrackingClips() {
  const { t } = useTranslation(["views/trackingClips"]);
  const { data: config } = useSWR<FrigateConfig>("config", {
    revalidateOnFocus: false,
  });
  const { data: clips, mutate } = useSWR<TrackingClip[]>("tracking_clips", {
    refreshInterval: 30000,
  });
  const locale = useDateLocale();
  const timezone = useTimezone(config);

  useEffect(() => {
    document.title = t("documentTitle");
  }, [t]);

  const [selected, setSelected] = useState<TrackingClip>();
  const [toDelete, setToDelete] = useState<TrackingClip>();

  const formatTime = useCallback(
    (clip: TrackingClip, withDate = false) => {
      if (clip.start_time == null) {
        return clip.day;
      }

      return formatUnixTimestampToDateTime(clip.start_time, {
        timezone,
        locale,
        date_style: withDate ? "medium" : undefined,
        time_style: "medium",
        time_format: config?.ui.time_format,
      });
    },
    [config?.ui.time_format, locale, timezone],
  );

  const cameraName = useCallback(
    (clip: TrackingClip) => {
      if (!clip.camera) {
        return t("unknownCamera");
      }

      return (
        config?.cameras[clip.camera]?.friendly_name ??
        clip.camera.replaceAll("_", " ")
      );
    },
    [config, t],
  );

  const subjectName = useCallback(
    (clip: TrackingClip) =>
      clip.subject ? clip.subject.replaceAll("_", " ") : t("unknownSubject"),
    [t],
  );

  // newest day first; the api already sorts clips newest first
  const days = useMemo(() => {
    const grouped: { day: string; clips: TrackingClip[] }[] = [];

    clips?.forEach((clip) => {
      const group = grouped.find((entry) => entry.day == clip.day);

      if (group) {
        group.clips.push(clip);
      } else {
        grouped.push({ day: clip.day, clips: [clip] });
      }
    });

    return grouped.sort((a, b) => b.day.localeCompare(a.day));
  }, [clips]);

  const onDelete = useCallback(() => {
    if (!toDelete) {
      return;
    }

    axios
      .delete(`tracking_clips/${toDelete.day}/${toDelete.file}`)
      .then(() => {
        toast.success(t("delete.success"), { position: "top-center" });
        setSelected(undefined);
        mutate();
      })
      .catch((error) => {
        const errorMessage =
          error.response?.data?.message ||
          error.response?.data?.detail ||
          "Unknown error";
        toast.error(t("delete.error", { errorMessage }), {
          position: "top-center",
        });
      })
      .finally(() => setToDelete(undefined));
  }, [mutate, t, toDelete]);

  if (!clips) {
    return (
      <ActivityIndicator className="absolute left-1/2 top-1/2 -translate-x-1/2 -translate-y-1/2" />
    );
  }

  return (
    <div className="flex size-full flex-col gap-3 overflow-hidden p-2">
      <div className="flex flex-col gap-1 px-1 pt-1">
        <Heading as="h3" className="my-0 font-display">
          {t("title")}
        </Heading>
        <p className="max-w-3xl text-sm text-muted-foreground">
          {t("description")}
        </p>
      </div>

      {clips.length == 0 ? (
        <div className="flex flex-1 items-center justify-center">
          <EmptyCard
            icon={<LuClapperboard className="size-8" />}
            title={t("empty.title")}
            description={t("empty.description")}
          />
        </div>
      ) : (
        <div className="scrollbar-container flex-1 overflow-y-auto px-1 pb-4">
          {days.map(({ day, clips: dayClips }) => (
            <section key={day} className="mb-6" aria-label={day}>
              <HudSectionHeader
                label={day}
                meta={t("clipCount", { count: dayClips.length })}
              />
              <ul className="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3 2xl:grid-cols-4 3xl:grid-cols-5">
                {dayClips.map((clip) => (
                  <li key={`${clip.day}/${clip.file}`}>
                    <ClipCard
                      clip={clip}
                      camera={cameraName(clip)}
                      subject={subjectName(clip)}
                      time={formatTime(clip)}
                      label={t("openClip", {
                        subject: subjectName(clip),
                        camera: cameraName(clip),
                        time: formatTime(clip),
                      })}
                      onOpen={() => setSelected(clip)}
                    />
                  </li>
                ))}
              </ul>
            </section>
          ))}
        </div>
      )}

      <Dialog
        open={selected != undefined}
        onOpenChange={(open) => !open && setSelected(undefined)}
      >
        <DialogContent className="max-w-4xl">
          {selected && (
            <>
              <DialogTitle className="capitalize">
                {subjectName(selected)}
              </DialogTitle>
              <DialogDescription>
                {cameraName(selected)} · {formatTime(selected, true)}
              </DialogDescription>
              <ClipPlayer clip={selected} />
              <DialogFooter className="items-center gap-3 sm:justify-between">
                <div className="flex gap-4 font-mono text-xs text-muted-foreground">
                  {selected.duration != null && (
                    <span>
                      {t("player.duration")}{" "}
                      <span className="text-foreground">
                        {formatSecondsToDuration(Math.round(selected.duration))}
                      </span>
                    </span>
                  )}
                  <span>
                    {t("player.size")}{" "}
                    <span className="text-foreground">
                      {t("player.megabytes", {
                        size: (selected.size / 1048576).toFixed(1),
                      })}
                    </span>
                  </span>
                </div>
                <div className="flex gap-2">
                  <a
                    className={buttonVariants({ variant: "default" })}
                    href={`${clipUrl(selected)}?download=true`}
                    download
                  >
                    <LuDownload className="mr-2 size-4" aria-hidden="true" />
                    {t("button.download")}
                  </a>
                  <Button
                    variant="destructive"
                    onClick={() => setToDelete(selected)}
                  >
                    <LuTrash2 className="mr-2 size-4" aria-hidden="true" />
                    {t("button.delete")}
                  </Button>
                </div>
              </DialogFooter>
            </>
          )}
        </DialogContent>
      </Dialog>

      <AlertDialog
        open={toDelete != undefined}
        onOpenChange={(open) => !open && setToDelete(undefined)}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("delete.title")}</AlertDialogTitle>
          </AlertDialogHeader>
          <AlertDialogDescription>
            {toDelete &&
              t("delete.description", {
                subject: subjectName(toDelete),
                time: formatTime(toDelete, true),
              })}
          </AlertDialogDescription>
          <AlertDialogFooter>
            <AlertDialogCancel>
              {t("button.cancel", { ns: "common" })}
            </AlertDialogCancel>
            <AlertDialogAction
              className={buttonVariants({ variant: "destructive" })}
              onClick={onDelete}
            >
              {t("delete.confirm")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}

type ClipCardProps = {
  clip: TrackingClip;
  camera: string;
  subject: string;
  time: string;
  label: string;
  onOpen: () => void;
};

function ClipCard({
  clip,
  camera,
  subject,
  time,
  label,
  onOpen,
}: ClipCardProps) {
  const thumbnail = clip.file.replace(/\.mp4$/, ".jpg");

  return (
    <button
      type="button"
      className="hf hud-tile group relative block aspect-video w-full cursor-pointer overflow-hidden bg-black text-left"
      aria-label={label}
      onClick={onOpen}
    >
      {clip.thumbnail ? (
        <img
          className="size-full object-cover"
          src={clipUrl(clip, thumbnail)}
          alt=""
          loading="lazy"
        />
      ) : (
        <span className="flex size-full items-center justify-center text-muted-foreground">
          <LuClapperboard className="size-8" aria-hidden="true" />
        </span>
      )}
      <span className="hud-brackets" aria-hidden="true" />
      <span className="absolute left-2 top-2 z-10 flex max-w-[calc(100%-1rem)]">
        <span className="hud-lbar">
          <span className="hud-mk hud-mk--live" aria-hidden="true" />
          <span className="hud-lbar__text truncate">{subject}</span>
        </span>
      </span>
      <span className="absolute inset-x-0 bottom-0 z-10 flex items-end justify-between gap-3 bg-gradient-to-t from-black/80 to-transparent p-2 pt-6 font-mono text-xs text-white">
        <span className="min-w-0 flex-1 truncate capitalize">{camera}</span>
        <span className="shrink-0">{time}</span>
        {clip.duration != null && (
          <span className="shrink-0 text-white/70">
            {clockDuration(clip.duration)}
          </span>
        )}
      </span>
    </button>
  );
}

function ClipPlayer({ clip }: { clip: TrackingClip }) {
  const { t } = useTranslation(["views/trackingClips"]);
  const [failed, setFailed] = useState(false);

  useEffect(() => setFailed(false), [clip]);

  if (failed) {
    return (
      <div
        role="alert"
        className="flex aspect-video w-full items-center justify-center border border-hud-border-strong bg-background p-6 text-center text-sm text-muted-foreground"
      >
        {t("player.unsupported")}
      </div>
    );
  }

  return (
    <video
      key={`${clip.day}/${clip.file}`}
      className="aspect-video w-full bg-black"
      src={clipUrl(clip)}
      controls
      autoPlay
      playsInline
      onError={() => setFailed(true)}
      // a browser without an H.265 decoder plays the audio over a black
      // frame and reports no error, so check that a picture was decoded
      onLoadedMetadata={(event) => {
        if (event.currentTarget.videoWidth == 0) {
          event.currentTarget.pause();
          setFailed(true);
        }
      }}
    />
  );
}
