import blueye.protocol as bp
import pytest

from blueye.sdk.connection import WatchdogPublisher


@pytest.fixture
def watchdog(mocker, mocked_drone_not_connected):
    context = mocker.MagicMock()
    return WatchdogPublisher(mocked_drone_not_connected, context=context)


def test_no_pet_before_the_drone_has_handed_out_a_client_id(watchdog):
    assert watchdog._parent_drone.client_id is None
    watchdog.pet_watchdog(duration=1)
    watchdog._socket.send_multipart.assert_not_called()


def test_pet_carries_the_client_id(watchdog):
    watchdog._parent_drone.client_id = 3
    watchdog.pet_watchdog(duration=5)
    (frames,), _ = watchdog._socket.send_multipart.call_args
    assert frames[0] == b"blueye.protocol.WatchdogCtrl"
    msg = bp.WatchdogCtrl.deserialize(frames[1])
    assert msg.client_id == 3
    assert msg.connection_duration.value == 5


def test_the_first_pet_waits_a_second(watchdog):
    # The zero setpoint sent on connect goes out on a socket that has only just been opened,
    # and a PUB socket can drop early messages, so the first pet must not race it.
    watchdog._parent_drone.client_id = 3
    watchdog._exit_flag.set()
    watchdog.run()
    watchdog._socket.send_multipart.assert_not_called()


def test_no_pet_while_paused(watchdog):
    watchdog._parent_drone.client_id = 3
    watchdog.pause()
    watchdog.pet_watchdog(duration=1)
    watchdog._socket.send_multipart.assert_not_called()
    watchdog.resume()
    watchdog.pet_watchdog(duration=2)
    watchdog._socket.send_multipart.assert_called_once()


def test_pause_waits_for_a_pet_that_is_being_sent(watchdog):
    import threading

    watchdog._parent_drone.client_id = 3
    sending = threading.Event()
    finish = threading.Event()

    def slow_send(frames):
        sending.set()
        finish.wait(2)

    watchdog._socket.send_multipart.side_effect = slow_send
    pet = threading.Thread(target=watchdog.pet_watchdog, args=(1,))
    pet.start()
    assert sending.wait(2)
    pause = threading.Thread(target=watchdog.pause)
    pause.start()
    pause.join(0.2)
    assert pause.is_alive()  # Still waiting for the send
    finish.set()
    pause.join(2)
    pet.join(2)
    assert not pause.is_alive()
    watchdog.pet_watchdog(duration=2)
    watchdog._socket.send_multipart.assert_called_once()
