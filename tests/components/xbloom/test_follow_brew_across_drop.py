"""A brew is followed across a Bluetooth link drop.

The machine brews on after its link drops; only Home Assistant stops hearing
it. So a drop after the machine took the brew does not end the brew task: it
gets the machine back on a link of its own, reads the status reply to the
handshake, and either follows the brew to its end or — finding it already over
— counts it as made. The timeout is for a machine that could not be reached
again within the brew's window, not for the drop itself.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.xbloom import (
    LINK_LOST,
    _await_brew_outcome,
    brew_state_on_reconnect,
)

from .test_brew_completion_contract import _Entry, _make_hass, _setup_and_get_handlers

POURING = {"cmd": 40521, "system_status": 3, "ui_state": 35}
DONE = {"cmd": 40521, "system_status": 0, "ui_state": 36}
HOME = {"cmd": 40521, "system_status": 0, "ui_state": 1}


class _Link:
    """The brew's links, in the order they are opened.

    The first carries the brew and drops before its end. Each later one is a
    reconnect: it answers the handshake with `status` and then hears ENJOY
    (`enjoy`) or nothing.
    """

    opened: list["_Link"] = []
    status: dict | None = POURING
    enjoy = True

    def __init__(self, device, *, on_event=None, **_kw):
        self.on_event = on_event
        self.first = not _Link.opened
        self.link_lost = False
        self.disconnected = False
        _Link.opened.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    async def brew(self, recipe):
        return None

    async def read_status_snapshot(self, timeout=3.0):
        return _Link.status

    async def wait_for_completion(self, timeout=600.0):
        if self.first:
            self.link_lost = True
            return False
        if _Link.enjoy:
            return True
        await asyncio.Event().wait()
        return True

    async def disconnect(self):
        self.disconnected = True


@pytest.fixture(autouse=True)
def _reset():
    _Link.opened = []
    _Link.status = POURING
    _Link.enjoy = True


async def _brew_through_a_drop():
    hass = _make_hass()
    entry = _Entry()
    with patch("custom_components.xbloom._resolve_ble_device",
               AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF"))), \
         patch("xbloom.ble.XBloomBleClient", _Link), \
         patch("custom_components.xbloom.RECONNECT_PAUSE_S", 0.0):
        handlers = await _setup_and_get_handlers(hass, entry)
        await handlers["start_brew"](MagicMock(data={}))
        await asyncio.wait_for(entry.tasks[0], timeout=2.0)
    return hass, entry


def _fired(hass, event_type):
    return [c.args[1] for c in hass.bus.async_fire.call_args_list
            if c.args and c.args[0] == event_type]


async def test_a_brew_reconnected_mid_pour_completes_as_usual():
    hass, entry = await _brew_through_a_drop()
    assert len(_Link.opened) == 2
    [done] = _fired(hass, "xbloom_brew_completed")
    assert done["outcome"] == "confirmed"
    assert _fired(hass, "xbloom_brew_timeout") == []
    assert _Link.opened[1].disconnected
    assert entry.runtime_data.following_brew is False
    assert entry.runtime_data.brew_reconnecting is False


async def test_tea_reconnect_uses_the_time_left_in_the_same_window():
    from .test_tea import _tea, _pour

    tea = _tea(pours=[dict(_pour(240), flow_rate=3, pause_s=120) for _ in range(9)], pour_count=9)
    hass, entry = _make_hass(), _Entry()
    windows = []

    async def wait(link, timeout):
        windows.append(timeout)
        if link.first:
            hass.loop.time = lambda: 1700.0
            link.link_lost = True
            return False
        return True

    with patch("custom_components.xbloom._resolve_ble_device", AsyncMock(return_value=MagicMock())), \
         patch("xbloom.ble.XBloomBleClient", _Link), patch.object(_Link, "wait_for_completion", wait):
        handlers = await _setup_and_get_handlers(hass, entry)
        entry.runtime_data.coordinator.data = [tea]
        await handlers["start_brew"](MagicMock(data={"recipe_name": tea["name"]}))
        await asyncio.wait_for(entry.tasks[0], timeout=2)
    assert windows == [2400, 1700]
    assert _fired(hass, "xbloom_brew_completed")
    assert not _fired(hass, "xbloom_brew_timeout")


@pytest.mark.parametrize("status", [DONE, HOME])
async def test_a_brew_found_over_on_reconnect_was_made(status):
    _Link.status = status
    hass, _ = await _brew_through_a_drop()
    [done] = _fired(hass, "xbloom_brew_completed")
    # The coffee was made; its end went unheard, so it took no known time.
    assert done["outcome"] == "presumed"
    assert done["duration_s"] is None
    assert _fired(hass, "xbloom_brew_timeout") == []


async def test_an_unanswered_handshake_is_tried_again():
    answers = iter([None, POURING])

    async def snapshot(self, timeout=3.0):
        return next(answers)

    with patch.object(_Link, "read_status_snapshot", snapshot):
        hass, _ = await _brew_through_a_drop()
    assert len(_Link.opened) == 3
    [done] = _fired(hass, "xbloom_brew_completed")
    assert done["outcome"] == "confirmed"


@pytest.mark.parametrize("status, state", [
    (POURING, "running"),
    (DONE, "over"),
    (HOME, "over"),
    ({"system_status": 4}, "over"),
    ({"system_status": 12, "ui_state": 12}, "running"),
    ({"ui_state": 31}, "running"),
    ({"system_status": 3, "ui_state": 36}, "running"),  # the status decides
    ({"system_status": 9, "ui_state": 77}, "unknown"),
    ({}, "unknown"),
])
def test_what_a_reconnect_reads_from_the_status_reply(status, state):
    assert brew_state_on_reconnect(status) == state


async def test_a_wait_cut_short_by_the_link_says_so():
    client = MagicMock()
    client.wait_for_completion = AsyncMock(return_value=False)
    outcome = await _await_brew_outcome(
        client, asyncio.Event(), asyncio.Event(), asyncio.Event(),
        clock=lambda: 0.0, link_lost=lambda: True,
    )
    assert outcome == LINK_LOST


async def test_while_reconnecting_other_actions_are_refused():
    from custom_components.xbloom import _resolve_ble_device
    from homeassistant.exceptions import ServiceValidationError

    entry = MagicMock()
    entry.runtime_data.brew_reconnecting = True
    with pytest.raises(ServiceValidationError):
        await _resolve_ble_device(MagicMock(), entry, "XBLOOM TEST")


# ── The Connect side ─────────────────────────────────────────────────────────

def _session(following_brew: bool = False):
    from custom_components.xbloom.live_session import LiveSessionListener

    hass = MagicMock()
    hass.config_entries.async_get_entry.return_value.runtime_data.following_brew = following_brew
    return LiveSessionListener(hass, ble_device_resolver=MagicMock(), entry_id="e1")


def _fired_payload(session, phase):
    session._fire_lifecycle(phase, {"reason": "connection_lost"})
    return session.hass.bus.async_fire.call_args.args[1]


def test_a_drop_during_a_brew_is_marked_so():
    assert _fired_payload(_session(following_brew=True), "failed")["during_brew"] is True
    assert "during_brew" not in _fired_payload(_session(), "failed")


async def test_turning_connect_off_lets_the_brew_go():
    from custom_components.xbloom.ble_entities import SessionBrew

    session = _session()
    brew = SessionBrew(MagicMock(), "e1", session, AsyncMock())
    assert not brew.let_go
    with patch("xbloom.mode_listener.XBloomModeListener.stop", AsyncMock()):
        await session.stop()
    assert brew.let_go
    assert brew.link_lost


async def test_a_session_started_again_is_not_stopped_on_purpose():
    session = _session()
    session.stopped_on_purpose = True
    with patch("xbloom.mode_listener.XBloomModeListener.start", AsyncMock()):
        await session.start()
    assert session.stopped_on_purpose is False


def test_a_brew_s_frames_keep_the_session_from_idling_out():
    session = _session()
    session._last_activity = 0.0
    session.frame_filter = lambda frame: [frame]
    with patch("homeassistant.helpers.dispatcher.async_dispatcher_send"):
        session._forward_raw({"cmd": 40523, "water_ml": 50.0})
    assert session._last_activity > 0.0


# ── Running out, dropping again, being stopped ───────────────────────────────

async def test_a_machine_not_back_within_the_window_ends_in_one_timeout():
    hass = _make_hass()
    clock = iter(range(0, 100_000, 60))
    hass.loop.time = lambda: float(next(clock))
    entry = _Entry()
    resolve = AsyncMock(side_effect=[MagicMock(address="AA:BB:CC:DD:EE:FF")] + [None] * 1000)
    with patch("custom_components.xbloom._resolve_ble_device", resolve), \
         patch("xbloom.ble.XBloomBleClient", _Link), \
         patch("custom_components.xbloom.RECONNECT_PAUSE_S", 0.0):
        handlers = await _setup_and_get_handlers(hass, entry)
        await handlers["start_brew"](MagicMock(data={}))
        await asyncio.wait_for(entry.tasks[0], timeout=2.0)
    assert resolve.await_count >= 3  # the start, then reconnect attempts
    assert _fired(hass, "xbloom_brew_completed") == []
    assert len(_fired(hass, "xbloom_brew_timeout")) == 1
    assert entry.runtime_data.brew_reconnecting is False


async def test_a_link_that_drops_again_is_reconnected_again():
    drops = iter([True, False])

    async def wait(self, timeout=600.0):
        if self.first or next(drops):
            self.link_lost = True
            return False
        return True

    with patch.object(_Link, "wait_for_completion", wait):
        hass, _ = await _brew_through_a_drop()
    assert len(_Link.opened) == 3
    [done] = _fired(hass, "xbloom_brew_completed")
    assert done["outcome"] == "confirmed"


async def test_a_brew_stopped_while_followed_on_cleans_up():
    _Link.enjoy = False
    hass = _make_hass()
    entry = _Entry()
    with patch("custom_components.xbloom._resolve_ble_device",
               AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF"))), \
         patch("xbloom.ble.XBloomBleClient", _Link), \
         patch("custom_components.xbloom.RECONNECT_PAUSE_S", 0.0):
        handlers = await _setup_and_get_handlers(hass, entry)
        await handlers["start_brew"](MagicMock(data={}))
        for _ in range(20):
            await asyncio.sleep(0)
        assert len(_Link.opened) == 2  # following on the reconnected link
        entry.tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await entry.tasks[0]
    assert _Link.opened[1].disconnected
    assert entry.runtime_data.following_brew is False
    assert entry.runtime_data.brew_reconnecting is False


# ── Water, Connect and refresh around the gap ────────────────────────────────

def test_the_water_screen_found_on_reconnect_starts_the_wait_for_water():
    from custom_components.xbloom.water import WaterTracker

    water = WaterTracker(300.0)
    decision = water.screen_on_reconnect(12, now=100.0)
    assert decision is not None and decision[0] == "water_paused"
    assert water.paused_seconds(160.0) == 60.0


def test_a_pause_resumed_during_the_gap_ends_on_reconnect():
    from custom_components.xbloom.water import WaterTracker

    water = WaterTracker(300.0)
    water.screen_on_reconnect(12, now=100.0)
    water.screen_on_reconnect(35, now=130.0)
    assert water.paused_seconds(500.0) == 30.0


async def test_connect_is_refused_while_a_brew_reconnects():
    from custom_components.xbloom.switch import XBloomConnectSwitch
    from homeassistant.exceptions import ServiceValidationError

    entry = MagicMock()
    entry.runtime_data.brew_reconnecting = True
    entry.runtime_data.machine_control = True
    listener = MagicMock()
    listener.start = AsyncMock()
    switch = XBloomConnectSwitch(listener, entry)
    with pytest.raises(ServiceValidationError):
        await switch.async_turn_on()
    listener.start.assert_not_awaited()


async def test_a_status_refresh_goes_over_the_brew_s_own_link():
    # The machine takes one connection: a refresh opening its own would tear
    # the brew's link down.
    _Link.enjoy = False
    hass = _make_hass()
    entry = _Entry()
    with patch("custom_components.xbloom._resolve_ble_device",
               AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF"))), \
         patch("xbloom.ble.XBloomBleClient", _Link), \
         patch("custom_components.xbloom.RECONNECT_PAUSE_S", 0.0):
        handlers = await _setup_and_get_handlers(hass, entry)
        await handlers["start_brew"](MagicMock(data={}))
        for _ in range(20):
            await asyncio.sleep(0)
        opened = len(_Link.opened)
        await handlers["refresh_status"](MagicMock(data={}))
        assert len(_Link.opened) == opened
        entry.tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await entry.tasks[0]


async def test_a_brew_stopped_in_the_gap_itself_cleans_up():
    # The machine not found yet: the brew is between reconnect attempts.
    hass = _make_hass()
    entry = _Entry()
    resolve = AsyncMock(side_effect=[MagicMock(address="AA:BB:CC:DD:EE:FF")] + [None] * 100_000)
    with patch("custom_components.xbloom._resolve_ble_device", resolve), \
         patch("xbloom.ble.XBloomBleClient", _Link), \
         patch("custom_components.xbloom.RECONNECT_PAUSE_S", 0.0):
        handlers = await _setup_and_get_handlers(hass, entry)
        await handlers["start_brew"](MagicMock(data={}))
        for _ in range(20):
            await asyncio.sleep(0)
        assert entry.runtime_data.brew_reconnecting is True
        entry.tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await entry.tasks[0]
    assert entry.runtime_data.brew_reconnecting is False
    assert entry.runtime_data.following_brew is False


async def test_the_screen_found_on_reconnect_reaches_the_entities():
    # The machine sends no screen change for the screen already showing; the
    # paused sensor and Brew Stage hear it from the reconnect instead.
    _Link.status = {"cmd": 40521, "system_status": 12, "ui_state": 12}
    sent = []
    with patch("homeassistant.helpers.dispatcher.async_dispatcher_send",
               lambda _hass, signal, *payload: sent.append((signal, payload))):
        await _brew_through_a_drop()
    screens = [payload[0] for signal, payload in sent
               if payload and isinstance(payload[0], dict) and payload[0].get("cmd") == 8023]
    assert {"cmd": 8023, "activity": 12} in screens


async def test_a_done_screen_read_as_running_is_not_sent_on():
    # System status says running, the screen says done: followed, but the
    # done screen is not passed on as if the brew had just ended.
    _Link.status = {"cmd": 40521, "system_status": 3, "ui_state": 36}
    sent = []
    with patch("homeassistant.helpers.dispatcher.async_dispatcher_send",
               lambda _hass, signal, *payload: sent.append((signal, payload))):
        await _brew_through_a_drop()
    assert sent  # the capture saw the brew's signals
    assert not [p for _s, p in sent if p and isinstance(p[0], dict) and p[0].get("activity") == 36]


async def test_a_refresh_while_the_brew_sends_its_steps_waits_for_its_reply():
    from custom_components.xbloom import ble_entities  # noqa: F401

    hass = _make_hass()
    entry = _Entry()
    gate = asyncio.Event()

    class _Starting(_Link):
        async def brew(self, recipe):
            await gate.wait()

    with patch("custom_components.xbloom._resolve_ble_device",
               AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF"))), \
         patch("xbloom.ble.XBloomBleClient", _Starting):
        handlers = await _setup_and_get_handlers(hass, entry)
        await handlers["start_brew"](MagicMock(data={}))
        for _ in range(10):
            await asyncio.sleep(0)
        reads = []
        _Starting.read_status_snapshot = lambda self, timeout=3.0: reads.append(1)
        await handlers["refresh_status"](MagicMock(data={}))
        assert reads == [] and len(_Link.opened) == 1
        entry.tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await entry.tasks[0]


async def test_a_brew_over_the_session_watches_it_for_silence_while_it_runs():
    # The session's link can stay up after the frames stop; a brew over it is
    # the time the machine is known to be talking, so it asks for the watch.
    from xbloom.ble import LINK_SILENT_S

    from custom_components.xbloom.ble_entities import SessionBrew

    session = _session()
    brew = SessionBrew(MagicMock(), "e1", session, AsyncMock())
    with patch("custom_components.xbloom.ble_entities.async_dispatcher_connect",
               MagicMock(return_value=MagicMock())):
        async with brew:
            assert session._silent_link_s == LINK_SILENT_S
    assert session._silent_link_s is None


@pytest.mark.parametrize("status, elapsed, ending", [
    (HOME, 0, "xbloom_brew_stopped"), (HOME, 200, "xbloom_brew_completed"),
    (DONE, 0, "xbloom_brew_completed"),
])
async def test_at_home_sooner_than_it_could_have_poured_it_was_stopped(status, elapsed, ending):
    # 240 ml at 3 ml/s and a wait of 30 s: 110 s at the least.
    from custom_components import xbloom
    _Link.status = status
    now = {"t": 0.0}

    async def snapshot(self, timeout=3.0):
        now["t"] = float(elapsed)
        return _Link.status

    make = _make_hass

    def hass_with_a_clock():
        hass = make()
        hass.loop.time = lambda: now["t"]
        return hass

    pours = {"pours": [{"volume_ml": 120, "flow_rate": 3, "pause_s": 30}, {"volume_ml": 120, "flow_rate": 3}]}
    least = xbloom.least_pour_s
    with patch.object(_Link, "read_status_snapshot", snapshot), \
         patch(f"{__name__}._make_hass", hass_with_a_clock), \
         patch.object(xbloom, "least_pour_s", lambda _recipe: least(pours)):
        hass, _ = await _brew_through_a_drop()
    endings = [c.args[0] for c in hass.bus.async_fire.call_args_list
               if c.args[0] in ("xbloom_brew_stopped", "xbloom_brew_completed", "xbloom_brew_timeout")]
    assert endings == [ending]


def test_the_least_a_brew_takes_is_unknown_for_a_recipe_without_flow():
    from custom_components.xbloom import least_pour_s
    assert least_pour_s({"pours": [{"volume_ml": 100}]}) == least_pour_s({}) == 0.0
