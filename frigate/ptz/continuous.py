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

from collections import deque
from dataclasses import dataclass

# an object wanted slower than this share of the camera's slowest speed gets
# short timed moves instead of a continuous pan
SLOWEST_SHARE = 0.6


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

    def reset(self) -> None:
        """Forget the object; the camera is assumed to be stopped."""
        self.commands.clear()
        self.positions.clear()
        self.rate = 0.0
        self.object_rate = 0.0
        self.stop_at = None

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
        """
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

        # a gap means the object was lost; old positions say nothing about now
        if self.positions and seen - self.positions[-1][0] > 2.0:
            self.positions.clear()

        self.positions.append((seen, error + self.camera_angle(seen)))
        return seen

    def report(self, frame_time: float, error: float, now: float) -> float | None:
        """Take a new position of the object and choose the pan speed.

        Args:
            frame_time: Timestamp of the frame the object was found in.
            error: Where the object is in that frame: 0 at the center, 1 at
                the right edge, -1 at the left edge.
            now: The current time, on the same clock as frame_time.

        Returns:
            The signed speed to send to the camera (0 stops it), or None when
            the camera should carry on as it is.
        """
        settings = self.settings
        seen = self.observe(frame_time, error, now)
        self.object_rate, position = self._estimate_object()

        # where the object will be, relative to the camera, at the moment a
        # speed chosen now takes hold
        effective = now + settings.command_delay
        gap = (
            position
            + self.object_rate * (effective - seen)
            - self.camera_angle(effective)
        )
        slowest = self.levels[0].rate

        if self.stop_at is not None and self.rate != 0:
            # a short move is under way and ends on its timer; planning it
            # again from every frame would cut it short
            return None

        self.stop_at = None

        # match the object's speed and close the gap over the horizon
        wanted = self.object_rate + gap / settings.horizon

        if abs(wanted) >= SLOWEST_SHARE * slowest:
            level = min(self.levels, key=lambda lv: abs(lv.rate - abs(wanted)))
            best = level.rate if wanted > 0 else -level.rate

            if (
                self.rate * wanted > 0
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

    def check(self, now: float) -> float | None:
        """Stop the camera when a short move is done or the object is lost.

        Call this several times a second.

        Returns:
            0.0 when the camera must be stopped now, otherwise None.
        """
        if self.rate == 0:
            return None

        done = self.stop_at is not None and now >= self.stop_at
        lost = now - self.last_report > self.settings.coast

        if done or lost:
            self.stop_at = None
            self._command(now, 0.0)
            return 0.0

        return None

    def halt(self, now: float) -> None:
        """Record that the camera was stopped from outside the follower."""
        self.stop_at = None

        if self.rate != 0:
            self._command(now, 0.0)
