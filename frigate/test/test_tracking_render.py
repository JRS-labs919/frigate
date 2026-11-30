"""Tests for the follow clip renderer."""

import unittest
from unittest.mock import MagicMock

import numpy as np

from frigate.ptz.tracking_render import (
    Framing,
    PersonFollower,
    RenderSettings,
    SourceInfo,
    Track,
    box_overlap,
    choose_sources,
    clip_window,
    crop_plane,
    dejitter_start,
    enforce_min_run,
    estimate_fps,
    fill_gaps,
    gaussian_smooth,
    lens_hint,
    path_hint,
    person_is_near,
    plan_framing,
    square_region,
)


def _info(frames: int, width: int = 1920, height: int = 1080, start: float = 0.0):
    return SourceInfo("clip.mkv", width, height, 20.0, frames, start)


def _track(frames: int, box: tuple[float, float, float, float] | None) -> Track:
    boxes = np.full((frames, 4), np.nan)

    if box is not None:
        # the person is looked for on every second frame
        boxes[::2] = box

    return Track(boxes, np.full((frames, 2), np.nan), np.zeros((frames, 2)))


class TestTiming(unittest.TestCase):
    def test_start_ignores_arrival_jitter(self) -> None:
        rng = np.random.default_rng(1)
        times = 1000.0 + np.arange(200) / 20 + rng.uniform(-0.02, 0.02, 200)
        # frames buffered by the server arrive in a burst at the start
        times[:4] = times[4]
        self.assertAlmostEqual(dejitter_start(list(times), 20.0), 1000.0, delta=0.01)

    def test_first_frame_stamped_zero_is_ignored(self) -> None:
        # seen on a Reolink stream: the first frame carries 0, the rest the
        # time of day
        times = [0.0] + list(1795982410.6 + np.arange(1, 400) / 20)
        self.assertEqual(estimate_fps(times), 20.0)
        self.assertAlmostEqual(dejitter_start(times, 20.0), 1795982410.6, delta=0.01)

    def test_frame_rate_snaps_to_a_whole_number(self) -> None:
        times = list(5.0 + np.arange(100) / 25 + 0.003 * np.sin(np.arange(100)))
        self.assertEqual(estimate_fps(times), 25.0)

    def test_source_maps_times_to_frames(self) -> None:
        info = _info(100, start=50.0)
        self.assertEqual(info.frame_at(51.0), 20)
        self.assertAlmostEqual(info.frame_time(20), 51.0)


class TestSeries(unittest.TestCase):
    def test_short_gaps_are_bridged_and_long_ones_are_not(self) -> None:
        values = np.array([0.0, np.nan, 2.0, np.nan, np.nan, np.nan, np.nan, 7.0])
        filled, valid = fill_gaps(values, 2)
        self.assertEqual(filled[1], 1.0)
        self.assertEqual(
            list(valid), [True, True, True, False, False, False, False, True]
        )

    def test_smoothing_removes_jitter_but_keeps_a_ramp(self) -> None:
        ramp = np.arange(100, dtype=float)
        noisy = ramp + np.where(np.arange(100) % 2, 3.0, -3.0)
        smooth = gaussian_smooth(noisy, np.ones(100, bool), 4.0)
        self.assertLess(np.abs(smooth[10:90] - ramp[10:90]).max(), 0.5)

    def test_smoothing_ignores_invalid_samples(self) -> None:
        values = np.array([1.0, 1.0, 999.0, 1.0, 1.0])
        valid = np.array([True, True, False, True, True])
        np.testing.assert_allclose(gaussian_smooth(values, valid, 1.0), 1.0)

    def test_short_runs_take_the_choice_before_them(self) -> None:
        choice = np.array([0, 0, 0, 0, 1, 1, 0, 0, 0, 0, 1, 1, 1, 1])
        self.assertEqual(list(enforce_min_run(choice, 3)), [0] * 10 + [1] * 4)


class TestFraming(unittest.TestCase):
    def test_crop_sits_on_the_head_and_holds_the_chest(self) -> None:
        # a 600 px tall person standing right of the middle
        track = _track(200, (1200.0, 300.0, 1400.0, 900.0))
        framing = plan_framing(track, _info(200), RenderSettings())
        middle = 100
        self.assertAlmostEqual(framing.center_x[middle], 1300.0, delta=2)
        # head and chest: well under the full frame, never under half of it
        self.assertGreaterEqual(framing.height[middle], 540.0)
        self.assertLess(framing.height[middle], 700.0)
        # the head (360) sits in the upper part of the crop
        top = framing.center_y[middle] - framing.height[middle] / 2
        self.assertLess((360.0 - top) / framing.height[middle], 0.45)
        self.assertTrue(framing.valid[middle])

    def test_crop_follows_a_camera_step_without_lag(self) -> None:
        frames = 200
        track = _track(frames, (900.0, 300.0, 1000.0, 900.0))
        # at frame 100 the camera steps: the whole picture, person included,
        # jumps 300 px to the left
        track.shift[100:, 0] = -300.0
        track.boxes[100:, [0, 2]] -= 300.0
        framing = plan_framing(track, _info(frames), RenderSettings())
        self.assertAlmostEqual(framing.center_x[99], 950.0, delta=3)
        self.assertAlmostEqual(framing.center_x[100], 650.0, delta=3)

    def test_crop_opens_up_when_the_person_is_gone(self) -> None:
        frames = 200
        track = _track(frames, (900.0, 300.0, 1000.0, 900.0))
        track.boxes[100:] = np.nan
        framing = plan_framing(track, _info(frames), RenderSettings())
        self.assertLess(framing.height[50], 700.0)
        self.assertAlmostEqual(framing.height[-1], 1080.0, delta=1)
        self.assertFalse(framing.valid[-1])
        # no jump: the crop grows a little every frame
        self.assertLess(np.abs(np.diff(framing.height)).max(), 60.0)

    def test_whole_view_is_shown_before_tracking_begins(self) -> None:
        frames = 300
        # the person is in view from the first frame on
        track = _track(frames, (900.0, 300.0, 1000.0, 900.0))
        info = _info(frames, start=1000.0)
        # tracking began five seconds into the recording
        framing = plan_framing(track, info, RenderSettings(), follow_from=1005.0)
        self.assertAlmostEqual(framing.height[40], 1080.0, delta=1)
        self.assertAlmostEqual(framing.center_x[40], 960.0, delta=1)
        self.assertFalse(framing.valid[40])
        # then the crop closes in on them, without a jump
        self.assertLess(framing.height[150], 700.0)
        self.assertTrue(framing.valid[150])
        self.assertLess(np.abs(np.diff(framing.height)).max(), 60.0)

    def test_clip_runs_from_before_the_trigger_to_after_the_person_is_gone(
        self,
    ) -> None:
        # recordings from 100 to 160; tracking began at 106, person seen 106.4-140
        window = clip_window(106.4, 140.0, 100.0, 160.0, 106.0, 5.0, 5.0)
        self.assertEqual(window, (101.0, 145.0))
        # the recordings set the limits
        self.assertEqual(
            clip_window(106.4, 158.0, 103.0, 160.0, 106.0, 5.0, 5.0), (103.0, 160.0)
        )
        # without padding the clip hugs the person
        self.assertEqual(clip_window(106.4, 140.0, 100.0, 160.0), (105.4, 141.5))

    def test_crop_stays_inside_the_picture(self) -> None:
        track = _track(100, (0.0, 0.0, 120.0, 700.0))
        framing = plan_framing(track, _info(100), RenderSettings())
        width = framing.height * 16 / 9
        self.assertTrue((framing.center_x - width / 2 >= -1e-6).all())
        self.assertTrue((framing.center_y - framing.height / 2 >= -1e-6).all())


class TestSources(unittest.TestCase):
    def _framing(self, valid: np.ndarray) -> Framing:
        zeros = np.zeros(len(valid))
        return Framing(zeros, zeros, zeros, valid)

    def test_zoom_lens_is_used_while_it_shows_the_person(self) -> None:
        zoom, wide = _info(200), _info(200)
        zoom_valid = np.zeros(200, bool)
        zoom_valid[40:120] = True
        times = np.arange(200) / 20
        choice = choose_sources(
            times,
            [zoom, wide],
            [self._framing(zoom_valid), self._framing(np.ones(200, bool))],
            20,
        )
        self.assertEqual(set(choice[:40]), {1})
        self.assertEqual(set(choice[40:120]), {0})
        self.assertEqual(set(choice[120:]), {1})

    def test_near_person_is_shown_from_the_wide_lens(self) -> None:
        # both lenses see the person throughout; they walk up to the camera
        # and are near from the tenth second on
        times = np.arange(400) / 20
        choice = choose_sources(
            times,
            [_info(400), _info(400)],
            [self._framing(np.ones(400, bool)), self._framing(np.ones(400, bool))],
            20,
            near=times >= 10,
        )
        self.assertEqual(set(choice[:200]), {0})
        self.assertEqual(set(choice[200:]), {1})

    def test_near_is_judged_by_height_in_the_wide_view(self) -> None:
        wide = SourceInfo("wide.mkv", 3840, 2160, 20.0, 200, 0.0)
        track = _track(200, (1000.0, 1000.0, 1100.0, 1300.0))
        # 300 px tall at first, 900 px in the second half
        track.boxes[100:] = (1000.0, 1000.0, 1300.0, 1900.0)
        track.boxes[1::2] = np.nan
        near = person_is_near(np.arange(200) / 20, wide, track, RenderSettings())
        self.assertFalse(near[:80].any())
        self.assertTrue(near[120:].all())

    def test_zoom_lens_frames_a_far_person_tighter(self) -> None:
        track = _track(200, (900.0, 300.0, 1000.0, 900.0))
        loose = plan_framing(track, _info(200), RenderSettings())
        tight = plan_framing(track, _info(200), RenderSettings(), far=True)
        self.assertLess(tight.height[100], loose.height[100] * 0.75)

    def test_a_glimpse_in_the_zoom_lens_does_not_cause_a_cut(self) -> None:
        zoom_valid = np.zeros(200, bool)
        zoom_valid[60:66] = True
        choice = choose_sources(
            np.arange(200) / 20,
            [_info(200), _info(200)],
            [self._framing(zoom_valid), self._framing(np.ones(200, bool))],
            20,
        )
        self.assertEqual(set(choice), {1})

    def test_streams_are_lined_up_by_their_start_times(self) -> None:
        # the zoom recording started one second after the wide one
        zoom, wide = _info(100, start=11.0), _info(120, start=10.0)
        times = 10.0 + np.arange(120) / 20
        choice = choose_sources(
            times,
            [zoom, wide],
            [self._framing(np.ones(100, bool)), self._framing(np.ones(120, bool))],
            5,
        )
        self.assertEqual(set(choice[:20]), {1})
        self.assertEqual(set(choice[20:]), {0})


class TestLensHint(unittest.TestCase):
    """The wide lens tells where to look for the person in the zoom lens."""

    def _hint(self, box: tuple[float, float, float, float]):
        wide = SourceInfo("wide.mkv", 3840, 2160, 25.0, 100, 0.0)
        zoom = SourceInfo("zoom.mkv", 1920, 1080, 20.0, 80, 0.0)
        track = _track(100, box)
        return lens_hint(wide, track, zoom, 2.743)

    def test_person_in_the_middle_of_the_wide_view_is_in_the_zoom_view(self) -> None:
        # 200 px tall, centered in the wide frame
        box = self._hint((1870.0, 980.0, 1970.0, 1180.0))(2.0)
        assert box is not None
        self.assertAlmostEqual((box[0] + box[2]) / 2, 960.0, delta=1)
        self.assertAlmostEqual((box[1] + box[3]) / 2, 540.0, delta=1)
        # 2.743 times the magnification at half the pixels per width
        self.assertAlmostEqual(box[3] - box[1], 200 * 2.743 / 2, delta=1)

    def test_person_at_the_side_of_the_wide_view_is_not(self) -> None:
        self.assertIsNone(self._hint((300.0, 980.0, 400.0, 1180.0))(2.0))

    def test_no_hint_when_the_wide_lens_lost_the_person(self) -> None:
        hint = self._hint((1870.0, 980.0, 1970.0, 1180.0))
        # the wide recording is four seconds long
        self.assertIsNone(hint(9.0))


class TestPathHint(unittest.TestCase):
    """Live tracking positions tell the renderer where to look."""

    def test_nearest_position_in_time_is_used(self) -> None:
        info = SourceInfo("wide.mkv", 3840, 2160, 25.0, 500, 1000.0)
        hint = path_hint(
            info, [[1002.0, 0.5, 0.4, 0.6, 0.8], [1000.0, 0.1, 0.2, 0.2, 0.6]]
        )
        self.assertEqual(hint(1000.2), (384.0, 432.0, 768.0, 1296.0))
        self.assertEqual(hint(1001.8), (1920.0, 864.0, 2304.0, 1728.0))

    def test_no_hint_far_from_any_position(self) -> None:
        info = SourceInfo("wide.mkv", 3840, 2160, 25.0, 500, 1000.0)
        hint = path_hint(info, [[1000.0, 0.1, 0.2, 0.2, 0.6]])
        self.assertIsNone(hint(1005.0))
        self.assertIsNone(path_hint(info, [])(1000.0))


class TestFollower(unittest.TestCase):
    def _follower(self, people: list[tuple[float, float, float, float, float]]):
        detector = MagicMock()
        detector.detect.return_value = people
        return PersonFollower(detector, 1920, 1080), detector

    def test_hint_replaces_the_search_of_the_whole_frame(self) -> None:
        # one person in the middle of whatever square is looked at
        follower, detector = self._follower([(0.4, 0.3, 0.6, 0.7, 0.9)])
        frame = np.zeros((1080, 1920, 3), np.uint8)
        box = follower.update(
            frame, (0.0, 0.0), hint=(900.0, 400.0, 1000.0, 700.0), hinted=True
        )
        assert box is not None
        self.assertEqual(detector.detect.call_count, 1)
        self.assertAlmostEqual((box[0] + box[2]) / 2, 950.0, delta=1)

    def test_no_search_while_the_person_is_out_of_view(self) -> None:
        follower, detector = self._follower([])
        frame = np.zeros((1080, 1920, 3), np.uint8)
        self.assertIsNone(
            follower.update(frame, (0.0, 0.0), hint=None, hinted=True, search=False)
        )
        detector.detect.assert_not_called()

    def test_without_hints_the_whole_frame_is_searched(self) -> None:
        follower, detector = self._follower([])
        follower.update(np.zeros((1080, 1920, 3), np.uint8), (0.0, 0.0))
        self.assertGreater(detector.detect.call_count, 5)


class TestImages(unittest.TestCase):
    def test_crop_moves_by_fractions_of_a_pixel(self) -> None:
        plane = np.tile(np.linspace(0, 255, 200, dtype=np.uint8), (100, 1))
        first = crop_plane(plane, 20.0, 10.0, 1.0, 64, 36).astype(float)
        second = crop_plane(plane, 20.5, 10.0, 1.0, 64, 36).astype(float)
        # half a pixel on a 1.28 per pixel ramp
        self.assertAlmostEqual((second - first).mean(), 0.64, delta=0.4)
        self.assertEqual(first.shape, (36, 64))

    def test_shrinking_averages_the_pixels(self) -> None:
        plane = np.zeros((100, 200), np.uint8)
        plane[:, ::2] = 200
        small = crop_plane(plane, 0.0, 0.0, 0.5, 100, 50)
        self.assertTrue((np.abs(small.astype(int) - 100) <= 2).all())

    def test_square_is_padded_past_the_edges(self) -> None:
        frame = np.full((100, 200, 3), 50, np.uint8)
        square, left, top = square_region(frame, 0, 0, 80)
        self.assertEqual(square.shape, (80, 80, 3))
        self.assertEqual((left, top), (-40, -40))
        self.assertEqual(square[0, 0, 0], 114)
        self.assertEqual(square[79, 79, 0], 50)

    def test_overlap(self) -> None:
        self.assertEqual(box_overlap((0, 0, 10, 10), (20, 20, 30, 30)), 0.0)
        self.assertAlmostEqual(box_overlap((0, 0, 10, 10), (0, 0, 10, 5)), 0.5)


if __name__ == "__main__":
    unittest.main()
