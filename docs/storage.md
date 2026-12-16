# Storage

The drone has two partitions of its own. Videos, pictures and multibeam recordings go to the video partition, and dive logs go to the data partition. From Blunux 4.6, a drone with the USB storage device on a guest port can write the videos, pictures and multibeam recordings to a USB drive instead. [`drone.storage`][blueye.sdk.storage.Storage] reads the free space, the state of the drive and the storage settings.

## Free space

```python
from blueye.sdk import Drone

myDrone = Drone(connect_as_observer=True)

video = myDrone.storage.get_video_space()
data = myDrone.storage.get_data_space()
print(f"Video: {video.free_space / 1e9:.1f} of {video.total_space / 1e9:.1f} GB free")
print(f"Logs:  {data.free_space / 1e9:.1f} of {data.total_space / 1e9:.1f} GB free")
```

Both return a [`StorageSpace`][blueye.protocol.types.message_formats.StorageSpace] with `total_space` and `free_space` in bytes, from telemetry the drone publishes every five seconds. They return `None` until the first message has arrived.

## The USB drive

[`get_removable_device`][blueye.sdk.storage.Storage.get_removable_device] returns the drive as the drone last reported it, and `get_video_space` takes the removable location:

```python
import blueye.protocol as bp

device = myDrone.storage.get_removable_device()
if device is None:
    print("The drone has reported no USB storage")
else:
    print(device.vendor_name, device.model_name, device.status.name)
    space = myDrone.storage.get_video_space(bp.StorageLocation.STORAGE_LOCATION_REMOVABLE)
    if space is not None:
        print(f"{space.free_space / 1e9:.1f} GB free on the drive")
```

The drone reports the drive when something happens to it: plugged in, unplugged, formatted, failed. Nothing is sent on a timer, and a drone without the USB storage device on a guest port sends nothing at all, so `None` is the normal answer there. The status is one of:

| Status | Meaning |
| --- | --- |
| `STATUS_READY` | The drive is mounted and the drone can write to it |
| `STATUS_UNPLUGGED` | No drive is in the device |
| `STATUS_FORMATTING` | The drone is formatting the drive |
| `STATUS_ERROR` | The drive cannot be used, and `error_flags` says why: no partition, a file system other than exFAT, read-only, or a format that failed |

The partitions in the device carry a free space figure from the time of the report. Use `get_video_space` for the current one.

### Where recordings and pictures go

[`set_recording`][blueye.sdk.camera.Camera.set_recording] and [`take_picture`][blueye.sdk.camera.Camera.take_picture] take a `storage_location`. Left out, they use [`get_default_location`][blueye.sdk.storage.Storage.get_default_location], which chooses as the Blueye app does:

1. the location of a recording that is running, so the media of one dive stay in one place
2. the USB drive, when its status is ready and it has more than 250 MiB free
3. otherwise the internal storage

Until v2.10 the SDK never named a location, and its recordings went to the internal storage with a drive attached. A recording started by a [mission](mission-planning.md) still does.

The drone does not refuse a location it cannot use. Asked for the USB drive with none mounted, it writes to its internal storage. [`get_recording_storage_location`][blueye.sdk.camera.Camera.get_recording_storage_location] reports the location the drone used, and the [log index](logs/listing-and-downloading.md#what-a-log-file-knows-about-itself) lists the files of a dive with their paths, where files on the drive are under `/videos/external/`.

### Formatting the drive

```python
myDrone.storage.format_removable(confirm=True)
```

Formatting deletes everything on the drive: the drone removes its partitions and makes one exFAT partition. The call returns when the command is sent. Follow the status to see the result, which is `STATUS_FORMATTING` while the drone works, then `STATUS_READY`, or `STATUS_ERROR` with `error_flags.formatting_failed` if it failed. A drive the drone reports with a wrong file system or no partition can be formatted this way.

The SDK refuses to send the command without `confirm=True`, without a reported drive, while the drone records to the drive, and before the drone has reported its recording state.

## Storage settings

The drone has a switch for each kind of data it writes to its storage. The Blueye app shows some of them under the drone's storage settings.

```python
settings = myDrone.storage.get_persistent_settings()
print(settings)

settings.videos = False
settings.images = False
myDrone.storage.set_persistent_settings(settings)
```

The drone reads the settings when it starts. A change is stored at once and used from the next start, so switch the drone off and on after changing them. Until then the drone works as before, and it also answers `get_persistent_settings` with the values it started with. Make all changes in one call for that reason: a second get, change and set before the restart would write the old values back over the first change.

The message replaces every setting. Start from `get_persistent_settings()` and not from an empty `PersistentStorageSettings`, where every switch is off.

| Setting | With the switch off |
| --- | --- |
| `videos` | The drone records no video. From Blunux 4.6 pictures and multibeam recordings then go to a temporary folder that cannot be downloaded and is lost when the drone is switched off, so switch `images` and `multibeam` off with it |
| `images` | The drone takes no pictures |
| `multibeam` | The drone records no multibeam data |
| `binlog` | The drone writes no dive log. Subtitles and picture overlays have no data to show |
| `control_system_log` | The whole log folder moves to temporary storage: new dives, with their dive logs, are missing from [`drone.logs`][blueye.sdk.logs.Logs] and are lost when the drone is switched off |
| `webserver_log` | The log of the drone's web server is kept in temporary storage |
| `gyro_calibration`, `compass_calibration` | A new calibration is lost when the drone is switched off |
| `acc_calibration` | The accelerometer calibration cannot be run |

The Blueye app switches `videos` and `images` together, and leaves the three calibration switches on.

[`set_recording`][blueye.sdk.camera.Camera.set_recording] and [`take_picture`][blueye.sdk.camera.Camera.take_picture] raise `RuntimeError` when the switch for videos or images is off, see [Recording video and taking pictures](video/recording-and-stills.md#storage-settings).
