"""Tea recipes: brewed through the tea insert, grinder off, water set per pour."""
import json
from unittest.mock import AsyncMock, MagicMock, patch

from xbloom.ble import build_brew_frames
from xbloom.recipe_validate import normalize_recipe

from custom_components.xbloom import async_setup_entry, is_tea

from .test_brew_completion_contract import _Entry, _FakeBle, _make_hass
from .test_build_recipe_service import _handlers


def _pour(volume, temp=98, pause=90):
    return {"volume_ml": volume, "temperature_c": temp, "pattern": 3, "flow_rate": 3.5,
            "pause_s": pause, "agitate_before": 2, "agitate_after": 2}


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


class _RecordingBle(_FakeBle):
    sent: list[dict] = []

    async def brew(self, recipe):
        _RecordingBle.sent.append(recipe)


async def _start(recipe, data):
    _RecordingBle.sent = []
    hass = _make_hass()
    entry = _Entry()
    coord = MagicMock()
    coord.data = [recipe]
    coord.async_config_entry_first_refresh = AsyncMock()
    with patch("custom_components.xbloom.XBloomCoordinator", return_value=coord), \
         patch("custom_components.xbloom.XBloomClient", return_value=AsyncMock()), \
         patch("custom_components.xbloom._resolve_ble_device",
               AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF"))), \
         patch("xbloom.ble.XBloomBleClient", _RecordingBle):
        await async_setup_entry(hass, entry)
        handlers = {c.args[1]: c.args[2] for c in hass.services.async_register.call_args_list
                    if len(c.args) >= 3}
        await handlers["start_brew"](MagicMock(data={"recipe_name": recipe["name"], **data}))
        await entry.tasks[0]
    return hass, _RecordingBle.sent


async def test_start_brew_sends_a_tea_with_its_full_water():
    _, sent = await _start(_tea(), {})
    assert sent[0] == _tea()
    # xbloom-py raises the dose on the wire so neither 85 ml pour is cut short.
    assert bytes([85, 98]) in b"".join(build_brew_frames(sent[0])[1:4])


async def test_a_tea_ignores_the_coffee_overrides():
    _, sent = await _start(_tea(), {"use_preground": False, "dose": 15, "ratio": 16})
    assert sent[0] == _tea()


def _brew_events(hass):
    return {c.args[0]: c.args[1] for c in hass.bus.async_fire.call_args_list
            if c.args[0].startswith("xbloom_brew_")}


async def test_a_tea_says_so_on_its_brew_events():
    hass, _ = await _start(_tea(), {})
    events = _brew_events(hass)
    assert events["xbloom_brew_started"]["is_tea"] is True
    assert events["xbloom_brew_completed"]["is_tea"] is True


async def test_a_coffee_says_nothing_of_tea_on_its_brew_events():
    coffee = _tea(id="coffee-1", name="Coffee", cup_type=1, dose_g=15)
    hass, _ = await _start(coffee, {})
    events = _brew_events(hass)
    assert "xbloom_brew_completed" in events
    assert not any("is_tea" in data for data in events.values())


class _FailingBle(_RecordingBle):
    async def brew(self, recipe):
        raise RuntimeError("no water")


async def test_a_tea_that_fails_says_so():
    hass = _make_hass()
    entry = _Entry()
    coord = MagicMock()
    coord.data = [_tea()]
    coord.async_config_entry_first_refresh = AsyncMock()
    with patch("custom_components.xbloom.XBloomCoordinator", return_value=coord), \
         patch("custom_components.xbloom.XBloomClient", return_value=AsyncMock()), \
         patch("custom_components.xbloom._resolve_ble_device",
               AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF"))), \
         patch("xbloom.ble.XBloomBleClient", _FailingBle):
        await async_setup_entry(hass, entry)
        handlers = {c.args[1]: c.args[2] for c in hass.services.async_register.call_args_list
                    if len(c.args) >= 3}
        await handlers["start_brew"](MagicMock(data={"recipe_name": "Black tea"}))
        await entry.tasks[0]
    assert _brew_events(hass)["xbloom_brew_failed"]["is_tea"] is True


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


async def test_build_recipe_sends_a_tea_to_add_recipe(mock_config_entry):
    handlers, coordinator = await _handlers(mock_config_entry)
    call = MagicMock(data={"save": True, "apply_brew_defaults": True,
                           "name": "Black tea", "cup_type": 4, "dose": 5.0})
    res = await handlers["build_recipe"](call)
    assert res == {"ok": False, "error": "Tea recipes are added with xbloom.add_recipe"}
    coordinator.async_add_recipe.assert_not_awaited()


async def test_a_tea_is_not_rescaled(mock_config_entry):
    handlers, coordinator = await _handlers(mock_config_entry)
    coordinator.data = [_tea()]
    call = MagicMock(data={"new_name": "Strong tea", "recipe_name": "Black tea",
                           "dose": 5.0, "ratio": 16.0, "grind_size": 50})
    res = await handlers["save_scaled_recipe"](call)
    assert res == {"ok": False, "error": "Tea recipes cannot be rescaled"}
    coordinator.async_add_recipe.assert_not_awaited()
