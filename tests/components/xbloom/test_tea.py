"""Tea recipes: brewed through the tea insert, grinder off, water set per pour."""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from xbloom.recipe_validate import normalize_recipe

from custom_components.xbloom import is_tea
from custom_components.xbloom.ble_entities import CMD_BLOOM

from . import test_brew_completion_contract as contract
from .test_brew_completion_contract import _Entry, _FakeBle, _fired, _make_hass, _reset_fake_ble, _setup_and_get_handlers  # noqa: F401
from .test_build_recipe_service import _handlers


def _pour(volume):
    return {"volume_ml": volume, "temperature_c": 98, "pattern": 3, "flow_rate": 3.5,
            "pause_s": 90, "agitate_before": 2, "agitate_after": 2}


def _tea(**kw):
    recipe = {
        "id": "tea-1", "name": "Black tea", "cup_type": 4, "dose_g": 5,
        "grinder_size_enabled": 2, "grinder_size": 50, "rpm": 100,
        "pours": [_pour(85), _pour(85)], "pour_count": 2,
    }
    recipe.update(kw)
    return recipe


def test_only_the_tea_cup_is_tea():
    assert is_tea(_tea())
    assert is_tea(_tea(cup_type="4"))
    assert not is_tea(_tea(cup_type=1))
    assert not is_tea(_tea(cup_type=True))
    assert not is_tea({})


async def _start(recipe, data, brew=None):
    hass, entry = _make_hass(), _Entry()
    brew = brew or AsyncMock()
    with patch("custom_components.xbloom._resolve_ble_device",
               AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF"))), \
         patch("xbloom.ble.XBloomBleClient", _FakeBle), patch.object(_FakeBle, "brew", brew):
        handlers = await _setup_and_get_handlers(hass, entry)
        entry.runtime_data.coordinator.data = [recipe]
        await handlers["start_brew"](MagicMock(data={"recipe_name": recipe["name"], **data}))
        await entry.tasks[0]
    return hass, brew.await_args.args[0]


async def test_start_brew_sends_a_tea_with_its_full_water():
    _, sent = await _start(_tea(), {})
    assert sent == _tea()


async def test_a_tea_ignores_the_coffee_overrides():
    _, sent = await _start(_tea(), {"use_preground": False, "dose": 15, "ratio": 16})
    assert sent == _tea()


async def test_a_tea_whose_water_cannot_be_sent_is_refused_before_brewing():
    tea = _tea(pours=[_pour(v) for v in (240, 240, 239, 138)], pour_count=4)
    with pytest.raises(HomeAssistantError, match="tea_water_not_encodable"):
        await _start(tea, {})


async def test_a_tea_takes_the_temperature_override():
    _, sent = await _start(_tea(), {"temperature": 90.0})
    assert [p["temperature_c"] for p in sent["pours"]] == [90.0, 90.0]


async def test_a_tea_says_so_on_its_brew_events():
    hass, _ = await _start(_tea(), {})
    assert [e["is_tea"] for e in _fired(hass, "xbloom_brew_started")] == [True]
    assert [e["is_tea"] for e in _fired(hass, "xbloom_brew_completed")] == [True]


async def test_a_coffee_says_nothing_of_tea_on_its_brew_events():
    hass, _ = await _start(_tea(id="coffee-1", name="Coffee", cup_type=1, dose_g=15), {})
    events = _fired(hass, "xbloom_brew_started") + _fired(hass, "xbloom_brew_completed")
    assert len(events) == 2
    assert not any("is_tea" in data for data in events)


async def test_a_tea_that_fails_says_so():
    hass, _ = await _start(_tea(), {}, AsyncMock(side_effect=RuntimeError("no water")))
    assert [e["is_tea"] for e in _fired(hass, "xbloom_brew_failed")] == [True]


# ── A tea uses no coffee: the bag picked beside it stays picked ─────────────

def _a_tea_instead():
    return patch.object(contract, "_RECIPE", _tea(id=contract._RECIPE["id"],
                                                  name=contract._RECIPE["name"]))


_POURED_THEN_STOPPED = [
    {"cmd": contract.CMD_RECIPE_BREW_START},
    {"cmd": CMD_BLOOM},
    {"cmd": contract.CMD_MACHINE_ACTIVITY, "activity": contract.ACTIVITY_HOME},
]


async def test_a_finished_tea_used_no_coffee_but_was_made():
    with _a_tea_instead(), \
         patch("custom_components.xbloom.BREW_END_GRACE_S", 0.01):
        told = await contract._ended_with([{"cmd": contract.CMD_BREW_END}])
    assert told == ["tea"]


async def test_a_tea_stopped_after_pouring_used_no_coffee():
    with _a_tea_instead():
        told = await contract._ended_with(_POURED_THEN_STOPPED)
    assert told == [False]


async def test_a_tea_never_grinds():
    grinds: list = []
    tea = _tea(id=contract._RECIPE["id"], name=contract._RECIPE["name"], grinder_size_enabled=1)
    with patch.object(contract, "_RECIPE", tea):
        await contract._ended_with(_POURED_THEN_STOPPED, grinds=grinds)
    assert grinds[0] is False


async def test_a_coffee_stopped_after_pouring_used_its_coffee():
    told = await contract._ended_with(_POURED_THEN_STOPPED)
    assert told == [True]


async def test_add_recipe_stores_a_tea_by_the_tea_rules(mock_config_entry):
    handlers, coordinator = await _handlers(mock_config_entry)
    res = await handlers["add_recipe"](MagicMock(data={"recipe_json": json.dumps(_tea())}))
    assert res == {"ok": True, "name": "Black tea"}
    coordinator.async_add_recipe.assert_awaited_once_with(normalize_recipe(_tea()))


async def test_add_and_update_refuse_a_tea_outside_the_rules(mock_config_entry):
    handlers, coordinator = await _handlers(mock_config_entry)
    bad = json.dumps(_tea(dose_g=9))
    for service in ("add_recipe", "update_recipe"):
        res = await handlers[service](MagicMock(data={"recipe_json": bad}))
        assert res["ok"] is False
        assert res["errors"] == {"dose_g": "dose_out_of_range_for_cup"}
    coordinator.async_add_recipe.assert_not_awaited()
    coordinator.async_replace_recipe.assert_not_awaited()


async def test_update_recipe_replaces_a_tea(mock_config_entry):
    handlers, coordinator = await _handlers(mock_config_entry)
    res = await handlers["update_recipe"](MagicMock(data={"recipe_json": json.dumps(_tea())}))
    assert res["ok"] is True
    coordinator.async_replace_recipe.assert_awaited_once_with(normalize_recipe(_tea()))
