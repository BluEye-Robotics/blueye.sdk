#!/usr/bin/env python3
from __future__ import annotations

import atexit
import collections
import contextlib
import logging
import threading
import time
import uuid
import weakref
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

import blueye.protocol
import google.protobuf.any_pb2
import proto
import requests
from packaging import version

from .battery import Battery
from .camera import Camera
from .connection import (
    CtrlClient,
    MotionInputPublisher,
    ReqRepClient,
    RequestError,
    TelemetryClient,
    WatchdogPublisher,
    message_type_name,
)
from .constants import (
    DEFAULT_REQUEST_TIMEOUT,
    EVENT_DRIVEN_TELEMETRY,
    IMU_ERROR_FLAGS,
    JETSON_MODELS,
    MINIMUM_BLUNUX_VERSION,
    TELEMETRY_SILENCE_TIMEOUT,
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

        A message that has not arrived since connecting is requested from the drone, which
        answers with the last one it published. That request waits up to the drone's
        [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] for the answer.

        Returns:
            The latest message of the specified type, or None if no message has been received
            yet. Also None when the message had to be requested and the drone did not answer in
            time.
        """
        try:
            msg = self._parent_drone._telemetry_watcher.get(msg_type)
        except KeyError:
            try:
                msg = self._parent_drone._req_rep_client.get_telemetry_msg(msg_type).payload.value
            except blueye.protocol.exceptions.ResponseTimeout:
                return None
            if msg == b"":
                return None
        if deserialize:
            return msg_type.deserialize(msg)
        else:
            return msg

    def get_age(self, msg_type: proto.message.Message) -> Optional[float]:
        """Get how long ago the latest telemetry message of the specified type arrived.

        [`get`][blueye.sdk.drone.Telemetry.get] and the getters built on it return the last
        message that arrived, however old it is. When the link to the drone drops they keep
        returning it, and this is how to tell.

        Args:
            msg_type (proto.message.Message):
                The message type to check. E.g., blueye.protocol.DepthTel.

        Returns:
            Seconds since the message arrived on the telemetry stream, or None if none has
            arrived there since connecting. A message `get` had to request from the drone does
            not count.
        """
        return self._parent_drone._telemetry_watcher.get_age(msg_type)


class _ConnectionMonitor(threading.Thread):
    """A thread that watches the connection of a drone, see `Drone._check_connection`.

    It holds the drone weakly, so a dropped `Drone` object is not kept alive by it.
    """

    INTERVAL = 0.25

    def __init__(self, parent_drone: "Drone"):
        super().__init__(daemon=True)
        self._parent_drone = weakref.ref(parent_drone)
        self._exit_flag = threading.Event()

    def run(self):
        while not self._exit_flag.wait(self.INTERVAL):
            drone = self._parent_drone()
            if drone is None:
                return
            try:
                drone._check_connection()
            except Exception:
                logger.exception("Checking the connection to the drone failed, trying again")
            del drone

    def stop(self):
        """Stop the thread started by run()."""
        self._exit_flag.set()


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
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        auto_reconnect: bool = False,
        allow_actuation_without_control: bool = False,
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
            request_timeout (float, optional):
                Seconds to wait for the drone to answer a request, see
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout].
            auto_reconnect (bool, optional):
                Whether to register with the drone again when it has dropped this client, see
                [`auto_reconnect`][blueye.sdk.drone.Drone.auto_reconnect].
            allow_actuation_without_control (bool, optional):
                Whether motion input is sent while this client is not in control, see
                [`allow_actuation_without_control`][blueye.sdk.drone.Drone.allow_actuation_without_control].
            **connect_args:
                Additional keyword arguments to pass to the [`connect`][blueye.sdk.drone.Drone.connect]
                method.
        """
        self._ip = ip
        self.request_timeout: float = request_timeout
        """Seconds to wait for the drone to answer a request, 2 unless set otherwise.

        Camera parameters, the overlay, missions, telemetry rates and the connection itself are
        requests the drone answers. This is the timeout of every request that is not given its
        own, and it can be changed while connected. When it runs out the call raises
        `blueye.protocol.exceptions.ResponseTimeout`.

        The drone answers one request at a time across all of its clients, and some answers wait
        up to 5 seconds on another service in the drone, so a short timeout fails on a busy
        drone."""
        self.auto_reconnect: bool = auto_reconnect
        """Whether to register with the drone again when it has dropped this client.

        The drone drops a client whose watchdog messages have been missing for more than 3
        seconds, which a break in the Wi-Fi or tether link of 4 seconds or more causes. If the
        client was in control, the drone has by then run its failsafe. When the watchdog
        messages arrive again the drone lists the client as an observer named "Unknown device",
        which is never given control. The SDK notices this in the drone's client list, sets
        [`in_control`][blueye.sdk.drone.Drone.in_control] to False and logs a warning.

        False, the default, leaves it there. Call
        [`disconnect`][blueye.sdk.drone.Drone.disconnect] and
        [`connect`][blueye.sdk.drone.Drone.connect] to be a regular client again.

        True, the SDK registers again with the client information and observer setting of the
        `connect()` call. The drone hands out a new `client_id`. Control goes to the client
        that has been registered the longest among those that are not observers, so this
        client gets it back when no other such client is connected. It then starts like a new
        connection: every thruster setpoint is zeroed and the drone's clock is set. Lights, auto
        modes and a mission the failsafe stopped are not restored.

        Can be changed while connected."""
        self.allow_actuation_without_control: bool = allow_actuation_without_control
        """Whether motion input is sent while this client is not in control of the drone.

        Control messages carry no client id, and the drone does not check who sent one. It
        drops motion input and auto mode changes while no client is in control, and acts on
        them when another client is, so a script that is an observer, or that has lost
        control, would steer the drone under the pilot.

        False, the default: the thruster setpoint setters, `zero_setpoints` and the auto mode
        methods of [`motion`][blueye.sdk.drone.Drone.motion] raise
        [`NotInControlError`][blueye.sdk.motion.NotInControlError] and send nothing while
        [`in_control`][blueye.sdk.drone.Drone.in_control] is False.

        True: they send as if the client were in control. For a script that is meant to move the
        drone while another client holds control.

        Lights, camera tilt, recording, missions and the guest port peripherals are not covered:
        those messages are sent whoever is in control. Can be changed while connected."""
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
        self._in_control = False
        # Guards the control and registration state below, which the telemetry thread, the
        # connection monitor and the caller's thread all update. Held only briefly.
        self._control_lock = threading.Lock()
        self._control_callbacks: Dict[str, Callable[[bool], None]] = {}
        # Changes of in_control that the callbacks have not been told about yet, and the lock
        # of the thread that is telling them, see _announce_control_changes
        self._control_changes: "collections.deque[bool]" = collections.deque()
        self._announce_lock = threading.Lock()
        self._announcements_held = 0
        # The value the callbacks were last told
        self._announced_in_control = False
        # Held while this client registers with or leaves the drone, so that a registration by
        # the connection monitor and disconnect() do not cross
        self._registration_lock = threading.RLock()
        # What connect() registered with, for registering again
        self._client_info: Optional[blueye.protocol.ClientInfo] = None
        self._connected_as_observer = False
        # The client info the drone stored for this client, from its reply to the registration.
        # None if the reply did not list this client.
        self._registered_info: Optional[blueye.protocol.ClientInfo] = None
        # Whether a client list with this client in it has arrived since it registered, and
        # when it registered. A list the drone published before the registration can arrive
        # after the reply.
        self._listed = False
        self._registered_at = 0.0
        # Set when the client list shows that the drone has dropped this client
        self._dropped_by_drone = False
        # Client lists that arrive before this time were published before the drone's last
        # reply about who is in control, and are skipped
        self._reply_grace_until = 0.0
        self._telemetry_silent = False
        self._clients_cb_id: Optional[str] = None
        self._connection_monitor: Optional[_ConnectionMonitor] = None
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
        self._motion_publisher: Optional[MotionInputPublisher] = None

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
    def notification_callback(msg_type: str, msg: blueye.protocol.NotificationTel, drone: Drone):
        level = msg.notification.level
        notification_type = msg.notification.type_
        notification_msg: google.protobuf.any_pb2.Any = msg.notification.value

        # Ignore repeated notifications
        if drone._last_notification_timestamp == msg.notification.timestamp:
            return

        drone._last_notification_timestamp = msg.notification.timestamp

        # A drone running a newer Blunux than blueye.protocol can send a notification type this
        # build does not know; proto-plus hands those over as a plain int without a `name`.
        log_msg = f"{msg.notification.timestamp.astimezone()} - {describe_enum(notification_type)}"
        if notification_msg.type_url != "":
            _, unpacked_msg = deserialize_any_to_message(notification_msg)
            if is_scalar_type(unpacked_msg):
                log_msg += f": {unpacked_msg.value}"
            else:
                log_msg += f": {unpacked_msg}"

        if level == blueye.protocol.NotificationLevel.NOTIFICATION_LEVEL_ERROR:
            logger.error(log_msg)
        elif level == blueye.protocol.NotificationLevel.NOTIFICATION_LEVEL_WARNING:
            logger.warning(log_msg)
        elif level == blueye.protocol.NotificationLevel.NOTIFICATION_LEVEL_INFO:
            logger.info(log_msg)
        else:
            logger.debug(log_msg)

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
        Observer mode does not make the connection read-only: the drone acts on control messages
        from observers. The SDK holds back motion input from a client that is not in control, see
        [`allow_actuation_without_control`][blueye.sdk.drone.Drone.allow_actuation_without_control],
        and sends everything else.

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
        # The control callbacks wait until the setup is done, see there
        with self._hold_control_announcements():
            try:
                self._connect(
                    client_info, disconnect_other_clients, connect_as_observer, log_notifications
                )
            except BaseException:
                self._stop_clients()
                # The callbacks are not told about control that a failed setup had for a moment
                self._forget_passing_control_changes()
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
        except (blueye.protocol.exceptions.ResponseTimeout, RequestError) as e:
            raise ConnectionError("Could not establish connection with drone") from e
        logger.info(f"Connection successful, client id: {connect_resp.client_id}")
        logger.info(f"Client id in control: {connect_resp.client_id_in_control}")
        logger.info(f"There are {len(connect_resp.connected_clients)-1} other clients connected")
        self._client_info = client_info
        self._connected_as_observer = connect_as_observer
        self._apply_registration(connect_resp)
        self.connected = True
        self._clients_cb_id = self.telemetry.add_msg_callback(
            [blueye.protocol.ConnectedClientsTel],
            Drone._connected_clients_callback,
            False,
            drone=self,
        )
        if disconnect_other_clients and not self.in_control and not connect_as_observer:
            self.take_control()
        if self.in_control:
            # The drone keeps the last motion input it got, from whoever had control before.
            # Clear it, and make sure it has gone out, before the watchdog thread starts. The
            # control socket was opened moments ago and a PUB socket drops what it is given
            # before its subscription is in place, so the zero is sent again at the end of the
            # connection setup, still ahead of the first pet a second from now.
            logger.debug("Disabling thrusters")
            self.motion._send_zero()
            self._ctrl_client.flush()
        # The watchdog pets with our client id, so it starts once the drone has handed one out
        self._watchdog_publisher.start()
        # Sends the motion setpoints from here on, while this client is in control
        self._motion_publisher = MotionInputPublisher(self)
        self._motion_publisher.start()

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
            self.motion._send_zero()
        self._telemetry_silent = False
        self._connection_monitor = _ConnectionMonitor(self)
        self._connection_monitor.start()
        _connected_drones.add(self)

    def _stop_clients(self):
        """Stop the connection threads and leave clients that refuse to be used in their place."""
        self.connected = False
        if self._connection_monitor is not None:
            self._connection_monitor.stop()
            self._connection_monitor = None
        if self._clients_cb_id is not None:
            self.telemetry.remove_msg_callback(self._clients_cb_id)
            self._clients_cb_id = None
        with self._control_lock:
            self._dropped_by_drone = False
            self._store_in_control(False)
        self._announce_control_changes()
        if self._drone_info_cb_id is not None:
            self.telemetry.remove_msg_callback(self._drone_info_cb_id)
            self._drone_info_cb_id = None
        # Before the telemetry client goes away, since _reset_peripherals runs after that
        self._track_generic_servos(False)

        if self._motion_publisher is not None:
            self._motion_publisher.stop()
            self._motion_publisher = None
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
        # The control callbacks are told once the connection is closed and no lock is held, so
        # that one of them can connect again
        with self._hold_control_announcements():
            self._disconnect(timeout)

    def _disconnect(self, timeout: float):
        """disconnect() without the announcement to the control callbacks, see there."""
        # A registration by the connection monitor finishes first, so that the client id the
        # drone is told about below is the one it has
        with self._registration_lock:
            if isinstance(self._req_rep_client, _NoConnectionClient):
                # Never connected, already disconnected, or connect() failed and stopped the
                # threads
                return
            try:
                if self.connected:
                    # No motion input from other threads or callbacks after this, so that the
                    # zero is the last input the drone gets from this client
                    in_control = self._has_control_now()
                    self.motion._stop_input(zero=in_control)
                    if in_control and not self._ctrl_client.flush(timeout):
                        logger.warning(
                            "The zero thruster setpoint did not go out before disconnecting"
                        )
                self.connected = False
                _connected_drones.discard(self)
                try:
                    self._req_rep_client.disconnect_client(self.client_id)
                except (blueye.protocol.exceptions.ResponseTimeout, RequestError):
                    # Without an answer the connection is likely closed already, and a drone
                    # that could not handle the request drops the client when its watchdog
                    # messages stop
                    pass
            finally:
                # Whatever went wrong above, the watchdog thread must not outlive the connection
                self._stop_clients()

    def _has_control_now(self) -> bool:
        """Whether this client should zero the thrusters before leaving.

        Motion input carries no client id, so a zero from a client that has lost control would
        cut the new pilot's input. `in_control` follows the client list the drone publishes,
        but that telemetry can lag or have stopped, so the drone is asked for its report. The
        drone answers with the last `ConnectedClientsTel` it published, and it publishes once a
        second, so the report can be up to about a second old: a client that lost control
        within that second still zeroes once. Then:

        - another client in control: no zero
        - this client in control: zero
        - nobody in control, which the drone reports for a moment after a handover, or no
          report at all: whatever `in_control` says
        """
        try:
            # From the drone rather than the cached telemetry, at most a second old
            payload = self._req_rep_client.get_telemetry_msg(
                blueye.protocol.ConnectedClientsTel
            ).payload.value
        except (blueye.protocol.exceptions.ResponseTimeout, RequestError):
            return self.in_control
        if payload == b"":
            return self.in_control
        client_in_control = blueye.protocol.ConnectedClientsTel.deserialize(
            payload
        ).client_id_in_control
        if not client_in_control:
            return self.in_control
        return client_in_control == self.client_id

    _REPLY_GRACE = 0.2
    # How long after a registration a client list without the client counts as published
    # before it. The drone drops no client sooner than 3 seconds after its registration.
    _REGISTRATION_GRACE = 2.0

    @property
    def in_control(self) -> bool:
        """Whether this client is in control of the drone.

        Set from the drone's reply when connecting and by
        [`take_control`][blueye.sdk.drone.Drone.take_control], and after that from the client
        list the drone publishes once a second. So it follows a handover to or from another
        client, and it turns False when the drone has dropped this client after a break in the
        link, see [`auto_reconnect`][blueye.sdk.drone.Drone.auto_reconnect]. It is at most
        about a second behind the drone while telemetry arrives, and keeps its last value
        while it does not. False when not connected.

        [`on_control_changed`][blueye.sdk.drone.Drone.on_control_changed] registers a function
        to call when it changes.
        """
        return self._in_control

    def on_control_changed(self, callback: Callable[[bool], None]) -> str:
        """Register a function to call when this client gets or loses control of the drone.

        The function is called with the new value of
        [`in_control`][blueye.sdk.drone.Drone.in_control] each time it changes, also when
        connecting and disconnecting. It stays registered across connections. Whenever the
        client gets control, the SDK zeroes the thruster setpoints before it calls the function,
        since the drone keeps the last motion input of the client that had control before. So
        the function can set motion. On disconnecting it is called when the connection is
        closed, so it can call `connect`.

        It runs on the thread that noticed the change, most often the telemetry thread, so it
        should return quickly. An exception it raises is logged and otherwise ignored.

        Args:
            callback (Callable[[bool], None]): The function to call.

        Returns:
            The id of the callback, for
            [`remove_control_changed_callback`][blueye.sdk.drone.Drone.remove_control_changed_callback].
        """
        callback_id = uuid.uuid1().hex
        with self._control_lock:
            self._control_callbacks[callback_id] = callback
        return callback_id

    def remove_control_changed_callback(self, callback_id: str):
        """Remove a function registered with `on_control_changed`.

        Args:
            callback_id (str): The id `on_control_changed` returned.
        """
        with self._control_lock:
            if self._control_callbacks.pop(callback_id, None) is None:
                logger.warning(f"Callback with id {callback_id} not found, ignoring")

    def _store_in_control(self, in_control: bool) -> bool:
        """Store whether this client is in control. For a caller that holds the control lock.

        A change is queued for the callbacks, which `_announce_control_changes` calls once
        the lock is released.

        Returns:
            Whether the value changed.
        """
        if in_control == self._in_control:
            return False
        self._in_control = in_control
        self._control_changes.append(in_control)
        if not in_control:
            # What was set while in control must not go out with the first setter call
            # after a later handover. Nothing is sent: the drone has another pilot now, or
            # nobody, and then it drops motion input.
            self.motion._forget_setpoints()
        return True

    def _zero_after_gaining_control(self):
        """Clear the motion input the drone holds, for a client that was just given control.

        The drone keeps the last motion input it received across a handover, from whoever had
        control before.
        """
        try:
            self.motion._send_zero()
        except ConnectionError:
            # disconnect() closed the connection meanwhile
            pass

    def _announce_control_changes(self):
        """Call the control callbacks for the queued changes, in the order they happened.

        One thread at a time announces, and nothing waits for it: a thread that finds another
        one at it, or that is itself in a callback that caused the change, leaves the change
        in the queue for the announcing thread. So every callback has been told about one
        change before any is told about the next, and a callback is free to call
        `disconnect()`.
        """
        while True:
            if not self._announce_lock.acquire(blocking=False):
                return
            try:
                while True:
                    with self._control_lock:
                        if self._announcements_held or not self._control_changes:
                            break
                        in_control = self._control_changes.popleft()
                        self._announced_in_control = in_control
                        callbacks = list(self._control_callbacks.values())
                    logger.info(
                        "In control of the drone" if in_control else "Not in control of the drone"
                    )
                    for callback in callbacks:
                        try:
                            callback(in_control)
                        except Exception:
                            logger.exception(f"Control callback {callback!r} raised, ignoring")
            finally:
                self._announce_lock.release()
            with self._control_lock:
                # A change queued while the lock was being released is announced here
                if self._announcements_held or not self._control_changes:
                    return

    def _forget_passing_control_changes(self):
        """Reduce the queued changes to the one, if any, from what the callbacks know to now."""
        with self._control_lock:
            self._control_changes.clear()
            if self._in_control != self._announced_in_control:
                self._control_changes.append(self._in_control)

    @contextlib.contextmanager
    def _hold_control_announcements(self):
        """Keep changes made in the block from the control callbacks until the block is done.

        For the setup that follows getting control: a callback that sets motion must run after
        the thruster setpoints have been zeroed, or the zero would undo what it set.
        """
        with self._control_lock:
            self._announcements_held += 1
        try:
            yield
        finally:
            with self._control_lock:
                self._announcements_held -= 1
            self._announce_control_changes()

    def _apply_registration(self, connect_resp: blueye.protocol.ConnectClientRep) -> bool:
        """Take the client id and the control state from the drone's reply to a registration.

        Returns:
            Whether the reply says that this client is in control.
        """
        registered_info = None
        for client in connect_resp.connected_clients:
            if client.client_id == connect_resp.client_id:
                registered_info = client.client_info
        in_control = connect_resp.client_id == connect_resp.client_id_in_control
        with self._control_lock:
            self.client_id = connect_resp.client_id
            self._registered_info = registered_info
            self._listed = False
            self._registered_at = time.monotonic()
            self._dropped_by_drone = False
            self._store_in_control(in_control)
        self._announce_control_changes()
        return in_control

    @staticmethod
    def _connected_clients_callback(
        msg_type: str, msg: blueye.protocol.ConnectedClientsTel, drone: Drone
    ):
        drone._update_from_client_list(msg)

    def _update_from_client_list(self, msg: blueye.protocol.ConnectedClientsTel):
        """Follow the client list the drone publishes.

        The drone drops a client it has not had a watchdog message from for more than 3
        seconds. A watchdog message from a client id it does not know makes it list that id
        again, as an observer named "Unknown device". So a list without this client, or with
        other client information for it than the drone stored when it registered, means that
        the drone has dropped it.
        """
        with self._control_lock:
            if not self.connected:
                # A message that was already in flight when disconnect() ran. Checked with the
                # lock held: disconnect() clears the control state under it.
                return
            if time.monotonic() < self._reply_grace_until:
                return
            entry = None
            for client in msg.connected_clients:
                if client.client_id == self.client_id:
                    entry = client
            if entry is None:
                if (
                    not self._listed
                    and time.monotonic() - self._registered_at < self._REGISTRATION_GRACE
                ):
                    # Published before the drone registered this client
                    return
                dropped = True
            else:
                self._listed = True
                dropped = (
                    self._registered_info is not None and entry.client_info != self._registered_info
                )
            newly_dropped = dropped and not self._dropped_by_drone
            self._dropped_by_drone = dropped
            # In the same breath as the registration state it was judged by, so that a
            # registration by the connection monitor cannot come in between
            in_control = not dropped and msg.client_id_in_control == self.client_id
            gained_control = self._store_in_control(in_control) and in_control
            if gained_control:
                # The callbacks are told after the zero below, so that what they set stays
                self._announcements_held += 1
            client_id = self.client_id
        if gained_control:
            try:
                self._zero_after_gaining_control()
            finally:
                with self._control_lock:
                    self._announcements_held -= 1
        if newly_dropped:
            logger.warning(
                f"The drone has dropped this client (id {client_id}): its watchdog "
                "messages did not arrive for more than 3 seconds. "
                + (
                    "Registering with the drone again."
                    if self.auto_reconnect
                    else "It is an observer until it disconnects and connects again."
                )
            )
        self._announce_control_changes()

    def _check_connection(self):
        """Look for a silent link and a dropped client. Called by the connection monitor.

        Telemetry that has stopped is only logged: whether the drone has dropped this client
        shows in its client list once telemetry is back, and registering again before that
        would leave the old client id in the list, possibly in control.
        """
        telemetry_watcher = self._telemetry_watcher
        if not self.connected or isinstance(telemetry_watcher, _NoConnectionClient):
            return
        silence = telemetry_watcher.seconds_since_last_message()
        if silence > TELEMETRY_SILENCE_TIMEOUT:
            if not self._telemetry_silent:
                self._telemetry_silent = True
                logger.warning(
                    f"No telemetry from the drone for {silence:.1f} seconds. The drone drops a "
                    "client it has not heard from for more than 3 seconds."
                )
            return
        if self._telemetry_silent:
            self._telemetry_silent = False
            logger.info("Telemetry from the drone is arriving again")
        if self._dropped_by_drone and self.auto_reconnect:
            # The control callbacks are told once the setup is done and no lock is held
            with self._hold_control_announcements():
                self._register_again()

    def _register_again(self):
        """Register with the drone as a new client, after it has dropped this one.

        Runs on the connection monitor's thread, with the control announcements held. A
        request that fails is tried again on the monitor's next round.
        """
        with self._registration_lock:
            if not self.connected or not self._dropped_by_drone:
                return
            old_client_id = self.client_id
            # A watchdog message from the client in control arms the thrusters. None goes out
            # with the new client id before the zero setpoint has, as on connect().
            self._watchdog_publisher.pause()
            try:
                self._register_and_set_up(old_client_id)
            finally:
                self._watchdog_publisher.resume()

    def _register_and_set_up(self, old_client_id: int):
        """The part of `_register_again` that runs with the watchdog paused."""
        try:
            connect_resp = self._req_rep_client.connect_client(
                client_info=self._client_info, is_observer=self._connected_as_observer
            )
        except (blueye.protocol.exceptions.ResponseTimeout, RequestError) as e:
            logger.warning(f"Could not register with the drone again, trying again: {e!r}")
            return
        # The watchdog thread reads client_id for every message, so it follows along. The
        # drone drops the old id when its watchdog messages stop.
        in_control = self._apply_registration(connect_resp)
        logger.warning(
            f"Registered with the drone again: client id {self.client_id}, was "
            f"{old_client_id}, {'in control' if in_control else 'not in control'}"
        )
        if not in_control:
            return
        # As after connect(): no thrust left from before the break, and the drone's clock
        # set. The control callbacks run after this, so what they set is not zeroed.
        self.motion._send_zero()
        if not self._ctrl_client.flush():
            logger.warning("The zero thruster setpoint did not go out after registering again")
        # Before the clock request, which can take long enough for the drone to drop a client
        # that stays quiet
        self._watchdog_publisher.resume()
        try:
            self.config.set_drone_time(int(time.time()))
        except (blueye.protocol.exceptions.ResponseTimeout, RequestError) as e:
            logger.warning(f"Could not set the drone's clock after registering again: {e!r}")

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

        Will disconnect other clients until the client is in control of the drone. The drone
        keeps the last motion input of the client that had control, so the thruster setpoints
        are zeroed when control has been taken.

        The drone never gives control to an observer, so an observer that disconnected the
        other clients would leave the drone with nobody in control. An observer connection
        therefore raises before anything is sent. So does a client the drone has dropped,
        which the drone lists as an observer, see
        [`auto_reconnect`][blueye.sdk.drone.Drone.auto_reconnect].

        Args:
            timeout (int, optional): The timeout for taking control.

        Raises:
            RuntimeError: If the client is connected as an observer, if the drone has dropped
                it, or if it could not take control of the drone in the given time.
        """
        if self._connected_as_observer:
            raise RuntimeError(
                "This client is connected as an observer, and the drone never gives control "
                "to an observer. Disconnect and connect without connect_as_observer=True to "
                "take control."
            )
        if self._dropped_by_drone:
            raise RuntimeError(
                "The drone has dropped this client and lists it as an observer, which it "
                "never gives control. Disconnect and connect again to take control."
            )
        start_time = time.time()
        client_in_control = self.get_client_in_control()
        while self.client_id != client_in_control:
            if time.time() - start_time > timeout:
                raise RuntimeError("Could not take control of the drone in the given time")
            resp = self._req_rep_client.disconnect_client(client_in_control)
            client_in_control = resp.client_id_in_control
        with self._hold_control_announcements():
            with self._control_lock:
                # A client list published before the drone's reply can still be on its way
                self._reply_grace_until = time.monotonic() + self._REPLY_GRACE
                gained_control = self._store_in_control(True)
            if gained_control:
                self._zero_after_gaining_control()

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

    def ping(self, timeout: Optional[float] = None):
        """Ping the drone.

        Args:
            timeout (float, optional): Seconds to wait for the answer. Left out,
                [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] is used.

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
