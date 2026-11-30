"""Cut a follow clip from the streams recorded during an autotracking session.

The camera cannot follow a walking person smoothly: it moves in steps and its
zoom takes over a second to change. This module does the close-up afterwards
instead. It finds the person in every recorded frame, then renders a clip whose
frame glides with their head. Because the whole session is known before the
first frame is rendered, the path is smoothed in both directions in time and
never lags or jumps.

Two streams can be used: the zoom (tele) lens for detail and, when the person
is outside its view, the wide lens. The module runs as its own process so a
crash or a long render never affects Frigate:

    python3 -m frigate.ptz.tracking_render job.json
"""

import argparse
import json
import logging
import math
import os
import subprocess as sp
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import cv2
import numpy as np

logger = logging.getLogger(__name__)

# analysis runs on frames no wider than this
ANALYSIS_WIDTH = 1920
# camera movement is measured on frames this wide
MOTION_WIDTH = 480
# below this response the measured camera movement is noise
MIN_MOTION_RESPONSE = 0.05
PERSON_SCORE = 0.45
FACE_SCORE = 0.6
# the person is looked for on every nth frame
DETECT_INTERVAL_SECONDS = 0.1
# detections in a row that may be missed before the search starts over
MAX_MISSES = 4
# seconds without the person that the path is still carried across
MAX_GAP_SECONDS = 0.8
# seconds kept before the person is first seen and after they are last seen
LEAD_SECONDS = 1.0
TAIL_SECONDS = 1.5
# shortest stretch shown from one lens before cutting to the other
MIN_RUN_SECONDS = 1.0
# with a hint of where the person should be, the whole frame is still searched
# this often, in case the hint is wrong
HINTED_SEARCH_SECONDS = 2.0
# a live tracking position is used as a hint this long before and after it
PATH_HINT_REACH_SECONDS = 1.0
# recordings of one session start within seconds of each other
MAX_START_SPREAD_SECONDS = 60.0
# no recording is longer than this; a frame time further from the others
# than this is not on the recording's clock
MAX_RECORDING_SECONDS = 3600.0

# where the person is expected in a frame: a box, or None when out of view
Hint = Callable[[float], tuple[float, float, float, float] | None]


@dataclass
class RenderSettings:
    """How the follow clip is framed and encoded."""

    width: int = 1920
    height: int = 1080
    # part of the person's height, from the top, that the frame should hold
    body_fraction: float = 0.45
    # part of the frame height that this part of the person should fill
    frame_fill: float = 0.8
    # largest enlargement of the recorded pixels
    max_upscale: float = 2.0
    # The zoom lens is for people who are far away, and frames them tighter:
    # the part of the person it holds, and how far it may enlarge the picture
    far_body_fraction: float = 0.28
    far_max_upscale: float = 3.0
    # a person at least this tall in the wide view, as a share of its height,
    # is near, and is shown from the wide lens
    near_height: float = 0.3
    # seconds of smoothing of the frame position and of its size
    position_smoothing: float = 0.25
    size_smoothing: float = 0.6
    crf: int = 20
    preset: str = "veryfast"
    threads: int = 4


@dataclass
class SourceInfo:
    """One recorded stream."""

    path: str
    width: int
    height: int
    fps: float
    frames: int
    # time of the first frame, on the clock shared by all streams of a session
    start: float
    has_audio: bool = False

    def frame_time(self, index: int) -> float:
        return self.start + index / self.fps

    def frame_at(self, when: float) -> int:
        return int(round((when - self.start) * self.fps))


@dataclass
class Track:
    """Where the person was found in one stream, in that stream's pixels.

    Every array has one row per frame. Rows without a detection hold NaN.
    """

    # top left and bottom right corner of the person
    boxes: np.ndarray
    # middle of the face, when one was found
    faces: np.ndarray
    # how far the picture has moved since the first frame (camera movement)
    shift: np.ndarray

    @property
    def found(self) -> np.ndarray:
        return ~np.isnan(self.boxes[:, 0])


@dataclass
class Framing:
    """The crop of every frame of one stream: its middle and its height."""

    center_x: np.ndarray
    center_y: np.ndarray
    height: np.ndarray
    # the person is in this frame, or was a moment before or after
    valid: np.ndarray = field(default_factory=lambda: np.zeros(0, bool))


def trusted_times(times: list[float]) -> np.ndarray:
    """Which frame times belong to the recording's clock.

    Now and then a frame, usually the first, is stamped 0 instead of the
    time of day. Such a time lies decades from the others and is ignored.
    """
    values = np.asarray(times, dtype=np.float64)

    if len(values) == 0:
        return np.zeros(0, bool)

    return np.abs(values - np.median(values)) < MAX_RECORDING_SECONDS


def dejitter_start(times: list[float], fps: float) -> float:
    """Time of the first frame of a stream whose frame times jitter.

    Recorded frame times are arrival times, which wobble by tens of
    milliseconds. The frames themselves are evenly spaced, so the middle
    offset between the two gives a steady start time.
    """
    if not times:
        return 0.0

    trusted = trusted_times(times)
    offsets = np.asarray(times) - np.arange(len(times)) / fps
    return float(np.median(offsets[trusted]))


def estimate_fps(times: list[float]) -> float:
    """Frame rate of a stream from its frame times, given in frame order."""
    trusted = trusted_times(times)
    known = np.flatnonzero(trusted)

    if len(known) < 3:
        return 20.0

    # frames between the first and the last trusted time, over the time taken
    span = float(times[known[-1]] - times[known[0]])
    fps = (known[-1] - known[0]) / max(span, 1e-6)
    nearest = round(fps)

    # cameras run at whole frame rates; recover it from a jittery measurement
    return float(nearest) if nearest and abs(fps - nearest) / nearest < 0.03 else fps


def gaussian_smooth(values: np.ndarray, valid: np.ndarray, sigma: float) -> np.ndarray:
    """Smooth a series in both directions in time, ignoring invalid samples.

    Args:
        values: One value per frame.
        valid: Which values count.
        sigma: Width of the smoothing in frames.

    Returns:
        The smoothed series. Frames with no valid sample nearby keep NaN.
    """
    if sigma <= 0.05 or len(values) == 0:
        return np.where(valid, values, np.nan)

    radius = max(int(math.ceil(sigma * 3)), 1)
    kernel = np.exp(-0.5 * (np.arange(-radius, radius + 1) / sigma) ** 2)
    weights = valid.astype(np.float64)
    numerator = np.convolve(np.where(valid, values, 0.0) * weights, kernel, "same")
    denominator = np.convolve(weights, kernel, "same")

    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(denominator > 1e-6, numerator / denominator, np.nan)


def fill_gaps(values: np.ndarray, max_gap: int) -> tuple[np.ndarray, np.ndarray]:
    """Join samples that are close in time with straight lines.

    Args:
        values: One value per frame, NaN where there is no sample.
        max_gap: Longest run of missing frames that is bridged.

    Returns:
        The filled series and which of its frames now hold a value.
    """
    filled = values.astype(np.float64).copy()
    known = np.flatnonzero(~np.isnan(values))
    valid = np.zeros(len(values), bool)

    if len(known) == 0:
        return filled, valid

    valid[known] = True

    for left, right in zip(known[:-1], known[1:]):
        if 1 < right - left <= max_gap + 1:
            span = np.arange(left + 1, right)
            filled[span] = np.interp(span, [left, right], values[[left, right]])
            valid[span] = True

    return filled, valid


def hold_edges(values: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """Give frames without a value the value of the nearest frame that has one."""
    known = np.flatnonzero(valid)

    if len(known) == 0:
        return np.zeros(len(values))

    return np.interp(np.arange(len(values)), known, values[known])


def enforce_min_run(choice: np.ndarray, min_length: int) -> np.ndarray:
    """Remove stretches shorter than min_length from a per frame choice.

    A short stretch takes the choice of the stretch before it, so the clip
    never flickers between the two lenses.
    """
    result = choice.copy()
    count = len(result)
    start = 0
    previous: int | None = None

    while start < count:
        end = start

        while end + 1 < count and result[end + 1] == result[start]:
            end += 1

        if end - start + 1 < min_length:
            if previous is not None:
                result[start : end + 1] = previous
            elif end + 1 < count:
                result[start : end + 1] = result[end + 1]

        previous = int(result[start])
        start = end + 1

    return result


def plan_framing(
    track: Track,
    info: SourceInfo,
    settings: RenderSettings,
    follow_from: float | None = None,
    far: bool = False,
) -> Framing:
    """Work out the crop of every frame of one stream.

    The crop is centered a little below the person's head and sized to hold
    their head and chest. Its path is smoothed in a coordinate system that
    does not move with the camera, so the crop follows a camera step exactly
    while the person's own movement stays smooth.
    """
    count = info.frames
    fps = info.fps
    found = track.found

    if follow_from is not None:
        # before tracking began the clip shows the whole view, even where the
        # person can already be seen walking in
        found = found & (info.start + np.arange(count) / fps >= follow_from)

    box_height = track.boxes[:, 3] - track.boxes[:, 1]
    box_center = (track.boxes[:, 0] + track.boxes[:, 2]) / 2
    head_x = np.where(np.isnan(track.faces[:, 0]), box_center, track.faces[:, 0])
    head_y = np.where(
        np.isnan(track.faces[:, 1]),
        track.boxes[:, 1] + 0.1 * box_height,
        track.faces[:, 1],
    )

    max_gap = int(round(MAX_GAP_SECONDS * fps))
    # positions that stay put while the camera moves
    still_x, valid = fill_gaps(
        np.where(found, head_x - track.shift[:, 0], np.nan), max_gap
    )
    still_y, _ = fill_gaps(np.where(found, head_y - track.shift[:, 1], np.nan), max_gap)
    person, _ = fill_gaps(np.where(found, box_height, np.nan), max_gap)

    position_sigma = settings.position_smoothing * fps
    still_x = gaussian_smooth(still_x, valid, position_sigma)
    still_y = gaussian_smooth(still_y, valid, position_sigma)
    person = gaussian_smooth(person, valid, settings.size_smoothing * fps)

    # the zoom lens shows people who are far away, and closes in on the face
    body_fraction = settings.far_body_fraction if far else settings.body_fraction
    max_upscale = settings.far_max_upscale if far else settings.max_upscale
    smallest = min(settings.height / max_upscale, info.height)
    follow_height = np.clip(
        person * body_fraction / settings.frame_fill, smallest, info.height
    )
    follow_x = still_x + track.shift[:, 0]
    # the head sits in the upper third of the frame
    follow_y = still_y + track.shift[:, 1] + 0.18 * follow_height

    # where the person is not in view the crop opens up to the whole picture
    follow_x = hold_edges(follow_x, valid)
    follow_y = hold_edges(follow_y, valid)
    follow_height = hold_edges(follow_height, valid)
    presence = gaussian_smooth(
        valid.astype(np.float64), np.ones(count, bool), 0.35 * fps
    )
    presence = np.clip(presence * 1.6 - 0.3, 0.0, 1.0) if count else presence

    height = info.height + presence * (follow_height - info.height)
    center_x = info.width / 2 + presence * (follow_x - info.width / 2)
    center_y = info.height / 2 + presence * (follow_y - info.height / 2)

    # keep the crop inside the picture
    width = height * settings.width / settings.height
    over = width > info.width
    height = np.where(over, info.width * settings.height / settings.width, height)
    width = np.minimum(width, info.width)
    center_x = np.clip(center_x, width / 2, info.width - width / 2)
    center_y = np.clip(center_y, height / 2, info.height - height / 2)

    return Framing(center_x, center_y, height, valid)


def clip_window(
    first_seen: float,
    last_seen: float,
    earliest: float,
    latest: float,
    trigger: float | None = None,
    pre_roll: float = 0.0,
    post_roll: float | None = None,
) -> tuple[float, float]:
    """When a follow clip begins and ends.

    Args:
        first_seen: When the crop starts to follow the person.
        last_seen: When the person is last seen.
        earliest: Start of the recordings.
        latest: End of the recordings.
        trigger: When tracking began.
        pre_roll: Seconds shown before the trigger.
        post_roll: Seconds shown after the person is last seen.

    Returns:
        The begin and end of the clip, inside the recordings.
    """
    begin = first_seen - LEAD_SECONDS

    if trigger is not None and pre_roll > 0:
        begin = min(begin, trigger - pre_roll)

    end = last_seen + (TAIL_SECONDS if post_roll is None else post_roll)
    return max(begin, earliest), min(end, latest)


def crop_plane(
    plane: np.ndarray,
    left: float,
    top: float,
    scale: float,
    out_width: int,
    out_height: int,
) -> np.ndarray:
    """Cut one image plane out at a sub pixel position and resize it."""
    if scale >= 0.75:
        # sub pixel accurate, so a slowly gliding crop does not stutter
        matrix = np.array(
            [
                [scale, 0.0, scale * (0.5 - left) - 0.5],
                [0.0, scale, scale * (0.5 - top) - 0.5],
            ]
        )
        return cv2.warpAffine(
            plane,
            matrix,
            (out_width, out_height),
            flags=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_REPLICATE,
        )

    # shrinking: average the pixels instead of skipping them
    x0 = int(max(round(left), 0))
    y0 = int(max(round(top), 0))
    x1 = int(min(round(left + out_width / scale), plane.shape[1]))
    y1 = int(min(round(top + out_height / scale), plane.shape[0]))
    return cv2.resize(
        plane[y0:y1, x0:x1], (out_width, out_height), interpolation=cv2.INTER_AREA
    )


class FrameReader:
    """Read the frames of a video file one after another through ffmpeg."""

    def __init__(
        self,
        ffmpeg_path: str,
        path: str,
        width: int,
        height: int,
        pixel_format: str,
        threads: int,
    ) -> None:
        self.width = width
        self.height = height
        self.pixel_format = pixel_format
        self.frame_bytes = (
            width * height * 3 if pixel_format == "bgr24" else width * height * 3 // 2
        )
        self.index = -1
        self.frame: np.ndarray | None = None
        self.process = sp.Popen(
            [
                ffmpeg_path,
                "-hide_banner",
                "-loglevel",
                "error",
                "-threads",
                str(threads),
                "-i",
                path,
                "-map",
                "0:v:0",
                "-vf",
                f"scale={width}:{height}",
                "-pix_fmt",
                pixel_format,
                "-fps_mode",
                "passthrough",
                "-f",
                "rawvideo",
                "-",
            ],
            stdout=sp.PIPE,
            stderr=sp.DEVNULL,
            bufsize=self.frame_bytes,
        )

    def read(self) -> np.ndarray | None:
        """The next frame, or None at the end of the file."""
        assert self.process.stdout is not None
        data = self.process.stdout.read(self.frame_bytes)

        if len(data) < self.frame_bytes:
            return None

        self.index += 1
        shape = (
            (self.height, self.width, 3)
            if self.pixel_format == "bgr24"
            else (self.height * 3 // 2, self.width)
        )
        self.frame = np.frombuffer(data, np.uint8).reshape(shape)
        return self.frame

    def seek_forward(self, index: int) -> np.ndarray | None:
        """The frame with this index, reading past the frames before it."""
        while self.index < index:
            if self.read() is None:
                break

        return self.frame

    def close(self) -> None:
        if self.process.stdout is not None:
            self.process.stdout.close()

        self.process.terminate()

        try:
            self.process.wait(timeout=5)
        except sp.TimeoutExpired:
            self.process.kill()


class PersonDetector:
    """Find people in a square image with the object detection model."""

    def __init__(self, model: dict, threads: int) -> None:
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        # the CPU keeps the graphics card free for live detection
        self.session = ort.InferenceSession(
            model["path"], options, providers=["CPUExecutionProvider"]
        )
        self.input_name = self.session.get_inputs()[0].name
        self.size = int(model["width"])
        self.channels_first = model.get("input_tensor", "nchw") == "nchw"
        self.as_float = model.get("input_dtype", "float") == "float"
        self.person_label = int(model.get("person_label", 0))

    def detect(
        self, square: np.ndarray
    ) -> list[tuple[float, float, float, float, float]]:
        """People in a square BGR image.

        Returns:
            Boxes as (left, top, right, bottom, score), each side between 0 and 1.
        """
        from frigate.util.model import post_process_yolo

        image = cv2.resize(square, (self.size, self.size), interpolation=cv2.INTER_AREA)
        tensor = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        tensor = (
            tensor.astype(np.float32) / 255.0
            if self.as_float
            else tensor.astype(np.uint8)
        )

        if self.channels_first:
            tensor = tensor.transpose(2, 0, 1)

        output = self.session.run(None, {self.input_name: tensor[None]})
        people = []

        for label, score, top, left, bottom, right in post_process_yolo(
            output, self.size, self.size
        ):
            if int(label) == self.person_label and score >= PERSON_SCORE:
                people.append((left, top, right, bottom, float(score)))

        return people


class FaceFinder:
    """Find the face inside the head area of a detected person."""

    def __init__(self, model_path: str) -> None:
        self.detector = cv2.FaceDetectorYN.create(
            model_path, "", (160, 160), FACE_SCORE, 0.3
        )

    def find(
        self, frame: np.ndarray, box: tuple[float, float, float, float]
    ) -> tuple[float, float] | None:
        """Middle of the face of the person in this box, in frame pixels."""
        left, top, right, bottom = box
        height = bottom - top
        width = right - left
        x0 = int(max(left - 0.1 * width, 0))
        x1 = int(min(right + 0.1 * width, frame.shape[1]))
        y0 = int(max(top - 0.05 * height, 0))
        y1 = int(min(top + 0.35 * height, frame.shape[0]))

        if x1 - x0 < 24 or y1 - y0 < 24:
            return None

        head = frame[y0:y1, x0:x1]
        scale = min(320 / max(head.shape[:2]), 3.0)
        head = cv2.resize(
            head, (int(head.shape[1] * scale), int(head.shape[0] * scale))
        )
        self.detector.setInputSize((head.shape[1], head.shape[0]))
        faces = self.detector.detect(head)[1]

        if faces is None or len(faces) == 0:
            return None

        face = max(faces, key=lambda row: row[14])
        return (
            x0 + (face[0] + face[2] / 2) / scale,
            y0 + (face[1] + face[3] / 2) / scale,
        )


def square_region(
    frame: np.ndarray, center_x: float, center_y: float, side: float
) -> tuple[np.ndarray, float, float]:
    """A square cut out of a frame, padded where it reaches past the edges.

    Returns:
        The square and the frame position of its top left corner.
    """
    side = int(round(side))
    left = int(round(center_x - side / 2))
    top = int(round(center_y - side / 2))
    height, width = frame.shape[:2]
    x0, y0 = max(left, 0), max(top, 0)
    x1, y1 = min(left + side, width), min(top + side, height)

    if x0 == left and y0 == top and x1 == left + side and y1 == top + side:
        return frame[y0:y1, x0:x1], left, top

    square = np.full((side, side, 3), 114, np.uint8)

    if x1 > x0 and y1 > y0:
        square[y0 - top : y1 - top, x0 - left : x1 - left] = frame[y0:y1, x0:x1]

    return square, left, top


def box_overlap(
    first: tuple[float, float, float, float], second: tuple[float, float, float, float]
) -> float:
    """Intersection over union of two boxes."""
    width = min(first[2], second[2]) - max(first[0], second[0])
    height = min(first[3], second[3]) - max(first[1], second[1])

    if width <= 0 or height <= 0:
        return 0.0

    intersection = width * height
    union = (
        (first[2] - first[0]) * (first[3] - first[1])
        + (second[2] - second[0]) * (second[3] - second[1])
        - intersection
    )
    return intersection / union if union > 0 else 0.0


class PersonFollower:
    """Keep hold of one person from frame to frame."""

    def __init__(self, detector: PersonDetector, width: int, height: int) -> None:
        self.detector = detector
        self.width = width
        self.height = height
        self.box: tuple[float, float, float, float] | None = None
        self.misses = 0
        self.lost_steps = 0

    def _detect(
        self, frame: np.ndarray, center_x: float, center_y: float, side: float
    ) -> list[tuple[float, float, float, float, float]]:
        square, left, top = square_region(frame, center_x, center_y, side)
        return [
            (
                left + x0 * side,
                top + y0 * side,
                left + x1 * side,
                top + y1 * side,
                score,
            )
            for x0, y0, x1, y1, score in self.detector.detect(square)
        ]

    def _search(self, frame: np.ndarray) -> tuple[float, float, float, float] | None:
        """Look over the whole frame: once as a whole, then in tiles."""
        side = max(self.width, self.height)
        people = self._detect(frame, self.width / 2, self.height / 2, side)
        tile = min(self.height * 0.6, 640.0)
        columns = max(int(math.ceil(self.width / (tile * 0.75))), 1)
        rows = max(int(math.ceil(self.height / (tile * 0.75))), 1)

        for row in range(rows):
            for column in range(columns):
                center_x = tile / 2 + column * (self.width - tile) / max(columns - 1, 1)
                center_y = tile / 2 + row * (self.height - tile) / max(rows - 1, 1)
                people += self._detect(frame, center_x, center_y, tile)

        if not people:
            return None

        # the nearest person is the largest one
        best = max(people, key=lambda p: (p[2] - p[0]) * (p[3] - p[1]) * p[4])
        return best[:4]

    def _look_at(
        self, frame: np.ndarray, expected: tuple[float, float, float, float]
    ) -> tuple[float, float, float, float] | None:
        """Look for the person where another stream says they should be."""
        size = max(expected[2] - expected[0], expected[3] - expected[1])
        people = self._detect(
            frame,
            (expected[0] + expected[2]) / 2,
            (expected[1] + expected[3]) / 2,
            min(max(size * 2.5, 320.0), max(self.width, self.height) * 1.2),
        )

        if not people:
            return None

        # the mapping between two lenses is rough, so take the nearest person
        center_x = (expected[0] + expected[2]) / 2
        center_y = (expected[1] + expected[3]) / 2
        best = min(
            people,
            key=lambda p: math.hypot(
                (p[0] + p[2]) / 2 - center_x, (p[1] + p[3]) / 2 - center_y
            ),
        )
        return best[:4]

    def update(
        self,
        frame: np.ndarray,
        moved: tuple[float, float],
        hint: tuple[float, float, float, float] | None = None,
        hinted: bool = False,
        search: bool = True,
    ) -> tuple[float, float, float, float] | None:
        """Find the person in a new frame.

        Args:
            frame: The frame, in BGR.
            moved: How far the picture has moved since the last call.
            hint: Where another stream expects the person in this frame.
            hinted: Whether a hint is available at all. With one, a missing
                hint means the person is out of this stream's view.
            search: Whether the whole frame may be searched without a hint.
        """
        if self.box is None:
            self.lost_steps += 1

            if hinted:
                if hint is not None:
                    self.box = self._look_at(frame, hint)
                elif search:
                    self.box = self._search(frame)
            # a long search of an empty scene only needs a look now and then
            elif self.lost_steps <= 10 or self.lost_steps % 3 == 0:
                self.box = self._search(frame)

            if self.box is not None:
                self.misses = 0
                self.lost_steps = 0

            return self.box

        expected = (
            self.box[0] + moved[0],
            self.box[1] + moved[1],
            self.box[2] + moved[0],
            self.box[3] + moved[1],
        )
        size = max(expected[2] - expected[0], expected[3] - expected[1])
        side = min(max(size * 1.8, 320.0), max(self.width, self.height) * 1.2)
        people = self._detect(
            frame,
            (expected[0] + expected[2]) / 2,
            (expected[1] + expected[3]) / 2,
            side,
        )
        best = max(people, key=lambda p: box_overlap(p[:4], expected), default=None)

        if best is None or box_overlap(best[:4], expected) < 0.05:
            self.misses += 1
            self.box = expected if self.misses <= MAX_MISSES else None
            return None

        self.misses = 0
        self.box = best[:4]
        return self.box


def lens_hint(
    wide: SourceInfo, track: Track, narrow: SourceInfo, lens_ratio: float
) -> Hint:
    """Predict where the person is in the zoom lens from the wide lens.

    Both lenses sit in one housing and look the same way, so the zoom lens
    shows the middle of the wide view, enlarged. Knowing this saves searching
    every zoom frame from corner to corner for a person who is mostly not in it.

    Args:
        wide: The wide stream.
        track: Where the person is in the wide stream.
        narrow: The zoom stream.
        lens_ratio: How much more the zoom lens magnifies than the wide lens.
    """
    reach = int(round(0.3 * wide.fps))
    found = np.flatnonzero(track.found)
    # zoom pixels per wide pixel
    scale = lens_ratio * narrow.width / wide.width

    def hint(when: float) -> tuple[float, float, float, float] | None:
        if len(found) == 0:
            return None

        index = wide.frame_at(when)
        nearest = found[np.argmin(np.abs(found - index))]

        if abs(nearest - index) > reach:
            return None

        left, top, right, bottom = track.boxes[nearest]
        box = (
            (left - wide.width / 2) * scale + narrow.width / 2,
            (top - wide.height / 2) * scale + narrow.height / 2,
            (right - wide.width / 2) * scale + narrow.width / 2,
            (bottom - wide.height / 2) * scale + narrow.height / 2,
        )
        center_x = (box[0] + box[2]) / 2
        head_y = box[1]

        # out of the zoom lens's view, with room for the rough mapping
        if not (
            -0.15 * narrow.width < center_x < 1.15 * narrow.width
            and -0.15 * narrow.height < head_y < 1.0 * narrow.height
        ):
            return None

        return box

    return hint


def path_hint(info: SourceInfo, path: list[list[float]]) -> Hint:
    """Say where live tracking saw the object in a stream.

    Frigate already followed the object while the session ran. Its positions
    are a little late and coarse, but they tell which person is the subject
    and where to look, which saves searching the frame.

    Args:
        info: The stream that was tracked live.
        path: Rows of (time, left, top, right, bottom), the box as fractions
            of the frame.
    """
    rows = np.asarray(sorted(path), dtype=np.float64).reshape(-1, 5)

    def hint(when: float) -> tuple[float, float, float, float] | None:
        if len(rows) == 0:
            return None

        nearest = rows[np.argmin(np.abs(rows[:, 0] - when))]

        if abs(nearest[0] - when) > PATH_HINT_REACH_SECONDS:
            return None

        return (
            nearest[1] * info.width,
            nearest[2] * info.height,
            nearest[3] * info.width,
            nearest[4] * info.height,
        )

    return hint


def analyze(
    info: SourceInfo,
    ffmpeg_path: str,
    detector: PersonDetector,
    face_finder: FaceFinder | None,
    threads: int,
    hint: Hint | None = None,
) -> Track:
    """Find the person and the camera movement in every frame of a stream.

    Args:
        info: The stream.
        ffmpeg_path: The ffmpeg binary.
        detector: Finds people.
        face_finder: Finds the face of a found person, if available.
        threads: Decoder threads.
        hint: Where the person is expected at a time, in this stream's pixels.
    """
    width = min(info.width, ANALYSIS_WIDTH)
    width -= width % 2
    height = int(round(info.height * width / info.width / 2)) * 2
    to_source = info.width / width
    motion_size = (MOTION_WIDTH, int(round(height * MOTION_WIDTH / width)))
    to_analysis = width / MOTION_WIDTH
    window = cv2.createHanningWindow(motion_size, cv2.CV_32F)
    stride = max(int(round(info.fps * DETECT_INTERVAL_SECONDS)), 1)

    boxes = np.full((info.frames, 4), np.nan)
    faces = np.full((info.frames, 2), np.nan)
    shift = np.zeros((info.frames, 2))
    follower = PersonFollower(detector, width, height)
    search_every = max(int(round(HINTED_SEARCH_SECONDS / DETECT_INTERVAL_SECONDS)), 1)
    step = 0
    reader = FrameReader(ffmpeg_path, info.path, width, height, "bgr24", threads)
    previous: np.ndarray | None = None
    position = np.zeros(2)
    position_at_detection = np.zeros(2)

    try:
        for index in range(info.frames):
            frame = reader.read()

            if frame is None:
                shift[index:] = position
                break

            small = cv2.cvtColor(
                cv2.resize(frame, motion_size, interpolation=cv2.INTER_AREA),
                cv2.COLOR_BGR2GRAY,
            ).astype(np.float32)

            if previous is not None:
                (dx, dy), response = cv2.phaseCorrelate(previous, small, window)

                if response >= MIN_MOTION_RESPONSE:
                    position = position + np.array([dx, dy]) * to_analysis

            previous = small
            shift[index] = position

            if index % stride:
                continue

            moved = position - position_at_detection
            position_at_detection = position.copy()
            expected = hint(info.frame_time(index)) if hint is not None else None
            step += 1
            box = follower.update(
                frame,
                (moved[0], moved[1]),
                tuple(value / to_source for value in expected) if expected else None,
                hinted=hint is not None,
                search=step % search_every == 0,
            )

            if box is None:
                continue

            boxes[index] = box

            if face_finder is not None:
                face = face_finder.find(frame, box)

                if face is not None:
                    faces[index] = face
    finally:
        reader.close()

    return Track(boxes * to_source, faces * to_source, shift * to_source)


def probe_source(ffprobe_path: str, path: str) -> SourceInfo:
    """Size, frame rate and frame times of a recorded stream."""
    result = sp.run(
        [
            ffprobe_path,
            "-v",
            "error",
            "-show_entries",
            "stream=index,codec_type,width,height:packet=pts_time,stream_index",
            "-of",
            "json",
            path,
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    data = json.loads(result.stdout)
    video = next(s for s in data["streams"] if s["codec_type"] == "video")
    # in frame order: the camera sends no frames out of order
    times = [
        float(packet["pts_time"])
        for packet in data.get("packets", [])
        if packet.get("stream_index") == video["index"] and "pts_time" in packet
    ]
    fps = estimate_fps(times)

    return SourceInfo(
        path=path,
        width=int(video["width"]),
        height=int(video["height"]),
        fps=fps,
        frames=len(times),
        start=dejitter_start(times, fps),
        has_audio=any(s["codec_type"] == "audio" for s in data["streams"]),
    )


def person_is_near(
    times: np.ndarray, wide: SourceInfo, track: Track, settings: RenderSettings
) -> np.ndarray:
    """For every output frame, whether the person is near the camera.

    Judged by how tall they are in the widest view. Where they are not seen
    there, they count as far, so the zoom lens may show them.
    """
    heights = (track.boxes[:, 3] - track.boxes[:, 1]) / wide.height
    filled, valid = fill_gaps(heights, int(round(MAX_GAP_SECONDS * wide.fps)))
    smooth = gaussian_smooth(filled, valid, settings.size_smoothing * wide.fps)
    index = np.clip(
        np.round((times - wide.start) * wide.fps).astype(int), 0, wide.frames - 1
    )
    tall = smooth[index]
    return np.nan_to_num(tall, nan=0.0) >= settings.near_height


def choose_sources(
    times: np.ndarray,
    sources: list[SourceInfo],
    framings: list[Framing],
    min_run: int,
    near: np.ndarray | None = None,
) -> np.ndarray:
    """Pick the stream every output frame is cut from.

    Streams are listed best first: the first one that shows the person at a
    moment wins. Where none does, the last stream (the widest view) is used.

    Args:
        times: The time of every output frame.
        sources: The recorded streams, most detailed first.
        framings: The crop of every frame of each stream.
        min_run: Shortest stretch, in frames, shown from one stream.
        near: For every output frame, whether the person is near the camera.
            A near person is shown from the widest view, where they fit.
    """
    choice = np.full(len(times), len(sources) - 1)

    for order in range(len(sources) - 1, -1, -1):
        info, framing = sources[order], framings[order]
        index = np.round((times - info.start) * info.fps).astype(int)
        inside = (index >= 0) & (index < info.frames)
        shows = np.zeros(len(times), bool)
        shows[inside] = framing.valid[index[inside]]

        if near is not None and order < len(sources) - 1:
            shows &= ~near

        choice[shows] = order

    return enforce_min_run(choice, min_run)


def render(
    output: str,
    sources: list[SourceInfo],
    tracks: list[Track],
    settings: RenderSettings,
    ffmpeg_path: str,
    trigger: float | None = None,
    pre_roll: float = 0.0,
    post_roll: float | None = None,
) -> dict:
    """Render the follow clip from analysed streams.

    Args:
        output: Path of the mp4 to write.
        sources: The recorded streams, most detailed first.
        tracks: Where the person is in each stream.
        settings: Framing and encoding settings.
        ffmpeg_path: The ffmpeg binary.
        trigger: When tracking began, on the recordings' clock. The crop only
            follows the person from then on.
        pre_roll: Seconds shown before the trigger, as the whole widest view.
        post_roll: Seconds shown after the person is last seen, while the
            crop opens up to the whole widest view again.

    Returns:
        A summary: whether a clip was written, its length and how much of it
        came from each stream.
    """
    framings = [
        plan_framing(track, info, settings, trigger, far=order < len(sources) - 1)
        for order, (track, info) in enumerate(zip(tracks, sources))
    ]
    seen: list[float] = []

    for info, framing in zip(sources, framings):
        shown = np.flatnonzero(framing.valid)

        if len(shown):
            seen += [info.frame_time(int(shown[0])), info.frame_time(int(shown[-1]))]

    if not seen:
        return {"success": False, "reason": "the person was not found in the recording"}

    earliest = min(info.start for info in sources)
    latest = max(info.frame_time(info.frames - 1) for info in sources)
    begin, end = clip_window(
        min(seen), max(seen), earliest, latest, trigger, pre_roll, post_roll
    )
    fps = sources[0].fps
    count = int((end - begin) * fps)

    if count < int(fps):
        return {"success": False, "reason": "the person was in view too briefly"}

    times = begin + np.arange(count) / fps
    choice = choose_sources(
        times,
        sources,
        framings,
        int(round(MIN_RUN_SECONDS * fps)),
        person_is_near(times, sources[-1], tracks[-1], settings)
        if len(sources) > 1
        else None,
    )
    readers = [
        FrameReader(
            ffmpeg_path, info.path, info.width, info.height, "yuv420p", settings.threads
        )
        for info in sources
    ]
    command = [
        ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "yuv420p",
        "-s",
        f"{settings.width}x{settings.height}",
        "-r",
        f"{fps:.6f}",
        "-i",
        "-",
    ]
    audio = next((info for info in sources if info.has_audio), None)

    if audio is not None:
        command += [
            "-ss",
            f"{max(begin - audio.start, 0):.3f}",
            "-t",
            f"{count / fps:.3f}",
            "-i",
            audio.path,
            "-map",
            "0:v:0",
            "-map",
            "1:a:0?",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
        ]

    temporary = f"{output}.tmp"
    command += [
        "-c:v",
        "libx264",
        "-preset",
        settings.preset,
        "-crf",
        str(settings.crf),
        "-threads",
        str(settings.threads),
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        temporary,
    ]
    error_log = f"{output}.log"

    with open(error_log, "wb") as errors:
        encoder = sp.Popen(command, stdin=sp.PIPE, stderr=errors)

    assert encoder.stdin is not None
    half_width, half_height = settings.width // 2, settings.height // 2
    written = 0

    try:
        for when, order in zip(times, choice):
            info, framing, reader = sources[order], framings[order], readers[order]
            index = min(max(info.frame_at(when), 0), info.frames - 1)
            frame = reader.seek_forward(index)

            if frame is None:
                break

            crop_height = framing.height[index]
            scale = settings.height / crop_height
            left = (
                framing.center_x[index]
                - crop_height * settings.width / settings.height / 2
            )
            top = framing.center_y[index] - crop_height / 2
            luma = frame[: info.height]
            chroma = frame[info.height :].reshape(2, info.height // 2, info.width // 2)
            planes = [
                crop_plane(luma, left, top, scale, settings.width, settings.height),
                crop_plane(
                    chroma[0], left / 2, top / 2, scale, half_width, half_height
                ),
                crop_plane(
                    chroma[1], left / 2, top / 2, scale, half_width, half_height
                ),
            ]
            encoder.stdin.write(b"".join(plane.tobytes() for plane in planes))
            written += 1
    except BrokenPipeError:
        logger.error("The encoder stopped before the clip was finished")
    finally:
        for reader in readers:
            reader.close()

        encoder.stdin.close()
        encoder.wait()

    with open(error_log, errors="replace") as errors_file:
        encoder_errors = errors_file.read().strip()[-300:]

    os.remove(error_log)

    if encoder.returncode != 0 or written == 0 or not os.path.exists(temporary):
        if os.path.exists(temporary):
            os.remove(temporary)

        return {
            "success": False,
            "reason": f"the clip could not be encoded ({written} of {count} "
            f"frames written, encoder said: {encoder_errors or 'nothing'})",
        }

    os.replace(temporary, output)
    used = choice[:written]

    return {
        "success": True,
        "duration": round(written / fps, 1),
        "begin": round(begin - earliest, 2),
        "first_seen": round(min(seen) - begin, 2),
        "share": [round(float(np.mean(used == i)), 3) for i in range(len(sources))],
        "found": [round(float(np.mean(track.found)), 3) for track in tracks],
    }


def run_job(job: dict) -> dict:
    """Analyse the recorded streams of a session and render its follow clip."""
    settings = RenderSettings(**job.get("settings", {}))
    ffmpeg_path = job["ffmpeg_path"]
    detector = PersonDetector(job["model"], settings.threads)
    face_model = job.get("face_model")
    face_finder = (
        FaceFinder(face_model) if face_model and os.path.exists(face_model) else None
    )
    sources = [
        probe_source(job["ffprobe_path"], path)
        for path in job["sources"]
        if os.path.exists(path)
    ]
    sources = [info for info in sources if info.frames > 0]

    if not sources:
        return {"success": False, "reason": "no recording to work from"}

    starts = [info.start for info in sources]

    if max(starts) - min(starts) > MAX_START_SPREAD_SECONDS:
        # the recordings are not on one clock; they began together, so line
        # them up by their first frames instead
        logger.warning(f"Recordings start at unrelated times: {starts}")

        for info in sources:
            info.start = 0.0

    started = time.monotonic()
    lens_ratio = job.get("lens_ratio")
    tracks: list[Track] = [None] * len(sources)  # type: ignore[list-item]

    # widest view first: it says where to look in the narrower one
    for order in range(len(sources) - 1, -1, -1):
        wider = order + 1
        path = (job.get("paths") or {}).get(sources[order].path)

        if path:
            hint: Hint | None = path_hint(sources[order], path)
        elif lens_ratio and wider < len(sources):
            hint = lens_hint(sources[wider], tracks[wider], sources[order], lens_ratio)
        else:
            hint = None

        tracks[order] = analyze(
            sources[order], ffmpeg_path, detector, face_finder, settings.threads, hint
        )

    analysed = time.monotonic()
    summary = render(
        job["output"],
        sources,
        tracks,
        settings,
        ffmpeg_path,
        trigger=job.get("trigger") if job.get("pre_roll") else None,
        pre_roll=float(job.get("pre_roll") or 0),
        post_roll=job.get("post_roll"),
    )
    summary["seconds"] = {
        "analysis": round(analysed - started, 1),
        "render": round(time.monotonic() - analysed, 1),
    }
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("job", help="JSON file that describes the clip to render")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, stream=sys.stderr)

    # stay out of the way of live detection
    try:
        os.nice(10)
    except OSError:
        pass

    with open(args.job) as job_file:
        job = json.load(job_file)

    summary = run_job(job)
    print(json.dumps(summary))
    return 0 if summary.get("success") else 1


if __name__ == "__main__":
    sys.exit(main())
