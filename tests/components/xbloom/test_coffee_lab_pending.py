"""Brews that cannot reach the store wait in Home Assistant (coffee_lab/pending.py).

A store kept in Notion can fail at any of its writes. These tests fail it on
purpose — at reading the bag, at writing the bag, at writing the row — and
check the brew is kept, retried, and in the end counted exactly once.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.xbloom.coffee_lab.lab import CoffeeLab
from custom_components.xbloom.coffee_lab.pending import PendingBrews
from custom_components.xbloom.coffee_lab.store import LocalStore, ProcessedRuns

from .test_coffee_lab_store import FakeStorage


class FlakyStore(LocalStore):
    """A local store that refuses chosen writes until told it is back."""

    def __init__(self, storage) -> None:
        super().__init__(storage)
        self.down: set[str] = set()

    def _check(self, method: str) -> None:
        if method in self.down:
            raise HomeAssistantError(f"{method}: store unreachable")

    async def async_get_bean(self, bean_id):
        self._check("get_bean")
        return await super().async_get_bean(bean_id)

    async def async_apply_bean_update(self, *args, **kwargs):
        self._check("bean_update")
        return await super().async_apply_bean_update(*args, **kwargs)

    async def async_create_brew(self, brew):
        self._check("create_brew")
        return await super().async_create_brew(brew)


async def _lab(pending_storage=None):
    store = FlakyStore(FakeStorage())
    runs = ProcessedRuns(FakeStorage())
    pending = PendingBrews(pending_storage or FakeStorage())
    await store.async_load()
    await runs.async_load()
    await pending.async_load()
    lab = CoffeeLab(store, runs, FakeStorage(), on_change=MagicMock(), pending=pending)
    await lab.async_load_state()
    bag = await store.async_add_bean(name="Kenya", status="open", tracked=True, remaining_g=100.0)
    return lab, store, bag


async def _remaining(store, bag):
    return (await store.async_get_bean(bag.id)).remaining_g


@pytest.mark.parametrize("failing", ["get_bean", "bean_update", "create_brew"])
async def test_a_brew_the_store_refuses_waits_and_is_counted_once(failing):
    lab, store, bag = await _lab()
    store.down = {failing}
    result = await lab.async_consume(bean_id=bag.id, grams=17, run_id="manual-1", brewer="V60")
    assert result.result == "queued" and failing in result.reason
    assert len(lab.pending) == 1
    assert lab.last_count["result"] == "queued"

    # Still down: retrying changes nothing and keeps it.
    assert await lab.async_retry_pending() == 1

    store.down = set()
    assert await lab.async_retry_pending() == 0
    assert await _remaining(store, bag) == 83.0, "taken from the bag exactly once"
    assert lab.last_count["result"] == "counted", "no longer shown as waiting"
    [brew] = await store.async_list_brews()
    assert (brew.run_id, brew.dose_g, brew.brewer) == ("manual-1", 17.0, "V60")


async def test_the_time_of_a_waiting_brew_is_when_it_happened():
    lab, store, bag = await _lab()
    store.down = {"get_bean"}
    await lab.async_consume(bean_id=bag.id, grams=17, run_id="manual-1")
    queued = lab.pending.oldest["args"]["brewed_at"]
    store.down = set()
    await lab.async_retry_pending()
    [brew] = await store.async_list_brews()
    assert brew.brewed_at == queued


async def test_a_brew_reported_without_an_id_gets_one_and_is_written_once():
    lab, store, bag = await _lab()
    store.down = {"create_brew"}
    await lab.async_consume(bean_id=bag.id, grams=17, run_id=None, brewer="V60")
    store.down = set()
    await lab.async_retry_pending()
    await lab.async_retry_pending()
    [brew] = await store.async_list_brews()
    assert brew.run_id.startswith("lab-")
    assert await _remaining(store, bag) == 83.0


async def test_brews_wait_in_order_behind_one_that_cannot_be_counted():
    lab, store, bag = await _lab()
    store.down = {"get_bean"}
    first = await lab.async_consume(bean_id=bag.id, grams=10, run_id="a")
    store.down = set()
    # The store is back, but the new brew still goes after the waiting one.
    second = await lab.async_consume(bean_id=bag.id, grams=20, run_id="b")
    assert (first.result, second.result) == ("queued", "counted")
    assert second.remaining_g == 70.0, "the first brew was counted before it"
    assert [b.run_id for b in await store.async_list_brews()] in (["a", "b"], ["b", "a"])
    assert len(lab.pending) == 0


async def test_a_second_delivery_of_a_waiting_brew_is_refused():
    lab, store, bag = await _lab()
    store.down = {"get_bean"}
    await lab.async_consume(bean_id=bag.id, grams=17, run_id="run-1")
    again = await lab.async_consume(bean_id=bag.id, grams=17, run_id="run-1")
    assert (again.result, again.reason) == ("skipped", "already_queued")
    assert len(lab.pending) == 1


async def test_waiting_brews_survive_a_restart():
    storage = FakeStorage()
    lab, store, bag = await _lab(storage)
    store.down = {"bean_update"}
    await lab.async_consume(bean_id=bag.id, grams=17, run_id="run-1")
    reloaded = PendingBrews(storage)
    await reloaded.async_load()
    assert [e["run_id"] for e in reloaded.entries] == ["run-1"]


async def test_a_stopped_brew_waits_too():
    lab, store, bag = await _lab()
    store.down = {"create_brew"}
    result = await lab.async_record_stopped(bean_id=bag.id, grams=17, run_id="stop-1")
    assert result.result == "queued"
    store.down = set()
    await lab.async_retry_pending()
    [brew] = await store.async_list_brews()
    assert (brew.run_id, brew.outcome) == ("stop-1", "stopped")
    assert await _remaining(store, bag) == 100.0, "a stopped brew leaves the bag alone"


async def test_a_brew_that_cannot_be_counted_does_not_hold_back_the_next():
    """A fault in this code, not the store, is kept but stepped past."""
    lab, store, bag = await _lab()
    real_create = store.async_create_brew

    async def broken_once(brew):
        if brew.run_id == "bad":
            raise KeyError("bug")
        return await real_create(brew)

    store.async_create_brew = broken_once
    bad = await lab.async_consume(bean_id=None, grams=17, run_id="bad")
    good = await lab.async_consume(bean_id=bag.id, grams=20, run_id="good")
    assert bad.result == "queued" and "KeyError" in bad.reason
    assert good.result == "counted"
    assert [e["run_id"] for e in lab.pending.entries] == ["bad"]


async def test_a_brew_the_store_refuses_does_not_hold_back_the_next():
    """Refused, not unreachable: kept, but stepped past, so later brews are saved."""
    from custom_components.xbloom.coffee_lab.store import StoreRefused

    lab, store, bag = await _lab()
    real_create = store.async_create_brew

    async def refuses_once(brew):
        if brew.run_id == "refused":
            raise StoreRefused("a value the store will not take")
        return await real_create(brew)

    store.async_create_brew = refuses_once
    refused = await lab.async_consume(bean_id=bag.id, grams=17, run_id="refused")
    later = await lab.async_consume(bean_id=bag.id, grams=20, run_id="later")
    assert refused.result == "queued"
    assert later.result == "counted"
    assert [e["run_id"] for e in lab.pending.entries] == ["refused"]


async def test_a_bag_write_that_landed_but_was_not_answered_is_not_taken_twice():
    lab, store, bag = await _lab()
    real_update = store.async_apply_bean_update
    calls = []

    async def lands_then_times_out(*args, **kwargs):
        calls.append(1)
        await real_update(*args, **kwargs)
        if len(calls) == 1:
            raise HomeAssistantError("timed out after writing")

    store.async_apply_bean_update = lands_then_times_out
    first = await lab.async_consume(bean_id=bag.id, grams=20, run_id="r1")
    assert first.result == "queued" and await _remaining(store, bag) == 80.0
    await lab.async_retry_pending()
    assert await _remaining(store, bag) == 80.0, "the dose is taken once"
    assert lab.pending.entries == [] and len(calls) == 1
    assert [b.run_id for b in await store.async_list_brews()] == ["r1"]


def test_notion_tells_a_refusal_from_being_unreachable():
    from custom_components.xbloom.coffee_lab import notion
    from custom_components.xbloom.coffee_lab.store import StoreRefused

    client = MagicMock()
    store = notion.NotionStore(client, MagicMock())
    for status, refused in ((400, True), (404, True), (None, False), (429, False), (503, False)):
        client.call = AsyncMock(side_effect=notion.NotionError(status, "x"))
        with pytest.raises(HomeAssistantError) as raised:
            asyncio.run(store._call("GET", "/x"))
        assert isinstance(raised.value, StoreRefused) is refused, status


async def test_a_brewer_name_the_store_cannot_keep_is_refused_before_counting():
    lab, store, bag = await _lab()
    with pytest.raises(HomeAssistantError) as raised:
        await actions.consume(lab, {"bean_id": bag.id, "grams": 17, "brewer": "V60, Hario"})
    assert raised.value.translation_key == "brewer_invalid"
    assert await _remaining(store, bag) == 100.0


# ── Before the queue: the bag must not have to be read ───────────────────────
#
# Found by cutting Home Assistant off from Notion on a real install: the manual
# brew button and an agent's report both read the bag before counting, so with
# the store down they failed before the brew was ever queued.

from custom_components.xbloom.coffee_lab import actions  # noqa: E402


async def test_a_manual_brew_is_queued_when_the_bag_cannot_be_read():
    lab, store, bag = await _lab()
    await lab.async_select(bag.id)
    await lab.async_set_manual_dose(17)
    store.down = {"get_bean"}
    facts = await actions.record_manual_brew(lab, {})
    assert facts["result"] == "queued"
    assert lab.pending.oldest["args"]["bean_id"] == bag.id
    store.down = set()
    await lab.async_retry_pending()
    assert await _remaining(store, bag) == 83.0


async def test_a_reported_brew_by_bag_id_is_queued_when_the_bag_cannot_be_read():
    lab, store, bag = await _lab()
    store.down = {"get_bean"}
    facts = await actions.consume(lab, {"bean_id": bag.id, "grams": 17, "brewer": "V60"})
    assert facts["result"] == "queued"


async def test_a_reported_brew_by_name_needs_the_store_to_find_the_bag():
    lab, store, bag = await _lab()

    async def down(**kwargs):
        raise HomeAssistantError("store unreachable")

    store.async_list_beans = down
    with pytest.raises(HomeAssistantError):
        await actions.consume(lab, {"bean": "Kenya", "grams": 17})
    assert len(lab.pending) == 0


async def test_an_unknown_bag_is_still_refused():
    from homeassistant.exceptions import ServiceValidationError

    lab, store, bag = await _lab()
    with pytest.raises(ServiceValidationError):
        await actions.consume(lab, {"bean_id": "no-such-bag", "grams": 17})


async def test_a_retried_brew_still_asks_to_finish_the_bag_it_left_short():
    lab, store, bag = await _lab()
    await store.async_update_bean(bag.id, remaining_g=25.5)
    store.down = {"create_brew"}
    await lab.async_consume(bean_id=bag.id, grams=17, run_id="r1")
    assert lab.finish_question is None
    store.down = set()
    await lab.async_retry_pending()
    assert lab.finish_question["bean_id"] == bag.id and lab.finish_question["remaining_g"] == 8.5


async def test_a_retried_brew_that_empties_a_bag_waits_for_the_last_one():
    lab, store, bag = await _lab()
    await store.async_add_bean(name="Kenya", status="unopened", tracked=True, remaining_g=250.0)
    await store.async_update_bean(bag.id, remaining_g=15.0)
    store.down = {"create_brew"}
    await lab.async_consume(bean_id=bag.id, grams=15, run_id="r1")
    store.down = set()
    await lab.async_retry_pending()
    assert (await store.async_get_bean(bag.id)).status == "finished"
    assert lab.bag_question is None


# ── A bag changed, or the integration reloaded, in the middle of a count ─────


def _hold(store, method):
    """Make a store call wait halfway; returns (reached, release)."""
    reached, release = asyncio.Event(), asyncio.Event()
    real = getattr(store, method)

    async def held(*args, **kwargs):
        reached.set()
        await release.wait()
        return await real(*args, **kwargs)

    setattr(store, method, held)
    return reached, release


@pytest.mark.parametrize("change, left", [
    (lambda lab, bag: lab.async_start_tracking(bag.id, 50.0), 50.0),
    (lambda lab, bag: actions.start_tracking(lab, {"bean_id": bag.id, "grams": 50}), 50.0),
    (lambda lab, bag: actions.update_bean(lab, {"bean_id": bag.id, "kind": "xpod"}), None),
])
async def test_a_bag_changed_while_a_brew_is_taken_from_it_keeps_the_change(change, left):
    lab, store, bag = await _lab()
    # The count has read 100 g and is about to write what is left of it.
    reached, release = _hold(store, "async_apply_bean_update")
    count = asyncio.ensure_future(lab.async_consume(bean_id=bag.id, grams=18, run_id="r1"))
    await reached.wait()
    changed = asyncio.ensure_future(change(lab, bag))
    for _ in range(5):
        await asyncio.sleep(0)
    release.set()
    assert (await count).result == "counted"
    await changed
    assert await _remaining(store, bag) == left


async def test_finishing_a_bag_waits_for_the_brew_being_taken_from_it():
    lab, store, bag = await _lab()
    reached, release = _hold(store, "async_apply_bean_update")
    count = asyncio.ensure_future(lab.async_consume(bean_id=bag.id, grams=18, run_id="r1"))
    await reached.wait()
    finish = asyncio.ensure_future(lab.async_finish(bag.id))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(count, finish)
    done = await store.async_get_bean(bag.id)
    assert (done.status, done.remaining_g) == ("finished", 82.0)


async def test_closing_finishes_one_brew_and_leaves_the_others_for_the_next_lab():
    storage = FakeStorage()
    lab, store, bag = await _lab(storage)
    reached, release = _hold(store, "async_create_brew")

    def brew(run_id):
        return asyncio.ensure_future(lab.async_consume(bean_id=bag.id, grams=10, run_id=run_id))

    counts = [brew("a"), brew("b")]
    await reached.wait()
    closed = asyncio.ensure_future(lab.async_close())
    await asyncio.sleep(0)
    # One more completes while the integration is unloading.
    counts.append(brew("c"))
    await asyncio.sleep(0)
    assert not closed.done()
    release.set()
    await closed
    assert all(c.done() for c in counts), "nothing of it runs on beside the next lab"
    assert [c.result().result for c in counts] == ["counted", "queued", "queued"]

    pending = PendingBrews(storage)
    await pending.async_load()
    after = CoffeeLab(store, ProcessedRuns(FakeStorage()), FakeStorage(), pending=pending)
    await after.async_load_state()
    assert await after.async_retry_pending() == 0
    assert sorted(b.run_id for b in await store.async_list_brews()) == ["a", "b", "c"]
    assert await _remaining(store, bag) == 70.0


@pytest.mark.parametrize("failing", ["get_bean", "bean_update", "create_brew"])
async def test_a_bag_weighed_while_its_brew_waits_is_not_taken_from_again(failing):
    lab, store, bag = await _lab()
    store.down = {failing}
    await lab.async_consume(bean_id=bag.id, grams=18, run_id="r1")
    store.down = set()
    await lab.async_start_tracking(bag.id, 80.0)
    assert await lab.async_retry_pending() == 0
    assert await _remaining(store, bag) == 80.0
    assert [b.run_id for b in await store.async_list_brews()] == ["r1"]


async def test_an_answer_lost_after_the_write_then_a_weighing_takes_the_dose_once():
    lab, store, bag = await _lab()
    real = store.async_apply_bean_update

    async def lost(*args, **kwargs):
        await real(*args, **kwargs)
        raise HomeAssistantError("timeout")

    store.async_apply_bean_update = lost
    assert (await lab.async_consume(bean_id=bag.id, grams=18, run_id="r1")).result == "queued"
    store.async_apply_bean_update = real
    await lab.async_start_tracking(bag.id, 80.0)
    assert await lab.async_retry_pending() == 0
    assert await _remaining(store, bag) == 80.0


async def test_weighing_one_bag_leaves_the_brews_of_another_to_be_taken():
    lab, store, bag = await _lab()
    other = await store.async_add_bean(name="Brazil", status="open", tracked=True, remaining_g=100.0)
    store.down = {"get_bean"}
    await lab.async_consume(bean_id=other.id, grams=18, run_id="r1")
    store.down = set()
    await lab.async_start_tracking(bag.id, 50.0)
    await lab.async_retry_pending()
    assert (await _remaining(store, bag), await _remaining(store, other)) == (50.0, 82.0)


async def test_a_sealed_bag_weighed_while_its_first_brew_waits_is_opened():
    lab, store, _bag = await _lab()
    sealed = await store.async_add_bean(name="Kenya", status="unopened", bag_size_g=250.0)
    store.down = {"get_bean"}
    await lab.async_consume(bean_id=sealed.id, grams=18, run_id="r1")
    store.down = set()
    bean = await lab.async_start_tracking(sealed.id, 230.0)
    assert (bean.status, bean.remaining_g) == ("open", 230.0) and bean.opened_on


async def test_unloading_waits_for_a_brew_being_recorded():
    from types import SimpleNamespace
    from custom_components.xbloom import async_unload_entry
    lab, store, bag = await _lab()
    reached, release = _hold(store, "async_create_brew")
    count = asyncio.ensure_future(lab.async_consume(bean_id=bag.id, grams=10, run_id="r1"))
    await reached.wait()
    hass = MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    entry = SimpleNamespace(runtime_data=SimpleNamespace(coffee_lab=lab))
    unload = asyncio.ensure_future(async_unload_entry(hass, entry))
    for _ in range(5):
        await asyncio.sleep(0)
    assert not unload.done()
    release.set()
    assert await unload is True
    assert len(lab.pending) == 0 and len(await store.async_list_brews()) == 1
    await count


async def test_unloading_does_not_wait_for_ever(monkeypatch):
    from types import SimpleNamespace
    import custom_components.xbloom as component
    monkeypatch.setattr(component, "COUNT_SETTLE_S", 0.01)
    lab, store, bag = await _lab()
    reached, _release = _hold(store, "async_create_brew")
    count = asyncio.ensure_future(lab.async_consume(bean_id=bag.id, grams=10, run_id="r1"))
    await reached.wait()
    hass = MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    entry = SimpleNamespace(runtime_data=SimpleNamespace(coffee_lab=lab))
    assert await component.async_unload_entry(hass, entry) is True
    count.cancel()


async def test_a_bag_weighed_as_a_brew_finishes_it_is_open_again():
    lab, store, bag = await _lab()
    await lab.async_start_tracking(bag.id, 18.0)
    reached, release = _hold(store, "async_apply_bean_update")
    count = asyncio.ensure_future(lab.async_consume(bean_id=bag.id, grams=18, run_id="r1"))
    await reached.wait()
    weigh = asyncio.ensure_future(lab.async_start_tracking(bag.id, 50.0))
    await asyncio.sleep(0)
    release.set()
    assert (await count).finished
    await weigh
    after = await store.async_get_bean(bag.id)
    assert (after.status, after.remaining_g, after.finished_on) == ("open", 50.0, "")
    assert lab.bag_question is None


@pytest.mark.parametrize("then", [
    lambda lab, bag: lab.async_finish(bag.id),
    lambda lab, bag: lab.async_start_tracking(bag.id, 150.0),
])
async def test_a_late_row_asks_about_the_bag_as_it_is_now(then):
    lab, store, bag = await _lab()
    store.down = {"get_bean"}
    await lab.async_consume(bean_id=bag.id, grams=18, run_id="r1")
    store.down = set()
    await lab.async_start_tracking(bag.id, 15.0)
    await then(lab, bag)
    await lab.async_retry_pending()
    assert lab.finish_question is None


async def test_closing_waits_for_a_weighing_behind_it():
    storage = FakeStorage()
    lab, store, bag = await _lab(storage)
    store.down = {"get_bean"}
    await lab.async_consume(bean_id=bag.id, grams=18, run_id="b")
    store.down = set()
    reached, release = _hold(store, "async_update_bean")
    change = asyncio.ensure_future(lab.async_change_bag(bag.id, roaster="Somewhere"))
    await reached.wait()
    closed = asyncio.ensure_future(lab.async_close())
    await asyncio.sleep(0)
    weigh = asyncio.ensure_future(lab.async_start_tracking(bag.id, 80.0))
    await asyncio.sleep(0)
    release.set()
    await closed
    assert weigh.done() and change.done()
    pending = PendingBrews(storage)
    await pending.async_load()
    after = CoffeeLab(store, ProcessedRuns(FakeStorage()), FakeStorage(), pending=pending)
    await after.async_load_state()
    assert await after.async_retry_pending() == 0
    assert await _remaining(store, bag) == 80.0


async def test_a_brew_charged_to_the_wrong_kind_is_still_flagged_after_a_weighing():
    lab, store, _bag = await _lab()
    box = await store.async_add_bean(name="Pods", kind="xpod", status="open", tracked=True, pods_left=8)
    store.down = {"get_bean"}
    await lab.async_consume(bean_id=box.id, grams=18, run_id="r1")
    store.down = set()
    await lab.async_start_tracking(box.id, pods=5)
    await lab.async_retry_pending()
    [brew] = await store.async_list_brews()
    assert brew.review is not None and (await store.async_get_bean(box.id)).pods_left == 5


async def test_a_sealed_bag_opened_by_a_weighing_was_opened_the_day_of_its_brew():
    lab, store, _bag = await _lab()
    sealed = await store.async_add_bean(name="Kenya", status="unopened", bag_size_g=250.0)
    store.down = {"get_bean"}
    await lab.async_consume(bean_id=sealed.id, grams=18, run_id="r1", brewed_at="2026-01-05T12:00:00+00:00")
    store.down = set()
    assert (await lab.async_start_tracking(sealed.id, 230.0)).opened_on == "2026-01-05"


@pytest.mark.parametrize("weighed", [None, 50.0])
async def test_a_late_row_asks_to_buy_again_only_for_a_bag_still_finished(weighed):
    lab, store, bag = await _lab()
    store.down = {"create_brew"}
    await lab.async_consume(bean_id=bag.id, grams=100, run_id="r1")
    if weighed:
        await lab.async_start_tracking(bag.id, weighed)
    store.down = set()
    assert await lab.async_retry_pending() == 0
    assert (lab.bag_question is None) is bool(weighed)
