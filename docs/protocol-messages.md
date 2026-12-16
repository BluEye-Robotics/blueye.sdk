# Using protocol messages directly

The SDK talks to the drone with the same protobuf messages as the Blueye app. The methods on [`Drone`][blueye.sdk.drone.Drone] build and read those messages for the common features. For the rest, a script can send and read the messages itself. They are in the `blueye.protocol` package, which is installed with the SDK, and the [protocol reference](reference/blueye/protocol/overview.md) lists every one with its fields.

![Three channels between the script and the drone, the two frames of a message, and a message wrapping a message format](media/protocol-messages.svg)

There are four kinds of messages, told apart by the end of the name:

| Name ends in | Direction | Sent with | Example |
| --- | --- | --- | --- |
| `Tel` | Drone to every client | [`telemetry.get`][blueye.sdk.drone.Telemetry.get] and [callbacks][blueye.sdk.drone.Telemetry.add_msg_callback] | `DepthTel` |
| `Ctrl` | Client to drone, no answer | [`send_control`][blueye.sdk.drone.Drone.send_control] | `LightsCtrl` |
| `Req` | Client to drone | [`request`][blueye.sdk.drone.Drone.request] | `GetBatteryReq` |
| `Rep` | The drone's answer to a `Req` | Returned by `request` | `GetBatteryRep` |

Most of them wrap one message from [message formats](reference/blueye/protocol/message_formats.md), which holds the data: `DepthTel` has a `depth` field of type `Depth`, and `Depth` has the `value`.

## Reading telemetry

[`telemetry.get`][blueye.sdk.drone.Telemetry.get] returns the latest message of a type, or `None` when the drone has not published one:

```python
import blueye.protocol as bp
from blueye.sdk import Drone

drone = Drone(connect_as_observer=True)

position = drone.telemetry.get(bp.PositionEstimateTel)
if position is not None:
    print(position.position_estimate.northing, position.position_estimate.easting)
```

The getters of the SDK are built on this call. `drone.get_depth()` is `drone.telemetry.get(bp.DepthTel).depth.value` with the `None` check.

The type can also be given by name, as `"DepthTel"` or `"blueye.protocol.DepthTel"`. A drone on a newer Blunux version can publish messages that the installed `blueye.protocol` does not have yet. The SDK does not keep those, but the drone hands out the latest one when asked by name, as bytes:

```python
raw = drone.telemetry.get("SomeNewTel", deserialize=False)
```

`deserialize=False` also works with a known type and returns the serialized message. A name the installed package does not know raises `ValueError` without it.

To get every message as it arrives, register a callback, see [Subscribing to a telemetry message](telemetry-callback.md). An empty filter list subscribes to all types, and `raw=True` passes the bytes on without deserializing them:

```python
def on_message(msg_type_name, payload):
    print(msg_type_name, len(payload))

callback_id = drone.telemetry.add_msg_callback([], on_message, raw=True)
```

## Sending a control message

[`send_control`][blueye.sdk.drone.Drone.send_control] takes an instance of any message ending in `Ctrl`:

```python
drone.send_control(bp.ResetOdometerCtrl())
```

The message is queued and sent from a background thread, and the drone does not answer a control message. To find out what the drone did, read the telemetry the message affects. The drone also drops a control message it does not know, or cannot parse, without telling anyone.

A script that ends right after sending can exit before the message has left. [`disconnect`][blueye.sdk.drone.Drone.disconnect] waits for queued messages, and so does leaving a `with Drone() as drone:` block. [`wait_until_sent`][blueye.sdk.drone.Drone.wait_until_sent] does the same without disconnecting.

The drone acts on control messages from every connected client and does not check who is in control, so an observer connection can send them too. Coordinate with the pilot before sending anything that moves the drone or changes its settings.

## Sending a request

[`request`][blueye.sdk.drone.Drone.request] takes an instance of any message ending in `Req`, waits for the drone's answer and returns it:

```python
reply = drone.request(bp.GetPersistentStorageSettingsReq())
print(reply.persistent_storage_settings.videos)
```

The reply is of the type named like the request with `Rep` in place of `Req`. The call waits up to [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds, or the `timeout` passed to it, and raises `blueye.protocol.exceptions.ResponseTimeout` after that. See [Requests and their timeout](connecting.md#requests-and-their-timeout).

When the drone does not know a request, which is what a request added in a newer Blunux version gets from an older drone, or when it fails to handle one, it answers with an empty error reply and `request` raises [`RequestFailed`][blueye.sdk.connection.RequestFailed]:

```python
from blueye.sdk.connection import RequestFailed

try:
    reply = drone.request(bp.GetCvModelsReq())
except RequestFailed:
    print("This drone cannot answer the request")
```

Many replies carry a `success` field or similar. The drone sets it to false when it understood the request but refused it, so check it where the reply has one.

## Messages the SDK wraps

Use the SDK method where there is one. It checks the arguments and the Blunux version, and keeps working when a message changes.

| Message | SDK method |
| --- | --- |
| `MotionInputCtrl` | The setters of [`drone.motion`][blueye.sdk.motion.Motion], such as `set_surge` and `send_thruster_setpoint` |
| `AutoDepthCtrl`, `AutoHeadingCtrl`, `AutoAltitudeCtrl`, `StationKeepingCtrl`, `WeatherVaningCtrl` | [`enable_auto_depth`][blueye.sdk.motion.Motion.enable_auto_depth] and the other auto mode setters of `drone.motion` |
| `LightsCtrl` | [`drone.set_lights`][blueye.sdk.drone.Drone.set_lights] |
| `WaterDensityCtrl` | [`drone.config.set_water_density`][blueye.sdk.drone.Config.set_water_density] |
| `TiltVelocityCtrl`, `TiltStabilizationCtrl` | [`drone.camera.tilt`][blueye.sdk.camera.Tilt] |
| `RecordCtrl`, `TakePictureCtrl` | [`camera.set_recording`][blueye.sdk.camera.Camera.set_recording] and [`camera.take_picture`][blueye.sdk.camera.Camera.take_picture] |
| `SetTurbidityFilterCtrl`, `SetColorCorrectionCtrl`, `CameraPanTiltZoomCtrl` | [`camera.set_turbidity_filter`][blueye.sdk.camera.Camera.set_turbidity_filter], [`camera.set_color_correction`][blueye.sdk.camera.Camera.set_color_correction] and [`camera.set_pan_tilt_zoom`][blueye.sdk.camera.Camera.set_pan_tilt_zoom] |
| `GuestportLightsCtrl`, `GripperCtrl`, `LaserCtrl`, `GenericServoCtrl`, `MultibeamServoCtrl` | The [peripheral](peripherals.md) objects, such as `drone.external_light` and `drone.gripper` |
| `RunMissionCtrl`, `PauseMissionCtrl`, `ClearMissionCtrl`, `GetMissionReq`, `SetMissionReq` | [`drone.mission`][blueye.sdk.mission.Mission] |
| `RescanCvModelsCtrl` | [`drone.cv_models.rescan`][blueye.sdk.cv_models.CvModels.rescan] |
| `GetCameraParametersReq`, `SetCameraParametersReq` | The getters and setters of [`drone.camera`][blueye.sdk.camera.Camera], and [`camera.configure`][blueye.sdk.camera.Camera.configure] |
| `GetOverlayParametersReq`, `SetOverlayParametersReq` | [`drone.camera.overlay`][blueye.sdk.camera.Overlay] |
| `SyncTimeReq` | [`drone.config.set_drone_time`][blueye.sdk.drone.Config.set_drone_time] |
| `SetPubFrequencyReq`, `SetLogFrequencyReq`, `GetTelemetryReq` | [`set_msg_publish_frequency`][blueye.sdk.drone.Telemetry.set_msg_publish_frequency], [`set_msg_log_frequency`][blueye.sdk.drone.Telemetry.set_msg_log_frequency] and [`telemetry.get`][blueye.sdk.drone.Telemetry.get] |
| `PingReq` | [`drone.ping`][blueye.sdk.drone.Drone.ping] |
| `ConnectClientReq`, `DisconnectClientReq`, `WatchdogCtrl` | [`connect`][blueye.sdk.drone.Drone.connect], [`disconnect`][blueye.sdk.drone.Drone.disconnect] and [`take_control`][blueye.sdk.drone.Drone.take_control]. The SDK sends the watchdog itself, see [Connecting to the drone](connecting.md) |

## Messages without an SDK method

These are reachable only with `send_control` and `request`. The descriptions are taken from the drone's current software. An older drone can lack a message, and then drops the control message or answers the request with the empty error reply.

### Control messages

| Message | What the drone does with it |
| --- | --- |
| `ActivateGuestPortsCtrl`, `DeactivateGuestPortsCtrl` | Switches the power to the guest ports on or off. |
| `RestartGuestPortsCtrl` | Switches the guest ports off and on again after `restart_info.power_off_duration` seconds. |
| `ActivateMultibeamCtrl`, `SetMultibeamConfigCtrl`, `DeactivateMultibeamCtrl` | Starts a multibeam sonar on a guest port with a configuration, changes the configuration, and stops the sonar. |
| `PingerConfigurationCtrl` | Tells the drone which way a 1D pinger on a guest port points. Mounted forwards it measures the distance ahead, otherwise the altitude. |
| `CalibrateDvlGyroCtrl` | Starts the gyro calibration of a Water Linked DVL. |
| `ResetPositionCtrl` | Resets the position estimate, and the dead reckoning of a DVL, to a heading and coordinate given in `settings`. |
| `ResetOdometerCtrl` | Sets the odometer back to zero. |
| `PilotGPSPositionCtrl` | Gives the drone the pilot's position in degrees of latitude and longitude, for the position estimate and the overlay. |
| `StartCalibrationCtrl`, `FinishCalibrationCtrl`, `CancelCalibrationCtrl` | Starts, finishes and cancels the compass calibration. `CalibrationStateTel` reports the progress. |
| `AutoPilotSurgeYawCtrl`, `AutoPilotHeaveCtrl` | Switches the horizontal and vertical autopilots on or off. A mission switches them itself. The horizontal one needs a valid position. |
| `SetSotTargetCtrl`, `ClearSotTargetCtrl` | Gives a running single-object tracking model a bounding box to follow, and clears it. X3 Ultra and X7. |
| `SetMarineSnowFilterCtrl` | Sets the marine snow filter of the main camera. X3 Ultra and X7. |
| `AnnotationCtrl` | Adds an annotation to the dive log. The drone publishes it back to every client as `AnnotationTel`. |
| `FormatRemovableStorageDeviceCtrl` | Formats the USB storage device on a guest port. Everything on it is erased. |
| `SetAquaTrollConnectionStatusCtrl`, `SetAquaTrollParameterUnitCtrl` | Connects or disconnects an In-Situ Aqua TROLL probe on a guest port, and sets the unit of one of its parameters. |
| `StartLogStreamingCtrl`, `StopLogStreamingCtrl` | Switches the stream of the drone's own log lines, sent as `LogEntryTel`, on or off for every client. |

### Requests

| Request | What the drone answers |
| --- | --- |
| `GetPersistentStorageSettingsReq`, `SetPersistentStorageSettingsReq` | Which kinds of data the drone stores: videos, pictures, dive logs and more. New settings are saved, and the drone uses them from its next start. |
| `GetCvModelsReq`, `SetCvModelStateReq` | The installed computer vision models, and starting or stopping one. `accepted` says the model exists. It starts a moment later. X3 Ultra and X7; [`drone.cv_models`][blueye.sdk.cv_models.CvModels] manages the models over HTTP. |
| `SetHeadingModeReq` | Chooses the heading source of the position estimate: the magnetic compass or the gyro. |
| `SetThicknessGaugeParametersReq` | Sets the sound velocity, in m/s, of a Cygnus thickness gauge on a guest port. |
| `SetInstructionUpdateReq` | Changes an instruction of the running mission. Check `accepted` and `reason` in the reply. |
| `GetLogStreamingStatusReq` | Whether the log stream is switched on. |
| `GetIperfStatusReq`, `SetIperfStatusReq` | The drone's background measurement of the bandwidth to the surface unit, on or off. `IperfTel` carries the result. |
| `GetMultibeamColorFilterReq`, `SetMultibeamColorFilterReq` | A 768 byte color table for multibeam images that the drone keeps for its clients. The drone does not use it. |

### Telemetry

Every `Tel` message can be read with `telemetry.get` or a callback. The SDK has getters for the common ones. Among those it has none for are `DvlVelocityTel`, `ForwardDistanceTel`, `ReferenceTel`, `ControlForceTel`, `ThicknessGaugeTel`, `CpProbeTel`, `GripperTel`, `DataStorageSpaceTel`, `VideoStorageSpaceTel`, `SurfaceUnitTel` and `CPUTemperatureTel`. The [telemetry reference](reference/blueye/protocol/telemetry.md) has the full list.

## Messages to leave alone

| Message | Why | Use instead |
| --- | --- | --- |
| `SystemTimeCtrl` | The drone has no handler for it and drops it. | [`drone.config.set_drone_time`][blueye.sdk.drone.Config.set_drone_time] |
| `VisionTrackingCtrl` | The drone has no handler for it and drops it. | Nothing |
| `StartDiveCtrl`, `EndDiveCtrl` | The drone accepts them and does nothing. | Nothing |
| `GetBatteryReq` | The reply holds the same data as `BatteryTel`. | [`drone.battery`][blueye.sdk.battery.Battery] |
| `WatchdogCtrl`, `ConnectClientReq`, `DisconnectClientReq` | The SDK sends them as part of the connection. | [`connect`][blueye.sdk.drone.Drone.connect] and [`disconnect`][blueye.sdk.drone.Drone.disconnect] |
| `FlashEscSettingsReq` | Writes settings to the motor controllers. It is a service tool. | Contact Blueye support |
