"""Save a video clip of each autotracking session."""

import datetime
import json
import logging
import os
import re
import shutil
import subprocess as sp
import sys
import threading
import time

from frigate.const import TRACKING_CLIPS_DIR

logger = logging.getLogger(__name__)

# a clip smaller than this never received a keyframe and is not worth keeping
MIN_CLIP_BYTES = 50_000
STOP_TIMEOUT_SECONDS = 8
FINALIZE_TIMEOUT_SECONDS = 120
RENDER_TIMEOUT_SECONDS = 1200
# files that belong to a clip: the video, its thumbnail, its details and the
# recordings a follow clip was cut from
CLIP_SUFFIXES = (".mp4", ".jpg", ".json", ".part", ".mkv")
# Follow clips are rendered one at a time, for every camera together, with a
# pause after each one so the computer is never asked for two in a row
# without a rest. "ready_at" is when the next render may start.
RENDER_LOCK = threading.Lock()
RENDER_QUEUE = {"ready_at": 0.0}
# Now and then the first video frame of an RTSP stream arrives stamped 0
# instead of the time of day, which puts the picture and the sound of a
# recording decades apart. This gives the first frame the time just before
# the second one.
FIRST_FRAME_TIME_FIX = (
    "setts=pts=if(eq(N\\,0)\\,NEXT_PTS-0.04/TB\\,PTS)"
    ":dts=if(eq(N\\,0)\\,NEXT_DTS-0.04/TB\\,DTS)"
)


def clip_command(
    ffmpeg_path: str, source: str, output: str, max_seconds: int, audio: bool
) -> list[str]:
    """Build the ffmpeg command that copies a stream into a clip file.

    The stream is copied without re-encoding, so the clip keeps the camera's
    full quality. Fragmented mp4 keeps the file playable if ffmpeg is killed.
    """
    command = [
        ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-rtsp_transport",
        "tcp",
        "-i",
        source,
        "-map",
        "0:v:0",
    ]

    if audio:
        command += ["-map", "0:a:0?", "-c:a", "copy"]

    command += [
        "-c:v",
        "copy",
        "-t",
        str(max_seconds),
        "-movflags",
        "+frag_keyframe+empty_moov+default_base_moof",
        "-f",
        "mp4",
        output,
    ]
    return command


def recording_command(
    ffmpeg_path: str, source: str, output: str, max_seconds: int, audio: bool
) -> list[str]:
    """Build the ffmpeg command that records a stream for a follow clip.

    Frames keep the time of day they arrived at, so recordings of two lenses
    made side by side can be lined up afterwards.
    """
    command = [
        ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        # never stop to ask about a file left behind by an earlier run
        "-y",
        "-use_wallclock_as_timestamps",
        "1",
        "-rtsp_transport",
        "tcp",
        # with clock timestamps the length limit only works on the input side
        "-t",
        str(max_seconds),
        "-i",
        source,
        "-map",
        "0:v:0",
    ]

    if audio:
        command += ["-map", "0:a:0?", "-c:a", "copy"]

    return command + [
        "-c:v",
        "copy",
        "-bsf:v",
        FIRST_FRAME_TIME_FIX,
        "-copyts",
        "-f",
        "matroska",
        output,
    ]


def clip_file_name(started: datetime.datetime, camera: str, subject: str) -> str:
    """File name of a finished clip: time, camera and who or what was tracked."""
    safe_subject = re.sub(r"[^A-Za-z0-9_-]+", "_", subject).strip("_").lower()
    return f"{started.strftime('%H-%M-%S')}_{camera}_{safe_subject or 'object'}.mp4"


def list_clips(root: str, cameras: list[str]) -> list[dict]:
    """Describe every saved clip, newest first.

    Details come from the file written next to each clip, or from the file
    name for clips that have none.
    """
    clips: list[dict] = []

    if not os.path.isdir(root):
        return clips

    for day in os.listdir(root):
        day_dir = os.path.join(root, day)

        if not os.path.isdir(day_dir):
            continue

        for name in os.listdir(day_dir):
            if not name.endswith(".mp4"):
                continue

            path = os.path.join(day_dir, name)
            base = os.path.splitext(name)[0]
            clip: dict = {
                "day": day,
                "file": name,
                "camera": None,
                "subject": None,
                "start_time": None,
                "duration": None,
                "size": os.path.getsize(path),
                "thumbnail": os.path.exists(os.path.join(day_dir, f"{base}.jpg")),
            }

            try:
                with open(os.path.join(day_dir, f"{base}.json")) as details:
                    clip.update(
                        {
                            key: value
                            for key, value in json.load(details).items()
                            if key in ("camera", "subject", "start_time", "duration")
                        }
                    )
            except (OSError, ValueError):
                # no details file: read what the file name holds
                time_part, _, rest = base.partition("_")

                for camera in sorted(cameras, key=len, reverse=True):
                    if rest.startswith(f"{camera}_"):
                        clip["camera"] = camera
                        clip["subject"] = rest[len(camera) + 1 :]
                        break

                try:
                    clip["start_time"] = datetime.datetime.strptime(
                        f"{day} {time_part}", "%Y-%m-%d %H-%M-%S"
                    ).timestamp()
                except ValueError:
                    clip["start_time"] = os.path.getmtime(path)

            clips.append(clip)

    return sorted(clips, key=lambda clip: clip["start_time"] or 0, reverse=True)


def remove_old_clips(root: str, retain_days: float, now: float | None = None) -> int:
    """Delete clips older than retain_days and any day folders left empty.

    Returns:
        The number of clip files deleted.
    """
    if not os.path.isdir(root):
        return 0

    cutoff = (now if now is not None else time.time()) - retain_days * 86400
    removed = 0

    for day in sorted(os.listdir(root)):
        day_dir = os.path.join(root, day)

        if not os.path.isdir(day_dir):
            continue

        for name in os.listdir(day_dir):
            path = os.path.join(day_dir, name)

            if name.endswith(CLIP_SUFFIXES) and os.path.getmtime(path) < cutoff:
                os.remove(path)
                removed += name.endswith(".mp4")

        if not os.listdir(day_dir):
            os.rmdir(day_dir)

    return removed


class TrackingClipRecorder:
    """Record a camera's stream to a clip file while an object is tracked.

    With a follow model the recorder also records the tracked (wide) camera
    and, when the session ends, cuts a close-up that follows the person from
    both recordings (see frigate.ptz.tracking_render).
    """

    def __init__(
        self,
        ffmpeg_path: str,
        source: str,
        source_camera: str,
        retain_days: float,
        max_seconds: int,
        audio: bool,
        root: str = TRACKING_CLIPS_DIR,
        ffprobe_path: str = "ffprobe",
        follow: dict | None = None,
        wide_source: tuple[str, str] | None = None,
    ) -> None:
        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path = ffprobe_path
        self.source = source
        self.source_camera = source_camera
        self.retain_days = retain_days
        self.max_seconds = max_seconds
        self.audio = audio
        self.root = root
        # render settings of the follow clip, or None for a plain recording
        self.follow = follow
        # (camera, stream) of the wide view, recorded next to the clip camera
        self.wide_source = wide_source if follow is not None else None
        self.processes: list[sp.Popen] = []
        self.started: datetime.datetime | None = None
        self.partial_paths: list[str] = []

    @property
    def recording(self) -> bool:
        return bool(self.processes)

    def _launch(self, source: str, partial: str, audio: bool) -> sp.Popen | None:
        build = recording_command if self.follow is not None else clip_command

        try:
            return sp.Popen(
                build(self.ffmpeg_path, source, partial, self.max_seconds, audio),
                stdin=sp.PIPE,
                stdout=sp.DEVNULL,
                stderr=sp.DEVNULL,
            )
        except OSError:
            logger.exception("Failed to start the tracking clip recording")
            return None

    def start(self) -> None:
        """Start a clip, unless one is already being recorded."""
        if self.processes:
            if self.processes[0].poll() is None:
                return

            # the last clip ran to its maximum length without being closed
            self.stop("object")

        try:
            removed = remove_old_clips(self.root, self.retain_days)
        except OSError:
            logger.exception("Failed to remove old tracking clips")
            removed = 0

        if removed:
            logger.info(f"Removed {removed} tracking clips past their retention")

        self.started = datetime.datetime.now()
        day_dir = os.path.join(self.root, self.started.strftime("%Y-%m-%d"))
        os.makedirs(day_dir, exist_ok=True)
        stamp = self.started.strftime("%H-%M-%S")
        streams = [(self.source_camera, self.source, self.audio)]

        if self.wide_source is not None:
            streams.append((self.wide_source[0], self.wide_source[1], False))

        for camera, source, audio in streams:
            partial = os.path.join(day_dir, f".{stamp}_{camera}.part")
            process = self._launch(source, partial, audio)

            if process is None:
                break

            self.processes.append(process)
            self.partial_paths.append(partial)

        if not self.processes:
            return

        logger.info(f"Recording a tracking clip from {self.source_camera}")

    def stop(self, subject: str, path: list[tuple[float, ...]] | None = None) -> None:
        """Finish the clip in the background and name it after the subject.

        Args:
            subject: Who or what was tracked.
            path: Where the tracked object was in the tracked camera's frame
                during the session, as (time, left, top, right, bottom) with
                the box as fractions of the frame. Tells the follow clip
                renderer where to look.
        """
        if not self.processes or self.started is None:
            return

        processes, started, partials = self.processes, self.started, self.partial_paths
        self.processes = []
        self.started = None
        self.partial_paths = []

        threading.Thread(
            target=self._finish,
            args=(processes, started, partials, subject, path or []),
            daemon=True,
            name="tracking_clip_finish",
        ).start()

    @staticmethod
    def _close(process: sp.Popen) -> None:
        # "q" lets ffmpeg close the file cleanly
        try:
            if process.poll() is None and process.stdin is not None:
                process.stdin.write(b"q")
                process.stdin.flush()
        except OSError:
            logger.debug("Tracking clip ffmpeg had already exited")

        try:
            process.wait(timeout=STOP_TIMEOUT_SECONDS)
        except sp.TimeoutExpired:
            process.terminate()

            try:
                process.wait(timeout=STOP_TIMEOUT_SECONDS)
            except sp.TimeoutExpired:
                process.kill()

    def _finish(
        self,
        processes: list[sp.Popen],
        started: datetime.datetime,
        partials: list[str],
        subject: str,
        path: list[tuple[float, ...]] | None = None,
    ) -> None:
        for process in processes:
            self._close(process)

        partial = partials[0]
        extras = [path for path in partials[1:] if os.path.exists(path)]

        if not os.path.exists(partial):
            logger.warning("Tracking clip was not written")
            self._remove(extras)
            return

        if os.path.getsize(partial) < MIN_CLIP_BYTES:
            logger.warning("Tracking clip was empty and has been discarded")
            self._remove([partial, *extras])
            return

        final = os.path.join(
            os.path.dirname(partial),
            clip_file_name(started, self.source_camera, subject),
        )
        # the path belongs to the tracked camera: the wide recording when there
        # is one, otherwise the clip camera itself
        tracked = extras[0] if extras else partial
        has_path = bool(path) and (bool(extras) or self.wide_source is None)
        summary = self._render_follow(
            [partial, *extras], final, {tracked: path} if has_path else {}
        )

        keep = self.follow is not None and bool(self.follow.get("keep_recordings"))
        remuxed = summary is not None or self._remux(partial, final)

        if not remuxed and not keep:
            # keep the recording as it is, it still plays
            os.replace(partial, final)
        elif not remuxed:
            shutil.copyfile(partial, final)

        if keep:
            base = os.path.splitext(final)[0]

            for index, path in enumerate([partial, *extras]):
                if os.path.exists(path):
                    os.replace(path, f"{base}.{'wide' if index else 'zoom'}.mkv")
        else:
            self._remove([path for path in [partial, *extras] if os.path.exists(path)])

        self._write_details(final, started, subject, summary)
        self._write_thumbnail(final, summary)
        logger.info(f"Saved tracking clip {final}")

    @staticmethod
    def _remove(paths: list[str]) -> None:
        for path in paths:
            try:
                os.remove(path)
            except OSError:
                logger.debug(f"Could not remove {path}")

    def _render_follow(
        self,
        recordings: list[str],
        final: str,
        paths: dict[str, list[tuple[float, ...]] | None] | None = None,
    ) -> dict | None:
        """Cut the follow clip from the session's recordings.

        Returns:
            The renderer's summary, or None when there is no follow clip and
            the plain recording should be kept instead.
        """
        if self.follow is None:
            return None

        job_path = f"{os.path.splitext(final)[0]}.job"
        job = {
            "sources": recordings,
            "output": final,
            "ffmpeg_path": self.ffmpeg_path,
            "ffprobe_path": self.ffprobe_path,
            "model": self.follow["model"],
            "face_model": self.follow.get("face_model"),
            "lens_ratio": self.follow.get("lens_ratio"),
            "paths": paths or {},
            "settings": self.follow.get("settings", {}),
        }

        with open(job_path, "w") as job_file:
            json.dump(job, job_file)

        # a second render waits here, so the CPU is never asked for two at once
        with RENDER_LOCK:
            rest = RENDER_QUEUE["ready_at"] - time.monotonic()

            if rest > 0:
                time.sleep(rest)

            try:
                result = sp.run(
                    [sys.executable, "-m", "frigate.ptz.tracking_render", job_path],
                    capture_output=True,
                    text=True,
                    timeout=RENDER_TIMEOUT_SECONDS,
                    cwd=os.path.dirname(
                        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                    ),
                )
            except (OSError, sp.TimeoutExpired):
                logger.exception("The follow clip could not be rendered")
                result = None
            finally:
                self._remove([job_path])
                RENDER_QUEUE["ready_at"] = time.monotonic() + float(
                    self.follow.get("cooldown", 0)
                )

        lines = result.stdout.strip().splitlines() if result is not None else []

        try:
            summary = json.loads(lines[-1]) if lines else {}
        except ValueError:
            summary = {}

        if not summary.get("success"):
            reason = summary.get("reason") or (
                result.stderr.strip()[-300:] if result is not None else "no result"
            )
            logger.warning(f"No follow clip, keeping the recording: {reason}")
            return None

        logger.info(
            f"Follow clip: {summary.get('duration')}s, share per stream "
            f"{summary.get('share')}, took {summary.get('seconds')}"
        )

        return summary

    def _probe(self, path: str, entry: str) -> str:
        """One ffprobe value of a file, or an empty string."""
        try:
            result = sp.run(
                [
                    self.ffprobe_path,
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    entry,
                    "-of",
                    "csv=p=0",
                    path,
                ],
                capture_output=True,
                text=True,
                timeout=FINALIZE_TIMEOUT_SECONDS,
            )
        except (OSError, sp.TimeoutExpired):
            return ""

        return result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""

    def _remux(self, partial: str, final: str, with_audio: bool = True) -> bool:
        """Rewrite the recording as a regular mp4 that browsers can seek in.

        H.265 video is tagged hvc1, which Safari and some players require.
        """
        command = [
            self.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            partial,
            "-map",
            "0:v:0",
            *(["-map", "0:a:0?"] if with_audio else []),
            "-c",
            "copy",
        ]

        if self._probe(partial, "stream=codec_name") == "hevc":
            command += ["-tag:v", "hvc1"]

        temporary = f"{final}.tmp"
        command += ["-movflags", "+faststart", "-f", "mp4", temporary]

        try:
            result = sp.run(
                command, capture_output=True, timeout=FINALIZE_TIMEOUT_SECONDS
            )
        except (OSError, sp.TimeoutExpired):
            result = None

        if result is None or result.returncode != 0 or not os.path.exists(temporary):
            if os.path.exists(temporary):
                os.remove(temporary)

            if with_audio:
                return self._remux(partial, final, with_audio=False)

            logger.warning(
                "Tracking clip could not be rewritten, keeping it as recorded"
            )
            return False

        try:
            length = float(self._probe(temporary, "format=duration"))
        except ValueError:
            length = 0.0

        if with_audio and length > self.max_seconds + 60:
            # sound and picture are on different clocks; the picture alone
            # still makes a clip that plays
            logger.warning("Tracking clip has unusable sound, saving it without")
            os.remove(temporary)
            return self._remux(partial, final, with_audio=False)

        os.replace(temporary, final)
        return True

    def _write_details(
        self,
        final: str,
        started: datetime.datetime,
        subject: str,
        summary: dict | None = None,
    ) -> None:
        duration = self._probe(final, "format=duration")

        try:
            seconds = round(float(duration), 1)
        except ValueError:
            seconds = None

        with open(f"{os.path.splitext(final)[0]}.json", "w") as details:
            json.dump(
                {
                    "camera": self.source_camera,
                    "subject": subject,
                    "start_time": started.timestamp(),
                    "duration": seconds,
                    "follow": summary is not None,
                },
                details,
            )

    def _write_thumbnail(self, final: str, summary: dict | None = None) -> None:
        thumbnail = f"{os.path.splitext(final)[0]}.jpg"
        # a follow clip is framed on the person shortly after they are first seen
        settled = str(summary.get("first_seen", 0) + 1.5) if summary else "2"

        # fall back to the first frame of a very short clip
        for offset in (settled, "0"):
            try:
                sp.run(
                    [
                        self.ffmpeg_path,
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-y",
                        "-ss",
                        offset,
                        "-i",
                        final,
                        "-frames:v",
                        "1",
                        "-vf",
                        "scale=480:-2",
                        "-q:v",
                        "4",
                        thumbnail,
                    ],
                    capture_output=True,
                    timeout=FINALIZE_TIMEOUT_SECONDS,
                )
            except (OSError, sp.TimeoutExpired):
                return

            if os.path.exists(thumbnail) and os.path.getsize(thumbnail) > 0:
                return
