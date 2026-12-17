"""Brew Stage — what a brew is doing between Brew Status's phases.

Brew Status says `brewing` from the first pour to the end, and Current Pour
keeps the last pour's number through the wait after it, so a brew reads as
"pour 2" while nothing is pouring. Brew Stage splits `brewing` into:

  * `pouring` — from a pour's start (RD_BLOOM, 40510);
  * `waiting` — once the water reading (RD_WATER_VOLUME, 40523) reaches that
    pour's running total in the recipe, with the time the next pour starts;
  * `draining` — from the machine's brew end (40511) to the coffee being ready.

`idle`, `grinding` and `done` are Brew Status's own, followed rather than
re-derived, so the two never disagree about when a brew begins or ends.

The end of a pour is told from the recipe, so only a brew whose recipe Home
Assistant knows has waits: one it started, or one it prepared and the machine's
button started. A brew from the machine's own recipe slots shows `pouring` until
it drains.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.util import dt as dt_util

from .ble_entities import (
    CMD_BLOOM,
    CMD_BREW_END,
    CMD_RECIPE_BREW_START,
    _device_info,
    signal_brew_reconnected,
    signal_event,
    signal_pour_caught_up,
)
from .const import DOMAIN
from xbloom import spec
from xbloom.ble import NOTIFY_WATER_VOLUME

EV_BREW_STARTED = "xbloom_brew_started"

STAGES = ["idle", "grinding", "pouring", "waiting", "draining", "done"]
# Brew Status values Brew Stage shows as they are.
_FOLLOWED = {"idle", "grinding", "done"}

# A pour's agitation runs inside a wait, with no frame for it: "after" in the
# wait after that pour, "before" in the wait before it. The firmware holds each
# for 5 s then 2 s, and brews measured about 7 s beyond the pause for either.
# A first pour's "before" comes ahead of it, after grinding, so it is in no
# wait; it is the only one the machine reports (40527, RD_BeforeVibration).
AGITATE_S = 7
_AGITATE_ON = 1

# The water reading is whole millilitres; a pour's total in the recipe need not
# be (42.5 ml was read as 43, but could as well stop at 42).
_WATER_SLACK_ML = 1.0


def pour_plan(recipe: dict) -> list[dict[str, float]]:
    """Each pour's running water total, the wait after it, and what it pours."""
    pours = recipe.get("pours") or []
    plan: list[dict[str, float]] = []
    total = 0.0
    for index, pour in enumerate(pours):
        total += float(pour.get("volume_ml") or 0)
        wait = int(pour.get("pause_s") or 0)
        if pour.get("agitate_after") == _AGITATE_ON:
            wait += AGITATE_S
        following = pours[index + 1] if index + 1 < len(pours) else {}
        if following.get("agitate_before") == _AGITATE_ON:
            wait += AGITATE_S
        plan.append({
            "water_ml": total, "wait_s": wait,
            # What the pour is, for anything that describes it (Brew Stories).
            "volume_ml": float(pour.get("volume_ml") or 0),
            "temperature_c": (
                float(pour["temperature_c"]) if pour.get("temperature_c") is not None else None),
            "pattern": _pattern_name(pour.get("pattern")),
            "flow_rate": float(pour["flow_rate"]) if pour.get("flow_rate") is not None else None,
        })
    return plan


def _pattern_name(value) -> str | None:
    if isinstance(value, str):
        return value
    try:
        return spec.PATTERN_API_TO_NAME.get(int(value))
    except (TypeError, ValueError):
        return None


def _entity_id(hass, domain: str, unique_id: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(domain, DOMAIN, unique_id)


def _follow(hass, domain: str, unique_id: str, handler):
    """Call `handler` on each state change of one of this integration's entities.

    The entity is found when its changes arrive, not now: a platform set up
    after this one (the binary sensors) has registered nothing yet on a new
    install, and a lookup made now would follow nothing until a restart.
    """
    found: list[str] = []

    @callback
    def _is_it(event_data) -> bool:
        if not found and (entity_id := _entity_id(hass, domain, unique_id)) is not None:
            found.append(entity_id)
        return bool(found) and event_data.get("entity_id") == found[0]

    return hass.bus.async_listen(EVENT_STATE_CHANGED, handler, event_filter=_is_it)


class XBloomBrewStageSensor(SensorEntity):
    """Pouring, waiting or draining, within a brew. Live only, never restored."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "brew_stage"
    _attr_unique_id = "xbloom_brew_stage"
    _attr_icon = "mdi:timer-sand"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = STAGES

    def __init__(self, entry) -> None:
        self._entry = entry
        self._attr_native_value = "idle"
        self._brewing = False
        # Set when a brew's link came back: the next water reading re-syncs the pour.
        self._resync = False
        self._plan: list[dict[str, float]] | None = None
        self._pour: int | None = None
        self._next_pour_at = None
        # The water reading the current wait began at, or last rose to.
        self._water: float | None = None
        # The last pour the machine started. Brew Status turns brewing on the
        # first pour's own frame, so that frame reaches here before brewing.
        self._heard_pour: int | None = None

    @property
    def device_info(self):
        return _device_info(self._entry.entry_id)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "pour": self._pour,
            "pours": len(self._plan) if self._plan else None,
            "next_pour_at": self._next_pour_at.isoformat() if self._next_pour_at else None,
        }

    @callback
    def _countdown(self, step: dict) -> object:
        if self._pour < len(self._plan):
            return dt_util.utcnow() + timedelta(seconds=step["wait_s"])
        return None

    def _catch_up(self, water: float) -> None:
        """Move to the pour whose running total covers `water`.

        Pouring while short of that total, waiting once it is reached — with
        no countdown, since when that wait began went unheard.
        """
        for number, step in enumerate(self._plan, start=1):
            if water <= step["water_ml"] + _WATER_SLACK_ML:
                self._water = water
                if water >= step["water_ml"] - _WATER_SLACK_ML:
                    self._set("waiting", number)
                else:
                    self._set("pouring", number)
                async_dispatcher_send(
                    self.hass, signal_pour_caught_up(self._entry.entry_id), number)
                return

    def _set(self, stage: str, pour: int | None, next_pour_at=None) -> None:
        if (stage, pour, next_pour_at) == (
                self._attr_native_value, self._pour, self._next_pour_at):
            return
        self._attr_native_value = stage
        self._pour = pour
        self._next_pour_at = next_pour_at
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        @callback
        def _on_started(event) -> None:
            self._plan = event.data.get("pours") or None
            self._resync = False

        @callback
        def _on_status(event) -> None:
            new = event.data.get("new_state")
            status = new.state if new is not None else None
            self._brewing = status == "brewing"
            if self._brewing:
                # A brew without the grinder turns brewing on its start frame,
                # ahead of its first pour; that pour's frame sets pouring.
                if self._attr_native_value in _FOLLOWED and self._heard_pour is not None:
                    self._set("pouring", self._heard_pour)
                return
            if status in _FOLLOWED:
                # A pour from before this brew (a standalone pour on the
                # brewer screen) is not this brew's.
                self._heard_pour = None
            if status in ("idle", "done"):
                self._plan = None
                self._resync = False
            if status in _FOLLOWED:
                self._set(status, None)

        @callback
        def _on_paused(event) -> None:
            new = event.data.get("new_state")
            if new is not None and new.state == "on" and self._next_pour_at is not None:
                self._set(self._attr_native_value, self._pour)

        @callback
        def _on_frame(decoded: dict) -> None:
            cmd = decoded.get("cmd")
            if cmd == CMD_RECIPE_BREW_START:
                # A pour heard before this brew (a standalone pour on the
                # brewer screen) is not its first.
                self._heard_pour = None
            if cmd == CMD_BLOOM and "pour_index" in decoded:
                self._heard_pour = int(decoded["pour_index"]) + 1
            if not self._brewing:
                return
            if (self._resync and cmd == NOTIFY_WATER_VOLUME and self._plan
                    and "water_ml" in decoded):
                # Back after a link drop: pour frames may have gone unheard,
                # but the water total survives the drop and says which pour
                # this is. Only then — in a heard brew the next pour's water
                # can lead its own frame.
                self._resync = False
                self._catch_up(float(decoded["water_ml"]))
                return
            if cmd == CMD_BLOOM and "pour_index" in decoded:
                self._set("pouring", self._heard_pour)
            elif cmd == CMD_BREW_END:
                self._set("draining", self._pour)
            elif (cmd == NOTIFY_WATER_VOLUME and self._plan and self._pour
                    and self._pour <= len(self._plan) and "water_ml" in decoded):
                step = self._plan[self._pour - 1]
                water = float(decoded["water_ml"])
                if self._attr_native_value == "pouring" and water >= step["water_ml"] - _WATER_SLACK_ML:
                    self._water = water
                    self._set("waiting", self._pour, self._countdown(step))
                elif (self._attr_native_value == "waiting" and self._next_pour_at is not None
                        and self._water is not None and water > self._water
                        # This pour's own last millilitres, never the next pour's.
                        and water <= step["water_ml"] + _WATER_SLACK_ML):
                    # Still the last millilitres: the machine's pause starts when
                    # the water stops, seen once as 1.7 s after the reading came
                    # within a millilitre of the total.
                    self._water = water
                    self._set("waiting", self._pour, self._countdown(step))

        @callback
        def _on_reconnected() -> None:
            self._resync = True

        self.async_on_remove(self.hass.bus.async_listen(EV_BREW_STARTED, _on_started))
        self.async_on_remove(
            async_dispatcher_connect(self.hass, signal_event(self._entry.entry_id), _on_frame))
        self.async_on_remove(async_dispatcher_connect(
            self.hass, signal_brew_reconnected(self._entry.entry_id), _on_reconnected))
        self.async_on_remove(_follow(self.hass, "sensor", "xbloom_brew_status", _on_status))
        self.async_on_remove(
            _follow(self.hass, "binary_sensor", "xbloom_brew_paused", _on_paused))


class XBloomNextPourSensor(SensorEntity):
    """When the next pour starts, while a brew waits between pours.

    A timestamp, so a dashboard shows "in 15 seconds" and counts it down
    itself, with no state written each second. Empty at any other time.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "next_pour"
    _attr_unique_id = "xbloom_next_pour"
    _attr_icon = "mdi:timer-outline"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, entry) -> None:
        self._entry = entry
        self._attr_native_value = None

    @property
    def device_info(self):
        return _device_info(self._entry.entry_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        @callback
        def _on_stage(event) -> None:
            new = event.data.get("new_state")
            raw = new.attributes.get("next_pour_at") if new is not None else None
            value = dt_util.parse_datetime(raw) if raw else None
            if value != self._attr_native_value:
                self._attr_native_value = value
                self.async_write_ha_state()

        self.async_on_remove(_follow(self.hass, "sensor", "xbloom_brew_stage", _on_stage))
