# Positioning

A drone with a navigation sensor estimates where it is. The estimate combines whatever the drone carries: a DVL (Water Linked A50, A50-600 or A100, Nortek Nucleus 1000, Cerulean Tracker 650), the Blueye GNSS receiver, a Water Linked UGPS, and NMEA fixes from a topside system sent to it [over UDP](nmea-publisher.md#feeding-an-external-position-to-the-drone). [`drone.positioning`][blueye.sdk.positioning.Positioning] reads the estimate and holds the commands the Blueye app has on its navigation page.

```python
from blueye.sdk import Drone

myDrone = Drone()

position = myDrone.positioning.get_position()
if position is None:
    print("The drone has not reported a position estimate")
elif not position.is_valid:
    print("The drone does not know where it is")
else:
    print(f"{position.northing:.1f} m north and {position.easting:.1f} m east of the reset point")
    print(f"{position.global_position.latitude:.6f}, {position.global_position.longitude:.6f}")
```

## The position estimate

[`get_position`][blueye.sdk.positioning.Positioning.get_position] returns the [`PositionEstimate`][blueye.protocol.types.message_formats.PositionEstimate] message the drone publishes twice a second in `PositionEstimateTel`. Raise the rate with [`set_msg_publish_frequency`][blueye.sdk.drone.Telemetry.set_msg_publish_frequency], or subscribe to the message with a [callback](telemetry-callback.md), if the script needs every update.

| Field | Unit | Meaning |
| --- | --- | --- |
| `is_valid` | | Whether the position can be trusted. A DVL alone makes it valid only after a reset has given the drone a coordinate. A GNSS fix, a UGPS or NMEA input makes it valid by itself. |
| `northing`, `easting` | m | Position north and east of the point where the estimate was last reset. |
| `global_position` | decimal degrees | Latitude and longitude, WGS 84. Both are 0 while the drone has no coordinate to build them on. |
| `heading` | rad | The heading the estimate is built on, counted continuously, so it grows past 2π when the drone keeps turning the same way. It can differ from the yaw in [`get_attitude`][blueye.sdk.drone.Drone.get_attitude], which follows the compass. Use this one together with `northing` and `easting`. |
| `surge_rate`, `sway_rate` | m/s | Velocity forwards and sideways. |
| `yaw_rate` | rad/s | Rate of turn. |
| `speed_over_ground` | m/s | Speed over the seabed. |
| `course_over_ground` | degrees | Direction of travel over the seabed. |
| `ocean_current` | m/s | The estimated current. |
| `odometer` | m | Distance travelled since the odometer was reset. |
| `time_since_reset_sec` | s | Time since the position was reset. |
| `accuracy` | m | Radius the true position is within, at 95 % confidence. |
| `navigation_sensors` | | One [`NavigationSensorStatus`][blueye.protocol.types.message_formats.NavigationSensorStatus] per sensor the drone sees. |

Each entry in `navigation_sensors` names its sensor with a [`NavigationSensorID`][blueye.protocol.types.message_formats.NavigationSensorID] and says whether the sensor is valid at the moment, together with the position that sensor alone reports:

| `NavigationSensorID` | Sensor |
| --- | --- |
| `NAVIGATION_SENSOR_ID_WATERLINKED_DVL_A50` | Water Linked DVL A50 |
| `NAVIGATION_SENSOR_ID_WATERLINKED_DVL_A100` | Water Linked DVL A100 |
| `NAVIGATION_SENSOR_ID_NORTEK_DVL_NUCLEUS` | Nortek Nucleus 1000 |
| `NAVIGATION_SENSOR_ID_CERULEAN_TRACKER_650` | Cerulean Tracker 650 |
| `NAVIGATION_SENSOR_ID_BLUEYE_GNSS` | The Blueye GNSS receiver on the drone |
| `NAVIGATION_SENSOR_ID_WATERLINKED_UGPS_G2` | Water Linked UGPS G2 |
| `NAVIGATION_SENSOR_ID_NMEA` | NMEA fixes from an external positioning system |

```python
for sensor in position.navigation_sensors:
    print(f"{sensor.sensor_id.name}: {'valid' if sensor.is_valid else 'not valid'}")
```

Which sensors the auto modes and the mission instructions accept is listed under [Navigation sensors](peripherals.md#navigation-sensors) and [Sensor requirements](mission-planning.md#sensor-requirements).

## Resetting the position

A DVL measures how the drone moves over the seabed and knows nothing of where on the map that is. The drone adds the movement up from a starting point, and [`reset_position`][blueye.sdk.positioning.Positioning.reset_position] sets that point: `northing` and `easting` start again from 0 where the drone is, the point gets a coordinate, and the track continues from the heading the drone has at that moment.

```python
import blueye.protocol as bp

# The drone is at a known spot on the quay, and its compass can be trusted there
myDrone.positioning.reset_position(coordinate=(63.4414, 10.3482))

# Next to a steel hull the compass is off, so the heading is read from a map instead
myDrone.positioning.reset_position(
    bp.HeadingSource.HEADING_SOURCE_MANUAL_INPUT,
    manual_heading=135,
    coordinate=(63.4414, 10.3482),
)

# At the surface with a fix on the drone's own GNSS receiver
myDrone.positioning.reset_position(
    coordinate_source=bp.ResetCoordinateSource.RESET_COORDINATE_SOURCE_BLUEYE_GNSS
)
```

The whole track is rotated by the heading at the reset, so a wrong heading there puts every later position off to one side. Reset where the compass is undisturbed, or give the heading by hand.

Without a coordinate the reset uses the pilot position, which the Blueye app sends from the phone or tablet. A script that runs without the app has not sent one, so give a coordinate or use the drone's GNSS.

## Heading mode

Between resets the drone dead reckons on a heading, and [`set_heading_mode`][blueye.sdk.positioning.Positioning.set_heading_mode] chooses which. `HEADING_MODE_GYRO_ONLY` is the default: a gyro is not disturbed by steel, and drifts slowly. `HEADING_MODE_MAGNETIC_COMPASS` does not drift and suits open water away from magnetic structures. The heading mode requires Blunux 4.3 or newer.

A position reset sets the heading mode as well, and one without a `heading_mode` argument puts the drone back on the gyro. Pass the mode to `reset_position` to keep the compass:

```python
myDrone.positioning.reset_position(
    coordinate=(63.4414, 10.3482),
    heading_mode=bp.HeadingMode.HEADING_MODE_MAGNETIC_COMPASS,
)
```

On a Water Linked DVL the gyro can be calibrated with [`drone.dvl.calibrate_gyro`][blueye.sdk.guestport.Dvl.calibrate_gyro]. Let the DVL reach its working temperature in the water first, then place the drone on solid ground and keep it still while calibrating. The DVL keeps the calibration, so it is not needed before every dive.

## DVL velocity

The position estimate is the drone's own filtered result. The measurement behind it is on [`drone.dvl`][blueye.sdk.guestport.Dvl], see [DVL](peripherals.md#dvl): the velocity over the seabed, its figure of merit and each beam's distance.

## Odometer

`odometer` in the position estimate is the distance the drone has travelled, and [`reset_odometer`][blueye.sdk.positioning.Positioning.reset_odometer] sets it to zero, for example at the start of a pipe or a transect. [Odometer forwarding](odometer-to-831l.md) shows a script that sends it on to another program.

## GNSS status

On a drone with the Blueye GNSS receiver, [`get_gnss_status`][blueye.sdk.positioning.Positioning.get_gnss_status] returns the receiver's [`GnssStatus`][blueye.protocol.types.message_formats.GnssStatus]: whether it has a fix, the position with its standard deviations, and the satellites it tracks. The receiver only has a fix while the drone is at the surface. Drones running Blunux older than 5.2 do not report the status.

```python
gnss = myDrone.positioning.get_gnss_status()
if gnss is not None and gnss.is_valid:
    print(f"Fix on {gnss.satellites_used} satellites, HDOP {gnss.hdop:.1f}")
```

## Magnetic declination

The drone corrects its compass heading for the magnetic declination where it is, so that yaw is relative to true north. [`get_magnetic_declination`][blueye.sdk.positioning.Positioning.get_magnetic_declination] returns the angle in degrees, the location it was looked up for and where that location came from.

## Ping sonar direction

A Ping sonar measures one distance, and the drone needs to know which way it points. Downwards, the default, it gives the altitude in [`get_altitude`][blueye.sdk.drone.Drone.get_altitude]. Forwards it gives the distance to what is ahead:

```python
forwards = bp.PingerConfiguration.MountingDirection.MOUNTING_DIRECTION_FORWARDS
myDrone.positioning.set_pinger_direction(forwards)

print(myDrone.positioning.get_forward_distance())
```

The drone forgets the direction when it reboots.
