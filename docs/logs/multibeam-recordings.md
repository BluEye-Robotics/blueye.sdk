# Reading multibeam recordings

A multibeam sonar recording is a `.mbez` file. It has the format of a [dive log](listing-and-downloading.md): a gzip-compressed sequence of length-prefixed [BinlogRecord][blueye.protocol.types.message_formats.BinlogRecord] messages. Its records are the pings of the sonar, as [`MultibeamPingTel`][blueye.protocol.types.telemetry.MultibeamPingTel], with `MultibeamDiscoveryTel` and `MultibeamConfigTel` messages in between. [`LogStream`][blueye.sdk.logs.LogStream] reads them like it reads a dive log.

The Blueye app plays `.mbez` files and exports them as video. Read them with the SDK when you want the echo data itself.

## Finding the recordings of a dive

The drone lists the media it made during each log, and [`LogFile`][blueye.sdk.logs.LogFile] keeps the lists in `videos`, `pictures` and `multibeam_recordings`. Each entry is a [`MediaFile`][blueye.sdk.logs.MediaFile]:

```python
from blueye.sdk import Drone

myDrone = Drone(connect_as_observer=True)

for log in myDrone.logs:
    for recording in log.multibeam_recordings:
        print(log.name, recording.name)
```

```
BYEDP123456_aabbccddeeff1234_00012  multibeam_BYEDP123456_2026-03-01_101500.mbez
```

The file name is `multibeam_`, the serial number of the drone and the time the recording started. Drones on Blunux older than 4.5 list only the videos, so `pictures` and `multibeam_recordings` are empty there.

The lists say what the drone made, not what is still there: a file deleted from the drone stays in the list of its log, and downloading it raises `requests.HTTPError` with status 404.

## Downloading

[`download`][blueye.sdk.logs.MediaFile.download] writes the file to disk and returns its path. It takes a file name or a directory, and without one it writes to the current directory. A path that ends in a slash is a directory, created if it is missing:

```python
recording = myDrone.logs[-1].multibeam_recordings[0]
path = recording.download("recordings/")
```

The same works for the entries of `videos` and `pictures`. The files come from the drone's WebDAV server, see [Downloading videos and images](../video/downloading.md).

## Reading the pings

[`parse_to_stream`][blueye.sdk.logs.MediaFile.parse_to_stream] downloads a recording into memory and returns a `LogStream`. For a file that is already on disk, give its content to `LogStream`:

```python
from pathlib import Path

import blueye.protocol as bp
from blueye.sdk.logs import LogStream

stream = LogStream(Path("multibeam_BYEDP123456_2026-03-01_101500.mbez").read_bytes())
for unix_time, time_since_start, msg_type, msg in stream:
    if msg_type is bp.MultibeamPingTel:
        ping = msg.ping
        print(
            f"{time_since_start.total_seconds():6.2f} s  range {ping.range_:.1f} m  "
            f"{ping.number_of_beams} beams x {ping.number_of_ranges} ranges"
        )
```

```
  0.00 s  range 13.2 m  512 beams x 666 ranges
  0.46 s  range 13.2 m  512 beams x 666 ranges
  ...
```

`ping_data` holds `number_of_ranges` rows of `step` bytes, with one echo intensity for each beam, and `bearings` gives the angle of each beam in degrees. With numpy, one ping becomes an array of ranges by beams:

```python
import numpy as np

rows = np.frombuffer(ping.ping_data, dtype=np.uint8).reshape(ping.number_of_ranges, ping.step)
echoes = rows[:, : ping.number_of_beams]
```

See [Ping data](../multibeam.md#ping-data) for the other fields. A recording holds the echoes as the sonar sent them. The colour palette of the sonar video stream is not part of it.

A recording grows by about half a megabyte to a megabyte and a half each second, depending on the sonar, the range and the beam count, so a long one is gigabytes. `parse_to_stream` and `LogStream` hold the compressed file in memory and decompress it as you iterate, so a long recording needs that much memory.
