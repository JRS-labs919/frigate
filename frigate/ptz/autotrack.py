"""Automatically pan, tilt, and zoom on detected objects via onvif."""

import asyncio
import copy
import logging
import os
import threading
import time
from collections import deque
from multiprocessing.synchronize import Event as MpEvent
from typing import Any

import cv2
import numpy as np
from norfair.camera_motion import (
    CoordinatesTransformation,
    HomographyTransformation,
    HomographyTransformationGetter,
    MotionEstimator,
    TranslationTransformation,
    TranslationTransformationGetter,
)

from frigate.camera import PTZMetrics
from frigate.comms.dispatcher import Dispatcher
from frigate.config import CameraConfig, FrigateConfig, ZoomingModeEnum
from frigate.config.camera.onvif import AutotrackAimEnum, TrackingZoomConfig
from frigate.config.camera.updater import (
    CameraConfigUpdateEnum,
    CameraConfigUpdateSubscriber,
)
from frigate.const import (
    AUTOTRACKING_HEAD_FRACTION,
    AUTOTRACKING_MAX_AREA_RATIO,
    AUTOTRACKING_MAX_MOVE_METRICS,
    AUTOTRACKING_MOTION_MAX_POINTS,
    AUTOTRACKING_MOTION_MAX_WIDTH,
    AUTOTRACKING_MOTION_MIN_DISTANCE,
    AUTOTRACKING_ZOOM_EDGE_THRESHOLD,
    AUTOTRACKING_ZOOM_IN_HYSTERESIS,
    AUTOTRACKING_ZOOM_OUT_HYSTERESIS,
    MODEL_CACHE_DIR,
)
from frigate.detectors.detector_config import ModelTypeEnum
from frigate.ptz.continuous import (
    CommandedShift,
    FollowerSettings,
    PanFollower,
    SpeedLevel,
    commanded_turn,
)
from frigate.ptz.onvif import OnvifController
from frigate.ptz.tracking_clips import TrackingClipRecorder
from frigate.track.tracked_object import TrackedObject
from frigate.util.builtin import update_yaml_file_bulk
from frigate.util.config import find_config_file
from frigate.util.image import SharedMemoryFrameManager, intersection_over_union

logger = logging.getLogger(__name__)


def ptz_moving_at_frame_time(frame_time, ptz_start_time, ptz_stop_time):
    # Determine if the PTZ was in motion at the set frame time
    # for non ptz/autotracking cameras, this will always return False
    # ptz_start_time is initialized to 0 on startup and only changes
    # when autotracking movements are made
    return (ptz_start_time != 0.0 and frame_time > ptz_start_time) and (
        ptz_stop_time == 0.0 or (ptz_start_time <= frame_time <= ptz_stop_time)
    )


def transform_is_finite(coord_transformations) -> bool:
    """Return True if a norfair coordinate transform contains only finite values.

    A near-singular homography (common when the motion estimator can't find
    enough stable features during zoom on a low-texture scene) can produce
    inf/nan matrix entries. norfair accumulates the homography across frames, so
    a single bad transform poisons every subsequent one and propagates nan into
    the tracker's distance function, crashing the camera process.
    """
    for attr in ("homography_matrix", "inverse_homography_matrix", "movement_vector"):
        value = getattr(coord_transformations, attr, None)
        if value is not None and not np.all(np.isfinite(value)):
            return False
    return True


def scale_transformation(
    transformation: CoordinatesTransformation | None, scale: float
) -> CoordinatesTransformation | None:
    """Convert a camera movement measured on a shrunken frame to full size.

    Args:
        transformation: The movement measured on a frame scaled by `scale`.
        scale: Width of the measured frame divided by the full width.

    Returns:
        The same movement in full size pixels.
    """
    if transformation is None or scale == 1:
        return transformation

    if isinstance(transformation, TranslationTransformation):
        return TranslationTransformation(
            np.asarray(transformation.movement_vector) / scale
        )

    if isinstance(transformation, HomographyTransformation):
        shrink = np.diag([scale, scale, 1.0])
        return HomographyTransformation(
            np.linalg.inv(shrink) @ transformation.homography_matrix @ shrink
        )

    return transformation


class PtzMotionEstimator:
    def __init__(self, config: CameraConfig, ptz_metrics: PTZMetrics) -> None:
        self.frame_manager = SharedMemoryFrameManager()
        self.motion_mask: np.ndarray | None = None
        # continuous tracking: the commanded movement stands in when the
        # movement cannot be measured from the picture
        self.commanded_shift = CommandedShift()
        self.last_frame_taken: float | None = None
        self.norfair_motion_estimator = None
        self.camera_config = config
        self.coord_transformations = None
        self.ptz_metrics = ptz_metrics
        self.ptz_metrics.reset.set()
        logger.debug(f"{config.name}: Motion estimator init")

    def motion_estimator(
        self,
        detections: list[tuple[Any, Any, Any, Any, Any, Any]],
        frame_name: str,
        frame_time: float,
        camera: str | None,
    ):
        # If we've just started up or returned to our preset, reset motion estimator for new tracking session
        if self.ptz_metrics.reset.is_set():
            self.ptz_metrics.reset.clear()

            # homography is nice (zooming) but slow, translation is pan/tilt only but fast.
            if (
                self.camera_config.onvif.autotracking.zooming
                != ZoomingModeEnum.disabled
            ):
                logger.debug(f"{camera}: Motion estimator reset - homography")
                transformation_type = HomographyTransformationGetter()
            else:
                logger.debug(f"{camera}: Motion estimator reset - translation")
                transformation_type = TranslationTransformationGetter()

            self.norfair_motion_estimator = MotionEstimator(
                transformations_getter=transformation_type,
                min_distance=AUTOTRACKING_MOTION_MIN_DISTANCE,
                max_points=AUTOTRACKING_MOTION_MAX_POINTS,
            )

            self.coord_transformations = None
            self.commanded_shift = CommandedShift()
            self.last_frame_taken = None

        if ptz_moving_at_frame_time(
            frame_time,
            self.ptz_metrics.start_time.value,
            self.ptz_metrics.stop_time.value,
        ):
            logger.debug(
                f"{camera}: Motion estimator running - frame time: {frame_time}"
            )

            yuv_frame = self.frame_manager.get(
                frame_name, self.camera_config.frame_shape_yuv
            )

            if yuv_frame is None:
                self.coord_transformations = None
                return None

            frame = cv2.cvtColor(yuv_frame, cv2.COLOR_YUV2GRAY_I420)

            # Measure on a shrunken frame. Optical flow on a large frame takes
            # longer than the time between frames, which makes the camera
            # process fall behind during every move, and it cannot follow the
            # large jumps a pan makes between two full size frames.
            scale = min(1.0, AUTOTRACKING_MOTION_MAX_WIDTH / frame.shape[1])

            if scale < 1:
                frame = cv2.resize(
                    frame, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA
                )

            if self.motion_mask is None or self.motion_mask.shape != frame.shape[:2]:
                self.motion_mask = cv2.resize(
                    self.camera_config.motion.rasterized_mask,
                    (frame.shape[1], frame.shape[0]),
                    interpolation=cv2.INTER_NEAREST,
                )

            # mask out detections for better motion estimation
            mask = np.ones(frame.shape[:2], frame.dtype)

            detection_boxes = [x[2] for x in detections]
            for detection in detection_boxes:
                x1, y1, x2, y2 = (int(value * scale) for value in detection)
                mask[y1:y2, x1:x2] = 0

            # merge camera config motion mask with detections. Norfair function needs 0,1 mask
            mask = np.bitwise_and(mask, self.motion_mask).clip(max=1)

            # Norfair estimator function needs color so it can convert it right back to gray
            frame = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGRA)

            try:
                self.coord_transformations = scale_transformation(
                    self.norfair_motion_estimator.update(frame, mask), scale
                )
            except Exception:
                # sometimes opencv can't find enough features in the image to find homography, so catch this error
                # https://github.com/tryolabs/norfair/pull/278
                logger.warning(
                    f"Autotracker: motion estimator couldn't get transformations for {camera} at frame time {frame_time}"
                )
                self.coord_transformations = None

            # A degenerate homography can yield non-finite transform values that
            # norfair would accumulate and feed to the tracker as nan estimates.
            # Drop the bad transform and request a reset so the estimator rebuilds
            # a fresh reference frame instead of poisoning every following frame.
            if self.coord_transformations is not None and not transform_is_finite(
                self.coord_transformations
            ):
                logger.warning(
                    f"Autotracker: motion estimator produced a non-finite transform for {camera} at frame time {frame_time}, resetting"
                )
                self.coord_transformations = None
                self.ptz_metrics.reset.set()

            try:
                logger.debug(
                    f"{camera}: Motion estimator transformation: {self.coord_transformations.rel_to_abs([[0, 0]])}"
                )
            except Exception:
                pass

            self.frame_manager.close(frame_name)

        continuous = self.camera_config.onvif.autotracking.continuous

        if (
            continuous.enabled
            and self.camera_config.onvif.autotracking.zooming
            == ZoomingModeEnum.disabled
        ):
            return self._with_commanded_movement(frame_time)

        return self.coord_transformations

    def _with_commanded_movement(self, frame_time: float):
        """The picture's shift, by the commanded movement where measuring fails.

        Returns:
            A translation for the object tracker, as the measured one would be.
        """
        continuous = self.camera_config.onvif.autotracking.continuous
        taken = frame_time - continuous.frame_delay
        width = self.camera_config.detect.width or 0
        height = self.camera_config.detect.height or 0

        if self.last_frame_taken is None or taken - self.last_frame_taken > 5:
            pan = tilt = 0.0
        else:
            pan, tilt = commanded_turn(
                self.ptz_metrics.commands(),
                self.last_frame_taken,
                taken,
                continuous.command_delay,
            )

        self.last_frame_taken = taken
        measured = getattr(self.coord_transformations, "movement_vector", None)
        # a pan to the right moves the picture left; a tilt up moves it down
        shift = self.commanded_shift.update(
            None if measured is None else (float(measured[0]), float(measured[1])),
            (-pan * width / 2, tilt * height / 2),
            taken,
        )

        self.ptz_metrics.measuring_failed.value = int(self.commanded_shift.failed)

        if self.commanded_shift.by_command and (pan or tilt):
            logger.debug(
                f"{self.camera_config.name}: Motion estimator follows the "
                f"commanded movement: {shift[0]:.0f}, {shift[1]:.0f}"
            )

        return TranslationTransformation(np.array(shift))


class PtzAutoTrackerThread(threading.Thread):
    def __init__(
        self,
        config: FrigateConfig,
        onvif: OnvifController,
        ptz_metrics: dict[str, PTZMetrics],
        dispatcher: Dispatcher,
        stop_event: MpEvent,
    ) -> None:
        super().__init__(name="ptz_autotracker")
        self.ptz_autotracker = PtzAutoTracker(
            config, onvif, ptz_metrics, dispatcher, stop_event
        )
        self.stop_event = stop_event
        self.config = config

    def run(self):
        while not self.stop_event.wait(1):
            self.ptz_autotracker.check_for_updates()

            for camera, camera_config in list(self.config.cameras.items()):
                if not camera_config.enabled:
                    continue

                if camera_config.onvif.autotracking.enabled:
                    future = asyncio.run_coroutine_threadsafe(
                        self.ptz_autotracker.camera_maintenance(camera),
                        self.ptz_autotracker.onvif.loop,
                    )
                    # Wait for the coroutine to complete
                    future.result()
                else:
                    # disabled dynamically by mqtt
                    if self.ptz_autotracker.tracked_object.get(camera):
                        self.ptz_autotracker.tracked_object[camera] = None
                        self.ptz_autotracker.tracked_object_history[camera].clear()

        self.ptz_autotracker.config_subscriber.stop()
        logger.info("Exiting autotracker...")


# zoom changes smaller than this fraction of the current zoom are not worth a move
TRACKING_ZOOM_MIN_CHANGE = 0.15
# seconds between zoom commands; the camera needs about 1.3 s to settle
TRACKING_ZOOM_IN_INTERVAL = 2.0
TRACKING_ZOOM_OUT_INTERVAL = 0.4
# the most extra view the movement lookahead may ask for, in frame half widths
TRACKING_ZOOM_MAX_LEAD = 0.5


def tracking_zoom_target(
    box_height: float,
    pan_error: float,
    tilt_error: float,
    head_room: float,
    lead: float,
    zoom_config: TrackingZoomConfig,
) -> int:
    """Zoom position that frames the tracked object in the camera's zoom stream.

    The zoom stream shows the middle 1000 / zoom of the wide frame on both
    axes, so two limits apply. The framed part of the object should fill the
    wanted share of the zoomed frame, and the aim point, with the top of the
    object above it and the distance the object is about to move, must stay
    inside the zoomed view. The second limit zooms out as far as the whole wide
    view when the camera has not caught up with the object yet.

    Args:
        box_height: Object height as a fraction of the wide frame height.
        pan_error: Horizontal offset of the aim point from the frame center,
            where 1.0 is the frame edge.
        tilt_error: Vertical offset of the aim point, in the same unit.
        head_room: Distance from the aim point up to the top of the object, in
            the vertical unit.
        lead: Distance the object is expected to move before the camera reacts.
        zoom_config: Zoom limits and framing.

    Returns:
        The zoom position in camera units (1000 is 1x).
    """
    size_zoom = (
        1000
        * zoom_config.frame_fill
        / (zoom_config.body_fraction * max(box_height, 0.01))
    )
    needed_view = (
        max(abs(pan_error), abs(tilt_error) + head_room) + zoom_config.margin + lead
    )
    error_zoom = 1000 / max(needed_view, 0.01)
    upper = max(zoom_config.max, zoom_config.min)
    return int(min(max(min(size_zoom, error_zoom), zoom_config.min), upper))


class PtzAutoTracker:
    def __init__(
        self,
        config: FrigateConfig,
        onvif: OnvifController,
        ptz_metrics: PTZMetrics,
        dispatcher: Dispatcher,
        stop_event: MpEvent,
    ) -> None:
        self.config = config
        self.onvif = onvif
        self.ptz_metrics = ptz_metrics
        self.dispatcher = dispatcher
        self.stop_event = stop_event
        self.tracked_object: dict[str, object] = {}
        self.tracked_object_history: dict[str, object] = {}
        self.tracked_object_metrics: dict[str, object] = {}
        self.object_types: dict[str, object] = {}
        self.required_zones: dict[str, object] = {}
        self.move_queues: dict[str, object] = {}
        self.move_queue_locks: dict[str, object] = {}
        self.move_threads: dict[str, object] = {}
        self.autotracker_init: dict[str, object] = {}
        self.move_metrics: dict[str, object] = {}
        self.calibrating: dict[str, object] = {}
        self.intercept: dict[str, object] = {}
        self.move_coefficients: dict[str, object] = {}
        self.zoom_time: dict[str, float] = {}
        self.zoom_factor: dict[str, object] = {}
        # per camera state of the zoom stream and clip of a tracking session
        self.tracking_zoom: dict[str, dict] = {}
        self.clip_recorders: dict[str, TrackingClipRecorder] = {}
        self.session_subject: dict[str, str] = {}
        # continuous tracking: one follower per camera, its lock, the time
        # until which a tilt step keeps the pan on hold, and its watchdog
        self.followers: dict[str, PanFollower] = {}
        self.follow_locks: dict[str, threading.Lock] = {}
        self.follow_hold: dict[str, float] = {}
        self.follow_tilt_ready: dict[str, float] = {}
        self.follow_watchdogs: dict[str, Any] = {}
        # where the tracked object was during the session, for the follow clip
        self.session_path: dict[str, list[tuple[float, ...]]] = {}

        self.config_subscriber = CameraConfigUpdateSubscriber(
            self.config,
            self.config.cameras,
            [
                CameraConfigUpdateEnum.add,
                CameraConfigUpdateEnum.autotracking,
                CameraConfigUpdateEnum.onvif,
            ],
        )

        # if cam is set to autotrack, onvif should be set up
        for camera, camera_config in self.config.cameras.items():
            if not camera_config.enabled:
                continue

            self.autotracker_init[camera] = False
            if (
                camera_config.onvif.autotracking.enabled
                and camera_config.onvif.autotracking.enabled_in_config
            ):
                future = asyncio.run_coroutine_threadsafe(
                    self._autotracker_setup(camera_config, camera), self.onvif.loop
                )
                # Wait for the coroutine to complete
                future.result()

    def check_for_updates(self) -> None:
        """Apply camera config updates and mirror autotracking state to ptz metrics.

        The camera processes read autotracker_enabled rather than the config, so it
        has to follow every path that can change autotracking, not just the mqtt
        toggle that writes it directly.
        """
        updates = self.config_subscriber.check_for_updates()

        for cameras in updates.values():
            for camera in cameras:
                camera_config = self.config.cameras.get(camera)
                metrics = self.ptz_metrics.get(camera)

                # a camera added at runtime gets its metrics from the maintainer on
                # another thread, which seeds them from this same config value
                if camera_config is None or metrics is None:
                    continue

                metrics.autotracker_enabled.value = (
                    camera_config.onvif.autotracking.enabled
                )

    async def _autotracker_setup(self, camera_config: CameraConfig, camera: str):
        logger.debug(f"{camera}: Autotracker init")

        self.object_types[camera] = camera_config.onvif.autotracking.track
        self.required_zones[camera] = camera_config.onvif.autotracking.required_zones
        self.zoom_factor[camera] = camera_config.onvif.autotracking.zoom_factor

        self.tracked_object[camera] = None
        self.tracked_object_history[camera] = deque(
            maxlen=round(camera_config.detect.fps * 1.5)
        )
        self.tracked_object_metrics[camera] = {
            "max_target_box": AUTOTRACKING_MAX_AREA_RATIO
            ** (1 / self.zoom_factor[camera])
        }

        self.calibrating[camera] = False
        self.move_metrics[camera] = []
        self.intercept[camera] = None
        self.move_coefficients[camera] = []

        self.move_queues[camera] = asyncio.Queue()
        self.move_queue_locks[camera] = asyncio.Lock()

        # handle onvif constructor failing due to no connection
        if camera not in self.onvif.cams:
            logger.warning(
                f"Disabling autotracking for {camera}: onvif connection failed"
            )
            camera_config.onvif.autotracking.enabled = False
            self.ptz_metrics[camera].autotracker_enabled.value = False
            return

        if not self.onvif.cams[camera]["init"]:
            if not await self.onvif._init_onvif(camera):
                logger.warning(
                    f"Disabling autotracking for {camera}: Unable to initialize onvif"
                )
                camera_config.onvif.autotracking.enabled = False
                self.ptz_metrics[camera].autotracker_enabled.value = False
                return

            if "pt-r-fov" not in self.onvif.cams[camera]["features"]:
                logger.warning(
                    f"Disabling autotracking for {camera}: FOV relative movement not supported"
                )
                camera_config.onvif.autotracking.enabled = False
                self.ptz_metrics[camera].autotracker_enabled.value = False
                return

            move_status_supported = await self.onvif.get_service_capabilities(camera)

            if not (
                isinstance(move_status_supported, bool) and move_status_supported
            ) and not (
                isinstance(move_status_supported, str)
                and move_status_supported.lower() == "true"
            ):
                logger.warning(
                    f"Disabling autotracking for {camera}: ONVIF MoveStatus not supported"
                )
                camera_config.onvif.autotracking.enabled = False
                self.ptz_metrics[camera].autotracker_enabled.value = False
                return

        if self.onvif.cams[camera]["init"]:
            await self.onvif.get_camera_status(camera)

            # movement queue with asyncio on OnvifController loop
            asyncio.run_coroutine_threadsafe(
                self._process_move_queue(camera), self.onvif.loop
            )

            if camera_config.onvif.autotracking.movement_weights:
                if len(camera_config.onvif.autotracking.movement_weights) == 6:
                    camera_config.onvif.autotracking.movement_weights = [
                        float(val)
                        for val in camera_config.onvif.autotracking.movement_weights
                    ]
                    self.ptz_metrics[
                        camera
                    ].min_zoom.value = (
                        camera_config.onvif.autotracking.movement_weights[0]
                    )
                    self.ptz_metrics[
                        camera
                    ].max_zoom.value = (
                        camera_config.onvif.autotracking.movement_weights[1]
                    )
                    self.intercept[camera] = (
                        camera_config.onvif.autotracking.movement_weights[2]
                    )
                    self.move_coefficients[camera] = (
                        camera_config.onvif.autotracking.movement_weights[3:5]
                    )
                    self.zoom_time[camera] = (
                        camera_config.onvif.autotracking.movement_weights[5]
                    )
                else:
                    camera_config.onvif.autotracking.enabled = False
                    self.ptz_metrics[camera].autotracker_enabled.value = False
                    logger.warning(
                        f"Autotracker recalibration is required for {camera}. Disabling autotracking."
                    )

            if camera_config.onvif.autotracking.calibrate_on_startup:
                await self._calibrate_camera(camera)

        self.ptz_metrics[camera].tracking_active.clear()
        self.dispatcher.publish(f"{camera}/ptz_autotracker/active", "OFF", retain=False)
        self.autotracker_init[camera] = True

        # clips that begin before their trigger need their buffers running now
        self._clip_recorder(camera)

    def _write_config(self, camera):
        config_file = find_config_file()

        logger.debug(
            f"{camera}: Writing new config with autotracker motion coefficients: {self.config.cameras[camera].onvif.autotracking.movement_weights}"
        )

        update_yaml_file_bulk(
            config_file,
            {
                f"cameras.{camera}.onvif.autotracking.movement_weights": self.config.cameras[
                    camera
                ].onvif.autotracking.movement_weights
            },
        )

    async def _calibrate_camera(self, camera):
        # move the camera from the preset in steps and measure the time it takes to move that amount
        # this will allow us to predict movement times with a simple linear regression
        # start with 0 so we can determine a baseline (to be used as the intercept in the regression calc)
        # TODO: take zooming into account too
        num_steps = 30
        step_sizes = np.linspace(0, 1, num_steps)
        zoom_in_values = []
        zoom_out_values = []

        self.calibrating[camera] = True

        logger.info(f"Camera calibration for {camera} in progress")

        # zoom levels test
        self.zoom_time[camera] = 0

        if (
            self.config.cameras[camera].onvif.autotracking.zooming
            != ZoomingModeEnum.disabled
        ):
            logger.info(f"Calibration for {camera} in progress: 0% complete")

            for i in range(2):
                # absolute move to 0 - fully zoomed out
                await self.onvif._zoom_absolute(
                    camera,
                    self.onvif.cams[camera]["absolute_zoom_range"]["XRange"]["Min"],
                    1,
                )

                while not self.ptz_metrics[camera].motor_stopped.is_set():
                    await self.onvif.get_camera_status(camera)

                zoom_out_values.append(self.ptz_metrics[camera].zoom_level.value)

                await self.onvif._zoom_absolute(
                    camera,
                    self.onvif.cams[camera]["absolute_zoom_range"]["XRange"]["Max"],
                    1,
                )

                while not self.ptz_metrics[camera].motor_stopped.is_set():
                    await self.onvif.get_camera_status(camera)

                zoom_in_values.append(self.ptz_metrics[camera].zoom_level.value)

                if (
                    self.config.cameras[camera].onvif.autotracking.zooming
                    == ZoomingModeEnum.relative
                ):
                    # relative move to -0.01
                    await self.onvif._move_relative(
                        camera,
                        0,
                        0,
                        -1e-2,
                        1,
                    )

                    while not self.ptz_metrics[camera].motor_stopped.is_set():
                        await self.onvif.get_camera_status(camera)

                    zoom_out_values.append(self.ptz_metrics[camera].zoom_level.value)

                    zoom_start_time = time.time()
                    # relative move to 0.01
                    await self.onvif._move_relative(
                        camera,
                        0,
                        0,
                        1e-2,
                        1,
                    )

                    while not self.ptz_metrics[camera].motor_stopped.is_set():
                        await self.onvif.get_camera_status(camera)

                    zoom_stop_time = time.time()

                    full_relative_start_time = time.time()

                    await self.onvif._move_relative(
                        camera,
                        -1,
                        -1,
                        -1e-2,
                        1,
                    )

                    while not self.ptz_metrics[camera].motor_stopped.is_set():
                        await self.onvif.get_camera_status(camera)

                    full_relative_stop_time = time.time()

                    await self.onvif._move_relative(
                        camera,
                        1,
                        1,
                        1e-2,
                        1,
                    )

                    while not self.ptz_metrics[camera].motor_stopped.is_set():
                        await self.onvif.get_camera_status(camera)

                    self.zoom_time[camera] = (
                        full_relative_stop_time - full_relative_start_time
                    ) - (zoom_stop_time - zoom_start_time)

                    zoom_in_values.append(self.ptz_metrics[camera].zoom_level.value)

            self.ptz_metrics[camera].max_zoom.value = max(zoom_in_values)
            self.ptz_metrics[camera].min_zoom.value = min(zoom_out_values)

            logger.debug(
                f"{camera}: Calibration values: max zoom: {self.ptz_metrics[camera].max_zoom.value}, min zoom: {self.ptz_metrics[camera].min_zoom.value}, zoom time: {self.zoom_time[camera]}"
            )

        else:
            self.ptz_metrics[camera].max_zoom.value = 1
            self.ptz_metrics[camera].min_zoom.value = 0

        await self.onvif._move_to_preset(
            camera,
            self.config.cameras[camera].onvif.autotracking.return_preset.lower(),
        )
        self.ptz_metrics[camera].reset.set()
        self.ptz_metrics[camera].motor_stopped.clear()

        # Wait until the camera finishes moving
        while not self.ptz_metrics[camera].motor_stopped.is_set():
            await self.onvif.get_camera_status(camera)

        for step in range(num_steps):
            pan = step_sizes[step]
            tilt = step_sizes[step]

            start_time = time.time()
            await self.onvif._move_relative(camera, pan, tilt, 0, 1)

            # Wait until the camera finishes moving
            while not self.ptz_metrics[camera].motor_stopped.is_set():
                await self.onvif.get_camera_status(camera)
            stop_time = time.time()

            self.move_metrics[camera].append(
                {
                    "pan": pan,
                    "tilt": tilt,
                    "start_timestamp": start_time,
                    "end_timestamp": stop_time,
                }
            )

            await self.onvif._move_to_preset(
                camera,
                self.config.cameras[camera].onvif.autotracking.return_preset.lower(),
            )
            self.ptz_metrics[camera].reset.set()
            self.ptz_metrics[camera].motor_stopped.clear()

            # Wait until the camera finishes moving
            while not self.ptz_metrics[camera].motor_stopped.is_set():
                await self.onvif.get_camera_status(camera)

            logger.info(
                f"Calibration for {camera} in progress: {round((step / num_steps) * 100)}% complete"
            )

        self.calibrating[camera] = False

        logger.info(f"Calibration for {camera} complete")

        # calculate and save new intercept and coefficients
        self._calculate_move_coefficients(camera, True)

    def _calculate_move_coefficients(self, camera, calibration=False):
        # calculate new coefficients when we have 50 more new values. Save up to 500
        if calibration or (
            len(self.move_metrics[camera]) % 50 == 0
            and len(self.move_metrics[camera]) != 0
            and len(self.move_metrics[camera]) <= AUTOTRACKING_MAX_MOVE_METRICS
        ):
            X = np.array(
                [abs(d["pan"]) + abs(d["tilt"]) for d in self.move_metrics[camera]]
            )
            y = np.array(
                [
                    d["end_timestamp"] - d["start_timestamp"]
                    for d in self.move_metrics[camera]
                ]
            )

            # simple linear regression with intercept
            X_with_intercept = np.column_stack((np.ones(X.shape[0]), X))
            coefficients = np.linalg.lstsq(X_with_intercept, y, rcond=None)[0]

            intercept, slope = coefficients

            # Define reasonable bounds for PTZ movement times
            MIN_MOVEMENT_TIME = 0.1  # Minimum time for any movement (100ms)
            MAX_MOVEMENT_TIME = 10.0  # Maximum time for any movement
            MAX_SLOPE = 2.0  # Maximum seconds per unit of movement

            coefficients_valid = (
                MIN_MOVEMENT_TIME <= intercept <= MAX_MOVEMENT_TIME
                and 0 < slope <= MAX_SLOPE
            )

            if not coefficients_valid:
                logger.warning(
                    f"{camera}: Autotracking calibration failed. See the Frigate documentation."
                )
                return False

            # If coefficients are valid, proceed with updates
            self.move_coefficients[camera] = coefficients

            # only assign a new intercept if we're calibrating
            if calibration:
                self.intercept[camera] = y[0]

            # write the min zoom, max zoom, intercept, and coefficients
            # back to the config file as a comma separated string
            self.config.cameras[camera].onvif.autotracking.movement_weights = ", ".join(
                str(v)
                for v in [
                    self.ptz_metrics[camera].min_zoom.value,
                    self.ptz_metrics[camera].max_zoom.value,
                    self.intercept[camera],
                    *self.move_coefficients[camera],
                    self.zoom_time[camera],
                ]
            )

            logger.debug(
                f"{camera}: New regression parameters - intercept: {self.intercept[camera]}, coefficients: {self.move_coefficients[camera]}"
            )

            self._write_config(camera)

    def _predict_movement_time(self, camera, pan, tilt):
        combined_movement = abs(pan) + abs(tilt)
        input_data = np.array([self.intercept[camera], combined_movement])

        return np.dot(self.move_coefficients[camera], input_data)

    def _predict_area_after_time(self, camera, time):
        return np.dot(
            self.tracked_object_metrics[camera]["area_coefficients"],
            [self.tracked_object_history[camera][-1]["frame_time"] + time],
        )

    def _calculate_tracked_object_metrics(self, camera, obj):
        def remove_outliers(data):
            areas = [item["area"] for item in data]

            Q1 = np.percentile(areas, 25)
            Q3 = np.percentile(areas, 75)
            IQR = Q3 - Q1
            lower_bound = Q1 - 1.5 * IQR
            upper_bound = Q3 + 1.5 * IQR

            filtered_data = [
                item for item in data if lower_bound <= item["area"] <= upper_bound
            ]

            # Find and log the removed values
            removed_values = [item for item in data if item not in filtered_data]
            logger.debug(f"{camera}: Removed area outliers: {removed_values}")

            return filtered_data

        camera_config = self.config.cameras[camera]
        camera_width = camera_config.frame_shape[1]
        camera_height = camera_config.frame_shape[0]

        # Extract areas and calculate weighted average
        # grab the largest dimension of the bounding box and create a square from that
        # Filter out the initial frame and use a recent time window
        current_time = obj.obj_data["frame_time"]
        time_window = 1.5  # seconds
        history = [
            entry
            for entry in self.tracked_object_history[camera]
            if not entry.get("is_initial_frame", False)
            and current_time - entry["frame_time"] <= time_window
        ]
        if not history:  # Fallback to latest if no recent entries
            history = [self.tracked_object_history[camera][-1]]

        areas = [
            {
                "frame_time": entry["frame_time"],
                "box": entry["box"],
                "area": max(
                    entry["box"][2] - entry["box"][0], entry["box"][3] - entry["box"][1]
                )
                ** 2,
            }
            for entry in history
        ]

        filtered_areas = remove_outliers(areas) if len(areas) > 3 else areas

        # Filter entries that are not touching the frame edge
        filtered_areas_not_touching_edge = [
            entry
            for entry in filtered_areas
            if self._touching_frame_edges(camera, entry["box"]) == 0
        ]

        # Calculate regression for area change predictions
        if len(filtered_areas_not_touching_edge):
            X = np.array(
                [item["frame_time"] for item in filtered_areas_not_touching_edge]
            )
            y = np.array([item["area"] for item in filtered_areas_not_touching_edge])

            self.tracked_object_metrics[camera]["area_coefficients"] = np.linalg.lstsq(
                X.reshape(-1, 1), y, rcond=None
            )[0]
        else:
            self.tracked_object_metrics[camera]["area_coefficients"] = np.array([0])

        weights = np.arange(1, len(filtered_areas) + 1)
        weighted_area = np.average(
            [item["area"] for item in filtered_areas], weights=weights
        )

        self.tracked_object_metrics[camera]["target_box"] = (
            weighted_area / (camera_width * camera_height)
        ) ** self.zoom_factor[camera]

        if "original_target_box" not in self.tracked_object_metrics[camera]:
            self.tracked_object_metrics[camera]["original_target_box"] = (
                self.tracked_object_metrics[camera]["target_box"]
            )

        (
            self.tracked_object_metrics[camera]["valid_velocity"],
            self.tracked_object_metrics[camera]["velocity"],
        ) = self._get_valid_velocity(camera, obj)
        self.tracked_object_metrics[camera]["distance"] = self._get_distance_threshold(
            camera, obj
        )

        aim_x, aim_y = self._aim_point(camera, obj.obj_data["box"])
        centroid_distance = np.linalg.norm(
            [
                aim_x - camera_config.detect.width / 2,
                aim_y - camera_config.detect.height / 2,
            ]
        )

        logger.debug(f"{camera}: Centroid distance: {centroid_distance}")

        self.tracked_object_metrics[camera]["below_distance_threshold"] = (
            centroid_distance < self.tracked_object_metrics[camera]["distance"]
        )

        aim_tolerance = camera_config.onvif.autotracking.aim_tolerance

        if aim_tolerance is not None:
            # the pixel distance above is far more forgiving vertically than
            # horizontally on a wide frame, so also hold each axis on its own
            pan_error, tilt_error = self._aim_error(camera, obj.obj_data["box"])

            if max(abs(pan_error), abs(tilt_error)) >= aim_tolerance:
                self.tracked_object_metrics[camera]["below_distance_threshold"] = False

    async def _process_move_queue(self, camera):
        move_queue = self.move_queues[camera]

        while not self.stop_event.is_set():
            try:
                # Asynchronously wait for move data with a timeout
                move_data = await asyncio.wait_for(move_queue.get(), timeout=0.1)
            except TimeoutError:
                continue

            async with self.move_queue_locks[camera]:
                frame_time, pan, tilt, zoom = move_data

                # if we're receiving move requests during a PTZ move, ignore them
                if ptz_moving_at_frame_time(
                    frame_time,
                    self.ptz_metrics[camera].start_time.value,
                    self.ptz_metrics[camera].stop_time.value,
                ):
                    logger.debug(
                        f"{camera}: Move queue: PTZ moving, dequeueing move request - frame time: {frame_time}, final pan: {pan}, final tilt: {tilt}, final zoom: {zoom}"
                    )
                    continue

                else:
                    if (
                        self.config.cameras[camera].onvif.autotracking.zooming
                        == ZoomingModeEnum.relative
                    ):
                        await self.onvif._move_relative(camera, pan, tilt, zoom, 1)
                    else:
                        if pan != 0 or tilt != 0:
                            await self.onvif._move_relative(camera, pan, tilt, 0, 1)

                            # Wait until the camera finishes moving
                            while not self.ptz_metrics[camera].motor_stopped.is_set():
                                await self.onvif.get_camera_status(camera)

                        if (
                            zoom > 0
                            and self.ptz_metrics[camera].zoom_level.value != zoom
                        ):
                            await self.onvif._zoom_absolute(camera, zoom, 1)

                    # Wait until the camera finishes moving
                    while not self.ptz_metrics[camera].motor_stopped.is_set():
                        await self.onvif.get_camera_status(camera)

                    if self.config.cameras[camera].onvif.autotracking.movement_weights:
                        logger.debug(
                            f"{camera}: Predicted movement time: {self._predict_movement_time(camera, pan, tilt)}"
                        )
                        logger.debug(
                            f"{camera}: Actual movement time: {self.ptz_metrics[camera].stop_time.value - self.ptz_metrics[camera].start_time.value}"
                        )

                    # save metrics for better estimate calculations
                    if (
                        self.intercept[camera] is not None
                        and len(self.move_metrics[camera])
                        < AUTOTRACKING_MAX_MOVE_METRICS
                        and (pan != 0 or tilt != 0)
                        and self.config.cameras[
                            camera
                        ].onvif.autotracking.calibrate_on_startup
                    ):
                        logger.debug(f"{camera}: Adding new values to move metrics")
                        self.move_metrics[camera].append(
                            {
                                "pan": pan,
                                "tilt": tilt,
                                "start_timestamp": self.ptz_metrics[
                                    camera
                                ].start_time.value,
                                "end_timestamp": self.ptz_metrics[
                                    camera
                                ].stop_time.value,
                            }
                        )

                    # calculate new coefficients if we have enough data
                    self._calculate_move_coefficients(camera)

        # Clean up the queue on exit
        while not move_queue.empty():
            await move_queue.get()

    def _enqueue_move(self, camera, frame_time, pan, tilt, zoom):
        def split_value(value, suppress_diff=True):
            clipped = np.clip(value, -1, 1)

            # don't make small movements
            if -0.05 < clipped < 0.05 and suppress_diff:
                diff = 0.0
            else:
                diff = value - clipped

            return clipped, diff

        if (
            frame_time > self.ptz_metrics[camera].start_time.value
            and frame_time > self.ptz_metrics[camera].stop_time.value
            and not self.move_queue_locks[camera].locked()
        ):
            # we can split up any large moves caused by velocity estimated movements if necessary
            # get an excess amount and assign it instead of 0 below
            while pan != 0 or tilt != 0 or zoom != 0:
                pan, _ = split_value(pan)
                tilt, _ = split_value(tilt)
                zoom, _ = split_value(zoom, False)

                logger.debug(
                    f"{camera}: Enqueue movement for frame time: {frame_time} pan: {pan}, tilt: {tilt}, zoom: {zoom}"
                )
                move_data = (frame_time, pan, tilt, zoom)
                self.onvif.loop.call_soon_threadsafe(
                    self.move_queues[camera].put_nowait, move_data
                )

                # reset values to not split up large movements
                pan = 0
                tilt = 0
                zoom = 0

    def _touching_frame_edges(self, camera, box):
        camera_config = self.config.cameras[camera]
        camera_width = camera_config.frame_shape[1]
        camera_height = camera_config.frame_shape[0]
        bb_left, bb_top, bb_right, bb_bottom = box

        edge_threshold = AUTOTRACKING_ZOOM_EDGE_THRESHOLD

        return int(
            (bb_left < edge_threshold * camera_width)
            + (bb_right > (1 - edge_threshold) * camera_width)
            + (bb_top < edge_threshold * camera_height)
            + (bb_bottom > (1 - edge_threshold) * camera_height)
        )

    def _get_valid_velocity(self, camera, obj):
        # returns a tuple and euclidean distance if the estimated velocity is valid
        # if invalid, returns [0, 0] and -1
        camera_config = self.config.cameras[camera]
        camera_width = camera_config.frame_shape[1]
        camera_height = camera_config.frame_shape[0]
        camera_fps = camera_config.detect.fps

        # estimate_velocity is a numpy array of bbox top,left and bottom,right velocities
        velocities = obj.obj_data["estimate_velocity"]
        logger.debug(
            f"{camera}: Velocity (Norfair): {tuple(np.round(velocities).flatten().astype(int))}"
        )

        # if we are close enough to zero, return right away
        if np.all(np.round(velocities) == 0):
            return True, np.zeros((4,))

        # Thresholds
        x_mags_thresh = camera_width / camera_fps / 2
        y_mags_thresh = camera_height / camera_fps / 2
        dir_thresh = 0.93
        delta_thresh = 20
        var_thresh = 10

        # Check magnitude
        x_mags = np.abs(velocities[:, 0])
        y_mags = np.abs(velocities[:, 1])
        invalid_x_mags = np.any(x_mags > x_mags_thresh)
        invalid_y_mags = np.any(y_mags > y_mags_thresh)

        # Check delta
        delta = np.abs(velocities[0] - velocities[1])
        invalid_delta = np.any(delta > delta_thresh)

        # Check variance
        stdev_list = np.std(velocities, axis=0)
        high_variances = np.any(stdev_list > var_thresh)

        # Check direction difference
        velocities = np.round(velocities)
        invalid_dirs = False
        if np.all(np.linalg.norm(velocities, axis=1)):
            cosine_sim = np.dot(velocities[0], velocities[1]) / (
                np.linalg.norm(velocities[0]) * np.linalg.norm(velocities[1])
            )
            dir_thresh = 0.6 if np.all(delta < delta_thresh / 2) else dir_thresh
            invalid_dirs = cosine_sim < dir_thresh

        # Combine
        invalid = (
            invalid_x_mags
            or invalid_y_mags
            or invalid_dirs
            or invalid_delta
            or high_variances
        )

        if invalid:
            logger.debug(
                f"{camera}: Invalid velocity: {tuple(np.round(velocities, 2).flatten().astype(int))}: Invalid because: %s",
                ", ".join(
                    [
                        var_name
                        for var_name, is_invalid in [
                            ("invalid_x_mags", invalid_x_mags),
                            ("invalid_y_mags", invalid_y_mags),
                            ("invalid_dirs", invalid_dirs),
                            ("invalid_delta", invalid_delta),
                            ("high_variances", high_variances),
                        ]
                        if is_invalid
                    ]
                ),
            )
            # invalid velocity
            return False, np.zeros((4,))
        else:
            logger.debug(f"{camera}: Valid velocity ")
            return True, velocities.flatten()

    def _aim_point(self, camera: str, box) -> tuple[float, float]:
        """Return the pixel in a bounding box that tracking keeps centered.

        Args:
            camera: The camera being tracked on.
            box: The object's bounding box as (x_min, y_min, x_max, y_max).

        Returns:
            The (x, y) aim point in detect frame pixels.
        """
        aim_x = (box[0] + box[2]) / 2

        if self.config.cameras[camera].onvif.autotracking.aim == AutotrackAimEnum.head:
            return aim_x, box[1] + AUTOTRACKING_HEAD_FRACTION * (box[3] - box[1])

        return aim_x, (box[1] + box[3]) / 2

    def _aim_error(self, camera: str, box) -> tuple[float, float]:
        """Offset of a box's aim point from the frame center on each axis.

        Returns:
            Pan and tilt offsets where 1.0 is the frame edge; right and up are
            positive.
        """
        camera_config = self.config.cameras[camera]
        aim_x, aim_y = self._aim_point(camera, box)
        return (
            (aim_x / camera_config.detect.width - 0.5) * 2,
            (0.5 - aim_y / camera_config.detect.height) * 2,
        )

    def _get_distance_threshold(self, camera: str, obj: TrackedObject):
        # Returns true if Euclidean distance from object to center of frame is
        # less than 10% of the of the larger dimension (width or height) of the frame,
        # multiplied by a scaling factor for object size.
        # Distance is increased if object is not moving to prevent small ptz moves
        # Adjusting this percentage slightly lower will effectively cause the camera to move
        # more often to keep the object in the center. Raising the percentage will cause less
        # movement and will be more flexible with objects not quite being centered.
        # TODO: there's probably a better way to approach this
        camera_config = self.config.cameras[camera]

        obj_width = obj.obj_data["box"][2] - obj.obj_data["box"][0]
        obj_height = obj.obj_data["box"][3] - obj.obj_data["box"][1]

        max_obj = max(obj_width, obj_height)
        max_frame = (
            camera_config.detect.width
            if max_obj == obj_width
            else camera_config.detect.height
        )

        # larger objects should lower the threshold, smaller objects should raise it
        scaling_factor = 1 - np.log(max_obj / max_frame)

        percentage = (
            0.08
            if camera_config.onvif.autotracking.movement_weights
            and self.tracked_object_metrics[camera]["valid_velocity"]
            else 0.03
        )
        distance_threshold = percentage * max_frame * scaling_factor

        aim_tolerance = camera_config.onvif.autotracking.aim_tolerance

        if aim_tolerance is not None:
            # a second lens with a narrower view needs the object held tighter
            distance_threshold = min(
                distance_threshold, aim_tolerance * camera_config.detect.width / 2
            )

        logger.debug(f"{camera}: Distance threshold: {distance_threshold}")

        return distance_threshold

    def _should_zoom_in(
        self, camera: str, obj: TrackedObject, box, predicted_time, debug_zooming=False
    ):
        # returns True if we should zoom in, False if we should zoom out, None to do nothing
        camera_config = self.config.cameras[camera]
        camera_width = camera_config.frame_shape[1]
        camera_height = camera_config.frame_shape[0]
        camera_fps = camera_config.detect.fps

        average_velocity = self.tracked_object_metrics[camera]["velocity"]

        bb_left, bb_top, bb_right, bb_bottom = box

        # calculate a velocity threshold based on movement coefficients if available
        if camera_config.onvif.autotracking.movement_weights:
            predicted_movement_time = self._predict_movement_time(camera, 1, 1)
            velocity_threshold_x = camera_width / predicted_movement_time / camera_fps
            velocity_threshold_y = camera_height / predicted_movement_time / camera_fps
        else:
            # use a generic velocity threshold
            velocity_threshold_x = camera_width * 0.02
            velocity_threshold_y = camera_height * 0.02

        # return a count of the number of frame edges the bounding box is touching
        touching_frame_edges = self._touching_frame_edges(camera, box)

        # make sure object is centered in the frame
        below_distance_threshold = self.tracked_object_metrics[camera][
            "below_distance_threshold"
        ]

        below_dimension_threshold = (bb_right - bb_left) <= camera_width * (
            self.zoom_factor[camera] + 0.1
        ) and (bb_bottom - bb_top) <= camera_height * (self.zoom_factor[camera] + 0.1)

        # ensure object is not moving quickly
        below_velocity_threshold = np.all(
            np.abs(average_velocity)
            < np.tile([velocity_threshold_x, velocity_threshold_y], 2)
        ) or np.all(average_velocity == 0)

        if not predicted_time:
            calculated_target_box = self.tracked_object_metrics[camera]["target_box"]
        else:
            calculated_target_box = self.tracked_object_metrics[camera][
                "target_box"
            ] + self._predict_area_after_time(camera, predicted_time) / (
                camera_width * camera_height
            )

        below_area_threshold = (
            calculated_target_box
            < self.tracked_object_metrics[camera]["max_target_box"]
        )

        # introduce some hysteresis to prevent a yo-yo zooming effect
        zoom_out_hysteresis = (
            calculated_target_box
            > self.tracked_object_metrics[camera]["max_target_box"]
            * AUTOTRACKING_ZOOM_OUT_HYSTERESIS
        )
        zoom_in_hysteresis = (
            calculated_target_box
            < self.tracked_object_metrics[camera]["max_target_box"]
            * AUTOTRACKING_ZOOM_IN_HYSTERESIS
        )

        at_max_zoom = (
            self.ptz_metrics[camera].zoom_level.value
            == self.ptz_metrics[camera].max_zoom.value
        )
        at_min_zoom = (
            self.ptz_metrics[camera].zoom_level.value
            == self.ptz_metrics[camera].min_zoom.value
        )

        # debug zooming
        if debug_zooming:
            logger.debug(
                f"{camera}: Zoom test: touching edges: count: {touching_frame_edges} left: {bb_left < AUTOTRACKING_ZOOM_EDGE_THRESHOLD * camera_width}, right: {bb_right > (1 - AUTOTRACKING_ZOOM_EDGE_THRESHOLD) * camera_width}, top: {bb_top < AUTOTRACKING_ZOOM_EDGE_THRESHOLD * camera_height}, bottom: {bb_bottom > (1 - AUTOTRACKING_ZOOM_EDGE_THRESHOLD) * camera_height}"
            )
            logger.debug(
                f"{camera}: Zoom test: below distance threshold: {(below_distance_threshold)}"
            )
            logger.debug(
                f"{camera}: Zoom test: below area threshold: {(below_area_threshold)} target: {self.tracked_object_metrics[camera]['target_box']}, calculated: {calculated_target_box}, max: {self.tracked_object_metrics[camera]['max_target_box']}"
            )
            logger.debug(
                f"{camera}: Zoom test: below dimension threshold: {below_dimension_threshold} width: {bb_right - bb_left}, max width: {camera_width * (self.zoom_factor[camera] + 0.1)}, height: {bb_bottom - bb_top}, max height: {camera_height * (self.zoom_factor[camera] + 0.1)}"
            )
            logger.debug(
                f"{camera}: Zoom test: below velocity threshold: {below_velocity_threshold} velocity x: {abs(average_velocity[0])}, x threshold: {velocity_threshold_x}, velocity y: {abs(average_velocity[1])}, y threshold: {velocity_threshold_y}"
            )
            logger.debug(f"{camera}: Zoom test: at max zoom: {at_max_zoom}")
            logger.debug(f"{camera}: Zoom test: at min zoom: {at_min_zoom}")
            logger.debug(
                f"{camera}: Zoom test: zoom in hysteresis limit: {zoom_in_hysteresis} value: {AUTOTRACKING_ZOOM_IN_HYSTERESIS} original: {self.tracked_object_metrics[camera]['original_target_box']} max: {self.tracked_object_metrics[camera]['max_target_box']} target: {calculated_target_box if calculated_target_box else self.tracked_object_metrics[camera]['target_box']}"
            )
            logger.debug(
                f"{camera}: Zoom test: zoom out hysteresis limit: {zoom_out_hysteresis} value: {AUTOTRACKING_ZOOM_OUT_HYSTERESIS} original: {self.tracked_object_metrics[camera]['original_target_box']} max: {self.tracked_object_metrics[camera]['max_target_box']} target: {calculated_target_box if calculated_target_box else self.tracked_object_metrics[camera]['target_box']}"
            )

        # Zoom in conditions (and)
        if (
            zoom_in_hysteresis
            and touching_frame_edges == 0
            and below_velocity_threshold
            and below_dimension_threshold
            and below_area_threshold
            and not at_max_zoom
        ):
            return True

        # Zoom out conditions (or)
        if (
            (
                zoom_out_hysteresis
                and not at_max_zoom
                and (not below_area_threshold or not below_dimension_threshold)
            )
            or (zoom_out_hysteresis and not below_area_threshold and at_max_zoom)
            or (
                touching_frame_edges == 1
                and (below_distance_threshold or not below_dimension_threshold)
            )
            or touching_frame_edges > 1
            or not below_velocity_threshold
        ) and not at_min_zoom:
            return False

        # Don't zoom at all
        return None

    def _autotrack_move_ptz(self, camera: str, obj: TrackedObject):
        camera_config = self.config.cameras[camera]
        camera_width = camera_config.frame_shape[1]
        camera_height = camera_config.frame_shape[0]
        camera_fps = camera_config.detect.fps
        predicted_movement_time = 0
        zoom_distance = 0

        average_velocity = np.zeros((4,))
        predicted_box = obj.obj_data["box"]
        zoom_predicted_box = obj.obj_data["box"]

        centroid_x, centroid_y = self._aim_point(camera, obj.obj_data["box"])

        # Normalize coordinates. top right of the fov is (1,1), center is (0,0), bottom left is (-1, -1).
        pan = ((centroid_x / camera_width) - 0.5) * 2
        tilt = (0.5 - (centroid_y / camera_height)) * 2

        _, average_velocity = (
            self._get_valid_velocity(camera, obj)
            if "velocity" not in self.tracked_object_metrics[camera]
            else (
                self.tracked_object_metrics[camera]["valid_velocity"],
                self.tracked_object_metrics[camera]["velocity"],
            )
        )

        if (
            camera_config.onvif.autotracking.movement_weights
        ):  # use estimates if we have available coefficients
            predicted_movement_time = self._predict_movement_time(camera, pan, tilt)

            if np.any(average_velocity):
                # this box could exceed the frame boundaries if velocity is high
                # but we'll handle that in _enqueue_move() as two separate moves
                current_box = np.array(obj.obj_data["box"])
                predicted_box = (
                    current_box
                    + camera_fps * predicted_movement_time * average_velocity
                )

                predicted_box = np.round(predicted_box).astype(int)

                centroid_x, centroid_y = self._aim_point(camera, predicted_box)

                # recalculate pan and tilt with new centroid
                pan = ((centroid_x / camera_width) - 0.5) * 2
                tilt = (0.5 - (centroid_y / camera_height)) * 2

            logger.debug(f"{camera}: Original box: {obj.obj_data['box']}")
            logger.debug(f"{camera}: Predicted box: {tuple(predicted_box)}")
            logger.debug(
                f"{camera}: Velocity: {tuple(np.round(average_velocity).flatten().astype(int))}"
            )

        zoom = self._get_zoom_amount(
            camera, obj, predicted_box, predicted_movement_time, debug_zoom=True
        )

        if (
            camera_config.onvif.autotracking.movement_weights
            and camera_config.onvif.autotracking.zooming == ZoomingModeEnum.relative
            and zoom != 0
        ):
            zoom_predicted_movement_time = 0

            if np.any(average_velocity):
                # Calculate the intended change in zoom level
                zoom_change = (1 - abs(zoom)) * (1 if zoom >= 0 else -1)

                # Calculate new zoom level and clamp to [0, 1]
                new_zoom = max(
                    0, min(1, self.ptz_metrics[camera].zoom_level.value + zoom_change)
                )

                # Calculate the actual zoom distance
                zoom_distance = abs(
                    new_zoom - self.ptz_metrics[camera].zoom_level.value
                )

                zoom_predicted_movement_time = zoom_distance * self.zoom_time[camera]

                zoom_predicted_box = (
                    predicted_box
                    + camera_fps * zoom_predicted_movement_time * average_velocity
                )

                zoom_predicted_box = np.round(zoom_predicted_box).astype(int)

                centroid_x, centroid_y = self._aim_point(camera, zoom_predicted_box)

                # recalculate pan and tilt with new centroid
                pan = ((centroid_x / camera_width) - 0.5) * 2
                tilt = (0.5 - (centroid_y / camera_height)) * 2

            logger.debug(
                f"{camera}: Zoom amount: {zoom}, zoom distance: {zoom_distance}, zoom predicted time: {zoom_predicted_movement_time}, zoom predicted box: {tuple(zoom_predicted_box)}"
            )

        self._enqueue_move(camera, obj.obj_data["frame_time"], pan, tilt, zoom)

    def _autotrack_move_zoom_only(self, camera, obj):
        camera_config = self.config.cameras[camera]

        if camera_config.onvif.autotracking.zooming != ZoomingModeEnum.disabled:
            zoom = self._get_zoom_amount(camera, obj, obj.obj_data["box"], 0)

            if zoom != 0:
                self._enqueue_move(camera, obj.obj_data["frame_time"], 0, 0, zoom)

    def _get_zoom_amount(
        self,
        camera: str,
        obj: TrackedObject,
        predicted_box,
        predicted_movement_time,
        debug_zoom=True,
    ):
        camera_config = self.config.cameras[camera]

        # frame width and height
        camera_width = camera_config.frame_shape[1]
        camera_height = camera_config.frame_shape[0]

        zoom = 0
        result = None
        current_zoom_level = self.ptz_metrics[camera].zoom_level.value
        target_box = max(
            obj.obj_data["box"][2] - obj.obj_data["box"][0],
            obj.obj_data["box"][3] - obj.obj_data["box"][1],
        ) ** 2 / (camera_width * camera_height)

        # absolute zooming separately from pan/tilt
        if camera_config.onvif.autotracking.zooming == ZoomingModeEnum.absolute:
            # don't zoom on initial move
            if "target_box" not in self.tracked_object_metrics[camera]:
                zoom = current_zoom_level
            else:
                if (
                    result := self._should_zoom_in(
                        camera,
                        obj,
                        obj.obj_data["box"],
                        predicted_movement_time,
                        debug_zoom,
                    )
                ) is not None:
                    # divide zoom in 10 increments and always zoom out more than in
                    level = (
                        self.ptz_metrics[camera].max_zoom.value
                        - self.ptz_metrics[camera].min_zoom.value
                    ) / 20
                    if result:
                        zoom = min(1.0, current_zoom_level + level)
                    else:
                        zoom = max(0.0, current_zoom_level - 2 * level)

        # relative zooming concurrently with pan/tilt
        if camera_config.onvif.autotracking.zooming == ZoomingModeEnum.relative:
            # this is our initial zoom in on a new object
            if "target_box" not in self.tracked_object_metrics[camera]:
                zoom = target_box ** self.zoom_factor[camera]
                if zoom > self.tracked_object_metrics[camera]["max_target_box"]:
                    zoom = -(1 - zoom)
                logger.debug(
                    f"{camera}: target box: {target_box}, max: {self.tracked_object_metrics[camera]['max_target_box']}, calc zoom: {zoom}"
                )
            else:
                if (
                    result := self._should_zoom_in(
                        camera,
                        obj,
                        predicted_box
                        if camera_config.onvif.autotracking.movement_weights
                        else obj.obj_data["box"],
                        predicted_movement_time,
                        debug_zoom,
                    )
                ) is not None:
                    if predicted_movement_time:
                        calculated_target_box = self.tracked_object_metrics[camera][
                            "target_box"
                        ] + self._predict_area_after_time(
                            camera, predicted_movement_time
                        ) / (camera_width * camera_height)
                        logger.debug(
                            f"{camera}: Zooming prediction: predicted movement time: {predicted_movement_time}, original box: {self.tracked_object_metrics[camera]['target_box']}, calculated box: {calculated_target_box}"
                        )
                    else:
                        calculated_target_box = self.tracked_object_metrics[camera][
                            "target_box"
                        ]
                    # zoom value
                    ratio = (
                        self.tracked_object_metrics[camera]["max_target_box"]
                        / calculated_target_box
                    )
                    zoom = (ratio - 1) / (ratio + 1)
                    logger.debug(
                        f"{camera}: limit: {self.tracked_object_metrics[camera]['max_target_box']}, ratio: {ratio} zoom calculation: {zoom}"
                    )
                    if not result:
                        # zoom out with special condition if zooming out because of velocity, edges, etc.
                        zoom = -(1 - zoom) if zoom > 0 else -(zoom * 2 + 1)
                    if result:
                        # zoom in
                        zoom = 1 - zoom if zoom > 0 else (zoom * 2 + 1)

        logger.debug(f"{camera}: Zooming: {result} Zoom amount: {zoom}")

        return zoom

    def is_autotracking(self, camera: str):
        return self.tracked_object[camera] is not None

    def autotracked_object_region(self, camera: str):
        return self.tracked_object[camera]["region"]

    def autotrack_object(self, camera: str, obj: TrackedObject):
        if camera not in self.config.cameras:
            return
        camera_config = self.config.cameras[camera]

        if camera_config.onvif.autotracking.enabled:
            if not self.autotracker_init.get(camera):
                future = asyncio.run_coroutine_threadsafe(
                    self._autotracker_setup(camera_config, camera), self.onvif.loop
                )
                # Wait for the coroutine to complete
                future.result()

            if self.calibrating[camera]:
                logger.debug(f"{camera}: Calibrating camera")
                return

            if self._found_again(camera, obj):
                return

            # this is a brand new object that's on our camera, has our label, entered the zone,
            # is not a false positive, and is active
            if (
                # new object
                self.tracked_object[camera] is None
                and obj.camera_config.name == camera
                and obj.obj_data["label"] in self.object_types[camera]
                # without required zones, anywhere in the view will do
                and (
                    not self.required_zones[camera]
                    or set(obj.entered_zones) & set(self.required_zones[camera])
                )
                and not obj.previous["false_positive"]
                and not obj.false_positive
                and not self.tracked_object_history[camera]
                and obj.active
            ):
                logger.debug(
                    f"{camera}: New object: {obj.obj_data['id']} {obj.obj_data['box']} {obj.obj_data['frame_time']}"
                )
                self.ptz_metrics[camera].tracking_active.set()
                self.dispatcher.publish(
                    f"{camera}/ptz_autotracker/active", "ON", retain=False
                )
                self.tracked_object[camera] = obj

                self.tracked_object_history[camera].append(copy.deepcopy(obj.obj_data))
                self._start_tracking_session(camera, obj)

                if self._follower(camera) is not None:
                    self._follow(camera, obj, new=True)
                else:
                    self._autotrack_move_ptz(camera, obj)

                return

            if (
                # already tracking an object
                self.tracked_object[camera] is not None
                and self.tracked_object_history[camera]
                and obj.obj_data["id"] == self.tracked_object[camera].obj_data["id"]
                and obj.obj_data["frame_time"]
                != self.tracked_object_history[camera][-1]["frame_time"]
            ):
                self.tracked_object_history[camera].append(copy.deepcopy(obj.obj_data))
                # how old the frame is by the time it can be acted on
                logger.debug(
                    f"{camera}: Update lag {time.time() - obj.obj_data['frame_time']:.2f}s"
                )
                self._calculate_tracked_object_metrics(camera, obj)
                self._note_session_subject(camera, obj)
                self._update_tracking_zoom(camera, obj)

                if self._follower(camera) is not None:
                    # every frame counts here, the ones taken in motion too
                    self._follow(camera, obj)
                    return

                if not ptz_moving_at_frame_time(
                    obj.obj_data["frame_time"],
                    self.ptz_metrics[camera].start_time.value,
                    self.ptz_metrics[camera].stop_time.value,
                ):
                    if self.tracked_object_metrics[camera]["below_distance_threshold"]:
                        logger.debug(
                            f"{camera}: Existing object (do NOT move ptz): {obj.obj_data['id']} {obj.obj_data['box']} {obj.obj_data['frame_time']}"
                        )

                        # no need to move, but try zooming
                        self._autotrack_move_zoom_only(camera, obj)
                    else:
                        logger.debug(
                            f"{camera}: Existing object (need to move ptz): {obj.obj_data['id']} {obj.obj_data['box']} {obj.obj_data['frame_time']}"
                        )

                        self._autotrack_move_ptz(camera, obj)

                return

            if (
                # The tracker lost an object, so let's check the previous object's region and compare it with the incoming object
                # If it's within bounds, start tracking that object.
                # Should we check region (maybe too broad) or expand the previous object's box a bit and check that?
                self.tracked_object[camera] is None
                and obj.camera_config.name == camera
                and obj.obj_data["label"] in self.object_types[camera]
                and not obj.previous["false_positive"]
                and not obj.false_positive
                and self.tracked_object_history[camera]
            ):
                if (
                    intersection_over_union(
                        self.tracked_object_history[camera][-1]["region"],
                        obj.obj_data["box"],
                    )
                    < 0.2
                ):
                    logger.debug(
                        f"{camera}: Reacquired object: {obj.obj_data['id']} {obj.obj_data['box']} {obj.obj_data['frame_time']}"
                    )
                    self.tracked_object[camera] = obj

                    self.tracked_object_history[camera].clear()
                    self.tracked_object_history[camera].append(
                        copy.deepcopy(obj.obj_data)
                    )
                    self._calculate_tracked_object_metrics(camera, obj)

                    if self._follower(camera) is not None:
                        # the follower still knows where the camera has turned
                        # to, so it carries on instead of starting over
                        self._follow(camera, obj)
                    else:
                        self._autotrack_move_ptz(camera, obj)

                return

    def _follower(self, camera: str) -> PanFollower | None:
        """The continuous tracking follower of a camera, if it is enabled."""
        onvif_config = self.config.cameras[camera].onvif
        continuous = onvif_config.autotracking.continuous
        emulated = onvif_config.emulated_relative_move

        if not continuous.enabled or not emulated.enabled:
            return None

        if camera not in self.followers:
            levels = [
                SpeedLevel(speed.velocity, speed.pan_rate)
                for speed in continuous.speeds
            ]

            if not levels:
                levels = [SpeedLevel(emulated.velocity, emulated.pan_rate)]

                if emulated.fast is not None:
                    levels.append(
                        SpeedLevel(emulated.fast.velocity, emulated.fast.pan_rate)
                    )

            self.followers[camera] = PanFollower(
                levels,
                FollowerSettings(
                    frame_delay=continuous.frame_delay,
                    command_delay=continuous.command_delay,
                    deadband=continuous.deadband,
                    lead=continuous.lead,
                    search_reach=continuous.search_reach,
                ),
            )
            self.follow_locks[camera] = threading.Lock()

        return self.followers[camera]

    def _found_again(self, camera: str, obj: TrackedObject) -> bool:
        """Carry on with a person who turns up while the tracked one is lost.

        When the camera moves, the object tracker often loses its hold and
        the same person comes back as a new object. Frigate would ignore that
        object until the lost one is given up, seconds later. With continuous
        tracking the new object is taken over at once.

        Returns:
            Whether the object was taken over.
        """
        follower = self.followers.get(camera)
        tracked = self.tracked_object.get(camera)

        if (
            follower is None
            or tracked is None
            or obj.obj_data["id"] == tracked.obj_data["id"]
            or obj.camera_config.name != camera
            or obj.obj_data["label"] not in self.object_types[camera]
            or obj.false_positive
            or obj.previous["false_positive"]
            or not obj.active
        ):
            return False

        with self.follow_locks[camera]:
            if not follower.lost(time.time()):
                return False

        logger.debug(
            f"{camera}: Found again as {obj.obj_data['id']} {obj.obj_data['box']}"
        )
        self.tracked_object[camera] = obj
        self.tracked_object_history[camera].append(copy.deepcopy(obj.obj_data))
        self._note_session_subject(camera, obj)
        self._follow(camera, obj)
        return True

    def _follow(self, camera: str, obj: TrackedObject, new: bool = False) -> None:
        """Adjust the continuous pan, and the tilt, to a new object position.

        Args:
            camera: The camera that tracks the object.
            obj: The tracked object, with its latest box.
            new: Whether tracking of this object starts here.
        """
        follower = self.followers[camera]
        continuous = self.config.cameras[camera].onvif.autotracking.continuous
        pan_error, tilt_error = self._aim_error(camera, obj.obj_data["box"])
        now = time.time()

        frame_time = obj.obj_data["frame_time"]
        tilt_step = tilt_error * 0.8

        with self.follow_locks[camera]:
            if new:
                follower.reset()

            if now < self.follow_hold.get(camera, 0.0):
                # a tilt step is running; the pan resumes after it
                follower.observe(frame_time, pan_error, now)
                return

            # the camera cannot pan and tilt at once, and a head near the top
            # or bottom of the frame is out of the zoom lens's view, so a
            # tilt step goes first and the pan pauses for it
            # A person near the side of the frame is about to leave it, so the
            # pan goes first there unless the tilt is far off as well.
            tilt_due = (
                abs(tilt_error) > continuous.tilt_tolerance
                and now >= self.follow_tilt_ready.get(camera, 0.0)
                and (abs(pan_error) <= 0.4 or abs(tilt_error) >= 0.5)
            )

            if tilt_due:
                emulated = self.config.cameras[camera].onvif.emulated_relative_move
                fast = emulated.fast
                tilt_rate = (
                    fast.tilt_rate
                    if fast is not None and abs(tilt_step) >= fast.min_distance
                    else emulated.tilt_rate
                )
                # the step itself, its commands and the camera coming to rest
                busy = abs(tilt_step) / tilt_rate + 0.3
                follower.observe(frame_time, pan_error, now)
                follower.halt(now)
                velocity = None
                self.follow_hold[camera] = now + busy
                # frames taken before the step ended still show the old tilt
                self.follow_tilt_ready[camera] = (
                    now + busy + continuous.frame_delay + 0.8
                )
            else:
                # in the dark a fast pan blurs the picture and the person is
                # lost in it, so only the slowest speed is used there
                velocity = follower.report(
                    frame_time,
                    pan_error,
                    now,
                    gentle=bool(self.ptz_metrics[camera].measuring_failed.value),
                )

            rate = follower.rate

        logger.debug(
            f"{camera}: Follow pan error {pan_error:.2f}, tilt error {tilt_error:.2f}, "
            f"object speed {follower.object_rate:.2f}, camera speed {rate:.2f}"
        )

        if tilt_due:
            logger.debug(f"{camera}: Follow tilt step {tilt_step:.2f}")
            asyncio.run_coroutine_threadsafe(
                self.onvif.tilt_step(camera, tilt_step), self.onvif.loop
            )
        elif velocity is not None:
            asyncio.run_coroutine_threadsafe(
                self.onvif.pan_continuously(camera, velocity, rate), self.onvif.loop
            )

        if camera not in self.follow_watchdogs:
            self.follow_watchdogs[camera] = asyncio.run_coroutine_threadsafe(
                self._follow_watchdog(camera), self.onvif.loop
            )

    async def _follow_watchdog(self, camera: str) -> None:
        """Stop a continuous pan whose object has not been seen for a moment.

        A continuous move runs until it is stopped, so a lost object must
        never leave the camera turning.
        """
        follower = self.followers[camera]

        while not self.stop_event.is_set():
            # short moves toward a slow object end on this timer, so it is fine
            await asyncio.sleep(0.05)

            with self.follow_locks[camera]:
                velocity = follower.check(time.time())
                rate = follower.rate

            if velocity is None:
                continue

            if velocity == 0:
                logger.debug(f"{camera}: Follow stops the pan")
            else:
                side = "right" if velocity > 0 else "left"
                logger.debug(f"{camera}: Follow lost the object, looking to the {side}")

            await self.onvif.pan_continuously(camera, velocity, rate)

        # Frigate is shutting down
        await self.onvif.pan_continuously(camera, 0)

    def _stop_following(self, camera: str, give_up: bool = False) -> None:
        """Stop the continuous pan when tracking of an object ends.

        Args:
            camera: The camera that was following.
            give_up: Also end a search for the object that is under way.
        """
        follower = self.followers.get(camera)

        if follower is None:
            return

        with self.follow_locks[camera]:
            now = time.time()

            if not give_up and follower.searching(now):
                # the tracker gave the object up, the camera is still looking
                return

            moving = follower.rate != 0
            follower.halt(now)
            follower.reset()

        if moving:
            asyncio.run_coroutine_threadsafe(
                self.onvif.pan_continuously(camera, 0), self.onvif.loop
            )

    def _note_session_subject(self, camera: str, obj: TrackedObject) -> None:
        """Remember who or what is tracked, to name the session's clip."""
        sub_label = obj.obj_data.get("sub_label")

        if isinstance(sub_label, (list, tuple)):
            sub_label = sub_label[0] if sub_label else None

        self.session_subject[camera] = str(sub_label or obj.obj_data["label"])

        detect = self.config.cameras[camera].detect
        box = obj.obj_data["box"]
        self.session_path.setdefault(camera, []).append(
            (
                obj.obj_data["frame_time"],
                box[0] / detect.width,
                box[1] / detect.height,
                box[2] / detect.width,
                box[3] / detect.height,
            )
        )

    def _clip_recorder(self, camera: str) -> TrackingClipRecorder | None:
        """The clip recorder for a tracked camera, if clips are enabled."""
        clips = self.config.cameras[camera].onvif.autotracking.clips

        if not clips.enabled:
            return None

        if camera not in self.clip_recorders:
            source_camera = clips.source_camera or camera
            source_config = self.config.cameras.get(source_camera)

            if source_config is None:
                logger.error(
                    f"{camera}: tracking clip camera {source_camera} does not exist"
                )
                return None

            # prefer the input that is recorded, it is the full quality stream
            inputs = source_config.ffmpeg.inputs
            source = next(
                (i.path for i in inputs if "record" in i.roles), inputs[0].path
            )
            follow = self._follow_clip_job(camera)
            wide_inputs = self.config.cameras[camera].ffmpeg.inputs
            self.clip_recorders[camera] = TrackingClipRecorder(
                source_config.ffmpeg.ffmpeg_path,
                source,
                source_camera,
                clips.retain_days,
                clips.max_seconds,
                clips.audio,
                ffprobe_path=source_config.ffmpeg.ffprobe_path,
                follow=follow,
                # the tracked camera sees the person when the clip camera's
                # narrower view does not
                wide_source=(
                    camera,
                    next(
                        (i.path for i in wide_inputs if "record" in i.roles),
                        wide_inputs[0].path,
                    ),
                )
                if source_camera != camera
                else None,
            )

        return self.clip_recorders[camera]

    def _follow_clip_job(self, camera: str) -> dict | None:
        """What the follow clip renderer needs, or None for plain clips."""
        follow = self.config.cameras[camera].onvif.autotracking.clips.follow

        if not follow.enabled:
            return None

        model = self.config.model

        if model.model_type != ModelTypeEnum.yologeneric or not model.path:
            logger.warning(
                f"{camera}: follow clips need a yolo-generic model, saving plain clips"
            )
            return None

        person = next(
            (key for key, label in model.merged_labelmap.items() if label == "person"),
            0,
        )

        home_zoom = self.config.cameras[camera].onvif.reolink.tracking_zoom.home

        return {
            # the zoom lens at rest magnifies this much more than the wide lens
            "lens_ratio": home_zoom / 1000 if home_zoom else None,
            "model": {
                "path": model.path,
                "width": model.width,
                "height": model.height,
                "input_tensor": model.input_tensor.value,
                "input_dtype": model.input_dtype.value,
                "person_label": person,
            },
            "face_model": os.path.join(MODEL_CACHE_DIR, "facedet/facedet.onnx"),
            "settings": {
                "body_fraction": follow.body_fraction,
                "max_upscale": follow.max_upscale,
                "near_height": follow.near_height,
                "far_body_fraction": follow.far_body_fraction,
                "far_max_upscale": follow.far_max_upscale,
            },
            "keep_recordings": follow.keep_recordings,
            "cooldown": follow.cooldown,
            "pre_roll": follow.pre_roll,
            "post_roll": follow.post_roll,
        }

    def _start_tracking_session(self, camera: str, obj: TrackedObject) -> None:
        """Begin the clip and the zoom control of a new tracking session."""
        self.session_path[camera] = []
        self._note_session_subject(camera, obj)
        recorder = self._clip_recorder(camera)

        if recorder is not None:
            recorder.start()

        zoom_config = self.config.cameras[camera].onvif.reolink.tracking_zoom

        if zoom_config.enabled and camera not in self.tracking_zoom:
            target = self._tracking_zoom_for(camera, obj)
            self.tracking_zoom[camera] = {
                "current": target,
                "home": zoom_config.home,
                "last_command": time.monotonic(),
            }
            asyncio.run_coroutine_threadsafe(
                self._begin_tracking_zoom(camera, target), self.onvif.loop
            )

    async def _begin_tracking_zoom(self, camera: str, target: int) -> None:
        """Remember the zoom to restore, then frame the object straight away.

        A new object is often far from the center, so the first zoom is
        usually a zoom out that brings it into the zoom stream.
        """
        state = self.tracking_zoom.get(camera)

        if state is not None and state["home"] is None:
            state["home"] = await self.onvif.reolink_get_zoom(camera)

        await self.onvif.reolink_set_zoom(camera, target)

    def _tracking_zoom_lead(self, camera: str) -> float:
        """How far the aim point is about to move, from its recent movement."""
        zoom_config = self.config.cameras[camera].onvif.reolink.tracking_zoom
        history = self.tracked_object_history[camera]

        if zoom_config.lookahead == 0 or len(history) < 2:
            return 0.0

        latest = history[-1]
        # compare with the oldest sample of roughly the last half second
        earlier = next(
            (
                entry
                for entry in history
                if latest["frame_time"] - entry["frame_time"] <= 0.6
            ),
            history[-2],
        )
        elapsed = latest["frame_time"] - earlier["frame_time"]

        if elapsed <= 0:
            return 0.0

        pan_now, tilt_now = self._aim_error(camera, latest["box"])
        pan_then, tilt_then = self._aim_error(camera, earlier["box"])
        speed = max(abs(pan_now - pan_then), abs(tilt_now - tilt_then)) / elapsed
        return min(speed * zoom_config.lookahead, TRACKING_ZOOM_MAX_LEAD)

    def _tracking_zoom_for(self, camera: str, obj: TrackedObject) -> int:
        """Zoom that frames a tracked object where it is in the wide frame now."""
        camera_config = self.config.cameras[camera]
        box = obj.obj_data["box"]
        pan_error, tilt_error = self._aim_error(camera, box)
        _, aim_y = self._aim_point(camera, box)
        return tracking_zoom_target(
            (box[3] - box[1]) / camera_config.detect.height,
            pan_error,
            tilt_error,
            (aim_y - box[1]) / (camera_config.detect.height / 2),
            self._tracking_zoom_lead(camera),
            camera_config.onvif.reolink.tracking_zoom,
        )

    def _update_tracking_zoom(self, camera: str, obj: TrackedObject) -> None:
        """Zoom the camera's zoom stream to frame the tracked object.

        The zoom stream is centered on the wide frame, so this is valid while
        the camera is moving too: the object is in the zoomed view exactly
        when its offset in the wide frame is inside it.
        """
        state = self.tracking_zoom.get(camera)
        zoom_config = self.config.cameras[camera].onvif.reolink.tracking_zoom

        if state is None or not zoom_config.enabled:
            return

        target = self._tracking_zoom_for(camera, obj)
        current = state["current"]

        if abs(target - current) < TRACKING_ZOOM_MIN_CHANGE * current:
            return

        # zooming out keeps the object in view, so it may happen sooner
        interval = (
            TRACKING_ZOOM_OUT_INTERVAL
            if target < current
            else TRACKING_ZOOM_IN_INTERVAL
        )
        now = time.monotonic()

        if now - state["last_command"] < interval:
            return

        logger.debug(f"{camera}: Tracking zoom {current} -> {target}")
        state["current"] = target
        state["last_command"] = now
        asyncio.run_coroutine_threadsafe(
            self.onvif.reolink_set_zoom(camera, target), self.onvif.loop
        )

    def _stop_tracking_clip(self, camera: str) -> None:
        """Close the session's clip."""
        recorder = self.clip_recorders.get(camera)

        if recorder is not None and recorder.recording:
            recorder.stop(
                self.session_subject.get(camera, "object"),
                self.session_path.pop(camera, []),
            )

    async def _restore_tracking_zoom(self, camera: str) -> None:
        """Put the zoom back where it belongs between sessions."""
        state = self.tracking_zoom.pop(camera, None)

        if state is not None and state["home"] is not None:
            await self.onvif.reolink_set_zoom(camera, state["home"])

    async def _end_tracking_session(self, camera: str) -> None:
        """Close the session's clip and put the zoom back."""
        self._stop_tracking_clip(camera)
        await self._restore_tracking_zoom(camera)

    def end_object(self, camera, obj):
        if self.config.cameras[camera].onvif.autotracking.enabled:
            if (
                self.tracked_object[camera] is not None
                and obj.obj_data["id"] == self.tracked_object[camera].obj_data["id"]
            ):
                logger.debug(
                    f"{camera}: End object: {obj.obj_data['id']} {obj.obj_data['box']}"
                )
                self._stop_following(camera)
                self.tracked_object[camera] = None
                self.tracked_object_metrics[camera] = {
                    "max_target_box": AUTOTRACKING_MAX_AREA_RATIO
                    ** (1 / self.zoom_factor[camera])
                }

    async def camera_maintenance(self, camera):
        # bail and don't check anything if we're not set up yet, calibrating, or
        # tracking an object. a camera enabled at runtime has no autotracker_init
        # entry until autotrack_object sets it up
        if (
            not self.autotracker_init.get(camera)
            or self.calibrating[camera]
            or self.tracked_object[camera] is not None
        ):
            return

        # calls get_camera_status to check/update ptz movement
        # returns camera to preset after timeout when tracking is over
        autotracker_config = self.config.cameras[camera].onvif.autotracking

        if not self.autotracker_init[camera]:
            self._autotracker_setup(self.config.cameras[camera], camera)
        # regularly update camera status
        if not self.ptz_metrics[camera].motor_stopped.is_set():
            await self.onvif.get_camera_status(camera)

        # return to preset if tracking is over
        if (
            self.tracked_object[camera] is None
            and self.tracked_object_history[camera]
            and (
                # might want to use a different timestamp here?
                self.ptz_metrics[camera].frame_time.value
                - self.tracked_object_history[camera][-1]["frame_time"]
                >= autotracker_config.timeout
            )
            and autotracker_config.return_preset
        ):
            # clear tracked object and reset zoom level
            self.tracked_object[camera] = None
            self.tracked_object_history[camera].clear()

            # a search for the lost object ends here
            self._stop_following(camera, give_up=True)

            while not self.ptz_metrics[camera].motor_stopped.is_set():
                await self.onvif.get_camera_status(camera)
            logger.debug(
                f"{camera}: Time is {self.ptz_metrics[camera].frame_time.value}, returning to preset: {autotracker_config.return_preset}"
            )
            self._stop_tracking_clip(camera)
            await self.onvif._move_to_preset(
                camera,
                autotracker_config.return_preset.lower(),
            )

            # update stored zoom level from preset
            while not self.ptz_metrics[camera].motor_stopped.is_set():
                await self.onvif.get_camera_status(camera)

            # after the preset, which may carry a zoom position of its own
            await self._restore_tracking_zoom(camera)

            self.ptz_metrics[camera].tracking_active.clear()
            self.dispatcher.publish(
                f"{camera}/ptz_autotracker/active", "OFF", retain=False
            )
            self.ptz_metrics[camera].reset.set()
