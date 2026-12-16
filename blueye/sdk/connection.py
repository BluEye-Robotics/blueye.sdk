from __future__ import annotations

import importlib.metadata
import logging
import platform
import queue
import threading
import time
import warnings
import uuid
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

import blueye.protocol
import proto
import zmq

from .constants import MOTION_INPUT_RATE

logger = logging.getLogger(__name__)


class WatchdogPublisher(threading.Thread):
    """A thread that publishes watchdog messages to keep the connection alive.

    Args:
        parent_drone (blueye.sdk.Drone): The parent drone instance.
        context (zmq.Context, optional): The ZeroMQ context.
    """

    def __init__(self, parent_drone: "blueye.sdk.Drone", context: zmq.Context = None):
        super().__init__(daemon=True)
        self._parent_drone = parent_drone
        self._zmq_context = context or zmq.Context().instance()
        self._socket = self._zmq_context.socket(zmq.PUB)
        self._socket.connect(f"tcp://{self._parent_drone._ip}:5557")
        self._exit_flag = threading.Event()
        self._paused = False
        # Held while a watchdog message is built and sent, so that pause() returns with none
        # on its way
        self._send_lock = threading.Lock()

    def run(self):
        """Run the watchdog publisher thread.

        The first pet goes out after a second, not at once. The control socket that carries the
        zero setpoint sent on connect has only just been opened, and a PUB socket can drop what
        it is given before its subscription is set up, so the delay gives the zero a head
        start. The drone pets its own watchdog on a control handover anyway.
        """
        duration = 0
        WATCHDOG_DELAY = 1
        while not self._exit_flag.wait(WATCHDOG_DELAY):
            self.pet_watchdog(duration)
            duration += 1

    def pet_watchdog(self, duration):
        """Send a watchdog message.

        Nothing is sent before the drone has handed out a client id. A pet with client id 0
        counts as the client in control whenever nobody is, so an unregistered client must stay
        quiet. Nothing is sent while paused either.

        Args:
            duration (int): The duration of the connection.
        """
        with self._send_lock:
            if self._parent_drone.client_id is None or self._paused:
                return
            msg = blueye.protocol.WatchdogCtrl(
                connection_duration={"value": duration}, client_id=self._parent_drone.client_id
            )
            self._socket.send_multipart(
                [
                    bytes(msg._pb.DESCRIPTOR.full_name, "utf-8"),
                    blueye.protocol.WatchdogCtrl.serialize(msg),
                ]
            )

    def pause(self):
        """Send no watchdog messages until `resume`.

        For a client that registers again: a watchdog message from the client in control arms
        the thrusters, so none goes out with the new client id before the zero setpoint has.
        A message that is being sent has gone out when this returns.
        """
        with self._send_lock:
            self._paused = True

    def resume(self):
        """Send watchdog messages again after `pause`."""
        with self._send_lock:
            self._paused = False

    def stop(self):
        """Stop the watchdog thread started by run()."""
        self._exit_flag.set()


class MotionInputPublisher(threading.Thread):
    """A thread that sends the motion input at a fixed rate while the client is in control.

    The setters of [`Motion`][blueye.sdk.motion.Motion] store a setpoint, and this thread sends
    the latest one [`MOTION_INPUT_RATE`][blueye.sdk.constants.MOTION_INPUT_RATE] times a second.
    So the drone gets the same number of messages however often a script calls a setter.

    Args:
        parent_drone (blueye.sdk.Drone): The parent drone instance.
    """

    def __init__(self, parent_drone: "blueye.sdk.Drone"):
        super().__init__(daemon=True)
        self._parent_drone = parent_drone
        self._exit_flag = threading.Event()

    def run(self):
        """Run the motion input publisher thread."""
        period = 1 / MOTION_INPUT_RATE
        next_send = time.monotonic() + period
        failing = False
        while not self._exit_flag.wait(max(0.0, next_send - time.monotonic())):
            try:
                self._parent_drone.motion._publish_setpoint()
                failing = False
            except ConnectionError:
                # The connection was closed under the thread, which stop() is about to end
                return
            except Exception:
                # The thread must outlive one bad period, or motion input would stop for good
                # while the watchdog carries on. Logged once per run of failures.
                if not failing:
                    logger.exception("Could not send the motion input, trying again")
                failing = True
            next_send += period
            now = time.monotonic()
            if next_send < now:
                # Fell behind, for instance while the computer slept. Carry on from now, with
                # no burst to catch up.
                next_send = now + period

    def stop(self):
        """Stop the thread started by run()."""
        self._exit_flag.set()


class Callback(NamedTuple):
    """Specifications for callback for telemetry messages.

    Attributes:
        message_filter (List[proto.messages.Message]): The list of message types to filter.
        function (Callable[[str, proto.message.Message], None]): The callback function.
        pass_raw_data (bool): Whether to pass raw data to the callback.
        uuid_hex (str): The UUID of the callback in hexadecimal format.
        kwargs (Dict[str, Any]): Additional keyword arguments for the callback.
    """

    message_filter: List[proto.messages.Message]
    function: Callable[[str, proto.message.Message], None]
    pass_raw_data: bool
    uuid_hex: str
    kwargs: Dict[str, Any]


class TelemetryClient(threading.Thread):
    """A thread that handles telemetry messages from the drone"""

    def __init__(self, parent_drone: "blueye.sdk.Drone", context: zmq.Context = None):
        """Initialize the TelemetryClient.

        Args:
            parent_drone (blueye.sdk.Drone): The parent drone instance.
            context (zmq.Context, optional): The ZeroMQ context.
        """
        super().__init__(daemon=True)
        self._parent_drone = parent_drone
        self._zmq_context = context or zmq.Context().instance()
        self._socket = self._zmq_context.socket(zmq.SUB)
        self._socket.connect(f"tcp://{self._parent_drone._ip}:5555")
        self._socket.setsockopt_string(zmq.SUBSCRIBE, "")
        self._exit_flag = threading.Event()
        self._state_lock = threading.Lock()
        self._callbacks_lock = threading.Lock()
        self._callbacks: List[Callback] = []
        self._state: Dict[proto.message.Message, bytes] = {}
        """`_state` is dictionary of the latest received messages, where the key is the protobuf
        message class, eg. blueye.protocol.DepthTel and the value is the serialized protobuf
        message"""
        # When each message type last arrived, on the monotonic clock
        self._received_at: Dict[proto.message.Message, float] = {}
        # When anything last arrived. Starts at creation, so a drone that never sends anything
        # counts as silent from then on.
        self._last_received = time.monotonic()

    def _handle_message(self, msg: Tuple[bytes, bytes]):
        """Handle an incoming telemetry message.

        Args:
            msg (Tuple[bytes, bytes]): The message type and payload.
        """
        received_at = time.monotonic()
        # A message of a type this SDK does not know still shows that the link is up
        self._last_received = received_at
        msg_type_name = msg[0].decode("utf-8").replace("blueye.protocol.", "")
        try:
            msg_type = blueye.protocol.__getattribute__(msg_type_name)
        except AttributeError:
            # If a new telemetry message is introduced before the SDK is updated this can
            # be a common occurrence, so choosing to log with info instead of warning
            logger.info(f"Ignoring unknown message type: {msg_type_name}")
            return
        msg_payload = msg[1]
        with self._state_lock:
            self._state[msg_type] = msg_payload
            self._received_at[msg_type] = received_at
        # Iterate over a snapshot so a callback can add or remove callbacks (including itself)
        # without skipping the next entry in the list.
        with self._callbacks_lock:
            callbacks = list(self._callbacks)
        for callback in callbacks:
            if msg_type in callback.message_filter or callback.message_filter == []:
                # An exception from one callback must not take down the telemetry thread, which
                # would silently freeze every telemetry getter at the last cached value.
                try:
                    if callback.pass_raw_data:
                        callback.function(msg_type_name, msg_payload, **callback.kwargs)
                    else:
                        msg_deserialized = msg_type.deserialize(msg_payload)
                        callback.function(msg_type_name, msg_deserialized, **callback.kwargs)
                except Exception:
                    logger.exception(
                        f"Telemetry callback {callback.function!r} raised on {msg_type_name}, "
                        "ignoring"
                    )

    def run(self):
        """Run the telemetry client thread."""
        poller = zmq.Poller()
        poller.register(self._socket, zmq.POLLIN)

        while not self._exit_flag.is_set():
            events_to_be_processed = poller.poll(10)
            if len(events_to_be_processed) > 0:
                msg = self._socket.recv_multipart()
                self._handle_message(msg)

    def add_callback(
        self,
        msg_filter: List[proto.message.Message],
        callback_function: Callable[[str, proto.message.Message], None],
        raw: bool,
        **kwargs: Dict[str, Any],
    ) -> str:
        """Add a callback for telemetry messages.

        Args:
            msg_filter (List[proto.message.Message]): The list of message types to run the callback
                                                      function for.
            callback_function (Callable[[str, proto.message.Message], None]): The callback function.
            raw (bool): Whether to pass raw data to the callback.
            **kwargs: Additional keyword arguments for the callback.

        Returns:
            str: The UUID of the callback in hexadecimal format.
        """
        uuid_hex = uuid.uuid1().hex
        with self._callbacks_lock:
            self._callbacks.append(Callback(msg_filter, callback_function, raw, uuid_hex, kwargs))
        return uuid_hex

    def remove_callback(self, callback_id: str):
        """Remove a callback by its UUID.

        Args:
            callback_id (str): The UUID of the callback to remove.
        """
        with self._callbacks_lock:
            for index, callback in enumerate(self._callbacks):
                if callback.uuid_hex == callback_id:
                    del self._callbacks[index]
                    return
        logger.warning(f"Callback with id {callback_id} not found, ignoring")

    def get(self, key: proto.message.Message) -> bytes:
        """Get the latest received message of a specific type.

        Args:
            key (proto.message.Message): The message type to retrieve.

        Returns:
            bytes: The serialized message payload.
        """
        with self._state_lock:
            return self._state[key]

    def get_age(self, key: proto.message.Message) -> Optional[float]:
        """Seconds since a message of a specific type last arrived.

        Args:
            key (proto.message.Message): The message type.

        Returns:
            The age of the stored message in seconds, or None if none has arrived.
        """
        with self._state_lock:
            received_at = self._received_at.get(key)
        if received_at is None:
            return None
        return time.monotonic() - received_at

    def seconds_since_last_message(self) -> float:
        """Seconds since a telemetry message of any type last arrived.

        Counted from when the client was created until the first message has arrived.
        """
        return time.monotonic() - self._last_received

    def stop(self):
        """Stop the telemetry client thread."""
        self._exit_flag.set()


class CtrlClient(threading.Thread):
    """A thread that handles control messages to the drone."""

    def __init__(
        self,
        parent_drone: "blueye.sdk.Drone",
        context: zmq.Context = None,
    ):
        """Initialize the CtrlClient.

        Args:
            parent_drone (blueye.sdk.Drone): The parent drone instance.
            context (zmq.Context, optional): The ZeroMQ context.
        """
        super().__init__(daemon=True)
        self._zmq_context = context or zmq.Context().instance()
        self._parent_drone = parent_drone
        self._drone_pub_socket = self._zmq_context.socket(zmq.PUB)
        self._drone_pub_socket.connect(f"tcp://{self._parent_drone._ip}:5557")
        self._messages_to_send = queue.Queue()
        self._exit_flag = threading.Event()

    def run(self):
        """Run the control client thread."""
        while not self._exit_flag.is_set():
            try:
                msg = self._messages_to_send.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                self._drone_pub_socket.send_multipart(
                    [
                        bytes(msg._pb.DESCRIPTOR.full_name, "utf-8"),
                        msg.__class__.serialize(msg),
                    ]
                )
            finally:
                self._messages_to_send.task_done()

    def flush(self, timeout: float = 1.0) -> bool:
        """Wait until every queued control message has been handed to the socket.

        The messages are sent from the thread, so a message queued right before
        [`stop`][blueye.sdk.connection.CtrlClient.stop] or
        [`disconnect`][blueye.sdk.drone.Drone.disconnect] would otherwise be lost.

        Args:
            timeout (float, optional): Seconds to wait for the queue to drain.

        Returns:
            True if the queue is empty, False if it still held messages when the time ran out.
        """
        deadline = time.monotonic() + timeout
        q = self._messages_to_send
        with q.all_tasks_done:
            while q.unfinished_tasks:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not q.all_tasks_done.wait(remaining):
                    return False
        return True

    def stop(self):
        """Stop the control client thread, after sending what is still queued."""
        if self.is_alive() and not self.flush():
            logger.warning("Control messages were still queued when the connection was closed")
        self._exit_flag.set()

    def set_lights(self, value: float):
        """Set the intensity of the lights.

        Args:
            value (float): The intensity value.
        """
        msg = blueye.protocol.LightsCtrl(lights={"value": value})
        self._messages_to_send.put(msg)

    def set_guest_port_lights(self, value: float):
        """Set the intensity of the guest port lights.

        Args:
            value (float): The intensity value.
        """
        msg = blueye.protocol.GuestportLightsCtrl(lights={"value": value})
        self._messages_to_send.put(msg)

    def set_water_density(self, value: float):
        """Set the water density.

        Args:
            value (float): The water density value.
        """
        msg = blueye.protocol.WaterDensityCtrl(density={"value": value})
        self._messages_to_send.put(msg)

    def set_tilt_velocity(self, value: float):
        """Set the tilt velocity.

        Args:
            value (float): The tilt velocity value.
        """
        msg = blueye.protocol.TiltVelocityCtrl(velocity={"value": value})
        self._messages_to_send.put(msg)

    def set_tilt_stabilization(self, enabled: bool):
        """Enable or disable tilt stabilization.

        Args:
            enabled (bool): Whether to enable tilt stabilization.
        """
        msg = blueye.protocol.TiltStabilizationCtrl(state={"enabled": enabled})
        self._messages_to_send.put(msg)

    def set_motion_input(
        self,
        surge: float,
        sway: float,
        heave: float,
        yaw: float,
        slow: float,
        boost: float,
        roll: float = 0.0,
        pitch: float = 0.0,
    ):
        """Set the motion input values.

        Args:
            surge (float): The surge value.
            sway (float): The sway value.
            heave (float): The heave value.
            yaw (float): The yaw value.
            slow (float): The slow value.
            boost (float): The boost value.
            roll (float): The roll value. Only the Blueye X7 acts on it.
            pitch (float): The pitch value. Only the Blueye X7 acts on it.
        """
        msg = blueye.protocol.MotionInputCtrl(
            motion_input={
                "surge": surge,
                "sway": sway,
                "heave": heave,
                "roll": roll,
                "pitch": pitch,
                "yaw": yaw,
                "slow": slow,
                "boost": boost,
            }
        )
        self._messages_to_send.put(msg)

    def set_auto_depth_state(self, enabled: bool):
        """Enable or disable auto depth control.

        Args:
            enabled (bool): Whether to enable auto depth control.
        """
        msg = blueye.protocol.AutoDepthCtrl(state={"enabled": enabled})
        self._messages_to_send.put(msg)

    def set_auto_heading_state(self, enabled: bool):
        """Enable or disable auto heading control.

        Args:
            enabled (bool): Whether to enable auto heading control.
        """
        msg = blueye.protocol.AutoHeadingCtrl(state={"enabled": enabled})
        self._messages_to_send.put(msg)

    def set_auto_altitude_state(self, enabled: bool):
        """Enable or disable auto altitude control.

        Args:
            enabled (bool): Whether to enable auto altitude control.
        """
        msg = blueye.protocol.AutoAltitudeCtrl(state={"enabled": enabled})
        self._messages_to_send.put(msg)

    def set_station_keeping_state(self, enabled: bool):
        """Enable or disable station keeping.

        Args:
            enabled (bool): Whether to enable station keeping.
        """
        msg = blueye.protocol.StationKeepingCtrl(state={"enabled": enabled})
        self._messages_to_send.put(msg)

    def set_weather_vaning_state(self, enabled: bool):
        """Enable or disable weather vaning.

        Args:
            enabled (bool): Whether to enable weather vaning.
        """
        msg = blueye.protocol.WeatherVaningCtrl(state={"enabled": enabled})
        self._messages_to_send.put(msg)

    def set_recording_state(
        self,
        main_enabled: bool,
        guestport_enabled: bool,
        multibeam_enabled: Optional[bool] = None,
    ):
        """Set the recording state of every recorder at once.

        The drone applies all three flags from one `RecordCtrl`, so a recorder left out of the
        message is stopped. Pass the current state of the recorders that should not change.

        Args:
            main_enabled (bool): Whether the main camera records.
            guestport_enabled (bool): Whether the guest port camera records.
            multibeam_enabled (bool, optional): Whether the multibeam records. Left out, the
                state the drone last reported in `RecordStateTel` is kept, or off if the drone
                has not reported one.
        """
        if multibeam_enabled is None:
            record_state_tel = self._parent_drone.telemetry.get(blueye.protocol.RecordStateTel)
            multibeam_enabled = (
                record_state_tel is not None
                and record_state_tel.record_state.multibeam_is_recording
            )
        msg = blueye.protocol.RecordCtrl(
            record_on={
                "main": main_enabled,
                "guestport": guestport_enabled,
                "multibeam": multibeam_enabled,
            }
        )
        self._messages_to_send.put(msg)

    def take_still_picture(self):
        """Take a still picture."""
        msg = blueye.protocol.TakePictureCtrl()
        self._messages_to_send.put(msg)

    def set_gripper_velocities(self, grip: float, rotation: float):
        """Set the gripper velocities.

        Args:
            grip (float): The grip velocity.
            rotation (float): The rotation velocity.
        """
        msg = blueye.protocol.GripperCtrl(
            gripper_velocities={"grip_velocity": grip, "rotate_velocity": rotation}
        )
        self._messages_to_send.put(msg)

    def set_laser_intensity(self, intensity: float, modulated: bool = False):
        """Set the laser intensity.

        Args:
            intensity (float): The laser intensity value.
            modulated (bool, optional): Modulate the laser at 5 Hz for dot tracking.
        """
        msg = blueye.protocol.LaserCtrl(laser={"value": intensity, "modulated": modulated})
        self._messages_to_send.put(msg)

    def set_turbidity_filter(self, enabled: bool, intensity: float):
        """Set the turbidity filter on the main camera.

        Args:
            enabled (bool): Whether the filter is enabled.
            intensity (float): The filter intensity (0..1).
        """
        msg = blueye.protocol.SetTurbidityFilterCtrl(
            turbidity_filter={"enabled": enabled, "intensity": intensity}
        )
        self._messages_to_send.put(msg)

    def set_color_correction(self, enabled: bool, intensity: float):
        """Set the color correction filter on the main camera.

        Args:
            enabled (bool): Whether the filter is enabled.
            intensity (float): The filter intensity (0..1).
        """
        msg = blueye.protocol.SetColorCorrectionCtrl(
            color_correction_filter={"enabled": enabled, "intensity": intensity}
        )
        self._messages_to_send.put(msg)

    def set_camera_pan_tilt_zoom(self, pan: float, tilt: float, zoom: float):
        """Set the digital pan, tilt and zoom of the main camera.

        Args:
            pan (float): Horizontal pan (-1..1), 0 is centre.
            tilt (float): Vertical tilt (-1..1), 0 is centre.
            zoom (float): Zoom level (0..1), 0 is no zoom.
        """
        msg = blueye.protocol.CameraPanTiltZoomCtrl(
            camera_pan_tilt_zoom={"pan": pan, "tilt": tilt, "zoom": zoom}
        )
        self._messages_to_send.put(msg)

    def rescan_cv_models(self):
        """Ask the drone to rescan the installed computer vision model packages."""
        self._messages_to_send.put(blueye.protocol.RescanCvModelsCtrl())

    def run_mission(self):
        msg = blueye.protocol.RunMissionCtrl()
        self._messages_to_send.put(msg)

    def pause_mission(self):
        msg = blueye.protocol.PauseMissionCtrl()
        self._messages_to_send.put(msg)

    def clear_mission(self):
        msg = blueye.protocol.ClearMissionCtrl()
        self._messages_to_send.put(msg)

    def set_multibeam_servo_angle(self, angle: float) -> None:
        """Set the angle of the servo on the multibeam skid.

        Args:
            angle (float): The angle in degrees.
        """
        msg = blueye.protocol.MultibeamServoCtrl(servo={"angle": angle})
        self._messages_to_send.put(msg)

    def set_generic_servo_position(
        self, position: float, gp_number: blueye.protocol.GuestPortNumber
    ) -> None:
        """Set the position of a generic servo on a guest port.

        Args:
            position (float): The position (0..1), the drone clamps values outside that range.
            gp_number (blueye.protocol.GuestPortNumber): The guest port number.
        """
        msg = blueye.protocol.GenericServoCtrl(
            servo={"value": position, "guest_port_number": gp_number}
        )
        self._messages_to_send.put(msg)

    def set_generic_servo_angle(
        self, angle: float, gp_number: blueye.protocol.GuestPortNumber
    ) -> None:
        """Set the position of a generic servo from an angle in -90..90 degrees.

        Deprecated, the protocol takes a 0..1 position and not an angle. Use
        [`set_generic_servo_position`][blueye.sdk.connection.CtrlClient.set_generic_servo_position].

        Args:
            angle (float): The angle in degrees (-90..90), mapped linearly onto 0..1.
            gp_number (blueye.protocol.GuestPortNumber): The guest port number.
        """
        warnings.warn(
            "`CtrlClient.set_generic_servo_angle` is deprecated and will be removed in the next "
            "major version. Use `CtrlClient.set_generic_servo_position()` instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        self.set_generic_servo_position((angle + 90) / 180, gp_number)


def message_type_name(msg: proto.message.MessageMeta | str) -> str:
    """Return the short name of a message type, as the drone's requests expect it.

    Both `blueye.protocol.DepthTel` and `"blueye.protocol.DepthTel"` give `"DepthTel"`.
    """
    full_name = msg.meta.full_name if type(msg) is proto.message.MessageMeta else msg
    return full_name.replace("blueye.protocol.", "")


class RequestError(Exception):
    """The drone answered a request with something other than the reply the request expects."""


class RequestFailed(RequestError):
    """The drone answered a request with its empty error reply.

    The drone sends `google.protobuf.Empty` in place of the reply when it does not know the
    request type, which is what a request added in a newer Blunux version gets from an older
    drone, when it cannot parse the request, and when handling the request failed on the drone.
    """


class UnexpectedResponse(RequestError):
    """The drone answered a request with a reply of another type than the request expects."""


class _PendingRequest(NamedTuple):
    """A request waiting for the request thread, and where its outcome goes.

    Attributes:
        request (proto.message.Message): The request message.
        response_type (proto.message.MessageMeta): The reply type the request expects.
        deadline (float): The `time.monotonic()` time at which the caller stops waiting.
        outcome (queue.Queue): Receives the reply, or the exception to raise in the caller.
    """

    request: proto.message.Message
    response_type: proto.message.MessageMeta
    deadline: float
    outcome: queue.Queue


class ReqRepClient(threading.Thread):
    """A thread that handles request-reply messages to and from the drone.

    The drone answers one request at a time, across all of its clients, and the thread sends
    one request at a time and waits for its reply. A request made while another is in flight
    waits its turn, and that wait counts against its timeout.

    Every request method takes a `timeout` in seconds. Left out, the
    [`request_timeout`][blueye.sdk.drone.Drone.request_timeout] of the drone is used. When no
    reply arrives in time the method raises `blueye.protocol.exceptions.ResponseTimeout` and
    the thread replaces its socket, since a ZeroMQ request socket cannot send again before it
    has received. The next request then goes out on a fresh socket, and a reply that arrives
    late is dropped with the old one.
    """

    _PORT = 5556
    _EMPTY_REPLY = "google.protobuf.Empty"

    def __init__(self, parent_drone: "blueye.sdk.Drone", context: zmq.Context = None):
        """Initialize the ReqRepClient.

        Args:
            parent_drone (blueye.sdk.Drone): The parent drone instance.
            context (zmq.Context, optional): The ZeroMQ context.
        """
        super().__init__(daemon=True)
        self._zmq_context = context or zmq.Context().instance()
        self._parent_drone = parent_drone
        self._socket = self._create_socket()
        self._requests_to_send = queue.Queue()
        self._exit_flag = threading.Event()

    def _create_socket(self) -> zmq.Socket:
        """Open a request socket to the drone."""
        socket = self._zmq_context.socket(zmq.REQ)
        socket.connect(f"tcp://{self._parent_drone._ip}:{self._PORT}")
        return socket

    @staticmethod
    def _get_client_info() -> blueye.protocol.ClientInfo:
        """Get client information.

        Returns:
            blueye.protocol.ClientInfo: The client information.
        """
        client_info = blueye.protocol.ClientInfo(
            type="SDK",
            version=f"{importlib.metadata.version('blueye.sdk')}",
            device_type="Computer",
            platform=f"{platform.system()}",
            platform_version=f"{platform.release()}",
            name=f"{platform.node()}",
        )
        return client_info

    @staticmethod
    def _parse_type_to_string(msg: proto.message.MessageMeta | str) -> str:
        """Parse the message type to a string.

        Args:
            msg (proto.message.MessageMeta | str): The message type.

        Returns:
            str: The parsed message type as a string.
        """
        return message_type_name(msg)

    def run(self):
        """Run the request-reply client thread."""
        try:
            while not self._exit_flag.is_set():
                try:
                    pending = self._requests_to_send.get(timeout=0.1)
                except queue.Empty:
                    continue
                if time.monotonic() >= pending.deadline:
                    # The caller gave up while the request was queued behind a slow one. Sending
                    # it now would change the drone after the caller was told it did not happen.
                    continue
                request = pending.request
                self._socket.send_multipart(
                    [
                        bytes(request._pb.DESCRIPTOR.full_name, "utf-8"),
                        request.__class__.serialize(request),
                    ]
                )
                if not self._wait_for_reply(pending.deadline):
                    # The socket cannot send again before it has received, and the reply may
                    # never come, so the next request gets a new socket. Linger 0 drops the
                    # request if it never left.
                    self._socket.close(linger=0)
                    self._socket = self._create_socket()
                    continue
                reply = self._socket.recv_multipart()
                try:
                    outcome = self._parse_reply(request, pending.response_type, reply)
                except Exception as e:  # Raised in the caller, the thread carries on
                    outcome = e
                pending.outcome.put(outcome)
        finally:
            # A failed connect() leaves no reference to this client behind, so close the socket
            # here rather than leave its file descriptors to the garbage collector
            self._socket.close(linger=0)

    def _wait_for_reply(self, deadline: float) -> bool:
        """Wait for the reply to the request just sent, in short steps so that stop() is seen.

        A drone that never answers would otherwise keep the thread, and its socket, alive for as
        long as the script runs, one more for every failed connect() in a retry loop.

        Args:
            deadline (float): The `time.monotonic()` time to stop waiting at.

        Returns:
            bool: True when the reply has arrived, False when the deadline passed or the thread
                was stopped first.
        """
        while not self._exit_flag.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if self._socket.poll(min(100, remaining * 1000)):
                return True
        return False

    @classmethod
    def _parse_reply(
        cls,
        request: proto.message.Message,
        response_type: proto.message.MessageMeta,
        reply: List[bytes],
    ) -> proto.message.Message:
        """Deserialize a reply after checking that it is of the type the request expects.

        The drone names the type of every reply in the first frame. Without the check its empty
        error reply would be read as a reply with every field at its default value.

        Raises:
            RequestFailed: If the drone answered with its empty error reply.
            UnexpectedResponse: If the reply is of another type, or is not a type name and a
                payload.
        """
        request_name = request._pb.DESCRIPTOR.full_name
        expected_name = response_type.pb().DESCRIPTOR.full_name
        if len(reply) != 2:
            raise UnexpectedResponse(
                f"The drone answered {request_name} with {len(reply)} message frames, "
                "expected a type name and a payload"
            )
        reply_name = reply[0].decode("utf-8", errors="replace")
        if reply_name == cls._EMPTY_REPLY:
            raise RequestFailed(
                f"The drone answered {request_name} with an empty error reply. Either this "
                "Blunux version does not know the request, or the drone failed to handle it"
            )
        if reply_name != expected_name:
            raise UnexpectedResponse(
                f"The drone answered {request_name} with {reply_name}, expected {expected_name}"
            )
        return response_type.deserialize(reply[1])

    def stop(self):
        """Stop the request-reply client thread."""
        self._exit_flag.set()

    def _send_request_get_response(
        self,
        request: proto.message.Message,
        expected_response: proto.message.Message,
        timeout: Optional[float] = None,
    ):
        """Send a request and get the response.

        Args:
            request (proto.message.Message): The request message.
            expected_response (proto.message.Message): The expected response message type.
            timeout (float, optional): Seconds to wait for the response, counted from this call.
                Left out, the drone's `request_timeout` is used.

        Returns:
            proto.message.Message: The response message.

        Raises:
            blueye.protocol.exceptions.ResponseTimeout: If no response is received before the timeout.
            RequestFailed: If the drone answers with its empty error reply.
            UnexpectedResponse: If the drone answers with a reply of another type.
        """
        if timeout is None:
            timeout = self._parent_drone.request_timeout
        outcome_queue = queue.Queue(maxsize=1)
        self._requests_to_send.put(
            _PendingRequest(request, expected_response, time.monotonic() + timeout, outcome_queue)
        )
        try:
            outcome = outcome_queue.get(timeout=timeout)
        except queue.Empty:
            raise blueye.protocol.exceptions.ResponseTimeout(
                "No response received from drone before timeout"
            )
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def ping(self, timeout: Optional[float] = None) -> blueye.protocol.PingRep:
        """Send a ping request to the drone.

        Args:
            timeout (float, optional): Seconds to wait for the response.

        Returns:
            blueye.protocol.PingRep: The ping response.
        """
        request = blueye.protocol.PingReq()
        return self._send_request_get_response(request, blueye.protocol.PingRep, timeout)

    def get_camera_parameters(
        self, camera: blueye.protocol.Camera, timeout: Optional[float] = None
    ) -> blueye.protocol.CameraParameters:
        """Get the camera parameters.

        Args:
            camera (blueye.protocol.Camera): The camera instance.
            timeout (float, optional): Seconds to wait for the response.

        Returns:
            The camera parameters.
        """
        request = blueye.protocol.GetCameraParametersReq(camera=camera)
        response = self._send_request_get_response(
            request, blueye.protocol.GetCameraParametersRep, timeout
        )
        return response.camera_parameters

    def set_camera_parameters(
        self,
        parameters: blueye.protocol.CameraParameters,
        timeout: Optional[float] = None,
    ) -> blueye.protocol.SetCameraParametersRep:
        """Set the camera parameters.

        Args:
            parameters (blueye.protocol.CameraParameters): The camera parameters.
            timeout (float, optional): Seconds to wait for the response.

        Returns:
            The response message.
        """
        request = blueye.protocol.SetCameraParametersReq(camera_parameters=parameters)
        return self._send_request_get_response(
            request, blueye.protocol.SetCameraParametersRep, timeout
        )

    def get_overlay_parameters(
        self, timeout: Optional[float] = None
    ) -> blueye.protocol.OverlayParameters:
        """Get the overlay parameters.

        Args:
            timeout (float, optional): Seconds to wait for the response.

        Returns:
            blueye.protocol.OverlayParameters: The overlay parameters.
        """
        request = blueye.protocol.GetOverlayParametersReq()
        response = self._send_request_get_response(
            request, blueye.protocol.GetOverlayParametersRep, timeout
        )
        return response.overlay_parameters

    def set_overlay_parameters(
        self, parameters: blueye.protocol.OverlayParameters, timeout: Optional[float] = None
    ) -> blueye.protocol.SetOverlayParametersRep:
        """Set the overlay parameters.

        Args:
            parameters (blueye.protocol.OverlayParameters): The overlay parameters.
            timeout (float, optional): Seconds to wait for the response.

        Returns:
            The response message.
        """
        request = blueye.protocol.SetOverlayParametersReq(overlay_parameters=parameters)
        return self._send_request_get_response(
            request, blueye.protocol.SetOverlayParametersRep, timeout
        )

    def sync_time(self, time: int, timeout: Optional[float] = None) -> blueye.protocol.SyncTimeRep:
        """Synchronize the time with the drone.

        Args:
            time (int): The Unix timestamp to synchronize.
            timeout (float, optional): Seconds to wait for the response.

        Returns:
            The response message.
        """
        request = blueye.protocol.SyncTimeReq(
            time={"unix_timestamp": {"seconds": time, "nanos": 0}}
        )
        return self._send_request_get_response(request, blueye.protocol.SyncTimeRep, timeout)

    def connect_client(
        self,
        client_info: blueye.protocol.ClientInfo = None,
        is_observer: bool = False,
        timeout: Optional[float] = None,
    ) -> blueye.protocol.ConnectClientRep:
        """Connect a client to the drone.

        Args:
            client_info (blueye.protocol.ClientInfo, optional): The client information.
            is_observer (bool, optional): Whether the client is an observer.
            timeout (float, optional): Seconds to wait for the response.

        Returns:
            The connect client response.
        """
        client = client_info or self._get_client_info()
        client.is_observer = is_observer
        request = blueye.protocol.ConnectClientReq(client_info=client)
        return self._send_request_get_response(request, blueye.protocol.ConnectClientRep, timeout)

    def disconnect_client(
        self, client_id: int, timeout: Optional[float] = None
    ) -> blueye.protocol.DisconnectClientRep:
        """Disconnect a client from the drone.

        Args:
            client_id (int): The client ID.
            timeout (float, optional): Seconds to wait for the response.

        Returns:
            The disconnect client response.
        """
        request = blueye.protocol.DisconnectClientReq(client_id=client_id)
        return self._send_request_get_response(
            request, blueye.protocol.DisconnectClientRep, timeout
        )

    def set_telemetry_msg_publish_frequency(
        self,
        msg: proto.message.MessageMeta | str,
        frequency: float,
        timeout: Optional[float] = None,
    ) -> blueye.protocol.SetPubFrequencyRep:
        """Set the telemetry message publish frequency.

        Args:
            msg (proto.message.MessageMeta | str): The message type.
            frequency (float): The publish frequency.
            timeout (float, optional): Seconds to wait for the response.

        Returns:
            The set publish frequency response.
        """
        message_type = self._parse_type_to_string(msg)
        request = blueye.protocol.SetPubFrequencyReq(
            message_type=message_type,
            frequency=frequency,
        )
        return self._send_request_get_response(request, blueye.protocol.SetPubFrequencyRep, timeout)

    def set_telemetry_msg_log_frequency(
        self,
        msg: proto.message.MessageMeta | str,
        frequency: float,
        timeout: Optional[float] = None,
    ) -> blueye.protocol.SetLogFrequencyRep:
        """Set how often a telemetry message is written to the dive log.

        Args:
            msg (proto.message.MessageMeta | str): The message type.
            frequency (float): The log frequency.
            timeout (float, optional): Seconds to wait for the response.

        Returns:
            The set log frequency response.
        """
        message_type = self._parse_type_to_string(msg)
        request = blueye.protocol.SetLogFrequencyReq(
            message_type=message_type,
            frequency=frequency,
        )
        return self._send_request_get_response(request, blueye.protocol.SetLogFrequencyRep, timeout)

    def get_telemetry_msg(
        self, msg: proto.message.MessageMeta | str, timeout: Optional[float] = None
    ) -> blueye.protocol.GetTelemetryRep:
        """Get a telemetry message.

        Args:
            msg (proto.message.MessageMeta | str): The message type.
            timeout (float, optional): Seconds to wait for the response.

        Returns:
            The telemetry message.
        """
        message_type = self._parse_type_to_string(msg)
        request = blueye.protocol.GetTelemetryReq(message_type=message_type)
        return self._send_request_get_response(request, blueye.protocol.GetTelemetryRep, timeout)

    def get_active_mission(self, timeout: Optional[float] = None) -> blueye.protocol.GetMissionRep:
        """Get the active mission from the drone"""
        request = blueye.protocol.GetMissionReq()
        return self._send_request_get_response(request, blueye.protocol.GetMissionRep, timeout)

    def set_mission(
        self, mission: blueye.protocol.Mission, timeout: Optional[float] = None
    ) -> blueye.protocol.SetMissionRep:
        """Send a new mission to the drone

        Requires that the drone is ready to receive a new mission.
        """
        request = blueye.protocol.SetMissionReq(mission=mission)
        return self._send_request_get_response(request, blueye.protocol.SetMissionRep, timeout)
