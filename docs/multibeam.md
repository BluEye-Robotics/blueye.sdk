# Multibeam sonar

A multibeam sonar on a guest port shows up as `drone.multibeam`, a [`Multibeam`][blueye.sdk.guestport.Multibeam] object. It is `None` when the drone has not discovered one, see [Peripherals](peripherals.md#discovery).

| Sonar | Low frequency range | High frequency range | Beams |
| --- | --- | --- | --- |
| Blueprint Subsea Oculus M750d | 0.1 to 120 m | 0.1 to 40 m | 256 or 512 |
| Blueprint Subsea Oculus M1200d | 0.1 to 40 m | 0.1 to 10 m | 256 or 512 |
| Blueprint Subsea Oculus M3000d | 0.1 to 30 m | 0.1 to 5 m | 256 or 512 |
| Blueprint Subsea Oculus C550d | 0.2 to 100 m | 0.2 to 30 m | 256 |
| Blueprint Subsea Oculus M370s | 0.2 to 200 m | One frequency | 256 |
| Tritech Gemini 720im | 0.2 to 50 m | One frequency | 128 |
| Tritech Gemini 720ik | 0.1 to 120 m | One frequency | 512 |
| Tritech Gemini Micron | 1 to 50 m | One frequency | 128 |

These are the limits the Blueye app holds its sonar settings to. The connected model's limits are in [`drone.multibeam.limits`][blueye.sdk.guestport.MultibeamLimits], and the table for every model is [`MULTIBEAM_LIMITS`][blueye.sdk.guestport.MULTIBEAM_LIMITS].

## Starting and stopping

The sonar does not ping until it is activated. [`activate`][blueye.sdk.guestport.Multibeam.activate] starts it and [`deactivate`][blueye.sdk.guestport.Multibeam.deactivate] stops it:

```python
from blueye.sdk import Drone

drone = Drone()
if drone.multibeam is None:
    raise SystemExit("No multibeam sonar on this drone")

drone.multibeam.activate()
...
drone.multibeam.deactivate()
```

Without an argument the sonar starts with the configuration the drone last reported, or with [`get_default_config`][blueye.sdk.guestport.Multibeam.get_default_config] when it has not reported one. The default is what the Blueye app starts with: low frequency, 3 m range, normal ping rate, no gain and salt water. To start with something else, change the default and pass it. The Tritech sonars take the range, the ping rate and the beam count from the configuration and leave the rest to the sonar.

```python
config = drone.multibeam.get_default_config()
config.range_ = 15
config.gain = 0.4
drone.multibeam.activate(config)
```

`activate` on a sonar that is already running leaves it running. The drone takes the configuration of an activation only when it starts the sonar, so `activate` also sends it as a change, and a running sonar gets it that way.

The drone also stops the sonar by itself when the client in control goes quiet, see [Connecting to the drone](connecting.md#what-the-drone-does-when-the-client-in-control-goes-quiet).

[`is_enabled`][blueye.sdk.guestport.Multibeam.is_enabled] tells whether the sonar is running, which it is a moment after `activate`, once the sonar has answered the drone. It reads `MultibeamDiscoveryTel`, which [`get_discovery`][blueye.sdk.guestport.Multibeam.get_discovery] returns in full: the sonar's IP address, serial number and firmware version, and its error flags. `connected_to_another_client` is set while another computer on the network has taken the sonar, and `connected_ip` then names that computer. `device_overheating` is set while the sonar reports that it is too warm, and `out_of_water` while a Tritech sonar reports that it is out of the water.

## Configuration

[`set_config`][blueye.sdk.guestport.Multibeam.set_config] changes the fields it is given and keeps the rest:

```python
import blueye.protocol as bp

drone.multibeam.set_config(range_=20, gain=0.5)
drone.multibeam.set_config(
    frequency_mode=bp.MultibeamFrequencyMode.MULTIBEAM_FREQUENCY_MODE_HIGH_FREQUENCY
)
```

| Field | Value |
| --- | --- |
| `range_` | Range in metres. `range` works as a keyword too. |
| `frequency_mode` | Blueprint Subsea sonars with two frequencies. `MULTIBEAM_FREQUENCY_MODE_LOW_FREQUENCY` for the wide beam, `MULTIBEAM_FREQUENCY_MODE_HIGH_FREQUENCY` for the narrow one with more detail, or `MULTIBEAM_FREQUENCY_MODE_AUTO` on sonars that switch by themselves. |
| `gain` | 0 to 1. |
| `gain_assist` | Gain assist on or off. Blueprint Subsea sonars only. |
| `gain_boost` | Blueprint Subsea sonars only. |
| `gamma_correction` | 0 to 1. Blueprint Subsea sonars only. |
| `ping_rate` | The highest ping rate, a `MultibeamConfig.PingRate`: `PING_RATE_LOWEST` is 2 Hz, `PING_RATE_LOW` 5 Hz, `PING_RATE_NORMAL` 10 Hz, `PING_RATE_HIGH` 15 Hz and `PING_RATE_HIGHEST` 40 Hz. `PING_RATE_STANDBY` stops the pings and leaves the sonar on; a Tritech sonar pings at 10 Hz instead. |
| `maximum_number_of_beams` | A `MultibeamConfig.MaximumNumberOfBeams`. Fewer beams take less bandwidth. |
| `salinity` | Blueprint Subsea sonars only. Parts per thousand, 0 in fresh water. The Blueye app sends 37.5 for salt water and 18.8 for brackish water. |
| `bandwidth_limit` | Network bandwidth limit in Mbit/s, 0 to 255, where 0 and 255 leave it to the speed of the link. Blueprint Subsea sonars only. |

A value outside what the connected sonar accepts is held to the nearest value it does accept, and `set_config` returns the configuration it sent, so the result can be read from there:

```python
config = drone.multibeam.set_config(range_=500)
print(config.range_)  # 120.0 on an Oculus M750d in low frequency mode
```

The range limits follow the frequency mode, so switching an M750d at 100 m to high frequency also shortens the range to 40 m. High frequency on a sonar with one frequency becomes low frequency. The SDK logs each value it changed at `INFO` level.

[`get_config`][blueye.sdk.guestport.Multibeam.get_config] returns the configuration the sonar reports. The sonar reports it after a change has taken effect, so a `get_config` right after `set_config` can still return the old one. `set_config` itself builds on what it sent in the last two seconds, so several calls in a row add up.

The sonar has one configuration for every client, so a change from a script also applies to what the Blueye app shows, and a change in the app to what a script receives.

## Tilting the sonar

The tilt servo the sonar sits on is its own peripheral, `drone.skid_servo`:

```python
drone.skid_servo.set_angle(-15)
```

See [Servo](peripherals.md#servo) for the range of each servo.

## Ping data

Each ping the sonar sends is a `MultibeamPingTel` message. [`add_ping_callback`][blueye.sdk.guestport.Multibeam.add_ping_callback] calls a function with every ping, and [`get_ping`][blueye.sdk.guestport.Multibeam.get_ping] returns the latest one:

```python
import time

import blueye.protocol as bp
import numpy as np


def on_ping(msg_type: str, msg: bp.MultibeamPingTel):
    ping = msg.ping
    rows = np.frombuffer(ping.ping_data, dtype=np.uint8).reshape(ping.number_of_ranges, ping.step)
    echoes = rows[:, : ping.number_of_beams]
    print(f"{ping.range_:.1f} m, strongest echo {echoes.max()}")


drone.multibeam.activate()
callback_id = drone.multibeam.add_ping_callback(on_ping)
time.sleep(10)
drone.multibeam.remove_ping_callback(callback_id)
drone.multibeam.deactivate()
```

`ping_data` holds `number_of_ranges` rows of `step` bytes, the nearest range first. Each row has one echo intensity, 0 to 255, for each of the `number_of_beams` beams, and `bearings` gives the angle of each beam in degrees. `range_` is the range the ping covers in metres. The ping also carries the sonar's frequency and the speed of sound it used. `gain` in a ping is in percent, 0 to 100, while the configuration takes 0 to 1.

The pings come on their own port, 5558, and the SDK receives them on a thread of its own. A ping is a few hundred kilobytes and the sonar sends up to 40 a second, so keep the callback short. While it is busy the SDK keeps two pings waiting and the rest are dropped. See [Subscribing to a telemetry message](telemetry-callback.md#sonar-pings).

To get the pings without the SDK, subscribe a ZeroMQ `SUB` socket to `tcp://192.168.1.101:5558`. Each message has two frames: the type name, `blueye.protocol.MultibeamPingTel`, and the serialized message.

## Sonar image

The X3 Ultra and X7 render the sonar image and stream it as video, see [Live video streams](video/streams.md#multibeam-sonar-stream). From Blunux 5.2 [`set_color_filter`][blueye.sdk.guestport.Multibeam.set_color_filter] sets the palette of that image. A palette is 768 bytes: a red, a green and a blue byte for each of the 256 echo intensities, weakest echo first.

```python
# Black through red to yellow
palette = bytearray()
for intensity in range(256):
    palette += bytes([min(2 * intensity, 255), max(2 * intensity - 255, 0), 0])
drone.multibeam.set_color_filter(palette)
```

The drone keeps the palette until it restarts, and [`get_color_filter`][blueye.sdk.guestport.Multibeam.get_color_filter] returns `None` while none is set and the image is greyscale. Once a palette is set it cannot be removed, since the drone ignores an empty one. To go back to greyscale, set a palette where the three bytes of each intensity are equal: `bytes(v for i in range(256) for v in (i, i, i))`. The palette changes the video stream only. Ping data and recordings hold the echo intensities as the sonar sent them.

## Recording

[`is_recording`][blueye.sdk.guestport.Multibeam.is_recording] tells whether the drone is recording the sonar. The drone has one record command for the main camera, the guest port camera and the multibeam, and the SDK's camera methods fill in the multibeam's current state when they start or stop a camera, so a sonar recording started from the Blueye app keeps running. The state they fill in is the last one the drone reported, twice a second by default, so a sonar recording that started after that report can still be stopped by a camera command. See [Recording video and taking pictures](video/recording-and-stills.md).

A recording is a `.mbez` file with the pings in it. The log index lists the recordings of each dive, see [Reading multibeam recordings](logs/multibeam-recordings.md).

The drone records the sonar only while it is running and while the multibeam switch in its storage settings is on. On the X3 Ultra and X7 a sonar recording also raises the log rate of six telemetry messages, see [Subscribing to a telemetry message](telemetry-callback.md#adjusting-the-logging-frequency-of-a-telemetry-message).
