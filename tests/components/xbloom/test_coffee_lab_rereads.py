"""How often Coffee Lab asks its store: once per change, never once per reader.

Notion takes about three queries a second. A number stepped quickly, with every
entity reading for itself, asked for hundreds.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from homeassistant.exceptions import HomeAssistantError

from custom_components.xbloom.coffee_lab import notion as module
from custom_components.xbloom.coffee_lab.entities import (
    BagsSensor, ChosenBagGramsNumber, ManualBrewerSelect, ManualDoseNumber,
)
from custom_components.xbloom.coffee_lab.notion import (
    Databases, NotionClient, NotionError, NotionStore, _retry_after,
)
from custom_components.xbloom.coffee_lab.reread import Rereads, is_patient, patient as may_wait
from custom_components.xbloom.const import SIGNAL_COFFEE_LAB_MANUAL

from .test_coffee_lab_lab import _bag, _lab
from .test_coffee_lab_notion import FakeNotion


def _hass():
    tasks = []

    def create(coro):
        tasks.append(asyncio.ensure_future(coro))
        return tasks[-1]

    return SimpleNamespace(tasks=tasks, async_create_task=create)


# ── What is not in the record ────────────────────────────────────────────────


async def test_setting_the_manual_dose_or_brewer_reads_nothing_again():
    lab = await _lab()
    lab.on_change, lab.on_manual_set = MagicMock(), MagicMock()
    await lab.async_set_manual_dose(18.3)
    await lab.async_set_manual_brewer("V60")
    lab.on_change.assert_not_called()
    assert lab.on_manual_set.call_count == 2
    assert (lab.manual_dose_g, lab.manual_brewer) == (18.3, "V60")


@pytest.mark.parametrize("make", [ManualDoseNumber, ManualBrewerSelect])
async def test_the_manual_entities_follow_what_is_set(make, monkeypatch):
    from custom_components.xbloom.coffee_lab import entities
    connect = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(entities, "async_dispatcher_connect", connect)
    entity = make(await _lab())
    entity.hass, entity.async_on_remove = MagicMock(), MagicMock()
    await entity.async_added_to_hass()
    assert SIGNAL_COFFEE_LAB_MANUAL in [c.args[1] for c in connect.call_args_list]


# ── One read at a time ───────────────────────────────────────────────────────


async def test_changes_during_a_read_make_one_more():
    gate, reads = asyncio.Event(), []

    async def read():
        reads.append(1)
        await gate.wait()

    hass, rereads = _hass(), Rereads(read)
    rereads.request(hass)
    await asyncio.sleep(0)
    for _ in range(60):
        rereads.request(hass)
    gate.set()
    await asyncio.gather(*hass.tasks)
    assert len(hass.tasks) == 1 and len(reads) == 2
    rereads.request(hass)
    await asyncio.gather(*hass.tasks)
    assert len(reads) == 3


async def test_a_read_that_fails_does_not_stop_the_next():
    read = AsyncMock(side_effect=[ValueError("x"), None])
    hass, rereads = _hass(), Rereads(read)
    rereads.request(hass)
    await asyncio.gather(*hass.tasks, return_exceptions=True)
    rereads.request(hass)
    await asyncio.gather(*hass.tasks[1:])
    assert read.await_count == 2


async def test_a_change_during_a_read_that_fails_is_still_read():
    reads = []

    async def read():
        reads.append(1)
        await asyncio.sleep(0.01)
        if len(reads) == 1:
            raise ValueError("x")

    hass, rereads = _hass(), Rereads(read)
    rereads.request(hass)
    await asyncio.sleep(0)
    rereads.request(hass)
    await asyncio.gather(*hass.tasks)
    assert len(reads) == 2


async def test_only_the_rereads_are_patient():
    seen = []

    async def read():
        seen.append(is_patient())
        # What an automation set off by the reading would run in.
        started.append(asyncio.ensure_future(other()))
        asyncio.get_running_loop().call_soon(lambda: started.append(asyncio.ensure_future(other())))

    async def other():
        await asyncio.sleep(0)
        elsewhere.append(is_patient())

    started, elsewhere = [], []
    hass, rereads = _hass(), Rereads(read)
    rereads.request(hass)
    await asyncio.gather(*hass.tasks)
    await asyncio.sleep(0)
    await asyncio.gather(*started)
    assert seen == [True] and elsewhere == [False, False] and not is_patient()


async def test_a_request_right_after_a_stop_is_read():
    reads = []

    async def read():
        reads.append(1)
        await asyncio.sleep(0.01)

    hass, rereads = _hass(), Rereads(read)
    rereads.request(hass)
    await asyncio.sleep(0)
    rereads.stop()
    rereads.request(hass)
    await asyncio.sleep(0)
    rereads.request(hass)
    await asyncio.gather(*hass.tasks, return_exceptions=True)
    assert len(reads) == 3, "the one stopped, and both asked for after it"


async def test_a_brew_counted_from_a_reading_never_waits_with_an_old_amount():
    """The bag is weighed while the count's reads are refused: the count is
    queued instead of taking its dose from the amount before the weighing."""
    lab = await _lab()
    bag = await _bag(lab, status="open")
    waited = []
    real = lab.store.async_get_bean

    async def get_bean(bean_id):
        waited.append(is_patient())
        return await real(bean_id)

    lab.store.async_get_bean = get_bean
    counts = []

    async def read():
        counts.append(asyncio.ensure_future(lab.async_consume(bean_id=bag.id, grams=10, run_id="r")))

    hass, rereads = _hass(), Rereads(read)
    rereads.request(hass)
    await asyncio.gather(*hass.tasks)
    await asyncio.gather(*counts)
    assert waited and not any(waited)


async def test_a_removed_entity_stops_reading():
    hass, rereads = _hass(), Rereads(lambda: asyncio.sleep(60))
    rereads.request(hass)
    await asyncio.sleep(0)
    rereads.stop()
    await asyncio.gather(*hass.tasks, return_exceptions=True)
    assert hass.tasks[0].cancelled()


async def test_an_entity_rereads_through_it():
    lab = await _lab()
    entity = BagsSensor(lab)
    entity.hass, entity.async_write_ha_state = _hass(), MagicMock()

    async def read():
        await asyncio.sleep(0.01)

    entity.async_read = AsyncMock(side_effect=read)
    entity._changed()
    await asyncio.sleep(0)
    for _ in range(60):
        entity._changed()
    await asyncio.gather(*entity.hass.tasks)
    assert entity.async_read.await_count == 2


async def test_stepping_the_grams_left_writes_the_last_amount_only():
    lab = await _lab()
    bag = await _bag(lab, status="open")
    await lab.async_choose_to_finish(bag.id)
    number, written = ChosenBagGramsNumber(lab), []
    keep = lab.store._async_update_bean

    async def slow(bean_id, **changes):
        await asyncio.sleep(0.01)
        written.append(changes["remaining_g"])
        return await keep(bean_id, **changes)

    lab.store._async_update_bean = slow
    await asyncio.gather(*(number.async_set_native_value(v) for v in (19.0, 19.1, 19.2, 24.0)))
    assert written[-1] == 24.0 and len(written) <= 2
    assert (await lab.store.async_get_bean(bag.id)).remaining_g == 24.0


async def test_each_bag_keeps_its_own_newest_amount():
    lab = await _lab()
    first, second = await _bag(lab, status="open"), await _bag(lab, status="open")
    number = ChosenBagGramsNumber(lab)
    keep = lab.store._async_update_bean

    async def slow(bean_id, **changes):
        await asyncio.sleep(0.01)
        return await keep(bean_id, **changes)

    lab.store._async_update_bean = slow
    writes = []
    for bag, amounts in ((first, (18.0, 19.0)), (second, (30.0,)), (first, ())):
        await lab.async_choose_to_finish(bag.id)
        writes += [asyncio.ensure_future(number.async_set_native_value(v)) for v in amounts]
        await asyncio.sleep(0)
    await asyncio.gather(*writes)
    assert (await lab.store.async_get_bean(first.id)).remaining_g == 19.0
    assert (await lab.store.async_get_bean(second.id)).remaining_g == 30.0


# ── Reads shared while under way ─────────────────────────────────────────────


class SlowNotion(FakeNotion):
    async def call(self, method, path, body=None):
        reply = await super().call(method, path, body)
        await asyncio.sleep(0.01)
        return reply


def _store(notion):
    return NotionStore(notion, Databases("b", "r"))


async def test_the_same_read_at_once_is_asked_once_and_not_kept():
    notion = SlowNotion()
    store = _store(notion)
    await asyncio.gather(*(store.async_list_beans() for _ in range(10)),
                         store.async_list_beans(selectable_only=False))
    assert len(notion.calls) == 2, "one for each different question"
    await store.async_list_beans()
    assert len(notion.calls) == 3, "an answer is never kept"


async def test_a_read_after_a_write_is_never_one_from_before_it():
    notion = SlowNotion()
    store = _store(notion)
    before = asyncio.ensure_future(store.async_list_beans())
    await asyncio.sleep(0)
    await store._call("PATCH", "/pages/p", {})
    during = asyncio.ensure_future(store._call("PATCH", "/pages/p", {}))
    await asyncio.sleep(0)
    while_writing = asyncio.ensure_future(store.async_list_beans())
    await during
    count = len(notion.calls)
    await store.async_list_beans()
    assert len(notion.calls) == count + 1
    await asyncio.gather(before, while_writing)


async def test_a_reader_that_may_not_wait_does_not_join_one_that_may():
    notion = SlowNotion()
    store, hass = _store(notion), _hass()
    Rereads(store.async_list_beans).request(hass)
    await asyncio.sleep(0)
    await store.async_list_beans()
    await asyncio.gather(*hass.tasks)
    assert len(notion.calls) == 2


async def test_a_shared_read_waits_as_its_reader_may():
    seen = []

    class Asked(FakeNotion):
        async def call(self, method, path, body=None):
            seen.append(is_patient())
            return {}

    store = _store(Asked())
    with may_wait():
        await store.async_list_beans()
    await store.async_list_beans()
    assert seen == [True, False]


async def test_a_shared_read_that_fails_fails_for_each_and_is_asked_again():
    notion = SlowNotion({("POST", "/databases/b/query"): NotionError(500, "down")})
    store = _store(notion)
    results = await asyncio.gather(*(store.async_list_beans() for _ in range(3)), return_exceptions=True)
    assert len(notion.calls) == 1 and all(isinstance(r, HomeAssistantError) for r in results)
    notion.routes.clear()
    assert await store.async_list_beans() == []


async def test_a_reader_that_gives_up_leaves_the_read_to_the_others():
    store = _store(SlowNotion())
    first, second = (asyncio.ensure_future(store.async_list_beans()) for _ in range(2))
    await asyncio.sleep(0)
    first.cancel()
    assert await second == []


# ── Waiting when Notion asks to ──────────────────────────────────────────────


@pytest.fixture
def client(monkeypatch):
    """A client whose sends are scripted and whose clock moves only when it sleeps."""
    client = NotionClient(None, "t")
    client.now, client.sent, client.answers = 1000.0, [], []
    client.most, client.active = 0, 0
    real_sleep = asyncio.sleep

    async def sleep(seconds):
        until = client.now + seconds
        await real_sleep(0)
        client.now = max(client.now, until)

    async def send(method, path, body):
        client.active += 1
        client.most = max(client.most, client.active)
        client.sent.append((client.now, method, path))
        await real_sleep(0)
        client.active -= 1
        answer = client.answers.pop(0) if client.answers else {"ok": True}
        if isinstance(answer, Exception):
            raise answer
        return answer

    client._send = send
    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    monkeypatch.setattr(module.asyncio, "get_running_loop", lambda: SimpleNamespace(time=lambda: client.now))
    return client


@pytest.fixture
def patient(monkeypatch):
    # For every task of the test, not only one.
    monkeypatch.setattr(module, "is_patient", lambda: True)


READS = [("GET", "/x"), ("POST", "/databases/b/query")]
WRITES = [("POST", "/pages"), ("PATCH", "/pages/p")]


@pytest.mark.parametrize("method, path", READS)
@pytest.mark.parametrize("status", [429, 529])
async def test_a_patient_read_told_to_wait_waits_and_is_sent_again(client, patient, method, path, status):
    client.answers = [NotionError(status, "slow down", retry_after=5)]
    assert await client.call(method, path) == {"ok": True}
    assert len(client.sent) == 2 and client.sent[1][0] - client.sent[0][0] >= 5


@pytest.mark.parametrize("method, path", READS + WRITES)
async def test_counting_a_brew_never_waits(client, method, path):
    client.answers = [NotionError(429, "slow down", retry_after=5)]
    with pytest.raises(NotionError):
        await client.call(method, path)
    assert await client.call(method, path) == {"ok": True}, "sent though the reads are held back"
    assert client.now == 1000.0 and len(client.sent) == 2


@pytest.mark.parametrize("method, path", WRITES)
async def test_a_write_never_waits_even_from_a_patient_task(client, patient, method, path):
    client.answers = [NotionError(429, "slow down", retry_after=5)]
    with pytest.raises(NotionError):
        await client.call(method, path)
    assert len(client.sent) == 1


async def test_a_limit_met_by_a_write_holds_the_reads_back(client, patient):
    client.answers = [NotionError(429, "slow down", retry_after=5)]
    with pytest.raises(NotionError):
        await client.call("PATCH", "/pages/p")
    await client.call("GET", "/x")
    assert client.sent[1][0] >= 1005


async def test_the_others_wait_too(client, patient):
    client.answers = [NotionError(429, "slow down", retry_after=5)]
    await asyncio.gather(*(client.call("GET", f"/{n}") for n in range(12)))
    first = client.sent[0][0]
    assert all(at == first or at >= first + 5 for at, _, _ in client.sent)
    assert client.most <= module.CALLS_AT_ONCE


async def test_a_long_wait_is_refused_at_once_until_it_is_over(client, patient):
    client.answers = [NotionError(429, "slow down", retry_after=60)]
    for _ in range(2):
        with pytest.raises(NotionError) as raised:
            await client.call("GET", "/x")
        assert raised.value.status == 429
    assert len(client.sent) == 1 and client.now == 1000.0
    client.now += 61
    assert await client.call("GET", "/x") == {"ok": True}


async def test_a_limit_that_does_not_lift_is_given_up_on(client, patient):
    client.answers = [NotionError(429, "slow down", retry_after=0) for _ in range(500)]
    with pytest.raises(NotionError):
        await client.call("GET", "/x")
    assert len(client.sent) <= module.WAIT_MAX_S + 1


@pytest.mark.parametrize("error", [NotionError(503, "x"), NotionError(None, "timeout"), NotionError(400, "x"),
                                   NotionError(429, "blocked")])
async def test_anything_else_is_not_sent_again(client, patient, error):
    client.answers = [error]
    with pytest.raises(NotionError):
        await client.call("GET", "/x")
    assert len(client.sent) == 1


@pytest.mark.parametrize("status, header, wait", [
    (429, "5", 5.0), (529, "2", 2.0), (429, None, None), (429, "soon", None), (503, "5", None)])
def test_the_wait_is_read_from_the_answer(status, header, wait):
    assert _retry_after(status, {} if header is None else {"Retry-After": header}) == wait
