"""Which angle a cup's agent texts keep to, and when a pair has something new."""
from __future__ import annotations

from custom_components.xbloom.stories.angles import ANGLES, next_angle, pair_key, signature

SETTINGS = {"grind": 50, "ratio": 15.0, "temperature_c": 92.0, "dose_g": 17.0}


def _brew(recipe="R", **said):
    return {"recipe": recipe, "brewed_at": "2026-01-02T08:00", "settings": {}, **said}


def test_a_pair_is_a_bag_and_a_recipe_in_any_case():
    assert pair_key("bag-1", "Morning") == pair_key("bag-1", "morning") == "bag-1|morning"
    assert pair_key(None, "Morning") is None and pair_key("bag-1", None) is None


def test_an_unrated_cup_leaves_what_the_pair_knows_as_it_was():
    rated = [_brew(verdict="Keep it like this")]
    assert signature("R", SETTINGS, [_brew()] + rated) == signature("R", SETTINGS, rated)


def test_a_new_verdict_tasting_or_planned_change_is_something_new():
    before = signature("R", SETTINGS, [_brew()])
    for said in ({"verdict": "Close"}, {"tasting": {"finish": "dry"}}, {"next_change": "grind 52"}):
        assert signature("R", SETTINGS, [_brew(**said)]) != before, said


def test_a_changed_setting_is_something_new_and_the_dose_is_not():
    known = signature("R", SETTINGS, [])
    assert signature("R", {**SETTINGS, "grind": 52}, []) != known
    assert signature("R", {**SETTINGS, "dose_g": 20.0}, []) == known
    assert signature("R", {**SETTINGS, "grind": "50.0"}, []) == known
    assert signature("R", {**SETTINGS, "ratio": 14.99}, []) == known
    assert signature("R", {**SETTINGS, "ratio": 15.5}, []) != known


def test_another_recipes_rating_is_not_this_pairs():
    assert signature("R", SETTINGS, [_brew("Other", verdict="Close")]) == signature("R", SETTINGS, [])


def test_angles_go_in_order_and_start_again_on_something_new():
    assert next_angle(None, "k") == "aroma"
    assert next_angle({"signature": "k", "told": ["aroma"]}, "k") == "sweetness"
    assert next_angle({"signature": "k", "told": ["aroma"]}, "k2") == "aroma"
    assert next_angle({"signature": "k", "told": list(ANGLES)}, "k") is None
