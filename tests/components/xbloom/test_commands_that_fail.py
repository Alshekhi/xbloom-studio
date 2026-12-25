"""A command that did not reach the machine is an error, and a brew is said to have
stopped only once the machine was told to stop."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.exceptions import HomeAssistantError

from xbloom import ble
from .test_brew_completion_contract import (
    _Entry, _FakeBle, _make_hass, _setup_and_get_handlers,
)
from .test_held_session import _Session, _handlers_with


class _Link(_FakeBle):
    """Links in the order they are opened; `fails[i]` says how link i fails: an error (True), "silent", "refused", "hangs", or "home": refused once it is already home."""

    fails: list = []
    sent: list[tuple[int, str]] = []

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.number = len(_FakeBle.instances) - 1

    async def send_command(self, name, frame, **_kw):
        how = self.fails[self.number] if self.number < len(self.fails) else False
        if how == "refused":
            raise ble.CommandRefused(name, "machine_busy")
        if how == "home":
            for activity in (34, 1):
                await self.on_event({"cmd": 8023, "activity": activity})
            raise ble.CommandRefused(name, "machine_busy")
        if how == "hangs":
            await asyncio.Event().wait()
        if how is True:
            raise OSError("GATT Protocol Error")
        self.sent.append((self.number, name))
        return how != "silent"


@pytest.fixture(autouse=True)
def _reset():
    _Link.fails, _Link.sent, _FakeBle.instances, _FakeBle.enjoy = [], [], [], False
    with patch("custom_components.xbloom.STOP_LATE_S", 0.01):
        yield
    _FakeBle.instances, _FakeBle.enjoy = [], True


def _found():
    return patch("custom_components.xbloom._resolve_ble_device",
                 AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF")))


async def _settle():
    for _ in range(8):
        await asyncio.sleep(0)


def _events(hass):
    return [(c.args[0], c.args[1]) for c in hass.bus.async_fire.call_args_list
            if c.args[0].startswith("xbloom_brew_") and c.args[0] != "xbloom_brew_started"]


async def _stop_a_brew(fails):
    _Link.fails = fails
    hass, entry = _make_hass(), _Entry()
    error = None
    with _found(), patch("xbloom.ble.XBloomBleClient", _Link):
        handlers = await _setup_and_get_handlers(hass, entry)
        await handlers["start_brew"](MagicMock(data={"context": "c"}))
        await _settle()
        try:
            await handlers["stop_brew"](MagicMock(data={}))
        except HomeAssistantError as err:
            error = err.translation_key
        await _settle()
    if fails[:1] == ["refused"]:
        assert not entry.tasks[0].done(), "it brews on, and is still followed"
        entry.tasks[0].cancel()
    else:
        assert entry.tasks[0].done()
    return _events(hass), error


async def test_cancel_goes_over_the_brew_s_own_link():
    events, error = await _stop_a_brew([])
    assert _Link.sent == [(0, "stop_brew")], "no second link, and sent before letting go"
    assert error is None
    [(name, data)] = events
    assert (name, data["by"], data["context"]) == ("xbloom_brew_stopped", "home_assistant", "c")


async def test_cancel_takes_another_link_when_the_brew_s_is_dead():
    events, error = await _stop_a_brew([True])
    assert (_Link.sent, error) == ([(1, "stop_brew")], None)
    assert [name for name, _ in events] == ["xbloom_brew_stopped"]


async def test_a_cancel_the_machine_never_got_is_an_error_and_not_a_stop():
    events, error = await _stop_a_brew([True, True])
    assert error == "connection_failed"
    [(name, data)] = events
    assert (name, data["reason"], data["context"]) == ("xbloom_brew_timeout", "stop_failed", "c")


@pytest.mark.parametrize("service, data", [
    ("tare", {}), ("brew_pause", {}), ("brew_resume", {}), ("grind", {"seconds": 0}),
])
async def test_a_command_that_did_not_go_out_is_an_error(service, data):
    _Link.fails = [True]
    hass, entry = _make_hass(), _Entry()
    with _found(), patch("xbloom.ble.XBloomBleClient", _Link):
        handlers = await _setup_and_get_handlers(hass, entry)
        with pytest.raises(HomeAssistantError) as err:
            await handlers[service](MagicMock(data=data))
    assert err.value.translation_key == "connection_failed"


async def test_two_starts_at_once_are_one_brew():
    # The second arrives while the first still waits for a preparation.
    hass, entry = _make_hass(), _Entry()
    with _found(), patch("xbloom.ble.XBloomBleClient", _Link), \
         patch.object(_Link, "brew", AsyncMock()) as brew:
        handlers = await _setup_and_get_handlers(hass, entry)
        gate = asyncio.Event()
        entry.runtime_data.preparer.async_settled = gate.wait
        starts = [asyncio.ensure_future(handlers["start_brew"](MagicMock(data={}))) for _ in range(2)]
        await _settle()
        gate.set()
        first, second = await asyncio.gather(*starts)
        await _settle()
        assert brew.await_count == 1 and len(entry.tasks) == 1
        assert first["run_id"] and second == {"run_id": None, "duplicate": True}
        entry.tasks[0].cancel()


async def _grind(session, seconds):
    _, _, handlers = await _handlers_with(session)
    return asyncio.ensure_future(handlers["grind"](MagicMock(data={"seconds": seconds})))


async def test_an_interrupted_grind_is_still_stopped():
    session = _Session()
    task = await _grind(session, 60)
    await _settle()
    assert session.sent == ["grind_enter", "grind_start"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert session.sent[-1] == "grind_stop"


async def test_a_grind_whose_start_got_no_answer_is_stopped():
    session = _Session()
    send = session.send_confirmed

    async def lost(name, frame, **kw):
        await send(name, frame, **kw)
        if name == "grind_start":
            raise OSError("link lost")
        return True

    session.send_confirmed = lost
    with pytest.raises(HomeAssistantError):
        await (await _grind(session, 0))
    assert session.sent == ["grind_enter", "grind_start", "grind_stop"]


async def test_connect_turned_off_mid_brew_says_so():
    from .test_held_session import _BrewingSession, _machine_in_range

    session = _BrewingSession()
    hass, entry, handlers = await _handlers_with(session, hass=_make_hass())
    with _machine_in_range():
        await handlers["start_brew"](MagicMock(data={}))
        await _settle()
        session.stopped_on_purpose, session.is_running = True, False
        await asyncio.wait_for(entry.tasks[0], 3)
    [(name, data)] = _events(hass)
    assert (name, data["reason"]) == ("xbloom_brew_timeout", "connect_off")


async def test_a_stop_nothing_answered_goes_over_another_link():
    # A write to a link that died quietly raises nothing.
    events, error = await _stop_a_brew(["silent"])
    assert _Link.sent == [(0, "stop_brew")] * 3 + [(1, "stop_brew")]
    assert ([name for name, _ in events], error) == (["xbloom_brew_stopped"], None)


async def test_a_stop_nothing_ever_answered_is_an_error():
    events, error = await _stop_a_brew(["silent", "silent"])
    assert ([d.get("reason") for _, d in events], error) == (["stop_failed"], "connection_failed")


async def test_a_stop_the_machine_refuses_changes_nothing():
    assert await _stop_a_brew(["refused"]) == ([], "refused_machine_busy")


@pytest.mark.parametrize("fails, endings", [(["hangs"], []), ([True, "hangs"], ["xbloom_brew_timeout"])])
async def test_an_interrupted_stop_leaves_one_ending_or_the_brew_followed(fails, endings):
    _Link.fails = fails
    hass, entry = _make_hass(), _Entry()
    with _found(), patch("xbloom.ble.XBloomBleClient", _Link), \
         patch("custom_components.xbloom.BREW_STOP_GRACE_S", 0.05):
        handlers = await _setup_and_get_handlers(hass, entry)
        await handlers["start_brew"](MagicMock(data={}))
        await _settle()
        stop = asyncio.ensure_future(handlers["stop_brew"](MagicMock(data={})))
        await _settle()
        stop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stop
        assert [name for name, _ in _events(hass)] == endings
        if not endings:
            # Still followed, and not marked as cancelled from here: a stop at
            # the machine is the machine's.
            await _FakeBle.instances[0].on_event({"cmd": 8023, "activity": 34})
            await _FakeBle.instances[0].on_event({"cmd": 8023, "activity": 1})
            await asyncio.wait_for(entry.tasks[0], 3)
            assert [d["by"] for _, d in _events(hass)] == ["machine"]


async def test_a_stop_refused_by_a_machine_already_home_is_a_stop():
    events, error = await _stop_a_brew(["home"])
    assert ([d["by"] for _, d in events], error) == (["home_assistant"], None)


async def test_a_cancel_calls_off_a_start_still_waiting():
    hass, entry = _make_hass(), _Entry()
    with _found(), patch("xbloom.ble.XBloomBleClient", _Link):
        handlers = await _setup_and_get_handlers(hass, entry)
        gate = asyncio.Event()
        entry.runtime_data.preparer.async_settled = gate.wait
        start = asyncio.ensure_future(handlers["start_brew"](MagicMock(data={})))
        await _settle()
        await handlers["stop_brew"](MagicMock(data={}))
        gate.set()
        run_id = (await start)["run_id"]
        await _settle()
    assert entry.tasks == [] and _Link.sent == [], "no stop for a machine that was sent nothing"
    [(name, data)] = _events(hass)
    assert (name, data["by"], data["ground"], data["run_id"]) == (
        "xbloom_brew_stopped", "home_assistant", False, run_id)


async def test_a_brew_cancelled_before_the_machine_took_it_has_an_ending():
    hass, entry = _make_hass(), _Entry()
    with _found(), patch("xbloom.ble.XBloomBleClient", _Link), \
         patch.object(_Link, "brew", lambda self, recipe: asyncio.Event().wait()):
        handlers = await _setup_and_get_handlers(hass, entry)
        await handlers["start_brew"](MagicMock(data={}))
        await _settle()
        await handlers["stop_brew"](MagicMock(data={}))
    assert [name for name, _ in _events(hass)] == ["xbloom_brew_stopped"]


async def test_a_dead_connect_session_is_closed_for_the_stop_to_take_a_link():
    from .test_held_session import _BrewingSession, _machine_in_range

    session = _BrewingSession()
    hass, entry, handlers = await _handlers_with(session, hass=_make_hass())
    session.send_confirmed = AsyncMock(return_value=False)
    hass.services.async_call = AsyncMock()
    with _machine_in_range(), patch("xbloom.ble.XBloomBleClient", _Link):
        await handlers["start_brew"](MagicMock(data={}))
        await _settle()
        await handlers["stop_brew"](MagicMock(data={}))
    assert session.stopped and _Link.sent == [(0, "stop_brew")]
    # Through the switch, which would otherwise still show Connect on.
    assert ("switch", "turn_off") in [c.args[:2] for c in hass.services.async_call.await_args_list]
    assert [name for name, _ in _events(hass)] == ["xbloom_brew_stopped"]


async def test_a_grind_whose_link_died_is_stopped_over_another():
    class Dying(_Link):
        async def send_command(self, name, frame, **kw):
            if self.number == 0 and name == "grind_stop":
                raise OSError("link lost")
            return await super().send_command(name, frame, **kw)

    hass, entry = _make_hass(), _Entry()
    with _found(), patch("xbloom.ble.XBloomBleClient", Dying):
        handlers = await _setup_and_get_handlers(hass, entry)
        with pytest.raises(HomeAssistantError):
            await handlers["grind"](MagicMock(data={"seconds": 0}))
    assert _Link.sent == [(0, "grind_enter"), (0, "grind_start"), (1, "grind_stop")]


async def test_the_machine_going_home_is_an_answer_to_the_stop():
    hass, entry = _make_hass(), _Entry()
    _Link.fails = ["silent"]
    with _found(), patch("xbloom.ble.XBloomBleClient", _Link), \
         patch("custom_components.xbloom.STOP_LATE_S", 5):
        handlers = await _setup_and_get_handlers(hass, entry)
        await handlers["start_brew"](MagicMock(data={}))
        await _settle()
        stop = asyncio.ensure_future(handlers["stop_brew"](MagicMock(data={})))
        await _settle()
        for activity in (34, 1):
            await _FakeBle.instances[0].on_event({"cmd": 8023, "activity": activity})
        await asyncio.wait_for(stop, 2)
    assert len(_FakeBle.instances) == 1
    assert [(name, data["by"]) for name, data in _events(hass)] == [("xbloom_brew_stopped", "home_assistant")]


async def test_a_brew_that_never_reached_the_machine_is_simply_cancelled():
    class Connecting(_Link):
        async def __aenter__(self):
            await asyncio.Event().wait()

    hass, entry = _make_hass(), _Entry()
    with _found(), patch("xbloom.ble.XBloomBleClient", Connecting):
        handlers = await _setup_and_get_handlers(hass, entry)
        await handlers["start_brew"](MagicMock(data={}))
        await _settle()
        await handlers["stop_brew"](MagicMock(data={}))
    assert [name for name, _ in _events(hass)] == ["xbloom_brew_stopped"]
    assert len(_FakeBle.instances) == 1, "nothing to stop on the machine"


async def test_a_grind_whose_stop_nothing_answered_is_stopped_over_another_link():
    # The link died quietly while it ground: the grinder is still on.
    class Quiet(_Link):
        async def send_command(self, name, frame, **kw):
            await super().send_command(name, frame, **kw)
            return not (self.number == 0 and name == "grind_stop")

    hass, entry = _make_hass(), _Entry()
    with _found(), patch("xbloom.ble.XBloomBleClient", Quiet):
        handlers = await _setup_and_get_handlers(hass, entry)
        with pytest.raises(HomeAssistantError):
            await handlers["grind"](MagicMock(data={"seconds": 0}))
    assert _Link.sent[-4:] == [(0, "grind_stop")] * 3 + [(1, "grind_stop")]
