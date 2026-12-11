"""
This file contains constants used by the SDK.
"""

import blueye.protocol as bp

MINIMUM_BLUNUX_VERSION = "4.2.6"
"""The oldest Blunux version the SDK connects to, which is also the oldest the Blueye app accepts.

[`Drone.connect`][blueye.sdk.drone.Drone.connect] raises on a drone that runs an older version.
Features that need a newer version than this are listed in the Blunux versions page of the
documentation.
"""

DEFAULT_REQUEST_TIMEOUT = 2.0
"""Seconds the SDK waits for the drone to answer a request, unless told otherwise.

See [`Drone.request_timeout`][blueye.sdk.drone.Drone.request_timeout].
"""

JETSON_MODELS = frozenset({bp.Model.MODEL_X3_ULTRA, bp.Model.MODEL_X7})
"""Drone models built on the NVIDIA Jetson platform.

These models have the 4K camera, which differs from the camera in the older models in the
controls it offers (no hue control, 60 fps support, main camera calibration published in
`DroneInfoTel`). `MODEL_NEXT` was a retired prototype and is not included.
"""

EVENT_DRIVEN_TELEMETRY = frozenset(
    {
        bp.AnnotationTel,
        bp.AquaTrollProbeMetadataTel,
        bp.AquaTrollSensorMetadataTel,
        bp.AquaTrollSensorParametersTel,
        bp.CameraPanTiltZoomTel,
        bp.ColorCorrectionTel,
        bp.GnssStatusTel,
        bp.LaserTel,
        bp.LogEntryTel,
        bp.MultibeamConfigTel,
        bp.MultibeamPingTel,
        bp.ObjectDetectionsTel,
        bp.RemovableStorageTel,
        bp.SotStateTel,
        bp.TurbidityFilterTel,
    }
)
"""Telemetry messages the drone publishes when their data arrives rather than on a timer.

A new sonar ping, a detection, a dive annotation, a changed camera filter or a plugged-in
storage device is published as it happens, so these messages have no publish frequency and
[`set_msg_publish_frequency`][blueye.sdk.drone.Telemetry.set_msg_publish_frequency] raises for
them. Messages from peripherals are also only published while the peripheral is connected.
"""

IMU_ERROR_FLAGS = frozenset({"imu_1", "imu_2", "imu_hp", "imu_attitude"})
"""Error flags for the drone's IMUs, reported from Blunux 5.2.

Drones running older Blunux do not report them, and the flags read as false there, so
[`get_error_flags`][blueye.sdk.drone.Drone.get_error_flags] leaves them out on those drones.
"""


TELEMETRY_SILENCE_TIMEOUT = 2.0
"""Seconds without any telemetry before the SDK logs that the drone has gone quiet.

The drone publishes several messages many times a second, so this long without one means the
link is down. The drone drops a client whose watchdog messages have been missing for more than
3 seconds, see [`Drone.auto_reconnect`][blueye.sdk.drone.Drone.auto_reconnect].
"""


MOTION_INPUT_RATE = 20
"""How many times a second the SDK sends its motion input to the drone while it is in control.

See [`Motion`][blueye.sdk.motion.Motion]. The Blueye app sends its stick input the same way, at a
fixed rate and only while it is in control.
"""


class WaterDensities:
    """
    Various typical densities for water (in grams/liter).

    Attributes:
        fresh (float): Density of fresh water.
        brackish (float): Density of brackish water.
        salty (float): Density of salty water.
    """

    fresh = 997.0
    brackish = 1011.0
    salty = 1025.0
