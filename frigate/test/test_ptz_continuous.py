"""Tests for continuous autotracking: the follower against a simulated camera."""

import random
import unittest
from collections.abc import Callable
from unittest.mock import MagicMock, patch

from frigate.ptz.continuous import FollowerSettings, PanFollower, SpeedLevel

LEVELS = [SpeedLevel(0.35, 0.45), SpeedLevel(0.5, 0.75)]
# what was measured on a TrackMix behind a 4K detect stream
STREAM_DELAY = 0.55
PROCESS_DELAY = 0.65
COMMAND_DELAY = 0.15
# the zoom lens shows this much either side of the wide view's center
ZOOM_HALF_VIEW = 0.3


def simulate(
    target: Callable[[float], float],
    seconds: float = 20.0,
    stream_delay: float = STREAM_DELAY,
    rate_error: float = 1.0,
    noise: float = 0.01,
) -> list[tuple[float, float, float]]:
    """Run a follower against a camera that reacts and reports late.

    Args:
        target: Angle of the object at a time, in fields of view.
        seconds: How long to simulate.
        stream_delay: Real delay between the scene and the frame's timestamp.
        rate_error: Real pan rate divided by the calibrated one.
        noise: Detection jitter.

    Returns:
        For every 10 ms: the time, how far the object is from the middle of
        the frame, and the camera's pan rate.
    """
    rng = random.Random(1)
    follower = PanFollower(LEVELS, FollowerSettings())
    step = 0.01
    camera, rate, now, next_frame = 0.0, 0.0, 0.0, 0.0
    pending: list[tuple[float, float]] = []
    frames: list[tuple[float, float, float]] = []
    trace = []

    while now < seconds:
        while pending and pending[0][0] <= now:
            rate = pending.pop(0)[1]

        camera += rate * rate_error * step
        error = target(now) - camera
        trace.append((now, error, rate))

        if now >= next_frame:
            next_frame += 0.2

            # the object is only seen while it is in the wide frame
            if abs(error) <= 1.0:
                frames.append(
                    (
                        now + stream_delay + PROCESS_DELAY,
                        now + stream_delay,
                        error + rng.gauss(0, noise),
                    )
                )

        while frames and frames[0][0] <= now:
            _, frame_time, seen_error = frames.pop(0)
            velocity = follower.report(frame_time, seen_error, now)

            if velocity is not None:
                level = next(
                    (lv.rate for lv in LEVELS if lv.velocity == abs(velocity)), 0.0
                )
                signed = level if velocity > 0 else -level
                pending.append((now + COMMAND_DELAY, signed))

        # the tracker's watchdog looks several times a second
        if round(now / step) % 5 == 0 and follower.check(now) is not None:
            pending.append((now + COMMAND_DELAY, 0.0))

        now += step

    return trace


def in_zoom_view(trace: list[tuple[float, float, float]], after: float = 3.0) -> float:
    errors = [abs(error) for now, error, _ in trace if now >= after]
    return sum(error <= ZOOM_HALF_VIEW for error in errors) / len(errors)


def speed_changes(trace: list[tuple[float, float, float]]) -> int:
    return sum(1 for a, b in zip(trace, trace[1:]) if a[2] != b[2])


class TestFollowerSimulation(unittest.TestCase):
    def test_still_object_near_the_center_is_left_alone(self) -> None:
        trace = simulate(lambda now: 0.05)
        self.assertEqual(speed_changes(trace), 0)

    def test_still_object_off_center_is_centered_once(self) -> None:
        trace = simulate(lambda now: 0.5)
        self.assertLess(abs(trace[-1][1]), 0.1)
        # a move there and a touch up, no hunting back and forth afterwards
        self.assertLessEqual(speed_changes(trace), 6)
        self.assertEqual(trace[-1][2], 0.0)

    def test_walking_person_stays_in_the_zoom_view(self) -> None:
        for speed in (0.1, 0.2, 0.3, -0.3):
            with self.subTest(speed=speed):
                trace = simulate(lambda now, speed=speed: speed * now)
                self.assertGreater(in_zoom_view(trace), 0.97)

    def test_person_at_the_camera_top_speed_is_caught_up_with(self) -> None:
        trace = simulate(lambda now: 0.45 * now)
        self.assertGreater(in_zoom_view(trace), 0.9)

    def test_person_who_stops_is_not_left_behind(self) -> None:
        trace = simulate(lambda now: 0.3 * min(now, 8.0))
        self.assertLess(abs(trace[-1][1]), 0.15)
        # the camera stands still at the end
        self.assertEqual(trace[-1][2], 0.0)

    def test_turning_back_is_recovered_from(self) -> None:
        def there_and_back(now: float) -> float:
            return 0.2 * now if now < 8 else 0.2 * (16 - now)

        trace = simulate(there_and_back)
        # the camera overshoots the turn by the delay, then catches up
        self.assertGreater(in_zoom_view(trace), 0.65)
        self.assertLess(abs(trace[-1][1]), 0.3)

    def test_wrong_delay_and_speed_settings_still_follow(self) -> None:
        for stream_delay, rate_error in (
            (0.35, 1.0),
            (0.8, 1.0),
            (0.55, 0.85),
            (0.55, 1.15),
        ):
            with self.subTest(stream_delay=stream_delay, rate_error=rate_error):
                trace = simulate(
                    lambda now: 0.25 * now,
                    stream_delay=stream_delay,
                    rate_error=rate_error,
                )
                self.assertGreater(in_zoom_view(trace), 0.9)


class TestFollower(unittest.TestCase):
    def test_camera_angle_follows_the_commands_after_their_delay(self) -> None:
        follower = PanFollower(LEVELS, FollowerSettings(command_delay=0.1))
        follower._command(10.0, 0.45)
        follower._command(12.0, 0.0)
        self.assertAlmostEqual(follower.camera_angle(10.05), 0.0)
        self.assertAlmostEqual(follower.camera_angle(11.1), 0.45)
        # stopped at 12.1, so nothing is added afterwards
        self.assertAlmostEqual(follower.camera_angle(20.0), 0.9)

    def test_lost_object_stops_the_camera(self) -> None:
        follower = PanFollower(LEVELS, FollowerSettings())
        self.assertIsNotNone(follower.report(100.0, 0.8, 100.6))
        self.assertIsNone(follower.check(101.0))
        self.assertEqual(follower.check(101.6), 0.0)
        # only once
        self.assertIsNone(follower.check(101.8))

    def test_camera_does_not_turn_back_to_a_person_walking_to_the_center(
        self,
    ) -> None:
        follower = PanFollower(LEVELS, FollowerSettings())

        # a person a little left of center, walking right at 0.2 per second,
        # seen by a camera that stands still
        for step in range(10):
            when = 100.0 + step * 0.2
            error = -0.25 + 0.2 * step * 0.2

            if step < 3:
                # too few positions to know their speed yet
                follower.observe(when, error, when + 0.3)
            else:
                # they are coming to the center on their own, so the camera
                # never turns left toward where they were
                velocity = follower.report(when, error, when + 0.3)
                self.assertFalse(velocity is not None and velocity < 0)
                self.assertAlmostEqual(follower.object_rate, 0.2, delta=0.03)

    def test_short_move_runs_to_its_timer_and_leads_a_walker(self) -> None:
        # a camera with one fast speed, like a Reolink E1
        fast = [SpeedLevel(0.5, 1.15)]

        def plan(lead: float) -> tuple[PanFollower, float]:
            follower = PanFollower(fast, FollowerSettings(deadband=0.25, lead=lead))

            # a person right of center walking right at 0.1 per second
            for step in range(6):
                when = 100.0 + step * 0.2
                follower.observe(when, 0.2 + 0.1 * step * 0.2, when + 0.3)

            self.assertGreater(follower.report(101.2, 0.32, 101.5), 0)
            assert follower.stop_at is not None
            return follower, follower.stop_at - 101.5

        follower, plain = plan(0.0)
        _, leading = plan(0.15)
        # the lead makes the move longer, so the next one is needed later
        self.assertGreater(leading, plain + 0.05)

        # frames that arrive during the move do not cut it short
        stop_at = follower.stop_at
        self.assertIsNone(follower.report(101.4, 0.2, 101.6))
        self.assertEqual(follower.stop_at, stop_at)
        self.assertIsNone(follower.check(stop_at - 0.01))
        self.assertEqual(follower.check(stop_at + 0.01), 0.0)

    def test_velocity_is_signed_like_the_error(self) -> None:
        follower = PanFollower(LEVELS, FollowerSettings())
        self.assertLess(follower.report(100.0, -0.8, 100.6), 0)


class TestFollowIntegration(unittest.TestCase):
    """The autotracker turns object positions into camera commands."""

    def _tracker(self):
        from frigate.test.test_ptz_tracking_extras import _config, _person, _tracker

        config = _config(zoom=False, clips=False)
        onvif = config.cameras["wide"].onvif
        onvif.autotracking.continuous.enabled = True
        onvif.emulated_relative_move.enabled = True
        onvif.emulated_relative_move.velocity = 0.35
        onvif.emulated_relative_move.pan_rate = 0.45
        tracker = _tracker(config)
        tracker.followers = {}
        tracker.follow_locks = {}
        tracker.follow_hold = {}
        tracker.follow_tilt_ready = {}
        tracker.follow_watchdogs = {"wide": MagicMock()}
        tracker.onvif.pan_continuously = MagicMock(return_value="pan")
        tracker.onvif.tilt_step = MagicMock(return_value="tilt")
        return tracker, _person

    def test_person_at_the_side_starts_a_pan_toward_them(self) -> None:
        tracker, person = self._tracker()
        self.assertIsNotNone(tracker._follower("wide"))

        # head near the right edge, vertically centered
        with (
            patch("frigate.ptz.autotrack.asyncio.run_coroutine_threadsafe") as run,
            patch("frigate.ptz.autotrack.time.time", return_value=1000.6),
        ):
            tracker._follow("wide", person((1700, 480, 1800, 1000)), new=True)

        tracker.onvif.pan_continuously.assert_called_once_with("wide", 0.35)
        tracker.onvif.tilt_step.assert_not_called()
        run.assert_called_once()

    def test_person_too_high_gets_a_tilt_step_and_the_pan_waits(self) -> None:
        tracker, person = self._tracker()
        tracker._follower("wide")

        with (
            patch("frigate.ptz.autotrack.asyncio.run_coroutine_threadsafe"),
            patch("frigate.ptz.autotrack.time.time", return_value=1000.6),
        ):
            # centered left to right, head at the very top of the frame
            tracker._follow("wide", person((900, 0, 1020, 400)), new=True)
            tracker.onvif.tilt_step.assert_called_once()
            self.assertGreater(tracker.onvif.tilt_step.call_args.args[1], 0)
            tracker.onvif.pan_continuously.assert_not_called()

            # while the step runs the pan waits, but the person is still watched
            tracker._follow("wide", person((1700, 480, 1800, 1000)))
            tracker.onvif.pan_continuously.assert_not_called()
            self.assertEqual(len(tracker.followers["wide"].positions), 2)

        with (
            patch("frigate.ptz.autotrack.asyncio.run_coroutine_threadsafe"),
            patch("frigate.ptz.autotrack.time.time", return_value=1003.0),
        ):
            # after the step the pan starts, and a frame from before the
            # step ended does not trigger a second tilt
            late = person((1700, 0, 1800, 400))
            late.obj_data["frame_time"] = 1002.4
            tracker._follow("wide", late)
            tracker.onvif.pan_continuously.assert_called_once_with("wide", 0.35)
            tracker.onvif.tilt_step.assert_called_once()

    def test_ending_the_object_stops_the_pan(self) -> None:
        tracker, person = self._tracker()
        tracker._follower("wide")

        with (
            patch("frigate.ptz.autotrack.asyncio.run_coroutine_threadsafe"),
            patch("frigate.ptz.autotrack.time.time", return_value=1000.6),
        ):
            tracker._follow("wide", person((1700, 480, 1800, 1000)), new=True)
            tracker._stop_following("wide")

        self.assertEqual(tracker.onvif.pan_continuously.call_args.args, ("wide", 0))
        self.assertEqual(tracker.followers["wide"].rate, 0.0)

    def test_stepped_tracking_is_used_when_continuous_is_off(self) -> None:
        from frigate.test.test_ptz_tracking_extras import _config, _tracker

        tracker = _tracker(_config(zoom=False, clips=False))
        tracker.followers = {}
        self.assertIsNone(tracker._follower("wide"))


if __name__ == "__main__":
    unittest.main()
