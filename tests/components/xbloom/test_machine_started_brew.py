"""A prepared recipe started with the machine's own button is followed.

The machine shows a prepared recipe on its recipe screen (activity 31), and its
button starts it with 40502 — the frame a start from Home Assistant produces
too. Nothing of Home Assistant's ran for that brew: no "started preparing"
announcement, no completion, no record, and Pause and Cancel had no brew to act
on. Now such a brew is followed as if Home Assistant had started it, with
nothing sent to the machine.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.exceptions import HomeAssistantError

from xbloom import ble

from custom_components.xbloom.ble_entities import signal_event

from . import test_brew_completion_contract as contract
from .test_brew_completion_contract import _Entry, _make_hass, _setup_and_get_handlers
from .test_held_session import _PreparingSession, _fired, _frames_through_the_session, _machine_in_range

RECIPE_SCREEN = {"cmd": 8023, "activity": 31}
BUTTON = {"cmd": 40502}


async def _rig():
    hass = _make_hass()
    tasks: list[asyncio.Task] = []

    def _create_task(coro, *_a, **_kw):
        task = asyncio.get_event_loop().create_task(coro)
        tasks.append(task)
        return task

    hass.async_create_task = _create_task
    entry = _Entry()
    followers: list = []

    def _connect(_hass, signal, handler):
        if signal == signal_event(entry.entry_id):
            followers.append(handler)
        return lambda: None

    with patch("custom_components.xbloom.async_dispatcher_connect", _connect), _machine_in_range():
        handlers = await _setup_and_get_handlers(hass, entry)
    session = _PreparingSession()
    entry.runtime_data.live_session_listener = session
    return hass, entry, handlers, session, followers, tasks


def _hear(followers, *frames):
    for frame in frames:
        for follow in followers:
            follow(frame)


async def _settle():
    for _ in range(20):
        await asyncio.sleep(0)


async def test_the_button_on_a_prepared_recipe_is_followed_without_sending_anything():
    hass, entry, _handlers, session, followers, tasks = await _rig()
    frames, capture = _frames_through_the_session()
    with capture, _machine_in_range():
        await entry.runtime_data.preparer._prepare({"dose": 15})
        _hear(followers, RECIPE_SCREEN, BUTTON)
        await _settle()
        assert [e["recipe_name"] for e in _fired(hass, "xbloom_brew_started")] == ["Test Recipe One"]
        _hear(followers, {"cmd": 8023, "activity": 1})
        assert entry.runtime_data.brew_grinds is True
        for frame in frames:
            await frame({"cmd": 40512})
        await asyncio.gather(*tasks)
        await entry.tasks[0]

    assert session.sent == ["prepare"]
    assert [e["outcome"] for e in _fired(hass, "xbloom_brew_completed")] == ["confirmed"]


async def test_the_button_is_followed_once():
    hass, entry, _handlers, _session, followers, tasks = await _rig()
    with _machine_in_range():
        await entry.runtime_data.preparer._prepare({"dose": 15})
        _hear(followers, RECIPE_SCREEN, BUTTON, BUTTON)
        await _settle()
    assert len(tasks) == 1
    for task in (*tasks, *entry.tasks):
        task.cancel()


async def test_nothing_is_followed_without_a_prepared_recipe():
    _hass, _entry, _handlers, _session, followers, tasks = await _rig()
    _hear(followers, RECIPE_SCREEN, BUTTON)
    await _settle()
    assert tasks == []


async def test_a_grinder_start_off_the_recipe_screen_is_not_the_button():
    # The standalone grinder, or a brew Home Assistant is already running.
    _hass, entry, _handlers, _session, followers, tasks = await _rig()
    with _machine_in_range():
        await entry.runtime_data.preparer._prepare({"dose": 15})
        _hear(followers, {"cmd": 8023, "activity": 2}, BUTTON)
        await _settle()
    assert tasks == []


async def test_a_start_from_home_assistant_is_not_followed_a_second_time():
    hass, entry, handlers, session, followers, tasks = await _rig()
    frames, capture = _frames_through_the_session()
    with capture, _machine_in_range():
        await entry.runtime_data.preparer._prepare({"dose": 15})
        await handlers["start_brew"](MagicMock(data={"dose": 15}))
        await _settle()
        _hear(followers, RECIPE_SCREEN, BUTTON)
        await _settle()
        for frame in frames:
            await frame({"cmd": 40512})
        await entry.tasks[0]

    assert [t for t in tasks if t.get_coro().__name__ == "_start_brew"] == []
    assert session.sent == ["prepare", "start"]
    assert len(_fired(hass, "xbloom_brew_started")) == 1


async def test_a_brew_from_the_machines_own_slots_is_announced_without_a_name():
    # Nothing prepared: the machine brews a recipe Home Assistant never sent.
    hass, _entry, _handlers, _session, followers, tasks = await _rig()
    _hear(followers, {"cmd": 8023, "activity": 65}, BUTTON, BUTTON)
    await _settle()
    assert tasks == []
    assert _fired(hass, "xbloom_machine_brew_started") == [{}]


async def test_a_followed_brew_is_not_also_announced_as_a_slot_brew():
    hass, entry, _handlers, _session, followers, tasks = await _rig()
    with _machine_in_range():
        await entry.runtime_data.preparer._prepare({"dose": 15})
        _hear(followers, RECIPE_SCREEN, BUTTON, BUTTON)
        await _settle()
    assert _fired(hass, "xbloom_machine_brew_started") == []
    for task in (*tasks, *entry.tasks):
        task.cancel()


LOW = {"cmd": 40522, "water_enough": 0}
WATER_SCREEN = {"cmd": 8023, "activity": 12}


@pytest.mark.parametrize("tea", [False, True])
async def test_a_prepared_recipe_refused_at_the_button_is_a_failed_start(tea):
    # Home Assistant sent nothing for this start, so no refusal reaches it: the
    # machine answers the button with the low-water switch and its water screen.
    recipe = {"cup_type": 4, "dose_g": 5} if tea else {}
    with patch.dict(contract._RECIPE, recipe), _machine_in_range():
        hass, entry, _handlers, _session, followers, tasks = await _rig()
        await entry.runtime_data.preparer._prepare({} if tea else {"dose": 15})
        assert entry.runtime_data.brew_grinds is (not tea)
        _hear(followers, RECIPE_SCREEN, LOW, WATER_SCREEN)
        await _settle()
    [failed] = _fired(hass, "xbloom_brew_failed")
    assert failed["reason"] == "no_water"
    assert failed["recipe_name"] == "Test Recipe One"
    assert failed["water_needed_ml"] > 0
    assert failed.get("is_tea") is (True if tea else None)
    assert tasks == []


@pytest.mark.parametrize("end", ["cancel", "reconnect", 1, 65])
async def test_a_cancelled_tea_or_a_new_connection_leaves_no_tea_on_a_slot_refusal(end):
    with patch.dict(contract._RECIPE, cup_type=4, dose_g=5), _machine_in_range():
        hass, entry, handlers, session, followers, _tasks = await _rig()
        await handlers["prepare_brew"](MagicMock(data={}))
        assert session.sent == ["prepare"]
        if end == "cancel":
            await handlers["cancel_preparation"](MagicMock(data={}))
            assert session.sent == ["prepare", "quit_recipe"]
        elif end == "reconnect":
            entry.runtime_data.live_session_listener = _PreparingSession()
        else:
            assert entry.runtime_data.preparer.ready
            _hear(followers, RECIPE_SCREEN, {"cmd": 8023, "activity": end})
            assert not entry.runtime_data.preparer.ready
        _hear(followers, RECIPE_SCREEN, LOW, WATER_SCREEN)
        assert _fired(hass, "xbloom_brew_failed") == [{"reason": "no_water", "recipe_name": None}]
        if end in (1, 65):
            await handlers["prepare_brew"](MagicMock(data={}))
            assert session.sent == ["prepare", "prepare"]


async def test_a_refusal_at_the_button_without_a_prepared_recipe_has_no_name():
    hass, _entry, _handlers, _session, followers, _tasks = await _rig()
    _hear(followers, RECIPE_SCREEN, LOW, WATER_SCREEN)
    await _settle()
    assert _fired(hass, "xbloom_brew_failed") == [{"reason": "no_water", "recipe_name": None}]


async def test_the_water_screen_mid_brew_is_not_a_refused_start():
    hass, _entry, _handlers, _session, followers, _tasks = await _rig()
    _hear(followers, {"cmd": 8023, "activity": 35}, LOW, WATER_SCREEN)
    await _settle()
    assert _fired(hass, "xbloom_brew_failed") == []


class _RefusingStart(_PreparingSession):
    async def send_start(self):
        self.sent.append("start")
        raise ble.CommandRefused("execute", "no_water")


async def test_a_start_from_home_assistant_refused_for_water_is_reported_once():
    # Home Assistant's own start hears the refusal and reports it; the water
    # screen the machine shows next is that same refusal, not a second one.
    hass, entry, handlers, _session, followers, _tasks = await _rig()
    entry.runtime_data.live_session_listener = _RefusingStart()
    with _machine_in_range():
        await entry.runtime_data.preparer._prepare({"dose": 15})
        _hear(followers, RECIPE_SCREEN)
        await handlers["start_brew"](MagicMock(data={"dose": 15}))
        await _settle()
        _hear(followers, LOW, WATER_SCREEN)
        await _settle()
    assert [e["reason"] for e in _fired(hass, "xbloom_brew_failed")] == ["no_water"]


async def test_the_started_brew_carries_its_pour_plan():
    # Brew Stage tells a pour's end from it, so a prepared brew the button
    # started gets its waits and countdown like one Home Assistant started.
    hass, entry, _handlers, session, followers, tasks = await _rig()
    frames, capture = _frames_through_the_session()
    with capture, _machine_in_range():
        await entry.runtime_data.preparer._prepare({"dose": 15})
        _hear(followers, RECIPE_SCREEN, BUTTON)
        await _settle()
        started = _fired(hass, "xbloom_brew_started")
        for frame in frames:
            await frame({"cmd": 40512})
        await asyncio.gather(*tasks)
        await entry.tasks[0]

    # The plan is the recipe as sent, after the prepare step scaled it.
    [pour] = started[0]["pours"]
    assert (pour["water_ml"], pour["wait_s"]) == (started[0]["recipe_water_ml"], 0)


async def test_the_entities_hear_that_the_brew_is_followed_not_that_one_started():
    _hass, entry, _handlers, _session, followers, tasks = await _rig()
    phases = []
    frames, capture = _frames_through_the_session()
    with capture, _machine_in_range(), patch(
        "homeassistant.helpers.dispatcher.async_dispatcher_send",
        lambda _hass, signal, *args: phases.extend(args) if "brewlife" in signal else None,
    ):
        await entry.runtime_data.preparer._prepare({"dose": 15})
        _hear(followers, RECIPE_SCREEN, BUTTON)
        await _settle()
        for frame in frames:
            await frame({"cmd": 40512})
        await asyncio.gather(*tasks)
        await entry.tasks[0]
    assert phases == ["followed", "ended"]


async def test_a_link_that_cannot_be_read_is_not_a_recipe_left_unpicked():
    hass, entry, handlers, *_ = await _rig()
    client = entry.runtime_data.client
    client.get_recipe_by_share_id = AsyncMock(side_effect=ValueError("gone"))
    client.share_id_from_url = MagicMock(return_value="1")
    with _machine_in_range():
        await handlers["start_brew"](MagicMock(data={"share_id": "1"}))
        assert [e["reason"] for e in _fired(hass, "xbloom_brew_failed")] == ["share_link_unreadable"]
        with pytest.raises(HomeAssistantError) as refused:
            await entry.runtime_data.preparer._prepare({"share_id": "1"})
    assert refused.value.translation_key == "share_link_unreadable"
