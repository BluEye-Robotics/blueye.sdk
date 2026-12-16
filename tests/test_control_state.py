"""`Drone.in_control` follows the drone's client list, and a dropped client is noticed."""

import logging
import time

import blueye.protocol as bp
import pytest

import blueye.sdk
from blueye.sdk.constants import TELEMETRY_SILENCE_TIMEOUT
from blueye.sdk.drone import _ConnectionMonitor

SDK_INFO = bp.ClientInfo(type="SDK", name="test-host")
APP_INFO = bp.ClientInfo(type="Mobile", name="Pilot's phone")
UNKNOWN_INFO = bp.ClientInfo(name="Unknown device", is_observer=True)


def _client(client_id, info):
    return bp.ConnectedClient(client_id=client_id, client_info=info)


def _registration(client_id, in_control, *others, info=SDK_INFO):
    """The drone's reply to a registration, which lists the new client last."""
    return bp.ConnectClientRep(
        client_id=client_id,
        client_id_in_control=in_control,
        connected_clients=[*others, _client(client_id, info)],
    )


def _client_list(in_control, *clients):
    return bp.ConnectedClientsTel(client_id_in_control=in_control, connected_clients=clients)


@pytest.fixture
def drone(mocked_drone):
    """A drone connected as client 1 and in control, with its client info stored by the drone."""
    mocked_drone._req_rep_client.connect_client.return_value = _registration(1, 1)
    mocked_drone.connect()
    assert mocked_drone.in_control is True
    return mocked_drone


def _publish(drone, msg):
    """Hand a client list to the drone object the way the telemetry thread does."""
    blueye.sdk.Drone._connected_clients_callback("ConnectedClientsTel", msg, drone)


class TestInControlFollowsTheClientList:
    def test_connect_registers_for_the_client_list(self, drone):
        filters = [call.args[0] for call in drone._telemetry_watcher.add_callback.call_args_list]
        assert [bp.ConnectedClientsTel] in filters

    def test_another_client_taking_control_is_noticed(self, drone):
        _publish(drone, _client_list(2, _client(2, APP_INFO), _client(1, SDK_INFO)))
        assert drone.in_control is False

    def test_a_handover_to_this_client_is_noticed(self, mocked_drone):
        mocked_drone._req_rep_client.connect_client.return_value = _registration(
            2, 1, _client(1, APP_INFO)
        )
        mocked_drone.connect()
        assert mocked_drone.in_control is False
        _publish(mocked_drone, _client_list(1, _client(1, APP_INFO), _client(2, SDK_INFO)))
        assert mocked_drone.in_control is False
        _publish(mocked_drone, _client_list(2, _client(2, SDK_INFO)))
        assert mocked_drone.in_control is True

    def test_a_list_published_before_the_registration_is_skipped(self, drone):
        # The drone published this before it knew us, and it arrived after the reply
        _publish(drone, _client_list(0))
        assert drone.in_control is True
        assert drone._dropped_by_drone is False

    def test_a_list_from_before_take_control_is_skipped(self, mocked_drone):
        mocked_drone._req_rep_client.connect_client.return_value = _registration(
            2, 1, _client(1, APP_INFO)
        )
        mocked_drone.connect()
        _publish(mocked_drone, _client_list(1, _client(1, APP_INFO), _client(2, SDK_INFO)))
        mocked_drone._req_rep_client.disconnect_client.return_value = bp.DisconnectClientRep(
            client_id_in_control=2
        )
        _seed = bp.ConnectedClientsTel.serialize(
            _client_list(1, _client(1, APP_INFO), _client(2, SDK_INFO))
        )
        mocked_drone._telemetry_watcher._state[bp.ConnectedClientsTel] = _seed
        mocked_drone.take_control()
        assert mocked_drone.in_control is True
        # Still on its way when the drone answered
        _publish(mocked_drone, _client_list(1, _client(1, APP_INFO), _client(2, SDK_INFO)))
        assert mocked_drone.in_control is True
        mocked_drone._reply_grace_until = 0
        _publish(mocked_drone, _client_list(2, _client(2, SDK_INFO)))
        assert mocked_drone.in_control is True

    def test_in_control_is_false_after_disconnect(self, drone):
        drone.disconnect()
        assert drone.in_control is False

    def test_a_list_after_disconnect_is_ignored(self, drone):
        drone.disconnect()
        _publish(drone, _client_list(1, _client(1, SDK_INFO)))
        assert drone.in_control is False

    def test_in_control_cannot_be_assigned(self, drone):
        with pytest.raises(AttributeError):
            drone.in_control = False


class TestControlCallbacks:
    def test_callback_gets_each_change(self, drone):
        changes = []
        drone.on_control_changed(changes.append)
        _publish(drone, _client_list(1, _client(1, SDK_INFO)))
        assert changes == []
        _publish(drone, _client_list(2, _client(2, APP_INFO), _client(1, SDK_INFO)))
        _publish(drone, _client_list(2, _client(2, APP_INFO), _client(1, SDK_INFO)))
        _publish(drone, _client_list(1, _client(1, SDK_INFO)))
        assert changes == [False, True]

    def test_callback_is_called_on_connect_and_disconnect(self, mocked_drone):
        mocked_drone.disconnect()
        changes = []
        mocked_drone.on_control_changed(changes.append)
        mocked_drone.connect()
        mocked_drone.disconnect()
        assert changes == [True, False]

    def test_removed_callback_is_not_called(self, drone):
        changes = []
        callback_id = drone.on_control_changed(changes.append)
        drone.remove_control_changed_callback(callback_id)
        _publish(drone, _client_list(2, _client(2, APP_INFO), _client(1, SDK_INFO)))
        assert changes == []

    def test_removing_an_unknown_callback_logs(self, drone, caplog):
        with caplog.at_level(logging.WARNING, logger="blueye.sdk.drone"):
            drone.remove_control_changed_callback("nope")
        assert "not found" in caplog.text

    def test_a_raising_callback_does_not_stop_the_others(self, drone, caplog):
        changes = []

        def broken(in_control):
            raise ValueError("boom")

        drone.on_control_changed(broken)
        drone.on_control_changed(changes.append)
        _publish(drone, _client_list(2, _client(2, APP_INFO), _client(1, SDK_INFO)))
        assert changes == [False]
        assert "boom" in caplog.text


class TestDroppedByTheDrone:
    """The drone drops a client after more than 3 s without its watchdog messages."""

    def test_relisted_as_unknown_device_means_dropped(self, drone, caplog):
        _publish(drone, _client_list(1, _client(1, SDK_INFO)))
        with caplog.at_level(logging.WARNING, logger="blueye.sdk.drone"):
            _publish(drone, _client_list(0, _client(1, UNKNOWN_INFO)))
        assert drone.in_control is False
        assert drone._dropped_by_drone is True
        assert "dropped this client" in caplog.text

    def test_missing_from_the_list_after_being_in_it_means_dropped(self, drone):
        _publish(drone, _client_list(1, _client(1, SDK_INFO)))
        _publish(drone, _client_list(0))
        assert drone.in_control is False
        assert drone._dropped_by_drone is True

    def test_the_warning_is_logged_once(self, drone, caplog):
        with caplog.at_level(logging.WARNING, logger="blueye.sdk.drone"):
            for _ in range(3):
                _publish(drone, _client_list(0, _client(1, UNKNOWN_INFO)))
        assert caplog.text.count("dropped this client") == 1

    def test_without_auto_reconnect_nothing_is_registered(self, drone):
        _publish(drone, _client_list(0, _client(1, UNKNOWN_INFO)))
        drone._req_rep_client.connect_client.reset_mock()
        drone._telemetry_watcher.seconds_since_last_message.return_value = 0.1
        drone._check_connection()
        drone._req_rep_client.connect_client.assert_not_called()
        assert drone.client_id == 1

    def test_an_observer_that_was_dropped_is_noticed_by_its_name(self, mocked_drone):
        observer_info = bp.ClientInfo(type="SDK", name="test-host", is_observer=True)
        mocked_drone._req_rep_client.connect_client.return_value = _registration(
            3, 0, info=observer_info
        )
        mocked_drone.connect(connect_as_observer=True)
        _publish(mocked_drone, _client_list(0, _client(3, observer_info)))
        assert mocked_drone._dropped_by_drone is False
        _publish(mocked_drone, _client_list(0, _client(3, UNKNOWN_INFO)))
        assert mocked_drone._dropped_by_drone is True

    def test_a_reply_without_a_client_list_only_notices_a_missing_client(self, mocked_drone):
        # This registration reply lists no clients, so there is nothing to compare
        mocked_drone.connect()
        _publish(mocked_drone, _client_list(1, _client(1, UNKNOWN_INFO)))
        assert mocked_drone._dropped_by_drone is False
        assert mocked_drone.in_control is True
        _publish(mocked_drone, _client_list(0))
        assert mocked_drone._dropped_by_drone is True


class TestAutoReconnect:
    @pytest.fixture
    def dropped(self, drone):
        drone.auto_reconnect = True
        drone._telemetry_watcher.seconds_since_last_message.return_value = 0.1
        _publish(drone, _client_list(1, _client(1, SDK_INFO)))
        _publish(drone, _client_list(0, _client(1, UNKNOWN_INFO)))
        assert drone.in_control is False
        for mock in (
            drone._req_rep_client.connect_client,
            drone._req_rep_client.sync_time,
            drone._ctrl_client.set_motion_input,
            drone._ctrl_client.flush,
        ):
            mock.reset_mock()
        return drone

    def test_constructor_argument_sets_the_attribute(self, mocker):
        assert blueye.sdk.Drone(auto_connect=False).auto_reconnect is False
        assert blueye.sdk.Drone(auto_connect=False, auto_reconnect=True).auto_reconnect is True

    def test_registers_again_and_starts_like_a_new_connection(self, dropped):
        dropped._req_rep_client.connect_client.return_value = _registration(
            2, 2, _client(1, UNKNOWN_INFO)
        )
        changes = []
        dropped.on_control_changed(changes.append)
        dropped._check_connection()
        dropped._req_rep_client.connect_client.assert_called_once_with(
            client_info=None, is_observer=False
        )
        assert dropped.client_id == 2
        assert dropped.in_control is True
        assert changes == [True]
        dropped._ctrl_client.set_motion_input.assert_called_once_with(
            0, 0, 0, 0, 0, 0, roll=0, pitch=0
        )
        dropped._ctrl_client.flush.assert_called_once()
        dropped._req_rep_client.sync_time.assert_called_once()

    def test_the_watchdog_is_quiet_until_the_zero_has_gone_out(self, dropped, mocker):
        """A watchdog message from the client in control arms the thrusters."""
        dropped._req_rep_client.connect_client.return_value = _registration(2, 2)
        order = mocker.MagicMock()
        order.attach_mock(dropped._watchdog_publisher.pause, "pause")
        order.attach_mock(dropped._watchdog_publisher.resume, "resume")
        order.attach_mock(dropped._req_rep_client.connect_client, "register")
        order.attach_mock(dropped._ctrl_client.flush, "flush")
        order.attach_mock(dropped._req_rep_client.sync_time, "sync_time")
        dropped._check_connection()
        names = [call[0] for call in order.mock_calls if "__" not in call[0]]
        assert names[:5] == ["pause", "register", "flush", "resume", "sync_time"]

    def test_the_watchdog_resumes_when_the_registration_fails(self, dropped):
        dropped._req_rep_client.connect_client.side_effect = bp.exceptions.ResponseTimeout
        dropped._check_connection()
        dropped._watchdog_publisher.pause.assert_called_once()
        dropped._watchdog_publisher.resume.assert_called_once()

    def test_the_old_id_in_the_list_does_not_count_as_dropped_again(self, dropped):
        dropped._req_rep_client.connect_client.return_value = _registration(
            2, 2, _client(1, UNKNOWN_INFO)
        )
        dropped._check_connection()
        _publish(dropped, _client_list(2, _client(1, UNKNOWN_INFO), _client(2, SDK_INFO)))
        _publish(dropped, _client_list(2, _client(2, SDK_INFO)))
        assert dropped.in_control is True
        dropped._check_connection()
        dropped._req_rep_client.connect_client.assert_called_once()

    def test_registers_with_what_connect_was_given(self, mocked_drone):
        info = bp.ClientInfo(type="SDK", name="survey", is_observer=True)
        mocked_drone._req_rep_client.connect_client.return_value = _registration(3, 0, info=info)
        mocked_drone.connect(client_info=info, connect_as_observer=True)
        mocked_drone.auto_reconnect = True
        mocked_drone._telemetry_watcher.seconds_since_last_message.return_value = 0.1
        _publish(mocked_drone, _client_list(0, _client(3, info)))
        _publish(mocked_drone, _client_list(0, _client(3, UNKNOWN_INFO)))
        mocked_drone._req_rep_client.connect_client.reset_mock()
        mocked_drone._req_rep_client.sync_time.reset_mock()
        mocked_drone._ctrl_client.set_motion_input.reset_mock()
        mocked_drone._req_rep_client.connect_client.return_value = _registration(
            4, 0, _client(3, UNKNOWN_INFO), info=info
        )
        mocked_drone._check_connection()
        mocked_drone._req_rep_client.connect_client.assert_called_once_with(
            client_info=info, is_observer=True
        )
        assert mocked_drone.client_id == 4
        assert mocked_drone.in_control is False
        # Not in control, so neither the thrusters nor the clock are touched
        mocked_drone._ctrl_client.set_motion_input.assert_not_called()
        mocked_drone._req_rep_client.sync_time.assert_not_called()

    def test_not_in_control_when_another_client_holds_it(self, dropped):
        dropped._req_rep_client.connect_client.return_value = _registration(
            3, 2, _client(1, UNKNOWN_INFO), _client(2, APP_INFO)
        )
        dropped._check_connection()
        assert dropped.client_id == 3
        assert dropped.in_control is False
        dropped._ctrl_client.set_motion_input.assert_not_called()
        dropped._req_rep_client.sync_time.assert_not_called()

    def test_a_failed_registration_is_tried_again(self, dropped, caplog):
        dropped._req_rep_client.connect_client.side_effect = bp.exceptions.ResponseTimeout
        dropped._check_connection()
        assert dropped.client_id == 1
        assert "Could not register" in caplog.text
        dropped._req_rep_client.connect_client.side_effect = None
        dropped._req_rep_client.connect_client.return_value = _registration(2, 2)
        dropped._check_connection()
        assert dropped.client_id == 2
        assert dropped.in_control is True

    def test_a_clock_that_cannot_be_set_does_not_undo_the_registration(self, dropped, caplog):
        dropped._req_rep_client.connect_client.return_value = _registration(2, 2)
        dropped._req_rep_client.sync_time.side_effect = bp.exceptions.ResponseTimeout
        dropped._check_connection()
        assert dropped.in_control is True
        assert "clock" in caplog.text

    def test_nothing_is_registered_while_telemetry_is_silent(self, dropped):
        dropped._telemetry_watcher.seconds_since_last_message.return_value = (
            TELEMETRY_SILENCE_TIMEOUT + 1
        )
        dropped._check_connection()
        dropped._req_rep_client.connect_client.assert_not_called()

    def test_switching_it_on_later_registers_a_client_dropped_earlier(self, drone):
        drone._telemetry_watcher.seconds_since_last_message.return_value = 0.1
        _publish(drone, _client_list(0, _client(1, UNKNOWN_INFO)))
        drone._req_rep_client.connect_client.reset_mock()
        drone._req_rep_client.connect_client.return_value = _registration(2, 2)
        drone._check_connection()
        drone._req_rep_client.connect_client.assert_not_called()
        drone.auto_reconnect = True
        drone._check_connection()
        assert drone.client_id == 2

    def test_disconnect_tells_the_drone_the_new_id(self, dropped):
        dropped._req_rep_client.connect_client.return_value = _registration(2, 2)
        dropped._check_connection()
        req_rep = dropped._req_rep_client
        dropped.disconnect()
        req_rep.disconnect_client.assert_called_once_with(2)


class TestTelemetrySilence:
    def test_silence_is_logged_once_and_its_end_too(self, drone, caplog):
        watcher = drone._telemetry_watcher
        with caplog.at_level(logging.INFO, logger="blueye.sdk.drone"):
            watcher.seconds_since_last_message.return_value = TELEMETRY_SILENCE_TIMEOUT + 0.5
            drone._check_connection()
            drone._check_connection()
            assert caplog.text.count("No telemetry from the drone") == 1
            watcher.seconds_since_last_message.return_value = 0.05
            drone._check_connection()
            assert caplog.text.count("arriving again") == 1

    def test_in_control_keeps_its_value_while_silent(self, drone):
        drone._telemetry_watcher.seconds_since_last_message.return_value = 10
        drone._check_connection()
        assert drone.in_control is True

    def test_nothing_is_checked_when_not_connected(self, drone):
        drone.disconnect()
        drone._check_connection()  # Must not raise on the placeholder clients

    def test_get_age_passes_the_age_on(self, drone):
        drone._telemetry_watcher.get_age.return_value = 1.5
        assert drone.telemetry.get_age(bp.DepthTel) == 1.5
        drone._telemetry_watcher.get_age.assert_called_once_with(bp.DepthTel)


class TestConnectionMonitor:
    def test_connect_starts_it_and_disconnect_stops_it(self, drone):
        monitor = drone._connection_monitor
        monitor.start.assert_called()
        drone.disconnect()
        monitor.stop.assert_called_once()
        assert drone._connection_monitor is None

    def test_it_checks_the_connection_until_stopped(self, mocker):
        mocker.stopall()  # The fixtures patch the monitor class, this test needs the real one

        class FakeDrone:
            checks = 0

            def _check_connection(self):
                self.checks += 1
                if self.checks == 1:
                    raise RuntimeError("first check fails")

        fake = FakeDrone()
        mocker.patch.object(_ConnectionMonitor, "INTERVAL", 0.01)
        monitor = _ConnectionMonitor(fake)
        monitor.start()
        deadline = time.monotonic() + 2
        while fake.checks < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        monitor.stop()
        monitor.join(2)
        assert not monitor.is_alive()
        assert fake.checks >= 3  # An exception in one check does not end the thread

    def test_it_ends_when_the_drone_object_is_gone(self, mocker):
        class FakeDrone:
            def _check_connection(self):
                pass

        mocker.patch.object(_ConnectionMonitor, "INTERVAL", 0.01)
        fake = FakeDrone()
        monitor = _ConnectionMonitor(fake)
        monitor.start()
        del fake
        monitor.join(2)
        assert not monitor.is_alive()


def _set_in_control(drone, in_control):
    with drone._control_lock:
        drone._store_in_control(in_control)
    drone._announce_control_changes()


class TestControlChangeOrdering:
    def test_a_callback_on_reconnect_runs_after_the_zero(self, drone):
        drone.auto_reconnect = True
        drone._telemetry_watcher.seconds_since_last_message.return_value = 0.1
        _publish(drone, _client_list(1, _client(1, SDK_INFO)))
        _publish(drone, _client_list(0, _client(1, UNKNOWN_INFO)))
        drone._ctrl_client.set_motion_input.reset_mock()
        drone._req_rep_client.connect_client.return_value = _registration(2, 2)
        drone.on_control_changed(lambda in_control: in_control and drone.motion.set_surge(0.5))
        drone._check_connection()
        drone.motion._publish_setpoint()
        surges = [call.args[0] for call in drone._ctrl_client.set_motion_input.call_args_list]
        assert surges == [0, 0.5]

    def test_a_callback_on_connect_runs_after_the_setup(self, mocked_drone):
        mocked_drone.disconnect()
        mocked_drone.on_control_changed(
            lambda in_control: in_control and mocked_drone.motion.set_surge(0.5)
        )
        blueye.sdk.drone.CtrlClient.return_value.set_motion_input.reset_mock()
        mocked_drone.connect()
        mocked_drone.motion._publish_setpoint()
        ctrl = mocked_drone._ctrl_client
        surges = [call.args[0] for call in ctrl.set_motion_input.call_args_list]
        assert surges == [0, 0, 0.5]

    def test_a_list_judged_before_a_registration_does_not_overwrite_it(self, drone):
        """The telemetry thread handles a list that drops client 1 while the monitor registers
        client 2: whichever takes the lock first, the registration's answer stands."""
        _publish(drone, _client_list(1, _client(1, SDK_INFO)))
        drone._apply_registration(_registration(2, 2))
        # Lists client 1 only, so it lacks the new client and is skipped
        _publish(drone, _client_list(0, _client(1, UNKNOWN_INFO)))
        assert drone.client_id == 2
        assert drone.in_control is True
        assert drone._dropped_by_drone is False

    def test_changes_are_announced_in_order_when_a_callback_causes_one(self, drone):
        seen = []

        def callback(in_control):
            seen.append(in_control)
            if not in_control and len(seen) == 1:
                _set_in_control(drone, True)

        drone.on_control_changed(callback)
        _set_in_control(drone, False)
        assert seen == [False, True]
        assert drone.in_control is True

    def test_a_change_made_while_another_thread_announces_is_picked_up(self, drone):
        import threading

        seen = []
        in_callback = threading.Event()
        go_on = threading.Event()

        def callback(in_control):
            seen.append(in_control)
            if len(seen) == 1:
                in_callback.set()
                go_on.wait(2)

        drone.on_control_changed(callback)
        announcer = threading.Thread(target=_set_in_control, args=(drone, False))
        announcer.start()
        assert in_callback.wait(2)
        _set_in_control(drone, True)  # Returns at once, the other thread is announcing
        assert seen == [False]
        go_on.set()
        announcer.join(2)
        assert seen == [False, True]

    def test_every_callback_gets_a_change_before_the_next_one(self, mocked_drone):
        mocked_drone.disconnect()
        seen = []

        def leaves_when_in_control(in_control):
            if in_control:
                mocked_drone.disconnect()

        mocked_drone.on_control_changed(leaves_when_in_control)
        mocked_drone.on_control_changed(seen.append)
        mocked_drone.connect()
        assert seen == [True, False]
        assert mocked_drone.in_control is False

    def test_a_callback_can_disconnect_while_the_monitor_registers(self, drone):
        """The monitor holds the registration lock while it registers, and a callback on the
        telemetry thread that calls disconnect() waits for that lock. Neither waits for the
        other's callbacks."""
        import threading

        drone.auto_reconnect = True
        drone._telemetry_watcher.seconds_since_last_message.return_value = 0.1
        _publish(drone, _client_list(1, _client(1, SDK_INFO)))
        in_callback = threading.Event()
        registering = threading.Event()

        def leave_on_loss(in_control):
            if not in_control and not in_callback.is_set():
                in_callback.set()
                registering.wait(2)
                drone.disconnect()

        def slow_registration(**kwargs):
            registering.set()
            time.sleep(0.1)
            return _registration(2, 2)

        drone.on_control_changed(leave_on_loss)
        drone._req_rep_client.connect_client.side_effect = slow_registration
        telemetry = threading.Thread(
            target=_publish, args=(drone, _client_list(0, _client(1, UNKNOWN_INFO)))
        )
        telemetry.start()
        assert in_callback.wait(2)
        monitor = threading.Thread(target=drone._check_connection)
        monitor.start()
        telemetry.join(5)
        monitor.join(5)
        assert not telemetry.is_alive() and not monitor.is_alive()
        assert drone.connected is False
        assert drone.in_control is False

    def test_a_failed_connect_does_not_announce_control(self, mocked_drone):
        mocked_drone.disconnect()
        seen = []
        mocked_drone.on_control_changed(seen.append)
        # Registered and in control, then the clock cannot be set
        mocked_drone_req_rep = blueye.sdk.drone.ReqRepClient.return_value
        mocked_drone_req_rep.sync_time.side_effect = bp.exceptions.ResponseTimeout
        with pytest.raises(bp.exceptions.ResponseTimeout):
            mocked_drone.connect()
        assert seen == []
        assert mocked_drone.in_control is False
        mocked_drone_req_rep.sync_time.side_effect = None
        mocked_drone.connect()
        assert seen == [True]

    def test_a_failed_reconnect_of_a_connected_drone_announces_the_loss(self, drone):
        seen = []
        drone.on_control_changed(seen.append)
        drone._req_rep_client.sync_time.side_effect = bp.exceptions.ResponseTimeout
        with pytest.raises(bp.exceptions.ResponseTimeout):
            drone.connect()
        assert seen == [False]

    def test_a_list_handled_while_disconnecting_does_not_restore_control(self, drone):
        """The telemetry thread is past its first look at the connection when disconnect()
        runs. The list it carries must not set in_control again."""
        drone.disconnect()
        drone.client_id = 1  # As the in-flight callback last saw it
        _publish(drone, _client_list(1, _client(1, SDK_INFO)))
        assert drone.in_control is False


class TestSetpointsAfterLosingControl:
    def test_losing_control_forgets_the_setpoints_without_sending(self, drone):
        drone.motion.send_thruster_setpoint(0.1, 0.2, 0.3, 0.4, roll=0.5, pitch=0.6)
        drone.motion.set_boost(0.7)
        drone._ctrl_client.set_motion_input.reset_mock()
        _publish(drone, _client_list(2, _client(2, APP_INFO), _client(1, SDK_INFO)))
        assert set(drone.motion.get_current_thruster_setpoints().values()) == {0}
        assert drone.motion.get_boost() == 0
        drone._ctrl_client.set_motion_input.assert_not_called()

    def test_a_setter_after_a_later_handover_does_not_resend_old_axes(self, drone):
        drone.motion.send_thruster_setpoint(0.1, 0.2, 0.3, 0.4)
        _publish(drone, _client_list(2, _client(2, APP_INFO), _client(1, SDK_INFO)))
        _publish(drone, _client_list(1, _client(1, SDK_INFO)))
        assert drone.in_control is True
        drone._ctrl_client.set_motion_input.reset_mock()
        drone.motion.set_surge(0.5)
        drone.motion._publish_setpoint()
        drone._ctrl_client.set_motion_input.assert_called_once_with(
            0.5, 0, 0, 0, 0, 0, roll=0, pitch=0
        )


class TestRegistrationGrace:
    def test_a_client_missing_past_the_grace_period_was_dropped(self, drone, mocker):
        """Dropped before any list with the client in it arrived."""
        _publish(drone, _client_list(0))
        assert drone._dropped_by_drone is False
        now = time.monotonic()
        mocker.patch(
            "blueye.sdk.drone.time.monotonic",
            return_value=now + blueye.sdk.Drone._REGISTRATION_GRACE + 0.1,
        )
        _publish(drone, _client_list(0))
        assert drone._dropped_by_drone is True
        assert drone.in_control is False


class TestCallbacksAndTheConnection:
    def test_a_callback_that_disconnects_on_loss_survives_disconnect(self, drone):
        calls = []

        def leave(in_control):
            calls.append(in_control)
            if not in_control:
                drone.disconnect()

        drone.on_control_changed(leave)
        drone.disconnect()
        assert calls == [False]
        assert drone.connected is False

    def test_a_callback_can_connect_again_after_disconnect(self, drone):
        calls = []

        def come_back(in_control):
            calls.append(in_control)
            if not in_control and len(calls) == 1:
                drone.connect()

        drone.on_control_changed(come_back)
        drone.disconnect()
        assert calls == [False, True]
        assert drone.connected is True
        assert drone.in_control is True
        # The new connection's clients were not stopped by the teardown of the old one
        assert not isinstance(drone._ctrl_client, blueye.sdk.drone._NoConnectionClient)


class TestZeroOnGainingControl:
    """The drone keeps the last motion input of the previous pilot across a handover."""

    @pytest.fixture
    def waiting(self, mocked_drone):
        mocked_drone._req_rep_client.connect_client.return_value = _registration(
            2, 1, _client(1, APP_INFO)
        )
        mocked_drone.connect()
        _publish(mocked_drone, _client_list(1, _client(1, APP_INFO), _client(2, SDK_INFO)))
        mocked_drone._ctrl_client.set_motion_input.reset_mock()
        return mocked_drone

    def test_a_handover_sends_a_zero_before_the_callbacks_run(self, waiting):
        order = []
        waiting._ctrl_client.set_motion_input.side_effect = lambda *a, **k: order.append(a[0])
        waiting.on_control_changed(
            lambda in_control: order.append("callback") or waiting.motion.set_surge(0.5)
        )
        _publish(waiting, _client_list(2, _client(2, SDK_INFO)))
        waiting.motion._publish_setpoint()
        assert order == [0, "callback", 0.5]

    def test_a_list_that_changes_nothing_sends_nothing(self, waiting):
        _publish(waiting, _client_list(1, _client(1, APP_INFO), _client(2, SDK_INFO)))
        waiting._ctrl_client.set_motion_input.assert_not_called()
        _publish(waiting, _client_list(2, _client(2, SDK_INFO)))
        _publish(waiting, _client_list(2, _client(2, SDK_INFO)))
        waiting._ctrl_client.set_motion_input.assert_called_once()

    def test_take_control_sends_a_zero_before_the_callbacks_run(self, waiting):
        order = []
        waiting._ctrl_client.set_motion_input.side_effect = lambda *a, **k: order.append(a[0])
        waiting.on_control_changed(lambda in_control: order.append("callback"))
        waiting._req_rep_client.disconnect_client.return_value = bp.DisconnectClientRep(
            client_id_in_control=2
        )
        waiting.take_control()
        assert order == [0, "callback"]

    def test_take_control_when_already_in_control_sends_nothing(self, drone):
        _publish(drone, _client_list(1, _client(1, SDK_INFO)))
        drone._telemetry_watcher._state[bp.ConnectedClientsTel] = bp.ConnectedClientsTel.serialize(
            _client_list(1, _client(1, SDK_INFO))
        )
        drone._ctrl_client.set_motion_input.reset_mock()
        drone.take_control()
        drone._ctrl_client.set_motion_input.assert_not_called()

    def test_a_failed_flush_on_registering_again_is_logged(self, drone, caplog):
        drone.auto_reconnect = True
        drone._telemetry_watcher.seconds_since_last_message.return_value = 0.1
        _publish(drone, _client_list(1, _client(1, SDK_INFO)))
        _publish(drone, _client_list(0, _client(1, UNKNOWN_INFO)))
        drone._req_rep_client.connect_client.return_value = _registration(2, 2)
        drone._ctrl_client.flush.return_value = False
        drone._check_connection()
        assert "did not go out after registering again" in caplog.text
        assert drone.in_control is True
