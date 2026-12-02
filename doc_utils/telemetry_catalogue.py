"""Build the telemetry message catalogue from the installed protocol package."""

import ast
import inspect
from pathlib import Path


_DEPRECATIONS = {
    "CPUInfoTel": "Deprecated; use `SystemPerformanceInfoTel`.",
    "CPUTemperatureTel": (
        "Its `CPUTemperature` payload is deprecated; use the thermal zones in "
        "`SystemPerformanceInfoTel` instead."
    ),
}

_MODEL_NOTES = {
    "CalibratedImuHpTel": "X3 Ultra and X7",
    "ImuHpTel": "X3 Ultra and X7",
    "PowerCanisterTel": "X7",
    "CameraPanTiltZoomTel": "X3 Ultra and X7",
    "ObjectDetectionsTel": "X3 Ultra and X7 when CV models are active",
}

_SUMMARY_OVERRIDES = {
    "CameraPanTiltZoomTel": (
        "Digital pan, tilt and zoom state from the main camera; supported on the X3 Ultra and X7."
    ),
}

_KNOWN_RATES = {
    "CalibratedImuHpTel": "1 Hz default",
    "CalibratedImuTel": "1 Hz default",
    "Imu1Tel": "1 Hz default",
    "Imu2Tel": "1 Hz default",
    "ImuHpTel": "1 Hz default",
    "PowerCanisterTel": "1 Hz",
    "GripperInfoTel": "Every minute per connected gripper",
    "GripperDiagnosticsTel": "Every few seconds per connected gripper",
}


def _dotted_name(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return list(reversed(parts))


def _telemetry_types_in(node):
    names = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Attribute) and child.attr.endswith("Tel"):
            names.add(child.attr)
        elif isinstance(child, ast.Name) and child.id.endswith("Tel"):
            names.add(child.id)
    return names


def _sdk_wrapped_types(sdk_dir: Path):
    """Find message types used by typed SDK helpers, excluding generic API docs."""
    wrapped = set()
    for source in sdk_dir.rglob("*.py"):
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr not in {"get", "add_msg_callback"}:
                continue
            if "telemetry" not in _dotted_name(node.func.value) or not node.args:
                continue
            wrapped.update(_telemetry_types_in(node.args[0]))
    return wrapped


def _summary(message_type):
    description = inspect.getdoc(message_type) or "No summary is defined in the protocol schema."
    return " ".join(description.split("\n\n", 1)[0].split()).replace("|", "\\|")


def render_telemetry_catalogue(repo_root: Path):
    """Render a table from protocol message classes and SDK call sites."""
    from blueye.protocol.types import telemetry as protocol_telemetry
    from blueye.sdk.constants import EVENT_DRIVEN_TELEMETRY

    sdk_dir = repo_root / "blueye" / "sdk"
    sdk_wrapped = _sdk_wrapped_types(sdk_dir)
    event_driven = {message_type.__name__ for message_type in EVENT_DRIVEN_TELEMETRY}
    message_types = sorted(
        (
            (name, message_type)
            for name, message_type in vars(protocol_telemetry).items()
            if name.endswith("Tel") and inspect.isclass(message_type)
        ),
        key=lambda item: item[0],
    )

    lines = [
        "| Message | Protocol description | Rate / availability | SDK convenience helper |",
        "| --- | --- | --- | --- |",
    ]
    for name, message_type in message_types:
        description = _SUMMARY_OVERRIDES.get(name, _summary(message_type))
        if name == "LaserTel":
            description += " Laser tracking data is available on the X3 Ultra and X7."
        if name in _DEPRECATIONS:
            description += f" {_DEPRECATIONS[name]}"

        if name == "MultibeamPingTel":
            rate = "Separate multibeam stream (TCP 5558); not read by the current SDK client."
            helper = "Not available through `Telemetry` yet."
        elif name in event_driven:
            rate = "Event-driven; no publish frequency to set."
            helper = "Yes" if name in sdk_wrapped else "Use the generic `Telemetry` API."
        else:
            rate = _KNOWN_RATES.get(
                name, "Periodic when available; default depends on model and Blunux version."
            )
            helper = "Yes" if name in sdk_wrapped else "Use the generic `Telemetry` API."

        model_note = _MODEL_NOTES.get(name)
        if model_note:
            rate += f" Model: {model_note}."
        if name in {
            "AquaTrollProbeMetadataTel",
            "AquaTrollSensorMetadataTel",
            "AquaTrollSensorParametersTel",
            "CanisterBottomHumidityTel",
            "CanisterBottomTemperatureTel",
            "CpProbeTel",
            "GenericServoTel",
            "GuestPortCurrentTel",
            "GuestPortLightsTel",
            "GripperDiagnosticsTel",
            "GripperInfoTel",
            "GripperTel",
            "LaserTel",
            "MedusaSpectrometerDataTel",
            "MultibeamConfigTel",
            "MultibeamDiscoveryTel",
            "MultibeamServoTel",
            "ThicknessGaugeTel",
        }:
            rate += " Requires the related peripheral or sensor."
        lines.append(f"| `{name}` | {description} | {rate} | {helper} |")
    return "\n".join(lines)


def define_env(env):
    @env.macro
    def telemetry_catalogue():
        """Generate the current protocol telemetry table for the guide."""
        config_path = env.conf.get("config_file_path")
        repo_root = Path(config_path).resolve().parent if config_path else Path.cwd()
        return render_telemetry_catalogue(repo_root)
