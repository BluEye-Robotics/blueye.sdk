import blueye.protocol as bp
import pytest

from blueye.sdk.guestport import Dvl, device_to_peripheral

A50 = bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_WATERLINKED_DVL_A50
DVL_DEVICE_IDS = [
    A50,
    bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_WATERLINKED_DVL_A50_600,
    bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_WATERLINKED_DVL_A100,
    bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_NORTEK_NUCLEUS_1000,
    bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_CERULEAN_TRACKER_650,
]
GYRO = bp.HeadingMode.HEADING_MODE_GYRO_ONLY


def _dvl(drone, device_id=A50) -> Dvl:
    return device_to_peripheral(
        drone,
        bp.GuestPortNumber.GUEST_PORT_NUMBER_PORT_2,
        bp.GuestPortDevice(device_id=device_id),
    )


def _seed(drone, msg):
    drone._telemetry_watcher._state[type(msg)] = type(msg).serialize(msg)


def test_the_dvl_is_attached_to_the_drone(mocked_drone_x7):
    assert isinstance(mocked_drone_x7.dvl, Dvl)
    assert mocked_drone_x7.dvl.port_number == bp.GuestPortNumber.GUEST_PORT_NUMBER_PORT_2
    assert mocked_drone_x7.dvl in mocked_drone_x7.peripherals


def test_a_drone_without_a_dvl_has_none(mocked_drone):
    assert mocked_drone.dvl is None


def test_the_dvl_is_gone_after_disconnect(mocked_drone_x7):
    mocked_drone_x7.disconnect()
    assert mocked_drone_x7.dvl is None


class TestVelocity:
    def test_none_before_the_drone_reports(self, mocked_drone_x7):
        assert mocked_drone_x7.dvl.get_velocity() is None
        assert mocked_drone_x7.dvl.is_water_tracking() is None

    def test_get_velocity_returns_the_measurement(self, mocked_drone_x7):
        measurement = bp.DvlVelocity(
            sensor_id=bp.NavigationSensorID.NAVIGATION_SENSOR_ID_WATERLINKED_DVL_A50,
            fom=0.015,
            velocity=bp.Vector3(x=0.5, y=-0.1, z=0.02),
            transducers=[bp.DvlTransducer(id=i, distance=5.0, beam_valid=True) for i in range(4)],
        )
        _seed(mocked_drone_x7, bp.DvlVelocityTel(dvl_velocity=measurement))
        velocity = mocked_drone_x7.dvl.get_velocity()
        assert velocity == measurement
        assert velocity.velocity.x == 0.5
        assert len(velocity.transducers) == 4

    @pytest.mark.parametrize("tracking", [True, False])
    def test_is_water_tracking(self, mocked_drone_x7, tracking):
        _seed(mocked_drone_x7, bp.DvlVelocityTel(dvl_velocity={"is_water_tracking": tracking}))
        assert mocked_drone_x7.dvl.is_water_tracking() is tracking


class TestVelocityRate:
    def test_sets_the_publish_frequency_of_the_velocity_message(self, mocked_drone_x7):
        client = mocked_drone_x7._req_rep_client
        client.set_telemetry_msg_publish_frequency.return_value = bp.SetPubFrequencyRep(
            success=True
        )
        mocked_drone_x7.dvl.set_velocity_rate(5)
        client.set_telemetry_msg_publish_frequency.assert_called_once_with(bp.DvlVelocityTel, 5)

    @pytest.mark.parametrize("frequency", [0, -1, 101])
    def test_refuses_a_frequency_outside_the_range(self, mocked_drone_x7, frequency):
        with pytest.raises(ValueError):
            mocked_drone_x7.dvl.set_velocity_rate(frequency)
        client = mocked_drone_x7._req_rep_client
        client.set_telemetry_msg_publish_frequency.assert_not_called()

    def test_raises_when_the_drone_refuses(self, mocked_drone_x7):
        client = mocked_drone_x7._req_rep_client
        client.set_telemetry_msg_publish_frequency.return_value = bp.SetPubFrequencyRep(
            success=False
        )
        with pytest.raises(RuntimeError, match="DvlVelocityTel"):
            mocked_drone_x7.dvl.set_velocity_rate(5)


class TestCommands:
    @pytest.mark.parametrize("device_id", DVL_DEVICE_IDS[:3])
    def test_calibrate_gyro_on_a_water_linked_dvl(self, mocked_drone, device_id):
        _dvl(mocked_drone, device_id).calibrate_gyro()
        mocked_drone._ctrl_client.calibrate_dvl_gyro.assert_called_once_with()

    @pytest.mark.parametrize("device_id", DVL_DEVICE_IDS[3:])
    def test_calibrate_gyro_is_refused_on_the_other_dvls(self, mocked_drone, device_id):
        with pytest.raises(RuntimeError, match="Water Linked"):
            _dvl(mocked_drone, device_id).calibrate_gyro()
        mocked_drone._ctrl_client.calibrate_dvl_gyro.assert_not_called()

    def test_set_heading_mode(self, mocked_drone_x7):
        mocked_drone_x7.dvl.set_heading_mode(GYRO)
        mocked_drone_x7._req_rep_client.set_heading_mode.assert_called_once_with(GYRO)

    def test_set_heading_mode_requires_blunux_4_3(self, mocked_drone):
        with pytest.raises(RuntimeError, match="4.3"):
            _dvl(mocked_drone).set_heading_mode(GYRO)

    def test_set_heading_mode_refuses_unspecified(self, mocked_drone_x7):
        with pytest.raises(ValueError):
            mocked_drone_x7.dvl.set_heading_mode(bp.HeadingMode.HEADING_MODE_UNSPECIFIED)
