"""`brew_done` must also fire when the completion contract says so.

The event entity already synthesises aggregate events — `brew_started` on the
first pour, `brew_done` on RD_ENJOY — on top of the granular per-frame ones. It
is an aggregation layer, not a raw frame mirror, so "the brew finished" belongs
in it even when the machine never said ENJOY.

Doing it here rather than in the blueprint keeps announcements working for a
brew started **at the machine**, which runs no HA brew task and so fires no
`xbloom_brew_completed` at all.

The latch matters: a confirmed completion follows an ENJOY that already fired
`brew_done`, and announcing the same coffee twice is worse than not at all.
"""
import contextlib
from unittest.mock import MagicMock, patch

import pytest

from custom_components.xbloom.ble_entities import (
    XBloomBrewEventBleEntity,
    signal_brew_lifecycle,
    signal_event,
)

CMD_ENJOY = 40512


@contextlib.asynccontextmanager
async def _entity():
    """Build the entity and hand back the handlers it registered.

    The dispatcher and bus handlers are closures inside `async_added_to_hass`,
    so we capture them at registration rather than adding test-only hooks to
    production code.
    """
    entry = MagicMock()
    entry.entry_id = "test_entry"
    ent = XBloomBrewEventBleEntity(entry)

    bus: dict[str, callable] = {}
    sig: dict[str, callable] = {}

    hass = MagicMock()
    hass.bus.async_listen = lambda event_type, handler: (
        bus.__setitem__(event_type, handler), lambda: None
    )[1]
    ent.hass = hass
    ent.async_write_ha_state = MagicMock()
    ent.async_on_remove = MagicMock()
    ent._trigger_event = MagicMock()

    def _connect(_hass, signal, handler):
        sig[signal] = handler
        return lambda: None

    with patch("custom_components.xbloom.ble_entities.async_dispatcher_connect", _connect):
        await ent.async_added_to_hass()

    eid = entry.entry_id
    yield ent, bus, sig[signal_event(eid)], sig[signal_brew_lifecycle(eid)]


def _fired(entity):
    return [c.args[0] for c in entity._trigger_event.call_args_list]


@pytest.mark.asyncio
async def test_presumed_completion_fires_brew_done():
    async with _entity() as (ent, bus, _on_event, _on_lifecycle):
        bus["xbloom_brew_completed"](
            MagicMock(data={"outcome": "presumed", "recipe_name": "Test Recipe One"})
        )
        assert "brew_done" in _fired(ent)


@pytest.mark.asyncio
async def test_brew_done_carries_the_recipe_name():
    async with _entity() as (ent, bus, _on_event, _on_lifecycle):
        bus["xbloom_brew_completed"](
            MagicMock(data={"outcome": "presumed", "recipe_name": "Test Recipe One"})
        )
        payload = ent._trigger_event.call_args_list[-1].args[1]
        assert payload["recipe_name"] == "Test Recipe One"
        assert "is_tea" not in payload


@pytest.mark.asyncio
async def test_brew_done_says_when_it_was_a_tea():
    async with _entity() as (ent, bus, _on_event, _on_lifecycle):
        bus["xbloom_brew_completed"](
            MagicMock(data={"outcome": "presumed", "recipe_name": "Sencha", "is_tea": True})
        )
        assert ent._trigger_event.call_args_list[-1].args[1]["is_tea"] is True


@pytest.mark.asyncio
async def test_a_tea_started_at_the_button_is_done_as_a_tea():
    async with _entity() as (ent, bus, on_event, on_lifecycle):
        on_lifecycle("followed")
        on_event({"cmd": CMD_ENJOY})
        assert "brew_done" not in _fired(ent)
        bus["xbloom_brew_completed"](
            MagicMock(data={"outcome": "confirmed", "recipe_name": "Sencha", "is_tea": True})
        )
        assert ent._trigger_event.call_args_list[-1].args == (
            "brew_done", {"recipe_name": "Sencha", "duration_s": None, "is_tea": True})


@pytest.mark.asyncio
async def test_a_stopped_tea_leaves_the_next_slot_brew_a_coffee():
    async with _entity() as (ent, bus, on_event, on_lifecycle):
        bus["xbloom_brew_started"](MagicMock(data={"recipe_name": "Sencha", "is_tea": True}))
        on_lifecycle("ended")
        on_event({"cmd": CMD_ENJOY})
        assert ent._trigger_event.call_args_list[-1].args == (
            "brew_done", {"recipe_name": "", "duration_s": None})


@pytest.mark.asyncio
async def test_enjoy_then_confirmed_completion_fires_brew_done_once():
    """ENJOY already announced it. The confirmed completion must stay quiet."""
    async with _entity() as (ent, bus, on_event, _on_lifecycle):
        on_event({"cmd": CMD_ENJOY})
        bus["xbloom_brew_completed"](
            MagicMock(data={"outcome": "confirmed", "recipe_name": "Test Recipe One"})
        )
        assert _fired(ent).count("brew_done") == 1


@pytest.mark.asyncio
async def test_latch_resets_so_the_next_brew_announces():
    async with _entity() as (ent, bus, _on_event, on_lifecycle):
        bus["xbloom_brew_completed"](MagicMock(data={"outcome": "presumed"}))
        on_lifecycle("started")          # the next brew begins
        bus["xbloom_brew_completed"](MagicMock(data={"outcome": "presumed"}))
        assert _fired(ent).count("brew_done") == 2


@pytest.mark.asyncio
async def test_latch_resets_from_machine_frames_not_only_the_ha_task():
    """A brew started at the machine runs no HA brew task.

    Its lifecycle signal never fires, so a latch that only reset there would
    let the first machine-started brew announce and silence every one after it.
    The machine's own grinder frame must reset it.
    """
    CMD_RECIPE_BREW_START = 40502
    async with _entity() as (ent, bus, on_event, _on_lifecycle):
        bus["xbloom_brew_completed"](MagicMock(data={"outcome": "presumed"}))
        on_event({"cmd": CMD_RECIPE_BREW_START})     # next brew, started at the machine
        bus["xbloom_brew_completed"](MagicMock(data={"outcome": "presumed"}))

        assert _fired(ent).count("brew_done") == 2


CMD_BLOOM = 40510


def _at(*seconds):
    """Patch the clock to return each of `seconds` past a fixed start in turn."""
    from datetime import datetime, timedelta, timezone
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return patch(
        "custom_components.xbloom.ble_entities.dt_util.utcnow",
        side_effect=[start + timedelta(seconds=s) for s in seconds],
    )


@pytest.mark.asyncio
async def test_enjoy_carries_the_time_from_the_first_pour():
    async with _entity() as (ent, bus, on_event, _on_lifecycle):
        with _at(10, 205.5):
            on_event({"cmd": CMD_BLOOM})
            on_event({"cmd": CMD_BLOOM})      # a later pour does not restart it
            on_event({"cmd": CMD_ENJOY})
        payload = ent._trigger_event.call_args_list[-1].args[1]
        assert payload["duration_s"] == 195.5


@pytest.mark.asyncio
async def test_enjoy_without_a_heard_first_pour_has_no_duration():
    async with _entity() as (ent, bus, on_event, _on_lifecycle):
        on_event({"cmd": CMD_ENJOY})
        assert ent._trigger_event.call_args_list[-1].args[1]["duration_s"] is None


@pytest.mark.asyncio
async def test_completion_passes_on_its_recorded_duration():
    async with _entity() as (ent, bus, _on_event, _on_lifecycle):
        bus["xbloom_brew_completed"](
            MagicMock(data={"outcome": "presumed", "duration_s": 193.2})
        )
        assert ent._trigger_event.call_args_list[-1].args[1]["duration_s"] == 193.2


@pytest.mark.asyncio
async def test_a_new_brew_counts_from_its_own_first_pour():
    """A brew cancelled after pouring must not lend its start to the next one."""
    CMD_RECIPE_BREW_START = 40502
    async with _entity() as (ent, bus, on_event, _on_lifecycle):
        with _at(0, 300, 480):
            on_event({"cmd": CMD_BLOOM})            # cancelled brew pours
            on_event({"cmd": CMD_RECIPE_BREW_START})    # next brew begins
            on_event({"cmd": CMD_BLOOM})
            on_event({"cmd": CMD_ENJOY})
        assert ent._trigger_event.call_args_list[-1].args[1]["duration_s"] == 180


@pytest.mark.asyncio
async def test_a_brew_started_at_the_machine_finishes_on_its_done_screen():
    """Brew Status goes `done` on the done screen when ENJOY is not heard;
    the brew event finishes with it, so every finish has one source."""
    async with _entity() as (ent, _bus, on_event, _lifecycle):
        for frame in ({"cmd": 40502}, {"cmd": 40510, "pour_index": 0},
                      {"cmd": 8023, "activity": 36}):
            on_event(frame)
        assert _fired(ent).count("brew_done") == 1
        on_event({"cmd": CMD_ENJOY})   # heard late: still one finish
        assert _fired(ent).count("brew_done") == 1


@pytest.mark.asyncio
async def test_a_followed_brew_is_finished_by_its_completion_with_what_that_knows():
    async with _entity() as (ent, bus, on_event, on_lifecycle):
        on_event({"cmd": 40502})
        on_lifecycle("followed")
        on_event({"cmd": CMD_ENJOY})
        assert "brew_done" not in _fired(ent)
        event = MagicMock()
        event.data = {"outcome": "confirmed", "recipe_name": "K", "focus": {"text": "Plum"}}
        bus["xbloom_brew_completed"](event)
    assert _fired(ent).count("brew_done") == 1
    assert ent._trigger_event.call_args.args[1]["focus"] == "Plum"
