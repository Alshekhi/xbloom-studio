"""Changing a saved recipe without losing what was not changed.

A recipe carries more than any form shows: whether it grinds, its bypass water
with bypass off, its colour, its place in the app. An edit is laid over the
recipe as saved, never put in its place.
"""
from __future__ import annotations

from typing import Any

from xbloom.recipe_validate import denom_to_ratio_str

from .tool_common import snap_ratio, water_ratio

# How a recipe says its water; both or neither, as `tool_common.water_ratio`.
_WATER = ("ratio", "water_ratio")


def set_tea_water(recipe: dict[str, Any]) -> None:
    """Imports have share_url even when empty and store the denominator, local teas store ml."""
    from .water import recipe_water_ml

    dose = recipe.get("dose_g")
    if not dose:
        return
    total = recipe_water_ml(recipe)
    ratio = round(total / dose, 1)
    recipe["ratio"] = denom_to_ratio_str(ratio)
    recipe["water_ratio"] = ratio if "share_url" in recipe else round(total, 1)


def edited(stored: dict[str, Any], built: dict[str, Any], *, same_water: bool = False) -> dict[str, Any]:
    """`stored` with what `built` changes, for a recipe assembled from a form.

    A form's recipe always says it grinds and always has a round ratio, so
    whether it grinds stays as saved, and so does its ratio when the water was
    not touched (`same_water`): an app recipe at 1:16.2 is not made 1:16 by a
    new name.
    """
    out = {**stored, **built, "id": stored.get("id")}
    before = stored.get("pours") or []
    out["pours"] = [
        {**(before[i] if i < len(before) else {}), **pour}
        for i, pour in enumerate(built.get("pours") or [])
    ]
    kept = ["grinder_size_enabled", "meta", *(_WATER if same_water else ())]
    for key in kept:
        if key in stored:
            out[key] = stored[key]
        elif key != "grinder_size_enabled":
            out.pop(key, None)
    return out


def with_exact_ratio(recipe: dict[str, Any]) -> dict[str, Any]:
    """`recipe` without a rounded `ratio` that its own pours disagree with.

    An app recipe at 1:16.2 says so in `water_ratio`; `normalize_recipe` adds
    "1:16" beside it, which the account and the sliders would read first.
    """
    try:
        dose, exact = float(recipe["dose_g"]), float(recipe["water_ratio"])
        said = float(str(recipe["ratio"]).split(":", 1)[-1])
        poured = sum(float(p["volume_ml"]) for p in recipe["pours"])
    except (KeyError, TypeError, ValueError):
        return recipe
    if exact != said and snap_ratio(exact) == said and (
            abs(poured - dose * exact) < abs(poured - dose * said)):
        return {k: v for k, v in recipe.items() if k != "ratio"}
    return recipe


def repaired(recipe: dict[str, Any]) -> dict[str, Any]:
    """A recipe whose own labels agree with what it brews.

    A copy scaled by an earlier version kept its source's `ratio` and
    `grind_size` beside its own pours and `grinder_size`; the xBloom cloud, the
    edit form and the AI tools read the first two.
    """
    out = dict(recipe)
    ratio = water_ratio(recipe)
    if out.get("ratio") is not None and ratio is not None and out["ratio"] != f"1:{ratio:g}":
        out["ratio"] = f"1:{ratio:g}"
    if out.get("grind_size") is not None and out.get("grinder_size") is not None:
        out["grind_size"] = out["grinder_size"]
    return out
