"""Writes the synthetic multibeam recording used by tests/test_multibeam_recordings.py.

The file has the layout of a recording from the drone: one gzip stream of length-prefixed
`BinlogRecord` messages, compressed at level 1 with a full flush along the way, holding a
discovery message, a configuration message and then the pings. The pings are made up: 8 ranges
by 16 beams, where every echo is its range index times 16 plus its beam index.

Run it from the repository root to write the file again:

    uv run python tests/data/make_mbez_fixture.py
"""

import zlib
from pathlib import Path

import blueye.protocol as bp
from google.protobuf.any_pb2 import Any
from google.protobuf.internal.encoder import _VarintBytes
from google.protobuf.timestamp_pb2 import Timestamp

FIXTURE = Path(__file__).parent / "multibeam_BYEDP000000_2026-01-01_120000.mbez"

DEVICE_ID = bp.GuestPortDeviceID.GUEST_PORT_DEVICE_ID_BLUEPRINT_SUBSEA_OCULUS_M750D
START_UNIX_NS = 1767268800 * 10**9  # 2026-01-01 12:00:00 UTC
START_MONOTONIC_NS = 250 * 10**9
PING_COUNT = 5
PING_INTERVAL_NS = 10**8
RANGES = 8
BEAMS = 16


def _record(offset_ns: int, msg) -> bytes:
    unix_timestamp, clock_monotonic = Timestamp(), Timestamp()
    unix_timestamp.FromNanoseconds(START_UNIX_NS + offset_ns)
    clock_monotonic.FromNanoseconds(START_MONOTONIC_NS + offset_ns)
    payload = Any(
        type_url=f"type.googleapis.com/{type(msg).meta.full_name}",
        value=type(msg).serialize(msg),
    )
    record = bp.BinlogRecord.serialize(
        bp.BinlogRecord(
            unix_timestamp=unix_timestamp, clock_monotonic=clock_monotonic, payload=payload
        )
    )
    return _VarintBytes(len(record)) + record


def ping(index: int) -> bp.MultibeamPingTel:
    return bp.MultibeamPingTel(
        ping=bp.MultibeamPing(
            range_=5.0,
            gain=50.0,
            frequency=750_000,
            speed_of_sound_used=1500.0,
            frequency_mode=bp.MultibeamFrequencyMode.MULTIBEAM_FREQUENCY_MODE_LOW_FREQUENCY,
            number_of_ranges=RANGES,
            number_of_beams=BEAMS,
            step=BEAMS,
            bearings=[-65 + 130 * beam / (BEAMS - 1) for beam in range(BEAMS)],
            ping_data=bytes(r * 16 + b for r in range(RANGES) for b in range(BEAMS)),
            device_id=DEVICE_ID,
            heading=float(index),
        )
    )


def records() -> list:
    """The messages of the recording with their time since the first one, in nanoseconds"""
    discovery = bp.MultibeamDiscoveryTel(
        discovery={
            "enabled": True,
            "ip": "192.168.1.160",
            "serial_number": "0000",
            "device_id": DEVICE_ID,
        }
    )
    config = bp.MultibeamConfigTel(
        config={
            "frequency_mode": bp.MultibeamFrequencyMode.MULTIBEAM_FREQUENCY_MODE_LOW_FREQUENCY,
            "ping_rate": bp.MultibeamConfig.PingRate.PING_RATE_NORMAL,
            "range_": 5.0,
            "gain": 0.5,
            "device_id": DEVICE_ID,
        }
    )
    return [(0, discovery), (0, config)] + [
        ((index + 1) * PING_INTERVAL_NS, ping(index)) for index in range(PING_COUNT)
    ]


def build() -> bytes:
    compressor = zlib.compressobj(level=1, wbits=zlib.MAX_WBITS | 16)
    out = b""
    for index, (offset_ns, msg) in enumerate(records()):
        out += compressor.compress(_record(offset_ns, msg))
        if index == 3:
            # The drone flushes a recording every 10 seconds
            out += compressor.flush(zlib.Z_FULL_FLUSH)
    return out + compressor.flush(zlib.Z_FINISH)


if __name__ == "__main__":
    FIXTURE.write_bytes(build())
    print(f"Wrote {FIXTURE} ({FIXTURE.stat().st_size} bytes)")
