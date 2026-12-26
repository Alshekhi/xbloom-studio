"""Brew callbacks: signed to the spec, one per brew, facts only."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.xbloom.callbacks import (
    Callbacks, Message, Target, deliver, headers_for, signature, target_problem,
)

SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"


def test_the_signature_matches_the_standard_webhooks_example():
    # The spec's own example, so any receiver's library verifies ours.
    assert signature(
        SECRET, "msg_p5jXN8AQM9LWM0D4loKWxJek", 1614265330, b'{"test": 2432232314}'
    ) == "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="


def test_headers_carry_id_timestamp_and_signature():
    target = Target("receiver", "https://example.invalid/hook", SECRET)
    headers = headers_for(target, "msg_1", b"{}", now=100)
    assert headers["webhook-id"] == "msg_1" and headers["webhook-timestamp"] == "100"
    assert headers["webhook-signature"] == signature(SECRET, "msg_1", 100, b"{}")


KEY = "key_0123456789abcdef"


def test_a_key_is_sent_as_a_bearer_token_and_nothing_is_signed():
    target = Target("receiver", "https://example.invalid/hook", KEY)
    headers = headers_for(target, "msg_1", b"{}", now=100)
    assert headers["authorization"] == f"Bearer {KEY}"
    assert headers["webhook-id"] == "msg_1" and headers["webhook-timestamp"] == "100"
    assert "webhook-signature" not in headers


def test_a_signed_message_carries_no_key():
    headers = headers_for(Target("receiver", "https://example.invalid/hook", SECRET), "msg_1", b"{}", now=100)
    assert "authorization" not in headers


@pytest.mark.parametrize("name, url, secret, bad", [
    ("receiver", "https://x.invalid", SECRET, set()),
    ("receiver", "http://x.invalid", SECRET, set()),
    ("Receiver!", "https://x.invalid", SECRET, {"name"}),
    ("receiver", "ftp://x.invalid", SECRET, {"url"}),
    ("receiver", "https://x.invalid", "whsec_c2hvcnQ=", {"secret"}),
    ("receiver", "https://x.invalid", "not-a-secret", {"secret"}),
    ("receiver", "https://x.invalid", KEY, set()),
    # A key travels with every message, so never in the clear.
    ("receiver", "http://x.invalid", KEY, {"url"}),
    ("receiver", "https://x.invalid", "key 0123456789abcdef", {"secret"}),
])
def test_a_target_is_checked_before_it_is_saved(name, url, secret, bad):
    assert set(target_problem(name, url, secret)) == bad


def _callbacks():
    return Callbacks(MagicMock(), {"receiver": Target("receiver", "https://x.invalid", SECRET)})


def _event(name, **data):
    return SimpleNamespace(event_type=name, data=data)


def _sent(callbacks):
    out = []
    for queue in callbacks._queues.values():
        while not queue.empty():
            out.append(queue.get_nowait())
    return out


def test_a_brew_refused_before_it_ran_still_reaches_its_caller():
    cb = _callbacks()
    cb.arm("r1", "receiver", {"device": "phone"}, progress=False)
    cb.on_event(_event("xbloom_brew_failed", run_id="r1", reason="no_water", recipe_name="K"))
    [message] = _sent(cb)
    assert message.target == "receiver"
    assert message.payload["type"] == "xbloom.brew.failed"
    assert message.payload["context"] == {"device": "phone"}
    data = message.payload["data"]
    assert (data["event"], data["final"], data["reason"], data["recipe"]) == ("failed", True, "no_water", "K")
    assert "message" not in data, "facts only; the receiver words them"


def test_another_brew_s_events_are_not_sent():
    cb = _callbacks()
    cb.arm("mine", "receiver", None, progress=True)
    cb.on_event(_event("xbloom_brew_completed", run_id="someone-else", outcome="confirmed"))
    assert _sent(cb) == []


def test_progress_only_when_asked_but_faults_always():
    for progress in (False, True):
        cb = _callbacks()
        cb.arm("r1", "receiver", None, progress=progress)
        cb.on_event(_event("xbloom_brew_started", run_id="r1", recipe_name="K", total_pours=3))
        cb.on_brew_status("idle", "grinding")
        cb.on_brew_event({"event_type": "pour_started", "pour_index": 0})
        cb.on_machine_status("ok", "no_beans")
        cb.on_machine_status("no_beans", "ok")
        events = [m.payload["data"]["event"] for m in _sent(cb)]
        expected = ["fault", "fault_cleared"]
        assert events == (["grinding", "pour", *expected] if progress else expected)


def test_one_ending_and_then_silence():
    cb = _callbacks()
    cb.arm("r1", "receiver", None, progress=True)
    cb.on_event(_event("xbloom_brew_started", run_id="r1", recipe_name="K"))
    cb.on_event(_event("xbloom_brew_stopped", run_id="r1", by="machine", context="x"))
    cb.on_event(_event("xbloom_brew_completed", run_id="r1", outcome="presumed"))
    cb.on_machine_status("ok", "no_water")
    [message] = _sent(cb)
    data = message.payload["data"]
    assert (data["event"], data["by"]) == ("stopped", "machine")
    assert "context" not in data, "the caller's context goes once, beside data"


def test_a_pour_is_numbered_from_one_of_the_total():
    cb = _callbacks()
    cb.arm("r1", "receiver", None, progress=True)
    cb.on_event(_event("xbloom_brew_started", run_id="r1", recipe_name="K", total_pours=3))
    cb.on_brew_event({"event_type": "pour_started", "pour_index": 1})
    [message] = _sent(cb)
    assert (message.payload["data"]["pour"], message.payload["data"]["pours"]) == (2, 3)


def test_a_pause_and_its_resume_go_to_a_caller_that_asked_for_progress():
    for progress in (False, True):
        cb = _callbacks()
        cb.arm("r1", "receiver", None, progress=progress)
        cb.on_event(_event("xbloom_brew_started", run_id="r1", recipe_name="K"))
        cb.on_brew_paused("off", "on", None)
        cb.on_brew_paused("on", "off", None)
        events = [m.payload["data"]["event"] for m in _sent(cb)]
        assert events == (["paused", "resumed"] if progress else [])


def test_a_pause_for_water_is_left_to_the_water_message_but_its_resume_is_sent():
    cb = _callbacks()
    cb.arm("r1", "receiver", None, progress=True)
    cb.on_event(_event("xbloom_brew_started", run_id="r1", recipe_name="K"))
    cb.on_brew_paused("off", "on", "water")
    cb.on_brew_paused("on", "off", None)
    assert [m.payload["data"]["event"] for m in _sent(cb)] == ["resumed"]


def test_a_pause_that_comes_before_its_water_reason_is_still_a_water_pause():
    # The pause is reported a moment before the reason: with the switch low
    # and the cup not known to finish, it is the water pause.
    cb = _callbacks()
    cb.arm("r1", "receiver", None, progress=True)
    cb.on_event(_event("xbloom_brew_started", run_id="r1", recipe_name="K"))
    cb.on_machine_status("ok", "no_water")
    cb.on_brew_paused("off", "on", None)
    assert _sent(cb) == []


def test_a_pause_by_hand_with_low_water_the_cup_will_finish_on_is_sent():
    cb = _callbacks()
    cb.arm("r1", "receiver", None, progress=True)
    cb.on_event(_event("xbloom_brew_started", run_id="r1", recipe_name="K"))
    cb.on_machine_status("ok", "no_water", will_finish=True)
    cb.on_brew_paused("off", "on", None)
    assert [m.payload["data"]["event"] for m in _sent(cb)] == ["paused"]


def test_a_restored_pause_state_is_not_a_pause():
    cb = _callbacks()
    cb.arm("r1", "receiver", None, progress=True)
    cb.on_event(_event("xbloom_brew_started", run_id="r1", recipe_name="K"))
    cb.on_brew_paused("unavailable", "on", None)
    cb.on_brew_paused(None, "off", None)
    assert _sent(cb) == []


async def test_the_service_refuses_an_unknown_target_before_anything_fires():
    from homeassistant.exceptions import HomeAssistantError

    from .test_brew_completion_contract import _Entry, _make_hass, _setup_and_get_handlers

    hass, entry = _make_hass(), _Entry()
    handlers = await _setup_and_get_handlers(hass, entry)
    with pytest.raises(HomeAssistantError) as caught:
        await handlers["start_brew"](MagicMock(data={"notify_target": "nobody"}))
    assert caught.value.translation_key == "callback_targets_none"
    assert not [c for c in hass.bus.async_fire.call_args_list if c.args and "brew" in c.args[0]]



def test_a_completed_brew_s_caller_is_remembered_for_its_rating():
    cb = _callbacks()
    cb.arm("r1", "receiver", {"member": "m"}, progress=False)
    cb.arm("r2", "receiver", None, progress=False)
    cb.on_event(_event("xbloom_brew_completed", run_id="r1", outcome="confirmed"))
    cb.on_event(_event("xbloom_brew_failed", run_id="r2", reason="no_water"))
    assert cb.caller_of("r1") == ("receiver", {"member": "m"})
    assert cb.caller_of("r2") is None, "only a brew that made coffee is asked about"


# The tank during a brew: low water that will still finish the cup is not a
# fault; a shortfall and a pause for water are, and reach every receiver.
def _armed(progress=False):
    cb = _callbacks()
    cb.arm("r1", "receiver", None, progress=progress)
    cb.on_event(_event("xbloom_brew_started", run_id="r1", recipe_name="K", total_pours=4))
    return cb


def test_low_water_during_a_brew_is_left_to_the_water_events():
    """The status can change before the brew has worked out the amounts."""
    cb = _armed()
    cb.on_machine_status("ok", "no_water")
    cb.on_machine_status("no_water", "ok")
    assert _sent(cb) == []


def test_water_short_and_paused_reach_every_callback():
    cb = _armed(progress=False)
    cb.on_brew_event({"event_type": "water_low", "enough_to_finish": True,
                      "water_left_ml": 270, "water_needed_ml": 200, "water_short_ml": 0})
    cb.on_brew_event({"event_type": "water_low", "enough_to_finish": False,
                      "water_left_ml": 270, "water_needed_ml": 388, "water_short_ml": 118})
    cb.on_brew_event({"event_type": "water_paused", "water_needed_ml": 105})
    cb.on_brew_event({"event_type": "water_refilled"})
    sent = [m.payload["data"] for m in _sent(cb)]
    assert [(d["event"], d["water_event"]) for d in sent] == [
        ("water", "water_low"), ("water", "water_paused"), ("water", "water_refilled")]
    assert sent[0]["water_short_ml"] == 118
    assert sent[1]["water_needed_ml"] == 105


async def _run(callbacks):
    worker = asyncio.ensure_future(callbacks.async_run())
    for _ in range(10):
        await asyncio.sleep(0)
    worker.cancel()


def _two(send):
    return Callbacks(MagicMock(), {n: Target(n, "https://x.invalid", SECRET) for n in ("one", "two")}, send)


async def test_a_message_that_cannot_be_sent_does_not_end_the_rest():
    sent = []

    async def send(target, message):
        if message.payload["data"]["run_id"] == "r1":
            raise TypeError("Object of type date is not JSON serializable")
        sent.append(message.payload["data"]["run_id"])

    callbacks = _two(send)
    for run in ("r1", "r2"):
        callbacks.arm(run, "one", None, progress=False)
        callbacks.on_event(_event("xbloom_brew_failed", run_id=run, reason="no_water"))
    await _run(callbacks)
    assert sent == ["r2"]


async def test_a_target_that_is_down_holds_up_no_other():
    sent = []

    async def send(target, message):
        if target.name == "one":
            await asyncio.Event().wait()
        sent.append(target.name)

    callbacks = _two(send)
    for run, name in (("r1", "one"), ("r2", "two")):
        callbacks.arm(run, name, None, progress=False)
        callbacks.on_event(_event("xbloom_brew_failed", run_id=run, reason="no_water"))
    await _run(callbacks)
    assert sent == ["two"]


async def test_a_redirect_is_refused_not_followed():
    asked = []

    class Session:
        def post(self, url, **options):
            asked.append(options["allow_redirects"])
            answer = MagicMock()
            answer.__aenter__ = AsyncMock(return_value=SimpleNamespace(status=307))
            answer.__aexit__ = AsyncMock(return_value=False)
            return answer

    message = Message("one", {"type": "xbloom.brew.failed"})
    assert await deliver(Session(), Target("one", "https://x.invalid", SECRET), message) is False
    assert asked == [False]
