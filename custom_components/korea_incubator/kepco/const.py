"""KEPCO constants."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from typing import Any

CONF_SCAN_INTERVAL_MINUTES = "scan_interval_minutes"
DEFAULT_SCAN_INTERVAL_MINUTES = 5
MIN_SCAN_INTERVAL_MINUTES = 5
MAX_SCAN_INTERVAL_MINUTES = 1440
CONF_ONLINE_REALTIME = "online_realtime"


def kepco_scan_minutes(options: Mapping[str, Any] | None) -> int:
    """Return the configured polling interval in minutes, clamped to the range."""
    try:
        minutes = int(
            (options or {}).get(
                CONF_SCAN_INTERVAL_MINUTES, DEFAULT_SCAN_INTERVAL_MINUTES
            )
        )
    except (TypeError, ValueError):
        minutes = DEFAULT_SCAN_INTERVAL_MINUTES
    return min(MAX_SCAN_INTERVAL_MINUTES, max(MIN_SCAN_INTERVAL_MINUTES, minutes))


def kepco_scan_interval(options: Mapping[str, Any] | None) -> timedelta:
    """Return the configured polling interval as a timedelta."""
    return timedelta(minutes=kepco_scan_minutes(options))


def kepco_online_realtime(options: Mapping[str, Any] | None) -> bool:
    """Whether online.kepco.co.kr is polled alongside the legacy service."""
    return bool((options or {}).get(CONF_ONLINE_REALTIME, True))
