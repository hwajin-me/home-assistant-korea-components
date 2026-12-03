"""Test KEPCO device with both mock and real scenarios."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.korea_incubator.kepco.device import KepcoDevice
from custom_components.korea_incubator.kepco.exceptions import (
    KepcoApiError,
    KepcoAuthError,
)
from custom_components.korea_incubator.utils import TZ_ASIA_SEOUL


class TestKepcoDeviceMock:
    """Test KEPCO device with mocked dependencies."""

    @pytest.fixture
    def mock_api_client(self):
        """Create mock API client."""
        return AsyncMock()

    @pytest.fixture
    async def kepco_device(self, mock_hass, mock_session, mock_api_client):
        """Create KEPCO device with mocked dependencies."""
        from curl_cffi import AsyncSession

        session = MagicMock(spec=AsyncSession)
        session.close = AsyncMock()
        device = KepcoDevice(
            mock_hass, "test_entry", "test_user", "test_password", session
        )
        device.api_client = mock_api_client
        yield device
        await device.async_close_session()

    def test_device_properties(self, kepco_device):
        """Test device basic properties."""
        assert kepco_device.unique_id == "kepco_test_user"
        assert kepco_device._name == "한전 (test_user)"
        assert kepco_device.available is False

        device_info = kepco_device.device_info
        assert device_info["name"] == "한전 (test_user)"
        assert device_info["manufacturer"] == "한국전력공사"
        assert device_info["model"] == "KEPCO"

    @pytest.mark.asyncio
    async def test_async_update_success(
        self, kepco_device, mock_api_client, kepco_mock_response
    ):
        """Test successful data update."""
        mock_api_client.async_get_recent_usage.return_value = kepco_mock_response[
            "recent_usage"
        ]
        mock_api_client.async_get_usage_info.return_value = kepco_mock_response[
            "usage_info"
        ]

        await kepco_device.async_update()

        assert kepco_device.data["recent_usage"] == kepco_mock_response["recent_usage"]
        assert kepco_device.data["usage_info"] == kepco_mock_response["usage_info"]
        assert kepco_device.available is True
        assert kepco_device._last_update_success is not None

    @pytest.mark.asyncio
    async def test_async_update_auth_error(self, kepco_device, mock_api_client):
        """Test update with authentication error."""
        mock_api_client.async_get_recent_usage.side_effect = KepcoAuthError(
            "Authentication failed"
        )

        with pytest.raises(UpdateFailed, match="Authentication error"):
            await kepco_device.async_update()

        assert kepco_device.available is False

    @pytest.mark.asyncio
    async def test_async_update_api_error_stops_second_request(
        self, kepco_device, mock_api_client
    ):
        """Outage on the first request must not trigger the second request."""
        mock_api_client.async_get_recent_usage.side_effect = KepcoApiError(
            "KEPCO service is under maintenance"
        )

        with pytest.raises(UpdateFailed, match="KEPCO API error.*maintenance"):
            await kepco_device.async_update()

        mock_api_client.async_get_usage_info.assert_not_called()
        assert kepco_device.available is False

    @pytest.mark.asyncio
    async def test_async_update_general_error(self, kepco_device, mock_api_client):
        """Test update with general error."""
        mock_api_client.async_get_recent_usage.side_effect = Exception("Network error")

        with pytest.raises(UpdateFailed, match="Error communicating with KEPCO API"):
            await kepco_device.async_update()

        assert kepco_device.available is False

    def test_get_current_usage(self, kepco_device, kepco_mock_response):
        """Test current usage retrieval."""
        kepco_device.data = kepco_mock_response

        usage = kepco_device.get_current_usage()
        assert usage == "123.45"

    def test_get_current_usage_no_data(self, kepco_device):
        """Test current usage with no data."""
        kepco_device.data = {}

        usage = kepco_device.get_current_usage()
        assert usage is None

    def test_get_last_month_bill(self, kepco_device, kepco_mock_response):
        """Test last month bill retrieval."""
        kepco_device.data = kepco_mock_response

        bill = kepco_device.get_last_month_bill()
        assert bill == "25000"

    def test_get_predicted_bill(self, kepco_device, kepco_mock_response):
        """Test predicted bill retrieval."""
        kepco_device.data = kepco_mock_response

        bill = kepco_device.get_predicted_bill()
        assert bill == "30000"

    @pytest.mark.asyncio
    async def test_async_close_session(self, kepco_device):
        """Test session closure."""
        session = kepco_device.session

        await kepco_device.async_close_session()

        session.close.assert_awaited_once()
        assert kepco_device.session is None

    @pytest.mark.asyncio
    async def test_async_close_session_already_closed(self, kepco_device):
        """Test session closure when already closed."""
        session = kepco_device.session
        await kepco_device.async_close_session()
        kepco_device.session = None

        await kepco_device.async_close_session()

        session.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_account_fallback_refresh_and_legacy_priority(
        self, kepco_device, mock_api_client
    ):
        device = kepco_device
        online = device.online_client = AsyncMock()
        online.login_rejected = False
        online.logged_in = True
        online.async_get_power_planner.return_value = {
            "dma_powerPlanner": {"RETURN_CD": "00", "F_AP_QT": "13"}
        }
        online.async_get_account_info.return_value = {
            "customer": {"SI_CUST_NO": "unit", "DC_L_CNTR_KIND": "주택용"},
            "cust_detail": {"DC_L_MR_DD": "10", "SI_BILL": "1,000", "SI_KWH": "123"},
        }
        mock_api_client.async_get_recent_usage.side_effect = KepcoApiError("down")
        await device.async_update()
        usage = device.data["usage_info"]
        assert usage["SESS_CUSTNO"] == "unit" and usage["SESS_CNTR_KND_NM"] == "주택용"
        assert usage["SESS_MR_ST_DT"] < usage["SESS_MR_END_DT"]
        assert device.get_last_month_bill() == 1000
        await device.async_update()
        online.async_get_account_info.assert_awaited_once()

        online.async_get_power_planner.side_effect = KepcoApiError("down")
        online.async_get_account_info.return_value["cust_detail"]["SI_BILL"] = "2000"
        device._account_fetched_at -= timedelta(hours=7)
        await device.async_update()
        assert device.get_last_month_bill() == 2000
        device._online_usage["SESS_MR_END_DT"] = "2000-01-01"
        await device.async_update()
        assert online.async_get_account_info.await_count == 3

        mock_api_client.async_get_recent_usage.side_effect = None
        mock_api_client.async_get_recent_usage.return_value = {}
        mock_api_client.async_get_usage_info.return_value = {
            "SESS_CUSTNO": "legacy",
            "SESS_CNTR_KND_NM": "",
            "result": {"BILL_LAST_MONTH": 0, "KWH_LAST_MONTH": None},
        }
        await device.async_update()
        usage = device.data["usage_info"]
        assert (
            usage["SESS_CUSTNO"] == "legacy" and usage["SESS_CNTR_KND_NM"] == "주택용"
        )
        assert usage["result"] == {"BILL_LAST_MONTH": 0, "KWH_LAST_MONTH": 123.0}

    @pytest.mark.asyncio
    async def test_online_account_replaces_stale_legacy_while_down(
        self, kepco_device, mock_api_client
    ):
        device = kepco_device
        mock_api_client.async_get_recent_usage.return_value = {}
        mock_api_client.async_get_usage_info.return_value = {
            "SESS_CUSTNO": "legacy",
            "SESS_MR_ST_DT": "2000-01-01",
            "SESS_MR_END_DT": "2000-01-31",
            "result": {"BILL_LAST_MONTH": 1},
        }
        await device.async_update()
        assert device.data["usage_info"]["SESS_MR_ST_DT"] == "2000-01-01"

        online = device.online_client = AsyncMock()
        online.login_rejected = False
        online.logged_in = True
        online.async_get_power_planner.return_value = {
            "dma_powerPlanner": {"RETURN_CD": "00", "F_AP_QT": "13"}
        }
        online.async_get_account_info.return_value = {
            "customer": {"SI_CUST_NO": "unit"},
            "cust_detail": {"DC_L_MR_DD": "10", "SI_BILL": "2,000"},
        }
        mock_api_client.async_get_recent_usage.side_effect = KepcoApiError("down")
        await device.async_update()
        usage = device.data["usage_info"]
        assert usage["SESS_MR_ST_DT"] != "2000-01-01"
        assert usage["SESS_CUSTNO"] == "unit"
        assert usage["result"]["BILL_LAST_MONTH"] == 2000

        # Legacy back up: its fresh values win again.
        mock_api_client.async_get_recent_usage.side_effect = None
        await device.async_update()
        usage = device.data["usage_info"]
        assert usage["SESS_MR_ST_DT"] == "2000-01-01"
        assert usage["SESS_CUSTNO"] == "legacy"
        assert usage["result"]["BILL_LAST_MONTH"] == 1

    @pytest.mark.asyncio
    async def test_online_bill_preview_fills_charges_and_period(
        self, kepco_device, mock_api_client
    ):
        device = kepco_device
        online = device.online_client = AsyncMock()
        online.login_rejected = False
        online.logged_in = True
        online.async_get_power_planner.return_value = {
            "dma_powerPlanner": {
                "RETURN_CD": "00",
                "F_AP_QT": "250.958",
                "PREDICT_TOT": "673.258",
            }
        }
        online.async_get_account_info.return_value = {
            "customer": {"SI_CUST_NO": "unit"},
            "cust_detail": {"DC_L_MR_DD": "10", "SI_BILL": "1,000"},
        }
        online.async_get_bill_preview.return_value = {
            "preview": {
                "ERR_CODE": "HXI001",
                "O_BILL_ST_YMD": "20261122",
                "O_BILL_END_YMD": "29991221",
                "O_REAL_REQ_BILL": "44120",
                "O_THMM_REQ_BILL": "168380",
                "O_THMM_USEKWH": "628",
                "O_BEF1_BILL": "198580",
                "O_BEF1_USEKWH": "700",
            }
        }
        mock_api_client.async_get_recent_usage.side_effect = KepcoApiError("down")
        await device.async_update()

        usage = device.data["usage_info"]
        result = usage["result"]
        # Preview beats the account-derived period and the last-bill figures.
        assert usage["SESS_MR_ST_DT"] == "2026-11-22"
        assert usage["SESS_MR_END_DT"] == "2999-12-21"
        assert result["TOTAL_CHARGE"] == 44120
        assert device.get_predicted_bill() == 168380
        # Preview projection wins over powerPlanner's PREDICT_TOT while legacy is down.
        assert result["PREDICT_KWH"] == 628
        assert device.get_last_month_bill() == 198580
        assert result["KWH_LAST_MONTH"] == 700
        assert usage["SESS_CUSTNO"] == "unit"

        # Throttled for 30 minutes, then refreshed.
        await device.async_update()
        online.async_get_bill_preview.assert_awaited_once()
        device._preview_fetched_at -= timedelta(minutes=31)
        await device.async_update()
        assert online.async_get_bill_preview.await_count == 2

    @staticmethod
    def _meter_online(device, read_at):
        online = device.online_client = AsyncMock()
        online.login_rejected = False
        online.logged_in = True
        online.async_get_power_planner.return_value = {
            "dma_powerPlanner": {"RETURN_CD": "00", "F_AP_QT": "250.958"}
        }
        online.async_get_account_info.return_value = {}
        meter = {
            "LAST_MR_YMD": read_at.strftime("%Y%m%d"),
            "LAST_MR_TIME": read_at.strftime("%H%M"),
        }
        online.async_get_bill_preview.return_value = {"meter": meter}
        online.async_get_meter_reading.return_value = meter
        return online

    @pytest.mark.asyncio
    async def test_online_usage_stamped_with_meter_reading_time(
        self, kepco_device, mock_api_client
    ):
        device = kepco_device
        read_at = (datetime.now(TZ_ASIA_SEOUL) - timedelta(minutes=50)).replace(
            second=0, microsecond=0
        )
        online = self._meter_online(device, read_at)
        mock_api_client.async_get_recent_usage.side_effect = KepcoApiError("down")
        await device.async_update()
        st_time = device.data["recent_usage"]["result"]["ST_TIME"]
        assert st_time == read_at.isoformat()
        # The preview's meter lookup is reused: no separate mdms call.
        online.async_get_meter_reading.assert_not_awaited()

        # Preview still fresh: the meter time comes from a standalone lookup.
        await device.async_update()
        online.async_get_meter_reading.assert_awaited_once()
        assert device.data["recent_usage"]["result"]["ST_TIME"] == st_time

    @pytest.mark.asyncio
    @pytest.mark.parametrize("offset", [timedelta(hours=4), timedelta(minutes=-30)])
    async def test_implausible_meter_time_keeps_fetch_time(
        self, kepco_device, mock_api_client, offset
    ):
        device = kepco_device
        self._meter_online(device, datetime.now(TZ_ASIA_SEOUL) - offset)
        mock_api_client.async_get_recent_usage.side_effect = KepcoApiError("down")
        await device.async_update()
        assert (
            device.data["recent_usage"]["result"]["ST_TIME"]
            == device.last_power_planner.observed_at.isoformat()
        )

    @pytest.mark.asyncio
    async def test_online_usage_fetched_even_when_legacy_is_healthy(
        self, kepco_device, mock_api_client
    ):
        """Legacy is hourly; the fresher online sample must win while it is up."""
        device = kepco_device
        old = (datetime.now(TZ_ASIA_SEOUL) - timedelta(hours=1)).isoformat()
        mock_api_client.async_get_recent_usage.return_value = {
            "result": {"F_AP_QT": "100", "ST_TIME": old}
        }
        mock_api_client.async_get_usage_info.return_value = {"result": {}}
        online = device.online_client = AsyncMock()
        online.login_rejected = False
        online.logged_in = True
        online.async_get_power_planner.return_value = {
            "dma_powerPlanner": {"RETURN_CD": "00", "F_AP_QT": "101.5"}
        }
        await device.async_update()
        online.async_get_power_planner.assert_awaited_once()
        assert (
            device.get_current_usage() == "101.5" or device.get_current_usage() == 101.5
        )

    @pytest.mark.asyncio
    async def test_online_realtime_off_skips_online_while_legacy_healthy(
        self, kepco_device, mock_api_client
    ):
        device = kepco_device
        device.online_realtime = False
        mock_api_client.async_get_recent_usage.return_value = {
            "result": {
                "F_AP_QT": "100",
                "ST_TIME": datetime.now(TZ_ASIA_SEOUL).isoformat(),
            }
        }
        mock_api_client.async_get_usage_info.return_value = {"result": {}}
        online = device.online_client = AsyncMock()
        online.login_rejected = False
        online.logged_in = True
        await device.async_update()
        online.async_get_power_planner.assert_not_awaited()

        mock_api_client.async_get_recent_usage.side_effect = KepcoApiError("down")
        online.async_get_power_planner.return_value = {
            "dma_powerPlanner": {"RETURN_CD": "00", "F_AP_QT": "7"}
        }
        await device.async_update()
        online.async_get_power_planner.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_meter_time_never_touches_legacy_sample(
        self, kepco_device, mock_api_client
    ):
        device = kepco_device
        self._meter_online(device, datetime.now(TZ_ASIA_SEOUL) - timedelta(minutes=5))
        mock_api_client.async_get_recent_usage.side_effect = KepcoApiError("down")
        await device.async_update()
        legacy_time = datetime.now(TZ_ASIA_SEOUL).isoformat()
        # Online has nothing newer this round, so the legacy sample is kept.
        device.online_client.async_get_power_planner.side_effect = KepcoApiError("x")
        mock_api_client.async_get_recent_usage.side_effect = None
        mock_api_client.async_get_recent_usage.return_value = {
            "result": {"F_AP_QT": "251", "ST_TIME": legacy_time}
        }
        await device.async_update()
        assert device.data["recent_usage"]["result"]["ST_TIME"] == legacy_time


class TestKepcoDeviceIntegration:
    """Integration tests for KEPCO device."""

    @pytest.fixture
    async def real_session(self):
        """Create real session for integration tests."""
        from curl_cffi import AsyncSession

        session = AsyncSession()
        yield session
        await session.close()

    @pytest.fixture
    def real_kepco_device(self, mock_hass, real_session):
        """Create KEPCO device with real session."""
        return KepcoDevice(
            mock_hass, "test_entry_id", "test_user", "test_password", real_session
        )

    @pytest.mark.integration
    async def test_real_device_update_auth_failure(self, real_kepco_device):
        """Test real device update with invalid credentials."""
        with pytest.raises(UpdateFailed):
            await real_kepco_device.async_update()

        assert real_kepco_device.available is False

    @pytest.mark.parametrize(
        "username,password",
        [
            ("", "password"),
            ("username", ""),
            (None, None),
        ],
    )
    def test_device_with_invalid_credentials(
        self, mock_hass, mock_session, username, password
    ):
        """Test device creation with invalid credentials."""
        device = KepcoDevice(mock_hass, "test_entry", username, password, mock_session)
        assert device.username == username
        assert device.password == password
        # Device should still be created but will fail on API calls

    def test_device_data_structure(self, mock_hass, mock_session, kepco_mock_response):
        """Test device data structure integrity."""
        kepco_device = KepcoDevice(
            mock_hass, "test_entry", "test_user", "test_password", mock_session
        )
        kepco_device.data = kepco_mock_response

        # Test data structure
        assert "recent_usage" in kepco_device.data
        assert "usage_info" in kepco_device.data
        assert "result" in kepco_device.data["recent_usage"]
        assert "result" in kepco_device.data["usage_info"]

        # Test required fields exist
        recent_result = kepco_device.data["recent_usage"]["result"]
        assert "F_AP_QT" in recent_result
        assert "ST_TIME" in recent_result

        usage_result = kepco_device.data["usage_info"]["result"]
        assert "BILL_LAST_MONTH" in usage_result
        assert "PREDICT_TOTAL_CHARGE_REV" in usage_result
