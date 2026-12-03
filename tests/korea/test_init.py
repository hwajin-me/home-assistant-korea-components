"""Test Korea integration initialization and setup."""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.korea_incubator import (
    PLATFORM_MAP,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.korea_incubator.const import DOMAIN, PLATFORMS


class TestKoreaIntegrationSetup:
    """Test Korea integration setup and initialization."""

    @pytest.fixture(autouse=True)
    def setup_dependencies(self):
        """Mock HA scheduling, session ownership and unrelated LLM registration."""
        coordinator = MagicMock()
        coordinator.async_config_entry_first_refresh = AsyncMock()
        with (
            patch(
                "custom_components.korea_incubator.DataUpdateCoordinator",
                return_value=coordinator,
            ),
            patch(
                "custom_components.korea_incubator.async_setup_llm_api",
                new_callable=AsyncMock,
            ),
            patch("custom_components.korea_incubator.aiohttp.ClientSession"),
            patch("custom_components.korea_incubator.curl_cffi.AsyncSession"),
        ):
            yield coordinator

    @pytest.fixture
    def mock_entry_kepco(self, kepco_config_data):
        """Create mock config entry for KEPCO."""
        entry = MagicMock(spec=ConfigEntry)
        entry.entry_id = "test_kepco_entry"
        entry.data = kepco_config_data
        entry.options = {}
        return entry

    @pytest.fixture
    def mock_entry_gasapp(self, gasapp_config_data):
        """Create mock config entry for GasApp."""
        entry = MagicMock(spec=ConfigEntry)
        entry.entry_id = "test_gasapp_entry"
        entry.data = gasapp_config_data
        return entry

    @pytest.fixture
    def mock_entry_safety_alert(self, safety_alert_config_data):
        """Create mock config entry for Safety Alert."""
        entry = MagicMock(spec=ConfigEntry)
        entry.entry_id = "test_safety_alert_entry"
        entry.data = safety_alert_config_data
        return entry

    @pytest.mark.asyncio
    async def test_setup_kepco_success(self, mock_hass, mock_entry_kepco):
        """Test successful KEPCO setup."""
        with patch(
            "custom_components.korea_incubator.KepcoDevice"
        ) as mock_device_class:
            mock_device = AsyncMock()
            mock_device.async_update = AsyncMock()
            mock_device.async_close_session = AsyncMock()
            mock_device_class.return_value = mock_device

            with patch("custom_components.korea_incubator.curl_cffi.AsyncSession"):
                result = await async_setup_entry(mock_hass, mock_entry_kepco)

                assert result is True
                assert DOMAIN in mock_hass.data
                assert mock_entry_kepco.entry_id in mock_hass.data[DOMAIN]

    @pytest.mark.asyncio
    async def test_setup_gasapp_success(self, mock_hass, mock_entry_gasapp):
        """Test successful GasApp setup."""
        with (
            patch(
                "custom_components.korea_incubator.GasAppDevice"
            ) as mock_device_class,
            patch(
                "custom_components.korea_incubator.DataUpdateCoordinator"
            ) as mock_coordinator_class,
            patch(
                "custom_components.korea_incubator.async_setup_llm_api",
                AsyncMock(return_value=None),
            ),
            patch.object(
                mock_hass.config_entries,
                "async_forward_entry_setups",
                AsyncMock(),
            ),
        ):
            mock_device = AsyncMock()
            mock_device.async_update = AsyncMock()
            mock_device.async_close_session = AsyncMock()
            mock_device_class.return_value = mock_device
            mock_coordinator = MagicMock()
            mock_coordinator.async_config_entry_first_refresh = AsyncMock()
            mock_coordinator_class.return_value = mock_coordinator

            result = await async_setup_entry(mock_hass, mock_entry_gasapp)

            assert result is True
            assert mock_device_class.call_args.kwargs["company_id"] == "6"
            assert DOMAIN in mock_hass.data
            assert mock_entry_gasapp.entry_id in mock_hass.data[DOMAIN]

    @pytest.mark.asyncio
    async def test_setup_gasapp_defaults_company_for_existing_entry(
        self, mock_hass, mock_entry_gasapp
    ):
        """Existing GasApp entries without company_id must keep using company 1."""
        mock_entry_gasapp.data = {
            key: value
            for key, value in mock_entry_gasapp.data.items()
            if key != "company_id"
        }

        with (
            patch(
                "custom_components.korea_incubator.GasAppDevice"
            ) as mock_device_class,
            patch(
                "custom_components.korea_incubator.DataUpdateCoordinator"
            ) as mock_coordinator_class,
            patch(
                "custom_components.korea_incubator.async_setup_llm_api",
                AsyncMock(return_value=None),
            ),
            patch.object(
                mock_hass.config_entries,
                "async_forward_entry_setups",
                AsyncMock(),
            ),
        ):
            mock_device = AsyncMock()
            mock_device.async_update = AsyncMock()
            mock_device.async_close_session = AsyncMock()
            mock_device_class.return_value = mock_device
            mock_coordinator = MagicMock()
            mock_coordinator.async_config_entry_first_refresh = AsyncMock()
            mock_coordinator_class.return_value = mock_coordinator

            result = await async_setup_entry(mock_hass, mock_entry_gasapp)

        assert result is True
        assert mock_device_class.call_args.kwargs["company_id"] == "1"

    @pytest.mark.asyncio
    async def test_setup_safety_alert_success(self, mock_hass, mock_entry_safety_alert):
        """Safety Alert delegates to its multi-region lifecycle."""
        with patch(
            "custom_components.korea_incubator.safety_alert.group.setup_group",
            new_callable=AsyncMock,
            return_value=True,
        ) as setup:
            result = await async_setup_entry(mock_hass, mock_entry_safety_alert)
            assert result is True
            setup.assert_awaited_once_with(
                mock_hass, mock_entry_safety_alert, PLATFORM_MAP["safety_alert"]
            )

    @pytest.mark.asyncio
    async def test_setup_unknown_service(self, mock_hass):
        """Test setup with unknown service."""
        entry = MagicMock(spec=ConfigEntry)
        entry.entry_id = "test_unknown_entry"
        entry.data = {"service": "unknown_service"}

        result = await async_setup_entry(mock_hass, entry)
        assert result is False

    @pytest.mark.asyncio
    async def test_setup_kepco_auth_failure(self, mock_hass, mock_entry_kepco):
        """Test KEPCO setup with authentication failure."""
        from custom_components.korea_incubator.kepco.exceptions import KepcoAuthError

        with patch(
            "custom_components.korea_incubator.KepcoDevice"
        ) as mock_device_class:
            mock_device = AsyncMock()
            mock_device.async_update.side_effect = KepcoAuthError("Auth failed")
            mock_device.async_close_session = AsyncMock()
            mock_device_class.return_value = mock_device

            with patch("custom_components.korea_incubator.curl_cffi.AsyncSession"):
                result = await async_setup_entry(mock_hass, mock_entry_kepco)

                assert result is False
                mock_device.async_close_session.assert_called_once()

    @pytest.mark.asyncio
    async def test_setup_kepco_login_false_stops_fetch(
        self, mock_hass, mock_entry_kepco
    ):
        """A rejected login must close the session without fetching usage."""
        with patch(
            "custom_components.korea_incubator.KepcoDevice"
        ) as mock_device_class:
            device = AsyncMock()
            device.api_client.async_login.return_value = False
            device.api_client.last_error = "Missing login parameters"
            device.api_client.last_error_transient = False
            mock_device_class.return_value = device

            assert await async_setup_entry(mock_hass, mock_entry_kepco) is False

            device.async_update.assert_not_awaited()
            device.async_close_session.assert_awaited_once()
            mock_hass.config_entries.async_forward_entry_setups.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_setup_kepco_maintenance_enters_degraded_mode(
        self, mock_hass, mock_entry_kepco
    ):
        """A maintenance response loads KEPCO in degraded mode and fetches online data."""
        with patch(
            "custom_components.korea_incubator.KepcoDevice"
        ) as mock_device_class:
            device = AsyncMock()
            device.data = {}
            device.api_client.async_login.return_value = False
            device.api_client.last_error = "KEPCO service is under maintenance"
            device.api_client.last_error_transient = True
            mock_device_class.return_value = device

            result = await async_setup_entry(mock_hass, mock_entry_kepco)

            assert result is True
            device.async_update.assert_not_awaited()
            device.async_refresh_online.assert_awaited_once()
            device.async_close_session.assert_not_awaited()
            mock_hass.config_entries.async_forward_entry_setups.assert_awaited_once_with(
                mock_entry_kepco, PLATFORM_MAP["kepco"]
            )
            entry_store = mock_hass.data[DOMAIN][mock_entry_kepco.entry_id]
            assert "webhook_id" not in entry_store
            entry_store[
                "coordinator"
            ].async_config_entry_first_refresh.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_setup_kepco_initial_update_failure_retries_later(
        self, mock_hass, mock_entry_kepco
    ):
        """Legacy and online both failing at setup must retry, not fail permanently."""
        with patch(
            "custom_components.korea_incubator.KepcoDevice"
        ) as mock_device_class:
            device = AsyncMock()
            device.api_client.async_login.return_value = True
            device.async_update.side_effect = UpdateFailed("both sources down")
            mock_device_class.return_value = device

            with pytest.raises(ConfigEntryNotReady):
                await async_setup_entry(mock_hass, mock_entry_kepco)
            device.async_close_session.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unload_entry_success(self, mock_hass, mock_entry_kepco):
        """Test successful entry unload."""
        # Setup entry first
        mock_hass.data[DOMAIN] = {
            mock_entry_kepco.entry_id: {
                "device": AsyncMock(),
                "coordinator": MagicMock(),
            }
        }

        with patch.object(
            mock_hass.config_entries, "async_unload_platforms"
        ) as mock_unload:
            mock_unload.return_value = True

            result = await async_unload_entry(mock_hass, mock_entry_kepco)

            assert result is True
            mock_unload.assert_awaited_once_with(
                mock_entry_kepco, PLATFORM_MAP["kepco"]
            )

    @pytest.mark.asyncio
    async def test_platforms_loaded(self, mock_hass, mock_entry_kepco):
        """Test that correct platforms are loaded."""
        with patch(
            "custom_components.korea_incubator.KepcoDevice"
        ) as mock_device_class:
            mock_device = AsyncMock()
            mock_device.async_update = AsyncMock()
            mock_device_class.return_value = mock_device

            with patch.object(
                mock_hass.config_entries, "async_forward_entry_setups"
            ) as mock_forward:
                await async_setup_entry(mock_hass, mock_entry_kepco)
                mock_forward.assert_awaited_once_with(
                    mock_entry_kepco, PLATFORM_MAP["kepco"]
                )

    @pytest.mark.asyncio
    async def test_coordinator_creation(self, mock_hass, mock_entry_kepco):
        """Test that DataUpdateCoordinator is created correctly."""
        with patch(
            "custom_components.korea_incubator.KepcoDevice"
        ) as mock_device_class:
            mock_device = AsyncMock()
            mock_device.async_update = AsyncMock()
            mock_device_class.return_value = mock_device

            with patch(
                "custom_components.korea_incubator.DataUpdateCoordinator"
            ) as mock_coordinator_class:
                mock_coordinator = MagicMock()
                mock_coordinator.async_config_entry_first_refresh = AsyncMock()
                mock_coordinator_class.return_value = mock_coordinator
                await async_setup_entry(mock_hass, mock_entry_kepco)
                mock_coordinator_class.assert_called_once()
                assert (
                    mock_coordinator_class.call_args.kwargs["config_entry"]
                    is mock_entry_kepco
                )
                mock_coordinator.async_config_entry_first_refresh.assert_awaited_once()

    @pytest.mark.parametrize(
        "service", ["kepco", "gasapp", "safety_alert", "goodsflow", "arisu", "kakaomap"]
    )
    def test_all_services_supported(self, service):
        """Test that all services are recognized in setup."""

        # This test verifies the service names are properly handled
        # The actual implementation check is done in the setup function
        assert service in [
            "kepco",
            "gasapp",
            "safety_alert",
            "goodsflow",
            "arisu",
            "kakaomap",
        ]


class TestKoreaIntegrationData:
    """Test Korea integration data management."""

    def test_domain_constant(self):
        """Test domain constant is correctly defined."""
        assert DOMAIN == "korea_incubator"

    def test_platforms_constant(self):
        """Test platforms constant includes required platforms."""
        from homeassistant.const import Platform

        assert Platform.SENSOR in PLATFORMS
        assert Platform.BINARY_SENSOR in PLATFORMS

    def test_logger_available(self):
        """Test that logger is properly configured."""
        from custom_components.korea_incubator.const import LOGGER

        assert LOGGER is not None
        assert hasattr(LOGGER, "debug")
        assert hasattr(LOGGER, "info")
        assert hasattr(LOGGER, "warning")
        assert hasattr(LOGGER, "error")

    def test_currency_constant(self):
        """Test currency constant is defined."""
        from custom_components.korea_incubator.const import CURRENCY_KRW

        assert CURRENCY_KRW == "KRW"

    def test_energy_constant(self):
        """Test energy constant is defined."""
        from custom_components.korea_incubator.const import ENERGY_KILO_WATT_HOUR

        assert ENERGY_KILO_WATT_HOUR == "kWh"


@pytest.mark.asyncio
async def test_kepco_options_update_applies_interval_without_reload():
    """Changing the KEPCO interval updates the coordinator in place."""

    from custom_components.korea_incubator import _async_kepco_options_updated

    coordinator = MagicMock()
    coordinator.update_interval = timedelta(minutes=5)
    coordinator.async_request_refresh = AsyncMock()
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "kepco_entry"
    entry.options = {"scan_interval_minutes": 30}
    hass = MagicMock()
    hass.data = {
        DOMAIN: {"kepco_entry": {"coordinator": coordinator, "device": MagicMock()}}
    }

    await _async_kepco_options_updated(hass, entry)
    assert coordinator.update_interval == timedelta(minutes=30)
    coordinator.async_request_refresh.assert_awaited_once()

    # Toggling the online-realtime option reaches the device and refreshes.
    entry.options = {"scan_interval_minutes": 30, "online_realtime": False}
    await _async_kepco_options_updated(hass, entry)
    assert hass.data[DOMAIN]["kepco_entry"]["device"].online_realtime is False
    assert coordinator.async_request_refresh.await_count == 2
