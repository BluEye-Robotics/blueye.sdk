"""Tests for the notification logger of `log_notifications=True` and the notification callbacks."""

import datetime
from types import SimpleNamespace

import blueye.protocol as bp
import proto
import pytest
from google.protobuf import any_pb2, empty_pb2, wrappers_pb2

from blueye.sdk import Drone


def _notification_tel(
    type_, level=bp.NotificationLevel.NOTIFICATION_LEVEL_WARNING, second=0, value=None
):
    notification = {
        "timestamp": datetime.datetime(2026, 10, 19, 12, 0, second, tzinfo=datetime.timezone.utc),
        "level": level,
        "type_": type_,
    }
    if value is not None:
        notification["value"] = value
    tel = bp.NotificationTel(notification=notification)
    # Round-trip through the wire format so an unknown enum value arrives the same way as it does
    # from the drone: as a plain int instead of an enum member.
    return bp.NotificationTel.deserialize(bp.NotificationTel.serialize(tel))


@pytest.fixture
def fake_drone():
    return SimpleNamespace(_last_notification_timestamp=None)


def test_known_notification_type_is_logged_by_name(mocker, fake_drone):
    mocked_logger = mocker.patch("blueye.sdk.drone.logger")
    msg = _notification_tel(bp.NotificationType.NOTIFICATION_TYPE_DRONE_IS_STUCK)

    Drone.notification_callback("NotificationTel", msg, fake_drone)

    mocked_logger.warning.assert_called_once()
    assert "NOTIFICATION_TYPE_DRONE_IS_STUCK" in mocked_logger.warning.call_args.args[0]


@pytest.mark.filterwarnings("ignore:Unrecognized NotificationType enum value")
def test_unknown_notification_type_is_logged_instead_of_raising(mocker, fake_drone):
    mocked_logger = mocker.patch("blueye.sdk.drone.logger")
    unknown_type = max(member.value for member in bp.NotificationType) + 1
    msg = _notification_tel(unknown_type, level=bp.NotificationLevel.NOTIFICATION_LEVEL_ERROR)
    assert not hasattr(msg.notification.type_, "name")

    Drone.notification_callback("NotificationTel", msg, fake_drone)

    mocked_logger.error.assert_called_once()
    assert f"UNKNOWN({unknown_type})" in mocked_logger.error.call_args.args[0]


def test_repeated_notification_is_logged_once(mocker, fake_drone):
    mocked_logger = mocker.patch("blueye.sdk.drone.logger")
    msg = _notification_tel(bp.NotificationType.NOTIFICATION_TYPE_DRONE_IS_STUCK)

    Drone.notification_callback("NotificationTel", msg, fake_drone)
    Drone.notification_callback("NotificationTel", msg, fake_drone)

    mocked_logger.warning.assert_called_once()


def _any(message, type_url=None) -> any_pb2.Any:
    packed = any_pb2.Any()
    if isinstance(message, proto.Message):
        packed.Pack(type(message).pb(message))
    else:
        packed.Pack(message)
    if type_url is not None:
        packed.type_url = type_url
    return packed


@pytest.fixture
def notified_drone(mocked_drone, mocker):
    """A drone and a function that delivers a notification like the telemetry thread does."""
    mocked_drone.telemetry = mocker.Mock()
    mocked_drone.telemetry.get.return_value = None

    # Without a drone time the callbacks hold notifications back for a while. Most tests here
    # are not about that, so they get their notifications at once.
    mocker.patch("blueye.sdk.drone._DRONE_TIME_WAIT", 0)

    def deliver(msg):
        for call in mocked_drone.telemetry.add_msg_callback.call_args_list:
            msg_filter, function = call.args
            assert msg_filter == [bp.NotificationTel, bp.DroneTimeTel]
            function(type(msg).__name__, msg)

    return mocked_drone, deliver


def test_notification_callback_gets_each_notification_once(notified_drone, mocker):
    drone, deliver = notified_drone
    callback = mocker.Mock()
    drone.add_notification_callback(callback)
    stuck = _notification_tel(bp.NotificationType.NOTIFICATION_TYPE_DRONE_IS_STUCK)
    aborted = _notification_tel(bp.NotificationType.NOTIFICATION_TYPE_MISSION_ABORTED, second=1)

    # The drone repeats its latest notification once a second
    for msg in (stuck, stuck, stuck, aborted, aborted):
        deliver(msg)

    assert [call.args[0] for call in callback.call_args_list] == [
        stuck.notification,
        aborted.notification,
    ]
    assert [call.args[1] for call in callback.call_args_list] == [None, None]


def test_notification_callback_tells_two_notifications_with_one_timestamp_apart(
    notified_drone, mocker
):
    drone, deliver = notified_drone
    callback = mocker.Mock()
    drone.add_notification_callback(callback)

    deliver(_notification_tel(bp.NotificationType.NOTIFICATION_TYPE_WAYPOINT_REACHED))
    deliver(_notification_tel(bp.NotificationType.NOTIFICATION_TYPE_MISSION_COMPLETE))

    assert callback.call_count == 2


def test_notification_callback_gets_a_notification_once_when_the_drone_alternates(
    notified_drone, mocker
):
    # The drone can go back to an earlier notification after publishing a newer one
    drone, deliver = notified_drone
    callback = mocker.Mock()
    drone.add_notification_callback(callback)
    stuck = _notification_tel(bp.NotificationType.NOTIFICATION_TYPE_DRONE_IS_STUCK)
    aborted = _notification_tel(bp.NotificationType.NOTIFICATION_TYPE_MISSION_ABORTED, second=1)

    for msg in (stuck, aborted, stuck, aborted, stuck):
        deliver(msg)

    assert callback.call_count == 2


def _drone_time_tel(second, microsecond=0):
    now = datetime.datetime(2026, 10, 19, 12, 0, second, microsecond, tzinfo=datetime.timezone.utc)
    drone_time = bp.DroneTimeTel(real_time_clock={"unix_timestamp": now})
    return bp.DroneTimeTel.deserialize(bp.DroneTimeTel.serialize(drone_time))


def test_notification_callback_skips_notifications_from_before_it_was_added(notified_drone, mocker):
    drone, deliver = notified_drone
    mocker.patch("blueye.sdk.drone._DRONE_TIME_WAIT", 3)
    monotonic = mocker.patch("blueye.sdk.drone.time.monotonic", return_value=100.0)
    callback = mocker.Mock()
    drone.add_notification_callback(callback)
    old = _notification_tel(bp.NotificationType.NOTIFICATION_TYPE_MISSION_COMPLETE, second=2)
    new = _notification_tel(bp.NotificationType.NOTIFICATION_TYPE_MISSION_LOADED, second=5)

    # Both wait until the drone has said what time it is
    monotonic.return_value = 100.5
    deliver(old)
    deliver(new)
    callback.assert_not_called()

    # The drone's clock reads 12:00:05.0 a second after the callback was added, so the callback
    # was added at 12:00:04.0 and only the second notification is newer than that
    monotonic.return_value = 101.0
    deliver(_drone_time_tel(5))
    callback.assert_called_once_with(new.notification, None)

    # From here on notifications are delivered as they come
    deliver(_drone_time_tel(6))
    newer = _notification_tel(bp.NotificationType.NOTIFICATION_TYPE_MISSION_STARTED, second=6)
    deliver(newer)
    deliver(_notification_tel(bp.NotificationType.NOTIFICATION_TYPE_WAYPOINT_REACHED, second=3))
    assert [call.args[0] for call in callback.call_args_list] == [
        new.notification,
        newer.notification,
    ]


def test_notification_callback_measures_the_time_it_was_added_in_the_drone_clock(
    notified_drone, mocker
):
    # A notification made after the latest drone time the client had seen, and still before the
    # callback was added, belongs to what happened before
    drone, deliver = notified_drone
    mocker.patch("blueye.sdk.drone._DRONE_TIME_WAIT", 3)
    monotonic = mocker.patch("blueye.sdk.drone.time.monotonic", return_value=100.0)
    callback = mocker.Mock()
    drone.add_notification_callback(callback)

    monotonic.return_value = 100.2
    deliver(_drone_time_tel(10))  # the callback was added at 12:00:09.8
    before = bp.NotificationTel(
        notification={
            "timestamp": datetime.datetime(
                2026, 10, 19, 12, 0, 9, 700000, tzinfo=datetime.timezone.utc
            ),
            "type_": bp.NotificationType.NOTIFICATION_TYPE_WAYPOINT_IS_TOO_FAR_AWAY,
        }
    )
    after = bp.NotificationTel(
        notification={
            "timestamp": datetime.datetime(
                2026, 10, 19, 12, 0, 9, 900000, tzinfo=datetime.timezone.utc
            ),
            "type_": bp.NotificationType.NOTIFICATION_TYPE_MISSION_LOADED,
        }
    )
    deliver(bp.NotificationTel.deserialize(bp.NotificationTel.serialize(before)))
    deliver(bp.NotificationTel.deserialize(bp.NotificationTel.serialize(after)))

    assert [call.args[0].type_ for call in callback.call_args_list] == [
        bp.NotificationType.NOTIFICATION_TYPE_MISSION_LOADED
    ]


def test_notification_callback_stops_waiting_for_the_drone_time(notified_drone, mocker):
    drone, deliver = notified_drone
    mocker.patch("blueye.sdk.drone._DRONE_TIME_WAIT", 3)
    monotonic = mocker.patch("blueye.sdk.drone.time.monotonic", return_value=100.0)
    callback = mocker.Mock()
    drone.add_notification_callback(callback)
    first = _notification_tel(bp.NotificationType.NOTIFICATION_TYPE_MISSION_LOADED, second=1)
    second = _notification_tel(bp.NotificationType.NOTIFICATION_TYPE_MISSION_STARTED, second=4)

    monotonic.return_value = 101.0
    deliver(first)
    callback.assert_not_called()

    # No drone time has arrived after three seconds: both are delivered, in order
    monotonic.return_value = 103.5
    deliver(first)
    deliver(second)
    assert [call.args[0] for call in callback.call_args_list] == [
        first.notification,
        second.notification,
    ]


def test_notification_callback_stops_waiting_when_the_drone_only_repeats(notified_drone, mocker):
    drone, deliver = notified_drone
    mocker.patch("blueye.sdk.drone._DRONE_TIME_WAIT", 3)
    monotonic = mocker.patch("blueye.sdk.drone.time.monotonic", return_value=100.0)
    callback = mocker.Mock()
    drone.add_notification_callback(callback)
    only = _notification_tel(bp.NotificationType.NOTIFICATION_TYPE_WAYPOINT_IS_TOO_FAR_AWAY)

    monotonic.return_value = 101.0
    deliver(only)
    callback.assert_not_called()

    # The same notification again, after the wait for the drone time has run out
    monotonic.return_value = 103.5
    deliver(only)
    callback.assert_called_once_with(only.notification, None)


def test_notification_callback_that_raises_keeps_the_other_notifications(
    notified_drone, mocker, caplog
):
    drone, deliver = notified_drone
    mocker.patch("blueye.sdk.drone._DRONE_TIME_WAIT", 3)
    mocker.patch("blueye.sdk.drone.time.monotonic", return_value=100.0)
    callback = mocker.Mock(side_effect=[RuntimeError("no"), None])
    drone.add_notification_callback(callback)
    first = _notification_tel(bp.NotificationType.NOTIFICATION_TYPE_MISSION_LOADED, second=1)
    second = _notification_tel(bp.NotificationType.NOTIFICATION_TYPE_MISSION_STARTED, second=2)
    deliver(first)
    deliver(second)

    deliver(_drone_time_tel(0))

    assert [call.args[0] for call in callback.call_args_list] == [
        first.notification,
        second.notification,
    ]
    assert "A notification callback raised an exception" in caplog.text


def test_notification_callback_ignores_a_drone_time_without_a_timestamp(notified_drone, mocker):
    drone, deliver = notified_drone
    mocker.patch("blueye.sdk.drone._DRONE_TIME_WAIT", 3)
    mocker.patch("blueye.sdk.drone.time.monotonic", return_value=100.0)
    callback = mocker.Mock()
    drone.add_notification_callback(callback)

    deliver(bp.DroneTimeTel())
    deliver(_notification_tel(bp.NotificationType.NOTIFICATION_TYPE_MISSION_LOADED))
    callback.assert_not_called()

    deliver(_drone_time_tel(0))
    callback.assert_called_once()


def test_notification_callback_forgets_the_oldest_notifications(notified_drone, mocker):
    drone, deliver = notified_drone
    mocker.patch("blueye.sdk.drone._NOTIFICATIONS_REMEMBERED", 2)
    callback = mocker.Mock()
    drone.add_notification_callback(callback)
    first, second, third = (
        _notification_tel(bp.NotificationType.NOTIFICATION_TYPE_WAYPOINT_REACHED, second=second)
        for second in range(3)
    )

    for msg in (first, second, third, third, first):
        deliver(msg)

    assert callback.call_count == 4


def test_notification_callback_filters_on_type_and_level(notified_drone, mocker):
    drone, deliver = notified_drone
    by_type = mocker.Mock()
    by_level = mocker.Mock()
    drone.add_notification_callback(
        by_type, types=[bp.NotificationType.NOTIFICATION_TYPE_WAYPOINT_IS_TOO_FAR_AWAY]
    )
    drone.add_notification_callback(
        by_level, levels=[bp.NotificationLevel.NOTIFICATION_LEVEL_ERROR]
    )
    info = _notification_tel(
        bp.NotificationType.NOTIFICATION_TYPE_MISSION_LOADED,
        level=bp.NotificationLevel.NOTIFICATION_LEVEL_INFO,
    )
    too_far = _notification_tel(
        bp.NotificationType.NOTIFICATION_TYPE_WAYPOINT_IS_TOO_FAR_AWAY,
        level=bp.NotificationLevel.NOTIFICATION_LEVEL_ERROR,
        second=1,
    )

    for msg in (info, too_far, too_far):
        deliver(msg)

    by_type.assert_called_once_with(too_far.notification, None)
    by_level.assert_called_once_with(too_far.notification, None)


@pytest.mark.filterwarnings("ignore:Unrecognized Notification")
def test_notification_callback_accepts_unknown_enum_values(notified_drone, mocker):
    drone, deliver = notified_drone
    unknown_type = max(member.value for member in bp.NotificationType) + 1
    unknown_level = max(member.value for member in bp.NotificationLevel) + 1
    everything = mocker.Mock()
    filtered = mocker.Mock()
    drone.add_notification_callback(everything)
    drone.add_notification_callback(filtered, types=[unknown_type], levels=[unknown_level])
    msg = _notification_tel(unknown_type, level=unknown_level)

    deliver(msg)

    everything.assert_called_once()
    filtered.assert_called_once()
    notification = filtered.call_args.args[0]
    assert notification.type_ == unknown_type
    assert notification.level == unknown_level


@pytest.mark.parametrize(
    "payload, expected",
    [
        (wrappers_pb2.FloatValue(value=2.5), 2.5),
        (wrappers_pb2.StringValue(value="Point A"), "Point A"),
        (empty_pb2.Empty(), None),
        (
            bp.LatLongPosition(latitude=63.0, longitude=10.0),
            bp.LatLongPosition(latitude=63.0, longitude=10.0),
        ),
    ],
)
def test_notification_callback_decodes_the_value(notified_drone, mocker, payload, expected):
    drone, deliver = notified_drone
    callback = mocker.Mock()
    drone.add_notification_callback(callback)

    deliver(
        _notification_tel(
            bp.NotificationType.NOTIFICATION_TYPE_WAYPOINT_REACHED, value=_any(payload)
        )
    )

    assert callback.call_args.args[1] == expected


def test_notification_callback_passes_none_for_an_unknown_value_type(notified_drone, mocker):
    drone, deliver = notified_drone
    callback = mocker.Mock()
    drone.add_notification_callback(callback)
    payload = _any(
        wrappers_pb2.FloatValue(value=1.0), "type.googleapis.com/blueye.protocol.NotInThisBuild"
    )

    deliver(
        _notification_tel(bp.NotificationType.NOTIFICATION_TYPE_WAYPOINT_REACHED, value=payload)
    )

    notification, value = callback.call_args.args
    assert value is None
    assert notification.value.type_url.endswith("NotInThisBuild")


def test_unknown_value_type_is_logged_without_a_value(mocker, fake_drone):
    mocked_logger = mocker.patch("blueye.sdk.drone.logger")
    payload = _any(
        wrappers_pb2.FloatValue(value=1.0), "type.googleapis.com/blueye.protocol.NotInThisBuild"
    )
    msg = _notification_tel(bp.NotificationType.NOTIFICATION_TYPE_DRONE_IS_STUCK, value=payload)

    Drone.notification_callback("NotificationTel", msg, fake_drone)

    mocked_logger.warning.assert_called_once()
    assert mocked_logger.warning.call_args.args[0].endswith("NOTIFICATION_TYPE_DRONE_IS_STUCK")


def test_remove_notification_callback(notified_drone, mocker):
    drone, _ = notified_drone
    drone.telemetry.add_msg_callback.return_value = "callback-id"

    callback_id = drone.add_notification_callback(mocker.Mock())
    drone.remove_notification_callback(callback_id)

    drone.telemetry.remove_msg_callback.assert_called_once_with("callback-id")
