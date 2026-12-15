"""Standalone tests for the link-outage bridge (link_grace.py)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_PATH = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "samson_trovis_557x"
    / "link_grace.py"
)
_SPEC = importlib.util.spec_from_file_location("trovis_link_grace", _PATH)
assert _SPEC and _SPEC.loader
link = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(link)


def test_bridges_only_within_window() -> None:
    grace = link.LinkGrace(grace_seconds=180)
    assert grace.bridge(10.0) is False  # no good poll yet: never bridge
    grace.success(100.0)
    assert grace.bridge(160.0) is True
    assert grace.bridge(280.0) is True  # exactly at the limit
    assert grace.bridge(281.0) is False  # older than the window: surface it
    assert grace.failures == 2
    assert grace.success(300.0) == 2
    assert grace.failures == 0


def test_age() -> None:
    grace = link.LinkGrace()
    assert grace.age(5.0) == float("inf")
    grace.success(5.0)
    assert grace.age(20.0) == 15.0


def test_negative_window_is_rejected() -> None:
    with pytest.raises(ValueError):
        link.LinkGrace(grace_seconds=-1)
