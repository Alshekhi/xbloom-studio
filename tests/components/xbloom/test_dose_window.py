"""A per-brew dose stays inside what the recipe's cup can brew, and get_recipe says what that is."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.xbloom import check_dose, dose_window
from xbloom import spec

from .test_brew_completion_contract import _FakeBle, _Entry, _make_hass, _setup_and_get_handlers


def test_each_cup_has_its_own_window_from_the_spec():
    for cup in spec.CUP_TYPES:
        assert dose_window({"cup_type": cup.api}) == (cup.dose.min, cup.dose.max)
    assert dose_window({"cup_type": "3"}) == (spec.CUP_DOSE[3].min, spec.CUP_DOSE[3].max)
    assert dose_window({}) is None
    assert dose_window({"cup_type": "glass"}) is None
    assert dose_window({"cup_type": 99}) is None


def test_a_dose_outside_the_window_is_refused_with_the_window_named():
    low, high = dose_window({"cup_type": 2})
    check_dose({"cup_type": 2}, low)
    check_dose({"cup_type": 2}, high)
    with pytest.raises(HomeAssistantError) as raised:
        check_dose({"cup_type": 2}, low - 1)
    assert raised.value.translation_key == "dose_out_of_range"
    assert raised.value.translation_placeholders == {"dose": f"{low - 1:g}", "min": f"{low:g}", "max": f"{high:g}"}
    with pytest.raises(HomeAssistantError):
        check_dose({"cup_type": 2}, high + 0.5)
    check_dose({}, 1)                         # a cup it cannot tell: nothing to check against


async def test_get_recipe_returns_its_dose_range_and_start_brew_refuses_a_dose_outside_it():
    hass = _make_hass()
    entry = _Entry()
    with patch("custom_components.xbloom._resolve_ble_device",
               AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF"))), \
         patch("xbloom.ble.XBloomBleClient", _FakeBle):
        handlers = await _setup_and_get_handlers(hass, entry)
        found = await handlers["get_recipe"](MagicMock(data={"name": "Test Recipe One"}))
        cup = spec.CUP_DOSE[3]
        assert found["dose_range"] == {"min": cup.min, "max": cup.max}
        assert (await handlers["get_recipe"](MagicMock(data={"name": "Nothing"}))) == {"recipe": None, "dose_range": None}
        before = len(_FakeBle.instances)
        with pytest.raises(HomeAssistantError):
            await handlers["start_brew"](MagicMock(data={"recipe_name": "Test Recipe One", "dose": cup.min - 1}))
        assert len(_FakeBle.instances) == before   # refused before anything reached the machine


async def test_a_recipes_own_dose_is_brewed_even_outside_its_cups_window(monkeypatch):
    from . import test_brew_completion_contract as rig

    monkeypatch.setitem(rig._RECIPE, "dose_g", 30)        # an imported recipe saved past its cup's window
    hass = _make_hass()
    entry = _Entry()
    with patch("custom_components.xbloom._resolve_ble_device",
               AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF"))), \
         patch("xbloom.ble.XBloomBleClient", _FakeBle):
        handlers = await _setup_and_get_handlers(hass, entry)
        await handlers["start_brew"](MagicMock(data={"recipe_name": "Test Recipe One", "dose": 30}))
        for task in entry.tasks:
            await task


def test_a_run_refused_before_it_was_dispatched_is_forgotten():
    from custom_components.xbloom.callbacks import Callbacks

    callbacks = Callbacks.__new__(Callbacks)
    callbacks._pending = {}
    callbacks.arm("run-1", "agent", None, False)
    callbacks.forget("run-1")
    callbacks.forget("never-armed")
    assert callbacks._pending == {}
