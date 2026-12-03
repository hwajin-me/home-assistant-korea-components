import asyncio
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

import aiohttp
from curl_cffi import AsyncSession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import UpdateFailed

from ..const import DOMAIN, LOGGER
from ..utils import TZ_ASIA_SEOUL, parse_date_value
from .api import KepcoApiClient
from .exceptions import KepcoApiError, KepcoAuthError
from .online import KepcoOnlineClient
from .online_account import (
    build_online_preview_info,
    build_online_usage_info,
    parse_meter_read_at,
)
from .power_planner import (
    DEFAULT_POWER_PLANNER_MAX_AGE,
    PowerPlannerReading,
    parse_power_planner_payload,
)

# Account data (customer, last bill) changes monthly; the bill preview follows
# the live meter, so it is refreshed more often.
ONLINE_ACCOUNT_TTL = timedelta(hours=6)
ONLINE_PREVIEW_TTL = timedelta(minutes=30)
# Use the meter's own reading time for the powerPlanner sample only when it is
# plausibly the same sample: not after the fetch and not hours older.
METER_TIME_MAX_LAG = timedelta(hours=3)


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
        self._online_usage: dict[str, Any] = {}
        self._account_fetched_at: datetime | None = None
        self._preview_usage: dict[str, Any] = {}
        self._preview_fetched_at: datetime | None = None
        self._meter_read_at: datetime | None = None
        self._online_fields: set[str] = set()
        # True: poll online.kepco.co.kr every update; False: only when legacy fails.
        self.online_realtime = True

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
        """Fetch legacy and online KEPCO data; either side may cover for the other."""
        # Legacy (hourly aggregates) and online (fresher powerPlanner) are
        # independent hosts: fetch them concurrently so one slow side does not
        # add to the other. The online side never raises.
        if self.online_realtime:
            legacy, _ = await asyncio.gather(
                self._fetch_legacy(),
                self._try_online_power_planner(),
                return_exceptions=True,
            )
        else:
            (legacy,) = await asyncio.gather(
                self._fetch_legacy(), return_exceptions=True
            )
            if isinstance(legacy, BaseException):
                await self._try_online_power_planner()
        if isinstance(legacy, BaseException):
            # Online ran while the previous legacy state still said "up": redo
            # the merge now that legacy is known to be down so it overrides.
            self._legacy_available = False
            self._merge_online_account()
        try:
            if isinstance(legacy, BaseException):
                raise legacy
            recent_usage, usage_info = legacy
            if self.last_power_planner is not None:
                recent_usage = self._select_recent_usage(
                    recent_usage, self.last_power_planner
                )
            existing_pp = self.data.get("power_planner")
            self.data = {
                "recent_usage": recent_usage,
                "usage_info": usage_info,
            }
            if isinstance(existing_pp, dict):
                self.data["power_planner"] = existing_pp
            self._legacy_available = True
            self._online_fields.clear()
            self._merge_online_account()
            self._last_update_success = datetime.now()
            LOGGER.debug("KEPCO data updated successfully")
        except KepcoAuthError as err:
            self._legacy_available = False
            if self.is_power_planner_stale():
                LOGGER.error(f"Authentication error updating KEPCO data: {err}")
                raise UpdateFailed(f"Authentication error: {err}") from err
            LOGGER.warning(f"KEPCO auth error; using cached powerPlanner data: {err}")
        except KepcoApiError as err:
            self._legacy_available = False
            if self.is_power_planner_stale():
                LOGGER.warning(f"KEPCO API error updating data: {err}")
                raise UpdateFailed(f"KEPCO API error: {err}") from err
            LOGGER.warning(f"KEPCO API error; using cached powerPlanner data: {err}")
        except Exception as err:
            self._legacy_available = False
            # Keep the traceback reachable: this branch can hide parser bugs.
            LOGGER.debug("Unexpected KEPCO legacy update error", exc_info=True)
            if self.is_power_planner_stale():
                LOGGER.error("Error updating KEPCO data (%s)", type(err).__name__)
                raise UpdateFailed("Error communicating with KEPCO API") from None
            LOGGER.warning("KEPCO communication error; using cached powerPlanner data")

    async def _fetch_legacy(self) -> tuple[dict, dict]:
        recent_usage = await self.api_client.async_get_recent_usage()
        usage_info = await self.api_client.async_get_usage_info()
        return recent_usage, usage_info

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
            if (
                not self.online_client.logged_in
                and not await self.online_client.async_login()
            ):
                LOGGER.warning("KEPCO online login failed; no fallback")
                return
            try:
                payload = await self.online_client.async_get_power_planner()
                self.ingest_power_planner(payload)
                LOGGER.info("KEPCO online powerPlanner refreshed")
            except Exception as err:
                LOGGER.warning(
                    "KEPCO online powerPlanner failed (%s)", type(err).__name__
                )
            await self._refresh_online_account()
            meter = await self._refresh_online_preview()
            await self._refresh_meter_time(meter)
        except KepcoAuthError as err:
            LOGGER.warning("KEPCO online fallback auth/WAF error: %s", err)
        except KepcoApiError as err:
            LOGGER.warning("KEPCO online fallback error: %s", err)
        except Exception as err:
            LOGGER.warning("KEPCO online fallback failed (%s)", type(err).__name__)
            LOGGER.debug("KEPCO online fallback traceback", exc_info=True)
        finally:
            self._merge_online_account()

    @staticmethod
    def _is_fresh(
        fetched_at: datetime | None, usage: Mapping, ttl: timedelta, now: datetime
    ) -> bool:
        """True while a cached online block is young and its period not over."""
        end = usage.get("SESS_MR_END_DT")
        return (
            fetched_at is not None
            and now - fetched_at <= ttl
            and (end is None or end >= now.date().isoformat())
        )

    async def _refresh_online_account(self) -> None:
        now = datetime.now(TZ_ASIA_SEOUL)
        if self._is_fresh(
            self._account_fetched_at, self._online_usage, ONLINE_ACCOUNT_TTL, now
        ):
            return
        assert self.online_client is not None
        try:
            info = await self.online_client.async_get_account_info()
            usage = build_online_usage_info(info, today=now.date())
        except Exception as err:
            LOGGER.debug("KEPCO online account refresh failed (%s)", type(err).__name__)
            return
        if usage:
            self._online_usage = usage
            self._account_fetched_at = now

    async def _refresh_online_preview(self) -> Mapping | None:
        """Refresh the current-period bill preview (bill so far, projection).

        Returns the meter reading fetched along the way, if any.
        """
        now = datetime.now(TZ_ASIA_SEOUL)
        if self._is_fresh(
            self._preview_fetched_at, self._preview_usage, ONLINE_PREVIEW_TTL, now
        ):
            return None
        assert self.online_client is not None
        try:
            bundle = await self.online_client.async_get_bill_preview()
            usage = build_online_preview_info(bundle)
        except Exception as err:
            LOGGER.debug("KEPCO online preview refresh failed (%s)", type(err).__name__)
            return None
        # Cache even an empty answer (e.g. apartments) so it is not re-asked
        # on every poll; a later success replaces it.
        self._preview_usage = usage
        self._preview_fetched_at = now
        meter = bundle.get("meter") if isinstance(bundle, Mapping) else None
        return meter if isinstance(meter, Mapping) and meter else None

    async def _refresh_meter_time(self, meter: Mapping | None) -> None:
        """Record when the meter was last read (reusing the preview's lookup)."""
        if meter is None:
            assert self.online_client is not None
            try:
                meter = await self.online_client.async_get_meter_reading()
            except Exception as err:
                LOGGER.debug(
                    "KEPCO online meter refresh failed (%s)", type(err).__name__
                )
                return
        read_at = parse_meter_read_at(meter)
        if read_at is not None:
            self._meter_read_at = read_at

    def _apply_meter_time(self) -> None:
        """Stamp the online usage sample with the meter's reading time."""
        reading, read_at = self.last_power_planner, self._meter_read_at
        if reading is None or read_at is None:
            return
        if not timedelta(0) <= reading.observed_at - read_at <= METER_TIME_MAX_LAG:
            return
        result = self.data.get("recent_usage", {}).get("result")
        # Only touch the sample that came from powerPlanner, never legacy's.
        if isinstance(result, dict) and result.get("ST_TIME") == (
            reading.observed_at.isoformat()
        ):
            result["ST_TIME"] = read_at.isoformat()

    def _online_overlay(self) -> dict[str, Any]:
        """Account fields deep-merged with the preview; the preview wins."""
        overlay = {**self._online_usage, **self._preview_usage}
        result = {
            **self._online_usage.get("result", {}),
            **self._preview_usage.get("result", {}),
        }
        if result:
            overlay["result"] = result
        return overlay

    def _merge_online_account(self) -> None:
        """Overlay online account fields.

        While legacy is up, only fill gaps (or refresh values this overlay put
        there); while it is down, online values replace stale legacy ones.
        """
        override = not self._legacy_available
        usage = self.data.get("usage_info")
        if not isinstance(usage, dict):
            usage = self.data["usage_info"] = {}
        result = usage.get("result")
        if not isinstance(result, dict):
            result = usage["result"] = {}
        self._apply_meter_time()
        overlay = self._online_overlay()
        for source, target in (
            (overlay, usage),
            (overlay.get("result", {}), result),
        ):
            for key, value in source.items():
                if key != "result" and (
                    override
                    or key in self._online_fields
                    or target.get(key) in (None, "")
                ):
                    target[key] = value
                    self._online_fields.add(key)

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
        reading = parse_power_planner_payload(payload, observed_at=observed_at, now=now)
        if (
            self.last_power_planner
            and reading.observed_at < self.last_power_planner.observed_at
        ):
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
        self._merge_online_account()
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
