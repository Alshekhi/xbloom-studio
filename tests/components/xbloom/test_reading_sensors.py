"""Tests for reading_sensors.py — the machine-state sensors.

The design rule these sensors follow is *honesty over persistence*: a value the
integration can no longer verify must go blank rather than sit there looking
current. Two of them deliberately refuse RestoreSensor for exactly that reason
(a remembered module or pour number would be a lie after a restart), and the
module sensor clears itself the instant the Connect session ends.

So the tests here are mostly about clearing, not about setting.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from custom_components.xbloom.reading_sensors import (
    EV_BREW_STARTED,
    EV_BREWER_SETTING,
    EV_GRINDER_KNOB,
    EV_MODULE_ENTERED,
    EV_RECIPE_CARD,
    READING_SENSORS,
    XBloomCurrentModuleSensor,
    XBloomBrewTimeSensor,
    XBloomCurrentPourSensor,
    XBloomGrindSizeSensor,
    XBloomLastRecipeCardSensor,
    XBloomWaterPouredSensor,
)
from xbloom import spec

CMD_BLOOM = 40510
CMD_RECIPE_BREW_START = 40502
CMD_MACHINE_ACTIVITY = 8023


def _make(cls):
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entity = cls(entry)
    entity.hass = MagicMock()
    entity.hass.bus.async_listen = MagicMock()
    entity.async_write_ha_state = MagicMock()
    entity.async_on_remove = MagicMock()
    return entity


def _event(event_type: str, data: dict):
    ev = MagicMock()
    ev.event_type = event_type
    ev.data = data
    return ev


class _Wiring:
    """Handlers an entity registered during async_added_to_hass.

    `bus` is keyed by event type; `signals` is the ordered list of
    async_dispatcher_connect callbacks (BLE notifications, brew lifecycle).
    Scoped per entity — the module-level dispatcher mock accumulates across the
    whole session, so indexing it globally would hand back another test's
    handler.
    """

    def __init__(self, bus: dict, signals: list) -> None:
        self.bus = bus
        self.signals = signals

    def __getitem__(self, event_type: str):
        return self.bus[event_type]

    def __contains__(self, event_type: str) -> bool:
        return event_type in self.bus


async def _wire(entity) -> _Wiring:
    """Run async_added_to_hass with the dispatcher captured for this entity."""
    import custom_components.xbloom.reading_sensors as rs

    entity.async_get_last_sensor_data = _none
    signals: list = []

    def _connect(_hass, _signal, handler):
        signals.append(handler)
        return lambda: None

    with patch.object(rs, "async_dispatcher_connect", _connect):
        await entity.async_added_to_hass()

    bus = {c.args[0]: c.args[1] for c in entity.hass.bus.async_listen.call_args_list}
    return _Wiring(bus, signals)


async def _none():
    return None


# --------------------------------------------------------------------------- #
# Identity                                                                    #
# --------------------------------------------------------------------------- #
def test_every_reading_sensor_has_a_distinct_unique_id() -> None:
    ids = [c._attr_unique_id for c in READING_SENSORS]
    assert len(set(ids)) == len(ids)


def test_module_sensor_options_come_from_the_spec() -> None:
    assert XBloomCurrentModuleSensor._attr_options == list(spec.MODULES)


# --------------------------------------------------------------------------- #
# Grind size — event + status reply                                           #
# --------------------------------------------------------------------------- #
def test_grind_size_reads_a_grinder_knob_turn() -> None:
    entity = _make(XBloomGrindSizeSensor)
    assert entity._extract(EV_GRINDER_KNOB, {"parameter": "size", "value": 50}) == 50


def test_grind_size_ignores_a_speed_change() -> None:
    entity = _make(XBloomGrindSizeSensor)
    assert entity._extract(EV_GRINDER_KNOB, {"parameter": "speed", "value": 90}) is None


def test_grind_size_ignores_unrelated_brewer_settings() -> None:
    entity = _make(XBloomGrindSizeSensor)
    assert entity._extract(
        EV_BREWER_SETTING, {"setting": "temperature", "value": 93}
    ) is None


def test_grind_size_also_syncs_from_the_status_reply() -> None:
    """So it is right on any connection, not only during a live knob turn."""
    assert XBloomGrindSizeSensor._signal_field == "grind_size_current"


@pytest.mark.asyncio
async def test_grind_size_updates_on_a_knob_event() -> None:
    entity = _make(XBloomGrindSizeSensor)
    handlers = await _wire(entity)
    handlers[EV_GRINDER_KNOB](_event(EV_GRINDER_KNOB, {"parameter": "size", "value": 42}))
    assert entity._attr_native_value == 42


@pytest.mark.asyncio
async def test_grind_size_ignores_a_repeat_of_the_same_value() -> None:
    entity = _make(XBloomGrindSizeSensor)
    handlers = await _wire(entity)
    ev = _event(EV_GRINDER_KNOB, {"parameter": "size", "value": 42})
    handlers[EV_GRINDER_KNOB](ev)
    entity.async_write_ha_state.reset_mock()
    handlers[EV_GRINDER_KNOB](ev)
    entity.async_write_ha_state.assert_not_called()


# --------------------------------------------------------------------------- #
# Current module — live only, never stale                                     #
# --------------------------------------------------------------------------- #
def test_module_sensor_starts_unknown() -> None:
    assert _make(XBloomCurrentModuleSensor)._attr_native_value is None


def test_module_sensor_does_not_restore_across_restarts() -> None:
    """A remembered module would claim knowledge the integration doesn't have."""
    from homeassistant.components.sensor import RestoreSensor

    assert not issubclass(XBloomCurrentModuleSensor, RestoreSensor)


@pytest.mark.asyncio
async def test_module_sensor_follows_module_entry() -> None:
    entity = _make(XBloomCurrentModuleSensor)
    handlers = await _wire(entity)
    handlers[EV_MODULE_ENTERED](_event(EV_MODULE_ENTERED, {"module": "grinder"}))
    assert entity._attr_native_value == "grinder"


@pytest.mark.asyncio
async def test_module_sensor_rejects_an_unknown_module() -> None:
    entity = _make(XBloomCurrentModuleSensor)
    handlers = await _wire(entity)
    handlers[EV_MODULE_ENTERED](_event(EV_MODULE_ENTERED, {"module": "teleporter"}))
    assert entity._attr_native_value is None


@pytest.mark.parametrize(
    "end_event",
    ["xbloom_connect_failed", "xbloom_connect_auto_stopped", "xbloom_connect_stopped"],
)
@pytest.mark.asyncio
async def test_module_sensor_clears_when_the_session_ends(end_event: str) -> None:
    """Idle timeout, failure, or manual disconnect — all mean 'we no longer know'."""
    entity = _make(XBloomCurrentModuleSensor)
    handlers = await _wire(entity)
    handlers[EV_MODULE_ENTERED](_event(EV_MODULE_ENTERED, {"module": "scale"}))
    handlers[end_event](_event(end_event, {}))
    assert entity._attr_native_value is None


@pytest.mark.asyncio
async def test_module_sensor_subscribes_to_every_session_end_event() -> None:
    entity = _make(XBloomCurrentModuleSensor)
    handlers = await _wire(entity)
    for ev in XBloomCurrentModuleSensor._SESSION_END_EVENTS:
        assert ev in handlers


@pytest.mark.asyncio
async def test_session_end_while_already_clear_does_not_rewrite_state() -> None:
    entity = _make(XBloomCurrentModuleSensor)
    handlers = await _wire(entity)
    entity.async_write_ha_state.reset_mock()
    handlers["xbloom_connect_stopped"](_event("xbloom_connect_stopped", {}))
    entity.async_write_ha_state.assert_not_called()


# --------------------------------------------------------------------------- #
# Current pour — live brew progress                                           #
# --------------------------------------------------------------------------- #
def test_pour_sensor_starts_at_zero() -> None:
    assert _make(XBloomCurrentPourSensor)._attr_native_value == 0


def test_pour_sensor_does_not_restore_across_restarts() -> None:
    """A leftover pour number would misreport a brew that isn't running."""
    from homeassistant.components.sensor import RestoreSensor

    assert not issubclass(XBloomCurrentPourSensor, RestoreSensor)


@pytest.mark.asyncio
async def test_pour_sensor_records_the_total_at_brew_start() -> None:
    entity = _make(XBloomCurrentPourSensor)
    handlers = await _wire(entity)
    handlers[EV_BREW_STARTED](_event(EV_BREW_STARTED, {"total_pours": 3}))
    assert entity.extra_state_attributes == {"total_pours": 3}
    assert entity._attr_native_value == 0


@pytest.mark.asyncio
async def test_pour_index_is_reported_one_based() -> None:
    """The wire index is 0-based; 'pour 0 of 3' would be nonsense to speak."""
    entity = _make(XBloomCurrentPourSensor)
    handlers = await _wire(entity)
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 0})
    assert entity._attr_native_value == 1


@pytest.mark.asyncio
async def test_pour_sensor_ignores_other_notifications() -> None:
    entity = _make(XBloomCurrentPourSensor)
    handlers = await _wire(entity)
    handlers.signals[0]({"cmd": 12345, "pour_index": 2})
    assert entity._attr_native_value == 0


@pytest.mark.asyncio
async def test_pour_sensor_resets_when_the_brew_ends() -> None:
    entity = _make(XBloomCurrentPourSensor)
    handlers = await _wire(entity)
    handlers[EV_BREW_STARTED](_event(EV_BREW_STARTED, {"total_pours": 3}))
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 1})
    assert entity._attr_native_value == 2
    handlers.signals[1]("ended")
    assert entity._attr_native_value == 0
    assert entity.extra_state_attributes == {"total_pours": None}


@pytest.mark.asyncio
async def test_pour_sensor_ignores_non_ended_lifecycle_phases() -> None:
    entity = _make(XBloomCurrentPourSensor)
    handlers = await _wire(entity)
    handlers[EV_BREW_STARTED](_event(EV_BREW_STARTED, {"total_pours": 3}))
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 1})
    handlers.signals[1]("started")
    assert entity._attr_native_value == 2


@pytest.mark.asyncio
async def test_pour_sensor_takes_the_pour_caught_up_to_after_a_link_drop() -> None:
    # The frames of the pours started while the link was down went unheard;
    # Brew Stage works out from the water which pour it is.
    entity = _make(XBloomCurrentPourSensor)
    handlers = await _wire(entity)
    handlers[EV_BREW_STARTED](_event(EV_BREW_STARTED, {"total_pours": 5}))
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 1})
    handlers.signals[2](3)
    assert entity._attr_native_value == 3
    assert entity.extra_state_attributes == {"total_pours": 5, "caught_up": True}


@pytest.mark.asyncio
async def test_the_next_heard_pour_is_not_caught_up() -> None:
    entity = _make(XBloomCurrentPourSensor)
    handlers = await _wire(entity)
    handlers[EV_BREW_STARTED](_event(EV_BREW_STARTED, {"total_pours": 5}))
    handlers.signals[2](3)
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 3})
    assert entity._attr_native_value == 4
    assert entity.extra_state_attributes == {"total_pours": 5}


@pytest.mark.asyncio
async def test_pour_sensor_never_catches_up_backwards() -> None:
    entity = _make(XBloomCurrentPourSensor)
    handlers = await _wire(entity)
    handlers[EV_BREW_STARTED](_event(EV_BREW_STARTED, {"total_pours": 5}))
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 2})
    entity.async_write_ha_state.reset_mock()
    handlers.signals[2](3)
    handlers.signals[2](2)
    assert entity._attr_native_value == 3
    entity.async_write_ha_state.assert_not_called()


@pytest.mark.asyncio
async def test_a_new_brew_starts_without_a_caught_up_pour() -> None:
    entity = _make(XBloomCurrentPourSensor)
    handlers = await _wire(entity)
    handlers[EV_BREW_STARTED](_event(EV_BREW_STARTED, {"total_pours": 5}))
    handlers.signals[2](4)
    handlers[EV_BREW_STARTED](_event(EV_BREW_STARTED, {"total_pours": 3}))
    assert entity._attr_native_value == 0
    assert entity.extra_state_attributes == {"total_pours": 3}


@pytest.mark.asyncio
async def test_a_caught_up_pour_clears_when_the_brew_ends() -> None:
    entity = _make(XBloomCurrentPourSensor)
    handlers = await _wire(entity)
    handlers[EV_BREW_STARTED](_event(EV_BREW_STARTED, {"total_pours": 5}))
    handlers.signals[2](4)
    handlers.signals[1]("ended")
    assert entity._attr_native_value == 0
    assert entity.extra_state_attributes == {"total_pours": None}


# --------------------------------------------------------------------------- #
# Recipe card                                                                 #
# --------------------------------------------------------------------------- #
def test_recipe_card_sensor_listens_for_scans() -> None:
    assert EV_RECIPE_CARD in XBloomLastRecipeCardSensor._events




# ── Brew Time ────────────────────────────────────────────────────────────────

CMD_ENJOY = 40512


class _Clock:
    """A settable utcnow, and the one-second tick Brew Time registers."""

    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, 8, 0, 0, tzinfo=timezone.utc)
        self.tick = None
        self.stopped = 0

    def utcnow(self):
        return self.now

    def track(self, _hass, action, interval):
        assert interval == timedelta(seconds=1)
        self.tick = action

        def _stop():
            self.stopped += 1
            self.tick = None

        return _stop

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)
        self.tick(self.now)


@pytest.fixture
def clock():
    import custom_components.xbloom.reading_sensors as rs

    c = _Clock()
    with patch.object(rs.dt_util, "utcnow", c.utcnow), \
            patch.object(rs, "async_track_time_interval", c.track):
        yield c


@pytest.mark.asyncio
async def test_brew_time_counts_seconds_from_the_first_pour(clock) -> None:
    entity = _make(XBloomBrewTimeSensor)
    handlers = await _wire(entity)
    assert entity._attr_native_value is None
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 0})
    assert entity._attr_native_value == 0
    clock.advance(65.4)
    assert entity._attr_native_value == 65
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 1})
    clock.advance(1)
    assert entity._attr_native_value == 66


@pytest.mark.asyncio
async def test_brew_time_writes_only_when_the_second_changes(clock) -> None:
    entity = _make(XBloomBrewTimeSensor)
    handlers = await _wire(entity)
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 0})
    writes = entity.async_write_ha_state.call_count
    clock.advance(0.4)
    assert entity.async_write_ha_state.call_count == writes


@pytest.mark.asyncio
async def test_brew_time_clears_and_stops_on_enjoy_and_when_the_brew_ends(clock) -> None:
    entity = _make(XBloomBrewTimeSensor)
    handlers = await _wire(entity)
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 0})
    handlers.signals[0]({"cmd": CMD_ENJOY})
    assert entity._attr_native_value is None and clock.tick is None
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 0})
    handlers.signals[1]("ended")
    assert entity._attr_native_value is None and clock.tick is None
    assert clock.stopped == 2


@pytest.mark.asyncio
async def test_a_new_brew_starts_brew_time_afresh(clock) -> None:
    entity = _make(XBloomBrewTimeSensor)
    handlers = await _wire(entity)
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 0})
    clock.advance(30)
    handlers[EV_BREW_STARTED](_event(EV_BREW_STARTED, {"total_pours": 3}))
    assert entity._attr_native_value is None and clock.tick is None
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 0})
    assert entity._attr_native_value == 0


@pytest.mark.asyncio
async def test_brew_time_gives_up_on_a_brew_that_never_ends(clock) -> None:
    entity = _make(XBloomBrewTimeSensor)
    handlers = await _wire(entity)
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 0})
    clock.advance(15 * 60)
    assert entity._attr_native_value == 900
    clock.advance(1)
    assert entity._attr_native_value is None and clock.tick is None


# A brew stopped at the machine runs no Home Assistant brew task and sends no
# ENJOY: a pour frame as it stopped, then 40513 and the home screen. Brew Time
# and the pour counted on from that pour until the next brew.
STOPPED_AT_THE_MACHINE = [
    {"cmd": CMD_BLOOM, "pour_index": 0}, {"cmd": 40513}, {"cmd": 8023, "activity": 1},
]


@pytest.mark.asyncio
async def test_brew_time_clears_for_a_brew_stopped_at_the_machine(clock) -> None:
    entity = _make(XBloomBrewTimeSensor)
    handlers = await _wire(entity)
    for frame in STOPPED_AT_THE_MACHINE:
        handlers.signals[0](frame)
    assert entity._attr_native_value is None and clock.tick is None


@pytest.mark.asyncio
async def test_the_pour_clears_for_a_brew_stopped_at_the_machine() -> None:
    entity = _make(XBloomCurrentPourSensor)
    handlers = await _wire(entity)
    for frame in STOPPED_AT_THE_MACHINE:
        handlers.signals[0](frame)
    assert entity._attr_native_value == 0


@pytest.mark.asyncio
async def test_the_next_brew_starts_from_no_pour() -> None:
    entity = _make(XBloomCurrentPourSensor)
    handlers = await _wire(entity)
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 3})
    handlers.signals[0]({"cmd": 40502})
    assert entity._attr_native_value == 0


# --------------------------------------------------------------------------- #
# Water poured                                                                #
# --------------------------------------------------------------------------- #
# The machine reports the water a brew has poured, in ml (40523), several times
# a second; the sensor follows it from the first pour to the brew's end.

WATER = 40523


def _poured(ml):
    return {"cmd": WATER, "water_ml": ml}


@pytest.mark.asyncio
async def test_water_poured_counts_from_the_first_pour() -> None:
    entity = _make(XBloomWaterPouredSensor)
    handlers = await _wire(entity)
    handlers.signals[0](_poured(0.0))            # sent at connect, before any pour
    assert entity._attr_native_value is None
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 0})
    handlers.signals[0](_poured(112.4))
    assert entity._attr_native_value == 112


@pytest.mark.asyncio
async def test_water_poured_writes_every_change_and_no_repeat() -> None:
    entity = _make(XBloomWaterPouredSensor)
    handlers = await _wire(entity)
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 0})
    for ml, expected in ((1.2, 1), (2.6, 3), (3.4, 3), (4.0, 4)):
        handlers.signals[0](_poured(ml))
        assert entity._attr_native_value == expected
    writes = entity.async_write_ha_state.call_count
    handlers.signals[0](_poured(4.0))
    assert entity.async_write_ha_state.call_count == writes


@pytest.mark.asyncio
async def test_water_poured_clears_when_the_brew_ends() -> None:
    entity = _make(XBloomWaterPouredSensor)
    handlers = await _wire(entity)
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 0})
    handlers.signals[0](_poured(300))
    handlers.signals[0]({"cmd": CMD_ENJOY})
    assert entity._attr_native_value is None
    handlers.signals[0](_poured(500))            # a late report is not a new brew
    assert entity._attr_native_value is None
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 0})
    handlers.signals[0](_poured(20))
    handlers.signals[1]("ended")
    assert entity._attr_native_value is None


@pytest.mark.asyncio
async def test_water_poured_ignores_the_standalone_brewer() -> None:
    entity = _make(XBloomWaterPouredSensor)
    handlers = await _wire(entity)
    handlers.signals[0]({"cmd": CMD_MACHINE_ACTIVITY, "activity": 3})   # brewer screen
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 0})
    handlers.signals[0](_poured(50))
    assert entity._attr_native_value is None


@pytest.mark.asyncio
async def test_water_poured_carries_the_recipe_water_of_a_known_brew() -> None:
    entity = _make(XBloomWaterPouredSensor)
    handlers = await _wire(entity)
    assert entity.extra_state_attributes == {}
    handlers[EV_BREW_STARTED](_event(EV_BREW_STARTED, {"total_pours": 4, "recipe_water_ml": 500}))
    handlers.signals[0]({"cmd": CMD_RECIPE_BREW_START})
    handlers.signals[0]({"cmd": CMD_BLOOM, "pour_index": 0})
    handlers.signals[0](_poured(10))
    assert entity.extra_state_attributes == {"recipe_water_ml": 500}
    handlers.signals[0]({"cmd": CMD_ENJOY})
    assert entity.extra_state_attributes == {}
