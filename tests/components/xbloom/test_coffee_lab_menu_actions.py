"""The read-only actions a phone menu uses: open bags, a bag's recipes, today's cup."""
from types import SimpleNamespace

import pytest

from homeassistant.exceptions import ServiceValidationError

from custom_components.xbloom.coffee_lab import actions, services
from custom_components.xbloom.coffee_lab.todays_cup import Pick

from .test_coffee_lab_lab import _bag, _lab


def _pick(bag, recipe, dose, *reasons):
    return Pick(bag.id, bag.name, recipe, "own" if recipe else None, None, "hot", dose, reasons)


async def test_open_bags_lists_only_open_coffee():
    lab = await _lab()
    hill = await _bag(lab, name="Hill Farm", status="open")
    sealed = await _bag(lab, name="Sealed", status="unopened")
    done = await _bag(lab, name="Done", status="finished")
    tea = await _bag(lab, name="Mint", status="open", kind="tea")
    lake = await _bag(lab, name="Lake", status="open")
    lab.todays_cup = SimpleNamespace(picks=[
        _pick(lake, "Daily", 16.0, "liked"),
        _pick(hill, "Bright", 17.0),
        _pick(lake, "Iced", 18.0),
        _pick(sealed, None, 15.0, "open_next"),
        _pick(done, "Old", 15.0),
        _pick(tea, "Tea", 5.0),
    ])
    got = await actions.open_bags(lab, {})
    assert got == {"bags": [{"bean_id": lake.id, "name": "Lake"}, {"bean_id": hill.id, "name": "Hill Farm"}]}


async def test_open_bags_leaves_out_a_bag_with_no_recipe_for_the_drink():
    # Today's cup offers such a bag alone, with no recipe; a menu listing it would lead
    # to an empty recipe list.
    lab = await _lab()
    hill = await _bag(lab, name="Hill Farm", status="open")
    lake = await _bag(lab, name="Lake", status="open")
    lab.todays_cup = SimpleNamespace(picks=[_pick(hill, "Bright", 17.0), _pick(lake, None, 16.0)])
    assert await actions.open_bags(lab, {}) == {"bags": [{"bean_id": hill.id, "name": "Hill Farm"}]}
    assert await actions.bag_recipes(lab, {"bean_id": hill.id}) != {"recipes": []}


async def test_open_bags_without_todays_cup_is_empty():
    lab = await _lab()
    await _bag(lab, status="open")
    assert await actions.open_bags(lab, {}) == {"bags": []}


async def test_bag_recipes_matches_todays_cup_order():
    lab = await _lab()
    hill = await _bag(lab, name="Hill Farm", status="open")
    lake = await _bag(lab, name="Lake", status="open")
    picks = [
        _pick(hill, "Daily", 17.0, "liked", "rated_again"),
        _pick(lake, "Other", 15.0),
        _pick(hill, "Bright", 16.5, "brewed_with_bag"),
        _pick(hill, "Like it", 15.0, "like_this_coffee"),
        _pick(hill, None, 15.0),
    ]
    lab.todays_cup = SimpleNamespace(picks=picks, pick=picks[0])
    got = (await actions.bag_recipes(lab, {"bean_id": hill.id}))["recipes"]
    assert got == [
        {"recipe": "Daily", "dose": 17.0, "source": "rated_again"},
        {"recipe": "Bright", "dose": 16.5, "source": "brewed_with_bag"},
        {"recipe": "Like it", "dose": 15.0, "source": "like_this_coffee"},
    ]
    cup = (await actions.todays_cup(lab, {}))["todays_cup"]
    assert (got[0]["recipe"], got[0]["dose"]) == (cup["recipe"], cup["dose_g"])


async def test_bag_recipes_community_source():
    lab = await _lab()
    hill = await _bag(lab, status="open")
    pick = Pick(hill.id, hill.name, "Hub cup", "community", 7, "hot", 15.0, ("community",))
    lab.todays_cup = SimpleNamespace(picks=[pick], pick=pick)
    got = (await actions.bag_recipes(lab, {"bean_id": hill.id}))["recipes"]
    assert got == [{"recipe": "Hub cup", "dose": 15.0, "source": "community"}]


async def test_bag_recipes_unknown_or_unopened_bag_refused():
    lab = await _lab()
    sealed = await _bag(lab, status="unopened")
    lab.todays_cup = SimpleNamespace(picks=[], pick=None)
    with pytest.raises(ServiceValidationError):
        await actions.bag_recipes(lab, {"bean_id": "nope"})
    with pytest.raises(ServiceValidationError):
        await actions.bag_recipes(lab, {"bean_id": sealed.id})


def test_menu_services_are_registered_without_a_bag_where_none_is_needed():
    for name in ("open_bags", "bag_recipes", "todays_cup"):
        assert name in services.SERVICES
    assert actions.open_bags in services._NO_BAG
    assert actions.todays_cup in services._NO_BAG
    assert actions.bag_recipes not in services._NO_BAG


async def test_bag_recipes_by_name_ignores_a_sealed_bag_of_the_same_name():
    lab = await _lab()
    hill = await _bag(lab, name="Hill Farm", status="open")
    await _bag(lab, name="Hill Farm", status="unopened")
    pick = _pick(hill, "Daily", 17.0, "rated_again")
    lab.todays_cup = SimpleNamespace(picks=[pick], pick=pick)
    got = (await actions.bag_recipes(lab, {"bean": "hill farm"}))["recipes"]
    assert got == [{"recipe": "Daily", "dose": 17.0, "source": "rated_again"}]


async def test_bag_recipes_by_name_refuses_two_open_bags_of_the_same_name():
    lab = await _lab()
    await _bag(lab, name="Hill Farm", status="open")
    await _bag(lab, name="Hill Farm", status="open")
    lab.todays_cup = SimpleNamespace(picks=[], pick=None)
    with pytest.raises(ServiceValidationError):
        await actions.bag_recipes(lab, {"bean": "Hill Farm"})
