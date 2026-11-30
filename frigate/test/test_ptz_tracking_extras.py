"""Tests for zoom control and clip recording during autotracking."""

import asyncio
import datetime
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import cv2
import numpy as np
from norfair.camera_motion import HomographyTransformation, TranslationTransformation

from frigate.api.tracking_clips import clip_path
from frigate.config import FrigateConfig, ZoomingModeEnum
from frigate.config.camera.onvif import PtzAutotrackConfig, TrackingZoomConfig
from frigate.ptz.autotrack import (
    TRACKING_ZOOM_IN_INTERVAL,
    PtzAutoTracker,
    PtzMotionEstimator,
    scale_transformation,
    tracking_zoom_target,
)
from frigate.ptz.reolink import ReolinkApi
from frigate.ptz.tracking_clips import (
    StreamBuffer,
    TrackingClipRecorder,
    buffer_command,
    clip_command,
    clip_file_name,
    list_clips,
    recording_command,
    remove_old_clips,
)

WIDE = "wide"
ZOOM = "zoom"


def _zoom(
    box_height: float,
    pan_error: float = 0.0,
    tilt_error: float = 0.0,
    head_room: float = 0.0,
    lead: float = 0.0,
    **config: float,
) -> int:
    return tracking_zoom_target(
        box_height, pan_error, tilt_error, head_room, lead, TrackingZoomConfig(**config)
    )


class TestTrackingZoomTarget(unittest.TestCase):
    def test_small_centered_person_gets_the_maximum_zoom(self) -> None:
        self.assertEqual(_zoom(0.15, 0.02, 0.02), 6000)

    def test_large_person_is_framed_by_size(self) -> None:
        # head and chest (40% of a person half the frame tall) fill 70% of the view
        self.assertEqual(_zoom(0.5), 3500)

    def test_off_center_person_forces_a_zoom_out(self) -> None:
        # the view half width is 1000 / zoom, it must cover the 0.3 error plus margin
        target = _zoom(0.15, pan_error=0.3)

        self.assertEqual(target, int(1000 / 0.42))
        self.assertGreater(1000 / target, 0.3)

    def test_person_far_from_center_gets_the_whole_wide_view(self) -> None:
        # as in the first real session: 0.56 to the side when tracking began
        self.assertLess(_zoom(0.18, pan_error=-0.56), 1500)
        self.assertEqual(_zoom(1.0, pan_error=0.9), 1000)

    def test_vertical_error_counts_with_the_head_room_above_it(self) -> None:
        sideways = _zoom(0.15, pan_error=0.2)
        vertical = _zoom(0.15, tilt_error=-0.2, head_room=0.1)

        self.assertEqual(sideways, int(1000 / 0.32))
        self.assertEqual(vertical, int(1000 / 0.42))

    def test_movement_lead_widens_the_view(self) -> None:
        self.assertEqual(_zoom(0.15, pan_error=0.1, lead=0.3), int(1000 / 0.52))

    def test_limits_come_from_the_config(self) -> None:
        self.assertEqual(_zoom(0.1, min=2000, max=4000), 4000)
        self.assertEqual(_zoom(1.0, pan_error=0.9, min=2000, max=4000), 2000)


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


def _config(
    clips: bool = True,
    zoom: bool = True,
    follow: bool = False,
    model: dict | None = None,
) -> FrigateConfig:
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
                            "aim": "head",
                            "required_zones": ["zone"],
                            "clips": {
                                "enabled": clips,
                                "source_camera": ZOOM,
                                "follow": {"enabled": follow},
                            },
                        },
                    },
                ),
                ZOOM: camera(ZOOM),
            },
            **({"model": model} if model else {}),
        }
    )


def _tracker(config: FrigateConfig) -> PtzAutoTracker:
    tracker = PtzAutoTracker.__new__(PtzAutoTracker)
    tracker.config = config
    tracker.tracking_zoom = {}
    tracker.clip_recorders = {}
    tracker.session_subject = {}
    tracker.session_path = {}
    tracker.tracked_object_history = {WIDE: []}
    tracker.onvif = MagicMock()
    tracker.onvif.reolink_set_zoom = AsyncMock(return_value=True)
    tracker.onvif.reolink_get_zoom = AsyncMock(return_value=2743)
    return tracker


def _person(box: tuple[int, int, int, int], sub_label: object = None) -> MagicMock:
    obj = MagicMock()
    obj.obj_data = {
        "box": box,
        "label": "person",
        "sub_label": sub_label,
        "frame_time": 1000.0,
    }
    return obj


# a 162 px tall person whose head is in the middle of the 1920x1080 frame
CENTERED = (930, 521, 990, 683)


class TestTrackingZoomControl(unittest.TestCase):
    """Zoom follows the tracked person, with limits on how often it moves."""

    def _zooming_tracker(self, current: int = 2743) -> PtzAutoTracker:
        tracker = _tracker(_config())
        tracker.tracking_zoom[WIDE] = {
            "current": current,
            "home": 2743,
            "last_command": 0.0,
        }
        return tracker

    def test_zooms_in_on_a_small_centered_person(self) -> None:
        tracker = self._zooming_tracker()

        with patch(
            "frigate.ptz.autotrack.asyncio.run_coroutine_threadsafe"
        ) as schedule:
            tracker._update_tracking_zoom(WIDE, _person(CENTERED))

        schedule.assert_called_once()
        tracker.onvif.reolink_set_zoom.assert_called_once_with(WIDE, 6000)
        self.assertEqual(tracker.tracking_zoom[WIDE]["current"], 6000)

    def test_zooms_out_when_the_person_is_at_the_side(self) -> None:
        tracker = self._zooming_tracker(current=5000)

        with patch("frigate.ptz.autotrack.asyncio.run_coroutine_threadsafe"):
            # aim point 0.5 to the left of the center
            tracker._update_tracking_zoom(WIDE, _person((450, 459, 510, 621)))

        target = tracker.tracking_zoom[WIDE]["current"]
        self.assertLess(target, 2000)
        # the person is inside the zoomed view: its half width is 1000 / zoom
        self.assertGreater(1000 / target, 0.5)

    def test_moving_person_gets_a_wider_view(self) -> None:
        still = self._zooming_tracker(current=1000)
        moving = self._zooming_tracker(current=1000)
        box = (1100, 459, 1160, 621)
        # 0.25 of the half width in half a second
        moving.tracked_object_history[WIDE] = [
            {"box": (860, 459, 920, 621), "frame_time": 100.0},
            {"box": box, "frame_time": 100.5},
        ]

        with patch("frigate.ptz.autotrack.asyncio.run_coroutine_threadsafe"):
            still._update_tracking_zoom(WIDE, _person(box))
            moving._update_tracking_zoom(WIDE, _person(box))

        self.assertLess(
            moving.tracking_zoom[WIDE]["current"],
            still.tracking_zoom[WIDE]["current"],
        )

    def test_small_changes_are_ignored(self) -> None:
        tracker = self._zooming_tracker(current=5600)

        with patch(
            "frigate.ptz.autotrack.asyncio.run_coroutine_threadsafe"
        ) as schedule:
            tracker._update_tracking_zoom(WIDE, _person(CENTERED))

        schedule.assert_not_called()

    def test_zoom_in_waits_for_the_camera_to_settle(self) -> None:
        tracker = self._zooming_tracker()
        tracker.tracking_zoom[WIDE]["last_command"] = time.monotonic()

        with patch(
            "frigate.ptz.autotrack.asyncio.run_coroutine_threadsafe"
        ) as schedule:
            tracker._update_tracking_zoom(WIDE, _person(CENTERED))
            schedule.assert_not_called()

            tracker.tracking_zoom[WIDE]["last_command"] = (
                time.monotonic() - TRACKING_ZOOM_IN_INTERVAL
            )
            tracker._update_tracking_zoom(WIDE, _person(CENTERED))
            schedule.assert_called_once()


class TestCameraMotionEstimate(unittest.TestCase):
    """Camera movement is measured on a shrunken frame and reported full size."""

    def test_translation_is_scaled_to_full_size(self) -> None:
        small = TranslationTransformation(np.array([-30.0, 5.0]))
        full = scale_transformation(small, 0.25)
        np.testing.assert_allclose(full.movement_vector, [-120.0, 20.0])
        self.assertIs(scale_transformation(small, 1), small)
        self.assertIsNone(scale_transformation(None, 0.5))

    def test_homography_is_scaled_to_full_size(self) -> None:
        # a pure shift of (10, 4) on the small frame
        small = HomographyTransformation(
            np.array([[1.0, 0.0, 10.0], [0.0, 1.0, 4.0], [0.0, 0.0, 1.0]])
        )
        full = scale_transformation(small, 0.5)
        np.testing.assert_allclose(
            full.abs_to_rel(np.array([[100.0, 100.0]])), [[120.0, 108.0]]
        )

    def test_large_frame_pan_is_measured_in_full_size_pixels(self) -> None:
        width, height = 3840, 2160
        rng = np.random.default_rng(3)
        # a blocky texture that optical flow can hold on to
        scene = cv2.resize(
            rng.integers(0, 255, (54, 120), np.uint8),
            (width + 400, height),
            interpolation=cv2.INTER_CUBIC,
        )
        config = MagicMock()
        config.onvif.autotracking.zooming = ZoomingModeEnum.disabled
        config.onvif.autotracking.continuous.enabled = False
        config.motion.rasterized_mask = np.full((height, width), 255, np.uint8)
        metrics = MagicMock()
        metrics.reset.is_set.return_value = True
        metrics.start_time.value = 10.0
        metrics.stop_time.value = 0.0
        estimator = PtzMotionEstimator(config, metrics)
        result = None

        for step in range(3):
            # the camera pans right: the scene slides 120 px left per frame
            gray = scene[:, step * 120 : step * 120 + width]
            yuv = np.zeros((height * 3 // 2, width), np.uint8)
            yuv[:height] = gray
            estimator.frame_manager = MagicMock()
            estimator.frame_manager.get.return_value = yuv
            result = estimator.motion_estimator([], "frame", 11.0 + step, "wide")
            metrics.reset.is_set.return_value = False

        assert result is not None
        moved = result.rel_to_abs(np.array([[0.0, 0.0]]))[0]
        self.assertAlmostEqual(abs(moved[0]), 240.0, delta=6)
        self.assertAlmostEqual(moved[1], 0.0, delta=6)

    def test_commanded_movement_is_used_when_the_picture_shows_none(self) -> None:
        # continuous tracking at night: the camera pans right at 0.45 of the
        # view per second, and nothing can be measured from the dark picture
        config = MagicMock()
        config.name = "wide"
        config.onvif.autotracking.zooming = ZoomingModeEnum.disabled
        config.onvif.autotracking.continuous.enabled = True
        config.onvif.autotracking.continuous.frame_delay = 0.5
        config.onvif.autotracking.continuous.command_delay = 0.1
        config.detect.width = 3840
        config.detect.height = 2160
        metrics = MagicMock()
        metrics.reset.is_set.return_value = False
        # not flagged as moving, so nothing is measured from the picture
        metrics.start_time.value = 0.0
        metrics.stop_time.value = 0.0
        metrics.commands.return_value = [(100.0, 0.45, 0.0), (102.0, 0.0, 0.0)]
        estimator = PtzMotionEstimator(config, metrics)
        metrics.reset.is_set.return_value = False
        result = None

        # frames stamped half a second after they were taken, five a second
        for frame in range(20):
            result = estimator.motion_estimator(
                [], "frame", 100.4 + frame * 0.2, "wide"
            )

        assert result is not None
        moved = result.rel_to_abs(np.array([[0.0, 0.0]]))[0]
        # two seconds at 0.45 of the half width: the picture moved 1728 px
        # left, so a point that stood still is now 1728 px further right
        self.assertAlmostEqual(moved[0], 0.9 * 1920, delta=2)
        self.assertAlmostEqual(moved[1], 0.0, delta=2)


class TestAutotrackConfig(unittest.TestCase):
    def test_single_required_zone_is_accepted_as_a_list(self) -> None:
        # what the zone editor sends while one of two required zones is saved
        config = PtzAutotrackConfig(required_zones="driveway", track="person")
        self.assertEqual(config.required_zones, ["driveway"])
        self.assertEqual(config.track, ["person"])
        self.assertEqual(
            PtzAutotrackConfig(required_zones=["a", "b"]).required_zones, ["a", "b"]
        )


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

    async def test_follow_clips_also_record_the_tracked_camera(self) -> None:
        model = {
            "model_type": "yolo-generic",
            "path": "/config/model_cache/yolo.onnx",
            "width": 320,
            "height": 320,
            "input_tensor": "nchw",
            "input_dtype": "float",
        }
        tracker = _tracker(_config(zoom=False, follow=True, model=model))

        with patch("frigate.ptz.autotrack.TrackingClipRecorder") as recorder_class:
            tracker._start_tracking_session(WIDE, _person((0, 0, 10, 10)))

        kwargs = recorder_class.call_args.kwargs
        self.assertEqual(kwargs["wide_source"], (WIDE, f"rtsp://127.0.0.1:8554/{WIDE}"))
        self.assertEqual(kwargs["follow"]["model"]["path"], model["path"])
        self.assertEqual(kwargs["follow"]["model"]["input_tensor"], "nchw")
        self.assertEqual(kwargs["follow"]["settings"]["max_upscale"], 2.0)

    async def test_follow_clips_need_a_supported_model(self) -> None:
        # the default model type cannot be read by the renderer
        tracker = _tracker(_config(zoom=False, follow=True))

        with patch("frigate.ptz.autotrack.TrackingClipRecorder") as recorder_class:
            tracker._start_tracking_session(WIDE, _person((0, 0, 10, 10)))

        self.assertIsNone(recorder_class.call_args.kwargs["follow"])

    async def test_without_required_zones_a_person_anywhere_is_tracked(self) -> None:
        tracker = _tracker(_config(zoom=False, clips=False))
        tracker.autotracker_init = {WIDE: True}
        tracker.calibrating = {WIDE: False}
        tracker.tracked_object = {WIDE: None}
        tracker.object_types = {WIDE: ["person"]}
        tracker.ptz_metrics = {WIDE: MagicMock()}
        tracker.dispatcher = MagicMock()
        tracker.followers = {}
        obj = _person((900, 400, 1000, 900))
        obj.camera_config.name = WIDE
        obj.entered_zones = []
        obj.previous = {"false_positive": False}
        obj.false_positive = False
        obj.active = True
        obj.obj_data["id"] = "a"

        for zones, tracked in ((["zone"], False), ([], True)):
            tracker.required_zones = {WIDE: zones}
            tracker.tracked_object[WIDE] = None
            tracker.tracked_object_history[WIDE] = []

            with patch.object(tracker, "_autotrack_move_ptz"):
                tracker.autotrack_object(WIDE, obj)

            self.assertEqual(tracker.tracked_object[WIDE] is obj, tracked)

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

        recorder.stop.assert_called_once()
        subject, path = recorder.stop.call_args.args
        self.assertEqual(subject, "jake")
        # the renderer is told where the person was, as fractions of the frame
        self.assertEqual(len(path), 2)
        self.assertEqual(path[0][0], 1000.0)
        self.assertAlmostEqual(path[0][3], 10 / 1920)
        tracker.onvif.reolink_set_zoom.assert_awaited_once_with(WIDE, 2743)
        self.assertNotIn(WIDE, tracker.tracking_zoom)

    async def test_ending_without_a_session_does_nothing(self) -> None:
        tracker = _tracker(_config())

        await tracker._end_tracking_session(WIDE)

        tracker.onvif.reolink_set_zoom.assert_not_awaited()

    async def test_session_start_reads_the_home_zoom_then_frames_the_person(
        self,
    ) -> None:
        tracker = _tracker(_config(clips=False))
        tracker.onvif.loop = asyncio.get_running_loop()

        # a person at the left edge of the frame when tracking begins
        tracker._start_tracking_session(WIDE, _person((100, 459, 160, 621)))
        await asyncio.sleep(0.05)

        state = tracker.tracking_zoom[WIDE]
        self.assertEqual(state["home"], 2743)
        # wide enough to show them straight away
        self.assertLess(state["current"], 1200)
        tracker.onvif.reolink_set_zoom.assert_awaited_once_with(WIDE, state["current"])

    async def test_configured_home_zoom_is_not_read_from_the_camera(self) -> None:
        tracker = _tracker(_config(clips=False))
        tracker.config.cameras[WIDE].onvif.reolink.tracking_zoom.home = 3000
        tracker.onvif.loop = asyncio.get_running_loop()

        tracker._start_tracking_session(WIDE, _person(CENTERED))
        await asyncio.sleep(0.05)

        tracker.onvif.reolink_get_zoom.assert_not_awaited()
        self.assertEqual(tracker.tracking_zoom[WIDE]["home"], 3000)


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
            partial = recorder.partial_paths[0]
            started = recorder.started
            assert started is not None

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

            partial = recorder.partial_paths[0]
            started = recorder.started
            assert started is not None

            with open(partial, "wb") as clip:
                clip.write(b"x")

            recorder._finish([process], started, [partial], "person")

            self.assertEqual(os.listdir(os.path.dirname(partial)), [])


FOLLOW = {
    "model": {"path": "/config/model.onnx", "width": 320, "height": 320},
    "settings": {"body_fraction": 0.45},
}


class TestFollowClipRecorder(unittest.TestCase):
    """With follow clips both lenses are recorded and a close-up is rendered."""

    def _recorder(self, root: str, **follow: object) -> TrackingClipRecorder:
        return TrackingClipRecorder(
            "ffmpeg",
            "rtsp://x/zoom",
            ZOOM,
            2,
            180,
            True,
            root,
            follow={**FOLLOW, **follow},
            wide_source=(WIDE, "rtsp://x/wide"),
        )

    def _record(self, recorder: TrackingClipRecorder) -> list[str]:
        process = MagicMock()
        process.poll.return_value = None

        with patch(
            "frigate.ptz.tracking_clips.sp.Popen", return_value=process
        ) as popen:
            recorder.start()

        self.assertEqual(popen.call_count, 2)
        zoom_command, wide_command = (call.args[0] for call in popen.call_args_list)
        self.assertIn("rtsp://x/zoom", zoom_command)
        self.assertIn("rtsp://x/wide", wide_command)
        self.assertIn("-use_wallclock_as_timestamps", zoom_command)
        # only the clip camera's sound is kept
        self.assertIn("0:a:0?", zoom_command)
        self.assertNotIn("0:a:0?", wide_command)

        for path in recorder.partial_paths:
            with open(path, "wb") as recording:
                recording.write(b"x" * 60_000)

        return list(recorder.partial_paths)

    def test_recording_command_limits_the_input(self) -> None:
        command = recording_command("ffmpeg", "rtsp://x/zoom", "/tmp/a.part", 90, False)
        # the limit must come before the input, see recording_command
        self.assertLess(command.index("-t"), command.index("-i"))
        self.assertEqual(command[command.index("-t") + 1], "90")
        self.assertIn("-copyts", command)
        self.assertNotIn("0:a:0?", command)
        # the first frame's time is repaired, and a leftover file is overwritten
        self.assertIn("setts=", command[command.index("-bsf:v") + 1])
        self.assertIn("-y", command)

    def test_rendered_clip_replaces_the_recordings(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            recorder = self._recorder(root)
            partials = self._record(recorder)
            started = recorder.started
            assert started is not None
            jobs: list[dict] = []

            def run(command: list[str], **_: object) -> MagicMock:
                if "frigate.ptz.tracking_render" in command:
                    with open(command[-1]) as job_file:
                        jobs.append(json.load(job_file))

                    with open(jobs[-1]["output"], "wb") as clip:
                        clip.write(b"rendered")

                    return MagicMock(
                        returncode=0,
                        stdout='{"success": true, "duration": 12.5, "first_seen": 1.0}',
                    )

                return MagicMock(returncode=1, stdout="12.5\n")

            with patch("frigate.ptz.tracking_clips.sp.run", side_effect=run):
                recorder._finish(
                    [MagicMock(), MagicMock()],
                    started,
                    partials,
                    "Jake",
                    [(1000.0, 0.1, 0.2, 0.3, 0.9)],
                )

            day_dir = os.path.dirname(partials[0])
            final = os.path.join(day_dir, clip_file_name(started, ZOOM, "Jake"))

            with open(final, "rb") as clip:
                self.assertEqual(clip.read(), b"rendered")

            self.assertEqual(jobs[0]["sources"], partials)
            # the live tracking positions belong to the wide recording
            self.assertEqual(
                jobs[0]["paths"], {partials[1]: [[1000.0, 0.1, 0.2, 0.3, 0.9]]}
            )
            self.assertEqual(jobs[0]["model"]["path"], "/config/model.onnx")
            self.assertEqual(
                sorted(os.listdir(day_dir)),
                sorted(
                    [
                        os.path.basename(final),
                        os.path.basename(final).replace(".mp4", ".json"),
                    ]
                ),
            )

            with open(final.replace(".mp4", ".json")) as details:
                self.assertTrue(json.load(details)["follow"])

    def test_clips_are_cut_one_after_the_other_with_a_pause(self) -> None:
        # two cameras finish at the same moment
        clock = {"now": 100.0}
        events: list[tuple[str, float]] = []
        running = {"count": 0, "most": 0}

        def run(command: list[str], **_: object) -> MagicMock:
            if "frigate.ptz.tracking_render" in command:
                running["count"] += 1
                running["most"] = max(running["most"], running["count"])
                events.append(("start", clock["now"]))
                clock["now"] += 30.0
                events.append(("end", clock["now"]))
                running["count"] -= 1
                return MagicMock(returncode=0, stdout='{"success": true}')

            return MagicMock(returncode=1, stdout="")

        def sleep(seconds: float) -> None:
            clock["now"] += seconds

        with tempfile.TemporaryDirectory() as root:
            first = self._recorder(root, cooldown=5.0)
            second = self._recorder(root, cooldown=5.0)

            with (
                patch("frigate.ptz.tracking_clips.sp.run", side_effect=run),
                patch("frigate.ptz.tracking_clips.time.sleep", side_effect=sleep),
                patch(
                    "frigate.ptz.tracking_clips.time.monotonic",
                    side_effect=lambda: clock["now"],
                ),
                patch.dict(
                    "frigate.ptz.tracking_clips.RENDER_QUEUE", {"ready_at": 0.0}
                ),
            ):
                threads = [
                    threading.Thread(
                        target=recorder._render_follow,
                        args=([f"{root}/{name}.part"], f"{root}/{name}.mp4"),
                    )
                    for recorder, name in ((first, "a"), (second, "b"))
                ]

                for thread in threads:
                    thread.start()

                for thread in threads:
                    thread.join()

        self.assertEqual(running["most"], 1)
        # the second cut starts five seconds after the first one ended
        self.assertEqual(
            events, [("start", 100.0), ("end", 130.0), ("start", 135.0), ("end", 165.0)]
        )

    def test_recordings_can_be_kept(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            recorder = self._recorder(root, keep_recordings=True)
            partials = self._record(recorder)
            started = recorder.started
            assert started is not None
            rendered = MagicMock(returncode=0, stdout='{"success": true}')

            with patch("frigate.ptz.tracking_clips.sp.run", return_value=rendered):
                recorder._finish([MagicMock(), MagicMock()], started, partials, "Jake")

            names = os.listdir(os.path.dirname(partials[0]))
            base = clip_file_name(started, ZOOM, "Jake")[:-4]
            self.assertIn(f"{base}.zoom.mkv", names)
            self.assertIn(f"{base}.wide.mkv", names)

    def test_plain_clip_is_kept_when_the_render_fails(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            recorder = self._recorder(root)
            partials = self._record(recorder)
            started = recorder.started
            assert started is not None
            failed = MagicMock(
                returncode=1, stdout='{"success": false, "reason": "nobody"}'
            )

            with patch("frigate.ptz.tracking_clips.sp.run", return_value=failed):
                recorder._finish([MagicMock(), MagicMock()], started, partials, "Jake")

            day_dir = os.path.dirname(partials[0])
            final = os.path.join(day_dir, clip_file_name(started, ZOOM, "Jake"))

            # the zoom recording itself becomes the clip
            self.assertEqual(os.path.getsize(final), 60_000)
            self.assertFalse(
                any(name.endswith(".part") for name in os.listdir(day_dir))
            )

            with open(final.replace(".mp4", ".json")) as details:
                self.assertFalse(json.load(details)["follow"])


class TestStreamBuffer(unittest.TestCase):
    """A clip can begin before its trigger because the streams are buffered."""

    def _buffer(self, root: str, stamps: list[int]) -> StreamBuffer:
        buffer = StreamBuffer("ffmpeg", "ffprobe", ZOOM, "rtsp://x/zoom", True, root)

        for stamp in stamps:
            with open(os.path.join(root, f"{ZOOM}_{stamp}.mkv"), "wb") as segment:
                segment.write(b"x")

        # another camera's recordings and stray files are not this buffer's
        with open(os.path.join(root, f"{WIDE}_1000.mkv"), "wb") as segment:
            segment.write(b"x")

        return buffer

    def test_command_writes_short_recordings_named_by_the_clock(self) -> None:
        command = buffer_command("ffmpeg", "rtsp://x/zoom", "/buf/zoom_%s.mkv", True)
        self.assertEqual(command[command.index("-f") + 1], "segment")
        self.assertEqual(command[command.index("-strftime") + 1], "1")
        self.assertIn("-copyts", command)
        self.assertIn("-use_wallclock_as_timestamps", command)
        self.assertEqual(command[-1], "/buf/zoom_%s.mkv")

    def test_only_the_last_seconds_are_kept_until_a_session_holds_more(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            buffer = self._buffer(root, list(range(1000, 1100, 2)))
            buffer.prune(1100.0)
            kept = [began for began, _ in buffer.segments()]
            # twenty seconds, and a little more for recordings that began earlier
            self.assertEqual(kept[0], 1074)
            self.assertEqual(kept[-1], 1098)

        with tempfile.TemporaryDirectory() as root:
            buffer = self._buffer(root, list(range(1000, 1100, 2)))
            buffer.hold(1040.0)
            buffer.prune(1100.0)
            self.assertEqual(buffer.segments()[0][0], 1034)

    def test_collect_joins_the_recordings_that_cover_the_period(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            buffer = self._buffer(root, list(range(1000, 1040, 2)))
            commands: list[list[str]] = []
            listed: list[str] = []

            def run(command: list[str], **_: object) -> MagicMock:
                commands.append(command)

                if "concat" in command:
                    with open(command[command.index("-i") + 1]) as list_file:
                        listed.extend(list_file.read().split())

                    with open(command[-1], "wb") as joined:
                        joined.write(b"joined")

                    return MagicMock(returncode=0)

                return MagicMock(returncode=0, stdout="1795990000.5\n")

            output = os.path.join(root, "session.part")

            with patch("frigate.ptz.tracking_clips.sp.run", side_effect=run):
                self.assertTrue(buffer.collect(1011.0, 1021.0, output))

            names = [os.path.basename(path) for path in listed if path != "file"]
            # from the recording that holds second 1011 to the one that holds 1021
            self.assertEqual(
                [name.strip("'") for name in names],
                [f"{ZOOM}_{stamp}.mkv" for stamp in range(1010, 1022, 2)],
            )
            join = commands[-1]
            # the joined recording gets the time of day back
            self.assertEqual(join[join.index("-output_ts_offset") + 1], "1795990000.5")
            self.assertFalse(os.path.exists(f"{output}.list"))

    def test_nothing_to_collect(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            buffer = self._buffer(root, [])

            with patch("frigate.ptz.tracking_clips.BUFFER_CLOSE_TIMEOUT_SECONDS", 0.0):
                self.assertFalse(buffer.collect(1011.0, 1021.0, f"{root}/a.part"))


class TestBufferedSession(unittest.TestCase):
    def test_session_is_cut_from_the_buffers_with_the_seconds_before_it(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            with patch("frigate.ptz.tracking_clips.StreamBuffer") as buffer_class:
                zoom_buffer, wide_buffer = MagicMock(), MagicMock()
                zoom_buffer.camera, wide_buffer.camera = ZOOM, WIDE
                buffer_class.side_effect = [zoom_buffer, wide_buffer]
                recorder = TrackingClipRecorder(
                    "ffmpeg",
                    "rtsp://x/zoom",
                    ZOOM,
                    2,
                    180,
                    True,
                    root,
                    follow={**FOLLOW, "pre_roll": 5.0, "post_roll": 5.0},
                    wide_source=(WIDE, "rtsp://x/wide"),
                )

            # both streams are buffered from the start, sound from the clip camera
            self.assertEqual(buffer_class.call_count, 2)
            zoom_buffer.start.assert_called_once()
            self.assertEqual(
                buffer_class.call_args_list[1].args[2:5], (WIDE, "rtsp://x/wide", False)
            )

            self.assertFalse(recorder.recording)
            recorder.start()
            self.assertTrue(recorder.recording)
            started = recorder.started
            assert started is not None
            # the buffers keep everything from a little before the pre-roll
            held = zoom_buffer.hold.call_args.args[0]
            self.assertLess(held, started.timestamp() - 5.0)
            self.assertGreater(held, started.timestamp() - 20.0)

            def collect(begin: float, end: float, output: str) -> bool:
                with open(output, "wb") as recording:
                    recording.write(b"x" * 60_000)

                return True

            zoom_buffer.collect.side_effect = collect
            wide_buffer.collect.side_effect = collect
            jobs: list[dict] = []

            def run(command: list[str], **_: object) -> MagicMock:
                if "frigate.ptz.tracking_render" in command:
                    with open(command[-1]) as job_file:
                        jobs.append(json.load(job_file))

                    return MagicMock(returncode=0, stdout='{"success": true}')

                return MagicMock(returncode=1, stdout="")

            ended = started.timestamp() + 30.0

            with patch("frigate.ptz.tracking_clips.sp.run", side_effect=run):
                recorder.started = None
                recorder._finish_buffered(started, ended, "Jake", [])

            begin, end, _ = zoom_buffer.collect.call_args.args
            self.assertAlmostEqual(begin, started.timestamp() - 6.0)
            self.assertAlmostEqual(end, ended)
            # no session is running any more, so the buffers let go
            self.assertIsNone(zoom_buffer.hold.call_args.args[0])
            self.assertEqual(jobs[0]["trigger"], started.timestamp())
            self.assertEqual(jobs[0]["pre_roll"], 5.0)
            self.assertEqual(jobs[0]["post_roll"], 5.0)
            self.assertEqual(len(jobs[0]["sources"]), 2)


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
                recorder._finish([process], started, [partial], "Jake")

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
