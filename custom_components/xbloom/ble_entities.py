"""BLE-driven status entities — connect-on-demand variant.

Three entities, each a counterpart to its MQTT-mode sibling and using the
same `unique_id` so existing automations and blueprints (which key off
entity_id) keep working when an entry is switched from MQTT to Bluetooth:

  * `XBloomBrewStatusBleSensor`   → entity_id `sensor.xbloom_studio_brew_status`
  * `XBloomScaleWeightBleSensor`  → entity_id `sensor.xbloom_studio_scale_weight`
  * `XBloomBrewEventBleEntity`    → entity_id `event.xbloom_studio_brew_event`

Connect-on-demand model: there is **no long-lived BLE connection**. The
`xbloom.start_brew` service opens BLE only for the duration of a brew,
streams decoded notifications via `async_dispatcher_send`, and disconnects
when `RD_ENJOY` arrives (or on timeout). These entities subscribe to those
signals and update live during the brew, then return to "idle" between
brews. The iOS app has unrestricted BLE access whenever a brew isn't
in flight.

The dropped MQTT-mode entities (`binary_sensor.machine_connected`,
`binary_sensor.bridge_online`, `switch.bridge_toggle`) have no equivalent
in this model — there's no persistent connection to indicate the state of,
and no bridge process to toggle.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from homeassistant.components.event import EventEntity
from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfMass
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from xbloom import spec
from xbloom.ble import (
    NOTIFY_BREW_RESUMED,
    NOTIFY_MACHINE_INFO,
    NOTIFY_MACHINE_RESUMED,
    NOTIFY_WATER_VOLUME,
)

_LOGGER = logging.getLogger(__name__)


# Signal names. Per-entry so multiple machines (rare) don't cross-talk.
def signal_event(entry_id: str) -> str:
    """Decoded BLE notification: payload dict {cmd, ...optional fields}."""
    return f"xbloom_ble_event_{entry_id}"


def signal_brew_lifecycle(entry_id: str) -> str:
    """Brew started/ended: payload str ('started'|'ended')."""
    return f"xbloom_ble_brewlife_{entry_id}"


def signal_brew_reconnected(entry_id: str) -> str:
    """A brew's link came back after a drop and the brew is followed on: no payload."""
    return f"xbloom_brew_reconnected_{entry_id}"


def signal_pour_caught_up(entry_id: str) -> str:
    """Back after a link drop, the pour the water total says the brew is in: its number.

    Brew Stage works it out; Current Pour, which counts pour frames, takes it,
    since the frames of pours started during the drop never arrive.
    """
    return f"xbloom_pour_caught_up_{entry_id}"


def signal_water(entry_id: str) -> str:
    """The tank during a brew Home Assistant started.

    Payload `(event_type, attributes, state)`: a water event to fire, or None;
    its attributes; and the amounts while the switch has tripped, or None.
    `(None, {}, None)` when the brew ends.
    """
    return f"xbloom_water_{entry_id}"


async def send_live_frame(entry, frame: bytes, *, guarded: bool = True) -> bool:
    """Send any pre-built FFE1 frame over the HELD Connect session.

    Returns False (no-op) when no live session holds the link — callers use this
    for actions that only make sense while Connected (e.g. the module-enter
    navigation buttons). Fire-and-forget; the machine echoes but we don't gate.

    Refused while Machine control is off, unless `guarded` is False: the
    services' own commands are checked where they are registered, so pausing
    a brew still reaches the machine.
    """
    from .tool_common import require_machine_control

    listener = held_session(entry)
    if listener is None:
        return False
    if guarded:
        require_machine_control(entry)
    return await listener.send_live(frame)


def brew_skips_grinder(entry) -> bool:
    """Whether the brew starting is one Home Assistant sent without the grinder.

    The machine opens every recipe brew with the same frame (40502), grinding
    or not, so only the recipe can say. False when it is not known: a recipe
    from one of the machine's own slots.
    """
    return getattr(getattr(entry, "runtime_data", None), "brew_grinds", None) is False


def held_session(entry):
    """The Connect session holding the BLE link, or None.

    The machine takes one connection at a time, so while this holds it every
    command has to travel over it: opening a second link tears it down.
    """
    listener = getattr(getattr(entry, "runtime_data", None), "live_session_listener", None)
    if listener is None or not getattr(listener, "is_running", False):
        return None
    return listener


class FirstPourFromWater:
    """The first pour of a brew Home Assistant runs, told by the water.

    The machine counts the water it pours from the first pour on, so water
    poured before any pour frame is the first pour under way. That frame can
    be lost on a poor link, and then everything that follows the pours waited
    for the second. One per brew; every frame of it passes through `frames`.
    """

    def __init__(self) -> None:
        self._heard = False
        self._told = False

    def frames(self, decoded: dict) -> list[dict]:
        """The frames to pass on for this one."""
        cmd = decoded.get("cmd")
        if cmd == CMD_BLOOM:
            if decoded.get("pour_index") == 0 and self._told:
                # Already passed on from the water: a second would start the
                # first pour over and announce it again.
                return []
            self._heard = True
        elif cmd == NOTIFY_WATER_VOLUME and (decoded.get("water_ml") or 0) > 0 and not self._heard:
            self._heard = self._told = True
            return [{"cmd": CMD_BLOOM, "pour_index": 0}, decoded]
        return [decoded]


class SessionBrew:
    """A recipe brew carried by the held Connect session.

    Stands in for the brew's own link: sends the steps over the session,
    hears the brew's frames through the session (which already passes them on
    to the entities), and waits for ENJOY there. When the session ends
    mid-brew, nothing more can be heard, so the wait for ENJOY ends with it.
    """

    def __init__(
        self, hass, entry_id: str, session, observe, prepared: bool = False, running: bool = False,
    ) -> None:
        import asyncio

        self._prepared = prepared
        # Started by the machine's own button: nothing is left to send.
        self._running = running
        self._hass = hass
        self._entry_id = entry_id
        self._session = session
        self._observe = observe
        self._enjoy = asyncio.Event()
        self._unsub = None

    async def __aenter__(self):
        self._unsub = async_dispatcher_connect(
            self._hass, signal_event(self._entry_id), self._on_frame
        )
        # The session passes the brew's frames on through it while it runs.
        self._session.frame_filter = FirstPourFromWater().frames
        # The machine talks all through a brew, so a link gone silent is gone:
        # the session ends and the brew reconnects on a link of its own.
        from xbloom.ble import LINK_SILENT_S

        self._session.watch_for_silence(LINK_SILENT_S)
        return self

    async def __aexit__(self, *_exc) -> bool:
        self._session.frame_filter = None
        self._session.watch_for_silence(None)
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        return False

    async def _on_frame(self, decoded: dict) -> None:
        await self._observe(decoded)
        if decoded.get("cmd") == CMD_ENJOY:
            self._enjoy.set()

    async def brew(self, recipe: dict) -> None:
        # A recipe sent ahead with prepare_brew needs only execute.
        if self._running:
            return
        if self._prepared:
            await self._session.send_start()
        else:
            await self._session.send_brew(recipe)

    async def send_command(self, name: str, frame: bytes, **_kw) -> bool:
        return await self._session.send_confirmed(name, frame)

    @property
    def link_lost(self) -> bool:
        """The session ended under the brew: nothing more is heard over it."""
        return not getattr(self._session, "is_running", False)

    @property
    def let_go(self) -> bool:
        """The session was turned off on purpose: the brew lets the machine go."""
        return getattr(self._session, "stopped_on_purpose", False) is True

    async def wait_for_completion(self, timeout: float = 600.0) -> bool:
        """True once ENJOY arrives; False on timeout or when the session ends."""
        import asyncio

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if self._enjoy.is_set():
                return True
            if not getattr(self._session, "is_running", False):
                return False
            try:
                await asyncio.wait_for(self._enjoy.wait(), timeout=1.0)
            except TimeoutError:
                continue
        return self._enjoy.is_set()


async def send_brewer_temp_live(entry, temp_c_wire: float) -> bool:
    """Set the brewer temperature over the HELD Connect session — the app's
    live temp-slider command (cmd 4510, temp-ONLY, plain int ×10). ``temp_c_wire``
    is the WIRE °C (RT=20/BP=98/literal — convert a display value with
    spec.brew_temp_display_to_wire first). No-op when not Connected.
    """
    from xbloom.ble import packet_brewer_temp
    return await send_live_frame(entry, packet_brewer_temp(float(temp_c_wire)))


async def send_brewer_pattern_live(entry, pattern_byte: int) -> bool:
    """Set the brewer pour pattern over the HELD Connect session — the app's
    live pattern command (cmd 8016, pattern-ONLY). No-op when not Connected."""
    from xbloom.ble import packet_brewer_pattern
    return await send_live_frame(entry, packet_brewer_pattern(int(pattern_byte)))


# Notification command codes we care about for entity decoding
CMD_MACHINE_ACTIVITY = 8023
CMD_WEIGHT_2         = 20501
CMD_WEIGHT_ALT       = 10507
# RD_BREWER_COFFEE_START: a recipe brew starting, the same frame with the
# grinder or without. It comes with the grind only when the brew grinds, so it
# is no sign that the grinder runs (brew_skips_grinder).
CMD_RECIPE_BREW_START = 40502
CMD_BREWER_START     = 40506
CMD_GRINDER_STOP     = 40507
CMD_BLOOM            = 40510
CMD_BREW_END         = 40511
CMD_ENJOY            = 40512
CMD_BYPASS           = 40520  # RD_BYPASS — bypass/dilution pour

# The machine's fault vocabulary (cmd -> status, event type) lives in
# spec.FAULTS, the portable single source of truth.

# Water is the one fault the machine also reports as a reading, `water_enough`:
# in the MachineInfo status reply (40521, once per connection) and in the
# water switch frame (40522, on connect and on each change). Both describe one condition, so
# that reading is what re-arms the fault event; resolved out of spec rather
# than restated beside it.
WATER_STATUS = "no_water"
MACHINE_OK = spec.MACHINE_OK

# Faults that end the brew rather than interrupt it. Only what has been seen on
# a real brew belongs here, because treating a passing condition as fatal would
# cancel coffee that was going to be made:
#   no_beans  — observed: the machine stopped its grinder 0.1 s later and did
#               nothing further.
#   no_water  — deliberately absent: the 09-10 and 09-13 brews both reported it
#               mid-pour and finished normally.
# Nothing is known about the other two, so they are left alone.
BREW_STOPPING_FAULTS = {"no_beans"}
FAULT_EVENTS = {event for (_status, event) in spec.FAULTS.values()}
WATER_FAULT_EVENT = next(
    event for (status, event) in spec.FAULTS.values() if status == WATER_STATUS
)

# Machine activity values (cmd 8023 payload as LE uint32)
# These reflect the machine's overall state, NOT individual steps.
# The machine has TWO home/idle screens — one per mode — and the firmware
# treats them as equivalent "at rest" states (fw_decompiled.c line 2849:
# `+0x198 == 1 || +0x198 == 0x41`):
#   1  = Pro-mode home        65 (0x41) = Auto/Easy-mode home (recipes A/B/C)
# Neither can fire mid-brew (brewing is 34, homing 8, done 36), so seeing either
# while brew_status is in-progress means the brew ended.
# 34 = brewing active (fires at recipe start, even while grinder runs)
# 36 = brew done / cooldown
# (16 = grinding complete — reported but not acted on; brew_status uses the
#  brew start (40502) and the first pour (40510) instead.)
ACTIVITY_HOME_STATES = (1, 65)   # Pro home, Auto/Easy home
ACTIVITY_MODULE_SCREENS = (2, 3, 4, 5)   # grinder, brewer, scale (4/5)


def water_source_entity(hass) -> str | None:
    """The Water Source select's entity id."""
    return er.async_get(hass).async_get_entity_id("select", DOMAIN, "xbloom_water_source_select")


def on_tap(hass) -> bool:
    """Whether the machine draws from the tap.

    Read from the Water Source select, which follows both what Home Assistant
    sets and what the machine reports: setting the tap brings no report from
    the machine. On the tap, the tank's low-water switch keeps reporting the
    tank — empty or removed — and means nothing.
    """
    entity_id = water_source_entity(hass)
    state = hass.states.get(entity_id) if entity_id else None
    return state is not None and state.state == "tap"


def module_screen_after(decoded: dict, on_module_screen: bool) -> bool:
    """Whether the machine is on its grinder, brewer or scale screen after
    this frame.

    A standalone grind or pour sends frames a recipe brew sends too — a grind
    the "brewer started" frame, a pour its bloom and ENJOY — so anything
    tracking a brew must set them aside while the machine is on a module
    screen. Only the home screen ends that: a pour shows the same "pouring"
    activity (35) as a recipe brew, so no other activity can.
    """
    if decoded.get("cmd") == CMD_MACHINE_ACTIVITY:
        activity = decoded.get("activity")
        if activity in ACTIVITY_MODULE_SCREENS:
            return True
        if activity in ACTIVITY_HOME_STATES:
            return False
    return on_module_screen
ACTIVITY_BREWING    = 34
ACTIVITY_BREW_DONE  = 36
# The recipe screen: a recipe sent and waiting for its start, or a recipe brew
# paused. Seen before every start with the machine's button, and after every
# pause made at the machine.
ACTIVITY_RECIPE_READY = 31
# The water-shortage screen: a recipe brew that ran the tank dry mid-pour
# waits here, after 40515, until it is refilled (then 31) and the knob pressed.
# Seen live 2026-11-13 on V12.0D.500.
ACTIVITY_WATER_SHORTAGE = 12
# The low-water switch has no debounce, so water sloshing while pouring can
# flick it back to "water" for a moment. The firmware itself counts a refill
# only after the switch has read "water" for over 20 of its 100 ms polls.
WATER_REFILL_HOLD_S = 2.0


def _device_info(entry_id: str) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, "xbloom_studio")},
        name="xBloom Studio",
        manufacturer="xBloom",
        model="Studio",
    )


# --------------------------------------------------------------------- #
# sensor.xbloom_studio_brew_status                                      #
# --------------------------------------------------------------------- #
# How long Brew Status says "done" before it goes back to "idle".
DONE_HOLD_S = 30 * 60


class XBloomBrewStatusBleSensor(RestoreSensor, SensorEntity):
    """Live brew state — updates during the brew, returns to idle after.

    Same unique_id as the MQTT-mode sensor so blueprints/automations keyed
    on `sensor.xbloom_studio_brew_status` keep working.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "brew_status"
    _attr_unique_id = "xbloom_brew_status"  # matches MQTT-mode unique_id
    _attr_icon = "mdi:coffee"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(spec.BREW_STATES)
    _attr_should_poll = False

    def __init__(self, entry) -> None:
        self._entry = entry
        self._attr_native_value = "idle"
        self._unsub_idle: Any = None
        # The machine is on its grinder, brewer or scale screen. The frames a
        # standalone grind or pour sends overlap a recipe brew's — a grind
        # sends the "brewer started" frame, a pour ends in ENJOY — so while it
        # is there they describe the module, not a brew. Only the home screen
        # (or a brew Home Assistant starts) ends it: a pour shows the same
        # "pouring" activity (35) as a recipe brew does.
        self._on_module_screen = False

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry.entry_id)

    def _brew_opening(self) -> str:
        """The state a brew opens in: grinding, or brewing when it skips the
        grinder — a "grinding" there would end a second later in a pour, and
        read as grinding done."""
        return "brewing" if brew_skips_grinder(self._entry) else "grinding"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_sensor_data()) is not None:
            value = last.native_value
            # A restored "grinding"/"brewing" is stale: on reload/restart there
            # is no brew in progress that HA is tracking, so resurrecting a
            # transient in-progress state wedges the UI (the dashboard hides
            # Start while brewing). Normalize any in-progress or out-of-options
            # value (e.g. MQTT-mode "offline") to "idle", and a "done" too: it
            # says a coffee has just been made, which after a restart it has
            # not (DONE_HOLD_S).
            if value not in self._attr_options or value in ("grinding", "brewing", "done"):
                value = "idle"
            self._attr_native_value = value

        @callback
        def _on_event(decoded: dict) -> None:
            cmd = decoded.get("cmd")
            new_state: str | None = None
            self._on_module_screen = module_screen_after(decoded, self._on_module_screen)
            if self._on_module_screen:
                # No recipe brew runs on a module screen, so an in-progress
                # state here is stale.
                if self._attr_native_value in ("grinding", "brewing"):
                    self._attr_native_value = "idle"
                    self.async_write_ha_state()
                return
            if cmd == CMD_MACHINE_ACTIVITY:
                act = decoded.get("activity")
                # Activity codes reflect the machine's *overall* state, not
                # individual steps.  ACTIVITY_BREWING (34) fires the moment
                # the recipe starts — even while the grinder is still running
                # — so trusting it would immediately overwrite "grinding"
                # (activity 16 means "grinding complete", not "grinding").
                # We only use activity codes when the sensor is idle (to
                # catch the initial transition) or for brew-done.
                if act == ACTIVITY_BREW_DONE:
                    new_state = "done"
                elif act in ACTIVITY_HOME_STATES and self._attr_native_value in (
                    "grinding", "brewing"
                ):
                    # Reconciliation: the machine returned to a home/idle screen
                    # (Pro home 1 or Auto/Easy home 65), so any in-progress
                    # brew_status is stale — the brew was stopped on the
                    # machine/app, finished without HA seeing RD_ENJOY while the
                    # brew task lingers, or was left stale and this is the first
                    # report of a fresh connect (idle machines emit their home
                    # activity on connect). A home state can't fire mid-brew, so
                    # this clears the phantom "brewing"/"grinding" that greys out
                    # the Start button. "done" is left intact (cleared next brew).
                    new_state = "idle"
                elif act == ACTIVITY_BREWING and self._attr_native_value == "idle":
                    # Fallback: if we missed CMD_RECIPE_BREW_START, at least
                    # show something is happening.
                    new_state = self._brew_opening()
            elif cmd == CMD_RECIPE_BREW_START:
                new_state = self._brew_opening()
            elif (fault := spec.FAULTS.get(cmd)) and fault[0] in BREW_STOPPING_FAULTS:
                # The machine has given up on this brew, so none is in
                # progress any more.
                if self._attr_native_value in ("grinding", "brewing"):
                    new_state = "idle"
            elif cmd == CMD_BLOOM:
                # The pouring starts with the first pour, and only that says
                # so. The grinder stopping is not it: a pause stops the grinder
                # too, and the grinder screen sends the same frames. Nor is the
                # "brewer started" frame, which comes with the grind as the
                # water heats.
                new_state = "brewing"
            elif cmd == CMD_ENJOY:
                new_state = "done"

            if new_state is not None and new_state != self._attr_native_value:
                self._attr_native_value = new_state
                self.async_write_ha_state()

        @callback
        def _on_lifecycle(phase: str) -> None:
            if phase == "started":
                # A brew Home Assistant starts is a recipe brew wherever the
                # machine was last seen — it closes any Connect session first.
                self._on_module_screen = False
            if phase == "started" and self._attr_native_value != "idle":
                # Reset to idle at the start of a new brew so subscribers see
                # the transition — covers a prior "done" as well as a stale
                # in-progress value left behind by an aborted brew.
                self._attr_native_value = "idle"
                self.async_write_ha_state()
            elif phase == "ended" and self._attr_native_value in ("grinding", "brewing"):
                # The brew task ended (completed, cancelled or errored) without
                # a terminal event reaching us — clear the stuck in-progress
                # state so the dashboard's Start button comes back.
                self._attr_native_value = "idle"
                self.async_write_ha_state()

        @callback
        def _on_completed(event) -> None:
            # The brew-completion contract is the arbiter of "the coffee is
            # ready", because CMD_ENJOY — the only thing this sensor used to
            # accept — can fail to be heard. A `presumed` completion means
            # BREW_END came and ENJOY was not heard; the coffee still got
            # made, so the sensor must say `done` rather than leave the
            # home-activity reconciliation's `idle` standing.
            if event.data.get("outcome") in ("confirmed", "presumed"):
                self._attr_native_value = "done"
                self.async_write_ha_state()

        eid = self._entry.entry_id
        self.async_on_remove(
            async_dispatcher_connect(self.hass, signal_event(eid), _on_event)
        )
        self.async_on_remove(
            async_dispatcher_connect(self.hass, signal_brew_lifecycle(eid), _on_lifecycle)
        )
        self.async_on_remove(
            self.hass.bus.async_listen("xbloom_brew_completed", _on_completed)
        )
        self.async_on_remove(self._cancel_idle)

    @callback
    def async_write_ha_state(self) -> None:
        # "done" says the coffee has just been made: after DONE_HOLD_S it is
        # not news, and the sensor goes back to "idle". Anything newer cancels
        # the wait.
        self._cancel_idle()
        if self._attr_native_value == "done" and self.hass is not None:
            self._unsub_idle = async_call_later(self.hass, DONE_HOLD_S, self._back_to_idle)
        super().async_write_ha_state()

    @callback
    def _back_to_idle(self, _now=None) -> None:
        self._unsub_idle = None
        if self._attr_native_value == "done":
            self._attr_native_value = "idle"
            self.async_write_ha_state()

    @callback
    def _cancel_idle(self) -> None:
        if self._unsub_idle is not None:
            self._unsub_idle()
            self._unsub_idle = None


# --------------------------------------------------------------------- #
# sensor.xbloom_studio_machine_status                                   #
# --------------------------------------------------------------------- #
class XBloomMachineStatusBleSensor(RestoreSensor, SensorEntity):
    """Latest machine fault/condition — mirrors what the machine shows on its
    screen, so its state can be queried or announced without reading it there.

    Driven by the discrete fault notifications (RD_Error*) in spec.FAULTS. Stays
    at the reported fault until a new brew starts, which clears it back to "ok".
    """

    _attr_has_entity_name = True
    _attr_translation_key = "machine_status"
    _attr_unique_id = "xbloom_machine_status"
    _attr_icon = "mdi:coffee-maker"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(spec.MACHINE_STATUSES)
    _attr_should_poll = False

    def __init__(self, entry) -> None:
        self._entry = entry
        self._attr_native_value = "ok"
        self._attr_extra_state_attributes: dict[str, Any] = {}
        # Cancels the pending "water is back", while a water reading holds.
        self._water_back: Callable[[], None] | None = None
        # The switch's last reading, kept on the tap too: the machine reports
        # it only when it moves, and nothing when the source changes.
        self._tank_low = False
        # Whether the next switch reading is a new observation even when it
        # repeats the last one: the first of a connection always is.
        self._awaiting_water_reading = True

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry.entry_id)

    def _record_water_reading(self, attrs: dict, *, low: bool, cmd) -> None:
        """Stamp the switch reading in `attrs`, which outlive the status.

        The status drops a water fault once the link is released, so `ok`
        alone cannot say whether water was read or nobody is looking. These
        keep the last observation and when and where it was made; a repeat of
        it within one connection is not a new observation.
        """
        same = attrs.get("water_low") == low and attrs.get("water_read_from") == cmd
        if same and not self._awaiting_water_reading:
            return
        self._awaiting_water_reading = False
        attrs["water_low"] = low
        attrs["water_read_at"] = dt_util.utcnow().isoformat()
        attrs["water_read_from"] = cmd

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_sensor_data()) is not None:
            value = last.native_value
            # A restored water reading is stale by definition: nothing is
            # connected at boot, so nobody is reading the level. Restoring it
            # is how a tank refilled hours ago still showed empty after a
            # restart. The rest are reported once and nothing re-reports them,
            # so they survive — `no_beans` is what says to fill the hopper.
            if value == WATER_STATUS:
                value = MACHINE_OK
            self._attr_native_value = (
                value if value in self._attr_options else "ok"
            )

        @callback
        def _on_event(decoded: dict) -> None:
            # Water switch: the MachineInfo status reply (40521, once per connection,
            # with extras) and the switch frame (40522, on connect and on each
            # change).
            if "water_enough" in decoded:
                self._tank_low = decoded["water_enough"] == 0
                attrs = dict(self._attr_extra_state_attributes or {})
                if "system_status" in decoded:
                    attrs["system_status"] = decoded["system_status"]
                if "voltage" in decoded:
                    attrs["voltage"] = decoded["voltage"]
                if decoded["water_enough"] in (0, 1):
                    self._record_water_reading(
                        attrs, low=self._tank_low, cmd=decoded.get("cmd"))
                self._attr_extra_state_attributes = attrs
                if on_tap(self.hass):
                    # The tank is not in use: its switch says nothing about water.
                    _cancel_water_back()
                    if self._attr_native_value == WATER_STATUS:
                        self._attr_native_value = MACHINE_OK
                    self.async_write_ha_state()
                    return
                # Self-clearing water status: only toggles ok <-> no_water so it
                # never clobbers a distinct active fault (e.g. no_beans).
                if decoded["water_enough"] == 0:
                    _cancel_water_back()
                    if self._attr_native_value == "ok":
                        self._attr_native_value = WATER_STATUS
                elif (decoded["water_enough"] == 1 and self._attr_native_value == WATER_STATUS
                      and self._water_back is None):
                    # Water is back only once it has held: see WATER_REFILL_HOLD_S.
                    self._water_back = async_call_later(
                        self.hass, WATER_REFILL_HOLD_S, _water_is_back)
                self.async_write_ha_state()
                return

            # Discrete fault notifications (RD_Error*).
            fault = spec.FAULTS.get(decoded.get("cmd"))
            if fault is None:
                return
            status = fault[0]
            if status != self._attr_native_value:
                self._attr_native_value = status
                self.async_write_ha_state()

        @callback
        def _cancel_water_back() -> None:
            if self._water_back is not None:
                self._water_back()
                self._water_back = None

        @callback
        def _water_is_back(_now) -> None:
            self._water_back = None
            if self._attr_native_value == WATER_STATUS:
                self._attr_native_value = MACHINE_OK
                self.async_write_ha_state()

        self.async_on_remove(_cancel_water_back)

        @callback
        def _on_source(_event) -> None:
            # The machine sends no report when its source changes: choosing
            # the tap ends a low-water reading, and going back to the tank
            # applies the switch's last one.
            if on_tap(self.hass):
                if self._attr_native_value == WATER_STATUS:
                    _cancel_water_back()
                    self._attr_native_value = MACHINE_OK
                    self.async_write_ha_state()
            elif self._tank_low and self._attr_native_value == MACHINE_OK:
                self._attr_native_value = WATER_STATUS
                self.async_write_ha_state()

        if (source := water_source_entity(self.hass)) is not None:
            self.async_on_remove(
                async_track_state_change_event(self.hass, [source], _on_source))

        @callback
        def _release_water_reading() -> None:
            # Low water reaches Home Assistant only while it holds the link: in
            # the status reply and the switch frame (40522) when it connects,
            # then from the switch frame when the switch changes. Once the link is released,
            # holding the last one asserts a condition nobody can still see —
            # for hours after a brew ended. Dropping it claims no
            # more than that we stopped looking: an empty tank says so again in
            # the next connection's status reply, and at the next brew.
            self._tank_low = False
            if self._attr_native_value == WATER_STATUS:
                self._attr_native_value = MACHINE_OK
                self.async_write_ha_state()

        @callback
        def _on_link_lost(_event=None) -> None:
            # The next connection's first reading is a new observation.
            self._awaiting_water_reading = True

        @callback
        def _on_lifecycle(phase: str) -> None:
            # A new brew clears any prior fault.
            if phase == "started" and self._attr_native_value != "ok":
                self._attr_native_value = "ok"
                self.async_write_ha_state()
            elif phase == "ended":
                _on_link_lost()
                _release_water_reading()

        @callback
        def _on_connect_stopped(_event) -> None:
            # The Connect switch let the link go; the readings stop with it.
            _on_link_lost()
            _release_water_reading()

        eid = self._entry.entry_id
        self.async_on_remove(
            self.hass.bus.async_listen("xbloom_connect_stopped", _on_connect_stopped)
        )
        for event_type in ("xbloom_connect_auto_stopped", "xbloom_connect_failed"):
            self.async_on_remove(self.hass.bus.async_listen(event_type, _on_link_lost))
        self.async_on_remove(
            async_dispatcher_connect(self.hass, signal_event(eid), _on_event)
        )
        self.async_on_remove(
            async_dispatcher_connect(self.hass, signal_brew_lifecycle(eid), _on_lifecycle)
        )

        @callback
        def _on_water(update: tuple) -> None:
            # The amounts while a brew's switch has tripped; gone with the brew.
            _event_type, _attrs, state = update
            attrs = {k: v for k, v in (self._attr_extra_state_attributes or {}).items()
                     if k not in WATER_ATTRIBUTES}
            if state is not None:
                attrs["water_left_ml"] = state["water_left_ml"]
                attrs["water_needed_ml"] = state["water_needed_ml"]
                attrs["water_enough_to_finish"] = state["enough_to_finish"]
            if attrs != (self._attr_extra_state_attributes or {}):
                self._attr_extra_state_attributes = attrs
                self.async_write_ha_state()

        self.async_on_remove(
            async_dispatcher_connect(self.hass, signal_water(eid), _on_water)
        )


# Machine Status attributes that describe the tank during a brew.
WATER_ATTRIBUTES = ("water_left_ml", "water_needed_ml", "water_enough_to_finish")


# --------------------------------------------------------------------- #
# sensor.xbloom_studio_scale_weight                                     #
# --------------------------------------------------------------------- #
class XBloomScaleWeightBleSensor(RestoreSensor, SensorEntity):
    """Scale weight in grams — updates while connected, retains last value."""

    _attr_has_entity_name = True
    _attr_translation_key = "scale_weight"
    _attr_unique_id = "xbloom_scale_weight"  # matches MQTT-mode unique_id
    _attr_icon = "mdi:scale"
    _attr_device_class = SensorDeviceClass.WEIGHT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfMass.GRAMS
    _attr_suggested_display_precision = 1
    _attr_should_poll = False

    def __init__(self, entry) -> None:
        self._entry = entry
        self._attr_native_value: float | None = None

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry.entry_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_sensor_data()) is not None:
            try:
                self._attr_native_value = float(last.native_value) if last.native_value is not None else None
            except (TypeError, ValueError):
                self._attr_native_value = None

        @callback
        def _on_event(decoded: dict) -> None:
            if decoded.get("cmd") in (CMD_WEIGHT_2, CMD_WEIGHT_ALT) and "weight_g" in decoded:
                self._attr_native_value = decoded["weight_g"]
                self.async_write_ha_state()

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_event(self._entry.entry_id), _on_event
            )
        )


# --------------------------------------------------------------------- #
# sensor.xbloom_studio_status_updated                                   #
# --------------------------------------------------------------------- #
class XBloomLastUpdatedSensor(RestoreSensor, SensorEntity):
    """Timestamp of the last status reply — the freshness signal.

    Stamps ``now`` whenever a connection delivers the RD_MachineInfo status
    reply, which the machine sends once per handshake (a brew, a Connect
    session, a command's piggyback, or an explicit
    ``xbloom.refresh_status``). A dashboard shows it as
    "updated N minutes ago" so a reading's age is always visible — the honest
    alternative to a value that silently goes stale.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "last_updated"
    _attr_unique_id = "xbloom_last_updated"
    _attr_icon = "mdi:clock-check-outline"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_should_poll = False

    def __init__(self, entry) -> None:
        self._entry = entry
        self._attr_native_value = None

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry.entry_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_sensor_data()) is not None:
            if last.native_value is not None:
                self._attr_native_value = last.native_value

        @callback
        def _on_event(decoded: dict) -> None:
            # The RD_MachineInfo status reply carries the whole machine status;
            # the low-water report carries the same switch but nothing else.
            if decoded.get("cmd") == NOTIFY_MACHINE_INFO:
                self._attr_native_value = dt_util.utcnow()
                self.async_write_ha_state()

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_event(self._entry.entry_id), _on_event,
            )
        )


# --------------------------------------------------------------------- #
# event.xbloom_studio_brew_event                                        #
# --------------------------------------------------------------------- #
class XBloomBrewEventBleEntity(EventEntity):
    """Brew lifecycle event entity.

    Fires the same `brew_started` and `brew_done` event types as the
    MQTT-mode entity (so the `brew_complete_with_recipe` blueprint keeps
    working), plus the granular per-stage events for richer automations.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "brew_event"
    _attr_unique_id = "xbloom_brew_event"  # matches MQTT-mode unique_id
    _attr_icon = "mdi:coffee-maker"
    _attr_event_types = [
        # Same names as MQTT mode — for blueprint compatibility:
        "brew_started",
        "brew_done",
        # Granular extras only available in BLE mode:
        "grinder_started",
        "brewer_started",
        "grinder_stopped",
        "pour_started",
        "bypass_started",
        "brew_ended",
        # Fault notifications (machine → phone), derived from spec.FAULTS:
        *[event_type for (_status, event_type) in spec.FAULTS.values()],
        # The tank during a brew Home Assistant started: see signal_water.
        "water_low",
        "water_paused",
        "water_refilled",
    ]
    _attr_should_poll = False

    # cmd → granular event name
    _CMD_TO_GRANULAR = {
        # A published event type, kept for the automations built on it,
        # although the frame starts a brew without the grinder too.
        CMD_RECIPE_BREW_START: "grinder_started",
        CMD_BREWER_START:  "brewer_started",
        CMD_GRINDER_STOP:  "grinder_stopped",
        CMD_BLOOM:         "pour_started",
        CMD_BYPASS:        "bypass_started",
        CMD_BREW_END:      "brew_ended",
        **{cmd: event_type for cmd, (_status, event_type) in spec.FAULTS.items()},
    }

    def __init__(self, entry) -> None:
        self._entry = entry
        self._brew_started_fired = False
        self._brew_done_fired = False
        self._last_recipe_name: str | None = None
        # When this brew's first pour began, so `brew_done` can say how long it
        # took — counted the way the recorded brew time is, first pour to end.
        self._first_pour_at = None
        # On a grinder, brewer or scale screen: see module_screen_after.
        self._on_module_screen = False
        # A brew Home Assistant started is under way, so its tank is reported
        # as water events rather than the bare low-water fault.
        self._followed = False
        # A brew Home Assistant did not start is waiting for water.
        self._water_paused = False
        # On the recipe screen, where the button starts a prepared recipe.
        self._on_recipe_screen = False
        # Faults currently asserted. The machine reports a fault for as long as
        # it holds, the way a low-fuel light stays lit, so the frames after the
        # first carry no news — relaying each one made one dry tank announce
        # itself three times over one dry tank. Every other frame is real and
        # is never suppressed.
        self._active_faults: set[str] = set()

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info(self._entry.entry_id)

    async def async_added_to_hass(self) -> None:
        @callback
        def _on_event(decoded: dict) -> None:
            cmd = decoded.get("cmd")

            # Water again: the condition is over, so the next dry tank is news.
            if decoded.get("water_enough") == 1:
                self._active_faults.discard(WATER_FAULT_EVENT)

            # Fire granular event if applicable
            granular = self._CMD_TO_GRANULAR.get(cmd)
            # The low-water report is sent for water coming back too, and a
            # brew Home Assistant started reports the tank as water events.
            # A low report on the recipe screen is the machine refusing the
            # button for water: that is announced as a failed start.
            if granular == WATER_FAULT_EVENT and (
                decoded.get("water_enough") == 1 or self._followed or self._on_recipe_screen
                or on_tap(self.hass)
            ):
                granular = None
            if granular:
                if granular in FAULT_EVENTS:
                    if granular in self._active_faults:
                        return
                    self._active_faults.add(granular)
                attrs: dict[str, Any] = {}
                if "pour_index" in decoded:
                    attrs["pour_index"] = decoded["pour_index"]
                self._trigger_event(granular, attrs)
                self.async_write_ha_state()

            # The brew-level events below speak for a brew; a standalone
            # grind or pour is not one, and its "brewer started", bloom and
            # ENJOY would otherwise announce plain water as a finished recipe.
            self._on_module_screen = module_screen_after(decoded, self._on_module_screen)
            if self._on_module_screen:
                return

            # A new brew is beginning. Reset the done-latch here, from the
            # machine's own frames, rather than only on the HA brew task's
            # lifecycle signal — a brew started at the machine runs no such
            # task, so a lifecycle-only reset would let it announce once and
            # then stay silent for every brew after it.
            # The water pause of a brew Home Assistant did not start: it runs
            # no water tracker, so the pause is announced here, without the
            # amounts only a tracker knows.
            # Only once pouring has begun: before that the water screen is a
            # start the machine refused, announced as a failed start.
            on_recipe_screen = self._on_recipe_screen
            if cmd == CMD_MACHINE_ACTIVITY:
                self._on_recipe_screen = decoded.get("activity") == ACTIVITY_RECIPE_READY
            if cmd == CMD_MACHINE_ACTIVITY and decoded.get("activity") == ACTIVITY_WATER_SHORTAGE:
                if (not self._followed and not self._water_paused
                        and self._first_pour_at is not None and not on_recipe_screen):
                    self._water_paused = True
                    self._trigger_event("water_paused", {})
                    self.async_write_ha_state()
            elif cmd in (NOTIFY_MACHINE_RESUMED, NOTIFY_BREW_RESUMED):
                self._water_paused = False

            if cmd in (CMD_RECIPE_BREW_START, CMD_BREWER_START):
                self._water_paused = False
                self._brew_done_fired = False
                self._first_pour_at = None
                self._active_faults.clear()

            if cmd == CMD_BLOOM and self._first_pour_at is None:
                self._first_pour_at = dt_util.utcnow()

            # Aggregate `brew_started` — first pour after the brew started
            if cmd == CMD_BLOOM and not self._brew_started_fired:
                self._brew_started_fired = True
                self._brew_done_fired = False
                self._trigger_event(
                    "brew_started",
                    {"recipe_name": self._last_recipe_name or ""},
                )
                self.async_write_ha_state()

            # Aggregate `brew_done` — RD_ENJOY, or the done screen when ENJOY
            # goes unheard: whatever turns Brew Status `done` finishes the brew
            # here too, so announcements have one source for every finish. A
            # brew Home Assistant started finishes from its completion
            # instead, a moment later, which also knows the tank.
            finished = cmd == CMD_ENJOY or (
                cmd == CMD_MACHINE_ACTIVITY and decoded.get("activity") == ACTIVITY_BREW_DONE)
            if finished and not self._brew_done_fired and not self._followed:
                self._brew_done_fired = True
                duration_s = None
                if self._first_pour_at is not None:
                    duration_s = round(
                        (dt_util.utcnow() - self._first_pour_at).total_seconds(), 1
                    )
                self._trigger_event(
                    "brew_done",
                    {"recipe_name": self._last_recipe_name or "",
                     "duration_s": duration_s},
                )
                self._first_pour_at = None
                self._last_recipe_name = None
                self._brew_started_fired = False
                self.async_write_ha_state()

        @callback
        def _on_completed(event) -> None:
            # The completion contract decides that a brew finished even when
            # RD_ENJOY never came. Firing `brew_done` here rather
            # than rewriting the announcement blueprint keeps a brew started
            # *at the machine* working too — that path runs no HA brew task, so
            # it never emits `xbloom_brew_completed` and still relies on ENJOY.
            #
            # The latch is what stops a `confirmed` completion from announcing
            # the same coffee a second time, ENJOY having already fired it.
            if event.data.get("outcome") not in ("confirmed", "presumed"):
                return
            if self._brew_done_fired:
                return
            self._brew_done_fired = True
            self._trigger_event(
                "brew_done",
                {"recipe_name": event.data.get("recipe_name")
                 or self._last_recipe_name or "",
                 "duration_s": event.data.get("duration_s"),
                 # The tank, when its switch read low at the end.
                 **{k: event.data[k] for k in ("tank_low", "water_left_ml")
                    if k in event.data},
                 # What to notice in the cup, said with its being ready, and
                 # the caller told of its end itself, if any.
                 **({"focus": text} if (text := (event.data.get("focus") or {}).get("text"))
                    else {}),
                 **({"notify_target": event.data["notify_target"]}
                    if event.data.get("notify_target") else {})},
            )
            self._first_pour_at = None
            self._last_recipe_name = None
            self._brew_started_fired = False
            self.async_write_ha_state()

        @callback
        def _release_water_latch(*_args) -> None:
            # Water is only asserted while the link carries the readings. When
            # that stops, the next report is news again — and the status sensor
            # drops its own reading at the same moment, so the two agree.
            self._active_faults.discard(WATER_FAULT_EVENT)

        self.async_on_remove(
            self.hass.bus.async_listen("xbloom_connect_stopped", _release_water_latch)
        )

        @callback
        def _on_lifecycle(phase: str) -> None:
            self._followed = phase == "started"
            if phase == "ended":
                _release_water_latch()
            # Reset both latches at the start of each brew
            if phase == "started":
                self._brew_started_fired = False
                self._brew_done_fired = False
                self._first_pour_at = None
                # A brew Home Assistant starts is a recipe brew wherever the
                # machine was last seen.
                self._on_module_screen = False

        @callback
        def _on_brew_started_bus(event) -> None:
            # The xbloom.start_brew service fires this on the HA bus with the
            # selected recipe name, before any BLE traffic. Cache it so we
            # can attach it to brew_started / brew_done events.
            self._last_recipe_name = event.data.get("recipe_name", "")

        eid = self._entry.entry_id
        self.async_on_remove(
            async_dispatcher_connect(self.hass, signal_event(eid), _on_event)
        )
        self.async_on_remove(
            async_dispatcher_connect(self.hass, signal_brew_lifecycle(eid), _on_lifecycle)
        )

        @callback
        def _on_water(update: tuple) -> None:
            event_type, attrs, _state = update
            if event_type:
                self._trigger_event(event_type, dict(attrs))
                self.async_write_ha_state()

        self.async_on_remove(
            async_dispatcher_connect(self.hass, signal_water(eid), _on_water)
        )
        self.async_on_remove(
            self.hass.bus.async_listen("xbloom_brew_started", _on_brew_started_bus)
        )
        self.async_on_remove(
            self.hass.bus.async_listen("xbloom_brew_completed", _on_completed)
        )
