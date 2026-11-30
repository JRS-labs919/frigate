from enum import Enum

from pydantic import Field, field_validator

from ..base import FrigateBaseModel
from ..env import EnvString
from .objects import DEFAULT_TRACKED_OBJECTS

__all__ = ["OnvifConfig", "PtzAutotrackConfig", "ZoomingModeEnum"]


class ZoomingModeEnum(str, Enum):
    disabled = "disabled"
    absolute = "absolute"
    relative = "relative"


class AutotrackAimEnum(str, Enum):
    center = "center"
    head = "head"


class PanSpeedConfig(FrigateBaseModel):
    velocity: float = Field(
        gt=0.0,
        le=1.0,
        title="Velocity",
        description="Continuous move velocity (0 to 1) sent to the camera.",
    )
    pan_rate: float = Field(
        gt=0.0,
        title="Pan rate",
        description="How far the image pans per second at this velocity, where 1.0 moves the frame center to the frame edge.",
    )


class ContinuousTrackingConfig(FrigateBaseModel):
    enabled: bool = Field(
        default=False,
        title="Continuous tracking",
        description="Follow the tracked object by panning continuously and adjusting the speed, instead of making one timed move and waiting for the next frame. Needs emulated relative moves, whose velocities and pan rates give the speeds to choose from.",
    )
    frame_delay: float = Field(
        default=0.55,
        ge=0.0,
        le=3.0,
        title="Frame delay",
        description="Seconds between the camera seeing a scene and Frigate receiving the frame. Continuous tracking uses it to work out where the camera has turned to since a frame was taken.",
    )
    command_delay: float = Field(
        default=0.15,
        ge=0.0,
        le=2.0,
        title="Command delay",
        description="Seconds between a speed command being sent and the camera changing speed.",
    )
    deadband: float = Field(
        default=0.08,
        ge=0.0,
        le=0.5,
        title="Still zone",
        description="The camera stays still while the object is expected within this distance of the frame center, where 1.0 is the distance from the center to the frame edge.",
    )
    lead: float = Field(
        default=0.0,
        ge=0.0,
        le=0.5,
        title="Lead",
        description="For cameras whose slowest pan is much faster than a walking person: how far a short move goes past an object that is walking away, where 1.0 is the distance from the frame center to its edge. A lead means fewer, larger moves.",
    )
    search_reach: float = Field(
        default=1.6,
        ge=0.0,
        le=6.0,
        title="Search reach",
        description="When the tracked object is lost, the camera goes on in the direction it was moving, a step at a time, standing still after each step to look for it. This is the farthest it turns in such a search, where 1.0 is the distance from the frame center to its edge. 0 turns searching off. Allow for it in the return timeout.",
    )
    tilt_tolerance: float = Field(
        default=0.2,
        gt=0.0,
        le=1.0,
        title="Tilt tolerance",
        description="Vertical distance the aim point may drift from the frame center before the camera makes a short tilt correction, where 1.0 is the distance from the center to the frame edge.",
    )
    speeds: list[PanSpeedConfig] = Field(
        default_factory=list,
        title="Pan speeds",
        description="Speeds to choose from, each a velocity and the pan rate measured at it. Leave empty to use the velocity and the fast velocity of the emulated relative moves.",
    )


class FollowClipConfig(FrigateBaseModel):
    enabled: bool = Field(
        default=False,
        title="Follow clips",
        description="Cut each tracking clip as a close-up that glides with the tracked person's head. The clip is rendered after the session from the recorded streams, so it stays smooth while the camera itself moves in steps. Needs a yolo-generic object detection model.",
    )
    keep_recordings: bool = Field(
        default=False,
        title="Keep the recordings",
        description="Keep the unedited recordings that a follow clip was cut from next to it, until the clip's retention ends.",
    )
    body_fraction: float = Field(
        default=0.45,
        gt=0.0,
        le=1.0,
        title="Part of the person to frame",
        description="Fraction of the person's height, measured from the top, that a follow clip frames. 0.45 frames the head and chest.",
    )
    pre_roll: float = Field(
        default=0.0,
        ge=0.0,
        le=30.0,
        title="Seconds before the trigger",
        description="Seconds of video a follow clip shows before tracking began, as the whole wide view. With any, the camera's streams are buffered in memory all the time so the clip can reach back.",
    )
    post_roll: float = Field(
        default=1.5,
        ge=0.0,
        le=30.0,
        title="Seconds after the object is gone",
        description="Seconds a follow clip runs on after the tracked object is last seen, while the frame opens up to the whole wide view. The camera stays where it is for the autotracking timeout, so keep this below it.",
    )
    cooldown: float = Field(
        default=5.0,
        ge=0.0,
        le=600.0,
        title="Pause between clips",
        description="Seconds to wait after a follow clip is cut before the next one starts. Clips are always cut one at a time, for all cameras together; the pause gives the computer a rest between them.",
    )
    near_height: float = Field(
        default=0.3,
        gt=0.0,
        le=1.0,
        title="Near height",
        description="With a zoom lens: a person at least this tall in the wide view, as a share of its height, is near and is shown from the wide lens; a smaller, farther person is shown from the zoom lens.",
    )
    far_body_fraction: float = Field(
        default=0.28,
        gt=0.0,
        le=1.0,
        title="Part of a far person to frame",
        description="Fraction of the person's height, measured from the top, that the zoom lens frames. 0.28 frames the head and shoulders.",
    )
    far_max_upscale: float = Field(
        default=3.0,
        ge=1.0,
        le=6.0,
        title="Largest enlargement of the zoom lens",
        description="How far a follow clip may enlarge the zoom lens's picture to close in on a far person's face.",
    )
    max_upscale: float = Field(
        default=2.0,
        ge=1.0,
        le=4.0,
        title="Largest enlargement",
        description="How far a follow clip may enlarge the recorded picture. Larger values frame distant people more tightly but look softer.",
    )


class TrackingClipConfig(FrigateBaseModel):
    enabled: bool = Field(
        default=False,
        title="Save tracking clips",
        description="Save a video clip of every autotracking session to the tracking_clips folder in the media directory.",
    )
    source_camera: str | None = Field(
        default=None,
        title="Clip camera",
        description="Camera whose stream is saved, for example the zoom lens of a dual lens camera. Defaults to the camera being tracked.",
    )
    retain_days: float = Field(
        default=2,
        gt=0,
        title="Days to keep clips",
        description="Tracking clips older than this many days are deleted.",
    )
    max_seconds: int = Field(
        default=180,
        gt=0,
        title="Maximum clip length",
        description="Longest clip in seconds; a clip is closed when tracking ends or at this length.",
    )
    audio: bool = Field(
        default=True,
        title="Include audio",
        description="Keep the audio track of the stream in the clip when it has one.",
    )
    follow: FollowClipConfig = Field(
        default_factory=FollowClipConfig,
        title="Follow clips",
        description="Cut each clip as a close-up that follows the tracked person.",
    )


class PtzAutotrackConfig(FrigateBaseModel):
    enabled: bool = Field(
        default=False,
        title="Enable Autotracking",
        description="Enable or disable automatic PTZ camera tracking of detected objects.",
    )
    calibrate_on_startup: bool = Field(
        default=False,
        title="Calibrate on start",
        description="Measure PTZ motor speeds on startup to improve tracking accuracy. Frigate will update config with movement_weights after calibration.",
    )
    zooming: ZoomingModeEnum = Field(
        default=ZoomingModeEnum.disabled,
        title="Zoom mode",
        description="Control zoom behavior: disabled (pan/tilt only), absolute (most compatible), or relative (concurrent pan/tilt/zoom).",
    )
    zoom_factor: float = Field(
        default=0.3,
        title="Zoom factor",
        description="Control zoom level on tracked objects. Lower values keep more scene in view; higher values zoom in closer but may lose tracking. Values between 0.1 and 0.75.",
        ge=0.1,
        le=0.75,
    )
    aim: AutotrackAimEnum = Field(
        default=AutotrackAimEnum.center,
        title="Aim point",
        description="Part of the tracked object to keep in the middle of the frame: center (the middle of the object) or head (near the top of the object, useful when a second zoom lens should capture faces).",
    )
    aim_tolerance: float | None = Field(
        default=None,
        gt=0.0,
        le=1.0,
        title="Aim tolerance",
        description="Largest distance the aim point may drift from the middle of the frame before the camera moves, where 1.0 is the distance from the frame center to its edge. Leave unset to use the automatic threshold.",
    )
    clips: TrackingClipConfig = Field(
        default_factory=TrackingClipConfig,
        title="Tracking clips",
        description="Save a video clip of each autotracking session.",
    )
    continuous: ContinuousTrackingConfig = Field(
        default_factory=ContinuousTrackingConfig,
        title="Continuous tracking",
        description="Pan continuously after the tracked object instead of in timed steps.",
    )
    track: list[str] = Field(
        default=DEFAULT_TRACKED_OBJECTS,
        title="Tracked objects",
        description="List of object types that should trigger autotracking.",
    )
    required_zones: list[str] = Field(
        default_factory=list,
        title="Required zones",
        description="Objects must enter one of these zones before autotracking begins.",
    )
    return_preset: str = Field(
        default="home",
        title="Return preset",
        description="ONVIF preset name configured in camera firmware to return to after tracking ends.",
    )
    timeout: int = Field(
        default=10,
        title="Return timeout",
        description="Wait this many seconds after losing tracking before returning camera to preset position.",
    )
    movement_weights: str | list[str] | None = Field(
        default_factory=list,
        title="Movement weights",
        description="Calibration values automatically generated by camera calibration. Do not modify manually.",
    )
    enabled_in_config: bool | None = Field(
        default=None,
        title="Original autotrack state",
        description="Internal field to track whether autotracking was enabled in configuration.",
    )

    @field_validator("required_zones", "track", mode="before")
    @classmethod
    def validate_name_list(cls, v):
        """Accept a single name where a list is expected.

        The zone editor sends the remaining required zone as one plain value
        while a zone is being saved, which was rejected as "not a list" and
        made saving the zone fail.
        """
        if isinstance(v, str):
            return [v]

        return v

    @field_validator("movement_weights", mode="before")
    @classmethod
    def validate_weights(cls, v):
        if v is None:
            return None

        if isinstance(v, str):
            weights = list(map(str, map(float, v.split(","))))
        elif isinstance(v, list):
            weights = [str(float(val)) for val in v]
        else:
            raise ValueError("Invalid type for movement_weights")

        if len(weights) != 6:
            raise ValueError(
                "movement_weights must have exactly 6 floats, remove this line from your config and run autotracking calibration"
            )

        return weights


class EmulatedFastMoveConfig(FrigateBaseModel):
    velocity: float = Field(
        gt=0.0,
        le=1.0,
        title="Fast velocity",
        description="Continuous move velocity (0 to 1) used for long emulated moves. The fast rates must be measured at this velocity.",
    )
    pan_rate: float = Field(
        gt=0.0,
        title="Fast pan rate",
        description="How far the image pans per second at the fast velocity, where 1.0 moves the frame center to the frame edge.",
    )
    tilt_rate: float = Field(
        gt=0.0,
        title="Fast tilt rate",
        description="How far the image tilts per second at the fast velocity, where 1.0 moves the frame center to the frame edge.",
    )
    pan_stop_latency: float = Field(
        default=0.0,
        ge=0.0,
        title="Fast pan stop latency",
        description="Seconds the camera keeps panning after it is told to stop at the fast velocity.",
    )
    tilt_stop_latency: float = Field(
        default=0.0,
        ge=0.0,
        title="Fast tilt stop latency",
        description="Seconds the camera keeps tilting after it is told to stop at the fast velocity.",
    )
    min_distance: float = Field(
        default=0.35,
        gt=0.0,
        title="Fast move distance",
        description="Moves at least this long on an axis use the fast velocity, where 1.0 is the distance from the frame center to the frame edge.",
    )


class EmulatedRelativeMoveConfig(FrigateBaseModel):
    enabled: bool = Field(
        default=False,
        title="Emulate relative moves",
        description="Emulate FOV relative moves with timed continuous moves, for cameras (such as Reolink) that only support continuous pan/tilt. Required for autotracking on those cameras.",
    )
    velocity: float = Field(
        default=0.5,
        gt=0.0,
        le=1.0,
        title="Move velocity",
        description="Continuous move velocity (0 to 1) used for emulated moves. The rates below must be measured at this velocity.",
    )
    pan_rate: float = Field(
        default=0.5,
        gt=0.0,
        title="Pan rate",
        description="How far the image pans per second at the configured velocity, where 1.0 moves the frame center to the frame edge.",
    )
    tilt_rate: float = Field(
        default=0.5,
        gt=0.0,
        title="Tilt rate",
        description="How far the image tilts per second at the configured velocity, where 1.0 moves the frame center to the frame edge.",
    )
    stop_latency: float = Field(
        default=0.0,
        ge=0.0,
        title="Stop latency",
        description="Seconds the camera keeps moving after it is told to stop. This is subtracted from the time an emulated move runs.",
    )
    max_duration: float = Field(
        default=3.0,
        gt=0.0,
        title="Maximum move duration",
        description="Longest time in seconds a single emulated move may run before the camera is stopped.",
    )
    fast: EmulatedFastMoveConfig | None = Field(
        default=None,
        title="Fast moves",
        description="Optional second, faster speed for long moves, so the camera catches up with objects that are far from the center.",
    )


class TrackingZoomConfig(FrigateBaseModel):
    enabled: bool = Field(
        default=False,
        title="Zoom while tracking",
        description="Zoom the camera's second (zoom) stream in on the tracked object during autotracking and restore it afterwards. The wide stream used for tracking is not affected.",
    )
    min: int = Field(
        default=1000,
        ge=1000,
        title="Minimum zoom",
        description="Widest zoom used while tracking, in camera units where 1000 is 1x. At 1000 the zoom stream shows the whole wide view, so the object can always be kept in the clip.",
    )
    max: int = Field(
        default=6000,
        ge=1000,
        title="Maximum zoom",
        description="Tightest zoom used while tracking, in camera units where 1000 is 1x.",
    )
    home: int | None = Field(
        default=None,
        ge=1000,
        title="Zoom after tracking",
        description="Zoom to return to when tracking ends, in camera units. Leave unset to restore the zoom the camera had when tracking began.",
    )
    body_fraction: float = Field(
        default=0.4,
        gt=0.0,
        le=1.0,
        title="Part of the object to frame",
        description="Fraction of the object's height, measured from its top, that the zoomed view should frame. 0.4 frames the head and chest of a person.",
    )
    frame_fill: float = Field(
        default=0.7,
        gt=0.0,
        le=1.0,
        title="Frame fill",
        description="Fraction of the zoomed frame's height that the framed part of the object should fill.",
    )
    margin: float = Field(
        default=0.12,
        ge=0.0,
        lt=1.0,
        title="Edge margin",
        description="Room kept between the aim point and the edge of the zoomed view, where 1.0 is the distance from the center of the wide frame to its edge. Larger values zoom out sooner when the object drifts off center.",
    )
    lookahead: float = Field(
        default=1.0,
        ge=0.0,
        title="Movement lookahead",
        description="Seconds of the object's current movement to allow for when choosing the zoom, so a moving object is not zoomed out of the view before the camera catches up.",
    )


class ReolinkConfig(FrigateBaseModel):
    enabled: bool = Field(
        default=False,
        title="Use the Reolink API",
        description="Also talk to this camera over the Reolink HTTP API, using the ONVIF host, username and password.",
    )
    port: int = Field(
        default=443,
        title="Reolink API port",
        description="Port of the camera's web interface. Port 80 uses HTTP, any other port uses HTTPS.",
    )
    manage_tracking: bool = Field(
        default=True,
        title="Manage camera tracking",
        description="Turn the camera's built-in smart tracking off while Frigate autotracking is on so the two do not fight, and back on while Frigate autotracking is off.",
    )
    tracking_zoom: TrackingZoomConfig = Field(
        default_factory=TrackingZoomConfig,
        title="Zoom while tracking",
        description="Control the zoom stream of a dual lens Reolink camera during autotracking.",
    )


class OnvifConfig(FrigateBaseModel):
    host: EnvString = Field(
        default="",
        title="ONVIF host",
        description="Host (and optional scheme) for the ONVIF service for this camera.",
    )
    port: int = Field(
        default=8000,
        title="ONVIF port",
        description="Port number for the ONVIF service.",
    )
    user: EnvString | None = Field(
        default=None,
        title="ONVIF username",
        description="Username for ONVIF authentication; some devices require admin user for ONVIF.",
    )
    password: EnvString | None = Field(
        default=None,
        title="ONVIF password",
        description="Password for ONVIF authentication.",
    )
    tls_insecure: bool = Field(
        default=False,
        title="Disable TLS verify",
        description="Skip TLS verification and disable digest auth for ONVIF (unsafe; use in safe networks only).",
    )
    profile: str | None = Field(
        default=None,
        title="ONVIF profile",
        description="Specific ONVIF media profile to use for PTZ control, matched by token or name. If not set, the first profile with valid PTZ configuration is selected automatically.",
    )
    autotracking: PtzAutotrackConfig = Field(
        default_factory=PtzAutotrackConfig,
        title="Autotracking",
        description="Automatically track moving objects and keep them centered in the frame using PTZ camera movements.",
    )
    reolink: ReolinkConfig = Field(
        default_factory=ReolinkConfig,
        title="Reolink API",
        description="Settings for the Reolink HTTP API, which offers controls that ONVIF does not.",
    )
    emulated_relative_move: EmulatedRelativeMoveConfig = Field(
        default_factory=EmulatedRelativeMoveConfig,
        title="Emulated relative moves",
        description="Settings for emulating relative moves on cameras that only support continuous pan/tilt.",
    )
    ignore_time_mismatch: bool = Field(
        default=False,
        title="Ignore time mismatch",
        description="Ignore time synchronization differences between camera and Frigate server for ONVIF communication.",
    )
