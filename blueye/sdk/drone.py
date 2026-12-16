#!/usr/bin/env python3
from __future__ import annotations

import atexit
import collections
import logging
import time
import weakref
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional

import blueye.protocol
import google.protobuf.any_pb2
import google.protobuf.empty_pb2
import proto
import requests
from packaging import version

from .battery import Battery
from .camera import Camera
from .connection import (
    CtrlClient,
    ReqRepClient,
    TelemetryClient,
    WatchdogPublisher,
    message_type_name,
)
from .constants import (
    EVENT_DRIVEN_TELEMETRY,
    IMU_ERROR_FLAGS,
    JETSON_MODELS,
    MINIMUM_BLUNUX_VERSION,
)
from .guestport import (
    GenericServo,
    Gripper,
    GuestPort,
    GuestPortCamera,
    GuestPortLight,
    Laser,
    Peripheral,
    SkidServo,
    connector_info_to_guest_port,
)
from .cv_models import CvModels
from .logs import LegacyLogs, Logs
from .mission import Mission
from .motion import Motion
from .utils import (
    UnknownMessageTypeError,
    check_latitude_longitude,
    deprecated_property,
    describe_enum,
    deserialize_any_to_message,
    is_scalar_type,
)

logger = logging.getLogger(__name__)


class Config:
    """Handles the configuration settings for the Blueye drone."""

    def __init__(self, parent_drone: "Drone"):
        """Initialize the Config class.

        Args:
            parent_drone (Drone): The parent drone instance.
        """
        self._parent_drone = parent_drone
        self._water_density: Optional[float] = None

    def get_water_density(self) -> Optional[float]:
        """Get the water density this SDK instance last sent to the drone.

        The drone does not report the density it uses, and the Blueye app sends its own value
        whenever it takes control, so the drone's value cannot be read here. This method returns
        what `set_water_density` sent, or `None` if nothing has been sent in this session.

        The drone starts with salt water, 1025 grams per liter, until a client sets another value.

        Returns:
            The water density in grams per liter last set through this object, or `None`.
        """
        return self._water_density

    def set_water_density(self, density: float):
        """Set the water density the drone uses to convert pressure to depth.

        The drone starts with salt water, 1025 grams per liter. The Blueye app sends the salinity
        chosen by the pilot each time it takes control, so a value set here lasts until the app
        or another client sends a new one. The drone rescales its current depth reading when the
        density changes.

        The [WaterDensities][blueye.sdk.constants.WaterDensities] class contains typical densities
        for salty-, brackish-, and fresh water (these are the same values that the Blueye app uses).

        Args:
            density (float): The water density in grams per liter.
        """
        self._parent_drone._ctrl_client.set_water_density(density)
        self._water_density = density

    water_density = deprecated_property("get_water_density", "set_water_density")

    def set_drone_time(self, time: int):
        """Set the system time for the drone.

        This method is used to set the system time for the drone. The argument `time` is expected to
        be a Unix timestamp (i.e., the number of seconds since the epoch).

        Args:
            time (int): The Unix timestamp to set.
        """
        self._parent_drone._req_rep_client.sync_time(time)


class _NoConnectionClient:
    """A client that raises a ConnectionError if you use any of its functions."""

    def __getattr__(self, name):
        def method(*args, **kwargs):
            raise ConnectionError(
                "The connection to the drone is not established, "
                "try calling the connect method before retrying"
            )

        return method


# How many notifications a notification callback remembers to recognise the drone's repeats
_NOTIFICATIONS_REMEMBERED = 256

# Seconds a notification callback holds notifications back while it waits for the drone's clock
_DRONE_TIME_WAIT = 3.0

_EVENT_DRIVEN_TELEMETRY_NAMES = frozenset(message_type_name(msg) for msg in EVENT_DRIVEN_TELEMETRY)


class Telemetry:
    """Handles the telemetry messages for the Blueye drone."""

    def __init__(self, parent_drone: "Drone"):
        """Initialize the Telemetry class.

        Args:
            parent_drone (Drone): The parent drone instance.
        """
        self._parent_drone = parent_drone

    @staticmethod
    def _check_frequency(frequency: float):
        """Reject a frequency the drone would refuse before sending the request."""
        if not 0 < frequency <= 100:
            raise ValueError(
                f"Frequency must be greater than 0 and at most 100 Hz, got {frequency}"
            )

    def set_msg_publish_frequency(self, msg: proto.message.Message, frequency: float):
        """Set the publishing frequency of a specific telemetry message.

        The drone has one telemetry publisher shared by every connected client, so the new rate
        also applies to the Blueye app and any other SDK client, and it stays in effect until the
        drone reboots. Set the rate back before exiting if other clients depend on it.

        Only messages the drone publishes on a timer have a publish frequency. The messages in
        [`EVENT_DRIVEN_TELEMETRY`][blueye.sdk.constants.EVENT_DRIVEN_TELEMETRY] are published
        when their data arrives, and messages from peripherals are only published while the
        peripheral is connected.

        Args:
            msg (proto.message.Message): The message to set the frequency of. Needs to be one of the
                                         messages in blueye.protocol that end in Tel, e.g.,
                                         blueye.protocol.DepthTel.
            frequency (float): The frequency in Hz. Must be greater than 0 and at most 100.

        Raises:
            ValueError: If the frequency is not greater than 0 and at most 100 Hz.
            RuntimeError:
                If the drone refuses to change the frequency, because the message is published
                when its data arrives rather than on a timer, or because the connected drone does
                not publish it.
        """
        self._check_frequency(frequency)
        resp = self._parent_drone._req_rep_client.set_telemetry_msg_publish_frequency(
            msg, frequency
        )
        if not resp.success:
            name = message_type_name(msg)
            if name in _EVENT_DRIVEN_TELEMETRY_NAMES:
                raise RuntimeError(
                    f"The drone publishes {name} when its data arrives, not on a timer, so its "
                    "publish frequency cannot be changed"
                )
            raise RuntimeError(
                f"The drone could not change the publish frequency of {name}. Either it is not a "
                "telemetry message, or this drone does not publish it: messages from peripherals "
                "are only published while the peripheral is connected"
            )

    def set_msg_log_frequency(self, msg: proto.message.Message, frequency: float):
        """Set how often a specific telemetry message is written to the dive log.

        The log frequency is independent of the publish frequency, so a message can be logged at a
        higher rate than it is published to clients, or the other way around. Like the publish
        frequency it is shared by every client and stays in effect until the drone reboots, with
        one exception: on the X3 Ultra and X7 a multibeam recording raises the log rate of
        `PositionEstimateTel`, `AttitudeTel`, `CalibratedImuTel`, `CalibratedImuHpTel`,
        `DepthTel` and `AltitudeTel` while it runs and restores their defaults when it stops,
        which replaces a rate set here for those six.

        Args:
            msg (proto.message.Message): The message to set the log frequency of. Needs to be one
                                         of the messages in blueye.protocol that end in Tel, e.g.,
                                         blueye.protocol.Imu1Tel.
            frequency (float): The frequency in Hz. Must be greater than 0 and at most 100.

        Raises:
            ValueError: If the frequency is not greater than 0 and at most 100 Hz.
            RuntimeError:
                If the connected drone is running a Blunux version older than 5.1.0, or if the
                drone refuses to change the log frequency, because the connected drone does not
                publish the message or logs it as its data arrives rather than on a timer.
        """
        self._parent_drone._verify_required_blunux_version("5.1.0")
        self._check_frequency(frequency)
        resp = self._parent_drone._req_rep_client.set_telemetry_msg_log_frequency(msg, frequency)
        if not resp.success:
            name = message_type_name(msg)
            raise RuntimeError(
                f"The drone could not change the log frequency of {name}. Either this drone does "
                "not publish it, or it is logged when its data arrives rather than on a timer"
            )

    def add_msg_callback(
        self,
        msg_filter: List[proto.message.Message],
        callback: Callable[[str, proto.message.Message], None],
        raw: bool = False,
        **kwargs: Dict[str, Any],
    ) -> str:
        """Register a telemetry message callback.

        The callback is called each time a message of the type is received.

        Args:
            msg_filter (List[proto.message.Message]):
                A list of message types to register the callback for. E.g.,
                `[blueye.protocol.DepthTel, blueye.protocol.Imu1Tel]`. If the list is empty, the
                callback will be registered for all message types.
            callback (Callable[[str, proto.message.Message], None]):
                The callback function. It should be minimal and return as fast as possible to not
                block the telemetry communication. It is called with two arguments, the message
                type name and the message object. An exception raised by the callback is logged
                and otherwise ignored, so it does not stop the telemetry thread or the other
                callbacks.
            raw (bool, optional):
                Pass the raw data instead of the deserialized message to the callback function.
            **kwargs:
                Additional keyword arguments to pass to the callback function.

        Returns:
            The UUID of the callback.
        """
        uuid_hex = self._parent_drone._telemetry_watcher.add_callback(
            msg_filter, callback, raw, **kwargs
        )
        return uuid_hex

    def remove_msg_callback(self, callback_id: str) -> Optional[str]:
        """Remove a telemetry message callback.

        Args:
            callback_id (str): The callback ID from when the callback was registered.
        """
        self._parent_drone._telemetry_watcher.remove_callback(callback_id)

    def get(
        self, msg_type: proto.message.Message, deserialize=True
    ) -> Optional[proto.message.Message | bytes]:
        """Get the latest telemetry message of the specified type.

        Args:
            msg_type (proto.message.Message):
                The message type to get. E.g., blueye.protocol.DepthTel.
            deserialize (bool, optional):
                If True, the message will be deserialized before being returned. If False, the raw
                bytes will be returned.

        Returns:
            The latest message of the specified type, or None if no message has been received yet.
        """
        try:
            msg = self._parent_drone._telemetry_watcher.get(msg_type)
        except KeyError:
            msg = self._parent_drone._req_rep_client.get_telemetry_msg(msg_type).payload.value
            if msg == b"":
                return None
        if deserialize:
            return msg_type.deserialize(msg)
        else:
            return msg


# The drones that are connected right now, so that the interpreter can disconnect them on exit.
# A weak set, so a dropped Drone object is not kept alive by it.
_connected_drones: "weakref.WeakSet[Drone]" = weakref.WeakSet()


def _disconnect_at_exit():
    """Zero the thrusters and disconnect every drone still connected when the interpreter exits.

    A script that ends without disconnecting, through an exception or Ctrl-C, would otherwise
    leave its last motion input on the drone. The drone keeps it until its watchdog times out,
    and on a handover to another client it does not.
    """
    for drone in list(_connected_drones):
        try:
            drone.disconnect()
        except Exception as e:  # The interpreter is going down, there is nothing else to do
            logger.warning(f"Could not disconnect from the drone at exit: {e}")


atexit.register(_disconnect_at_exit)


class Drone:
    """A class providing an interface to a Blueye drone's functions.

    Automatically connects to the drone using the default IP when instantiated. This behavior can
    be disabled by setting `auto_connect=False`.
    """

    def __init__(
        self,
        ip="192.168.1.101",
        auto_connect=True,
        timeout=10,
        disconnect_other_clients=False,
        connect_as_observer=False,
        **connect_args: Dict[str, Any],
    ):
        """Initialize the Drone class.

        Args:
            ip (str, optional):
                The IP address of the drone.
            auto_connect (bool, optional):
                Whether to automatically connect to the drone.
            timeout (int, optional):
                The timeout for the connection attempt.
            disconnect_other_clients (bool, optional):
                Whether to disconnect other clients.
            connect_as_observer (bool, optional):
                Whether to connect as an observer.
            **connect_args:
                Additional keyword arguments to pass to the [`connect`][blueye.sdk.drone.Drone.connect]
                method.
        """
        self._ip = ip
        self.camera = Camera(self, is_guestport_camera=False)
        """The main camera: recording, pictures and camera parameters.

        See [`Camera`][blueye.sdk.camera.Camera]. Camera tilt is under `camera.tilt`
        ([`Tilt`][blueye.sdk.camera.Tilt]) and the video overlay under `camera.overlay`
        ([`Overlay`][blueye.sdk.camera.Overlay])."""
        self.motion = Motion(self)
        """Thruster input and the auto modes, see [`Motion`][blueye.sdk.motion.Motion]."""
        self.logs = Logs(self)
        """The dive logs stored on the drone, see [`Logs`][blueye.sdk.logs.Logs]."""
        self.legacy_logs = LegacyLogs(self)
        """Logs in the CSV format of Blunux versions before 3.0.

        See [`LegacyLogs`][blueye.sdk.logs.LegacyLogs]."""
        self.config = Config(self)
        """Drone time and water density, see [`Config`][blueye.sdk.drone.Config]."""
        self.battery = Battery(self)
        """Battery state, see [`Battery`][blueye.sdk.battery.Battery]."""
        self.telemetry = Telemetry(self)
        """Telemetry messages, callbacks and publish rates.

        See [`Telemetry`][blueye.sdk.drone.Telemetry]."""
        self.mission = Mission(self)
        """Loading and running missions, see [`Mission`][blueye.sdk.mission.Mission]."""
        self.cv_models = CvModels(self)
        """Computer vision models installed on the drone.

        See [`CvModels`][blueye.sdk.cv_models.CvModels]."""
        self.connected = False
        """Whether the drone is connected.

        True between a successful [`connect`][blueye.sdk.drone.Drone.connect] and
        [`disconnect`][blueye.sdk.drone.Drone.disconnect]."""
        self.client_id: int = None
        """The id the drone assigned to this client when connecting, `None` before that."""
        self.in_control: bool = False
        """Whether this client held control when it connected or last took control.

        Set by [`connect`][blueye.sdk.drone.Drone.connect] and
        [`take_control`][blueye.sdk.drone.Drone.take_control]. Not updated when the drone hands
        control to another client; compare
        [`get_client_in_control`][blueye.sdk.drone.Drone.get_client_in_control] with
        `client_id` for the current state."""
        # Set by connect() from the drone's HTTP drone_info. Declared here, without a value, so
        # the reference documents them; reading one before connecting raises AttributeError.
        self.features: List[str]
        """Optional hardware the drone reported when connecting, as a list of names.

        `"tilt"` on every model except the original Pioneer, `"gpdrone"` on drones with guest
        ports, and `"gplight"`, `"gpcam"` and `"gripper"` when such a device is attached. The
        [`Tilt`][blueye.sdk.camera.Tilt] methods raise `RuntimeError` without `"tilt"`. Not
        updated while connected. Empty when the drone could not read its hardware within its own
        5 s limit and answered with default information instead. Use
        [`peripherals`][blueye.sdk.drone.Drone.peripherals] for the attached devices."""
        self.software_version: str
        """The full Blunux version string, such as `"5.2.212-wrynose-jetson-dev"`.

        Set when connecting."""
        self.software_version_short: str
        """The Blunux version number without the build suffix, such as `"5.2.212"`.

        Set when connecting."""
        self.serial_number: str
        """The drone's serial number. Set when connecting."""
        self.uuid: str
        """The drone's hardware id. Set when connecting."""
        # The drone's persistent storage settings from drone_info, which say which media the
        # drone writes at all. None until read, and on drones that do not report them.
        self._storage_settings: Optional[Dict[str, bool]] = None
        # The drone's service list from drone_info, which carries its video stream URLs. None
        # until read, and on drones that do not report it.
        self._services: Optional[List[dict]] = None
        self._watchdog_publisher = _NoConnectionClient()
        self._telemetry_watcher = _NoConnectionClient()
        self._req_rep_client = _NoConnectionClient()
        self._ctrl_client = _NoConnectionClient()

        self.peripherals: Optional[List[Peripheral]] = None
        """The peripherals connected to the drone's guest ports.

        `None` until the drone has reported its guest ports (through `DroneInfoTel`), and an
        empty list when the drone reports no peripherals.

        The drone can report its guest ports after `connect()` returns, so the shortcuts below
        can still be `None` right after connecting. While `peripherals` is `None`, a `None`
        shortcut means "not reported yet" rather than "not attached". Every shortcut is `None`
        again after `disconnect()`."""
        self._guest_ports: Optional[List[GuestPort]] = None
        self.external_camera: Optional[GuestPortCamera] = None
        """Camera on a guest port, or `None` if none has been discovered.

        See [`peripherals`][blueye.sdk.drone.Drone.peripherals]."""
        self.external_light: Optional[GuestPortLight] = None
        """Light on a guest port, or `None` if none has been discovered.

        See [`peripherals`][blueye.sdk.drone.Drone.peripherals]."""
        self.gripper: Optional[Gripper] = None
        """Gripper on a guest port, or `None` if none has been discovered.

        See [`peripherals`][blueye.sdk.drone.Drone.peripherals]."""
        self.laser: Optional[Laser] = None
        """Scaling laser on a guest port, or `None` if none has been discovered.

        See [`peripherals`][blueye.sdk.drone.Drone.peripherals]."""
        self.servo: Optional[GenericServo] = None
        """Generic servo on a guest port, or `None` if none has been discovered.

        See [`peripherals`][blueye.sdk.drone.Drone.peripherals]."""
        self.skid_servo: Optional[SkidServo] = None
        """Multibeam (skid) servo on a guest port, or `None` if none has been discovered.

        See [`peripherals`][blueye.sdk.drone.Drone.peripherals]."""
        self._guest_ports_known = False
        self._drone_info_cb_id: Optional[str] = None
        # The drone publishes one GenericServoTel per guest port under the same message type, so
        # the telemetry store only keeps the last one. This keeps the latest per port, filled by
        # a callback that is registered while a generic servo is discovered.
        self._generic_servo_tel: Dict[
            blueye.protocol.GuestPortNumber, blueye.protocol.GenericServoTel
        ] = {}
        self._generic_servo_cb_id: Optional[str] = None

        if auto_connect is True:
            self.connect(
                timeout=timeout,
                disconnect_other_clients=disconnect_other_clients,
                connect_as_observer=connect_as_observer,
                **connect_args,
            )

    def _verify_required_blunux_version(self, requirement: str):
        """Verify that Blunux version is higher than requirement.

        Args:
            requirement (str): The required Blunux version.

        Raises:
            RuntimeError: If the Blunux version of the connected drone does not match or exceed the
                          requirement.
        """
        if version.parse(self.software_version_short) < version.parse(requirement):
            raise RuntimeError(
                f"Blunux version of connected drone is {self.software_version_short}. Version "
                f"{requirement} or higher is required."
            )

    def _verify_supported_blunux_version(self):
        """Refuse a drone that runs a Blunux version the SDK no longer supports.

        Raises:
            RuntimeError: If the drone runs a Blunux version older than `MINIMUM_BLUNUX_VERSION`.
        """
        if version.parse(self.software_version_short) < version.parse(MINIMUM_BLUNUX_VERSION):
            raise RuntimeError(
                f"The drone runs Blunux {self.software_version_short}, and this version of "
                f"blueye.sdk needs Blunux {MINIMUM_BLUNUX_VERSION} or newer. Update the drone "
                "with the Blueye app, or install blueye.sdk 2.9, which connects to Blunux 3.2 "
                "and newer."
            )

    def _update_drone_info(self, timeout: float = 3):
        """Request and store information about the connected drone.

        Args:
            timeout (float, optional): The timeout for the request.

        Raises:
            ConnectionError: If the connection to the drone could not be established.
        """
        response = self._fetch_drone_info(timeout)
        try:
            self.features = list(filter(None, response["features"].split(",")))
        except KeyError:
            # Drone versions older than 1.4.7 did not have this field.
            self.features = []
        self.software_version = response["sw_version"]
        self.software_version_short = self.software_version.split("-")[0]
        self.serial_number = response["serial_number"]
        self.uuid = response["hardware_id"]
        storage = response.get("persistent_storage")
        self._storage_settings = dict(storage) if isinstance(storage, dict) else None
        services = response.get("services")
        self._services = list(services) if isinstance(services, list) else None

    def _fetch_drone_info(self, timeout: float) -> dict:
        """The drone_info document from the drone's HTTP API.

        Raises:
            ConnectionError: If the drone does not answer with a JSON document in time.
        """
        try:
            response = requests.get(
                f"http://{self._ip}/diagnostics/drone_info", timeout=timeout
            ).json()
        except (requests.RequestException, ValueError) as e:
            raise ConnectionError("Could not establish connection with drone") from e
        if not isinstance(response, dict):
            raise ConnectionError("Could not establish connection with drone")
        return response

    def _media_is_enabled(self, kind: str) -> Optional[bool]:
        """Whether the drone writes a kind of media, per its persistent storage settings.

        The settings are read from drone_info when connecting. A disabled flag is checked again
        with a fresh request before it is reported, since the Blueye app can change the settings
        during a session. Returns None when the drone does not report the settings.

        Args:
            kind: `"videos"`, `"images"`, `"multibeam"` or `"binlog"`.
        """
        settings = self._storage_settings
        if settings is not None and settings.get(kind) is False:
            # Only the storage settings are taken from the fresh document, so a bad answer
            # cannot disturb the rest of what connect() read
            try:
                fresh = self._fetch_drone_info(timeout=1).get("persistent_storage")
            except ConnectionError:
                logger.debug("Could not refresh the storage settings, using the cached ones")
            else:
                if isinstance(fresh, dict):
                    self._storage_settings = settings = dict(fresh)
        if settings is None or kind not in settings:
            return None
        return bool(settings[kind])

    @staticmethod
    def _drone_info_callback(msg_type: str, msg: blueye.protocol.DroneInfoTel, drone: Drone):
        if not drone.connected:
            # A message that was already in flight when disconnect() ran
            return
        if msg.drone_info.gp._pb.ByteSize() != 0:
            drone._create_peripherals_from_drone_info(msg.drone_info.gp)
            # The guest ports are known, so the callback can go. If this ran before connect()
            # received the callback id, connect() removes it.
            if drone._drone_info_cb_id is not None:
                drone.telemetry.remove_msg_callback(drone._drone_info_cb_id)
                drone._drone_info_cb_id = None
        else:
            # The drone has reported, but without any guest port information. Drones without
            # guest ports never fill it in; a drone that is still discovering its peripherals
            # fills it in on a later message, so keep listening.
            drone._reset_peripherals(reported=True)

    def _reset_peripherals(self, reported: bool):
        """Forget every discovered peripheral.

        Args:
            reported (bool): `True` when the drone has reported that it has no peripherals, so
                `peripherals` becomes an empty list. `False` when nothing is known, so it
                becomes `None`.
        """
        self.peripherals = [] if reported else None
        self._guest_ports = [] if reported else None
        self._guest_ports_known = False
        self.external_camera = None
        self.external_light = None
        self.gripper = None
        self.laser = None
        self.servo = None
        self.skid_servo = None
        self._track_generic_servos(False)

    @staticmethod
    def _generic_servo_callback(msg_type: str, msg: blueye.protocol.GenericServoTel, drone: Drone):
        drone._generic_servo_tel[msg.servo.guest_port_number] = msg

    def _track_generic_servos(self, present: bool):
        """Keep the per-port servo telemetry callback registered only while a servo is present."""
        if present and self._generic_servo_cb_id is None:
            self._generic_servo_cb_id = self.telemetry.add_msg_callback(
                [blueye.protocol.GenericServoTel], Drone._generic_servo_callback, False, drone=self
            )
        elif not present and self._generic_servo_cb_id is not None:
            self.telemetry.remove_msg_callback(self._generic_servo_cb_id)
            self._generic_servo_cb_id = None
            self._generic_servo_tel = {}

    @staticmethod
    def _notification_value(notification: blueye.protocol.Notification) -> Any:
        """The decoded payload of a notification, see `add_notification_callback`."""
        payload: google.protobuf.any_pb2.Any = notification.value
        if payload.type_url == "":
            return None
        try:
            _, unpacked_msg = deserialize_any_to_message(payload)
        except UnknownMessageTypeError:
            # A payload type from a drone newer than blueye.protocol
            return None
        if isinstance(unpacked_msg, google.protobuf.empty_pb2.Empty):
            return None
        if is_scalar_type(unpacked_msg):
            return unpacked_msg.value
        return unpacked_msg

    @staticmethod
    def notification_callback(msg_type: str, msg: blueye.protocol.NotificationTel, drone: Drone):
        """Log a notification, the telemetry callback behind `log_notifications=True`."""
        level = msg.notification.level
        notification_type = msg.notification.type_

        # Ignore repeated notifications
        if drone._last_notification_timestamp == msg.notification.timestamp:
            return

        drone._last_notification_timestamp = msg.notification.timestamp

        # A drone running a newer Blunux than blueye.protocol can send a notification type this
        # build does not know; proto-plus hands those over as a plain int without a `name`.
        log_msg = f"{msg.notification.timestamp.astimezone()} - {describe_enum(notification_type)}"
        value = Drone._notification_value(msg.notification)
        if value is not None:
            log_msg += f": {value}"

        if level == blueye.protocol.NotificationLevel.NOTIFICATION_LEVEL_ERROR:
            logger.error(log_msg)
        elif level == blueye.protocol.NotificationLevel.NOTIFICATION_LEVEL_WARNING:
            logger.warning(log_msg)
        elif level == blueye.protocol.NotificationLevel.NOTIFICATION_LEVEL_INFO:
            logger.info(log_msg)
        else:
            logger.debug(log_msg)

    def add_notification_callback(
        self,
        callback: Callable[[blueye.protocol.Notification, Any], None],
        types: Optional[Iterable[blueye.protocol.NotificationType | int]] = None,
        levels: Optional[Iterable[blueye.protocol.NotificationLevel | int]] = None,
    ) -> str:
        """Call a function for each new notification from the drone.

        The drone sends a notification when something happens that a pilot should know about: a
        mission was loaded, a waypoint was reached, a waypoint is too far away, the drone is
        stuck. It publishes them in [`NotificationTel`][blueye.protocol.types.telemetry.NotificationTel]
        once a second and repeats a notification until the next one is due, so this method drops
        the repeats and calls the callback once per notification. Notifications the drone made
        before the callback was added are dropped as well. Their timestamp is compared with the
        drone's clock, which the drone reports once a second, so the first notifications after
        the callback was added are held for up to a second.

        Notifications can arrive seconds after the event, and later still when the drone has
        made several at once. Do not rely on one arriving before a state change it explains.

        Args:
            callback: Called with the
                [`Notification`][blueye.protocol.types.message_formats.Notification] and its
                decoded value. The value is `None` when the notification carries none, a Python
                value for the wrapper types (a `float` for a `FloatValue`), and the message
                itself for `blueye.protocol` messages. It is also `None` for a payload type the
                installed `blueye.protocol` does not know; `notification.value` still holds
                the undecoded payload. `notification.type_` and `notification.level` are plain
                `int`s when a newer drone sends a value the installed `blueye.protocol` does not
                know. The callback runs on the telemetry thread, so it should return quickly.
                An exception it raises is logged and otherwise ignored.
            types: Only call the callback for these notification types. `None` means every type.
            levels: Only call the callback for these notification levels. `None` means every
                level.

        Returns:
            An id for [`remove_notification_callback`][blueye.sdk.drone.Drone.remove_notification_callback].
            The callback is also gone after a disconnect.
        """
        wanted_types = None if types is None else frozenset(types)
        wanted_levels = None if levels is None else frozenset(levels)
        added = time.monotonic()
        seen: collections.OrderedDict = collections.OrderedDict()
        # The drone can still be publishing notifications from before the caller asked. Its own
        # clock tells them apart, since that is the clock the notifications are stamped with.
        # The time the callback was added is known in that clock once the next DroneTimeTel
        # arrives, which the drone sends once a second. Notifications wait for it.
        waiting: Optional[List[blueye.protocol.Notification]] = []
        added_at: List[Optional[datetime]] = [None]

        def deliver(notification: blueye.protocol.Notification):
            if (
                added_at[0] is not None
                and notification.timestamp is not None
                and notification.timestamp < added_at[0]
            ):
                return
            if wanted_types is not None and notification.type_ not in wanted_types:
                return
            if wanted_levels is not None and notification.level not in wanted_levels:
                return
            try:
                callback(notification, Drone._notification_value(notification))
            except Exception:
                # One failing call must not cost the notifications delivered along with it
                logger.exception("A notification callback raised an exception")

        def stop_waiting():
            nonlocal waiting
            held, waiting = waiting, None
            for notification in held:
                deliver(notification)

        def dispatch(msg_type: str, msg: proto.message.Message):
            if isinstance(msg, blueye.protocol.DroneTimeTel):
                drone_time = msg.real_time_clock.unix_timestamp
                if waiting is not None and drone_time is not None:
                    added_at[0] = drone_time - timedelta(seconds=time.monotonic() - added)
                    stop_waiting()
                return
            if waiting is not None and time.monotonic() - added >= _DRONE_TIME_WAIT:
                # No drone time to compare with, so every notification counts as new
                stop_waiting()
            notification = msg.notification
            key = (notification.timestamp, notification.type_)
            if key in seen:
                return
            seen[key] = None
            if len(seen) > _NOTIFICATIONS_REMEMBERED:
                seen.popitem(last=False)
            if waiting is not None:
                waiting.append(notification)
                return
            deliver(notification)

        return self.telemetry.add_msg_callback(
            [blueye.protocol.NotificationTel, blueye.protocol.DroneTimeTel], dispatch
        )

    def remove_notification_callback(self, callback_id: str):
        """Remove a callback added with `add_notification_callback`.

        Args:
            callback_id: The id `add_notification_callback` returned.
        """
        self.telemetry.remove_msg_callback(callback_id)

    def _create_peripherals_from_drone_info(self, gp_info: blueye.protocol.GuestPortInfo):
        # Fill local lists and assign them at the end. A reader on another thread never sees a
        # half-filled list, and a device that is gone does not stay on its shortcut attribute.
        guest_ports: List[GuestPort] = []
        peripherals: List[Peripheral] = []
        shortcuts = {
            GuestPortLight: "external_light",
            GuestPortCamera: "external_camera",
            Gripper: "gripper",
            Laser: "laser",
            GenericServo: "servo",
            SkidServo: "skid_servo",
        }
        found = {name: None for name in shortcuts.values()}
        # Only the slots the drone has set describe physical ports; an unset slot would read as an
        # empty connector info with port number UNSPECIFIED.
        for slot in ("gp1", "gp2", "gp3", "gp4", "gp5", "gp6"):
            if slot not in gp_info:
                continue
            port = connector_info_to_guest_port(self, getattr(gp_info, slot))
            guest_ports.append(port)
            for peripheral in port.devices:
                peripherals.append(peripheral)
                for peripheral_class, name in shortcuts.items():
                    if isinstance(peripheral, peripheral_class):
                        found[name] = peripheral
        for name, peripheral in found.items():
            setattr(self, name, peripheral)
        self._guest_ports = guest_ports
        self.peripherals = peripherals
        self._guest_ports_known = True
        self._track_generic_servos(any(isinstance(p, GenericServo) for p in peripherals))

    def connect(
        self,
        client_info: blueye.protocol.ClientInfo = None,
        timeout: float = 4,
        disconnect_other_clients: bool = False,
        connect_as_observer: bool = False,
        log_notifications: bool = False,
    ):
        """Establish a connection to the drone.

        Spawns several threads for receiving telemetry, sending control messages, and publishing
        watchdog messages.

        A watchdog message from the client in control arms the thrusters. When this connection
        receives control during setup, the SDK zeroes the thruster setpoints and synchronizes the
        drone's clock. An observer connection does neither and is excluded from control handover.
        Observer mode does not prevent setters from sending commands.

        Args:
            client_info (blueye.protocol.ClientInfo, optional):
                Information about the client connecting. If None, the SDK supplies its version
                and uses Python's `platform` module for the OS and hostname shown in the app.
            timeout (float, optional):
                Seconds to wait for connection.
            disconnect_other_clients (bool, optional):
                If True, disconnect clients until the drone reports that we are in control.
            connect_as_observer (bool, optional):
                If True, the client will not be promoted to in control of the drone.
            log_notifications (bool, optional):
                If True, the notifications will be logged using the logging module.

        Raises:
            ConnectionError: If the connection attempt fails.
            RuntimeError: If the drone runs a Blunux version older than
                [`MINIMUM_BLUNUX_VERSION`][blueye.sdk.constants.MINIMUM_BLUNUX_VERSION].
        """
        logger.info(f"Attempting to connect to drone at {self._ip}")
        time_connection_start = time.time()
        self._update_drone_info(timeout=timeout)
        self._verify_supported_blunux_version()

        self._telemetry_watcher = TelemetryClient(self)
        self._ctrl_client = CtrlClient(self)
        self._watchdog_publisher = WatchdogPublisher(self)
        self._req_rep_client = ReqRepClient(self)

        self._telemetry_watcher.start()
        self._req_rep_client.start()
        self._ctrl_client.start()

        # Anything that fails from here on must not leave the threads behind. A watchdog thread
        # that outlives a failed connect() would pet the drone as client 0, which the drone takes
        # as the client in control whenever nobody is, and that keeps its failsafe from tripping.
        try:
            self._connect(
                client_info, disconnect_other_clients, connect_as_observer, log_notifications
            )
        except BaseException:
            self._stop_clients()
            raise
        logger.debug("Connected in {:.2f} seconds".format(time.time() - time_connection_start))

    def _connect(
        self,
        client_info: blueye.protocol.ClientInfo,
        disconnect_other_clients: bool,
        connect_as_observer: bool,
        log_notifications: bool,
    ):
        """The part of connect() that runs with the threads up, see there."""
        try:
            self.ping()
            connect_resp = self._req_rep_client.connect_client(
                client_info=client_info, is_observer=connect_as_observer
            )
        except blueye.protocol.exceptions.ResponseTimeout as e:
            raise ConnectionError("Could not establish connection with drone") from e
        logger.info(f"Connection successful, client id: {connect_resp.client_id}")
        logger.info(f"Client id in control: {connect_resp.client_id_in_control}")
        logger.info(f"There are {len(connect_resp.connected_clients)-1} other clients connected")
        self.client_id = connect_resp.client_id
        self.in_control = connect_resp.client_id == connect_resp.client_id_in_control
        self.connected = True
        if disconnect_other_clients and not self.in_control and not connect_as_observer:
            self.take_control()
        if self.in_control:
            # The drone keeps the last motion input it got, from whoever had control before.
            # Clear it, and make sure it has gone out, before the watchdog thread starts. The
            # control socket was opened moments ago and a PUB socket drops what it is given
            # before its subscription is in place, so the zero is sent again at the end of the
            # connection setup, still ahead of the first pet a second from now.
            logger.debug("Disabling thrusters")
            self.motion.zero_setpoints()
            self._ctrl_client.flush()
        # The watchdog pets with our client id, so it starts once the drone has handed one out
        self._watchdog_publisher.start()

        # Populate the peripherals from the drone's guest port information. Discovery is driven by
        # the DroneInfoTel message alone, rather than the "gpdrone" entry in the HTTP feature list,
        # which not every drone image sets. If the message has not been received yet, or does not
        # carry guest port information yet, a callback fills the list in when it does.
        drone_info_tel = self.telemetry.get(blueye.protocol.DroneInfoTel)
        if drone_info_tel is not None and drone_info_tel.drone_info.gp._pb.ByteSize() != 0:
            self._create_peripherals_from_drone_info(drone_info_tel.drone_info.gp)
        else:
            if drone_info_tel is not None:
                # The drone has reported, but without guest port information yet
                self._reset_peripherals(reported=True)
            self._drone_info_cb_id = self.telemetry.add_msg_callback(
                [blueye.protocol.DroneInfoTel],
                Drone._drone_info_callback,
                False,
                drone=self,
            )
            if self._guest_ports_known:
                # The callback already ran on the telemetry thread before the id came back
                self.telemetry.remove_msg_callback(self._drone_info_cb_id)
                self._drone_info_cb_id = None

        self._last_notification_timestamp = None
        if log_notifications:
            self.notification_cb_id = self.telemetry.add_msg_callback(
                [blueye.protocol.NotificationTel],
                Drone.notification_callback,
                False,
                drone=self,
            )

        if self.in_control:
            # The drone runs from a read-only filesystem, and as such does not keep any state,
            # therefore when we connect to it we should send the current time
            current_time = int(time.time())
            time_formatted = datetime.fromtimestamp(current_time).strftime("%d. %b %Y %H:%M")
            logger.debug(f"Setting current time to {current_time} ({time_formatted})")
            self.config.set_drone_time(current_time)
            # Second zero, see above
            self.motion.zero_setpoints()
        _connected_drones.add(self)

    def _stop_clients(self):
        """Stop the connection threads and leave clients that refuse to be used in their place."""
        self.connected = False
        self.in_control = False
        if self._drone_info_cb_id is not None:
            self.telemetry.remove_msg_callback(self._drone_info_cb_id)
            self._drone_info_cb_id = None
        # Before the telemetry client goes away, since _reset_peripherals runs after that
        self._track_generic_servos(False)

        self._watchdog_publisher.stop()
        self._telemetry_watcher.stop()
        self._req_rep_client.stop()
        self._ctrl_client.stop()

        self._watchdog_publisher = _NoConnectionClient()
        self._telemetry_watcher = _NoConnectionClient()
        self._req_rep_client = _NoConnectionClient()
        self._ctrl_client = _NoConnectionClient()
        # Motion input goes to the placeholder again, which raises like the other clients do
        self.motion._resume_input()

        # The peripherals belong to the connection that discovered them
        self._reset_peripherals(reported=False)

    def disconnect(self, timeout: float = 1.0):
        """Disconnects the connection, allowing another client to take control of the drone.

        The drone keeps the last motion input it received until a new one arrives or its
        watchdog times out, and on a handover to another client the watchdog never times out.
        So when this client is in control, every setpoint is zeroed and sent before the drone is
        told that the client is leaving.

        Does nothing when there is no connection, such as after a failed `connect()`, so it is
        safe in a `finally` block.

        Args:
            timeout (float, optional): Seconds to wait for the zero setpoint and any other
                queued control message to go out before the disconnect request is sent.
        """
        if isinstance(self._req_rep_client, _NoConnectionClient):
            # Never connected, already disconnected, or connect() failed and stopped the threads
            return
        if self.connected:
            # No motion input from other threads or callbacks after this, so that the zero is
            # the last input the drone gets from this client
            in_control = self._has_control_now()
            self.motion._stop_input(zero=in_control)
            if in_control and not self._ctrl_client.flush(timeout):
                logger.warning("The zero thruster setpoint did not go out before disconnecting")
        self.connected = False
        _connected_drones.discard(self)
        try:
            self._req_rep_client.disconnect_client(self.client_id)
        except blueye.protocol.exceptions.ResponseTimeout:
            # If there's no response the connection is likely already closed, so we can just
            # continue to stop threads and disconnect
            pass
        self._stop_clients()

    def _has_control_now(self) -> bool:
        """Whether this client should zero the thrusters before leaving.

        `in_control` is set on connect and take_control, but it goes stale both ways: the drone
        hands control to the oldest remaining client when the one in control leaves, and
        another client can take control away. Motion input carries no client id, so a zero
        from a displaced client would cut the new pilot's input. So the drone is asked for its
        report rather than the cached telemetry is read. The drone answers with the last
        `ConnectedClientsTel` it published, and it publishes once a second, so the report can be
        up to about a second old: a client that lost control within that second still zeroes
        once. Then:

        - another client in control: no zero
        - this client in control: zero
        - nobody in control, which the drone reports for a moment after a handover, or no
          report at all: whatever the flag says
        """
        try:
            # From the drone rather than the cached telemetry, at most a second old
            payload = self._req_rep_client.get_telemetry_msg(
                blueye.protocol.ConnectedClientsTel
            ).payload.value
        except blueye.protocol.exceptions.ResponseTimeout:
            return self.in_control
        if payload == b"":
            return self.in_control
        client_in_control = blueye.protocol.ConnectedClientsTel.deserialize(
            payload
        ).client_id_in_control
        if not client_in_control:
            return self.in_control
        return client_in_control == self.client_id

    def __enter__(self) -> Drone:
        """Use the drone in a `with` block, see [`__exit__`][blueye.sdk.drone.Drone.__exit__]."""
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        """Disconnect when the `with` block ends, however it ends.

        Usage::

            with Drone() as drone:
                drone.motion.set_surge(0.5)
                ...
            # Thrusters zeroed and the drone told that we left, even after an exception
        """
        if self.connected:
            self.disconnect()

    def get_connected_clients(self) -> Optional[List[blueye.protocol.ConnectedClient]]:
        """Get a list of connected clients.

        Returns:
            A list of connected clients, or None if client-list telemetry has not arrived.
        """
        clients_tel = self.telemetry.get(blueye.protocol.ConnectedClientsTel)
        if clients_tel is None:
            return None
        else:
            return list(clients_tel.connected_clients)

    connected_clients = deprecated_property("get_connected_clients")

    def get_client_in_control(self) -> Optional[int]:
        """Get the client ID of the client in control of the drone.

        Returns:
            The client ID in control, 0 if nobody holds control, or None if client-list
            telemetry has not arrived.
        """
        clients_tel = self.telemetry.get(blueye.protocol.ConnectedClientsTel)
        if clients_tel is None:
            return None
        else:
            return clients_tel.client_id_in_control

    client_in_control = deprecated_property("get_client_in_control")

    def get_drone_info(self) -> Optional[blueye.protocol.DroneInfo]:
        """Get the identity and hardware information the drone publishes about itself.

        This is the `DroneInfo` message from the `DroneInfoTel` telemetry message. It carries the
        drone model, serial numbers, the depth sensor type, the power source, the installed
        computer vision models, the guest port configuration and, on the X3 Ultra and X7, the
        main camera calibration.

        Returns:
            The latest `DroneInfo` message, or None if it has not been received yet.
        """
        drone_info_tel = self.telemetry.get(blueye.protocol.DroneInfoTel)
        if drone_info_tel is None:
            return None
        return drone_info_tel.drone_info

    def get_model(self) -> Optional[blueye.protocol.Model]:
        """Get the model of the connected drone.

        The model is read from the `DroneInfoTel` telemetry message. The HTTP `drone_info`
        endpoint also reports a `model_name` string, but its formatting varies between drones, so
        it is not used.

        Returns:
            The drone model, or None if no `DroneInfo` message has been received yet.
        """
        drone_info = self.get_drone_info()
        if drone_info is None:
            return None
        return drone_info.model

    def get_power_source(self) -> Optional[blueye.protocol.PowerSource]:
        """Get how the drone is powered.

        The X7 runs two batteries in parallel, the other models a single battery. Drones running
        a Blunux version that predates this field report `POWER_SOURCE_UNSPECIFIED`.

        Returns:
            The power source, or None if no `DroneInfo` message has been received yet.
        """
        drone_info = self.get_drone_info()
        if drone_info is None:
            return None
        return drone_info.power_source

    def get_depth_sensor_type(self) -> Optional[blueye.protocol.PressureSensorType]:
        """Get the type of depth sensor connected to the drone.

        Returns:
            The depth sensor type, or None if no `DroneInfo` message has been received yet.
        """
        drone_info = self.get_drone_info()
        if drone_info is None:
            return None
        return drone_info.depth_sensor

    def is_jetson_platform(self) -> Optional[bool]:
        """Check if the connected drone is built on the NVIDIA Jetson platform.

        The X3 Ultra and X7 run on the Jetson platform and have the 4K camera, which differs
        from the camera in the older models: it has no hue control, supports 60 fps and publishes
        its calibration. See [`JETSON_MODELS`][blueye.sdk.constants.JETSON_MODELS].

        Returns:
            True for the X3 Ultra and X7, False for the other models, and None if the model is
            not known yet.
        """
        model = self.get_model()
        if model is None:
            return None
        return model in JETSON_MODELS

    def take_control(self, timeout=1):
        """Take control of the drone, disconnecting other clients.

        Will disconnect other clients until the client is in control of the drone.

        Args:
            timeout (int, optional): The timeout for taking control.

        Raises:
            RuntimeError: If the client could not take control of the drone in the given time.
        """
        start_time = time.time()
        client_in_control = self.get_client_in_control()
        while self.client_id != client_in_control:
            if time.time() - start_time > timeout:
                raise RuntimeError("Could not take control of the drone in the given time")
            resp = self._req_rep_client.disconnect_client(client_in_control)
            client_in_control = resp.client_id_in_control
        self.in_control = True

    def get_lights(self) -> Optional[float]:
        """Get the intensity of the drone lights.

        Returns:
            The intensity of the drone light (0..1). `None` if no telemetry message has been
            received.
        """
        lights_tel = self.telemetry.get(blueye.protocol.LightsTel)
        if lights_tel is None:
            return None
        return lights_tel.lights.value

    def set_lights(self, brightness: float):
        """Set the intensity of the drone lights.

        Args:
            brightness (float): Set the intensity of the drone light (0..1).

        Raises:
            ValueError: If the brightness is not in the range (0..1).
        """
        if not 0 <= brightness <= 1:
            raise ValueError("Error occurred while trying to set lights to: " f"{brightness}")
        self._ctrl_client.set_lights(brightness)

    lights = deprecated_property("get_lights", "set_lights")

    def get_depth(self) -> Optional[float]:
        """Get the current depth in meters.

        Returns:
            The depth in meters of water column.
        """
        depth_tel = self.telemetry.get(blueye.protocol.DepthTel)
        if depth_tel is None:
            return None
        else:
            return depth_tel.depth.value

    depth = deprecated_property("get_depth")

    def get_pose(self) -> Optional[Dict[str, float]]:
        """Get the current orientation of the drone.

        The angles are wrapped to 0..359, so a drone rolled slightly to the left reports a roll
        just below 360. Use `get_attitude` for signed angles.

        Returns:
            A dictionary with roll, pitch, and yaw in degrees, from 0 to 359. None if no attitude
            telemetry has been received.
        """
        attitude_tel = self.telemetry.get(blueye.protocol.AttitudeTel)
        if attitude_tel is None:
            return None
        attitude = attitude_tel.attitude
        pose = {
            "roll": (attitude.roll + 360) % 360,
            "pitch": (attitude.pitch + 360) % 360,
            "yaw": (attitude.yaw + 360) % 360,
        }
        return pose

    pose = deprecated_property("get_pose")

    def get_attitude(self) -> Optional[Dict[str, float]]:
        """Get the current orientation of the drone as signed angles.

        Unlike `get_pose`, the angles are returned as the drone reports them: 0 when the drone is
        level and pointing north, with small deviations keeping their sign. A roll to the right and
        a pitch with the nose up are positive. This is the natural form when working with the roll
        and pitch input on the Blueye X7.

        Returns:
            A dictionary with roll, pitch, and yaw in degrees, from -180 to 180. None if no
            attitude telemetry has been received.
        """
        attitude_tel = self.telemetry.get(blueye.protocol.AttitudeTel)
        if attitude_tel is None:
            return None
        attitude = attitude_tel.attitude
        return {
            "roll": attitude.roll,
            "pitch": attitude.pitch,
            "yaw": attitude.yaw,
        }

    def get_altitude(self) -> Optional[float]:
        """Get the current altitude in meters.

        If the drone has a DVL or a positioning system with a valid reading, this method will
        return the current altitude.

        Returns:
            The altitude in meters above the bottom.
        """
        altitude_tel = self.telemetry.get(blueye.protocol.AltitudeTel)
        if altitude_tel is None or altitude_tel.altitude.is_valid is False:
            return None
        else:
            return altitude_tel.altitude.value

    altitude = deprecated_property("get_altitude")

    def set_pilot_position(self, latitude: float, longitude: float):
        """Tell the drone where the pilot is.

        The drone has no way to find the pilot's position itself. The Blueye app sends the
        position of the phone or tablet, and a script sends it with this method. The drone uses
        it as:

        - the target of the go to home mission instruction, which it reads again every 2
          seconds, so a new position moves the target while the drone is on its way
        - the start coordinate of DVL dead reckoning when the drone has no GNSS fix
        - the pilot position in the EXIF data of pictures

        The drone keeps the position until it gets a new one or restarts. It has no request for
        clearing it, but it treats a position with a latitude or a longitude of exactly 0 as
        not set.

        Args:
            latitude: Degrees north (WGS 84 decimal degrees), in the range [-90, 90].
            longitude: Degrees east (WGS 84 decimal degrees), in the range [-180, 180].

        Raises:
            ValueError: If latitude or longitude is out of range.
        """
        check_latitude_longitude(latitude, longitude)
        self._ctrl_client.set_pilot_position(latitude, longitude)

    def get_pilot_position(self) -> Optional[blueye.protocol.LatLongPosition]:
        """Get the pilot position the drone holds.

        The position comes from
        [`set_pilot_position`][blueye.sdk.drone.Drone.set_pilot_position] or from the Blueye
        app of another client. The drone reports it every 5 seconds, so a position that was
        just set can take that long to show up here.

        Returns:
            The position, or `None` when the drone has not been given one since it started. A
            latitude or longitude of exactly 0 is also `None`, since the drone treats such a
            position as not set.
        """
        pilot_position_tel = self.telemetry.get(blueye.protocol.PilotGPSPositionTel)
        if pilot_position_tel is None:
            return None
        position = pilot_position_tel.position
        if position.latitude == 0 or position.longitude == 0:
            return None
        return position

    def get_guest_ports(self) -> Optional[List[GuestPort]]:
        """Get the state of every guest port on the drone.

        Each entry carries the port number, the interfaces the port provides, the connector error
        the drone reports for it (if any), and the peripherals discovered on it. A port with
        nothing plugged in reports `GUEST_PORT_ERROR_NOT_CONNECTED` and no devices.

        Returns:
            One [GuestPort][blueye.sdk.guestport.GuestPort] per port the drone reports, or `None`
            if no guest port information has been received from the drone yet.
        """
        return self._guest_ports

    def get_error_flags(self) -> Optional[Dict[str, bool]]:
        """Get the error flags.

        The flags are the fields of the
        [`ErrorFlags`][blueye.protocol.types.message_formats.ErrorFlags] message, true while the
        error is present. The IMU flags in
        [`IMU_ERROR_FLAGS`][blueye.sdk.constants.IMU_ERROR_FLAGS] are left out on drones running
        Blunux older than 5.2, which do not report them.

        Returns:
            The error flags as bools in a dictionary, or None if no `ErrorFlagsTel` message has
            been received.
        """
        error_flags_tel = self.telemetry.get(blueye.protocol.ErrorFlagsTel)
        if error_flags_tel is None:
            return None
        error_flags_msg = error_flags_tel.error_flags
        reports_imu_flags = version.parse(self.software_version_short) >= version.parse("5.2")
        error_flags = {}
        possible_flags = [attr for attr in dir(error_flags_msg) if not attr.startswith("__")]
        for flag in possible_flags:
            if flag in IMU_ERROR_FLAGS and not reports_imu_flags:
                continue
            error_flags[flag] = getattr(error_flags_msg, flag)
        return error_flags

    def has_attitude(self) -> Optional[bool]:
        """Check whether the drone can estimate its attitude.

        The drone estimates roll, pitch and yaw from any of its IMUs that works. Without one it
        sets the `imu_attitude` error flag and can only be driven by hand: it switches every auto
        mode off and refuses to turn one on, aborts a running mission, reports its attitude as
        NaN and turns camera tilt stabilization off. When an IMU recovers the flag is cleared,
        but the drone does not turn the auto modes or tilt stabilization back on by itself.

        Returns:
            True if the drone has an attitude estimate, False if it has none, or None if no
            `ErrorFlagsTel` message has been received.

        Raises:
            RuntimeError: If the connected drone is running Blunux older than 5.2, which does
                not report this.
        """
        self._verify_required_blunux_version("5.2")
        error_flags_tel = self.telemetry.get(blueye.protocol.ErrorFlagsTel)
        if error_flags_tel is None:
            return None
        return not error_flags_tel.error_flags.imu_attitude

    error_flags = deprecated_property("get_error_flags")

    def get_active_video_streams(self) -> Dict[str, int]:
        """Get the number of currently active connections to the video stream.

        Every RTSP session counts, whether it comes from the Blueye app, GStreamer, VLC or
        OpenCV. A session counts from the moment the player sets it up. It stops counting when
        the player closes the main camera stream, or when the session times out, about 5 seconds
        after the player stops keeping it alive; the guest port camera stream only drops
        sessions on the timeout. The drone publishes the count once a second. Each stream accepts
        4 sessions; a player that asks for a fifth is refused, see
        [Live video streams](../../../video/streams.md).

        Returns:
            A dictionary with the number of active connections to the main and guestport video
            streams.
        """
        n_streamers_msg_tel = self.telemetry.get(blueye.protocol.NStreamersTel)
        if n_streamers_msg_tel is None:
            return None
        n_streamers_msg = n_streamers_msg_tel.n_streamers
        return {"main": n_streamers_msg.main, "guestport": n_streamers_msg.guestport}

    active_video_streams = deprecated_property("get_active_video_streams")

    def ping(self, timeout: float = 1.0):
        """Ping the drone.

        Args:
            timeout (float, optional): The timeout for the ping request.

        Raises:
            blueye.protocol.exceptions.ResponseTimeout:
                If the drone does not respond within the timeout period.
        """
        self._req_rep_client.ping(timeout)

    def get_water_temperature(self) -> Optional[float]:
        """Get the water temperature in degrees Celsius.

        Returns:
            The water temperature in degrees Celsius.
        """
        water_temperature_tel = self.telemetry.get(blueye.protocol.WaterTemperatureTel)
        if water_temperature_tel is None:
            return None
        return water_temperature_tel.temperature.value

    water_temperature = deprecated_property("get_water_temperature")

    def get_dive_time(self) -> Optional[int]:
        """Get the amount of time the drone has been submerged.

        The drone starts incrementing this value when the depth is above 250 mm.

        Returns:
            The time in seconds the drone has been submerged.
        """
        dive_time_tel = self.telemetry.get(blueye.protocol.DiveTimeTel)
        if dive_time_tel is None:
            return None
        else:
            return dive_time_tel.dive_time.value

    dive_time = deprecated_property("get_dive_time")
