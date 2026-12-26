"""Keeping the picked recipe prepared, and what happens around it.

The dashboard's picks are the app's first tap: a recipe picked (and, with
Coffee Lab on, a bag) is sent to the machine ahead, so Start Brew sends execute
alone. Every way in and out of that is here — the picks settling, the bag rule,
a start arriving mid-preparation, the brew ending with or without coffee used,
a change of mind, Connect turned off by hand, the link lost.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import custom_components.xbloom.prepare as prep
from custom_components.xbloom.prepare import BrewPreparer, PrepareRefused


class _State(SimpleNamespace):
    """A state with no attributes unless given: a recipe with none is a coffee recipe."""

    def __init__(self, **kw):
        kw.setdefault("attributes", {})
        super().__init__(**kw)


class _Hass:
    """States to read, services to record, tasks to run."""

    def __init__(self):
        self.states_by_id: dict[str, str] = {
            prep.RECIPE: "Test Recipe", prep.BAG: "Test Bag", prep.DOSE: "15.0",
            prep.RATIO: "16.0", prep.GRIND: "50.0", prep.IN_RANGE: "on",
            prep.BREW_STATUS: "idle", prep.CONNECT: "off",
        }
        self.calls: list[tuple[str, str, dict]] = []
        self.states = SimpleNamespace(get=self._get)

        async def _call(domain, service, data, blocking=False):
            self.calls.append((domain, service, data))
            if (domain, service) == ("switch", "turn_on"):
                self.states_by_id[prep.CONNECT] = "on"
            if (domain, service) == ("switch", "turn_off"):
                self.states_by_id[prep.CONNECT] = "off"

        self.services = SimpleNamespace(async_call=_call)
        self.fired: list[tuple[str, dict]] = []
        self.bus = SimpleNamespace(async_fire=lambda event, data: self.fired.append((event, data)))

    def _get(self, entity_id):
        if entity_id not in self.states_by_id:
            return None
        return _State(state=self.states_by_id[entity_id])

    def async_create_task(self, coro):
        return asyncio.get_running_loop().create_task(coro)


class _Lab:
    def __init__(self, bean="bag-1"):
        self.active_bean_id = bean

    async def async_select(self, bean_id):
        self.active_bean_id = bean_id


class _NotSent(Exception):
    """A preparation the machine did not take, as the integration raises it."""

    def __init__(self, reason: str = "no_reply"):
        super().__init__(reason)
        self.not_prepared = {"reason": reason, "recipe_name": "Test Recipe"}


class _Rig:
    """A preparer with everything it reaches recorded."""

    def __init__(self, lab: _Lab | None = None, fail: Exception | None = None):
        self.hass = _Hass()
        self.prepared: list[dict] = []
        self.quits = 0
        self.running = False
        self.signals: list[tuple] = []
        self.timers: list = []
        self.delays: list = []
        self.fail = fail
        entry = SimpleNamespace(entry_id="e1", runtime_data=SimpleNamespace(coffee_lab=lab))

        async def _prepare(data):
            if self.fail is not None:
                raise self.fail
            if self.prepared and self.prepared[-1] == data:
                return None  # the machine already holds it: nothing sent
            self.prepared.append(data)
            return {"recipe_name": "Test Recipe", "changes": {"dose": {"saved": 20, "now": data.get("dose")}}}

        async def _quit():
            self.quits += 1

        self.preparer = BrewPreparer(self.hass, entry, _prepare, lambda: self.running, _quit)

    def change(self, entity_id: str, new: str, old: str | None = "before"):
        self.hass.states_by_id[entity_id] = new
        event = SimpleNamespace(data={
            "entity_id": entity_id,
            "old_state": None if old is None else self._state(entity_id, old),
            "new_state": self._state(entity_id, new),
        })
        self.preparer._on_change(event)

    @staticmethod
    def _state(entity_id: str, state: str):
        # The picker carries the recipe itself.
        return _State(state=state, attributes={"id": state} if entity_id == prep.RECIPE else {})

    def status(self, old: str, new: str):
        self.hass.states_by_id[prep.BREW_STATUS] = new
        self.preparer._on_status(SimpleNamespace(data={
            "old_state": _State(state=old), "new_state": _State(state=new),
        }))

    async def settle(self):
        """Let the settle timer fire and the preparation finish."""
        while self.timers:
            self.timers.pop()(None)
        for _ in range(10):
            await asyncio.sleep(0)

    def ready(self):
        return self.preparer.ready


@pytest.fixture
def rig_factory():
    patches = []

    def make(**kw) -> _Rig:
        rig = _Rig(**kw)

        def _later(_hass, delay, action):
            rig.delays.append(delay)
            rig.timers.append(action)
            return lambda: rig.timers.remove(action) if action in rig.timers else None

        def _send(_hass, signal, *args):
            rig.signals.append((signal, *args))

        for target, value in (("async_call_later", _later), ("async_dispatcher_send", _send)):
            p = patch.object(prep, target, value)
            p.start()
            patches.append(p)
        return rig

    yield make
    for p in patches:
        p.stop()


async def test_a_burst_of_changes_is_prepared_once(rig_factory):
    # Picking a recipe resets three sliders; dragging one changes it many times.
    rig = rig_factory()
    for value in ("15.5", "16.0", "16.5"):
        rig.change(prep.DOSE, value, old="15.0")
    await rig.settle()
    assert len(rig.prepared) == 1
    assert rig.prepared[0]["dose"] == 16.5
    assert rig.ready()


async def test_entities_appearing_at_startup_prepare_nothing(rig_factory):
    rig = rig_factory()
    rig.change(prep.RECIPE, "Test Recipe", old=None)
    rig.change(prep.DOSE, "15.0", old="unavailable")
    await rig.settle()
    assert rig.prepared == []


async def test_with_coffee_lab_on_nothing_is_prepared_without_a_bag(rig_factory):
    rig = rig_factory(lab=_Lab(bean=None))
    rig.hass.states_by_id[prep.BAG] = "unknown"
    rig.change(prep.RECIPE, "Test Recipe")
    await rig.settle()
    assert rig.prepared == []
    assert rig.preparer.reason == "no_bag"
    # Picking the bag is what lets it go ahead.
    rig.change(prep.BAG, "Test Bag", old="unknown")
    await rig.settle()
    assert len(rig.prepared) == 1


async def test_coffee_from_no_bag_is_prepared_when_said_so(rig_factory):
    rig = rig_factory(lab=_Lab(bean=None))
    rig.hass.states_by_id[prep.BAG] = "unknown"
    rig.preparer.unattributed = True
    await rig.preparer.async_prepare_now()
    assert len(rig.prepared) == 1


async def test_nothing_is_prepared_while_a_brew_runs(rig_factory):
    rig = rig_factory()
    rig.running = True
    rig.change(prep.RATIO, "17.0", old="16.0")
    await rig.settle()
    assert rig.prepared == []
    with pytest.raises(PrepareRefused) as err:
        await rig.preparer.async_prepare_now()
    assert err.value.reason == "brewing"


async def test_nothing_is_prepared_out_of_range(rig_factory):
    rig = rig_factory()
    rig.hass.states_by_id[prep.IN_RANGE] = "off"
    rig.change(prep.RECIPE, "Test Recipe")
    await rig.settle()
    assert rig.prepared == [] and rig.preparer.reason == "machine_not_found"


async def test_a_start_mid_adjustment_prepares_the_latest_picks_first(rig_factory):
    # Start Brew pressed within the settle window: execute must not go out
    # for the recipe as it was before the slider moved.
    rig = rig_factory()
    rig.change(prep.GRIND, "52.0", old="50.0")
    assert not rig.ready()
    await rig.preparer.async_settled()
    assert rig.prepared[-1]["grind_size"] == 52
    assert rig.ready()


async def test_a_refusal_leaves_it_not_ready_and_says_why(rig_factory):
    err = Exception("refused")
    err.translation_key = "refused_not_on_home_screen"
    rig = rig_factory(fail=err)
    rig.change(prep.RECIPE, "Test Recipe")
    await rig.settle()
    assert not rig.ready()
    assert rig.preparer.reason == "refused_not_on_home_screen"


async def test_coffee_made_clears_the_picks_and_turns_connect_off_if_this_turned_it_on(rig_factory):
    lab = _Lab()
    rig = rig_factory(lab=lab)
    await rig.preparer.async_hold_link()
    await rig.preparer.async_prepare_now()
    await rig.preparer.async_brew_ended(used_coffee=True)
    assert (prep.signal_clear_recipe("e1"),) in rig.signals
    assert lab.active_bean_id is None
    assert ("switch", "turn_off", {"entity_id": prep.CONNECT}) in rig.hass.calls


async def test_connect_turned_on_by_hand_stays_on_after_the_brew(rig_factory):
    rig = rig_factory()
    rig.hass.states_by_id[prep.CONNECT] = "on"
    await rig.preparer.async_hold_link()
    await rig.preparer.async_brew_ended(used_coffee=True)
    assert all(call[1] != "turn_off" for call in rig.hass.calls)


async def test_a_brew_that_made_no_coffee_unpicks_the_recipe_and_keeps_the_bag(rig_factory):
    # No beans: refill, pick again. The bag is still the right one, and
    # Connect stays on so the next preparation does not reconnect first.
    lab = _Lab()
    rig = rig_factory(lab=lab)
    await rig.preparer.async_hold_link()
    await rig.preparer.async_prepare_now()
    await rig.preparer.async_brew_ended(used_coffee=False)
    assert (prep.signal_clear_recipe("e1"),) in rig.signals
    assert lab.active_bean_id == "bag-1"
    assert all(call[1] != "turn_off" for call in rig.hass.calls)
    assert not rig.ready()


async def test_a_finished_tea_keeps_the_bag_and_lets_connect_go(rig_factory):
    lab = _Lab()
    rig = rig_factory(lab=lab)
    await rig.preparer.async_hold_link()
    await rig.preparer.async_prepare_now()
    await rig.preparer.async_brew_ended(used_coffee=False, made_tea=True)
    assert lab.active_bean_id == "bag-1"
    assert ("switch", "turn_off", {"entity_id": prep.CONNECT}) in rig.hass.calls


async def test_connect_is_let_go_when_nothing_is_picked_after_a_while(rig_factory):
    rig = rig_factory()
    await rig.preparer.async_hold_link()
    await rig.preparer.async_brew_ended(used_coffee=False)
    rig.hass.states_by_id[prep.RECIPE] = "unknown"
    assert len(rig.timers) == 1
    rig.timers.pop()(None)
    for _ in range(5):
        await asyncio.sleep(0)
    assert ("switch", "turn_off", {"entity_id": prep.CONNECT}) in rig.hass.calls


async def test_picking_again_keeps_connect_on(rig_factory):
    rig = rig_factory()
    await rig.preparer.async_hold_link()
    await rig.preparer.async_brew_ended(used_coffee=False)
    rig.change(prep.RECIPE, "Test Recipe", old="unknown")
    # Only the settle timer for the new pick is left; the release is gone.
    assert len(rig.timers) == 1
    await rig.settle()
    assert all(call[1] != "turn_off" for call in rig.hass.calls)
    assert rig.ready()


async def test_a_session_turned_on_by_hand_is_never_let_go_by_the_timer(rig_factory):
    rig = rig_factory()
    rig.hass.states_by_id[prep.CONNECT] = "on"
    await rig.preparer.async_hold_link()
    await rig.preparer.async_brew_ended(used_coffee=False)
    assert rig.timers == []


async def test_a_change_of_mind_takes_back_the_recipe_and_keeps_the_bag(rig_factory):
    lab = _Lab()
    rig = rig_factory(lab=lab)
    await rig.preparer.async_hold_link()
    await rig.preparer.async_prepare_now()
    await rig.preparer.async_cancel()
    assert rig.quits == 1
    assert (prep.signal_clear_recipe("e1"),) in rig.signals
    assert lab.active_bean_id == "bag-1"
    assert ("switch", "turn_off", {"entity_id": prep.CONNECT}) in rig.hass.calls
    assert not rig.ready()


async def test_a_cancel_with_nothing_sent_sends_no_quit(rig_factory):
    rig = rig_factory()
    await rig.preparer.async_cancel()
    assert rig.quits == 0


async def test_connect_turned_off_by_hand_is_an_undo(rig_factory):
    rig = rig_factory()
    await rig.preparer.async_prepare_now()
    await rig.preparer.async_undo()
    assert rig.quits == 1
    assert (prep.signal_clear_recipe("e1"),) in rig.signals
    # The switch is already turning itself off.
    assert all(call[1] != "turn_off" for call in rig.hass.calls)


async def test_a_lost_link_is_not_ready(rig_factory):
    rig = rig_factory()
    await rig.preparer.async_prepare_now()
    rig.preparer.async_link_lost()
    assert not rig.ready()
    await rig.preparer.async_cancel()
    assert rig.quits == 0, "nothing held by a session that is gone"


async def test_a_brew_started_at_the_machine_ends_like_any_other(rig_factory):
    rig = rig_factory()
    await rig.preparer.async_prepare_now()
    rig.status("brewing", "done")
    for _ in range(10):
        await asyncio.sleep(0)
    assert (prep.signal_clear_recipe("e1"),) in rig.signals


async def test_a_home_assistant_brew_reports_its_own_end(rig_factory):
    rig = rig_factory()
    rig.running = True
    rig.status("brewing", "done")
    for _ in range(10):
        await asyncio.sleep(0)
    assert (prep.signal_clear_recipe("e1"),) not in rig.signals


async def test_clearing_its_own_picks_is_not_a_new_request(rig_factory):
    rig = rig_factory()
    await rig.preparer.async_prepare_now()
    rig.preparer._quiet = True
    rig.change(prep.RECIPE, "unknown", old="Test Recipe")
    rig.preparer._quiet = False
    # Nothing new to prepare; the announcement of what was sent may still wait.
    assert [t for t in rig.timers if t != rig.preparer._announce] == []


async def test_closing_a_session_that_prepared_nothing_leaves_the_picks(rig_factory):
    # Connect used for the knobs alone, with a recipe restored after a restart.
    rig = rig_factory()
    await rig.preparer.async_undo()
    assert rig.quits == 0
    assert (prep.signal_clear_recipe("e1"),) not in rig.signals


async def test_preparing_shows_while_a_preparation_waits_or_runs(rig_factory):
    rig = rig_factory()
    rig.change(prep.DOSE, "16.0", old="15.0")
    assert rig.preparer.preparing and not rig.ready()
    await rig.settle()
    assert rig.ready() and not rig.preparer.preparing


async def test_preparing_soon_answers_before_the_machine_does(rig_factory):
    rig = rig_factory()
    rig.preparer.async_prepare_soon()
    assert rig.preparer.preparing and rig.prepared == []
    for _ in range(10):
        await asyncio.sleep(0)
    assert rig.ready() and len(rig.prepared) == 1


async def test_preparing_soon_refuses_at_once_without_a_bag(rig_factory):
    rig = rig_factory(lab=_Lab(bean=None))
    rig.hass.states_by_id[prep.BAG] = "unknown"
    with pytest.raises(PrepareRefused) as err:
        rig.preparer.async_prepare_soon()
    assert err.value.reason == "no_bag" and not rig.preparer.preparing


async def test_pre_ground_for_one_brew_is_put_back_after_it(rig_factory):
    rig = rig_factory()
    rig.preparer.grinder_before = "on"
    await rig.preparer.async_brew_ended(used_coffee=True)
    assert ("switch", "turn_on", {"entity_id": prep.USE_GRINDER}) in rig.hass.calls
    assert rig.preparer.grinder_before is None


async def test_a_change_of_mind_puts_the_grinder_back_too(rig_factory):
    rig = rig_factory()
    rig.preparer.grinder_before = "on"
    await rig.preparer.async_cancel()
    assert ("switch", "turn_on", {"entity_id": prep.USE_GRINDER}) in rig.hass.calls


# ── Announcing what reached the machine ─────────────────────────────────────

def _announced(rig):
    return [data for event, data in rig.hass.fired if event == prep.EV_PREPARED]


async def test_what_reached_the_machine_is_announced_once_the_picks_settle(rig_factory):
    rig = rig_factory()
    rig.change(prep.DOSE, "18.0")
    await rig.settle()          # prepared; the announcement now waits
    assert _announced(rig) == []
    await rig.settle()          # left alone: announced
    assert _announced(rig) == [
        {"recipe_name": "Test Recipe", "changes": {"dose": {"saved": 20, "now": 18.0}}},
    ]


async def test_adjusting_again_while_it_waits_announces_only_the_last(rig_factory):
    rig = rig_factory()
    rig.change(prep.DOSE, "18.0")
    await rig.settle()
    rig.change(prep.DOSE, "17.0")   # before the announcement: it starts over
    await rig.settle()
    await rig.settle()
    assert [a["changes"]["dose"]["now"] for a in _announced(rig)] == [17.0]


async def test_a_brew_started_before_it_settles_is_not_announced_as_arrived(rig_factory):
    rig = rig_factory()
    rig.change(prep.DOSE, "18.0")
    await rig.settle()
    rig.hass.states_by_id[prep.BREW_STATUS] = "grinding"
    await rig.settle()
    assert _announced(rig) == []


async def test_a_change_that_sends_nothing_still_announces_what_the_machine_holds(rig_factory):
    # Picking the bag again prepares nothing new; what was sent is still there.
    rig = rig_factory()
    rig.change(prep.DOSE, "18.0")
    await rig.settle()
    rig.change(prep.BAG, "Other Bag")
    await rig.settle()
    await rig.settle()
    assert [a["changes"]["dose"]["now"] for a in _announced(rig)] == [18.0]


def test_the_water_is_given_whenever_the_dose_or_ratio_changes():
    saved = {"dose_g": 20, "water_ratio": 16, "grinder_size": 50}
    assert prep.changes_from_recipe(saved, 15, 16, 50, True) == {
        "dose": {"saved": 20, "now": 15}, "water": {"saved": 320, "now": 240},
    }
    assert prep.changes_from_recipe(saved, 20, 16, 50, True) == {}


def test_pre_ground_coffee_is_a_change():
    saved = {"dose_g": 20, "water_ratio": 16, "grinder_size": 50, "grinder_size_enabled": 1}
    assert prep.changes_from_recipe(saved, 20, 16, 50, False) == {
        "use_grinder": {"saved": True, "now": False},
    }


def _failures(rig):
    return [data for event, data in rig.hass.fired if event == prep.EV_NOT_PREPARED]


async def test_a_failure_is_announced_only_if_it_stays_failed(rig_factory):
    rig = rig_factory(fail=_NotSent("no_reply"))
    rig.change(prep.DOSE, "18.0")
    await rig.settle()           # the attempt failed; nothing said yet
    assert _failures(rig) == []
    await rig.settle()           # left alone, still failed: said
    assert [f["reason"] for f in _failures(rig)] == ["no_reply"]


async def test_a_failure_the_next_attempt_replaces_is_not_announced(rig_factory):
    # Adjusting while the link answers late: one attempt fails, the next works.
    rig = rig_factory(fail=_NotSent("no_reply"))
    rig.change(prep.DOSE, "18.0")
    await rig.settle()
    rig.fail = None
    rig.change(prep.DOSE, "17.0")
    await rig.settle()
    await rig.settle()
    assert _failures(rig) == []
    assert [a["changes"]["dose"]["now"] for a in _announced(rig)] == [17.0]



async def test_a_change_during_a_send_drops_that_send_for_the_latest(rig_factory):
    # Over a slow link a send takes 6-10 s; finishing one for picks that have
    # since changed only delays the one that matters.
    rig = rig_factory()
    started, release = asyncio.Event(), asyncio.Event()

    async def _slow_prepare(data):
        rig.prepared.append(data)
        started.set()
        await release.wait()
        return {"recipe_name": "Test Recipe", "changes": {}}

    rig.preparer._prepare = _slow_prepare
    rig.change(prep.DOSE, "18.0")
    await rig.settle()
    await asyncio.wait_for(started.wait(), 1)
    sending = rig.preparer._task
    rig.change(prep.DOSE, "17.0")
    await asyncio.sleep(0)
    assert sending.cancelled()
    release.set()
    await rig.settle()
    assert rig.prepared[-1]["dose"] == 17.0
    # Every send waits only the short settle; 0 is the announcement's turn.
    assert set(rig.delays) - {0} == {prep.SETTLE_S}


async def test_a_start_announces_itself_not_what_it_sent(rig_factory):
    # Start pressed with an adjustment still waiting: it is sent at once, and
    # the brew's own start is what is said.
    rig = rig_factory()
    rig.change(prep.DOSE, "18.0")
    await rig.preparer.async_settled()
    await rig.settle()
    assert _announced(rig) == []


@pytest.mark.parametrize("brewing, saved, sent", [
    ([90.0, 82.0], 93, 90.0), ([93.0], 93, None), ([97], 97, None), ([95.0], 97, 95.0),
    ([], 93, None), (None, 93, None), ([90.0], None, None),
])
def test_only_a_temperature_that_differs_is_sent(brewing, saved, sent):
    assert prep.moved_temperature(brewing, [{"temperature_c": saved}]) == sent


def test_the_first_pours_temperature_is_a_change():
    saved = {"pours": [{"temperature_c": 93}, {"temperature_c": 85}]}
    assert prep.changes_from_recipe(saved, None, None, None, None, 90.0) == {
        "temperature": {"saved": 93, "now": 90.0},
    }
    assert prep.changes_from_recipe(saved, None, None, None, None, 93.0) == {}
    assert prep.changes_from_recipe({}, None, None, None, None, 93.0) == {}


async def test_a_temperature_asked_for_where_the_slider_stands_prepares_again(rig_factory):
    # A recipe saved at 97 stands at 95; asking for 95 changes only its pours.
    rig = rig_factory()
    for after, times in (([95.0], 1), ([95.0], 1)):
        rig.preparer._on_change(SimpleNamespace(data={
            "entity_id": prep.TEMPERATURE,
            "old_state": _State(state="95", attributes={"pour_temperatures_c": [97.0] if not rig.prepared else after}),
            "new_state": _State(state="95", attributes={"pour_temperatures_c": after}),
        }))
        await rig.settle()
        assert len(rig.prepared) == times


async def test_connect_is_kept_while_a_brew_started_without_a_pick_runs(rig_factory):
    rig = rig_factory()
    rig.preparer.owns_connect = True
    rig.hass.states_by_id[prep.RECIPE] = "unknown"
    rig.preparer._brew_running = lambda: True
    released = rig.preparer._release = AsyncMock()
    rig.preparer._idle_release()
    assert not released.called
    # Nor is a quit sent to the machine when Connect is turned off by hand.
    quit_ = rig.preparer._send_quit = AsyncMock()
    rig.preparer._sent = True
    await rig.preparer.async_undo()
    quit_.assert_not_awaited()
    assert rig.preparer.owns_connect is False


async def test_cancelling_a_preparation_leaves_a_running_brew_alone(rig_factory):
    rig = rig_factory()
    rig.preparer._sent = rig.preparer.owns_connect = True
    rig.preparer._brew_running = lambda: True
    quit_, release = AsyncMock(), AsyncMock()
    rig.preparer._send_quit, rig.preparer._release = quit_, release
    await rig.preparer.async_cancel()
    quit_.assert_not_awaited()
    release.assert_not_awaited()


async def test_connect_is_kept_while_the_machine_brews_its_own_recipe(rig_factory):
    rig = rig_factory()
    rig.hass.states_by_id[prep.RECIPE] = "unknown"
    rig.hass.states_by_id[prep.BREW_STATUS] = "brewing"
    release = rig.preparer._release = AsyncMock()
    rig.preparer._idle_release()
    assert not release.called and rig.delays[-1] == prep.IDLE_RELEASE_S, "asked again later"


@pytest.mark.parametrize("new, changed", [
    ({"id": "1", "dose_g": 18, "options": ["A", "B"]}, False),
    ({"id": "1", "dose_g": 16, "options": ["A"]}, True),
    ({"id": "2", "dose_g": 18, "options": ["A"]}, True),
])
async def test_a_recipe_added_to_the_library_leaves_what_was_picked(new, changed, rig_factory):
    rig = rig_factory()
    event = SimpleNamespace(data={
        "entity_id": prep.RECIPE,
        "old_state": _State(state="A", attributes={"id": "1", "dose_g": 18, "options": ["A"]}),
        "new_state": _State(state="A", attributes=new)})
    assert prep.picked_recipe_changed(event) is changed
    rig.preparer._on_change(event)
    assert bool(rig.timers) is changed


async def test_a_start_waits_for_a_preparation_prepare_brew_is_sending(rig_factory):
    rig = rig_factory()
    gate, ended = asyncio.Event(), []

    async def slow(_data):
        try:
            await gate.wait()
        finally:
            ended.append(True)

    rig.preparer._prepare = slow
    asked = asyncio.ensure_future(rig.preparer.async_prepare_now())
    await asyncio.sleep(0.01)
    settled = asyncio.ensure_future(rig.preparer.async_settled())
    await asyncio.sleep(0.01)
    assert not settled.done()
    gate.set()
    await asyncio.wait_for(asyncio.gather(asked, settled), 1)

    # One that overruns stops sending before the start goes on, and says so.
    gate.clear()
    ended.clear()
    asked = asyncio.ensure_future(rig.preparer.async_prepare_now())
    await asyncio.sleep(0.01)
    await asyncio.wait_for(rig.preparer.async_settled(timeout=0.01), 1)
    assert ended == [True]
    with pytest.raises(prep.PrepareRefused):
        await asked
    assert (rig.preparer.ready, rig.preparer.preparing) == (False, False)


async def test_new_picks_while_one_is_sent_are_still_being_prepared(rig_factory):
    rig = rig_factory()
    rig.preparer._prepare = lambda _data: asyncio.Event().wait()
    rig.change(prep.RECIPE, "A")
    rig.timers.pop()(None)
    await asyncio.sleep(0.01)
    rig.change(prep.DOSE, "18.0")
    await asyncio.sleep(0.01)
    assert rig.preparer.preparing


@pytest.mark.parametrize("call_off", ["async_undo", "async_cancel"])
async def test_calling_off_ends_a_preparation_prepare_brew_waits_for(rig_factory, call_off):
    # Turning Connect off waited for it to finish: the recipe was sent after.
    rig = rig_factory()
    rig.preparer._prepare = lambda _data: asyncio.Event().wait()
    asked = asyncio.ensure_future(rig.preparer.async_prepare_now())
    await asyncio.sleep(0.01)
    await asyncio.wait_for(getattr(rig.preparer, call_off)(), 1)
    with pytest.raises(prep.PrepareRefused) as err:
        await asked
    assert err.value.reason == "no_recipe"
