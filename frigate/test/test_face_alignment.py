"""Tests for five point face alignment."""

import unittest
from unittest.mock import MagicMock, patch

import cv2
import numpy as np

# the embeddings package has to be imported first, as the app does, because the
# face model and the embeddings maintainer import each other
import frigate.embeddings  # noqa: F401
from frigate.comms.event_metadata_updater import EventMetadataTypeEnum
from frigate.config.classification import FaceAlignmentEnum, FaceRecognitionConfig
from frigate.data_processing.common.face.model import (
    ARCFACE_INPUT_SIZE,
    ARCFACE_TEMPLATE,
    ArcFaceRecognizer,
    FivePointLandmarkDetector,
    align_face_five_point,
    cluster_embeddings,
)
from frigate.data_processing.real_time.face import FaceRealTimeProcessor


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


class TestShareRecognition(unittest.TestCase):
    """A face read by the zoom lens names the person seen by the wide lens."""

    def _processor(self) -> FaceRealTimeProcessor:
        processor = FaceRealTimeProcessor.__new__(FaceRealTimeProcessor)
        processor.config = MagicMock()
        processor.config.cameras = {
            "zoom": MagicMock(),
            "wide": MagicMock(),
        }
        processor.config.cameras["zoom"].face_recognition.share_with = ["wide", "gone"]
        processor.config.cameras["wide"].face_recognition.share_with = []
        processor.sub_label_publisher = MagicMock()
        processor.camera_people = {}
        processor.person_face_history = {}
        processor.camera_current_people = {}
        return processor

    def test_single_unnamed_person_gets_the_name(self) -> None:
        processor = self._processor()
        processor.camera_people = {"wide": {"wide_person": False}}

        processor._share_recognition("zoom", "jake", 0.95)

        processor.sub_label_publisher.publish.assert_called_once_with(
            ("wide_person", "jake", 0.95), EventMetadataTypeEnum.sub_label.value
        )
        self.assertTrue(processor.camera_people["wide"]["wide_person"])

    def test_nothing_shared_when_two_people_are_in_view(self) -> None:
        processor = self._processor()
        processor.camera_people = {"wide": {"first": False, "second": False}}

        processor._share_recognition("zoom", "jake", 0.95)

        processor.sub_label_publisher.publish.assert_not_called()

    def test_existing_name_is_not_overwritten(self) -> None:
        processor = self._processor()
        processor.camera_people = {"wide": {"wide_person": True}}

        processor._share_recognition("zoom", "jake", 0.95)

        processor.sub_label_publisher.publish.assert_not_called()

    def test_expired_person_is_forgotten(self) -> None:
        processor = self._processor()
        processor.camera_people = {"wide": {"left": False, "stayed": False}}

        processor.expire_object("left", "wide")
        processor._share_recognition("zoom", "jake", 0.95)

        processor.sub_label_publisher.publish.assert_called_once_with(
            ("stayed", "jake", 0.95), EventMetadataTypeEnum.sub_label.value
        )


def _direction(axis: int, lean: float = 0.0) -> np.ndarray:
    """A 4D unit-ish vector along one axis, optionally leaning toward the next."""
    vector = np.zeros(4, dtype=np.float32)
    vector[axis] = 1.0
    vector[(axis + 1) % 4] = lean
    return vector


class TestClusterEmbeddings(unittest.TestCase):
    def test_similar_embeddings_share_a_group(self) -> None:
        embeddings = [
            _direction(0),
            _direction(1),
            _direction(0, 0.2) * 5,  # scale must not matter
            _direction(0, -0.2),
            _direction(1, 0.1),
        ]

        groups = cluster_embeddings(embeddings, threshold=0.8)

        self.assertEqual(groups, [[0, 2, 3], [1, 4]])

    def test_dissimilar_embeddings_stay_apart(self) -> None:
        groups = cluster_embeddings([_direction(i) for i in range(3)], threshold=0.5)

        self.assertEqual(sorted(groups), [[0], [1], [2]])

    def test_no_embeddings(self) -> None:
        self.assertEqual(cluster_embeddings([], threshold=0.5), [])


class TestGroupUnknownFaces(unittest.TestCase):
    def _processor(self, embeddings: dict[str, np.ndarray]) -> FaceRealTimeProcessor:
        processor = FaceRealTimeProcessor.__new__(FaceRealTimeProcessor)
        processor.face_config = FaceRecognitionConfig(model_size="large")
        processor.unknown_embeddings = {"deleted.webp": _direction(3)}
        processor.recognizer = MagicMock()
        processor.recognizer.embed.side_effect = lambda img: embeddings[img]
        return processor

    def test_only_people_seen_in_several_objects_are_grouped(self) -> None:
        embeddings = {
            # the same stranger in two tracked objects
            "1.1-aaa-10.0-unknown-0.5.webp": _direction(0),
            "2.2-bbb-20.0-unknown-0.4.webp": _direction(0, 0.1),
            # one visit by somebody else, two frames of the same object
            "3.3-ccc-30.0-unknown-0.3.webp": _direction(1),
            "3.3-ccc-31.0-unknown-0.3.webp": _direction(1, 0.1),
            # a recognized face is not unknown and must be left alone
            "4.4-ddd-40.0-jake-0.95.webp": _direction(0),
        }
        processor = self._processor(embeddings)

        with (
            patch("frigate.data_processing.real_time.face.os.path.isdir") as isdir,
            patch("frigate.data_processing.real_time.face.os.listdir") as listdir,
            patch("frigate.data_processing.real_time.face.cv2.imread") as imread,
        ):
            isdir.return_value = True
            listdir.return_value = list(embeddings.keys())
            # hand the file name through so the fake embedder can look it up
            imread.side_effect = lambda path: path.rsplit("/", 1)[-1]

            groups = processor._group_unknown_faces()

        self.assertEqual(
            groups,
            [["1.1-aaa-10.0-unknown-0.5.webp", "2.2-bbb-20.0-unknown-0.4.webp"]],
        )
        self.assertNotIn("deleted.webp", processor.unknown_embeddings)
        self.assertNotIn("4.4-ddd-40.0-jake-0.95.webp", processor.unknown_embeddings)

    def test_missing_train_folder_gives_no_groups(self) -> None:
        processor = self._processor({})

        with patch("frigate.data_processing.real_time.face.os.path.isdir") as isdir:
            isdir.return_value = False

            self.assertEqual(processor._group_unknown_faces(), [])


if __name__ == "__main__":
    unittest.main()
