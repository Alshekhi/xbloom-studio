"""What the AI tools share: an action table, its description, and refusals.

Home Assistant's MCP server tells a client each argument's type and values but
never which arguments an action requires. So each tool's description names, per
action, what that action cannot run without, and the same table refuses a call
that lacks it — one table, so the two cannot disagree.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from xbloom import spec

from .const import DOMAIN


def refuse(key: str, **placeholders: Any) -> ServiceValidationError:
    """A call the caller got wrong — a missing argument, an unknown bag.

    Translated: its text is under `exceptions` in strings.json.
    """
    return ServiceValidationError(
        translation_domain=DOMAIN, translation_key=key,
        translation_placeholders=_placeholders(placeholders),
    )


def check_temperature(temperature_c: float) -> None:
    """Refuse a temperature the brewer has no setting for."""
    if not spec.brew_temp_is_settable(temperature_c):
        raise refuse("temperature_out_of_range", temperature=f"{temperature_c:g}")


def water_ratio(recipe: Mapping[str, Any]) -> float | None:
    """The N of a recipe's 1:N, as it is saved; None when it has none.

    `water_ratio` is N in a recipe read from the xBloom cloud and the total
    water in ml in one made here, which also says "1:N" as `ratio`. Read as N,
    a total had an 18 g recipe brewed at 1:288. It is a total when the pours,
    or the ratio it says, agree with that, or when no recipe's N is that high.
    """
    def number(value: Any) -> float | None:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    value, dose = number(recipe.get("water_ratio")) or None, number(recipe.get("dose_g"))
    said = number(str(recipe.get("ratio")).split(":", 1)[-1])
    if not dose or dose < 0:
        return said if value is None else value
    pours = recipe.get("pours") or []
    poured = sum(number(p.get("volume_ml")) or 0.0 for p in pours) / dose
    if value is None:
        return said if said is not None else poured or None

    def agrees(ratio: float, other: float | None) -> bool:
        return bool(other) and abs(ratio - other) <= other * 0.1

    if agrees(value, poured):
        return value
    if said is not None and agrees(said, poured):
        return said   # edited since: the ratio it says is the one it pours
    beside = poured or said
    is_total = (
        value > spec.RATIO_DENOM.max or agrees(value / dose, beside)
    )
    if not is_total:
        return value
    return said if said is not None else value / dose


def snapped_ratio(recipe: Mapping[str, Any]) -> float | None:
    """`water_ratio` on the grid the machine's own ratio moves on, in halves."""
    ratio = water_ratio(recipe)
    if ratio is None:
        return None
    return snap_ratio(ratio)


def snap_ratio(ratio: float) -> float:
    step = spec.RATIO_DENOM.step
    return min(spec.RATIO_DENOM.max, max(spec.RATIO_DENOM.min, round(ratio / step) * step))


def first_pour_temperature(pours: Any) -> float | None:
    """The temperature a recipe's first pour is saved with, in °C as sent."""
    try:
        return float(pours[0]["temperature_c"])
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def fail(key: str, **placeholders: Any) -> HomeAssistantError:
    """A call that was right but could not be carried out — the machine
    refused, or cannot be reached. Translated like a refusal."""
    return HomeAssistantError(
        translation_domain=DOMAIN, translation_key=key,
        translation_placeholders=_placeholders(placeholders),
    )


def _placeholders(values: dict[str, Any]) -> dict[str, str]:
    """A message's values as one line of printable text each, capped.

    They can carry text from outside — a bag's name, a store's or the hub's
    error — and the message reaches an assistant as well as a person.
    """
    out = {}
    for key, value in values.items():
        text = " ".join("".join(ch if ch.isprintable() else " " for ch in str(value)).split())
        out[key] = text if len(text) <= 200 else text[:199].rstrip() + "…"
    return out


def require_machine_control(entry) -> None:
    """Refuse a command to the machine while Machine Control is off.

    Stopping, pausing and disconnecting stay allowed, and so does everything
    that only reads or edits recipes: those never set the machine going.
    """
    runtime = getattr(entry, "runtime_data", None)
    if not getattr(runtime, "machine_control", True):
        raise fail("machine_control_off")


@dataclass(frozen=True)
class Spec:
    """One action: its handler, what it does, and what it cannot run without."""

    run: Callable[..., Awaitable[dict[str, Any]]]
    help: str
    requires: tuple[str, ...] = ()
    # Arguments of which at least one must be given.
    one_of: tuple[str, ...] = ()


def describe(intro: str, actions: dict[str, Spec]) -> str:
    lines = [intro]
    for action, entry in actions.items():
        needs = [", ".join(entry.requires)] if entry.requires else []
        if entry.one_of:
            needs.append("one of " + "/".join(entry.one_of))
        suffix = f" [needs {'; '.join(needs)}]" if needs else ""
        lines.append(f"- {action}: {entry.help}{suffix}")
    return "\n".join(lines)


def check_arguments(actions: dict[str, Spec], action: str, args: dict[str, Any]) -> None:
    """Refuse a call missing what its action needs, naming what is missing."""
    entry = actions[action]
    missing = [name for name in entry.requires if args.get(name) in (None, "")]
    if entry.one_of and not any(args.get(name) not in (None, "") for name in entry.one_of):
        missing.append(" or ".join(entry.one_of))
    if missing:
        raise refuse("missing_arguments", action=action, arguments=", ".join(missing))
