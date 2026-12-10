"""Multibeam recordings (.mbez) and the media lists of the log index."""

import json
from datetime import timedelta
from types import SimpleNamespace

import blueye.protocol as bp
import pytest
import requests

from blueye.sdk.logs import Logs, LogStream, MediaFile

from .data.make_mbez_fixture import BEAMS, FIXTURE, PING_COUNT, RANGES, build, records

IP = "192.168.1.101"


class TestFixture:
    """The synthetic recording in tests/data, laid out as the drone writes them"""

    def test_reads_as_a_log_stream(self):
        stream = LogStream(FIXTURE.read_bytes())
        entries = list(stream)

        assert [msg_type for _, _, msg_type, _ in entries] == [
            bp.MultibeamDiscoveryTel,
            bp.MultibeamConfigTel,
        ] + [bp.MultibeamPingTel] * PING_COUNT
        assert stream.unknown_types == {}
        assert [msg for _, _, _, msg in entries] == [msg for _, msg in records()]

    def test_timestamps(self):
        entries = list(LogStream(FIXTURE.read_bytes()))
        unix_time, since_start, _, _ = entries[-1]
        assert since_start == timedelta(milliseconds=100 * PING_COUNT)
        assert unix_time.isoformat() == "2026-01-01T12:00:00.500000+00:00"

    def test_ping_layout(self):
        pings = [
            m.ping for _, _, t, m in LogStream(FIXTURE.read_bytes()) if t is bp.MultibeamPingTel
        ]
        ping = pings[2]
        assert (ping.number_of_ranges, ping.number_of_beams, ping.step) == (RANGES, BEAMS, BEAMS)
        assert len(ping.ping_data) == RANGES * BEAMS
        assert len(ping.bearings) == BEAMS
        rows = [ping.ping_data[r * ping.step :][: ping.number_of_beams] for r in range(RANGES)]
        assert rows[3][5] == 3 * 16 + 5
        assert ping.heading == 2.0

    def test_the_committed_file_is_what_the_generator_describes(self):
        """Compared record by record, since the compressed bytes vary between zlib versions"""
        assert [m for *_, m in LogStream(build())] == [
            m for *_, m in LogStream(FIXTURE.read_bytes())
        ]

    def test_a_recording_cut_short_gives_the_records_before_the_cut(self):
        """A recording that was not closed, after a power cut for instance"""
        data = FIXTURE.read_bytes()
        entries = list(LogStream(data[: len(data) * 2 // 3]))
        assert 0 < len(entries) < 2 + PING_COUNT
        assert entries[0][2] is bp.MultibeamDiscoveryTel


def _index_entry(**media):
    entry = {
        "binlog_size": 1024,
        "has_binlog": True,
        "has_dive_info": True,
        "is_dive": True,
        "is_open": False,
        "log_number": 1,
        "max_depth_magnitude": 10,
        "name": "BYEDP123456_aabbccddeeff1234_00001",
        "start_time": 1690979463,
    }
    entry.update(media)
    return entry


def _logs(requests_mock, entries) -> Logs:
    requests_mock.get(f"http://{IP}/logs", content=json.dumps(entries).encode())
    return Logs(SimpleNamespace(_ip=IP, connected=True))


class TestLogIndex:
    def test_media_lists_are_kept(self, requests_mock):
        logs = _logs(
            requests_mock,
            [
                _index_entry(
                    videos=[
                        "/videos/video_BYEDP123456_2023-08-02_122432.mp4",
                        "/videos/video_BYEDP123456_2023-08-02_122432_cam2.mp4",
                    ],
                    pictures=["/videos/picture_BYEDP123456_2023-08-02_122500.123.jpg"],
                    multibeam_recordings=["/videos/multibeam_BYEDP123456_2023-08-02_122440.mbez"],
                )
            ],
        )
        log = logs[0]

        assert [video.name for video in log.videos] == [
            "video_BYEDP123456_2023-08-02_122432.mp4",
            "video_BYEDP123456_2023-08-02_122432_cam2.mp4",
        ]
        assert [picture.path for picture in log.pictures] == [
            "/videos/picture_BYEDP123456_2023-08-02_122500.123.jpg"
        ]
        (recording,) = log.multibeam_recordings
        assert isinstance(recording, MediaFile)
        assert recording.name == "multibeam_BYEDP123456_2023-08-02_122440.mbez"
        assert (
            recording.download_url
            == f"http://{IP}:5050/multibeam_BYEDP123456_2023-08-02_122440.mbez"
        )

    def test_an_index_without_the_lists_gives_empty_ones(self, requests_mock):
        """Blunux older than 4.5 lists only the videos"""
        log = _logs(requests_mock, [_index_entry(videos=["/videos/video_a.mp4"])])[0]
        assert len(log.videos) == 1
        assert log.pictures == []
        assert log.multibeam_recordings == []

    def test_no_media_at_all(self, requests_mock):
        log = _logs(requests_mock, [_index_entry()])[0]
        assert (log.videos, log.pictures, log.multibeam_recordings) == ([], [], [])


class TestMediaFile:
    def test_a_file_on_a_usb_drive_keeps_its_folder(self):
        media = MediaFile("/videos/external/video_BYEDP123456_2023-08-02_122432.mp4", IP)
        assert media.name == "video_BYEDP123456_2023-08-02_122432.mp4"
        assert media.download_url == (
            f"http://{IP}:5050/external/video_BYEDP123456_2023-08-02_122432.mp4"
        )

    def test_the_url_is_quoted(self):
        assert MediaFile("/videos/a b#1.mp4", IP).download_url == f"http://{IP}:5050/a%20b%231.mp4"

    @pytest.mark.parametrize("path", ["/tmp/videos/video_a.mp4", "/videos/", "video_a.mp4"])
    def test_a_file_outside_the_media_folder_has_no_url(self, path):
        media = MediaFile(path, IP)
        assert media.download_url is None
        with pytest.raises(RuntimeError, match="outside the drone's media folder"):
            media.download()

    def test_download_to_the_working_directory(self, requests_mock, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        media = MediaFile("/videos/multibeam_a.mbez", IP)
        requests_mock.get(media.download_url, content=FIXTURE.read_bytes())

        path = media.download()

        assert path.resolve() == tmp_path / "multibeam_a.mbez"
        assert path.read_bytes() == FIXTURE.read_bytes()

    def test_download_to_a_directory_or_a_file(self, requests_mock, tmp_path):
        media = MediaFile("/videos/picture_a.jpg", IP)
        requests_mock.get(media.download_url, content=b"jpeg")

        assert media.download(tmp_path) == tmp_path / "picture_a.jpg"
        assert media.download(str(tmp_path / "other.jpg")) == tmp_path / "other.jpg"
        assert (tmp_path / "other.jpg").read_bytes() == b"jpeg"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["other.jpg", "picture_a.jpg"]

    def test_a_path_ending_in_a_slash_is_a_directory_and_is_created(self, requests_mock, tmp_path):
        media = MediaFile("/videos/picture_a.jpg", IP)
        requests_mock.get(media.download_url, content=b"jpeg")
        directory = tmp_path / "dive" / "media"

        assert media.download(f"{directory}/") == directory / "picture_a.jpg"
        assert (directory / "picture_a.jpg").read_bytes() == b"jpeg"

    def test_download_leaves_a_part_file_of_the_same_name_alone(self, requests_mock, tmp_path):
        media = MediaFile("/videos/picture_a.jpg", IP)
        requests_mock.get(media.download_url, content=b"jpeg")
        other = tmp_path / "picture_a.jpg.part"
        other.write_bytes(b"someone else's")

        media.download(tmp_path)

        assert other.read_bytes() == b"someone else's"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["picture_a.jpg", "picture_a.jpg.part"]

    def test_a_deleted_file_raises_and_leaves_nothing(self, requests_mock, tmp_path):
        media = MediaFile("/videos/picture_a.jpg", IP)
        requests_mock.get(media.download_url, status_code=404)

        with pytest.raises(requests.HTTPError):
            media.download(tmp_path)
        assert list(tmp_path.iterdir()) == []

    def test_a_broken_download_leaves_no_file(self, requests_mock, tmp_path):
        media = MediaFile("/videos/video_a.mp4", IP)
        requests_mock.get(media.download_url, exc=requests.ConnectionError)

        with pytest.raises(requests.ConnectionError):
            media.download(tmp_path)
        assert list(tmp_path.iterdir()) == []

    def test_parse_to_stream(self, requests_mock):
        media = MediaFile("/videos/multibeam_a.mbez", IP)
        requests_mock.get(media.download_url, content=FIXTURE.read_bytes())

        pings = [
            msg
            for _, _, msg_type, msg in media.parse_to_stream()
            if msg_type is bp.MultibeamPingTel
        ]

        assert len(pings) == PING_COUNT

    def test_parse_to_stream_is_for_multibeam_recordings(self, requests_mock):
        media = MediaFile("/videos/video_a.mp4", IP)
        with pytest.raises(ValueError, match="not a multibeam recording"):
            media.parse_to_stream()
        assert requests_mock.call_count == 0

    def test_repr_and_str(self):
        media = MediaFile("/videos/picture_a.jpg", IP)
        assert repr(media) == "MediaFile('/videos/picture_a.jpg')"
        assert str(media) == "picture_a.jpg"
