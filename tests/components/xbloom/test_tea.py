"""Tea recipes: brewed through the tea insert, grinder off, water set per pour."""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from xbloom.recipe_validate import normalize_recipe

from custom_components.xbloom import prepare as prep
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


@pytest.mark.parametrize("preground", [True, False])
async def test_a_tea_brews_as_saved_whatever_coffee_overrides_ask(preground):
    tea = _tea(grinder_size_enabled=1 if preground else 2)
    _, sent = await _start(tea, {"use_preground": preground, "dose": 15, "ratio": 16, "grind_size": 40})
    assert sent == tea


@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("tea", [True, False])
async def test_prepare_brew_only_moves_coffee_controls_for_coffee(named, tea):
    hass, entry = _make_hass(), _Entry()
    handlers = await _setup_and_get_handlers(hass, entry)
    recipe = _tea() if tea else contract._RECIPE
    entry.runtime_data.coordinator.data = [recipe]
    entry.runtime_data.preparer.async_prepare_now = AsyncMock()
    picked = MagicMock(attributes=recipe)
    states = {prep.USE_GRINDER: MagicMock(state="on")}
    if not named:
        states[prep.RECIPE] = picked
    hass.states.get = states.get

    async def select(domain, service, data, **kwargs):
        if domain == "select":
            states[prep.RECIPE] = picked

    hass.services.async_call = AsyncMock(side_effect=select)
    data = {"dose": 15, "ratio": 16, "grind_size": 55, "use_preground": True, "temperature": 90}
    if named:
        data["recipe_name"] = recipe["name"]
    await handlers["prepare_brew"](MagicMock(data=data))
    changed = [c.args[2]["entity_id"] for c in hass.services.async_call.await_args_list]
    expected = [prep.RECIPE] if named else []
    if not tea:
        expected.extend([prep.USE_GRINDER, prep.DOSE, prep.RATIO, prep.GRIND])
    assert changed == [*expected, prep.TEMPERATURE]
    entry.runtime_data.preparer.async_prepare_now.assert_awaited_once()


async def test_a_tea_whose_water_cannot_be_sent_is_refused_before_brewing():
    tea = _tea(pours=[_pour(v) for v in (240, 240, 239, 138)], pour_count=4)
    with pytest.raises(HomeAssistantError, match="tea_water_not_encodable"):
        await _start(tea, {})


@pytest.mark.parametrize("pours, error", [
    ([_pour(v) for v in (240, 240, 239, 138)], "tea_water_not_encodable"),
    ([dict(_pour(85), temperature_c=300), _pour(85)], "recipe_not_prepared"),
    ([_pour("invalid"), _pour(85)], "recipe_not_prepared"),
])
async def test_a_slot_refuses_an_unencodable_tea_before_sending(pours, error):
    from .test_held_session import _handlers_with, _machine_in_range, _Session

    session = _Session()
    _, entry, handlers = await _handlers_with(session, hass=_make_hass())
    tea = _tea(pours=pours, pour_count=len(pours))
    entry.runtime_data.coordinator.data = [tea]
    with _machine_in_range(), pytest.raises(HomeAssistantError, match=error):
        await handlers["write_slot"](MagicMock(data={"slot": "A", "recipe_name": tea["name"]}))
    assert not session.sent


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

_A_TEA = {"cup_type": 4, "dose_g": 5}

_POURED_THEN_STOPPED = [
    {"cmd": contract.CMD_RECIPE_BREW_START},
    {"cmd": CMD_BLOOM},
    {"cmd": contract.CMD_MACHINE_ACTIVITY, "activity": contract.ACTIVITY_HOME},
]


async def test_a_finished_tea_used_no_coffee_but_was_made():
    with patch.dict(contract._RECIPE, _A_TEA), \
         patch("custom_components.xbloom.BREW_END_GRACE_S", 0.01):
        told = await contract._ended_with([{"cmd": contract.CMD_BREW_END}])
    assert told == ["tea"]


async def test_a_tea_stopped_after_pouring_used_no_coffee_and_never_ground():
    grinds: list = []
    with patch.dict(contract._RECIPE, _A_TEA):
        told = await contract._ended_with(_POURED_THEN_STOPPED, grinds=grinds)
    assert told == [False]
    assert grinds[0] is False


async def test_a_coffee_stopped_after_pouring_used_its_coffee():
    told = await contract._ended_with(_POURED_THEN_STOPPED)
    assert told == [True]


@pytest.mark.parametrize("service, stored, options", [
    ("add_recipe", "async_add_recipe", {"replace": True}),
    ("update_recipe", "async_replace_recipe", {})])
async def test_a_tea_is_stored_by_the_tea_rules(mock_config_entry, service, stored, options):
    handlers, coordinator = await _handlers(mock_config_entry)
    res = await handlers[service](MagicMock(data={"recipe_json": json.dumps(_tea()), **options}))
    assert res["ok"] is True
    getattr(coordinator, stored).assert_awaited_once_with(normalize_recipe(_tea()), **options)


async def test_add_and_update_refuse_a_tea_outside_the_rules(mock_config_entry):
    handlers, coordinator = await _handlers(mock_config_entry)
    bad = json.dumps(_tea(dose_g=9))
    for service in ("add_recipe", "update_recipe"):
        res = await handlers[service](MagicMock(data={"recipe_json": bad}))
        assert res["ok"] is False
        assert res["errors"] == {"dose_g": "dose_out_of_range_for_cup"}
    coordinator.async_add_recipe.assert_not_awaited()
    coordinator.async_replace_recipe.assert_not_awaited()


async def test_a_tea_copy_keeps_its_water_and_takes_the_temperature(mock_config_entry):
    handlers, coordinator = await _handlers(mock_config_entry)
    tea = _tea()
    coordinator.data = [tea]
    data = {"new_name": "Cooler", "recipe_name": tea["name"], "temperature": 90,
            "dose": 3, "ratio": 16, "grind_size": 40}
    result = await handlers["save_scaled_recipe"](MagicMock(data=data))
    assert result["is_tea"]
    saved = coordinator.async_add_recipe.await_args.args[0]
    assert "id" not in saved and saved["name"] == "Cooler"
    assert saved["dose_g"] == 5 and saved["grinder_size"] == 50
    assert [(p["volume_ml"], p["temperature_c"]) for p in saved["pours"]] == [(85, 90), (85, 90)]
    assert tea == _tea()


async def test_a_tea_copy_needs_no_coffee_sliders():
    from custom_components.xbloom.button import XBloomSaveAsNewRecipeButton

    button = XBloomSaveAsNewRecipeButton(_Entry())
    button.hass = _make_hass()
    button.hass.states.get = {
        prep.RECIPE: MagicMock(state="Black tea", attributes=_tea()),
        "text.xbloom_studio_new_recipe_name": MagicMock(state="Copy"),
    }.get
    button.hass.services.async_call = AsyncMock(return_value={"ok": True})
    await button.async_press()
    assert button.hass.services.async_call.await_args.kwargs == {"blocking": True, "return_response": True}
    assert button.hass.services.async_call.await_args.args[1:] == (
        "save_scaled_recipe", {"new_name": "Copy", "dose": 5, "ratio": 34, "grind_size": 50},
    )
    button.hass.services.async_call.return_value = {"ok": False, "error": "Save failed"}
    with pytest.raises(HomeAssistantError) as failed:
        await button.async_press()
    assert failed.value.translation_key == "recipe_not_saved"
