"""Which angle a story agent writes a cup from, so no two cups tell the same.

Each bag and recipe pair tells one angle a cup, in a fixed order, and keeps the
angles it told with what it knew when it told them: the settings brewed and the
newest verdict, tasting or planned change recorded for the pair. When that
changes there is something new to say, and the pair starts its angles again.
When every angle is told and nothing changed, there is nothing new to write,
and no agent is asked.

Pure: the memory keeps what was told, the runtime decides when to ask.
"""
from __future__ import annotations

import json
from typing import Any

from .focus import COMPARED, _number

# The angle a cup's texts keep to, in the order a pair tells them: the bag's
# text says what the recipe does for it, the closing line what to check.
ANGLES: dict[str, str] = {
    "aroma": "the aroma, and what to smell in the cup",
    "sweetness": "sweetness: where this recipe draws it from and where it shows in the cup",
    "acidity": "acidity: how this recipe shapes it and how it reads in the cup",
    "body": "body and texture in the mouth",
    "cooling": "how the cup changes as it cools",
    "pours": "what the pour structure does: how many pours, their patterns and the waits between them",
    "grind_ratio": "what the grind and the ratio do for this coffee",
}

# What a pair's newest record says, the part of it that makes something new.
_SAID = ("brewed_at", "verdict", "tasting", "next_change")


def pair_key(bean_id: str | None, recipe: str | None) -> str | None:
    """The bag and recipe a cup is of; None when either is unknown."""
    if not bean_id or not recipe:
        return None
    return f"{bean_id}|{recipe.casefold()}"


def signature(recipe: str, settings: dict[str, Any], history: list[dict[str, Any]]) -> str:
    """What a pair knows now: the settings brewed and its newest record said.

    `history` is the bag's brews, newest first. An unrated cup adds nothing,
    so brewing the same way again leaves it as it was.
    """
    said = next(
        (b for b in history if (b.get("recipe") or "").casefold() == recipe.casefold()
         and any(b.get(k) for k in _SAID[1:])), None)
    known = {k: _number(settings.get(k)) for k in COMPARED}
    if known["ratio"] is not None:
        # The machine's ratio moves in halves; a brew's is worked out from its
        # rounded pours (14.99 for 15), which must not read as a change.
        known["ratio"] = round(known["ratio"] * 2) / 2
    return json.dumps({
        "settings": known,
        "said": {k: said.get(k) or None for k in _SAID} if said else None,
    }, sort_keys=True, ensure_ascii=False, default=str)


def next_angle(kept: dict[str, Any] | None, known: str) -> str | None:
    """The first angle not told since the pair last knew something new."""
    told = kept["told"] if kept and kept.get("signature") == known else []
    return next((a for a in ANGLES if a not in told), None)
