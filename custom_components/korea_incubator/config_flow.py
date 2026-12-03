from __future__ import annotations

from typing import Any, Dict, Optional

import aiohttp
import curl_cffi
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_USERNAME, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult, AbortFlow

from .arisu.api import ArisuApiClient
from .animal_medical.config_flow import AnimalMedicalFlow
from .arisu.exceptions import ArisuAuthError, ArisuConnectionError, ArisuDataError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from .const import (
    CONF_ENTRY_TYPE,
    DOMAIN,
    ENTRY_AIRKOREA,
    ENTRY_CJ_ONE_DELIVERY,
    ENTRY_ANIMAL_MEDICAL,
    ENTRY_DH_LOTTERY,
    ENTRY_DISASTER,
    ENTRY_EARTHQUAKE,
    ENTRY_FUEL,
    ENTRY_GOODSFLOW,
    ENTRY_KEPCO,
    ENTRY_KAKAOMAP,
    ENTRY_KMA_WEATHER,
    ENTRY_PHARMACY,
    ENTRY_SAFETY_ALERT,
    ENTRY_SCHOOL,
    ENTRY_TRANSIT,
    ENTRY_WEATHER,
    LOGGER,
)

from .gasapp.api import GasAppApiClient
from .gasapp.exceptions import GasAppAuthError, GasAppConnectionError, GasAppDataError
from .goodsflow.api import GoodsFlowApiClient
from .goodsflow.exceptions import (
    GoodsFlowAuthError,
    GoodsFlowConnectionError,
    GoodsFlowDataError,
)
from .cj_one_delivery.api import AuthSession, CJOneDeliveryClient
from .cj_one_delivery.const import (
    CONF_AUTH_CODE,
    CONF_PHONE_NUMBER,
    CONF_SCAN_INTERVAL_MINUTES,
    DEFAULT_SCAN_INTERVAL_MINUTES,
    MAX_SCAN_INTERVAL_MINUTES,
    MIN_SCAN_INTERVAL_MINUTES,
)
from .cj_one_delivery.exceptions import CannotConnect, InvalidAuth
from .kakaomap.api import KakaoMapApiClient
from .kakaomap.coordinates import convert_coordinates, validate_coordinates
from .kakaomap.exceptions import KakaoMapConnectionError
from .kepco.api import KepcoApiClient
from .kepco.exceptions import KepcoAuthError
from .safety_alert.api import SafetyAlertApiClient
from .safety_alert.exceptions import SafetyAlertConnectionError
from .safety_alert.region_api import SafetyAlertRegionApiClient

from .pharmacy.config_flow import PharmacyFlow
from .public_data import configured_data_go_kr_api_key
from .reconfigure import ServiceReconfigureFlow
from .animal_medical.group_flow import MedicalGroupFlow


async def _kepco_online_rejects(session: Any, username: str, password: str) -> bool:
    """Return True only when online.kepco.co.kr explicitly rejects the credentials.

    Used while the legacy site is down so a degraded entry is not created with
    a wrong password. Network/WAF failures are not treated as a rejection.
    """
    from .kepco.online import KepcoOnlineClient

    online = KepcoOnlineClient(session, username, password)
    try:
        await online.async_login()
    except Exception:  # noqa: BLE001 - verification is best-effort
        LOGGER.debug("KEPCO online credential check unavailable", exc_info=True)
        return False
    return online.login_rejected


def _flow_error_message(error: Exception | str, fallback: str) -> str:
    """Return a concise API error suitable for a config-flow placeholder."""
    message = " ".join(str(error).split())
    if not message:
        message = fallback
    return message[:500]


class KoreaConfigFlow(
    MedicalGroupFlow,
    ServiceReconfigureFlow,
    PharmacyFlow,
    AnimalMedicalFlow,
    config_entries.ConfigFlow,
    domain=DOMAIN,
):
    """Handle a config flow for Korea integration."""

    VERSION = 1

    def __init__(self):
        """Initialize the config flow."""
        self._safety_alert_data = {}
        self._cj_phone_number = ""
        self._cj_auth_session: AuthSession | None = None
        self._animal_medical_data: dict[str, Any] = {}
        self._animal_medical_page = 1
        self._animal_medical_total = 0
        self._animal_medical_results: list[dict[str, Any]] = []

    def _data_go_kr_api_key_default(self, current_key: str = "") -> str:
        """Prefer this flow's value, otherwise reuse a saved portal key."""
        if current_key:
            return current_key
        return configured_data_go_kr_api_key(getattr(self, "hass", None))

    async def async_step_user(self, user_input: Optional[Dict[str, Any]] = None):
        """Handle the initial step."""
        self._remember_service_input("user", user_input)
        return self.async_show_menu(
            step_id="user",
            menu_options=[
                "kepco",
                "gasapp",
                "safety_alert",
                "goodsflow",
                "cj_one_delivery",
                "arisu",
                "kakaomap",
                "weather_warning",
                "transit",
                "fuel",
                "school",
                "disaster",
                "pharmacy",
                "animal_medical",
                "airkorea",
                "kma_weather",
                "earthquake",
                "dh_lottery",
            ],
        )

    async def async_step_dh_lottery(self, user_input: Optional[Dict[str, Any]] = None):
        """Configure a Donghaeng Lottery account."""
        self._remember_service_input("dh_lottery", user_input)
        errors: Dict[str, str] = {}
        if user_input is not None:
            from .lottery import LotteryClient, LotteryError

            client = LotteryClient(user_input[CONF_USERNAME], user_input[CONF_PASSWORD])
            try:
                await client.login()
                await client.balance()
            except LotteryError as err:
                LOGGER.warning("Donghaeng Lottery setup validation failed: %s", err)
                errors["base"] = "invalid_login"
            finally:
                await client.close()
            if not errors:
                await self.async_set_unique_id(
                    f"dh_lottery_{user_input[CONF_USERNAME]}"
                )
                self._check_service_unique_id()
                return self._finish_service_entry(
                    title=f"동행복권 ({user_input[CONF_USERNAME]})",
                    data={"service": ENTRY_DH_LOTTERY, **user_input},
                )
        return self._show_service_form(
            step_id="dh_lottery",
            data_schema=vol.Schema(
                {vol.Required(CONF_USERNAME): str, vol.Required(CONF_PASSWORD): str}
            ),
            errors=errors,
        )

    async def async_step_cj_one_delivery(
        self, user_input: Optional[Dict[str, Any]] = None
    ):
        """Send the CJ O-NE SMS verification code."""
        self._remember_service_input("cj_one_delivery", user_input)
        errors: Dict[str, str] = {}
        error_info: Dict[str, str] = {}
        if user_input is not None:
            self._cj_phone_number = user_input[CONF_PHONE_NUMBER]
            phone_number = "".join(
                char for char in self._cj_phone_number if char.isdigit()
            )
            if len(phone_number) not in (10, 11):
                errors[CONF_PHONE_NUMBER] = "invalid_phone_number"
                return self._show_service_form(
                    step_id="cj_one_delivery",
                    data_schema=vol.Schema({vol.Required(CONF_PHONE_NUMBER): str}),
                    errors=errors,
                    description_placeholders=error_info,
                )
            client = CJOneDeliveryClient(
                async_get_clientsession(self.hass), self._cj_phone_number
            )
            try:
                await client.async_send_verification_code()
            except CannotConnect as err:
                LOGGER.error("CJ O-NE verification request failed: %s", err)
                errors["base"] = "cannot_connect"
                error_info["error"] = str(err)
            else:
                return await self.async_step_cj_one_delivery_code()

        return self._show_service_form(
            step_id="cj_one_delivery",
            data_schema=vol.Schema({vol.Required(CONF_PHONE_NUMBER): str}),
            errors=errors,
            description_placeholders=error_info,
        )

    async def async_step_cj_one_delivery_code(
        self, user_input: Optional[Dict[str, Any]] = None
    ):
        """Verify the CJ O-NE SMS code."""
        self._remember_service_input("cj_one_delivery_code", user_input)
        errors: Dict[str, str] = {}
        error_info: Dict[str, str] = {}
        if user_input is not None:
            client = CJOneDeliveryClient(
                async_get_clientsession(self.hass), self._cj_phone_number
            )
            try:
                self._cj_auth_session = await client.async_verify_code(
                    user_input[CONF_AUTH_CODE]
                )
            except InvalidAuth as err:
                errors["base"] = "invalid_verification_code"
                error_info["error"] = str(err)
            except CannotConnect as err:
                LOGGER.error("CJ O-NE verification failed: %s", err)
                errors["base"] = "cannot_connect"
                error_info["error"] = str(err)
            else:
                phone_number = "".join(
                    char for char in self._cj_phone_number if char.isdigit()
                )
                await self.async_set_unique_id(f"cj_one_delivery_{phone_number}")
                self._check_service_unique_id()
                return await self.async_step_cj_one_delivery_options()

        return self._show_service_form(
            step_id="cj_one_delivery_code",
            data_schema=vol.Schema({vol.Required(CONF_AUTH_CODE): str}),
            errors=errors,
            description_placeholders=error_info,
        )

    async def async_step_cj_one_delivery_options(
        self, user_input: Optional[Dict[str, Any]] = None
    ):
        """Configure the polling interval."""
        self._remember_service_input("cj_one_delivery_options", user_input)
        if user_input is not None:
            auth_session = self._cj_auth_session
            if auth_session is None:
                return self.async_abort(reason="invalid_auth")
            return self._finish_service_entry(
                title=f"CJ대한통운 ({self._cj_phone_number})",
                data={
                    "service": ENTRY_CJ_ONE_DELIVERY,
                    CONF_PHONE_NUMBER: self._cj_phone_number,
                    "user_id": auth_session.user_id,
                    "access_token": auth_session.access_token,
                    "refresh_token": auth_session.refresh_token,
                },
                options=user_input,
            )

        return self._show_service_form(
            step_id="cj_one_delivery_options",
            data_schema=_cj_one_delivery_options_schema(),
        )

    async def async_step_kepco(self, user_input: Optional[Dict[str, Any]] = None):
        """Handle KEPCO configuration."""
        self._remember_service_input("kepco", user_input)
        errors: Dict[str, str] = {}
        error_info: Dict[str, str] = {}

        if user_input is not None:
            async with curl_cffi.AsyncSession(impersonate="chrome120") as session:
                client = KepcoApiClient(session)
                client.set_credentials(
                    user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
                )
                try:
                    logged_in = await client.async_login(
                        user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
                    )
                    if logged_in or client.last_error_transient:
                        from homeassistant.components import webhook
                        from .kepco.services import CONF_WEBHOOK_ID

                        if not logged_in:
                            LOGGER.warning(
                                "KEPCO legacy service unavailable during setup (%s); "
                                "creating entry in degraded/receive-only mode",
                                client.last_error or "temporarily unavailable",
                            )
                            if await _kepco_online_rejects(
                                session,
                                user_input[CONF_USERNAME],
                                user_input[CONF_PASSWORD],
                            ):
                                raise KepcoAuthError(
                                    "KEPCO online rejected the credentials"
                                )
                        unique_id = f"kepco_{user_input[CONF_USERNAME]}"
                        await self.async_set_unique_id(unique_id)
                        self._check_service_unique_id()

                        entry_data = dict(user_input)
                        entry_data["service"] = "kepco"
                        if not entry_data.get(CONF_WEBHOOK_ID):
                            entry_data[CONF_WEBHOOK_ID] = webhook.async_generate_id()
                        return self._finish_service_entry(
                            title=f"한전 ({user_input[CONF_USERNAME]})", data=entry_data
                        )
                    else:
                        errors["base"] = "auth"
                        error_info["error"] = _flow_error_message(
                            client.last_error or "", "Login returned false"
                        )
                except KepcoAuthError as e:
                    LOGGER.error(f"KEPCO login failed: {e}")
                    errors["base"] = "invalid_auth"
                    error_info["error"] = str(e)
                except AbortFlow:
                    raise
                except Exception as e:
                    LOGGER.error(f"KEPCO login failed: {e}")
                    errors["base"] = "unknown"
                    error_info["error"] = str(e)

        return self._show_service_form(
            step_id="kepco",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USERNAME): str,
                    vol.Required(CONF_PASSWORD): str,
                }
            ),
            errors=errors,
            description_placeholders=error_info,
        )

    async def async_step_gasapp(self, user_input: Optional[Dict[str, Any]] = None):
        """Handle GasApp configuration."""
        self._remember_service_input("gasapp", user_input)
        errors: Dict[str, str] = {}
        error_info: Dict[str, str] = {}

        if user_input is not None:
            async with aiohttp.ClientSession() as session:
                client = GasAppApiClient(session)
                client.set_credentials(
                    user_input["token"],
                    user_input["member_id"],
                    user_input["use_contract_num"],
                    company_id=user_input["company_id"],
                )
                try:
                    if await client.async_get_home_data() is not None:
                        unique_id = f"gasapp_{user_input['use_contract_num']}"
                        await self.async_set_unique_id(unique_id)
                        self._check_service_unique_id()

                        user_input["service"] = "gasapp"
                        return self._finish_service_entry(
                            title=f"가스앱 ({user_input['use_contract_num']})",
                            data=user_input,
                        )
                    else:
                        errors["base"] = "auth"
                        error_info["error"] = "Credential validation returned false"
                except GasAppAuthError as e:
                    LOGGER.error(f"GasApp authentication failed: {e}")
                    errors["base"] = "invalid_auth"
                    error_info["error"] = _flow_error_message(
                        e, "GasApp authentication failed"
                    )
                except GasAppConnectionError as e:
                    LOGGER.error(f"GasApp connection failed: {e}")
                    errors["base"] = "cannot_connect"
                    error_info["error"] = _flow_error_message(
                        e, "Could not connect to GasApp"
                    )
                except GasAppDataError as e:
                    LOGGER.error(f"GasApp response handling failed: {e}")
                    errors["base"] = "unknown"
                    error_info["error"] = _flow_error_message(
                        e, "GasApp returned an invalid response"
                    )
                except AbortFlow:
                    raise
                except Exception as e:
                    LOGGER.error(f"GasApp connection failed: {e}")
                    errors["base"] = "unknown"
                    error_info["error"] = _flow_error_message(
                        e, "Unexpected GasApp error"
                    )

        return self._show_service_form(
            step_id="gasapp",
            data_schema=vol.Schema(
                {
                    vol.Required("token"): str,
                    vol.Required("member_id"): str,
                    vol.Required("company_id", default="1"): str,
                    vol.Required("use_contract_num"): str,
                }
            ),
            errors=errors,
            description_placeholders=error_info,
        )

    async def async_step_goodsflow(self, user_input: Optional[Dict[str, Any]] = None):
        """Handle GoodsFlow configuration."""
        self._remember_service_input("goodsflow", user_input)
        errors: Dict[str, str] = {}
        error_info: Dict[str, str] = {}

        if user_input is not None:
            async with aiohttp.ClientSession() as session:
                client = GoodsFlowApiClient(session)
                client.set_token(user_input["token"])
                try:
                    response = await client.async_get_tracking_list(limit=1)
                    if response.get("success", True) is False:
                        errors["base"] = "invalid_auth"
                        error_info["error"] = _flow_error_message(
                            response.get("message")
                            or response.get("error")
                            or response,
                            "GoodsFlow rejected the token",
                        )
                    else:
                        await self.async_set_unique_id(
                            f"goodsflow_{user_input['token'][:8]}"
                        )
                        self._check_service_unique_id()
                        user_input["service"] = ENTRY_GOODSFLOW
                        return self._finish_service_entry(
                            title="굿스플로우 택배조회", data=user_input
                        )
                except GoodsFlowAuthError as err:
                    errors["base"] = "invalid_auth"
                    error_info["error"] = _flow_error_message(
                        err, "GoodsFlow authentication failed"
                    )
                except GoodsFlowConnectionError as err:
                    errors["base"] = "cannot_connect"
                    error_info["error"] = _flow_error_message(
                        err, "Could not connect to GoodsFlow"
                    )
                except GoodsFlowDataError as err:
                    errors["base"] = "unknown"
                    error_info["error"] = _flow_error_message(
                        err, "GoodsFlow returned an invalid response"
                    )
                except AbortFlow:
                    raise
                except Exception as err:
                    LOGGER.exception("Unexpected GoodsFlow setup error")
                    errors["base"] = "unknown"
                    error_info["error"] = _flow_error_message(
                        err, "Unexpected GoodsFlow error"
                    )

        return self._show_service_form(
            step_id="goodsflow",
            data_schema=vol.Schema({vol.Required("token"): str}),
            errors=errors,
            description_placeholders=error_info,
        )

    async def async_step_safety_alert(
        self, user_input: Optional[Dict[str, Any]] = None
    ):
        """Handle Safety Alert configuration - start with sido selection."""
        self._remember_service_input("safety_alert", user_input)
        errors: Dict[str, str] = {}
        error_info: Dict[str, str] = {}

        if user_input is not None:
            sido_code = user_input["sido_code"]
            sido_name = self._safety_alert_data.get("sido_options", {}).get(
                sido_code, sido_code
            )
            if self._safety_alert_data.get("sido_code") != sido_code:
                self._safety_alert_data = {
                    "sido_options": self._safety_alert_data.get("sido_options", {})
                }
            self._safety_alert_data["sido_code"] = sido_code
            self._safety_alert_data["sido_name"] = sido_name
            return await self.async_step_safety_alert_sgg()

        # Get sido list
        try:
            async with aiohttp.ClientSession() as session:
                region_client = SafetyAlertRegionApiClient(session)
                sido_list = await region_client.async_get_sido_list()

                if not sido_list:
                    errors["base"] = "no_regions_available"
                    error_info["error"] = "No sido data returned from API"
                else:
                    sido_options = {
                        region["code"]: region["name"] for region in sido_list
                    }
                    self._safety_alert_data["sido_options"] = sido_options

                    return self._show_service_form(
                        step_id="safety_alert",
                        data_schema=vol.Schema(
                            {
                                vol.Required("sido_code", default="1100000000"): vol.In(
                                    sido_options
                                ),
                            }
                        ),
                        errors=errors,
                        description_placeholders=error_info,
                    )

        except SafetyAlertConnectionError as e:
            LOGGER.error(f"Safety Alert region API failed: {e}")
            errors["base"] = "cannot_connect"
            error_info["error"] = str(e)
        except AbortFlow:
            raise
        except Exception as e:
            LOGGER.error(f"Safety Alert setup failed: {e}")
            errors["base"] = "unknown"
            error_info["error"] = str(e)

        return self._show_service_form(
            step_id="safety_alert",
            data_schema=vol.Schema(
                {
                    vol.Required("sido_code", default="1100000000"): str,
                }
            ),
            errors=errors,
            description_placeholders=error_info,
        )

    async def async_step_safety_alert_sgg(
        self, user_input: Optional[Dict[str, Any]] = None
    ):
        """Handle Safety Alert sgg (시군구) selection."""
        self._remember_service_input("safety_alert_sgg", user_input)
        errors: Dict[str, str] = {}

        if user_input is not None:
            sgg_code = user_input.get("sgg_code") or user_input.get("sgg_name", "")
            sgg_name = self._safety_alert_data.get("sgg_options", {}).get(
                sgg_code, sgg_code
            )
            if self._safety_alert_data.get("sgg_code") != sgg_code:
                for key in ("emd_code", "emd_name", "emd_options"):
                    self._safety_alert_data.pop(key, None)
            self._safety_alert_data["sgg_code"] = sgg_code
            self._safety_alert_data["sgg_name"] = sgg_name
            return await self.async_step_safety_alert_emd()

        sido_code = self._safety_alert_data.get("sido_code", "")
        sido_name = self._safety_alert_data.get("sido_name", "")

        region_client = SafetyAlertRegionApiClient()
        try:
            sgg_list = await region_client.async_get_sgg_list(sido_code)
        except (aiohttp.ClientError, TimeoutError, SafetyAlertConnectionError) as err:
            return self._show_service_form(
                step_id="safety_alert_sgg",
                data_schema=vol.Schema({vol.Required("sgg_name"): str}),
                errors={"base": "cannot_connect"},
                description_placeholders={"sido_name": sido_name, "error": str(err)},
            )

        if sgg_list:
            sgg_options = {r["code"]: r["name"] for r in sgg_list}
            self._safety_alert_data["sgg_options"] = sgg_options
            return self._show_service_form(
                step_id="safety_alert_sgg",
                data_schema=vol.Schema(
                    {
                        vol.Required("sgg_code"): vol.In(sgg_options),
                    }
                ),
                description_placeholders={"sido_name": sido_name},
            )

        # API returned no data — fall back to manual text input
        LOGGER.warning("No sgg data returned for sido %s, using text input", sido_code)
        return self._show_service_form(
            step_id="safety_alert_sgg",
            data_schema=vol.Schema(
                {
                    vol.Required("sgg_name"): str,
                }
            ),
            errors=errors,
            description_placeholders={"sido_name": sido_name},
        )

    async def async_step_safety_alert_emd(
        self, user_input: Optional[Dict[str, Any]] = None
    ):
        """Handle Safety Alert emd (읍면동) selection."""
        self._remember_service_input("safety_alert_emd", user_input)
        errors: Dict[str, str] = {}

        if user_input is not None:
            emd_code = user_input.get("emd_code") or user_input.get("emd_name", "")
            emd_name = self._safety_alert_data.get("emd_options", {}).get(
                emd_code, emd_code
            )
            self._safety_alert_data["emd_code"] = emd_code
            self._safety_alert_data["emd_name"] = emd_name
            return await self._create_safety_alert_entry()

        sido_code = self._safety_alert_data.get("sido_code", "")
        sgg_code = self._safety_alert_data.get("sgg_code", "")
        sgg_name = self._safety_alert_data.get("sgg_name", "")

        region_client = SafetyAlertRegionApiClient()
        try:
            emd_list = await region_client.async_get_emd_list(sido_code, sgg_code)
        except (aiohttp.ClientError, TimeoutError, SafetyAlertConnectionError) as err:
            return self._show_service_form(
                step_id="safety_alert_emd",
                data_schema=vol.Schema({vol.Required("emd_name"): str}),
                errors={"base": "cannot_connect"},
                description_placeholders={"sgg_name": sgg_name, "error": str(err)},
            )

        if emd_list:
            emd_options = {r["code"]: r["name"] for r in emd_list}
            self._safety_alert_data["emd_options"] = emd_options
            return self._show_service_form(
                step_id="safety_alert_emd",
                data_schema=vol.Schema(
                    {
                        vol.Required("emd_code"): vol.In(emd_options),
                    }
                ),
                description_placeholders={"sgg_name": sgg_name},
            )

        # API returned no data — fall back to manual text input
        LOGGER.warning("No emd data returned for sgg %s, using text input", sgg_code)
        return self._show_service_form(
            step_id="safety_alert_emd",
            data_schema=vol.Schema(
                {
                    vol.Required("emd_name"): str,
                }
            ),
            errors=errors,
            description_placeholders={"sgg_name": sgg_name},
        )

    async def _create_safety_alert_entry(self):
        """Create the safety alert config entry."""
        try:
            sido_code = self._safety_alert_data["sido_code"]
            sgg_code = self._safety_alert_data.get("sgg_code", "")
            sgg_name = self._safety_alert_data.get("sgg_name", "")
            emd_code = self._safety_alert_data.get("emd_code", "")
            emd_name = self._safety_alert_data.get("emd_name", "")

            # Use numeric codes for API filtering; text fallbacks are display-only
            api_sgg = sgg_code if sgg_code.isdigit() else None
            api_emd = emd_code if emd_code.isdigit() else None

            async with aiohttp.ClientSession() as session:
                client = SafetyAlertApiClient(session)
                await client.async_get_safety_alerts(sido_code, api_sgg, api_emd)

            display_name = self._safety_alert_data["sido_name"]
            if sgg_name:
                display_name += f" {sgg_name}"
            if emd_name:
                display_name += f" {emd_name}"

            entry_data = {
                "service": "safety_alert",
                "area_code": sido_code,
                "area_name": display_name,
                "sido_code": sido_code,
                "sido_name": self._safety_alert_data["sido_name"],
            }
            if sgg_code or sgg_name:
                entry_data["area_code2"] = api_sgg or ""
                entry_data["area_name2"] = sgg_name
            if emd_code or emd_name:
                entry_data["area_code3"] = api_emd or ""
                entry_data["area_name3"] = emd_name

            return await self._finish_safety_alert(entry_data)

        except SafetyAlertConnectionError as e:
            LOGGER.error(f"Safety Alert connection failed: {e}")
            return self._show_safety_alert_emd_error("cannot_connect", e)
        except AbortFlow:
            raise
        except Exception as e:
            LOGGER.error(f"Safety Alert setup failed: {e}")
            return self._show_safety_alert_emd_error("unknown", e)

    async def _finish_safety_alert(self, data):
        """Create one service, or append the region to the existing service."""
        from .safety_alert.group import SERVICE_DATA, region_id

        identity = region_id(data)
        entry = getattr(self, "_reconfigure_entry", None)
        if entry is not None:
            if not entry.data.get("grouped"):
                return self._finish_service_entry(title=entry.title, data=data)
            key = self._reconfigure_region
            regions = dict(entry.data.get("regions", {}))
            others = [
                value for region_key, value in regions.items() if region_key != key
            ]
            others.extend(
                sub.data for sub_key, sub in entry.subentries.items() if sub_key != key
            )
            if any(region_id(region) == identity for region in others):
                return self.async_abort(reason="already_configured")
            # Preserve migration metadata and the region's stable storage key.
            old = (
                entry.subentries[key].data
                if key in entry.subentries
                else regions.get(key, {})
            )
            data.update(
                {
                    name: value
                    for name, value in old.items()
                    if name.startswith("legacy_")
                }
            )
            if key in entry.subentries:
                changed = self.hass.config_entries.async_update_subentry(
                    entry,
                    entry.subentries[key],
                    data=data,
                    title=data["area_name"],
                    unique_id=identity,
                )
            else:
                regions[key or identity] = data
                changed = self.hass.config_entries.async_update_entry(
                    entry, data={**entry.data, "regions": regions}
                )
            if not changed or not entry.update_listeners:
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return self.async_abort(reason="reconfigure_successful")
        parent = next(
            (
                entry
                for entry in self._async_current_entries()
                if entry.data.get("grouped")
                and entry.data.get("service") == ENTRY_SAFETY_ALERT
            ),
            None,
        )
        if parent:
            regions = dict(parent.data.get("regions", {}))
            configured = list(regions.values()) + [
                sub.data for sub in parent.subentries.values()
            ]
            if any(region_id(region) == identity for region in configured):
                return self.async_abort(reason="already_configured")
            regions[identity] = data
            self.hass.config_entries.async_update_entry(
                parent, data={**parent.data, "regions": regions}
            )
            return self.async_abort(reason="region_added")
        await self.async_set_unique_id("safety_alert_service")
        self._check_service_unique_id()
        return self._finish_service_entry(
            title="안전알림",
            data={**SERVICE_DATA, "regions": {identity: data}},
        )

    def _show_safety_alert_emd_error(
        self, error_key: str, error: Exception
    ) -> FlowResult:
        """Show an API failure without discarding the safety-alert flow state."""
        emd_options = self._safety_alert_data.get("emd_options", {})
        if emd_options:
            schema = vol.Schema({vol.Required("emd_code"): vol.In(emd_options)})
        else:
            schema = vol.Schema({vol.Required("emd_name"): str})
        return self._show_service_form(
            step_id="safety_alert_emd",
            data_schema=schema,
            errors={"base": error_key},
            description_placeholders={
                "sgg_name": self._safety_alert_data.get("sgg_name", ""),
                "error": _flow_error_message(error, "Safety Alert API failed"),
            },
        )

    async def async_step_arisu(self, user_input: Optional[Dict[str, Any]] = None):
        """Handle Arisu configuration."""
        self._remember_service_input("arisu", user_input)
        errors: Dict[str, str] = {}
        error_info: Dict[str, str] = {}

        if user_input is not None:
            async with aiohttp.ClientSession() as session:
                client = ArisuApiClient(session)
                try:
                    # Test the API with the provided credentials (both customer number and name)
                    bill_data = await client.async_get_water_bill_data(
                        user_input["customer_number"], user_input["customer_name"]
                    )

                    if bill_data.get("success", False) or bill_data.get(
                        "no_bill_data", False
                    ):
                        unique_id = f"arisu_{user_input['customer_number']}"
                        await self.async_set_unique_id(unique_id)
                        self._check_service_unique_id()

                        user_input["service"] = "arisu"
                        return self._finish_service_entry(
                            title=f"아리수 ({user_input['customer_number']})",
                            data=user_input,
                        )
                    else:
                        errors["base"] = "invalid_auth"
                        error_info["error"] = _flow_error_message(
                            bill_data.get("error", ""),
                            "Credentials validation failed",
                        )
                except ArisuAuthError as e:
                    LOGGER.error(f"Arisu authentication failed: {e}")
                    errors["base"] = "invalid_auth"
                    error_info["error"] = str(e)
                except ArisuConnectionError as e:
                    LOGGER.error(f"Arisu connection failed: {e}")
                    errors["base"] = "cannot_connect"
                    error_info["error"] = _flow_error_message(
                        e, "Could not connect to Arisu"
                    )
                except ArisuDataError as e:
                    LOGGER.error(f"Arisu response handling failed: {e}")
                    errors["base"] = "unknown"
                    error_info["error"] = _flow_error_message(
                        e, "Arisu returned an invalid response"
                    )
                except AbortFlow:
                    raise
                except Exception as e:
                    LOGGER.error(f"Arisu connection failed: {e}")
                    errors["base"] = "unknown"
                    error_info["error"] = str(e)

        return self._show_service_form(
            step_id="arisu",
            data_schema=vol.Schema(
                {
                    vol.Required("customer_number"): str,
                    vol.Required("customer_name"): str,
                }
            ),
            errors=errors,
            description_placeholders=error_info,
        )

    async def async_step_kakaomap(self, user_input: Optional[Dict[str, Any]] = None):
        """Handle KakaoMap configuration."""
        self._remember_service_input("kakaomap", user_input)
        errors: Dict[str, str] = {}
        error_info: Dict[str, str] = {}

        if user_input is not None:
            async with aiohttp.ClientSession() as session:
                client = KakaoMapApiClient(
                    session,
                    user_input.get("api_key"),
                    user_input.get("web_cookie"),
                )
                try:
                    if not user_input.get("api_key") and not user_input.get(
                        "web_cookie"
                    ):
                        errors["base"] = "invalid_auth"
                        error_info["error"] = (
                            "Enter a Kakao REST API key or KakaoMap web cookie"
                        )

                    # 좌표계 변환 처리
                    coord_system = user_input.get("coord_system", "WCONGNAMUL")

                    # 입력 좌표 준비
                    if coord_system == "WGS84":
                        # WGS84 좌표를 입력받은 경우
                        start_coords_input = {
                            "longitude": float(user_input["start_x"]),
                            "latitude": float(user_input["start_y"]),
                        }
                        end_coords_input = {
                            "longitude": float(user_input["end_x"]),
                            "latitude": float(user_input["end_y"]),
                        }

                        # 좌표 유효성 검사
                        if not validate_coordinates(start_coords_input, "WGS84"):
                            errors["start_x"] = "invalid_wgs84_coordinates"
                            error_info["error"] = (
                                f"Longitude: {start_coords_input['longitude']}, Latitude: {start_coords_input['latitude']}"
                            )
                        if not validate_coordinates(end_coords_input, "WGS84"):
                            errors["end_x"] = "invalid_wgs84_coordinates"
                            error_info["error"] = (
                                f"Longitude: {end_coords_input['longitude']}, Latitude: {end_coords_input['latitude']}"
                            )

                        if not errors:
                            # WGS84를 WCONGNAMUL로 변환
                            start_coords = convert_coordinates(
                                start_coords_input, "WGS84", "WCONGNAMUL"
                            )
                            end_coords = convert_coordinates(
                                end_coords_input, "WGS84", "WCONGNAMUL"
                            )
                    else:
                        # WCONGNAMUL 좌표를 입력받은 경우
                        start_coords = {
                            "x": float(user_input["start_x"]),
                            "y": float(user_input["start_y"]),
                        }
                        end_coords = {
                            "x": float(user_input["end_x"]),
                            "y": float(user_input["end_y"]),
                        }

                        # 좌표 유효성 검사
                        if not validate_coordinates(start_coords, "WCONGNAMUL"):
                            errors["start_x"] = "invalid_wcongnamul_coordinates"
                            error_info["error"] = (
                                f"X: {start_coords['x']}, Y: {start_coords['y']}"
                            )
                        if not validate_coordinates(end_coords, "WCONGNAMUL"):
                            errors["end_x"] = "invalid_wcongnamul_coordinates"
                            error_info["error"] = (
                                f"X: {end_coords['x']}, Y: {end_coords['y']}"
                            )

                    if not errors:
                        # Test coordinate to address conversion
                        start_address = await client.async_coordinate_to_address(
                            start_coords["x"], start_coords["y"]
                        )

                        # Validate the REST API key and route coordinates together.
                        await client.async_get_public_transport_route(
                            start_coords["x"],
                            start_coords["y"],
                            end_coords["x"],
                            end_coords["y"],
                        )

                        if start_address.get("success"):
                            unique_id = (
                                f"kakaomap_{user_input['name'].replace(' ', '_')}"
                            )
                            await self.async_set_unique_id(unique_id)
                            self._check_service_unique_id()

                            user_input["service"] = "kakaomap"
                            user_input["start_coords"] = start_coords
                            user_input["end_coords"] = end_coords
                            # 원본 좌표계 정보도 저장 (참고용)
                            user_input["original_coord_system"] = coord_system

                            return self._finish_service_entry(
                                title=f"카카오맵 ({user_input['name']})",
                                data=user_input,
                            )
                        else:
                            errors["base"] = "invalid_coordinates"
                            error_info["error"] = (
                                "Address lookup failed with the provided coordinates"
                            )

                except KakaoMapConnectionError as e:
                    LOGGER.error(f"KakaoMap connection failed: {e}")
                    errors["base"] = "cannot_connect"
                    error_info["error"] = str(e)
                except ValueError as e:
                    LOGGER.error(f"Invalid coordinates: {e}")
                    errors["base"] = "invalid_coordinates"
                    error_info["error"] = str(e)
                except AbortFlow:
                    raise
                except Exception as e:
                    LOGGER.error(f"KakaoMap setup failed: {e}")
                    errors["base"] = "unknown"
                    error_info["error"] = str(e)

        return self._show_service_form(
            step_id="kakaomap",
            data_schema=vol.Schema(
                {
                    vol.Required("name", default="집↔회사"): str,
                    vol.Optional("api_key", default=""): str,
                    vol.Optional("web_cookie", default=""): str,
                    vol.Optional("start_id", default=""): str,
                    vol.Optional("end_id", default=""): str,
                    vol.Required("coord_system", default="WCONGNAMUL"): vol.In(
                        ["WCONGNAMUL", "WGS84"]
                    ),
                    vol.Required(
                        "start_x", default="515290"
                    ): str,  # 기본값: WCONGNAMUL 건대입구역
                    vol.Required("start_y", default="1122478"): str,
                    vol.Required(
                        "end_x", default="506190"
                    ): str,  # 기본값: WCONGNAMUL 강남역
                    vol.Required("end_y", default="1110730"): str,
                }
            ),
            errors=errors,
            description_placeholders=error_info,
        )

    # ══════════ 기상특보 ══════════
    async def async_step_weather_warning(self, user_input=None) -> FlowResult:
        self._remember_service_input("weather_warning", user_input)
        from .weather import AREA_CODES
        from .weather.api import validate_kma_api

        errors: dict[str, str] = {}
        error_info: dict[str, str] = {}
        area_options = [
            {"value": code, "label": f"{name}"} for code, name in AREA_CODES.items()
        ]
        if user_input is not None:
            api_key = user_input["api_key"]
            areas = user_input.get("area_codes", [])
            if not isinstance(areas, list):
                areas = [areas]
            if not areas:
                errors["area_codes"] = "no_selection"
            else:
                try:
                    await validate_kma_api(api_key, areas[0])
                except ValueError as err:
                    errors["base"] = "invalid_api_key"
                    error_info["error"] = _flow_error_message(
                        err, "KMA rejected the API key"
                    )
                except AbortFlow:
                    raise
                except Exception as err:
                    errors["base"] = "cannot_connect"
                    error_info["error"] = _flow_error_message(
                        err, "Could not connect to the KMA API"
                    )
                else:
                    return self._finish_service_entry(
                        title="기상특보",
                        data={
                            CONF_ENTRY_TYPE: ENTRY_WEATHER,
                            "api_key": api_key,
                            "area_codes": areas,
                        },
                    )
        return self._show_service_form(
            step_id="weather_warning",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "api_key", default=self._data_go_kr_api_key_default()
                    ): str,
                    vol.Required("area_codes"): SelectSelector(
                        SelectSelectorConfig(
                            options=area_options,
                            multiple=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
            errors=errors,
            description_placeholders=error_info,
        )

    # ══════════ 대중교통 ══════════
    async def async_step_transit(self, user_input=None) -> FlowResult:
        self._remember_service_input("transit", user_input)
        if user_input is not None:
            self._data = {
                CONF_ENTRY_TYPE: ENTRY_TRANSIT,
                "seoul_api_key": user_input.get("seoul_api_key", ""),
                "bus_api_key": user_input.get("bus_api_key", ""),
                "subway_items": [],
                "bus_stops": [],
            }
            if getattr(self, "_reconfigure_entry", None) is not None:
                return await self.async_step_transit_keep()
            return await self.async_step_transit_add()
        return self._show_service_form(
            step_id="transit",
            data_schema=vol.Schema(
                {
                    vol.Optional("seoul_api_key"): str,
                    vol.Optional("bus_api_key"): str,
                }
            ),
        )

    async def async_step_transit_keep(self, user_input=None) -> FlowResult:
        """Keep selected existing stops before optionally adding new ones."""
        self._remember_service_input("transit_keep", user_input)
        import homeassistant.helpers.config_validation as cv
        from copy import deepcopy

        old = self._reconfigure_entry.data
        items = [
            (field, index, item)
            for field in ("subway_items", "bus_stops")
            for index, item in enumerate(old.get(field, []))
        ]
        choices = {
            f"{field}:{index}": str(
                item.get("station")
                or item.get("stop_name")
                or item.get("stop_id")
                or index + 1
            )
            for field, index, item in items
        }
        if user_input is not None:
            selected = user_input.get("keep_items", [])
            for field, index, item in items:
                if f"{field}:{index}" in selected:
                    self._data[field].append(deepcopy(item))
            return await self.async_step_transit_add()
        return self._show_service_form(
            step_id="transit_keep",
            data_schema=vol.Schema(
                {
                    vol.Required("keep_items", default=list(choices)): cv.multi_select(
                        choices
                    )
                }
            ),
        )

    async def async_step_transit_add(self, user_input=None) -> FlowResult:
        self._remember_service_input("transit_add", user_input)
        return self.async_show_menu(
            step_id="transit_add",
            menu_options=["transit_subway", "transit_bus_search", "transit_done"],
        )

    async def async_step_transit_subway(self, user_input=None) -> FlowResult:
        self._remember_service_input("transit_subway", user_input)
        from .transit import DIRECTIONS, SUBWAY_LINES

        if user_input is not None:
            item = {
                "station": user_input["station"].strip(),
                "direction": user_input["direction"],
                "line_id": user_input.get("line_id", ""),
            }
            if item not in self._data["subway_items"]:
                self._data["subway_items"].append(item)
            return await self.async_step_transit_add()
        dir_opts = {d: d for d in DIRECTIONS}
        line_opts = {"": "전체", **SUBWAY_LINES}
        return self._show_service_form(
            step_id="transit_subway",
            data_schema=vol.Schema(
                {
                    vol.Required("station"): str,
                    vol.Required("direction", default="상행"): vol.In(dir_opts),
                    vol.Optional("line_id", default=""): vol.In(line_opts),
                }
            ),
        )

    async def async_step_transit_bus_search(self, user_input=None) -> FlowResult:
        self._remember_service_input("transit_bus_search", user_input)
        errors: dict[str, str] = {}
        error_info: dict[str, str] = {}
        if user_input is not None:
            stop_id = user_input["kakao_stop_id"].strip()
            from .transit.bus_api import fetch_stop_data, build_bus_labels

            try:
                session = async_get_clientsession(self.hass)
                data = await fetch_stop_data(session, stop_id)
                if not data.get("name"):
                    errors["kakao_stop_id"] = "no_stops_found"
                else:
                    self._bus_stop_id, self._bus_stop_name = stop_id, data["name"]
                    self._bus_labels = build_bus_labels(data)
                    return await self.async_step_transit_bus_select()
            except AbortFlow:
                raise
            except Exception as err:
                errors["kakao_stop_id"] = "cannot_connect"
                error_info["error"] = _flow_error_message(
                    err, "Could not load the KakaoMap bus stop"
                )
        return self._show_service_form(
            step_id="transit_bus_search",
            data_schema=vol.Schema({vol.Required("kakao_stop_id"): str}),
            errors=errors,
            description_placeholders=error_info,
        )

    async def async_step_transit_bus_select(self, user_input=None) -> FlowResult:
        self._remember_service_input("transit_bus_select", user_input)
        import homeassistant.helpers.config_validation as cv

        if user_input is not None:
            stops = self._data.setdefault("bus_stops", [])
            item = {
                "stop_id": self._bus_stop_id,
                "stop_name": self._bus_stop_name,
                "buses": user_input.get("buses", []),
            }
            # Selecting an existing stop edits its lines instead of adding a
            # second coordinator and duplicate entities for the same stop.
            for index, stop in enumerate(stops):
                if stop["stop_id"] == self._bus_stop_id:
                    stops[index] = item
                    break
            else:
                stops.append(item)
            return await self.async_step_transit_add()
        return self._show_service_form(
            step_id="transit_bus_select",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "buses", default=list(self._bus_labels.keys())
                    ): cv.multi_select(self._bus_labels)
                }
            ),
        )

    async def async_step_transit_done(self, user_input=None) -> FlowResult:
        self._remember_service_input("transit_done", user_input)
        return self._finish_service_entry(title="대중교통", data=self._data)

    # ══════════ 유가정보 ══════════
    async def async_step_fuel(self, user_input=None) -> FlowResult:
        self._remember_service_input("fuel", user_input)
        from .fuel import SIDO_CODES, FUEL_TYPES
        from .fuel.api import validate_opinet

        errors: dict[str, str] = {}
        error_info: dict[str, str] = {}
        sido_opts = [{"value": k, "label": v} for k, v in SIDO_CODES.items()]
        fuel_opts = [{"value": k, "label": v} for k, v in FUEL_TYPES.items()]
        if user_input is not None:
            api_key = user_input["api_key"]
            sidos, fuels = (
                user_input.get("sido_codes", []),
                user_input.get("fuel_codes", []),
            )
            if not sidos or not fuels:
                errors["base"] = "no_selection"
            else:
                try:
                    await validate_opinet(api_key)
                except ValueError as err:
                    errors["base"] = "invalid_api_key"
                    error_info["error"] = _flow_error_message(
                        err, "Opinet rejected the API key"
                    )
                except AbortFlow:
                    raise
                except Exception as err:
                    errors["base"] = "cannot_connect"
                    error_info["error"] = _flow_error_message(
                        err, "Could not connect to the Opinet API"
                    )
                else:
                    configs = [
                        {"sido_code": s, "fuel_code": f} for s in sidos for f in fuels
                    ]
                    return self._finish_service_entry(
                        title="유가정보",
                        data={
                            CONF_ENTRY_TYPE: ENTRY_FUEL,
                            "api_key": api_key,
                            "configs": configs,
                        },
                    )
        return self._show_service_form(
            step_id="fuel",
            data_schema=vol.Schema(
                {
                    vol.Required("api_key"): str,
                    vol.Required("sido_codes"): SelectSelector(
                        SelectSelectorConfig(
                            options=sido_opts,
                            multiple=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required("fuel_codes"): SelectSelector(
                        SelectSelectorConfig(
                            options=fuel_opts,
                            multiple=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
            errors=errors,
            description_placeholders=error_info,
        )

    # ══════════ 학교정보 ══════════
    async def async_step_school(self, user_input=None) -> FlowResult:
        self._remember_service_input("school", user_input)
        from .school import SCHOOL_LEVELS

        errors: dict[str, str] = {}
        if user_input is not None:
            self._data = {
                CONF_ENTRY_TYPE: ENTRY_SCHOOL,
                "api_key": user_input["api_key"],
                "school_level": user_input["school_level"],
            }
            return await self.async_step_school_search()
        return self._show_service_form(
            step_id="school",
            data_schema=vol.Schema(
                {
                    vol.Required("api_key"): str,
                    vol.Required("school_level", default="elementary"): vol.In(
                        SCHOOL_LEVELS
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_school_search(self, user_input=None) -> FlowResult:
        self._remember_service_input("school_search", user_input)
        errors: dict[str, str] = {}
        error_info: dict[str, str] = {}
        if user_input is not None:
            session = async_get_clientsession(self.hass)
            from .school.api import NeisApiClient

            c = NeisApiClient(session, self._data["api_key"])
            try:
                if "school_search" in user_input:
                    schools = await c.search_school(user_input["school_search"])
                    if not schools:
                        errors["school_search"] = "no_schools_found"
                    else:
                        opts = {
                            f"{s['ATPT_OFCDC_SC_CODE']}_{s['SD_SCHUL_CODE']}": f"{s['SCHUL_NM']} ({s.get('ORG_RDNMA', '')})"
                            for s in schools[:10]
                        }
                        return self._show_service_form(
                            step_id="school_search",
                            data_schema=vol.Schema(
                                {vol.Required("selected_school"): vol.In(opts)}
                            ),
                        )
                elif "selected_school" in user_input:
                    rc, sc = user_input["selected_school"].split("_")
                    info = await c.get_school_info(rc, sc)
                    if info:
                        from .school.parser import parse_school_info

                        self._data.update(parse_school_info(info))
                        return await self.async_step_school_class()
                    errors["base"] = "cannot_connect"
                    error_info["error"] = "NEIS returned no school details"
            except ValueError as err:
                errors["base"] = "invalid_api_key"
                error_info["error"] = _flow_error_message(
                    err, "NEIS rejected the API key"
                )
            except AbortFlow:
                raise
            except Exception as err:
                errors["base"] = "cannot_connect"
                error_info["error"] = _flow_error_message(
                    err, "Could not connect to NEIS"
                )
        return self._show_service_form(
            step_id="school_search",
            data_schema=vol.Schema({vol.Required("school_search"): str}),
            errors=errors,
            description_placeholders=error_info,
        )

    async def async_step_school_class(self, user_input=None) -> FlowResult:
        self._remember_service_input("school_class", user_input)
        import homeassistant.helpers.config_validation as cv

        if user_input is not None:
            selected = user_input.get("grade_classes", [])
            if not selected:
                result = await self.async_step_school_class()
                result["errors"] = {"base": "no_selection"}
                return result
            self._data["grade_classes"] = selected
            if selected:
                g, cl = selected[0].split("-")
                self._data.update(
                    {
                        "grade": int(g),
                        "classes": [s.split("-")[1] for s in selected],
                        "class": selected[0].split("-")[1],
                    }
                )
            return await self.async_step_school_periods()
        max_g = 6 if self._data["school_level"] == "elementary" else 3
        opts = {
            f"{g}-{cl}": f"{g}학년 {cl}반"
            for g in range(1, max_g + 1)
            for cl in range(1, 21)
        }
        return self._show_service_form(
            step_id="school_class",
            data_schema=vol.Schema(
                {vol.Required("grade_classes"): cv.multi_select(opts)}
            ),
        )

    async def async_step_school_periods(self, user_input=None) -> FlowResult:
        self._remember_service_input("school_periods", user_input)
        if user_input is not None:
            from datetime import datetime

            invalid = {}
            for field, value in user_input.items():
                try:
                    if field.startswith("period_"):
                        if not value and field != "period_1":
                            continue
                        start, end = value.split("-")
                        if datetime.strptime(start, "%H:%M") >= datetime.strptime(
                            end, "%H:%M"
                        ):
                            raise ValueError("Invalid period order")
                    elif field in {"lunch_start", "lunch_end"}:
                        datetime.strptime(value, "%H:%M")
                except (ValueError, TypeError):
                    invalid[field] = "invalid_time"
            if not invalid and datetime.strptime(
                user_input.get("lunch_start", "12:50"), "%H:%M"
            ) >= datetime.strptime(user_input.get("lunch_end", "13:40"), "%H:%M"):
                invalid["lunch_end"] = "invalid_time"
            if invalid:
                result = await self.async_step_school_periods()
                result["errors"] = invalid
                return result
            self._data.update(user_input)
            return self._finish_service_entry(title="학교정보", data=self._data)
        defaults = {
            1: "09:00-09:50",
            2: "10:00-10:50",
            3: "11:00-11:50",
            4: "12:00-12:50",
            5: "13:40-14:30",
            6: "14:40-15:30",
            7: "15:40-16:30",
        }
        schema = {vol.Required("period_1", default=defaults[1]): str}
        for i in range(2, 8):
            schema[vol.Optional(f"period_{i}", default=defaults.get(i, ""))] = str
        schema.update(
            {
                vol.Optional("lunch_start", default="12:50"): str,
                vol.Optional("lunch_end", default="13:40"): str,
            }
        )
        return self._show_service_form(
            step_id="school_periods", data_schema=vol.Schema(schema)
        )

    # ══════════ 재난정보 ══════════
    async def async_step_disaster(self, user_input=None) -> FlowResult:
        self._remember_service_input("disaster", user_input)
        from .disaster.api import validate_disaster_api

        errors, error_info = {}, {}
        region_opts = [{"value": "", "label": "전체"}]
        for n in [
            "서울",
            "부산",
            "대구",
            "인천",
            "광주",
            "대전",
            "울산",
            "세종",
            "경기",
            "강원",
            "충북",
            "충남",
            "전북",
            "전남",
            "경북",
            "경남",
            "제주",
        ]:
            region_opts.append({"value": n, "label": n})
        if user_input is not None:
            try:
                await validate_disaster_api(user_input["api_key"])
            except ValueError as err:
                errors["base"] = "invalid_api_key"
                error_info["error"] = _flow_error_message(
                    err, "The disaster API rejected the API key"
                )
            except AbortFlow:
                raise
            except Exception as err:
                errors["base"] = "cannot_connect"
                error_info["error"] = _flow_error_message(
                    err, "Could not connect to the disaster API"
                )
            else:
                region = user_input.get("sub_region", "").strip() or user_input.get(
                    "region_filter", ""
                )
                return self._finish_service_entry(
                    title=f"재난정보 {region}",
                    data={
                        CONF_ENTRY_TYPE: ENTRY_DISASTER,
                        "api_key": user_input["api_key"],
                        "region_filter": region,
                    },
                )
        return self._show_service_form(
            step_id="disaster",
            data_schema=vol.Schema(
                {
                    vol.Required("api_key"): str,
                    vol.Optional("region_filter", default=""): SelectSelector(
                        SelectSelectorConfig(
                            options=region_opts, mode=SelectSelectorMode.DROPDOWN
                        )
                    ),
                    vol.Optional("sub_region", default=""): str,
                }
            ),
            errors=errors,
            description_placeholders=error_info,
        )

    # ══════════ 약국 ══════════

    async def async_step_pharmacy(self, user_input=None) -> FlowResult:
        self._remember_service_input("pharmacy", user_input)
        return await PharmacyFlow.async_step_pharmacy(self, user_input)

    # ══════════ 에어코리아 ══════════
    async def async_step_airkorea(self, user_input=None) -> FlowResult:
        self._remember_service_input("airkorea", user_input)
        from .airkorea import STATIONS_BY_SIDO

        if user_input is not None:
            from urllib.parse import unquote

            user_input = dict(user_input)
            for key in ("api_key", "living_api_key"):
                if key in user_input:
                    user_input[key] = unquote(user_input[key].strip())
            if result := await self._async_validate_public_service(
                "airkorea", user_input
            ):
                return result
            self._data = {
                CONF_ENTRY_TYPE: ENTRY_AIRKOREA,
                "api_key": user_input["api_key"],
                "living_api_key": user_input.get("living_api_key", ""),
            }
            self._air_sido = user_input["sido"]
            return await self.async_step_airkorea_select()
        sido_opts = [{"value": k, "label": k} for k in STATIONS_BY_SIDO.keys()]
        return self._show_service_form(
            step_id="airkorea",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "api_key", default=self._data_go_kr_api_key_default()
                    ): str,
                    vol.Optional("living_api_key", default=""): str,
                    vol.Required("sido", default="서울"): SelectSelector(
                        SelectSelectorConfig(
                            options=sido_opts, mode=SelectSelectorMode.DROPDOWN
                        )
                    ),
                }
            ),
        )

    async def async_step_airkorea_select(self, user_input=None) -> FlowResult:
        self._remember_service_input("airkorea_select", user_input)
        import homeassistant.helpers.config_validation as cv
        from .airkorea import STATIONS_BY_SIDO

        if user_input is not None:
            if not user_input.get("stations"):
                result = await self.async_step_airkorea_select()
                result["errors"] = {"base": "no_selection"}
                return result
            self._data.update(
                {
                    "stations": [
                        {"stationName": s} for s in user_input.get("stations", [])
                    ],
                    "sido": self._air_sido,
                }
            )
            return self._finish_service_entry(title="에어코리아", data=self._data)
        station_list = STATIONS_BY_SIDO.get(self._air_sido, [])
        return self._show_service_form(
            step_id="airkorea_select",
            data_schema=vol.Schema(
                {
                    vol.Required("stations", default=station_list[:3]): cv.multi_select(
                        {s: s for s in station_list}
                    )
                }
            ),
        )

    # ══════════ 기상청 날씨예보 ══════════
    async def async_step_kma_weather(self, user_input=None) -> FlowResult:
        self._remember_service_input("kma_weather", user_input)
        from .kma_weather import SIDO_LIST

        if user_input is not None:
            from urllib.parse import unquote

            user_input = dict(user_input)
            for key in ("api_key", "living_api_key"):
                if key in user_input:
                    user_input[key] = unquote(user_input[key].strip())
            if result := await self._async_validate_public_service(
                "kma_weather", user_input
            ):
                return result
            self._data, self._kma_sido = (
                {CONF_ENTRY_TYPE: ENTRY_KMA_WEATHER, "api_key": user_input["api_key"]},
                user_input["sido"],
            )
            return await self.async_step_kma_weather_sgg()
        sido_opts = [{"value": k, "label": k} for k in SIDO_LIST.keys()]
        return self._show_service_form(
            step_id="kma_weather",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "api_key", default=self._data_go_kr_api_key_default()
                    ): str,
                    vol.Required("sido"): SelectSelector(
                        SelectSelectorConfig(
                            options=sido_opts, mode=SelectSelectorMode.DROPDOWN
                        )
                    ),
                }
            ),
        )

    async def async_step_kma_weather_sgg(self, user_input=None) -> FlowResult:
        self._remember_service_input("kma_weather_sgg", user_input)
        import homeassistant.helpers.config_validation as cv
        from .kma_weather import SIDO_LIST, AIR_SIDO
        from .airkorea import STATIONS_BY_SIDO, SIDO_AREA_CODE

        air_sido = AIR_SIDO.get(self._kma_sido, self._kma_sido)
        sgg_map = SIDO_LIST.get(self._kma_sido, {})
        if user_input is not None:
            if not user_input.get("regions"):
                result = await self.async_step_kma_weather_sgg()
                result["errors"] = {"base": "no_selection"}
                return result
            selected = user_input.get("regions", [])
            self._data.update(
                {
                    "regions": [
                        {"name": r, "nx": sgg_map[r][0], "ny": sgg_map[r][1]}
                        for r in selected
                        if r in sgg_map
                    ],
                    "air_station": user_input.get("air_station", ""),
                    "area_no": SIDO_AREA_CODE.get(air_sido, ""),
                    "sido": self._kma_sido,
                }
            )
            return self._finish_service_entry(title="기상청 날씨예보", data=self._data)
        air_opts = {
            "": "사용 안 함",
            **{s: f"{s} (O₃/UV)" for s in STATIONS_BY_SIDO.get(air_sido, [])},
        }
        return self._show_service_form(
            step_id="kma_weather_sgg",
            data_schema=vol.Schema(
                {
                    vol.Required("regions"): cv.multi_select(
                        {k: k for k in sgg_map.keys()}
                    ),
                    vol.Optional("air_station", default=""): vol.In(air_opts),
                }
            ),
        )

    # ══════════ 지진 정보 ══════════
    async def async_step_earthquake(self, user_input=None) -> FlowResult:
        self._remember_service_input("earthquake", user_input)
        if user_input is not None:
            from urllib.parse import unquote

            user_input = dict(user_input)
            for key in ("api_key", "living_api_key"):
                if key in user_input:
                    user_input[key] = unquote(user_input[key].strip())
            if result := await self._async_validate_public_service(
                "earthquake", user_input
            ):
                return result
            return self._finish_service_entry(
                title="지진 정보",
                data={
                    CONF_ENTRY_TYPE: ENTRY_EARTHQUAKE,
                    "api_key": user_input["api_key"],
                    "home_latitude": user_input.get("latitude", 37.5665),
                    "home_longitude": user_input.get("longitude", 126.978),
                    "radius_km": user_input.get("radius_km", 200),
                    "min_magnitude": user_input.get("min_magnitude", 3.0),
                },
            )
        return self._show_service_form(
            step_id="earthquake",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "api_key", default=self._data_go_kr_api_key_default()
                    ): str,
                    vol.Optional("latitude", default=37.5665): vol.All(
                        vol.Coerce(float), vol.Range(min=-90, max=90)
                    ),
                    vol.Optional("longitude", default=126.978): vol.All(
                        vol.Coerce(float), vol.Range(min=-180, max=180)
                    ),
                    vol.Optional("radius_km", default=200): vol.All(
                        vol.Coerce(int), vol.Range(min=1)
                    ),
                    vol.Optional("min_magnitude", default=3.0): vol.All(
                        vol.Coerce(float), vol.Range(min=0, max=10)
                    ),
                }
            ),
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry):
        """Get the options flow for this handler."""
        return KoreaOptionsFlow(config_entry)


class KoreaOptionsFlow(config_entries.OptionsFlow):
    """Handle options flow for Korea integration."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize options flow."""
        self._config_entry = config_entry

    async def async_step_init(self, user_input: Optional[Dict[str, Any]] = None):
        """Validate and save supported options; connection settings use reconfigure."""
        if self._config_entry.data.get("medical_group"):
            return await self.async_step_medical_facility_options(user_input)
        service = self._config_entry.data.get("service")
        if service in (ENTRY_ANIMAL_MEDICAL, ENTRY_PHARMACY):
            return await self.async_step_animal_medical_options(user_input)
        if service == ENTRY_CJ_ONE_DELIVERY:
            if user_input is not None:
                return self.async_create_entry(
                    title="", data={**self._config_entry.options, **user_input}
                )
            return self.async_show_form(
                step_id="init",
                data_schema=_cj_one_delivery_options_schema(
                    dict(self._config_entry.options)
                ),
            )
        if service == ENTRY_KEPCO:
            return await self.async_step_kepco_options(user_input)
        if service not in {ENTRY_WEATHER, ENTRY_KAKAOMAP}:
            return self.async_abort(reason="use_reconfigure")

        values = {
            **self._config_entry.data,
            **self._config_entry.options,
            **(user_input or {}),
        }
        errors, detail = {}, ""
        if user_input is not None:
            if service == ENTRY_WEATHER:
                from .weather.api import validate_kma_api

                if not user_input.get("area_codes"):
                    errors["base"] = "no_selection"
                elif not user_input.get("api_key", "").strip():
                    errors["base"] = "invalid_api_key"
                    detail = "Enter an API key"
                else:
                    try:
                        await validate_kma_api(user_input["api_key"])
                    except ValueError as err:
                        errors["base"], detail = "invalid_api_key", str(err)
                    except Exception as err:
                        errors["base"], detail = "cannot_connect", str(err)
                if not errors:
                    self.hass.config_entries.async_update_entry(
                        self._config_entry,
                        data={**self._config_entry.data, **user_input},
                    )
                    self.hass.config_entries.async_schedule_reload(
                        self._config_entry.entry_id
                    )
                    return self.async_create_entry(
                        title="",
                        data={
                            key: value
                            for key, value in self._config_entry.options.items()
                            if key not in user_input
                        },
                    )
            else:
                # Omitted optional credentials mean removal, not reuse of an old cookie.
                credentials = {
                    "api_key": user_input.get("api_key", ""),
                    "web_cookie": user_input.get("web_cookie", ""),
                }
                values.update(credentials)
                if not any(value.strip() for value in credentials.values()):
                    errors["base"], detail = (
                        "invalid_auth",
                        "Enter a REST API key or web cookie",
                    )
                else:
                    from .kakaomap.exceptions import KakaoMapError

                    client = KakaoMapApiClient(
                        async_get_clientsession(self.hass), **credentials
                    )
                    try:
                        start = self._config_entry.data["start_coords"]
                        end = self._config_entry.data["end_coords"]
                        await client.async_get_public_transport_route(
                            start["x"], start["y"], end["x"], end["y"]
                        )
                    except (KeyError, TypeError):
                        return self.async_abort(reason="use_reconfigure")
                    except (KakaoMapError, aiohttp.ClientError, TimeoutError) as err:
                        errors["base"], detail = "cannot_connect", str(err)
                if not errors:
                    options = {**self._config_entry.options, **credentials}
                    if dict(self._config_entry.options) == options:
                        self.hass.config_entries.async_schedule_reload(
                            self._config_entry.entry_id
                        )
                    return self.async_create_entry(title="", data=options)

        if service == ENTRY_WEATHER:
            from .weather import AREA_CODES

            schema = vol.Schema(
                {
                    vol.Required("api_key", default=values.get("api_key", "")): str,
                    vol.Required(
                        "area_codes", default=values.get("area_codes", [])
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                {"value": code, "label": name}
                                for code, name in AREA_CODES.items()
                            ],
                            multiple=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            )
        else:
            schema = vol.Schema(
                {
                    vol.Optional("api_key", default=values.get("api_key", "")): str,
                    vol.Optional(
                        "web_cookie", default=values.get("web_cookie", "")
                    ): str,
                }
            )
        return self.async_show_form(
            step_id="init" if service == ENTRY_WEATHER else "kakaomap",
            data_schema=schema,
            errors=errors,
            description_placeholders={"error": detail[:500]},
        )

    async def async_step_medical_facility_options(self, user_input=None):
        from .animal_medical.group_flow import facility_form
        from .animal_medical.group import FacilityEntry
        parent = self._config_entry
        if user_input is None or user_input["facility"] not in parent.data["facilities"]:
            return facility_form(self, parent, "medical_facility_options")
        self._config_entry = FacilityEntry(parent, user_input["facility"])
        return await self.async_step_animal_medical_options()

    def async_create_entry(self, *, title, data, **kwargs):
        from .animal_medical.group import FacilityEntry, save_facility
        if isinstance(self._config_entry, FacilityEntry):
            save_facility(self.hass, self._config_entry, options=data)
            data = dict(self._config_entry.parent.options)
        return super().async_create_entry(title=title, data=data, **kwargs)

    async def async_step_kakaomap(self, user_input=None):
        """Handle submissions from the KakaoMap options form."""
        return await self.async_step_init(user_input)


    async def async_step_kepco_options(self, user_input=None):
        """Display and optionally regenerate the KEPCO powerPlanner webhook URL."""
        from homeassistant.components import webhook
        from .kepco.services import (
            CONF_WEBHOOK_ID,
            ensure_kepco_webhook_id,
            get_kepco_webhook_url,
        )

        if user_input is not None:
            if user_input.get("regenerate_webhook"):
                new_webhook_id = webhook.async_generate_id()
                self.hass.config_entries.async_update_entry(
                    self._config_entry,
                    data={**self._config_entry.data, CONF_WEBHOOK_ID: new_webhook_id},
                )
                self.hass.config_entries.async_schedule_reload(
                    self._config_entry.entry_id
                )
            return self.async_create_entry(
                title="", data=dict(self._config_entry.options)
            )

        webhook_id = ensure_kepco_webhook_id(self.hass, self._config_entry)
        webhook_url = get_kepco_webhook_url(self.hass, webhook_id)
        return self.async_show_form(
            step_id="kepco_options",
            data_schema=vol.Schema(
                {vol.Optional("regenerate_webhook", default=False): bool}
            ),
            description_placeholders={"webhook_url": webhook_url},
        )
    async def async_step_animal_medical_options(self, user_input=None):
        """Saving settings always fetches fresh institution data."""
        from .animal_medical import CONF_INTERVAL, DEFAULT_INTERVAL
        from .animal_medical.config_flow import interval_schema
        from .animal_medical.naver import place_id

        errors = {}
        values = {**self._config_entry.data, **self._config_entry.options}
        if user_input is not None:
            user_input = dict(user_input)
            values.update(user_input)
            if "naver_place_url" in user_input:
                value = user_input["naver_place_url"].strip()
                try:
                    user_input["naver_place_url"] = (
                        f"https://map.naver.com/p/entry/place/{place_id(value)}"
                        if value
                        else ""
                    )
                except ValueError:
                    errors["naver_place_url"] = "invalid_naver_url"

        if user_input is not None and not errors:
            if user_input.get("naver_query", "").strip():
                self._medical_options = {
                    key: value
                    for key, value in user_input.items()
                    if key != "naver_query"
                }
                self._naver_query = user_input["naver_query"].strip()
                self._naver_items = []
                return await self.async_step_medical_naver()
            user_input = {
                key: value for key, value in user_input.items() if key != "naver_query"
            }
            if dict(self._config_entry.options) == user_input:
                self.hass.config_entries.async_schedule_reload(
                    self._config_entry.entry_id
                )
            return self.async_create_entry(title="", data=user_input)
        interval = values.get(CONF_INTERVAL, DEFAULT_INTERVAL)
        return self.async_show_form(
            step_id="animal_medical_options",
            data_schema=vol.Schema(
                {
                    **interval_schema(interval),
                    vol.Optional(
                        "naver_query", default=values.get("naver_query", "")
                    ): str,
                    vol.Optional(
                        "naver_place_url",
                        default=values.get("naver_place_url", ""),
                    ): str,
                }
            ),
            errors=errors,
        )

    async def async_step_medical_naver(self, user_input=None):
        from .animal_medical.naver_options import choose

        return await choose(self, user_input)


def _cj_one_delivery_options_schema(
    options: Optional[Dict[str, Any]] = None,
) -> vol.Schema:
    """Return the CJ O-NE options schema."""
    options = options or {}
    configured_interval = int(
        options.get(CONF_SCAN_INTERVAL_MINUTES, DEFAULT_SCAN_INTERVAL_MINUTES)
    )
    default_interval = min(
        MAX_SCAN_INTERVAL_MINUTES,
        max(MIN_SCAN_INTERVAL_MINUTES, configured_interval),
    )
    return vol.Schema(
        {
            vol.Required(
                CONF_SCAN_INTERVAL_MINUTES,
                default=default_interval,
            ): vol.All(
                vol.Coerce(int),
                vol.Range(
                    min=MIN_SCAN_INTERVAL_MINUTES,
                    max=MAX_SCAN_INTERVAL_MINUTES,
                ),
            ),
        }
    )


async def fetch_stop_data(session: aiohttp.ClientSession, stop_id: str) -> dict:
    """Fetch bus stop data from KakaoMap."""
    url = f"https://map.kakao.com/bus/stop.json?busstopid={stop_id}"
    try:
        async with session.get(url, timeout=10) as response:
            if response.status != 200:
                return {}
            return await response.json()
    except Exception:
        return {}


def build_bus_labels(data: dict) -> dict:
    """Build bus labels from KakaoMap data."""
    labels = {}
    for bus in data.get("buses", []):
        name = bus.get("name", "Unknown")
        bus_id = bus.get("id", "")
        labels[bus_id] = name
    return labels
