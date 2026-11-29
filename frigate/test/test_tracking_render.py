"""Tests for the follow clip renderer."""

import unittest

import numpy as np

from frigate.ptz.tracking_render import (
    Framing,
    RenderSettings,
    SourceInfo,
    Track,
    box_overlap,
    choose_sources,
    crop_plane,
    dejitter_start,
    enforce_min_run,
    estimate_fps,
    fill_gaps,
    gaussian_smooth,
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
