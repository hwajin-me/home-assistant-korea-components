"""Tests for KEPCO online.kepco.co.kr dma_powerPlanner parser, device, and service."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.korea_incubator.const import DOMAIN
from custom_components.korea_incubator.kepco.device import KepcoDevice
from custom_components.korea_incubator.kepco.exceptions import (
    KepcoApiError,
    KepcoAuthError,
)
from custom_components.korea_incubator.kepco.power_planner import (
    parse_power_planner_payload,
)
from custom_components.korea_incubator.kepco.services import (
    CONF_WEBHOOK_ID,
    SERVICE_INGEST_POWER_PLANNER,
    async_register_kepco_services,
    async_register_kepco_webhook,
    async_unregister_kepco_services,
    async_unregister_kepco_webhook,
    ensure_kepco_webhook_id,
)

VALID_WRAPPED_FIXTURE = {
    "dma_powerPlanner": {
        "RETURN_CD": "00",
        "F_AP_QT": "248.6",
        "PREDICT_TOT": "42,500",
        "KWH_TYPE": "2",
        "MORNING_RATE": "18.5",
        "AFTERNOON_RATE": "27.0",
        "EVENING_RATE": "34.5",
        "NIGHT_RATE": "20.0",
    }
}

FIXED_NOW = datetime(2026, 12, 1, 14, 0, 0, tzinfo=UTC)


def test_parse_valid_wrapped_and_json_string():
    reading = parse_power_planner_payload(VALID_WRAPPED_FIXTURE, now=FIXED_NOW)
    assert reading.current_usage_kwh == pytest.approx(248.6)
    assert reading.predicted_usage_kwh == pytest.approx(42500.0)
    assert reading.tier_level == 2
    assert reading.morning_rate == pytest.approx(18.5)
    assert reading.afternoon_rate == pytest.approx(27.0)
    assert reading.evening_rate == pytest.approx(34.5)
    assert reading.night_rate == pytest.approx(20.0)
    assert reading.observed_at == FIXED_NOW

    from_str = parse_power_planner_payload(
        json.dumps(VALID_WRAPPED_FIXTURE), now=FIXED_NOW
    )
    assert from_str == reading


def test_parse_valid_flat_minimal_payload():
    reading = parse_power_planner_payload(
        {"RETURN_CD": "00", "F_AP_QT": 112.25, "PREDICT_TOT": "", "KWH_TYPE": None},
        now=FIXED_NOW,
    )
    assert reading.current_usage_kwh == pytest.approx(112.25)
    assert reading.predicted_usage_kwh is None
    assert reading.tier_level is None
    assert reading.morning_rate is None


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"RETURN_CD": "00"},
        {"RETURN_CD": "00", "F_AP_QT": ""},
        {"RETURN_CD": "00", "F_AP_QT": "-5"},
        {"RETURN_CD": "00", "F_AP_QT": "not-a-number"},
        {"RETURN_CD": "00", "F_AP_QT": True},
        {"RETURN_CD": "00", "F_AP_QT": 10**400},
        {"RETURN_CD": "00", "F_AP_QT": 10, "KWH_TYPE": "²"},
        {"RETURN_CD": "00", "F_AP_QT": "100", "KWH_TYPE": "9"},
        {"RETURN_CD": "99", "F_AP_QT": "100"},
        {"dma_powerPlanner": "invalid"},
        "not-json",
        "[]",
    ],
)
def test_parse_missing_or_invalid_payloads(payload):
    with pytest.raises(KepcoApiError):
        parse_power_planner_payload(payload, now=FIXED_NOW)


@pytest.mark.parametrize(
    "payload",
    [
        {"error": "WS_BLOCKED", "code": "WS_BLOCKED"},
        {"code": "SESSION_EXPIRED"},
        {"status": 401},
        {"dma_powerPlanner": {"RETURN_CD": "403"}},
    ],
)
def test_parse_auth_or_blocked_payloads(payload):
    with pytest.raises(KepcoAuthError):
        parse_power_planner_payload(payload, now=FIXED_NOW)


def test_staleness_detection():
    fresh = parse_power_planner_payload(
        VALID_WRAPPED_FIXTURE,
        observed_at="2026-12-01T13:30:00Z",
        now=FIXED_NOW,
    )
    assert fresh.is_stale(now=FIXED_NOW, max_age=timedelta(hours=1)) is False

    stale = parse_power_planner_payload(
        VALID_WRAPPED_FIXTURE,
        observed_at="2026-12-01T10:00:00Z",
        now=FIXED_NOW,
    )
    assert stale.is_stale(now=FIXED_NOW, max_age=timedelta(hours=2)) is True

    with pytest.raises(KepcoApiError):
        parse_power_planner_payload(
            VALID_WRAPPED_FIXTURE, observed_at="bad-timestamp", now=FIXED_NOW
        )


def test_late_online_sample_keeps_newer_korean_meter_reading(mock_hass, mock_session):
    device = KepcoDevice(
        mock_hass, "entry_a", "test_user", "test_password", mock_session
    )
    latest = device.ingest_power_planner(
        {"RETURN_CD": "00", "F_AP_QT": "12", "ST_TIME": "2026-12-01 23:00"},
        now=FIXED_NOW,
    )
    assert latest.observed_at == FIXED_NOW
    device.ingest_power_planner(
        {"RETURN_CD": "00", "F_AP_QT": "11"},
        observed_at=FIXED_NOW - timedelta(minutes=1),
    )
    assert device.get_current_usage() == 12
    assert device.last_power_planner == latest


def test_device_ingest_merges_existing_usage_info(mock_hass, mock_session):
    device = KepcoDevice(mock_hass, "entry_1", "user1", "pw1", mock_session)
    assert device.is_power_planner_stale(now=FIXED_NOW) is True

    device.data = {
        "usage_info": {
            "SESS_CUSTNO": "TEST-CUST-001",
            "result": {"BILL_LAST_MONTH": "31000"},
        }
    }
    reading = device.ingest_power_planner(
        VALID_WRAPPED_FIXTURE, observed_at="2026-12-01T13:45:00+00:00", now=FIXED_NOW
    )

    assert reading.current_usage_kwh == pytest.approx(248.6)
    assert device.get_current_usage() == pytest.approx(248.6)
    # PREDICT_TOT is a predicted kWh figure, never the predicted bill (KRW).
    assert device.get_predicted_bill() is None
    assert device.data["usage_info"]["result"]["PREDICT_KWH"] == pytest.approx(42500.0)
    assert device.get_last_month_bill() == "31000"
    assert device.data["usage_info"]["SESS_CUSTNO"] == "TEST-CUST-001"
    assert device.data["usage_info"]["result"]["BILL_LEVEL"] == 2
    assert device.data["power_planner"]["EVENING_RATE"] == pytest.approx(34.5)
    assert device.is_power_planner_stale(now=FIXED_NOW) is False
    assert (
        device.is_power_planner_stale(
            now=FIXED_NOW + timedelta(hours=3), max_age=timedelta(hours=2)
        )
        is True
    )


@pytest.mark.asyncio
async def test_service_registration_ingest_errors_and_unload(mock_hass, mock_session):
    registered = {}

    def register(domain, service, handler, schema=None):
        registered[(domain, service)] = (handler, schema)

    def remove(domain, service):
        registered.pop((domain, service), None)

    mock_hass.data = {}
    mock_hass.services = MagicMock()
    mock_hass.services.async_register.side_effect = register
    mock_hass.services.async_remove.side_effect = remove

    device = KepcoDevice(mock_hass, "entry_a", "user1", "pw1", mock_session)
    coordinator = MagicMock()
    mock_hass.data[DOMAIN] = {"entry_a": {"device": device, "coordinator": coordinator}}

    async_register_kepco_services(mock_hass, "entry_a")
    assert (DOMAIN, SERVICE_INGEST_POWER_PLANNER) in registered
    handler, _ = registered[(DOMAIN, SERVICE_INGEST_POWER_PLANNER)]

    call = ServiceCall(
        mock_hass,
        DOMAIN,
        SERVICE_INGEST_POWER_PLANNER,
        {"payload": VALID_WRAPPED_FIXTURE, "observed_at": "2026-12-01T13:50:00Z"},
    )
    await handler(call)
    coordinator.async_set_updated_data.assert_called_once_with(device.data)
    assert device.get_current_usage() == pytest.approx(248.6)

    async_register_kepco_services(mock_hass, "entry_b")
    with pytest.raises(ServiceValidationError, match="Specify config_entry_id"):
        await handler(call)
    coordinator.async_set_updated_data.assert_called_once()
    async_unregister_kepco_services(mock_hass, "entry_b")

    bad_entry_call = ServiceCall(
        mock_hass,
        DOMAIN,
        SERVICE_INGEST_POWER_PLANNER,
        {"payload": VALID_WRAPPED_FIXTURE, "config_entry_id": "missing"},
    )
    with pytest.raises(ServiceValidationError):
        await handler(bad_entry_call)

    auth_err_call = ServiceCall(
        mock_hass,
        DOMAIN,
        SERVICE_INGEST_POWER_PLANNER,
        {"payload": {"error": "WS_BLOCKED"}},
    )
    with pytest.raises(HomeAssistantError):
        await handler(auth_err_call)

    invalid_payload_call = ServiceCall(
        mock_hass,
        DOMAIN,
        SERVICE_INGEST_POWER_PLANNER,
        {"payload": {"RETURN_CD": "99"}},
    )
    with pytest.raises(ServiceValidationError):
        await handler(invalid_payload_call)

    async_unregister_kepco_services(mock_hass, "entry_a")
    assert (DOMAIN, SERVICE_INGEST_POWER_PLANNER) not in registered


@pytest.mark.asyncio
@pytest.mark.parametrize(("offset", "expected_usage"), [(-1, 248.6), (1, "300.5")])
async def test_latest_usage_survives_legacy_refresh(
    mock_hass, mock_session, offset, expected_usage
):
    device = KepcoDevice(mock_hass, "entry_1", "user1", "pw1", mock_session)
    device.ingest_power_planner(VALID_WRAPPED_FIXTURE, now=FIXED_NOW)

    device.api_client = AsyncMock()
    device.api_client.async_get_recent_usage.return_value = {
        "result": {
            "F_AP_QT": "300.5",
            "ST_TIME": (FIXED_NOW + timedelta(minutes=offset)).isoformat(),
        }
    }
    device.api_client.async_get_usage_info.return_value = {
        "SESS_CUSTNO": "TEST-CUST-001",
        "result": {"F_AP_QT": "300.5", "PREDICT_TOTAL_CHARGE_REV": "51000"},
    }

    await device.async_update()

    assert device.available is True
    assert device.get_current_usage() == expected_usage
    assert device.get_predicted_bill() == "51000"
    assert device.data["power_planner"]["MORNING_RATE"] == pytest.approx(18.5)


@pytest.mark.asyncio
async def test_legacy_update_failure_falls_back_to_fresh_power_planner(
    mock_hass, mock_session
):
    device = KepcoDevice(mock_hass, "entry_1", "user1", "pw1", mock_session)
    device.ingest_power_planner(VALID_WRAPPED_FIXTURE, now=datetime.now(UTC))

    device.api_client = AsyncMock()
    device.api_client.async_get_recent_usage.side_effect = KepcoApiError(
        "pp.kepco.co.kr unavailable"
    )

    await device.async_update()
    assert device.available is True
    assert device.get_current_usage() == pytest.approx(248.6)

    device.api_client.async_get_recent_usage.side_effect = RuntimeError("timeout")
    await device.async_update()
    assert device.available is True
    assert device.get_current_usage() == pytest.approx(248.6)


@pytest.mark.asyncio
async def test_legacy_update_failure_raises_when_power_planner_is_stale(
    mock_hass, mock_session
):
    device = KepcoDevice(mock_hass, "entry_1", "user1", "pw1", mock_session)
    stale_ts = datetime.now(UTC) - timedelta(hours=5)
    device.ingest_power_planner(VALID_WRAPPED_FIXTURE, observed_at=stale_ts)
    assert device.available is False

    device.api_client = AsyncMock()
    device.api_client.async_get_recent_usage.side_effect = KepcoApiError("down")

    with pytest.raises(UpdateFailed):
        await device.async_update()
    assert device.available is False


@pytest.mark.asyncio
async def test_webhook_registration_ingest_errors_and_unload(mock_hass, mock_session):
    from homeassistant.components import webhook
    from homeassistant.config_entries import ConfigEntry

    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "kepco_wh_entry"
    entry.data = {"service": "kepco", "username": "user1"}
    entry.options = {}

    def _update_entry(target, *, data=None, **kwargs):
        if data is not None:
            target.data = data

    mock_hass.config_entries.async_update_entry = MagicMock(side_effect=_update_entry)

    device = KepcoDevice(mock_hass, entry.entry_id, "user1", "pw1", mock_session)
    coordinator = MagicMock()
    mock_hass.data[DOMAIN] = {
        entry.entry_id: {"device": device, "coordinator": coordinator}
    }

    webhook_id = async_register_kepco_webhook(mock_hass, entry)
    assert webhook_id
    assert entry.data[CONF_WEBHOOK_ID] == webhook_id
    # Re-calling ensure reuses the persisted webhook_id
    assert ensure_kepco_webhook_id(mock_hass, entry) == webhook_id

    handler = mock_hass.data[webhook.DOMAIN][webhook_id]["handler"]

    # 1. Valid wrapped JSON -> 200
    req_ok = MagicMock()
    req_ok.json = AsyncMock(return_value=VALID_WRAPPED_FIXTURE)
    resp_ok = await handler(mock_hass, webhook_id, req_ok)
    assert resp_ok.status == 200
    body_ok = json.loads(resp_ok.text)
    assert body_ok["ok"] is True
    assert device.get_current_usage() == pytest.approx(248.6)
    coordinator.async_set_updated_data.assert_called_once_with(device.data)

    # 2. Invalid/empty body -> 400
    req_empty = MagicMock()
    req_empty.json = AsyncMock(side_effect=ValueError("bad json"))
    req_empty.text = AsyncMock(return_value="   ")
    resp_empty = await handler(mock_hass, webhook_id, req_empty)
    assert resp_empty.status == 400

    # 3. Invalid powerPlanner payload -> 400
    req_bad = MagicMock()
    req_bad.json = AsyncMock(return_value={"RETURN_CD": "99", "F_AP_QT": "10"})
    resp_bad = await handler(mock_hass, webhook_id, req_bad)
    assert resp_bad.status == 400

    # 4. Auth/blocked payload -> 401
    req_auth = MagicMock()
    req_auth.json = AsyncMock(return_value={"error": "WS_BLOCKED"})
    resp_auth = await handler(mock_hass, webhook_id, req_auth)
    assert resp_auth.status == 401

    # 5. Entry unloaded -> 503
    mock_hass.data[DOMAIN].pop(entry.entry_id)
    resp_gone = await handler(mock_hass, webhook_id, req_ok)
    assert resp_gone.status == 503

    # 6. Unregister removes handler cleanly
    async_unregister_kepco_webhook(mock_hass, webhook_id)
    assert webhook_id not in mock_hass.data[webhook.DOMAIN]


@pytest.mark.asyncio
async def test_config_flow_kepco_allows_maintenance_and_options_rotates_webhook(
    mock_hass,
):
    from unittest.mock import patch

    from homeassistant.config_entries import ConfigEntry

    from custom_components.korea_incubator.config_flow import (
        KoreaConfigFlow,
        KoreaOptionsFlow,
    )

    flow = KoreaConfigFlow()
    flow.hass = mock_hass
    flow.context = {"source": "user"}
    flow.async_set_unique_id = AsyncMock()
    flow._abort_if_unique_id_configured = MagicMock()

    mock_client = MagicMock()
    mock_client.async_login = AsyncMock(return_value=False)
    mock_client.last_error = "KEPCO service is under maintenance"
    mock_client.last_error_transient = True

    with (
        patch("custom_components.korea_incubator.config_flow.curl_cffi.AsyncSession"),
        patch(
            "custom_components.korea_incubator.config_flow.KepcoApiClient",
            return_value=mock_client,
        ),
    ):
        result = await flow.async_step_kepco(
            {"username": "kepco_user", "password": "secret"}
        )

    assert result["type"] == "create_entry"
    assert result["data"]["service"] == "kepco"
    assert result["data"][CONF_WEBHOOK_ID]

    # Options flow displays webhook URL and regenerates on request
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "kepco_opt_entry"
    entry.data = dict(result["data"])
    entry.options = {}
    old_id = entry.data[CONF_WEBHOOK_ID]

    def _update_entry(target, *, data=None, **kwargs):
        if data is not None:
            target.data = data

    mock_hass.config_entries.async_update_entry = MagicMock(side_effect=_update_entry)
    mock_hass.config_entries.async_schedule_reload = MagicMock()

    opt_flow = KoreaOptionsFlow(entry)
    opt_flow.hass = mock_hass

    form = await opt_flow.async_step_init()
    assert form["type"] == "form"
    assert form["step_id"] == "kepco_options"
    assert old_id in form["description_placeholders"]["webhook_url"]

    done = await opt_flow.async_step_kepco_options({"regenerate_webhook": True})
    assert done["type"] == "create_entry"
    assert entry.data[CONF_WEBHOOK_ID] != old_id
    mock_hass.config_entries.async_schedule_reload.assert_called_once_with(
        entry.entry_id
    )


def test_parse_rejects_far_future_observed_at():
    """A far-future timestamp would shadow every later reading, so it is refused."""
    with pytest.raises(KepcoApiError, match="future"):
        parse_power_planner_payload(
            VALID_WRAPPED_FIXTURE,
            observed_at=(FIXED_NOW + timedelta(days=365)).isoformat(),
            now=FIXED_NOW,
        )
    # Small clock skew is tolerated.
    reading = parse_power_planner_payload(
        VALID_WRAPPED_FIXTURE,
        observed_at=(FIXED_NOW + timedelta(minutes=5)).isoformat(),
        now=FIXED_NOW,
    )
    assert reading.observed_at == FIXED_NOW + timedelta(minutes=5)
