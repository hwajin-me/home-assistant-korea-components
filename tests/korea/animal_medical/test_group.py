"""Flat medical service group: facilities, migration, setup and cleanup."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState

from custom_components.korea_incubator.animal_medical import group
from custom_components.korea_incubator.const import DOMAIN

PREFIX = "custom_components.korea_incubator.animal_medical.group"


def _data(number: str, kind: str = "hospital") -> dict:
    return {
        "service": "animal_medical",
        "institution_type": kind,
        "municipality_code": "3000000",
        "management_number": number,
        "business_name": f"병원{number}",
    }


def _entry(entry_id: str, number: str = "A1", **extra) -> MagicMock:
    entry = MagicMock()
    entry.entry_id = entry_id
    entry.data = {**_data(number), **extra.pop("data", {})}
    entry.options = extra.pop("options", {})
    entry.unique_id = extra.pop("unique_id", None)
    entry.disabled_by = extra.pop("disabled_by", None)
    entry.state = extra.pop("state", ConfigEntryState.NOT_LOADED)
    entry.update_listeners = extra.pop("update_listeners", [])
    return entry


def _parent(**extra) -> MagicMock:
    parent = _entry("parent", **extra)
    parent.data = {
        **parent.data,
        "medical_group": True,
        "facilities": {
            "k1": {"data": _data("A1"), "options": {"o": 1}, "unique_id": "u1"}
        },
    }
    return parent


@pytest.fixture
def hass() -> MagicMock:
    hass = MagicMock()
    hass.data = {}
    hass.config_entries.async_update_entry.return_value = True
    hass.config_entries.async_remove = AsyncMock()
    return hass


# ── FacilityEntry ────────────────────────────────────────────────────


def test_facility_entry_exposes_member_fields_and_parent_attributes():
    parent = _parent()
    parent.title = "동물병원"
    view = group.FacilityEntry(parent, "k1")
    assert view.data == _data("A1")
    assert view.options == {"o": 1}
    assert view.unique_id == "u1"
    assert view.title == "동물병원"  # everything else falls through to the parent

    parent.data["facilities"]["k1"] = {}
    assert view.options == {} and view.unique_id == {}


# ── save_facility ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("changed", "listeners", "reload"),
    [(True, [object()], False), (False, [object()], True), (True, [], True)],
)
def test_save_facility_updates_member_and_reloads_when_needed(
    hass, changed, listeners, reload
):
    parent = _parent(update_listeners=listeners)
    hass.config_entries.async_update_entry.return_value = changed
    group.save_facility(
        hass,
        group.FacilityEntry(parent, "k1"),
        data={"x": 1},
        options={"y": 2},
        unique_id="u9",
    )
    new = hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert new["facilities"]["k1"] == {
        "data": {"x": 1},
        "options": {"y": 2},
        "unique_id": "u9",
    }
    assert new["medical_group"] is True
    assert hass.config_entries.async_schedule_reload.called is reload


def test_save_facility_keeps_untouched_fields(hass):
    parent = _parent(update_listeners=[object()])
    group.save_facility(hass, group.FacilityEntry(parent, "k1"), options={"y": 2})
    member = hass.config_entries.async_update_entry.call_args.kwargs["data"][
        "facilities"
    ]["k1"]
    assert member == {"data": _data("A1"), "options": {"y": 2}, "unique_id": "u1"}


# ── add_facility ─────────────────────────────────────────────────────


def _flow(entries, unique_id="new-uid"):
    flow = MagicMock()
    flow.unique_id = unique_id
    flow._async_current_entries.return_value = entries
    flow.async_abort.side_effect = lambda reason: {"type": "abort", "reason": reason}
    return flow


@pytest.mark.parametrize(
    "entries",
    [
        [],
        [_entry("plain")],  # not a group
        [_parent()],  # a group, but of another institution type
    ],
)
def test_add_facility_without_matching_group_returns_none(entries):
    flow = _flow(entries)
    data = (
        _data("B2", "pharmacy")
        if entries and entries[0].entry_id == "parent"
        else _data("B2")
    )
    assert group.add_facility(flow, data) is None


@pytest.mark.parametrize(
    "data",
    [_data("A1"), _data("B2")],  # same institution / same unique id
    ids=["same-institution", "same-unique-id"],
)
def test_add_facility_rejects_duplicates(data):
    parent = _parent()
    flow = _flow(
        [parent], unique_id="u1" if data["management_number"] == "B2" else "other"
    )
    result = group.add_facility(flow, data)
    assert result == {"type": "abort", "reason": "already_configured"}
    flow.hass.config_entries.async_update_entry.assert_not_called()


def test_add_facility_appends_new_member():
    parent = _parent()
    flow = _flow([parent])
    result = group.add_facility(flow, _data("B2"), {"opt": True})
    assert result == {"type": "abort", "reason": "medical_added"}
    members = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"][
        "facilities"
    ]
    assert len(members) == 2
    added = next(m for k, m in members.items() if k != "k1")
    assert added == {
        "data": _data("B2"),
        "options": {"opt": True},
        "unique_id": "new-uid",
    }

    group.add_facility(flow, _data("C3"))  # options default to {}
    added = list(
        flow.hass.config_entries.async_update_entry.call_args.kwargs["data"][
            "facilities"
        ].values()
    )
    assert added[-1]["options"] == {}


# ── migrate ──────────────────────────────────────────────────────────


@pytest.fixture
def registries():
    registry, devices = MagicMock(), MagicMock()
    entity = SimpleNamespace(entity_id="sensor.a")
    device = SimpleNamespace(id="dev1")
    with (
        patch(f"{PREFIX}.er.async_get", return_value=registry),
        patch(f"{PREFIX}.dr.async_get", return_value=devices),
        patch(f"{PREFIX}.er.async_entries_for_config_entry", return_value=[entity]),
        patch(f"{PREFIX}.dr.async_entries_for_config_entry", return_value=[device]),
    ):
        yield registry, devices


def test_migrate_merges_unloaded_entries_into_one_parent(hass, registries):
    registry, devices = registries
    calls = []

    def new_api(device_id, new_config_entry_id=None):
        calls.append((device_id, new_config_entry_id))

    devices.async_update_device = new_api
    current = _entry("e1", "A1", unique_id="u1")
    other = _entry("e2", "B2", unique_id="u2")
    loaded = _entry("e3", "C3", state=ConfigEntryState.LOADED)
    disabled = _entry("e4", "D4", disabled_by="user")
    merged = _entry("e5", "E5", data={"merged_into": "x"})
    other_type = _entry("e6", "F6", data={"institution_type": "pharmacy"})
    hass.config_entries.async_entries.return_value = [
        current,
        other,
        loaded,
        disabled,
        merged,
        other_type,
    ]

    parent = group.migrate(hass, current)

    assert parent is current  # no disabled-free group exists yet -> current wins
    data = hass.config_entries.async_update_entry.call_args_list[-2].kwargs["data"]
    assert set(data["facilities"]) == {"e1", "e2"}
    assert data["medical_group"] is True
    # Entities move to the parent; the merged source is flagged and its device moved.
    registry.async_update_entity.assert_any_call("sensor.a", config_entry_id="e1")
    assert calls == [("dev1", "e1")]
    hass.config_entries.async_update_entry.assert_called_with(
        other, data={**other.data, "merged_into": "e1"}
    )


def test_migrate_uses_existing_enabled_group_and_old_device_api(hass, registries):
    _, devices = registries

    calls = []

    def legacy_update(device_id, add_config_entry_id=None, remove_config_entry_id=None):
        calls.append(
            {
                k: v
                for k, v in (
                    ("add_config_entry_id", add_config_entry_id),
                    ("remove_config_entry_id", remove_config_entry_id),
                )
                if v
            }
        )

    devices.async_update_device = legacy_update
    parent = _parent()
    source = _entry("e2", "B2")
    hass.config_entries.async_entries.return_value = [parent, source]

    assert group.migrate(hass, source) is parent
    assert calls == [
        {"add_config_entry_id": "parent"},
        {"remove_config_entry_id": "e2"},
    ]
    facilities = hass.config_entries.async_update_entry.call_args_list[0].kwargs[
        "data"
    ]["facilities"]
    assert set(facilities) == {"k1", "e2"}


def test_migrate_skips_disabled_group_and_is_idempotent(hass, registries):
    disabled_group = _parent(disabled_by="user")
    current = _entry("e1", "A1")
    hass.config_entries.async_entries.return_value = [disabled_group, current]
    assert group.migrate(hass, current) is current

    # A parent that already is the only entry keeps its own facilities untouched.
    lone = _parent()
    hass.config_entries.async_entries.return_value = [lone]
    hass.config_entries.async_update_entry.reset_mock()
    assert group.migrate(hass, lone) is lone
    hass.config_entries.async_update_entry.assert_not_called()


def test_migrate_does_not_move_devices_of_the_parent_itself(hass, registries):
    _, devices = registries
    current = _entry("e1", "A1")
    hass.config_entries.async_entries.return_value = [current]
    assert group.migrate(hass, current) is current
    devices.async_update_device.assert_not_called()
    hass.config_entries.async_update_entry.assert_called_once()


# ── setup / cleanup ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_setup_non_parent_entry_only_schedules_cleanup(hass):
    entry = _entry("e2", "B2")
    parent = _parent()
    with (
        patch(f"{PREFIX}.migrate", return_value=parent),
        patch(f"{PREFIX}.cleanup", new=MagicMock(return_value="coro")),
    ):
        hass.async_create_task = MagicMock(
            return_value=SimpleNamespace(done=lambda: False)
        )
        assert await group.setup(hass, entry, ["sensor"]) is True
        hass.async_create_task.assert_called_once()

        # A cleanup task that is still running is not scheduled twice.
        hass.async_create_task.reset_mock()
        assert await group.setup(hass, entry, ["sensor"]) is True
        hass.async_create_task.assert_not_called()
    assert DOMAIN not in hass.data


@pytest.mark.asyncio
@pytest.mark.parametrize("running", [True, False])
async def test_setup_parent_builds_a_coordinator_per_facility(hass, running):
    parent = _parent()
    parent.data["facilities"]["k2"] = {
        "data": _data("B2"),
        "options": {},
        "unique_id": None,
    }
    hass.is_running = running
    hass.async_create_task = MagicMock(return_value=SimpleNamespace(done=lambda: True))
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    coordinators = []

    def make(*args, **kwargs):
        coordinator = MagicMock()
        coordinator.async_restore = AsyncMock()
        coordinator.async_refresh = AsyncMock()
        coordinators.append(coordinator)
        return coordinator

    with (
        patch(f"{PREFIX}.migrate", return_value=parent),
        patch(f"{PREFIX}.cleanup", new=MagicMock(return_value="coro")),
        patch(
            "custom_components.korea_incubator.animal_medical.coordinator.AnimalMedicalCoordinator",
            side_effect=make,
        ),
        patch(f"{PREFIX}.register_medical_action") as register,
    ):
        assert await group.setup(hass, parent, ["sensor"]) is True

    store = hass.data[DOMAIN]["parent"]
    assert set(store["facilities"]) == {"k1", "k2"}
    assert register.call_count == 2
    assert all(c.async_refresh.await_count == 1 for c in coordinators)
    # Cached state is restored only while HA is still starting up.
    assert all(
        c.async_restore.await_count == (0 if running else 1) for c in coordinators
    )
    hass.config_entries.async_forward_entry_setups.assert_awaited_once_with(
        parent, ["sensor"]
    )
    parent.async_on_unload.assert_called_once()

    # A second setup in the same startup does not restore a started facility twice.
    with (
        patch(f"{PREFIX}.migrate", return_value=parent),
        patch(
            "custom_components.korea_incubator.animal_medical.coordinator.AnimalMedicalCoordinator",
            side_effect=make,
        ),
        patch(f"{PREFIX}.register_medical_action"),
        patch(f"{PREFIX}.cleanup", new=MagicMock(return_value="coro")),
    ):
        hass.is_running = False
        await group.setup(hass, parent, ["sensor"])
    assert coordinators[-1].async_restore.await_count == 0


@pytest.mark.asyncio
async def test_cleanup_removes_every_merged_entry(hass):
    merged = [
        _entry("m1", data={"merged_into": "p"}),
        _entry("m2", data={"merged_into": "p"}),
    ]
    live = _entry("live")
    pool = [*merged, live]

    async def remove(entry_id):
        pool[:] = [e for e in pool if e.entry_id != entry_id]

    hass.config_entries.async_entries.side_effect = lambda domain: list(pool)
    hass.config_entries.async_remove.side_effect = remove
    await group.cleanup(hass)
    assert [e.entry_id for e in pool] == ["live"]
    assert hass.config_entries.async_remove.await_count == 2


# ── platforms / device removal ───────────────────────────────────────


@pytest.mark.parametrize(
    ("platform", "expected"),
    [("sensor", "compact"), ("binary_sensor", 2), ("calendar", 1)],
)
def test_setup_platform_builds_entities_for_loaded_facilities(hass, platform, expected):
    parent = _parent()
    parent.data["facilities"]["gone"] = {
        "data": _data("Z9"),
        "options": {},
        "unique_id": None,
    }
    hass.data[DOMAIN] = {
        "parent": {"facilities": {"k1": MagicMock()}}
    }  # "gone" not loaded
    add = MagicMock()
    mod = "custom_components.korea_incubator.animal_medical"
    with (
        patch(f"{mod}.sensor.AnimalMedicalSensor") as sensor,
        patch(f"{mod}.compact_sensor.setup_compact_sensors") as compact,
        patch(f"{mod}.binary_sensor.MedicalBinarySensor") as binary,
        patch(f"{mod}.calendar.MedicalHoursCalendar") as calendar,
    ):
        group.setup_platform(hass, parent, add, platform)

    sensor.assert_called_once()
    if platform == "sensor":
        compact.assert_called_once_with(hass, parent, add, sensor.return_value)
        add.assert_not_called()
    elif platform == "binary_sensor":
        assert binary.call_count == expected
        assert len(add.call_args.args[0]) == expected
    else:
        calendar.assert_called_once()
        assert len(add.call_args.args[0]) == expected


def test_remove_device_drops_only_the_matching_facility(hass):
    parent = _parent()
    parent.data["facilities"]["k2"] = {
        "data": _data("B2"),
        "options": {},
        "unique_id": None,
    }
    ident = group.institution_identifier(_data("B2"))

    assert group.remove_device(
        hass, parent, SimpleNamespace(identifiers={(DOMAIN, ident)})
    )
    kept = hass.config_entries.async_update_entry.call_args.kwargs["data"]["facilities"]
    assert set(kept) == {"k1"}

    hass.config_entries.async_update_entry.reset_mock()
    assert not group.remove_device(
        hass, parent, SimpleNamespace(identifiers={(DOMAIN, "none")})
    )
    hass.config_entries.async_update_entry.assert_not_called()
