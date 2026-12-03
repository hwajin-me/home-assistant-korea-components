"""KMA Weather Warning API client."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

import aiohttp

from . import (
    EVENT_TYPE_ADVISORY,
    EVENT_TYPE_CANCELLED,
    EVENT_TYPE_NONE,
    EVENT_TYPE_PRE_ADVISORY,
    EVENT_TYPE_PRE_WARNING,
    EVENT_TYPE_WARNING,
    KMA_API_BASE,
)

_LOGGER = logging.getLogger(__name__)


def _parse_dt(s: str) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.strptime(str(s), "%Y%m%d%H%M")
    except (ValueError, TypeError):
        return None


def _determine_type(item: dict[str, Any]) -> str:
    if str(item.get("command", "")) != "1":
        return EVENT_TYPE_NONE
    if str(item.get("cancel", "")) != "0":
        return EVENT_TYPE_CANCELLED
    ws = item.get("warnStress", 1)
    st = _parse_dt(item.get("startTime", ""))
    if st and st <= datetime.now():
        return EVENT_TYPE_ADVISORY if ws == 0 else EVENT_TYPE_WARNING
    return EVENT_TYPE_PRE_ADVISORY if ws == 0 else EVENT_TYPE_PRE_WARNING


async def validate_kma_api(api_key: str, area_code: str) -> bool:
    params = {
        "serviceKey": api_key,
        "numOfRows": "1",
        "pageNo": "1",
        "areaCode": area_code,
        "warningType": "1",
        "dataType": "json",
    }
    async with (
        aiohttp.ClientSession() as s,
        s.get(
            KMA_API_BASE,
            params=params,
            timeout=aiohttp.ClientTimeout(total=15),
        ) as r,
    ):
        text = await r.text()
        if r.status != 200:
            detail = " ".join(text.split())[:500]
            raise RuntimeError(f"KMA API HTTP {r.status}: {detail}")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as err:
            detail = " ".join(text.split())[:500]
            raise RuntimeError(f"KMA API returned invalid JSON: {detail}") from err

    header = data.get("response", {}).get("header", {})
    result_code = str(header.get("resultCode", ""))
    if result_code not in ("00", "03"):
        result_message = header.get("resultMsg", "Unknown API error")
        raise ValueError(f"KMA API {result_code}: {result_message}")
    return True


async def fetch_warning(
    session: aiohttp.ClientSession, api_key: str, area_code: str, warning_type: int
) -> dict[str, Any]:
    params = {
        "serviceKey": api_key,
        "numOfRows": "10",
        "pageNo": "1",
        "areaCode": area_code,
        "warningType": str(warning_type),
        "dataType": "json",
    }
    try:
        async with session.get(
            KMA_API_BASE, params=params, timeout=aiohttp.ClientTimeout(total=30)
        ) as r:
            if r.status != 200:
                return {"event_type": EVENT_TYPE_NONE, "raw": None}
            data = await r.json(content_type=None)
    except aiohttp.ClientError:
        return {"event_type": EVENT_TYPE_NONE, "raw": None}
    try:
        hdr = data["response"]["header"]
        if hdr.get("resultCode") != "00":
            return {"event_type": EVENT_TYPE_NONE, "raw": None}
        items = data["response"]["body"]["items"]["item"]
        if not items:
            return {"event_type": EVENT_TYPE_NONE, "raw": None}
        item = items[0] if isinstance(items, list) else items
        et = _determine_type(item)
        sdt = _parse_dt(item.get("startTime", ""))
        edt = _parse_dt(item.get("endTime", ""))
        return {
            "event_type": et,
            "start_time": sdt.isoformat() if sdt else None,
            "end_time": edt.isoformat() if edt else None,
            "start_time_dt": sdt,
            "end_time_dt": edt,
            "warn_stress": item.get("warnStress"),
            "raw": item,
        }
    except (KeyError, IndexError, TypeError):
        return {"event_type": EVENT_TYPE_NONE, "raw": None}
