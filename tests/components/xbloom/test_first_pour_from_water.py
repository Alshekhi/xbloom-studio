"""The first pour of a brew Home Assistant started, told by the water.

On a poor link the machine's frame for the first pour can be lost. The water it
counts from the first pour on still arrives, so water poured before any pour
frame is the first pour under way: everything that follows the pours (the
status, the stage, the announcements) is told it then, not at the second pour.
"""
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.xbloom.ble_entities import signal_event

from .test_brew_completion_contract import (
    _RECIPE,
    _Entry,
    _FakeBle,
    _make_hass,
    _setup_and_get_handlers,
)

BLOOM_1 = {"cmd": 40510, "pour_index": 0}
BLOOM_2 = {"cmd": 40510, "pour_index": 1}
START = {"cmd": 40502}


def _water(ml):
    return {"cmd": 40523, "water_ml": ml}


async def _brew(*frames):
    """The frames passed on to the entities while a brew sends these."""

    class _Brewing(_FakeBle):
        async def brew(self, recipe):
            for frame in frames:
                await self.on_event(frame)

    hass, entry = _make_hass(), _Entry()
    _Brewing.hass = hass
    seen = []

    def _send(_hass, signal, *payload):
        if signal == signal_event("test_entry"):
            seen.append(payload[0])

    with patch.dict(_RECIPE, {"pours": [{"volume_ml": 60}] * 3}), \
         patch("custom_components.xbloom._resolve_ble_device",
               AsyncMock(return_value=MagicMock(address="AA:BB:CC:DD:EE:FF"))), \
         patch("homeassistant.helpers.dispatcher.async_dispatcher_send", _send), \
         patch("xbloom.ble.XBloomBleClient", _Brewing):
        handlers = await _setup_and_get_handlers(hass, entry)
        await handlers["start_brew"](MagicMock(data={}))
        await entry.tasks[0]
    return [f for f in seen if f.get("cmd") in (40502, 40510, 40523)]


async def test_water_before_any_pour_frame_is_the_first_pour():
    seen = await _brew(START, _water(0.0), _water(3.9), _water(4.7), BLOOM_2)
    assert seen == [START, _water(0.0), BLOOM_1, _water(3.9), _water(4.7), BLOOM_2]


async def test_the_first_pour_frame_arriving_late_is_not_passed_on_twice():
    seen = await _brew(START, _water(3.9), BLOOM_1, _water(8.0))
    assert seen == [START, BLOOM_1, _water(3.9), _water(8.0)]


async def test_a_first_pour_frame_heard_adds_nothing():
    seen = await _brew(START, BLOOM_1, _water(3.9), BLOOM_2)
    assert seen == [START, BLOOM_1, _water(3.9), BLOOM_2]


async def test_any_pour_frame_heard_first_adds_nothing():
    seen = await _brew(START, BLOOM_2, _water(80.0))
    assert seen == [START, BLOOM_2, _water(80.0)]


async def test_no_water_poured_is_no_pour():
    seen = await _brew(START, _water(0.0), {"cmd": 40523})
    assert seen == [START, _water(0.0), {"cmd": 40523}]


# A brew over the held Connect session: the session passes its frames on.
def _forwarded(listener, *frames):
    sent = []
    with patch("homeassistant.helpers.dispatcher.async_dispatcher_send",
               lambda _hass, _signal, frame: sent.append(frame)):
        for frame in frames:
            listener._forward_raw(frame)
    return sent


def _listener():
    from custom_components.xbloom.live_session import LiveSessionListener

    return LiveSessionListener(MagicMock(), ble_device_resolver=MagicMock(), entry_id="e1")


async def test_a_brew_over_the_session_is_told_the_first_pour_by_the_water():
    from custom_components.xbloom.ble_entities import SessionBrew

    listener = _listener()
    brew = SessionBrew(MagicMock(), "e1", listener, AsyncMock())
    with patch("custom_components.xbloom.ble_entities.async_dispatcher_connect",
               MagicMock(return_value=MagicMock())):
        async with brew:
            seen = _forwarded(listener, START, _water(3.9), BLOOM_1, BLOOM_2)
    assert seen == [START, BLOOM_1, _water(3.9), BLOOM_2]
    assert listener.frame_filter is None


def test_the_session_passes_frames_on_as_they_are_with_no_brew():
    assert _forwarded(_listener(), START, _water(3.9)) == [START, _water(3.9)]
