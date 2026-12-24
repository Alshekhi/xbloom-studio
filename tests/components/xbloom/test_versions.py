"""Versions of a recipe with a bag (versions.py): side by side, next time, keep."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from . import test_init as _ti  # noqa: F401

from homeassistant.exceptions import HomeAssistantError

from custom_components.xbloom import versions
from custom_components.xbloom.coffee_lab.models import Brew
from custom_components.xbloom.versions import (
    VersionDesk, parse_next_change, pending_change, versions_of,
)

from .test_coffee_lab_rating import _brew, _lab


def brew(when, grind, rating=None, next_change="", bean="bag", recipe="Test Hot", dose=15.0):
    return Brew(id=when, brewed_at=when, recorded_at=when, dose_g=dose, bean_id=bean,
                recipe=recipe, settings={"grind": grind, "ratio": 16}, rating=rating,
                next_change=next_change)


# The parser's own Arabic words, so a note in Arabic is tested without one
# being written here.
GRIND, RATIO = versions.WORDS["grind"][1], versions.WORDS["ratio"][1]
TO = versions.TO_WORDS[1]


@pytest.mark.parametrize(("text", "found"), [
    ("grind 52", {"grind": 52.0}),
    ("a bit coarser, grind 52.5 and ratio 1:15", {"grind": 52.5, "ratio": 15.0}),
    ("dose 18 g", {"dose_g": 18.0}),
    (f"{GRIND} 56, {RATIO} 1:16", {"grind": 56.0, "ratio": 16.0}),
    ("more fruit next time", {}),
    ("grind from 55 to 56", {"grind": 56.0}),
    (f"only the {GRIND}, 55 {TO} 56, keeping 20 g", {"grind": 56.0}),
    ("ratio 1:15 → 1:16", {"ratio": 16.0}),
    ("longer duration 3, aeration 2", {}),
    ("grind finer, grind 52", {"grind": 52.0}),
    (f"{GRIND} \u0661\u0668\u066b\u0665", {"grind": 18.5}),
])
def test_a_next_time_note_is_read_for_its_settings(text, found):
    assert parse_next_change(text) == found


def test_rated_versions_are_side_by_side_newest_first():
    brews = [brew("3", "52", 3), brew("2", "50", 2), brew("1", "50", 1), brew("0", "54")]
    assert versions_of(brews, "test hot", "bag") == [
        {"grind": 52.0, "ratio": 16.0, "verdict": "again", "brews": 1},
        {"grind": 50.0, "ratio": 16.0, "verdict": "fine", "brews": 2},
    ]


def test_only_the_latest_brew_s_change_is_offered():
    assert pending_change([brew("2", "50", next_change="grind 52")], "Test Hot", {"bag"})["settings"] == {"grind": 52.0}
    # The brew after it followed the change and asked for nothing more.
    assert pending_change([brew("3", "52"), brew("2", "50", next_change="grind 52")], "Test Hot", {"bag"}) is None
    assert pending_change([brew("2", "50", next_change="grind 52", bean="other")], "Test Hot", {"bag"}) is None


def test_a_change_asked_with_an_earlier_bag_of_the_coffee_is_offered_for_the_next():
    brews = [brew("2", "50", next_change="grind 52", bean="old")]
    assert pending_change(brews, "Test Hot", {"new", "old"})["settings"] == {"grind": 52.0}
    # The new bag's own latest brew followed it, so nothing is left.
    assert pending_change([brew("3", "52", bean="new"), *brews], "Test Hot", {"new", "old"}) is None


# ── The desk: using the change, keeping the version ──────────────────────────


def _desk(lab, library):
    hass = MagicMock()
    hass.services.async_call = AsyncMock()
    coordinator = SimpleNamespace(data=library, async_add_recipe=AsyncMock(side_effect=lambda recipe, **_kw: recipe["name"]), async_replace_recipe=AsyncMock())
    registry = MagicMock()
    registry.async_get_entity_id = lambda platform, domain, uid: f"{platform}.{uid}"
    return VersionDesk(hass, "e", lab, coordinator), hass, coordinator, registry


SAVED = {"id": "77", "name": "Test Hot", "dose_g": 15.0, "water_ratio": 16.0, "grinder_size": 50,
         "grinder_size_enabled": 1, "rpm": 90, "pour_count": 1, "cup_type": 2,
         "pours": [{"volume_ml": 240.0, "temperature_c": 92, "pattern": 2, "flow_rate": 3.0,
                    "pause_s": 0, "agitate_before": 2, "agitate_after": 2}]}


async def test_use_next_change_sets_the_one_off_adjustments_only():
    lab, store, bag = await _lab()
    desk, hass, coordinator, registry = _desk(lab, [SAVED])
    desk.next_change = {"text": "grind 52", "settings": {"grind": 52.0}}
    with patch.object(versions.er, "async_get", return_value=registry):
        await desk.async_use_next_change()
    calls = [(c.args[0], c.args[1], c.args[2]) for c in hass.services.async_call.await_args_list]
    assert calls == [
        ("switch", "turn_on", {"entity_id": "switch.xbloom_use_grinder"}),
        ("number", "set_value", {"entity_id": "number.xbloom_brew_grind", "value": 52.0}),
    ]
    coordinator.async_replace_recipe.assert_not_awaited()


async def test_use_without_a_next_change_is_refused():
    lab, store, bag = await _lab()
    desk, *_ = _desk(lab, [SAVED])
    with pytest.raises(HomeAssistantError):
        await desk.async_use_next_change()


async def test_a_changed_version_rated_again_is_offered_and_fine_is_not():
    lab, store, bag = await _lab()
    await _brew(lab, bag, "run-1", grind="52")
    await lab.async_rate(verdict="fine")
    assert lab.version_to_keep is None
    await _brew(lab, bag, "run-2", grind="54")
    await lab.async_rate(verdict="again")
    keep = lab.version_to_keep
    assert (keep["recipe"], keep["label"]) == ("Test Hot", "grind 54")


@pytest.mark.parametrize("as_new", [True, False])
async def test_keeping_a_version_rescales_the_saved_recipe(as_new):
    lab, store, bag = await _lab()
    await _brew(lab, bag, "run-1", grind="54")
    await lab.async_rate(verdict="again")
    desk, hass, coordinator, registry = _desk(lab, [SAVED])
    name = await desk.async_keep_version(as_new=as_new)
    if as_new:
        [kept] = coordinator.async_add_recipe.await_args.args
        assert name == "Test Hot (grind 54)" and "id" not in kept
    else:
        [kept] = coordinator.async_replace_recipe.await_args.args
        assert name == "Test Hot" and kept["id"] == "77"
    assert kept["grinder_size"] == 54
    assert lab.version_to_keep is None


async def test_keeping_a_version_brewed_at_another_dose_keeps_the_recipe_s_dose():
    lab, store, bag = await _lab()
    await _brew(lab, bag, "run-1", grind="54", grams=12)
    await lab.async_rate(verdict="again")
    assert lab.version_to_keep["label"] == "grind 54"
    desk, hass, coordinator, registry = _desk(lab, [SAVED])
    await desk.async_keep_version(as_new=False)
    [kept] = coordinator.async_replace_recipe.await_args.args
    assert (kept["grinder_size"], kept["dose_g"]) == (54, 15.0)


async def test_leaving_the_recipe_as_it_is_closes_the_offer_and_changes_nothing():
    lab, store, bag = await _lab()
    await _brew(lab, bag, "run-1", grind="54")
    await lab.async_rate(verdict="again")
    desk, hass, coordinator, registry = _desk(lab, [SAVED])
    await desk.async_leave_recipe()
    assert lab.version_to_keep is None
    coordinator.async_add_recipe.assert_not_awaited()
    coordinator.async_replace_recipe.assert_not_awaited()
    with pytest.raises(HomeAssistantError):
        await desk.async_leave_recipe()


async def test_an_xpod_recipe_s_next_change_is_the_one_asked_with_the_box_in_use():
    lab, store, bag = await _lab()
    box = await store.async_add_bean(name="Test Box", status="open", kind="xpod", tracked=True, pods_left=4)
    await lab.async_select(box.id)
    desk, hass, coordinator, registry = _desk(lab, [SAVED])
    hass.states.get = lambda eid: SimpleNamespace(
        state="Test Hot", attributes={"name": "Test Hot", "cup_type": 1})
    store.async_list_brews = AsyncMock(return_value=[
        brew("2", "50", next_change="grind 52", bean=box.id),
    ])
    with patch.object(versions.er, "async_get", return_value=registry), \
            patch.object(versions, "async_dispatcher_send"):
        await desk.async_refresh()
    assert desk.next_change["settings"] == {"grind": 52.0}


@pytest.mark.parametrize("roaster, offered", [("Test Roaster", True), ("Other Roaster", False)])
async def test_the_desk_offers_a_change_from_a_bag_of_the_same_coffee_and_roaster(roaster, offered):
    lab, store, bag = await _lab()
    await store.async_update_bean(bag.id, roaster="Test Roaster")
    new = await store.async_add_bean(name="kenya", status="unopened", roaster=roaster)
    await lab.async_select(new.id)
    desk, hass, coordinator, registry = _desk(lab, [SAVED])
    hass.states.get = lambda eid: SimpleNamespace(
        state="Test Hot", attributes={"name": "Test Hot", "cup_type": 2})
    store.async_list_brews = AsyncMock(return_value=[
        brew("2", "50", next_change="grind 52", bean=bag.id),
    ])
    with patch.object(versions.er, "async_get", return_value=registry), \
            patch.object(versions, "async_dispatcher_send"):
        await desk.async_refresh()
    assert (desk.next_change is not None) == offered


# ── A changed temperature ────────────────────────────────────────────────────

COOLING = {**SAVED, "pours": [{"volume_ml": 120, "temperature_c": t} for t in (93, 85)]}


def _temps(recipe):
    return [p["temperature_c"] for p in recipe["pours"]]


async def _lab_with(recipe):
    lab, store, bag = await _lab()
    lab.recipe_lookup = lambda name: recipe if name == recipe["name"] else None
    return lab, bag


@pytest.mark.parametrize("as_new", [True, False])
@pytest.mark.parametrize("grind, label", [("50", "90 °C"), ("54", "grind 54, 90 °C")])
async def test_a_brew_at_another_temperature_is_offered_and_kept_with_it(as_new, grind, label):
    lab, bag = await _lab_with(COOLING)
    await _brew(lab, bag, "run-1", grind=grind, first_pour_c=90.0)
    assert {"setting": "temperature", "value": 90.0, "saved": 93.0} in lab.rating_question["changes"]
    await lab.async_rate(verdict="again")
    assert lab.version_to_keep["label"] == label
    desk, _hass, coordinator, _registry = _desk(lab, [COOLING])
    await desk.async_keep_version(as_new=as_new)
    kept = (coordinator.async_add_recipe if as_new else coordinator.async_replace_recipe).await_args.args[0]
    assert (_temps(kept), kept["grinder_size"]) == ([90, 82], int(grind))
    assert _temps(COOLING) == [93, 85]


async def test_a_verdict_from_before_temperatures_were_kept_still_answers():
    lab, bag = await _lab_with(COOLING)
    await _brew(lab, bag, "run-1")   # its pours differ, so the record has none
    await lab.async_rate(verdict="not_again")
    await _brew(lab, bag, "run-2", first_pour_c=93.0)
    assert lab.rating_question is None
    await _brew(lab, bag, "run-3", first_pour_c=90.0)
    assert lab.rating_question is not None, "another temperature is another cup"


@pytest.mark.parametrize("rated_before", [True, False])
async def test_a_kept_temperature_is_the_recipe_s_and_its_verdicts_stay_its_own(rated_before):
    saved = {"now": COOLING}
    lab, store, bag = await _lab()
    lab.recipe_lookup = lambda name: saved["now"]
    if rated_before:
        await _brew(lab, bag, "run-1", first_pour_c=93.0)
        await lab.async_rate(verdict="not_again")
    await _brew(lab, bag, "run-2", first_pour_c=90.0)
    await lab.async_rate(verdict="again")
    desk, _hass, coordinator, _registry = _desk(lab, [COOLING])
    await desk.async_keep_version(as_new=False)
    saved["now"] = coordinator.async_replace_recipe.await_args.args[0]
    # Now the recipe's own temperature: rated already, and not asked again.
    await _brew(lab, bag, "run-3", first_pour_c=90.0)
    assert lab.rating_question is None
    found = versions_of(await store.async_list_brews(), "Test Hot", bag.id)
    assert {v["temperature"]: v["verdict"] for v in found} == (
        {90.0: "again", 93.0: "not_again"} if rated_before else {90.0: "again"})


async def test_keeping_a_grind_leaves_a_temperature_the_brew_did_not_change():
    odd = {**COOLING, "pours": [{"volume_ml": 120, "temperature_c": 97}]}   # no such setting
    lab, bag = await _lab_with(odd)
    await _brew(lab, bag, "run-1", grind="54", first_pour_c=97.0)
    await lab.async_rate(verdict="again")
    desk, _hass, coordinator, _registry = _desk(lab, [odd])
    await desk.async_keep_version(as_new=False)
    [kept] = coordinator.async_replace_recipe.await_args.args
    assert (_temps(kept), kept["grinder_size"]) == ([97], 54)


@pytest.mark.parametrize("value, label", [(20.0, "RT"), (98.0, "BP")])
def test_rt_and_bp_are_named_in_a_version_s_label(value, label):
    from custom_components.xbloom.coffee_lab.lab import change_label

    assert change_label([{"setting": "temperature", "value": value, "saved": 93.0}]) == label


def test_a_verdict_from_before_temperatures_were_kept_is_the_same_version_in_the_list():
    now = brew("2", "50", 3)
    now.settings["first_pour_c"] = 93.0
    assert versions_of([now, brew("1", "50", 1)], "Test Hot", "bag", 93.0) == [
        {"grind": 50.0, "ratio": 16.0, "temperature": 93.0, "verdict": "again", "brews": 2},
    ]


async def test_a_recipe_outside_the_library_is_not_asked_about_again():
    lab, _store, bag = await _lab()
    lab.recipe_lookup = lambda name: None
    await _brew(lab, bag, "run-1", recipe="Shared")
    await lab.async_rate(verdict="fine")
    await _brew(lab, bag, "run-2", recipe="Shared", first_pour_c=93.0)
    assert lab.rating_question is None


async def test_a_temperature_the_brewer_has_no_setting_for_is_not_offered_to_keep():
    lab, bag = await _lab_with(COOLING)
    await _brew(lab, bag, "run-1", first_pour_c=97.0)   # the recipe was edited since
    await lab.async_rate(verdict="again")
    assert lab.version_to_keep is None
