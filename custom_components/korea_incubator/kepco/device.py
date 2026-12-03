from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

import aiohttp
from curl_cffi import AsyncSession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import UpdateFailed

from ..const import DOMAIN, LOGGER
from ..utils import parse_date_value
from .api import KepcoApiClient
from .exceptions import KepcoApiError, KepcoAuthError
from .online import KepcoOnlineClient
from .power_planner import (
    DEFAULT_POWER_PLANNER_MAX_AGE,
    PowerPlannerReading,
    parse_power_planner_payload,
)


class KepcoDevice:
    def __init__(
        self,
        hass,
        entry_id: str,
        username: str,
        password: str,
        session: aiohttp.ClientSession | AsyncSession,
    ):
        self.hass = hass
        self.entry_id = entry_id
        self.username = username
        self.password = password
        self.session = session
        self.api_client = KepcoApiClient(self.session)
        self.api_client.set_credentials(
            username, password
        )  # Set credentials for re-auth

        self._name = f"한전 ({username})"
        self._unique_id = f"kepco_{username}"
        self._legacy_available = False
        self.data = {}  # 초기화 추가
        self.online_client: KepcoOnlineClient | None = None
        self.last_power_planner: PowerPlannerReading | None = None

    @property
    def unique_id(self) -> str:
        return self._unique_id

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._unique_id)},
            name=self._name,
            manufacturer="한국전력공사",
            model="KEPCO",
            configuration_url="https://pp.kepco.co.kr",
        )

    @property
    def available(self) -> bool:
        return self._legacy_available or not self.is_power_planner_stale()

    async def async_update(self):
        """Fetch data from KEPCO API; fall back to online powerPlanner data."""
        try:
            recent_usage = await self.api_client.async_get_recent_usage()
            usage_info = await self.api_client.async_get_usage_info()
            if self.last_power_planner is not None:
                recent_usage = self._select_recent_usage(recent_usage, self.last_power_planner)
            existing_pp = self.data.get("power_planner")
            self.data = {
                "recent_usage": recent_usage,
                "usage_info": usage_info,
            }
            if isinstance(existing_pp, dict):
                self.data["power_planner"] = existing_pp
            self._legacy_available = True
            self._last_update_success = datetime.now()
            LOGGER.debug("KEPCO data updated successfully")
        except KepcoAuthError as err:
            self._legacy_available = False
            await self._try_online_power_planner()
            if self.is_power_planner_stale():
                LOGGER.error(
                    f"Authentication error updating KEPCO data: {err}"
                )
                raise UpdateFailed(f"Authentication error: {err}") from err
            LOGGER.warning(
                f"KEPCO auth error; using cached powerPlanner data: {err}"
            )
        except KepcoApiError as err:
            self._legacy_available = False
            await self._try_online_power_planner()
            if self.is_power_planner_stale():
                LOGGER.warning(
                    f"KEPCO API error updating data: {err}"
                )
                raise UpdateFailed(f"KEPCO API error: {err}") from err
            LOGGER.warning(f"KEPCO API error; using cached powerPlanner data: {err}")
        except Exception as err:
            self._legacy_available = False
            # Keep the traceback reachable: this branch can hide parser bugs.
            LOGGER.debug("Unexpected KEPCO legacy update error", exc_info=True)
            await self._try_online_power_planner()
            if self.is_power_planner_stale():
                LOGGER.error("Error updating KEPCO data (%s)", type(err).__name__)
                raise UpdateFailed("Error communicating with KEPCO API") from None
            LOGGER.warning(
                "KEPCO communication error; using cached powerPlanner data"
            )

    async def async_refresh_online(self) -> bool:
        """Refresh from online.kepco.co.kr only; True when fresh data is held."""
        await self._try_online_power_planner()
        return not self.is_power_planner_stale()

    async def _try_online_power_planner(self) -> None:
        """Best-effort online.kepco.co.kr powerPlanner fallback."""
        if self.online_client is None:
            self.online_client = KepcoOnlineClient(
                self.session, self.username, self.password
            )
        if self.online_client.login_rejected:
            LOGGER.debug("KEPCO online fallback skipped: credentials were rejected")
            return
        try:
            if not self.online_client.logged_in and not await self.online_client.async_login():
                LOGGER.warning("KEPCO online login failed; no fallback")
                return
            payload = await self.online_client.async_get_power_planner()
            self.ingest_power_planner(payload)
            LOGGER.info("KEPCO online powerPlanner refreshed")
        except KepcoAuthError as err:
            LOGGER.warning("KEPCO online fallback auth/WAF error: %s", err)
        except KepcoApiError as err:
            LOGGER.warning("KEPCO online fallback error: %s", err)
        except Exception as err:
            LOGGER.warning("KEPCO online fallback failed (%s)", type(err).__name__)
            LOGGER.debug("KEPCO online fallback traceback", exc_info=True)

    def _select_recent_usage(self, legacy: dict, reading: PowerPlannerReading) -> dict:
        """Keep the newest timestamped usage sample from the two sources."""
        result = legacy.get("result") if isinstance(legacy, dict) else None
        if isinstance(result, dict) and result.get("F_AP_QT") not in (None, ""):
            measured = parse_date_value(result.get("ST_TIME"))
            if measured is not None and measured >= reading.observed_at:
                return legacy
            if measured is None and reading.is_stale():
                return legacy
        return reading.to_kepco_data()["recent_usage"]

    def get_current_usage(self):
        """현재 사용량 조회"""
        try:
            return self.data.get("recent_usage", {}).get("result", {}).get("F_AP_QT")
        except (KeyError, AttributeError):
            return None

    def get_last_month_bill(self):
        """지난달 요금 조회"""
        try:
            return (
                self.data.get("usage_info", {}).get("result", {}).get("BILL_LAST_MONTH")
            )
        except (KeyError, AttributeError):
            return None

    def get_predicted_bill(self):
        """예상 요금 조회"""
        try:
            return (
                self.data.get("usage_info", {})
                .get("result", {})
                .get("PREDICT_TOTAL_CHARGE_REV")
            )
        except (KeyError, AttributeError):
            return None

    def ingest_power_planner(
        self,
        payload: Mapping[str, Any] | str,
        *,
        observed_at: datetime | str | None = None,
        now: datetime | None = None,
    ) -> PowerPlannerReading:
        """Ingest a dma_powerPlanner payload from online.kepco.co.kr."""
        reading = parse_power_planner_payload(
            payload, observed_at=observed_at, now=now
        )
        if self.last_power_planner and reading.observed_at < self.last_power_planner.observed_at:
            return self.last_power_planner
        merged = reading.to_kepco_data()
        if self._legacy_available:
            merged["recent_usage"] = self._select_recent_usage(
                self.data.get("recent_usage", {}), reading
            )
        existing_usage = self.data.get("usage_info")
        if isinstance(existing_usage, dict):
            combined_usage = dict(existing_usage)
            existing_result = existing_usage.get("result")
            if isinstance(existing_result, dict):
                combined_result = dict(existing_result)
                combined_result.update(merged["usage_info"]["result"])
                combined_usage["result"] = combined_result
            else:
                combined_usage["result"] = merged["usage_info"]["result"]
            merged["usage_info"] = combined_usage

        self.data = {**self.data, **merged}
        self.last_power_planner = reading
        self._last_update_success = reading.observed_at
        return reading

    def is_power_planner_stale(
        self,
        *,
        now: datetime | None = None,
        max_age: timedelta = DEFAULT_POWER_PLANNER_MAX_AGE,
    ) -> bool:
        """Return True if no powerPlanner reading exists or it is older than max_age."""
        if self.last_power_planner is None:
            return True
        return self.last_power_planner.is_stale(now=now, max_age=max_age)

    async def async_close_session(self):
        """Close the aiohttp session."""
        if (
            self.session
            and isinstance(self.session, aiohttp.ClientSession)
            and not self.session.closed
        ) or isinstance(self.session, AsyncSession):
            await self.session.close()
            self.session = None
