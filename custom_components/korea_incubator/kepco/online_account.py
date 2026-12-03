"""Map KEPCO online billing data to legacy usage_info sensor fields."""

import calendar
import math
import re
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any

from ..utils import TZ_ASIA_SEOUL

_DAY = timedelta(days=1)
_DATE = r"(?:\d{8}|(?:\d{4}|\d{2})\.\d{2}\.\d{2})"


def _mapping(value: Any) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _latest(rows: Any, month_key: str) -> Mapping:
    best, latest = (0, 0), {}
    for item in rows if isinstance(rows, list) else ():
        row = _mapping(item)
        value = row.get(month_key)
        if isinstance(value, int) and 100001 <= value <= 999912:
            value = str(value)
        match = re.fullmatch(r"(\d{4})\.?(0[1-9]|1[0-2])", _text(value))
        if match and (month := tuple(map(int, match.groups()))) > best:
            best, latest = month, row
    return latest


def _amount(value: Any) -> float | None:
    if isinstance(value, str):
        value = value.strip().replace(",", "")
    elif not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _date(value: Any) -> date | None:
    raw = _text(value)
    if not re.fullmatch(_DATE, raw):
        return None
    compact = raw.replace(".", "")
    try:
        return date.fromisoformat("20" + compact if len(compact) == 6 else compact)
    except ValueError:
        return None


def _month_day(base: date, offset: int, day: int) -> date:
    year, month = divmod(base.year * 12 + base.month - 1 + offset, 12)
    month += 1
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def _period(
    start: date | None, end: date | None, today: date, meter_days: tuple
) -> tuple[date, date] | None:
    if start and end and start <= end:
        if start <= today <= end:
            return start, end
        while True:
            start = end + _DAY
            # Clamp the inclusive end (Jan 31 starts a period ending Feb 28/29).
            end = (
                _month_day(start, 1, start.day - 1)
                if start.day > 1
                else start.replace(day=calendar.monthrange(start.year, start.month)[1])
            )
            if today <= end:
                return start, end
    for value in meter_days:
        if isinstance(value, int) and not isinstance(value, bool):
            day = value
        elif re.fullmatch(r"\d{1,2}", _text(value)):
            day = int(value)
        else:
            continue
        if 1 <= day <= 31:
            offset = -1 if _month_day(today, 0, day) > today else 0
            return _month_day(today, offset, day), _month_day(
                today, offset + 1, day
            ) - _DAY
    return None


def build_online_usage_info(info: Mapping, *, today: date) -> dict:
    """Derive only fields present in the account's latest usable responses."""
    info = _mapping(info)
    customer = _mapping(info.get("customer"))
    detail = _mapping(info.get("cust_detail"))
    apartment = _text(customer.get("cntrMthdCd")).startswith(("아파트", "오피스텔"))
    cust_no = _text(customer.get("SI_CUST_NO"))
    if apartment:
        cust_no = _text(customer.get("CUST_NO")) or cust_no
        bill = _mapping(info.get("apt_bill"))
        charge = _mapping(bill.get("dma_result"))
        if charge.get("DO_ERR_CODE") not in ("HXI001", "", None):
            charge = {}
        meter = charge.get("DO_GUMCHM_DD")
        start, end = _date(charge.get("DO_FROM_MMDD")), _date(charge.get("DO_TO_MMDD"))
        row = _latest(bill.get("dlt_chrtList"), "DO_CHRT_REQ_YM")
        money, kwh = row.get("DO_CHRT_AFTR_MNY"), row.get("DO_CHRT_KWH")
    else:
        chart = _mapping(info.get("main_chart"))
        meter = _mapping(chart.get("dma_charge")).get("gumchmDd")
        row = _latest(chart.get("dlt_chart"), "jojYm")
        match = re.fullmatch(rf"({_DATE})\s*[~-]\s*({_DATE})", _text(row.get("gigan")))
        start, end = map(_date, match.groups()) if match else (None, None)
        money, kwh = row.get("afterMny"), row.get("kwh")

    usage = {}
    if cust_no:
        usage["SESS_CUSTNO"] = cust_no
    kind = _text(customer.get("DC_L_CNTR_KIND")) or _text(detail.get("DC_L_CNTR_KIND"))
    if kind:
        usage["SESS_CNTR_KND_NM"] = kind
    try:
        period = _period(start, end, today, (detail.get("DC_L_MR_DD"), meter))
    except (ValueError, OverflowError):  # Unrepresentable next/previous calendar month.
        period = None
    if period:
        usage["SESS_MR_ST_DT"], usage["SESS_MR_END_DT"] = (
            d.isoformat() for d in period
        )
    result = {}
    for key, primary, fallback in (
        ("BILL_LAST_MONTH", money, "SI_BILL"),
        ("KWH_LAST_MONTH", kwh, "SI_KWH"),
    ):
        value = _amount(primary)
        if value is None:
            value = _amount(detail.get(fallback))
        if value is not None:
            result[key] = value
    if result:
        usage["result"] = result
    return usage


def _preview_period(row: Mapping) -> dict:
    start = _text(row.get("O_BILL_ST_YMD"))
    end = _text(row.get("O_BILL_END_YMD"))
    if not (re.fullmatch(r"[0-9]{8}", start) and re.fullmatch(r"[0-9]{8}", end)):
        return {}
    first, last = _date(start), _date(end)
    if not first or not last or first > last:
        return {}
    return {"SESS_MR_ST_DT": first.isoformat(), "SESS_MR_END_DT": last.isoformat()}


def build_online_preview_info(bundle: Mapping) -> dict:
    """Normalize a successful preview, or use only the prior response's period."""
    bundle = _mapping(bundle)
    preview = _mapping(bundle.get("preview"))
    if preview.get("ERR_CODE") == "HXI001":
        info = _preview_period(preview)
        result = {}
        for field, source in (
            ("TOTAL_CHARGE", "O_REAL_REQ_BILL"),
            ("PREDICT_TOTAL_CHARGE_REV", "O_THMM_REQ_BILL"),
            ("PREDICT_KWH", "O_THMM_USEKWH"),
            ("BILL_LAST_MONTH", "O_BEF1_BILL"),
            ("KWH_LAST_MONTH", "O_BEF1_USEKWH"),
        ):
            amount = _amount(preview.get(source))
            if amount is not None:
                result[field] = round(amount, 3)
        if result:
            info["result"] = result
        if info:
            return info

    before = _mapping(bundle.get("before"))
    return _preview_period(before) if before.get("ERR_CODE") == "HXI001" else {}


def parse_meter_read_at(meter: Any) -> datetime | None:
    """Return the AMI meter's last reading time (Asia/Seoul), or None.

    LAST_MR_YMD is YYYYMMDD and LAST_MR_TIME is HHMM (or HHMMSS); "2400" means
    midnight at the end of that day.
    """
    meter = _mapping(meter)
    ymd, hms = _text(meter.get("LAST_MR_YMD")), _text(meter.get("LAST_MR_TIME"))
    if not re.fullmatch(r"\d{8}", ymd) or not re.fullmatch(r"\d{4}|\d{6}", hms):
        return None
    hour, minute = int(hms[:2]), int(hms[2:4])
    second = int(hms[4:6]) if len(hms) == 6 else 0
    try:
        day = date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:]))
        if (hour, minute, second) == (24, 0, 0):
            return datetime(
                day.year, day.month, day.day, tzinfo=TZ_ASIA_SEOUL
            ) + timedelta(days=1)
        return datetime(
            day.year, day.month, day.day, hour, minute, second, tzinfo=TZ_ASIA_SEOUL
        )
    except ValueError:
        return None
