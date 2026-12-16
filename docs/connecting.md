# Connecting to the drone

A [`Drone`][blueye.sdk.drone.Drone] object connects when it is created and stays connected until you call [`disconnect`][blueye.sdk.drone.Drone.disconnect] or the script exits. This page covers what the drone does while a client is connected, when that client goes quiet, and when it leaves.

## Choosing how to connect

Connections require Blunux 4.2.6 or newer, see [Blunux versions](blunux-versions.md). Use an observer connection for telemetry, log downloads, or other work that should leave control with the pilot:

```python
from blueye.sdk import Drone

with Drone(connect_as_observer=True, log_notifications=True) as drone:
    print(drone.get_depth())
```

A getter reads the latest telemetry message the SDK has received. If none has arrived since connecting, it asks the drone for the latest one, so a script does not have to wait for telemetry first.

The default `Drone()` connection is eligible for control. If nobody holds control, it takes control, zeroes the thruster setpoints and synchronizes the drone's clock to the computer. If another client already holds control, it joins without displacing that client, but can inherit control when that client leaves.

| Argument | Effect |
| --- | --- |
| `ip="192.168.1.101"` | Drone address; change it for a routed network. |
| `connect_as_observer=True` | Exclude this connection from control assignment and handover. |
| `disconnect_other_clients=True` | Disconnect clients holding control until this non-observer connection has control. Ignored for an observer connection. |
| `log_notifications=True` | Log incoming drone notifications through Python's `logging` module. Configure logging to display them. |
| `client_info=...` | Supply a [`blueye.protocol.ClientInfo`][blueye.protocol.types.message_formats.ClientInfo]; otherwise the SDK identifies itself using its version, OS and hostname. |
| `request_timeout=2.0` | Seconds to wait for the drone to answer a request, see [Requests and their timeout](#requests-and-their-timeout). |
| `auto_reconnect=True` | Register with the drone again when it has dropped this client, see [When the link drops](#when-the-link-drops). |
| `allow_actuation_without_control=True` | Send motion input also while this client is not in control, see [Observers](#observers). |
| `auto_connect=False` | Construct the object without connecting; call `connect()` later. |

`connect_as_observer`, notification logging and the other connection options must be passed to `connect()` itself when using `auto_connect=False`; they are not saved for a later call.

### Using the Blueye app alongside a script

The Blueye app initially joins as an observer. When the pilot starts a dive, it requests control if nobody has it; otherwise it reports the client in control and refuses to start the dive. A plain `Drone()` script can therefore block the pilot even if the app connected first. Use `connect_as_observer=True` for read-only scripts.

An observer connection is not a read-only permission: apart from motion input, which the SDK holds back from a client that is not in control, setters still send commands. The depth callback example deliberately changes a shared telemetry rate to demonstrate the API; omit those changes when another client's rate must be preserved. See [telemetry subscriptions](telemetry-callback.md).

### Inspecting clients and taking control

[`get_connected_clients`][blueye.sdk.drone.Drone.get_connected_clients] and [`get_client_in_control`][blueye.sdk.drone.Drone.get_client_in_control] read the drone's client-list telemetry. Client id `0` means nobody holds control.

```python
with Drone(connect_as_observer=True) as drone:
    for client in drone.get_connected_clients():
        print(client.client_id, client.client_info.name, client.client_info.is_observer)
    print("Client in control:", drone.get_client_in_control())
```

[`take_control()`][blueye.sdk.drone.Drone.take_control] disconnects other clients until this client is in control; it is not a cooperative handover request. Coordinate with the pilot before calling it or connecting with `disconnect_other_clients=True`. An observer is excluded from promotion, so `take_control()` cannot turn an observer into a controller. Called on an observer connection it raises `RuntimeError` before anything is sent; otherwise it would disconnect the other clients and leave the drone with nobody in control. Disconnect and reconnect as a non-observer if control is needed.

## The watchdog

The drone expects a watchdog message from every connected client. The SDK sends one every second from a background thread for as long as the connection is open. The drone keeps two timers on these messages: a 3 second safety timer for the client in control, described below, and a client list that drops a client after about 4 seconds of silence.

The thread is a daemon thread, so it stops when the Python interpreter exits. A script that ends right after starting something on the drone, a mission for example, has stopped petting the watchdog 3 seconds before the drone notices.

## What the drone does when the client in control goes quiet

Only watchdog messages from the client in control count for the drone's safety timer. When they stop for 3 seconds, the drone runs its failsafe once:

- All auto modes are switched off: auto depth, auto heading, auto altitude, station keeping, weather vaning and the mission autopilot.
- The stick input is zeroed, boost and slow included.
- The main lights and a guest-port light are switched off.
- The laser is switched off and laser dot tracking stops.
- The multibeam stops.
- The gripper stops moving.
- Running computer vision models are stopped.
- A running mission is aborted and its state becomes `MISSION_STATE_ABORTED`.

The failsafe also runs 3 seconds after the client in control disconnects, unless another client has taken over control by then.

## Control handover

The first client to connect without `connect_as_observer=True` is in control. When the client in control disconnects, or is dropped from the client list after about 4 seconds of silence, the drone hands control to the client that has been connected the longest among those that did not connect as observers. If there is none, nobody is in control and the drone reports client id 0.

[`Drone.in_control`][blueye.sdk.drone.Drone.in_control] follows this. It is set from the drone's reply when the connection is made, and after that from the client list the drone publishes once a second, so it is at most about a second behind. [`on_control_changed`][blueye.sdk.drone.Drone.on_control_changed] registers a function that is called with the new value whenever it changes:

```python
from blueye.sdk import Drone

def control_changed(in_control: bool):
    print("In control" if in_control else "Not in control")

with Drone() as drone:
    drone.on_control_changed(control_changed)
    print(drone.in_control)
    ...
```

The drone keeps the last motion input it received across a handover. Whenever this client gets control, the SDK therefore zeroes the thruster setpoints before it calls the function, which can then set motion of its own.

The function runs on one of the SDK's threads, most often the one that receives telemetry, so it should return quickly. [`remove_control_changed_callback`][blueye.sdk.drone.Drone.remove_control_changed_callback] takes the id that `on_control_changed` returned.

## When the link drops

A break in the Wi-Fi or tether link stops both directions: no telemetry arrives, and the watchdog messages do not reach the drone. The getters keep returning the last telemetry message that arrived. [`telemetry.get_age`][blueye.sdk.drone.Telemetry.get_age] tells how old that is:

```python
import blueye.protocol

age = drone.telemetry.get_age(blueye.protocol.DepthTel)
if age is None or age > 1:
    print("No fresh depth reading")
```

After 2 seconds without any telemetry the SDK logs a warning through Python's `logging` module, and it logs again when telemetry is back.

What the drone has done by then depends on how long the break was:

- After 3 seconds without a watchdog message from the client in control, the drone runs the failsafe described above.
- After more than 3 whole seconds, which in practice is 4 seconds or more, it drops the client from its list. If that client was in control, control goes to the next client in line.
- When the watchdog messages reach the drone again, it lists the client id once more, now as an observer named "Unknown device". An observer is never given control.

So after a break of 4 seconds or more, a script that was in control is an observer. The drone drops its motion input when nobody else is in control. The SDK sees this in the client list when telemetry is back: `in_control` turns False, the `on_control_changed` functions are called, and a warning is logged.

What happens next is up to [`auto_reconnect`][blueye.sdk.drone.Drone.auto_reconnect]:

- `False`, the default: nothing. The script stays an observer until it calls [`disconnect`][blueye.sdk.drone.Drone.disconnect] and [`connect`][blueye.sdk.drone.Drone.connect].
- `True`: the SDK registers with the drone again, as the Blueye app does. It gets a new `client_id`, and it gets control back when no other client that can hold control is connected. It then zeroes every thruster setpoint and sets the drone's clock, as a new connection does. Lights, auto modes and a mission that the failsafe stopped are not restored, so a script should set them again when `on_control_changed` reports control.

```python
drone = Drone(auto_reconnect=True)
```

A shorter break changes nothing in the client list, and the SDK carries on as before.

## Observers

`Drone(connect_as_observer=True)` keeps a client out of the handover: it is never given control. It does not make the connection read-only on the drone's side. Control messages carry no client id, and the drone acts on them whoever sent them. An observer's watchdog messages do not count for the safety timer either, so an observer cannot keep the failsafe from running when the client in control goes away.

Motion is the exception the SDK makes. The drone drops motion input and auto mode changes while nobody is in control, and acts on them when another client is, so a script without control would steer the drone under the pilot. While [`in_control`][blueye.sdk.drone.Drone.in_control] is False, the thruster setpoint setters, `zero_setpoints` and the auto mode methods of [`Motion`][blueye.sdk.motion.Motion] therefore raise [`NotInControlError`][blueye.sdk.motion.NotInControlError] and send nothing. That covers an observer, a client that connected while another one held control, and a client the drone has dropped:

```python
from blueye.sdk import Drone
from blueye.sdk.motion import NotInControlError

with Drone() as drone:
    try:
        drone.motion.set_surge(0.3)
    except NotInControlError:
        print("Client", drone.get_client_in_control(), "is in control")
```

A script that is meant to move the drone while another client holds control connects with `Drone(allow_actuation_without_control=True)`, which sends motion input as before.

Lights, camera tilt, recording, missions and the guest port peripherals are not held back. A script can run a gripper or a light as an observer while the pilot flies with the app.

## Requests and their timeout

Telemetry arrives on its own, and thruster, light and other control messages are sent without an answer. The rest is a request the drone answers: connecting, camera parameters, the overlay, missions, telemetry rates and the drone clock. A request waits up to [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds, 2 by default, and then raises `blueye.protocol.exceptions.ResponseTimeout`:

```python
import blueye.protocol
from blueye.sdk import Drone

drone = Drone(request_timeout=5)
try:
    drone.camera.set_bitrate(4_000_000)
except blueye.protocol.exceptions.ResponseTimeout:
    print("The drone did not answer in time")
```

The drone answers one request at a time across all of its clients, and some answers wait up to 5 seconds on another service in the drone, so raise the timeout for a drone that shares its attention with the Blueye app or other scripts. `drone.request_timeout` can also be changed while connected.

A timeout does not say whether the drone acted on the request. The request may not have reached the drone, or the answer may have been lost on the way back, so read the value back before sending a change again. The connection recovers by itself: the next request goes out on a new socket, and a late answer to the old one is dropped.

When the drone cannot handle a request it answers with an empty error reply, and the SDK raises [`RequestFailed`][blueye.sdk.connection.RequestFailed]. A drone answers this way to a request that its Blunux version does not know.

## Ending the connection

Call [`disconnect`][blueye.sdk.drone.Drone.disconnect] when the script is done. The drone removes the client at once and hands control over without waiting for the 3 second timeout. Scripts that start a mission should stay connected until the mission has ended, see [Mission planning](mission-planning.md#loading-and-running-the-mission).
