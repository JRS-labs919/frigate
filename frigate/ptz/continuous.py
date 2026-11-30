"""Choose the pan speed that keeps a moving object in the middle of the frame.

Stepped autotracking waits until the object is off center, makes one timed
move, then waits for a fresh frame. A walking person is halfway to the edge
of the frame again by the time the cycle repeats. This follower instead runs
the camera continuously and only changes its speed.

The difficulty is delay. A position reaches the follower around a second
after the camera saw it: the camera encodes the frame, the stream carries it
and detection processes it. So the follower keeps its own record of the
speeds it commanded, works out where the camera has turned to since the frame
was taken, estimates how fast the object moves, and picks the speed that puts
the object nearest the center a moment from now.

Everything here is plain arithmetic on times and angles, so it can be tested
against a simulated camera. Angles use the field of view as their unit: 1.0
is the distance from the center of the frame to its edge.
"""

import math
from collections import deque
from dataclasses import dataclass

# an object wanted slower than this share of the camera's slowest speed gets
# short timed moves instead of a continuous pan
SLOWEST_SHARE = 0.6
# a lost object that was moving at least this fast, in fields of view per
# second, is searched for in the direction it was going
SEARCH_MOVING_RATE = 0.05


@dataclass(frozen=True)
class SpeedLevel:
    """One speed the camera can pan at."""

    # value sent to the camera, 0 to 1
    velocity: float
    # how fast the picture then moves, in fields of view per second
    rate: float


@dataclass
class FollowerSettings:
    """Timing of the camera and the detection pipeline, and how tight to follow."""

    # seconds between the camera seeing a scene and the frame's timestamp
    frame_delay: float = 0.55
    # seconds between a command being sent and the camera changing speed
    command_delay: float = 0.15
    # Seconds over which a gap to the center is closed. A long time and a long
    # speed window keep the camera steady when the delays above are off by a
    # few tenths of a second; short ones react faster to a turn but make the
    # camera hunt (see the simulation tests).
    horizon: float = 0.9
    # the camera stays still while the object is expected this close to center
    deadband: float = 0.08
    # a new speed must suit the object this much better (in fields of view per
    # second) than the current one before the camera changes speed
    hysteresis: float = 0.08
    # seconds of positions used to estimate the object's speed
    speed_window: float = 2.0
    # fastest object speed that is believed
    max_object_rate: float = 1.0
    # seconds without a new position before the camera is stopped
    coast: float = 0.9
    # how far a short move goes past an object that is walking away
    lead: float = 0.0
    # When the object is lost the camera goes on in the direction it was
    # moving, in steps, and stands still after each one so that detection,
    # which is poor while the picture moves, can find the object again.
    # Farthest the camera turns in a search, in fields of view; 0 turns
    # searching off.
    search_reach: float = 1.6
    # longest single search step
    search_step: float = 0.6
    # seconds the camera stands still after a step to look
    search_look: float = 2.5
    # pan rate preferred for search steps; the nearest speed is used
    search_rate: float = 0.5


def commanded_turn(
    commands: list[tuple[float, float, float]],
    begin: float,
    end: float,
    command_delay: float,
) -> tuple[float, float]:
    """How far the camera was told to pan and tilt between two moments.

    Args:
        commands: (time sent, pan rate, tilt rate), oldest first. A command
            holds from its delay after it was sent until the next one does.
        begin: Start of the period.
        end: End of the period.
        command_delay: Seconds between a command and the camera obeying it.

    Returns:
        Pan and tilt angles in fields of view; right and up are positive.
    """
    pan = tilt = 0.0

    for index, (sent, pan_rate, tilt_rate) in enumerate(commands):
        start = max(sent + command_delay, begin)
        stop = end

        if index + 1 < len(commands):
            stop = min(commands[index + 1][0] + command_delay, end)

        if stop > start:
            pan += pan_rate * (stop - start)
            tilt += tilt_rate * (stop - start)

    return pan, tilt


class CommandedShift:
    """Follow the picture's shift by the commanded movement when measuring fails.

    The shift of the picture during a camera move is normally measured from
    the picture itself. In the dark, or when the move blurs the picture, that
    measurement reports next to nothing, objects are then looked for where
    they were before the move, and they are lost. The commanded movement is
    less exact, because its timing is only known to a few tenths of a second,
    so it is used only for moves in which the measurement clearly fails.
    """

    # a move must be commanded at least this far, in pixels, before the
    # measurement is judged
    MIN_COMMANDED = 400.0
    # The measurement fails when it sees less than this share of the move. A
    # working measurement can trail the commanded movement by a few tenths
    # of a second, so the bar is well below all of it.
    MIN_MEASURED_SHARE = 0.4
    # seconds without a commanded movement that separate two moves
    QUIET = 1.0

    def __init__(self) -> None:
        # shift up to the start of the current move
        self.base = (0.0, 0.0)
        self.measured_before: tuple[float, float] | None = None
        self.move_measured = (0.0, 0.0)
        self.move_commanded = (0.0, 0.0)
        self.by_command = False
        self.last_commanded_at: float | None = None
        # whether the measurement failed in the last move; in the dark it
        # fails in every move, so the next one goes by the command from its
        # first frame instead of after the object has already been lost
        self.failed = False

    def _judge(self) -> None:
        """Note whether the move that just ended could be measured."""
        told = math.hypot(*self.move_commanded)

        if told >= self.MIN_COMMANDED:
            self.failed = (
                math.hypot(*self.move_measured) < self.MIN_MEASURED_SHARE * told
            )

    def update(
        self,
        measured_total: tuple[float, float] | None,
        commanded: tuple[float, float],
        when: float,
    ) -> tuple[float, float]:
        """Take one frame's measurements and return the picture's total shift.

        Args:
            measured_total: The shift measured from the pictures so far, or
                None when there is no measurement.
            commanded: The shift the commanded movement makes since the last
                frame, in pixels.
            when: When the frame was taken.

        Returns:
            The total shift of the picture, in pixels.
        """
        measured_step = (0.0, 0.0)

        if measured_total is not None:
            if self.measured_before is not None:
                measured_step = (
                    measured_total[0] - self.measured_before[0],
                    measured_total[1] - self.measured_before[1],
                )

            self.measured_before = measured_total

        if abs(commanded[0]) + abs(commanded[1]) > 0.5:
            if (
                self.last_commanded_at is None
                or when - self.last_commanded_at > self.QUIET
            ):
                # a new move begins
                self._judge()
                self.base = self.total()
                self.move_measured = (0.0, 0.0)
                self.move_commanded = (0.0, 0.0)
                self.by_command = self.failed

            self.last_commanded_at = when

        self.move_measured = (
            self.move_measured[0] + measured_step[0],
            self.move_measured[1] + measured_step[1],
        )
        self.move_commanded = (
            self.move_commanded[0] + commanded[0],
            self.move_commanded[1] + commanded[1],
        )
        told = math.hypot(*self.move_commanded)

        if (
            not self.by_command
            and told >= self.MIN_COMMANDED
            and math.hypot(*self.move_measured) < self.MIN_MEASURED_SHARE * told
        ):
            self.by_command = True
            self.failed = True

        return self.total()

    def total(self) -> tuple[float, float]:
        move = self.move_commanded if self.by_command else self.move_measured
        return (self.base[0] + move[0], self.base[1] + move[1])


class PanFollower:
    """Pick pan speeds for one tracked object from delayed position reports."""

    def __init__(
        self, levels: list[SpeedLevel], settings: FollowerSettings | None = None
    ) -> None:
        self.settings = settings or FollowerSettings()
        self.levels = sorted(levels, key=lambda level: level.rate)
        # speeds the camera was told to run at: (time sent, signed rate)
        self.commands: deque[tuple[float, float]] = deque(maxlen=400)
        # object positions that do not move with the camera: (time seen, angle)
        self.positions: deque[tuple[float, float]] = deque(maxlen=60)
        self.rate = 0.0
        self.last_report = 0.0
        self.object_rate = 0.0
        # when a short move toward a slow object ends
        self.stop_at: float | None = None
        # where the object was at its last report, and when
        self.last_position = 0.0
        self.last_seen = 0.0
        # whether there are enough positions to tell the object's speed
        self.speed_known = False
        # the search for a lost object: its direction, how far it may still
        # go, the next step and when the camera has looked long enough
        self.search: dict[str, float] | None = None

    def reset(self) -> None:
        """Forget the object; the camera is assumed to be stopped."""
        self.commands.clear()
        self.positions.clear()
        self.rate = 0.0
        self.object_rate = 0.0
        self.stop_at = None
        self.search = None

    def searching(self, now: float) -> bool:
        """Whether the camera is still looking for a lost object."""
        search = self.search
        return search is not None and (
            search["step"] > 0 or self.stop_at is not None or now < search["look_until"]
        )

    def lost(self, now: float) -> bool:
        """Whether the object has not been reported for a moment."""
        return bool(self.positions) and now - self.last_report > self.settings.coast

    def camera_angle(self, when: float) -> float:
        """How far the camera has turned by a time, from the commanded speeds.

        The origin is arbitrary. Only differences between two times matter.
        """
        angle = 0.0
        commands = list(self.commands)

        for index, (sent, rate) in enumerate(commands):
            start = sent + self.settings.command_delay

            if start >= when:
                break

            end = (
                commands[index + 1][0] + self.settings.command_delay
                if index + 1 < len(commands)
                else when
            )
            angle += rate * (min(end, when) - start)

        return angle

    def _estimate_object(self) -> tuple[float, float]:
        """Speed of the object and where it was when last seen.

        Both come from a straight line fitted to its recent positions, which
        steadies them against the jitter of single detections.

        Returns:
            The speed, and the fitted position at the time of the last report.
            The speed is 0 until there are enough positions to know it; see
            speed_known.
        """
        self.speed_known = False
        latest, last_angle = self.positions[-1]
        recent = [
            (seen, angle)
            for seen, angle in self.positions
            if latest - seen <= self.settings.speed_window
        ]

        if len(recent) < 3 or recent[-1][0] - recent[0][0] < 0.3:
            return 0.0, last_angle

        mean_time = sum(seen for seen, _ in recent) / len(recent)
        mean_angle = sum(angle for _, angle in recent) / len(recent)
        spread = sum((seen - mean_time) ** 2 for seen, _ in recent)

        if spread <= 0:
            return 0.0, last_angle

        slope = (
            sum((seen - mean_time) * (angle - mean_angle) for seen, angle in recent)
            / spread
        )
        limit = self.settings.max_object_rate
        slope = max(-limit, min(limit, slope))
        self.speed_known = True
        return slope, mean_angle + slope * (latest - mean_time)

    def _command(self, now: float, rate: float) -> None:
        self.commands.append((now, rate))
        self.rate = rate

    def observe(self, frame_time: float, error: float, now: float) -> float:
        """Take a new position of the object without choosing a speed.

        Used while something else has the camera, such as a tilt step, so the
        object's path is still known when the pan resumes.

        Returns:
            The time the camera saw the object.
        """
        seen = frame_time - self.settings.frame_delay
        self.last_report = now

        if self.search is not None:
            # found again: the search is over, and so is its step
            self.search = None
            self.stop_at = None

        # a gap means the object was lost; old positions say nothing about now
        if self.positions and seen - self.positions[-1][0] > 2.0:
            self.positions.clear()

        self.positions.append((seen, error + self.camera_angle(seen)))
        return seen

    def report(
        self, frame_time: float, error: float, now: float, gentle: bool = False
    ) -> float | None:
        """Take a new position of the object and choose the pan speed.

        Args:
            frame_time: Timestamp of the frame the object was found in.
            error: Where the object is in that frame: 0 at the center, 1 at
                the right edge, -1 at the left edge.
            now: The current time, on the same clock as frame_time.
            gentle: Only use the slowest speed. For the dark, where a faster
                pan blurs the picture so much that the object is lost in it.

        Returns:
            The signed speed to send to the camera (0 stops it), or None when
            the camera should carry on as it is.
        """
        settings = self.settings
        seen = self.observe(frame_time, error, now)
        self.object_rate, position = self._estimate_object()
        self.last_position, self.last_seen = position, seen

        # where the object will be, relative to the camera, at the moment a
        # speed chosen now takes hold
        effective = now + settings.command_delay
        gap = (
            position
            + self.object_rate * (effective - seen)
            - self.camera_angle(effective)
        )
        slowest = self.levels[0].rate
        levels = self.levels[:1] if gentle else self.levels

        if not self.speed_known and self.rate == 0:
            # A person who has just appeared at the side of the frame may be
            # walking in or out. Turning toward them at once, before their
            # direction is known, is wrong half of the time, and with the
            # delay it cannot be undone in time. A few frames settle it.
            return None

        if self.stop_at is not None and self.rate != 0:
            # a short move is under way and ends on its timer; planning it
            # again from every frame would cut it short
            return None

        self.stop_at = None

        # match the object's speed and close the gap over the horizon
        wanted = self.object_rate + gap / settings.horizon

        if abs(wanted) >= SLOWEST_SHARE * slowest:
            level = min(levels, key=lambda lv: abs(lv.rate - abs(wanted)))
            best = level.rate if wanted > 0 else -level.rate

            if (
                self.rate * wanted > 0
                and abs(self.rate) <= levels[-1].rate
                and abs(self.rate - wanted) <= abs(best - wanted) + settings.hysteresis
            ):
                best = self.rate
        elif abs(gap) <= settings.deadband or (
            gap * self.object_rate < 0 and abs(gap) < abs(self.object_rate) * 1.5
        ):
            # Close enough, or the camera is ahead of an object that reaches
            # the center on its own within moments: wait. Turning back toward
            # an approaching object only makes the camera jerk.
            best = 0.0
        else:
            # too slow for the camera: close the gap at its slowest speed and
            # stop on a timer, without waiting for the next frame
            best = slowest if gap > 0 else -slowest
            closing = slowest - abs(self.object_rate)
            distance = abs(gap)

            if gap * self.object_rate > 0:
                # the object is walking away: go a little past it, so the
                # next move is needed later
                distance += min(settings.lead, abs(self.object_rate))

            self.stop_at = now + max(distance / max(closing, 0.05), 0.15)

        if best == self.rate:
            return None

        self._command(now, best)
        return self.velocity_for(best)

    def velocity_for(self, rate: float) -> float:
        """The camera velocity that produces a signed pan rate."""
        if rate == 0:
            return 0.0

        level = min(self.levels, key=lambda level: abs(level.rate - abs(rate)))
        return level.velocity if rate > 0 else -level.velocity

    def _plan_search(self, now: float) -> dict[str, float]:
        """Decide where to look for an object that has just been lost.

        The camera first turns to where the object should be by now. If the
        object was moving, further steps follow in its direction.
        """
        settings = self.settings
        effective = now + settings.command_delay
        gap = (
            self.last_position
            + self.object_rate * (effective - self.last_seen)
            - self.camera_angle(effective)
        )
        moving = abs(self.object_rate) >= SEARCH_MOVING_RATE

        if settings.search_reach <= 0:
            direction, first = 0.0, 0.0
        elif moving:
            direction = 1.0 if self.object_rate > 0 else -1.0
            # to where it is heading, and a little beyond
            first = max(gap * direction, 0.0) + min(abs(self.object_rate) * 1.5, 0.5)
        elif abs(gap) >= 2 * settings.deadband:
            # it stood off center when it was lost: center that place
            direction = 1.0 if gap > 0 else -1.0
            first = abs(gap)
        else:
            direction, first = 0.0, 0.0

        return {
            "direction": direction,
            "step": min(first, 1.0, settings.search_reach),
            "left": settings.search_reach,
            # only an object that was moving is worth following further
            "next": settings.search_step if moving else 0.0,
            "look_until": 0.0,
        }

    def check(self, now: float) -> float | None:
        """End short moves, and search for the object when it is lost.

        Call this several times a second.

        Returns:
            The signed speed to send to the camera (0 stops it), or None when
            the camera should carry on as it is.
        """
        settings = self.settings

        if self.stop_at is not None and self.rate != 0 and now >= self.stop_at:
            # a short move or a search step is done
            self.stop_at = None
            self._command(now, 0.0)

            if self.search is not None:
                self.search["look_until"] = now + settings.search_look

            return 0.0

        if not self.lost(now):
            return None

        if self.search is None:
            self.search = self._plan_search(now)
            # a move that was under way ends here; the search takes over
            self.stop_at = None

        search = self.search

        if self.stop_at is not None or now < search["look_until"]:
            # turning, or standing still to look
            return None

        step = min(search["step"], search["left"])

        if step <= 0.02:
            # nowhere left to look
            search["step"] = 0.0

            if self.rate != 0:
                self._command(now, 0.0)
                return 0.0

            return None

        level = min(self.levels, key=lambda lv: abs(lv.rate - settings.search_rate))
        rate = level.rate * search["direction"]
        search["left"] -= step
        search["step"] = search["next"]
        self.stop_at = now + step / level.rate

        if rate == self.rate:
            return None

        self._command(now, rate)
        return self.velocity_for(rate)

    def halt(self, now: float) -> None:
        """Record that the camera was stopped from outside the follower."""
        self.stop_at = None

        if self.rate != 0:
            self._command(now, 0.0)
