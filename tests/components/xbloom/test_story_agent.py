"""The request a story agent is sent for a brew, and how its reply is read."""
from __future__ import annotations

from custom_components.xbloom.stories.agent import (
    AGENT_KINDS, build_request, changes_since, parse_reply, slot_key,
)
from custom_components.xbloom.stories.compose import compose
from custom_components.xbloom.stories.plan import plan_slots

from .test_story_compose import BAG, CONTENT, TODAY, _memory, _plan

SETTINGS = {"grind": 48, "ratio": 15.0, "temperature_c": 92.0, "dose_g": 17.0}
STOCKED = {**BAG, "remaining_g": 57, "bag_size_g": 250, "buy_again": "maybe", "roaster_notes": "Grape, orange blossom."}


def _brew(recipe="R", verdict=None, **settings):
    return {"recipe": recipe, "settings": settings, "verdict": verdict, "tasting": {}, "next_change": ""}


async def _texts(bag=BAG, memory=None):
    memory = memory or await _memory()
    plan = _plan()
    return compose(plan_slots(plan, bag is not None), plan, bag, [], memory, CONTENT, TODAY), plan, memory


async def _request(bag=STOCKED, bag_brews=(), rated=(), recipe="R", **kw):
    texts, plan, memory = await _texts(bag=bag)
    return texts, build_request(texts, plan, recipe, SETTINGS, bag, list(bag_brews), list(rated),
                                kw.get("language", "en"), words=kw.get("words"),
                                angle=kw.get("angle"), today=kw.get("today"))


async def test_only_the_bag_and_closing_slots_are_asked_for():
    texts, (_instructions, structure) = await _request()
    assert set(structure) == {slot_key(s) for s in texts.stories if s.kind in AGENT_KINDS}
    assert "teaser" not in structure and {"wait_1", "draining"} <= set(structure)
    assert all(f["required"] is True and "text" in f["selector"] for f in structure.values())


async def test_stock_fields_never_reach_the_agent():
    _texts_, (instructions, _) = await _request()
    for field in ("remaining_g", "bag_size_g", "buy_again", "maybe"):
        assert field not in instructions
    assert "orange blossom" in instructions and "Kenya" in instructions


async def test_the_language_writing_rules_reach_the_agent():
    rules = ["Rule one.", "Rule two."]
    _t, (instructions, _) = await _request(
        words={"cup": "cup", "coffee": "coffee", "avoid": [], "writing": rules})
    assert all(f"- {r}" in instructions for r in rules)
    _t, (instructions, _) = await _request(
        words={"cup": "cup", "coffee": "coffee", "avoid": [], "writing": []})
    assert "writing rules" not in instructions


async def test_verdicts_are_words():
    _t, (instructions, _) = await _request(bag_brews=[_brew(verdict="not again", grind=50)])
    assert "not again" in instructions and "of 5" not in instructions


async def test_the_change_since_the_last_brew_of_the_same_recipe_is_stated():
    _t, (instructions, _) = await _request(
        bag_brews=[_brew(recipe="Other", grind=40), _brew(recipe="R", grind=50, temperature_c=92.0)])
    changed = instructions.split("Changed since", 1)[1].split("\n\n", 1)[0]
    assert "grind" in changed and "50" in changed and "48" in changed
    assert "temperature_c" not in changed


async def test_a_first_brew_of_the_pair_has_no_change_since_last_time():
    _t, (instructions, _) = await _request(bag_brews=[_brew(recipe="Other", grind=40)])
    assert "first brew of this recipe with this bag" in instructions
    assert "Changed since" not in instructions


def test_a_setting_missing_on_either_side_is_not_a_change():
    assert changes_since({"grind": 50}, {"grind": 50, "ratio": 15}) == {}
    assert changes_since({"grind": 50, "ratio": None}, {"grind": 48, "ratio": 15}) == {"grind": (50, 48)}


async def test_no_rated_history_asks_for_no_pattern():
    _t, (instructions, _) = await _request()
    assert "no rated history" in instructions.lower()


async def test_rated_history_is_listed_for_patterns():
    rated = [{**_brew(verdict="again", temperature_c=93.0), "bag": "Gedeb", "country": "Ethiopia",
              "process": "Natural"}]
    _t, (instructions, _) = await _request(rated=rated)
    assert "Gedeb" in instructions and "again" in instructions


async def test_a_brew_without_a_bag_asks_for_the_closing_line_only():
    texts, (instructions, structure) = await _request(bag=None)
    assert set(structure) == {"draining"} and "no bag" in instructions.lower()


async def test_the_closing_text_ends_on_the_built_in_teaser():
    texts, _ = await _request()
    texts.teaser = {"kind": "fact", "key": "water.plain", "text": "Next cup: something about water."}
    draining = next(s for s in texts.stories if s.at == "draining")
    stories = parse_reply(texts, {"draining": "Two clicks finer.", "wait_1": "Smell it."})
    assert stories[draining][1] == "Two clicks finer. Next cup: something about water."
    assert parse_reply(texts, {"draining": " "})[draining][1] == "Next cup: something about water."
    texts.teaser = None
    assert draining not in parse_reply(texts, {"draining": ""})


async def test_a_reply_text_goes_under_the_built_in_heading():
    texts, _ = await _request()
    bag_slot = next(s for s in texts.stories if s.kind == "bag")
    heading = texts.stories[bag_slot][0]
    assert parse_reply(texts, {"wait_1": " Smell it. "})[bag_slot] == (heading, "Smell it.")


def test_a_grind_kept_as_text_is_the_same_grind_as_a_number():
    assert changes_since({"grind": "50.0", "ratio": "15"}, {"grind": 50, "ratio": 15.0}) == {}
    assert changes_since({"grind": "50"}, {"grind": 48.0}) == {"grind": (50.0, 48.0)}


async def test_when_nothing_could_be_compared_the_change_is_not_known():
    _t, (instructions, _) = await _request(bag_brews=[_brew(recipe="R")])
    assert "not known" in instructions and ": nothing" not in instructions


async def test_a_first_brew_tells_the_coach_there_is_no_last_time():
    _t, (_i, structure) = await _request(bag_brews=[_brew(recipe="Other", grind=40)])
    assert "no earlier brew of this recipe" in structure["draining"]["description"]


async def test_a_brew_with_no_recipe_known_is_compared_with_nothing():
    texts, plan, memory = await _texts()
    instructions, structure = build_request(texts, plan, None, {}, STOCKED,
                                            [_brew(recipe=None, grind=50)], [], "en")
    assert "Changed since" not in instructions
    assert "no earlier brew of this recipe" in structure["draining"]["description"]


async def test_without_a_bag_the_coach_is_asked_for_a_pattern_only():
    _t, (_i, structure) = await _request(bag=None)
    assert "no comparison" in structure["draining"]["description"]


async def test_slot_descriptions_carry_no_label_to_echo():
    _t, (_i, structure) = await _request(bag_brews=[_brew(recipe="R", grind=50)])
    for field in structure.values():
        assert not field["description"].startswith(("This cup:", "The coach:"))


async def test_only_the_latest_bag_brews_are_sent():
    many = [_brew(recipe=f"R{n}", grind=n) for n in range(60)]
    _t, (instructions, _) = await _request(bag_brews=many)
    assert '"R19"' in instructions and '"R20"' not in instructions


async def test_brewing_knowledge_is_allowed_and_history_is_not():
    _t, (instructions, _) = await _request()
    assert "brewing knowledge" in instructions and "history" in instructions


async def test_numbers_already_on_screen_are_not_to_be_repeated():
    _t, (instructions, _) = await _request()
    assert "already shows" in instructions


async def test_the_last_brew_of_the_pair_is_described_even_with_no_verdict_or_tasting():
    _t, (instructions, _) = await _request(bag_brews=[_brew(recipe="R", grind=48)])
    last = instructions.split("The last brew of this recipe with this bag", 1)[1].split("\n\n", 1)[0]
    assert "verdict: none" in last and "tasting: none" in last and "planned change: none" in last


async def test_an_unrated_pair_is_coached_toward_what_to_notice():
    _t, (_i, structure) = await _request(bag_brews=[_brew(recipe="R", grind=48)])
    assert "Never mention a verdict" in structure["draining"]["description"]
    assert "no verdict" not in structure["draining"]["description"]
    _t, (_i, structure) = await _request(bag_brews=[_brew(recipe="R", verdict="fine", grind=48)])
    assert "Never mention a verdict" not in structure["draining"]["description"]


async def test_a_cup_with_an_angle_keeps_the_unrated_and_nothing_changed_guards():
    _t, (_i, structure) = await _request(bag_brews=[_brew(recipe="R", grind=48)], angle="body")
    assert "Never mention a verdict" in structure["draining"]["description"]
    assert "When nothing changed, never say so" in structure["draining"]["description"]
    _t, (_i, structure) = await _request(bag_brews=[_brew(recipe="R", verdict="fine", grind=48)],
                                         angle="body")
    assert "Never mention a verdict" not in structure["draining"]["description"]
    assert "When nothing changed, never say so" in structure["draining"]["description"]


async def test_no_cause_or_prediction_is_drawn_without_the_data():
    _t, (instructions, _) = await _request()
    assert "a past cup as a prediction" in instructions


async def test_the_agent_is_told_not_to_order_or_rank_the_roasters_notes():
    _t, (instructions, _) = await _request()
    assert "order, timing or strength" in instructions


async def test_both_texts_keep_to_the_cups_angle_and_nothing_earlier_is_sent():
    _t, (instructions, structure) = await _request(angle="body")
    assert all("body and texture in the mouth" in f["description"] for f in structure.values())
    assert "Already" not in instructions
    _t, (_i, structure) = await _request()
    assert all("Keep to one subject" not in f["description"] for f in structure.values())



async def test_the_request_says_today_is_not_in_the_lists():
    from datetime import date
    _t, (instructions, _) = await _request(today=date(2026, 1, 2))
    assert "Today is 2026-01-02. This brew is the one being made now" in instructions
    _t, (instructions, _) = await _request()
    assert "Today is" not in instructions


async def test_with_an_angle_the_closing_line_is_narrowed_and_no_rated_history_is_sent():
    rated = [{**_brew(verdict="again"), "bag": "Other bag"}]
    _t, (instructions, structure) = await _request(angle="aroma", rated=rated)
    assert "Rated history" not in instructions and "Other bag" not in instructions
    assert structure["draining"]["description"].startswith("What to check in this cup")
    _t, (instructions, structure) = await _request(rated=rated)
    assert "Rated history" in instructions



async def test_the_last_brew_of_the_recipe_is_found_in_any_case():
    _t, (instructions, _) = await _request(bag_brews=[_brew(recipe="r", grind=50)], recipe="R")
    assert "The last brew of this recipe with this bag" in instructions
