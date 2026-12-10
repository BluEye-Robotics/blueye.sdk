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
        quiet.

        Args:
            duration (int): The duration of the connection.
        """
        if self._parent_drone.client_id is None:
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

    def stop(self):
        """Stop the watchdog thread started by run()."""
        self._exit_flag.set()


TELEMETRY_PORT = 5555
"""The port the drone publishes its telemetry on."""

MULTIBEAM_TELEMETRY_PORT = 5558
"""The port the multibeam sonar driver publishes `MultibeamPingTel` on.

The port is only open while a multibeam sonar is connected to a guest port."""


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

    def __init__(
        self,
        parent_drone: "blueye.sdk.Drone",
        context: zmq.Context = None,
        port: int = TELEMETRY_PORT,
        topics: Tuple[str, ...] = ("",),
        receive_high_water_mark: Optional[int] = None,
        share_callbacks_with: Optional["TelemetryClient"] = None,
    ):
        """Initialize the TelemetryClient.

        Args:
            parent_drone (blueye.sdk.Drone): The parent drone instance.
            context (zmq.Context, optional): The ZeroMQ context.
            port (int, optional): The port on the drone to subscribe to.
            topics (Tuple[str, ...], optional): The message type names to subscribe to, with
                the `blueye.protocol.` prefix. A name also matches every type that starts with
                it, and the default, an empty name, matches all.
            receive_high_water_mark (int, optional): How many messages the socket queues while
                the callbacks are busy, before it drops new ones. Left out, the ZeroMQ default
                of 1000 is used.
            share_callbacks_with (TelemetryClient, optional): Another client whose callbacks
                this client also calls. A callback added to or removed from either one applies
                to both.
        """
        super().__init__(daemon=True)
        self._parent_drone = parent_drone
        self._zmq_context = context or zmq.Context().instance()
        self._socket = self._zmq_context.socket(zmq.SUB)
        if receive_high_water_mark is not None:
            # Has to be set before connecting to apply
            self._socket.setsockopt(zmq.RCVHWM, receive_high_water_mark)
        self._socket.connect(f"tcp://{self._parent_drone._ip}:{port}")
        for topic in topics:
            self._socket.setsockopt_string(zmq.SUBSCRIBE, topic)
        self._exit_flag = threading.Event()
        self._state_lock = threading.Lock()
        if share_callbacks_with is None:
            self._callbacks_lock = threading.Lock()
            self._callbacks: List[Callback] = []
        else:
            self._callbacks_lock = share_callbacks_with._callbacks_lock
            self._callbacks = share_callbacks_with._callbacks
        self._state: Dict[proto.message.Message, bytes] = {}
        """`_state` is dictionary of the latest received messages, where the key is the protobuf
        message class, eg. blueye.protocol.DepthTel and the value is the serialized protobuf
        message"""

    def _handle_message(self, msg: Tuple[bytes, bytes]):
        """Handle an incoming telemetry message.

        Args:
            msg (Tuple[bytes, bytes]): The message type and payload.
        """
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

        try:
            while not self._exit_flag.is_set():
                events_to_be_processed = poller.poll(10)
                if len(events_to_be_processed) > 0:
                    msg = self._socket.recv_multipart()
                    self._handle_message(msg)
        finally:
            # A drone object can connect many times, and each connection opens new sockets
            self._socket.close(linger=0)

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
        storage_location: blueye.protocol.StorageLocation = (
            blueye.protocol.StorageLocation.STORAGE_LOCATION_UNSPECIFIED
        ),
    ):
        """Set the recording state of every recorder at once.

        The drone applies all three flags from one `RecordCtrl`, so a recorder left out of the
        message is stopped. Pass the current state of the recorders that should not change.
        The storage location applies to the recorders this message starts; one that is
        already recording stays where it is.

        Args:
            main_enabled (bool): Whether the main camera records.
            guestport_enabled (bool): Whether the guest port camera records.
            multibeam_enabled (bool, optional): Whether the multibeam records. Left out, the
                state the drone last reported in `RecordStateTel` is kept, or off if the drone
                has not reported one.
            storage_location (blueye.protocol.StorageLocation, optional): Where the recorders
                that start write their files. The drone takes unspecified as its internal
                storage, and ignores the field before Blunux 4.6.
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
            },
            storage_location=storage_location,
        )
        self._messages_to_send.put(msg)

    def take_still_picture(
        self,
        storage_location: blueye.protocol.StorageLocation = (
            blueye.protocol.StorageLocation.STORAGE_LOCATION_UNSPECIFIED
        ),
    ):
        """Take a still picture.

        Args:
            storage_location (blueye.protocol.StorageLocation, optional): Where the drone
                writes the picture. It takes unspecified as its internal storage, and ignores
                the field before Blunux 4.6.
        """
        msg = blueye.protocol.TakePictureCtrl(storage_location=storage_location)
        self._messages_to_send.put(msg)

    def format_removable_storage_device(self):
        """Format the USB drive on the drone, which deletes everything on it."""
        msg = blueye.protocol.FormatRemovableStorageDeviceCtrl()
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

    def activate_multibeam(self, config: blueye.protocol.MultibeamConfig) -> None:
        """Start the multibeam sonar with a configuration.

        Args:
            config (blueye.protocol.MultibeamConfig): The configuration the sonar starts with.
        """
        self._messages_to_send.put(blueye.protocol.ActivateMultibeamCtrl(config=config))

    def deactivate_multibeam(self) -> None:
        """Stop the multibeam sonar."""
        self._messages_to_send.put(blueye.protocol.DeactivateMultibeamCtrl())

    def set_multibeam_config(self, config: blueye.protocol.MultibeamConfig) -> None:
        """Change the configuration of a running multibeam sonar.

        Args:
            config (blueye.protocol.MultibeamConfig): The new configuration.
        """
        self._messages_to_send.put(blueye.protocol.SetMultibeamConfigCtrl(config=config))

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


class ReqRepClient(threading.Thread):
    """A thread that handles request-reply messages to and from the drone."""

    def __init__(self, parent_drone: "blueye.sdk.Drone", context: zmq.Context = None):
        """Initialize the ReqRepClient.

        Args:
            parent_drone (blueye.sdk.Drone): The parent drone instance.
            context (zmq.Context, optional): The ZeroMQ context.
        """
        super().__init__(daemon=True)
        self._zmq_context = context or zmq.Context().instance()
        self._parent_drone = parent_drone
        self._socket = self._zmq_context.socket(zmq.REQ)
        self._socket.connect(f"tcp://{self._parent_drone._ip}:5556")
        self._requests_to_send = queue.Queue()
        self._exit_flag = threading.Event()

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
                    msg, response_type, response_callback_queue = self._requests_to_send.get(
                        timeout=0.1
                    )
                    self._socket.send_multipart(
                        [
                            bytes(msg._pb.DESCRIPTOR.full_name, "utf-8"),
                            msg.__class__.serialize(msg),
                        ]
                    )
                except queue.Empty:
                    # No requests to send, so we can
                    continue
                # TODO: Deal with timeout
                if not self._wait_for_reply():
                    break
                resp = self._socket.recv_multipart()
                resp_deserialized = response_type.deserialize(resp[1])
                response_callback_queue.put(resp_deserialized)
        finally:
            # A failed connect() leaves no reference to this client behind, so close the socket
            # here rather than leave its file descriptors to the garbage collector
            self._socket.close(linger=0)

    def _wait_for_reply(self) -> bool:
        """Wait for the reply to the request just sent, in short steps so that stop() is seen.

        A drone that never answers would otherwise keep the thread, and its socket, alive for as
        long as the script runs, one more for every failed connect() in a retry loop.

        Returns:
            bool: True when the reply has arrived, False when the thread was stopped first.
        """
        while not self._socket.poll(100):
            if self._exit_flag.is_set():
                return False
        return True

    def stop(self):
        """Stop the request-reply client thread."""
        self._exit_flag.set()

    def _send_request_get_response(
        self,
        request: proto.message.Message,
        expected_response: proto.message.Message,
        timeout: float,
    ):
        """Send a request and get the response.

        Args:
            request (proto.message.Message): The request message.
            expected_response (proto.message.Message): The expected response message type.
            timeout (float): The timeout for the response.

        Returns:
            proto.message.Message: The response message.

        Raises:
            blueye.protocol.exceptions.ResponseTimeout: If no response is received before the timeout.
        """
        response_queue = queue.Queue(maxsize=1)
        self._requests_to_send.put((request, expected_response, response_queue))
        try:
            return response_queue.get(timeout=timeout)
        except queue.Empty:
            raise blueye.protocol.exceptions.ResponseTimeout(
                "No response received from drone before timeout"
            )

    def ping(self, timeout: float) -> blueye.protocol.PingRep:
        """Send a ping request to the drone.

        Args:
            timeout (float): The timeout for the response.

        Returns:
            blueye.protocol.PingRep: The ping response.
        """
        request = blueye.protocol.PingReq()
        return self._send_request_get_response(request, blueye.protocol.PingRep, timeout)

    def get_camera_parameters(
        self, camera: blueye.protocol.Camera, timeout: float = 0.5
    ) -> blueye.protocol.CameraParameters:
        """Get the camera parameters.

        Args:
            camera (blueye.protocol.Camera): The camera instance.
            timeout (float, optional): The timeout for the response.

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
        timeout: float = 0.5,
    ) -> blueye.protocol.SetCameraParametersRep:
        """Set the camera parameters.

        Args:
            parameters (blueye.protocol.CameraParameters): The camera parameters.
            timeout (float, optional): The timeout for the response.

        Returns:
            The response message.
        """
        request = blueye.protocol.SetCameraParametersReq(camera_parameters=parameters)
        return self._send_request_get_response(
            request, blueye.protocol.SetCameraParametersRep, timeout
        )

    def get_overlay_parameters(self, timeout: float = 0.05) -> blueye.protocol.OverlayParameters:
        """Get the overlay parameters.

        Args:
            timeout (float, optional): The timeout for the response.

        Returns:
            blueye.protocol.OverlayParameters: The overlay parameters.
        """
        request = blueye.protocol.GetOverlayParametersReq()
        response = self._send_request_get_response(
            request, blueye.protocol.GetOverlayParametersRep, timeout
        )
        return response.overlay_parameters

    def set_overlay_parameters(
        self, parameters: blueye.protocol.OverlayParameters, timeout: float = 0.05
    ) -> blueye.protocol.SetOverlayParametersRep:
        """Set the overlay parameters.

        Args:
            parameters (blueye.protocol.OverlayParameters): The overlay parameters.
            timeout (float, optional): The timeout for the response.

        Returns:
            The response message.
        """
        request = blueye.protocol.SetOverlayParametersReq(overlay_parameters=parameters)
        return self._send_request_get_response(
            request, blueye.protocol.SetOverlayParametersRep, timeout
        )

    def sync_time(self, time: int, timeout: float = 0.05) -> blueye.protocol.SyncTimeRep:
        """Synchronize the time with the drone.

        Args:
            time (int): The Unix timestamp to synchronize.
            timeout (float, optional): The timeout for the response.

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
        timeout: float = 0.05,
    ) -> blueye.protocol.ConnectClientRep:
        """Connect a client to the drone.

        Args:
            client_info (blueye.protocol.ClientInfo, optional): The client information.
            is_observer (bool, optional): Whether the client is an observer.
            timeout (float, optional): The timeout for the response.

        Returns:
            The connect client response.
        """
        client = client_info or self._get_client_info()
        client.is_observer = is_observer
        request = blueye.protocol.ConnectClientReq(client_info=client)
        return self._send_request_get_response(request, blueye.protocol.ConnectClientRep, timeout)

    def disconnect_client(
        self, client_id: int, timeout: float = 0.05
    ) -> blueye.protocol.DisconnectClientRep:
        """Disconnect a client from the drone.

        Args:
            client_id (int): The client ID.
            timeout (float, optional): The timeout for the response.

        Returns:
            The disconnect client response.
        """
        request = blueye.protocol.DisconnectClientReq(client_id=client_id)
        return self._send_request_get_response(
            request, blueye.protocol.DisconnectClientRep, timeout
        )

    def set_telemetry_msg_publish_frequency(
        self, msg: proto.message.MessageMeta | str, frequency: float, timeout: float = 0.05
    ) -> blueye.protocol.SetPubFrequencyRep:
        """Set the telemetry message publish frequency.

        Args:
            msg (proto.message.MessageMeta | str): The message type.
            frequency (float): The publish frequency.
            timeout (float, optional): The timeout for the response.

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
        self, msg: proto.message.MessageMeta | str, frequency: float, timeout: float = 0.05
    ) -> blueye.protocol.SetLogFrequencyRep:
        """Set how often a telemetry message is written to the dive log.

        Args:
            msg (proto.message.MessageMeta | str): The message type.
            frequency (float): The log frequency.
            timeout (float, optional): The timeout for the response.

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
        self, msg: proto.message.MessageMeta | str, timeout: float = 0.05
    ) -> blueye.protocol.GetTelemetryRep:
        """Get a telemetry message.

        Args:
            msg (proto.message.MessageMeta | str): The message type.
            timeout (float, optional): The timeout for the response.

        Returns:
            The telemetry message.
        """
        message_type = self._parse_type_to_string(msg)
        request = blueye.protocol.GetTelemetryReq(message_type=message_type)
        return self._send_request_get_response(request, blueye.protocol.GetTelemetryRep, timeout)

    def get_multibeam_color_filter(
        self, timeout: float = 0.5
    ) -> blueye.protocol.MultibeamColorFilter:
        """Get the colour palette the drone renders the sonar image with.

        Args:
            timeout (float, optional): The timeout for the response.

        Returns:
            The colour filter.
        """
        response = self._send_request_get_response(
            blueye.protocol.GetMultibeamColorFilterReq(),
            blueye.protocol.GetMultibeamColorFilterRep,
            timeout,
        )
        return response.color_filter

    def set_multibeam_color_filter(
        self, rgb: bytes, timeout: float = 0.5
    ) -> blueye.protocol.SetMultibeamColorFilterRep:
        """Set the colour palette the drone renders the sonar image with.

        Args:
            rgb (bytes): The palette as consecutive red, green and blue bytes.
            timeout (float, optional): The timeout for the response.

        Returns:
            The response message.
        """
        request = blueye.protocol.SetMultibeamColorFilterReq(color_filter={"rgb": rgb})
        return self._send_request_get_response(
            request, blueye.protocol.SetMultibeamColorFilterRep, timeout
        )

    def get_persistent_storage_settings(
        self, timeout: float = 0.5
    ) -> blueye.protocol.PersistentStorageSettings:
        """Get the settings for which kinds of data the drone writes to its storage.

        Args:
            timeout (float, optional): The timeout for the response.

        Returns:
            The settings the drone started with.
        """
        response = self._send_request_get_response(
            blueye.protocol.GetPersistentStorageSettingsReq(),
            blueye.protocol.GetPersistentStorageSettingsRep,
            timeout,
        )
        return response.persistent_storage_settings

    def set_persistent_storage_settings(
        self, settings: blueye.protocol.PersistentStorageSettings, timeout: float = 0.5
    ) -> blueye.protocol.SetPersistentStorageSettingsRep:
        """Set which kinds of data the drone writes to its storage, from its next start.

        Args:
            settings (blueye.protocol.PersistentStorageSettings): Every setting.
            timeout (float, optional): The timeout for the response.

        Returns:
            The response message, with `success` false if the drone could not store them.
        """
        request = blueye.protocol.SetPersistentStorageSettingsReq(
            persistent_storage_settings=settings
        )
        return self._send_request_get_response(
            request, blueye.protocol.SetPersistentStorageSettingsRep, timeout
        )

    def get_active_mission(self, timeout: float = 0.05) -> blueye.protocol.GetMissionRep:
        """Get the active mission from the drone"""
        request = blueye.protocol.GetMissionReq()
        return self._send_request_get_response(request, blueye.protocol.GetMissionRep, timeout)

    def set_mission(
        self, mission: blueye.protocol.Mission, timeout: float = 0.05
    ) -> blueye.protocol.SetMissionRep:
        """Send a new mission to the drone

        Requires that the drone is ready to receive a new mission.
        """
        request = blueye.protocol.SetMissionReq(mission=mission)
        return self._send_request_get_response(request, blueye.protocol.SetMissionRep, timeout)
