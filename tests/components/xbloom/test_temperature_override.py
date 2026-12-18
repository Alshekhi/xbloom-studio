"""A one-off start_brew temperature moves every pour by the same amount, and RT/BP stay settings."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from custom_components.xbloom import check_temperature, with_first_pour_temperature
from xbloom import spec

from homeassistant.exceptions import ServiceValidationError
from .test_brew_completion_contract import _FakeBle, _Entry, _make_hass, _setup_and_get_handlers

RT, BP = spec.ROOM_TEMP_C, spec.BOILING_POINT_C


def _recipe(*temps):
    return {"name": "5 Pour Recipe", "pours": [{"volume_ml": 50.0, "temperature_c": t} for t in temps]}


def _temps(recipe):
    return [p["temperature_c"] for p in recipe["pours"]]


def test_the_first_pour_lands_on_the_temperature_and_the_rest_keep_their_offset():
    assert _temps(with_first_pour_temperature(_recipe(93.0, 93.0, 85.0), 90.0)) == [90.0, 90.0, 82.0]


def test_the_stored_recipe_is_not_touched():
    recipe = _recipe(93.0, 85.0)
    with_first_pour_temperature(recipe, 90.0)
    assert _temps(recipe) == [93.0, 85.0]


def test_a_moved_pour_stays_within_the_brewers_degrees():
    assert _temps(with_first_pour_temperature(_recipe(90.0, 50.0), 95.0)) == [95.0, 55.0]
    assert _temps(with_first_pour_temperature(_recipe(93.0, 45.0), 90.0)) == [90.0, 42.0]
    assert _temps(with_first_pour_temperature(_recipe(93.0, 41.0), 90.0)) == [90.0, 40.0]
    assert _temps(with_first_pour_temperature(_recipe(80.0, 94.0), 95.0)) == [95.0, 95.0]


def test_rt_and_bp_are_settings_not_degrees():
    # Asking for one puts every pour on it.
    assert _temps(with_first_pour_temperature(_recipe(93.0, 85.0), BP)) == [BP, BP]
    assert _temps(with_first_pour_temperature(_recipe(93.0, 85.0), RT)) == [RT, RT]
    # A first pour at one gives no offset to keep.
    assert _temps(with_first_pour_temperature(_recipe(BP, 85.0), 90.0)) == [90.0, 90.0]
    # A later pour at one keeps it.
    assert _temps(with_first_pour_temperature(_recipe(93.0, BP, RT), 90.0)) == [90.0, BP, RT]


def test_a_pour_without_a_temperature_moves_from_the_spec_default():
    default = spec.field("pour_temperature_c").default
    out = with_first_pour_temperature({"pours": [{"volume_ml": 50.0}, {"volume_ml": 50.0, "temperature_c": default - 5}]},
                                      default - 2)
    assert _temps(out) == [default - 2, default - 7]


def test_a_recipe_without_pours_is_left_alone():
    recipe = {"name": "Empty"}
    assert with_first_pour_temperature(recipe, 90.0) is recipe


@pytest.mark.parametrize("value, stored", [(20, RT), (98.0, BP), (40, 40.0), (95.0, 95.0), (90, 90.0)])
def test_the_service_takes_rt_bp_and_the_brewers_whole_degrees(value, stored):
    assert check_temperature(value) == stored


@pytest.mark.parametrize("value", [19, 21, 39, 96, 97, 99, 90.5, 95.5])
def test_the_service_refuses_a_temperature_the_brewer_has_no_setting_for(value):
    with pytest.raises(ServiceValidationError) as err:
        check_temperature(value)
    assert err.value.translation_key == "temperature_out_of_range"


async def test_start_brew_sends_the_moved_pours_and_leaves_the_recipe_alone(monkeypatch):
    from . import test_brew_completion_contract as rig

    monkeypatch.setitem(rig._RECIPE, "pours", [{"volume_ml": 60, "temperature_c": 93},
                                               {"volume_ml": 60, "temperature_c": 85}])
    sent = []

    async def _brew(self, recipe):
        sent.append(recipe)

    monkeypatch.setattr(_FakeBle, "brew", _brew)
    hass = _make_hass()
    entry = _Entry()
    with patch("custom_components.xbloom._resolve_ble_device",
               AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF"))), \
         patch("xbloom.ble.XBloomBleClient", _FakeBle):
        handlers = await _setup_and_get_handlers(hass, entry)
        await handlers["start_brew"](MagicMock(data={"recipe_name": "Test Recipe One", "temperature": 90.0}))
        for task in entry.tasks:
            await task
    assert [p["temperature_c"] for p in sent[-1]["pours"]] == [90.0, 82.0]
    assert [p["temperature_c"] for p in rig._RECIPE["pours"]] == [93, 85]
