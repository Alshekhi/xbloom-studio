"""Standalone actions while a Connect session holds the link.

The machine takes one connection at a time. A pour or grind that opened its own
link while Connect held one tore the session down, and the dashboard stayed on
the brewer screen long after the machine had gone home. So while a session is
held, those actions travel over it — still confirmed, so a refusal reaches the
caller — and a recipe brew, which needs its own link, ends the session first.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from xbloom import ble

from .test_brew_completion_contract import (
    _Entry, _FakeBle, _make_hass, _setup_and_get_handlers,
)
from .test_brew_standalone import _BREWER, _with_brewer_states


class _Session:
    """A held Connect session: records what it carries, can refuse."""

    def __init__(self, refuse: dict[str, str] | None = None):
        self.is_running = True
        self.is_ready = True
        self.sent: list[str] = []
        self.refuse = refuse or {}
        self.stopped = False
        self.silent_link_s = None
        self.settled = asyncio.Event()

    def opening(self):
        """Turned on, but not connected yet."""
        self.is_ready = False
        return self

    def becomes_ready(self):
        self.is_ready = True
        self.settled.set()

    def fails(self):
        self.is_running = False
        self.settled.set()

    async def send_live(self, frame):
        if not self.is_ready:
            return False
        self.sent.append("live")
        return True

    async def wait_ready(self, timeout):
        if not self.is_ready:
            await asyncio.wait_for(self.settled.wait(), timeout)
        return self.is_ready

    def watch_for_silence(self, seconds):
        self.silent_link_s = seconds

    async def send_confirmed(self, name, frame):
        self.sent.append(name)
        if name in self.refuse:
            raise ble.CommandRefused(name, self.refuse[name])
        return True

    async def stop(self):
        self.stopped = True
        self.is_running = False


class _NoSecondLink:
    """Records every attempt to open a link: the handlers catch and log errors,
    so raising alone would not fail a test."""

    opened: list = []

    def __init__(self, *_a, **_kw):
        _NoSecondLink.opened.append(True)
        raise AssertionError("opened a second Bluetooth link while Connect held one")


def _machine_in_range():
    """The machine found, and any second link recorded, for the whole call."""
    from contextlib import ExitStack
    stack = ExitStack()
    stack.enter_context(patch("custom_components.xbloom._resolve_ble_device",
                              AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF"))))
    stack.enter_context(patch("xbloom.ble.XBloomBleClient", _NoSecondLink))
    return stack


async def _handlers_with(session, hass=None, client=_NoSecondLink):
    _NoSecondLink.opened = []
    hass = hass or _with_brewer_states(_make_hass(), _BREWER)
    entry = _Entry()
    with patch("custom_components.xbloom._resolve_ble_device",
               AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF"))), \
         patch("xbloom.ble.XBloomBleClient", client):
        handlers = await _setup_and_get_handlers(hass, entry)
    entry.runtime_data.live_session_listener = session
    return hass, entry, handlers


async def test_a_standalone_pour_goes_over_the_held_session():
    session = _Session()
    _, _, handlers = await _handlers_with(session)
    with patch("xbloom.ble.XBloomBleClient", _NoSecondLink):
        await handlers["brew_standalone"](MagicMock(data={}))
    assert session.sent == ["brew_standalone"]
    assert _NoSecondLink.opened == []


async def test_a_pour_the_machine_refuses_is_an_error():
    session = _Session(refuse={"brew_standalone": "no_water"})
    _, _, handlers = await _handlers_with(session)
    with patch("xbloom.ble.XBloomBleClient", _NoSecondLink):
        with pytest.raises(HomeAssistantError) as err:
            await handlers["brew_standalone"](MagicMock(data={}))
    assert (err.value.translation_domain, err.value.translation_key) == ("xbloom", "refused_no_water")


async def test_a_pour_refused_without_a_session_is_an_error_too():
    class _Refusing:
        def __init__(self, *_a, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def send_command(self, name, frame, **_kw):
            raise ble.CommandRefused(name, "machine_busy")

    _, _, handlers = await _handlers_with(None)
    with patch("custom_components.xbloom._resolve_ble_device",
               AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF"))), \
         patch("xbloom.ble.XBloomBleClient", _Refusing):
        with pytest.raises(HomeAssistantError) as err:
            await handlers["brew_standalone"](MagicMock(data={}))
    assert err.value.translation_key == "refused_machine_busy"


async def test_a_grind_goes_over_the_held_session():
    session = _Session()
    _, _, handlers = await _handlers_with(session)
    with patch("xbloom.ble.XBloomBleClient", _NoSecondLink):
        await handlers["grind"](MagicMock(data={"size": 50, "speed": 80, "seconds": 0}))
    assert session.sent == ["grind_enter", "grind_start", "grind_stop"]
    assert _NoSecondLink.opened == []


async def test_a_grind_the_machine_refuses_is_an_error():
    session = _Session(refuse={"grind_start": "machine_busy"})
    _, _, handlers = await _handlers_with(session)
    with patch("xbloom.ble.XBloomBleClient", _NoSecondLink):
        with pytest.raises(HomeAssistantError) as err:
            await handlers["grind"](MagicMock(data={"size": 50, "speed": 80, "seconds": 0}))
    assert err.value.translation_key == "refused_machine_busy"
    assert "grind_stop" not in session.sent


class _BrewingSession(_Session):
    """A held session that also carries a recipe brew."""

    async def send_brew(self, recipe):
        self.sent.append("brew")


def _frames_through_the_session():
    """Capture the handler a brew subscribes to, and hand frames to it."""
    handlers: list = []

    def _connect(_hass, _signal, handler):
        handlers.append(handler)
        return lambda: None

    return handlers, patch("custom_components.xbloom.ble_entities.async_dispatcher_connect", _connect)


def _fired(hass, name):
    return [c.args[1] for c in hass.bus.async_fire.call_args_list if c.args and c.args[0] == name]


async def test_a_recipe_brew_goes_over_the_held_session():
    # Closing the session to open a link of its own cost a disconnect, a
    # connect and a handshake before the first step.
    session = _BrewingSession()
    hass, entry, handlers = await _handlers_with(session, hass=_make_hass())
    frames, capture = _frames_through_the_session()
    with capture, _machine_in_range():
        await handlers["start_brew"](MagicMock(data={}))
        for _ in range(10):
            await asyncio.sleep(0)
        for frame in frames:
            await frame({"cmd": 40512})
        await entry.tasks[0]

    assert session.sent == ["brew"]
    assert session.is_running and not session.stopped
    assert _NoSecondLink.opened == []
    assert [e["outcome"] for e in _fired(hass, "xbloom_brew_completed")] == ["confirmed"]
    assert _fired(hass, "xbloom_connect_stopped") == []


async def test_connect_turned_off_mid_brew_lets_the_brew_go():
    # Turning Connect off means letting go of the machine: nothing more is
    # heard, no reconnect is tried, and the brew ends without an ending.
    session = _BrewingSession()
    session.stopped_on_purpose = True
    hass, entry, handlers = await _handlers_with(session, hass=_make_hass())
    frames, capture = _frames_through_the_session()
    with capture, _machine_in_range():
        await handlers["start_brew"](MagicMock(data={}))
        for _ in range(10):
            await asyncio.sleep(0)
        session.is_running = False
        await asyncio.wait_for(entry.tasks[0], timeout=5)

    assert _NoSecondLink.opened == []
    assert _fired(hass, "xbloom_brew_completed") == []
    assert len(_fired(hass, "xbloom_brew_timeout")) == 1


class _Reconnect:
    """The brew's own link, opened after the session dropped."""

    opened: list = []

    def __init__(self, *_a, on_event=None, **_kw):
        self.link_lost = False
        _Reconnect.opened.append(self)

    async def __aenter__(self):
        return self

    async def read_status_snapshot(self, timeout=3.0):
        return {"cmd": 40521, "system_status": 3, "ui_state": 35}

    async def wait_for_completion(self, timeout=600.0):
        return True

    async def disconnect(self):
        return None


async def test_a_session_that_drops_mid_brew_is_reconnected_to():
    # The machine brews on; the brew gets it back on a link of its own and
    # hears its end there.
    _Reconnect.opened = []
    session = _BrewingSession()
    session.stopped_on_purpose = False
    hass, entry, handlers = await _handlers_with(session, hass=_make_hass())
    frames, capture = _frames_through_the_session()
    with capture, \
         patch("custom_components.xbloom._resolve_ble_device",
               AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF"))), \
         patch("xbloom.ble.XBloomBleClient", _Reconnect):
        await handlers["start_brew"](MagicMock(data={}))
        for _ in range(10):
            await asyncio.sleep(0)
        session.is_running = False
        await asyncio.wait_for(entry.tasks[0], timeout=5)

    assert len(_Reconnect.opened) == 1
    [done] = _fired(hass, "xbloom_brew_completed")
    assert done["outcome"] == "confirmed"
    assert _fired(hass, "xbloom_brew_timeout") == []


def test_every_refusal_has_a_message_in_each_language():
    import json
    import pathlib

    from xbloom import spec

    root = pathlib.Path(__file__).parents[3] / "custom_components" / "xbloom"
    for name in ("strings.json", "translations/en.json", "translations/ar.json"):
        messages = json.loads((root / name).read_text())["exceptions"]
        for reason in set(spec.REPLY_REFUSALS.values()):
            assert messages[f"refused_{reason}"]["message"], (name, reason)


async def test_cancel_brew_goes_over_the_held_session():
    # Cancel Brew pressed with Connect on opened its own link, and the session
    # it tore down ended itself as a lost connection.
    session = _Session()
    _, _, handlers = await _handlers_with(session)
    with _machine_in_range():
        await handlers["stop_brew"](MagicMock(data={}))
    assert session.sent == ["stop_brew"]
    assert _NoSecondLink.opened == []


async def test_writing_a_slot_goes_over_the_held_session():
    session = _Session()
    hass, _, handlers = await _handlers_with(session, hass=_make_hass())
    with _machine_in_range():
        await handlers["write_slot"](MagicMock(data={"slot": "A", "recipe_name": "Test Recipe One"}))
    assert session.sent == ["write_slot"]
    assert _NoSecondLink.opened == []


async def test_a_status_refresh_goes_over_the_held_session():
    # The status reply comes once per handshake, so a session holds only the
    # readings it connected with. The refresh sends the handshake over the
    # session; a second link would tear it down.
    session = _Session()
    session.read_status_snapshot = AsyncMock(return_value={"cmd": 40521})
    _, _, handlers = await _handlers_with(session)
    with _machine_in_range():
        await handlers["refresh_status"](MagicMock(data={}))
    session.read_status_snapshot.assert_awaited_once()
    assert _NoSecondLink.opened == []


async def test_the_link_probe_leaves_a_held_session_alone():
    session = _Session()
    _, _, handlers = await _handlers_with(session)
    with _machine_in_range():
        await handlers["ble_connect"](MagicMock(data={}))
    assert _NoSecondLink.opened == []


class _PreparingSession(_BrewingSession):
    async def send_prepare(self, recipe):
        self.sent.append("prepare")

    async def send_start(self):
        self.sent.append("start")


async def _brew_after(session, prepare_data: dict, start_data: dict):
    hass, entry, handlers = await _handlers_with(session, hass=_make_hass())
    frames, capture = _frames_through_the_session()
    with capture, _machine_in_range():
        if prepare_data is not None:
            # What the preparer runs for the dashboard's picks.
            await entry.runtime_data.preparer._prepare(prepare_data)
        await handlers["start_brew"](MagicMock(data=start_data))
        for _ in range(10):
            await asyncio.sleep(0)
        for frame in frames:
            await frame({"cmd": 40512})
        await entry.tasks[0]
    return handlers, entry


async def test_a_prepared_recipe_starts_with_execute_alone():
    session = _PreparingSession()
    await _brew_after(session, {"dose": 15}, {"dose": 15})
    assert session.sent == ["prepare", "start"]


async def test_different_settings_send_the_whole_brew():
    # What was prepared is not what is being started, so it cannot be used.
    session = _PreparingSession()
    await _brew_after(session, {"dose": 15}, {"dose": 18})
    assert session.sent == ["prepare", "brew"]


async def test_a_preparation_is_used_once():
    session = _PreparingSession()
    handlers, entry = await _brew_after(session, {"dose": 15}, {"dose": 15})
    frames, capture = _frames_through_the_session()
    with capture, _machine_in_range():
        await handlers["start_brew"](MagicMock(data={"dose": 15}))
        for _ in range(10):
            await asyncio.sleep(0)
        for frame in frames:
            await frame({"cmd": 40512})
        await entry.tasks[-1]
    assert session.sent == ["prepare", "start", "brew"]


async def test_a_preparation_waits_for_the_session_it_turned_on_to_be_ready():
    # The session takes the link before it subscribes to the machine's
    # replies and sends its handshake; a recipe sent in between races both.
    session = _PreparingSession().opening()
    _hass, entry, _handlers = await _handlers_with(None, hass=_make_hass())

    async def _hold_link():
        entry.runtime_data.live_session_listener = session

    entry.runtime_data.preparer.async_hold_link = _hold_link
    with _machine_in_range():
        task = asyncio.ensure_future(entry.runtime_data.preparer._prepare({"dose": 15}))
        for _ in range(10):
            await asyncio.sleep(0)
        assert session.sent == [], "nothing is sent before the session is ready"
        session.becomes_ready()
        await asyncio.wait_for(task, timeout=2)
    assert session.sent == ["prepare"]


async def test_picks_changed_while_connect_is_opening_wait_for_it_too():
    # The first pick turned Connect on; the next one, half a second later,
    # took it for ready and failed, and nothing prepared the recipe again.
    session = _PreparingSession().opening()
    _hass, entry, _handlers = await _handlers_with(session, hass=_make_hass())
    prepare = entry.runtime_data.preparer._prepare
    with _machine_in_range():
        first = asyncio.ensure_future(prepare({"dose": 15}))
        await asyncio.sleep(0)
        first.cancel()
        second = asyncio.ensure_future(prepare({"dose": 16}))
        for _ in range(10):
            await asyncio.sleep(0)
        assert session.sent == [] and not second.done()
        session.becomes_ready()
        await asyncio.wait_for(second, timeout=2)
    assert session.sent == ["prepare"]


async def test_a_session_that_fails_to_open_ends_the_preparation():
    session = _PreparingSession().opening()
    _hass, entry, _handlers = await _handlers_with(session, hass=_make_hass())
    with _machine_in_range():
        task = asyncio.ensure_future(entry.runtime_data.preparer._prepare({"dose": 15}))
        for _ in range(10):
            await asyncio.sleep(0)
        session.fails()
        with pytest.raises(HomeAssistantError) as err:
            await asyncio.wait_for(task, timeout=2)
    assert err.value.translation_key == "machine_unreachable"
    assert err.value.not_prepared["reason"] == "machine_not_found"
    assert session.sent == []


@pytest.mark.parametrize(("service", "data", "first"), [
    ("grind", {"size": 50, "speed": 100, "seconds": 0}, "grind_enter"),
    ("brew_standalone", {}, "brew_standalone"),
    ("stop_brew", {}, "stop_brew"),
    ("brew_pause", {}, "live"),
    ("tare", {}, "live"),
])
async def test_a_command_while_connect_is_opening_waits_for_it(service, data, first):
    session = _Session().opening()
    _hass, _entry, handlers = await _handlers_with(session)
    with _machine_in_range():
        task = asyncio.ensure_future(handlers[service](MagicMock(data=data)))
        for _ in range(10):
            await asyncio.sleep(0)
        assert session.sent == [] and not task.done()
        session.becomes_ready()
        await asyncio.wait_for(task, timeout=5)
    assert session.sent[0] == first
    assert _NoSecondLink.opened == []


async def test_connect_turned_on_as_a_brew_starts_is_waited_for():
    # The start found no session; one was opening by the time the brew ran.
    session = _PreparingSession().opening()
    hass, entry, handlers = await _handlers_with(None, hass=_make_hass())
    frames, capture = _frames_through_the_session()
    with capture, _machine_in_range():
        await handlers["start_brew"](MagicMock(data={"dose": 15}))
        entry.runtime_data.live_session_listener = session
        for _ in range(10):
            await asyncio.sleep(0)
        assert session.sent == [] and not entry.tasks[0].done()
        session.becomes_ready()
        for _ in range(10):
            await asyncio.sleep(0)
        for frame in frames:
            await frame({"cmd": 40512})
        await asyncio.wait_for(entry.tasks[0], 2)
    assert session.sent == ["brew"]
    assert _NoSecondLink.opened == []
    assert _fired(hass, "xbloom_brew_failed") == []


async def test_what_the_machine_already_holds_is_not_sent_again():
    # The assistant sets the recipe, the sliders and the bag; the bag's change
    # arriving after the preparation started asked for a second, identical one.
    session = _PreparingSession()
    _hass, entry, _handlers = await _handlers_with(session, hass=_make_hass())
    with _machine_in_range():
        await entry.runtime_data.preparer._prepare({"dose": 15})
        await entry.runtime_data.preparer._prepare({"dose": 15})
        await entry.runtime_data.preparer._prepare({"dose": 16})
    assert session.sent == ["prepare", "prepare"]


async def test_a_link_failing_mid_preparation_is_a_readable_error():
    # A Bluetooth error reached the caller as an internal server error.
    from homeassistant.exceptions import HomeAssistantError

    session = _PreparingSession()

    async def _fails(recipe):
        raise OSError("GATT Protocol Error")

    session.send_prepare = _fails
    _hass, entry, _handlers = await _handlers_with(session, hass=_make_hass())
    with _machine_in_range(), pytest.raises(HomeAssistantError) as err:
        await entry.runtime_data.preparer._prepare({"dose": 15})
    assert err.value.translation_key == "recipe_not_prepared"


async def test_what_was_sent_is_handed_back_with_what_differs_from_the_recipe():
    # The preparer announces it once the picks settle; a second identical
    # preparation sends nothing and hands back nothing new.
    session = _PreparingSession()
    _hass, entry, _handlers = await _handlers_with(session, hass=_make_hass())
    with _machine_in_range():
        first = await entry.runtime_data.preparer._prepare({"dose": 15})
        second = await entry.runtime_data.preparer._prepare({"dose": 15})
    assert first == {
        "recipe_name": "Test Recipe One", "changes": {
            # The recipe says no ratio, so its own 60 ml is what the dose scales.
            "dose": {"saved": 20, "now": 15.0}, "water": {"saved": 60, "now": 45}},
    }
    assert second is None


async def test_a_recipe_the_machine_refused_is_not_announced():
    session = _PreparingSession()

    async def _refuses(recipe):
        raise ble.CommandRefused("recipe", "machine_busy")

    session.send_prepare = _refuses
    hass, entry, _handlers = await _handlers_with(session, hass=_make_hass())
    with _machine_in_range(), pytest.raises(HomeAssistantError):
        await entry.runtime_data.preparer._prepare({"dose": 15})
    assert _fired(hass, "xbloom_recipe_prepared") == []


async def test_a_recipe_the_machine_refused_says_why():
    # A recipe picked on the dashboard has no caller to raise to; its failure
    # is announced as its arrival would have been.
    session = _PreparingSession()

    async def _refuses(recipe):
        raise ble.CommandRefused("recipe", "machine_busy")

    session.send_prepare = _refuses
    _hass, entry, _handlers = await _handlers_with(session, hass=_make_hass())
    with _machine_in_range(), pytest.raises(HomeAssistantError) as err:
        await entry.runtime_data.preparer._prepare({"dose": 15})
    # The preparer announces it, if it is still so once the picks settle.
    assert err.value.not_prepared == {"reason": "machine_busy", "recipe_name": "Test Recipe One"}


class _LateStartSession(_PreparingSession):
    """Execute's answer does not come in time; the machine may start anyway."""

    async def send_start(self):
        self.sent.append("start")
        raise ble.CommandUnanswered("execute")


async def _late_start(start_frames: bool):
    session = _LateStartSession()
    hass, entry, handlers = await _handlers_with(session, hass=_make_hass())
    frames, capture = _frames_through_the_session()
    with capture, _machine_in_range(), patch("custom_components.xbloom.EXECUTE_LATE_S", 0.2):
        await entry.runtime_data.preparer._prepare({"dose": 15})
        await handlers["start_brew"](MagicMock(data={"dose": 15}))
        for _ in range(10):
            await asyncio.sleep(0)
        if start_frames:
            for frame in frames:
                await frame({"cmd": 40502})
            for _ in range(10):
                await asyncio.sleep(0)
            for frame in frames:
                await frame({"cmd": 40512})
        await asyncio.wait_for(entry.tasks[0], timeout=5)
    return hass


async def test_a_start_answered_late_that_runs_is_followed_as_started():
    # The answer to execute came after the wait ran out and the grinder
    # started a second later; the brew was declared not started.
    hass = await _late_start(start_frames=True)
    assert _fired(hass, "xbloom_brew_failed") == []
    assert len(_fired(hass, "xbloom_brew_started")) == 1
    assert [e["outcome"] for e in _fired(hass, "xbloom_brew_completed")] == ["confirmed"]


async def test_a_start_that_never_shows_itself_still_fails():
    hass = await _late_start(start_frames=False)
    assert [e["reason"] for e in _fired(hass, "xbloom_brew_failed")] == ["no_reply"]
    assert _fired(hass, "xbloom_brew_started") == []


async def test_a_refresh_while_connect_is_still_connecting_does_nothing():
    # Its own handshake brings the status reply as it connects.
    session = _Session()
    session.read_status_snapshot = AsyncMock(side_effect=RuntimeError("no session holds the link"))
    _, _, handlers = await _handlers_with(session)
    with _machine_in_range():
        await handlers["refresh_status"](MagicMock(data={}))
    assert _NoSecondLink.opened == []
