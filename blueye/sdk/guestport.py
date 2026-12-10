import logging
import math
import time
import warnings
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

import blueye.protocol as bp
from packaging import version

from .camera import Camera
from .utils import deprecated_property, describe_enum

if TYPE_CHECKING:
    from .drone import Drone

logger = logging.getLogger(__name__)


class Peripheral:
    """
    Represents a peripheral device connected to a guest port on the Blueye drone.
    """

    def __init__(
        self, parent_drone: "Drone", port_number: bp.GuestPortNumber, device: bp.GuestPortDevice
    ):
        """Initialize the Peripheral class.

        Args:
            parent_drone (Drone): The parent drone instance.
            port_number (bp.GuestPortNumber): The guest port number.
            device (bp.GuestPortDevice): The guest port device.
        """
        self.parent_drone = parent_drone
        self.port_number: bp.GuestPortNumber = port_number
        self.name: str = device.name
        self.manufacturer: str = device.manufacturer
        self.serial_number: str = device.serial_number
        self.depth_rating: float = device.depth_rating
        self.required_blunux_version: str = device.required_blunux_version
        self.device_id: bp.GuestPortDeviceID = device.device_id
        self._detach_status: bp.GuestPortDetachStatus = device.detach_status
        self.required_capabilities: List[bp.GuestPortCapability] = list(
            device.required_capabilities
        )
        """Interfaces the device requires from the port it is connected to."""
        self.compatible_guest_ports: List[bp.GuestPortNumber] = list(device.compatible_guest_ports)
        """Ports on this drone where the device is fully supported.

        Computed by the drone from the port capabilities and the device requirements."""
        if self.required_blunux_version != "":
            if version.parse(self.required_blunux_version) > version.parse(
                parent_drone.software_version_short
            ):
                logger.warning(
                    f"Peripheral {self.name} requires Blunux version "
                    f"{self.required_blunux_version}, but the drone is running "
                    f"{parent_drone.software_version_short}"
                )

    def get_detach_status(self) -> bp.GuestPortDetachStatus:
        """Get the current attach state of a detachable device.

        The state is read from the latest drone info telemetry so it follows the device being
        attached or detached during a session. If no newer telemetry is available, the state
        reported when the peripheral was discovered is returned.

        Returns:
            The detach status. `GUEST_PORT_DETACH_STATUS_UNSPECIFIED` for devices that cannot be
            detached.
        """
        drone_info_tel = self.parent_drone.telemetry.get(bp.DroneInfoTel)
        if drone_info_tel is not None:
            device = _find_device(drone_info_tel.drone_info.gp, self)
            if device is not None:
                return device.detach_status
        return self._detach_status


def _find_device(gp_info: bp.GuestPortInfo, peripheral: Peripheral) -> Optional[bp.GuestPortDevice]:
    """Find the device entry for a peripheral in a `GuestPortInfo` message.

    Matches on port, device id and serial number. Returns `None` if the port slot is not set or
    the device is no longer listed on it.
    """
    port_index = int(peripheral.port_number)
    if not 1 <= port_index <= 6:
        return None
    slot = f"gp{port_index}"
    if slot not in gp_info:
        return None
    for device in getattr(gp_info, slot).device_list.devices:
        if (
            device.device_id == peripheral.device_id
            and device.serial_number == peripheral.serial_number
        ):
            return device
    return None


@dataclass
class GuestPort:
    """State of one guest port connector on the drone.

    A port either carries a list of devices or reports a connector error, never both. A port with
    nothing plugged in reports `GUEST_PORT_ERROR_NOT_CONNECTED`.
    """

    number: bp.GuestPortNumber
    """Which guest port this is."""
    capabilities: List[bp.GuestPortCapability] = field(default_factory=list)
    """Interfaces this port provides."""
    error: Optional[bp.GuestPortError] = None
    """Connector error reported by the drone, or `None` when the port carries a device list."""
    devices: List[Peripheral] = field(default_factory=list)
    """Peripherals discovered on this port. Empty when the port reports an error."""


def connector_info_to_guest_port(
    parent_drone: "Drone", connector_info: bp.GuestPortConnectorInfo
) -> GuestPort:
    """Build a [GuestPort][blueye.sdk.guestport.GuestPort] from the drone's connector info.

    Args:
        parent_drone (Drone): The parent drone instance.
        connector_info (bp.GuestPortConnectorInfo): The per-port message from `GuestPortInfo`.

    Returns:
        The guest port with its capabilities, connector error, and discovered peripherals.
    """
    port = GuestPort(
        number=connector_info.guest_port_number,
        capabilities=list(connector_info.capabilities),
    )
    if "error" in connector_info:
        port.error = connector_info.error
        if port.error == bp.GuestPortError.GUEST_PORT_ERROR_NOT_CONNECTED:
            logger.debug(f"Nothing connected to {describe_enum(port.number)}")
        else:
            logger.warning(
                f"Guest port {describe_enum(port.number)} reports connector error "
                f"{describe_enum(port.error)}"
            )
    else:
        for device in connector_info.device_list.devices:
            port.devices.append(device_to_peripheral(parent_drone, port.number, device))
    return port


class GuestPortCamera(Camera, Peripheral):
    """
    Represents a camera connected to a guest port on the Blueye drone.
    """

    def __init__(
        self, parent_drone: "Drone", port_number: bp.GuestPortNumber, device: bp.GuestPortDevice
    ):
        """Initialize the GuestPortCamera class.

        Args:
            parent_drone (Drone): The parent drone instance.
            port_number (bp.GuestPortNumber): The guest port number.
            device (bp.GuestPortDevice): The guest port device.
        """
        Camera.__init__(self, parent_drone, is_guestport_camera=True)
        Peripheral.__init__(self, parent_drone, port_number, device)


class GuestPortLight(Peripheral):
    """
    Represents a light connected to a guest port on the Blueye drone.
    """

    def __init__(
        self, parent_drone: "Drone", port_number: bp.GuestPortNumber, device: bp.GuestPortDevice
    ):
        """Initialize the GuestPortLight class.

        Args:
            parent_drone (Drone): The parent drone instance.
            port_number (bp.GuestPortNumber): The guest port number.
            device (bp.GuestPortDevice): The guest port device.
        """
        Peripheral.__init__(self, parent_drone, port_number, device)

    def set_intensity(self, intensity: float):
        """Set the intensity of the guest port light.

        The drone applies the value to every light on its guest ports at once.

        Args:
            intensity (float): The intensity of the light (0..1).

        Raises:
            ValueError: If the intensity is not between 0 and 1.
        """
        if not 0 <= intensity <= 1:
            raise ValueError("Light intensity must be between 0 and 1.")
        self.parent_drone._ctrl_client.set_guest_port_lights(intensity)

    def get_intensity(self) -> Optional[float]:
        """Get the intensity of the guest port light.

        The drone only publishes the guest port light state after the lights have been set once
        in the session, so this can be `None` for a while after connecting.

        Returns:
            The intensity of the light (0..1), or `None` if the drone has not reported it yet.
        """
        telemetry_msg = self.parent_drone.telemetry.get(bp.GuestPortLightsTel)
        if telemetry_msg is None:
            return None
        return telemetry_msg.lights.value


class Gripper(Peripheral):
    """
    Represents a gripper connected to a guest port on the Blueye drone.
    """

    def __init__(
        self, parent_drone: "Drone", port_number: bp.GuestPortNumber, device: bp.GuestPortDevice
    ):
        """Initialize the Gripper class.

        Args:
            parent_drone (Drone): The parent drone instance.
            port_number (bp.GuestPortNumber): The guest port number.
            device (bp.GuestPortDevice): The guest port device.
        """
        Peripheral.__init__(self, parent_drone, port_number, device)
        self._grip_velocity = 0
        self._rotation_velocity = 0

    def get_grip_velocity(self) -> float:
        """Get the current grip velocity of the Gripper.

        Returns:
            The current grip velocity of the Gripper.
        """
        return self._grip_velocity

    def set_grip_velocity(self, value: float):
        """Set the current grip velocity of the Gripper.

        Args:
            value (float): The new grip velocity to set. Must be a float between -1.0 and 1.0.

        Raises:
            ValueError: If the grip velocity is not between -1.0 and 1.0.
        """
        if value < -1.0 or value > 1.0:
            raise ValueError("Grip velocity must be between -1.0 and 1.0.")
        self._grip_velocity = value
        self.parent_drone._ctrl_client.set_gripper_velocities(
            self._grip_velocity, self._rotation_velocity
        )

    grip_velocity = deprecated_property("get_grip_velocity", "set_grip_velocity")

    def get_rotation_velocity(self) -> float:
        """Get the current rotation velocity of the Gripper.

        Returns:
            The current rotation velocity of the Gripper.
        """
        return self._rotation_velocity

    def set_rotation_velocity(self, value: float):
        """Set the current rotation velocity of the Gripper.

        Args:
            value (float): The new rotation velocity to set. Must be a float between -1.0 and 1.0.

        Raises:
            ValueError: If the rotation velocity is not between -1.0 and 1.0.
        """
        if value < -1.0 or value > 1.0:
            raise ValueError("Rotation velocity must be between -1.0 and 1.0.")
        self._rotation_velocity = value
        self.parent_drone._ctrl_client.set_gripper_velocities(
            self._grip_velocity, self._rotation_velocity
        )

    rotation_velocity = deprecated_property("get_rotation_velocity", "set_rotation_velocity")


class Laser(Peripheral):
    """
    Represents a scaling laser connected to a guest port on the Blueye drone.

    On the X3 Ultra and X7 the laser can be modulated at 5 Hz, and the drone then tracks the two
    dots in the main camera image and reports their positions, pixel distance and the estimated
    distance to the subject in `LaserTel`. The drone overwrites the modulation flag with every
    `LaserCtrl`, so [`set_intensity`][blueye.sdk.guestport.Laser.set_intensity] keeps the
    reported flag unless told otherwise.
    """

    def __init__(
        self, parent_drone: "Drone", port_number: bp.GuestPortNumber, device: bp.GuestPortDevice
    ):
        """Initialize the Laser class.

        Args:
            parent_drone (Drone): The parent drone instance.
            port_number (bp.GuestPortNumber): The guest port number.
            device (bp.GuestPortDevice): The guest port device.
        """
        Peripheral.__init__(self, parent_drone, port_number, device)
        # What was last commanded from this object and when. The drone reports the laser once a
        # second, so for a short while after a command the report may predate it. The modulation
        # has its own clock: it is only restarted when the flag is chosen explicitly, so a script
        # that keeps setting the intensity picks up a change another client made to tracking.
        self._commanded_intensity: Optional[float] = None
        self._intensity_commanded_at: Optional[float] = None
        self._commanded_modulated = False
        self._modulation_commanded_at: Optional[float] = None

    def _get_laser(self) -> Optional[bp.Laser]:
        telemetry_msg = self.parent_drone.telemetry.get(bp.LaserTel)
        if telemetry_msg is None:
            return None
        return telemetry_msg.laser

    # How long a command from this object counts over the reported state, two publish periods
    _COMMAND_WINDOW = 2.0

    def _send(self, intensity: float, modulated: bool, modulation_explicit: bool):
        now = time.monotonic()
        self._commanded_intensity = intensity
        self._intensity_commanded_at = now
        if modulation_explicit:
            self._commanded_modulated = modulated
            self._modulation_commanded_at = now
        self.parent_drone._ctrl_client.set_laser_intensity(intensity, modulated)

    def _is_fresh(self, commanded_at: Optional[float]) -> bool:
        return commanded_at is not None and time.monotonic() - commanded_at < self._COMMAND_WINDOW

    def set_intensity(self, intensity: float, modulated: Optional[bool] = None):
        """Set the intensity of the laser.

        If the laser does not support dimming but only on and off, a value of 0 turns the laser off,
        and any value above 0 turns the laser on.

        Args:
            intensity (float): The intensity of the laser (0..1).
            modulated (bool, optional): Whether the laser is modulated for dot tracking. Left out,
                the setting the drone last reported is kept, so an intensity change does not
                switch tracking off. For two seconds after the flag was chosen from this object,
                with this argument or with `enable_tracking`, that choice is kept instead, since
                the drone reports the laser once a second and the report may predate it. A call
                that leaves the flag out does not restart those two seconds, so a script that
                sets the intensity often still follows what another client does to tracking. See
                [`enable_tracking`][blueye.sdk.guestport.Laser.enable_tracking].

        Raises:
            ValueError: If the intensity is not between 0 and 1.
        """
        if not 0 <= intensity <= 1:
            raise ValueError("Laser intensity must be between 0 and 1.")
        explicit = modulated is not None
        if modulated is None:
            laser = self._get_laser()
            if self._is_fresh(self._modulation_commanded_at) or laser is None:
                modulated = self._commanded_modulated
            else:
                modulated = laser.modulated
        self._send(intensity, modulated, modulation_explicit=explicit)

    def get_intensity(self) -> Optional[float]:
        """Get the current intensity of the laser.

        Returns:
            The current intensity of the laser.
        """
        laser = self._get_laser()
        if laser is None:
            return None
        return laser.value

    def enable_tracking(self, enabled: bool):
        """Start or stop laser dot tracking.

        Tracking modulates the laser at 5 Hz, and the drone picks the flickering dots out of the
        main camera image. Only available on the X3 Ultra and X7; older firmware ignores the
        flag. The intensity stays as the drone last reported it, or as last commanded from this
        object in the last two seconds or while the drone has not reported any, and a laser
        that is off is turned fully on when tracking starts, since the drone needs the dots to
        track. Tracking works on the full camera image, so starting it also resets the digital
        pan, tilt and zoom to 0, as the Blueye app does.

        Args:
            enabled (bool): True to start tracking, False to stop it and keep the laser on
                continuously.

        Raises:
            RuntimeError: If the drone is known to be neither an X3 Ultra nor an X7.
        """
        if self.parent_drone.is_jetson_platform() is False:
            raise RuntimeError("Laser tracking is only available on the X3 Ultra and X7")
        intensity = self.get_intensity()
        if intensity is None or self._is_fresh(self._intensity_commanded_at):
            intensity = self._commanded_intensity
        if enabled and not intensity:
            intensity = 1.0
        elif intensity is None:
            intensity = 0.0
        if enabled:
            # Through the camera, so its record of the last sent values stays right
            self.parent_drone.camera._send_pan_tilt_zoom(0.0, 0.0, 0.0)
        self._send(intensity, enabled, modulation_explicit=True)

    def is_tracking(self) -> Optional[bool]:
        """Check whether the laser is modulated for dot tracking.

        Returns:
            True while the drone modulates the laser, False otherwise, or None if the drone has
            not reported the laser state.
        """
        laser = self._get_laser()
        if laser is None:
            return None
        return laser.modulated

    def get_detection(self) -> Optional[bp.LaserDetection]:
        """Get the latest laser dot detection.

        The detection carries `detected`, the two dot centroids, their distance in pixels before
        and after lens undistortion, the confidence, the frame size, the real distance between
        the dots and the estimated distance to the subject in metres. Only the X3 Ultra and X7
        report it, and only while tracking is enabled.

        Returns:
            The detection, or None if the drone has not reported one.
        """
        telemetry_msg = self.parent_drone.telemetry.get(bp.LaserTel)
        if telemetry_msg is None or "laser_detection" not in telemetry_msg:
            return None
        return telemetry_msg.laser_detection

    def get_estimated_distance(self) -> Optional[float]:
        """Get the estimated distance to the subject the laser dots are on.

        Returns:
            The distance in metres, or None if the dots are not detected.
        """
        detection = self.get_detection()
        if detection is None or not detection.detected:
            return None
        return detection.estimated_distance


class GenericServo(Peripheral):
    """
    Represents a Blueye generic servo connected to a guest port on the Blueye drone.

    The servo takes a position between 0 and 1, where 0 and 1 are the end stops. What that is in
    degrees depends on the servo. The drone drives generic servos on guest ports 1 to 3 and
    reports each one in its own `GenericServoTel`, which the SDK keeps per port.
    """

    def __init__(
        self, parent_drone: "Drone", port_number: bp.GuestPortNumber, device: bp.GuestPortDevice
    ):
        """Initialize the Servo class.

        Args:
            parent_drone (Drone): The parent drone instance.
            port_number (bp.GuestPortNumber): The guest port number.
            device (bp.GuestPortDevice): The guest port device.
        """

        self.max_angle = 90
        self.min_angle = -90
        Peripheral.__init__(self, parent_drone, port_number, device)

    def set_position(self, position: float) -> None:
        """Set the position of the servo.

        Args:
            position (float): The position (0..1), where 0 and 1 are the end stops.

        Raises:
            ValueError: If the position is not between 0 and 1.
        """
        if not 0 <= position <= 1:
            raise ValueError(f"Position must be between 0 and 1, got {position}")
        self.parent_drone._ctrl_client.set_generic_servo_position(position, self.port_number)

    def _get_telemetry(self) -> Optional[bp.GenericServoTel]:
        """The last `GenericServoTel` the drone sent for this port.

        The drone publishes one message per port under the same type, so the generic telemetry
        store would only keep the last of them. The drone keeps a copy per port instead, filled
        by a callback. Before the first message has arrived the drone is asked, and the reply
        is used if it is about this port.
        """
        telemetry_msg = self.parent_drone._generic_servo_tel.get(self.port_number)
        if telemetry_msg is None:
            telemetry_msg = self.parent_drone.telemetry.get(bp.GenericServoTel)
            if telemetry_msg is None or telemetry_msg.servo.guest_port_number != self.port_number:
                return None
        return telemetry_msg

    def get_position(self) -> Optional[float]:
        """Get the current position of the servo.

        Returns:
            The position (0..1), or None if the drone has not reported it.
        """
        telemetry_msg = self._get_telemetry()
        if telemetry_msg is None:
            return None
        return telemetry_msg.servo.value

    def get_set_point(self) -> Optional[float]:
        """Get the position the servo is moving towards.

        Returns:
            The commanded position (0..1), or None if the drone has not reported it.
        """
        telemetry_msg = self._get_telemetry()
        if telemetry_msg is None:
            return None
        return telemetry_msg.set_point

    def set_angle(self, angle: float) -> None:
        """Set the position of the servo from an angle in degrees.

        Deprecated, the servo takes a position and not an angle. Use
        [`set_position`][blueye.sdk.guestport.GenericServo.set_position]. -90 maps to 0, 0 to
        0.5 and 90 to 1, which is what the old degree calls drove the servo to.

        Args:
            angle (float): The angle (-90..90), mapped linearly onto the 0..1 position.

        Raises:
            ValueError: If the angle is not within the allowed range.
        """
        warnings.warn(
            "`GenericServo.set_angle` is deprecated and will be removed in the next major "
            "version. Use `GenericServo.set_position()` with a 0..1 position instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        if not self.min_angle <= angle <= self.max_angle:
            raise ValueError(
                f"Angle must be between {self.min_angle} and {self.max_angle} degrees."
            )
        self.set_position((angle - self.min_angle) / (self.max_angle - self.min_angle))

    def get_angle(self) -> Optional[float]:
        """Get the current position of the servo as an angle in degrees.

        Deprecated, the servo reports a position and not an angle. Use
        [`get_position`][blueye.sdk.guestport.GenericServo.get_position]. Position 0 maps to
        -90, 0.5 to 0 and 1 to 90.

        Returns:
            The angle (-90..90), or None if the drone has not reported the position.
        """
        warnings.warn(
            "`GenericServo.get_angle` is deprecated and will be removed in the next major "
            "version. Use `GenericServo.get_position()`, which returns the 0..1 position.",
            DeprecationWarning,
            stacklevel=2,
        )
        position = self.get_position()
        if position is None:
            return None
        return self.min_angle + position * (self.max_angle - self.min_angle)


class SkidServo(Peripheral):
    """
    Represents the tilt servo for a multibeam sonar.

    Covers the skid-mounted servo (first and second generation), which tilts ±28 degrees, and the
    head-mounted multibeam servo, which tilts ±45 degrees. The drone drives all of them through
    the same control message, so one class serves all three; `min_angle` and `max_angle` give
    the range of the connected servo.
    """

    _ANGLE_LIMITS = {
        bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUEYE_MULTIBEAM_SERVO: 28,
        bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUEYE_MULTIBEAM_SERVO_V2: 28,
        bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUEYE_MULTIBEAM_HEAD_SERVO: 45,
    }

    def __init__(
        self, parent_drone: "Drone", port_number: bp.GuestPortNumber, device: bp.GuestPortDevice
    ):
        """Initialize the SkidServo class.

        Args:
            parent_drone (Drone): The parent drone instance.
            port_number (bp.GuestPortNumber): The guest port number.
            device (bp.GuestPortDevice): The guest port device.
        """
        limit = self._ANGLE_LIMITS.get(device.device_id, 28)
        self.max_angle = limit
        self.min_angle = -limit
        Peripheral.__init__(self, parent_drone, port_number, device)

    def set_angle(self, angle: float) -> None:
        """Set the angle of the multibeam servo.

        Args:
            angle (float): The angle to set for the servo in degrees, within `min_angle` and
                `max_angle` (±28 for the skid servos, ±45 for the head servo).

        Raises:
            ValueError: If the angle is not within the allowed range.
        """
        if not self.min_angle <= angle <= self.max_angle:
            raise ValueError(
                f"Angle must be between {self.min_angle} and {self.max_angle} degrees."
            )
        self.parent_drone._ctrl_client.set_multibeam_servo_angle(angle)

    def get_angle(self) -> float | None:
        """Get the current angle of the multibeam servo.

        Returns:
            The current angle of the servo in degrees. None if telemetry is not available.
        """
        telemetry_msg = self.parent_drone.telemetry.get(bp.MultibeamServoTel)
        if telemetry_msg is None:
            return None
        else:
            return telemetry_msg.servo.angle

    def get_set_point(self) -> float | None:
        """Get the angle the multibeam servo is moving towards.

        Returns:
            The commanded angle in degrees. None if telemetry is not available.
        """
        telemetry_msg = self.parent_drone.telemetry.get(bp.MultibeamServoTel)
        if telemetry_msg is None:
            return None
        else:
            return telemetry_msg.set_point


@dataclass(frozen=True)
class MultibeamLimits:
    """What one multibeam sonar model accepts in its configuration.

    The values are the ones the Blueye app holds its settings page to.
    """

    dual_frequency: bool
    """Whether the sonar has a high frequency mode next to the low one."""
    low_frequency_range: Tuple[float, float]
    """Shortest and longest range in metres in low frequency mode."""
    high_frequency_range: Tuple[float, float]
    """Shortest and longest range in metres in high frequency mode.

    The same as `low_frequency_range` on a sonar with one frequency."""
    beams: Tuple[bp.MultibeamConfig.MaximumNumberOfBeams, ...]
    """The beam counts the sonar can be limited to, lowest first."""
    gain_boost: bool
    """Whether the sonar has gain boost, which only the Blueprint Subsea sonars do."""

    def range_for(self, frequency_mode: bp.MultibeamFrequencyMode) -> Tuple[float, float]:
        """Shortest and longest range in metres for a frequency mode.

        Args:
            frequency_mode (bp.MultibeamFrequencyMode): The frequency mode.

        Returns:
            The limits of the high frequency mode for `MULTIBEAM_FREQUENCY_MODE_HIGH_FREQUENCY`,
            and of the low frequency mode for every other value.
        """
        if frequency_mode == bp.MultibeamFrequencyMode.MULTIBEAM_FREQUENCY_MODE_HIGH_FREQUENCY:
            return self.high_frequency_range
        return self.low_frequency_range


_BEAMS = bp.MultibeamConfig.MaximumNumberOfBeams


def _oculus(low: Tuple[float, float], high: Optional[Tuple[float, float]], *beams):
    return MultibeamLimits(high is not None, low, high or low, beams, gain_boost=True)


def _gemini(low: Tuple[float, float], *beams):
    return MultibeamLimits(False, low, low, beams, gain_boost=False)


MULTIBEAM_LIMITS: Dict[bp.GuestPortDeviceID, MultibeamLimits] = {
    bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUEPRINT_SUBSEA_OCULUS_M750D: _oculus(
        (0.1, 120),
        (0.1, 40),
        _BEAMS.MAXIMUM_NUMBER_OF_BEAMS_MAX_256,
        _BEAMS.MAXIMUM_NUMBER_OF_BEAMS_MAX_512,
    ),
    bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUEPRINT_SUBSEA_OCULUS_M1200D: _oculus(
        (0.1, 40),
        (0.1, 10),
        _BEAMS.MAXIMUM_NUMBER_OF_BEAMS_MAX_256,
        _BEAMS.MAXIMUM_NUMBER_OF_BEAMS_MAX_512,
    ),
    bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUEPRINT_SUBSEA_OCULUS_M3000D: _oculus(
        (0.1, 30),
        (0.1, 5),
        _BEAMS.MAXIMUM_NUMBER_OF_BEAMS_MAX_256,
        _BEAMS.MAXIMUM_NUMBER_OF_BEAMS_MAX_512,
    ),
    bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUEPRINT_SUBSEA_OCULUS_C550D: _oculus(
        (0.2, 100), (0.2, 30), _BEAMS.MAXIMUM_NUMBER_OF_BEAMS_MAX_256
    ),
    bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUEPRINT_SUBSEA_OCULUS_M370S: _oculus(
        (0.2, 200), None, _BEAMS.MAXIMUM_NUMBER_OF_BEAMS_MAX_256
    ),
    bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_TRITECH_GEMINI_720IM: _gemini(
        (0.2, 50), _BEAMS.MAXIMUM_NUMBER_OF_BEAMS_MAX_128
    ),
    bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_TRITECH_GEMINI_720IK: _gemini(
        (0.1, 120), _BEAMS.MAXIMUM_NUMBER_OF_BEAMS_MAX_512
    ),
    bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_TRITECH_GEMINI_MICRON: _gemini(
        (1.0, 50), _BEAMS.MAXIMUM_NUMBER_OF_BEAMS_MAX_128
    ),
}
"""Configuration limits for each multibeam sonar the drone supports, by guest port device ID."""


class Multibeam(Peripheral):
    """
    Represents a multibeam sonar connected to a guest port on the Blueye drone.

    Covers the Blueprint Subsea Oculus M750d, M1200d, M3000d, C550d and M370s and the Tritech
    Gemini 720im, 720ik and Micron. The sonar is off until it is activated, and
    [`limits`][blueye.sdk.guestport.Multibeam.limits] holds what the connected model accepts.
    """

    # How long a configuration sent from this object counts over the reported one. The drone
    # publishes the configuration when it changes, so right after a command the report can
    # predate it, and a second change built on that report would undo the first.
    _COMMAND_WINDOW = 2.0

    _CONFIG_FIELDS = (
        "frequency_mode",
        "ping_rate",
        "gamma_correction",
        "gain_assist",
        "gain_boost",
        "maximum_number_of_beams",
        "range_",
        "gain",
        "salinity",
        "bandwidth_limit",
    )

    def __init__(
        self, parent_drone: "Drone", port_number: bp.GuestPortNumber, device: bp.GuestPortDevice
    ):
        """Initialize the Multibeam class.

        Args:
            parent_drone (Drone): The parent drone instance.
            port_number (bp.GuestPortNumber): The guest port number.
            device (bp.GuestPortDevice): The guest port device.
        """
        Peripheral.__init__(self, parent_drone, port_number, device)
        self.limits: MultibeamLimits = MULTIBEAM_LIMITS[device.device_id]
        """The configuration limits of the connected sonar model."""
        self._commanded_config: Optional[bp.MultibeamConfig] = None
        self._config_commanded_at: Optional[float] = None

    def get_default_config(self) -> bp.MultibeamConfig:
        """Get the configuration the Blueye app starts a sonar of this model with.

        Low frequency, 3 m range, normal ping rate, no gain, gamma correction 0.5, the highest
        beam count the model has up to 512, salt water and a 10 Mbit/s bandwidth limit.

        Returns:
            A new configuration message, which can be changed and passed to
            [`activate`][blueye.sdk.guestport.Multibeam.activate].
        """
        return self._clamp(
            bp.MultibeamConfig(
                frequency_mode=bp.MultibeamFrequencyMode.MULTIBEAM_FREQUENCY_MODE_LOW_FREQUENCY,
                ping_rate=bp.MultibeamConfig.PingRate.PING_RATE_NORMAL,
                gamma_correction=0.5,
                maximum_number_of_beams=_BEAMS.MAXIMUM_NUMBER_OF_BEAMS_MAX_512,
                range_=3.0,
                gain=0.0,
                salinity=37.5,
                bandwidth_limit=10,
            )
        )

    def _clamp(self, config: bp.MultibeamConfig) -> bp.MultibeamConfig:
        """A copy of a configuration held to what the connected sonar accepts."""
        Mode = bp.MultibeamFrequencyMode
        clamped = bp.MultibeamConfig(config)
        for name in ("range_", "gain", "gamma_correction", "salinity"):
            if math.isnan(getattr(clamped, name)):
                raise ValueError(f"The multibeam {name.rstrip('_')} cannot be NaN")

        if clamped.frequency_mode == Mode.MULTIBEAM_FREQUENCY_MODE_UNSPECIFIED or (
            clamped.frequency_mode == Mode.MULTIBEAM_FREQUENCY_MODE_HIGH_FREQUENCY
            and not self.limits.dual_frequency
        ):
            clamped.frequency_mode = Mode.MULTIBEAM_FREQUENCY_MODE_LOW_FREQUENCY
        if clamped.ping_rate == bp.MultibeamConfig.PingRate.PING_RATE_UNSPECIFIED:
            clamped.ping_rate = bp.MultibeamConfig.PingRate.PING_RATE_NORMAL

        shortest, longest = self.limits.range_for(clamped.frequency_mode)
        clamped.range_ = min(max(clamped.range_, shortest), longest)
        clamped.gain = min(max(clamped.gain, 0.0), 1.0)
        clamped.gamma_correction = min(max(clamped.gamma_correction, 0.0), 1.0)
        clamped.salinity = max(clamped.salinity, 0.0)
        clamped.bandwidth_limit = min(clamped.bandwidth_limit, 255)

        beams = self.limits.beams
        if clamped.maximum_number_of_beams == _BEAMS.MAXIMUM_NUMBER_OF_BEAMS_UNSPECIFIED:
            clamped.maximum_number_of_beams = beams[-1]
        else:
            clamped.maximum_number_of_beams = min(
                max(clamped.maximum_number_of_beams, beams[0]), beams[-1]
            )
        if not self.limits.gain_boost:
            clamped.gain_boost = False
        clamped.device_id = self.device_id

        changed = [
            f"{name.rstrip('_')} {getattr(config, name)!r} to {getattr(clamped, name)!r}"
            for name in self._CONFIG_FIELDS
            if getattr(config, name) != getattr(clamped, name)
        ]
        if changed:
            logger.info(f"Multibeam configuration held to what {self.name} accepts: {changed}")
        return clamped

    def _base_config(self) -> bp.MultibeamConfig:
        """The configuration a change starts from.

        What this object sent in the last two seconds, else what the drone reports, else what
        this object sent last, else the default.
        """
        fresh = (
            self._config_commanded_at is not None
            and time.monotonic() - self._config_commanded_at < self._COMMAND_WINDOW
        )
        if fresh:
            return self._commanded_config
        reported = self.get_config()
        if reported is not None:
            return reported
        if self._commanded_config is not None:
            return self._commanded_config
        return self.get_default_config()

    def _remember(self, config: bp.MultibeamConfig):
        # A copy, so that the caller changing the message it got back changes nothing here
        self._commanded_config = bp.MultibeamConfig(config)
        self._config_commanded_at = time.monotonic()

    def activate(self, config: Optional[bp.MultibeamConfig] = None):
        """Start the sonar.

        A sonar that is already running keeps running. The drone takes the configuration of
        an activation only when it starts the sonar, so the configuration is sent as a change
        as well, which is what reaches a sonar that was running.

        Args:
            config (bp.MultibeamConfig, optional): The configuration to start with. Left out,
                the sonar starts with the configuration the drone last reported, or with
                [`get_default_config`][blueye.sdk.guestport.Multibeam.get_default_config] if it
                has not reported one. Values outside what the connected sonar accepts are
                held to [`limits`][blueye.sdk.guestport.Multibeam.limits].

        Raises:
            ValueError: If the range, gain, gamma correction or salinity is NaN.
        """
        config = self._clamp(config if config is not None else self._base_config())
        self._remember(config)
        self.parent_drone._ctrl_client.activate_multibeam(config)
        self.parent_drone._ctrl_client.set_multibeam_config(config)

    def deactivate(self):
        """Stop the sonar. A multibeam recording that is running stops with it."""
        self.parent_drone._ctrl_client.deactivate_multibeam()

    def set_config(self, **fields: Any) -> bp.MultibeamConfig:
        """Change the configuration of the sonar.

        Only the fields that are passed change. The others keep the value the drone last
        reported, or the value sent from this object in the last two seconds, since the drone
        reports a new configuration only after it has taken effect.

        Args:
            **fields: Fields of `blueye.protocol.MultibeamConfig`: `frequency_mode`,
                `ping_rate`, `gamma_correction` (0..1), `gain_assist`, `gain_boost`,
                `maximum_number_of_beams`, `range_` in metres (`range` is accepted as well),
                `gain` (0..1), `salinity` in parts per thousand and `bandwidth_limit` in
                Mbit/s. Values outside what the connected sonar accepts are held to
                [`limits`][blueye.sdk.guestport.Multibeam.limits]: the range to the limits
                of the frequency mode, the beam count to the counts the model has, high
                frequency to low on a sonar with one frequency, and gain boost to off on a
                Tritech sonar.

        Returns:
            The configuration that was sent, after the limits were applied.

        Raises:
            TypeError: If a keyword is not a configuration field.
            ValueError: If the range, gain, gamma correction or salinity is NaN.
        """
        if "range" in fields:
            if "range_" in fields:
                raise TypeError("Pass either range or range_, not both")
            fields["range_"] = fields.pop("range")
        unknown = sorted(set(fields) - set(self._CONFIG_FIELDS))
        if unknown:
            raise TypeError(
                f"Not a multibeam configuration field: {', '.join(unknown)}. The fields are "
                f"{', '.join(self._CONFIG_FIELDS)}"
            )
        config = bp.MultibeamConfig(self._base_config())
        for name, value in fields.items():
            setattr(config, name, value)
        config = self._clamp(config)
        self._remember(config)
        self.parent_drone._ctrl_client.set_multibeam_config(config)
        return config

    def get_config(self) -> Optional[bp.MultibeamConfig]:
        """Get the configuration the sonar runs with, as the drone reports it.

        Returns:
            The configuration, or None if the drone has not reported one.
        """
        telemetry_msg = self.parent_drone.telemetry.get(bp.MultibeamConfigTel)
        if telemetry_msg is None:
            return None
        return telemetry_msg.config

    def get_discovery(self) -> Optional[bp.MultibeamDiscovery]:
        """Get what the drone knows about the sonar on its network.

        The message carries whether the sonar driver is enabled, the sonar's IP address,
        serial number and firmware version, and its error flags: overheating, out of water
        (Tritech) and `connected_to_another_client`, which is set while another computer has
        taken the sonar and `connected_ip` then names it.

        Returns:
            The discovery message, or None if the drone has not reported one.
        """
        telemetry_msg = self.parent_drone.telemetry.get(bp.MultibeamDiscoveryTel)
        if telemetry_msg is None:
            return None
        return telemetry_msg.discovery

    def is_enabled(self) -> Optional[bool]:
        """Check whether the sonar is running.

        The drone reports the sonar as enabled while its connection to the sonar is up, so
        this turns true a moment after
        [`activate`][blueye.sdk.guestport.Multibeam.activate], once the sonar has answered.

        Returns:
            True while the drone has the sonar running, False while it has not, or None if
            the drone has not reported the sonar.
        """
        discovery = self.get_discovery()
        if discovery is None:
            return None
        return discovery.enabled

    def is_recording(self) -> Optional[bool]:
        """Check whether the drone is recording the sonar.

        Returns:
            True while a multibeam recording runs, False while none does, or None if the drone
            has not reported its recording state.
        """
        record_state_tel = self.parent_drone.telemetry.get(bp.RecordStateTel)
        if record_state_tel is None:
            return None
        return record_state_tel.record_state.multibeam_is_recording

    def get_recording_storage_location(self) -> Optional[bp.StorageLocation]:
        """Get where the drone writes the current sonar recording.

        Needs Blunux 4.6. Older drones record to their internal storage and report
        unspecified.

        Returns:
            `STORAGE_LOCATION_INTERNAL` or `STORAGE_LOCATION_REMOVABLE` while a multibeam
            recording runs, `STORAGE_LOCATION_UNSPECIFIED` while none does, or None if the
            drone has not reported its recording state.
        """
        record_state_tel = self.parent_drone.telemetry.get(bp.RecordStateTel)
        if record_state_tel is None:
            return None
        return record_state_tel.record_state.multibeam_storage_location

    def get_recording_fps(self) -> Optional[float]:
        """Get the ping rate of the sonar recording.

        Returns:
            The pings per second of the current recording, -1 while none runs, or None if
            the drone has not reported its recording state.
        """
        record_state_tel = self.parent_drone.telemetry.get(bp.RecordStateTel)
        if record_state_tel is None:
            return None
        return record_state_tel.record_state.multibeam_fps

    def add_ping_callback(
        self,
        callback: Callable[[str, bp.MultibeamPingTel], None],
        raw: bool = False,
        **kwargs: Any,
    ) -> str:
        """Register a function to call with every sonar ping.

        The sonar driver publishes `MultibeamPingTel` on a port of its own, which the SDK
        listens to while a multibeam sonar is discovered. This is the same as
        [`add_msg_callback`][blueye.sdk.drone.Telemetry.add_msg_callback] with
        `[blueye.protocol.MultibeamPingTel]` as the filter.

        A ping holds a few hundred kilobytes and the sonar sends up to 40 a second, so the
        callback should return quickly. While it is busy the SDK keeps two pings waiting and
        the drone drops the ones after that.

        Args:
            callback (Callable[[str, bp.MultibeamPingTel], None]): Called with the message type
                name and the message, on the thread that receives the pings.
            raw (bool, optional): Pass the serialized message instead of the deserialized one.
            **kwargs: Additional keyword arguments to pass to the callback.

        Returns:
            The ID of the callback, for
            [`remove_ping_callback`][blueye.sdk.guestport.Multibeam.remove_ping_callback].
        """
        return self.parent_drone.telemetry.add_msg_callback(
            [bp.MultibeamPingTel], callback, raw=raw, **kwargs
        )

    def remove_ping_callback(self, callback_id: str):
        """Remove a ping callback.

        Args:
            callback_id (str): The ID `add_ping_callback` returned.
        """
        self.parent_drone.telemetry.remove_msg_callback(callback_id)

    def get_ping(self) -> Optional[bp.MultibeamPing]:
        """Get the latest sonar ping.

        `ping_data` holds `number_of_ranges` rows of `step` bytes, nearest range first, with
        one echo intensity for each of the `number_of_beams` bearings in `bearings`.

        Returns:
            The ping, or None if none has been received in this connection.
        """
        telemetry_msg = self.parent_drone.telemetry.get(bp.MultibeamPingTel)
        if telemetry_msg is None:
            return None
        return telemetry_msg.ping

    def get_color_filter(self) -> Optional[bytes]:
        """Get the colour palette the drone renders the sonar image with.

        The X3 Ultra and X7 render the sonar image and stream it, see
        [Live video streams](../../../video/streams.md). The palette is a lookup table from
        echo intensity to colour: 768 bytes, a red, a green and a blue byte for each of the
        256 intensities.

        Returns:
            The palette, or None while none is set and the image is greyscale.

        Raises:
            RuntimeError: If the connected drone is running a Blunux version older than 5.2.
        """
        self.parent_drone._verify_required_blunux_version("5.2")
        rgb = self.parent_drone._req_rep_client.get_multibeam_color_filter().rgb
        return rgb if rgb else None

    def set_color_filter(self, rgb: bytes):
        """Set the colour palette the drone renders the sonar image with.

        The drone keeps the palette in memory until it restarts, and every client that watches
        the sonar stream sees it. A palette cannot be removed again: the drone ignores an empty
        one, so go back to greyscale by setting a palette where the three bytes of each
        intensity are equal. The ping data in `MultibeamPingTel` and in multibeam recordings is
        not changed by it.

        Args:
            rgb (bytes): 768 bytes: a red, a green and a blue byte for each of the 256 echo
                intensities, weakest echo first.

        Raises:
            ValueError: If the palette is not 768 bytes long.
            RuntimeError: If the connected drone is running a Blunux version older than 5.2.
        """
        self.parent_drone._verify_required_blunux_version("5.2")
        rgb = bytes(rgb)
        if len(rgb) != 768:
            raise ValueError(
                f"The palette must be 768 bytes, 256 red, green and blue triplets, got {len(rgb)}"
            )
        self.parent_drone._req_rep_client.set_multibeam_color_filter(rgb)


def device_to_peripheral(
    parent_drone: "Drone", port_number: bp.GuestPortNumber, device: bp.GuestPortDevice
) -> Peripheral:
    """Convert a device to its corresponding peripheral class.

    Args:
        parent_drone (Drone): The parent drone instance.
        port_number (bp.GuestPortNumber): The guest port number.
        device (bp.GuestPortDevice): The guest port device.

    Returns:
        The corresponding peripheral class instance.
    """
    logger.debug(f"Found a {device.name} at port {port_number}")
    if device.device_id == bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUEYE_CAM:
        peripheral = GuestPortCamera(parent_drone, port_number, device)
    elif (
        device.device_id == bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUEYE_LIGHT
        or device.device_id == bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUEYE_LIGHT_PAIR
        or device.device_id == bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUE_ROBOTICS_LUMEN
    ):
        peripheral = GuestPortLight(parent_drone, port_number, device)
    elif (
        device.device_id == bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUE_ROBOTICS_NEWTON
        or device.device_id
        == bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUE_ROBOTICS_DETACHABLE_NEWTON
        or device.device_id == bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUEPRINT_LAB_REACH_ALPHA
    ):
        peripheral = Gripper(parent_drone, port_number, device)
    elif (
        device.device_id == bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUEYE_SCALING_LASER
        or device.device_id == bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_LASER_TOOLS_SEA_BEAM
        or device.device_id == bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_SPOT_X_LASER_SCALERS
    ):
        peripheral = Laser(parent_drone, port_number, device)
    elif device.device_id == bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUEYE_GENERIC_SERVO:
        peripheral = GenericServo(parent_drone, port_number, device)
    elif device.device_id in SkidServo._ANGLE_LIMITS:
        peripheral = SkidServo(parent_drone, port_number, device)
    elif device.device_id in MULTIBEAM_LIMITS:
        peripheral = Multibeam(parent_drone, port_number, device)
    else:
        peripheral = Peripheral(parent_drone, port_number, device)
    return peripheral
