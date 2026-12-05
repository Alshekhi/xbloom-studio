"""xBloom Studio "reading" sensors — the machine's live values as entities.

These surface every value the integration observes as a normal HA sensor, so a
user with no Alexa speakers (or who never installs the announcement blueprints)
can still see the whole operation on a dashboard. They subscribe **directly** to
what the integration itself emits — the ``xbloom.start_brew`` service and the
live-session listener — never to anything a blueprint produces, so they populate
with zero blueprints installed. Display and audio are independent choices.

Only values that stay TRUE when read are kept as sensors. On-change-only knob
readings (grinder speed, pour pattern, brew temperature, brew ratio) were
removed: they are not in the machine's status reply, so a sensor could never
reflect the current setting — it would show a stale value forever, which is
worse than absent. Voice announcements (the
live-session blueprint) still report those knob turns correctly, as events —
the honest medium for on-change-only data.

What remains:
  * Recipe-brew progress (``current_recipe``, ``current_pour``) — live during
    an ``xbloom.start_brew`` brew; ``current_pour`` starts at 0 and resets to 0
    when the brew ends (never a standing stale value).
  * ``grind_size`` and ``last_recipe_card`` — grind size is synced from the
    status reply, so it is correct on any connection, not only on a knob-turn.
  * ``current_module`` — LIVE only: which module you are on while a Connect
    session streams, and unknown when no session is active (never stale). This
    is the honest gate a dashboard uses to reveal the module you are on.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
)
from datetime import datetime, timedelta

from homeassistant.const import UnitOfTime, UnitOfVolume
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .ble_entities import (
    ACTIVITY_HOME_STATES,
    CMD_BLOOM,
    CMD_ENJOY,
    CMD_RECIPE_BREW_START,
    CMD_MACHINE_ACTIVITY,
    _device_info,
    module_screen_after,
    signal_brew_lifecycle,
    signal_event,
    signal_pour_caught_up,
)
from xbloom import spec
from xbloom.ble import NOTIFY_BREW_ABANDONED, NOTIFY_WATER_VOLUME

_LOGGER = logging.getLogger(__name__)

# Bus events fired by the integration's listeners (live_session / start_brew).
EV_GRINDER_KNOB = "xbloom_grinder_knob_changed"
EV_BREWER_SETTING = "xbloom_brewer_setting_changed"
EV_MODULE_ENTERED = "xbloom_module_entered"
EV_RECIPE_CARD = "xbloom_recipe_card_scanned"
EV_BREW_STARTED = "xbloom_brew_started"


def brew_over(decoded: dict) -> bool:
    """The frame says no brew is running any more, however it was started.

    A brew started at the machine runs no Home Assistant brew task, so no
    "ended" follows it; a brew left for the home screen does not send ENJOY
    either. The home screen cannot show mid-brew, and 40513 comes only with a
    brew abandoned.
    """
    return decoded.get("cmd") == NOTIFY_BREW_ABANDONED or (
        decoded.get("cmd") == CMD_MACHINE_ACTIVITY
        and decoded.get("activity") in ACTIVITY_HOME_STATES
    )


class _XBloomReadingSensor(RestoreSensor, SensorEntity):
    """Base for a sensor whose value comes from integration-fired bus events.

    Subclasses set ``_events`` (bus event types to listen to) and implement
    ``_extract`` to pull the new value from an event (returning ``None`` to
    ignore it). The value is restored across restarts and retained between
    updates.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _events: tuple[str, ...] = ()
    # Optional status reply field (from ble.decode_notification, delivered via
    # signal_event) this sensor also syncs from — so it reflects the machine's
    # real value on any connection, not just a live-session knob-turn.
    _signal_field: str | None = None

    def __init__(self, entry) -> None:
        self._entry = entry

    @property
    def device_info(self):
        return _device_info(self._entry.entry_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_sensor_data()) is not None:
            if last.native_value is not None:
                self._attr_native_value = last.native_value

        @callback
        def _on_event(event) -> None:
            value = self._extract(event.event_type, event.data)
            if value is not None and value != self._attr_native_value:
                self._attr_native_value = value
                self.async_write_ha_state()

        for ev in self._events:
            self.async_on_remove(self.hass.bus.async_listen(ev, _on_event))

        if self._signal_field is not None:
            @callback
            def _on_signal(decoded: dict) -> None:
                value = decoded.get(self._signal_field)
                if value is not None and value != self._attr_native_value:
                    self._attr_native_value = value
                    self.async_write_ha_state()

            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass, signal_event(self._entry.entry_id), _on_signal,
                )
            )

    def _extract(self, event_type: str, data: dict) -> Any:
        raise NotImplementedError


class XBloomGrindSizeSensor(_XBloomReadingSensor):
    _attr_translation_key = "grind_size"
    _attr_unique_id = "xbloom_grind_size"
    _attr_icon = "mdi:dots-grid"
    _events = (EV_GRINDER_KNOB, EV_BREWER_SETTING)
    # Also synced from the status reply (grind_size_current) so it's correct on any
    # connection, not only when the grind knob is turned during a live session.
    _signal_field = "grind_size_current"

    def _extract(self, event_type: str, data: dict) -> Any:
        if event_type == EV_GRINDER_KNOB and data.get("parameter") == "size":
            return int(data["value"])
        if event_type == EV_BREWER_SETTING and data.get("setting") == "size":
            return int(data["value"])
        return None


# NOTE: The on-change-only knob sensors (grind_speed, pour_pattern,
# brew_temperature, brew_ratio) were removed — they are not in the machine's
# status reply, so as sensors they could only ever show a stale value. Their knob
# turns are still announced (voice) via the live-session blueprint, which is the
# correct medium for on-change data. See the module docstring.


class XBloomCurrentModuleSensor(SensorEntity):
    """Which machine module you are on — LIVE only, never stale.

    Reflects the module (home / grinder / scale / brewer / auto) while a Connect
    session is streaming, and goes ``unknown`` the moment the session ends —
    idle timeout, connection failure, or manual disconnect — because once we
    stop streaming we no longer know where the machine is. Deliberately NOT a
    RestoreSensor: a module remembered across a restart (or a disconnect) would
    be a lie. This is the honest gate a dashboard uses to reveal the section for
    the module you are actually on.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "current_module"
    _attr_unique_id = "xbloom_current_module"
    _attr_icon = "mdi:gesture-tap-button"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(spec.MODULES)

    # Any of these means the live session has ended → module is unknown again.
    _SESSION_END_EVENTS = (
        "xbloom_connect_failed",
        "xbloom_connect_auto_stopped",
        "xbloom_connect_stopped",
    )

    def __init__(self, entry) -> None:
        self._entry = entry
        self._attr_native_value = None

    @property
    def device_info(self):
        return _device_info(self._entry.entry_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        @callback
        def _on_module(event) -> None:
            module = event.data.get("module")
            new = module if module in self._attr_options else None
            if new is not None and new != self._attr_native_value:
                self._attr_native_value = new
                self.async_write_ha_state()

        @callback
        def _on_session_end(_event) -> None:
            if self._attr_native_value is not None:
                self._attr_native_value = None
                self.async_write_ha_state()

        self.async_on_remove(
            self.hass.bus.async_listen(EV_MODULE_ENTERED, _on_module)
        )
        for ev in self._SESSION_END_EVENTS:
            self.async_on_remove(self.hass.bus.async_listen(ev, _on_session_end))


class XBloomLastRecipeCardSensor(_XBloomReadingSensor):
    _attr_translation_key = "last_recipe_card"
    _attr_unique_id = "xbloom_last_recipe_card"
    _attr_icon = "mdi:card-text-outline"
    _events = (EV_RECIPE_CARD,)

    def _extract(self, event_type: str, data: dict) -> Any:
        pod = data.get("pod_id")
        return pod or None


class XBloomCurrentRecipeSensor(_XBloomReadingSensor):
    """Name of the recipe currently being brewed (with its pour count)."""

    _attr_translation_key = "current_recipe"
    _attr_unique_id = "xbloom_current_recipe"
    _attr_icon = "mdi:coffee-outline"
    _events = (EV_BREW_STARTED,)

    def __init__(self, entry) -> None:
        super().__init__(entry)
        self._attr_extra_state_attributes = {"total_pours": None}

    def _extract(self, event_type: str, data: dict) -> Any:
        self._attr_extra_state_attributes = {"total_pours": data.get("total_pours")}
        return data.get("recipe_name")


class XBloomCurrentPourSensor(SensorEntity):
    """Current pour number within the in-progress brew (1-based; 0 when idle).

    Live brew progress, not a standing value: starts at 0, advances on each
    RD_BLOOM (``CMD_BLOOM``) notification during the brew, and resets to 0 when
    the brew ends (``signal_brew_lifecycle`` "ended"). Back after a link drop it
    takes the pour Brew Stage works out from the water total
    (``signal_pour_caught_up``), marked ``caught_up`` until the next pour is
    heard, since the frames of pours started during the drop never arrive.
    Deliberately NOT a
    RestoreSensor — a pour number left over after the brew finished (or restored
    across a restart) would misreport a brew that is not running.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "current_pour"
    _attr_unique_id = "xbloom_current_pour"
    _attr_icon = "mdi:cup-water"

    def __init__(self, entry) -> None:
        self._entry = entry
        self._attr_native_value = 0
        self._total_pours: int | None = None
        # On a grinder, brewer or scale screen, a bloom frame is a standalone
        # pour's, not a recipe's: see module_screen_after.
        self._on_module_screen = False
        # The pour was worked out after a link drop, not heard starting: it
        # may be over by now, so nothing announces it.
        self._caught_up = False

    @property
    def device_info(self):
        return _device_info(self._entry.entry_id)

    @property
    def extra_state_attributes(self) -> dict:
        attrs: dict = {"total_pours": self._total_pours}
        if self._caught_up:
            attrs["caught_up"] = True
        return attrs

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        @callback
        def _on_started(event) -> None:
            self._total_pours = event.data.get("total_pours")
            self._attr_native_value = 0
            self._on_module_screen = False
            self._caught_up = False
            self.async_write_ha_state()

        @callback
        def _on_signal(decoded: dict) -> None:
            self._on_module_screen = module_screen_after(decoded, self._on_module_screen)
            if self._on_module_screen:
                return
            if decoded.get("cmd") == CMD_BLOOM and "pour_index" in decoded:
                self._attr_native_value = int(decoded["pour_index"]) + 1
                self._caught_up = False
                self.async_write_ha_state()
            elif decoded.get("cmd") in (CMD_RECIPE_BREW_START, CMD_ENJOY) or brew_over(decoded):
                # A brew beginning has poured nothing yet; one that is over —
                # ENJOY included, for a brew no Home Assistant brew follows —
                # leaves no pour standing.
                if decoded.get("cmd") == CMD_ENJOY or brew_over(decoded):
                    self._total_pours = None
                if self._attr_native_value != 0:
                    self._attr_native_value = 0
                    self._caught_up = False
                    self.async_write_ha_state()

        @callback
        def _on_lifecycle(phase: str) -> None:
            # Brew finished (completed or timed out) — clear the standing value.
            if phase == "ended":
                self._attr_native_value = 0
                self._total_pours = None
                self._caught_up = False
                self.async_write_ha_state()

        @callback
        def _on_caught_up(pour: int) -> None:
            if pour > self._attr_native_value:
                self._attr_native_value = pour
                self._caught_up = True
                self.async_write_ha_state()

        self.async_on_remove(
            self.hass.bus.async_listen(EV_BREW_STARTED, _on_started)
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_event(self._entry.entry_id), _on_signal
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                signal_brew_lifecycle(self._entry.entry_id),
                _on_lifecycle,
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_pour_caught_up(self._entry.entry_id), _on_caught_up
            )
        )


class XBloomBrewTimeSensor(SensorEntity):
    """How long the brew in progress has been pouring, in seconds; empty otherwise.

    It counts from where the recorded brew time starts — the first pour — and
    updates every second while the brew runs, so a dashboard shows minutes and
    seconds. A timestamp the frontend counts up would write nothing, but no
    built-in format shows it past the first minute as more than whole minutes;
    the cost here is one recorded state a second for the few minutes a brew
    pours. It clears when the brew ends, so it never shows a brew that is not
    running.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "brew_time"
    _attr_unique_id = "xbloom_brew_time"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_icon = "mdi:timer-outline"

    TICK = timedelta(seconds=1)
    # A brew started at the machine whose ENJOY goes unheard has no other end,
    # so the count gives up well past any real brew rather than tick forever.
    GIVE_UP = timedelta(minutes=15)

    def __init__(self, entry) -> None:
        self._entry = entry
        self._attr_native_value: int | None = None
        self._first_pour: datetime | None = None
        self._stop_ticking = None
        self._on_module_screen = False

    @property
    def device_info(self):
        return _device_info(self._entry.entry_id)

    @callback
    def _tick(self, _now=None) -> None:
        running = dt_util.utcnow() - self._first_pour
        if running > self.GIVE_UP:
            self._clear()
            return
        elapsed = int(running.total_seconds())
        if elapsed != self._attr_native_value:
            self._attr_native_value = elapsed
            self.async_write_ha_state()

    @callback
    def _start(self) -> None:
        self._first_pour = dt_util.utcnow()
        self._stop_ticking = async_track_time_interval(self.hass, self._tick, self.TICK)
        self._tick()

    @callback
    def _stop(self) -> None:
        if self._stop_ticking is not None:
            self._stop_ticking()
            self._stop_ticking = None

    @callback
    def _clear(self) -> None:
        self._stop()
        self._first_pour = None
        if self._attr_native_value is not None:
            self._attr_native_value = None
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        @callback
        def _on_started(_event) -> None:
            self._on_module_screen = False
            self._clear()

        @callback
        def _on_signal(decoded: dict) -> None:
            self._on_module_screen = module_screen_after(decoded, self._on_module_screen)
            if self._on_module_screen:
                return
            cmd = decoded.get("cmd")
            if cmd == CMD_BLOOM and self._first_pour is None:
                self._start()
            elif cmd in (CMD_ENJOY, CMD_RECIPE_BREW_START) or brew_over(decoded):
                # The machine's own end, or the next brew beginning: a brew
                # started at the machine runs no Home Assistant brew task, so
                # no "ended" follows it.
                self._clear()

        @callback
        def _on_lifecycle(phase: str) -> None:
            if phase == "ended":
                self._clear()

        self.async_on_remove(self._stop)
        self.async_on_remove(self.hass.bus.async_listen(EV_BREW_STARTED, _on_started))
        self.async_on_remove(
            async_dispatcher_connect(self.hass, signal_event(self._entry.entry_id), _on_signal)
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_brew_lifecycle(self._entry.entry_id), _on_lifecycle
            )
        )


class XBloomWaterPouredSensor(SensorEntity):
    """The water the brew in progress has poured, in ml; empty otherwise.

    Follows the machine's own report (RD_WATER_VOLUME), which it sends several
    times a second while pouring: every change is written, a repeat is not.
    It counts from the first pour, since the machine also reports 0 on connect,
    and clears when the brew ends, like Brew Time. A brew Home Assistant knows
    the recipe of carries that recipe's water beside it.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "water_poured"
    _attr_unique_id = "xbloom_water_poured"
    _attr_device_class = SensorDeviceClass.VOLUME
    _attr_native_unit_of_measurement = UnitOfVolume.MILLILITERS
    _attr_icon = "mdi:water"

    def __init__(self, entry) -> None:
        self._entry = entry
        self._attr_native_value: int | None = None
        self._counting = False
        self._recipe_water: int | None = None
        self._on_module_screen = False

    @property
    def device_info(self):
        return _device_info(self._entry.entry_id)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {} if self._recipe_water is None else {"recipe_water_ml": self._recipe_water}

    @callback
    def _set(self, value: int | None) -> None:
        if value != self._attr_native_value:
            self._attr_native_value = value
            self.async_write_ha_state()

    @callback
    def _end(self) -> None:
        self._counting = False
        changed = self._recipe_water is not None
        self._recipe_water = None
        if self._attr_native_value is not None:
            self._set(None)
        elif changed:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        @callback
        def _on_started(event) -> None:
            # The machine took a brew whose recipe is known here; its pours
            # are counted once the first one begins.
            self._on_module_screen = False
            self._counting = False
            water = event.data.get("recipe_water_ml")
            self._recipe_water = round(water) if isinstance(water, (int, float)) else None
            self._attr_native_value = None
            self.async_write_ha_state()

        @callback
        def _on_signal(decoded: dict) -> None:
            self._on_module_screen = module_screen_after(decoded, self._on_module_screen)
            if self._on_module_screen:
                return
            cmd = decoded.get("cmd")
            if cmd == CMD_BLOOM:
                self._counting = True
            elif cmd == NOTIFY_WATER_VOLUME and self._counting and "water_ml" in decoded:
                self._set(round(float(decoded["water_ml"])))
            elif cmd == CMD_RECIPE_BREW_START:
                # The next brew beginning: what it pours is counted afresh.
                self._counting = False
                self._set(None)
            elif cmd == CMD_ENJOY or brew_over(decoded):
                self._end()

        @callback
        def _on_lifecycle(phase: str) -> None:
            if phase == "ended":
                self._end()

        self.async_on_remove(self.hass.bus.async_listen(EV_BREW_STARTED, _on_started))
        self.async_on_remove(
            async_dispatcher_connect(self.hass, signal_event(self._entry.entry_id), _on_signal)
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_brew_lifecycle(self._entry.entry_id), _on_lifecycle
            )
        )


READING_SENSORS = [
    XBloomCurrentRecipeSensor,
    XBloomCurrentPourSensor,
    XBloomBrewTimeSensor,
    XBloomWaterPouredSensor,
    XBloomGrindSizeSensor,
    XBloomCurrentModuleSensor,
    XBloomLastRecipeCardSensor,
]
