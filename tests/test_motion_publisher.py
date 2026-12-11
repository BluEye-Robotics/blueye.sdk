"""Motion input goes out at a fixed rate while in control, whatever the setters are called at."""

import time

import blueye.protocol as bp
import pytest

import blueye.sdk
from blueye.sdk.connection import MotionInputPublisher
from blueye.sdk.constants import MOTION_INPUT_RATE


def test_a_setter_in_control_stores_and_sends_nothing(mocked_drone):
    ctrl = mocked_drone._ctrl_client
    ctrl.set_motion_input.reset_mock()
    for _ in range(100):
        mocked_drone.motion.set_surge(0.3)
        mocked_drone.motion.send_thruster_setpoint(0.1, 0.2, 0.3, 0.4)
        mocked_drone.motion.set_boost(0.5)
    ctrl.set_motion_input.assert_not_called()
    assert mocked_drone.motion.get_surge() == 0.1
    assert mocked_drone.motion.get_boost() == 0.5


def test_each_period_sends_the_latest_setpoints_once(mocked_drone):
    ctrl = mocked_drone._ctrl_client
    ctrl.set_motion_input.reset_mock()
    mocked_drone.motion.set_surge(0.1)
    mocked_drone.motion.set_surge(0.2)
    mocked_drone.motion.set_yaw(-0.4)
    mocked_drone.motion._publish_setpoint()
    ctrl.set_motion_input.assert_called_once_with(0.2, 0, 0, -0.4, 0, 0, roll=0, pitch=0)


def test_the_setpoints_are_sent_again_when_nothing_changed(mocked_drone):
    ctrl = mocked_drone._ctrl_client
    mocked_drone.motion.set_surge(0.2)
    ctrl.set_motion_input.reset_mock()
    mocked_drone.motion._publish_setpoint()
    mocked_drone.motion._publish_setpoint()
    assert ctrl.set_motion_input.call_count == 2


def test_nothing_is_published_without_control(mocked_drone):
    mocked_drone._req_rep_client.connect_client.return_value = bp.ConnectClientRep(
        client_id=2, client_id_in_control=1
    )
    mocked_drone.connect()
    ctrl = mocked_drone._ctrl_client
    ctrl.set_motion_input.reset_mock()
    mocked_drone.motion._publish_setpoint()
    ctrl.set_motion_input.assert_not_called()


def test_publishing_stops_when_control_is_lost(mocked_drone):
    ctrl = mocked_drone._ctrl_client
    mocked_drone.motion.set_surge(0.2)
    tel = bp.ConnectedClientsTel(
        client_id_in_control=5,
        connected_clients=[bp.ConnectedClient(client_id=5), bp.ConnectedClient(client_id=1)],
    )
    blueye.sdk.Drone._connected_clients_callback("ConnectedClientsTel", tel, mocked_drone)
    ctrl.set_motion_input.reset_mock()
    mocked_drone.motion._publish_setpoint()
    ctrl.set_motion_input.assert_not_called()


def test_without_control_but_allowed_each_setter_call_sends_once(mocked_drone):
    mocked_drone._req_rep_client.connect_client.return_value = bp.ConnectClientRep(
        client_id=2, client_id_in_control=1
    )
    mocked_drone.connect()
    mocked_drone.allow_actuation_without_control = True
    ctrl = mocked_drone._ctrl_client
    ctrl.set_motion_input.reset_mock()
    mocked_drone.motion.set_surge(0.3)
    ctrl.set_motion_input.assert_called_once_with(0.3, 0, 0, 0, 0, 0, roll=0, pitch=0)
    # The publisher stays quiet, so the pilot's input is not talked over between the calls
    mocked_drone.motion._publish_setpoint()
    ctrl.set_motion_input.assert_called_once()


def test_zero_setpoints_is_sent_at_once(mocked_drone):
    ctrl = mocked_drone._ctrl_client
    mocked_drone.motion.set_surge(0.3)
    ctrl.set_motion_input.reset_mock()
    mocked_drone.motion.zero_setpoints()
    ctrl.set_motion_input.assert_called_once_with(0, 0, 0, 0, 0, 0, roll=0, pitch=0)


def test_nothing_is_published_after_the_zero_of_disconnect(mocked_drone):
    ctrl = mocked_drone._ctrl_client
    mocked_drone.motion.set_surge(0.3)
    mocked_drone.motion._stop_input(zero=True)
    ctrl.set_motion_input.reset_mock()
    mocked_drone.motion._publish_setpoint()
    ctrl.set_motion_input.assert_not_called()


def test_connect_starts_the_publisher_and_disconnect_stops_it(mocked_drone):
    publisher = mocked_drone._motion_publisher
    publisher.start.assert_called()
    mocked_drone.disconnect()
    publisher.stop.assert_called_once()
    assert mocked_drone._motion_publisher is None


class _FakeMotion:
    def __init__(self):
        self.times = []
        self.fail = False

    def _publish_setpoint(self):
        if self.fail:
            raise ConnectionError("closed")
        self.times.append(time.monotonic())


class _FakeDrone:
    def __init__(self):
        self.motion = _FakeMotion()


class _FakeClock:
    """Stands in for the clock and the exit flag of the publisher, so run() needs no real time.

    A wait moves the clock by its timeout and returns at once. The exit flag is set after
    `periods` waits.
    """

    def __init__(self, mocker, periods):
        self.now = 1000.0
        self.waits = []
        self._periods = periods
        fake_time = mocker.patch("blueye.sdk.connection.time", wraps=time)
        fake_time.monotonic.side_effect = lambda: self.now

    def wait(self, timeout):
        if len(self.waits) == self._periods:
            return True
        self.waits.append(timeout)
        self.now += timeout
        return False


def test_the_thread_publishes_once_a_period(mocker):
    period = 1 / MOTION_INPUT_RATE
    clock = _FakeClock(mocker, periods=MOTION_INPUT_RATE)
    drone = _FakeDrone()
    drone.motion._publish_setpoint = lambda: drone.motion.times.append(clock.now)
    publisher = MotionInputPublisher(drone)
    publisher._exit_flag = clock
    publisher.run()  # In this thread: it returns when the fake exit flag is set
    # One second on the fake clock gives one publish a period, each a period after the last
    assert len(drone.motion.times) == MOTION_INPUT_RATE
    assert clock.waits == pytest.approx([period] * MOTION_INPUT_RATE)
    gaps = [b - a for a, b in zip(drone.motion.times, drone.motion.times[1:])]
    assert gaps == pytest.approx([period] * (MOTION_INPUT_RATE - 1))


def test_the_thread_keeps_its_schedule_when_a_publish_is_slow(mocker):
    period = 1 / MOTION_INPUT_RATE
    clock = _FakeClock(mocker, periods=5)
    drone = _FakeDrone()

    def publish():
        drone.motion.times.append(clock.now)
        clock.now += period * 0.4  # A publish that takes a part of the period

    drone.motion._publish_setpoint = publish
    publisher = MotionInputPublisher(drone)
    publisher._exit_flag = clock
    publisher.run()
    # The wait is cut by the time the publish took, so the publishes stay a period apart
    assert clock.waits[1:] == pytest.approx([period * 0.6] * 4)
    gaps = [b - a for a, b in zip(drone.motion.times, drone.motion.times[1:])]
    assert gaps == pytest.approx([period] * 4)


def test_the_thread_does_not_catch_up_after_a_stall(mocker):
    period = 1 / MOTION_INPUT_RATE
    clock = _FakeClock(mocker, periods=6)
    drone = _FakeDrone()

    def publish():
        if not drone.motion.times:
            clock.now += 10 * period  # The first publish stalls for ten periods
        drone.motion.times.append(clock.now)

    drone.motion._publish_setpoint = publish
    publisher = MotionInputPublisher(drone)
    publisher._exit_flag = clock
    publisher.run()
    # Six periods and one publish each: none for the ten periods that were missed
    assert len(drone.motion.times) == 6
    assert clock.waits == pytest.approx([period] * 6)


def test_the_thread_ends_when_the_connection_is_closed_under_it():
    drone = _FakeDrone()
    drone.motion.fail = True
    publisher = MotionInputPublisher(drone)
    publisher.start()
    publisher.join(2)
    assert not publisher.is_alive()


@pytest.mark.parametrize(
    "call",
    [
        lambda m: m.set_surge("bad"),
        lambda m: m.set_yaw(None),
        lambda m: m.set_boost("0.5"),
        lambda m: m.set_slow([1]),
        lambda m: m.send_thruster_setpoint(0.1, 0.2, "bad", 0.4),
        lambda m: m.send_thruster_setpoint(0.1, 0.2, 0.3, 0.4, roll=None),
    ],
)
def test_a_value_that_is_not_a_number_is_refused_in_the_setter(mocked_drone, call):
    mocked_drone.motion.send_thruster_setpoint(0.5, 0.5, 0.5, 0.5, roll=0.5, pitch=0.5)
    with pytest.raises(TypeError, match="must be a number"):
        call(mocked_drone.motion)
    # Nothing of the refused call was stored
    assert set(mocked_drone.motion.get_current_thruster_setpoints().values()) == {0.5}
    assert mocked_drone.motion.get_boost() == 0


def test_numbers_of_other_types_are_accepted(mocked_drone):
    np = pytest.importorskip("numpy")

    mocked_drone.motion.set_surge(1)
    mocked_drone.motion.set_sway(np.float32(0.25))
    mocked_drone.motion.set_heave(np.float64(0.5))
    mocked_drone.motion._publish_setpoint()
    mocked_drone._ctrl_client.set_motion_input.assert_called_with(
        1, 0.25, 0.5, 0, 0, 0, roll=0, pitch=0
    )


def test_the_thread_survives_a_period_that_raises(caplog):
    drone = _FakeDrone()
    calls = []

    def publish():
        calls.append(len(calls))
        if len(calls) <= 3:
            raise ValueError("cannot build the message")

    drone.motion._publish_setpoint = publish
    publisher = MotionInputPublisher(drone)
    publisher.start()
    deadline = time.monotonic() + 2
    while len(calls) < 6 and time.monotonic() < deadline:
        time.sleep(0.01)
    publisher.stop()
    publisher.join(2)
    assert len(calls) >= 6
    assert caplog.text.count("Could not send the motion input") == 1
