"""Motion input is held back from a client that is not in control of the drone."""

import time

import blueye.protocol as bp
import pytest

import blueye.sdk
from blueye.sdk.motion import NotInControlError


@pytest.fixture
def not_in_control(mocked_drone):
    """Connected as client 2 while client 1 holds control."""
    mocked_drone._req_rep_client.connect_client.return_value = bp.ConnectClientRep(
        client_id=2, client_id_in_control=1
    )
    mocked_drone.connect()
    assert mocked_drone.in_control is False
    tel = bp.ConnectedClientsTel(client_id_in_control=1)
    mocked_drone._telemetry_watcher._state[bp.ConnectedClientsTel] = (
        bp.ConnectedClientsTel.serialize(tel)
    )
    mocked_drone._ctrl_client.reset_mock()
    return mocked_drone


MOTION_CALLS = [
    ("set_surge", (0.3,)),
    ("set_sway", (0.3,)),
    ("set_heave", (0.3,)),
    ("set_yaw", (0.3,)),
    ("set_roll", (0.3,)),
    ("set_pitch", (0.3,)),
    ("set_boost", (0.3,)),
    ("set_slow", (0.3,)),
    ("send_thruster_setpoint", (0.1, 0.2, 0.3, 0.4)),
    ("zero_setpoints", ()),
    ("enable_auto_depth", (True,)),
    ("enable_auto_heading", (True,)),
    ("enable_auto_altitude", (True,)),
    ("enable_station_keeping", (True,)),
    ("enable_weather_vaning", (True,)),
]


@pytest.mark.parametrize("method, args", MOTION_CALLS)
def test_motion_raises_and_sends_nothing_without_control(not_in_control, method, args):
    with pytest.raises(NotInControlError, match="client 1 is"):
        getattr(not_in_control.motion, method)(*args)
    assert not_in_control._ctrl_client.method_calls == []


def test_a_refused_setpoint_is_not_stored(not_in_control):
    with pytest.raises(NotInControlError):
        not_in_control.motion.set_surge(0.3)
    with pytest.raises(NotInControlError):
        not_in_control.motion.set_boost(0.5)
    with pytest.raises(NotInControlError):
        not_in_control.motion.send_thruster_setpoint(1, 1, 1, 1, roll=1, pitch=1)
    assert set(not_in_control.motion.get_current_thruster_setpoints().values()) == {0}
    assert not_in_control.motion.get_boost() == 0


def test_the_deprecated_setters_are_guarded_too(not_in_control):
    with pytest.warns(DeprecationWarning), pytest.raises(NotInControlError):
        not_in_control.motion.surge = 0.3


def test_the_error_says_when_nobody_is_in_control(not_in_control):
    tel = bp.ConnectedClientsTel(client_id_in_control=0)
    not_in_control._telemetry_watcher._state[bp.ConnectedClientsTel] = (
        bp.ConnectedClientsTel.serialize(tel)
    )
    with pytest.raises(NotInControlError, match="no client is"):
        not_in_control.motion.set_surge(0.3)


def test_the_error_is_a_runtime_error(not_in_control):
    with pytest.raises(RuntimeError):
        not_in_control.motion.set_surge(0.3)


@pytest.mark.parametrize("method, args", MOTION_CALLS)
def test_motion_is_sent_when_in_control(mocked_drone, method, args):
    assert mocked_drone.in_control is True
    mocked_drone._ctrl_client.reset_mock()
    getattr(mocked_drone.motion, method)(*args)
    if not mocked_drone._ctrl_client.method_calls:
        # A setpoint, which goes out with the publisher's next period
        mocked_drone.motion._publish_setpoint()
    assert len(mocked_drone._ctrl_client.method_calls) == 1


@pytest.mark.parametrize("method, args", MOTION_CALLS)
def test_motion_is_sent_without_control_when_allowed(not_in_control, method, args):
    not_in_control.allow_actuation_without_control = True
    getattr(not_in_control.motion, method)(*args)
    assert len(not_in_control._ctrl_client.method_calls) == 1


def test_the_constructor_argument_sets_the_attribute():
    assert blueye.sdk.Drone(auto_connect=False).allow_actuation_without_control is False
    drone = blueye.sdk.Drone(auto_connect=False, allow_actuation_without_control=True)
    assert drone.allow_actuation_without_control is True


def test_losing_control_starts_the_guard(mocked_drone):
    mocked_drone.motion.set_surge(0.2)
    tel = bp.ConnectedClientsTel(
        client_id_in_control=5,
        connected_clients=[bp.ConnectedClient(client_id=5), bp.ConnectedClient(client_id=1)],
    )
    blueye.sdk.Drone._connected_clients_callback("ConnectedClientsTel", tel, mocked_drone)
    with pytest.raises(NotInControlError):
        mocked_drone.motion.set_surge(0.4)


def test_without_a_connection_the_error_is_still_a_connection_error(mocked_drone):
    mocked_drone.disconnect()
    with pytest.raises(ConnectionError):
        mocked_drone.motion.set_surge(0.3)


def test_other_control_messages_are_not_guarded(not_in_control):
    not_in_control.set_lights(0.5)
    not_in_control._ctrl_client.set_lights.assert_called_once_with(0.5)


def test_connect_and_disconnect_do_not_trip_the_guard(mocked_drone):
    # Their own zero setpoints go out through the unguarded path
    mocked_drone.disconnect()
    mocked_drone.connect()
    mocked_drone.disconnect()


class TestTakeControl:
    def test_an_observer_is_refused_before_anything_is_sent(self, mocked_drone):
        mocked_drone._req_rep_client.connect_client.return_value = bp.ConnectClientRep(
            client_id=2, client_id_in_control=1
        )
        mocked_drone.connect(connect_as_observer=True)
        mocked_drone._req_rep_client.disconnect_client.reset_mock()
        with pytest.raises(RuntimeError, match="observer"):
            mocked_drone.take_control()
        mocked_drone._req_rep_client.disconnect_client.assert_not_called()
        assert mocked_drone.in_control is False

    def test_a_dropped_client_is_refused(self, not_in_control):
        tel = bp.ConnectedClientsTel(
            client_id_in_control=1,
            connected_clients=[bp.ConnectedClient(client_id=1), bp.ConnectedClient(client_id=2)],
        )
        blueye.sdk.Drone._connected_clients_callback("ConnectedClientsTel", tel, not_in_control)
        gone = bp.ConnectedClientsTel(
            client_id_in_control=1, connected_clients=[bp.ConnectedClient(client_id=1)]
        )
        blueye.sdk.Drone._connected_clients_callback("ConnectedClientsTel", gone, not_in_control)
        with pytest.raises(RuntimeError, match="dropped"):
            not_in_control.take_control()
        not_in_control._req_rep_client.disconnect_client.assert_not_called()

    def test_a_regular_client_still_takes_control(self, not_in_control):
        not_in_control._req_rep_client.disconnect_client.return_value = bp.DisconnectClientRep(
            client_id_in_control=2
        )
        not_in_control.take_control()
        not_in_control._req_rep_client.disconnect_client.assert_called_once_with(1)
        assert not_in_control.in_control is True
        not_in_control.motion.set_surge(0.1)

    def test_the_observer_setting_is_per_connection(self, mocked_drone):
        mocked_drone.connect(connect_as_observer=True)
        mocked_drone.disconnect()
        mocked_drone.connect()
        tel = bp.ConnectedClientsTel(client_id_in_control=1)
        mocked_drone._telemetry_watcher._state[bp.ConnectedClientsTel] = (
            bp.ConnectedClientsTel.serialize(tel)
        )
        mocked_drone._req_rep_client.disconnect_client.reset_mock()
        mocked_drone.take_control()  # Already in control, nothing to do and nothing raised
        mocked_drone._req_rep_client.disconnect_client.assert_not_called()

    def test_disconnect_other_clients_is_ignored_for_an_observer(self, mocked_drone):
        mocked_drone._req_rep_client.connect_client.return_value = bp.ConnectClientRep(
            client_id=2, client_id_in_control=1
        )
        mocked_drone._req_rep_client.disconnect_client.reset_mock()
        mocked_drone.connect(connect_as_observer=True, disconnect_other_clients=True)
        mocked_drone._req_rep_client.disconnect_client.assert_not_called()


def test_a_setter_that_waited_for_the_lock_does_not_send_after_control_is_lost(mocked_drone):
    """The telemetry thread records the loss while a setter waits for the thruster lock."""
    import threading

    ctrl = mocked_drone._ctrl_client
    ctrl.reset_mock()
    errors = []

    def set_surge():
        try:
            mocked_drone.motion.set_surge(0.4)
        except NotInControlError as e:
            errors.append(e)

    tel = bp.ConnectedClientsTel(
        client_id_in_control=5,
        connected_clients=[bp.ConnectedClient(client_id=5), bp.ConnectedClient(client_id=1)],
    )
    setter = threading.Thread(target=set_surge)
    with mocked_drone.motion.thruster_lock:
        setter.start()
        # The loss is recorded, and forgetting the setpoints waits for the lock like the setter
        loss = threading.Thread(
            target=blueye.sdk.Drone._connected_clients_callback,
            args=("ConnectedClientsTel", tel, mocked_drone),
        )
        loss.start()
        deadline = time.monotonic() + 2
        while mocked_drone.in_control and time.monotonic() < deadline:
            time.sleep(0.01)
    setter.join(2)
    loss.join(2)
    assert len(errors) == 1
    assert ctrl.method_calls == []
    assert mocked_drone.motion.get_surge() == 0


def test_the_lock_is_free_after_a_refused_call(not_in_control):
    with pytest.raises(NotInControlError):
        not_in_control.motion.set_surge(0.3)
    assert not_in_control.motion.thruster_lock.acquire(blocking=False)
    not_in_control.motion.thruster_lock.release()
