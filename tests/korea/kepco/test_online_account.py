"""KEPCO online billing normalization."""

from datetime import date

import pytest

from custom_components.korea_incubator.kepco.online_account import (
    build_online_preview_info,
    build_online_usage_info,
    parse_meter_read_at,
)


@pytest.mark.parametrize(
    "gigan",
    [
        "2026.10.10~2026.11.09",
        "2026.10.10 - 2026.11.09",
        "2026.10.10-2026.11.09",  # live mainChart format
        "20261010~20261109",
        "26.10.10~26.11.09",
    ],
)
def test_latest_house_bill(gigan):
    rows = [
        {"jojYm": "2026.11", "gigan": gigan, "afterMny": " 12,345 ", "kwh": 0},
        {"jojYm": "202610", "kwh": 99},
    ]
    usage = build_online_usage_info(
        {"main_chart": {"dlt_chart": rows}}, today=date(2027, 1, 10)
    )
    assert usage == {
        "SESS_MR_ST_DT": "2027-01-10",
        "SESS_MR_END_DT": "2027-02-09",
        "result": {"BILL_LAST_MONTH": 12345.0, "KWH_LAST_MONTH": 0.0},
    }


@pytest.mark.parametrize(("year", "end"), [(2024, 29), (2025, 28)])
def test_apartment_month_end(year, end):
    info = {
        "customer": {
            "SI_CUST_NO": "household",
            "CUST_NO": "account",
            "cntrMthdCd": "아파트(단일계약)",
        },
        "apt_bill": {
            "dma_result": {
                "DO_ERR_CODE": "HXI001",
                "DO_FROM_MMDD": f"{year}0101",
                "DO_TO_MMDD": f"{year}0130",
            },
            "dlt_chrtList": [
                {
                    "DO_CHRT_REQ_YM": "202501",
                    "DO_CHRT_AFTR_MNY": "4,321",
                    "DO_CHRT_KWH": "bad",
                }
            ],
        },
        "cust_detail": {"SI_KWH": "42.5", "DC_L_CNTR_KIND": "주택용"},
    }
    assert build_online_usage_info(info, today=date(year, 2, 1)) == {
        "SESS_CUSTNO": "account",
        "SESS_CNTR_KND_NM": "주택용",
        "SESS_MR_ST_DT": f"{year}-01-31",
        "SESS_MR_END_DT": f"{year}-02-{end}",
        "result": {"BILL_LAST_MONTH": 4321.0, "KWH_LAST_MONTH": 42.5},
    }


@pytest.mark.parametrize(
    ("today", "start", "end"),
    [
        (date(2024, 2, 20), "2024-01-31", "2024-02-28"),
        (date(2024, 2, 29), "2024-02-29", "2024-03-30"),
    ],
)
def test_meter_day(today, start, end):
    assert build_online_usage_info(
        {"main_chart": {"dma_charge": {"gumchmDd": "31"}}}, today=today
    ) == {"SESS_MR_ST_DT": start, "SESS_MR_END_DT": end}


@pytest.mark.parametrize(
    "info",
    [
        None,
        {
            "customer": [],
            "main_chart": {"dlt_chart": [None, {"jojYm": "202613", "afterMny": 10}]},
        },
        {
            "main_chart": {
                "dlt_chart": [
                    {
                        "jojYm": "202611",
                        "gigan": "20260230~20260329",
                        "kwh": "NaN",
                        "afterMny": "-1",
                    }
                ]
            },
            "cust_detail": {"DC_L_MR_DD": 32, "SI_BILL": "inf"},
        },
    ],
)
def test_unknown_fields_omitted(info):
    assert build_online_usage_info(info, today=date(2026, 11, 1)) == {}


def test_billed_period_covering_today_is_kept():
    info = {
        "main_chart": {
            "dlt_chart": [{"jojYm": "202612", "gigan": "2026.11.20~2026.12.19"}]
        }
    }
    assert build_online_usage_info(info, today=date(2026, 12, 3)) == {
        "SESS_MR_ST_DT": "2026-11-20",
        "SESS_MR_END_DT": "2026-12-19",
    }


def test_preview_success():
    preview = {
        "ERR_CODE": "HXI001",
        "O_BILL_ST_YMD": "20240201",
        "O_BILL_END_YMD": "20240229",
        "O_REAL_REQ_BILL": " 1,234 ",
        "O_THMM_REQ_BILL": 2345,
        "O_THMM_USEKWH": "123.456789123456789",
        "O_BEF1_BILL": 0,
        "O_BEF1_USEKWH": 88.5,
        "extra": 123,
    }
    assert build_online_preview_info({"preview": preview}) == {
        "SESS_MR_ST_DT": "2024-02-01",
        "SESS_MR_END_DT": "2024-02-29",
        "result": {
            "TOTAL_CHARGE": 1234.0,
            "PREDICT_TOTAL_CHARGE_REV": 2345.0,
            "PREDICT_KWH": 123.457,
            "BILL_LAST_MONTH": 0.0,
            "KWH_LAST_MONTH": 88.5,
        },
    }


@pytest.mark.parametrize(
    "preview",
    [
        {"ERR_CODE": "IIE007", "O_REAL_REQ_BILL": 999, "O_BILL_ST_YMD": "20260101"},
        {"ERR_CODE": "HXI001", "O_THMM_USEKWH": "NaN"},
        None,
    ],
)
def test_unusable_preview_returns_only_before_period(preview):
    before = {
        "ERR_CODE": "HXI001",
        "O_BILL_ST_YMD": "20251101",
        "O_BILL_END_YMD": "20251130",
        "O_BEF1_BILL": 777,
    }
    assert build_online_preview_info({"preview": preview, "before": before}) == {
        "SESS_MR_ST_DT": "2025-11-01",
        "SESS_MR_END_DT": "2025-11-30",
    }


@pytest.mark.parametrize(
    "bundle",
    [
        None,
        {"preview": [], "before": False},
        {"before": {"O_BILL_ST_YMD": "20251101", "O_BILL_END_YMD": "20251130"}},
        {
            "preview": {
                "ERR_CODE": "HXI001",
                "O_BILL_ST_YMD": "20250201",
                "O_BILL_END_YMD": "20250229",
                "O_REAL_REQ_BILL": [],
                "O_THMM_REQ_BILL": True,
                "O_THMM_USEKWH": "inf",
                "O_BEF1_BILL": -1,
                "O_BEF1_USEKWH": {},
            }
        },
    ],
)
def test_malformed_preview_bundle(bundle):
    assert build_online_preview_info(bundle) == {}


def test_partial_preview_keeps_valid_amount():
    preview = {"ERR_CODE": "HXI001", "O_REAL_REQ_BILL": "bad", "O_THMM_USEKWH": 0}
    assert build_online_preview_info({"preview": preview}) == {
        "result": {"PREDICT_KWH": 0.0}
    }


@pytest.mark.parametrize(
    ("meter", "expected"),
    [
        ({"LAST_MR_YMD": "20261203", "LAST_MR_TIME": "1100"}, "2026-12-03T11:00:00"),
        ({"LAST_MR_YMD": "20261203", "LAST_MR_TIME": "110530"}, "2026-12-03T11:05:30"),
        ({"LAST_MR_YMD": "20261231", "LAST_MR_TIME": "2400"}, "2027-01-01T00:00:00"),
    ],
)
def test_parse_meter_read_at(meter, expected):
    read_at = parse_meter_read_at(meter)
    assert read_at.isoformat() == expected + "+09:00"


@pytest.mark.parametrize(
    "meter",
    [
        None,
        {},
        {"LAST_MR_YMD": "20261203", "LAST_MR_TIME": ""},
        {"LAST_MR_YMD": "20261303", "LAST_MR_TIME": "1100"},
        {"LAST_MR_YMD": "20261203", "LAST_MR_TIME": "2500"},
        {"LAST_MR_YMD": "2026-12-03", "LAST_MR_TIME": "1100"},
    ],
)
def test_parse_meter_read_at_rejects_malformed(meter):
    assert parse_meter_read_at(meter) is None
