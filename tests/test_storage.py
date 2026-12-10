"""drone.storage, and the storage location of recordings and pictures (#252)."""

import blueye.protocol as bp
import pytest

from blueye.sdk.connection import CtrlClient
from blueye.sdk.storage import MINIMUM_FREE_REMOVABLE_SPACE

INTERNAL = bp.StorageLocation.STORAGE_LOCATION_INTERNAL
REMOVABLE = bp.StorageLocation.STORAGE_LOCATION_REMOVABLE
UNSPECIFIED = bp.StorageLocation.STORAGE_LOCATION_UNSPECIFIED
Status = bp.RemovableStorageDevice.Status


def _seed(drone, message):
    drone._telemetry_watcher._state[type(message)] = type(message).serialize(message)


def _seed_drive(drone, status=Status.STATUS_READY, free=10 * MINIMUM_FREE_REMOVABLE_SPACE):
    """A USB drive as the drone reports it, with its space in VideoStorageSpaceTel."""
    _seed(
        drone,
        bp.RemovableStorageTel(
            storage_device={"vendor_name": "SanDisk", "model_name": "Extreme", "status": status}
        ),
    )
    _seed(
        drone,
        bp.VideoStorageSpaceTel(
            storage_space={"total_space": 64_000_000_000, "free_space": 32_000_000_000},
            removable_space={"total_space": 128_000_000_000, "free_space": free},
        ),
    )


def _seed_record_state(drone, **record_state):
    _seed(drone, bp.RecordStateTel(record_state=record_state))


@pytest.fixture
def drone(mocked_drone):
    """A connected drone on Blunux 4.6, the first version with removable storage."""
    mocked_drone.software_version_short = "4.6.0"
    return mocked_drone


class TestSpace:
    def test_video_space_is_the_internal_partition(self, drone):
        _seed_drive(drone)
        space = drone.storage.get_video_space()
        assert (space.total_space, space.free_space) == (64_000_000_000, 32_000_000_000)

    def test_video_space_of_the_removable_location(self, drone):
        _seed_drive(drone, free=1234)
        assert drone.storage.get_video_space(REMOVABLE).free_space == 1234

    def test_removable_space_is_none_when_the_drone_leaves_it_out(self, drone):
        _seed(drone, bp.VideoStorageSpaceTel(storage_space={"total_space": 10, "free_space": 5}))
        assert drone.storage.get_video_space(REMOVABLE) is None
        assert drone.storage.get_video_space(INTERNAL).free_space == 5

    def test_video_space_is_none_before_the_drone_reports_it(self, drone):
        assert drone.storage.get_video_space() is None
        assert drone.storage.get_video_space(REMOVABLE) is None

    def test_video_space_refuses_the_unspecified_location(self, drone):
        with pytest.raises(ValueError, match="internal or the removable"):
            drone.storage.get_video_space(UNSPECIFIED)

    def test_data_space(self, drone):
        assert drone.storage.get_data_space() is None
        _seed(drone, bp.DataStorageSpaceTel(storage_space={"total_space": 12, "free_space": 7}))
        assert drone.storage.get_data_space().free_space == 7

    def test_removable_device(self, drone):
        assert drone.storage.get_removable_device() is None
        _seed_drive(drone, status=Status.STATUS_UNPLUGGED)
        device = drone.storage.get_removable_device()
        assert device.status == Status.STATUS_UNPLUGGED
        assert device.vendor_name == "SanDisk"

    def test_a_request_that_times_out_reads_as_not_reported(self, drone):
        drone._req_rep_client.get_telemetry_msg.side_effect = bp.exceptions.ResponseTimeout
        assert drone.storage.get_removable_device() is None
        assert drone.storage.get_default_location() == UNSPECIFIED


class TestDefaultLocation:
    def test_without_a_drive_it_is_unspecified(self, drone):
        _seed_record_state(drone)
        assert drone.storage.get_default_location() == UNSPECIFIED

    def test_a_ready_drive_with_room_is_chosen(self, drone):
        _seed_drive(drone)
        assert drone.storage.get_default_location() == REMOVABLE

    @pytest.mark.parametrize(
        "status",
        [Status.STATUS_UNPLUGGED, Status.STATUS_FORMATTING, Status.STATUS_ERROR],
    )
    def test_a_drive_that_is_not_ready_is_not_chosen(self, drone, status):
        _seed_drive(drone, status=status)
        assert drone.storage.get_default_location() == UNSPECIFIED

    def test_a_drive_at_the_free_space_limit_is_not_chosen(self, drone):
        _seed_drive(drone, free=MINIMUM_FREE_REMOVABLE_SPACE)
        assert drone.storage.get_default_location() == UNSPECIFIED
        _seed_drive(drone, free=MINIMUM_FREE_REMOVABLE_SPACE + 1)
        assert drone.storage.get_default_location() == REMOVABLE

    def test_a_ready_drive_without_reported_space_is_not_chosen(self, drone):
        _seed(drone, bp.RemovableStorageTel(storage_device={"status": Status.STATUS_READY}))
        assert drone.storage.get_default_location() == UNSPECIFIED

    @pytest.mark.parametrize("recorder", ["main", "guestport", "multibeam"])
    def test_a_running_recording_keeps_its_location(self, drone, recorder):
        _seed_drive(drone)
        _seed_record_state(
            drone,
            **{f"{recorder}_is_recording": True, f"{recorder}_storage_location": INTERNAL},
        )
        assert drone.storage.get_default_location() == INTERNAL

    def test_the_location_of_a_stopped_recorder_does_not_count(self, drone):
        _seed_drive(drone)
        _seed_record_state(drone, main_is_recording=False, main_storage_location=INTERNAL)
        assert drone.storage.get_default_location() == REMOVABLE

    def test_a_recording_with_an_unspecified_location_does_not_count(self, drone):
        # What a recording started by a mission reports
        _seed_drive(drone)
        _seed_record_state(drone, main_is_recording=True)
        assert drone.storage.get_default_location() == REMOVABLE

    def test_a_drone_older_than_4_6_is_not_asked_about_a_drive(self, mocked_drone):
        _seed_drive(mocked_drone)
        assert mocked_drone.software_version_short == "4.2.6"
        assert mocked_drone.storage.get_default_location() == UNSPECIFIED


class TestRecordingAndPictures:
    def test_set_recording_sends_the_default_location(self, drone):
        _seed_drive(drone)
        _seed_record_state(drone)
        drone.camera.set_recording(True)
        drone._ctrl_client.set_recording_state.assert_called_once_with(
            True, False, False, storage_location=REMOVABLE
        )

    def test_set_recording_sends_the_location_asked_for(self, drone):
        _seed_drive(drone)
        _seed_record_state(drone)
        drone.camera.set_recording(True, storage_location=INTERNAL)
        drone._ctrl_client.set_recording_state.assert_called_once_with(
            True, False, False, storage_location=INTERNAL
        )

    def test_take_picture_sends_the_default_location(self, drone):
        _seed_drive(drone)
        drone.camera.take_picture()
        drone._ctrl_client.take_still_picture.assert_called_once_with(storage_location=REMOVABLE)

    def test_take_picture_sends_the_location_asked_for(self, drone):
        drone.camera.take_picture(storage_location=INTERNAL)
        drone._ctrl_client.take_still_picture.assert_called_once_with(storage_location=INTERNAL)

    def test_the_removable_location_without_a_drive_is_sent_with_a_warning(self, drone, caplog):
        drone.camera.take_picture(storage_location=REMOVABLE)
        drone._ctrl_client.take_still_picture.assert_called_once_with(storage_location=REMOVABLE)
        assert "internal storage instead" in caplog.text

    def test_the_removable_location_with_a_drive_is_sent_without_a_warning(self, drone, caplog):
        _seed_drive(drone)
        drone.camera.take_picture(storage_location=REMOVABLE)
        assert caplog.text == ""

    def test_the_removable_location_needs_blunux_4_6(self, mocked_drone):
        _seed_record_state(mocked_drone)
        with pytest.raises(RuntimeError, match="4.6 or higher"):
            mocked_drone.camera.take_picture(storage_location=REMOVABLE)
        with pytest.raises(RuntimeError, match="4.6 or higher"):
            mocked_drone.camera.set_recording(True, storage_location=REMOVABLE)
        mocked_drone._ctrl_client.take_still_picture.assert_not_called()
        mocked_drone._ctrl_client.set_recording_state.assert_not_called()

    def test_an_invalid_location_is_refused(self, drone):
        with pytest.raises(ValueError):
            drone.camera.take_picture(storage_location=7)

    def test_the_control_messages_carry_the_location(self, mocked_drone_not_connected):
        client = CtrlClient(mocked_drone_not_connected)
        client.set_recording_state(True, False, False, storage_location=REMOVABLE)
        record = client._messages_to_send.get_nowait()
        assert isinstance(record, bp.RecordCtrl)
        assert record.storage_location == REMOVABLE
        client.take_still_picture(storage_location=INTERNAL)
        picture = client._messages_to_send.get_nowait()
        assert isinstance(picture, bp.TakePictureCtrl)
        assert picture.storage_location == INTERNAL
        client.take_still_picture()
        assert client._messages_to_send.get_nowait().storage_location == UNSPECIFIED


class TestRecordState:
    def test_camera_location_and_fps(self, drone):
        from blueye.sdk.camera import Camera

        assert drone.camera.get_recording_storage_location() is None
        assert drone.camera.get_recording_fps() is None
        _seed_record_state(
            drone,
            main_is_recording=True,
            main_storage_location=REMOVABLE,
            main_fps=29.5,
            guestport_is_recording=True,
            guestport_storage_location=INTERNAL,
            guestport_fps=25,
        )
        assert drone.camera.get_recording_storage_location() == REMOVABLE
        assert drone.camera.get_recording_fps() == pytest.approx(29.5)
        guestport_camera = Camera(drone, is_guestport_camera=True)
        assert guestport_camera.get_recording_storage_location() == INTERNAL
        assert guestport_camera.get_recording_fps() == pytest.approx(25)

    def test_multibeam_location_and_fps(self, drone):
        from blueye.sdk.guestport import Multibeam

        device = bp.GuestPortDevice(
            device_id=bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUEPRINT_SUBSEA_OCULUS_M750D
        )
        multibeam = Multibeam(drone, bp.GuestPortNumber.GUEST_PORT_NUMBER_PORT_1, device)
        assert multibeam.get_recording_storage_location() is None
        assert multibeam.get_recording_fps() is None
        _seed_record_state(
            drone,
            multibeam_is_recording=True,
            multibeam_storage_location=REMOVABLE,
            multibeam_fps=12,
        )
        assert multibeam.get_recording_storage_location() == REMOVABLE
        assert multibeam.get_recording_fps() == pytest.approx(12)


class TestFormat:
    def test_format_needs_confirm(self, drone):
        _seed_drive(drone)
        for confirm in (False, None, 1, "yes"):
            with pytest.raises(ValueError, match="confirm=True"):
                drone.storage.format_removable(confirm)
        with pytest.raises(ValueError, match="confirm=True"):
            drone.storage.format_removable()
        drone._ctrl_client.format_removable_storage_device.assert_not_called()

    def test_format_sends_the_command(self, drone):
        _seed_drive(drone)
        _seed_record_state(drone)
        drone.storage.format_removable(confirm=True)
        drone._ctrl_client.format_removable_storage_device.assert_called_once_with()

    def test_a_drive_with_an_error_can_be_formatted(self, drone):
        # A drive with the wrong file system is reported as an error, and formatting fixes it
        _seed_drive(drone, status=Status.STATUS_ERROR)
        _seed_record_state(drone)
        drone.storage.format_removable(confirm=True)
        drone._ctrl_client.format_removable_storage_device.assert_called_once_with()

    def test_format_needs_blunux_4_6(self, mocked_drone):
        _seed_drive(mocked_drone)
        with pytest.raises(RuntimeError, match="4.6 or higher"):
            mocked_drone.storage.format_removable(confirm=True)
        mocked_drone._ctrl_client.format_removable_storage_device.assert_not_called()

    def test_format_needs_a_drive(self, drone):
        with pytest.raises(RuntimeError, match="no USB drive|not reported a USB drive"):
            drone.storage.format_removable(confirm=True)
        _seed_drive(drone, status=Status.STATUS_UNPLUGGED)
        with pytest.raises(RuntimeError, match="not reported a USB drive"):
            drone.storage.format_removable(confirm=True)
        drone._ctrl_client.format_removable_storage_device.assert_not_called()

    def test_format_refuses_while_formatting(self, drone):
        _seed_drive(drone, status=Status.STATUS_FORMATTING)
        with pytest.raises(RuntimeError, match="already formatting"):
            drone.storage.format_removable(confirm=True)
        drone._ctrl_client.format_removable_storage_device.assert_not_called()

    def test_format_refuses_while_recording_to_the_drive(self, drone):
        _seed_drive(drone)
        _seed_record_state(drone, multibeam_is_recording=True, multibeam_storage_location=REMOVABLE)
        with pytest.raises(RuntimeError, match="recording to the USB drive"):
            drone.storage.format_removable(confirm=True)
        drone._ctrl_client.format_removable_storage_device.assert_not_called()

    def test_format_refuses_without_a_recording_state(self, drone):
        _seed_drive(drone)
        with pytest.raises(RuntimeError, match="not reported its recording state"):
            drone.storage.format_removable(confirm=True)
        drone._req_rep_client.get_telemetry_msg.side_effect = bp.exceptions.ResponseTimeout
        with pytest.raises(RuntimeError, match="not reported its recording state"):
            drone.storage.format_removable(confirm=True)
        drone._ctrl_client.format_removable_storage_device.assert_not_called()

    def test_format_goes_ahead_while_recording_to_internal_storage(self, drone):
        _seed_drive(drone)
        _seed_record_state(drone, main_is_recording=True, main_storage_location=INTERNAL)
        drone.storage.format_removable(confirm=True)
        drone._ctrl_client.format_removable_storage_device.assert_called_once_with()

    def test_the_control_message(self, mocked_drone_not_connected):
        client = CtrlClient(mocked_drone_not_connected)
        client.format_removable_storage_device()
        message = client._messages_to_send.get_nowait()
        assert isinstance(message, bp.FormatRemovableStorageDeviceCtrl)


class TestPersistentSettings:
    def test_get_returns_the_settings(self, drone):
        settings = bp.PersistentStorageSettings(videos=True, binlog=True)
        drone._req_rep_client.get_persistent_storage_settings.return_value = settings
        assert drone.storage.get_persistent_settings(timeout=2) == settings
        drone._req_rep_client.get_persistent_storage_settings.assert_called_once_with(timeout=2)

    def test_set_sends_the_settings(self, drone):
        settings = bp.PersistentStorageSettings(videos=False, images=False, binlog=True)
        drone._req_rep_client.set_persistent_storage_settings.return_value = (
            bp.SetPersistentStorageSettingsRep(success=True)
        )
        drone.storage.set_persistent_settings(settings)
        drone._req_rep_client.set_persistent_storage_settings.assert_called_once_with(
            settings, timeout=0.5
        )

    def test_set_raises_when_the_drone_could_not_store_them(self, drone):
        drone._req_rep_client.set_persistent_storage_settings.return_value = (
            bp.SetPersistentStorageSettingsRep(success=False)
        )
        with pytest.raises(RuntimeError, match="could not store"):
            drone.storage.set_persistent_settings(bp.PersistentStorageSettings(videos=True))

    def test_set_refuses_anything_but_the_message(self, drone):
        with pytest.raises(TypeError, match="PersistentStorageSettings"):
            drone.storage.set_persistent_settings({"videos": False})
        drone._req_rep_client.set_persistent_storage_settings.assert_not_called()

    def test_the_requests(self, mocker, mocked_drone_not_connected):
        from blueye.sdk.connection import ReqRepClient

        client = ReqRepClient(mocked_drone_not_connected)
        settings = bp.PersistentStorageSettings(videos=True, multibeam=True)
        send = mocker.patch.object(
            client,
            "_send_request_get_response",
            return_value=bp.GetPersistentStorageSettingsRep(persistent_storage_settings=settings),
        )
        assert client.get_persistent_storage_settings(timeout=1) == settings
        request, reply_type, timeout = send.call_args.args
        assert isinstance(request, bp.GetPersistentStorageSettingsReq)
        assert (reply_type, timeout) == (bp.GetPersistentStorageSettingsRep, 1)

        send.return_value = bp.SetPersistentStorageSettingsRep(success=True)
        assert client.set_persistent_storage_settings(settings, timeout=1).success
        request, reply_type, timeout = send.call_args.args
        assert isinstance(request, bp.SetPersistentStorageSettingsReq)
        assert request.persistent_storage_settings == settings
        assert reply_type is bp.SetPersistentStorageSettingsRep
