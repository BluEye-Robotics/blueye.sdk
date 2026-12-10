# Downloading videos and images

The easiest way to get videos and images off the drone is the Blueye app, or the [Blunux Web App](https://support.blueye.no/hc/en-us/articles/24034738290588-What-is-the-Blunux-Web-App), which runs in a web browser on a computer connected to the drone and has replaced the Blueye File Transfer desktop application. The Blueye app can also sync dive logs and media to Blueye Cloud, which is worth knowing before building a pipeline of your own.

This page is for scripts. It covers the file server on the drone, the names of the files, how to find the files of one dive, and two helpers of the drone's HTTP API that work on the files: subtitles for a video and a telemetry overlay for a picture.

## From Python

The [log index](../logs/listing-and-downloading.md#what-a-log-file-knows-about-itself) lists the videos, pictures and multibeam recordings of each dive, and every entry has a `download()` method:

```python
from blueye.sdk import Drone

myDrone = Drone(connect_as_observer=True)

dive = myDrone.logs[-1]
for media in dive.videos + dive.pictures + dive.multibeam_recordings:
    print(media.path)
    media.download("dive/")
```

Files on a USB drive are listed with their path under `/videos/external/` and download the same way.

## The file server

The drone serves its media folder over [WebDAV](https://en.wikipedia.org/wiki/WebDAV) on port `5050`, so any WebDAV client can list, download and delete the files. With a
[Python WebDAV client](https://github.com/CloudPolis/webdav-client-python):

```python
import webdav3.client as wc

client = wc.Client({"webdav_hostname": "http://192.168.1.101:5050"})

print(client.list())            # the drone's internal storage
print(client.list("external"))  # the USB drive, when one is mounted
client.download_sync(
    remote_path="video_BYEDP000105_2019-08-13_103035.mp4",
    local_path="video_BYEDP000105_2019-08-13_103035.mp4",
)
```

A file is also a plain HTTP download, here with [requests](https://requests.readthedocs.io):

```python
import requests

name = "video_BYEDP000105_2019-08-13_103035.mp4"
with requests.get(f"http://192.168.1.101:5050/{name}", stream=True, timeout=10) as response:
    response.raise_for_status()
    with open(name, "wb") as file:
        for chunk in response.iter_content(chunk_size=1 << 20):
            file.write(chunk)
```

### Files on a USB drive

From Blunux 4.6 a drone with the USB storage device on a guest port can write its media to a USB drive, see [Storage](../storage.md). The drive appears as the directory `external` in the root of the file server, with the same file names as on the internal storage:

```
http://192.168.1.101:5050/external/video_BYEDP000105_2026-03-01_101500.mp4
```

The directory is there only while a drive is mounted. A request for it without one answers 404.

## File names

A listing of the server can look like this:

``` shell
'video_BYEDP000105_2019-08-13_103035.jpg'
'video_BYEDP000105_2019-08-13_103035.mp4'
'video_BYEDP000105_2019-08-13_103035_cam2.mp4'
'picture_BYEDP000105_2019-09-27_074152.431.jpg'
'picture_BYEDP000105_2019-09-27_074152.431_cam2.jpg'
'multibeam_BYEDP000105_2024-05-28_124431.mbez'
```

Every name has a prefix for the kind of file, the serial number of the drone and the time the file was started.

### Video files

Each recording gives two files with the same name: an `.mp4` file with the video and a `.jpg` file with a thumbnail from it.

| File Type Prefix | Drone Serial Number | Timestamp (yyyy-MM-dd_hhmmss) | File Extension |
| -------------    | :-------------:     | -----:                        | -----:         |
| video            | BYEDP000105         | 2019-08-13_103035             | .mp4           |
| video            | BYEDP000105         | 2019-08-13_103035             | .jpg           |

### Image files

Pictures taken with the still picture function are named like the videos, with milliseconds added to the timestamp so that pictures taken within the same second get different names.

| File Type Prefix | Drone Serial Number | Timestamp (yyyy-MM-dd_hhmmss.SSS) | File Extension |
| -------------    | :-------------:     | -----:                            | -----:         |
| picture          | BYEDP000105         | 2019-09-27_074152.431             | .jpg           |

### Files from a guest port camera

A video or picture from a camera on a guest port has `_cam2` before the file extension. Recorded together with the main camera it gets the same timestamp, so the two files of one moment sort next to each other:

``` shell
'video_BYEDP000105_2019-08-13_103035.mp4'
'video_BYEDP000105_2019-08-13_103035_cam2.mp4'
'picture_BYEDP000105_2019-09-27_074152.431.jpg'
'picture_BYEDP000105_2019-09-27_074152.431_cam2.jpg'
```

### Multibeam recordings

A recording of a multibeam sonar is a `.mbez` file, named like a video file:

| File Type Prefix | Drone Serial Number | Timestamp (yyyy-MM-dd_hhmmss) | File Extension |
| -------------    | :-------------:     | -----:                        | -----:         |
| multibeam        | BYEDP000105         | 2024-05-28_124431             | .mbez          |

It holds the pings of the sonar, in the format of a dive log. The Blueye app plays it and exports it as video, and [Reading multibeam recordings](../logs/multibeam-recordings.md) shows how to read it with the SDK.

## The files of one dive

The file names say when a file was made, and the log index says which dive it belongs to. `GET /logs` on the drone's [HTTP API](../http-api.md) returns one entry per log, with its start time in Unix seconds and the paths of its `videos`, `pictures` and `multibeam_recordings`. This is what `myDrone.logs` reads. Without the SDK:

```python
import requests

DRONE = "http://192.168.1.101"

for log in requests.get(f"{DRONE}/logs", timeout=10).json():
    media = log["videos"] + log.get("pictures", []) + log.get("multibeam_recordings", [])
    if media:
        print(log["name"], log["start_time"])
    for path in media:
        # "/videos/" is the root of the file server on port 5050
        print("   ", path.replace("/videos/", f"{DRONE}:5050/", 1))
```

```
BYEDP000105_ea9ac92e1817a1d4_00124 1760079756
    http://192.168.1.101:5050/video_BYEDP000105_2025-10-10_073032.mp4
    http://192.168.1.101:5050/external/picture_BYEDP000105_2025-10-10_073101.250.jpg
```

Drones on Blunux older than 4.5 list only the videos. The lists hold what the drone was asked to make during the log. A file that has since been deleted stays in its list, and so does a picture the camera never delivered, so a download can answer 404.

## Subtitles for a video

`GET /srt` builds a subtitle file for a video from the dive log that was written while it was recorded, with depth, heading and temperature for each second:

```python
import requests

name = "video_BYEDP000105_2019-08-13_103035.mp4"
response = requests.get(
    "http://192.168.1.101/srt",
    params={"file": name, "field-date": 1, "tz-offset": 120},
    timeout=30,
)
response.raise_for_status()
with open(name.replace(".mp4", ".srt"), "wb") as file:
    file.write(response.content)
```

```
1
00:00:00,000 --> 00:00:00,512
2019-08-13 12:30:35 · 0.1 m · 0° · 25.6 °C
```

A video player that finds the `.srt` file next to the `.mp4` file shows the text over the video. `format=vtt` gives a WebVTT file instead, and the other parameters choose the fields, the units, the date format, a title and where on the screen the text goes. The [HTTP API](../http-api.md) page lists them.

The drone looks for the video on its internal storage before it answers, and answers 404 if it is not there. Add `no-file-check` to skip that test, for a video on a USB drive or one that has been deleted from the drone: the subtitles come from the dive log, which is still there.

```python
params = {"file": name, "no-file-check": 1}
```

## A picture with a telemetry overlay

`GET /picture/overlay` returns a copy of a picture with a bar above and a bar below it. The bars hold a title, a logo and the depth, heading, temperature and time the drone stored in the picture when it took it, as in the pictures the Blueye app downloads with overlay. The picture on the drone is not changed.

```python
import requests

name = "picture_BYEDP000105_2019-09-27_074152.431.jpg"
response = requests.get(
    "http://192.168.1.101/picture/overlay",
    params={"file": name, "title": "Quay 4", "field-tilt": 1, "logo": 1},
    timeout=30,
)
response.raise_for_status()
with open(name.replace(".jpg", "_overlay.jpg"), "wb") as file:
    file.write(response.content)
```

For a picture on a USB drive, put `external/` in front of the file name:

```python
params = {"file": f"external/{name}"}
```

The parameters choose the fields, the units, a title and subtitle, and a logo, see the [HTTP API](../http-api.md) page. A picture that was not taken by the drone has no telemetry in it and gets the bars with the title and logo only.
