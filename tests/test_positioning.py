import queue

import blueye.protocol as bp
import pytest

from blueye.sdk.connection import CtrlClient, ReqRepClient
from blueye.sdk.positioning import Positioning

COMPASS = bp.HeadingSource.HEADING_SOURCE_DRONE_COMPASS
MANUAL_HEADING = bp.HeadingSource.HEADING_SOURCE_MANUAL_INPUT
PILOT = bp.ResetCoordinateSource.RESET_COORDINATE_SOURCE_DEVICE_GPS
MANUAL = bp.ResetCoordinateSource.RESET_COORDINATE_SOURCE_MANUAL
GNSS = bp.ResetCoordinateSource.RESET_COORDINATE_SOURCE_BLUEYE_GNSS
GYRO = bp.HeadingMode.HEADING_MODE_GYRO_ONLY
MAGNETIC = bp.HeadingMode.HEADING_MODE_MAGNETIC_COMPASS


def _seed(drone, msg):
    drone._telemetry_watcher._state[type(msg)] = type(msg).serialize(msg)


def _reset_settings(drone) -> bp.ResetPositionSettings:
    drone._ctrl_client.reset_position.assert_called_once()
    return drone._ctrl_client.reset_position.call_args.args[0]


def test_drone_has_a_positioning_namespace(mocked_drone):
    assert isinstance(mocked_drone.positioning, Positioning)


class TestGetters:
    def test_everything_is_none_before_the_drone_reports(self, mocked_drone):
        assert mocked_drone.positioning.get_position() is None
        assert mocked_drone.positioning.get_gnss_status() is None
        assert mocked_drone.positioning.get_magnetic_declination() is None
        assert mocked_drone.positioning.get_forward_distance() is None

    def test_get_position_returns_the_estimate(self, mocked_drone):
        estimate = bp.PositionEstimate(
            northing=1.5,
            easting=-2.5,
            odometer=12.0,
            is_valid=True,
            global_position=bp.LatLongPosition(latitude=63.44, longitude=10.41),
            navigation_sensors=[
                bp.NavigationSensorStatus(
                    sensor_id=bp.NavigationSensorID.NAVIGATION_SENSOR_ID_WATERLINKED_DVL_A50,
                    is_valid=True,
                )
            ],
        )
        _seed(mocked_drone, bp.PositionEstimateTel(position_estimate=estimate))
        position = mocked_drone.positioning.get_position()
        assert position == estimate
        assert position.global_position.latitude == 63.44
        assert position.navigation_sensors[0].is_valid

    def test_get_position_returns_an_invalid_estimate_as_it_is(self, mocked_drone):
        _seed(mocked_drone, bp.PositionEstimateTel(position_estimate={"odometer": 3.0}))
        position = mocked_drone.positioning.get_position()
        assert position.is_valid is False
        assert position.odometer == 3.0

    def test_get_gnss_status(self, mocked_drone):
        status = bp.GnssStatus(receiver_connected=True, is_valid=True, satellites_used=9)
        _seed(mocked_drone, bp.GnssStatusTel(gnss_status=status))
        assert mocked_drone.positioning.get_gnss_status() == status

    def test_get_magnetic_declination(self, mocked_drone):
        declination = bp.MagneticDeclination(
            location_source=bp.LocationSource.LOCATION_SOURCE_DRONE, declination=4.5
        )
        _seed(mocked_drone, bp.MagneticDeclinationTel(magnetic_declination=declination))
        assert mocked_drone.positioning.get_magnetic_declination().declination == 4.5

    def test_get_forward_distance(self, mocked_drone):
        _seed(
            mocked_drone,
            bp.ForwardDistanceTel(forward_distance={"value": 2.5, "is_valid": True}),
        )
        assert mocked_drone.positioning.get_forward_distance() == 2.5

    def test_get_forward_distance_is_none_while_not_valid(self, mocked_drone):
        _seed(
            mocked_drone,
            bp.ForwardDistanceTel(forward_distance={"value": 2.5, "is_valid": False}),
        )
        assert mocked_drone.positioning.get_forward_distance() is None


class TestResetPosition:
    def test_defaults_to_the_compass_and_the_pilot_position(self, mocked_drone):
        mocked_drone.positioning.reset_position()
        settings = _reset_settings(mocked_drone)
        assert settings.heading_source_during_reset == COMPASS
        assert settings.reset_coordinate_source == PILOT
        assert "reset_coordinate" not in settings
        assert settings.heading_mode == bp.HeadingMode.HEADING_MODE_UNSPECIFIED

    def test_a_coordinate_alone_is_a_manual_reset(self, mocked_drone):
        mocked_drone.positioning.reset_position(coordinate=(63.44, 10.41))
        settings = _reset_settings(mocked_drone)
        assert settings.reset_coordinate_source == MANUAL
        assert settings.reset_coordinate.latitude == 63.44
        assert settings.reset_coordinate.longitude == 10.41

    def test_manual_heading(self, mocked_drone):
        mocked_drone.positioning.reset_position(MANUAL_HEADING, 270)
        settings = _reset_settings(mocked_drone)
        assert settings.heading_source_during_reset == MANUAL_HEADING
        assert settings.manual_heading == 270

    def test_blueye_gnss_as_the_coordinate_source(self, mocked_drone):
        mocked_drone.positioning.reset_position(coordinate_source=GNSS)
        assert _reset_settings(mocked_drone).reset_coordinate_source == GNSS

    @pytest.mark.parametrize("mocked_drone", ["4.3.15"], indirect=True)
    def test_heading_mode_is_sent_along(self, mocked_drone):
        mocked_drone.positioning.reset_position(heading_mode=MAGNETIC)
        assert _reset_settings(mocked_drone).heading_mode == MAGNETIC

    def test_heading_mode_requires_blunux_4_3(self, mocked_drone):
        assert mocked_drone.software_version_short == "4.2.6"
        with pytest.raises(RuntimeError, match="4.3"):
            mocked_drone.positioning.reset_position(heading_mode=GYRO)
        mocked_drone._ctrl_client.reset_position.assert_not_called()

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"heading_source": MANUAL_HEADING},
            {"heading_source": MANUAL_HEADING, "manual_heading": 361},
            {"heading_source": MANUAL_HEADING, "manual_heading": -1},
            {"heading_source": MANUAL_HEADING, "manual_heading": float("nan")},
            {"heading_source": bp.HeadingSource.HEADING_SOURCE_UNSPECIFIED},
            {"manual_heading": 90},
            {"coordinate_source": MANUAL},
            {"coordinate_source": PILOT, "coordinate": (63.44, 10.41)},
            {"coordinate_source": GNSS, "coordinate": (63.44, 10.41)},
            {"coordinate": (91, 10.41)},
            {"coordinate": (63.44, 181)},
            {"coordinate": (float("nan"), 10.41)},
            {"heading_mode": bp.HeadingMode.HEADING_MODE_UNSPECIFIED},
        ],
    )
    def test_arguments_that_do_not_fit_are_refused(self, mocked_drone, kwargs):
        with pytest.raises(ValueError):
            mocked_drone.positioning.reset_position(**kwargs)
        mocked_drone._ctrl_client.reset_position.assert_not_called()


class TestCommands:
    def test_reset_odometer(self, mocked_drone):
        mocked_drone.positioning.reset_odometer()
        mocked_drone._ctrl_client.reset_odometer.assert_called_once_with()

    def test_calibrate_dvl_gyro(self, mocked_drone):
        mocked_drone.positioning.calibrate_dvl_gyro()
        mocked_drone._ctrl_client.calibrate_dvl_gyro.assert_called_once_with()

    @pytest.mark.parametrize("mocked_drone", ["4.3.15"], indirect=True)
    @pytest.mark.parametrize("mode", [GYRO, MAGNETIC])
    def test_set_heading_mode(self, mocked_drone, mode):
        mocked_drone.positioning.set_heading_mode(mode)
        mocked_drone._req_rep_client.set_heading_mode.assert_called_once_with(mode)

    def test_set_heading_mode_requires_blunux_4_3(self, mocked_drone):
        with pytest.raises(RuntimeError, match="4.3"):
            mocked_drone.positioning.set_heading_mode(GYRO)
        mocked_drone._req_rep_client.set_heading_mode.assert_not_called()

    def test_set_heading_mode_refuses_unspecified(self, mocked_drone_x7):
        with pytest.raises(ValueError):
            mocked_drone_x7.positioning.set_heading_mode(bp.HeadingMode.HEADING_MODE_UNSPECIFIED)

    @pytest.mark.parametrize(
        "direction",
        [
            bp.PingerConfiguration.MountingDirection.MOUNTING_DIRECTION_FORWARDS,
            bp.PingerConfiguration.MountingDirection.MOUNTING_DIRECTION_DOWNWARDS,
        ],
    )
    def test_set_pinger_direction(self, mocked_drone, direction):
        mocked_drone.positioning.set_pinger_direction(direction)
        mocked_drone._ctrl_client.set_pinger_direction.assert_called_once_with(direction)

    def test_set_pinger_direction_refuses_unspecified(self, mocked_drone):
        with pytest.raises(ValueError):
            mocked_drone.positioning.set_pinger_direction(
                bp.PingerConfiguration.MountingDirection.MOUNTING_DIRECTION_UNSPECIFIED
            )
        mocked_drone._ctrl_client.set_pinger_direction.assert_not_called()

    def test_commands_need_a_connection(self, mocked_drone_not_connected):
        with pytest.raises(ConnectionError):
            mocked_drone_not_connected.positioning.reset_odometer()


class TestClients:
    @pytest.fixture
    def ctrl_client(self, mocker):
        return CtrlClient(mocker.MagicMock(_ip="192.168.1.101"))

    def test_reset_position_queues_the_settings(self, ctrl_client):
        settings = bp.ResetPositionSettings(reset_coordinate_source=GNSS, heading_mode=GYRO)
        ctrl_client.reset_position(settings)
        msg = ctrl_client._messages_to_send.get_nowait()
        assert isinstance(msg, bp.ResetPositionCtrl)
        assert msg.settings == settings

    def test_reset_odometer_queues_message(self, ctrl_client):
        ctrl_client.reset_odometer()
        assert isinstance(ctrl_client._messages_to_send.get_nowait(), bp.ResetOdometerCtrl)

    def test_calibrate_dvl_gyro_queues_message(self, ctrl_client):
        ctrl_client.calibrate_dvl_gyro()
        assert isinstance(ctrl_client._messages_to_send.get_nowait(), bp.CalibrateDvlGyroCtrl)

    def test_set_pinger_direction_queues_message(self, ctrl_client):
        forwards = bp.PingerConfiguration.MountingDirection.MOUNTING_DIRECTION_FORWARDS
        ctrl_client.set_pinger_direction(forwards)
        msg = ctrl_client._messages_to_send.get_nowait()
        assert isinstance(msg, bp.PingerConfigurationCtrl)
        assert msg.configuration.mounting_direction == forwards

    def test_set_heading_mode_sends_the_request(self, mocker):
        client = ReqRepClient(mocker.MagicMock(_ip="192.168.1.101"))
        with pytest.raises(bp.exceptions.ResponseTimeout):
            client.set_heading_mode(MAGNETIC, timeout=0.01)
        request, expected_response, _ = client._requests_to_send.get_nowait()
        assert request == bp.SetHeadingModeReq(heading_mode=MAGNETIC)
        assert expected_response is bp.SetHeadingModeRep
        with pytest.raises(queue.Empty):
            client._requests_to_send.get_nowait()
