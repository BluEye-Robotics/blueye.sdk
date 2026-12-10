from __future__ import annotations

import logging
import re
import urllib.parse
import warnings
from typing import TYPE_CHECKING, Optional, Tuple, Union

import blueye.protocol
import requests
from packaging import version

from .utils import deprecated_property, describe_enum

# Necessary to avoid cyclic imports
if TYPE_CHECKING:
    from .drone import Drone


logger = logging.getLogger(__name__)

# Frame size the drone's video pipeline produces for each resolution. 480p is 4:3, the rest are
# 16:9, matching resolution_to_width() in the drone's gst_rtsp_record service.
_RESOLUTION_TO_SIZE = {
    blueye.protocol.Resolution.RESOLUTION_VGA_480P: (640, 480),
    blueye.protocol.Resolution.RESOLUTION_HD_720P: (1280, 720),
    blueye.protocol.Resolution.RESOLUTION_FULLHD_1080P: (1920, 1080),
    blueye.protocol.Resolution.RESOLUTION_QHD_2K: (2560, 1440),
    blueye.protocol.Resolution.RESOLUTION_UHD_4K: (3840, 2160),
}
_RESOLUTION_TO_HEIGHT = {res: height for res, (_, height) in _RESOLUTION_TO_SIZE.items()}
_HEIGHT_TO_RESOLUTION = {height: res for res, height in _RESOLUTION_TO_HEIGHT.items()}

_FRAMERATE_TO_FPS = {
    blueye.protocol.Framerate.FRAMERATE_FPS_25: 25,
    blueye.protocol.Framerate.FRAMERATE_FPS_30: 30,
    blueye.protocol.Framerate.FRAMERATE_FPS_60: 60,
}
_FPS_TO_FRAMERATE = {fps: framerate for framerate, fps in _FRAMERATE_TO_FPS.items()}


def scale_calibration(
    calibration: blueye.protocol.CameraCalibration, width: int, height: int
) -> blueye.protocol.CameraCalibration:
    """Scale a camera calibration to another image resolution.

    The focal lengths and principal point are expressed in pixels at the resolution the
    calibration was computed at, so they have to be scaled before they can be used on an image
    of a different size. `fx` and `cx` scale with the width ratio, `fy` and `cy` with the height
    ratio, and the distortion coefficients are resolution independent.

    Args:
        calibration (blueye.protocol.CameraCalibration): The calibration to scale.
        width (int): The width in pixels of the image the calibration will be used on.
        height (int): The height in pixels of the image the calibration will be used on.

    Raises:
        ValueError: If the calibration has no resolution, or the target resolution is not
            positive.

    Returns:
        A new calibration with `image_width` and `image_height` set to the target resolution.
    """
    if calibration.image_width <= 0 or calibration.image_height <= 0:
        raise ValueError("The calibration does not have a resolution and cannot be scaled")
    if width <= 0 or height <= 0:
        raise ValueError(f"{width}x{height} is not a valid resolution")
    width_ratio = width / calibration.image_width
    height_ratio = height / calibration.image_height
    return blueye.protocol.CameraCalibration(
        fx=calibration.fx * width_ratio,
        fy=calibration.fy * height_ratio,
        cx=calibration.cx * width_ratio,
        cy=calibration.cy * height_ratio,
        distortion_coefficients=list(calibration.distortion_coefficients),
        image_width=width,
        image_height=height,
        is_default=calibration.is_default,
    )


class Tilt:
    """Handles the camera tilt functionality for the Blueye drone.

    Every model except the original Pioneer can tilt its camera. The Pro, X1, X3 and X3 Ultra
    tilt from -30 to +30 degrees and the X7 from -90 to +90 degrees. The methods raise
    `RuntimeError` on a drone without `"tilt"` in `Drone.features`.
    """

    def __init__(self, parent_drone: Drone):
        """Initialize the Tilt class.

        Args:
            parent_drone (Drone): The parent drone instance.
        """
        self._parent_drone = parent_drone

    def _verify_tilt_in_features(self):
        """Check that the connected drone has the tilt feature.

        Raises:
            RuntimeError: If the connected drone does not support tilting the camera.
        """
        if "tilt" not in self._parent_drone.features:
            raise RuntimeError("The connected drone does not support tilting the camera.")

    def set_velocity(self, velocity: float):
        """Set the speed and direction of the camera tilt.

        The drone keeps the last velocity until it gets a new one, so the tilt runs to its end
        stop unless the velocity is set back to 0.

        Args:
            velocity: Speed and direction of the tilt. 1 is max speed up, -1 is max speed down.

        Raises:
            RuntimeError: If the connected drone does not have the tilt option.
        """
        self._verify_tilt_in_features()
        self._parent_drone._ctrl_client.set_tilt_velocity(velocity)

    def get_angle(self) -> Optional[float]:
        """Return the current angle of the camera tilt.

        Returns:
            The current angle of the camera tilt in degrees, positive up. None if no telemetry
            has been received.

        Raises:
            RuntimeError: If the connected drone does not have the tilt option.
        """
        self._verify_tilt_in_features()
        tilt_angle_tel = self._parent_drone.telemetry.get(blueye.protocol.TiltAngleTel)
        if tilt_angle_tel is not None:
            return tilt_angle_tel.angle.value
        else:
            return None

    angle = deprecated_property("get_angle")

    def is_stabilization_enabled(self) -> Optional[bool]:
        """Get the state of active camera stabilization.

        On the X7 this reports the setting, which the drone does not act on, see
        [`enable_stabilization`][blueye.sdk.camera.Tilt.enable_stabilization].

        Returns:
            The current state of active camera stabilization.

        Raises:
            RuntimeError: If the connected drone does not have the tilt option.
        """
        self._verify_tilt_in_features()
        tilt_stab_tel = self._parent_drone.telemetry.get(blueye.protocol.TiltStabilizationTel)
        if tilt_stab_tel is not None:
            return tilt_stab_tel.state.enabled
        else:
            return None

    def enable_stabilization(self, enabled: bool):
        """Set the state of active camera stabilization.

        Stabilization tilts the camera against the drone's pitch. The X7 accepts and reports the
        setting, but its tilt servo does not compensate.

        Args:
            enabled (bool): True to turn stabilization on, False to turn it off.

        Raises:
            RuntimeError: If the connected drone does not have the tilt option.
        """
        self._verify_tilt_in_features()
        self._parent_drone._ctrl_client.set_tilt_stabilization(enabled)

    stabilization_enabled = deprecated_property("is_stabilization_enabled", "enable_stabilization")


class Overlay:
    """Control the overlay on videos and pictures.

    The drone does not publish the overlay settings as telemetry, so every getter here asks the
    drone and every setter sends the settings to it. Each call waits for the drone's answer, up
    to [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds, and can raise. See
    [Errors and timeouts](../../../errors-and-timeouts.md).
    """

    def __init__(self, parent_drone: Drone):
        """Initialize the Overlay class.

        Args:
            parent_drone (Drone): The parent drone instance.
        """
        self._parent_drone = parent_drone
        self._overlay_parametres = None

    def _update_overlay_parameters(self):
        """Update the overlay parameters from the drone."""
        self._overlay_parametres = self._parent_drone._req_rep_client.get_overlay_parameters()

    def is_temperature_enabled(self) -> bool:
        """Get the state of the temperature overlay.

        Returns:
            The current state of the temperature overlay.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.temperature_enabled

    def enable_temperature(self, enable_temperature: bool):
        """Set the state of the temperature overlay.

        Args:
            enable_temperature (bool): True to enable the temperature overlay, False to disable it.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._overlay_parametres is None:
            self._update_overlay_parameters()
        self._overlay_parametres.temperature_enabled = enable_temperature
        self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    temperature_enabled = deprecated_property("is_temperature_enabled", "enable_temperature")

    def is_depth_enabled(self) -> bool:
        """Get the state of the depth overlay.

        Returns:
            The current state of the depth overlay.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.depth_enabled

    def enable_depth(self, enable_depth: bool):
        """Set the state of the depth overlay.

        Args:
            enable_depth (bool): True to enable the depth overlay, False to disable it.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._overlay_parametres is None:
            self._update_overlay_parameters()
        self._overlay_parametres.depth_enabled = enable_depth
        self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    depth_enabled = deprecated_property("is_depth_enabled", "enable_depth")

    def is_heading_enabled(self) -> bool:
        """Get the state of the heading overlay.

        Returns:
            The current state of the heading overlay.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.heading_enabled

    def enable_heading(self, enable_heading: bool):
        """Set the state of the heading overlay.

        Args:
            enable_heading (bool): True to enable the heading overlay, False to disable it.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._overlay_parametres is None:
            self._update_overlay_parameters()
        self._overlay_parametres.heading_enabled = enable_heading
        self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    heading_enabled = deprecated_property("is_heading_enabled", "enable_heading")

    def is_tilt_enabled(self) -> bool:
        """Get the state of the tilt overlay.

        Returns:
            The current state of the tilt overlay.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.tilt_enabled

    def enable_tilt(self, enable_tilt: bool):
        """Set the state of the tilt overlay.

        Args:
            enable_tilt (bool): True to enable the tilt overlay, False to disable it.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._overlay_parametres is None:
            self._update_overlay_parameters()
        self._overlay_parametres.tilt_enabled = enable_tilt
        self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    tilt_enabled = deprecated_property("is_tilt_enabled", "enable_tilt")

    def is_date_enabled(self) -> bool:
        """Get the state of the date overlay.

        Returns:
            The current state of the date overlay.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._overlay_parametres is None:
            self._update_overlay_parameters()
        return self._overlay_parametres.date_enabled

    def enable_date(self, enable_date: bool):
        """Set the state of the date overlay.

        Args:
            enable_date (bool): True to enable the date overlay, False to disable it.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._overlay_parametres is None:
            self._update_overlay_parameters()
        self._overlay_parametres.date_enabled = enable_date
        self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    date_enabled = deprecated_property("is_date_enabled", "enable_date")

    def get_logo(self) -> blueye.protocol.LogoType:
        """Get the logo overlay selection.

        Returns:
            The current logo type.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.logo_type

    def set_logo(self, logo_type: blueye.protocol.LogoType):
        """Set the logo overlay selection.

        Args:
            logo_type (blueye.protocol.LogoType): The logo type.

        Warns:
            RuntimeWarning: If the logo type is not an instance of blueye.protocol.LogoType.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if not isinstance(logo_type, blueye.protocol.LogoType):
            warnings.warn("Invalid logo type, ignoring", RuntimeWarning)
        else:
            if self._overlay_parametres is None:
                self._update_overlay_parameters()
            self._overlay_parametres.logo_type = logo_type
            self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    logo = deprecated_property("get_logo", "set_logo")

    def get_depth_unit(self) -> blueye.protocol.DepthUnit:
        """Get the depth unit for the overlay.

        Returns:
            The current depth unit.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.depth_unit

    def set_depth_unit(self, unit: blueye.protocol.DepthUnit):
        """Set the depth unit for the overlay.

        Args:
            unit (blueye.protocol.DepthUnit): The depth unit to set.

        Warns:
            RuntimeWarning: If the unit is not an instance of blueye.protocol.DepthUnit.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if not isinstance(unit, blueye.protocol.DepthUnit):
            warnings.warn("Invalid depth unit, ignoring", RuntimeWarning)
        else:
            if self._overlay_parametres is None:
                self._update_overlay_parameters()
            self._overlay_parametres.depth_unit = unit
            self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    depth_unit = deprecated_property("get_depth_unit", "set_depth_unit")

    def get_temperature_unit(self) -> blueye.protocol.TemperatureUnit:
        """Get the temperature unit for the overlay.

        Returns:
            The current temperature unit.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.temperature_unit

    def set_temperature_unit(self, unit: blueye.protocol.TemperatureUnit):
        """Set the temperature unit for the overlay.

        Args:
            unit (blueye.protocol.TemperatureUnit): The temperature unit to set.

        Warns:
            RuntimeWarning: If the unit is not an instance of blueye.protocol.TemperatureUnit.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if not isinstance(unit, blueye.protocol.TemperatureUnit):
            warnings.warn("Invalid temperature unit, ignoring", RuntimeWarning)
        else:
            if self._overlay_parametres is None:
                self._update_overlay_parameters()
            self._overlay_parametres.temperature_unit = unit
            self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    temperature_unit = deprecated_property("get_temperature_unit", "set_temperature_unit")

    def is_cp_probe_enabled(self) -> bool:
        """Get the state of the CP probe overlay.

        Returns:
            The current state of the CP probe overlay.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.cp_probe_enabled

    def enable_cp_probe(self, enable_cp_probe: bool):
        """Set the state of the CP probe overlay.

        Args:
            enable_cp_probe (bool): True to enable the CP probe overlay, False to disable it.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._overlay_parametres is None:
            self._update_overlay_parameters()
        self._overlay_parametres.cp_probe_enabled = enable_cp_probe
        self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    cp_probe_enabled = deprecated_property("is_cp_probe_enabled", "enable_cp_probe")

    def is_distance_enabled(self) -> bool:
        """Get the state of the distance overlay.

        Returns:
            The current state of the distance overlay.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.distance_enabled

    def enable_distance(self, enable_distance: bool):
        """Set the state of the distance overlay.

        Args:
            enable_distance (bool): True to enable the distance overlay, False to disable it.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._overlay_parametres is None:
            self._update_overlay_parameters()
        self._overlay_parametres.distance_enabled = enable_distance
        self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    distance_enabled = deprecated_property("is_distance_enabled", "enable_distance")

    def is_altitude_enabled(self) -> bool:
        """Get the state of the altitude overlay.

        Returns:
            The current state of the altitude overlay.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.altitude_enabled

    def enable_altitude(self, enable_altitude: bool):
        """Set the state of the altitude overlay.

        Args:
            enable_altitude (bool): True to enable the altitude overlay, False to disable it.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._overlay_parametres is None:
            self._update_overlay_parameters()
        self._overlay_parametres.altitude_enabled = enable_altitude
        self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    altitude_enabled = deprecated_property("is_altitude_enabled", "enable_altitude")

    def is_thickness_enabled(self) -> bool:
        """Get the state of the thickness overlay.

        Returns:
            The current state of the thickness overlay.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.thickness_enabled

    def enable_thickness(self, enable_thickness: bool):
        """Set the state of the thickness overlay.

        Args:
            enable_thickness (bool): True to enable the thickness overlay, False to disable it.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._overlay_parametres is None:
            self._update_overlay_parameters()
        self._overlay_parametres.thickness_enabled = enable_thickness
        self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    thickness_enabled = deprecated_property("is_thickness_enabled", "enable_thickness")

    def get_thickness_unit(self) -> blueye.protocol.ThicknessUnit:
        """Get the thickness unit for the overlay.

        Returns:
            The current thickness unit.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.thickness_unit

    def set_thickness_unit(self, unit: blueye.protocol.ThicknessUnit):
        """Set the thickness unit for the overlay.

        Args:
            unit (blueye.protocol.ThicknessUnit): The thickness unit to set.

        Warns:
            RuntimeWarning: If the unit is not an instance of blueye.protocol.ThicknessUnit.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if not isinstance(unit, blueye.protocol.ThicknessUnit):
            warnings.warn("Invalid thickness unit, ignoring", RuntimeWarning)
        else:
            if self._overlay_parametres is None:
                self._update_overlay_parameters()
            self._overlay_parametres.thickness_unit = unit
            self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    thickness_unit = deprecated_property("get_thickness_unit", "set_thickness_unit")

    def is_drone_location_enabled(self) -> bool:
        """Get the state of the drone location overlay.

        Returns:
            The current state of the drone location overlay.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.drone_location_enabled

    def enable_drone_location(self, enable_drone_location: bool):
        """Set the state of the drone location overlay.

        Args:
            enable_drone_location (bool): True to enable the drone location overlay,
                                          False to disable it.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._overlay_parametres is None:
            self._update_overlay_parameters()
        self._overlay_parametres.drone_location_enabled = enable_drone_location
        self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    drone_location_enabled = deprecated_property(
        "is_drone_location_enabled", "enable_drone_location"
    )

    def get_shading(self) -> float:
        """Get the pixel intensity to subtract from text background.

        Returns:
            The current shading intensity.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.shading

    def set_shading(self, intensity: float):
        """Set the pixel intensity to subtract from text background.

        Args:
            intensity (float): The shading intensity to set. Valid range is 0.0 to 1.0.
                               0 is transparent, 1 is black.

        Warns:
            RuntimeWarning: If the shading intensity is not a float between 0.0 and 1.0.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if intensity < 0.0 or intensity > 1.0:
            warnings.warn("Invalid shading intensity, ignoring", RuntimeWarning)
        else:
            if self._overlay_parametres is None:
                self._update_overlay_parameters()
            self._overlay_parametres.shading = intensity
            self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    shading = deprecated_property("get_shading", "set_shading")

    def is_gamma_ray_measurement_enabled(self) -> bool:
        """Get the state of the gamma-ray measurement overlay.

        Returns:
            The current state of the gamma-ray measurement overlay.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.medusa_enabled

    def enable_gamma_ray_measurement(self, enable_gamma_ray_measurement: bool):
        """Set the state of the gamma-ray measurement overlay.

        Args:
            enable_gamma_ray_measurement (bool): True to enable the gamma-ray measurement overlay,
                                                 False to disable it.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._overlay_parametres is None:
            self._update_overlay_parameters()
        self._overlay_parametres.medusa_enabled = enable_gamma_ray_measurement
        self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    gamma_ray_measurement_enabled = deprecated_property(
        "is_gamma_ray_measurement_enabled", "enable_gamma_ray_measurement"
    )

    def get_timezone_offset(self) -> int:
        """Get the timezone offset for the overlay.

        Returns:
            The current timezone offset.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.timezone_offset

    def set_timezone_offset(self, offset: int):
        """Set the timezone offset for the overlay.

        Set to the number of minutes (either positive or negative) the timestamp should be offset.

        Args:
            offset (int): The timezone offset to set.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._overlay_parametres is None:
            self._update_overlay_parameters()
        self._overlay_parametres.timezone_offset = offset
        self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    timezone_offset = deprecated_property("get_timezone_offset", "set_timezone_offset")

    def get_margin_width(self) -> int:
        """Get the margin width for the overlay.

        Returns:
            The current margin width.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.margin_width

    def set_margin_width(self, width: int):
        """Set the margin width for the overlay.

        The amount of pixels to use as margin on the right and left side of the overlay.

        Args:
            width (int): The margin width to set. Needs to be a positive integer.

        Warns:
            RuntimeWarning: If the margin width is not a positive integer.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if width < 0:
            warnings.warn("Invalid margin width, ignoring", RuntimeWarning)
        else:
            if self._overlay_parametres is None:
                self._update_overlay_parameters()
            self._overlay_parametres.margin_width = width
            self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    margin_width = deprecated_property("get_margin_width", "set_margin_width")

    def get_margin_height(self) -> int:
        """Get the margin height for the overlay.

        Returns:
            The current margin height.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.margin_height

    def set_margin_height(self, height: int):
        """Set the margin height for the overlay.

        The amount of pixels to use as margin on the top and bottom side of the overlay.

        Args:
            height (int): The margin height to set. Needs to be a positive integer.

        Warns:
            RuntimeWarning: If the margin height is not a positive integer.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if height < 0:
            warnings.warn("Invalid margin height, ignoring", RuntimeWarning)
        else:
            if self._overlay_parametres is None:
                self._update_overlay_parameters()
            self._overlay_parametres.margin_height = height
            self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    margin_height = deprecated_property("get_margin_height", "set_margin_height")

    def get_font_size(self) -> blueye.protocol.FontSize:
        """Get the font size for the overlay.

        Returns:
            The current font size.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.font_size

    def set_font_size(self, size: blueye.protocol.FontSize):
        """Set the font size for the overlay.

        Needs to be an instance of the `blueye.protocol.FontSize` enum.

        Args:
            size (blueye.protocol.FontSize): The font size to set.

        Warns:
            RuntimeWarning: If the font size is not an instance of blueye.protocol.FontSize.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if not isinstance(size, blueye.protocol.FontSize):
            warnings.warn("Invalid font size, ignoring", RuntimeWarning)
        else:
            if self._overlay_parametres is None:
                self._update_overlay_parameters()
            self._overlay_parametres.font_size = size
            self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    font_size = deprecated_property("get_font_size", "set_font_size")

    def get_title(self) -> str:
        """Get the title for the overlay.

        Returns:
            The current title.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.title

    def set_title(self, input_title: str):
        """Set the title for the overlay.

        The title needs to be a string of only ASCII characters with a maximum length of 63
        characters.

        Set to an empty string to disable title.

        Args:
            input_title (str): The title to set. Truncated to 63 characters if longer.

        Warns:
            RuntimeWarning: If the title is too long or contains non-ASCII characters.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        new_title = input_title
        if len(input_title) > 63:
            warnings.warn("Too long title, truncating to 63 characters", RuntimeWarning)
            new_title = new_title[:63]
        try:
            bytes(new_title, "ascii")
        except UnicodeEncodeError:
            warnings.warn("Title can only contain ASCII characters, ignoring", RuntimeWarning)
            return
        if self._overlay_parametres is None:
            self._update_overlay_parameters()
        self._overlay_parametres.title = new_title
        self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    title = deprecated_property("get_title", "set_title")

    def get_subtitle(self) -> str:
        """Get the subtitle for the overlay.

        Returns:
            The current subtitle.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.subtitle

    def set_subtitle(self, input_subtitle: str):
        """Set the subtitle for the overlay.

        The subtitle needs to be a string of only ASCII characters with a maximum length of 63
        characters.

        Set to an empty string to disable the subtitle.

        Args:
            input_subtitle (str): The subtitle to set. Set to an empty string to disable.
                                  Truncated to 63 characters if longer.

        Warns:
            RuntimeWarning: If the subtitle is too long or contains non-ASCII characters.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        new_subtitle = input_subtitle
        if len(input_subtitle) > 63:
            warnings.warn("Too long subtitle, truncating to 63 characters", RuntimeWarning)
            new_subtitle = new_subtitle[:63]
        try:
            bytes(new_subtitle, "ascii")
        except UnicodeEncodeError:
            warnings.warn("Subtitle can only contain ASCII characters, ignoring", RuntimeWarning)
            return
        if self._overlay_parametres is None:
            self._update_overlay_parameters()
        self._overlay_parametres.subtitle = new_subtitle
        self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    subtitle = deprecated_property("get_subtitle", "set_subtitle")

    def get_date_format(self) -> str:
        """Get the format string for the time displayed in the overlay.

        Returns:
            The current date format.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_overlay_parameters()
        return self._overlay_parametres.date_format

    def set_date_format(self, input_format_str: str):
        """Set the format string for the time displayed in the overlay.

        Must be a string containing only ASCII characters, with a max length of 63 characters.

        The format codes are defined by the C89 standard, see
        https://docs.python.org/3/library/datetime.html#strftime-and-strptime-format-codes for an
        overview of the available codes.

        Args:
            input_format_str (str): The date format string to set.

        Warns:
            RuntimeWarning: If the date format is too long or contains non-ASCII characters.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        format_str = input_format_str
        if len(format_str) > 63:
            warnings.warn(
                "Too long date format string, truncating to 63 characters", RuntimeWarning
            )
            format_str = format_str[:63]
        try:
            bytes(format_str, "ascii")
        except UnicodeEncodeError:
            warnings.warn(
                "Date format string can only contain ASCII characters, ignoring", RuntimeWarning
            )
            return
        if self._overlay_parametres is None:
            self._update_overlay_parameters()
        self._overlay_parametres.date_format = format_str
        self._parent_drone._req_rep_client.set_overlay_parameters(self._overlay_parametres)

    date_format = deprecated_property("get_date_format", "set_date_format")

    def upload_logo(self, path_to_logo: str, timeout: float = 1.0):
        """Upload user selectable logo for watermarking videos and pictures.

        Call [`set_logo`][blueye.sdk.camera.Overlay.set_logo] with
        `blueye.protocol.LogoType.LOGO_TYPE_CUSTOM` to show it.

        Allowed filetype: JPG or PNG.
        Max resolution: 2000 px.
        Max file size: 5 MB.

        Args:
            path_to_logo (str): The path to the logo file.
            timeout (float, optional): The timeout for the upload request.

        Raises:
            requests.exceptions.HTTPError: If the file is invalid (status code 400).
            requests.exceptions.ConnectTimeout: If unable to create a connection within the
                                                specified timeout.
        """
        with open(path_to_logo, "rb") as f:
            url = f"http://{self._parent_drone._ip}/asset/logo"
            files = {"image": f}
            response = requests.post(url, files=files, timeout=timeout)
        response.raise_for_status()

    def download_logo(self, output_directory=".", timeout: float = 1.0):
        """Download the original user uploaded logo (PNG or JPG).

        Select the download directory with the output_directory parameter.

        Args:
            output_directory (str): The directory to save the downloaded logo.
            timeout (float): The timeout for the download request.

        Raises:
            requests.exceptions.HTTPError: If no custom logo is uploaded.
            requests.exceptions.ConnectTimeout: If unable to create a connection within the
                                                specified timeout.
        """
        response = requests.get(f"http://{self._parent_drone._ip}/asset/logo", timeout=timeout)
        response.raise_for_status()
        filename = re.findall('filename="(.+)"', response.headers["Content-Disposition"])[0]
        with open(f"{output_directory}/{filename}", "wb") as f:
            f.write(response.content)

    def delete_logo(self, timeout: float = 1.0):
        """Delete the user uploaded logo from the drone.

        Args:
            timeout (float): The timeout for the delete request.

        Raises:
            requests.exceptions.HTTPError: If an error occurs during deletion.
            requests.exceptions.ConnectTimeout: If unable to create a connection within the
                                                specified timeout.
        """
        response = requests.delete(f"http://{self._parent_drone._ip}/asset/logo", timeout=timeout)
        response.raise_for_status()


class Camera:
    """Handles the camera functionality for the Blueye drone.

    The getters and setters of the camera parameters, such as the bitrate, the exposure and the
    resolution, each ask the drone and wait for its answer, up to
    [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds, and can raise. The
    recording state, the filters and pan, tilt and zoom are read from telemetry instead. Their
    getters return at once when the drone has published the message, and ask the drone for it
    when it has not. See [Errors and timeouts](../../../errors-and-timeouts.md).
    """

    class _ParamsBatch:
        """Context manager for batching camera parameter changes.

        Changes are accumulated and sent as a single request on scope exit.

        Parameters take the same names and the same values as the corresponding setters, so
        `params.whitebalance` and `params.framerate = 60` work here just as
        [`set_whitebalance`][blueye.sdk.camera.Camera.set_whitebalance] and
        [`set_framerate`][blueye.sdk.camera.Camera.set_framerate] do, and invalid values are
        rejected the same way. The underlying protobuf field names (`white_balance`,
        `h264_bitrate`, `mjpg_bitrate`) and the `blueye.protocol` enums are accepted too.

        Usage::

            with drone.camera.configure() as params:
                params.recording_codec = bp.RecordingCodec.RECORDING_CODEC_H265
                params.recording_bitrate = 20_000_000
                params.framerate = 30
            # All three fields are sent in one set_camera_parameters call here.
        """

        def __init__(self, camera: Camera, timeout: Optional[float] = None):
            self._camera = camera
            self._timeout = timeout
            self._camera._update_camera_parameters(timeout=timeout)
            self._params = camera._camera_parameters

        # SDK accessor names whose protobuf field is spelled differently. The batch API accepts
        # both, so code written against the setters works, and the protobuf names that shipped
        # in 2.7.0 keep working.
        _FIELD_ALIASES = {
            "whitebalance": "white_balance",
            "bitrate": "h264_bitrate",
            "bitrate_still_picture": "mjpg_bitrate",
        }

        # Fields the setters expose as plain ints, with the tables translating to and from the
        # protocol enum, and the enum type that is accepted as-is.
        _INT_VALUED_FIELDS = {
            "framerate": (_FPS_TO_FRAMERATE, _FRAMERATE_TO_FPS, blueye.protocol.Framerate),
            "resolution": (
                _HEIGHT_TO_RESOLUTION,
                _RESOLUTION_TO_HEIGHT,
                blueye.protocol.Resolution,
            ),
        }

        _DEPRECATED_FIELDS = {
            "resolution": (
                "`resolution` is deprecated and is ignored by drones running Blunux 4.4 or newer, "
                "use stream_resolution or recording_resolution instead"
            ),
        }

        def _resolve(self, name: str) -> str:
            """Translate an SDK accessor name into the protobuf field it reads or writes."""
            field = self._FIELD_ALIASES.get(name, name)
            if field in self._DEPRECATED_FIELDS:
                warnings.warn(self._DEPRECATED_FIELDS[field], DeprecationWarning, stacklevel=3)
            return field

        def _to_enum(self, field: str, value):
            """Map a plain int to its protocol enum, passing enum values through untouched."""
            to_enum, _, enum_type = self._INT_VALUED_FIELDS[field]
            if isinstance(value, enum_type):
                return value
            try:
                return to_enum[value]
            except (KeyError, TypeError):
                valid = ", ".join(str(v) for v in sorted(to_enum))
                raise ValueError(
                    f"{value} is not a valid {field}. Valid values are {valid}"
                ) from None

        def __getattr__(self, name):
            field = self._resolve(name)
            value = getattr(self._params, field)
            if field in self._INT_VALUED_FIELDS:
                _, from_enum, _ = self._INT_VALUED_FIELDS[field]
                try:
                    return from_enum[value]
                except KeyError:
                    raise RuntimeError(
                        f"Drone reported an unsupported {field}: {describe_enum(value)}"
                    ) from None
            return value

        # The table in docs/blunux-versions.md lists these, update it with this dict
        _VERSION_GATED_PARAMS = {
            "recording_bitrate": "5.0.0",
            "recording_codec": "5.0.0",
            "brightness": "5.0.0",
            "contrast": "5.0.0",
            "saturation": "5.0.0",
            "gamma": "5.0.0",
            "sharpness": "5.0.0",
            "backlight_compensation": "5.0.0",
            "denoise": "5.0.0",
            "ehdr_enabled": "5.0.0",
            "ehdr_exposure_min_number": "5.0.0",
            "ehdr_exposure_max_number": "5.0.0",
            "mtu_size": "5.1.0",
        }

        def __setattr__(self, name, value):
            if name.startswith("_"):
                super().__setattr__(name, value)
                return
            field = self._resolve(name)
            if field in self._VERSION_GATED_PARAMS:
                self._camera._parent_drone._verify_required_blunux_version(
                    self._VERSION_GATED_PARAMS[field]
                )
            if field in self._INT_VALUED_FIELDS:
                value = self._to_enum(field, value)
            setattr(self._params, field, value)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            if exc_type is None:
                self._camera._parent_drone._req_rep_client.set_camera_parameters(
                    self._params, timeout=self._timeout
                )
            return False

    def __init__(self, parent_drone: Drone, is_guestport_camera: bool = False):
        """Initialize the Camera class.

        Args:
            parent_drone (Drone): The parent drone instance.
            is_guestport_camera (bool, optional): Whether this is a guestport camera.
        """
        self._parent_drone = parent_drone
        self._is_guestport_camera = is_guestport_camera
        self._camera_type = (
            blueye.protocol.Camera.CAMERA_GUESTPORT
            if is_guestport_camera
            else blueye.protocol.Camera.CAMERA_MAIN
        )
        if not self._is_guestport_camera:
            self.tilt = Tilt(parent_drone)
            self.overlay = Overlay(parent_drone)
        self._camera_parameters = None
        # Pan, tilt and zoom as last sent from this object, filled in for arguments left out of
        # set_pan_tilt_zoom(). The drone reports a change about 0.1 s after the command, so two
        # calls in a row would read the state from before the first one.
        self._last_pan_tilt_zoom: Optional[tuple[float, float, float]] = None

    def _get_record_state(self) -> Optional[blueye.protocol.RecordState]:
        record_state_tel = self._parent_drone.telemetry.get(blueye.protocol.RecordStateTel)
        if record_state_tel is not None:
            return record_state_tel.record_state
        else:
            return None

    def _update_camera_parameters(self, timeout: Optional[float] = None):
        self._camera_parameters = self._parent_drone._req_rep_client.get_camera_parameters(
            camera=self._camera_type, timeout=timeout
        )

    def configure(self, timeout: Optional[float] = None) -> _ParamsBatch:
        """Return a context manager for batching camera parameter changes.

        All attribute assignments on the returned object are accumulated and sent as a single
        ``set_camera_parameters`` request when the ``with`` block exits.  If an exception is
        raised inside the block the changes are discarded.

        Parameters take the same names and values as the corresponding setters; the protobuf
        field names and enums are accepted as well.

        Args:
            timeout (float, optional): Timeout in seconds for each of the two requests, reading
                the parameters and sending them. Left out, the drone's
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] is used. Increase it
                when changing parameters that trigger pipeline restarts (e.g. codec, resolution).

        Raises:
            ValueError: If a value is not valid for the parameter being set.
            RuntimeError: If a parameter requires a newer Blunux version than the drone runs.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within the
                timeout, when the block starts or when it ends.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.

        Usage::

            with drone.camera.configure() as params:
                params.recording_codec = bp.RecordingCodec.RECORDING_CODEC_H265
                params.recording_bitrate = 20_000_000
            # sent here
        """
        return self._ParamsBatch(self, timeout=timeout)

    def is_recording_active(self) -> Optional[bool]:
        """Get the camera recording state.

        Returns:
            True if the camera is currently recording, False if not. Returns None if the SDK
            hasn't received a RecordState telemetry message.
        """
        record_state = self._get_record_state()
        if record_state is None:
            return None
        if self._is_guestport_camera:
            return record_state.guestport_is_recording
        else:
            return record_state.main_is_recording

    def set_recording(self, start_recording: bool):
        """Set the camera recording state.

        Args:
            start_recording (bool): Set to True to start a recording, set to False to stop the
                                    current recording.

        Raises:
            RuntimeError: If a recording is started while the drone's storage settings have
                videos switched off, in which case the drone would not record.
        """
        if start_recording and self._parent_drone._media_is_enabled("videos") is False:
            raise RuntimeError(
                "The drone's storage settings have video recording switched off, so it would not "
                "record. Enable videos under the drone's storage settings in the Blueye app."
            )
        record_state = self._get_record_state()
        if record_state is None:
            logger.warning("Unable to set recording state, no record state telemetry received")
            return
        # The drone applies all three recorders from one message, so the other camera and the
        # multibeam are sent as they are, from the latest RecordStateTel
        if self._is_guestport_camera:
            self._parent_drone._ctrl_client.set_recording_state(
                record_state.main_is_recording,
                start_recording,
                record_state.multibeam_is_recording,
            )
        else:
            self._parent_drone._ctrl_client.set_recording_state(
                start_recording,
                record_state.guestport_is_recording,
                record_state.multibeam_is_recording,
            )

    is_recording = deprecated_property("is_recording_active", "set_recording")

    def get_bitrate(self) -> int:
        """Get the video stream bitrate.

        Returns:
            The H264 video stream bitrate.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.h264_bitrate

    def set_bitrate(self, bitrate: int):
        """Set the video stream bitrate.

        Args:
            bitrate (int): Set the video stream bitrate in bits, valid values are in range
                           (1 000 000 .. 16 000 000).

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.h264_bitrate = bitrate
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    bitrate = deprecated_property("get_bitrate", "set_bitrate")

    def get_bitrate_still_picture(self) -> int:
        """Get the bitrate for the still picture stream.

        Returns:
            The still picture stream bitrate.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.mjpg_bitrate

    def set_bitrate_still_picture(self, bitrate: int):
        """Set the bitrate for the still picture stream.

        Args:
            bitrate (int): Set the still picture stream bitrate in bits, valid values are in range
                           (1 000 000 .. 300 000 000). Default value is 100 000 000.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.mjpg_bitrate = bitrate
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    bitrate_still_picture = deprecated_property(
        "get_bitrate_still_picture", "set_bitrate_still_picture"
    )

    def get_exposure(self) -> int:
        """Get the camera exposure.

        Returns:
            The camera exposure.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.exposure

    def set_exposure(self, exposure: int):
        """Set the camera exposure.

        On the X3 Ultra and X7 a shutter time longer than one frame at the current frame rate
        is shortened to the frame period, 333 at 30 fps, and
        [`get_exposure`][blueye.sdk.camera.Camera.get_exposure] reports the shortened value.

        Args:
            exposure (int): Shutter time in units of 1/10000 s (100 µs), so 100 = 10 ms. Valid
                values are in the range (1..5000) or -1 for auto exposure.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.exposure = exposure
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    exposure = deprecated_property("get_exposure", "set_exposure")

    def get_whitebalance(self) -> int:
        """Get the camera white balance.

        Returns:
            The camera white balance.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.white_balance

    def set_whitebalance(self, white_balance: int):
        """Set the camera white balance.

        Args:
            white_balance (int): Colour temperature in kelvin. Valid values are in the range
                (2800..9300) on Pioneer/Pro/X1/X3 and (2300..15000) on the X3 Ultra and X7, or
                -1 for auto white balance.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.white_balance = white_balance
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    whitebalance = deprecated_property("get_whitebalance", "set_whitebalance")

    def get_hue(self) -> int:
        """Get the camera hue.

        Only available on Pioneer/Pro/X1/X3, the 4K camera in the X3 Ultra and X7 has no hue
        control.

        Returns:
            The camera hue.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.hue

    def set_hue(self, hue: int):
        """Set the camera hue.

        Only available on Pioneer/Pro/X1/X3, the 4K camera in the X3 Ultra and X7 has no hue
        control.

        Args:
            hue (int): Set the camera hue. Valid values are in the range (-40..40).

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.hue = hue
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    hue = deprecated_property("get_hue", "set_hue")

    def get_gain(self) -> float:
        """Get the camera gain.

        On the X3 Ultra and X7 the drone reports -1 while auto exposure owns the gain, that is
        whenever the exposure is automatic or no manual gain has been set.

        Returns:
            The camera ISO gain (0..1), or -1 when the drone controls it.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.gain

    def set_gain(self, gain: float):
        """Set the camera gain.

        On the X3 Ultra and X7 a manual gain only takes effect together with a manual exposure
        (see [`set_exposure`][blueye.sdk.camera.Camera.set_exposure]). With auto exposure, or
        with a gain of -1, the drone's auto exposure controls the gain. On Pioneer/Pro/X1/X3 a
        value of -1 leaves the gain unchanged.

        Args:
            gain (float): Set the ISO gain (0..1), or -1 to let the drone control it.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.gain = gain
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    def get_brightness(self) -> int:
        """Get the camera brightness.

        Only available on the X3 Ultra and X7.

        Returns:
            The camera brightness.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.brightness

    def set_brightness(self, brightness: int):
        """Set the camera brightness.

        Only available on the X3 Ultra and X7.

        Args:
            brightness (int): Set the brightness (-10..10), 0 is the default.

        Raises:
            RuntimeError: If the connected drone is running a Blunux version older than 5.0.0.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._parent_drone._verify_required_blunux_version("5.0.0")
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.brightness = brightness
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    def get_contrast(self) -> int:
        """Get the camera contrast.

        Only available on the X3 Ultra and X7.

        Returns:
            The camera contrast.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.contrast

    def set_contrast(self, contrast: int):
        """Set the camera contrast.

        Only available on the X3 Ultra and X7.

        Args:
            contrast (int): Set the contrast (-50..50), 0 is the default.

        Raises:
            RuntimeError: If the connected drone is running a Blunux version older than 5.0.0.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._parent_drone._verify_required_blunux_version("5.0.0")
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.contrast = contrast
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    def get_saturation(self) -> int:
        """Get the camera saturation.

        Only available on the X3 Ultra and X7.

        Returns:
            The camera saturation.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.saturation

    def set_saturation(self, saturation: int):
        """Set the camera saturation.

        Only available on the X3 Ultra and X7.

        Args:
            saturation (int): Set the saturation (0..50), 8 is the default.

        Raises:
            RuntimeError: If the connected drone is running a Blunux version older than 5.0.0.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._parent_drone._verify_required_blunux_version("5.0.0")
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.saturation = saturation
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    def get_gamma(self) -> int:
        """Get the camera gamma.

        Only available on the X3 Ultra and X7.

        Returns:
            The camera gamma.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.gamma

    def set_gamma(self, gamma: int):
        """Set the camera gamma.

        Only available on the X3 Ultra and X7.

        Args:
            gamma (int): Set the gamma (4..79), 22 is the default.

        Raises:
            RuntimeError: If the connected drone is running a Blunux version older than 5.0.0.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._parent_drone._verify_required_blunux_version("5.0.0")
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.gamma = gamma
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    def get_sharpness(self) -> int:
        """Get the camera sharpness.

        Only available on the X3 Ultra and X7.

        Returns:
            The camera sharpness.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.sharpness

    def set_sharpness(self, sharpness: int):
        """Set the camera sharpness.

        Only available on the X3 Ultra and X7.

        Args:
            sharpness (int): Set the sharpness (-20..20), -20 is the default.

        Raises:
            RuntimeError: If the connected drone is running a Blunux version older than 5.0.0.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._parent_drone._verify_required_blunux_version("5.0.0")
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.sharpness = sharpness
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    def get_backlight_compensation(self) -> int:
        """Get the camera backlight compensation.

        Only available on the X3 Ultra and X7.

        Returns:
            The camera backlight compensation.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.backlight_compensation

    def set_backlight_compensation(self, compensation: int):
        """Set the camera backlight compensation.

        Only available on the X3 Ultra and X7.

        Args:
            compensation (int): Set the backlight compensation (-150..150), 10 is the default.

        Raises:
            RuntimeError: If the connected drone is running a Blunux version older than 5.0.0.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._parent_drone._verify_required_blunux_version("5.0.0")
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.backlight_compensation = compensation
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    def get_denoise(self) -> int:
        """Get the camera noise reduction.

        Only available on the X3 Ultra and X7.

        Returns:
            The camera noise reduction.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.denoise

    def set_denoise(self, denoise: int):
        """Set the camera noise reduction.

        Only available on the X3 Ultra and X7.

        Args:
            denoise (int): Set the noise reduction (-20..20), -20 is the default.

        Raises:
            RuntimeError: If the connected drone is running a Blunux version older than 5.0.0.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._parent_drone._verify_required_blunux_version("5.0.0")
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.denoise = denoise
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    def is_ehdr_enabled(self) -> bool:
        """Get the state of the eHDR mode.

        Only available on the X3 Ultra and X7.

        Returns:
            The current state of the eHDR mode.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.ehdr_enabled

    def enable_ehdr(self, enable_ehdr: bool):
        """Enable or disable the eHDR mode.

        Only available on the X3 Ultra and X7.

        Args:
            enable_ehdr (bool): True to enable eHDR mode, False to disable it. Enabled by default.

        Raises:
            RuntimeError: If the connected drone is running a Blunux version older than 5.0.0.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._parent_drone._verify_required_blunux_version("5.0.0")
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.ehdr_enabled = enable_ehdr
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    def get_ehdr_exposure_min_number(self) -> int:
        """Get the minimum number of eHDR frames.

        Only available on the X3 Ultra and X7.

        Returns:
            The minimum number of eHDR frames.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.ehdr_exposure_min_number

    def set_ehdr_exposure_min_number(self, number: int):
        """Set the minimum number of eHDR frames.

        Only available on the X3 Ultra and X7.

        Args:
            number (int): Set the minimum number of eHDR frames (1..4), 1 is the default.

        Raises:
            RuntimeError: If the connected drone is running a Blunux version older than 5.0.0.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._parent_drone._verify_required_blunux_version("5.0.0")
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.ehdr_exposure_min_number = number
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    def get_ehdr_exposure_max_number(self) -> int:
        """Get the maximum number of eHDR frames.

        Only available on the X3 Ultra and X7.

        Returns:
            The maximum number of eHDR frames.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.ehdr_exposure_max_number

    def set_ehdr_exposure_max_number(self, number: int):
        """Set the maximum number of eHDR frames.

        Only available on the X3 Ultra and X7.

        Args:
            number (int): Set the maximum number of eHDR frames (1..4), 2 is the default. Setting
                it higher than 2 can reduce the frame rate.

        Raises:
            RuntimeError: If the connected drone is running a Blunux version older than 5.0.0.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._parent_drone._verify_required_blunux_version("5.0.0")
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.ehdr_exposure_max_number = number
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    def get_resolution(self) -> int:
        """Get the camera resolution.

        Deprecated:
            Drones running Blunux 4.4 or newer take the resolution from the stream and recording
            resolution fields. Use
            [`get_stream_resolution`][blueye.sdk.camera.Camera.get_stream_resolution] and
            [`get_recording_resolution`][blueye.sdk.camera.Camera.get_recording_resolution]
            instead.

        Raises:
            RuntimeError: If the drone reports a resolution the SDK does not recognize.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.

        Returns:
            The camera resolution.
        """
        warnings.warn(
            "`Camera.get_resolution` is deprecated, use `Camera.get_stream_resolution` or "
            "`Camera.get_recording_resolution` instead",
            DeprecationWarning,
            stacklevel=2,
        )
        self._update_camera_parameters()
        try:
            return _RESOLUTION_TO_HEIGHT[self._camera_parameters.resolution]
        except KeyError:
            raise RuntimeError(
                "Drone reported an unsupported resolution: "
                f"{describe_enum(self._camera_parameters.resolution)}"
            ) from None

    def set_resolution(self, resolution: int):
        """Set the camera resolution.

        Deprecated:
            Drones running Blunux 4.4 or newer ignore this field when camera parameters are set,
            so calling this method has no effect on them. Use
            [`set_stream_resolution`][blueye.sdk.camera.Camera.set_stream_resolution] and
            [`set_recording_resolution`][blueye.sdk.camera.Camera.set_recording_resolution]
            instead.

        Args:
            resolution (int): Set the camera in vertical pixels. Valid values are 480, 720, 1080,
                1440 or 2160.

        Raises:
            ValueError: If the resolution is not one of the valid values.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        warnings.warn(
            "`Camera.set_resolution` is deprecated and is ignored by drones running Blunux 4.4 or "
            "newer, use `Camera.set_stream_resolution` or `Camera.set_recording_resolution` "
            "instead",
            DeprecationWarning,
            stacklevel=2,
        )
        if resolution not in _HEIGHT_TO_RESOLUTION:
            raise ValueError(
                f"{resolution} is not a valid resolution. "
                "Valid values are 480, 720, 1080, 1440 or 2160"
            )
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.resolution = _HEIGHT_TO_RESOLUTION[resolution]
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    resolution = deprecated_property(
        "get_resolution",
        "set_resolution",
        doc=(
            "Deprecated since v2.8.0, removed in v3. Drones running Blunux 4.4 or newer ignore "
            "this resolution: use `Camera.get_stream_resolution()` and "
            "`Camera.set_stream_resolution()`, or `Camera.get_recording_resolution()` and "
            "`Camera.set_recording_resolution()`. The property maps to `Camera.get_resolution()` "
            "and `Camera.set_resolution()`, which are deprecated as well. See the deprecated "
            "properties page in the documentation."
        ),
    )

    def get_stream_resolution(self) -> blueye.protocol.Resolution:
        """Get the camera stream resolution.

        For drones running blunux version < 4.4.1 this is the same as the
        [`get_resolution`][blueye.sdk.camera.Camera.get_resolution] method.

        Returns:
            The camera stream resolution

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()

        # Drones running Blunux < 4.4 do not support stream resolution so we return the old
        # resolution field instead.
        if version.parse(self._parent_drone.software_version_short) < version.parse("4.4"):
            return self._camera_parameters.resolution
        else:
            return self._camera_parameters.stream_resolution

    def set_stream_resolution(self, resolution: blueye.protocol.Resolution):
        """Set the camera stream resolution.

        For drones running blunux version < 4.4.1 this is the same as the
        [`set_resolution`][blueye.sdk.camera.Camera.set_resolution] method.

        Args:
            resolution (blueye.protocol.Resolution): Set the camera stream resolution.

        Raises:
            ValueError: If the resolution is not a valid `blueye.protocol.Resolution` type
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if not isinstance(resolution, blueye.protocol.Resolution):
            raise ValueError(f"{resolution} is not a valid resolution type")
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.stream_resolution = resolution
        # If the drone is running Blunux < 4.4 we need to set the resolution field as well.
        self._camera_parameters.resolution = resolution
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    stream_resolution = deprecated_property("get_stream_resolution", "set_stream_resolution")

    def get_recording_resolution(self) -> blueye.protocol.Resolution:
        """Get the camera recording resolution.

        For drones running Blunux version < 4.4.1 this is the same as the
        [`get_resolution`][blueye.sdk.camera.Camera.get_resolution] method.

        Returns:
            The camera recording resolution.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()

        # Drones running Blunux < 4.4 do not support recording resolution so we return the old
        # resolution field instead.
        if version.parse(self._parent_drone.software_version_short) < version.parse("4.4"):
            return self._camera_parameters.resolution
        else:
            return self._camera_parameters.recording_resolution

    def set_recording_resolution(self, resolution: blueye.protocol.Resolution):
        """Set the camera recording resolution.

        For drones running Blunux version < 4.4.1 this is the same as the
        [`set_resolution`][blueye.sdk.camera.Camera.set_resolution] method.

        Args:
            resolution (blueye.protocol.Resolution): Set the camera recording resolution.

        Raises:
            ValueError: If the resolution is not a valid `blueye.protocol.Resolution` type
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if not isinstance(resolution, blueye.protocol.Resolution):
            raise ValueError(f"{resolution} is not a valid resolution type")
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.recording_resolution = resolution
        # If the drone is running Blunux < 4.4 we need to set the resolution field as well.
        self._camera_parameters.resolution = resolution
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    recording_resolution = deprecated_property(
        "get_recording_resolution", "set_recording_resolution"
    )

    def get_framerate(self) -> int:
        """Get the camera frame rate.

        Raises:
            RuntimeError: If the drone reports a frame rate the SDK does not recognize.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.

        Returns:
            The camera frame rate.
        """
        self._update_camera_parameters()
        try:
            return _FRAMERATE_TO_FPS[self._camera_parameters.framerate]
        except KeyError:
            raise RuntimeError(
                "Drone reported an unsupported framerate: "
                f"{describe_enum(self._camera_parameters.framerate)}"
            ) from None

    def set_framerate(self, framerate: int):
        """Set the camera frame rate.

        Args:
            framerate (int): Set the camera frame rate in frames per second. Valid values are 25,
                30 or 60. 25 fps is only supported on Pioneer/Pro/X1/X3, and 60 fps only on the
                X3 Ultra and X7 at 1440p or lower. If the requested frame rate is not supported
                at the current resolution the drone reduces it while respecting the resolution.
                On the X3 Ultra and X7 the live stream is limited to 30 fps: at 60 fps it carries
                every other frame, and recordings keep the full rate.

        Raises:
            ValueError: If the frame rate is not 25, 30 or 60.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if framerate not in _FPS_TO_FRAMERATE:
            raise ValueError(f"{framerate} is not a valid framerate. Valid values are 25, 30 or 60")
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.framerate = _FPS_TO_FRAMERATE[framerate]
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    framerate = deprecated_property("get_framerate", "set_framerate")

    def get_recording_codec(self) -> blueye.protocol.RecordingCodec:
        """Get the recording video codec.

        Returns:
            The current recording codec setting.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.recording_codec

    def set_recording_codec(self, codec: blueye.protocol.RecordingCodec):
        """Set the recording video codec.

        Args:
            codec (blueye.protocol.RecordingCodec): Set the recording codec.
                RECORDING_CODEC_UNSPECIFIED uses the platform default (H.264).
                RECORDING_CODEC_H265 is only available on the X3 Ultra and X7.

        Raises:
            ValueError: If the codec is not a valid `blueye.protocol.RecordingCodec` type.
            RuntimeError: If the connected drone is running Blunux older than 5.0.0.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._parent_drone._verify_required_blunux_version("5.0.0")
        if not isinstance(codec, blueye.protocol.RecordingCodec):
            raise ValueError(f"{codec} is not a valid RecordingCodec type")
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.recording_codec = codec
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    recording_codec = deprecated_property("get_recording_codec", "set_recording_codec")

    def get_recording_bitrate(self) -> int:
        """Get the recording bitrate in bits per second.

        A value of 0 means the drone will auto-compute a default bitrate based on the current
        resolution, framerate, and codec.

        Returns:
            The current recording bitrate in bits per second (0 if automatic).

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.recording_bitrate

    def set_recording_bitrate(self, bitrate: int):
        """Set the recording bitrate in bits per second.

        A value of 0 means the drone will auto-compute a default bitrate based on the current
        resolution, framerate, and codec.

        Args:
            bitrate (int): Set the recording bitrate in bits per second. Use 0 for automatic.

        Raises:
            RuntimeError: If the connected drone is running Blunux older than 5.0.0.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._parent_drone._verify_required_blunux_version("5.0.0")
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.recording_bitrate = bitrate
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    recording_bitrate = deprecated_property("get_recording_bitrate", "set_recording_bitrate")

    def get_streaming_protocol(self) -> blueye.protocol.StreamingProtocol:
        """Get the streaming protocol (codec used for the RTSP stream).

        Returns:
            The current streaming protocol.

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.streaming_protocol

    def set_streaming_protocol(self, protocol: blueye.protocol.StreamingProtocol):
        """Set the streaming protocol (codec used for the RTSP stream).

        Args:
            protocol (blueye.protocol.StreamingProtocol): Set the streaming protocol.

        Raises:
            ValueError: If the protocol is not a valid `blueye.protocol.StreamingProtocol` type.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        if not isinstance(protocol, blueye.protocol.StreamingProtocol):
            raise ValueError(f"{protocol} is not a valid StreamingProtocol type")
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.streaming_protocol = protocol
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    streaming_protocol = deprecated_property("get_streaming_protocol", "set_streaming_protocol")

    def get_mtu_size(self) -> int:
        """Get the network MTU size used for video streaming.

        Returns:
            The MTU size in bytes (0 if the drone default is used).

        Raises:
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._update_camera_parameters()
        return self._camera_parameters.mtu_size

    def set_mtu_size(self, mtu_size: int):
        """Set the network MTU size used for video streaming.

        Args:
            mtu_size (int): Set the MTU size in bytes (68..65535). The Blueye app allows values
                between 500 and 1460. A value of 0 means the drone uses its default of 1400.

        Raises:
            RuntimeError: If the connected drone is running a Blunux version older than 5.1.0.
            ConnectionError: If the drone is not connected.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer within
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] seconds.
            blueye.sdk.connection.RequestFailed: If the drone could not handle the request.
        """
        self._parent_drone._verify_required_blunux_version("5.1.0")
        if self._camera_parameters is None:
            self._update_camera_parameters()
        self._camera_parameters.mtu_size = mtu_size
        self._parent_drone._req_rep_client.set_camera_parameters(self._camera_parameters)

    def get_record_time(self) -> Optional[int]:
        """Get the duration of the current camera recording.

        Returns:
            The length in seconds of the current recording, -1 if the camera is not currently
            recording. Returns None if the SDK hasn't received a RecordState telemetry message.
        """
        record_state = self._get_record_state()
        if record_state is None:
            return None
        if self._is_guestport_camera:
            return record_state.guestport_seconds
        else:
            return record_state.main_seconds

    record_time = deprecated_property("get_record_time")

    def get_calibration(self) -> Optional[blueye.protocol.CameraCalibration]:
        """Get the intrinsic calibration of the camera.

        The X3 Ultra and X7 publish the main camera calibration (pinhole model with OpenCV
        distortion coefficients) in the `DroneInfoTel` telemetry message. The values are in
        pixels at the resolution the calibration was computed at, see
        [`get_scaled_calibration`][blueye.sdk.camera.Camera.get_scaled_calibration] for a version
        matching the video resolution. `is_default` is set when the drone reports the model's
        built-in calibration rather than one measured for this particular drone.

        Older models and the guestport camera do not publish a calibration.

        Returns:
            The camera calibration, or None if the drone has not published one.
        """
        if self._is_guestport_camera:
            return None
        drone_info = self._parent_drone.get_drone_info()
        if drone_info is None or drone_info.main_camera_calibration._pb.ByteSize() == 0:
            return None
        return drone_info.main_camera_calibration

    def get_scaled_calibration(
        self,
        resolution: Union[blueye.protocol.Resolution, Tuple[int, int], None] = None,
    ) -> Optional[blueye.protocol.CameraCalibration]:
        """Get the camera calibration scaled to a video resolution.

        See [`scale_calibration`][blueye.sdk.camera.scale_calibration] for how the values are
        scaled.

        Args:
            resolution (blueye.protocol.Resolution | tuple[int, int], optional):
                The resolution to scale the calibration to, either as a
                `blueye.protocol.Resolution` or as a `(width, height)` tuple in pixels. A
                `Resolution` maps to the frame size the drone's video pipeline produces for it:
                640x480 for 480p and 16:9 for the others. Defaults to the current stream
                resolution.

        Raises:
            ValueError: If the resolution is not a `blueye.protocol.Resolution` or a
                `(width, height)` tuple of positive integers.
            RuntimeError: If the drone reports a stream resolution the SDK does not recognize.

        Returns:
            The scaled calibration, or None if the drone has not published one.
        """
        calibration = self.get_calibration()
        if calibration is None:
            return None
        if resolution is None:
            resolution = self.get_stream_resolution()
        if isinstance(resolution, blueye.protocol.Resolution):
            try:
                width, height = _RESOLUTION_TO_SIZE[resolution]
            except KeyError:
                raise RuntimeError(
                    f"Drone reported an unsupported resolution: {describe_enum(resolution)}"
                ) from None
        else:
            try:
                width, height = resolution
            except (TypeError, ValueError):
                raise ValueError(
                    f"{resolution!r} is not a valid resolution, expected a "
                    "blueye.protocol.Resolution or a (width, height) tuple"
                ) from None
        return scale_calibration(calibration, width, height)

    def _verify_4k_camera(self, feature: str):
        """Check that `feature` can be used on this camera.

        The turbidity and color correction filters and digital pan, tilt and zoom exist on the
        main camera of the X3 Ultra and X7, and the drone handles their messages from Blunux
        5.0.0. A drone whose model is not known yet is let through, the drone then ignores the
        message if it does not apply.

        Raises:
            RuntimeError: If this is the guestport camera, the drone runs a Blunux version older
                than 5.0.0, or the drone is known to be neither an X3 Ultra nor an X7.
        """
        if self._is_guestport_camera:
            raise RuntimeError(f"{feature} is only available on the main camera")
        self._parent_drone._verify_required_blunux_version("5.0.0")
        if self._parent_drone.is_jetson_platform() is False:
            raise RuntimeError(f"{feature} is only available on the X3 Ultra and X7")

    @staticmethod
    def _verify_in_range(name: str, value: float, low: float, high: float):
        if not low <= value <= high:
            raise ValueError(f"{name} must be between {low} and {high}, got {value}")

    def get_turbidity_filter(self) -> Optional[blueye.protocol.FilterMessage]:
        """Get the turbidity filter settings of the main camera.

        The turbidity filter runs contrast limited adaptive histogram equalisation (CLAHE) on
        the video, which brings out detail in turbid water. Only available on the X3 Ultra and
        X7.

        The drone publishes `TurbidityFilterTel` when the settings change rather than at a fixed
        rate. The value is the last change seen since connecting, and the drone is asked for its
        current settings if there has been none.

        Returns:
            The filter settings with `enabled` and `intensity` (0..1), or None if the drone has
            not reported any, as is the case for older models and the guestport camera.
        """
        if self._is_guestport_camera:
            return None
        tel = self._parent_drone.telemetry.get(blueye.protocol.TurbidityFilterTel)
        if tel is None:
            return None
        return tel.turbidity_filter

    def set_turbidity_filter(self, enabled: bool, intensity: float):
        """Set the turbidity filter on the main camera.

        See [`get_turbidity_filter`][blueye.sdk.camera.Camera.get_turbidity_filter] for what the
        filter does.

        Args:
            enabled (bool): Whether the filter is enabled.
            intensity (float): How strongly the filter is applied (0..1).

        Raises:
            ValueError: If the intensity is outside 0..1.
            RuntimeError: If this is the guestport camera, the drone runs Blunux older than
                5.0.0, or the drone is neither an X3 Ultra nor an X7.
        """
        self._verify_4k_camera("The turbidity filter")
        self._verify_in_range("Turbidity filter intensity", intensity, 0.0, 1.0)
        self._parent_drone._ctrl_client.set_turbidity_filter(enabled, intensity)

    def get_color_correction(self) -> Optional[blueye.protocol.FilterMessage]:
        """Get the color correction filter settings of the main camera.

        The color correction filter restores the red and blue balance that water absorbs with
        depth, driven by the depth and the scene. Only available on the X3 Ultra and X7.

        The drone publishes `ColorCorrectionTel` when the settings change rather than at a fixed
        rate. The value is the last change seen since connecting, and the drone is asked for its
        current settings if there has been none.

        Returns:
            The filter settings with `enabled` and `intensity` (0..1), or None if the drone has
            not reported any, as is the case for older models and the guestport camera.
        """
        if self._is_guestport_camera:
            return None
        tel = self._parent_drone.telemetry.get(blueye.protocol.ColorCorrectionTel)
        if tel is None:
            return None
        return tel.color_correction_filter

    def set_color_correction(self, enabled: bool, intensity: float):
        """Set the color correction filter on the main camera.

        See [`get_color_correction`][blueye.sdk.camera.Camera.get_color_correction] for what the
        filter does.

        Args:
            enabled (bool): Whether the filter is enabled.
            intensity (float): How much of the correction is applied, 0 leaves the image as is
                and 1 applies the full correction.

        Raises:
            ValueError: If the intensity is outside 0..1.
            RuntimeError: If this is the guestport camera, the drone runs Blunux older than
                5.0.0, or the drone is neither an X3 Ultra nor an X7.
        """
        self._verify_4k_camera("Color correction")
        self._verify_in_range("Color correction intensity", intensity, 0.0, 1.0)
        self._parent_drone._ctrl_client.set_color_correction(enabled, intensity)

    def get_pan_tilt_zoom(self) -> Optional[blueye.protocol.CameraPanTiltZoom]:
        """Get the digital pan, tilt and zoom state of the main camera.

        The 4K camera in the X3 Ultra and X7 can crop and scale its sensor image, which gives a
        digital pan, tilt and zoom with no moving parts. The drone reports the state it has
        applied in `CameraPanTiltZoomTel`, published when the state changes.

        Returns:
            The state with `pan` (-1..1), `tilt` (-1..1) and `zoom` (0..1), where 0 is centred and
            not zoomed, or None if the drone has not reported any, as is the case for older
            models and the guestport camera.
        """
        if self._is_guestport_camera:
            return None
        tel = self._parent_drone.telemetry.get(blueye.protocol.CameraPanTiltZoomTel)
        if tel is None:
            return None
        return tel.camera_pan_tilt_zoom

    def set_pan_tilt_zoom(
        self,
        pan: Optional[float] = None,
        tilt: Optional[float] = None,
        zoom: Optional[float] = None,
    ):
        """Set the digital pan, tilt and zoom of the main camera.

        The three values are sent together in one message. An argument that is left out keeps
        the value this object last sent. Before the first call it keeps the value the drone last
        reported, or 0 if it has not reported one. The drone reports a change about 0.1 s after
        the command, which is why the last sent values are used rather than the report: two
        calls in a row would otherwise undo each other. A change made by another client after
        the last call from this object is not picked up; pass all three values to be sure. Pan
        and tilt only have an effect while zoomed in, since at zoom 0 the whole sensor image is
        already shown.

        Laser dot tracking works on the full, unzoomed image, so
        [`enable_tracking`][blueye.sdk.guestport.Laser.enable_tracking] resets pan, tilt and
        zoom to 0 when it starts, as the Blueye app does.

        Args:
            pan (float, optional): Horizontal pan (-1..1), 0 is centred.
            tilt (float, optional): Vertical tilt (-1..1), 0 is centred.
            zoom (float, optional): Zoom level (0..1), 0 is no zoom.

        Raises:
            ValueError: If pan or tilt is outside -1..1, or zoom is outside 0..1.
            RuntimeError: If this is the guestport camera, the drone runs Blunux older than
                5.0.0, or the drone is neither an X3 Ultra nor an X7.
        """
        self._verify_4k_camera("Digital pan, tilt and zoom")
        if pan is not None:
            self._verify_in_range("Pan", pan, -1.0, 1.0)
        if tilt is not None:
            self._verify_in_range("Tilt", tilt, -1.0, 1.0)
        if zoom is not None:
            self._verify_in_range("Zoom", zoom, 0.0, 1.0)
        if None in (pan, tilt, zoom):
            if self._last_pan_tilt_zoom is not None:
                current = self._last_pan_tilt_zoom
            else:
                reported = self.get_pan_tilt_zoom()
                current = (
                    (reported.pan, reported.tilt, reported.zoom)
                    if reported is not None
                    else (0.0, 0.0, 0.0)
                )
            pan = current[0] if pan is None else pan
            tilt = current[1] if tilt is None else tilt
            zoom = current[2] if zoom is None else zoom
        self._send_pan_tilt_zoom(pan, tilt, zoom)

    def _send_pan_tilt_zoom(self, pan: float, tilt: float, zoom: float):
        """Send pan, tilt and zoom and remember them for the next partial call."""
        self._parent_drone._ctrl_client.set_camera_pan_tilt_zoom(pan, tilt, zoom)
        self._last_pan_tilt_zoom = (pan, tilt, zoom)

    def get_stream_url(self) -> str:
        """Get the RTSP URL of this camera's live stream.

        The URL comes from the stream list the drone reports in its drone info, addressed to the
        IP this `Drone` connects to. Without a stream list, on older drones or before connecting,
        the default is returned: port 8554 for the main camera and 8555 for a guest port camera.

        The drone streams over UDP only, see
        [Live video streams](../../../video/streams.md) for players and limits.

        Returns:
            The stream URL, such as `"rtsp://192.168.1.101:8554/test"`.
        """
        # Only the port and path are taken from the drone's URL, so the stream is addressed to
        # the IP this Drone connects to.
        ip = self._parent_drone._ip
        host = f"[{ip}]" if ":" in ip else ip
        primary = not self._is_guestport_camera
        for service in self._parent_drone._services or []:
            if not isinstance(service, dict) or service.get("type") != "videostream":
                continue
            options = service.get("options")
            if not isinstance(options, dict) or bool(options.get("primary")) != primary:
                continue
            url = options.get("url")
            if not isinstance(url, str):
                continue
            try:
                parts = urllib.parse.urlsplit(url)
                port = parts.port
            except ValueError:
                continue
            if parts.scheme != "rtsp" or not parts.path:
                continue
            netloc = f"{host}:{port}" if port else host
            return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))
        if self._is_guestport_camera:
            return f"rtsp://{host}:8555/guestport_cam"
        return f"rtsp://{host}:8554/test"

    def take_picture(self):
        """Take a still picture and store it locally on the drone.

        The picture command has no camera selector: the drone captures from the main camera and,
        if a guest port camera is attached, from that camera too, whichever `Camera` object the
        call is made on. See [Recording video and taking
        pictures](../../../video/recording-and-stills.md).

        These pictures can be downloaded with the Blueye App, or by any WebDAV compatible client.

        Raises:
            RuntimeError: If the drone's storage settings have images switched off, in which case
                the drone would drop the picture.
        """
        if self._parent_drone._media_is_enabled("images") is False:
            raise RuntimeError(
                "The drone's storage settings have images switched off, so it would drop the "
                "picture. Enable images under the drone's storage settings in the Blueye app."
            )
        self._parent_drone._ctrl_client.take_still_picture()
