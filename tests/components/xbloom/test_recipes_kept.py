"""What a recipe must not lose: its place when another has its name or id, and
what no form shows when it is edited."""
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.xbloom.recipe_edit import repaired
from custom_components.xbloom.storage import XBloomRecipeStore
from xbloom import recipe_build
from xbloom.cloud import recipe_to_cloud_body
from .test_build_recipe_service import _call, _handlers
from .test_options_flow import _VALID_RECIPE_INPUT, _make_flow, _pours_input
from .test_recipe_archive import _archive, _Store


def _store(*recipes):
    store = XBloomRecipeStore.__new__(XBloomRecipeStore)
    store._entry_id, store._cache, store._store = "e", None, _Store()
    store._store.saved = {"recipes": list(recipes)}
    return store


async def test_a_second_recipe_of_a_name_is_numbered_not_put_in_its_place():
    store = _store({"id": "1", "name": "Kenya", "dose_g": 15})
    assert (await store.async_add({"id": "2", "name": "kenya", "dose_g": 18}))["name"] == "kenya 2"
    assert [r["dose_g"] for r in await store.async_load()] == [15, 18]


async def test_replacing_by_name_when_asked_keeps_the_id():
    store = _store({"id": "local-1", "name": "Kenya", "dose_g": 15})
    await store.async_add({"name": "Kenya", "dose_g": 18}, replace=True)
    assert await store.async_load() == [{"id": "local-1", "name": "Kenya", "dose_g": 18}]


async def test_every_recipe_has_an_id_of_its_own():
    store = _store()
    for recipe in ({"name": "A"}, {"name": "B"}, {"id": "9", "name": "C"}, {"id": "9", "name": "D"},
                   {"id": "archived", "name": "E"}):
        await store.async_add(recipe, taken_ids={"archived"})
    ids = [r["id"] for r in await store.async_load()]
    assert len(set(ids)) == 5 and ids[2] == "9" and "archived" not in ids


async def test_recipes_saved_without_an_id_or_sharing_one_are_repaired_once():
    store = _store({"name": "A"}, {"id": "9", "name": "B"}, {"id": "9", "name": "C"})
    first = [r["id"] for r in await store.async_load()]
    assert all(first) and len(set(first)) == 3 and first[1] == "9"
    store._cache = None
    assert [r["id"] for r in await store.async_load()] == first, "kept, not made anew"


def test_an_old_scaled_copy_is_labelled_as_it_brews():
    old = {"dose_g": 20, "water_ratio": 15.0, "ratio": "1:16", "grind_size": 50, "grinder_size": 55,
           "pours": [{"volume_ml": 300}]}
    assert repaired(old) == {**old, "ratio": "1:15", "grind_size": 55}
    cloud = {"dose_g": 18, "water_ratio": 16.2, "grinder_size": 50, "pours": [{"volume_ml": 291.6}]}
    assert repaired(cloud) == cloud
    built = recipe_build.build({"name": "T", "cup_type": "Other", "dose_g": 18, "ratio": 16.5}).recipe
    assert repaired(built) == built


APP_RECIPE = {
    "id": "900", "name": "App Recipe", "dose_g": 18.0, "water_ratio": 16.2, "grinder_size": 45,
    "grinder_size_enabled": 2, "rpm": 90, "cup_type": 2, "pour_count": 2, "bypass_water_enabled": 2,
    "bypass_temp_c": 80.0, "bypass_volume_ml": 25.0, "color_hex": "#123456", "is_shortcut": 1,
    "subset_id": 7, "subset_type": 1, "created_at_ms": 1700000000000,
    "pours": [{"id": i, "recipe_id": 900, "name": f"P{i}", "volume_ml": v, "temperature_c": 92.0,
               "pattern": 2, "flow_rate": 3.0, "pause_s": 10, "agitate_before": 2, "agitate_after": 2,
               "unknown": "kept"} for i, v in enumerate((91.6, 200.0))],
}


async def _edit(name="App Recipe", **brew):
    flow, _coord = _make_flow([APP_RECIPE])
    coord = flow.config_entry.runtime_data.coordinator
    coord.async_replace_recipe = AsyncMock()
    flow.async_step_write_to_slot = AsyncMock()
    flow._draft = flow._draft_from_recipe(APP_RECIPE)
    await flow.async_step_create_recipe({"name": name, "cup_type": "Omni dripper"})
    await flow.async_step_create_recipe_brew({
        **_VALID_RECIPE_INPUT, "dose_g": 18.0, "ratio": flow._draft["ratio"], "grind_size": 45,
        "grinder_speed_rpm": 90, "pour_count": 2, **brew})
    await flow.async_step_create_recipe_pours(_pours_input(flow._draft["pours"]))
    return coord.async_replace_recipe.await_args.args[0]


async def test_renaming_a_recipe_changes_its_name_and_nothing_else():
    saved = await _edit("New Name")
    before, after = recipe_to_cloud_body(APP_RECIPE), recipe_to_cloud_body(saved)
    assert {k for k in before if before[k] != after.get(k)} == {"theName"}
    assert saved["pours"] == APP_RECIPE["pours"]


async def test_a_new_ratio_moves_the_water_and_still_does_not_turn_the_grinder_on():
    saved = await _edit(ratio="1:15")
    assert recipe_to_cloud_body(saved)["grandWater"] == 15.0
    assert round(sum(p["volume_ml"] for p in saved["pours"])) == 270
    assert (saved["grinder_size_enabled"], saved["bypass_volume_ml"]) == (2, 25.0)


async def test_build_recipe_over_a_saved_one_keeps_what_it_does_not_say(mock_config_entry):
    handlers, coordinator = await _handlers(mock_config_entry)
    coordinator.data = [APP_RECIPE]
    result = await handlers["build_recipe"](_call(
        id="900", save=True, name="App Recipe", cup_type="Omni dripper", dose=16, ratio=15, grind_size=50))
    assert result["ok"], result
    saved = coordinator.async_replace_recipe.await_args.args[0]
    assert (saved["grinder_size_enabled"], saved["color_hex"], saved["grinder_size"]) == (2, "#123456", 50)


@pytest.mark.parametrize("signed_in", [True, False])
async def test_an_assistant_s_delete_keeps_a_copy(signed_in):
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.xbloom.tool_xbloom import ACTIONS
    calls = []

    async def ask(service, data=None):
        if service == "list_recipes":
            return {"recipes": [{"name": "Kenya"}]}
        calls.append((service, data["remove_from_cloud"]))
        if data["remove_from_cloud"] and not signed_in:
            raise ServiceValidationError(translation_domain="xbloom", translation_key="cloud_sign_in_required")
        return {}

    answer = await ACTIONS["delete_recipe"].run(MagicMock(ask=ask), {"name": "Kenya"})
    assert calls == [("archive_recipe", True)] + ([] if signed_in else [("archive_recipe", False)])
    assert answer["deleted"] == "Kenya"


async def test_a_recipe_out_of_sight_is_neither_replaced_nor_in_the_way():
    # Archived while signed in, it is still in the store after signing out.
    hidden = {"id": "7", "name": "Kenya", "dose_g": 15}
    store = _store(hidden)
    saved = await store.async_add({"name": "Kenya", "dose_g": 18}, replace=True, taken_ids={"7"})
    assert saved["name"] == "Kenya" and saved["id"] != "7"
    assert (await store.async_load())[0] == hidden


async def test_replacing_by_name_saves_the_name_without_its_spaces():
    store = _store({"id": "local-1", "name": "Kenya"})
    assert (await store.async_add({"name": " Kenya "}, replace=True)) == {"id": "local-1", "name": "Kenya"}


async def test_every_id_is_text_in_the_library_and_the_archive():
    store = _store({"id": 5, "name": "A"})
    assert [r["id"] for r in await store.async_load()] == ["5"]
    archive = _archive()
    archive._store.saved = {"recipes": [
        {"recipe": r, "archived_at": "x", "cloud": "none"} for r in ({"id": 6, "name": "B"}, {"name": "C"})]}
    await archive.async_load()
    first, second = (e["recipe"]["id"] for e in archive.entries)
    assert first == "6" and second and archive.get(second)["recipe"]["name"] == "C"
    archive._cache = None
    await archive.async_load()
    assert archive.get(second), "kept, not made anew"


async def test_build_recipe_over_a_saved_one_leaves_its_bypass_on(mock_config_entry):
    handlers, coordinator = await _handlers(mock_config_entry)
    coordinator.data = [{**APP_RECIPE, "bypass_water_enabled": 1}]
    result = await handlers["build_recipe"](_call(
        id="900", save=True, name="App Recipe", cup_type="Omni dripper", dose=16, ratio=15, grind_size=50))
    saved = coordinator.async_replace_recipe.await_args.args[0]
    assert (saved["bypass_water_enabled"], saved["bypass_volume_ml"]) == (1, 25.0)
    assert result["recipe"] == saved, "what was saved is what is answered"


@pytest.mark.parametrize("change, ok", [({"name": "New"}, True), ({"dose_g": 16.0}, False)])
async def test_an_app_recipe_off_the_half_steps_can_be_edited_with_its_water_left_alone(
    mock_config_entry, change, ok,
):
    handlers, coordinator = await _handlers(mock_config_entry)
    coordinator.data = [APP_RECIPE]
    result = await handlers["update_recipe"](_call(recipe_json=json.dumps({**APP_RECIPE, **change})))
    assert result["ok"] is ok, result
    if ok:
        saved = coordinator.async_replace_recipe.await_args.args[0]
        assert recipe_to_cloud_body(saved)["grandWater"] == 16.2


async def test_an_assistant_saving_bypass_water_replaces_nothing_and_hears_the_name():
    from custom_components.xbloom.tool_xbloom import ACTIONS
    calls = {}

    async def ask(service, data):
        calls[service] = data
        return {"build_recipe": {"ok": True, "recipe": {"name": "Morning"}},
                "add_recipe": {"ok": True, "name": "Morning 2"},
                "save_scaled_recipe": {"ok": True, "name": "Morning 2"}}[service]

    machine = MagicMock(ask=ask)
    built = await ACTIONS["create_recipe"].run(machine, {"name": "Morning", "bypass_water_enabled": True})
    assert calls["add_recipe"]["replace"] is False and built["recipe"]["name"] == "Morning 2"
    scaled = await ACTIONS["save_scaled_recipe"].run(
        machine, {"new_name": "Morning", "dose": 18, "ratio": 16, "grind_size": 50})
    assert scaled["new_name"] == "Morning 2"


async def test_replacing_an_account_recipe_while_signed_out_is_marked_as_a_change():
    store = _store({"id": "900", "name": "Kenya"}, {"id": "local-1", "name": "Mine"})
    assert (await store.async_add({"name": "Kenya"}, replace=True))["changed_signed_out"]
    assert "changed_signed_out" not in await store.async_add({"name": "Mine"}, replace=True)


@pytest.mark.parametrize("ratio, kept", [("1:16", False), ("1:15", True)])
def test_a_rounded_ratio_its_own_pours_disagree_with_is_dropped(ratio, kept):
    from custom_components.xbloom.recipe_edit import with_exact_ratio
    recipe = {**APP_RECIPE, "ratio": ratio}
    recipe["pours"] = [{**recipe["pours"][0], "volume_ml": v} for v in (100.0, 191.6)]
    assert ("ratio" in with_exact_ratio(recipe)) is kept
    built = recipe_build.build({"name": "T", "cup_type": "Other", "dose_g": 18, "ratio": 16}).recipe
    assert with_exact_ratio(built) == built


@pytest.mark.parametrize("dose, refused", [(20.0, False), (22.0, True)])
async def test_a_scaled_copy_may_keep_the_dose_the_recipe_has(mock_config_entry, dose, refused):
    from homeassistant.exceptions import ServiceValidationError
    handlers, coordinator = await _handlers(mock_config_entry)
    coordinator.data = [{**APP_RECIPE, "dose_g": 20.0}]   # an Omni takes 5 to 18 g
    call = _call(new_name="N", recipe_name="App Recipe", dose=dose, ratio=16.0, grind_size=50)
    if refused:
        with pytest.raises(ServiceValidationError):
            await handlers["save_scaled_recipe"](call)
    else:
        assert (await handlers["save_scaled_recipe"](call))["ok"]
