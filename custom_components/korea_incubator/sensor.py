from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from .arisu.device import ArisuDevice
from .const import CURRENCY_KRW, DOMAIN, ENERGY_KILO_WATT_HOUR
from .entity_reconfigure import reconcile_entities
from .gasapp.device import GasAppDevice
from .gasapp.format import parse_charge_amount
from .goodsflow.device import GoodsFlowDevice
from .kakaomap.device import KakaoMapDevice
from .kepco.device import KepcoDevice
from .safety_alert.device import SafetyAlertDevice
from .utils import get_value_from_path, parse_date_value

# Device type union for type hints
DeviceType = (
    KepcoDevice
    | GasAppDevice
    | SafetyAlertDevice
    | GoodsFlowDevice
    | ArisuDevice
    | KakaoMapDevice
)


def _remove_reindexed_gasapp_entities(
    hass: HomeAssistant, entry: ConfigEntry, device: GasAppDevice
) -> None:
    """Remove IDs accidentally introduced by the history-index regression.

    Version 1.2.7 briefly changed ``history[-N]`` to ``history[N]``.  As the
    path is part of this integration's entity unique ID, Home Assistant added
    a duplicate entity and left the original one unavailable.  The API is
    oldest-first, so the legacy negative paths are also the correct paths.
    """
    try:
        registry = er.async_get(hass)
    except KeyError:
        # Lightweight unit-test Home Assistant doubles do not install a
        # registry; a real Home Assistant instance always has one.
        return

    prefix = f"korea_{device.unique_id}_current_bill_history["
    for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity_entry.platform == DOMAIN and entity_entry.unique_id.startswith(
            prefix
        ):
            registry.async_remove(entity_entry.entity_id)


@reconcile_entities("sensor")
async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Korea sensors from a config entry."""
    data: dict[str, Any] = hass.data[DOMAIN][entry.entry_id]
    service: str = entry.data.get("service")
    if entry.data.get("medical_group"):
        from .animal_medical.group import setup_platform

        setup_platform(hass, entry, async_add_entities, "sensor")
        return
    if service == "safety_alert" and entry.data.get("grouped"):
        from .safety_alert.group import setup_platform

        await setup_platform(hass, entry, async_add_entities, async_setup_entry)
        return

    if service == "cj_one_delivery":
        from .cj_one_delivery.sensor import async_setup_entry as async_setup_cj_sensors

        await async_setup_cj_sensors(hass, entry, async_add_entities)
        return

    if service == "animal_medical":
        from .animal_medical.compact_sensor import setup_compact_sensors
        from .animal_medical.sensor import AnimalMedicalSensor

        setup_compact_sensors(
            hass,
            entry,
            async_add_entities,
            AnimalMedicalSensor(data["coordinator"], dict(entry.data)),
        )
        return

    if service == "dh_lottery":
        from .lottery import (
            LotteryBalanceSensor,
            LotteryHistorySensor,
            LotteryLatestPurchasedGamesSensor,
            LotteryWinningNumbersSensor,
            Lotto645WinningNumbersSensor,
        )

        coordinator = data["coordinator"]
        async_add_entities(
            [
                LotteryBalanceSensor(coordinator),
                LotteryWinningNumbersSensor(coordinator),
                Lotto645WinningNumbersSensor(coordinator),
                LotteryLatestPurchasedGamesSensor(coordinator, "pension"),
                LotteryLatestPurchasedGamesSensor(coordinator, "lotto"),
                LotteryHistorySensor(
                    coordinator,
                    "purchases",
                    "연금복권 720+ 구매내역",
                    "mdi:ticket-confirmation-outline",
                ),
                LotteryHistorySensor(
                    coordinator, "wins", "연금복권 720+ 당첨내역", "mdi:trophy-outline"
                ),
                LotteryHistorySensor(
                    coordinator,
                    "high_prizes",
                    "연금복권 720+ 고액 당첨내역",
                    "mdi:cash-multiple",
                ),
                LotteryHistorySensor(
                    coordinator,
                    "lotto_purchases",
                    "로또 6/45 구매내역",
                    "mdi:ticket-confirmation-outline",
                ),
                LotteryHistorySensor(
                    coordinator,
                    "lotto_wins",
                    "로또 6/45 당첨내역",
                    "mdi:trophy-outline",
                ),
                LotteryHistorySensor(
                    coordinator,
                    "lotto_high_prizes",
                    "로또 6/45 고액 당첨내역",
                    "mdi:cash-multiple",
                ),
            ]
        )

        from .lottery_sensor import LotteryGameSensors

        games = LotteryGameSensors(hass, entry, coordinator, async_add_entities)
        await games.async_sync()
        entry.async_on_unload(coordinator.async_add_listener(games.async_request_sync))
        entry.async_on_unload(games.stop)
        return

    if service == "earthquake":
        from .earthquake.sensor import EarthquakeStatusSensor

        async_add_entities([EarthquakeStatusSensor(entry.entry_id)])
        return

    # Platform-native services do not store a legacy Device object, and transit
    # has multiple coordinators rather than one shared coordinator.
    coordinator: DataUpdateCoordinator = data.get("coordinator")
    device: DeviceType = data.get("device")
    entities = []

    if service == "kepco":
        entities = [
            KoreaSensor(
                coordinator,
                device,
                "usage_info",
                "SESS_CUSTNO",
                "고객번호",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "usage_info",
                "SESS_CNTR_KND_NM",
                "전력구분",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "usage_info",
                "SESS_MR_ST_DT",
                "검침시작일",
                SensorDeviceClass.DATE,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "usage_info",
                "SESS_MR_END_DT",
                "검침종료일",
                SensorDeviceClass.DATE,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "usage_info",
                "result.BILL_LAST_MONTH",
                "전월 요금",
                SensorDeviceClass.MONETARY,
                CURRENCY_KRW,
                SensorStateClass.TOTAL,
            ),
            KoreaSensor(
                coordinator,
                device,
                "usage_info",
                "result.PREDICT_TOTAL_CHARGE_REV",
                "당월 예상 요금",
                SensorDeviceClass.MONETARY,
                CURRENCY_KRW,
                SensorStateClass.TOTAL,
            ),
            KoreaSensor(
                coordinator,
                device,
                "usage_info",
                "result.BILL_LEVEL",
                "누진단계",
                None,
                "level",
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "usage_info",
                "result.TOTAL_CHARGE",
                "현재 요금",
                SensorDeviceClass.MONETARY,
                CURRENCY_KRW,
                SensorStateClass.TOTAL,
            ),
            KoreaSensor(
                coordinator,
                device,
                "usage_info",
                "result.PREDICT_KWH",
                "당월 예측 사용량",
                SensorDeviceClass.ENERGY,
                ENERGY_KILO_WATT_HOUR,
                SensorStateClass.TOTAL,
            ),
            KoreaSensor(
                coordinator,
                device,
                "recent_usage",
                "result.F_AP_QT",
                "현재 사용량",
                SensorDeviceClass.ENERGY,
                ENERGY_KILO_WATT_HOUR,
                SensorStateClass.TOTAL,
            ),
            KoreaSensor(
                coordinator,
                device,
                "usage_info",
                "result.F_AP_QT",
                "최근 사용량",
                SensorDeviceClass.ENERGY,
                ENERGY_KILO_WATT_HOUR,
                SensorStateClass.TOTAL_INCREASING,
            ),
            KoreaSensor(
                coordinator,
                device,
                "recent_usage",
                "result.ST_TIME",
                "최근 사용량 집계 일/시",
                SensorDeviceClass.TIMESTAMP,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "usage_info",
                "result.KWH_LAST_MONTH",
                "지난달 사용량",
                SensorDeviceClass.ENERGY,
                ENERGY_KILO_WATT_HOUR,
                SensorStateClass.TOTAL,
            ),
            KoreaSensor(
                coordinator,
                device,
                "power_planner",
                "MORNING_RATE",
                "오전 사용량 비율",
                None,
                "%",
                SensorStateClass.MEASUREMENT,
            ),
            KoreaSensor(
                coordinator,
                device,
                "power_planner",
                "AFTERNOON_RATE",
                "오후 사용량 비율",
                None,
                "%",
                SensorStateClass.MEASUREMENT,
            ),
            KoreaSensor(
                coordinator,
                device,
                "power_planner",
                "EVENING_RATE",
                "저녁 사용량 비율",
                None,
                "%",
                SensorStateClass.MEASUREMENT,
            ),
            KoreaSensor(
                coordinator,
                device,
                "power_planner",
                "NIGHT_RATE",
                "심야 사용량 비율",
                None,
                "%",
                SensorStateClass.MEASUREMENT,
            ),
        ]
        async_add_entities(entities)

    elif service == "gasapp":
        _remove_reindexed_gasapp_entities(hass, entry, device)
        entities = [
            KoreaSensor(
                coordinator,
                device,
                "current_bill",
                "history[-1].requestYm",
                "당월 검침일",
                SensorDeviceClass.DATE,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "current_bill",
                "history[-1].usageQty",
                "당월 가스 사용량",
                SensorDeviceClass.GAS,
                "m³",
                SensorStateClass.TOTAL,
            ),
            KoreaSensor(
                coordinator,
                device,
                "current_bill",
                "history[-1].chargeAmtQty",
                "당월 가스 요금",
                SensorDeviceClass.MONETARY,
                CURRENCY_KRW,
                SensorStateClass.TOTAL,
                value_transform=parse_charge_amount,
            ),
            KoreaSensor(
                coordinator,
                device,
                "current_bill",
                "history[-2].requestYm",
                "지난달 검침일",
                SensorDeviceClass.DATE,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "current_bill",
                "history[-2].usageQty",
                "지난달 가스 사용량",
                SensorDeviceClass.GAS,
                "m³",
                SensorStateClass.TOTAL,
            ),
            KoreaSensor(
                coordinator,
                device,
                "current_bill",
                "history[-2].chargeAmtQty",
                "지난달 가스 요금",
                SensorDeviceClass.MONETARY,
                CURRENCY_KRW,
                SensorStateClass.TOTAL,
                value_transform=parse_charge_amount,
            ),
            KoreaSensor(
                coordinator,
                device,
                "current_bill",
                "history[-3].requestYm",
                "지지난달 검침일",
                SensorDeviceClass.DATE,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "current_bill",
                "history[-3].usageQty",
                "지지난달 가스 사용량",
                SensorDeviceClass.GAS,
                "m³",
                SensorStateClass.TOTAL,
            ),
            KoreaSensor(
                coordinator,
                device,
                "current_bill",
                "history[-3].chargeAmtQty",
                "지지난달 가스 요금",
                SensorDeviceClass.MONETARY,
                CURRENCY_KRW,
                SensorStateClass.TOTAL,
                value_transform=parse_charge_amount,
            ),
            KoreaSensor(
                coordinator,
                device,
                "current_bill",
                "title1",
                "청구서 제목",
                None,
                None,
                None,
            ),
        ]
        async_add_entities(entities)

    elif service == "safety_alert":
        entities = [
            KoreaSensor(
                coordinator,
                device,
                "metadata",
                "count",
                "총 안전알림 수",
                None,
                "개",
                SensorStateClass.MEASUREMENT,
                default_value=0,
            ),
            KoreaSensor(
                coordinator,
                device,
                "parsed_data",
                "data[0].EMRGNCY_STEP_NM",
                "최신 알림 유형",
                None,
                None,
                None,
                default_value="없음",
            ),
            KoreaSensor(
                coordinator,
                device,
                "parsed_data",
                "data[0].DSSTR_SE_NM",
                "최신 재난 유형",
                None,
                None,
                None,
                default_value="없음",
            ),
            KoreaSensor(
                coordinator,
                device,
                "parsed_data",
                "data[0].MSG_CN",
                "최신 알림 내용",
                None,
                None,
                None,
                default_value="없음",
            ),
            KoreaSensor(
                coordinator,
                device,
                "parsed_data",
                "data[0].RCV_AREA_NM",
                "최신 알림 대상지",
                None,
                None,
                None,
                value_transform=lambda value: (
                    value if len(str(value)) < 250 else "전체"
                ),
                default_value="없음",
            ),
            KoreaSensor(
                coordinator,
                device,
                "parsed_data",
                "data[0].REGIST_DT",
                "최신 알림일자",
                SensorDeviceClass.TIMESTAMP,
                None,
                None,
            ),
        ]
        async_add_entities(entities)

    elif service == "goodsflow":
        entities = [
            KoreaSensor(
                coordinator,
                device,
                "parsed_data",
                "total_packages",
                "총 택배 수",
                None,
                "개",
                SensorStateClass.MEASUREMENT,
            ),
            KoreaSensor(
                coordinator,
                device,
                "parsed_data",
                "active_packages",
                "배송중인 택배",
                None,
                "개",
                SensorStateClass.MEASUREMENT,
            ),
            KoreaSensor(
                coordinator,
                device,
                "parsed_data",
                "delivered_packages",
                "배송완료 택배",
                None,
                "개",
                SensorStateClass.MEASUREMENT,
            ),
        ]
        async_add_entities(entities)

    elif service == "arisu":
        entities = [
            KoreaSensor(
                coordinator,
                device,
                "bill_data",
                "total_amount",
                "총 요금",
                SensorDeviceClass.MONETARY,
                CURRENCY_KRW,
                SensorStateClass.TOTAL,
            ),
            KoreaSensor(
                coordinator,
                device,
                "bill_data",
                "usage_info.current_usage",
                "당월 사용량",
                SensorDeviceClass.WATER,
                "m³",
                SensorStateClass.TOTAL,
            ),
            KoreaSensor(
                coordinator,
                device,
                "bill_data",
                "customer_info.address",
                "고객 주소",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "bill_data",
                "customer_info.payment_method",
                "납부 방법",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "bill_data",
                "arrears_info.overdue_amount",
                "연체 금액",
                SensorDeviceClass.MONETARY,
                CURRENCY_KRW,
                SensorStateClass.TOTAL,
            ),
            KoreaSensor(
                coordinator,
                device,
                "bill_data",
                "billing_month",
                "청구 월",
                None,
                None,
                None,
            ),
        ]
        async_add_entities(entities)

    elif service == "kakaomap":
        entities = [
            # 기본 정보
            KoreaSensor(
                coordinator,
                device,
                "start_address",
                "address",
                "출발지 주소",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "end_address",
                "address",
                "도착지 주소",
                None,
                None,
                None,
            ),
            # 추천 경로 정보
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "summary.recommended_route.time",
                "추천 경로 소요시간",
                SensorDeviceClass.DURATION,
                "min",
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "summary.recommended_route.fare",
                "추천 경로 요금",
                SensorDeviceClass.MONETARY,
                CURRENCY_KRW,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "summary.recommended_route.type",
                "추천 경로 교통수단",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "summary.recommended_route.transfers",
                "추천 경로 환승횟수",
                None,
                "회",
                SensorStateClass.MEASUREMENT,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "summary.recommended_route.walking_distance",
                "추천 경로 도보거리",
                SensorDeviceClass.DISTANCE,
                "m",
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "summary.recommended_route.walking_time",
                "추천 경로 도보시간",
                SensorDeviceClass.DURATION,
                "min",
                None,
            ),
            # 최단시간 경로
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "summary.fastest_route.time",
                "최단시간 경로 소요시간",
                SensorDeviceClass.DURATION,
                "min",
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "summary.fastest_route.fare",
                "최단시간 경로 요금",
                SensorDeviceClass.MONETARY,
                CURRENCY_KRW,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "summary.fastest_route.type",
                "최단시간 경로 교통수단",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "summary.fastest_route.transfers",
                "최단시간 경로 환승횟수",
                None,
                "회",
                SensorStateClass.MEASUREMENT,
            ),
            # 최소환승 경로
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "summary.least_transfer_route.time",
                "최소환승 경로 소요시간",
                SensorDeviceClass.DURATION,
                "min",
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "summary.least_transfer_route.fare",
                "최소환승 경로 요금",
                SensorDeviceClass.MONETARY,
                CURRENCY_KRW,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "summary.least_transfer_route.type",
                "최소환승 경로 교통수단",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "summary.least_transfer_route.transfers",
                "최소환승 경로 환승횟수",
                None,
                "회",
                SensorStateClass.MEASUREMENT,
            ),
            # 첫 번째 경로 상세 정보
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].time",
                "첫번째 경로 소요시간",
                SensorDeviceClass.DURATION,
                "min",
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].fare",
                "첫번째 경로 요금",
                SensorDeviceClass.MONETARY,
                CURRENCY_KRW,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].distance",
                "첫번째 경로 거리",
                SensorDeviceClass.DISTANCE,
                "km",
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].type",
                "첫번째 경로 교통수단",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].first_departure_info",
                "첫번째 경로 첫차 정보",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].next_departure_info",
                "첫번째 경로 다음차 정보",
                None,
                None,
                None,
            ),
            # 첫 번째 경로 상세 단계 정보 (steps)
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[0].information",
                "첫번째 경로 1단계 정보",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[0].action",
                "첫번째 경로 1단계 행동",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[1].information",
                "첫번째 경로 2단계 정보",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[1].type",
                "첫번째 경로 2단계 유형",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[1].distance.value",
                "첫번째 경로 2단계 거리",
                SensorDeviceClass.DISTANCE,
                "m",
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[1].time.value",
                "첫번째 경로 2단계 소요시간",
                SensorDeviceClass.DURATION,
                "s",
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[2].information",
                "첫번째 경로 3단계 정보",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[2].type",
                "첫번째 경로 3단계 유형",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[2].distance.value",
                "첫번째 경로 3단계 거리",
                SensorDeviceClass.DISTANCE,
                "m",
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[2].time.value",
                "첫번째 경로 3단계 소요시간",
                SensorDeviceClass.DURATION,
                "s",
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[3].information",
                "첫번째 경로 4단계 정보",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[3].type",
                "첫번째 경로 4단계 유형",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[3].distance.value",
                "첫번째 경로 4단계 거리",
                SensorDeviceClass.DISTANCE,
                "m",
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[3].time.value",
                "첫번째 경로 4단계 소요시간",
                SensorDeviceClass.DURATION,
                "s",
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[4].information",
                "첫번째 경로 5단계 정보",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[4].type",
                "첫번째 경로 5단계 유형",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[-2].information",
                "첫번째 경로 끝에서2단계 정보",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[-1].information",
                "첫번째 경로 마지막단계 정보",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "routes[0].steps[-1].action",
                "첫번째 경로 마지막단계 행동",
                None,
                None,
                None,
            ),
            # 전체 경로 통계
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "summary.route_summary",
                "경로 요약",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "summary.total_routes",
                "총 경로 수",
                None,
                "개",
                SensorStateClass.MEASUREMENT,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "summary.average_time",
                "평균 소요시간",
                SensorDeviceClass.DURATION,
                "min",
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "summary.average_fare",
                "평균 요금",
                SensorDeviceClass.MONETARY,
                CURRENCY_KRW,
                None,
            ),
            # 실시간 교통 정보
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "real_time_info.subway_delay",
                "지하철 지연 정보",
                None,
                None,
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "real_time_info.bus_arrival_time",
                "버스 도착 예정시간",
                SensorDeviceClass.DURATION,
                "min",
                None,
            ),
            KoreaSensor(
                coordinator,
                device,
                "transport_route",
                "last_updated",
                "마지막 업데이트",
                SensorDeviceClass.TIMESTAMP,
                None,
                None,
            ),
        ]
        async_add_entities(entities)
    elif service == "transit":
        from .transit.device import bus_stop_device, subway_device
        from .transit.sensor import BusArrivalSensor, SubwayArrivalSensor

        for station, coord in data.get("subway_coords", {}).items():
            for item in data.get("subway_items", []):
                if item["station"] != station:
                    continue
                di = subway_device(
                    item["station"], item["direction"], item.get("line_id", "")
                )
                for idx in range(2):
                    entities.append(
                        SubwayArrivalSensor(
                            coord,
                            item["station"],
                            item["direction"],
                            item.get("line_id", ""),
                            idx,
                            di,
                        )
                    )
        for stop in data.get("bus_stops", []):
            coord = data.get("bus_coords", {}).get(stop["stop_id"])
            if not coord:
                continue
            di = bus_stop_device(stop["stop_id"], stop["stop_name"])
            for bus_name in stop.get("buses", []):
                for idx in range(2):
                    entities.append(BusArrivalSensor(coord, bus_name, idx, di))
        async_add_entities(entities)

    elif service == "fuel":
        from .fuel.sensor import FuelAvgSensor, FuelLowSensor

        c = data["coordinator"]
        for cfg in data.get("configs", []):
            entities += [
                FuelAvgSensor(c, cfg["sido_code"], cfg["fuel_code"]),
                FuelLowSensor(c, cfg["sido_code"], cfg["fuel_code"]),
            ]
        async_add_entities(entities)

    elif service == "school":
        from .school.sensor import SchoolInfoSensor, SchoolLunchSensor

        entities = [
            SchoolLunchSensor(data["coordinator"], entry),
            SchoolInfoSensor(data["coordinator"], entry),
        ]
        async_add_entities(entities)

    elif service == "disaster":
        from .disaster.sensor import DisasterCountSensor, DisasterMessageSensor

        region = data.get("region", "")
        c = data["coordinator"]
        entities = [DisasterMessageSensor(c, region), DisasterCountSensor(c, region)]
        async_add_entities(entities)

    elif service == "pharmacy":
        from .animal_medical.compact_sensor import setup_compact_sensors
        from .pharmacy.sensor import PharmacySensor

        entities = [PharmacySensor(data["coordinator"], entry.data)]
        setup_compact_sensors(hass, entry, async_add_entities, entities[0])

    elif service == "airkorea":
        from .airkorea.sensor import (
            POLLUTANTS,
            AirQualitySensor,
            AirStagnationSensor,
            UVIndexSensor,
        )

        c = data["coordinator"]
        for st in data.get("stations", []):
            name = st["stationName"]
            for field, label, unit in POLLUTANTS:
                entities.append(AirQualitySensor(c, name, field, label, unit))
            entities.append(UVIndexSensor(c, name))
            entities.append(AirStagnationSensor(c, name))
        async_add_entities(entities)


class KoreaSensor(CoordinatorEntity, SensorEntity):
    """Generic Korea sensor using unified data access pattern."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: DataUpdateCoordinator,
        device: DeviceType,
        data_key: str | None,
        value_key: str | None,
        name: str,
        device_class: SensorDeviceClass | None,
        unit: str | None,
        state_class: SensorStateClass | None,
        icon: str | None = None,
        value_translation: Callable[[Any], Any] | None = None,
        value_transform: Callable[[Any], Any] | None = None,
        default_value: Any = None,
    ) -> None:
        """Initialize the Korea sensor."""
        super().__init__(coordinator)
        self._device: DeviceType = device
        self._data_key: str = data_key
        self._value_key: str = value_key
        self._value_translation: Callable[[Any], Any] | None = value_translation
        self._value_transform: Callable[[Any], Any] | None = value_transform
        self._default_value = default_value
        self._attr_name: str = name
        self._attr_device_class: SensorDeviceClass | None = device_class
        self._attr_native_unit_of_measurement: str | None = unit
        self._attr_state_class: SensorStateClass | None = state_class
        self._attr_icon: str | None = icon
        self._attr_unique_id: str = (
            f"korea_{device.unique_id}_{data_key}_{value_key.replace('.', '_')}"
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return self._device.device_info

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self._device.available and self.coordinator.last_update_success

    @property
    def native_value(self) -> Any:
        """Return the native value of the sensor."""
        if not self.coordinator.data:
            return self._default_value

        if self.coordinator.data is not None and self._value_translation:
            # Apply custom value translation if provided
            return self._value_translation(self.coordinator.data)

        data_source: dict[str, Any] | None = self.coordinator.data.get(self._data_key)
        if not data_source:
            return self._default_value

        raw_value = get_value_from_path(data_source, self._value_key)

        if raw_value is None:
            return self._default_value

        if self._value_transform:
            return self._value_transform(raw_value)

        # Convert string values to appropriate types for specific device classes
        if raw_value is not None and self._attr_device_class:
            if self._attr_device_class == SensorDeviceClass.DATE:
                # Parse date values
                if isinstance(raw_value, str):
                    parsed_date = parse_date_value(raw_value)
                    if parsed_date:
                        return parsed_date.date()
                    return None

            elif self._attr_device_class == SensorDeviceClass.TIMESTAMP:
                # Parse datetime values
                if isinstance(raw_value, str):
                    parsed_datetime = parse_date_value(raw_value)
                    if parsed_datetime:
                        return parsed_datetime
                    return None
                # If it's already a datetime object, return it as-is
                elif isinstance(raw_value, datetime):
                    return parse_date_value(raw_value.isoformat())

            elif (
                self._attr_device_class == SensorDeviceClass.MONETARY
                or self._attr_device_class == SensorDeviceClass.DISTANCE
                or self._attr_device_class == SensorDeviceClass.GAS
                or self._attr_device_class == SensorDeviceClass.WATER
            ):
                # Extract numeric value from strings like "1,550원"
                if isinstance(raw_value, str):
                    import re

                    numeric_match = re.search(r"[\d,]+", raw_value)
                    if numeric_match:
                        numeric_str = numeric_match.group().replace(",", "")
                        try:
                            return int(numeric_str)
                        except ValueError:
                            return None
            elif self._attr_device_class == SensorDeviceClass.DURATION and isinstance(
                raw_value, str
            ):
                # Extract numeric value from strings like "28분"
                import re

                numeric_match = re.search(r"\d+", raw_value)
                if numeric_match:
                    try:
                        return int(numeric_match.group())
                    except ValueError:
                        return None

        return raw_value
