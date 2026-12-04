"""A brew without the grinder opens in `brewing`, never `grinding`.

The machine opens every recipe brew with the same frame (40502), with the
grinder or without, so Brew Status took a pre-ground brew as grinding for the
second before its first pour. The announcement blueprint says "Pouring
started" on grinding turning to brewing, so it was said straight after
"Started preparing", for a pour the brew had just begun with. Only the recipe
Home Assistant sent can tell the two apart.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.xbloom.ble_entities import XBloomBrewStatusBleSensor

# A pre-ground brew as the machine reported it: the recipe screen, the brew
# opening, the pouring screen, then the first pour.
PREGROUND_BREW = (
    {"cmd": 8023, "activity": 31},
    {"cmd": 40502},
    {"cmd": 8023, "activity": 35},
    {"cmd": 40510, "pour_index": 0},
)


async def _states_through(brew_grinds, frames) -> list[str]:
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.runtime_data = SimpleNamespace(brew_grinds=brew_grinds)
    sensor = XBloomBrewStatusBleSensor(entry)
    sensor.async_get_last_sensor_data = AsyncMock(return_value=None)
    sensor.hass = MagicMock()
    sensor.hass.bus.async_listen = MagicMock(return_value=lambda: None)
    sensor.async_on_remove = MagicMock()
    seen: list[str] = []
    sensor.async_write_ha_state = MagicMock(
        side_effect=lambda: seen.append(sensor._attr_native_value))

    handlers: list = []

    def _connect(_hass, _signal, handler):
        handlers.append(handler)
        return lambda: None

    with patch("custom_components.xbloom.ble_entities.async_dispatcher_connect", _connect):
        await sensor.async_added_to_hass()
    for frame in frames:
        handlers[0](frame)
    return seen


@pytest.mark.asyncio
async def test_a_brew_without_the_grinder_goes_straight_to_brewing():
    assert await _states_through(False, PREGROUND_BREW) == ["brewing"]


@pytest.mark.asyncio
async def test_a_brew_with_the_grinder_grinds_first():
    assert await _states_through(True, PREGROUND_BREW) == ["grinding", "brewing"]


@pytest.mark.asyncio
async def test_a_recipe_from_the_machine_slots_is_taken_as_grinding():
    # Home Assistant sent no recipe, so whether it grinds is not known.
    assert await _states_through(None, PREGROUND_BREW) == ["grinding", "brewing"]


@pytest.mark.asyncio
async def test_the_activity_fallback_also_skips_grinding():
    frames = ({"cmd": 8023, "activity": 34}, {"cmd": 40510, "pour_index": 0})
    assert await _states_through(False, frames) == ["brewing"]
