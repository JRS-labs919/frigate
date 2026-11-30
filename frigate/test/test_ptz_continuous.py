"""Tests for continuous autotracking: the follower against a simulated camera."""

import random
import unittest
from collections.abc import Callable
from unittest.mock import MagicMock, patch

from frigate.ptz.continuous import (
    CommandedShift,
    FollowerSettings,
    PanFollower,
    SpeedLevel,
    commanded_turn,
)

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
    blind_when_moving: bool = False,
    settings: FollowerSettings | None = None,
) -> list[tuple[float, float, float]]:
    """Run a follower against a camera that reacts and reports late.

    Args:
        target: Angle of the object at a time, in fields of view.
        seconds: How long to simulate.
        stream_delay: Real delay between the scene and the frame's timestamp.
        rate_error: Real pan rate divided by the calibrated one.
        noise: Detection jitter.
        blind_when_moving: The object is not detected in frames taken while
            the camera turns, as at night, when a pan blurs the picture.
        settings: Follower settings, the defaults when left out.

    Returns:
        For every 10 ms: the time, how far the object is from the middle of
        the frame, and the camera's pan rate.
    """
    rng = random.Random(1)
    follower = PanFollower(LEVELS, settings or FollowerSettings())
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
            if abs(error) <= 1.0 and not (blind_when_moving and rate != 0):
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
        if round(now / step) % 5 == 0:
            velocity = follower.check(now)

            if velocity is not None:
                level = next(
                    (lv.rate for lv in LEVELS if lv.velocity == abs(velocity)), 0.0
                )
                pending.append((now + COMMAND_DELAY, level if velocity > 0 else -level))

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


class TestSearchSimulation(unittest.TestCase):
    """At night a pan blurs the picture and the person is lost in every move."""

    def test_person_is_found_again_after_each_move(self) -> None:
        trace = simulate(lambda now: 0.15 * now, seconds=30.0, blind_when_moving=True)
        errors = [abs(error) for now, error, _ in trace if now >= 3.0]
        # they never leave the wide frame for good, and end up in view
        self.assertLess(max(errors), 1.0)
        self.assertLess(abs(trace[-1][1]), 0.8)

    def test_without_the_search_they_walk_out_of_the_frame(self) -> None:
        trace = simulate(
            lambda now: 0.15 * now,
            seconds=30.0,
            blind_when_moving=True,
            settings=FollowerSettings(search_reach=0.0),
        )
        in_frame = [abs(error) <= 1.0 for now, error, _ in trace if now >= 3.0]
        with_search = simulate(
            lambda now: 0.15 * now, seconds=30.0, blind_when_moving=True
        )
        in_frame_with_search = [
            abs(error) <= 1.0 for now, error, _ in with_search if now >= 3.0
        ]
        self.assertGreaterEqual(sum(in_frame_with_search), sum(in_frame))


class TestFollower(unittest.TestCase):
    def test_camera_angle_follows_the_commands_after_their_delay(self) -> None:
        follower = PanFollower(LEVELS, FollowerSettings(command_delay=0.1))
        follower._command(10.0, 0.45)
        follower._command(12.0, 0.0)
        self.assertAlmostEqual(follower.camera_angle(10.05), 0.0)
        self.assertAlmostEqual(follower.camera_angle(11.1), 0.45)
        # stopped at 12.1, so nothing is added afterwards
        self.assertAlmostEqual(follower.camera_angle(20.0), 0.9)

    def test_lost_object_stops_the_camera_when_searching_is_off(self) -> None:
        follower = PanFollower(LEVELS, FollowerSettings(search_reach=0.0))
        self.assertIsNotNone(self._stand(follower, 0.8))
        self.assertIsNone(follower.check(101.4))
        self.assertEqual(follower.check(102.0), 0.0)
        # only once
        self.assertIsNone(follower.check(102.2))
        self.assertFalse(follower.searching(102.2))

    def _walk_out(self, follower: PanFollower) -> None:
        """A person walks left at 0.3 per second and is then lost."""
        for step in range(8):
            when = 100.0 + step * 0.2
            follower.report(when, -0.3 - 0.3 * step * 0.2, when + 0.3)

    def test_camera_goes_on_after_a_person_who_walked_out_of_view(self) -> None:
        follower = PanFollower(LEVELS, FollowerSettings())
        self._walk_out(follower)
        lost_at = 101.7 + follower.settings.coast + 0.05
        self.assertIsNone(follower.check(101.9))

        # lost: the camera turns left, the way they were walking
        velocity = follower.check(lost_at)
        self.assertTrue(velocity is None or velocity < 0)
        self.assertLess(follower.rate, 0)
        self.assertTrue(follower.searching(lost_at))
        step_ends = follower.stop_at
        assert step_ends is not None

        # the step ends, and the camera stands still to look
        self.assertEqual(follower.check(step_ends + 0.01), 0.0)
        self.assertIsNone(follower.check(step_ends + 1.0))
        self.assertEqual(follower.rate, 0.0)

        # nobody there: it looks further the same way
        again = follower.check(step_ends + follower.settings.search_look + 0.1)
        assert again is not None
        self.assertLess(again, 0)
        second_ends = follower.stop_at
        assert second_ends is not None
        self.assertEqual(follower.check(second_ends + 0.01), 0.0)

        # the search does not go on forever
        turned = abs(follower.camera_angle(second_ends + 60.0))
        when = second_ends

        for _ in range(40):
            when += 1.0
            follower.check(when)

        self.assertLessEqual(
            abs(follower.camera_angle(when + 1.0)) - turned,
            follower.settings.search_reach,
        )
        self.assertEqual(follower.rate, 0.0)
        self.assertFalse(follower.searching(when))

    def test_search_ends_when_the_person_is_seen_again(self) -> None:
        follower = PanFollower(LEVELS, FollowerSettings())
        self._walk_out(follower)
        lost_at = 101.7 + follower.settings.coast + 0.05
        follower.check(lost_at)
        self.assertTrue(follower.searching(lost_at))

        # seen in a frame taken during the search step
        follower.report(lost_at + 0.3, -0.1, lost_at + 0.6)
        self.assertFalse(follower.searching(lost_at + 0.6))
        self.assertIsNone(follower.search)

    def test_person_who_stood_still_is_not_searched_for_far_away(self) -> None:
        follower = PanFollower(LEVELS, FollowerSettings())

        # standing just left of center, then lost (walked behind something)
        for step in range(8):
            when = 100.0 + step * 0.2
            follower.report(when, -0.05, when + 0.3)

        when = 103.0

        for _ in range(100):
            when += 0.1
            self.assertIsNone(follower.check(when))

        self.assertEqual(follower.rate, 0.0)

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

    def _stand(self, follower: PanFollower, error: float) -> float | None:
        """Report a person standing at one place on three frames."""
        velocity = None

        for step in range(3):
            when = 100.0 + step * 0.2
            velocity = follower.report(when, error, when + 0.6)

        return velocity

    def test_velocity_is_signed_like_the_error(self) -> None:
        follower = PanFollower(LEVELS, FollowerSettings())
        velocity = self._stand(follower, -0.8)
        assert velocity is not None
        self.assertLess(velocity, 0)

    def test_camera_waits_until_the_direction_is_known(self) -> None:
        follower = PanFollower(LEVELS, FollowerSettings())
        # a person appears at the right edge; they may be walking in or out
        self.assertIsNone(follower.report(100.0, 0.85, 100.6))
        self.assertIsNone(follower.report(100.2, 0.75, 100.8))
        self.assertEqual(follower.rate, 0.0)

        # they are walking in fast, and will reach the center on their own
        velocity = follower.report(100.4, 0.65, 101.0)
        self.assertAlmostEqual(follower.object_rate, -0.5, delta=0.05)
        self.assertFalse(velocity is not None and velocity > 0)

    def test_gentle_uses_only_the_slowest_speed(self) -> None:
        follower = PanFollower(LEVELS, FollowerSettings())
        velocity = None

        for step in range(3):
            when = 100.0 + step * 0.2
            velocity = follower.report(when, 0.9, when + 0.6, gentle=True)

        # by day this far off center would call for the fastest speed
        self.assertEqual(velocity, LEVELS[0].velocity)


class TestCommandedMovement(unittest.TestCase):
    """The commanded movement stands in when the picture cannot be measured."""

    def test_turn_is_the_commanded_speed_over_the_time_it_held(self) -> None:
        commands = [
            (10.0, 0.45, 0.0),
            (12.0, 0.0, 0.0),
            (13.0, 0.0, -1.0),
            (13.2, 0.0, 0.0),
        ]
        # each command holds from 0.1 s after it was sent
        pan, tilt = commanded_turn(commands, 9.0, 20.0, 0.1)
        self.assertAlmostEqual(pan, 0.9)
        self.assertAlmostEqual(tilt, -0.2)
        # a period inside the pan
        self.assertAlmostEqual(commanded_turn(commands, 10.6, 11.1, 0.1)[0], 0.225)
        # before anything was commanded
        self.assertEqual(commanded_turn(commands, 5.0, 9.0, 0.1), (0.0, 0.0))
        self.assertEqual(commanded_turn([], 5.0, 9.0, 0.1), (0.0, 0.0))

    def _move(
        self, shift: CommandedShift, measured_per_frame: float
    ) -> tuple[float, float]:
        """A two second pan that shifts the picture 150 px per frame."""
        measured = 0.0
        # the camera stands still before the move
        total = shift.update((measured, 0.0), (0.0, 0.0), 99.8)

        for frame in range(10):
            measured += measured_per_frame
            total = shift.update((measured, 0.0), (150.0, 0.0), 100.0 + frame * 0.2)

        return total

    def test_measured_shift_is_used_while_it_keeps_up(self) -> None:
        shift = CommandedShift()
        # by day the picture measures 140 px where 150 were commanded
        self.assertEqual(self._move(shift, 140.0), (1400.0, 0.0))
        self.assertFalse(shift.by_command)

    def test_commanded_shift_takes_over_when_measuring_fails(self) -> None:
        shift = CommandedShift()
        # at night the measurement sees almost nothing of the pan
        self.assertEqual(self._move(shift, 2.0), (1500.0, 0.0))
        self.assertTrue(shift.by_command)

    def _later_move(
        self, shift: CommandedShift, measured: float, per_frame: float, start: float
    ) -> float:
        for frame in range(10):
            measured += per_frame
            shift.update((measured, 0.0), (150.0, 0.0), start + frame * 0.2)

        return measured

    def test_after_a_failed_move_the_next_goes_by_the_command_at_once(self) -> None:
        shift = CommandedShift()
        self._move(shift, 2.0)
        self.assertTrue(shift.failed)

        # in the dark the next move fails too; waiting to find that out again
        # would lose the object in its first frames
        first = shift.update((20.0, 0.0), (150.0, 0.0), 110.0)
        self.assertTrue(shift.by_command)
        self.assertEqual(first, (1650.0, 0.0))

    def test_measuring_is_trusted_again_once_it_works(self) -> None:
        shift = CommandedShift()
        self._move(shift, 2.0)
        # morning: this move measures well, though it still goes by the command
        measured = self._later_move(shift, 20.0, 145.0, 110.0)
        self.assertTrue(shift.by_command)
        # the move after it is taken from the picture again
        self._later_move(shift, measured, 145.0, 120.0)
        self.assertFalse(shift.failed)
        self.assertFalse(shift.by_command)
        self.assertAlmostEqual(shift.total()[0], 1500.0 + 1500.0 + 1450.0)

    def test_stillness_changes_nothing(self) -> None:
        shift = CommandedShift()
        self._move(shift, 2.0)
        before = shift.total()

        for frame in range(20):
            self.assertEqual(
                shift.update((20.0, 0.0), (0.0, 0.0), 103.0 + frame * 0.2), before
            )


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
        tracker.object_types = {"wide": ["person"]}
        metrics = MagicMock()
        metrics.measuring_failed.value = 0
        tracker.ptz_metrics = {"wide": metrics}
        tracker.onvif.pan_continuously = MagicMock(return_value="pan")
        tracker.onvif.tilt_step = MagicMock(return_value="tilt")
        tracker._follower("wide")
        return tracker, _person

    def _watch(
        self,
        tracker,
        obj,
        start: float = 1000.0,
        frames: int = 3,
        new: bool = True,
    ) -> None:
        """Report a standing person on a few frames in a row."""
        for frame in range(frames):
            obj.obj_data["frame_time"] = start + frame * 0.2

            with (
                patch("frigate.ptz.autotrack.asyncio.run_coroutine_threadsafe"),
                patch(
                    "frigate.ptz.autotrack.time.time",
                    return_value=start + frame * 0.2 + 0.4,
                ),
            ):
                tracker._follow("wide", obj, new=new and frame == 0)

    def test_pan_starts_once_the_persons_direction_is_known(self) -> None:
        tracker, person = self._tracker()
        # head near the right edge, vertically centered
        obj = person((1700, 480, 1800, 1000))

        # one sighting does not say whether they are walking in or out
        self._watch(tracker, obj, frames=1)
        tracker.onvif.pan_continuously.assert_not_called()

        # a few frames later they are still there: the camera turns to them,
        # and tells the object tracker how fast the picture now pans
        self._watch(tracker, obj, start=1000.2, frames=2, new=False)
        tracker.onvif.pan_continuously.assert_called_once_with("wide", 0.35, 0.45)
        tracker.onvif.tilt_step.assert_not_called()

    def test_only_the_slowest_speed_is_used_in_the_dark(self) -> None:
        tracker, person = self._tracker()
        # a camera with a slow speed as well
        tracker.followers["wide"] = PanFollower([SpeedLevel(0.2, 0.22), *LEVELS])
        # the camera process reports that the picture cannot be measured
        tracker.ptz_metrics["wide"].measuring_failed.value = 1
        # far off center: by day this would be the fastest speed
        self._watch(tracker, person((1750, 480, 1850, 1000)))
        self.assertEqual(tracker.onvif.pan_continuously.call_args.args[1:], (0.2, 0.22))

    def test_person_too_high_gets_a_tilt_step_and_the_pan_waits(self) -> None:
        tracker, person = self._tracker()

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

        # after the step the pan starts, and frames from before the step
        # ended do not trigger a second tilt
        self._watch(
            tracker, person((1700, 0, 1800, 400)), start=1002.2, frames=3, new=False
        )
        tracker.onvif.pan_continuously.assert_called_once_with("wide", 0.35, 0.45)
        tracker.onvif.tilt_step.assert_called_once()

    def test_ending_the_object_stops_the_pan(self) -> None:
        tracker, person = self._tracker()
        self._watch(tracker, person((1700, 480, 1800, 1000)))
        self.assertNotEqual(tracker.followers["wide"].rate, 0.0)

        with (
            patch("frigate.ptz.autotrack.asyncio.run_coroutine_threadsafe"),
            patch("frigate.ptz.autotrack.time.time", return_value=1001.0),
        ):
            tracker._stop_following("wide")

        self.assertEqual(tracker.onvif.pan_continuously.call_args.args, ("wide", 0))
        self.assertEqual(tracker.followers["wide"].rate, 0.0)

    def test_pan_goes_first_for_a_person_at_the_side_of_the_frame(self) -> None:
        tracker, person = self._tracker()
        # at the left edge and a little low: about to walk out of view
        self._watch(tracker, person((20, 500, 150, 1080)))
        tracker.onvif.tilt_step.assert_not_called()
        self.assertLess(tracker.onvif.pan_continuously.call_args.args[1], 0)

    def test_person_found_again_is_taken_over_while_the_old_object_lingers(
        self,
    ) -> None:
        tracker, person = self._tracker()
        old = person((1700, 480, 1800, 1000))
        old.obj_data["id"] = "old"
        tracker.tracked_object = {"wide": old}
        self._watch(tracker, old)

        def found(when: float):
            new = person((900, 480, 1000, 1000))
            new.obj_data["id"] = "new"
            new.obj_data["frame_time"] = when - 0.4
            new.camera_config.name = "wide"
            new.false_positive = False
            new.previous = {"false_positive": False}
            new.active = True
            return new

        with patch("frigate.ptz.autotrack.asyncio.run_coroutine_threadsafe"):
            with patch("frigate.ptz.autotrack.time.time", return_value=1001.0):
                # the tracked person was reported a moment ago: no takeover
                self.assertFalse(tracker._found_again("wide", found(1001.0)))

            with patch("frigate.ptz.autotrack.time.time", return_value=1003.0):
                # lost for seconds, and a person turns up
                self.assertTrue(tracker._found_again("wide", found(1003.0)))

        self.assertEqual(tracker.tracked_object["wide"].obj_data["id"], "new")

    def test_stepped_tracking_is_used_when_continuous_is_off(self) -> None:
        from frigate.test.test_ptz_tracking_extras import _config, _tracker

        tracker = _tracker(_config(zoom=False, clips=False))
        tracker.followers = {}
        self.assertIsNone(tracker._follower("wide"))


if __name__ == "__main__":
    unittest.main()
