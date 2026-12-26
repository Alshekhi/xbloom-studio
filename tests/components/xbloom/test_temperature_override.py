"""The one-off temperature, from Start Brew, the dashboard and the AI tool: the
pours xbloom-py moves are what is sent, the saved recipe is left alone, and a temperature the brewer has no setting for is refused with its message.
Which temperatures exist, and how the pours move, is xbloom-py's and tested there."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.xbloom import prepare as prep
from custom_components.xbloom.button import XBloomSaveAsNewRecipeButton, XBloomStartBrewButton
from custom_components.xbloom.tool_xbloom import ACTIONS
from homeassistant.exceptions import ServiceValidationError
from .test_tool_xbloom import FakeHass, _machine, registry  # noqa: F401 — an autouse fixture
from .test_brew_completion_contract import _RECIPE, _FakeBle, _Entry, _make_hass, _setup_and_get_handlers


def _temps(recipe):
    return [p["temperature_c"] for p in recipe["pours"]]


async def _start_brew(temperature):
    hass, entry = _make_hass(), _Entry()
    recipe = dict(_RECIPE, pours=[{"volume_ml": 50.0, "temperature_c": t} for t in (93.0, 85.0)])
    with patch("custom_components.xbloom._resolve_ble_device",
               AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF"))), \
         patch("xbloom.ble.XBloomBleClient", _FakeBle), patch.object(_FakeBle, "brew", AsyncMock()) as brew:
        handlers = await _setup_and_get_handlers(hass, entry)
        entry.runtime_data.coordinator.data = [recipe]
        await handlers["start_brew"](MagicMock(data={"temperature": temperature}))
        if entry.tasks:
            await entry.tasks[0]
    return recipe, brew


async def test_start_brew_sends_the_moved_pours_and_leaves_the_recipe_alone():
    recipe, brew = await _start_brew(90.0)
    assert _temps(brew.await_args.args[0]) == [90.0, 82.0]
    assert _temps(recipe) == [93.0, 85.0]


@pytest.mark.parametrize("value", [97.0, 30.0, 90.5])
async def test_start_brew_refuses_a_temperature_the_brewer_has_no_setting_for(value):
    with pytest.raises(ServiceValidationError) as err:
        await _start_brew(value)
    assert err.value.translation_key == "temperature_out_of_range"
    assert err.value.translation_placeholders == {"temperature": f"{value:g}"}


_POURS = [{"volume_ml": 50.0, "temperature_c": t} for t in (93.0, 85.0)]
_SLIDERS = {
    prep.DOSE: "20", prep.RATIO: "16", prep.GRIND: "50", "text.xbloom_studio_new_recipe_name": "Cooler",
}


def _dashboard(temperature):
    """What the dashboard holds: a picked recipe and its sliders."""
    states = {eid: MagicMock(state=v, attributes={}) for eid, v in _SLIDERS.items()}
    states[prep.RECIPE] = MagicMock(state="Kenya", attributes={"pours": _POURS, "dose_g": 20})
    states[prep.TEMPERATURE] = MagicMock(state="93", attributes={"pour_temperatures_c": [temperature, 85.0]})
    hass = MagicMock()
    hass.states.get = states.get
    hass.services.async_call = AsyncMock()
    return hass


@pytest.mark.parametrize("brewing, sent", [(90.0, 90.0), (98.0, 98.0), (20.0, 20.0), (93.0, None)])
async def test_the_dashboard_sends_only_a_moved_temperature(brewing, sent):
    hass = _dashboard(brewing)
    entry = MagicMock()
    entry.runtime_data.coffee_lab = None
    start = XBloomStartBrewButton(MagicMock(), entry)
    save = XBloomSaveAsNewRecipeButton(entry)
    for button in (start, save):
        button.hass = hass
        await button.async_press()
    calls = [c.args[1:3] for c in hass.services.async_call.await_args_list]
    assert [name for name, _ in calls] == ["start_brew", "save_scaled_recipe"]
    # Prepared ahead, pressed, and saved: the same temperature each time.
    for data in (prep.dashboard_brew(hass), *(data for _, data in calls)):
        assert data.get("temperature") == sent


async def test_prepare_brew_moves_the_slider_and_refuses_before_changing_a_pick():
    hass, entry = _make_hass(), _Entry()
    hass.services.async_call = AsyncMock()
    handlers = await _setup_and_get_handlers(hass, entry)
    entry.runtime_data.preparer.async_prepare_now = AsyncMock()
    await handlers["prepare_brew"](MagicMock(data={"temperature": 98.0}))
    hass.services.async_call.assert_awaited_once_with(
        "number", "set_value", {"entity_id": prep.TEMPERATURE, "value": 96}, blocking=True,
    )
    hass.services.async_call.reset_mock()
    with pytest.raises(ServiceValidationError) as err:
        await handlers["prepare_brew"](MagicMock(data={"dose": 18.0, "temperature": 97.0}))
    assert err.value.translation_key == "temperature_out_of_range"
    hass.services.async_call.assert_not_awaited()


async def test_a_saved_copy_takes_the_temperature_and_the_source_does_not():
    hass, entry = _make_hass(), _Entry()
    handlers = await _setup_and_get_handlers(hass, entry)
    recipe = dict(_RECIPE, pours=[dict(p) for p in _POURS])
    coordinator = entry.runtime_data.coordinator
    coordinator.data, coordinator.async_add_recipe = [recipe], AsyncMock()
    data = {"new_name": "Cooler", "recipe_name": recipe["name"], "dose": 20.0, "ratio": 16.0, "grind_size": 50}
    await handlers["save_scaled_recipe"](MagicMock(data={**data, "temperature": 90.0}))
    await handlers["save_scaled_recipe"](MagicMock(data=data))
    saved = [_temps(c.args[0]) for c in coordinator.async_add_recipe.await_args_list]
    assert saved == [[90.0, 82.0], [93.0, 85.0]]
    assert _temps(recipe) == [93.0, 85.0]


def _tool_hass(brewing):
    return FakeHass(
        states={
            "select.xbloom_recipe_select": ("Kenya", {"pours": _POURS}),
            "binary_sensor.xbloom_recipe_ready": "on",
            "number.xbloom_first_pour_temperature": ("93", {"pour_temperatures_c": [brewing, 85.0]}),
        },
        responses={"start_brew": {"run_id": "r1"}, "save_scaled_recipe": {"ok": True}},
        on_call=lambda h, svc: svc == "start_brew" and h.fire(
            "xbloom_brew_started", {"recipe_name": "Kenya", "run_id": "r1"}
        ),
    )


async def test_the_ai_tool_brews_at_a_temperature():
    hass = _tool_hass(90.0)
    facts = await ACTIONS["start_brew"].run(_machine(hass), {"temperature": 90.0})
    assert ("xbloom", "prepare_brew", {"temperature": 90.0}) in hass.calls
    assert ("xbloom", "start_brew", {"temperature": 90.0}) in hass.calls
    assert facts["overrides_this_brew_only"] == {"temperature": 90.0}


async def test_the_ai_tool_is_told_the_temperature_and_whether_it_was_moved():
    moved = (await ACTIONS["brew_status"].run(_machine(_tool_hass(90.0)), {}))["preparation"]
    assert moved["temperature"] == 90.0
    assert moved["changed_from_recipe"] == {"temperature": {"saved": 93.0, "now": 90.0}}
    own = (await ACTIONS["brew_status"].run(_machine(_tool_hass(93.0)), {}))["preparation"]
    assert own["temperature"] == 93.0 and "changed_from_recipe" not in own


async def test_the_ai_tool_saves_a_copy_at_a_temperature():
    hass = _tool_hass(93.0)
    await ACTIONS["save_scaled_recipe"].run(_machine(hass), {
        "new_name": "Cooler", "dose": 20.0, "ratio": 16.0, "grind_size": 50, "temperature": 90.0,
    })
    assert hass.calls[-1][2]["temperature"] == 90.0


async def test_the_ai_tool_refuses_a_temperature_before_touching_the_bag():
    hass, lab = _tool_hass(93.0), MagicMock(async_select=AsyncMock())
    machine = _machine(hass)
    machine.lab = lab
    with pytest.raises(ServiceValidationError) as err:
        await ACTIONS["start_brew"].run(machine, {"bean": "Test Bag", "temperature": 97.0})
    assert err.value.translation_key == "temperature_out_of_range"
    lab.async_select.assert_not_awaited()
    assert hass.calls == []


@pytest.mark.parametrize("asked, recorded", [(90.0, 90.0), (None, 93.0)])
async def test_the_completion_says_the_first_pour_s_temperature(asked, recorded):
    from .test_brew_completion_contract import _completed_events

    hass, entry = _make_hass(), _Entry()
    recipe = dict(_RECIPE, pours=[dict(p) for p in _POURS])
    with patch("custom_components.xbloom._resolve_ble_device",
               AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF"))), \
         patch("xbloom.ble.XBloomBleClient", _FakeBle):
        handlers = await _setup_and_get_handlers(hass, entry)
        entry.runtime_data.coordinator.data = [recipe]
        await handlers["start_brew"](MagicMock(data={} if asked is None else {"temperature": asked}))
        await entry.tasks[0]
    [completed] = _completed_events(hass)
    assert completed["first_pour_c"] == recorded
