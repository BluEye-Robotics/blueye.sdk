import warnings
from pathlib import Path

import blueye.protocol as bp
import pytest

import blueye.sdk
import blueye.sdk.mission

tilt_camera_center = bp.Instruction(tilt_main_camera_command={"tilt_angle": {"value": 0.0}})
tilt_camera_top = bp.Instruction(tilt_main_camera_command={"tilt_angle": {"value": 30.0}})
tilt_camera_bottom = bp.Instruction(tilt_main_camera_command={"tilt_angle": {"value": -30.0}})
wait = bp.Instruction(wait_for_command={"wait_for_seconds": 4})

example_mission = blueye.sdk.mission.prepare_new_mission(
    instruction_list=[tilt_camera_top, wait, tilt_camera_bottom, wait, tilt_camera_center],
    mission_id=0,
    mission_name="Example mission",
)

example_mission_json = (
    "{\n"
    '  "name": "Example mission",\n'
    '  "instructions": [\n'
    "    {\n"
    '      "id": 1,\n'
    '      "tiltMainCameraCommand": {\n'
    '        "tiltAngle": {\n'
    '          "value": 30.0\n'
    "        }\n"
    "      }\n"
    "    },\n"
    "    {\n"
    '      "id": 2,\n'
    '      "waitForCommand": {\n'
    '        "waitForSeconds": 4.0\n'
    "      }\n"
    "    },\n"
    "    {\n"
    '      "id": 3,\n'
    '      "tiltMainCameraCommand": {\n'
    '        "tiltAngle": {\n'
    '          "value": -30.0\n'
    "        }\n"
    "      }\n"
    "    },\n"
    "    {\n"
    '      "id": 4,\n'
    '      "waitForCommand": {\n'
    '        "waitForSeconds": 4.0\n'
    "      }\n"
    "    },\n"
    "    {\n"
    '      "id": 5,\n'
    '      "tiltMainCameraCommand": {\n'
    '        "tiltAngle": {}\n'
    "      }\n"
    "    }\n"
    "  ]\n"
    "}"
)


@pytest.fixture
def mocked_drone(mocked_drone: blueye.sdk.Drone, mocker):
    mocked_drone.telemetry = mocker.patch("blueye.sdk.drone.Telemetry")
    # The tests feed telemetry.get with mission statuses only, see `notify` for notifications
    mocker.patch.object(mocked_drone, "add_notification_callback", return_value="callback-id")
    mocker.patch.object(mocked_drone, "remove_notification_callback")
    return mocked_drone


@pytest.fixture(autouse=True)
def no_reason_wait(mocker):
    """Do not wait for a notification that explains a failure, the tests deliver them up front."""
    mocker.patch("blueye.sdk.mission._REASON_WAIT", 0)


def _status_tel(state: bp.MissionState) -> bp.MissionStatusTel:
    return bp.MissionStatusTel(mission_status=bp.MissionStatus({"state": state}))


READY = _status_tel(bp.MissionState.MISSION_STATE_READY)
RUNNING = _status_tel(bp.MissionState.MISSION_STATE_RUNNING)
INACTIVE = _status_tel(bp.MissionState.MISSION_STATE_INACTIVE)


def _report(mocked_drone, *reports, notify_at=None, notifications=()):
    """Make the drone report the given mission statuses in turn, and the last one from then on.

    With `notify_at`, the notifications are delivered when the report with that index is read.
    """
    reads = iter(range(len(reports)))

    def get(msg_type):
        assert msg_type is bp.MissionStatusTel
        index = next(reads, len(reports) - 1)
        if index == notify_at:
            callback = mocked_drone.add_notification_callback.call_args.args[0]
            for notification in notifications:
                callback(notification, None)
        return reports[index]

    mocked_drone.telemetry.get.side_effect = get


def _notification(type_, level=bp.NotificationLevel.NOTIFICATION_LEVEL_ERROR) -> bp.Notification:
    return bp.Notification(type_=type_, level=level)


@pytest.fixture
def mocked_open(mocker):
    return mocker.patch("blueye.sdk.mission.open", mocker.mock_open())


def test_get_status_returns_none_on_missing_telemetry(mocked_drone):
    mocked_drone.telemetry.get.return_value = None
    assert mocked_drone.mission.get_status() is None


def test_get_status_returns_mission_status(mocked_drone):
    mission_status = bp.MissionStatus({"state": bp.MissionState.MISSION_STATE_READY})
    mission_status_tel = bp.MissionStatusTel(mission_status=mission_status)
    mocked_drone.telemetry.get.return_value = mission_status_tel

    assert mocked_drone.mission.get_status() == mission_status


def test_get_auto_pilot_reference_returns_none_on_missing_telemetry(mocked_drone):
    mocked_drone.telemetry.get.return_value = None
    assert mocked_drone.mission.get_auto_pilot_reference() is None
    mocked_drone.telemetry.get.assert_called_once_with(bp.ReferenceAutoPilotTel)


def test_get_auto_pilot_reference_returns_the_reference(mocked_drone):
    reference = bp.ReferenceAutoPilot(
        instruction_type=bp.InstructionType.INSTRUCTION_TYPE_GO_TO_WAYPOINT,
        active_instruction_id=2,
        horizontal_distance_to_target=33.5,
        circle_of_acceptance=2.0,
    )
    mocked_drone.telemetry.get.return_value = bp.ReferenceAutoPilotTel(
        reference_auto_pilot=reference
    )

    assert mocked_drone.mission.get_auto_pilot_reference() == reference


def test_get_active_returns_active_mission(mocked_drone):
    mocked_drone._req_rep_client.get_active_mission.return_value = bp.GetMissionRep(
        mission=example_mission
    )
    active_mission = mocked_drone.mission.get_active()
    assert active_mission == example_mission


def test_send_new_sends_mission(mocked_drone):
    mocked_drone.mission.send_new(example_mission)
    mocked_drone._req_rep_client.set_mission.assert_called_once_with(example_mission)


def test_run_calls_run_mission(mocked_drone):
    mocked_drone.mission.run()
    mocked_drone._ctrl_client.run_mission.assert_called_once()


def test_pause_calls_pause_mission(mocked_drone):
    mocked_drone.mission.pause()
    mocked_drone._ctrl_client.pause_mission.assert_called_once()


def test_clear_calls_clear_mission(mocked_drone):
    mocked_drone.mission.clear()
    mocked_drone._ctrl_client.clear_mission.assert_called_once()


def test_export_to_json_with_no_path(mocked_open):
    blueye.sdk.mission.export_to_json(example_mission)
    mocked_open.assert_called_once_with(Path("BlueyeMission.json"), "w")


def test_export_to_json_with_directory(mocked_open, mocker):
    mocker.patch("blueye.sdk.mission.Path.is_dir").return_value = True
    blueye.sdk.mission.export_to_json(example_mission, output_path=Path("SomeDirectory"))
    mocked_open.assert_called_once_with(Path("SomeDirectory") / "BlueyeMission.json", "w")


def test_export_to_json_with_path(mocked_open):
    path = Path("/tmp/something_else.json")
    blueye.sdk.mission.export_to_json(example_mission, output_path=path)
    mocked_open.assert_called_once_with(path, "w")


def test_import_from_json(mocked_open):
    mocked_open.return_value.__enter__.return_value.read.return_value = example_mission_json
    mission = blueye.sdk.mission.import_from_json(Path("dummy_path.json"))
    assert mission == example_mission
    mocked_open.assert_called_once_with(Path("dummy_path.json"), "r")


def test_prepare_new_mission_numbers_instructions_from_one():
    mission = blueye.sdk.mission.prepare_new_mission([tilt_camera_top, wait, tilt_camera_bottom])

    assert [instruction.id for instruction in mission.instructions] == [1, 2, 3]


def test_prepare_new_mission_with_repeated_first_instruction():
    # The go-to-waypoint example returns to its first waypoint. list.index() compared by value,
    # so the copy of the last instruction overwrote the first slot and the ids came out scrambled.
    mission = blueye.sdk.mission.prepare_new_mission(
        [tilt_camera_top, wait, tilt_camera_bottom, wait, tilt_camera_top]
    )

    assert [instruction.id for instruction in mission.instructions] == [1, 2, 3, 4, 5]
    assert mission.instructions[0].tilt_main_camera_command.tilt_angle.value == 30.0
    assert mission.instructions[4].tilt_main_camera_command.tilt_angle.value == 30.0


def test_prepare_new_mission_with_identical_instructions():
    take_picture = bp.Instruction(
        camera_command={"camera_action": bp.CameraAction.CAMERA_ACTION_TAKE_PHOTO}
    )
    mission = blueye.sdk.mission.prepare_new_mission([take_picture, take_picture, take_picture])

    assert [instruction.id for instruction in mission.instructions] == [1, 2, 3]


def test_prepare_new_mission_leaves_the_input_unchanged():
    first = bp.Instruction(wait_for_command={"wait_for_seconds": 1}, id=7)
    second = bp.Instruction(wait_for_command={"wait_for_seconds": 2})
    instruction_list = [first, second]

    mission = blueye.sdk.mission.prepare_new_mission(instruction_list)

    assert instruction_list == [first, second]
    assert first.id == 7
    assert second.id == 0
    assert [instruction.id for instruction in mission.instructions] == [1, 2]


def test_prepare_new_mission_rejects_more_than_50_instructions():
    with pytest.raises(ValueError, match="up to 50 instructions"):
        blueye.sdk.mission.prepare_new_mission([wait] * 51)


def test_create_waypoint_instruction():
    waypoint = blueye.sdk.mission.create_waypoint_instruction(
        waypoint_name="waypoint",
        latitude=60.0,
        longitude=10.0,
        depth=5.0,
        speed_to_target=0.5,
        speed_to_depth=0.5,
        circle_of_acceptance=1.0,
        waypoint_id=1,
    )
    assert waypoint == bp.Instruction(
        {
            "waypoint_command": {
                "waypoint": {
                    "id": 1,
                    "name": "waypoint",
                    "speed_to_target": 0.5,
                    "circle_of_acceptance": 1.0,
                    "depth_set_point": {
                        "depth": 5.0,
                        "speed_to_depth": 0.5,
                        "depth_zero_reference": bp.DepthZeroReference.DEPTH_ZERO_REFERENCE_SURFACE,
                    },
                    "global_position": {
                        "latitude": 60.0,
                        "longitude": 10.0,
                    },
                }
            }
        }
    )


def test_create_waypoint_instruction_without_depth_leaves_the_depth_set_point_out():
    waypoint = blueye.sdk.mission.create_waypoint_instruction("waypoint", 60.0, 10.0)
    assert "depth_set_point" not in waypoint.waypoint_command.waypoint


def test_create_waypoint_instruction_at_the_surface_sends_a_depth_of_0():
    waypoint = blueye.sdk.mission.create_waypoint_instruction("waypoint", 60.0, 10.0, depth=0)
    assert "depth_set_point" in waypoint.waypoint_command.waypoint
    depth_set_point = waypoint.waypoint_command.waypoint.depth_set_point
    assert depth_set_point.depth == 0
    assert (
        depth_set_point.depth_zero_reference == bp.DepthZeroReference.DEPTH_ZERO_REFERENCE_SURFACE
    )


@pytest.mark.parametrize("latitude", [-91.0, 91.0])
def test_create_waypoint_instruction_invalid_latitude(latitude):
    with pytest.raises(ValueError, match="Latitude must be between -90 and 90 degrees"):
        blueye.sdk.mission.create_waypoint_instruction(
            waypoint_name="Test Waypoint",
            latitude=latitude,
            longitude=50.0,
            depth=10.0,
        )


@pytest.mark.parametrize("longitude", [-181.0, 181.0])
def test_create_waypoint_instruction_invalid_longitude(longitude):
    with pytest.raises(ValueError, match="Longitude must be between -180 and 180 degrees"):
        blueye.sdk.mission.create_waypoint_instruction(
            waypoint_name="Test Waypoint",
            latitude=45.0,
            longitude=longitude,
            depth=10.0,
        )


def test_load_and_run_success(mocked_drone):
    _report(mocked_drone, INACTIVE, READY, RUNNING)

    mocked_drone.mission.load_and_run(example_mission)

    mocked_drone._req_rep_client.set_mission.assert_called_once_with(example_mission)
    mocked_drone._ctrl_client.run_mission.assert_called_once()
    mocked_drone.remove_notification_callback.assert_called_once_with("callback-id")


def test_load_and_run_aborted(mocked_drone):
    _report(
        mocked_drone, _status_tel(bp.MissionState.MISSION_STATE_ABORTED), INACTIVE, READY, RUNNING
    )

    mocked_drone.mission.load_and_run(example_mission)

    mocked_drone._ctrl_client.clear_mission.assert_called_once()
    mocked_drone._req_rep_client.set_mission.assert_called_once_with(example_mission)
    mocked_drone._ctrl_client.run_mission.assert_called_once()


def test_load_and_run_timeout(mocked_drone):
    _report(mocked_drone, INACTIVE)

    with pytest.raises(TimeoutError, match=r"did not become ready.*MISSION_STATE_INACTIVE\.$"):
        mocked_drone.mission.load_and_run(example_mission, timeout=0.1)

    mocked_drone._req_rep_client.set_mission.assert_called_once_with(example_mission)
    mocked_drone._ctrl_client.run_mission.assert_not_called()
    mocked_drone.remove_notification_callback.assert_called_once_with("callback-id")


def test_load_and_run_waits_for_the_first_status(mocked_drone):
    # The drone publishes the mission status once a second, so right after connecting there is none
    _report(
        mocked_drone,
        None,
        None,
        _status_tel(bp.MissionState.MISSION_STATE_INACTIVE),
        _status_tel(bp.MissionState.MISSION_STATE_READY),
        RUNNING,
    )

    mocked_drone.mission.load_and_run(example_mission)

    mocked_drone._ctrl_client.clear_mission.assert_not_called()
    mocked_drone._req_rep_client.set_mission.assert_called_once_with(example_mission)
    mocked_drone._ctrl_client.run_mission.assert_called_once()


def test_load_and_run_raises_when_no_status_arrives(mocked_drone):
    mocked_drone.telemetry.get.return_value = None

    with pytest.raises(TimeoutError, match="No mission status received"):
        mocked_drone.mission.load_and_run(example_mission, timeout=0.1)

    mocked_drone._ctrl_client.clear_mission.assert_not_called()
    mocked_drone._req_rep_client.set_mission.assert_not_called()
    mocked_drone._ctrl_client.run_mission.assert_not_called()


def test_load_and_run_tolerates_a_missing_status_while_clearing(mocked_drone):
    _report(
        mocked_drone,
        _status_tel(bp.MissionState.MISSION_STATE_RUNNING),
        None,
        _status_tel(bp.MissionState.MISSION_STATE_INACTIVE),
        _status_tel(bp.MissionState.MISSION_STATE_READY),
        RUNNING,
    )

    mocked_drone.mission.load_and_run(example_mission)

    mocked_drone._ctrl_client.clear_mission.assert_called_once()
    mocked_drone._req_rep_client.set_mission.assert_called_once_with(example_mission)
    mocked_drone._ctrl_client.run_mission.assert_called_once()


def test_load_and_run_tolerates_a_missing_status_while_waiting_for_ready(mocked_drone):
    _report(
        mocked_drone,
        _status_tel(bp.MissionState.MISSION_STATE_COMPLETED),
        None,
        _status_tel(bp.MissionState.MISSION_STATE_READY),
        RUNNING,
    )

    mocked_drone.mission.load_and_run(example_mission)

    mocked_drone._ctrl_client.clear_mission.assert_not_called()
    mocked_drone._ctrl_client.run_mission.assert_called_once()


def _unknown_status_tel() -> bp.MissionStatusTel:
    """A status with a state value the installed blueye.protocol does not know.

    A drone on newer software can send one; proto-plus hands it over as a plain int.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        return _status_tel(42)


def test_load_and_run_clears_an_unknown_state(mocked_drone):
    _report(
        mocked_drone,
        _unknown_status_tel(),
        _status_tel(bp.MissionState.MISSION_STATE_INACTIVE),
        _status_tel(bp.MissionState.MISSION_STATE_READY),
        RUNNING,
    )

    # proto-plus warns when it hands over the unknown value
    with pytest.warns(UserWarning, match="Unrecognized MissionState"):
        mocked_drone.mission.load_and_run(example_mission)

    mocked_drone._ctrl_client.clear_mission.assert_called_once()
    mocked_drone._req_rep_client.set_mission.assert_called_once_with(example_mission)
    mocked_drone._ctrl_client.run_mission.assert_called_once()


def test_load_and_run_names_an_unknown_state_in_the_timeout(mocked_drone):
    _report(
        mocked_drone,
        _status_tel(bp.MissionState.MISSION_STATE_INACTIVE),
        *([_unknown_status_tel()] * 10),
    )

    with pytest.warns(UserWarning, match="Unrecognized MissionState"):
        with pytest.raises(TimeoutError, match="did not become ready.*last state was 42"):
            mocked_drone.mission.load_and_run(example_mission, timeout=0.1)

    mocked_drone._ctrl_client.run_mission.assert_not_called()


def test_load_and_run_clears_a_mission_that_failed_to_load_earlier(mocked_drone):
    # A failed load from an earlier attempt is a previous mission to clear, not an error, also
    # while the drone still reports it after the clear has been sent
    _report(
        mocked_drone,
        _status_tel(bp.MissionState.MISSION_STATE_FAILED_TO_LOAD_MISSION),
        _status_tel(bp.MissionState.MISSION_STATE_FAILED_TO_LOAD_MISSION),
        _status_tel(bp.MissionState.MISSION_STATE_INACTIVE),
        _status_tel(bp.MissionState.MISSION_STATE_READY),
        RUNNING,
    )

    mocked_drone.mission.load_and_run(example_mission)

    mocked_drone._ctrl_client.clear_mission.assert_called_once()
    mocked_drone._ctrl_client.run_mission.assert_called_once()


def test_load_and_run_failed_to_load(mocked_drone):
    _report(
        mocked_drone,
        INACTIVE,
        INACTIVE,
        _status_tel(bp.MissionState.MISSION_STATE_FAILED_TO_LOAD_MISSION),
    )

    with pytest.raises(RuntimeError, match=r"Failed to load the mission.*instructions\.$"):
        mocked_drone.mission.load_and_run(example_mission)

    mocked_drone._req_rep_client.set_mission.assert_called_once_with(example_mission)
    mocked_drone._ctrl_client.run_mission.assert_not_called()
    mocked_drone.remove_notification_callback.assert_called_once_with("callback-id")


def test_load_and_run_names_the_reason_for_a_failed_load(mocked_drone):
    _report(
        mocked_drone,
        INACTIVE,
        INACTIVE,
        _status_tel(bp.MissionState.MISSION_STATE_FAILED_TO_LOAD_MISSION),
        notify_at=1,
        notifications=[
            _notification(
                bp.NotificationType.NOTIFICATION_TYPE_MISSION_LOADED,
                level=bp.NotificationLevel.NOTIFICATION_LEVEL_INFO,
            ),
            _notification(
                bp.NotificationType.NOTIFICATION_TYPE_DRONE_IS_STUCK,
                level=bp.NotificationLevel.NOTIFICATION_LEVEL_WARNING,
            ),
        ],
    )

    with pytest.raises(RuntimeError, match="Failed to load the mission") as raised:
        mocked_drone.mission.load_and_run(example_mission)

    # Warnings and errors are reasons, progress at info level is not
    assert str(raised.value).endswith("The drone reported NOTIFICATION_TYPE_DRONE_IS_STUCK.")


def test_load_and_run_raises_when_the_drone_turns_the_mission_down(mocked_drone):
    # For a waypoint that is too far away the drone only sends a notification and stays inactive
    _report(
        mocked_drone,
        INACTIVE,
        INACTIVE,
        notify_at=1,
        notifications=[
            _notification(bp.NotificationType.NOTIFICATION_TYPE_WAYPOINT_IS_TOO_FAR_AWAY)
        ],
    )

    with pytest.raises(
        RuntimeError, match="did not accept the mission: NOTIFICATION_TYPE_WAYPOINT_IS_TOO_FAR_AWAY"
    ):
        mocked_drone.mission.load_and_run(example_mission, timeout=30)

    mocked_drone._ctrl_client.run_mission.assert_not_called()


def test_load_and_run_ignores_a_rejection_once_the_mission_is_ready(mocked_drone):
    _report(
        mocked_drone,
        INACTIVE,
        READY,
        RUNNING,
        notify_at=1,
        notifications=[
            _notification(bp.NotificationType.NOTIFICATION_TYPE_WAYPOINT_IS_TOO_FAR_AWAY)
        ],
    )

    mocked_drone.mission.load_and_run(example_mission)

    mocked_drone._ctrl_client.run_mission.assert_called_once()


def test_load_and_run_waits_for_the_reason(mocked_drone, mocker):
    # The notification can arrive after the state it explains
    mocker.patch("blueye.sdk.mission._REASON_WAIT", 5)
    _report(
        mocked_drone,
        INACTIVE,
        READY,
        _status_tel(bp.MissionState.MISSION_STATE_FAILED_TO_START_MISSION),
    )
    sleep = mocker.patch("blueye.sdk.mission.time.sleep")

    def notify_on_third_sleep(seconds):
        if sleep.call_count == 3:
            callback = mocked_drone.add_notification_callback.call_args.args[0]
            callback(
                _notification(bp.NotificationType.NOTIFICATION_TYPE_DRONE_POSITION_IS_UNKNOWN),
                None,
            )

    sleep.side_effect = notify_on_third_sleep

    with pytest.raises(RuntimeError, match="NOTIFICATION_TYPE_DRONE_POSITION_IS_UNKNOWN"):
        mocked_drone.mission.load_and_run(example_mission)


def test_load_and_run_keeps_waiting_when_a_warning_does_not_explain_the_failure(
    mocked_drone, mocker
):
    # A warning about something else can already be collected when the start fails
    mocker.patch("blueye.sdk.mission._REASON_WAIT", 5)
    _report(
        mocked_drone,
        INACTIVE,
        READY,
        _status_tel(bp.MissionState.MISSION_STATE_FAILED_TO_START_MISSION),
        notify_at=1,
        notifications=[
            _notification(bp.NotificationType.NOTIFICATION_TYPE_DVL_HIGH_TEMPERATURE_DETECTED)
        ],
    )
    sleep = mocker.patch("blueye.sdk.mission.time.sleep")

    def notify_on_third_sleep(seconds):
        if sleep.call_count == 3:
            callback = mocked_drone.add_notification_callback.call_args.args[0]
            callback(
                _notification(bp.NotificationType.NOTIFICATION_TYPE_DRONE_POSITION_IS_UNKNOWN),
                None,
            )

    sleep.side_effect = notify_on_third_sleep

    with pytest.raises(RuntimeError, match="NOTIFICATION_TYPE_DRONE_POSITION_IS_UNKNOWN"):
        mocked_drone.mission.load_and_run(example_mission)


def test_load_and_run_stops_waiting_when_the_drone_says_the_load_failed(mocked_drone, mocker):
    # The notification about a failed load comes at info level. It ends the wait for a reason
    # and is not named, since it repeats the state.
    mocker.patch("blueye.sdk.mission._REASON_WAIT", 5)
    _report(
        mocked_drone,
        INACTIVE,
        _status_tel(bp.MissionState.MISSION_STATE_FAILED_TO_LOAD_MISSION),
        notifications=[
            _notification(
                bp.NotificationType.NOTIFICATION_TYPE_FAILED_TO_LOAD_MISSION,
                level=bp.NotificationLevel.NOTIFICATION_LEVEL_INFO,
            )
        ],
        notify_at=1,
    )
    sleep = mocker.patch("blueye.sdk.mission.time.sleep")

    with pytest.raises(RuntimeError) as error:
        mocked_drone.mission.load_and_run(example_mission)

    assert "The drone reported" not in str(error.value)
    sleep.assert_not_called()


def test_load_and_run_names_a_notification_value(mocked_drone):
    _report(
        mocked_drone,
        INACTIVE,
        READY,
        _status_tel(bp.MissionState.MISSION_STATE_FAILED_TO_START_MISSION),
    )

    def add(callback):
        callback(_notification(bp.NotificationType.NOTIFICATION_TYPE_DRONE_IS_STUCK), 2.5)
        return "callback-id"

    mocked_drone.add_notification_callback.side_effect = add

    with pytest.raises(RuntimeError, match=r"NOTIFICATION_TYPE_DRONE_IS_STUCK \(2\.5\)\.$"):
        mocked_drone.mission.load_and_run(example_mission)


def test_load_and_run_failed_to_start(mocked_drone):
    _report(
        mocked_drone,
        INACTIVE,
        READY,
        READY,
        _status_tel(bp.MissionState.MISSION_STATE_FAILED_TO_START_MISSION),
        notify_at=2,
        notifications=[
            _notification(bp.NotificationType.NOTIFICATION_TYPE_DRONE_POSITION_IS_UNKNOWN)
        ],
    )

    with pytest.raises(
        RuntimeError,
        match="could not start the mission. The drone reported "
        "NOTIFICATION_TYPE_DRONE_POSITION_IS_UNKNOWN",
    ):
        mocked_drone.mission.load_and_run(example_mission)

    mocked_drone._ctrl_client.run_mission.assert_called_once()
    mocked_drone.remove_notification_callback.assert_called_once_with("callback-id")


def test_load_and_run_raises_when_the_mission_does_not_start(mocked_drone):
    _report(mocked_drone, INACTIVE, READY)

    with pytest.raises(TimeoutError, match="did not become running.*MISSION_STATE_READY"):
        mocked_drone.mission.load_and_run(example_mission, timeout=0.1)

    mocked_drone._ctrl_client.run_mission.assert_called_once()


def test_load_and_run_raises_when_the_mission_is_cleared_before_it_starts(mocked_drone):
    _report(mocked_drone, INACTIVE, READY, INACTIVE)

    with pytest.raises(RuntimeError, match="cleared before it started"):
        mocked_drone.mission.load_and_run(example_mission)


@pytest.mark.parametrize(
    "state",
    [
        bp.MissionState.MISSION_STATE_RUNNING,
        bp.MissionState.MISSION_STATE_PAUSED,
        bp.MissionState.MISSION_STATE_COMPLETED,
        bp.MissionState.MISSION_STATE_ABORTED,
    ],
)
def test_load_and_run_returns_once_the_mission_has_started(mocked_drone, state):
    # A short mission can have completed before its first status as running is read
    _report(mocked_drone, INACTIVE, READY, READY, _status_tel(state))

    mocked_drone.mission.load_and_run(example_mission)

    mocked_drone._ctrl_client.run_mission.assert_called_once()


def test_wait_until_done_returns_the_end_state(mocked_drone):
    _report(
        mocked_drone,
        None,
        RUNNING,
        _status_tel(bp.MissionState.MISSION_STATE_PAUSED),
        RUNNING,
        _status_tel(bp.MissionState.MISSION_STATE_ABORTED),
    )

    state = mocked_drone.mission.wait_until_done(poll_interval=0)

    assert state == bp.MissionState.MISSION_STATE_ABORTED
    assert mocked_drone.telemetry.get.call_count == 5


@pytest.mark.parametrize(
    "state",
    [
        bp.MissionState.MISSION_STATE_COMPLETED,
        bp.MissionState.MISSION_STATE_ABORTED,
        bp.MissionState.MISSION_STATE_FAILED_TO_START_MISSION,
        bp.MissionState.MISSION_STATE_FAILED_TO_LOAD_MISSION,
        bp.MissionState.MISSION_STATE_INACTIVE,
    ],
)
def test_wait_until_done_end_states(mocked_drone, state):
    _report(mocked_drone, _status_tel(state))

    assert mocked_drone.mission.wait_until_done(timeout=1) == state


def test_wait_until_done_times_out(mocked_drone):
    _report(mocked_drone, RUNNING)

    with pytest.raises(TimeoutError, match="did not end within 0.1 s.*MISSION_STATE_RUNNING"):
        mocked_drone.mission.wait_until_done(timeout=0.1)


def test_wait_until_done_times_out_without_a_status(mocked_drone):
    mocked_drone.telemetry.get.return_value = None

    with pytest.raises(TimeoutError, match="last state was not reported"):
        mocked_drone.mission.wait_until_done(timeout=0.1)


def test_wait_until_done_waits_on_an_unknown_state(mocked_drone):
    _report(
        mocked_drone, _unknown_status_tel(), _status_tel(bp.MissionState.MISSION_STATE_COMPLETED)
    )

    with pytest.warns(UserWarning, match="Unrecognized MissionState"):
        state = mocked_drone.mission.wait_until_done(poll_interval=0)

    assert state == bp.MissionState.MISSION_STATE_COMPLETED


def _waypoint(name, latitude, longitude):
    return blueye.sdk.mission.create_waypoint_instruction(name, latitude, longitude)


def test_distance_between_two_positions():
    # One minute of latitude is one nautical mile
    a = bp.LatLongPosition(latitude=63.0, longitude=10.0)
    b = bp.LatLongPosition(latitude=63.0 + 1 / 60, longitude=10.0)

    assert blueye.sdk.mission._distance(a, b) == pytest.approx(1852, abs=2)
    assert blueye.sdk.mission._distance(a, a) == 0


def test_prepare_new_mission_accepts_legs_up_to_the_limit():
    # 0.0026 degrees of latitude is 289 m
    blueye.sdk.mission.prepare_new_mission(
        [
            _waypoint("A", 63.4400, 10.4),
            _waypoint("B", 63.4426, 10.4),
            _waypoint("A", 63.4400, 10.4),
        ]
    )


def test_prepare_new_mission_rejects_a_leg_that_is_too_long():
    # 0.0028 degrees of latitude is 311 m
    with pytest.raises(
        ValueError, match='"B" \\(instruction 2\\) is 311 m from waypoint "A" \\(instruction 1\\)'
    ):
        blueye.sdk.mission.prepare_new_mission(
            [_waypoint("A", 63.4400, 10.4), _waypoint("B", 63.4428, 10.4)]
        )


def test_prepare_new_mission_measures_a_leg_across_other_instructions():
    with pytest.raises(ValueError, match="instruction 4.*instruction 1.*at most 300 m"):
        blueye.sdk.mission.prepare_new_mission(
            [_waypoint("A", 63.4400, 10.4), wait, tilt_camera_top, _waypoint("B", 63.4428, 10.4)]
        )


def test_prepare_new_mission_measures_each_leg_on_its_own():
    # 250 m per leg and 500 m from the first waypoint to the last
    blueye.sdk.mission.prepare_new_mission(
        [
            _waypoint("A", 63.44000, 10.4),
            _waypoint("B", 63.44225, 10.4),
            _waypoint("C", 63.44450, 10.4),
        ]
    )


mission = blueye.sdk.mission
SURFACE = bp.DepthZeroReference.DEPTH_ZERO_REFERENCE_SURFACE
SEABED = bp.DepthZeroReference.DEPTH_ZERO_REFERENCE_SEABED


def test_create_waypoint_instruction_with_the_seabed_as_reference():
    waypoint = mission.create_waypoint_instruction(
        "waypoint", 60.0, 10.0, depth=2.0, depth_zero_reference=SEABED
    )
    depth_set_point = waypoint.waypoint_command.waypoint.depth_set_point
    assert depth_set_point.depth == 2.0
    assert depth_set_point.depth_zero_reference == SEABED


@pytest.mark.parametrize(
    "arguments, message",
    [
        ({"circle_of_acceptance": 0}, "circle of acceptance must be greater than 0"),
        ({"circle_of_acceptance": -1}, "circle of acceptance must be greater than 0"),
        ({"speed_to_target": 0}, "speed to the target must be greater than 0"),
        ({"speed_to_target": float("nan")}, "speed to the target must be greater than 0"),
        ({"depth": 1, "speed_to_depth": 0}, "speed to the depth must be greater than 0"),
        ({"depth": -1}, "depth must be 0 or more"),
        (
            {"depth": 1, "depth_zero_reference": bp.DepthZeroReference(0)},
            "must be DEPTH_ZERO_REFERENCE_SURFACE or DEPTH_ZERO_REFERENCE_SEABED, got "
            "DEPTH_ZERO_REFERENCE_UNSPECIFIED",
        ),
        ({"depth": 1, "depth_zero_reference": 9}, r"got UNKNOWN\(9\)"),
    ],
)
def test_create_waypoint_instruction_rejects_values_the_drone_cannot_use(arguments, message):
    with pytest.raises(ValueError, match=message):
        mission.create_waypoint_instruction("waypoint", 60.0, 10.0, **arguments)


def test_create_waypoint_instruction_without_depth_ignores_the_depth_arguments():
    mission.create_waypoint_instruction(
        "waypoint", 60.0, 10.0, speed_to_depth=0, depth_zero_reference=0
    )


def test_create_depth_instruction():
    assert mission.create_depth_instruction(5.0) == bp.Instruction(
        depth_set_point_command={
            "depth_set_point": {
                "depth": 5.0,
                "speed_to_depth": 0.3,
                "depth_zero_reference": SURFACE,
            }
        }
    )


def test_create_depth_instruction_above_the_seabed():
    instruction = mission.create_depth_instruction(1.5, SEABED, speed_to_depth=0.1)
    depth_set_point = instruction.depth_set_point_command.depth_set_point
    assert depth_set_point.depth == 1.5
    assert depth_set_point.speed_to_depth == pytest.approx(0.1)
    assert depth_set_point.depth_zero_reference == SEABED


@pytest.mark.parametrize(
    "arguments, message",
    [
        ({"depth": -0.1}, "depth must be 0 or more"),
        ({"depth": 1, "speed_to_depth": 0}, "speed to the depth must be greater than 0"),
        (
            {"depth": 1, "depth_zero_reference": bp.DepthZeroReference(0)},
            "DEPTH_ZERO_REFERENCE_UNSPECIFIED",
        ),
    ],
)
def test_create_depth_instruction_rejects_values_the_drone_cannot_use(arguments, message):
    with pytest.raises(ValueError, match=message):
        mission.create_depth_instruction(**arguments)


def test_create_go_to_surface_and_seabed_instructions():
    assert mission.create_go_to_surface_instruction() == bp.Instruction(
        go_to_surface_command={"desired_speed": 0.3}
    )
    assert mission.create_go_to_seabed_instruction(speed=0.2) == bp.Instruction(
        go_to_seabed_command={"desired_speed": 0.2}
    )


@pytest.mark.parametrize(
    "create",
    [mission.create_go_to_surface_instruction, mission.create_go_to_seabed_instruction],
)
def test_create_go_to_surface_and_seabed_instructions_reject_a_speed_of_0(create):
    with pytest.raises(ValueError, match="speed must be greater than 0"):
        create(speed=0)


def test_create_go_to_home_instruction_sets_the_command():
    instruction = mission.create_go_to_home_instruction()
    assert "go_to_home_command" in instruction
    # The empty command has to survive the trip to the drone
    assert "go_to_home_command" in bp.Instruction.deserialize(bp.Instruction.serialize(instruction))


def test_create_wait_instruction():
    assert mission.create_wait_instruction(4) == wait
    assert mission.create_wait_instruction(0).wait_for_command.wait_for_seconds == 0
    with pytest.raises(ValueError, match="time to wait must be 0 or more"):
        mission.create_wait_instruction(-1)


@pytest.mark.parametrize(
    "action",
    [
        bp.CameraAction.CAMERA_ACTION_TAKE_PHOTO,
        bp.CameraAction.CAMERA_ACTION_STOP_TAKING_PHOTOS,
        bp.CameraAction.CAMERA_ACTION_START_RECORDING,
        bp.CameraAction.CAMERA_ACTION_STOP_RECORDING,
    ],
)
def test_create_camera_instruction(action):
    assert mission.create_camera_instruction(action) == bp.Instruction(
        camera_command={"camera_action": action}
    )
    with pytest.raises(ValueError, match="does not take an interval"):
        mission.create_camera_instruction(action, interval=2)


@pytest.mark.parametrize(
    "action",
    [
        bp.CameraAction.CAMERA_ACTION_TAKE_PHOTOS_TIME,
        bp.CameraAction.CAMERA_ACTION_TAKE_PHOTOS_DISTANCE,
    ],
)
def test_create_camera_instruction_with_an_interval(action):
    assert mission.create_camera_instruction(action, interval=2.5) == bp.Instruction(
        camera_command={"camera_action": action, "action_param": 2.5}
    )
    with pytest.raises(ValueError, match=f"{action.name} needs an interval"):
        mission.create_camera_instruction(action)
    with pytest.raises(ValueError, match="interval must be greater than 0"):
        mission.create_camera_instruction(action, interval=0)


@pytest.mark.parametrize("action", [bp.CameraAction.CAMERA_ACTION_UNSPECIFIED, 42, "photo"])
def test_create_camera_instruction_rejects_an_unknown_action(action):
    with pytest.raises(ValueError, match="Not a camera action for a mission"):
        mission.create_camera_instruction(action)


def test_create_camera_instruction_accepts_the_action_as_a_number():
    assert mission.create_camera_instruction(1) == bp.Instruction(
        camera_command={"camera_action": bp.CameraAction.CAMERA_ACTION_TAKE_PHOTO}
    )


def test_create_tilt_instructions():
    assert mission.create_tilt_camera_instruction(30.0) == tilt_camera_top
    assert mission.create_tilt_camera_instruction(0) == tilt_camera_center
    assert mission.create_tilt_multibeam_instruction(-10.0) == bp.Instruction(
        tilt_multibeam_command={"multibeam_servo": {"angle": -10.0}}
    )


def test_create_control_mode_instruction():
    vertical = bp.ControlModeVertical.CONTROL_MODE_VERTICAL_AUTO_DEPTH
    horizontal = bp.ControlModeHorizontal.CONTROL_MODE_HORIZONTAL_STATION_KEEPING

    assert mission.create_control_mode_instruction(vertical, horizontal) == bp.Instruction(
        control_mode_command={
            "control_mode_vertical": vertical,
            "control_mode_horizontal": horizontal,
        }
    )
    only_horizontal = mission.create_control_mode_instruction(horizontal=horizontal)
    assert only_horizontal.control_mode_command.control_mode_vertical == 0
    assert only_horizontal.control_mode_command.control_mode_horizontal == horizontal
    with pytest.raises(ValueError, match="vertical mode, a horizontal mode, or both"):
        mission.create_control_mode_instruction()


def test_prepare_new_mission_leaves_the_defaults_to_the_drone():
    prepared = mission.prepare_new_mission([wait])
    assert prepared.default_surge_speed == 0
    assert prepared.default_heave_speed == 0
    assert prepared.default_circle_of_acceptance == 0


def test_prepare_new_mission_sets_the_defaults():
    prepared = mission.prepare_new_mission(
        [wait],
        default_surge_speed=0.4,
        default_heave_speed=0.2,
        default_circle_of_acceptance=3.0,
    )
    assert prepared.default_surge_speed == pytest.approx(0.4)
    assert prepared.default_heave_speed == pytest.approx(0.2)
    assert prepared.default_circle_of_acceptance == 3.0


@pytest.mark.parametrize(
    "argument", ["default_surge_speed", "default_heave_speed", "default_circle_of_acceptance"]
)
def test_prepare_new_mission_rejects_a_default_of_0(argument):
    with pytest.raises(ValueError, match="must be greater than 0"):
        mission.prepare_new_mission([wait], **{argument: 0})
