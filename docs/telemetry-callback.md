# Reading telemetry

The [`Drone`][blueye.sdk.drone.Drone] object has a `telemetry` attribute as soon as the object is created. It is a facade for reading protobuf messages, registering callbacks and changing rates. Its methods need an active connection to the drone. `Drone()` connects automatically by default; with `Drone(auto_connect=False)`, call `connect()` first.

The Python SDK's main telemetry client subscribes to the drone's ZeroMQ stream on TCP port 5555. The protocol also defines messages on other streams: for example, `MultibeamPingTel` is sent on the multibeam stream at TCP port 5558, which the current Python telemetry client does not read. A message in the protocol package is therefore not necessarily available through `drone.telemetry`. See [issue #246](https://github.com/BluEye-Robotics/blueye.sdk/issues/246) for the multibeam stream status.

The wire messages are defined in the [ProtocolDefinitions repository](https://github.com/BluEye-Robotics/ProtocolDefinitions/); the Python classes are in [blueye.protocol](https://github.com/BluEye-Robotics/blueye.protocol). See the [generated telemetry type reference][blueye.protocol.types.telemetry] for message fields.

## Read the latest message

[`Telemetry.get`][blueye.sdk.drone.Telemetry.get] returns the most recently received message of the requested type. If this client has not received that type yet, it asks the drone directly on Blunux 3.3 and newer. On older versions, it returns `None` until a message arrives. It also returns `None` when the drone has no value to report.

```python
import blueye.protocol as bp
from blueye.sdk import Drone

drone = Drone()
depth = drone.telemetry.get(bp.DepthTel)

if depth is not None:
    print(depth.depth.value)
```

By default, `get()` deserializes the protobuf and returns a message object. Pass `deserialize=False` to get the raw serialized bytes instead:

```python
raw_depth = drone.telemetry.get(bp.DepthTel, deserialize=False)
```

## Subscribe with a callback

[`Telemetry.add_msg_callback`][blueye.sdk.drone.Telemetry.add_msg_callback] registers a function for one or more message types. The function receives the short message name (such as `DepthTel`) and the deserialized message:

```python
def on_depth(message_type, message):
    print(message_type, message.depth.value)

callback_id = drone.telemetry.add_msg_callback([bp.DepthTel], on_depth)
```

Pass an empty message list to receive every message on the main telemetry stream. Pass `raw=True` to receive serialized bytes instead of a protobuf object. Extra keyword arguments are passed through to your callback:

```python
def on_depth(message_type, payload, source):
    print(source, message_type, payload)

callback_id = drone.telemetry.add_msg_callback(
    [bp.DepthTel], on_depth, raw=True, source="inspection"
)
```

Callbacks run synchronously on the SDK's background telemetry thread. Keep them short: slow work delays processing of subsequent telemetry messages. Put heavier work on a queue or another worker. Callback exceptions are logged and ignored, so they do not stop the telemetry thread or other callbacks. Remove a callback with [`remove_msg_callback`][blueye.sdk.drone.Telemetry.remove_msg_callback] and the ID returned by `add_msg_callback`.

## Publish and log frequencies

[`set_msg_publish_frequency`][blueye.sdk.drone.Telemetry.set_msg_publish_frequency] requests a publish rate greater than 0 and at most 100 Hz for a timer-driven message. The drone has one telemetry publisher shared by connected clients, so a changed rate also affects the Blueye app and other SDK clients. It remains in effect until the drone reboots; restore a rate yourself if other clients depend on it.

Event-driven messages have no timer-based publish frequency, and peripheral messages may only be published while that device is connected. The SDK raises `RuntimeError` if the drone refuses a frequency change. The catalogue below marks event-driven messages. The protocol schema does not define every model's default rate, so a message's actual rate can depend on the drone model and Blunux version.

On Blunux versions older than 5.1, a publish-rate change could stop a message until the drone restarts even when the request reported success.

[`set_msg_log_frequency`][blueye.sdk.drone.Telemetry.set_msg_log_frequency] changes how often a message is written to the dive log, independently of its publish rate. It requires Blunux 5.1 or newer. On the X3 Ultra and X7, a multibeam recording temporarily raises the log rate for `PositionEstimateTel`, `AttitudeTel`, `CalibratedImuTel`, `CalibratedImuHpTel`, `DepthTel` and `AltitudeTel`, then restores defaults when recording stops; a rate set for those messages is replaced both times.

## Diagnostic messages

Use the same `get()` and callback methods for diagnostic messages. For example, `SystemPerformanceInfoTel` carries CPU, GPU, memory, thermal and video-codec metrics; `ControlForceTel` reports controller force in each direction; and the canister messages report temperature and humidity. `CPUInfoTel` is deprecated in favor of `SystemPerformanceInfoTel`. The `CPUTemperature` payload in `CPUTemperatureTel` is also deprecated; use the thermal zones in `SystemPerformanceInfoTel` instead.

The high-precision IMU messages are available on the X3 Ultra and X7. The five IMU messages below are published at 1 Hz by default:

| Message | Data | Models |
| --- | --- | --- |
| `Imu1Tel`, `Imu2Tel` | Raw data from the drone's two IMUs | All |
| `CalibratedImuTel` | Calibrated IMU data | All |
| `ImuHpTel` | Raw data from the high-precision IMU | X3 Ultra and X7 |
| `CalibratedImuHpTel` | Calibrated high-precision IMU data | X3 Ultra and X7 |

Each message carries an `imu` field with the accelerometer in g, gyroscope in rad/s, magnetometer in μT and temperature in °C. The axes are the drone's body frame: x forward, y right and z down. A drone at rest reads about +1 g on z. The high-precision IMU has no magnetometer, so its magnetometer fields stay 0. This example prints the readings; its high-precision callbacks do not run on models without that IMU:

{{code_from_file("../examples/print_imu.py", "python")}}

## Telemetry message catalogue

This table is generated from the `blueye.protocol` package installed for the documentation build. The protocol description includes model restrictions where the schema provides them; hardware-dependent topics only appear when the corresponding sensor or peripheral is present. “SDK convenience helper” marks messages used by a typed helper in this SDK. Other messages on the main telemetry stream can still be read with `get()` or `add_msg_callback()`.

{{telemetry_catalogue()}}

## Example: print depth

{{code_from_file("../examples/print_depth.py", "python")}}
