"""Calendar platform dispatcher."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_ENTRY_TYPE, DOMAIN, ENTRY_AIRKOREA, ENTRY_SCHOOL, ENTRY_WEATHER
from .entity_reconfigure import reconcile_entities


@reconcile_entities("calendar")
async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    etype = entry.data.get(CONF_ENTRY_TYPE)
    store = hass.data[DOMAIN][entry.entry_id]
    if entry.data.get("medical_group"):
        from .animal_medical.group import setup_platform

        setup_platform(hass, entry, async_add_entities, "calendar")
        return

    if etype in ("animal_medical", "pharmacy"):
        from .animal_medical.calendar import MedicalHoursCalendar

        async_add_entities(
            [MedicalHoursCalendar(store["coordinator"], dict(entry.data))]
        )
        return

    if etype == ENTRY_WEATHER:
        from .weather.calendar import KMAWeatherCalendar

        async_add_entities(
            [KMAWeatherCalendar(store["coordinator"], ac) for ac in store["area_codes"]]
        )

    elif etype == ENTRY_SCHOOL:
        from .school.calendar import SchoolCalendar, SchoolClassCalendar

        coord = store["coordinator"]
        entities = [SchoolCalendar(coord, entry)]
        for gc in coord.grade_classes:
            entities.append(SchoolClassCalendar(coord, entry, gc))
        async_add_entities(entities)
    elif etype == ENTRY_AIRKOREA:
        from .airkorea.sensor import AirForecastCalendar

        c = store["coordinator"]
        sido = entry.data.get("sido", "")
        entities = [
            AirForecastCalendar(c, st["stationName"], sido)
            for st in store.get("stations", [])
        ]
        async_add_entities(entities)
