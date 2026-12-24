"""Coffee Lab at runtime: counting a brew once, and the active bag."""
import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from xbloom import spec

from custom_components.xbloom.coffee_lab.lab import CoffeeLab
from custom_components.xbloom.coffee_lab.store import LocalStore, ProcessedRuns, UnknownBean
from custom_components.xbloom.const import CONF_BREWERS, CONF_COFFEE_LAB, CONF_COFFEE_LAB_STORE

from .test_coffee_lab_store import FakeStorage

XPOD = spec.CUP_LABEL_TO_API["xPod"]


async def _lab():
    store = LocalStore(FakeStorage())
    runs = ProcessedRuns(FakeStorage())
    await store.async_load()
    await runs.async_load()
    lab = CoffeeLab(store, runs, FakeStorage(), on_change=MagicMock())
    await lab.async_load_state()
    return lab


async def _bag(lab, **values):
    return await lab.store.async_add_bean(**{
        "name": "Kenya", "status": "unopened", "tracked": True, "remaining_g": 250.0,
        **values,
    })


async def test_a_brew_is_taken_from_its_bag_and_recorded():
    lab = await _lab()
    bag = await _bag(lab)
    result = await lab.async_consume(bean_id=bag.id, grams=18, run_id="run-1", recipe="K")
    assert (result.result, result.remaining_g, result.opened) == ("counted", 232.0, True)
    assert (await lab.store.async_get_bean(bag.id)).status == "open"
    [brew] = await lab.store.async_list_brews()
    assert (brew.bean_id, brew.dose_g, brew.run_id, brew.review) == (bag.id, 18.0, "run-1", None)
    lab.on_change.assert_called()


async def test_the_same_completion_twice_counts_once():
    lab = await _lab()
    bag = await _bag(lab)
    await lab.async_consume(bean_id=bag.id, grams=18, run_id="run-1")
    again = await lab.async_consume(bean_id=bag.id, grams=18, run_id="run-1")
    assert again.result == "skipped" and again.reason == "already_counted"
    assert (await lab.store.async_get_bean(bag.id)).remaining_g == 232.0
    assert len(await lab.store.async_list_brews()) == 1


async def test_two_deliveries_at_once_still_count_once():
    lab = await _lab()
    bag = await _bag(lab, tracked=False, remaining_g=None, status="open")
    real_create = lab.store.async_create_brew

    async def slow_create(brew):
        # A store that waits on the network while writing, as Notion does.
        await asyncio.sleep(0.01)
        return await real_create(brew)

    lab.store.async_create_brew = slow_create
    results = await asyncio.gather(*(
        lab.async_consume(bean_id=bag.id, grams=18, run_id="run-1") for _ in range(2)
    ))
    assert sorted(r.result for r in results) == ["recorded", "skipped"]
    assert len(await lab.store.async_list_brews()) == 1


async def test_a_brew_with_no_bag_is_recorded_for_review_never_guessed():
    lab = await _lab()
    await _bag(lab)
    result = await lab.async_consume(bean_id=None, grams=18, run_id="run-1")
    assert (result.result, result.reason) == ("flagged", "no_bag")
    [brew] = await lab.store.async_list_brews()
    assert brew.bean_id is None and brew.review.reason == "no_bag"


async def test_more_than_is_left_leaves_the_bag_alone():
    lab = await _lab()
    bag = await _bag(lab, remaining_g=10.0, status="open")
    result = await lab.async_consume(bean_id=bag.id, grams=18, run_id="run-1")
    assert result.result == "flagged"
    assert (await lab.store.async_get_bean(bag.id)).remaining_g == 10.0
    [brew] = await lab.store.async_list_brews()
    assert brew.bean_id == bag.id and brew.review.reason == "more_than_left"


async def test_an_untracked_bag_s_brew_is_recorded_against_it():
    lab = await _lab()
    bag = await _bag(lab, tracked=False, remaining_g=None, status="open")
    result = await lab.async_consume(bean_id=bag.id, grams=18, run_id="run-1")
    assert (result.result, result.reason) == ("recorded", "untracked")
    [brew] = await lab.store.async_list_brews()
    assert brew.bean_id == bag.id


async def test_an_xpod_brew_is_recorded_against_no_bag():
    lab = await _lab()
    bag = await _bag(lab)
    result = await lab.async_consume(bean_id=bag.id, grams=15, run_id="r", cup_type=XPOD)
    assert result.result == "recorded"
    [brew] = await lab.store.async_list_brews()
    assert brew.bean_id is None and brew.dripper == "xPod"
    assert (await lab.store.async_get_bean(bag.id)).remaining_g == 250.0


async def test_the_active_bag_survives_a_restart_and_clears_when_finished():
    state = FakeStorage()
    lab = await _lab()
    lab._state_storage = state
    bag = await _bag(lab, status="open", remaining_g=10.0)
    await lab.async_select(bag.id)
    restarted = CoffeeLab(lab.store, lab._runs, state)
    await restarted.async_load_state()
    assert (await restarted.async_active_bean()).id == bag.id
    await restarted.async_finish(bag.id)
    assert await restarted.async_active_bean() is None


async def test_a_finished_bag_cannot_be_selected():
    lab = await _lab()
    bag = await _bag(lab, status="finished")
    with pytest.raises(UnknownBean):
        await lab.async_select(bag.id)


async def test_two_bags_of_one_name_are_both_offered():
    lab = await _lab()
    await _bag(lab)
    await _bag(lab, status="open")
    await _bag(lab, status="finished")
    assert len(await lab.async_matching("kenya")) == 2


@pytest.mark.parametrize("values, refusal", [
    ({"status": "unopened"}, "bag_unopened"),
    ({"status": "open", "remaining_g": 40.0}, "bag_not_empty"),
    ({"status": "open", "remaining_g": 12.0}, None),
    ({"status": "open", "tracked": False, "remaining_g": None}, None),
])
async def test_when_a_bag_may_be_finished(values, refusal):
    lab = await _lab()
    assert CoffeeLab.finish_refusal(await _bag(lab, **values)) == refusal


async def test_stats_read_the_record():
    lab = await _lab()
    bag = await _bag(lab)
    await lab.async_consume(bean_id=bag.id, grams=18, run_id="r1",
                            brewed_at="2026-09-25T09:00:00+05:00")
    now = datetime(2026, 9, 26, 10, tzinfo=ZoneInfo("Etc/GMT-5"))
    report = await lab.async_stats("last_7_days", now)
    assert (report.now.brews, report.now.coffee_g) == (1, 18.0)
    assert report.habits["days_brewed"] == 1
    assert report.habits["top_coffee"] == {"name": "Kenya", "brews": 1}


# ── The switch ───────────────────────────────────────────────────────────────


async def test_the_switch_is_in_the_options_menu_and_off_by_default():
    from custom_components.xbloom.config_flow import XBloomOptionsFlow

    entry = MagicMock()
    entry.data = {}
    entry.entry_id = "e1"
    flow = XBloomOptionsFlow(entry)
    flow.config_entry = entry
    flow.hass = MagicMock()
    flow.hass.async_create_task = MagicMock(side_effect=lambda coro: coro.close())
    flow.hass.config_entries.async_reload = AsyncMock()

    form = await flow.async_step_coffee_lab()
    assert form["step_id"] == "coffee_lab"

    await flow.async_step_coffee_lab(
        {"enable": True, "brewers": ["V60", " ", "Hario Switch", "V60 "]}
    )
    # Blank and repeated brewers dropped, the order kept.
    flow.hass.config_entries.async_update_entry.assert_called_once_with(
        entry, data={
            CONF_COFFEE_LAB: True, CONF_BREWERS: ["V60", "Hario Switch"],
            CONF_COFFEE_LAB_STORE: "local",
        }
    )


async def test_a_brew_already_in_the_record_is_not_counted_again():
    # Home Assistant's own list of counted runs can be lost to a restore; the
    # store's record of the brew is the second guard.
    lab = await _lab()
    bag = await _bag(lab)
    await lab.async_consume(bean_id=bag.id, grams=18, run_id="run-1")
    lab._runs._run_ids = []
    again = await lab.async_consume(bean_id=bag.id, grams=18, run_id="run-1")
    assert again.result == "skipped"
    assert (await lab.store.async_get_bean(bag.id)).remaining_g == 232.0


async def test_a_bag_finished_by_hand_or_by_a_brew_records_the_day():
    lab = await _lab()
    by_hand = await _bag(lab, status="open", remaining_g=10.0)
    assert (await lab.async_finish(by_hand.id)).finished_on
    by_brew = await _bag(lab, status="open", remaining_g=20.0)
    await lab.async_consume(bean_id=by_brew.id, grams=18, run_id="r")
    after = await lab.store.async_get_bean(by_brew.id)
    assert after.status == "finished" and after.finished_on


def _options_flow(data):
    from custom_components.xbloom.config_flow import XBloomOptionsFlow

    entry = MagicMock()
    entry.data = data
    entry.entry_id = "e1"
    flow = XBloomOptionsFlow(entry)
    flow.config_entry = entry
    flow.hass = MagicMock()
    flow.hass.async_create_task = MagicMock(side_effect=lambda coro: coro.close())
    flow.hass.config_entries.async_reload = AsyncMock()
    return flow, entry


async def test_coffee_lab_keeps_a_shopping_list_and_a_phone():
    from custom_components.xbloom.const import CONF_STOCK_LIST, CONF_STOCK_NOTIFY
    flow, entry = _options_flow({})
    await flow.async_step_coffee_lab({"enable": True, "brewers": ["V60"],
                                      "stock_list": "todo.test_list",
                                      "stock_notify": " notify.mobile_app_test "})
    data = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert (data[CONF_STOCK_LIST], data[CONF_STOCK_NOTIFY]) == ("todo.test_list", "notify.mobile_app_test")


async def test_a_phone_that_is_not_a_notify_service_is_refused():
    flow, entry = _options_flow({})
    form = await flow.async_step_coffee_lab({"enable": True, "brewers": ["V60"],
                                             "stock_notify": "light.kitchen"})
    assert form["errors"] == {"stock_notify": "notify_service_invalid"}
    flow.hass.config_entries.async_update_entry.assert_not_called()


async def test_a_list_and_phone_left_empty_are_dropped():
    from custom_components.xbloom.const import CONF_STOCK_LIST, CONF_STOCK_NOTIFY
    flow, entry = _options_flow({CONF_STOCK_LIST: "todo.old", CONF_STOCK_NOTIFY: "notify.old"})
    await flow.async_step_coffee_lab({"enable": True, "brewers": ["V60"], "stock_notify": ""})
    data = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert CONF_STOCK_LIST not in data and CONF_STOCK_NOTIFY not in data




async def test_a_phone_whose_notify_service_does_not_exist_is_refused():
    flow, entry = _options_flow({})
    flow.hass.services.has_service = lambda domain, service: service == "mobile_app_test"
    form = await flow.async_step_coffee_lab({"enable": True, "brewers": ["V60"],
                                             "stock_notify": "notify.mobile_app_typo"})
    assert form["errors"] == {"stock_notify": "notify_service_unknown"}


async def test_a_saved_phone_that_has_gone_does_not_block_the_other_settings():
    from custom_components.xbloom.const import CONF_STOCK_NOTIFY
    flow, entry = _options_flow({CONF_STOCK_NOTIFY: "notify.mobile_app_old"})
    flow.hass.services.has_service = lambda domain, service: False
    result = await flow.async_step_coffee_lab({"enable": False, "brewers": ["V60"],
                                               "stock_notify": "notify.mobile_app_old"})
    assert not result.get("errors")


_NOTION = {"coffee_lab": True, "coffee_lab_store": "notion", "notion_token": "secret_x",
           "notion_page": "p", "notion_beans_db": "b", "notion_brews_db": "r"}


async def test_a_setting_changed_with_notion_already_connected_asks_nothing_of_notion():
    from custom_components.xbloom.const import CONF_STOCK_NOTIFY
    flow, entry = _options_flow(dict(_NOTION))
    result = await flow.async_step_coffee_lab({"enable": True, "brewers": ["V60"], "store": "notion",
                                               "stock_notify": "notify.mobile_app_test"})
    assert result["type"] != "form"
    data = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert data[CONF_STOCK_NOTIFY] == "notify.mobile_app_test" and data["notion_token"] == "secret_x"


async def test_reconnect_notion_asks_for_it_again():
    flow, entry = _options_flow(dict(_NOTION))
    result = await flow.async_step_coffee_lab({"enable": True, "brewers": ["V60"], "store": "notion",
                                               "notion_reconnect": True})
    assert result["step_id"] == "coffee_lab_notion"


async def test_switching_to_notion_asks_for_it():
    flow, entry = _options_flow({"coffee_lab": True, "coffee_lab_store": "local"})
    result = await flow.async_step_coffee_lab({"enable": True, "brewers": ["V60"], "store": "notion"})
    assert result["step_id"] == "coffee_lab_notion"


async def test_the_totals_stand_when_the_bags_cannot_be_read():
    from homeassistant.exceptions import HomeAssistantError

    lab = await _lab()
    bag = await _bag(lab)
    await lab.async_consume(bean_id=bag.id, grams=18, run_id="r1",
                            brewed_at="2026-09-25T09:00:00+05:00")
    lab.store.async_list_beans = AsyncMock(side_effect=HomeAssistantError("down"))
    now = datetime(2026, 9, 26, 10, tzinfo=ZoneInfo("Etc/GMT-5"))
    report = await lab.async_stats("last_7_days", now)
    assert report.now.brews == 1 and report.habits == {}


async def test_a_rolling_period_s_habits_count_its_own_number_of_days():
    lab = await _lab()
    bag = await _bag(lab)
    zone = ZoneInfo("Etc/GMT-5")
    for day, hour in ((19, 11), (20, 9), (26, 8)):
        await lab.async_consume(bean_id=bag.id, grams=17, run_id=f"r{day}",
                                brewed_at=f"2026-09-{day}T{hour:02d}:00:00+05:00")
    report = await lab.async_stats("last_7_days", datetime(2026, 9, 26, 10, tzinfo=zone))
    # The brew on the 19th is in the week's totals but before its seven days.
    assert report.now.brews == 3
    assert (report.habits["days_in_period"], report.habits["days_brewed"]) == (7, 2)


async def test_a_sealed_bag_is_counted_from_its_size_once_brewed():
    lab = await _lab()
    bag = await _bag(lab, tracked=False, remaining_g=None, status="unopened", bag_size_g=250.0)
    result = await lab.async_consume(bean_id=bag.id, grams=17, run_id="run-1",
                                     brewed_at="2026-09-25T09:00:00+05:00")
    assert (result.result, result.remaining_g, result.opened) == ("counted", 233.0, True)
    after = await lab.store.async_get_bean(bag.id)
    assert (after.tracked, after.remaining_g, after.status, after.opened_on) == (True, 233.0, "open", "2026-09-25")


async def test_every_brew_written_is_told_at_once():
    lab = await _lab()
    bag = await _bag(lab)
    told = []
    lab.on_brew_recorded = told.append
    await lab.async_consume(bean_id=bag.id, grams=18, run_id="r1", recipe="K")
    untracked = await _bag(lab, name="Other", tracked=False, remaining_g=None, status="open")
    await lab.async_consume(bean_id=untracked.id, grams=18, run_id="r2")
    await lab.async_consume(bean_id=None, grams=18, run_id="r3")
    assert len(told) == 3 and all(b.dose_g == 18 for b in told)


@pytest.mark.parametrize("enable", [False, True])
async def test_switching_coffee_lab_off_or_on_keeps_where_it_is_kept(enable):
    flow, entry = _options_flow({**_NOTION, "coffee_lab": not enable})
    await flow.async_step_coffee_lab({"enable": enable, "brewers": ["V60"], "store": "notion"})
    assert flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]["coffee_lab_store"] == "notion"


async def test_notion_chosen_while_switched_off_and_never_connected_is_not_kept():
    flow, entry = _options_flow({"coffee_lab_store": "local"})
    await flow.async_step_coffee_lab({"enable": False, "brewers": ["V60"], "store": "notion"})
    assert flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]["coffee_lab_store"] == "local"
