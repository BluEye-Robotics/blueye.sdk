"""Sonar pings come on a port of their own, see Drone._start_multibeam_telemetry."""

import logging
import time
from types import SimpleNamespace

import blueye.protocol as bp
import pytest
import zmq

import blueye.sdk
from blueye.sdk.connection import MULTIBEAM_TELEMETRY_PORT, TelemetryClient

from .conftest import _seed_telemetry
from .test_multibeam import _discover


def _frames(msg):
    return [type(msg).meta.full_name.encode(), type(msg).serialize(msg)]


def _ping(range_=5.0):
    return bp.MultibeamPingTel(ping={"range_": range_, "ping_data": b"\x01\x02\x03\x04"})


class TestClientOnTheMultibeamPort:
    """A real publisher on the loopback interface stands in for the sonar driver."""

    @pytest.fixture
    def publisher(self):
        socket = zmq.Context.instance().socket(zmq.PUB)
        port = socket.bind_to_random_port("tcp://127.0.0.1")
        yield socket, port
        socket.close(linger=0)

    @pytest.fixture
    def clients(self, publisher):
        _, port = publisher
        drone = SimpleNamespace(_ip="127.0.0.1")
        # Nothing publishes on the main client's port, it only lends its callbacks
        main = TelemetryClient(drone, port=port + 1 if port < 65535 else port - 1)
        pings = TelemetryClient(
            drone,
            port=port,
            topics=(bp.MultibeamPingTel.meta.full_name,),
            receive_high_water_mark=2,
            share_callbacks_with=main,
        )
        pings.start()
        yield main, pings
        pings.stop()
        pings.join(timeout=2)

    @staticmethod
    def _publish_until(socket, messages, condition, timeout=5.0):
        """Publish until the subscriber has caught up, since a PUB socket drops early sends."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for msg in messages:
                socket.send_multipart(_frames(msg))
            if condition():
                return True
            time.sleep(0.05)
        return False

    def test_pings_reach_callbacks_added_to_the_main_client(self, publisher, clients):
        socket, _ = publisher
        main, pings = clients
        received = []
        main.add_callback([bp.MultibeamPingTel], lambda name, msg: received.append(msg), False)

        assert self._publish_until(socket, [_ping(7.0)], lambda: received)

        assert received[0].ping.range_ == 7.0
        assert bp.MultibeamPingTel.deserialize(pings.get(bp.MultibeamPingTel)).ping.range_ == 7.0

    def test_the_other_messages_on_the_port_are_not_received(self, publisher, clients):
        """The driver sends config and discovery there too, which already come on the main port"""
        socket, _ = publisher
        main, pings = clients
        names = []
        main.add_callback([], lambda name, msg: names.append(name), True)
        messages = [
            bp.MultibeamConfigTel(config={"gain": 0.5}),
            bp.MultibeamDiscoveryTel(),
            _ping(),
        ]

        assert self._publish_until(socket, messages, lambda: len(names) >= 3)

        assert set(names) == {"MultibeamPingTel"}
        with pytest.raises(KeyError):
            pings.get(bp.MultibeamConfigTel)

    def test_a_removed_callback_is_gone_from_both_clients(self, publisher, clients):
        socket, _ = publisher
        main, pings = clients
        received = []
        callback_id = main.add_callback([], lambda name, msg: received.append(name), True)
        assert self._publish_until(socket, [_ping()], lambda: received)

        pings.remove_callback(callback_id)
        time.sleep(0.1)
        received.clear()
        self._publish_until(socket, [_ping()], lambda: False, timeout=0.3)

        assert received == []

    def test_the_queue_is_limited_to_two_pings(self, clients):
        _, pings = clients
        assert pings._socket.getsockopt(zmq.RCVHWM) == 2

    def test_the_socket_is_closed_when_the_thread_ends(self, clients):
        _, pings = clients
        pings.stop()
        pings.join(timeout=2)
        assert pings._socket.closed


def test_the_default_client_listens_to_everything_on_the_telemetry_port(mocker):
    socket = mocker.patch("zmq.Context.instance").return_value.socket.return_value
    TelemetryClient(SimpleNamespace(_ip="192.0.2.1"))
    socket.connect.assert_called_once_with("tcp://192.0.2.1:5555")
    socket.setsockopt_string.assert_called_once_with(zmq.SUBSCRIBE, "")
    socket.setsockopt.assert_not_called()


class TestDrone:
    def test_not_listening_before_a_sonar_is_discovered(
        self, mocked_drone, mocked_telemetry_client
    ):
        assert mocked_drone._multibeam_telemetry_watcher is None
        assert mocked_telemetry_client.call_count == 1

    def test_discovering_a_sonar_starts_the_client(self, mocked_drone, mocked_telemetry_client):
        _discover(mocked_drone)

        assert mocked_drone._multibeam_telemetry_watcher is not None
        assert mocked_telemetry_client.call_args.args == (mocked_drone,)
        assert mocked_telemetry_client.call_args.kwargs == {
            "port": MULTIBEAM_TELEMETRY_PORT,
            "topics": ("blueye.protocol.MultibeamPingTel",),
            "receive_high_water_mark": 2,
            "share_callbacks_with": mocked_drone._telemetry_watcher,
        }
        mocked_drone._multibeam_telemetry_watcher.start.assert_called()

    def test_discovering_again_keeps_the_one_client(self, mocked_drone, mocked_telemetry_client):
        _discover(mocked_drone)
        _discover(mocked_drone)
        assert mocked_telemetry_client.call_count == 2

    def test_a_ping_callback_starts_the_client(self, mocked_drone, mocked_telemetry_client):
        mocked_drone.telemetry.add_msg_callback([bp.DepthTel, bp.MultibeamPingTel], print)
        assert mocked_drone._multibeam_telemetry_watcher is not None
        assert mocked_telemetry_client.call_args.kwargs["port"] == 5558

    @pytest.mark.parametrize("msg_filter", [[], [bp.DepthTel]])
    def test_other_callbacks_do_not_start_it(self, mocked_drone, msg_filter):
        mocked_drone.telemetry.add_msg_callback(msg_filter, print)
        assert mocked_drone._multibeam_telemetry_watcher is None

    def test_disconnect_stops_the_client(self, mocked_drone):
        _discover(mocked_drone)
        watcher = mocked_drone._multibeam_telemetry_watcher

        mocked_drone.disconnect()

        watcher.stop.assert_called()
        assert mocked_drone._multibeam_telemetry_watcher is None

    def test_not_started_once_disconnect_has_begun(self, mocked_drone, mocked_telemetry_client):
        """A discovery callback that is still running must not leave a client behind"""
        mocked_drone.connected = False
        _discover(mocked_drone)
        assert mocked_drone._multibeam_telemetry_watcher is None
        assert mocked_telemetry_client.call_count == 1

    def test_not_started_without_a_connection(self, mocked_drone, mocked_telemetry_client):
        mocked_drone.disconnect()
        mocked_drone._start_multibeam_telemetry()
        assert mocked_drone._multibeam_telemetry_watcher is None
        assert mocked_telemetry_client.call_count == 1


class TestGet:
    @staticmethod
    def _asked_for(drone):
        """The ping requests sent to the drone, which cannot answer them"""
        calls = drone._req_rep_client.get_telemetry_msg.call_args_list
        return [c for c in calls if c.args[0] is bp.MultibeamPingTel]

    def test_without_a_sonar_it_warns_and_does_not_ask_the_drone(self, mocked_drone, caplog):
        with caplog.at_level(logging.WARNING, logger="blueye.sdk"):
            assert mocked_drone.telemetry.get(bp.MultibeamPingTel) is None

        assert "its own port" in caplog.text
        assert self._asked_for(mocked_drone) == []

    def test_none_before_the_first_ping(self, mocked_drone, caplog):
        _discover(mocked_drone)
        with caplog.at_level(logging.WARNING, logger="blueye.sdk"):
            assert mocked_drone.telemetry.get(bp.MultibeamPingTel) is None
        assert caplog.text == ""
        assert self._asked_for(mocked_drone) == []

    def test_the_latest_ping(self, mocked_drone):
        multibeam = _discover(mocked_drone)
        _seed_telemetry(mocked_drone._multibeam_telemetry_watcher._state, _ping(12.0))

        assert mocked_drone.telemetry.get(bp.MultibeamPingTel).ping.range_ == 12.0
        raw = mocked_drone.telemetry.get(bp.MultibeamPingTel, deserialize=False)
        assert bp.MultibeamPingTel.deserialize(raw).ping.range_ == 12.0
        assert multibeam.get_ping().range_ == 12.0

    def test_without_a_connection_it_raises_like_the_other_messages(self, mocked_drone):
        mocked_drone.disconnect()
        with pytest.raises(ConnectionError):
            mocked_drone.telemetry.get(bp.MultibeamPingTel)


class TestPingCallback:
    def test_add_and_remove(self, mocked_drone):
        multibeam = _discover(mocked_drone)
        watcher = mocked_drone._telemetry_watcher
        watcher.add_callback.return_value = "id"

        assert multibeam.add_ping_callback(print, raw=True, extra=1) == "id"
        watcher.add_callback.assert_called_with([bp.MultibeamPingTel], print, True, extra=1)

        multibeam.remove_ping_callback("id")
        watcher.remove_callback.assert_called_with("id")

    def test_get_ping_is_none_before_the_first_ping(self, mocked_drone):
        assert _discover(mocked_drone).get_ping() is None
