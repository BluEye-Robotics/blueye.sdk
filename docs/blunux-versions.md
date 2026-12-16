# Blunux versions

Blunux is the operating system on the drone. The SDK connects to drones running Blunux 4.2.6 or newer, which is also the oldest version the Blueye app accepts. On an older drone [`connect`][blueye.sdk.drone.Drone.connect] raises `RuntimeError` and names the version it found.

Update the drone from the Blueye app. If the drone has to stay on an older version, blueye.sdk 2.9 connects to Blunux 3.2 and newer:

```shell
pip install "blueye.sdk<2.10"
```

## Checking the version

[`Drone`][blueye.sdk.drone.Drone] stores the version the drone reported when the script connected:

```python
from blueye.sdk import Drone

with Drone(connect_as_observer=True) as drone:
    print(drone.software_version)        # 5.1.17-walnascar-master
    print(drone.software_version_short)  # 5.1.17
```

## Features that need a newer version

Some features need a Blunux version newer than the minimum. Most of them raise `RuntimeError` on an older drone, and the last column says what the others do.

| Feature | Blunux | Models | On an older version |
| --- | --- | --- | --- |
| [Heading mode](positioning.md#heading-mode) of the position estimate: [`set_heading_mode`][blueye.sdk.positioning.Positioning.set_heading_mode] and the `heading_mode` argument of [`reset_position`][blueye.sdk.positioning.Positioning.reset_position] | 4.3 | All | `RuntimeError` |
| Separate [stream and recording resolutions](video/recording-and-stills.md) | 4.4.1 | X3 Ultra and X7 | The two share one resolution, and either setter changes both |
| [`set_recording_bitrate`][blueye.sdk.camera.Camera.set_recording_bitrate] and [`set_recording_codec`][blueye.sdk.camera.Camera.set_recording_codec] | 5.0.0 | All, H.265 on the X3 Ultra and X7 only | `RuntimeError` |
| [Image settings](configuration.md) of the 4K camera: brightness, contrast, saturation, gamma, sharpness, backlight compensation, denoise and eHDR | 5.0.0 | X3 Ultra and X7 | `RuntimeError` |
| [`set_turbidity_filter`][blueye.sdk.camera.Camera.set_turbidity_filter], [`set_color_correction`][blueye.sdk.camera.Camera.set_color_correction] and [`set_pan_tilt_zoom`][blueye.sdk.camera.Camera.set_pan_tilt_zoom] | 5.0.0 | X3 Ultra and X7 | `RuntimeError` |
| [`set_mtu_size`][blueye.sdk.camera.Camera.set_mtu_size] | 5.1.0 | All | `RuntimeError` |
| [`set_msg_log_frequency`][blueye.sdk.drone.Telemetry.set_msg_log_frequency] | 5.1.0 | All | `RuntimeError` |
| `GPGGA` and `GNGLL` sentences as [NMEA position input](nmea-publisher.md) | 5.1 | All | The drone ignores the sentences |
| [IMU error flags](drone-info.md) in [`get_error_flags`][blueye.sdk.drone.Drone.get_error_flags] | 5.2 | All | The flags are left out |
| [`has_attitude`][blueye.sdk.drone.Drone.has_attitude] | 5.2 | All | `RuntimeError` |
| [`get_gnss_status`][blueye.sdk.positioning.Positioning.get_gnss_status] | 5.2 | Drones with the Blueye GNSS receiver | Returns `None` |

The same camera settings passed to [`configure`][blueye.sdk.camera.Camera.configure] raise at the assignment, before anything is sent to the drone.

The X3 has one resolution for the stream and the recording on every version. From Blunux 4.4.1 it applies the lower of the two values it is sent, so one setter is enough to lower the resolution and raising it takes both.
