"""Tests for zoom control and clip recording during autotracking."""

import asyncio
import datetime
import os
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from frigate.api.tracking_clips import clip_path
from frigate.config import FrigateConfig
from frigate.config.camera.onvif import TrackingZoomConfig
from frigate.ptz.autotrack import (
    TRACKING_ZOOM_IN_INTERVAL,
    PtzAutoTracker,
    tracking_zoom_target,
)
from frigate.ptz.reolink import ReolinkApi
from frigate.ptz.tracking_clips import (
    TrackingClipRecorder,
    clip_command,
    clip_file_name,
    list_clips,
    remove_old_clips,
)

WIDE = "wide"
ZOOM = "zoom"


class TestTrackingZoomTarget(unittest.TestCase):
    def test_small_centered_person_gets_the_maximum_zoom(self) -> None:
        self.assertEqual(tracking_zoom_target(0.15, 0.02, TrackingZoomConfig()), 6000)

    def test_large_person_is_framed_by_size(self) -> None:
        # head and chest (40% of a person half the frame tall) fill 70% of the view
        self.assertEqual(tracking_zoom_target(0.5, 0.0, TrackingZoomConfig()), 3500)

    def test_off_center_person_forces_a_zoom_out(self) -> None:
        # the view half width is 1000 / zoom, it must cover the 0.3 error plus margin
        target = tracking_zoom_target(0.15, 0.3, TrackingZoomConfig())

        self.assertEqual(target, int(1000 / 0.42))
        self.assertGreater(1000 / target, 0.3)

    def test_never_below_the_minimum(self) -> None:
        self.assertEqual(tracking_zoom_target(1.0, 0.9, TrackingZoomConfig()), 2000)

    def test_limits_come_from_the_config(self) -> None:
        zoom_config = TrackingZoomConfig(min=1000, max=4000)

        self.assertEqual(tracking_zoom_target(0.1, 0.0, zoom_config), 4000)
        self.assertEqual(tracking_zoom_target(1.0, 0.9, zoom_config), 1000)


class TestReolinkZoom(unittest.IsolatedAsyncioTestCase):
    async def test_get_and_set_zoom(self) -> None:
        with patch("frigate.ptz.reolink.httpx.AsyncClient"):
            api = ReolinkApi("10.0.0.1", 443, "admin", "secret")

        api._post = AsyncMock(  # type: ignore[method-assign]
            side_effect=[
                {"code": 0, "value": {"Token": {"name": "t"}}},
                {"code": 0, "value": {"ZoomFocus": {"zoom": {"pos": 2743}}}},
                {"code": 0, "value": {"rspCode": 200}},
            ]
        )

        self.assertEqual(await api.get_zoom(), 2743)
        self.assertTrue(await api.set_zoom(4000.6))
        self.assertEqual(
            api._post.await_args_list[2].args[0]["param"],
            {"ZoomFocus": {"channel": 0, "op": "ZoomPos", "pos": 4000}},
        )


def _config(clips: bool = True, zoom: bool = True) -> FrigateConfig:
    def camera(name: str, onvif: dict | None = None) -> dict:
        config: dict = {
            "ffmpeg": {
                "inputs": [
                    {
                        "path": f"rtsp://127.0.0.1:8554/{name}",
                        "roles": ["detect", "record"],
                    }
                ]
            },
            "detect": {"width": 1920, "height": 1080},
        }

        if onvif:
            config["zones"] = {"zone": {"coordinates": "0,0,1,0,1,1,0,1"}}
            config["onvif"] = onvif

        return config

    return FrigateConfig(
        **{
            "mqtt": {"enabled": False},
            "cameras": {
                WIDE: camera(
                    WIDE,
                    {
                        "host": "10.0.0.1",
                        "reolink": {
                            "enabled": True,
                            "tracking_zoom": {"enabled": zoom},
                        },
                        "autotracking": {
                            "enabled": True,
                            "required_zones": ["zone"],
                            "clips": {"enabled": clips, "source_camera": ZOOM},
                        },
                    },
                ),
                ZOOM: camera(ZOOM),
            },
        }
    )


def _tracker(config: FrigateConfig) -> PtzAutoTracker:
    tracker = PtzAutoTracker.__new__(PtzAutoTracker)
    tracker.config = config
    tracker.tracking_zoom = {}
    tracker.clip_recorders = {}
    tracker.session_subject = {}
    tracker.onvif = MagicMock()
    tracker.onvif.reolink_set_zoom = AsyncMock(return_value=True)
    tracker.onvif.reolink_get_zoom = AsyncMock(return_value=2743)
    return tracker


def _person(box: tuple[int, int, int, int], sub_label: object = None) -> MagicMock:
    obj = MagicMock()
    obj.obj_data = {"box": box, "label": "person", "sub_label": sub_label}
    return obj


class TestTrackingZoomControl(unittest.TestCase):
    """Zoom follows the tracked person, with limits on how often it moves."""

    def _zooming_tracker(self) -> PtzAutoTracker:
        tracker = _tracker(_config())
        tracker.tracking_zoom[WIDE] = {
            "current": 2743,
            "home": 2743,
            "last_command": 0.0,
        }
        return tracker

    def test_zooms_in_on_a_small_centered_person(self) -> None:
        tracker = self._zooming_tracker()

        with patch(
            "frigate.ptz.autotrack.asyncio.run_coroutine_threadsafe"
        ) as schedule:
            # 162 px tall person centered on the frame
            tracker._update_tracking_zoom(WIDE, _person((930, 459, 990, 621)))

        schedule.assert_called_once()
        tracker.onvif.reolink_set_zoom.assert_called_once_with(WIDE, 6000)
        self.assertEqual(tracker.tracking_zoom[WIDE]["current"], 6000)

    def test_small_changes_are_ignored(self) -> None:
        tracker = self._zooming_tracker()
        tracker.tracking_zoom[WIDE]["current"] = 5600

        with patch(
            "frigate.ptz.autotrack.asyncio.run_coroutine_threadsafe"
        ) as schedule:
            tracker._update_tracking_zoom(WIDE, _person((930, 459, 990, 621)))

        schedule.assert_not_called()

    def test_zoom_in_waits_for_the_camera_to_settle(self) -> None:
        tracker = self._zooming_tracker()
        tracker.tracking_zoom[WIDE]["last_command"] = time.monotonic()

        with patch(
            "frigate.ptz.autotrack.asyncio.run_coroutine_threadsafe"
        ) as schedule:
            tracker._update_tracking_zoom(WIDE, _person((930, 459, 990, 621)))
            schedule.assert_not_called()

            tracker.tracking_zoom[WIDE]["last_command"] = (
                time.monotonic() - TRACKING_ZOOM_IN_INTERVAL
            )
            tracker._update_tracking_zoom(WIDE, _person((930, 459, 990, 621)))
            schedule.assert_called_once()

    def test_nothing_happens_before_the_zoom_is_known(self) -> None:
        tracker = self._zooming_tracker()
        tracker.tracking_zoom[WIDE]["current"] = None

        with patch(
            "frigate.ptz.autotrack.asyncio.run_coroutine_threadsafe"
        ) as schedule:
            tracker._update_tracking_zoom(WIDE, _person((930, 459, 990, 621)))

        schedule.assert_not_called()

    def test_first_reading_becomes_current_and_home(self) -> None:
        tracker = _tracker(_config())
        tracker.tracking_zoom[WIDE] = {
            "current": None,
            "home": None,
            "last_command": 0.0,
        }
        done = MagicMock()
        done.cancelled.return_value = False
        done.exception.return_value = None
        done.result.return_value = 2743

        tracker._zoom_read(WIDE, done)

        self.assertEqual(tracker.tracking_zoom[WIDE]["current"], 2743)
        self.assertEqual(tracker.tracking_zoom[WIDE]["home"], 2743)


class TestTrackingSession(unittest.IsolatedAsyncioTestCase):
    """A session records the zoom camera and restores the zoom at the end."""

    async def test_session_records_from_the_source_camera(self) -> None:
        tracker = _tracker(_config(zoom=False))

        with patch("frigate.ptz.autotrack.TrackingClipRecorder") as recorder_class:
            tracker._start_tracking_session(WIDE, _person((0, 0, 10, 10)))

        recorder_class.assert_called_once()
        args = recorder_class.call_args.args
        self.assertEqual(args[1], f"rtsp://127.0.0.1:8554/{ZOOM}")
        self.assertEqual(args[2], ZOOM)
        self.assertEqual(args[3], 2)
        recorder_class.return_value.start.assert_called_once()
        self.assertNotIn(WIDE, tracker.tracking_zoom)

    async def test_no_recorder_when_clips_are_off(self) -> None:
        tracker = _tracker(_config(clips=False, zoom=False))

        with patch("frigate.ptz.autotrack.TrackingClipRecorder") as recorder_class:
            tracker._start_tracking_session(WIDE, _person((0, 0, 10, 10)))

        recorder_class.assert_not_called()

    async def test_clip_is_named_after_the_recognized_person(self) -> None:
        tracker = _tracker(_config())
        recorder = MagicMock()
        recorder.recording = True
        tracker.clip_recorders[WIDE] = recorder
        tracker.tracking_zoom[WIDE] = {
            "current": 6000,
            "home": 2743,
            "last_command": 0.0,
        }
        tracker._note_session_subject(WIDE, _person((0, 0, 10, 10)))
        tracker._note_session_subject(WIDE, _person((0, 0, 10, 10), ("jake", 0.97)))

        await tracker._end_tracking_session(WIDE)

        recorder.stop.assert_called_once_with("jake")
        tracker.onvif.reolink_set_zoom.assert_awaited_once_with(WIDE, 2743)
        self.assertNotIn(WIDE, tracker.tracking_zoom)

    async def test_ending_without_a_session_does_nothing(self) -> None:
        tracker = _tracker(_config())

        await tracker._end_tracking_session(WIDE)

        tracker.onvif.reolink_set_zoom.assert_not_awaited()

    async def test_zoom_is_read_when_a_session_starts(self) -> None:
        tracker = _tracker(_config(clips=False))
        tracker.onvif.loop = asyncio.get_running_loop()

        tracker._start_tracking_session(WIDE, _person((0, 0, 10, 10)))
        await asyncio.sleep(0.05)

        self.assertEqual(tracker.tracking_zoom[WIDE]["current"], 2743)
        self.assertEqual(tracker.tracking_zoom[WIDE]["home"], 2743)


class TestTrackingClipFiles(unittest.TestCase):
    def test_command_copies_the_stream(self) -> None:
        command = clip_command("ffmpeg", "rtsp://x/zoom", "/out/a.part", 180, True)

        self.assertEqual(command[0], "ffmpeg")
        self.assertIn("rtsp://x/zoom", command)
        self.assertEqual(command[command.index("-c:v") + 1], "copy")
        self.assertEqual(command[command.index("-t") + 1], "180")
        self.assertIn("0:a:0?", command)
        self.assertEqual(command[-1], "/out/a.part")
        self.assertNotIn("0:a:0?", clip_command("ffmpeg", "s", "o", 10, False))

    def test_file_name(self) -> None:
        started = datetime.datetime(2026, 11, 28, 18, 4, 41)

        self.assertEqual(
            clip_file_name(started, "cam_1_zoom", "Jake S."),
            "18-04-41_cam_1_zoom_jake_s.mp4",
        )
        self.assertEqual(
            clip_file_name(started, "cam_1_zoom", "../"),
            "18-04-41_cam_1_zoom_object.mp4",
        )

    def test_old_clips_and_empty_days_are_removed(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            now = time.time()
            paths = {}

            for day, name, age_days in (
                ("2026-11-25", "old.mp4", 3.0),
                ("2026-11-25", ".stale.part", 3.0),
                ("2026-11-27", "kept.mp4", 1.0),
                ("2026-11-27", "notes.txt", 5.0),
            ):
                os.makedirs(os.path.join(root, day), exist_ok=True)
                path = os.path.join(root, day, name)

                with open(path, "wb") as clip:
                    clip.write(b"x")

                os.utime(path, (now - age_days * 86400, now - age_days * 86400))
                paths[name] = path

            removed = remove_old_clips(root, 2, now)

            # one clip was removed; its leftover part file went with it
            self.assertEqual(removed, 1)
            self.assertFalse(os.path.exists(paths[".stale.part"]))
            self.assertFalse(os.path.exists(os.path.join(root, "2026-11-25")))
            self.assertTrue(os.path.exists(paths["kept.mp4"]))
            self.assertTrue(os.path.exists(paths["notes.txt"]))

    def test_missing_folder_is_fine(self) -> None:
        self.assertEqual(remove_old_clips("/nonexistent/tracking_clips", 2), 0)


class TestTrackingClipRecorder(unittest.TestCase):
    def _recorder(self, root: str) -> TrackingClipRecorder:
        return TrackingClipRecorder("ffmpeg", "rtsp://x/zoom", ZOOM, 2, 180, True, root)

    def test_clip_is_renamed_when_it_finishes(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            recorder = self._recorder(root)
            process = MagicMock()
            process.poll.return_value = None

            with patch(
                "frigate.ptz.tracking_clips.sp.Popen", return_value=process
            ) as popen:
                recorder.start()
                recorder.start()  # a second start must not launch a second ffmpeg

            popen.assert_called_once()
            self.assertTrue(recorder.recording)
            partial = recorder.partial_path
            started = recorder.started
            assert partial is not None and started is not None

            with open(partial, "wb") as clip:
                clip.write(b"x" * 60_000)

            recorder.stop("jake")
            self.assertFalse(recorder.recording)

            final = os.path.join(
                os.path.dirname(partial), clip_file_name(started, ZOOM, "jake")
            )

            for _ in range(50):
                if os.path.exists(final):
                    break
                time.sleep(0.02)

            self.assertTrue(os.path.exists(final))
            self.assertFalse(os.path.exists(partial))
            process.stdin.write.assert_called_once_with(b"q")

    def test_empty_clip_is_discarded(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            recorder = self._recorder(root)
            process = MagicMock()
            process.poll.return_value = 1

            with patch("frigate.ptz.tracking_clips.sp.Popen", return_value=process):
                recorder.start()

            partial = recorder.partial_path
            started = recorder.started
            assert partial is not None and started is not None

            with open(partial, "wb") as clip:
                clip.write(b"x")

            recorder._finish(process, started, partial, "person")

            self.assertEqual(os.listdir(os.path.dirname(partial)), [])


class TestClipListing(unittest.TestCase):
    def test_details_file_and_file_name_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            day = os.path.join(root, "2026-11-28")
            os.makedirs(day)

            for name in (
                "18-04-41_cam_1_zoom_jake.mp4",
                "18-04-41_cam_1_zoom_jake.jpg",
                "22-30-01_cam_1_zoom_test_sample.mp4",
                ".22-40-00_cam_1_zoom.part",
            ):
                with open(os.path.join(day, name), "wb") as clip:
                    clip.write(b"x" * 10)

            with open(os.path.join(day, "18-04-41_cam_1_zoom_jake.json"), "w") as f:
                f.write(
                    '{"camera": "cam_1_zoom", "subject": "Jake", '
                    '"start_time": 100.0, "duration": 42.5, "ignored": 1}'
                )

            clips = list_clips(root, ["cam_1", "cam_1_zoom"])

        self.assertEqual(len(clips), 2)
        newest, oldest = clips
        # no details file: camera and subject come from the name, longest camera first
        self.assertEqual(newest["file"], "22-30-01_cam_1_zoom_test_sample.mp4")
        self.assertEqual(newest["camera"], "cam_1_zoom")
        self.assertEqual(newest["subject"], "test_sample")
        self.assertFalse(newest["thumbnail"])
        self.assertIsNone(newest["duration"])
        self.assertEqual(oldest["subject"], "Jake")
        self.assertEqual(oldest["duration"], 42.5)
        self.assertTrue(oldest["thumbnail"])
        self.assertEqual(oldest["size"], 10)
        self.assertNotIn("ignored", oldest)

    def test_missing_folder_lists_nothing(self) -> None:
        self.assertEqual(list_clips("/nonexistent/tracking_clips", []), [])


class TestClipPath(unittest.TestCase):
    ROOT = "/media/frigate/tracking_clips"

    def test_valid_clip_and_thumbnail(self) -> None:
        self.assertEqual(
            clip_path("2026-11-28", "18-04-41_cam_1_zoom_jake.mp4", self.ROOT),
            f"{self.ROOT}/2026-11-28/18-04-41_cam_1_zoom_jake.mp4",
        )
        self.assertIsNotNone(clip_path("2026-11-28", "a.jpg", self.ROOT))

    def test_rejects_anything_outside_the_folder_or_of_another_type(self) -> None:
        for day, name in (
            ("..", "a.mp4"),
            ("2026-11-28", "../../config/config.yml"),
            ("2026-11-28", "..%2Fa.mp4/x.mp4"),
            ("2026-11-28", "a.json"),
            ("2026-11-28", ".hidden.mp4"),
            ("2026-11-28/..", "a.mp4"),
            ("20261128", "a.mp4"),
        ):
            with self.subTest(day=day, name=name):
                self.assertIsNone(clip_path(day, name, self.ROOT))


class TestClipFinalize(unittest.TestCase):
    def test_finished_clip_gets_details_and_falls_back_when_remux_fails(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            recorder = TrackingClipRecorder(
                "ffmpeg", "rtsp://x/zoom", ZOOM, 2, 180, True, root, "ffprobe"
            )
            started = datetime.datetime(2026, 11, 28, 18, 4, 41)
            partial = os.path.join(root, ".clip.part")

            with open(partial, "wb") as clip:
                clip.write(b"x" * 60_000)

            process = MagicMock()
            process.poll.return_value = 0
            failed = MagicMock(returncode=1, stdout="")

            with patch("frigate.ptz.tracking_clips.sp.run", return_value=failed):
                recorder._finish(process, started, partial, "Jake")

            final = os.path.join(root, "18-04-41_zoom_jake.mp4")
            self.assertTrue(os.path.exists(final))
            self.assertFalse(os.path.exists(partial))

            with open(os.path.join(root, "18-04-41_zoom_jake.json")) as details:
                self.assertIn('"subject": "Jake"', details.read())

    def test_hevc_is_tagged_for_browsers(self) -> None:
        recorder = TrackingClipRecorder(
            "ffmpeg", "rtsp://x/zoom", ZOOM, 2, 180, True, "/tmp", "ffprobe"
        )
        commands: list[list[str]] = []

        def run(command: list[str], **_: object) -> MagicMock:
            commands.append(command)
            return MagicMock(returncode=1, stdout="hevc\n")

        with patch("frigate.ptz.tracking_clips.sp.run", side_effect=run):
            self.assertFalse(recorder._remux("/tmp/in.part", "/tmp/out.mp4"))

        remux = commands[-1]
        self.assertEqual(remux[remux.index("-tag:v") + 1], "hvc1")
        self.assertIn("+faststart", remux)


if __name__ == "__main__":
    unittest.main()
