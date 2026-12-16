"""The documented Blunux requirements have to follow the ones in the code."""

import re
from pathlib import Path

import pytest

from blueye.sdk.constants import MINIMUM_BLUNUX_VERSION

ROOT = Path(__file__).resolve().parents[1]
VERSIONS_PAGE = (ROOT / "docs" / "blunux-versions.md").read_text()

# Every version the SDK compares the drone's against: the arguments of
# _verify_required_blunux_version and version.parse, and the values of _VERSION_GATED_PARAMS
GATE = re.compile(r'(?:_verify_required_blunux_version\(|version\.parse\(|": )"(\d+(?:\.\d+)+)"')


def _gated_versions() -> set[str]:
    versions = set()
    for source in (ROOT / "blueye" / "sdk").glob("*.py"):
        versions.update(GATE.findall(source.read_text()))
    return versions


def test_the_gates_are_found():
    assert {"4.3", "4.4", "5.0.0", "5.1.0", "5.2"} <= _gated_versions()


def test_no_gate_is_below_the_minimum():
    from packaging import version

    minimum = version.parse(MINIMUM_BLUNUX_VERSION)
    assert [v for v in _gated_versions() if version.parse(v) < minimum] == []


@pytest.mark.parametrize("gated_version", sorted(_gated_versions()))
def test_every_gate_is_in_the_versions_table(gated_version):
    assert f"| {gated_version}" in VERSIONS_PAGE


@pytest.mark.parametrize(
    "page", ["README.md", "docs/index.md", "docs/quick_start.md", "docs/connecting.md"]
)
def test_the_minimum_is_stated_where_users_start(page):
    assert f"Blunux {MINIMUM_BLUNUX_VERSION} or newer" in (ROOT / page).read_text()
    assert f"Blunux {MINIMUM_BLUNUX_VERSION} or newer" in VERSIONS_PAGE
