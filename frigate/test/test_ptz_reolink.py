"""Tests for the Reolink API client and smart tracking hand-off."""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from frigate.config import FrigateConfig
from frigate.ptz.onvif import REOLINK_RETRY_SECONDS, OnvifController
from frigate.ptz.reolink import ReolinkApi

CAMERA = "ptz_cam"


def _ok(value: dict | None = None) -> dict:
    return {"code": 0, "value": value or {}}


def _login_ok() -> dict:
    return _ok({"Token": {"name": "token_1"}})


def _error(rsp_code: int) -> dict:
    return {"code": 1, "error": {"rspCode": rsp_code, "detail": "failed"}}


def _api() -> ReolinkApi:
    with patch("frigate.ptz.reolink.httpx.AsyncClient"):
        return ReolinkApi("https://10.0.0.1/", 443, "admin", "secret")


class TestReolinkApi(unittest.IsolatedAsyncioTestCase):
    def test_url_follows_the_port(self) -> None:
        with patch("frigate.ptz.reolink.httpx.AsyncClient"):
            self.assertEqual(
                ReolinkApi("10.0.0.1", 443, "a", "b").url,
                "https://10.0.0.1:443/api.cgi",
            )
            self.assertEqual(
                ReolinkApi("http://10.0.0.1", 80, "a", "b").url,
                "http://10.0.0.1:80/api.cgi",
            )

    async def test_logs_in_once_and_reuses_the_token(self) -> None:
        api = _api()
        api._post = AsyncMock(  # type: ignore[method-assign]
            side_effect=[_login_ok(), _ok(), _ok({"bSmartTrack": 1})]
        )

        self.assertTrue(await api.set_smart_track(False))
        self.assertTrue(await api.get_smart_track())

        commands = [call.args[0]["cmd"] for call in api._post.await_args_list]
        self.assertEqual(commands, ["Login", "SetAiCfg", "GetAiCfg"])
        self.assertEqual(
            api._post.await_args_list[1].args[0]["param"],
            {"channel": 0, "bSmartTrack": 0},
        )
        self.assertEqual(api._post.await_args_list[1].args[1], "token_1")

    async def test_logs_in_again_when_the_session_was_dropped(self) -> None:
        api = _api()
        api._post = AsyncMock(  # type: ignore[method-assign]
            side_effect=[_login_ok(), _error(-6), _login_ok(), _ok()]
        )

        self.assertTrue(await api.set_smart_track(True))

        commands = [call.args[0]["cmd"] for call in api._post.await_args_list]
        self.assertEqual(commands, ["Login", "SetAiCfg", "Login", "SetAiCfg"])

    async def test_rejected_login_makes_no_further_calls(self) -> None:
        api = _api()
        api._post = AsyncMock(return_value=_error(-7))  # type: ignore[method-assign]

        self.assertFalse(await api.set_smart_track(True))
        self.assertIsNone(await api.get_smart_track())

        commands = [call.args[0]["cmd"] for call in api._post.await_args_list]
        self.assertEqual(commands, ["Login", "Login"])

    async def test_refused_command_is_a_failure(self) -> None:
        api = _api()
        api._post = AsyncMock(  # type: ignore[method-assign]
            side_effect=[_login_ok(), _error(-9)]
        )

        self.assertFalse(await api.set_smart_track(True))

    async def test_pan_position(self) -> None:
        api = _api()
        api._post = AsyncMock(  # type: ignore[method-assign]
            side_effect=[
                _login_ok(),
                _ok({"PtzCurPos": {"Ppos": 697, "channel": 0}}),
                _ok({"PtzCurPos": {"channel": 0}}),
            ]
        )

        self.assertEqual(await api.get_pan_position(), 697)
        self.assertIsNone(await api.get_pan_position())


def _controller(autotracking: bool, **reolink: object) -> OnvifController:
    config = FrigateConfig(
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
                        "user": "admin",
                        "password": "secret",
                        "reolink": {"enabled": True, **reolink},
                        "autotracking": {
                            "enabled": autotracking,
                            "required_zones": ["zone"],
                        },
                    },
                }
            },
        }
    )
    controller = OnvifController.__new__(OnvifController)
    controller.config = config
    controller.camera_configs = {CAMERA: config.cameras[CAMERA]}
    controller.reolink_tracking = {}
    api = MagicMock()
    api.set_smart_track = AsyncMock(return_value=True)
    controller.reolink_apis = {CAMERA: api}
    return controller


class TestReolinkTrackingHandOff(unittest.IsolatedAsyncioTestCase):
    """The camera tracks by itself only while Frigate autotracking is off."""

    async def test_camera_tracking_is_the_opposite_of_frigate(self) -> None:
        for autotracking in (True, False):
            with self.subTest(autotracking=autotracking):
                controller = _controller(autotracking)

                await controller._sync_reolink_tracking()

                controller.reolink_apis[
                    CAMERA
                ].set_smart_track.assert_awaited_once_with(not autotracking)

    async def test_only_acts_when_the_toggle_changes(self) -> None:
        controller = _controller(autotracking=True)
        api = controller.reolink_apis[CAMERA]

        await controller._sync_reolink_tracking()
        await controller._sync_reolink_tracking()
        controller.camera_configs[CAMERA].onvif.autotracking.enabled = False
        await controller._sync_reolink_tracking()

        self.assertEqual(
            [call.args[0] for call in api.set_smart_track.await_args_list],
            [False, True],
        )

    async def test_failed_change_waits_before_retrying(self) -> None:
        controller = _controller(autotracking=True)
        api = controller.reolink_apis[CAMERA]
        api.set_smart_track.return_value = False

        with patch("frigate.ptz.onvif.time.monotonic") as monotonic:
            monotonic.return_value = 1000.0
            await controller._sync_reolink_tracking()
            monotonic.return_value = 1000.0 + REOLINK_RETRY_SECONDS - 1
            await controller._sync_reolink_tracking()
            self.assertEqual(api.set_smart_track.await_count, 1)

            api.set_smart_track.return_value = True
            monotonic.return_value = 1000.0 + REOLINK_RETRY_SECONDS
            await controller._sync_reolink_tracking()

        self.assertEqual(api.set_smart_track.await_count, 2)
        self.assertEqual(controller.reolink_tracking[CAMERA]["applied"], False)

    async def test_nothing_happens_when_not_managing_tracking(self) -> None:
        controller = _controller(autotracking=True, manage_tracking=False)

        await controller._sync_reolink_tracking()

        controller.reolink_apis[CAMERA].set_smart_track.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
