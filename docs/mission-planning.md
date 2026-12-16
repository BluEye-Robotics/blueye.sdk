# Mission planning with the SDK

The SDK supports creating and running missions on the drone using the [`mission`][blueye.sdk.mission.Mission] attribute of the [`Drone`][blueye.sdk.drone.Drone] class. Missions are created using a set of instructions that define the actions the drone should perform.

## Prerequisites

- A client in control has to stay connected while the mission runs. The drone aborts the mission when the client in control stops petting its watchdog for 3 seconds, which is what happens when a script that is in control exits, see [Connecting to the drone](connecting.md).
- The drone takes mission requests from every connected client, observers included. A second client can load, pause or clear a mission, so agree on who runs missions when several clients are connected.
- Instructions that move the drone horizontally need a position, and some need an altitude sensor or a servo, see [Sensor requirements](#sensor-requirements). Depth, surface and seabed instructions, waits, camera and tilt instructions run on any drone.
- Every Blunux version the SDK connects to runs missions. Where an instruction behaves differently on an older version, the [instruction reference](#instruction-reference) says so.
- The drone has to be in the water for anything but tilt, camera and wait instructions. The mission autopilot runs the thrusters, and a completed mission leaves auto depth on.

## Creating a mission
As an example we will create a mission that goes to the seabed, takes a picture with the main camera, and returns to the surface.

First we define the instructions we want to use. The [`blueye.sdk.mission`][blueye.sdk.mission] module has a helper for each kind of instruction:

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

The [instruction reference](#instruction-reference) below lists the helpers and what the drone does with each instruction.

Each helper returns an [`Instruction`][blueye.protocol.types.mission_planning.Instruction], which can also be built directly, for example `bp.Instruction(wait_for_command={"wait_for_seconds": 4})`.

Next we create the mission using these instructions. The mission is created by passing a list of instructions to the [`prepare_new_mission`][blueye.sdk.mission.prepare_new_mission] function. It copies the instructions and numbers them 1 to n in list order, the same numbering the Blueye app uses. The drone reports progress by these ids in [`MissionStatus.completed_instruction_ids`][blueye.protocol.types.mission_planning.MissionStatus] and [`ReferenceAutoPilot.active_instruction_id`][blueye.protocol.types.mission_planning.ReferenceAutoPilot].

```python
from blueye.sdk.mission import prepare_new_mission
go_to_seabed_mission = prepare_new_mission(
    instruction_list = [go_to_seabed, take_picture, go_to_surface],
    mission_id = 0,
    mission_name = "Go to seabed and take a picture",
)
```

### Mission-level settings

| Argument of `prepare_new_mission` | Meaning |
| --- | --- |
| `mission_id` | A number for telling missions apart. The drone reports the id of the mission it holds in `MissionStatus.id`. The Blueye app uses its client id here. |
| `mission_name` | Kept in the mission and in an exported file. The drone does not store it: [`get_active`][blueye.sdk.mission.Mission.get_active] returns the mission with an empty name. |
| `default_surge_speed` | The horizontal speed in m/s where an instruction has none of its own, which is the case on the way home in a go to home instruction. The drone uses 0.6 m/s when it is left out. |
| `default_heave_speed` | The vertical speed in m/s for go to surface and go to seabed instructions without a speed. The helpers always give them one. The drone uses 0.3 m/s when it is left out. |
| `default_circle_of_acceptance` | Stored in the mission. The drone does not apply it, so every waypoint needs its own circle of acceptance, which [`create_waypoint_instruction`][blueye.sdk.mission.create_waypoint_instruction] gives it. |

Blunux 4 does not read the three defaults. The drone fills in the rest of the [`Mission`][blueye.protocol.types.mission_planning.Mission] message when it loads the mission: `get_active` returns it with the path segments between the waypoints, the total distance and the estimated duration.

### Limits

- At most 50 instructions, and at least one.
- At most 300 m between two consecutive waypoints. Instructions between two waypoints do not shorten the leg: the drone measures from one waypoint to the next one in the list.
- While the mission runs the drone also measures the distance to the waypoint it is heading for, and aborts the mission when that is more than 300 m. So the first waypoint has to be within 300 m of where the drone is when it starts on it.
- At most one hour. The drone estimates the time the rest of the mission takes, waits included, and aborts a running mission whose estimate is above 3600 seconds.

`prepare_new_mission` raises `ValueError` for a mission with more than 50 instructions or with a leg that is too long. The drone checks the other limits.

## Loading and running the mission
With the mission created we can now transfer it to the drone and run it. The easiest way to do this is to use the [`load_and_run`][blueye.sdk.mission.Mission.load_and_run] method. It clears any previous mission, transfers the new one, waits for it to become ready, starts it and waits for the drone to report that it has started.

`load_and_run` raises an exception when one of the steps fails:

- `RuntimeError` when the drone does not accept the mission. A mission built with `prepare_new_mission` is within the limits above, but one imported from a file or built by hand may not be.
- `RuntimeError` when the drone cannot start the mission (`MISSION_STATE_FAILED_TO_START_MISSION`). A mission with waypoints needs a valid position, see [Sensor requirements](#sensor-requirements).
- `TimeoutError` when the drone does not react within the `timeout` given for each step, 2 seconds by default.

The drone gives the reason in a notification, and `load_and_run` adds the warnings and errors it received to the exception message, for example `The drone could not start the mission. The drone reported NOTIFICATION_TYPE_DRONE_POSITION_IS_UNKNOWN.` The drone's mission node sends at most one notification every 2.5 seconds, so the reason is missing from the message when the drone had other notifications to send first.

Once the mission runs, [`wait_until_done`][blueye.sdk.mission.Mission.wait_until_done] waits for it to end and returns the state it ended in. Keep the script connected until then: the SDK pets the drone's watchdog from a background thread, and when the script exits the drone aborts the mission about 3 seconds later. See [Connecting to the drone](connecting.md) for what else the drone does then.

```python
import blueye.protocol as bp
from blueye.sdk import Drone

d = Drone()

d.mission.load_and_run(go_to_seabed_mission)

state = d.mission.wait_until_done()
if state != bp.MissionState.MISSION_STATE_COMPLETED:
    print(f"The mission ended with state {state.name}")

d.disconnect()
```

A mission does not always end in `MISSION_STATE_COMPLETED`, so check the state `wait_until_done` returns:

| State | Meaning |
| --- | --- |
| `MISSION_STATE_COMPLETED` | The drone has carried out every instruction. |
| `MISSION_STATE_ABORTED` | The drone gave up: it lost its position for more than 3 seconds, it is stuck, a waypoint is too far away, or the watchdog fired. |
| `MISSION_STATE_INACTIVE` | The mission was cleared, by this script or by another client, or the drone's mission node restarted. |
| `MISSION_STATE_FAILED_TO_START_MISSION` | The drone could not start or resume the mission. |
| `MISSION_STATE_FAILED_TO_LOAD_MISSION` | Another client sent a mission that the drone did not accept. |

`wait_until_done` keeps waiting while the mission is paused, see [Pausing, aborts and resuming](#pausing-aborts-and-resuming), and takes a `timeout` for scripts that should give up. Another client can also load its own mission in place of yours. That passes through `MISSION_STATE_INACTIVE`, which ends the wait unless it comes and goes between two reads of the state. A script that must detect a replacement can give its mission a nonzero `mission_id` and compare it with `MissionStatus.id`, which the drone reports for the mission it holds.

## Instruction reference

The drone carries out the instructions in list order, one at a time. An instruction that moves the drone is done when the drone has arrived. The others are done at once, and the mission moves on while the camera tilts or a recording runs.

| Instruction | What the drone does | Done when | Notes |
| --- | --- | --- | --- |
| Waypoint<br>[`create_waypoint_instruction`][blueye.sdk.mission.create_waypoint_instruction]<br>`waypoint_command` | Steers to the position at `speed_to_target` with the surge and yaw autopilot, and slows down close to it. With a depth set point it goes to that depth, or that height above the seabed, on the way. | The drone is within `circle_of_acceptance` of the position, and within 0.1 m of the depth when there is one. | Needs a valid position. The heading is the autopilot's: there is no way to ask for a heading at a waypoint. With a depth set point the drone holds the position and the depth when it arrives. Blunux versions before 6.0 ignore a depth of 0 and keep the drone's depth. |
| Depth<br>[`create_depth_instruction`][blueye.sdk.mission.create_depth_instruction]<br>`depth_set_point_command` | Moves vertically at `speed_to_depth` with the heave autopilot, to a depth below the surface or a height above the seabed. | The drone is within 0.1 m of the target. | The drone then holds the depth with auto depth, or the height with auto altitude. A height above the seabed needs an altitude sensor, see [Sensor requirements](#sensor-requirements). |
| Go to surface<br>[`create_go_to_surface_instruction`][blueye.sdk.mission.create_go_to_surface_instruction]<br>`go_to_surface_command` | Ascends with the heave autopilot. | The drone is at the surface and has stopped rising. | The drone then holds the surface with auto depth. |
| Go to seabed<br>[`create_go_to_seabed_instruction`][blueye.sdk.mission.create_go_to_seabed_instruction]<br>`go_to_seabed_command` | Descends with the heave autopilot. | The drone stops against the bottom, or an altitude sensor reads less than 1 m. | Needs no altitude sensor. The drone then holds its depth with auto depth. |
| Go to home<br>[`create_go_to_home_instruction`][blueye.sdk.mission.create_go_to_home_instruction]<br>`go_to_home_command` | Steers to the pilot's position at the mission's default surge speed and keeps its depth. | The drone is within 6 m of the pilot's position. | Needs a valid position and the pilot's position, see [Go to home](#go-to-home). The drone does not read the command's `desired_speed`. |
| Wait<br>[`create_wait_instruction`][blueye.sdk.mission.create_wait_instruction]<br>`wait_for_command` | Switches station keeping on and waits. | `wait_for_seconds` have passed. | Station keeping holds the position only with a valid position from a DVL or the Blueye GNSS. Time spent paused counts as waited. |
| Camera<br>[`create_camera_instruction`][blueye.sdk.mission.create_camera_instruction]<br>`camera_command` | Takes a picture, starts a series of pictures a number of seconds or meters apart (`action_param`), stops the series, or starts or stops a video recording. | At once. | Pictures in a series are taken while the mission runs, and the series ends when the mission completes or is cleared. A recording keeps running after the mission until it is stopped. Pictures by distance need a valid position. |
| Tilt camera<br>[`create_tilt_camera_instruction`][blueye.sdk.mission.create_tilt_camera_instruction]<br>`tilt_main_camera_command` | Tilts the main camera to an angle in degrees. | At once, before the camera has reached the angle. | The drone limits the angle to the tilt range of the model, see [Blueye drone models](models.md). Follow it with a wait when the next instruction needs the camera in place. |
| Tilt multibeam<br>[`create_tilt_multibeam_instruction`][blueye.sdk.mission.create_tilt_multibeam_instruction]<br>`tilt_multibeam_command` | Turns the multibeam servo to an angle in degrees. | At once. | Skipped without a multibeam servo on a guest port. |
| Control mode<br>[`create_control_mode_instruction`][blueye.sdk.mission.create_control_mode_instruction]<br>`control_mode_command` | Switches to auto depth, auto altitude or manual vertically, and to auto heading, station keeping or manual horizontally. | At once. | The modes need the same sensors as outside a mission, see [Auto modes and what they need](movement/from-the-CLI.md#auto-modes-and-what-they-need). |

When the last instruction is done, the state becomes `MISSION_STATE_COMPLETED` and the drone switches on auto depth, and station keeping when it has a position to hold.

Two fields of the protocol are not in use yet. The drone does not carry out a `survey_command`: it leaves the instruction out when it loads the mission. It does not read `auto_continue` either, so a mission cannot be made to pause after an instruction.

## Pausing, aborts and resuming

[`pause`][blueye.sdk.mission.Mission.pause] stops a running mission. The drone switches the mission autopilot off and station keeping on, and reports `MISSION_STATE_PAUSED`. Station keeping needs a valid position from a DVL or the Blueye GNSS; without one nothing holds the position. The pause does not switch auto depth on, and the mission's heave autopilot switches it off when it starts a descent or an ascent. After a pause in the middle of one nothing holds the depth: call `drone.motion.enable_auto_depth(True)` to hold it.

The drone aborts a mission on its own, and reports `MISSION_STATE_ABORTED`, when:

- it has had no valid position for 3 seconds during a waypoint
- the waypoint it is heading for is more than 300 m away
- it is stuck: it does not make the speed the autopilot asks for, horizontally or vertically (`NOTIFICATION_TYPE_DRONE_IS_STUCK`)
- the rest of the mission is estimated to take more than an hour
- the client in control stops petting the watchdog, see [Connecting to the drone](connecting.md)
- a client switches an auto mode while an instruction is moving the drone, for example with [`enable_auto_heading`][blueye.sdk.motion.Motion.enable_auto_heading]. Motion input such as `set_surge` does not abort the mission.

After an abort the mission autopilot is off and the drone holds its position with station keeping, when it has a valid position.

[`run`][blueye.sdk.mission.Mission.run] resumes a paused or aborted mission with the instruction that was interrupted. The instructions that were done stay done, and a waypoint is approached from where the drone is now. What `run` does depends on the state:

| State | `run` |
| --- | --- |
| `MISSION_STATE_READY` | Starts the mission. |
| `MISSION_STATE_PAUSED`, `MISSION_STATE_ABORTED` | Resumes with the interrupted instruction. |
| `MISSION_STATE_RUNNING` | Does nothing. |
| `MISSION_STATE_FAILED_TO_START_MISSION` | Tries to start again, which helps once the reason is gone, for example when the drone has a position again. |
| `MISSION_STATE_COMPLETED`, `MISSION_STATE_INACTIVE` | The drone reports `MISSION_STATE_FAILED_TO_START_MISSION` with a `NOTIFICATION_TYPE_NO_MISSION_LOADED` notification. Send the mission again to run it once more. |

[`clear`][blueye.sdk.mission.Mission.clear] removes the mission in any state. The autopilot is switched off and no auto mode is switched on in its place.

## Following and overriding the autopilot

While an instruction moves the drone, the drone's mission autopilot steers it: one autopilot for surge and yaw on the way to a waypoint or to the pilot, and one for heave on the way to a depth. [`is_auto_pilot_surge_yaw_active`][blueye.sdk.motion.Motion.is_auto_pilot_surge_yaw_active] and [`is_auto_pilot_heave_active`][blueye.sdk.motion.Motion.is_auto_pilot_heave_active] say whether each one is on, and [`get_auto_pilot_reference`][blueye.sdk.mission.Mission.get_auto_pilot_reference] returns what the autopilot is steering towards:

```python
reference = d.mission.get_auto_pilot_reference()
if reference is not None and d.motion.is_auto_pilot_surge_yaw_active():
    print(
        f"Instruction {reference.active_instruction_id}: "
        f"{reference.horizontal_distance_to_target:.0f} m to go, "
        f"about {reference.time_to_complete:.0f} s"
    )
```

The drone updates the distance every 2 seconds, and keeps reporting the last reference after the mission has ended, so check the autopilot or the mission state as well.

A script can take over from a running mission in two ways:

- [`pause`][blueye.sdk.mission.Mission.pause] stops the mission and holds the position with station keeping. [`run`][blueye.sdk.mission.Mission.run] resumes it.
- [`disengage_auto_pilot`][blueye.sdk.motion.Motion.disengage_auto_pilot] switches the autopilot off and nothing on, with the messages the Blueye app sends when the pilot breaks out of a mission. The drone answers to motion input again. The mission state stays `MISSION_STATE_RUNNING`, but the drone does not go on with the instruction until the mission is paused and run again.

There is no method for switching the autopilot on, since it has nothing to follow outside a mission.

## Sensor requirements

Some instructions need a sensor the drone may not have. The drone checks them when the mission starts and while it runs:

| Instruction | Needs | Without it |
| --- | --- | --- |
| Waypoint, go to home | A valid position estimate. A DVL, the drone's own Blueye GNSS, UGPS, USBL or NMEA input over UDP all count, unlike for station keeping. | The mission does not start: `MISSION_STATE_FAILED_TO_START_MISSION` with a `NOTIFICATION_TYPE_DRONE_POSITION_IS_UNKNOWN` notification. A running mission is aborted after 3 seconds without a valid position. |
| Go to home | The pilot's position as well, see [Go to home](#go-to-home). | The drone reports `NOTIFICATION_TYPE_USER_POSITION_IS_UNKNOWN` and does not carry out the instruction: the mission stays on it or is aborted. Clear the mission, or set the position and send the mission again. |
| Photos by distance (`CAMERA_ACTION_TAKE_PHOTOS_DISTANCE`) | A valid position estimate, as for waypoints. | The drone reports `NOTIFICATION_TYPE_DRONE_POSITION_IS_UNKNOWN` and takes no photos. |
| Depth set point measured from the seabed | An altitude sensor: a DVL or a downward-facing Ping sonar. | Without any altitude report the instruction is skipped with `NOTIFICATION_TYPE_INSTRUCTION_SKIPPED`. With a sensor that has no valid reading yet, the drone descends as if the bottom were 50 m below until the sensor sees it. |
| Tilt multibeam servo | A multibeam servo on a guest port. | The instruction is skipped with `NOTIFICATION_TYPE_INSTRUCTION_SKIPPED`. |
| Go to seabed, go to surface, depth set point from the surface, single photo, photos by time, tilt, wait | Nothing beyond the built-in sensors. | |

The drone also aborts a mission when a waypoint is more than 300 m away, when it detects that it is stuck (`NOTIFICATION_TYPE_DRONE_IS_STUCK`), and when the client in control stops petting the watchdog, see [Connecting to the drone](connecting.md). `PositionEstimateTel.position_estimate.is_valid` is the position validity the mission checks, `navigation_sensors` in the same message lists each sensor with its own validity, and [`get_altitude`][blueye.sdk.drone.Drone.get_altitude] returns `None` while the altitude is not valid.

### Go to home

The go to home instruction takes the drone to the pilot, and the drone cannot find the pilot's position itself. The Blueye app sends the position of the phone or tablet it runs on. A script sends it with [`set_pilot_position`][blueye.sdk.drone.Drone.set_pilot_position], before it starts a mission with a go to home instruction:

```python
from blueye.sdk import Drone
from blueye.sdk.mission import create_go_to_home_instruction, prepare_new_mission

d = Drone()
d.set_pilot_position(latitude=63.4415, longitude=10.4174)

d.mission.load_and_run(prepare_new_mission([create_go_to_home_instruction()]))
```

The drone keeps the position until it gets a new one or restarts, and reads it again every 2 seconds while it is on its way home, so a script on a moving boat can keep sending its position. [`get_pilot_position`][blueye.sdk.drone.Drone.get_pilot_position] returns the position the drone holds, or `None` when it has none. The drone treats a latitude or longitude of exactly 0 as not set.

## Getting status updates from the mission
The drone reports mission progress and problems as notifications: a mission was loaded or started, a waypoint was reached, an instruction was skipped, the drone is stuck. [`add_notification_callback`][blueye.sdk.drone.Drone.add_notification_callback] calls a function once for each new notification, with the [`Notification`][blueye.protocol.types.message_formats.Notification] and its decoded value:

```python
import blueye.protocol as bp
from blueye.sdk import Drone

def on_notification(notification, value):
    print(notification.timestamp, notification.type_, notification.level, value)

d = Drone()
callback_id = d.add_notification_callback(
    on_notification,
    levels=[
        bp.NotificationLevel.NOTIFICATION_LEVEL_WARNING,
        bp.NotificationLevel.NOTIFICATION_LEVEL_ERROR,
    ],
)
```

`types` and `levels` limit the callback to some notification types or levels, and [`remove_notification_callback`][blueye.sdk.drone.Drone.remove_notification_callback] removes it again. Progress is sent at `NOTIFICATION_LEVEL_INFO`, problems as warnings and errors.

The drone's mission node queues its notifications and sends at most one every 2.5 seconds, each with the time it was made. So a notification can reach the callback several seconds after the event, later when the drone has made many, and the mission state can change before the notification that explains it arrives. Read the state from [`get_status`][blueye.sdk.mission.Mission.get_status] and use notifications for the reasons.

Alternatively, if one initializes the Drone object with `log_notifications=True`, the notifications will be logged with pythons `logging` module. The drone sends mission progress at info level, which Python's logging does not show by default, so set the level to `INFO` as well:

```python
import logging

from blueye.sdk import Drone

logging.basicConfig(level=logging.INFO)

d = Drone(log_notifications=True)
```

Without the `basicConfig` line only warnings and errors are printed, such as `NOTIFICATION_TYPE_DRONE_IS_STUCK`.

The terminal output can however quickly become cluttered when the logs are being printed in between the program output. In such cases, it can be useful to run the program in one terminal and then run a separate terminal to read the logs. This can be accomplished by configuring a simple TCP server to listen for log messages. See the [Receiving logs in another terminal](logs/runtime-logs.md#receiving-logs-in-another-terminal) section for an example of how to do this.

## Exporting to JSON
The mission can be exported to a JSON file using the [`export_to_json`][blueye.sdk.mission.export_to_json] method. This allows you to save the mission for later use or share it with others. It is also possible to load the json file in the Blueye App.

```python
from blueye.sdk.mission import (
    create_go_to_seabed_instruction,
    export_to_json,
    prepare_new_mission,
)

# Create a mission
mission = prepare_new_mission(instruction_list=[create_go_to_seabed_instruction()])

# Export the mission to a JSON file
export_to_json(mission, "exported_mission.json")
```

## Importing from JSON
You can also import a mission from a JSON file using the [`import_from_json`][blueye.sdk.mission.import_from_json] method. This allows you to load a previously saved mission and run it on the drone.

```python
from blueye.sdk import Drone
from blueye.sdk.mission import import_from_json

mission = import_from_json("exported_mission.json")

d = Drone()
d.mission.load_and_run(mission)
# Stay connected until the mission has ended, as shown above
```

## Examples
Here are some examples outlining how to use some of the mission planning features


/// details | Tilt camera
    type: example

This is a simple example that tilts the camera up and down. Useful for testing with the drone out of the water. The drone limits a tilt instruction to its own tilt range: ±30° on the Pro, X1, X3 and X3 Ultra and ±90° on the X7, see [Blueye drone models](models.md).

{{code_from_file("../examples/mission_tilt.py", flavor= "python")}}
///

/// details | Go to seabed
    type: example

Another simple example outlining how to create some simple instructions and run them on the drone. This example goes to the seabed, takes a picture with the main camera, and returns to the surface.

{{code_from_file("../examples/mission_seabed.py", flavor= "python")}}
///


/// details | Go to waypoints
    type: example

This example shows how one can create multiple waypoints and have the drone go to each of them in sequence.
{{code_from_file("../examples/mission_go_to_waypoint.py", flavor= "python")}}
///
