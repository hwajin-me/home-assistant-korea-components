"""Home Assistant service registration for KEPCO powerPlanner ingestion."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from ..const import DOMAIN
from .exceptions import KepcoApiError, KepcoAuthError

_LOGGER = logging.getLogger(__name__)

SERVICE_INGEST_POWER_PLANNER = "ingest_kepco_power_planner"
_ENTRIES_KEY = f"{DOMAIN}_kepco_entries"


def _resolve_entry_id(hass: HomeAssistant, requested: str | None) -> str:
    entries: set[str] = hass.data.get(_ENTRIES_KEY, set())
    if requested is not None:
        if requested not in entries:
            raise ServiceValidationError("Requested KEPCO config entry is not loaded")
        return requested
    if len(entries) > 1:
        raise ServiceValidationError(
            "Specify config_entry_id when multiple KEPCO entries are loaded"
        )
    entry_id = next(iter(entries), None)
    if entry_id is None:
        raise ServiceValidationError("No active KEPCO configuration is loaded")
    return entry_id


def async_register_kepco_services(hass: HomeAssistant, entry_id: str) -> None:
    """Register KEPCO ingestion service and track active config entries."""
    entries: set[str] = hass.data.setdefault(_ENTRIES_KEY, set())
    entries.add(entry_id)

    async def handle_ingest(call: ServiceCall) -> None:
        target_id = _resolve_entry_id(hass, call.data.get("config_entry_id"))
        store: dict[str, Any] | None = hass.data.get(DOMAIN, {}).get(target_id)
        if not store or "device" not in store or "coordinator" not in store:
            raise ServiceValidationError(
                f"KEPCO runtime state is unavailable for entry '{target_id}'"
            )

        device = store["device"]
        coordinator = store["coordinator"]
        payload = call.data["payload"]
        observed_at = call.data.get("observed_at")

        try:
            device.ingest_power_planner(payload, observed_at=observed_at)
        except KepcoAuthError as err:
            _LOGGER.warning("KEPCO powerPlanner auth error: %s", err)
            raise HomeAssistantError(str(err)) from err
        except KepcoApiError as err:
            _LOGGER.warning("KEPCO powerPlanner payload error: %s", err)
            raise ServiceValidationError(str(err)) from err

        coordinator.async_set_updated_data(device.data)

    hass.services.async_register(
        DOMAIN,
        SERVICE_INGEST_POWER_PLANNER,
        handle_ingest,
        schema=vol.Schema(
            {
                vol.Required("payload"): vol.Any(dict, str),
                vol.Optional("config_entry_id"): str,
                vol.Optional("observed_at"): str,
            }
        ),
    )


def async_unregister_kepco_services(hass: HomeAssistant, entry_id: str) -> None:
    """Remove entry tracking and unregister KEPCO service when last entry unloads."""
    entries: set[str] = hass.data.get(_ENTRIES_KEY, set())
    entries.discard(entry_id)
    if not entries:
        hass.data.pop(_ENTRIES_KEY, None)
        hass.services.async_remove(DOMAIN, SERVICE_INGEST_POWER_PLANNER)
