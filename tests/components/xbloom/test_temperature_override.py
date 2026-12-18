"""Start Brew's one-off temperature: the pours xbloom-py moves are what is sent,
and a temperature the brewer has no setting for is refused with its message.
Which temperatures exist, and how the pours move, is xbloom-py's and tested there."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.exceptions import ServiceValidationError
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
