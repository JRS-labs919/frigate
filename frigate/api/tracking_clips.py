"""Tracking clip APIs."""

import logging
import os
import re

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, JSONResponse

from frigate.api.auth import require_role
from frigate.api.defs.tags import Tags
from frigate.const import TRACKING_CLIPS_DIR
from frigate.ptz.tracking_clips import list_clips
from frigate.util.path import safe_join

logger = logging.getLogger(__name__)

router = APIRouter(tags=[Tags.media])

DAY_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MEDIA_TYPES = {".mp4": "video/mp4", ".jpg": "image/jpeg"}


def clip_path(day: str, file_name: str, root: str = TRACKING_CLIPS_DIR) -> str | None:
    """Resolve a clip or thumbnail inside the tracking clips folder.

    Returns:
        The path, or None if the day or name is not a valid clip file.
    """
    if not DAY_PATTERN.match(day):
        return None

    if os.path.splitext(file_name)[1] not in MEDIA_TYPES:
        return None

    if os.path.basename(file_name) != file_name or file_name.startswith("."):
        return None

    return safe_join(root, day, file_name)


def _not_found() -> JSONResponse:
    return JSONResponse(
        content={"success": False, "message": "Tracking clip not found"},
        status_code=404,
    )


@router.get(
    "/tracking_clips",
    dependencies=[Depends(require_role(["admin"]))],
    summary="List tracking clips",
    description="""Returns the clips saved for autotracking sessions, newest first.
    Each item has the day folder, file name, camera, tracked subject, start time,
    duration in seconds, size in bytes and whether a thumbnail exists.""",
)
def get_tracking_clips(request: Request):
    cameras = list(request.app.frigate_config.cameras.keys())
    return JSONResponse(content=list_clips(TRACKING_CLIPS_DIR, cameras))


@router.get(
    "/tracking_clips/{day}/{file_name}",
    dependencies=[Depends(require_role(["admin"]))],
    summary="Get a tracking clip or its thumbnail",
    description="""Returns one tracking clip (.mp4) or its thumbnail (.jpg) from the
    given day folder. Range requests are supported for video playback.""",
)
def get_tracking_clip(day: str, file_name: str, download: bool = False):
    path = clip_path(day, file_name)

    if path is None or not os.path.isfile(path):
        return _not_found()

    return FileResponse(
        path,
        media_type=MEDIA_TYPES[os.path.splitext(file_name)[1]],
        filename=f"{day}_{file_name}" if download else None,
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.delete(
    "/tracking_clips/{day}/{file_name}",
    dependencies=[Depends(require_role(["admin"]))],
    summary="Delete a tracking clip",
    description="""Deletes one tracking clip together with its thumbnail and details
    file.""",
)
def delete_tracking_clip(day: str, file_name: str):
    path = clip_path(day, file_name)

    if path is None or not file_name.endswith(".mp4") or not os.path.isfile(path):
        return _not_found()

    base = os.path.splitext(path)[0]

    for suffix in (".mp4", ".jpg", ".json"):
        try:
            os.remove(f"{base}{suffix}")
        except FileNotFoundError:
            continue
        except OSError:
            logger.exception("Failed to delete tracking clip file")
            return JSONResponse(
                content={"success": False, "message": "Failed to delete the clip"},
                status_code=500,
            )

    return JSONResponse(
        content={"success": True, "message": "Tracking clip deleted"},
        status_code=200,
    )
