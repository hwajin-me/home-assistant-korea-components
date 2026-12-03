"""Facility selection for reconfiguring or re-authenticating a medical group."""

from unittest.mock import MagicMock, patch

import pytest
import voluptuous as vol

from custom_components.korea_incubator.animal_medical.group import FacilityEntry
from custom_components.korea_incubator.animal_medical.group_flow import (
    MedicalGroupFlow,
    facility_form,
)


def _parent(group: bool = True) -> MagicMock:
    parent = MagicMock()
    parent.data = {
        "medical_group": group,
        "facilities": {
            "k1": {
                "data": {"business_name": "병원1"},
                "options": {},
                "unique_id": None,
            },
            "k2": {
                "data": {"business_name": "병원2"},
                "options": {},
                "unique_id": None,
            },
        },
    }
    return parent


class _Base:
    """Stand-in for the integration's config flow that the mixin wraps."""

    def __init__(self, context=None, entry=None):
        self.hass = MagicMock()
        self.context = context or {"source": "reconfigure"}
        self._entry = entry or _parent()
        self.calls = []

    def _get_reconfigure_entry(self):
        return self._entry

    def _get_reauth_entry(self):
        return self._entry

    async def async_step_reconfigure(self, user_input=None):
        self.calls.append(("reconfigure", user_input))
        return {"step": "base_reconfigure"}

    async def async_step_reauth(self, entry_data):
        self.calls.append(("reauth", entry_data))
        return {"step": "base_reauth"}

    def async_update_reload_and_abort(self, entry, **kwargs):
        self.calls.append(("update", entry, kwargs))
        return {"step": "base_update"}

    def async_show_form(self, **kwargs):
        return {"type": "form", **kwargs}

    def async_abort(self, reason):
        return {"type": "abort", "reason": reason}


class _Flow(MedicalGroupFlow, _Base):
    pass


def _options(form):
    return form["data_schema"].schema[next(iter(form["data_schema"].schema))].container


def test_facility_form_lists_every_member_by_business_name():
    flow = _Flow()
    form = facility_form(flow, flow._entry)
    assert form["step_id"] == "medical_facility"
    assert _options(form) == {"k1": "병원1", "k2": "병원2"}
    assert facility_form(flow, flow._entry, step_id="other")["step_id"] == "other"
    with pytest.raises(vol.Invalid):
        form["data_schema"]({"facility": "missing"})


@pytest.mark.asyncio
async def test_reconfigure_of_a_group_asks_which_facility():
    flow = _Flow()
    result = await flow.async_step_reconfigure()
    assert result["step_id"] == "medical_facility"
    assert flow._medical_group_parent is flow._entry
    assert flow.calls == []


@pytest.mark.asyncio
async def test_reconfigure_of_a_plain_entry_is_left_to_the_base_flow():
    flow = _Flow(entry=_parent(group=False))
    assert await flow.async_step_reconfigure({"a": 1}) == {"step": "base_reconfigure"}
    assert flow.calls == [("reconfigure", {"a": 1})]


@pytest.mark.asyncio
async def test_reauth_of_a_group_asks_which_facility():
    flow = _Flow({"source": "reauth"})
    result = await flow.async_step_reauth({"medical_group": True})
    assert result["step_id"] == "medical_facility"
    assert flow._medical_group_parent is flow._entry
    assert flow.calls == []


@pytest.mark.asyncio
async def test_reauth_of_a_plain_entry_is_left_to_the_base_flow():
    flow = _Flow({"source": "reauth"})
    assert await flow.async_step_reauth({"x": 1}) == {"step": "base_reauth"}
    assert flow.calls == [("reauth", {"x": 1})]


@pytest.mark.asyncio
async def test_facility_step_shows_the_form_until_a_valid_facility_is_chosen():
    flow = _Flow()
    flow._medical_group_parent = flow._entry
    assert (await flow.async_step_medical_facility())["step_id"] == "medical_facility"
    again = await flow.async_step_medical_facility({"facility": "missing"})
    assert again["step_id"] == "medical_facility"
    assert not hasattr(flow, "_medical_facility_entry")


@pytest.mark.asyncio
async def test_choosing_a_facility_continues_the_base_reconfigure_flow():
    flow = _Flow()
    flow._medical_group_parent = flow._entry
    assert await flow.async_step_medical_facility({"facility": "k2"}) == {
        "step": "base_reconfigure"
    }
    assert isinstance(flow._medical_facility_entry, FacilityEntry)
    assert flow._medical_facility_entry.key == "k2"
    # The base flow now edits the chosen facility rather than the whole group.
    assert flow._get_reconfigure_entry() is flow._medical_facility_entry
    assert flow._get_reauth_entry() is flow._medical_facility_entry


@pytest.mark.asyncio
async def test_choosing_a_facility_continues_the_base_reauth_flow():
    flow = _Flow({"source": "reauth"})
    flow._medical_group_parent = flow._entry
    result = await flow.async_step_medical_facility({"facility": "k1"})
    assert result == {"step": "base_reauth"}
    assert flow.calls == [("reauth", flow._medical_facility_entry.data)]


def test_updating_a_whole_entry_is_left_to_the_base_flow():
    flow = _Flow()
    plain = MagicMock()
    assert flow.async_update_reload_and_abort(plain, data={"a": 1}) == {
        "step": "base_update"
    }
    assert flow.calls == [("update", plain, {"data": {"a": 1}})]


@pytest.mark.parametrize(
    ("source", "kwargs", "expected_data", "reason"),
    [
        ("reconfigure", {"data": {"new": 1}}, {"new": 1}, "reconfigure_successful"),
        (
            "reauth",
            {"data_updates": {"api_key": "k"}},
            {"business_name": "병원1", "api_key": "k"},  # merged into member data
            "reauth_successful",
        ),
    ],
)
def test_updating_a_facility_saves_only_that_member(
    source, kwargs, expected_data, reason
):
    flow = _Flow({"source": source})
    view = FacilityEntry(_parent(), "k1")
    with patch(
        "custom_components.korea_incubator.animal_medical.group_flow.save_facility"
    ) as save:
        result = flow.async_update_reload_and_abort(view, options={"o": 1}, **kwargs)
    assert result == {"type": "abort", "reason": reason}
    save.assert_called_once_with(flow.hass, view, data=expected_data, options={"o": 1})
