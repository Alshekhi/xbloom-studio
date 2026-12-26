"""Coffee Lab counting, dating and remembering what it should (and nothing else)."""
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.exceptions import HomeAssistantError

from custom_components.xbloom.coffee_lab import actions
from custom_components.xbloom.coffee_lab.lab import version_changes
from custom_components.xbloom.coffee_lab.models import Brew, Review
from custom_components.xbloom.coffee_lab.notion import (
    Databases, NotionStore, brew_from_page, brew_properties,
)
from custom_components.xbloom.coffee_lab.stats import made_coffee
from custom_components.xbloom.coffee_lab.stock import pace

from .test_coffee_lab_kinds import _items
from .test_coffee_lab_notion import FakeNotion
from .test_coffee_lab_rating import _brew, _lab
from .test_coffee_lab_stock import NOW, bag
from .test_versions import brew as version_brew, pending_change


# ── Pods and their cards ─────────────────────────────────────────────────────

async def _box(store, name, **fields):
    return await store.async_add_bean(
        **{"name": name, "status": "unopened", "kind": "xpod", "tracked": True, "pods_left": 8, **fields})


async def test_a_card_no_box_knows_goes_to_the_only_other_coffee_without_one():
    lab, store, _coffee, box, _tea = await _items()
    await lab.async_card_read("TEST01")
    # A second box of the coffee in use has the first one's card, so it is not this one's.
    await _box(store, "Test Box")
    other = await _box(store, "Other Box")
    assert (await lab.async_card_read("TEST02")).id == other.id == lab.active_id("xpod")
    assert (await store.async_get_bean(other.id)).pod_id == "TEST02"
    assert (await lab.async_card_read("TEST01")).id == box.id


@pytest.mark.parametrize("others", [(), ("Other Box", "Third Box")])
async def test_a_card_nobody_can_place_leaves_no_box_in_use(others):
    lab, store, *_ = await _items()
    await lab.async_card_read("TEST01")
    for name in others:
        await _box(store, name)
    assert await lab.async_card_read("TEST02") is None
    assert lab.active_id("xpod") is None


async def test_a_finished_box_still_says_whose_card_it_is():
    lab, store, _coffee, box, _tea = await _items()
    await lab.async_card_read("TEST01")
    await store.async_update_bean(box.id, status="finished")
    fresh = await _box(store, "Test Box")
    other = await _box(store, "Other Box", pod_id="TEST03")
    await lab.async_select(other.id)
    assert await lab.async_card_read("TEST09") is None, "not this coffee's: its card is known"
    await lab.async_select(other.id)
    await _box(store, "Third Box")
    assert (await lab.async_card_read("TEST01")).id == fresh.id


def test_pods_and_tea_from_no_item_do_not_speed_up_the_coffee():
    def used(n, dripper=None, bean="b1"):
        return [Brew(id=f"{dripper}{d}", brewed_at=(when := (NOW - timedelta(days=d, hours=1)).isoformat()),
                     recorded_at=when, dose_g=15.0, bean_id=bean, dripper=dripper) for d in range(n)]

    beans = [bag(tracked=True, remaining_g=300.0)]
    coffee = used(10)
    alone = pace("coffee", beans, coffee, NOW)
    assert pace("coffee", beans, coffee + used(10, "Tea", None) + used(10, "xPod", None), NOW) == alone
    assert pace("coffee", beans, coffee + used(10, "Omni dripper", None), NOW)[1] > alone[1]


# ── A brew stopped after grinding ────────────────────────────────────────────

STOPPED = Brew(id="", brewed_at="2026-12-01T07:00:00+00:00", recorded_at="", dose_g=15.0,
               bean_id="bag", recipe="Test Hot", outcome="stopped",
               review=Review("stopped_after_grinding"))


@pytest.mark.parametrize("older", [False, True])
def test_a_stopped_brew_stays_stopped_once_it_is_reviewed_in_notion(older):
    props = brew_properties(STOPPED)
    props["Needs Review"] = {"checkbox": False}
    if older:  # recorded before Outcome said so
        del props["Outcome"]
    assert not made_coffee(brew_from_page({"id": "x", "properties": props}))
    props["Outcome"] = {"select": {"name": "Confirmed"}}
    assert made_coffee(brew_from_page({"id": "x", "properties": props})), "a person's correction counts"
    props["Needs Review"] = {"checkbox": True}
    assert made_coffee(brew_from_page({"id": "x", "properties": props}))


def test_a_stopped_brew_does_not_settle_the_next_change():
    asked = version_brew("2026-12-01T06:00:00+00:00", "50", next_change="grind 52")
    assert pending_change([STOPPED, asked], "Test Hot", {"bag"})["settings"] == {"grind": 52.0}


# ── The day a bag was opened ─────────────────────────────────────────────────

async def test_a_bag_opened_by_hand_has_its_day_and_keeps_it():
    _lab_, store, _bag = await _lab()
    added = await store.async_add_bean(name="A", status="open")
    edited = await store.async_add_bean(name="B", status="unopened")
    assert not edited.opened_on
    edited = await store.async_update_bean(edited.id, status="open")
    assert added.opened_on and edited.opened_on == added.opened_on
    dated = await store.async_add_bean(name="C", status="finished", opened_on="2026-11-01")
    assert (await store.async_update_bean(dated.id, status="open")).opened_on == "2026-11-01"


async def test_a_brew_that_opens_and_finishes_a_bag_dates_both():
    _lab_, store, _bag = await _lab()
    bag_ = await store.async_add_bean(name="A", status="unopened", tracked=True, remaining_g=15.0)
    done = await store.async_apply_bean_update(
        bag_.id, remaining_g=0.0, open_bag=True, finish=True, today="2026-12-01")
    assert (done.status, done.opened_on, done.finished_on) == ("finished", "2026-12-01", "2026-12-01")
    dated = await store.async_add_bean(name="B", status="unopened", opened_on="2026-01-02")
    done = await store.async_apply_bean_update(
        dated.id, remaining_g=100.0, open_bag=True, finish=False, today="2026-12-01")
    assert (done.status, done.opened_on) == ("open", "2026-01-02")


# ── What a person adds in Notion ─────────────────────────────────────────────

def _database(**columns):
    return {"properties": {
        "Status": {"type": "select", "select": {"options": [{"name": "Unopened"}]}},
        "Inventory Tracking": {"type": "select", "select": {"options": [{"name": "Untracked"}]}},
        **columns}}


def _process(*names):
    return {"Process": {"type": "select", "select": {"options": [{"name": n} for n in names]}}}


async def test_an_option_added_in_notion_since_is_kept_when_another_is_added():
    notion = FakeNotion({("GET", "/databases/b"): _database(**_process("Washed")),
                         ("POST", "/pages"): {"id": "new"}})
    store = NotionStore(notion, Databases("b", "r"))
    await store.async_add_bean(name="A", process="Washed")
    notion.routes[("GET", "/databases/b")] = _database(**_process("Washed", "Honey"))
    await store.async_add_bean(name="B", process="Natural")
    [patched] = [c[2]["properties"] for c in notion.calls if c[0] == "PATCH"]
    assert [o["name"] for o in patched["Process"]["select"]["options"]] == ["Honey", "Natural", "Washed"]
    reads = len([c for c in notion.calls if c[0] == "GET"])
    await store.async_add_bean(name="C", process="Natural")
    assert len([c for c in notion.calls if c[0] == "GET"]) == reads, "read only to add something"


async def test_a_column_added_in_notion_since_as_another_type_is_not_changed():
    notion = FakeNotion({("GET", "/databases/b"): _database(Bean={"type": "title"}),
                         ("POST", "/pages"): {"id": "new"}})
    store = NotionStore(notion, Databases("b", "r"))
    await store._ensure_columns("b", {})
    notion.routes[("GET", "/databases/b")] = _database(Producer={"type": "select"})
    with pytest.raises(HomeAssistantError) as refused:
        await store._ensure_columns("b", {"Producer": {"rich_text": []}})
    assert refused.value.translation_key == "notion_column_type"
    assert not [c for c in notion.calls if c[0] == "PATCH"]


# ── Which cup an answer is about ─────────────────────────────────────────────

async def test_with_two_cups_waiting_the_one_meant_must_be_named():
    lab, _store, bag_ = await _lab()
    await _brew(lab, bag_, "r1")
    await _brew(lab, bag_, "r2", grind="52")
    first, second = lab.rating_questions
    with pytest.raises(HomeAssistantError) as refused:
        await actions.rate_brew(lab, {"verdict": "again"})
    assert refused.value.translation_key == "rate_brew_which"
    said = refused.value.translation_placeholders
    assert said["ids"] == f"1. {first['brew_id']}; 2. {second['brew_id']}"
    assert said["brews"] == "1. Test Hot, Kenya; 2. Test Hot, Kenya"
    await actions.rate_brew(lab, {"verdict": "fine", "brew_id": second["brew_id"]})
    with pytest.raises(HomeAssistantError):  # the first cup, or what was wrong with the second?
        await actions.rate_brew(lab, {"issue": "sour"})
    await actions.rate_brew(lab, {"issue": "sour", "brew_id": second["brew_id"]})
    await actions.rate_brew(lab, {"verdict": "again"})
    assert not lab.rating_questions


# ── Versions ─────────────────────────────────────────────────────────────────

def test_an_app_recipe_off_the_half_steps_brewed_as_it_is_has_no_change():
    saved = {"dose_g": 18.0, "water_ratio": 16.2, "grinder_size": 50, "pours": [{"volume_ml": 291.6}]}
    assert version_changes({"grind": 50.0, "ratio": 16.2}, saved) == []
    assert version_changes({"grind": 50.0, "ratio": 16.0}, saved) == []
    assert [c["value"] for c in version_changes({"grind": 50.0, "ratio": 15.0}, saved)] == [15.0]


# ── The tools without the record ─────────────────────────────────────────────

async def test_the_tools_are_offered_while_the_bags_cannot_be_read():
    from custom_components.xbloom import llm_api
    lab, _store, _bag = await _lab()
    entry = MagicMock()
    entry.runtime_data.coffee_lab, entry.runtime_data.callbacks = lab, None
    with patch.object(lab.store, "async_list_beans", AsyncMock(side_effect=HomeAssistantError("down"))):
        instance = await llm_api.XBloomAPI(MagicMock(), entry).async_get_api_instance(MagicMock())
    assert len(instance.tools) == 2
