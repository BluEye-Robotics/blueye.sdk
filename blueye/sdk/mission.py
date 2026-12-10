import copy
import logging
import math
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, List, Optional

import blueye.protocol as bp
from google.protobuf.json_format import MessageToJson, Parse

from .utils import check_latitude_longitude, describe_enum

# Necessary to avoid cyclic imports
if TYPE_CHECKING:
    from .drone import Drone

logger = logging.getLogger(__name__)

MAX_INSTRUCTIONS = 50
"""The most instructions the drone accepts in one mission."""

MAX_LEG_LENGTH = 300.0
"""The longest distance in meters the drone accepts between two consecutive waypoints."""

# Mean earth radius in meters, for the leg lengths
_EARTH_RADIUS = 6371008.8

# The states a mission does not leave on its own. INACTIVE is among them because that is what
# the drone reports after another client has cleared the mission.
_END_STATES = (
    bp.MissionState.MISSION_STATE_COMPLETED,
    bp.MissionState.MISSION_STATE_ABORTED,
    bp.MissionState.MISSION_STATE_FAILED_TO_START_MISSION,
    bp.MissionState.MISSION_STATE_FAILED_TO_LOAD_MISSION,
    bp.MissionState.MISSION_STATE_INACTIVE,
)

# The notification that means the drone has turned down the mission it was sent, when it comes as
# an error. For two waypoints that are too far apart the drone sends only this and keeps the
# state it had. It sends the same type at info level when it aborts a running mission.
_LOAD_REJECTIONS = (bp.NotificationType.NOTIFICATION_TYPE_WAYPOINT_IS_TOO_FAR_AWAY,)

# The notifications the drone explains a failed state with. A failed load comes with a
# notification of its own at info level, which says no more than the state does.
_EXPLANATIONS = {
    bp.MissionState.MISSION_STATE_FAILED_TO_LOAD_MISSION: (
        bp.NotificationType.NOTIFICATION_TYPE_FAILED_TO_LOAD_MISSION,
        bp.NotificationType.NOTIFICATION_TYPE_WAYPOINT_IS_TOO_FAR_AWAY,
    ),
    bp.MissionState.MISSION_STATE_FAILED_TO_START_MISSION: (
        bp.NotificationType.NOTIFICATION_TYPE_DRONE_POSITION_IS_UNKNOWN,
        bp.NotificationType.NOTIFICATION_TYPE_NO_MISSION_LOADED,
    ),
}

# Seconds to wait for the notification that explains a failure. The drone publishes the mission
# state and its notifications separately, and hands out notifications one at a time with a few
# seconds between them, so the state usually arrives first.
_REASON_WAIT = 5.0


def _distance(a: bp.LatLongPosition, b: bp.LatLongPosition) -> float:
    """The great-circle distance in meters between two positions (haversine)."""
    lat_a, lat_b = math.radians(a.latitude), math.radians(b.latitude)
    d_lat = lat_b - lat_a
    d_lon = math.radians(b.longitude - a.longitude)
    h = math.sin(d_lat / 2) ** 2 + math.cos(lat_a) * math.cos(lat_b) * math.sin(d_lon / 2) ** 2
    return 2 * _EARTH_RADIUS * math.asin(min(1.0, math.sqrt(h)))


def _check_leg_lengths(instructions: List[bp.Instruction]):
    """Raise `ValueError` when two consecutive waypoints are further apart than the drone accepts.

    The drone measures from one waypoint to the next waypoint in the list, whatever instructions
    are between them.
    """
    previous = None
    for position, instruction in enumerate(instructions, start=1):
        if "waypoint_command" not in instruction:
            continue
        waypoint = instruction.waypoint_command.waypoint
        if previous is not None:
            previous_position, previous_waypoint = previous
            leg = _distance(previous_waypoint.global_position, waypoint.global_position)
            if leg > MAX_LEG_LENGTH:
                raise ValueError(
                    f'Waypoint "{waypoint.name}" (instruction {position}) is {leg:.0f} m from '
                    f'waypoint "{previous_waypoint.name}" (instruction {previous_position}). '
                    f"The drone accepts at most {MAX_LEG_LENGTH:.0f} m between two consecutive "
                    "waypoints."
                )
        previous = (position, waypoint)


class _NotificationWatch:
    """Collects the warnings and errors the drone sends while a mission is loaded and started.

    The mission state says that a load or a start failed, the notifications say why.
    """

    def __init__(self, drone: "Drone"):
        self._drone = drone
        self._callback_id = None
        self._notifications: List[tuple[bp.Notification, Any]] = []
        self._types_seen: set = set()

    def __enter__(self) -> "_NotificationWatch":
        self._callback_id = self._drone.add_notification_callback(self._on_notification)
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._drone.remove_notification_callback(self._callback_id)

    def _on_notification(self, notification: bp.Notification, value: Any):
        self._types_seen.add(notification.type_)
        if notification.level in (
            bp.NotificationLevel.NOTIFICATION_LEVEL_UNSPECIFIED,
            bp.NotificationLevel.NOTIFICATION_LEVEL_INFO,
        ):
            return
        self._notifications.append((notification, value))

    @staticmethod
    def _describe(notification: bp.Notification, value: Any) -> str:
        description = describe_enum(notification.type_)
        if value is not None:
            description += f" ({value})"
        return description

    def rejection(self) -> Optional[str]:
        """The notification that turned the mission down, or `None` when there is none."""
        for notification, value in list(self._notifications):
            if notification.type_ in _LOAD_REJECTIONS:
                return self._describe(notification, value)
        return None

    def wait_for_reason(self, explanations: tuple):
        """Give one of the notifications that explain a failure time to arrive.

        Other warnings the drone happens to send do not end the wait, since they do not say why
        the mission failed.
        """
        deadline = time.monotonic() + _REASON_WAIT
        while self._types_seen.isdisjoint(explanations) and time.monotonic() < deadline:
            time.sleep(0.05)

    def reasons(self) -> str:
        """A sentence naming the collected notifications, empty when there are none."""
        notifications = list(self._notifications)
        if not notifications:
            return ""
        described = ", ".join(self._describe(*notification) for notification in notifications)
        return f" The drone reported {described}."


def _check_positive(name: str, value: float):
    """Raise `ValueError` unless the value is a number above 0."""
    if not value > 0:
        raise ValueError(f"{name} must be greater than 0, got {value}")


def _check_not_negative(name: str, value: float):
    """Raise `ValueError` unless the value is a number that is 0 or more."""
    if not value >= 0:
        raise ValueError(f"{name} must be 0 or more, got {value}")


def _depth_set_point(
    depth: float, speed_to_depth: float, depth_zero_reference: bp.DepthZeroReference
) -> bp.DepthSetPoint:
    """A checked depth set point, for the waypoint and depth instructions."""
    _check_not_negative("The depth", depth)
    _check_positive("The speed to the depth", speed_to_depth)
    if depth_zero_reference not in (
        bp.DepthZeroReference.DEPTH_ZERO_REFERENCE_SURFACE,
        bp.DepthZeroReference.DEPTH_ZERO_REFERENCE_SEABED,
    ):
        raise ValueError(
            "The depth zero reference must be DEPTH_ZERO_REFERENCE_SURFACE or "
            f"DEPTH_ZERO_REFERENCE_SEABED, got {describe_enum(depth_zero_reference)}"
        )
    return bp.DepthSetPoint(
        depth=depth, speed_to_depth=speed_to_depth, depth_zero_reference=depth_zero_reference
    )


def create_waypoint_instruction(
    waypoint_name: str,
    latitude: float,
    longitude: float,
    depth: Optional[float] = None,
    speed_to_target: float = 0.6,
    speed_to_depth: float = 0.3,
    circle_of_acceptance: float = 1,
    waypoint_id: int = 0,
    depth_zero_reference: bp.DepthZeroReference = bp.DepthZeroReference.DEPTH_ZERO_REFERENCE_SURFACE,
) -> bp.Instruction:
    """
    Helper function to create waypoint instructions.

    The drone needs a valid position for a waypoint, see the mission guide.

    Args:
        waypoint_name (str): The name of the waypoint.
        latitude (float): The latitude of the waypoint (WGS 84 decimal format). Needs to be in the
                          range [-90, 90].
        longitude (float): The longitude of the waypoint (WGS 84 decimal format). Needs to be in the
                           range [-180, 180].
        depth (float, optional): The depth of the waypoint (meters below surface). 0 holds the
                                 drone at the surface on the way to the waypoint. None (the
                                 default) leaves the depth set point out, and the drone keeps
                                 the depth it has. Blunux versions before 6.0 ignore a depth
                                 of 0 and keep the drone's depth. With the seabed as
                                 `depth_zero_reference` it is the height above the seabed.
        circle_of_acceptance: The radius of the circle of acceptance (meters). The drone has
                              reached the waypoint when it is within this distance of it.
        speed_to_target: The speed to the waypoint (m/s).
        speed_to_depth: The vertical speed to the depth set point (m/s). Not used when depth is
                        None.
        waypoint_id: The ID of the waypoint.
        depth_zero_reference: What `depth` is measured from. `DEPTH_ZERO_REFERENCE_SURFACE`
                              (the default) makes it meters below the surface,
                              `DEPTH_ZERO_REFERENCE_SEABED` meters above the seabed, which needs
                              a DVL or another altitude sensor. Not used when depth is None.

    Raises:
        ValueError: If latitude or longitude are out of bounds, if a speed or the circle of
            acceptance is not greater than 0, if the depth is negative, or if the depth zero
            reference is not the surface or the seabed.

    Returns:
        Instruction: An Instruction object with the specified waypoint details.
    """
    check_latitude_longitude(latitude, longitude)
    # The drone never counts a waypoint with a circle of acceptance of 0 as reached
    _check_positive("The circle of acceptance", circle_of_acceptance)
    _check_positive("The speed to the target", speed_to_target)
    global_position = bp.LatLongPosition()
    global_position.latitude = latitude
    global_position.longitude = longitude

    waypoint = bp.Waypoint()
    waypoint.id = waypoint_id
    waypoint.name = waypoint_name
    waypoint.global_position = global_position
    waypoint.circle_of_acceptance = circle_of_acceptance
    waypoint.speed_to_target = speed_to_target
    if depth is not None:
        waypoint.depth_set_point = _depth_set_point(depth, speed_to_depth, depth_zero_reference)

    waypoint_command = bp.WaypointCommand(waypoint=waypoint)

    instruction = bp.Instruction({"waypoint_command": waypoint_command})
    return instruction


def create_depth_instruction(
    depth: float,
    depth_zero_reference: bp.DepthZeroReference = bp.DepthZeroReference.DEPTH_ZERO_REFERENCE_SURFACE,
    speed_to_depth: float = 0.3,
) -> bp.Instruction:
    """Create an instruction that takes the drone to a depth, or to a height above the seabed.

    The drone moves vertically until it is within 0.1 m of the target. It then holds the depth
    with auto depth, or the height with auto altitude when the seabed is the reference.

    Args:
        depth: Meters below the surface, or meters above the seabed with the seabed as
            `depth_zero_reference`.
        depth_zero_reference: What `depth` is measured from. `DEPTH_ZERO_REFERENCE_SURFACE`
            (the default) or `DEPTH_ZERO_REFERENCE_SEABED`, which needs a DVL or another
            altitude sensor. Without one the drone skips the instruction.
        speed_to_depth: The vertical speed (m/s).

    Raises:
        ValueError: If the depth is negative, if the speed is not greater than 0, or if the
            depth zero reference is not the surface or the seabed.

    Returns:
        The instruction.
    """
    depth_set_point = _depth_set_point(depth, speed_to_depth, depth_zero_reference)
    return bp.Instruction(depth_set_point_command={"depth_set_point": depth_set_point})


def create_go_to_surface_instruction(speed: float = 0.3) -> bp.Instruction:
    """Create an instruction that takes the drone to the surface.

    The drone holds the surface with auto depth when it gets there.

    Args:
        speed: The vertical speed (m/s). Blunux versions that do not read it ascend at 0.3 m/s.

    Raises:
        ValueError: If the speed is not greater than 0.

    Returns:
        The instruction.
    """
    _check_positive("The speed", speed)
    return bp.Instruction(go_to_surface_command={"desired_speed": speed})


def create_go_to_seabed_instruction(speed: float = 0.3) -> bp.Instruction:
    """Create an instruction that takes the drone down to the seabed.

    The drone descends until it stops against the bottom, or until an altitude sensor reads
    less than 1 m, and then holds its depth with auto depth. It needs no altitude sensor.

    Args:
        speed: The vertical speed (m/s). Blunux versions that do not read it descend at 0.3 m/s.

    Raises:
        ValueError: If the speed is not greater than 0.

    Returns:
        The instruction.
    """
    _check_positive("The speed", speed)
    return bp.Instruction(go_to_seabed_command={"desired_speed": speed})


def create_go_to_home_instruction() -> bp.Instruction:
    """Create an instruction that takes the drone to the pilot's position.

    The drone needs a valid position of its own, and the pilot's position from
    [`set_pilot_position`][blueye.sdk.drone.Drone.set_pilot_position] or the Blueye app. It
    keeps its depth and has arrived when it is within 6 m of the pilot's position. It travels
    at the mission's default surge speed, see
    [`prepare_new_mission`][blueye.sdk.mission.prepare_new_mission].

    Returns:
        The instruction.
    """
    return bp.Instruction(go_to_home_command={})


def create_wait_instruction(seconds: float) -> bp.Instruction:
    """Create an instruction that makes the drone wait before the next instruction.

    The drone switches station keeping on while it waits, which holds the position when the
    drone has a valid one.

    Args:
        seconds: How long to wait.

    Raises:
        ValueError: If seconds is negative.

    Returns:
        The instruction.
    """
    _check_not_negative("The time to wait", seconds)
    return bp.Instruction(wait_for_command={"wait_for_seconds": seconds})


_INTERVAL_CAMERA_ACTIONS = (
    bp.CameraAction.CAMERA_ACTION_TAKE_PHOTOS_TIME,
    bp.CameraAction.CAMERA_ACTION_TAKE_PHOTOS_DISTANCE,
)


def create_camera_instruction(
    camera_action: bp.CameraAction, interval: Optional[float] = None
) -> bp.Instruction:
    """Create an instruction for the main camera.

    The instruction is done as soon as the drone has passed it on to the camera, so the mission
    moves on while a recording or a series of photos runs.

    Args:
        camera_action: What the camera should do:

            - `CAMERA_ACTION_TAKE_PHOTO`: take one picture.
            - `CAMERA_ACTION_TAKE_PHOTOS_TIME`: take a picture every `interval` seconds while
              the mission runs.
            - `CAMERA_ACTION_TAKE_PHOTOS_DISTANCE`: take a picture every `interval` meters the
              drone travels. Needs a valid position.
            - `CAMERA_ACTION_STOP_TAKING_PHOTOS`: stop a series of photos. The drone also
              stops it when the mission completes or is cleared.
            - `CAMERA_ACTION_START_RECORDING` and `CAMERA_ACTION_STOP_RECORDING`: start and
              stop a video recording. A recording that is not stopped keeps running after the
              mission.
        interval: Seconds between two photos for `CAMERA_ACTION_TAKE_PHOTOS_TIME`, meters for
            `CAMERA_ACTION_TAKE_PHOTOS_DISTANCE`. Leave it out for the other actions.

    Raises:
        ValueError: If the action is not one of the above, if an interval action has no interval
            above 0, or if another action is given an interval.

    Returns:
        The instruction.
    """
    if camera_action not in tuple(bp.CameraAction) or (
        camera_action == bp.CameraAction.CAMERA_ACTION_UNSPECIFIED
    ):
        raise ValueError(f"Not a camera action for a mission: {describe_enum(camera_action)}")
    camera_action = bp.CameraAction(camera_action)
    if camera_action in _INTERVAL_CAMERA_ACTIONS:
        if interval is None:
            raise ValueError(f"{camera_action.name} needs an interval")
        _check_positive("The interval", interval)
        return bp.Instruction(
            camera_command={"camera_action": camera_action, "action_param": interval}
        )
    if interval is not None:
        raise ValueError(f"{camera_action.name} does not take an interval")
    return bp.Instruction(camera_command={"camera_action": camera_action})


def create_tilt_camera_instruction(angle: float) -> bp.Instruction:
    """Create an instruction that tilts the main camera.

    The mission moves on at once, without waiting for the camera to reach the angle. Follow it
    with a wait instruction when the next instruction needs the camera in place.

    Args:
        angle: The tilt angle in degrees, 0 is straight ahead and positive is up. The drone
            limits it to the tilt range of the model, see the models page of the documentation.

    Returns:
        The instruction.
    """
    return bp.Instruction(tilt_main_camera_command={"tilt_angle": {"value": angle}})


def create_tilt_multibeam_instruction(angle: float) -> bp.Instruction:
    """Create an instruction that tilts the multibeam sonar with its servo.

    The drone skips the instruction when it has no multibeam servo on a guest port.

    Args:
        angle: The servo angle in degrees. The drone limits it to the range of the servo.

    Returns:
        The instruction.
    """
    return bp.Instruction(tilt_multibeam_command={"multibeam_servo": {"angle": angle}})


def create_control_mode_instruction(
    vertical: Optional[bp.ControlModeVertical] = None,
    horizontal: Optional[bp.ControlModeHorizontal] = None,
) -> bp.Instruction:
    """Create an instruction that changes the drone's auto modes.

    Args:
        vertical: `CONTROL_MODE_VERTICAL_AUTO_DEPTH`, `CONTROL_MODE_VERTICAL_AUTO_ALTITUDE`
            (needs a valid altitude) or `CONTROL_MODE_VERTICAL_MANUAL`, which switches both
            off. `None` leaves the vertical mode as it is.
        horizontal: `CONTROL_MODE_HORIZONTAL_AUTO_HEADING`,
            `CONTROL_MODE_HORIZONTAL_STATION_KEEPING` (needs a valid position from a DVL or
            the Blueye GNSS) or `CONTROL_MODE_HORIZONTAL_MANUAL`, which switches both off.
            `None` leaves the horizontal mode as it is.

    Raises:
        ValueError: If neither a vertical nor a horizontal mode is given.

    Returns:
        The instruction.
    """
    if vertical is None and horizontal is None:
        raise ValueError("Give a vertical mode, a horizontal mode, or both")
    command = bp.ControlModeCommand()
    if vertical is not None:
        command.control_mode_vertical = vertical
    if horizontal is not None:
        command.control_mode_horizontal = horizontal
    return bp.Instruction(control_mode_command=command)


def prepare_new_mission(
    instruction_list: List[bp.Instruction],
    mission_id: int = 0,
    mission_name: str = "",
    default_surge_speed: Optional[float] = None,
    default_heave_speed: Optional[float] = None,
    default_circle_of_acceptance: Optional[float] = None,
) -> bp.Mission:
    """Creates a mission from a list of instructions

    The instructions are copied and numbered 1 to n in list order, which is the numbering the
    Blueye app uses. The drone executes the instructions in list order and reports progress by
    these ids: `MissionStatus.completed_instruction_ids` and
    `ReferenceAutoPilot.active_instruction_id` refer to them. The instructions passed in are left
    unchanged, so the same instruction object can appear more than once in the list.

    Blunux 4 does not read the three mission defaults and uses 0.6 m/s and 0.3 m/s.

    Args:
        mission_id: ID of the mission
        mission_name: Name of the mission
        instruction_list: List of instructions to create the mission from
        default_surge_speed: The horizontal speed (m/s) the drone uses where an instruction has
            none: for go to home, and for a waypoint with a speed of 0, which
            [`create_waypoint_instruction`][blueye.sdk.mission.create_waypoint_instruction]
            does not make. `None` leaves it to the drone, which uses 0.6 m/s.
        default_heave_speed: The vertical speed (m/s) for go to surface and go to seabed
            instructions with a speed of 0, which the helpers here do not make. `None` leaves
            it to the drone, which uses 0.3 m/s.
        default_circle_of_acceptance: Stored in the mission (meters). The drone does not apply
            it: every waypoint needs its own circle of acceptance.

    Raises:
        ValueError: If there are more than 50 instructions
            ([`MAX_INSTRUCTIONS`][blueye.sdk.mission.MAX_INSTRUCTIONS]), or if two consecutive
            waypoints are more than 300 m apart
            ([`MAX_LEG_LENGTH`][blueye.sdk.mission.MAX_LEG_LENGTH]). The drone turns down a
            mission that breaks either limit. Instructions between two waypoints do not shorten
            the leg: the drone measures from one waypoint to the next one in the list. Also if
            a default is given that is not greater than 0.

    Returns:
        A mission object with the instructions and their respective IDs
    """
    if len(instruction_list) > MAX_INSTRUCTIONS:
        raise ValueError(
            f"A mission can only contain up to {MAX_INSTRUCTIONS} instructions. "
            f"Received {len(instruction_list)} instructions."
        )
    _check_leg_lengths(instruction_list)
    logger.debug(
        f'Preparing the "{mission_name}" mission, with ID {mission_id} and '
        f"{len(instruction_list)} instructions"
    )

    # Copy the instructions so the caller's objects keep their ids. Number from 1: the drone
    # reports progress by id, and 0 is also what an unset id reads back as.
    instructions = []
    for position, instruction in enumerate(instruction_list, start=1):
        instruction_copy = copy.deepcopy(instruction)
        instruction_copy.id = position
        instructions.append(instruction_copy)
    mission = bp.Mission(id=mission_id, name=mission_name, instructions=instructions)
    if default_surge_speed is not None:
        _check_positive("The default surge speed", default_surge_speed)
        mission.default_surge_speed = default_surge_speed
    if default_heave_speed is not None:
        _check_positive("The default heave speed", default_heave_speed)
        mission.default_heave_speed = default_heave_speed
    if default_circle_of_acceptance is not None:
        _check_positive("The default circle of acceptance", default_circle_of_acceptance)
        mission.default_circle_of_acceptance = default_circle_of_acceptance
    return mission


def import_from_json(input_path: Path | str) -> bp.Mission:
    """Import a mission from a JSON file

    This allows you to load a mission from a file that was previously exported.

    Args:
        input_path: The path to the JSON file to import

    Returns:
        The imported mission
    """
    if type(input_path) == str:
        input_path = Path(input_path)
    logger.debug(f"Importing mission from {input_path}")

    with open(input_path, "r") as f:
        json_data = f.read()
        mission = bp.Mission()
        Parse(json_data, mission._pb)
        return mission


def export_to_json(mission: bp.Mission, output_path: Optional[Path | str] = None):
    """Export the mission to a JSON file

    This allows you to save the mission to a file for later use or to share it with others.

    Args:
        mission: The mission to export
        output_path: The path to write the JSON file to. If `None` the mission will be written to
                     the current directory with the name `BlueyeMission.json`. If the path is a
                     directory, the mission will be written to that directory with the name
                     `BlueyeMission.json`. Else the mission will be written to the specified file.
    """
    if output_path is None:
        output_path = Path("BlueyeMission.json")
    else:
        if type(output_path) == str:
            output_path = Path(output_path)
        if output_path.is_dir():
            output_path = output_path.joinpath("BlueyeMission.json")

    logger.debug(f'Exporting mission "{mission.name}" to {output_path}')
    with open(output_path, "w") as f:
        f.write(MessageToJson(mission._pb))


class Mission:
    """Class for handling mission planning with the drone

    Example usage:
        1. Create some instructions
            ```python
            import blueye.protocol as bp
            from blueye.sdk.mission import (
                create_camera_instruction,
                create_go_to_seabed_instruction,
                create_go_to_surface_instruction,
            )
            go_to_seabed = create_go_to_seabed_instruction()
            take_picture = create_camera_instruction(bp.CameraAction.CAMERA_ACTION_TAKE_PHOTO)
            go_to_surface = create_go_to_surface_instruction()
            ```

        2. Create a mission with the instructions
            ```python
            from blueye.sdk.mission import prepare_new_mission
            mission = prepare_new_mission(
                instruction_list = [go_to_seabed, take_picture, go_to_surface],
                mission_id = 0,
                mission_name = "Go to seabed and take a picture",)
            ```

        3. Load and run the new mission
            ```python
            drone.mission.load_and_run(mission)
            ```
    """

    def __init__(self, parent_drone: "Drone"):
        """Initialize the Mission class.

        Args:
            parent_drone: The parent drone instance.
        """
        self._parent_drone = parent_drone

    def get_status(self) -> Optional[bp.MissionStatus]:
        """Get the current mission status.

        Returns:
            The current mission status, or None if no telemetry data has been received.
        """
        msg = self._parent_drone.telemetry.get(bp.MissionStatusTel)
        if msg is None:
            return None
        else:
            return msg.mission_status

    def get_auto_pilot_reference(self) -> Optional[bp.ReferenceAutoPilot]:
        """Get what the mission autopilot is steering towards.

        The drone reports this twice a second once a mission has been loaded. It keeps
        reporting the last values after the mission has ended or been cleared, so read it
        together with the mission state.

        Returns:
            A [`ReferenceAutoPilot`][blueye.protocol.types.mission_planning.ReferenceAutoPilot],
            or None if the drone has not reported one, which is the case until a mission has
            been loaded. Its fields include:

            - `active_instruction_id` and `instruction_type`: the instruction being carried
              out, by the id [`prepare_new_mission`][blueye.sdk.mission.prepare_new_mission]
              gave it.
            - `horizontal_distance_to_target` (m), which the drone updates every 2 seconds,
              and `circle_of_acceptance` (m).
            - `course_to_target` (rad from north, -π to π) and `speed_over_ground` (m/s):
              the course and speed the autopilot asks for, not the measured ones.
            - `depth_set_point` (m), `depth_zero_reference`, `vertical_distance_to_target`
              (m, positive when the target is below the drone) and `heave_velocity` (m/s,
              the vertical speed the autopilot asks for).
            - `time_to_complete` (s): the estimate for the instruction.
        """
        msg = self._parent_drone.telemetry.get(bp.ReferenceAutoPilotTel)
        if msg is None:
            return None
        return msg.reference_auto_pilot

    def get_active(self) -> bp.Mission:
        """Get the current active mission.

        Returns:
            The current active mission. The mission will be empty if no mission is running.
        """
        return self._parent_drone._req_rep_client.get_active_mission().mission

    def send_new(self, mission: bp.Mission):
        """Send a new mission to the drone.

        Args:
            mission: The mission to send to the drone.
        """
        self._parent_drone._req_rep_client.set_mission(mission)

    def run(self):
        """Run the loaded mission, or resume a paused or aborted one.

        What the drone does depends on the mission state:

        - `MISSION_STATE_READY`: it starts the mission.
        - `MISSION_STATE_PAUSED` and `MISSION_STATE_ABORTED`: it resumes the mission with the
          instruction that was interrupted. Time spent paused counts towards a wait
          instruction.
        - `MISSION_STATE_RUNNING`: nothing.
        - `MISSION_STATE_FAILED_TO_START_MISSION`: it tries to start again.
        - `MISSION_STATE_COMPLETED` and `MISSION_STATE_INACTIVE`: it reports
          `MISSION_STATE_FAILED_TO_START_MISSION`. A completed mission cannot be run again,
          send it again instead.

        A mission with a waypoint or a go to home instruction only starts or resumes while
        the drone has a valid position. Without one the state becomes
        `MISSION_STATE_FAILED_TO_START_MISSION`.

        The method only sends the request. Read the outcome from
        [`get_status`][blueye.sdk.mission.Mission.get_status], or use
        [`load_and_run`][blueye.sdk.mission.Mission.load_and_run], which waits for it.
        """
        self._parent_drone._ctrl_client.run_mission()

    def pause(self):
        """Pause the running mission.

        The drone switches the mission autopilot off and station keeping on, and reports
        `MISSION_STATE_PAUSED`. Station keeping holds the position when the drone has a valid
        one from a DVL or the Blueye GNSS. The pause does not switch auto depth on, so nothing
        holds the depth after a pause in the middle of a descent or an ascent. Call
        `drone.motion.enable_auto_depth(True)` to hold it.
        [`run`][blueye.sdk.mission.Mission.run] resumes the mission with the instruction
        that was interrupted.

        The drone does not check that a mission is running: it reports
        `MISSION_STATE_PAUSED` after this request in any state, also with no mission loaded.
        """
        self._parent_drone._ctrl_client.pause_mission()

    def clear(self):
        """Clear the loaded mission, in any state.

        The state becomes `MISSION_STATE_INACTIVE`. The drone switches the mission autopilot
        off and no auto mode on in its place. A video recording that the mission started
        keeps running.
        """
        self._parent_drone._ctrl_client.clear_mission()

    def _get_state(self) -> Optional[bp.MissionState]:
        """The mission state from the latest status, or `None` when no status has arrived."""
        status = self.get_status()
        if status is None:
            return None
        return status.state

    def _wait_for_state(
        self,
        wanted: Optional[tuple[bp.MissionState, ...]],
        timeout: float,
        description: str,
        failures: Optional[dict[bp.MissionState, str]] = None,
        watch: Optional[_NotificationWatch] = None,
        rejection_is_error: bool = False,
        still_waiting: tuple[bp.MissionState, ...] = (),
        poll_interval: float = 0.1,
    ) -> bp.MissionState | int:
        """Poll the mission state until it is one of `wanted`.

        A missing status counts as not there yet, like any state other than the wanted ones. The
        drone has no status to give until its mission node has published the first one after boot.

        A drone running newer software can report a state the installed `blueye.protocol` does not
        know, which arrives as a plain `int`. It counts as a reported state, so it ends a wait for
        any state and is named by its number in the `TimeoutError`.

        Args:
            wanted: The states to wait for, or `None` to wait for any reported state.
            timeout: Seconds to wait before giving up.
            description: Names the wanted states in the `TimeoutError` message.
            failures: States that end the wait with a `RuntimeError`, each with the message to
                raise. Set for the states that mean the step being waited for has failed. Before
                the mission is sent, a failed load left over from an earlier mission is cleared
                like any other state.
            watch: The notifications collected so far. They are named in the exceptions.
            rejection_is_error: Raise when `watch` holds a notification that turns the mission
                down. Needs `watch`.
            still_waiting: States that do not end a wait for any reported state.
            poll_interval: Seconds between two reads of the state.

        Returns:
            The state that ended the wait.

        Raises:
            RuntimeError: If the drone reports one of the `failures`, or turns the mission down
                with a notification while `rejection_is_error` is set.
            TimeoutError: If none of the wanted states is reported within the timeout.
        """

        def reasons(explanations: tuple) -> str:
            if watch is None:
                return ""
            if explanations:
                watch.wait_for_reason(explanations)
            return watch.reasons()

        def raise_on_rejection():
            rejection = watch.rejection() if rejection_is_error else None
            if rejection is not None:
                raise RuntimeError(f"The drone did not accept the mission: {rejection}.")

        deadline = time.monotonic() + timeout
        while True:
            state = self._get_state()
            if failures is not None and state in failures:
                raise RuntimeError(failures[state] + reasons(_EXPLANATIONS.get(state, ())))
            if (
                state is not None
                and state not in still_waiting
                and (wanted is None or state in wanted)
            ):
                return state
            raise_on_rejection()
            if time.monotonic() >= deadline:
                if state is None:
                    raise TimeoutError(
                        f"No mission status received from the drone within {timeout} s."
                    )
                explanation = reasons(_LOAD_REJECTIONS if rejection_is_error else ())
                raise_on_rejection()
                raise TimeoutError(
                    f"Mission status did not become {description} within {timeout} s, "
                    f"last state was {getattr(state, 'name', state)}.{explanation}"
                )
            time.sleep(poll_interval)

    def load_and_run(self, mission: bp.Mission, timeout: float = 2.0):
        """Clears any previous mission, loads the given mission, and runs it.

        The method returns once the drone reports that the mission has started. Use
        [`wait_until_done`][blueye.sdk.mission.Mission.wait_until_done] to wait for it to end,
        or [`get_status`][blueye.sdk.mission.Mission.get_status] to follow it.

        The drone explains a mission it turns down, or cannot start, with a notification. The
        method collects the warnings and errors the drone sends while it runs and names them in
        the exception. A notification can arrive seconds after the state it explains, so a
        failure is raised up to 5 seconds after the drone reported it, and without a reason
        when none has arrived by then.

        For about a second after the drone boots there is no mission status to read. The method
        waits for it like for any other state, within the same timeout.

        Args:
            mission: The mission to load and run.
            timeout: Seconds to wait for each step: for a mission status to arrive, for the drone to
                clear a previous mission, for the new mission to become ready, and for it to
                start.

        Raises:
            RuntimeError: If the drone does not accept the mission, for example because two
                consecutive waypoints are more than 300 m apart, or if it cannot start the
                mission, for example because a mission with waypoints needs a valid position
                and the drone has none.
            TimeoutError: If no mission status arrives, or the mission does not become inactive,
                ready or started, within the timeout.
        """
        with _NotificationWatch(self._parent_drone) as watch:
            # Wait for a status to know whether a previous mission has to be cleared first
            state = self._wait_for_state(None, timeout, "known")
            if state not in (
                bp.MissionState.MISSION_STATE_INACTIVE,
                bp.MissionState.MISSION_STATE_COMPLETED,
            ):
                self.clear()
                self._wait_for_state((bp.MissionState.MISSION_STATE_INACTIVE,), timeout, "inactive")

            self.send_new(mission)
            self._wait_for_state(
                (bp.MissionState.MISSION_STATE_READY,),
                timeout,
                "ready",
                failures={
                    bp.MissionState.MISSION_STATE_FAILED_TO_LOAD_MISSION: (
                        "Failed to load the mission. Check the mission instructions."
                    )
                },
                watch=watch,
                rejection_is_error=True,
            )

            self.run()
            # A short mission can be over before its first status as running is read, and any
            # state the installed blueye.protocol does not know is for the caller to judge
            self._wait_for_state(
                None,
                timeout,
                "running",
                failures={
                    bp.MissionState.MISSION_STATE_FAILED_TO_START_MISSION: (
                        "The drone could not start the mission."
                    ),
                    bp.MissionState.MISSION_STATE_INACTIVE: (
                        "The mission was cleared before it started."
                    ),
                    bp.MissionState.MISSION_STATE_FAILED_TO_LOAD_MISSION: (
                        "The mission was replaced before it started."
                    ),
                },
                watch=watch,
                still_waiting=(bp.MissionState.MISSION_STATE_READY,),
            )

    def wait_until_done(
        self, timeout: Optional[float] = None, poll_interval: float = 0.1
    ) -> bp.MissionState:
        """Wait until the mission has ended and return the state it ended in.

        A mission does not always end in `MISSION_STATE_COMPLETED`. The drone aborts it
        (`MISSION_STATE_ABORTED`) when it loses its position, is stuck, or stops hearing from
        the client in control, and another client can clear it (`MISSION_STATE_INACTIVE`). So
        check the returned state.

        A paused mission is not done: the method keeps waiting while the state is
        `MISSION_STATE_PAUSED`, and while there is no status to read.

        Keep the script connected while the mission runs. The drone aborts the mission about 3
        seconds after the client in control stops petting its watchdog.

        Args:
            timeout: Seconds to wait, or `None` to wait for as long as it takes.
            poll_interval: Seconds between two reads of the state.

        Returns:
            `MISSION_STATE_COMPLETED`, `MISSION_STATE_ABORTED`,
            `MISSION_STATE_FAILED_TO_START_MISSION`, `MISSION_STATE_FAILED_TO_LOAD_MISSION` or
            `MISSION_STATE_INACTIVE`.

        Raises:
            TimeoutError: If the mission has not ended within the timeout.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            state = self._get_state()
            if state in _END_STATES:
                return state
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(
                    f"The mission did not end within {timeout} s, last state was "
                    f"{'not reported' if state is None else getattr(state, 'name', state)}."
                )
            time.sleep(poll_interval)
