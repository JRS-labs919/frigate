"""Minimal client for the Reolink camera HTTP API."""

import logging
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# Reolink tokens last an hour, renew a little early
TOKEN_LIFETIME = 3000
RSP_LOGIN_REQUIRED = -6


class ReolinkApi:
    """Talk to one Reolink camera over its JSON API.

    Only the calls Frigate needs are implemented: reading and setting the
    camera's built-in smart tracking and reading the pan position.
    """

    def __init__(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
        channel: int = 0,
    ) -> None:
        host = host.split("://", 1)[-1].rstrip("/")
        scheme = "http" if port == 80 else "https"
        self.url = f"{scheme}://{host}:{port}/api.cgi"
        self.user = user
        self.password = password
        self.channel = channel
        self.token: str | None = None
        self.token_time = 0.0
        # cameras ship with a self signed certificate
        self.client = httpx.AsyncClient(verify=False, timeout=8)

    async def _post(self, command: dict[str, Any], token: str | None) -> dict[str, Any]:
        params = {"cmd": command["cmd"]}

        if token:
            params["token"] = token

        response = await self.client.post(self.url, params=params, json=[command])
        response.raise_for_status()
        result: dict[str, Any] = response.json()[0]
        return result

    async def _login(self) -> bool:
        try:
            result = await self._post(
                {
                    "cmd": "Login",
                    "action": 0,
                    "param": {
                        "User": {
                            "Version": "0",
                            "userName": self.user,
                            "password": self.password,
                        }
                    },
                },
                None,
            )
        except (httpx.HTTPError, ValueError, IndexError, KeyError) as e:
            logger.warning(f"Reolink login request to {self.url} failed: {e}")
            return False

        token = result.get("value", {}).get("Token", {}).get("name")

        if not token:
            logger.warning(f"Reolink login to {self.url} was rejected")
            return False

        self.token = token
        self.token_time = time.monotonic()
        return True

    async def _call(
        self, cmd: str, param: dict[str, Any], action: int = 0
    ) -> dict[str, Any] | None:
        """Run one command, logging in first when needed.

        Returns:
            The command's ``value`` (an empty dict when it has none), or None
            if the camera could not be reached or refused the command.
        """
        for attempt in range(2):
            if (
                self.token is None
                or time.monotonic() - self.token_time > TOKEN_LIFETIME
            ) and not await self._login():
                return None

            try:
                result = await self._post(
                    {"cmd": cmd, "action": action, "param": param}, self.token
                )
            except (httpx.HTTPError, ValueError, IndexError, KeyError) as e:
                logger.warning(f"Reolink {cmd} request to {self.url} failed: {e}")
                return None

            if result.get("code") == 0:
                value: dict[str, Any] = result.get("value") or {}
                return value

            error = result.get("error", {})

            if error.get("rspCode") == RSP_LOGIN_REQUIRED and attempt == 0:
                # the camera dropped our session, log in again and retry once
                self.token = None
                continue

            logger.warning(f"Reolink {cmd} on {self.url} failed: {error}")
            return None

        return None

    async def get_smart_track(self) -> bool | None:
        """Whether the camera's built-in smart tracking is on, None if unknown."""
        value = await self._call("GetAiCfg", {"channel": self.channel})

        if value is None or "bSmartTrack" not in value:
            return None

        return bool(value["bSmartTrack"])

    async def set_smart_track(self, enabled: bool) -> bool:
        """Turn the camera's built-in smart tracking on or off."""
        value = await self._call(
            "SetAiCfg", {"channel": self.channel, "bSmartTrack": int(enabled)}
        )
        return value is not None

    async def get_pan_position(self) -> int | None:
        """The camera's pan position in its own units, None if unavailable."""
        value = await self._call(
            "GetPtzCurPos", {"PtzCurPos": {"channel": self.channel}}
        )

        if value is None:
            return None

        position = value.get("PtzCurPos", {}).get("Ppos")
        return position if isinstance(position, int) else None

    async def get_zoom(self) -> int | None:
        """The zoom position in camera units (1000 is 1x), None if unavailable."""
        value = await self._call("GetZoomFocus", {"channel": self.channel})

        if value is None:
            return None

        position = value.get("ZoomFocus", {}).get("zoom", {}).get("pos")
        return position if isinstance(position, int) else None

    async def set_zoom(self, position: int) -> bool:
        """Move the zoom to a position in camera units (1000 is 1x)."""
        value = await self._call(
            "StartZoomFocus",
            {
                "ZoomFocus": {
                    "channel": self.channel,
                    "op": "ZoomPos",
                    "pos": int(position),
                }
            },
        )
        return value is not None

    async def close(self) -> None:
        """Log out and release the connection."""
        if self.token is not None:
            try:
                await self._post(
                    {"cmd": "Logout", "action": 0, "param": {}}, self.token
                )
            except (httpx.HTTPError, ValueError, IndexError, KeyError):
                logger.debug(f"Reolink logout from {self.url} failed")

            self.token = None

        await self.client.aclose()
