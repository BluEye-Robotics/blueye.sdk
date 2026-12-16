"""The drone's position estimate and the commands that steer it.

The drone runs a position observer that fuses whatever navigation sensors it carries: a DVL,
the Blueye GNSS receiver, a Water Linked UGPS, a Cerulean Tracker 650 and NMEA fixes sent to it
over UDP. This module reads the estimate and the sensors' status, and wraps the commands the
Blueye app offers for it: resetting the position and the odometer, choosing the heading the
dead reckoning uses, and telling the drone which way a Ping sonar points.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Optional, Tuple

import blueye.protocol as bp

if TYPE_CHECKING:
    from .drone import Drone


class Positioning:
    """Read the drone's position estimate and reset or configure it.

    Available as [`Drone.positioning`][blueye.sdk.drone.Drone.positioning]. The getters return
    the protocol messages as the drone sent them, and `None` until the drone has sent one. A
    drone without any navigation sensor may never send some of them.
    """

    def __init__(self, parent_drone: "Drone"):
        """Initialize the Positioning class.

        Args:
            parent_drone (Drone): The parent drone instance.
        """
        self._parent_drone = parent_drone

    def get_position(self) -> Optional[bp.PositionEstimate]:
        """Get the latest position estimate.

        The estimate carries the position as `northing` and `easting` in metres from the point
        where it was last reset, and as `global_position` in decimal degrees. It also carries
        the `heading` in radians, the `odometer` in metres, the `accuracy` radius in metres,
        the velocities, and one `navigation_sensors` entry per sensor the drone sees. `is_valid`
        says whether the position can be trusted, and a position read while it is false is not
        one to navigate by. The drone publishes the estimate twice a second.

        Returns:
            The position estimate, or None if the drone has not reported one.
        """
        position_tel = self._parent_drone.telemetry.get(bp.PositionEstimateTel)
        if position_tel is None:
            return None
        return position_tel.position_estimate

    def get_gnss_status(self) -> Optional[bp.GnssStatus]:
        """Get the status of the Blueye GNSS receiver on a guest port.

        The status carries the fix (`is_valid`, `fix_quality`, `fix_mode`), the reported
        `global_position` with its standard deviations, the satellites in use and in view, and
        the state of the receiver's driver. The drone publishes it when the receiver reports.
        Drones without the receiver do not publish it, and neither do drones running Blunux
        older than 5.2.

        Returns:
            The GNSS status, or None if the drone has not reported one.
        """
        gnss_tel = self._parent_drone.telemetry.get(bp.GnssStatusTel)
        if gnss_tel is None:
            return None
        return gnss_tel.gnss_status

    def get_magnetic_declination(self) -> Optional[bp.MagneticDeclination]:
        """Get the magnetic declination the drone applies to its compass heading.

        The drone looks the declination up for a location and adds it to the yaw it reports, so
        that the heading is relative to true north. `declination` is the angle in degrees,
        `location` the coordinate it was looked up for, and `location_source` where that
        coordinate came from. While the source is `LOCATION_SOURCE_UNSPECIFIED` the drone has
        no location to look a declination up for. The drone publishes the message every five
        seconds.

        Returns:
            The magnetic declination, or None if the drone has not reported one.
        """
        declination_tel = self._parent_drone.telemetry.get(bp.MagneticDeclinationTel)
        if declination_tel is None:
            return None
        return declination_tel.magnetic_declination

    def get_forward_distance(self) -> Optional[float]:
        """Get the distance to whatever is in front of the drone.

        Measured by a Ping sonar that is mounted pointing forwards, which the drone has to be
        told with [`set_pinger_direction`][blueye.sdk.positioning.Positioning.set_pinger_direction].

        Returns:
            The distance in metres, or None while the drone has no valid reading.
        """
        distance_tel = self._parent_drone.telemetry.get(bp.ForwardDistanceTel)
        if distance_tel is None or not distance_tel.forward_distance.is_valid:
            return None
        return distance_tel.forward_distance.value

    def reset_position(
        self,
        heading_source: bp.HeadingSource = bp.HeadingSource.HEADING_SOURCE_DRONE_COMPASS,
        manual_heading: Optional[float] = None,
        coordinate_source: Optional[bp.ResetCoordinateSource] = None,
        coordinate: Optional[Tuple[float, float]] = None,
        heading_mode: Optional[bp.HeadingMode] = None,
    ):
        """Reset the position estimate.

        The reset puts the origin of `northing` and `easting` where the drone is now, gives
        that point a global coordinate and restarts the dead reckoning from the chosen heading.
        A DVL only measures movement, so a drone that navigates on one knows where it is on the
        map only through the coordinate of its last reset. The odometer has its own reset,
        [`reset_odometer`][blueye.sdk.positioning.Positioning.reset_odometer].

        The coordinate comes from one of three places:

        - `RESET_COORDINATE_SOURCE_MANUAL`: the `coordinate` argument. From Blunux 4.3 the
          drone then leaves the Blueye GNSS out of the estimate until the next reset from
          another source.
        - `RESET_COORDINATE_SOURCE_BLUEYE_GNSS`: the last fix of the drone's own GNSS receiver.
        - `RESET_COORDINATE_SOURCE_DEVICE_GPS`: the pilot position, which the Blueye app sends
          from the phone or tablet. The drone also falls back to it when the GNSS receiver has
          had no fix. If no client has sent a pilot position the drone keeps the coordinate it
          had.

        Every reset also sets the heading mode, see
        [`set_heading_mode`][blueye.sdk.positioning.Positioning.set_heading_mode]. A reset that
        leaves `heading_mode` out puts the drone back on gyro heading.

        Args:
            heading_source (bp.HeadingSource): Where the heading at the reset comes from: the
                drone's compass, or `manual_heading`.
            manual_heading (float, optional): The drone's heading in degrees from north, 0 to
                360. Used with `HEADING_SOURCE_MANUAL_INPUT`, where the compass cannot be
                trusted.
            coordinate_source (bp.ResetCoordinateSource, optional): Where the coordinate of
                the reset point comes from. Left out, it is manual when `coordinate` is given
                and the pilot position otherwise.
            coordinate (Tuple[float, float], optional): Latitude and longitude of the reset
                point in decimal degrees.
            heading_mode (bp.HeadingMode, optional): The heading the dead reckoning uses after
                the reset. Requires Blunux 4.3 or newer.

        Raises:
            ValueError: If the heading or the coordinate does not go with its source, or is out
                of range.
            RuntimeError: If `heading_mode` is given and the connected drone is running a
                Blunux version older than 4.3.
        """
        manual_input = bp.HeadingSource.HEADING_SOURCE_MANUAL_INPUT
        if heading_source not in (bp.HeadingSource.HEADING_SOURCE_DRONE_COMPASS, manual_input):
            raise ValueError("The heading source must be the drone compass or manual input")
        if heading_source == manual_input:
            if manual_heading is None:
                raise ValueError("HEADING_SOURCE_MANUAL_INPUT needs a manual_heading")
            if not 0 <= manual_heading <= 360:
                raise ValueError(
                    f"The manual heading must be between 0 and 360 degrees, got {manual_heading}"
                )
        elif manual_heading is not None:
            raise ValueError("A manual_heading is only used with HEADING_SOURCE_MANUAL_INPUT")

        manual = bp.ResetCoordinateSource.RESET_COORDINATE_SOURCE_MANUAL
        if coordinate_source is None:
            coordinate_source = (
                bp.ResetCoordinateSource.RESET_COORDINATE_SOURCE_DEVICE_GPS
                if coordinate is None
                else manual
            )
        if coordinate_source == manual:
            if coordinate is None:
                raise ValueError("RESET_COORDINATE_SOURCE_MANUAL needs a coordinate")
            latitude, longitude = coordinate
            if not (math.isfinite(latitude) and -90 <= latitude <= 90):
                raise ValueError(f"The latitude must be between -90 and 90, got {latitude}")
            if not (math.isfinite(longitude) and -180 <= longitude <= 180):
                raise ValueError(f"The longitude must be between -180 and 180, got {longitude}")
        elif coordinate is not None:
            raise ValueError("A coordinate is only used with RESET_COORDINATE_SOURCE_MANUAL")

        settings = bp.ResetPositionSettings(
            heading_source_during_reset=heading_source,
            reset_coordinate_source=coordinate_source,
        )
        if manual_heading is not None:
            settings.manual_heading = manual_heading
        if coordinate is not None:
            settings.reset_coordinate = bp.LatLongPosition(latitude=latitude, longitude=longitude)
        if heading_mode is not None:
            settings.heading_mode = self._checked_heading_mode(heading_mode)
        self._parent_drone._ctrl_client.reset_position(settings)

    def reset_odometer(self):
        """Set the odometer back to zero.

        The odometer is the distance the drone has travelled, `odometer` in
        [`get_position`][blueye.sdk.positioning.Positioning.get_position].
        """
        self._parent_drone._ctrl_client.reset_odometer()

    def _checked_heading_mode(self, heading_mode: bp.HeadingMode) -> bp.HeadingMode:
        """The heading mode, if this drone takes one and it names a mode."""
        if heading_mode not in (
            bp.HeadingMode.HEADING_MODE_MAGNETIC_COMPASS,
            bp.HeadingMode.HEADING_MODE_GYRO_ONLY,
        ):
            raise ValueError("The heading mode must be magnetic compass or gyro only")
        self._parent_drone._verify_required_blunux_version("4.3")
        return heading_mode

    def set_heading_mode(self, heading_mode: bp.HeadingMode):
        """Choose the heading the position estimate dead reckons with.

        With a DVL the drone works out where it is from the velocity over the seabed and its
        heading. `HEADING_MODE_GYRO_ONLY` takes that heading from a gyro, which does not care
        about steel structures but drifts slowly. `HEADING_MODE_MAGNETIC_COMPASS` takes it from
        the magnetic compass, which does not drift but is disturbed near steel. The drone starts
        in gyro mode and does not report the mode it is in.

        Args:
            heading_mode (bp.HeadingMode): Magnetic compass or gyro only.

        Raises:
            ValueError: If the heading mode is not one of the two.
            RuntimeError: If the connected drone is running a Blunux version older than 4.3.
        """
        self._parent_drone._req_rep_client.set_heading_mode(
            self._checked_heading_mode(heading_mode)
        )

    def calibrate_dvl_gyro(self):
        """Ask the DVL to calibrate its gyro.

        Only the Water Linked DVLs (A50, A50-600 and A100) have this calibration; with another
        DVL, or none, the command does nothing. Keep the drone still while it runs. The drone
        does not report the result.
        """
        self._parent_drone._ctrl_client.calibrate_dvl_gyro()

    def set_pinger_direction(self, direction: bp.PingerConfiguration.MountingDirection):
        """Tell the drone which way the Ping sonar is mounted.

        A Ping sonar pointing downwards measures the altitude, see
        [`Drone.get_altitude`][blueye.sdk.drone.Drone.get_altitude]. Pointing forwards it
        measures the distance to what is in front of the drone, see
        [`get_forward_distance`][blueye.sdk.positioning.Positioning.get_forward_distance]. The
        drone cannot tell the two apart and assumes downwards until it is told. The setting
        lasts until the drone reboots or a client sends another one.

        Args:
            direction (bp.PingerConfiguration.MountingDirection): `MOUNTING_DIRECTION_FORWARDS`
                or `MOUNTING_DIRECTION_DOWNWARDS`.

        Raises:
            ValueError: If the direction is not one of the two.
        """
        directions = bp.PingerConfiguration.MountingDirection
        if direction not in (
            directions.MOUNTING_DIRECTION_FORWARDS,
            directions.MOUNTING_DIRECTION_DOWNWARDS,
        ):
            raise ValueError("The mounting direction must be forwards or downwards")
        self._parent_drone._ctrl_client.set_pinger_direction(direction)
