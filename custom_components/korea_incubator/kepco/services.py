"""Home Assistant service and webhook registration for KEPCO powerPlanner ingestion."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from aiohttp import web
from homeassistant.components import webhook
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from ..const import DOMAIN
from .exceptions import KepcoApiError, KepcoAuthError

_LOGGER = logging.getLogger(__name__)

SERVICE_INGEST_POWER_PLANNER = "ingest_kepco_power_planner"
CONF_WEBHOOK_ID = "webhook_id"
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


def ensure_kepco_webhook_id(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """Return the persisted KEPCO webhook ID for entry, generating one if absent."""
    existing = entry.data.get(CONF_WEBHOOK_ID) or getattr(entry, "options", {}).get(
        CONF_WEBHOOK_ID
    )
    if isinstance(existing, str) and existing.strip():
        return existing.strip()

    webhook_id = webhook.async_generate_id()
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_WEBHOOK_ID: webhook_id},
    )
    return webhook_id


def get_kepco_webhook_url(hass: HomeAssistant, webhook_id: str) -> str:
    """Return the full webhook URL when available, else its relative path."""
    try:
        return webhook.async_generate_url(hass, webhook_id)
    except (HomeAssistantError, KeyError, TypeError, ValueError):
        return webhook.async_generate_path(webhook_id)


def async_register_kepco_webhook(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """Register a per-entry Home Assistant webhook for KEPCO powerPlanner JSON."""
    webhook_id = ensure_kepco_webhook_id(hass, entry)
    entry_id = entry.entry_id

    async def handle_webhook(
        hass: HomeAssistant, _webhook_id: str, request: web.Request
    ) -> web.Response:
        store: dict[str, Any] | None = hass.data.get(DOMAIN, {}).get(entry_id)
        if not store or "device" not in store or "coordinator" not in store:
            return web.json_response(
                {"ok": False, "error": "KEPCO entry is not loaded"},
                status=503,
            )

        try:
            payload: Any = await request.json()
        except (ValueError, TypeError, RecursionError):
            return web.json_response(
                {"ok": False, "error": "Empty or invalid JSON payload"}, status=400
            )

        observed_at = (
            payload.get("observed_at") if isinstance(payload, dict) else None
        )
        device = store["device"]
        coordinator = store["coordinator"]

        try:
            reading = device.ingest_power_planner(payload, observed_at=observed_at)
        except KepcoAuthError as err:
            _LOGGER.warning("KEPCO webhook auth error: %s", err)
            return web.json_response({"ok": False, "error": str(err)}, status=401)
        except KepcoApiError as err:
            _LOGGER.warning("KEPCO webhook payload error: %s", err)
            return web.json_response({"ok": False, "error": str(err)}, status=400)

        coordinator.async_set_updated_data(device.data)
        return web.json_response(
            {"ok": True, "observed_at": reading.observed_at.isoformat()},
            status=200,
        )

    webhook.async_unregister(hass, webhook_id)
    webhook.async_register(
        hass,
        DOMAIN,
        "KEPCO powerPlanner",
        webhook_id,
        handle_webhook,
        local_only=False,
        allowed_methods=["POST"],
    )
    return webhook_id


def async_unregister_kepco_webhook(
    hass: HomeAssistant, webhook_id: str | None
) -> None:
    """Unregister a previously registered KEPCO webhook."""
    if webhook_id:
        webhook.async_unregister(hass, webhook_id)
