"""One field, two meanings: a recipe's `water_ratio` is N of 1:N from the xBloom
cloud and the total water in ml when the recipe was made here."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.xbloom import prepare as prep
from custom_components.xbloom.number import XBloomBrewRatioNumber
from custom_components.xbloom.community import drink_of
from custom_components.xbloom.tool_common import snapped_ratio, water_ratio
from xbloom import recipe_build
from .test_brew_completion_contract import _FakeBle, _Entry, _make_hass, _setup_and_get_handlers
from .test_number import _make


def _built(dose=18, ratio=16):
    return recipe_build.build({
        "name": "Test Recipe One", "cup_type": "Other", "dose_g": dose, "ratio": ratio, "grind_size": 50}).recipe


@pytest.mark.parametrize("recipe, expected", [
    ({"dose_g": 18, "water_ratio": 16.2}, 16.2),                     # the cloud's, kept as it is
    ({"dose_g": 18, "water_ratio": 288.0, "ratio": "1:16"}, 16.0),   # made here
    ({"dose_g": 5, "water_ratio": 25.0, "ratio": "1:5"}, 5.0),       # made here, a total that could be an N
    ({"dose_g": 18, "water_ratio": 288.0}, 16.0),
    ({"dose_g": 20, "water_ratio": 18.0, "ratio": "1:16"}, 18.0),    # a scaled copy saved by an older version
    ({"dose_g": 18}, None), ({"dose_g": 18, "water_ratio": "1:16"}, None), ({}, None),
    # The pours say which it is where the number alone cannot.
    ({"dose_g": 5, "water_ratio": 30, "pours": [{"volume_ml": 150}]}, 30.0),
    ({"dose_g": 3, "water_ratio": 15.0, "ratio": "1:5", "pours": [{"volume_ml": 45}]}, 15.0),
    ({"dose_g": 18, "water_ratio": 288.0, "ratio": "1:15", "pours": [{"volume_ml": 270}]}, 15.0),
    ({"dose_g": 20, "ratio": "1:12", "pours": [{"volume_ml": 240}]}, 12.0),
    ({"dose_g": 20, "water_ratio": None, "pours": [{"volume_ml": 240}]}, 12.0),
    ({"dose_g": 18, "water_ratio": 16.2, "pours": [{"volume_ml": 290}]}, 16.2),
    ({"dose_g": 18, "water_ratio": 16.2, "pours": [{"volume_ml": 0}, {}]}, 16.2),
    # The cloud's N stands when its pours hold less, as beside bypass water.
    ({"dose_g": 15, "water_ratio": 16, "pours": [{"volume_ml": 100}]}, 16.0),
    ({"dose_g": 20, "water_ratio": 16, "pours": [{"volume_ml": 50}]}, 16.0),
    ({"dose_g": 18, "water_ratio": 16, "ratio": "1:12", "pours": [{"volume_ml": 216}]}, 12.0),
    ({"dose_g": 3, "water_ratio": 15.0, "ratio": "1:8", "pours": [{"volume_ml": 24}]}, 8.0),
    ({"dose_g": 18, "water_ratio": 0}, None),
    # Edited since, further than its old total agrees with.
    ({"dose_g": 18, "water_ratio": 288.0, "ratio": "1:10", "pours": [{"volume_ml": 180}]}, 10.0),
])
def test_the_ratio_is_read_whichever_way_it_was_saved(recipe, expected):
    assert water_ratio(recipe) == expected
    assert snapped_ratio(recipe) == (None if expected is None else min(25.0, round(expected * 2) / 2))


def test_the_slider_stands_at_a_built_recipe_s_ratio():
    entity = _make(XBloomBrewRatioNumber, recipe_attrs=_built())
    entity._seed_from_recipe()
    assert entity.native_value == 16.0


@pytest.mark.parametrize("data, water", [
    ({}, 288), ({"ratio": 16.0, "dose": 18.0, "grind_size": 50}, 288),
    ({"dose": 20.0}, 320), ({"grind_size": 55}, 288), ({"temperature": 90.0}, 288),
])
async def test_a_built_recipe_is_brewed_with_its_own_water(data, water):
    hass, entry = _make_hass(), _Entry()
    with patch("custom_components.xbloom._resolve_ble_device",
               AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF"))), \
         patch("xbloom.ble.XBloomBleClient", _FakeBle), patch.object(_FakeBle, "brew", AsyncMock()) as brew:
        handlers = await _setup_and_get_handlers(hass, entry)
        entry.runtime_data.coordinator.data = [_built()]
        await handlers["start_brew"](MagicMock(data=data))
        await entry.tasks[0]
    sent = brew.await_args.args[0]
    assert round(sum(p["volume_ml"] for p in sent["pours"])) == water


def test_a_built_recipe_brewed_as_saved_changes_nothing():
    recipe = _built()
    assert prep.changes_from_recipe(recipe, 18.0, water_ratio(recipe), 50, True) == {}
    assert prep.changes_from_recipe(recipe, 20.0, 16.0, 50, True)["water"] == {"saved": 288, "now": 320}


@pytest.mark.parametrize("dose", [5, 7.5, 18, 22.5])
@pytest.mark.parametrize("ratio", [5, 10, 16.5, 25])
def test_every_built_recipe_reads_back_as_the_ratio_it_was_built_at(dose, ratio):
    assert water_ratio(_built(dose, ratio)) == ratio


def test_a_built_iced_recipe_is_iced():
    assert (drink_of(_built(ratio=10)), drink_of(_built(ratio=16))) == ("iced", "hot")
