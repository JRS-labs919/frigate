"""Tests for five point face alignment."""

import unittest
from unittest.mock import MagicMock, patch

import cv2
import numpy as np

# the embeddings package has to be imported first, as the app does, because the
# face model and the embeddings maintainer import each other
import frigate.embeddings  # noqa: F401
from frigate.config.classification import FaceAlignmentEnum, FaceRecognitionConfig
from frigate.data_processing.common.face.model import (
    ARCFACE_INPUT_SIZE,
    ARCFACE_TEMPLATE,
    ArcFaceRecognizer,
    FivePointLandmarkDetector,
    align_face_five_point,
)


def _transform(
    points: np.ndarray, angle: float, scale: float, shift: tuple
) -> np.ndarray:
    """Rotate, scale and translate template points into a fake source image."""
    matrix = cv2.getRotationMatrix2D((56, 56), angle, scale)
    ones = np.ones((len(points), 1), dtype=np.float32)
    return (np.hstack([points, ones]) @ matrix.T + np.array(shift)).astype(np.float32)


class TestAlignFaceFivePoint(unittest.TestCase):
    def test_output_is_arcface_sized(self) -> None:
        image = np.zeros((300, 260, 3), dtype=np.uint8)
        landmarks = _transform(ARCFACE_TEMPLATE, 0, 1.5, (40, 60))

        aligned = align_face_five_point(image, landmarks)

        assert aligned is not None
        self.assertEqual(aligned.shape, (ARCFACE_INPUT_SIZE, ARCFACE_INPUT_SIZE, 3))

    def test_rotated_face_lands_on_template(self) -> None:
        image = np.zeros((400, 400, 3), dtype=np.uint8)
        landmarks = _transform(ARCFACE_TEMPLATE, 25, 2.0, (90, 70))

        # mark each landmark with a distinct color to find it after the warp
        for index, (x, y) in enumerate(landmarks):
            cv2.circle(
                image, (int(round(x)), int(round(y))), 3, (0, 0, 50 * (index + 1)), -1
            )

        aligned = align_face_five_point(image, landmarks)

        assert aligned is not None

        for index, (x, y) in enumerate(ARCFACE_TEMPLATE):
            patch_pixels = aligned[
                int(y) - 2 : int(y) + 3, int(x) - 2 : int(x) + 3, 2
            ].astype(int)
            self.assertLess(abs(int(patch_pixels.max()) - 50 * (index + 1)), 25)

    def test_default_alignment_is_five_point(self) -> None:
        self.assertEqual(
            FaceRecognitionConfig().alignment, FaceAlignmentEnum.five_point
        )


class TestFivePointLandmarkDetector(unittest.TestCase):
    def test_landmarks_are_returned_in_crop_coordinates(self) -> None:
        detector = FivePointLandmarkDetector()
        crop = np.zeros((100, 80, 3), dtype=np.uint8)
        pad = 50  # half of the longest side
        small = np.array([0, 0, 10, 10, *range(10), 0.9], dtype=np.float32)
        large_points = np.arange(10, dtype=np.float32) + pad + 5
        large = np.array([pad, pad, 80, 100, *large_points, 0.8], dtype=np.float32)
        yunet = MagicMock()
        yunet.detect.return_value = (1, np.stack([small, large]))
        detector.detector = yunet

        landmarks = detector.detect(crop)

        assert landmarks is not None
        yunet.setInputSize.assert_called_once_with((180, 200))
        np.testing.assert_allclose(
            landmarks, (large_points - pad).reshape(5, 2), atol=1e-5
        )

    def test_no_face_returns_none(self) -> None:
        detector = FivePointLandmarkDetector()
        yunet = MagicMock()
        yunet.detect.return_value = (1, None)
        detector.detector = yunet

        self.assertIsNone(detector.detect(np.zeros((50, 50, 3), dtype=np.uint8)))

    @patch("frigate.data_processing.common.face.model.os.path.exists")
    def test_missing_model_returns_none(self, exists: MagicMock) -> None:
        exists.return_value = False

        self.assertIsNone(
            FivePointLandmarkDetector().detect(np.zeros((50, 50, 3), dtype=np.uint8))
        )


class TestArcFaceAlignmentSelection(unittest.TestCase):
    def _recognizer(self, alignment: FaceAlignmentEnum) -> ArcFaceRecognizer:
        recognizer = ArcFaceRecognizer.__new__(ArcFaceRecognizer)
        recognizer.config = MagicMock()
        recognizer.config.face_recognition.alignment = alignment
        recognizer.five_point_detector = MagicMock()
        recognizer.align_face = MagicMock(return_value="legacy")  # type: ignore[method-assign]
        return recognizer

    def test_five_point_used_when_landmarks_found(self) -> None:
        recognizer = self._recognizer(FaceAlignmentEnum.five_point)
        recognizer.five_point_detector.detect.return_value = _transform(
            ARCFACE_TEMPLATE, 0, 1.0, (10, 10)
        )

        aligned = recognizer.align_for_embedding(
            np.zeros((150, 150, 3), dtype=np.uint8)
        )

        self.assertEqual(aligned.shape, (ARCFACE_INPUT_SIZE, ARCFACE_INPUT_SIZE, 3))
        recognizer.align_face.assert_not_called()

    def test_falls_back_to_legacy_without_landmarks(self) -> None:
        recognizer = self._recognizer(FaceAlignmentEnum.five_point)
        recognizer.five_point_detector.detect.return_value = None

        self.assertEqual(
            recognizer.align_for_embedding(np.zeros((150, 150, 3), dtype=np.uint8)),
            "legacy",
        )

    def test_legacy_mode_skips_landmark_detection(self) -> None:
        recognizer = self._recognizer(FaceAlignmentEnum.legacy)

        recognizer.align_for_embedding(np.zeros((150, 150, 3), dtype=np.uint8))

        recognizer.five_point_detector.detect.assert_not_called()
        recognizer.align_face.assert_called_once()


if __name__ == "__main__":
    unittest.main()
