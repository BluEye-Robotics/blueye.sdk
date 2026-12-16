"""Every public method that sends a request to the drone has to say that it can time out."""

import ast
from pathlib import Path

import pytest

SDK = Path(__file__).parent.parent / "blueye" / "sdk"
REQUEST_MARKERS = (
    "_req_rep_client.",
    "self._update_camera_parameters(",
    "self._update_overlay_parameters(",
    "self._ParamsBatch(",
)
# connect() turns a timeout into ConnectionError, disconnect() carries on past one, and
# Telemetry.get() returns None
HANDLE_THE_TIMEOUT = {"Drone.connect", "Drone.disconnect", "Telemetry.get"}


def _methods_that_send_requests():
    for module in ("camera", "drone", "mission", "guestport", "battery", "motion", "cv_models"):
        source = (SDK / f"{module}.py").read_text()
        for cls in [node for node in ast.parse(source).body if isinstance(node, ast.ClassDef)]:
            for function in [node for node in cls.body if isinstance(node, ast.FunctionDef)]:
                name = f"{cls.name}.{function.name}"
                if function.name.startswith("_") or name in HANDLE_THE_TIMEOUT:
                    continue
                if any(
                    marker in ast.get_source_segment(source, function) for marker in REQUEST_MARKERS
                ):
                    yield pytest.param(ast.get_docstring(function) or "", id=name)


@pytest.mark.parametrize("docstring", _methods_that_send_requests())
def test_method_that_sends_a_request_documents_the_timeout(docstring):
    assert "Raises:" in docstring
    assert "blueye.protocol.exceptions.ResponseTimeout" in docstring


def test_the_request_methods_are_found():
    assert len(list(_methods_that_send_requests())) > 90
