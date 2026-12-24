"""The parts of a brew a story agent writes: the request and the reply.

Pure. The agent writes only what no file can — texts about this cup, reasoned
from the brew history the integration keeps: what this recipe does for this
coffee and what to taste for (the bloom), and what changed since last time,
what to check because of it and a pattern in the history (the closing line).
Facts and the big story stay built-in and are never sent. The closing line
ends on the built-in teaser. Nothing an agent wrote before is sent back: each
cup's texts keep to an angle the integration chose (`angles.py`).
"""
from __future__ import annotations

import json
from datetime import date
from typing import Any

from ..coffee_lab.actions import DESCRIPTIVE, ORIGIN
from ..coffee_lab.models import brewed_temperature
from .angles import ANGLES
from .compose import BrewTexts
from .plan import Slot

TASK_NAME = "xbloom brew story"
# The slot kinds the agent writes; every other slot keeps its built-in text.
AGENT_KINDS = ("bag", "you")
# What of a bag is sent: what it is and where it comes from, nothing of stock.
BAG_FIELDS = ("name", *DESCRIPTIVE, *ORIGIN)
# This bag's latest brews sent; enough to see what was tried, no more.
BAG_BREWS = 20

_LANGUAGE_NAMES = {"en": "English", "ar": "Modern Standard Arabic"}

_THIS_CUP = ("What this recipe does for this coffee (its temperatures, pours and ratio "
             "against the coffee's origin, process and the roaster's notes) and what to "
             "smell and taste now and as it cools.")
_NOTHING_CHANGED = "When nothing changed, never say so."
# Nothing about the missing verdict: told it, the agent tells the drinker.
_NO_VERDICT = "Never mention a verdict, a rating or what the record lacks."
_COACH = ("What changed since the last brew of this recipe with this bag and what to check "
          "in the cup because of it, given that brew's verdict, tasting and planned change; "
          "then one pattern from the rated history, only if a real one exists. "
          + _NOTHING_CHANGED[:-1] + ": start with what to check.")
_COACH_UNRATED = ("Say what changed since the last brew of this recipe with this bag, if "
                  "anything, and what to notice in this cup; then one pattern from the rated "
                  "history, only if a real one exists. " + _NO_VERDICT + " " + _NOTHING_CHANGED)
_COACH_FIRST = ("There is no earlier brew of this recipe with this bag: say what to check in "
                "this cup, given the coffee and the recipe; then one pattern from the rated "
                "history, only if a real one exists.")
# The closing line of a cup with an angle: what to check about it, and an
# earlier cup only where it bears on that. Asked for more (a change, a check
# and a pattern across coffees at once), agents got the facts wrong.
_CLOSING = ("What to check in this cup about the subject below, in one or two sentences. "
            "Mention the last brew of this recipe with this bag only when a setting changed "
            "since it, or when its tasting or planned change bears on the subject. Mention no "
            "other coffee and no other brew.")
_COACH_NO_BAG = ("No bag, so no comparison: one pattern from the rated history, only if a real "
                 "one exists; otherwise one thing to notice in this cup.")

_RULES = """\
You write short texts shown on a phone while a coffee machine brews one cup,
for the person who will drink it. Each text fills one moment of the brew and is
read in the seconds it lasts. Write in {language}. Plain sentences, at most
about 60 words per text, no lists, no headings, no emoji.

Use brewing knowledge to reason: how temperature, grind, ratio, pour structure
and process shape extraction and taste. Do not tell coffee history or trivia,
and claim nothing about this coffee beyond its fields below. The screen
already shows each pour's volume, temperature and pattern: do not repeat those
numbers, say what they do.
Give the roaster's notes no order, timing or strength they do not state.
When the data does not support something, leave it out. Never present one fact
as the cause of another, or a past cup as a prediction for this one, unless the
data shows it.
{words}"""

# Why a cup has something to notice (stories/focus.py), for the agent's sentence.
_FOCUS_CASES = {
    "first_time": "this recipe has never been brewed with this coffee",
    "new_bag": "this is a new bag of a coffee brewed with this recipe before, at the same settings",
    "changed": "these settings changed since the last cup of this recipe with this coffee",
    "next_change": ("these settings changed since the last cup of this recipe with this coffee, "
                    "and they are the change asked for after it"),
}


def slot_key(slot: Slot) -> str:
    return "draining" if slot.at == "draining" else f"{slot.at}_{slot.pour}"


def _value(value: Any) -> Any:
    # The record may keep a number as text ("50.0"): compared as numbers.
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return value


def _known_on_both(before: dict[str, Any], now: dict[str, Any]) -> list[str]:
    return [k for k in now if before.get(k) is not None and now.get(k) is not None]


def changes_since(before: dict[str, Any], now: dict[str, Any]) -> dict[str, tuple[Any, Any]]:
    """The settings known on both sides whose values differ, as numbers where they are."""
    return {
        key: (_value(before[key]), _value(now[key])) for key in _known_on_both(before, now)
        if _value(before[key]) != _value(now[key])
    }


def _brews(brews: list[dict[str, Any]], keys: tuple[str, ...]) -> str:
    rows = [{k: b.get(k) for k in keys if b.get(k) not in (None, "", {})} for b in brews]
    return json.dumps(rows, ensure_ascii=False)


def build_request(
    texts: BrewTexts, plan: list[dict] | None, recipe: str | None, settings: dict[str, Any],
    bag: dict | None, bag_brews: list[dict], rated: list[dict],
    language: str, *, words: dict[str, Any] | None = None,
    verdicts: dict[str, str] | None = None, focus: dict[str, Any] | None = None,
    angle: str | None = None, today: date | None = None,
) -> tuple[str, dict[str, Any]]:
    """The instructions and the structure of one brew's request.

    `words` are the content's own for the cup and the coffee, `verdicts` the
    names a person sees for each verdict, `focus` the case this cup is in
    (`focus.Focus.as_data`), when it has one, and `angle` the one subject both
    texts keep to (`angles.ANGLES`), when the cup has one. A cup with an angle
    is told about itself and its own recipe and bag: no rated history is sent.
    """
    names = verdicts or {}
    bag_brews = [_named(b, names) for b in bag_brews]
    rated = [_named(b, names) for b in rated]
    parts = [_RULES.format(language=_LANGUAGE_NAMES.get(language, "English"),
                           words=_words_rule(words))]
    pours = [{k: p.get(k) for k in ("volume_ml", "temperature_c", "pattern", "wait_s")}
             for p in plan or []]
    parts.append(f"This brew: recipe {json.dumps(recipe, ensure_ascii=False)}, settings "
                 f"{json.dumps(settings)}, pours {json.dumps(pours) if pours else 'not known'}.")
    if today is not None:
        # Without it, a brew earlier today read as this one.
        parts.append(f"Today is {today.isoformat()}. This brew is the one being made now: it is "
                     "in none of the brews listed below.")
    if bag:
        fields = {k: bag[k] for k in BAG_FIELDS if bag.get(k) not in (None, "")}
        parts.append("The coffee: " + json.dumps(fields, ensure_ascii=False))
        latest = bag_brews[:BAG_BREWS]
        parts.append(f"This bag's latest brews, newest first ({len(latest)}): "
                     + _brews(latest, ("recipe", "settings", "verdict", "tasting", "next_change")))
        # Matched as angles.pair_key matches them: in any case.
        same = [b for b in bag_brews if recipe and (b.get("recipe") or "").casefold() == recipe.casefold()]
        last = same[0] if same else None
        if last is None:
            coach = _COACH_FIRST
            parts.append("This is the first brew of this recipe with this bag.")
        else:
            coach = _COACH if any(b.get("verdict") for b in same) else _COACH_UNRATED
            parts.append(
                "The last brew of this recipe with this bag: "
                + (f"on {last['brewed_at'][:10]}, " if last.get("brewed_at") else "")
                + f"verdict: {last.get('verdict') or 'none'}, "
                + f"tasting: {json.dumps(last['tasting'], ensure_ascii=False) if last.get('tasting') else 'none'}, "
                + f"planned change: {last.get('next_change') or 'none'}.")
            before = last.get("settings") or {}
            # An older record holds only the temperature its pours shared.
            before = {**before, "first_pour_c": brewed_temperature(before)}
            if not _known_on_both(before, settings):
                parts.append("What changed since the last brew of this recipe with this bag "
                             "is not known.")
            else:
                changed = changes_since(before, settings)
                parts.append("Changed since the last brew of this recipe with this bag "
                             "(setting: before, now): "
                             + (json.dumps(changed) if changed else "no setting changed"))
    else:
        coach = _COACH_NO_BAG
        parts.append("There is no bag for this brew: say nothing about a particular coffee.")
    if angle is not None:
        # The same guards as the coaching it replaces: the last brew is still sent.
        guards = ([_NO_VERDICT] if coach is _COACH_UNRATED else []) + (
            [_NOTHING_CHANGED] if coach in (_COACH, _COACH_UNRATED) else [])
        coach = " ".join([_CLOSING, *guards])
    elif rated:
        parts.append("Rated history, newest first, for patterns (each verdict as the person "
                     "chose it): " + _brews(rated, ("bag", "country", "process", "recipe",
                                                     "settings", "verdict")))
    else:
        parts.append("There is no rated history: say nothing about patterns.")
    structure: dict[str, Any] = {}
    for slot in texts.stories:
        if slot.kind in AGENT_KINDS:
            structure[slot_key(slot)] = {
                "description": (_THIS_CUP if slot.kind == "bag" else coach) + _keep_to(angle),
                "required": True, "selector": {"text": {}}}
    if focus is not None:
        why = _FOCUS_CASES.get(focus["case"], focus["case"])
        changed = {c["setting"]: [c["before"], c["now"]] for c in focus.get("changes") or []}
        structure["focus"] = {
            "description": (
                "One sentence of at most 18 words, said aloud when the coffee is ready: what "
                f"to notice when it is tasted, because {why}"
                + (f" (setting: before, now): {json.dumps(changed)}" if changed else "")
                + ". Name only the numbers given."),
            "required": True, "selector": {"text": {}}}
    return "\n\n".join(parts), structure


def _keep_to(angle: str | None) -> str:
    # Both texts of a cup keep to its one angle, so the next cup tells another.
    if angle is None:
        return ""
    return (f" Keep to one subject, the same in every text of this cup: {ANGLES[angle]}. "
            "Say nothing about any other.")


def _named(brew: dict[str, Any], verdicts: dict[str, str]) -> dict[str, Any]:
    """A brew with its verdict as the name the person chose, never its code."""
    if brew.get("verdict") in verdicts:
        return {**brew, "verdict": verdicts[brew["verdict"]]}
    return brew


def _words_rule(words: dict[str, Any] | None) -> str:
    if not words:
        return ""
    rule = f'Call the cup "{words["cup"]}" and the coffee "{words["coffee"]}" every time'
    if words.get("avoid"):
        rule += ", never " + ", ".join(f'"{w}"' for w in words["avoid"])
    rule += "."
    if words.get("writing"):
        # The language's own rules of good writing, binding on every text.
        rule += ("\n\nEvery text must follow each of these writing rules, without "
                 "exception:\n" + "\n".join(f"- {w}" for w in words["writing"]))
    return rule


def parse_focus(data: dict[str, Any]) -> str | None:
    """The agent's sentence of what to notice, if it wrote one."""
    value = data.get("focus")
    return value.strip() or None if isinstance(value, str) else None


def parse_reply(texts: BrewTexts, data: dict[str, Any]) -> dict[Slot, tuple[str, str]]:
    """The agent's text per slot it writes, under the built-in heading.

    The closing line ends on the built-in teaser, as in built-in mode.
    """
    teaser = (texts.teaser or {}).get("text") or ""
    stories: dict[Slot, tuple[str, str]] = {}
    for slot, (heading, _text) in texts.stories.items():
        if slot.kind not in AGENT_KINDS:
            continue
        value = data.get(slot_key(slot))
        text = value.strip() if isinstance(value, str) else ""
        if slot.at == "draining" and teaser:
            text = f"{text} {teaser}".strip()
        if text:
            stories[slot] = (heading, text)
    return stories
