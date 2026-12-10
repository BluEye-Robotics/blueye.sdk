"""Storage on the drone: free space, the removable USB drive and the storage settings.

The drone keeps videos, pictures and multibeam recordings on its video partition and dive logs
on its data partition. From Blunux 4.6 a USB drive on a guest port can take the videos, pictures
and multibeam recordings instead. See [Storage](../../../storage.md) for how the pieces fit.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

import blueye.protocol as bp
import proto
from packaging import version

if TYPE_CHECKING:
    import blueye.sdk

logger = logging.getLogger(__name__)

MINIMUM_FREE_REMOVABLE_SPACE = 250 * 1024 * 1024
"""Free bytes a USB drive needs before recordings and pictures go to it by default.

The same limit as the Blueye app, 250 MiB.
"""


class Storage:
    """Free space, the removable USB drive and the storage settings of the drone.

    Accessed through `drone.storage`:

    ```python
    space = drone.storage.get_video_space()
    print(f"{space.free_space / 1e9:.1f} GB free for video")
    ```
    """

    def __init__(self, parent_drone: "blueye.sdk.Drone"):
        self._parent_drone = parent_drone

    def _latest(self, msg_type: proto.message.MessageMeta) -> Optional[proto.message.Message]:
        """The latest telemetry message of a type, or None if the drone has not sent one."""
        try:
            return self._parent_drone.telemetry.get(msg_type)
        except bp.exceptions.ResponseTimeout:
            return None

    def _supports_removable_storage(self) -> bool:
        return version.parse(self._parent_drone.software_version_short) >= version.parse("4.6")

    def get_video_space(
        self, storage_location: bp.StorageLocation = bp.StorageLocation.STORAGE_LOCATION_INTERNAL
    ) -> Optional[bp.StorageSpace]:
        """Get the size and free space of the storage for videos, pictures and sonar recordings.

        The drone publishes the numbers every five seconds.

        Args:
            storage_location (bp.StorageLocation, optional): `STORAGE_LOCATION_INTERNAL` for the
                drone's own video partition, the default, or `STORAGE_LOCATION_REMOVABLE` for
                the USB drive.

        Returns:
            The space, with `total_space` and `free_space` in bytes. None if the drone has not
            reported it, which for the removable location includes every drone without the USB
            storage device on a guest port. A drone that has the device but no mounted drive
            reports a total of 0.

        Raises:
            ValueError: If the location is `STORAGE_LOCATION_UNSPECIFIED`.
        """
        storage_location = bp.StorageLocation(storage_location)
        if storage_location == bp.StorageLocation.STORAGE_LOCATION_UNSPECIFIED:
            raise ValueError("Ask for the internal or the removable storage location")
        space_tel = self._latest(bp.VideoStorageSpaceTel)
        if space_tel is None:
            return None
        if storage_location == bp.StorageLocation.STORAGE_LOCATION_REMOVABLE:
            return space_tel.removable_space if "removable_space" in space_tel else None
        return space_tel.storage_space

    def get_data_space(self) -> Optional[bp.StorageSpace]:
        """Get the size and free space of the data partition, where the dive logs are.

        The drone publishes the numbers every five seconds.

        Returns:
            The space, with `total_space` and `free_space` in bytes, or None if the drone has
            not reported it.
        """
        space_tel = self._latest(bp.DataStorageSpaceTel)
        if space_tel is None:
            return None
        return space_tel.storage_space

    def get_removable_device(self) -> Optional[bp.RemovableStorageDevice]:
        """Get the USB drive the drone last reported.

        The drone reports the drive when it is plugged in, unplugged, formatted or fails, not
        on a timer. The free space in the partition list is therefore from the last such
        event; [`get_video_space`][blueye.sdk.storage.Storage.get_video_space] has the current
        number.

        Returns:
            The device with its `status`, `error_flags` and `partitions`. An unplugged drive
            has the status `STATUS_UNPLUGGED`. None if the drone has reported nothing, which
            is the case for a drone without the USB storage device on a guest port and for
            Blunux older than 4.6.
        """
        device_tel = self._latest(bp.RemovableStorageTel)
        if device_tel is None:
            return None
        return device_tel.storage_device

    def _removable_is_ready(self) -> bool:
        """Whether a drive is ready and has room, by the rule of the Blueye app."""
        if not self._supports_removable_storage():
            return False
        device = self.get_removable_device()
        if device is None or device.status != bp.RemovableStorageDevice.Status.STATUS_READY:
            return False
        space = self.get_video_space(bp.StorageLocation.STORAGE_LOCATION_REMOVABLE)
        return space is not None and space.free_space > MINIMUM_FREE_REMOVABLE_SPACE

    def get_default_location(self) -> bp.StorageLocation:
        """Get the storage location a recording or picture goes to when none is asked for.

        This is the rule [`set_recording`][blueye.sdk.camera.Camera.set_recording] and
        [`take_picture`][blueye.sdk.camera.Camera.take_picture] follow, and the Blueye app
        chooses the same way:

        1. the location of a recording that is running, so the media of a dive stay together
        2. the USB drive, when the drone reports it ready and it has more than 250 MiB free
        3. otherwise unspecified, which the drone takes as its internal storage

        Returns:
            The storage location.
        """
        record_state_tel = self._latest(bp.RecordStateTel)
        if record_state_tel is not None:
            state = record_state_tel.record_state
            for recorder in ("main", "guestport", "multibeam"):
                location = getattr(state, f"{recorder}_storage_location")
                if (
                    getattr(state, f"{recorder}_is_recording")
                    and location != bp.StorageLocation.STORAGE_LOCATION_UNSPECIFIED
                ):
                    return location
        if self._removable_is_ready():
            return bp.StorageLocation.STORAGE_LOCATION_REMOVABLE
        return bp.StorageLocation.STORAGE_LOCATION_UNSPECIFIED

    def _resolve_location(
        self, storage_location: Optional[bp.StorageLocation]
    ) -> bp.StorageLocation:
        """The location to send for a recording or picture: the default, or the one asked for.

        Raises:
            RuntimeError: If the removable location is asked for on Blunux older than 4.6.
        """
        if storage_location is None:
            return self.get_default_location()
        storage_location = bp.StorageLocation(storage_location)
        if storage_location == bp.StorageLocation.STORAGE_LOCATION_REMOVABLE:
            self._parent_drone._verify_required_blunux_version("4.6")
            if not self._removable_is_ready():
                logger.warning(
                    "The drone has not reported a USB drive that is ready and has room. Without "
                    "a mounted drive it writes to its internal storage instead."
                )
        return storage_location

    def format_removable(self, confirm: bool = False):
        """Format the USB drive. Everything on it is deleted.

        The drone removes every partition on the drive and makes one exFAT partition. It
        reports the progress through
        [`get_removable_device`][blueye.sdk.storage.Storage.get_removable_device]: the status
        is `STATUS_FORMATTING` while it works and `STATUS_READY` when it is done. A format
        that fails ends in `STATUS_ERROR` with `error_flags.formatting_failed` set.

        Args:
            confirm (bool): Must be True. The argument is there so that a call cannot delete
                the drive by accident.

        Raises:
            ValueError: If `confirm` is not True.
            RuntimeError: If the drone runs Blunux older than 4.6, has reported no drive or
                an unplugged one, is already formatting, is recording to the drive, or has
                not reported its recording state.
        """
        if confirm is not True:
            raise ValueError(
                "Formatting deletes everything on the USB drive. Pass confirm=True to go ahead."
            )
        self._parent_drone._verify_required_blunux_version("4.6")
        device = self.get_removable_device()
        status = bp.RemovableStorageDevice.Status
        if device is None or device.status in (status.STATUS_UNSPECIFIED, status.STATUS_UNPLUGGED):
            raise RuntimeError("The drone has not reported a USB drive to format")
        if device.status == status.STATUS_FORMATTING:
            raise RuntimeError("The drone is already formatting the USB drive")
        record_state_tel = self._latest(bp.RecordStateTel)
        if record_state_tel is None:
            raise RuntimeError(
                "The drone has not reported its recording state, so the SDK cannot tell "
                "whether it is recording to the USB drive. Try again in a moment."
            )
        state = record_state_tel.record_state
        for recorder in ("main", "guestport", "multibeam"):
            if (
                getattr(state, f"{recorder}_is_recording")
                and getattr(state, f"{recorder}_storage_location")
                == bp.StorageLocation.STORAGE_LOCATION_REMOVABLE
            ):
                raise RuntimeError(
                    "The drone is recording to the USB drive. Stop the recording before "
                    "formatting."
                )
        self._parent_drone._ctrl_client.format_removable_storage_device()

    def get_persistent_settings(self, timeout: float = 0.5) -> bp.PersistentStorageSettings:
        """Get the settings that say which kinds of data the drone writes to its storage.

        The drone reads the settings when it starts and answers with those. After
        [`set_persistent_settings`][blueye.sdk.storage.Storage.set_persistent_settings] it
        keeps answering with the old values until it has been restarted.

        Args:
            timeout (float, optional): Seconds to wait for the drone's answer.

        Returns:
            The settings, one boolean per kind of data.

        Raises:
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer in time.
        """
        return self._parent_drone._req_rep_client.get_persistent_storage_settings(timeout=timeout)

    def set_persistent_settings(self, settings: bp.PersistentStorageSettings, timeout: float = 0.5):
        """Set which kinds of data the drone writes to its storage.

        The drone stores the settings and uses them from its next start: nothing changes
        until it has been switched off and on. The message replaces every setting, and a
        field left out of it is false, so start from
        [`get_persistent_settings`][blueye.sdk.storage.Storage.get_persistent_settings]:

        ```python
        settings = drone.storage.get_persistent_settings()
        settings.videos = False
        settings.images = False
        drone.storage.set_persistent_settings(settings)
        ```

        Make every change in one call. The drone answers the get request with the settings
        it started with, so a second get-change-set round before a restart undoes the first.

        See [Storage](../../../storage.md#storage-settings) for what each setting switches
        off. Several of them do more than their name says.

        Args:
            settings (bp.PersistentStorageSettings): Every setting, as it should be.
            timeout (float, optional): Seconds to wait for the drone's answer.

        Raises:
            TypeError: If `settings` is not a `PersistentStorageSettings` message.
            RuntimeError: If the drone answers that it could not store the settings.
            blueye.protocol.exceptions.ResponseTimeout: If the drone does not answer in time.
        """
        if not isinstance(settings, bp.PersistentStorageSettings):
            raise TypeError(
                "settings must be a blueye.protocol.PersistentStorageSettings message, start "
                "from get_persistent_settings()"
            )
        response = self._parent_drone._req_rep_client.set_persistent_storage_settings(
            settings, timeout=timeout
        )
        if not response.success:
            raise RuntimeError("The drone could not store the storage settings")
