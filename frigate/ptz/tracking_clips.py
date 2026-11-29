"""Save a video clip of each autotracking session."""

import datetime
import json
import logging
import os
import re
import subprocess as sp
import threading
import time

from frigate.const import TRACKING_CLIPS_DIR

logger = logging.getLogger(__name__)

# a clip smaller than this never received a keyframe and is not worth keeping
MIN_CLIP_BYTES = 50_000
STOP_TIMEOUT_SECONDS = 8
FINALIZE_TIMEOUT_SECONDS = 120
# files that belong to a clip: the video, its thumbnail and its details
CLIP_SUFFIXES = (".mp4", ".jpg", ".json", ".part")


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
    """Record one camera's stream to a clip file while it is being tracked."""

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
    ) -> None:
        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path = ffprobe_path
        self.source = source
        self.source_camera = source_camera
        self.retain_days = retain_days
        self.max_seconds = max_seconds
        self.audio = audio
        self.root = root
        self.process: sp.Popen | None = None
        self.started: datetime.datetime | None = None
        self.partial_path: str | None = None

    @property
    def recording(self) -> bool:
        return self.process is not None

    def start(self) -> None:
        """Start a clip, unless one is already being recorded."""
        if self.process is not None:
            if self.process.poll() is None:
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
        self.partial_path = os.path.join(
            day_dir, f".{self.started.strftime('%H-%M-%S')}_{self.source_camera}.part"
        )

        try:
            self.process = sp.Popen(
                clip_command(
                    self.ffmpeg_path,
                    self.source,
                    self.partial_path,
                    self.max_seconds,
                    self.audio,
                ),
                stdin=sp.PIPE,
                stdout=sp.DEVNULL,
                stderr=sp.DEVNULL,
            )
        except OSError:
            logger.exception("Failed to start the tracking clip recording")
            self.process = None
            return

        logger.info(f"Recording a tracking clip from {self.source_camera}")

    def stop(self, subject: str) -> None:
        """Finish the clip in the background and name it after the subject."""
        if self.process is None or self.started is None or self.partial_path is None:
            return

        process, started, partial = self.process, self.started, self.partial_path
        self.process = None
        self.started = None
        self.partial_path = None

        threading.Thread(
            target=self._finish,
            args=(process, started, partial, subject),
            daemon=True,
            name="tracking_clip_finish",
        ).start()

    def _finish(
        self,
        process: sp.Popen,
        started: datetime.datetime,
        partial: str,
        subject: str,
    ) -> None:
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

        if not os.path.exists(partial):
            logger.warning("Tracking clip was not written")
            return

        if os.path.getsize(partial) < MIN_CLIP_BYTES:
            os.remove(partial)
            logger.warning("Tracking clip was empty and has been discarded")
            return

        final = os.path.join(
            os.path.dirname(partial),
            clip_file_name(started, self.source_camera, subject),
        )

        if self._remux(partial, final):
            os.remove(partial)
        else:
            # keep the fragmented recording, it still plays
            os.replace(partial, final)

        self._write_details(final, started, subject)
        self._write_thumbnail(final)
        logger.info(f"Saved tracking clip {final}")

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

    def _remux(self, partial: str, final: str) -> bool:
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
            "0",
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

            logger.warning(
                "Tracking clip could not be rewritten, keeping it as recorded"
            )
            return False

        os.replace(temporary, final)
        return True

    def _write_details(
        self, final: str, started: datetime.datetime, subject: str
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
                },
                details,
            )

    def _write_thumbnail(self, final: str) -> None:
        thumbnail = f"{os.path.splitext(final)[0]}.jpg"

        # two seconds in the zoom has usually settled; fall back to the first frame
        for offset in ("2", "0"):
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
