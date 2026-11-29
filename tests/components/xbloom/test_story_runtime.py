"""Brew Stories during a brew: what the Brew Story sensor shows, stage by stage."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from homeassistant.components.sensor import RestoreSensor

from custom_components.xbloom.brew_stage import pour_plan
from custom_components.xbloom.stories.angles import ANGLES
from custom_components.xbloom.stories.content import Content
from custom_components.xbloom.stories.entities import (
    XBloomBrewStoriesSelect, XBloomBrewStorySensor, XBloomStoryLanguageSelect)
from custom_components.xbloom.stories import runtime as runtime_module
from custom_components.xbloom.stories.runtime import HISTORY_BREWS, StoryRuntime
from homeassistant.exceptions import HomeAssistantError

from .test_coffee_lab_lab import _bag, _lab

FIXTURE = Path(__file__).parent / "story_content_fixture"
RECIPE = {"pours": [
    {"volume_ml": 45, "pause_s": 35, "temperature_c": 92, "pattern": 2},
    {"volume_ml": 85, "pause_s": 20, "temperature_c": 92, "pattern": 2},
    {"volume_ml": 75, "pause_s": 20, "temperature_c": 92, "pattern": 2},
    {"volume_ml": 68, "pause_s": 10, "temperature_c": 92, "pattern": 2},
]}


class _Store:
    def __init__(self):
        self.data, self.saves = None, 0

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data, self.saves = data, self.saves + 1


async def _runtime(lab=None, agent=None):
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.data = {"story_agent": "ai_task.test"} if agent is not None else {}
    entry.runtime_data = SimpleNamespace(coffee_lab=lab)
    store = _Store()
    hass = MagicMock()
    hass.config.language = "en"
    entry.async_create_background_task = lambda _hass, coro, _name: asyncio.ensure_future(coro)
    if agent is not None:
        hass.services.async_call = agent
    runtime = StoryRuntime(hass, entry, store=store, content=Content.load("en", FIXTURE))
    await runtime.async_load()
    return runtime, store


async def _started(runtime, bean_id=None):
    data = {"recipe_name": "R", "pours": pour_plan(RECIPE)}
    if bean_id:
        data["bean_id"] = bean_id
    await runtime.async_brew_started(data)


async def test_a_pour_shows_its_line():
    runtime, _ = await _runtime()
    await _started(runtime)
    await runtime.async_on_stage("pouring", 2)
    assert runtime.current["now"].startswith("Pour 2: 85 ml")


async def test_a_planned_wait_shows_its_story_and_keeps_it_through_the_next_pour():
    runtime, _ = await _runtime()
    await _started(runtime)
    await runtime.async_on_stage("pouring", 1)
    await runtime.async_on_stage("waiting", 1)
    story = runtime.current["story"]
    assert story == "One." and runtime.current["kind"] == "big_story"
    await runtime.async_on_stage("pouring", 2)
    assert runtime.current["story"] == story


async def test_a_bag_brew_tells_the_bag_story_at_the_bloom():
    lab = await _lab()
    bag = await _bag(lab, status="open")
    runtime, _ = await _runtime(lab)
    await _started(runtime, bag.id)
    await runtime.async_on_stage("waiting", 1)
    assert runtime.current["kind"] == "bag" and runtime.current["heading"].endswith("chapter 1")


async def test_draining_shows_the_you_line():
    lab = await _lab()
    bag = await _bag(lab, status="open")
    runtime, _ = await _runtime(lab)
    await _started(runtime, bag.id)
    await runtime.async_on_stage("draining", 4)
    assert runtime.current["kind"] == "you" and runtime.current["story"].startswith("Cup 1")


async def test_done_records_the_brew_once():
    runtime, store = await _runtime()
    await _started(runtime)
    await runtime.async_on_stage("done", None)
    await runtime.async_on_stage("done", None)
    assert store.saves == 1 and store.data["brews"] == 1


async def test_idle_clears_what_is_shown():
    runtime, _ = await _runtime()
    await _started(runtime)
    await runtime.async_on_stage("pouring", 1)
    await runtime.async_on_stage("idle", None)
    assert runtime.current == {"heading": None, "now": None, "story": None, "kind": None, "teaser": None}


async def test_off_shows_nothing():
    runtime, store = await _runtime()
    runtime.mode = "off"
    await _started(runtime)
    await runtime.async_on_stage("pouring", 1)
    await runtime.async_on_stage("done", None)
    assert runtime.current["now"] is None and store.saves == 0


async def test_a_brew_from_the_machines_own_slots_tells_its_story_on_the_first_pour():
    runtime, _ = await _runtime()
    await runtime.async_machine_brew_started()
    await runtime.async_on_stage("pouring", 1)
    assert runtime.current["story"] == "One." and runtime.current["now"] is None


def test_story_sensor_is_not_restored():
    assert not issubclass(XBloomBrewStorySensor, RestoreSensor)


async def test_the_select_offers_agent_only_while_an_agent_is_set():
    runtime, _ = await _runtime()
    select = XBloomBrewStoriesSelect(runtime.entry)
    runtime.entry.runtime_data.stories = runtime
    assert select.options == ["off", "built_in"]
    runtime.set_agent("ai_task.test")
    assert select.options == ["off", "built_in", "agent"]


async def test_clearing_the_agent_while_in_agent_mode_returns_to_built_in():
    runtime, _ = await _runtime(agent=_agent())
    runtime.set_mode("agent")
    runtime.set_agent(None)
    assert runtime.mode == "built_in"


async def test_a_story_written_after_its_wait_began_shows_at_once():
    runtime, _ = await _runtime()
    await runtime.async_on_stage("pouring", 1)
    await runtime.async_on_stage("waiting", 1)
    await _started(runtime)
    assert runtime.current["story"] == "One."


async def test_a_finished_brews_texts_do_not_show_in_the_next_brew():
    runtime, _ = await _runtime()
    await _started(runtime)
    await runtime.async_on_stage("draining", 4)
    await runtime.async_on_stage("done", None)
    shown = dict(runtime.current)
    await runtime.async_on_stage("pouring", 1)
    assert runtime.current == shown


async def test_turning_stories_off_mid_brew_clears_them():
    runtime, store = await _runtime()
    await _started(runtime)
    await runtime.async_on_stage("pouring", 1)
    runtime.set_mode("off")
    assert runtime.current == {"heading": None, "now": None, "story": None, "kind": None, "teaser": None}
    await runtime.async_on_stage("pouring", 2)
    await runtime.async_on_stage("done", None)
    assert runtime.current["now"] is None and store.saves == 0


def test_the_language_select_offers_each_language_the_stories_are_written_in():
    written = sorted(p.stem for p in (Path(__file__).parents[3] / "custom_components/xbloom/stories/content").glob("*.json"))
    assert sorted(XBloomStoryLanguageSelect._attr_options) == written == ["ar", "en"]


async def test_stories_start_in_home_assistants_language_if_written_in_it_else_english():
    runtime, _ = await _runtime()
    runtime.hass.config.language = "ar-SA"
    assert runtime._language() == "ar"
    runtime.hass.config.language = "fr"
    assert runtime._language() == "en"


async def test_a_picked_language_is_kept_across_a_restart_and_an_unpicked_one_is_not():
    runtime, store = await _runtime()
    runtime.hass.config.language = "en"
    # Restarted without a pick: Home Assistant's language is still followed.
    again = StoryRuntime(runtime.hass, runtime.entry, store=store)
    await again.async_load()
    runtime.hass.config.language = "ar"
    assert again._language() == "ar"
    await again.async_set_language("en")
    after = StoryRuntime(runtime.hass, runtime.entry, store=store)
    await after.async_load()
    assert after._language() == "en"


async def test_the_cup_count_holds_every_brew_of_the_bag_however_many_others_came_after():
    lab = await _lab()
    bag = await _bag(lab, status="open")
    other = await _bag(lab, name="Other", status="open", remaining_g=5000.0)
    # One by hand from this bag, then more brews of another bag than one page holds.
    await lab.async_consume(bean_id=bag.id, grams=15, run_id="by-hand", brewer="V60")
    for n in range(HISTORY_BREWS + 1):
        await lab.async_consume(bean_id=other.id, grams=15, run_id=f"other-{n}")
    runtime, _ = await _runtime(lab)
    await _started(runtime, bag.id)
    await runtime.async_on_stage("draining", 4)
    assert runtime.current["story"].startswith("Cup 2")


async def test_a_brew_still_waiting_to_be_saved_is_saved_before_the_story_reads_the_bag():
    lab = await _lab()
    bag = await _bag(lab, status="open")
    lab.async_retry_pending = AsyncMock(return_value=0)
    runtime, _ = await _runtime(lab)
    await _started(runtime, bag.id)
    lab.async_retry_pending.assert_awaited_once()


REPLY = {"wait_1": "Agent cup.", "draining": "Agent coach."}


def _agent(reply=REPLY, gate=None):
    async def call(domain, service, data, **kw):
        if gate is not None:
            await gate.wait()
        if isinstance(reply, Exception):
            raise reply
        return {"data": reply}
    return AsyncMock(side_effect=call)


async def _agent_runtime(lab=None, **kw):
    runtime, store = await _runtime(lab, agent=_agent(**kw))
    runtime.set_mode("agent")
    return runtime, store


async def _bag_runtime(**kw):
    lab = await _lab()
    bag = await _bag(lab, status="open")
    runtime, store = await _agent_runtime(lab, **kw)
    return runtime, bag


async def test_agent_mode_keeps_the_built_in_big_story_and_science_parts():
    runtime, _ = await _agent_runtime()
    await _started(runtime)
    await runtime._agent_task
    await runtime.async_on_stage("waiting", 1)
    assert (runtime.current["kind"], runtime.current["story"]) == ("big_story", "One.")
    await runtime.async_on_stage("draining", 4)
    assert runtime.current["kind"] == "you" and runtime.current["story"].startswith("Agent coach.")


async def test_agent_mode_shows_pour_lines_before_the_reply():
    gate = asyncio.Event()
    runtime, _ = await _agent_runtime(gate=gate)
    await _started(runtime)
    await runtime.async_on_stage("pouring", 1)
    assert runtime.current["now"].startswith("Pour 1:")
    gate.set()
    await runtime._agent_task


async def test_the_bloom_heading_is_this_cup_in_agent_mode():
    runtime, _ = await _bag_runtime()
    await _started(runtime, (await runtime.entry.runtime_data.coffee_lab.store.async_list_beans())[0].id)
    await runtime._agent_task
    await runtime.async_on_stage("waiting", 1)
    assert runtime.current == {**runtime.current, "heading": "This cup", "story": "Agent cup.", "kind": "bag"}


async def test_the_request_is_sent_once_per_brew_and_names_the_agent():
    runtime, _ = await _agent_runtime()
    await _started(runtime)
    await runtime._agent_task
    call = runtime.hass.services.async_call
    call.assert_awaited_once()
    args, kwargs = call.await_args
    assert args[:2] == ("ai_task", "generate_data") and args[2]["entity_id"] == "ai_task.test"
    assert kwargs.get("return_response") is True and kwargs.get("blocking") is True


async def test_a_cup_with_an_angle_is_told_its_own_bag_and_no_other():
    lab = await _lab()
    bag = await _bag(lab, status="open")
    other = await _bag(lab, name="Gedeb", status="open", country="Ethiopia")
    await lab.async_consume(bean_id=bag.id, grams=15, run_id="a", recipe="Morning")
    await lab.async_consume(bean_id=other.id, grams=15, run_id="b", recipe="Iced")
    for brew in await lab.store.async_list_brews():
        await lab.store.async_rate_brew(brew.id, rating=3)
    runtime, _ = await _agent_runtime(lab)
    await _started(runtime, bag.id)
    await runtime._agent_task
    instructions = runtime.hass.services.async_call.await_args.args[2]["instructions"]
    assert "Morning" in instructions and "Gedeb" not in instructions
    # The verdict as the person chose it, never its code.
    assert '"Keep it like this"' in instructions and '"again"' not in instructions


async def test_a_cup_without_a_bag_is_told_the_rated_history():
    lab = await _lab()
    bag = await _bag(lab, status="open")
    await lab.async_consume(bean_id=bag.id, grams=15, run_id="a", recipe="Morning")
    for brew in await lab.store.async_list_brews():
        await lab.store.async_rate_brew(brew.id, rating=3)
    runtime, _ = await _agent_runtime(lab)
    await _started(runtime)
    await runtime._agent_task
    instructions = runtime.hass.services.async_call.await_args.args[2]["instructions"]
    assert "Rated history" in instructions and "Morning" in instructions


async def test_a_late_reply_shows_its_part_only_while_that_slot_runs():
    gate = asyncio.Event()
    runtime, bag = await _bag_runtime(gate=gate)
    await _started(runtime, bag.id)
    await runtime.async_on_stage("pouring", 1)
    await runtime.async_on_stage("waiting", 1)
    gate.set()
    await runtime._agent_task
    assert runtime.current["story"] == "Agent cup."


async def test_a_late_reply_after_its_slot_passed_is_not_shown():
    gate = asyncio.Event()
    runtime, bag = await _bag_runtime(gate=gate)
    await _started(runtime, bag.id)
    for stage, pour in (("pouring", 1), ("waiting", 1), ("pouring", 2), ("waiting", 2)):
        await runtime.async_on_stage(stage, pour)
    built = runtime.current["story"]
    gate.set()
    await runtime._agent_task
    assert runtime.current["story"] == built and runtime.current["kind"] == "big_story"


async def test_a_reply_for_an_earlier_brew_is_dropped():
    gate = asyncio.Event()
    runtime, _ = await _agent_runtime(gate=gate)
    await _started(runtime)
    first = runtime._agent_task
    await _started(runtime)
    await runtime.async_on_stage("draining", 4)
    runtime._agent_task.cancel()
    gate.set()
    await asyncio.gather(first, return_exceptions=True)
    assert runtime.current["kind"] != "you"


async def test_an_agent_failure_keeps_the_built_in_parts_and_leaves_its_own_empty():
    runtime, _ = await _agent_runtime(reply=HomeAssistantError("down"))
    await _started(runtime)
    await runtime._agent_task
    await runtime.async_on_stage("pouring", 1)
    await runtime.async_on_stage("waiting", 1)
    assert runtime.current["now"].startswith("Pour 1:") and runtime.current["story"] == "One."
    await runtime.async_on_stage("draining", 4)
    assert runtime.current["kind"] != "you"


async def test_a_timeout_is_a_failure(monkeypatch):
    monkeypatch.setattr(runtime_module, "AGENT_TIMEOUT_S", 0.01)
    runtime, _ = await _agent_runtime(gate=asyncio.Event())
    await _started(runtime)
    await runtime._agent_task
    await runtime.async_on_stage("draining", 4)
    assert runtime.current["kind"] != "you"


async def test_an_agent_brew_records_built_in_facts_and_teaser_and_does_not_advance_the_bag_chapter():
    runtime, bag = await _bag_runtime()
    await _started(runtime, bag.id)
    await runtime._agent_task
    built_facts = list(runtime._built.facts)
    built_teaser = runtime._built.teaser
    await runtime.async_on_stage("draining", 4)
    await runtime.async_on_stage("done", None)
    memory = runtime.memory
    assert memory.angles(f"{bag.id}|r")["told"] == ["aroma"]
    assert memory.facts_order[-len(built_facts):] == built_facts if built_facts else True
    assert memory.teaser == built_teaser
    assert memory.bag(bag.id)["chapter"] == 0


async def test_without_an_agent_set_agent_mode_shows_no_agent_parts():
    runtime, _ = await _runtime()
    runtime.mode = "agent"
    await _started(runtime)
    await runtime._agent_task
    await runtime.async_on_stage("waiting", 1)
    assert runtime.current["story"] == "One."
    await runtime.async_on_stage("draining", 4)
    assert runtime.current["kind"] != "you"
    runtime.hass.services.async_call.assert_not_called()


async def test_a_new_brew_cancels_the_last_brews_request():
    runtime, _ = await _agent_runtime(gate=asyncio.Event())
    await _started(runtime)
    first = runtime._agent_task
    await _started(runtime)
    await asyncio.sleep(0)
    assert first.cancelled()
    runtime._agent_task.cancel()


def test_a_stored_brews_dose_and_water_are_among_its_settings():
    from custom_components.xbloom.coffee_lab.models import Brew
    facts = runtime_module._brew_facts(Brew(id="x", brewed_at="", recorded_at="", dose_g=17.0,
                                            water_ml=255.0, settings={"grind": "50"}))
    assert facts["settings"] == {"grind": "50", "dose_g": 17.0, "water_ml": 255.0}


async def test_a_failed_agent_brew_records_no_teaser():
    lab = await _lab()
    bag = await _bag(lab, status="open")
    runtime, _ = await _agent_runtime(lab, reply=HomeAssistantError("down"))
    await _started(runtime, bag.id)
    await runtime._agent_task
    await runtime.async_on_stage("draining", 4)
    await runtime.async_on_stage("done", None)
    assert runtime.memory.teaser is None


async def test_draining_carries_the_teaser_on_its_own_and_other_stages_do_not():
    runtime, _ = await _runtime()
    await _started(runtime)
    await runtime.async_on_stage("waiting", 1)
    assert runtime.current.get("teaser") is None
    await runtime.async_on_stage("draining", 4)
    teaser = runtime._texts.teaser
    assert teaser and runtime.current["teaser"] == teaser["text"]
    assert runtime.current["story"].endswith(teaser["text"])


async def test_an_agent_closing_line_carries_the_teaser_too():
    runtime, _ = await _agent_runtime()
    await _started(runtime)
    await runtime._agent_task
    await runtime.async_on_stage("draining", 4)
    assert runtime.current["teaser"] and runtime.current["story"].endswith(runtime.current["teaser"])


def test_the_story_sensor_shows_the_teaser_attribute():
    entry = MagicMock()
    entry.runtime_data.stories.current = {"heading": "h", "now": None, "story": "s. T.", "kind": "you", "teaser": "T."}
    assert XBloomBrewStorySensor(entry).extra_state_attributes["teaser"] == "T."


async def test_spoken_story_parts_starts_on_bag_and_teaser_and_keeps_a_pick():
    from custom_components.xbloom.stories.entities import XBloomSpokenStoryPartsSelect
    entry = MagicMock()
    select = XBloomSpokenStoryPartsSelect(entry)
    select.async_write_ha_state = MagicMock()
    assert select._attr_options == ["bag_and_teaser", "every_part"]
    assert select.current_option == "bag_and_teaser"
    await select.async_select_option("every_part")
    assert select.current_option == "every_part"
    select.async_write_ha_state.assert_called_once()


# ── What to notice ───────────────────────────────────────────────────────────


async def _focus_brew(runtime, bag, run_id="run-9", cup_type=2):
    await runtime.async_brew_started({
        "recipe_name": "R", "pours": pour_plan(RECIPE), "bean_id": bag.id, "run_id": run_id,
        "settings": {"grind": 50, "ratio": 15}, "cup_type": cup_type})


async def test_a_first_cup_has_a_focus_even_with_brew_stories_off():
    lab = await _lab()
    bag = await _bag(lab, status="open")
    runtime, _ = await _runtime(lab)
    runtime.set_mode("off")
    await _focus_brew(runtime, bag)
    focus = runtime.focus_of("run-9")
    assert focus["case"] == "first_time" and focus["text"].startswith("The first cup")
    assert runtime.focus_of("another-run") is None


async def test_the_same_cup_again_has_no_focus():
    lab = await _lab()
    bag = await _bag(lab, status="open")
    await lab.async_consume(bean_id=bag.id, grams=15, run_id="earlier", recipe="R",
                            settings={"grind": "50", "ratio": 15})
    runtime, _ = await _runtime(lab)
    await _focus_brew(runtime, bag)
    assert runtime.focus_of("run-9") is None


async def test_the_agent_writes_the_focus_sentence_and_without_a_reply_it_stays_built_in():
    lab = await _lab()
    bag = await _bag(lab, status="open")
    runtime, _ = await _agent_runtime(lab, reply={**REPLY, "focus": "Agent focus."})
    await _focus_brew(runtime, bag)
    await runtime._agent_task
    [call] = runtime.hass.services.async_call.await_args_list
    assert "focus" in call.args[2]["structure"]
    assert runtime.focus_of("run-9")["text"] == "Agent focus."

    runtime, _ = await _agent_runtime(lab, reply=HomeAssistantError("down"))
    await _focus_brew(runtime, bag, "run-10")
    await runtime._agent_task
    assert runtime.focus_of("run-10")["text"].startswith("The first cup")


async def test_an_xpod_brew_has_no_focus_about_the_bag_of_coffee_in_use():
    lab = await _lab()
    bag = await _bag(lab, status="open")
    runtime, _ = await _runtime(lab)
    await _focus_brew(runtime, bag, cup_type=1)
    assert runtime.focus_of("run-9") is None


async def test_a_recipe_brewed_with_the_coffee_long_ago_is_not_a_first_time():
    lab = await _lab()
    bag = await _bag(lab, status="open")
    other = await _bag(lab, name="Brazil", status="open")
    await lab.async_consume(bean_id=bag.id, grams=15, run_id="old", recipe="R",
                            settings={"grind": "50", "ratio": 15})
    for n in range(HISTORY_BREWS + 5):
        await lab.async_consume(bean_id=other.id, grams=1, run_id=f"other-{n}", recipe="X")
    runtime, _ = await _runtime(lab)
    await _focus_brew(runtime, bag)
    assert runtime.focus_of("run-9") is None


async def _whole_brew(runtime, bean_id):
    await _started(runtime, bean_id)
    if runtime._agent_task is not None:
        await asyncio.gather(runtime._agent_task, return_exceptions=True)
    await runtime.async_on_stage("draining", 4)
    await runtime.async_on_stage("done", None)


def _asked_angle(runtime):
    structure = runtime.hass.services.async_call.await_args.args[2]["structure"]
    return structure["wait_1"]["description"].split("Keep to one subject, the same in every text "
                                                    "of this cup: ", 1)[1].split(".", 1)[0]


async def test_each_cup_of_a_pair_keeps_to_the_next_angle():
    runtime, bag = await _bag_runtime()
    await _whole_brew(runtime, bag.id)
    assert _asked_angle(runtime) == ANGLES["aroma"]
    await _whole_brew(runtime, bag.id)
    assert _asked_angle(runtime).startswith("sweetness")
    assert runtime.memory.angles(f"{bag.id}|r")["told"] == ["aroma", "sweetness"]


async def test_with_every_angle_told_and_nothing_new_no_agent_is_asked():
    runtime, bag = await _bag_runtime()
    for _ in ANGLES:
        await _whole_brew(runtime, bag.id)
    call = runtime.hass.services.async_call
    assert call.await_count == len(ANGLES)
    await _started(runtime, bag.id)
    assert call.await_count == len(ANGLES) and runtime._built is None
    await runtime.async_on_stage("waiting", 1)
    assert runtime.current["kind"] == "bag" and runtime.current["story"] != "Agent cup."


async def test_a_new_rating_of_the_pair_starts_its_angles_again():
    runtime, bag = await _bag_runtime()
    for _ in ANGLES:
        await _whole_brew(runtime, bag.id)
    lab = runtime.entry.runtime_data.coffee_lab
    await lab.async_consume(bean_id=bag.id, grams=15, run_id="rated", recipe="R")
    brew = (await lab.store.async_list_brews(bean_id=bag.id))[0]
    await lab.store.async_rate_brew(brew.id, rating=3)
    await _whole_brew(runtime, bag.id)
    assert runtime.hass.services.async_call.await_count == len(ANGLES) + 1
    assert _asked_angle(runtime) == ANGLES["aroma"]
    assert runtime.memory.angles(f"{bag.id}|r")["told"] == ["aroma"]


async def test_a_failed_agent_cup_tells_no_angle():
    runtime, bag = await _bag_runtime(reply=RuntimeError("down"))
    await _whole_brew(runtime, bag.id)
    assert runtime.memory.angles(f"{bag.id}|r") is None
