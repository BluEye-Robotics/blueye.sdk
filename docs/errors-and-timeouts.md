# Errors and timeouts

Some SDK calls read a value the SDK already holds and return at once. Others ask the drone and wait for its answer, and those can time out. This page lists which is which, the exceptions a script should expect, and what to do about them.

## Which calls wait for the drone

| Calls | What happens | Can block for |
| --- | --- | --- |
| Telemetry getters: `drone.get_depth()`, `drone.get_pose()`, `drone.battery`, `drone.motion.is_auto_depth_active()`, `drone.camera.is_recording_active()`, the peripheral getters and [`telemetry.get`][blueye.sdk.drone.Telemetry.get] | Return the latest message the drone has published. Only when none has arrived since connecting do they ask the drone for it. They return `None` when there is nothing to report or the drone does not answer. | Nothing once the message has arrived, up to `request_timeout` before that |
| Control setters: `drone.motion`, `drone.set_lights()`, `camera.set_recording()`, `camera.take_picture()`, the tilt, the filters, the peripherals and [`send_control`][blueye.sdk.drone.Drone.send_control] | Queue a message that a background thread sends. The drone does not answer these. Some look something up first. `camera.set_recording()` reads the recording state and the filter and pan, tilt and zoom setters read the drone model, both from telemetry, and they wait like a telemetry getter when the message has not arrived. `set_recording()` and `take_picture()` also fetch the storage settings again over HTTP, with a 1 second timeout of that kind, when the drone last reported that kind of media as switched off. | Nothing for the message itself |
| Camera parameters: the getters and setters of [`drone.camera`][blueye.sdk.camera.Camera] for bitrate, exposure, white balance, resolution, frame rate and the like, and [`camera.configure`][blueye.sdk.camera.Camera.configure] | A request to the drone on every call. A setter called first makes two, one to read the parameters and one to write them. | `request_timeout` for each request |
| The overlay: every getter and setter of [`drone.camera.overlay`][blueye.sdk.camera.Overlay] | A request on every getter call, one or two on a setter call. | `request_timeout` for each request |
| Missions: [`mission.get_active`][blueye.sdk.mission.Mission.get_active], [`mission.send_new`][blueye.sdk.mission.Mission.send_new] and [`mission.load_and_run`][blueye.sdk.mission.Mission.load_and_run] | A request. `load_and_run` also waits for the mission status up to three times: for a first status, for an earlier mission to clear, and for the new one to become ready. | `request_timeout`, plus its own `timeout` for each of the three waits of `load_and_run` |
| [`set_msg_publish_frequency`][blueye.sdk.drone.Telemetry.set_msg_publish_frequency], [`set_msg_log_frequency`][blueye.sdk.drone.Telemetry.set_msg_log_frequency], [`config.set_drone_time`][blueye.sdk.drone.Config.set_drone_time], [`take_control`][blueye.sdk.drone.Drone.take_control], [`ping`][blueye.sdk.drone.Drone.ping] and [`request`][blueye.sdk.drone.Drone.request] | A request. | `request_timeout`, or the `timeout` passed |
| [`connect`][blueye.sdk.drone.Drone.connect] | An HTTP request, then several requests to the drone. | The `timeout` passed, as the HTTP timeout described in the last row, and `request_timeout` for each of the others |
| [`disconnect`][blueye.sdk.drone.Drone.disconnect] | Waits for queued control messages to leave, then makes up to two requests. | The `timeout` passed, 1 second by default, for the queue, and `request_timeout` for each request |
| Logs, the logo and computer vision models: [`drone.logs`][blueye.sdk.logs.Logs], `overlay.upload_logo()` and [`drone.cv_models`][blueye.sdk.cv_models.CvModels] | HTTP requests to the drone. | No fixed limit. The `timeout` argument of each method is the time allowed to connect and then between bytes, so a large download runs for as long as the drone keeps sending. |

[`request_timeout`][blueye.sdk.drone.Drone.request_timeout] is 2 seconds unless set, see [Requests and their timeout](connecting.md#requests-and-their-timeout). Requests are sent one at a time, so a call made from one thread while another thread's request is waiting for its answer waits behind it, and that wait counts against its timeout.

A loop that reads a camera or overlay getter many times a second sends that many requests. Read the value once and keep it. To change several parameters, use one [`camera.configure`][blueye.sdk.camera.Camera.configure] block, which makes two requests in all.

## The exceptions

| Exception | Raised when |
| --- | --- |
| `ConnectionError` | A call that reads telemetry, sends a control message or makes a request is made before `connect()` or after `disconnect()`. Also raised by `connect()` when the drone cannot be reached or does not answer. This is Python's built-in exception. |
| `blueye.protocol.exceptions.ResponseTimeout` | The drone did not answer a request in time. |
| [`blueye.sdk.connection.RequestFailed`][blueye.sdk.connection.RequestFailed] | The drone answered a request with its empty error reply: its Blunux version does not know the request, or it could not handle it. The overlay requests end this way on a drone whose video service is not running. |
| [`blueye.sdk.connection.UnexpectedResponse`][blueye.sdk.connection.UnexpectedResponse] | The drone answered a request with a reply of another type than expected. Shares the base class [`RequestError`][blueye.sdk.connection.RequestError] with `RequestFailed`. |
| `RuntimeError` | The drone cannot do what was asked: its Blunux version is older than the feature needs (see [Blunux versions](blunux-versions.md)), the model lacks the hardware, such as tilt on a Pioneer, or the drone refused, as when a mission fails to load. `connect()` raises it for a drone older than Blunux 4.2.6. |
| `ValueError` | An argument is outside the range the drone accepts, such as a light intensity above 1. Raised before anything is sent. |
| `TypeError` | `send_control` or `request` was given something that is not a message of the right kind. |
| `TimeoutError` | [`mission.load_and_run`][blueye.sdk.mission.Mission.load_and_run] did not see the mission become ready in time. |
| `requests.HTTPError` | The drone answered an HTTP request with an error status, for example a logo file it rejects or a log that does not exist. |
| `requests.ConnectionError`, `requests.Timeout` | The drone did not answer an HTTP request. These come from the `requests` package and are not subclasses of the built-in `ConnectionError` and `TimeoutError`. |

The reference of each method lists what it raises.

## Handling a timeout

A `ResponseTimeout` does not say whether the drone acted on the request. The request may never have arrived, or the drone may have acted and its answer was lost. The connection recovers by itself, and the next request goes out normally.

- For a getter, call it again.
- For a setter, read the value back before sending the change again.
- For [`mission.send_new`][blueye.sdk.mission.Mission.send_new], check [`mission.get_status`][blueye.sdk.mission.Mission.get_status] before sending the mission a second time.

```python
import time

import blueye.protocol
from blueye.sdk import Drone

drone = Drone()


def set_bitrate(bitrate: int, attempts: int = 3):
    for _ in range(attempts):
        try:
            if drone.camera.get_bitrate() != bitrate:
                drone.camera.set_bitrate(bitrate)
            return
        except blueye.protocol.exceptions.ResponseTimeout:
            time.sleep(1)
    raise RuntimeError(f"Could not set the bitrate to {bitrate}")
```

When timeouts keep coming, the drone is busy or the link is poor. Raise `request_timeout`, for one drone with `Drone(request_timeout=5)` or later with `drone.request_timeout = 5`. [`drone.ping()`][blueye.sdk.drone.Drone.ping] tells whether the drone answers at all. The telemetry getters do not show a lost link: they keep returning the last value they received.

The SDK does not reconnect on its own. After the drone has restarted, or the computer has left and rejoined the network for more than a few seconds, the drone has dropped the client. Call `disconnect()` and then `connect()` to register again.

## Before connecting and after disconnecting

Calls that read telemetry, send a control message or make a request raise the built-in `ConnectionError` while there is no connection:

```python
from blueye.sdk import Drone

drone = Drone(auto_connect=False)
try:
    drone.get_depth()
except ConnectionError:
    drone.connect()
```

`disconnect()` does nothing without a connection, so it is safe in a `finally` block. Methods that only use HTTP, such as the logo methods of the overlay and `drone.cv_models.list()`, work on a `Drone(auto_connect=False)` object without connecting.
