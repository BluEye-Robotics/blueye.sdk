import blueye.protocol as bp
import pytest

import blueye.sdk
from blueye.sdk.guestport import MULTIBEAM_LIMITS, Multibeam

from .conftest import _seed_telemetry

ID = bp.GuestPortDeviceID
Mode = bp.MultibeamFrequencyMode
Beams = bp.MultibeamConfig.MaximumNumberOfBeams
PingRate = bp.MultibeamConfig.PingRate

M750D = ID.GUEST_PORT_DEVICE_ID_BLUEPRINT_SUBSEA_OCULUS_M750D
M370S = ID.GUEST_PORT_DEVICE_ID_BLUEPRINT_SUBSEA_OCULUS_M370S
C550D = ID.GUEST_PORT_DEVICE_ID_BLUEPRINT_SUBSEA_OCULUS_C550D
GEMINI_720IK = ID.GUEST_PORT_DEVICE_ID_TRITECH_GEMINI_720IK
GEMINI_MICRON = ID.GUEST_PORT_DEVICE_ID_TRITECH_GEMINI_MICRON


def _discover(drone, device_id=M750D) -> Multibeam:
    device = bp.GuestPortDevice({"device_id": device_id, "name": "Sonar"})
    port = bp.GuestPortConnectorInfo(
        guest_port_number=bp.GuestPortNumber.GUEST_PORT_NUMBER_PORT_2,
        device_list=bp.GuestPortDeviceList(devices=[device]),
    )
    drone._create_peripherals_from_drone_info(bp.GuestPortInfo(gp2=port))
    return drone.multibeam


def _seed(drone, msg):
    _seed_telemetry(drone._telemetry_watcher._state, msg)


def _sent(drone, method):
    (config,) = getattr(drone._ctrl_client, method).call_args.args
    return config


def test_the_eight_sonars_are_mapped():
    assert {device_id.name for device_id in MULTIBEAM_LIMITS} == {
        "GUEST_PORT_DEVICE_ID_BLUEPRINT_SUBSEA_OCULUS_M750D",
        "GUEST_PORT_DEVICE_ID_BLUEPRINT_SUBSEA_OCULUS_M1200D",
        "GUEST_PORT_DEVICE_ID_BLUEPRINT_SUBSEA_OCULUS_M3000D",
        "GUEST_PORT_DEVICE_ID_BLUEPRINT_SUBSEA_OCULUS_C550D",
        "GUEST_PORT_DEVICE_ID_BLUEPRINT_SUBSEA_OCULUS_M370S",
        "GUEST_PORT_DEVICE_ID_TRITECH_GEMINI_720IM",
        "GUEST_PORT_DEVICE_ID_TRITECH_GEMINI_720IK",
        "GUEST_PORT_DEVICE_ID_TRITECH_GEMINI_MICRON",
    }


@pytest.mark.parametrize("device_id", list(MULTIBEAM_LIMITS), ids=lambda d: d.name)
def test_limits_are_consistent(device_id):
    limits = MULTIBEAM_LIMITS[device_id]
    for shortest, longest in (limits.low_frequency_range, limits.high_frequency_range):
        assert 0 < shortest < longest
    assert list(limits.beams) == sorted(limits.beams) and limits.beams
    if not limits.dual_frequency:
        assert limits.high_frequency_range == limits.low_frequency_range
    else:
        # High frequency never reaches further than low frequency
        assert limits.high_frequency_range[1] <= limits.low_frequency_range[1]


def test_disconnect_forgets_the_multibeam(mocked_drone):
    assert _discover(mocked_drone) is not None
    mocked_drone.disconnect()
    assert mocked_drone.multibeam is None


class TestActivate:
    def test_without_a_config_starts_with_the_default(self, mocked_drone):
        multibeam = _discover(mocked_drone)

        multibeam.activate()

        config = _sent(mocked_drone, "activate_multibeam")
        assert config == multibeam.get_default_config()
        assert config.frequency_mode == Mode.MULTIBEAM_FREQUENCY_MODE_LOW_FREQUENCY
        assert config.ping_rate == PingRate.PING_RATE_NORMAL
        assert config.range_ == 3.0
        assert config.gamma_correction == 0.5
        assert config.maximum_number_of_beams == Beams.MAXIMUM_NUMBER_OF_BEAMS_MAX_512
        assert config.bandwidth_limit == 10
        assert config.device_id == M750D

    def test_without_a_config_keeps_the_reported_one(self, mocked_drone):
        multibeam = _discover(mocked_drone)
        reported = multibeam.get_default_config()
        reported.range_ = 25
        reported.gain = 0.4
        _seed(mocked_drone, bp.MultibeamConfigTel(config=reported))

        multibeam.activate()

        assert _sent(mocked_drone, "activate_multibeam") == reported

    def test_a_given_config_is_held_to_the_limits(self, mocked_drone):
        multibeam = _discover(mocked_drone, GEMINI_MICRON)
        config = bp.MultibeamConfig(
            frequency_mode=Mode.MULTIBEAM_FREQUENCY_MODE_HIGH_FREQUENCY,
            range_=0.2,
            gain=3,
            gain_boost=True,
            maximum_number_of_beams=Beams.MAXIMUM_NUMBER_OF_BEAMS_MAX_1024,
        )

        multibeam.activate(config)

        sent = _sent(mocked_drone, "activate_multibeam")
        assert sent.frequency_mode == Mode.MULTIBEAM_FREQUENCY_MODE_LOW_FREQUENCY
        assert sent.range_ == 1.0
        assert sent.gain == 1.0
        assert sent.gain_boost is False
        assert sent.maximum_number_of_beams == Beams.MAXIMUM_NUMBER_OF_BEAMS_MAX_128
        assert sent.ping_rate == PingRate.PING_RATE_NORMAL
        assert sent.device_id == GEMINI_MICRON
        # The caller's message is left as it was
        assert config.range_ == 0.2 and config.gain == 3

    @pytest.mark.parametrize("enabled", [True, False, None])
    def test_the_config_is_also_sent_as_a_change(self, mocked_drone, enabled):
        """A running sonar ignores the config of an activation, whatever the last report said"""
        multibeam = _discover(mocked_drone)
        if enabled is not None:
            _seed(mocked_drone, bp.MultibeamDiscoveryTel(discovery={"enabled": enabled}))
        config = multibeam.get_default_config()
        config.range_ = 30

        multibeam.activate(config)

        assert _sent(mocked_drone, "activate_multibeam").range_ == 30
        assert _sent(mocked_drone, "set_multibeam_config").range_ == 30

    def test_deactivate(self, mocked_drone):
        _discover(mocked_drone).deactivate()
        mocked_drone._ctrl_client.deactivate_multibeam.assert_called_once_with()


class TestSetConfig:
    def test_only_the_given_fields_change(self, mocked_drone):
        multibeam = _discover(mocked_drone)
        reported = multibeam.get_default_config()
        reported.range_ = 25
        reported.gain_assist = True
        _seed(mocked_drone, bp.MultibeamConfigTel(config=reported))

        returned = multibeam.set_config(gain=0.3)

        sent = _sent(mocked_drone, "set_multibeam_config")
        assert returned == sent
        assert sent.gain == 0.3
        assert sent.range_ == 25
        assert sent.gain_assist is True

    def test_range_is_accepted_without_the_underscore(self, mocked_drone):
        multibeam = _discover(mocked_drone)
        assert multibeam.set_config(range=12).range_ == 12
        with pytest.raises(TypeError, match="either range or range_"):
            multibeam.set_config(range=12, range_=13)

    @pytest.mark.parametrize(
        "device_id, mode, asked, sent",
        [
            (M750D, Mode.MULTIBEAM_FREQUENCY_MODE_LOW_FREQUENCY, 500, 120),
            (M750D, Mode.MULTIBEAM_FREQUENCY_MODE_HIGH_FREQUENCY, 500, 40),
            (M750D, Mode.MULTIBEAM_FREQUENCY_MODE_AUTO, 500, 120),
            (M750D, Mode.MULTIBEAM_FREQUENCY_MODE_LOW_FREQUENCY, 0, 0.1),
            (C550D, Mode.MULTIBEAM_FREQUENCY_MODE_HIGH_FREQUENCY, 500, 30),
            (M370S, Mode.MULTIBEAM_FREQUENCY_MODE_HIGH_FREQUENCY, 500, 200),
            (GEMINI_720IK, Mode.MULTIBEAM_FREQUENCY_MODE_LOW_FREQUENCY, -1, 0.1),
        ],
    )
    def test_range_follows_the_model_and_the_frequency(
        self, mocked_drone, device_id, mode, asked, sent
    ):
        multibeam = _discover(mocked_drone, device_id)
        assert multibeam.set_config(frequency_mode=mode, range_=asked).range_ == sent

    def test_switching_to_high_frequency_shortens_a_long_range(self, mocked_drone):
        multibeam = _discover(mocked_drone)
        reported = multibeam.get_default_config()
        reported.range_ = 100
        _seed(mocked_drone, bp.MultibeamConfigTel(config=reported))

        config = multibeam.set_config(frequency_mode=Mode.MULTIBEAM_FREQUENCY_MODE_HIGH_FREQUENCY)

        assert config.range_ == 40

    def test_high_frequency_on_a_single_frequency_sonar_becomes_low(self, mocked_drone):
        multibeam = _discover(mocked_drone, M370S)
        config = multibeam.set_config(frequency_mode=Mode.MULTIBEAM_FREQUENCY_MODE_HIGH_FREQUENCY)
        assert config.frequency_mode == Mode.MULTIBEAM_FREQUENCY_MODE_LOW_FREQUENCY

    @pytest.mark.parametrize(
        "device_id, asked, sent",
        [
            (M750D, Beams.MAXIMUM_NUMBER_OF_BEAMS_MAX_128, Beams.MAXIMUM_NUMBER_OF_BEAMS_MAX_256),
            (M750D, Beams.MAXIMUM_NUMBER_OF_BEAMS_MAX_1024, Beams.MAXIMUM_NUMBER_OF_BEAMS_MAX_512),
            (M750D, Beams.MAXIMUM_NUMBER_OF_BEAMS_MAX_256, Beams.MAXIMUM_NUMBER_OF_BEAMS_MAX_256),
            (
                M750D,
                Beams.MAXIMUM_NUMBER_OF_BEAMS_UNSPECIFIED,
                Beams.MAXIMUM_NUMBER_OF_BEAMS_MAX_512,
            ),
            (
                GEMINI_720IK,
                Beams.MAXIMUM_NUMBER_OF_BEAMS_MAX_128,
                Beams.MAXIMUM_NUMBER_OF_BEAMS_MAX_512,
            ),
        ],
    )
    def test_beam_count_follows_the_model(self, mocked_drone, device_id, asked, sent):
        multibeam = _discover(mocked_drone, device_id)
        assert multibeam.set_config(maximum_number_of_beams=asked).maximum_number_of_beams == sent

    def test_gain_gamma_salinity_and_bandwidth_are_held_to_their_ranges(self, mocked_drone):
        multibeam = _discover(mocked_drone)
        config = multibeam.set_config(
            gain=-1, gamma_correction=7, salinity=-3, bandwidth_limit=1000
        )
        assert (config.gain, config.gamma_correction, config.salinity) == (0, 1, 0)
        assert config.bandwidth_limit == 255

    def test_gain_boost_is_kept_on_an_oculus(self, mocked_drone):
        assert _discover(mocked_drone).set_config(gain_boost=True).gain_boost is True

    def test_unknown_field_is_refused(self, mocked_drone):
        multibeam = _discover(mocked_drone)
        with pytest.raises(TypeError, match="device_id, rnge"):
            multibeam.set_config(rnge=3, device_id=M370S)
        mocked_drone._ctrl_client.set_multibeam_config.assert_not_called()

    @pytest.mark.parametrize("field", ["range_", "gain", "gamma_correction", "salinity"])
    def test_nan_is_refused(self, mocked_drone, field):
        multibeam = _discover(mocked_drone)
        with pytest.raises(ValueError, match="NaN"):
            multibeam.set_config(**{field: float("nan")})
        mocked_drone._ctrl_client.set_multibeam_config.assert_not_called()

    def test_a_second_change_builds_on_the_first_before_the_drone_reports_it(self, mocked_drone):
        multibeam = _discover(mocked_drone)
        stale = multibeam.get_default_config()
        _seed(mocked_drone, bp.MultibeamConfigTel(config=stale))

        multibeam.set_config(range_=20)
        config = multibeam.set_config(gain=0.5)

        assert (config.range_, config.gain) == (20, 0.5)

    def test_changing_the_returned_config_does_not_change_the_next_command(self, mocked_drone):
        multibeam = _discover(mocked_drone)
        returned = multibeam.set_config(range_=20)
        returned.range_ = 99

        assert multibeam.set_config(gain=0.5).range_ == 20

    def test_the_report_counts_again_after_two_seconds(self, mocked_drone, mocker):
        clock = mocker.patch("blueye.sdk.guestport.time.monotonic", return_value=100.0)
        multibeam = _discover(mocked_drone)
        multibeam.set_config(range_=20)
        # Another client has changed the range since
        reported = multibeam.get_default_config()
        reported.range_ = 8
        _seed(mocked_drone, bp.MultibeamConfigTel(config=reported))

        clock.return_value = 102.5
        config = multibeam.set_config(gain=0.5)

        assert (config.range_, config.gain) == (8, 0.5)

    def test_without_a_report_the_last_sent_config_is_kept(self, mocked_drone, mocker):
        clock = mocker.patch("blueye.sdk.guestport.time.monotonic", return_value=100.0)
        multibeam = _discover(mocked_drone)
        multibeam.set_config(range_=20)

        clock.return_value = 200.0
        assert multibeam.set_config(gain=0.5).range_ == 20


class TestState:
    def test_everything_is_none_before_the_drone_reports(self, mocked_drone):
        multibeam = _discover(mocked_drone)
        assert multibeam.get_config() is None
        assert multibeam.get_discovery() is None
        assert multibeam.is_enabled() is None
        assert multibeam.is_recording() is None

    def test_config_and_discovery(self, mocked_drone):
        multibeam = _discover(mocked_drone)
        _seed(mocked_drone, bp.MultibeamConfigTel(config={"range_": 7}))
        _seed(
            mocked_drone,
            bp.MultibeamDiscoveryTel(
                discovery={
                    "enabled": True,
                    "serial_number": "1234",
                    "error_flags": {"device_overheating": True},
                }
            ),
        )

        assert multibeam.get_config().range_ == 7
        assert multibeam.is_enabled() is True
        assert multibeam.get_discovery().serial_number == "1234"
        assert multibeam.get_discovery().error_flags.device_overheating is True

    @pytest.mark.parametrize("recording", [True, False])
    def test_is_recording(self, mocked_drone, recording):
        multibeam = _discover(mocked_drone)
        _seed(
            mocked_drone,
            bp.RecordStateTel(record_state={"multibeam_is_recording": recording}),
        )
        assert multibeam.is_recording() is recording


class TestCtrlClient:
    @pytest.fixture
    def ctrl_client(self):
        client = blueye.sdk.connection.CtrlClient.__new__(blueye.sdk.connection.CtrlClient)
        import queue

        client._messages_to_send = queue.Queue()
        return client

    def test_activate(self, ctrl_client):
        ctrl_client.activate_multibeam(bp.MultibeamConfig(range_=4))
        msg = ctrl_client._messages_to_send.get_nowait()
        assert isinstance(msg, bp.ActivateMultibeamCtrl)
        assert msg.config.range_ == 4

    def test_deactivate(self, ctrl_client):
        ctrl_client.deactivate_multibeam()
        assert isinstance(ctrl_client._messages_to_send.get_nowait(), bp.DeactivateMultibeamCtrl)

    def test_set_config(self, ctrl_client):
        ctrl_client.set_multibeam_config(bp.MultibeamConfig(gain=0.5))
        msg = ctrl_client._messages_to_send.get_nowait()
        assert isinstance(msg, bp.SetMultibeamConfigCtrl)
        assert msg.config.gain == 0.5


PALETTE = bytes(range(256)) * 3


class TestColorFilter:
    @pytest.fixture
    def multibeam(self, mocked_drone):
        mocked_drone.software_version_short = "5.2.0"
        return _discover(mocked_drone)

    def test_get(self, multibeam):
        client = multibeam.parent_drone._req_rep_client
        client.get_multibeam_color_filter.return_value = bp.MultibeamColorFilter(rgb=PALETTE)
        assert multibeam.get_color_filter() == PALETTE

    def test_get_is_none_while_the_image_is_greyscale(self, multibeam):
        client = multibeam.parent_drone._req_rep_client
        client.get_multibeam_color_filter.return_value = bp.MultibeamColorFilter()
        assert multibeam.get_color_filter() is None

    def test_set(self, multibeam):
        multibeam.set_color_filter(bytearray(PALETTE))
        client = multibeam.parent_drone._req_rep_client
        client.set_multibeam_color_filter.assert_called_once_with(PALETTE)

    @pytest.mark.parametrize("length", [0, 3, 767, 769])
    def test_set_refuses_a_palette_of_the_wrong_length(self, multibeam, length):
        with pytest.raises(ValueError, match="768 bytes"):
            multibeam.set_color_filter(bytes(length))
        multibeam.parent_drone._req_rep_client.set_multibeam_color_filter.assert_not_called()

    @pytest.mark.parametrize("mocked_drone", ["5.1.9"], indirect=True)
    def test_needs_blunux_5_2(self, mocked_drone):
        multibeam = _discover(mocked_drone)
        with pytest.raises(RuntimeError, match="5.2 or higher"):
            multibeam.get_color_filter()
        with pytest.raises(RuntimeError, match="5.2 or higher"):
            multibeam.set_color_filter(PALETTE)
        mocked_drone._req_rep_client.set_multibeam_color_filter.assert_not_called()


class TestColorFilterRequests:
    @pytest.fixture
    def client(self, mocker):
        client = blueye.sdk.connection.ReqRepClient.__new__(blueye.sdk.connection.ReqRepClient)
        client.send = mocker.patch.object(client, "_send_request_get_response")
        return client

    def test_get(self, client):
        client.send.return_value = bp.GetMultibeamColorFilterRep(color_filter={"rgb": PALETTE})
        assert client.get_multibeam_color_filter().rgb == PALETTE
        request, reply_type, _ = client.send.call_args.args
        assert isinstance(request, bp.GetMultibeamColorFilterReq)
        assert reply_type is bp.GetMultibeamColorFilterRep

    def test_set(self, client):
        client.set_multibeam_color_filter(PALETTE)
        request, reply_type, _ = client.send.call_args.args
        assert isinstance(request, bp.SetMultibeamColorFilterReq)
        assert request.color_filter.rgb == PALETTE
        assert reply_type is bp.SetMultibeamColorFilterRep
