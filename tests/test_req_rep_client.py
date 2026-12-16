import threading
import time
from types import SimpleNamespace

import blueye.protocol as bp
import pytest
import zmq

import blueye.sdk
from blueye.sdk.connection import RequestFailed, ReqRepClient, UnexpectedResponse


class FakeDrone:
    """A socket standing in for the drone's request server, on a port of its own.

    `answer` is called with the request frames and returns the reply frames, or None to leave
    the request unanswered, as a drone does when the reply is lost.

    It is a router socket, which unlike a reply socket may leave a request unanswered and
    still receive the next one, so the socket and its port stay as they are for the whole test.
    """

    def __init__(self, answer):
        self.answer = answer
        self.requests = []
        self._socket = zmq.Context.instance().socket(zmq.ROUTER)
        self.port = self._socket.bind_to_random_port("tcp://127.0.0.1")
        self._exit_flag = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._exit_flag.is_set():
            if not self._socket.poll(20):
                continue
            # A request socket sends an empty delimiter frame ahead of its frames, and the
            # router puts the identity of the sender in front of that
            identity, delimiter, *frames = self._socket.recv_multipart()
            self.requests.append(frames)
            reply = self.answer(frames)
            if reply is not None:
                self._socket.send_multipart([identity, delimiter, *reply])
        self._socket.close(linger=0)

    def stop(self):
        self._exit_flag.set()
        self._thread.join()


def ping_reply(frames=None):
    return [b"blueye.protocol.PingRep", bp.PingRep.serialize(bp.PingRep())]


@pytest.fixture
def fake_drone():
    drone = FakeDrone(ping_reply)
    yield drone
    drone.stop()


@pytest.fixture
def client(fake_drone):
    """A started request client connected to the fake drone, with a 2 s default timeout."""

    class Client(ReqRepClient):
        _PORT = fake_drone.port

    client = Client(SimpleNamespace(_ip="127.0.0.1", request_timeout=2.0))
    client.start()
    yield client
    client.stop()
    client.join(timeout=1)


@pytest.mark.parametrize("message", [bp.DepthTel, "blueye.protocol.DepthTel", "DepthTel"])
def test_parse_to_type(message):
    assert blueye.sdk.connection.ReqRepClient._parse_type_to_string(message) == "DepthTel"
    assert blueye.sdk.connection.message_type_name(message) == "DepthTel"


def test_stop_ends_the_thread_while_waiting_for_a_reply():
    """A drone that never answers must not keep the thread, and its socket, alive after stop()."""
    # TEST-NET-1 (RFC 5737), so nothing ever answers
    client = blueye.sdk.connection.ReqRepClient(SimpleNamespace(_ip="192.0.2.1"))
    client.start()
    with pytest.raises(bp.exceptions.ResponseTimeout):
        client.ping(timeout=0.2)
    client.stop()
    client.join(timeout=1)
    assert not client.is_alive()
    assert client._socket.closed


@pytest.mark.parametrize(
    "method, request_type",
    [
        ("set_telemetry_msg_publish_frequency", bp.SetPubFrequencyReq),
        ("set_telemetry_msg_log_frequency", bp.SetLogFrequencyReq),
    ],
)
def test_frequency_requests_carry_message_name_and_frequency(mocker, method, request_type):
    client = blueye.sdk.connection.ReqRepClient.__new__(blueye.sdk.connection.ReqRepClient)
    send = mocker.patch.object(client, "_send_request_get_response")

    getattr(client, method)(bp.Imu1Tel, 50)

    request = send.call_args.args[0]
    assert isinstance(request, request_type)
    assert request.message_type == "Imu1Tel"
    assert request.frequency == 50


def test_reply_of_the_expected_type_is_returned(client):
    assert isinstance(client.ping(), bp.PingRep)


def test_request_without_timeout_uses_the_request_timeout_of_the_drone(client, fake_drone):
    fake_drone.answer = lambda frames: None
    client._parent_drone.request_timeout = 0.2

    start = time.monotonic()
    with pytest.raises(bp.exceptions.ResponseTimeout):
        client.get_overlay_parameters()

    assert 0.2 <= time.monotonic() - start < 1


def test_requests_work_again_after_a_lost_reply(client, fake_drone):
    """One lost reply used to leave the socket waiting for it, so every later request timed out."""
    replies = iter([None, ping_reply()])
    fake_drone.answer = lambda frames: next(replies)

    with pytest.raises(bp.exceptions.ResponseTimeout):
        client.ping(timeout=0.2)

    assert isinstance(client.ping(timeout=2), bp.PingRep)


def test_late_reply_is_not_taken_for_the_reply_to_the_next_request(client, fake_drone):
    def answer(frames):
        if frames[0] == b"blueye.protocol.PingReq":
            time.sleep(0.4)
            return ping_reply()
        rep = bp.GetTelemetryRep(payload={"type_url": "late", "value": b"x"})
        return [b"blueye.protocol.GetTelemetryRep", bp.GetTelemetryRep.serialize(rep)]

    fake_drone.answer = answer

    with pytest.raises(bp.exceptions.ResponseTimeout):
        client.ping(timeout=0.2)

    assert client.get_telemetry_msg(bp.DepthTel, timeout=2).payload.value == b"x"


def test_request_that_timed_out_in_the_queue_is_not_sent(client, fake_drone):
    """A request still queued when its caller gives up must not reach the drone afterwards."""

    def answer(frames):
        if frames[0] == b"blueye.protocol.PingReq":
            time.sleep(0.5)
        return ping_reply()

    fake_drone.answer = answer
    slow = threading.Thread(target=lambda: client.ping(timeout=2))
    slow.start()
    time.sleep(0.1)

    with pytest.raises(bp.exceptions.ResponseTimeout):
        client.sync_time(1, timeout=0.2)

    slow.join()
    assert isinstance(client.ping(timeout=2), bp.PingRep)
    assert [frames[0] for frames in fake_drone.requests] == [b"blueye.protocol.PingReq"] * 2


def test_empty_error_reply_raises_request_failed(client, fake_drone):
    """The empty reply used to be read as an overlay with every field at its default."""
    fake_drone.answer = lambda frames: [b"google.protobuf.Empty", b""]

    with pytest.raises(RequestFailed, match="GetOverlayParametersReq"):
        client.get_overlay_parameters()

    fake_drone.answer = ping_reply
    assert isinstance(client.ping(), bp.PingRep)


@pytest.mark.parametrize(
    "reply",
    [
        [b"blueye.protocol.SyncTimeRep", b""],
        [b"blueye.protocol.PingRep"],
        [b"blueye.protocol.PingRep", b"", b""],
    ],
)
def test_reply_of_another_type_or_shape_raises_unexpected_response(client, fake_drone, reply):
    fake_drone.answer = lambda frames: reply

    with pytest.raises(UnexpectedResponse):
        client.ping()


def test_reply_that_cannot_be_parsed_raises_in_the_caller_and_the_thread_carries_on(
    client, fake_drone
):
    fake_drone.answer = lambda frames: [b"blueye.protocol.GetTelemetryRep", b"\xff\xff\xff"]

    with pytest.raises(Exception) as error:
        client.get_telemetry_msg(bp.DepthTel)
    assert not isinstance(error.value, bp.exceptions.ResponseTimeout)

    fake_drone.answer = ping_reply
    assert isinstance(client.ping(), bp.PingRep)


def test_request_finds_the_reply_type_from_the_name_of_the_request(client):
    assert isinstance(client.request(bp.PingReq()), bp.PingRep)


def test_request_takes_the_reply_type_and_the_timeout(mocker):
    client = ReqRepClient.__new__(ReqRepClient)
    send = mocker.patch.object(client, "_send_request_get_response")

    client.request(bp.GetBatteryReq(), bp.PingRep, timeout=3)

    request, response_type, timeout = send.call_args.args
    assert isinstance(request, bp.GetBatteryReq)
    assert response_type is bp.PingRep
    assert timeout == 3


def test_every_request_in_the_protocol_has_a_reply_type_the_name_gives():
    """Drone.request() documents that the reply type never has to be passed."""
    client = ReqRepClient.__new__(ReqRepClient)
    client._send_request_get_response = lambda request, response_type, timeout: response_type
    request_names = [name for name in dir(bp) if name.endswith("Req")]
    assert len(request_names) > 20
    for name in request_names:
        assert client.request(getattr(bp, name)()) is getattr(bp, name[:-3] + "Rep")


@pytest.mark.parametrize("not_a_request", [bp.PingReq, "PingReq", None])
def test_request_refuses_what_is_not_a_message_instance(not_a_request):
    client = ReqRepClient.__new__(ReqRepClient)
    with pytest.raises(TypeError):
        client.request(not_a_request)


def test_request_without_a_reply_type_to_find_asks_for_one():
    client = ReqRepClient.__new__(ReqRepClient)
    with pytest.raises(ValueError, match="response_type"):
        client.request(bp.LightsCtrl())
