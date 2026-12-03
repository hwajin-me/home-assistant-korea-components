"""Parser and state model for KEPCO online.kepco.co.kr dma_powerPlanner payloads."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from ..utils import TZ_ASIA_SEOUL
from .exceptions import KepcoApiError, KepcoAuthError

DEFAULT_POWER_PLANNER_MAX_AGE = timedelta(hours=2)
# Tolerated clock skew for observed_at; a far-future reading would otherwise
# shadow every later reading (ingest keeps the newest) and never go stale.
MAX_FUTURE_SKEW = timedelta(minutes=10)

_AUTH_ERROR_CODES = frozenset(
    {
        "WS_BLOCKED",
        "SESSION_EXPIRED",
        "UNAUTHORIZED",
        "UNAUTHENTICATED",
        "AUTH_REQUIRED",
        "LOGIN_REQUIRED",
        "401",
        "403",
    }
)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _parse_float(value: Any, *, field: str, required: bool = False) -> float | None:
    if value is None:
        if required:
            raise KepcoApiError(f"Missing required powerPlanner field: {field}")
        return None
    if isinstance(value, bool):
        raise KepcoApiError(f"Invalid boolean value for powerPlanner field: {field}")
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "")
        if not cleaned:
            if required:
                raise KepcoApiError(f"Empty required powerPlanner field: {field}")
            return None
        try:
            parsed = float(cleaned)
        except ValueError as err:
            raise KepcoApiError(
                f"Invalid numeric value for powerPlanner field: {field}"
            ) from err
    elif isinstance(value, (int, float)):
        try:
            parsed = float(value)
        except OverflowError:
            raise KepcoApiError(
                f"Out-of-range value for powerPlanner field: {field}"
            ) from None
    else:
        raise KepcoApiError(f"Unsupported type for powerPlanner field: {field}")

    if not math.isfinite(parsed) or parsed < 0:
        raise KepcoApiError(f"Out-of-range value for powerPlanner field: {field}")
    return parsed


def _parse_tier(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise KepcoApiError("Invalid boolean value for powerPlanner field: KWH_TYPE")
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        if cleaned.lstrip("0") not in {"1", "2", "3"}:
            raise KepcoApiError("Invalid tier value for powerPlanner field: KWH_TYPE")
        tier = int(cleaned.lstrip("0"))
    elif isinstance(value, int):
        tier = value
    else:
        raise KepcoApiError("Unsupported type for powerPlanner field: KWH_TYPE")

    if tier not in (1, 2, 3):
        raise KepcoApiError("Out-of-range tier value for powerPlanner field: KWH_TYPE")
    return tier


def _parse_observed_at(
    value: Any, fallback: datetime, *, kepco_local: bool = False
) -> datetime:
    if value is None:
        return fallback
    if isinstance(value, datetime):
        return _ensure_utc(value)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return fallback
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(raw)
            if kepco_local and parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=TZ_ASIA_SEOUL)
            return _ensure_utc(parsed)
        except ValueError as err:
            raise KepcoApiError("Invalid ISO-8601 observed_at timestamp") from err
    raise KepcoApiError("Unsupported observed_at timestamp type")


@dataclass(frozen=True, slots=True)
class PowerPlannerReading:
    """Normalized reading from KEPCO online.kepco.co.kr /my/memo/powerPlanner."""

    current_usage_kwh: float
    observed_at: datetime
    predicted_bill_krw: float | None = None
    tier_level: int | None = None
    morning_rate: float | None = None
    afternoon_rate: float | None = None
    evening_rate: float | None = None
    night_rate: float | None = None

    def is_stale(
        self,
        *,
        now: datetime | None = None,
        max_age: timedelta = DEFAULT_POWER_PLANNER_MAX_AGE,
    ) -> bool:
        """Return True if the reading is older than max_age."""
        ref = _ensure_utc(now) if now is not None else datetime.now(UTC)
        return (ref - self.observed_at) > max_age

    def to_kepco_data(self) -> dict[str, Any]:
        """Convert to KepcoDevice.data structure compatible with existing sensors."""
        usage_result: dict[str, Any] = {
            "F_AP_QT": self.current_usage_kwh,
        }
        if self.predicted_bill_krw is not None:
            usage_result["PREDICT_TOTAL_CHARGE_REV"] = self.predicted_bill_krw
        if self.tier_level is not None:
            usage_result["BILL_LEVEL"] = self.tier_level

        return {
            "recent_usage": {
                "result": {
                    "F_AP_QT": self.current_usage_kwh,
                    "ST_TIME": self.observed_at.isoformat(),
                }
            },
            "usage_info": {
                "result": usage_result,
            },
            "power_planner": {
                "F_AP_QT": self.current_usage_kwh,
                "PREDICT_TOT": self.predicted_bill_krw,
                "KWH_TYPE": self.tier_level,
                "MORNING_RATE": self.morning_rate,
                "AFTERNOON_RATE": self.afternoon_rate,
                "EVENING_RATE": self.evening_rate,
                "NIGHT_RATE": self.night_rate,
                "observed_at": self.observed_at.isoformat(),
            },
        }


def _check_auth_error(obj: Mapping[str, Any]) -> None:
    for key in ("code", "error", "errorCode", "status"):
        val = obj.get(key)
        if val is not None and str(val).strip().upper() in _AUTH_ERROR_CODES:
            raise KepcoAuthError(
                f"KEPCO online session rejected or expired ({str(val).strip()})"
            )


def parse_power_planner_payload(
    payload: Mapping[str, Any] | str,
    *,
    observed_at: datetime | str | None = None,
    now: datetime | None = None,
) -> PowerPlannerReading:
    """Parse and validate a dma_powerPlanner response payload."""
    if isinstance(payload, str):
        try:
            decoded = json.loads(payload)
        except (ValueError, RecursionError):
            raise KepcoApiError("powerPlanner payload is not valid JSON") from None
        if not isinstance(decoded, Mapping):
            raise KepcoApiError("powerPlanner JSON payload must be an object")
        root: Mapping[str, Any] = decoded
    elif isinstance(payload, Mapping):
        root = payload
    else:
        raise KepcoApiError("powerPlanner payload must be a mapping or JSON string")

    _check_auth_error(root)

    if "dma_powerPlanner" in root:
        inner = root["dma_powerPlanner"]
        if not isinstance(inner, Mapping):
            raise KepcoApiError("dma_powerPlanner field must be an object")
        data = inner
        _check_auth_error(data)
    else:
        data = root

    return_cd = data.get("RETURN_CD")
    if return_cd is None or str(return_cd).strip() == "":
        raise KepcoApiError("Missing RETURN_CD in powerPlanner payload")
    return_cd_str = str(return_cd).strip()
    if return_cd_str != "00":
        if return_cd_str.upper() in _AUTH_ERROR_CODES:
            raise KepcoAuthError(
                f"KEPCO powerPlanner authentication error (RETURN_CD={return_cd_str})"
            )
        raise KepcoApiError("KEPCO powerPlanner returned an error")

    current_usage = _parse_float(data.get("F_AP_QT"), field="F_AP_QT", required=True)
    assert current_usage is not None

    ref_now = _ensure_utc(now) if now is not None else datetime.now(UTC)
    raw_ts = (
        observed_at
        if observed_at is not None
        else data.get("observed_at", data.get("ST_TIME"))
    )
    ts = _parse_observed_at(
        raw_ts, ref_now, kepco_local=observed_at is None and "observed_at" not in data
    )
    if ts - ref_now > MAX_FUTURE_SKEW:
        raise KepcoApiError("powerPlanner observed_at is in the future")

    return PowerPlannerReading(
        current_usage_kwh=current_usage,
        observed_at=ts,
        predicted_bill_krw=_parse_float(data.get("PREDICT_TOT"), field="PREDICT_TOT"),
        tier_level=_parse_tier(data.get("KWH_TYPE")),
        morning_rate=_parse_float(data.get("MORNING_RATE"), field="MORNING_RATE"),
        afternoon_rate=_parse_float(data.get("AFTERNOON_RATE"), field="AFTERNOON_RATE"),
        evening_rate=_parse_float(data.get("EVENING_RATE"), field="EVENING_RATE"),
        night_rate=_parse_float(data.get("NIGHT_RATE"), field="NIGHT_RATE"),
    )
