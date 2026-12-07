"""Today's cup at runtime: one read per refresh, and using it on the Brew tab."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.xbloom.coffee_lab.todays_cup_runtime import TodaysCup

from .test_coffee_lab_lab import _lab

TODAY = date.today().isoformat()
YESTERDAY = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
LIBRARY = [{"name": "Daily", "water_ratio": 15, "dose_g": 18, "cup_type": 2}]


class _Home:
    def __init__(self, status="idle"):
        self.status = status
        self.calls = []
        self.hass = MagicMock()
        self.hass.services.async_call = self.call
        self.hass.states.get = self.get

    def get(self, entity_id):
        if entity_id == "sensor.xbloom_studio_brew_status":
            return SimpleNamespace(state=self.status, attributes={})
        if entity_id == "select.xbloom_studio_recipe":
            picked = [c for c in self.calls if c[0] == "recipe"]
            return SimpleNamespace(state=picked[-1][1] if picked else "unknown", attributes={})
        return None

    async def call(self, domain, service, data=None, blocking=False, **kw):
        self.calls.append((f"{domain}.{service}", data))


def _browser(home, hub=None):
    async def use(name):
        home.calls.append(("recipe", name))

    async def add_and_use(recipe):
        home.calls.append(("recipe", recipe["name"]))
        home.calls.append(("added", recipe["id"]))

    return SimpleNamespace(drink="any", async_use=use, async_add_and_use_recipe=add_and_use,
                           async_community_for=AsyncMock(return_value=hub))


async def _cup(home, hub=None, library=LIBRARY):
    lab = await _lab()
    bag = await lab.store.async_add_bean(name="Hill Farm", status="open", tracked=True,
                                         remaining_g=200.0, bag_size_g=250.0, opened_on=TODAY)
    await lab.async_consume(bean_id=bag.id, grams=17, run_id="r1", recipe="Daily",
                            brewed_at=YESTERDAY)
    browser = _browser(home, hub)
    return TodaysCup(home.hass, lab, browser, lambda: library), lab, bag, browser


async def test_a_refresh_builds_the_pick_from_one_read():
    home = _Home()
    cup, lab, bag, _ = await _cup(home)
    lab.store.async_list_beans = AsyncMock(wraps=lab.store.async_list_beans)
    lab.store.async_list_brews = AsyncMock(wraps=lab.store.async_list_brews)
    await cup.async_refresh()
    assert (cup.pick.bag_id, cup.pick.recipe, cup.pick.drink) == (bag.id, "Daily", "hot")
    assert lab.store.async_list_beans.await_count == 1
    assert lab.store.async_list_brews.await_count == 1


async def test_use_picks_bag_then_recipe_then_dose():
    home = _Home()
    cup, lab, bag, _ = await _cup(home)
    await cup.async_refresh()
    await cup.async_use()
    assert lab.active_bean_id == bag.id
    assert home.calls[0] == ("recipe", "Daily")
    assert home.calls[-1] == ("number.set_value",
                              {"entity_id": "number.xbloom_studio_brew_dose", "value": cup.pick.dose_g})


async def test_use_adds_a_community_recipe_first():
    home = _Home()
    cup, *_ = await _cup(home, hub={"id": 42, "name": "Shared"}, library=[])
    await cup.async_refresh()
    assert (cup.pick.recipe_source, cup.pick.hub_id) == ("community", 42)
    await cup.async_use()
    assert ("added", 42) in home.calls


async def test_use_is_refused_while_brewing():
    home = _Home()
    cup, *_ = await _cup(home)
    await cup.async_refresh()
    home.status = "brewing"
    with pytest.raises(HomeAssistantError):
        await cup.async_use()


async def test_another_walks_the_candidates_and_counts_a_skip():
    home = _Home()
    cup, lab, bag, _ = await _cup(home)
    await lab.store.async_add_bean(name="Valley Lot", status="open", tracked=True,
                                   remaining_g=200.0, bag_size_g=250.0, opened_on=TODAY)
    await cup.async_refresh()
    first = cup.pick
    await cup.async_another()
    assert cup.pick != first
    await cup.async_another()
    assert cup.pick == first
    assert sum((lab._state.get("todays_cup_skips") or {}).values()) == 2


async def test_the_pick_holds_still_during_a_brew():
    home = _Home()
    cup, lab, *_ = await _cup(home)
    await cup.async_refresh()
    first = cup.pick
    home.status = "grinding"
    await lab.store.async_add_bean(name="Valley Lot", status="open", tracked=True,
                                   remaining_g=200.0, bag_size_g=250.0, opened_on=TODAY)
    await cup.async_refresh()
    assert cup.pick == first and cup.waiting


async def test_a_failed_read_keeps_the_last_pick():
    home = _Home()
    cup, lab, *_ = await _cup(home)
    await cup.async_refresh()
    first = cup.pick
    lab.store.async_list_beans = AsyncMock(side_effect=HomeAssistantError("down"))
    await cup.async_refresh()
    assert cup.pick == first


async def test_the_sensor_and_buttons_follow_the_pick():
    from custom_components.xbloom.coffee_lab.entities import (
        AnotherCupButton, SuggestAnotherButton, TodaysCupSensor, UseTodaysCupButton,
    )
    home = _Home()
    cup, lab, bag, _ = await _cup(home)
    lab.todays_cup = cup
    sensor = TodaysCupSensor(lab)
    await sensor.async_read()
    assert sensor._attr_native_value is None
    await cup.async_refresh()
    await sensor.async_read()
    assert sensor._attr_native_value == "Hill Farm"
    attrs = sensor._attr_extra_state_attributes
    assert (attrs["bag_id"], attrs["recipe"], attrs["source"], attrs["drink"]) == (bag.id, "Daily", "own", "hot")
    assert attrs["reasons"] and isinstance(attrs["reasons"], list)
    await UseTodaysCupButton(lab).async_press()
    assert ("recipe", "Daily") in home.calls
    cup.async_another = AsyncMock()
    await SuggestAnotherButton(lab).async_press()
    cup.async_another.assert_awaited_once()
    cup.async_hide = AsyncMock()
    await AnotherCupButton(lab).async_press()
    cup.async_hide.assert_awaited_once()


async def test_the_entities_have_ids_the_dashboard_can_name():
    from custom_components.xbloom.coffee_lab.entities import (
        AnotherCupButton, SuggestAnotherButton, TodaysCupSensor, UseTodaysCupButton,
    )
    home = _Home()
    cup, lab, *_ = await _cup(home)
    assert SuggestAnotherButton(lab).entity_id == "button.xbloom_studio_suggest_another"
    assert TodaysCupSensor(lab).entity_id == "sensor.xbloom_studio_todays_cup"
    assert UseTodaysCupButton(lab).entity_id == "button.xbloom_studio_use_todays_cup"
    assert AnotherCupButton(lab).entity_id == "button.xbloom_studio_another_cup"


async def test_a_cup_chosen_with_another_stays_through_a_refresh():
    home = _Home()
    cup, lab, *_ = await _cup(home)
    await lab.store.async_add_bean(name="Valley Lot", status="open", tracked=True,
                                   remaining_g=200.0, bag_size_g=250.0, opened_on=TODAY)
    await cup.async_refresh()
    await cup.async_another()
    chosen = cup.pick
    await cup.async_refresh()
    assert (cup.pick.bag_id, cup.pick.recipe) == (chosen.bag_id, chosen.recipe)


async def test_another_cup_hides_the_card_for_the_rest_of_the_day_and_through_a_restart():
    home = _Home()
    cup, lab, *_ = await _cup(home)
    await cup.async_refresh()
    assert cup.due()
    await cup.async_hide()
    assert not cup.due() and cup.pick is not None
    again = TodaysCup(home.hass, lab, cup.browser, lambda: LIBRARY)
    await again.async_refresh()
    assert not again.due()


async def test_a_card_hidden_on_an_earlier_day_shows_again():
    home = _Home()
    cup, lab, *_ = await _cup(home)
    await cup.async_refresh()
    await lab.async_keep_todays_cup(hidden_on=YESTERDAY[:10])
    assert cup.due()


async def test_the_cup_moved_to_stays_on_offer_through_a_restart():
    home = _Home()
    cup, lab, *_ = await _cup(home)
    await lab.store.async_add_bean(name="Valley Lot", status="open", tracked=True,
                                   remaining_g=200.0, bag_size_g=250.0, opened_on=TODAY)
    await cup.async_refresh()
    await cup.async_another()
    chosen = (cup.pick.bag_id, cup.pick.recipe)
    again = TodaysCup(home.hass, lab, cup.browser, lambda: LIBRARY)
    await again.async_refresh()
    assert (again.pick.bag_id, again.pick.recipe) == chosen


async def test_a_brew_offers_the_best_cup_again_and_forgets_the_one_moved_to():
    home = _Home()
    cup, lab, *_ = await _cup(home)
    await lab.store.async_add_bean(name="Valley Lot", status="open", tracked=True,
                                   remaining_g=200.0, bag_size_g=250.0, opened_on=TODAY)
    await cup.async_refresh()
    best = (cup.pick.bag_id, cup.pick.recipe)
    await cup.async_another()
    await cup.async_refresh(reset=True)
    assert (cup.pick.bag_id, cup.pick.recipe) == best
    assert lab.todays_cup_kept.get("chosen") is None
    again = TodaysCup(home.hass, lab, cup.browser, lambda: LIBRARY)
    await again.async_refresh()
    assert (again.pick.bag_id, again.pick.recipe) == best


async def test_a_reset_that_could_not_read_the_store_is_carried_to_the_next_refresh():
    home = _Home()
    cup, lab, *_ = await _cup(home)
    await lab.store.async_add_bean(name="Valley Lot", status="open", tracked=True,
                                   remaining_g=200.0, bag_size_g=250.0, opened_on=TODAY)
    await cup.async_refresh()
    best = (cup.pick.bag_id, cup.pick.recipe)
    await cup.async_another()
    read = lab.store.async_list_beans
    lab.store.async_list_beans = AsyncMock(side_effect=HomeAssistantError("down"))
    await cup.async_refresh(reset=True)
    lab.store.async_list_beans = read
    await cup.async_refresh()
    assert (cup.pick.bag_id, cup.pick.recipe) == best
    assert lab.todays_cup_kept.get("chosen") is None


async def test_a_reset_whose_forgetting_fails_is_carried_to_the_next_refresh():
    home = _Home()
    cup, lab, *_ = await _cup(home)
    await lab.store.async_add_bean(name="Valley Lot", status="open", tracked=True,
                                   remaining_g=200.0, bag_size_g=250.0, opened_on=TODAY)
    await cup.async_refresh()
    best = (cup.pick.bag_id, cup.pick.recipe)
    await cup.async_another()
    keep = lab.async_keep_todays_cup
    lab.async_keep_todays_cup = AsyncMock(side_effect=HomeAssistantError("down"))
    with pytest.raises(HomeAssistantError):
        await cup.async_refresh(reset=True)
    lab.async_keep_todays_cup = keep
    await cup.async_refresh()
    assert (cup.pick.bag_id, cup.pick.recipe) == best
    assert lab.todays_cup_kept.get("chosen") is None


async def test_suggest_another_with_one_cup_on_offer_changes_nothing():
    home = _Home()
    cup, lab, *_ = await _cup(home)
    await cup.async_refresh()
    assert len(cup.picks) == 1
    await cup.async_another()
    assert not (lab._state.get("todays_cup_skips") or {})
    assert lab.todays_cup_kept.get("chosen") is None


async def test_suggest_another_tells_the_card_even_when_keeping_the_cup_fails():
    home = _Home()
    cup, lab, *_ = await _cup(home)
    await lab.store.async_add_bean(name="Valley Lot", status="open", tracked=True,
                                   remaining_g=200.0, bag_size_g=250.0, opened_on=TODAY)
    await cup.async_refresh()
    cup._changed = MagicMock()
    lab.async_keep_todays_cup = AsyncMock(side_effect=HomeAssistantError("down"))
    with pytest.raises(HomeAssistantError):
        await cup.async_another()
    cup._changed.assert_called_once()


def test_routine_refreshes_wait_their_turn_and_real_events_do_not():
    from custom_components.xbloom.coffee_lab import todays_cup_runtime as rt
    wait = rt.refresh_delay
    assert wait(None, 1000.0, force=False) == rt.SETTLE_S
    assert wait(1000.0, 1060.0, force=False) == rt.MIN_INTERVAL_S - 60
    assert wait(1000.0, 1000.0 + rt.MIN_INTERVAL_S + 1, force=False) == rt.SETTLE_S
    assert wait(1000.0, 1060.0, force=True) == rt.SETTLE_S


async def test_a_skip_is_counted_through_the_lab():
    lab = await _lab()
    await lab.async_count_skip("b1", "Daily")
    await lab.async_count_skip("b1", "Daily")
    assert lab.todays_cup_skips == {"b1|Daily": 2}


async def test_the_pick_moves_on_after_a_brew():
    home = _Home()
    cup, lab, bag, _ = await _cup(home)
    other = await lab.store.async_add_bean(name="Valley Lot", status="open", tracked=True,
                                           remaining_g=200.0, bag_size_g=250.0, opened_on=TODAY)
    await cup.async_refresh()
    first = cup.pick
    brewed = first.bag_id
    await lab.async_consume(bean_id=brewed, grams=17, run_id="r2", recipe="Daily",
                            brewed_at=datetime.now(timezone.utc).isoformat())
    await cup.async_refresh(reset=True)
    assert cup.pick.bag_id != brewed


async def test_a_cup_shown_first_is_not_held_by_a_routine_refresh():
    home = _Home()
    cup, lab, bag, _ = await _cup(home)
    await lab.store.async_add_bean(name="Valley Lot", status="open", tracked=True,
                                   remaining_g=200.0, bag_size_g=250.0, opened_on=TODAY)
    await cup.async_refresh()
    brewed = cup.pick.bag_id
    await lab.async_consume(bean_id=brewed, grams=17, run_id="r2", recipe="Daily",
                            brewed_at=datetime.now(timezone.utc).isoformat())
    await cup.async_refresh()
    assert cup.pick.bag_id != brewed


def test_a_routine_request_does_not_push_back_a_sooner_refresh(monkeypatch):
    from custom_components.xbloom.coffee_lab import todays_cup_runtime as rt
    home = _Home()
    cup = rt.TodaysCup(home.hass, MagicMock(), MagicMock(), lambda: [])
    scheduled = []
    monkeypatch.setattr(rt, "async_call_later",
                        lambda hass, delay, action: (scheduled.append(delay), lambda: scheduled.append("cancelled"))[1])
    cup._last_refresh = rt.time.monotonic()
    cup.schedule_now()
    cup.schedule()
    assert scheduled == [rt.SETTLE_S]


def test_the_schedulers_run_on_the_event_loop():
    # Dispatcher and time-change targets that are not marked as callbacks are
    # run in a worker thread, where timers are not safe to start or cancel.
    # (The test stubs replace the decorator, so its use is read from the source.)
    import inspect
    from custom_components.xbloom.coffee_lab import todays_cup_runtime as rt
    source = inspect.getsource(rt.TodaysCup)
    for name in ("schedule", "schedule_now", "_schedule", "stop"):
        assert f"@callback\n    def {name}(" in source, name


async def test_use_keeps_the_dose_within_what_the_slider_takes():
    home = _Home()
    cup, *_ = await _cup(home, hub={"id": 42, "name": "Shared"}, library=[])
    await cup.async_refresh()
    import dataclasses
    cup.picks[0] = dataclasses.replace(cup.picks[0], dose_g=30.0)
    real_get = home.get
    home.hass.states.get = lambda eid: (SimpleNamespace(state="18", attributes={"min": 5, "max": 18})
                                        if eid == "number.xbloom_studio_brew_dose" else real_get(eid))
    await cup.async_use()
    assert home.calls[-1][1]["value"] == 18


async def test_the_daily_grams_are_the_coffee_pace_alone():
    home = _Home()
    cup, lab, bag, _ = await _cup(home)
    tea = await lab.store.async_add_bean(name="Green Leaf", status="open", kind="tea",
                                         tracked=True, remaining_g=100.0)
    for n in range(6):
        when = (datetime.now(timezone.utc) - timedelta(days=n, hours=2)).isoformat()
        await lab.async_consume(bean_id=bag.id, grams=17, run_id=f"c{n}", recipe="Daily", brewed_at=when)
        await lab.async_consume(bean_id=tea.id, grams=4, run_id=f"t{n}", brewed_at=when)
    await cup.async_refresh()
    from custom_components.xbloom.coffee_lab.stock import pace
    beans = await lab.store.async_list_beans(selectable_only=False)
    brews = await lab.store.async_list_brews()
    assert cup.daily_g == pytest.approx(pace("coffee", beans, brews, datetime.now(timezone.utc))[1], rel=0.05)


async def test_a_brew_started_during_the_read_keeps_the_pick():
    home = _Home()
    cup, lab, *_ = await _cup(home)
    await cup.async_refresh()
    first = cup.pick
    await lab.store.async_add_bean(name="Valley Lot", status="open", tracked=True,
                                   remaining_g=200.0, bag_size_g=250.0, opened_on=TODAY)
    real = lab.store.async_list_brews

    async def brew_starts(*a, **kw):
        home.status = "grinding"
        return await real(*a, **kw)

    lab.store.async_list_brews = brew_starts
    await cup.async_refresh(reset=True)
    assert cup.pick == first and cup.waiting


async def test_the_card_goes_once_the_days_coffee_is_brewed():
    from custom_components.xbloom.coffee_lab.entities import TodaysCupSensor
    home = _Home()
    cup, lab, bag, _ = await _cup(home)
    lab.todays_cup = cup
    await cup.async_refresh()
    sensor = TodaysCupSensor(lab)
    await sensor.async_read()
    assert sensor._attr_native_value == "Hill Farm"
    assert sensor._attr_extra_state_attributes["due"] is True
    await lab.async_consume(bean_id=bag.id, grams=17, run_id="r9", recipe="Daily",
                            brewed_at=datetime.now(timezone.utc).isoformat())
    await cup.async_refresh(reset=True)
    await sensor.async_read()
    # Not offered again today; the pick is still there for an agent to ask.
    assert sensor._attr_native_value is None
    attrs = sensor._attr_extra_state_attributes
    assert attrs["due"] is False and attrs["bag"] == "Hill Farm"


async def test_a_brew_recorded_hides_the_card_before_any_refresh():
    from custom_components.xbloom.coffee_lab.models import Brew
    home = _Home()
    cup, lab, bag, _ = await _cup(home)
    await cup.async_refresh()
    assert cup.due()
    cup.brew_recorded(Brew(id="x", brewed_at=datetime.now(timezone.utc).isoformat(),
                           recorded_at="", dose_g=17.0, bean_id=bag.id))
    assert not cup.due()


# ── The last cup within what the cup takes ───────────────────────────────────


def _last(dose):
    from custom_components.xbloom.coffee_lab.todays_cup import Pick
    return Pick("b", "Bag", "R", "own", None, "hot", dose, ("last_cup",))


async def test_a_last_cup_is_fitted_to_what_the_cup_takes():
    # The Omni dripper takes 18 g at most: the pick's own 25.5 g is clamped,
    # not replaced by the usual dose.
    cup, *_ = await _cup(_Home(), library=[{"name": "R", "dose_g": 17, "cup_type": 2}])
    assert cup._fit_dose(_last(25.5), 17.0).dose_g == 18.0


async def test_a_last_cup_within_the_cup_keeps_its_dose():
    cup, *_ = await _cup(_Home(), library=[{"name": "R", "dose_g": 17, "cup_type": 3}])
    assert cup._fit_dose(_last(25.0), 17.0).dose_g == 25.0


# ── The rest of the bag, on the Brew tab ─────────────────────────────────────

from custom_components.xbloom.coffee_lab.models import Bean  # noqa: E402


def _rest_home(recipe="R", status="idle", low=5.0, high=25.0):
    home = _Home(status)
    if recipe:
        home.calls.append(("recipe", recipe))
    real = home.get

    def get(entity_id):
        if entity_id == "number.xbloom_studio_brew_dose":
            return SimpleNamespace(state="17", attributes={"min": low, "max": high})
        return real(entity_id)
    home.hass.states.get = get
    return home


def _left(grams):
    return Bean(id="b", name="Bag", status="open", tracked=True, remaining_g=grams, bag_size_g=250.0)


async def _rest_cup(home, cup_type=3):
    cup, lab, bag, _ = await _cup(home, library=[{"name": "R", "dose_g": 17, "cup_type": cup_type}])
    return cup, lab


async def test_the_rest_is_offered_for_a_bag_short_of_two_recipe_doses():
    cup, _ = await _rest_cup(_rest_home())
    assert cup.rest_of_bag_dose(_left(25.5)) == 25.0


async def test_the_rest_is_not_offered_with_two_cups_left():
    cup, _ = await _rest_cup(_rest_home())
    assert cup.rest_of_bag_dose(_left(34.0)) is None


async def test_the_rest_is_not_offered_when_the_cup_would_leave_more_than_five_grams():
    cup, _ = await _rest_cup(_rest_home(high=18.0), cup_type=2)
    assert cup.rest_of_bag_dose(_left(24.0)) is None


async def test_the_rest_within_five_grams_of_the_limit_is_offered_at_the_limit():
    cup, _ = await _rest_cup(_rest_home(high=18.0), cup_type=2)
    assert cup.rest_of_bag_dose(_left(22.0)) == 18.0


async def test_the_rest_is_not_offered_without_a_recipe_or_while_brewing():
    cup, _ = await _rest_cup(_rest_home(recipe=None))
    assert cup.rest_of_bag_dose(_left(25.5)) is None
    cup, _ = await _rest_cup(_rest_home(status="brewing"))
    assert cup.rest_of_bag_dose(_left(25.5)) is None


async def test_using_the_rest_sets_the_dose_slider():
    home = _rest_home()
    cup, lab = await _rest_cup(home)
    bag = await lab.store.async_add_bean(name="Last", status="open", tracked=True, remaining_g=25.5)
    await lab.async_select(bag.id)
    await cup.async_use_rest()
    assert ("number.set_value", {"entity_id": "number.xbloom_studio_brew_dose", "value": 25.0}) in home.calls


async def test_using_the_rest_with_none_to_use_is_refused():
    home = _rest_home()
    cup, lab = await _rest_cup(home)
    bag = await lab.store.async_add_bean(name="Full", status="open", tracked=True, remaining_g=200.0)
    await lab.async_select(bag.id)
    with pytest.raises(HomeAssistantError):
        await cup.async_use_rest()


async def test_the_rest_is_not_offered_while_a_tea_recipe_is_picked():
    cup, _ = await _rest_cup(_rest_home(low=1.0, high=5.0), cup_type=4)
    cup._library = lambda: [{"name": "R", "dose_g": 4, "cup_type": 4}]
    assert cup.rest_of_bag_dose(_left(7.2)) is None


async def test_the_rest_measures_what_the_cup_leaves_from_the_bag_not_the_rounded_dose():
    # 23.4 g with an 18 g limit leaves 5.4 g: the brew would not finish it.
    cup, _ = await _rest_cup(_rest_home(high=18.0), cup_type=2)
    assert cup.rest_of_bag_dose(_left(23.4)) is None


async def test_a_last_cup_the_cup_cannot_finish_is_a_usual_cup():
    # 28 g with the Omni dripper's 18 g leaves 10 g: not the bag's last cup.
    cup, *_ = await _cup(_Home(), library=[{"name": "R", "dose_g": 15, "cup_type": 2}])
    fitted = cup._fit_dose(_last(28.0), 15.0, left=28.0)
    assert fitted.dose_g == 15.0 and "last_cup" not in fitted.reasons


async def test_a_last_cup_the_cup_finishes_stays_one():
    cup, *_ = await _cup(_Home(), library=[{"name": "R", "dose_g": 15, "cup_type": 2}])
    fitted = cup._fit_dose(_last(22.0), 15.0, left=22.0)
    assert fitted.dose_g == 18.0 and "last_cup" in fitted.reasons


# ── By hand: today's bag and grams for a hand brew ───────────────────────────


async def test_by_hand_picks_the_bag_and_the_grams_and_leaves_the_machine_alone():
    home = _Home()
    cup, lab, bag, _ = await _cup(home)
    await cup.async_refresh()
    await cup.async_by_hand()
    assert lab.active_bean_id == bag.id
    assert lab.manual_dose_g == cup.pick.dose_g
    assert not any(c[0] in ("recipe", "number.set_value") for c in home.calls)


async def test_by_hand_on_a_last_cup_takes_all_of_the_bag_whatever_the_machine_takes():
    home = _Home()
    cup, lab, bag, _ = await _cup(home)        # Omni recipe: the machine takes 18 g at most
    await lab.store.async_update_bean(bag.id, remaining_g=25.5)
    await cup.async_refresh()
    await cup.async_by_hand()
    assert lab.manual_dose_g == 25.5


async def test_by_hand_shows_the_manual_brew_controls_when_the_dashboard_has_them():
    home = _Home()
    real = home.get
    home.hass.states.get = lambda e: SimpleNamespace(state="off", attributes={}) if e == "input_boolean.xbloom_show_manual_brew" else real(e)
    cup, *_ = await _cup(home)
    await cup.async_refresh()
    await cup.async_by_hand()
    assert ("input_boolean.turn_on", {"entity_id": "input_boolean.xbloom_show_manual_brew"}) in home.calls


async def test_by_hand_without_the_dashboard_switch_turns_nothing_on():
    home = _Home()
    cup, *_ = await _cup(home)
    await cup.async_refresh()
    await cup.async_by_hand()
    assert not any(c[0] == "input_boolean.turn_on" for c in home.calls)


async def test_by_hand_with_no_cup_on_offer_is_refused():
    home = _Home()
    cup, lab, bag, _ = await _cup(home)
    with pytest.raises(HomeAssistantError):
        await cup.async_by_hand()


async def test_by_hand_takes_the_usual_dose_even_above_what_the_machine_takes():
    home = _Home()
    cup, lab, bag, _ = await _cup(home)        # Omni recipe: the machine takes 18 g at most
    await cup.async_refresh()
    cup._usual = 20.0
    await cup.async_by_hand()
    assert lab.manual_dose_g == 20.0


async def test_by_hand_with_no_usual_dose_takes_the_offered_dose():
    home = _Home()
    cup, lab, bag, _ = await _cup(home)
    await cup.async_refresh()
    cup._usual = None
    await cup.async_by_hand()
    assert lab.manual_dose_g == cup.pick.dose_g


async def test_by_hand_on_the_bag_to_open_takes_the_usual_dose():
    import dataclasses
    home = _Home()
    cup, lab, bag, _ = await _cup(home)
    await cup.async_refresh()
    sealed = await lab.store.async_add_bean(name="Sealed", status="unopened", tracked=True,
                                            remaining_g=250.0, bag_size_g=250.0)
    cup.picks = [dataclasses.replace(cup.pick, bag_id=sealed.id, bag="Sealed", reasons=("open_next",))]
    cup.index = 0
    cup._usual = 17.0
    await cup.async_by_hand()
    assert lab.active_bean_id == sealed.id and lab.manual_dose_g == 17.0


async def test_with_no_cup_on_offer_the_refusal_says_so():
    home = _Home()
    cup, *_ = await _cup(home)
    with pytest.raises(HomeAssistantError) as err:
        await cup.async_by_hand()
    assert err.value.translation_key == "todays_cup_none"


PICKS_CHANGED = "xbloom_todays_cup_picks_changed"


def _picks_events(home):
    return [c.args[1] for c in home.hass.bus.async_fire.call_args_list if c.args[0] == PICKS_CHANGED]


async def _second_bag(lab, name="Valley"):
    bag = await lab.store.async_add_bean(name=name, status="open", tracked=True,
                                         remaining_g=200.0, bag_size_g=250.0, opened_on=TODAY)
    await lab.async_consume(bean_id=bag.id, grams=17, run_id=f"r-{name}", recipe="Daily",
                            brewed_at=YESTERDAY)
    return bag


async def test_first_refresh_fires_no_picks_event():
    home = _Home()
    cup, *_ = await _cup(home)
    await cup.async_refresh()
    assert _picks_events(home) == []


async def test_a_new_cup_fires_the_picks_event_with_the_cups():
    home = _Home()
    cup, lab, bag, _ = await _cup(home)
    await cup.async_refresh()
    second = await _second_bag(lab)
    await cup.async_refresh()
    events = _picks_events(home)
    assert len(events) == 1
    cups = {(c["bag_id"], c["bag"], c["recipe"]) for c in events[0]["cups"]}
    assert cups == {(bag.id, "Hill Farm", "Daily"), (second.id, "Valley", "Daily")}


async def test_the_same_cups_fire_no_picks_event():
    home = _Home()
    cup, *_ = await _cup(home)
    await cup.async_refresh()
    await cup.async_refresh()
    assert _picks_events(home) == []


async def test_reordered_cups_fire_no_picks_event(monkeypatch):
    from custom_components.xbloom.coffee_lab import todays_cup_runtime
    home = _Home()
    cup, lab, _, _ = await _cup(home)
    await _second_bag(lab)
    await cup.async_refresh()
    real = todays_cup_runtime.candidates
    monkeypatch.setattr(todays_cup_runtime, "candidates", lambda *a, **k: list(reversed(real(*a, **k))))
    await cup.async_refresh()
    assert _picks_events(home) == []


async def test_a_cup_no_longer_offered_fires_the_picks_event():
    home = _Home()
    cup, lab, _, _ = await _cup(home)
    second = await _second_bag(lab)
    await cup.async_refresh()
    await lab.store.async_finish_bag(second.id, TODAY)
    await cup.async_refresh()
    events = _picks_events(home)
    assert len(events) == 1
    assert second.id not in {c["bag_id"] for c in events[0]["cups"]}
