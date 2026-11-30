import multiprocessing as mp
import queue
from multiprocessing.managers import SyncManager, ValueProxy
from multiprocessing.sharedctypes import Synchronized
from multiprocessing.synchronize import Event
from typing import Any


class CameraMetrics:
    camera_fps: ValueProxy[float]
    detection_fps: ValueProxy[float]
    detection_frame: ValueProxy[float]
    process_fps: ValueProxy[float]
    skipped_fps: ValueProxy[float]
    read_start: ValueProxy[float]
    audio_rms: ValueProxy[float]
    audio_dBFS: ValueProxy[float]

    frame_queue: queue.Queue

    process_pid: ValueProxy[int]
    capture_process_pid: ValueProxy[int]
    ffmpeg_pid: ValueProxy[int]
    reconnects_last_hour: ValueProxy[int]
    stalls_last_hour: ValueProxy[int]

    def __init__(self, manager: SyncManager):
        self.camera_fps = manager.Value("d", 0)
        self.detection_fps = manager.Value("d", 0)
        self.detection_frame = manager.Value("d", 0)
        self.process_fps = manager.Value("d", 0)
        self.skipped_fps = manager.Value("d", 0)
        self.read_start = manager.Value("d", 0)
        self.audio_rms = manager.Value("d", 0)
        self.audio_dBFS = manager.Value("d", 0)

        self.frame_queue = manager.Queue(maxsize=2)

        self.process_pid = manager.Value("i", 0)
        self.capture_process_pid = manager.Value("i", 0)
        self.ffmpeg_pid = manager.Value("i", 0)
        self.reconnects_last_hour = manager.Value("i", 0)
        self.stalls_last_hour = manager.Value("i", 0)


class PTZMetrics:
    autotracker_enabled: Synchronized

    start_time: Synchronized
    stop_time: Synchronized
    frame_time: Synchronized
    zoom_level: Synchronized
    max_zoom: Synchronized
    min_zoom: Synchronized

    tracking_active: Event
    motor_stopped: Event
    reset: Event

    # The speeds continuous autotracking last told the camera to turn at, for
    # the camera process, which follows objects through a move by them when
    # the movement cannot be measured from the picture. A ring of
    # (time sent, pan rate, tilt rate), rates in fields of view per second.
    COMMAND_RING = 64
    commanded: Any
    commanded_count: Synchronized
    measuring_failed: Synchronized

    def __init__(self, *, autotracker_enabled: bool):
        self.autotracker_enabled = mp.Value("i", autotracker_enabled)  # type: ignore[assignment]

        self.start_time = mp.Value("d", 0)  # type: ignore[assignment]
        self.stop_time = mp.Value("d", 0)  # type: ignore[assignment]
        self.frame_time = mp.Value("d", 0)  # type: ignore[assignment]
        self.zoom_level = mp.Value("d", 0)  # type: ignore[assignment]
        self.max_zoom = mp.Value("d", 0)  # type: ignore[assignment]
        self.min_zoom = mp.Value("d", 0)  # type: ignore[assignment]

        self.tracking_active = mp.Event()
        self.motor_stopped = mp.Event()
        self.reset = mp.Event()

        # set by the camera process while the picture's shift during a camera
        # move cannot be measured, which in practice means it is dark
        self.measuring_failed = mp.Value("i", 0)  # type: ignore[assignment]
        self.commanded = mp.Array("d", self.COMMAND_RING * 3)
        self.commanded_count = mp.Value("L", 0)  # type: ignore[assignment]

        self.motor_stopped.set()

    def publish_command(self, sent: float, pan_rate: float, tilt_rate: float) -> None:
        """Record the speeds the camera was just told to turn at."""
        slot = (self.commanded_count.value % self.COMMAND_RING) * 3
        self.commanded[slot : slot + 3] = [sent, pan_rate, tilt_rate]
        self.commanded_count.value += 1

    def commands(self) -> list[tuple[float, float, float]]:
        """The recorded speed commands, oldest first."""
        count = min(self.commanded_count.value, self.COMMAND_RING)
        values = self.commanded[: count * 3]
        return sorted(
            (values[i], values[i + 1], values[i + 2]) for i in range(0, count * 3, 3)
        )
