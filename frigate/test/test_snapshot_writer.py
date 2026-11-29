"""Tests for writing object snapshots off the object processing loop."""

import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import cv2
import numpy as np

from frigate.track.tracked_object import TrackedObject


def _tracked_object(frame_cache: dict) -> TrackedObject:
    obj = TrackedObject.__new__(TrackedObject)
    obj.obj_data = {"id": "123.4-abc", "label": "person"}
    obj.frame_cache = frame_cache
    obj.colormap = {}
    obj.camera_config = MagicMock()
    obj.camera_config.name = "front"
    obj.camera_config.snapshots.quality = 70
    obj.thumbnail_data = {
        "frame_time": 100.0,
        "box": (10, 10, 60, 100),
        "score": 0.9,
        "area": 4500,
        "attributes": [],
        "current_estimated_speed": 0,
    }
    return obj


def _frame() -> np.ndarray:
    return cv2.cvtColor(np.full((120, 160, 3), 90, np.uint8), cv2.COLOR_BGR2YUV_I420)


class TestSnapshotWriter(unittest.TestCase):
    def test_snapshot_is_written_after_the_frame_left_the_cache(self) -> None:
        cache = {100.0: {"frame": _frame()}}
        obj = _tracked_object(cache)

        with tempfile.TemporaryDirectory() as clips:
            with patch("frigate.track.tracked_object.CLIPS_DIR", clips):
                write = obj.snapshot_writer()

            assert write is not None
            # nothing is encoded until the writer runs, and by then the cache
            # may have moved on
            self.assertEqual(os.listdir(clips), [])
            cache.clear()
            obj.thumbnail_data = None
            write()

            path = os.path.join(clips, "front-123.4-abc-clean.webp")
            image = cv2.imread(path)
            self.assertEqual(image.shape[:2], (120, 160))

    def test_no_writer_without_a_frame(self) -> None:
        with self.assertLogs("frigate.track.tracked_object", "WARNING"):
            self.assertIsNone(_tracked_object({}).snapshot_writer())

    def test_direct_write_still_works(self) -> None:
        obj = _tracked_object({100.0: {"frame": _frame()}})

        with tempfile.TemporaryDirectory() as clips:
            with patch("frigate.track.tracked_object.CLIPS_DIR", clips):
                obj.write_snapshot_to_disk()
                self.assertEqual(os.listdir(clips), ["front-123.4-abc-clean.webp"])


if __name__ == "__main__":
    unittest.main()
