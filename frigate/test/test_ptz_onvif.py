"""Tests for ONVIF state that must not depend on the autotracking config.

Regression coverage for a camera that is initialized while autotracking is off and
has it enabled later, which is the normal wizard flow: set the camera up first,
configure autotracking afterwards. The autotracking-only request objects used to
be created only when autotracking was enabled at init time, so the camera was left
with init=True but no status_request. get_camera_status skips its re-init branch
when init is True, so it went straight to the missing key and raised KeyError on
the tracking thread.

The request objects are built from the locally parsed WSDL and cost no network, so
they are always created and init=True now implies they exist.

Also covers the inverse direction: the ptz movement timestamps must not be written
for a camera that has autotracking off, because nothing clears them back out.
"""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from frigate.camera import PTZMetrics
from frigate.config import FrigateConfig
from frigate.config.camera.onvif import EmulatedFastMoveConfig
from frigate.ptz.autotrack import ptz_moving_at_frame_time
from frigate.ptz.onvif import OnvifController

CAMERA = "ptz_cam"


def _config(autotracking_enabled: bool) -> FrigateConfig:
    return FrigateConfig(
        **{
            "mqtt": {"enabled": False},
            "cameras": {
                CAMERA: {
                    "ffmpeg": {
                        "inputs": [
                            {"path": "rtsp://10.0.0.1:554/video", "roles": ["detect"]}
                        ]
                    },
                    "detect": {"width": 1920, "height": 1080},
                    "zones": {"zone": {"coordinates": "0,0,1,0,1,1,0,1"}},
                    "onvif": {
                        "host": "10.0.0.1",
                        "autotracking": {
                            "enabled": autotracking_enabled,
                            "required_zones": ["zone"],
                        },
                    },
                }
            },
        }
    )


def _make_profile() -> MagicMock:
    profile = MagicMock()
    profile.token = "profile_1"
    profile.Name = "MainStream"
    profile.VideoEncoderConfiguration = MagicMock()
    ptz_config = MagicMock()
    ptz_config.token = "ptz_config_1"
    ptz_config.DefaultContinuousPanTiltVelocitySpace = "space"
    ptz_config.DefaultContinuousZoomVelocitySpace = "space"
    profile.PTZConfiguration = ptz_config
    return profile


def _make_onvif_camera() -> MagicMock:
    """A camera that supports PTZ but nothing optional, so init takes the simplest
    path through the feature detection below."""
    onvif = MagicMock()
    onvif.update_xaddrs = AsyncMock()

    video_source = MagicMock()
    video_source.token = "video_source_1"

    media = MagicMock()
    media.GetProfiles = AsyncMock(return_value=[_make_profile()])
    media.GetVideoSources = AsyncMock(return_value=[video_source])
    onvif.create_media_service = AsyncMock(return_value=media)
    onvif.get_definition = MagicMock(return_value={"ptz": "definition"})

    ptz = MagicMock()
    # create_type is a local WSDL lookup, so tag the result to assert on it later
    ptz.create_type = MagicMock(side_effect=lambda name: MagicMock(request_type=name))
    ptz.GetConfigurationOptions = AsyncMock(side_effect=Exception("not supported"))
    onvif.create_ptz_service = AsyncMock(return_value=ptz)
    onvif.create_imaging_service = AsyncMock(side_effect=Exception("not supported"))
    return onvif


def _make_controller(autotracking_enabled: bool) -> OnvifController:
    """Build a controller without invoking __init__, which would start an event loop
    thread and reach out to the camera."""
    config = _config(autotracking_enabled)
    controller = OnvifController.__new__(OnvifController)
    controller.config = config
    controller.cams = {CAMERA: {"onvif": _make_onvif_camera(), "init": False}}
    controller.failed_cams = {}
    controller.camera_configs = {CAMERA: config.cameras[CAMERA]}
    controller.ptz_metrics = {CAMERA: MagicMock()}
    return controller


def _make_move_controller(autotracking_enabled: bool) -> OnvifController:
    """Build an already initialized controller for a camera that supports relative
    FOV movement, with real metrics so the timestamp writes can be asserted on."""
    config = _config(autotracking_enabled)
    controller = OnvifController.__new__(OnvifController)
    controller.config = config
    controller.camera_configs = {CAMERA: config.cameras[CAMERA]}
    controller.failed_cams = {}

    ptz = MagicMock()
    ptz.RelativeMove = AsyncMock()
    controller.cams = {
        CAMERA: {
            "init": True,
            "active": False,
            "ptz": ptz,
            "features": ["pt", "pt-r-fov"],
            "relative_move_request": MagicMock(),
            "relative_fov_range": {
                "XRange": {"Min": -1.0, "Max": 1.0},
                "YRange": {"Min": -1.0, "Max": 1.0},
            },
        }
    }
    controller.ptz_metrics = {
        CAMERA: PTZMetrics(autotracker_enabled=autotracking_enabled)
    }
    return controller


class TestOnvifInitRequests(unittest.IsolatedAsyncioTestCase):
    async def test_status_request_created_when_autotracking_disabled(self) -> None:
        # the wizard flow: onvif configured first, autotracking enabled later
        controller = _make_controller(autotracking_enabled=False)

        self.assertTrue(await controller._init_onvif(CAMERA))

        cam = controller.cams[CAMERA]
        self.assertTrue(cam["init"])
        self.assertIn("status_request", cam)
        self.assertIn("service_capabilities_request", cam)

    async def test_status_request_created_when_autotracking_enabled(self) -> None:
        controller = _make_controller(autotracking_enabled=True)

        self.assertTrue(await controller._init_onvif(CAMERA))

        cam = controller.cams[CAMERA]
        self.assertIn("status_request", cam)
        self.assertIn("service_capabilities_request", cam)

    async def test_init_implies_status_request_exists(self) -> None:
        # the invariant get_camera_status relies on: it skips re-init when init is
        # True and then reads status_request without guarding
        for autotracking_enabled in (True, False):
            with self.subTest(autotracking_enabled=autotracking_enabled):
                controller = _make_controller(autotracking_enabled)

                await controller._init_onvif(CAMERA)

                cam = controller.cams[CAMERA]
                if cam["init"]:
                    self.assertEqual(cam["status_request"].request_type, "GetStatus")

    async def test_requests_built_without_contacting_camera(self) -> None:
        # create_type is a local WSDL lookup; cameras that do not implement
        # GetServiceCapabilities must not be asked about it during init
        controller = _make_controller(autotracking_enabled=False)

        await controller._init_onvif(CAMERA)

        ptz = controller.cams[CAMERA]["ptz"]
        ptz.GetServiceCapabilities.assert_not_called()
        ptz.GetStatus.assert_not_called()


class TestManualRelativeMoveMetrics(unittest.IsolatedAsyncioTestCase):
    """A manual move from the UI (click to move, drag to zoom) sends move_relative
    for any camera that advertises pt-r-fov, autotracking or not."""

    async def test_metrics_untouched_when_autotracking_disabled(self) -> None:
        # only camera_maintenance polls get_camera_status, and only for autotracking
        # cameras, so a manual move that starts the clock here is never stopped
        controller = _make_move_controller(autotracking_enabled=False)
        metrics = controller.ptz_metrics[CAMERA]
        metrics.frame_time.value = 1000.0

        await controller._move_relative(CAMERA, 0.25, -0.25, 0, 1)

        controller.cams[CAMERA]["ptz"].RelativeMove.assert_awaited_once()
        self.assertEqual(metrics.start_time.value, 0)
        self.assertEqual(metrics.stop_time.value, 0)
        self.assertTrue(metrics.motor_stopped.is_set())

    async def test_detection_regions_not_suppressed_after_manual_move(self) -> None:
        # the symptom of the bug: object detection stops entirely because motion
        # boxes are never promoted to detection regions again
        controller = _make_move_controller(autotracking_enabled=False)
        metrics = controller.ptz_metrics[CAMERA]
        metrics.frame_time.value = 1000.0

        await controller._move_relative(CAMERA, 0.25, -0.25, 0, 1)

        for later_frame_time in (1001.0, 1060.0, 4600.0):
            with self.subTest(frame_time=later_frame_time):
                self.assertFalse(
                    ptz_moving_at_frame_time(
                        later_frame_time,
                        metrics.start_time.value,
                        metrics.stop_time.value,
                    )
                )

    async def test_metrics_written_when_autotracking_enabled(self) -> None:
        # get_camera_status resets stop_time once the camera reports IDLE, so the
        # autotracking path keeps its motion estimation timestamps
        controller = _make_move_controller(autotracking_enabled=True)
        metrics = controller.ptz_metrics[CAMERA]
        metrics.frame_time.value = 1000.0

        await controller._move_relative(CAMERA, 0.25, -0.25, 0, 1)

        self.assertEqual(metrics.start_time.value, 1000.0)
        self.assertEqual(metrics.stop_time.value, 0)
        self.assertFalse(metrics.motor_stopped.is_set())
        self.assertTrue(
            ptz_moving_at_frame_time(
                1001.0, metrics.start_time.value, metrics.stop_time.value
            )
        )


def _emulated_config(**emulated: float) -> FrigateConfig:
    config = _config(autotracking_enabled=False)
    settings = config.cameras[CAMERA].onvif.emulated_relative_move
    settings.enabled = True

    for key, value in emulated.items():
        setattr(settings, key, value)

    return config


def _make_emulated_controller(**emulated: float) -> OnvifController:
    """An initialized controller for a camera that only has continuous moves."""
    config = _emulated_config(**emulated)
    controller = OnvifController.__new__(OnvifController)
    controller.config = config
    controller.camera_configs = {CAMERA: config.cameras[CAMERA]}
    controller.failed_cams = {}

    ptz = MagicMock()
    ptz.ContinuousMove = AsyncMock()
    ptz.RelativeMove = AsyncMock()
    ptz.Stop = AsyncMock()
    move_request = MagicMock()
    move_request.ProfileToken = "profile_1"
    controller.cams = {
        CAMERA: {
            "init": True,
            "active": False,
            "ptz": ptz,
            "features": ["pt", "pt-r-fov"],
            "emulated_relative": True,
            "move_request": move_request,
        }
    }
    controller.ptz_metrics = {CAMERA: PTZMetrics(autotracker_enabled=False)}
    return controller


class TestEmulatedRelativeMove(unittest.IsolatedAsyncioTestCase):
    """Cameras with only continuous pan/tilt (Reolink) get relative moves from a
    timed continuous move followed by a stop."""

    async def test_feature_advertised_only_when_enabled(self) -> None:
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                controller = _make_controller(autotracking_enabled=False)
                controller.config.cameras[
                    CAMERA
                ].onvif.emulated_relative_move.enabled = enabled

                self.assertTrue(await controller._init_onvif(CAMERA))

                features = controller.cams[CAMERA]["features"]
                self.assertEqual("pt-r-fov" in features, enabled)
                self.assertEqual(
                    controller.cams[CAMERA].get("emulated_relative", False), enabled
                )

    async def test_pan_and_tilt_run_one_after_the_other(self) -> None:
        # the camera ignores the tilt of a combined command, so each axis gets
        # its own pulse and stop; tilt goes first
        controller = _make_emulated_controller(
            velocity=0.4, pan_rate=0.5, tilt_rate=0.25, stop_latency=0.05
        )
        ptz = controller.cams[CAMERA]["ptz"]
        velocities: list[dict] = []
        ptz.ContinuousMove = AsyncMock(
            side_effect=lambda request: velocities.append(request.Velocity["PanTilt"])
        )

        with patch("frigate.ptz.onvif.asyncio.sleep", new=AsyncMock()) as sleep:
            await controller._move_relative(CAMERA, 0.5, -0.125, 0, 1)

        self.assertEqual(velocities, [{"x": 0, "y": -0.4}, {"x": 0.4, "y": 0}])
        # tilt: 0.5 s less the coast, a pause, then pan: 1.0 s less the coast
        waits = [call.args[0] for call in sleep.await_args_list]
        self.assertEqual(len(waits), 3)
        self.assertAlmostEqual(waits[0], 0.45)
        self.assertAlmostEqual(waits[1], 0.05 + 0.1)
        self.assertAlmostEqual(waits[2], 0.95)
        self.assertEqual(ptz.Stop.await_count, 2)
        ptz.Stop.assert_awaited_with(
            {"ProfileToken": "profile_1", "PanTilt": True, "Zoom": False}
        )
        ptz.RelativeMove.assert_not_awaited()
        self.assertFalse(controller.cams[CAMERA]["active"])

    async def test_tilt_goes_first_even_when_the_pan_is_longer(self) -> None:
        controller = _make_emulated_controller(velocity=0.4)
        velocities: list[dict] = []
        controller.cams[CAMERA]["ptz"].ContinuousMove = AsyncMock(
            side_effect=lambda request: velocities.append(request.Velocity["PanTilt"])
        )

        with patch("frigate.ptz.onvif.asyncio.sleep", new=AsyncMock()):
            await controller._move_relative(CAMERA, -0.5, -0.1, 0, 1)

        self.assertEqual(velocities, [{"x": 0, "y": -0.4}, {"x": -0.4, "y": 0}])

    async def test_tiny_axis_is_skipped(self) -> None:
        controller = _make_emulated_controller(velocity=0.4)
        ptz = controller.cams[CAMERA]["ptz"]

        with patch("frigate.ptz.onvif.asyncio.sleep", new=AsyncMock()) as sleep:
            await controller._move_relative(CAMERA, 0.3, -0.004, 0, 1)

        ptz.ContinuousMove.assert_awaited_once()
        sleep.assert_awaited_once()

    async def test_long_moves_use_the_fast_speed(self) -> None:
        controller = _make_emulated_controller(
            velocity=0.35, pan_rate=0.5, tilt_rate=0.5
        )
        controller.config.cameras[
            CAMERA
        ].onvif.emulated_relative_move.fast = EmulatedFastMoveConfig(
            velocity=0.5,
            pan_rate=0.8,
            tilt_rate=1.3,
            pan_stop_latency=0.17,
            tilt_stop_latency=0.085,
            min_distance=0.35,
        )
        velocities: list[dict] = []
        controller.cams[CAMERA]["ptz"].ContinuousMove = AsyncMock(
            side_effect=lambda request: velocities.append(request.Velocity["PanTilt"])
        )

        with patch("frigate.ptz.onvif.asyncio.sleep", new=AsyncMock()) as sleep:
            await controller._move_relative(CAMERA, 0.2, -0.52, 0, 1)

        # the long tilt is fast, the short pan keeps the normal speed
        self.assertEqual(velocities, [{"x": 0, "y": -0.5}, {"x": 0.35, "y": 0}])
        waits = [call.args[0] for call in sleep.await_args_list]
        self.assertAlmostEqual(waits[0], 0.52 / 1.3 - 0.085)
        self.assertAlmostEqual(waits[2], 0.4)

    async def test_move_duration_is_capped(self) -> None:
        controller = _make_emulated_controller(pan_rate=0.1, max_duration=2.0)

        with patch("frigate.ptz.onvif.asyncio.sleep", new=AsyncMock()) as sleep:
            await controller._move_relative(CAMERA, -1.0, 0, 0, 1)

        sleep.assert_awaited_once_with(2.0)

    async def test_zero_move_does_not_touch_the_camera(self) -> None:
        controller = _make_emulated_controller()
        ptz = controller.cams[CAMERA]["ptz"]

        await controller._move_relative(CAMERA, 0, 0, 0, 1)

        ptz.ContinuousMove.assert_not_awaited()
        ptz.Stop.assert_not_awaited()
        self.assertFalse(controller.cams[CAMERA]["active"])

    async def test_camera_is_stopped_when_the_move_is_cancelled(self) -> None:
        controller = _make_emulated_controller()
        ptz = controller.cams[CAMERA]["ptz"]
        cancelled = AsyncMock(side_effect=asyncio.CancelledError)

        with patch("frigate.ptz.onvif.asyncio.sleep", new=cancelled):
            with self.assertRaises(asyncio.CancelledError):
                await controller._move_relative(CAMERA, 0.5, 0, 0, 1)

        ptz.Stop.assert_awaited_once()
        self.assertFalse(controller.cams[CAMERA]["active"])


if __name__ == "__main__":
    unittest.main()
