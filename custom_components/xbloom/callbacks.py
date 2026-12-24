"""Telling whoever started a brew how it went, by signed webhook.

Off unless targets are configured. A caller names a target when it starts a
brew; letting it pass a URL instead would let anything point this integration
at an address of its choosing with a signed request. The target then receives
that brew's endings — and, if asked, its progress — each carrying the caller's
`context` back unchanged, so the receiver knows where the news belongs.

Automations suit "any brew ends → do X"; a callback belongs to one brew and one
caller. Both are built on the same events, so they cannot disagree.

Signed to the Standard Webhooks spec (standardwebhooks.com), so any receiver
can verify it with an off-the-shelf library: HMAC-SHA256 over
"{id}.{timestamp}.{body}" with the secret's decoded bytes, sent as
"v1,<base64>". A message keeps its id across retries, so a receiver can drop a
duplicate. Payloads are facts; the receiver words them.

A receiver that checks a fixed key instead is given one that does not start
"whsec_": it is sent as "Authorization: Bearer <key>" and nothing is signed.
The key goes with every message, so such a target must use https.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Any

import aiohttp

from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from xbloom import spec

from .ble_entities import WATER_STATUS
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# The brew event entity's reports on the tank: see water.py.
WATER_EVENTS = ("water_low", "water_paused", "water_refilled")

NAME = re.compile(r"^[a-z0-9_]+$")
SECRET_PREFIX = "whsec_"
# A bearer key: no whitespace, and long enough not to be a typo.
KEY = re.compile(r"^\S{16,}$")

# Seconds before each retry. A receiver restarting is the common case; one gone
# for minutes is not coming back for a brew.
RETRY_DELAYS = (2.0, 10.0, 30.0)
# How many completed brews' callers are remembered, for their rating message.
KEEP_COMPLETED = 20
TIMEOUT_S = 10

# The endings, each carrying the brew's run_id. After one, nothing more is sent.
FINAL = {
    "xbloom_brew_completed": "completed",
    "xbloom_brew_failed": "failed",
    "xbloom_brew_stopped": "stopped",
    "xbloom_brew_timeout": "timeout",
}


@dataclass(frozen=True)
class Target:
    name: str
    url: str
    # "whsec_" + base64 of the key bytes, or a bearer key.
    secret: str

    @property
    def signed(self) -> bool:
        return self.secret.startswith(SECRET_PREFIX)


def target_problem(name: str, url: str, secret: str) -> dict[str, str]:
    """What is wrong with a target, as form errors keyed by field."""
    errors: dict[str, str] = {}
    if not NAME.match(name):
        errors["name"] = "callback_name_invalid"
    if not url.startswith(("http://", "https://")):
        errors["url"] = "callback_url_invalid"
    if secret.startswith(SECRET_PREFIX):
        try:
            key = base64.b64decode(secret.removeprefix(SECRET_PREFIX), validate=True)
        except (binascii.Error, ValueError):
            key = b""
        if len(key) < 24:
            errors["secret"] = "callback_secret_invalid"
    elif not KEY.match(secret):
        errors["secret"] = "callback_secret_invalid"
    elif url.startswith("http://"):
        errors["url"] = "callback_url_needs_https"
    return errors


def targets_from(data: dict[str, Any]) -> dict[str, Target]:
    return {name: Target(name, t["url"], t["secret"]) for name, t in data.items()}


def signature(secret: str, msg_id: str, timestamp: int, body: bytes) -> str:
    key = base64.b64decode(secret.removeprefix(SECRET_PREFIX))
    digest = hmac.new(key, f"{msg_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def headers_for(target: Target, msg_id: str, body: bytes, now: int | None = None) -> dict[str, str]:
    # Taken per attempt: receivers reject a signature older than their replay
    # window, and retries can outlast it.
    ts = int(time.time()) if now is None else now
    headers = {
        "content-type": "application/json",
        "webhook-id": msg_id,
        "webhook-timestamp": str(ts),
    }
    if target.signed:
        headers["webhook-signature"] = signature(target.secret, msg_id, ts, body)
    else:
        headers["authorization"] = f"Bearer {target.secret}"
    return headers


@dataclass
class Message:
    target: str
    payload: dict[str, Any]
    id: str = field(default_factory=lambda: f"msg_{uuid.uuid4().hex}")


async def deliver(
    session: aiohttp.ClientSession, target: Target, message: Message,
    delays: tuple[float, ...] = RETRY_DELAYS,
) -> bool:
    """POST one message, retrying what is worth retrying. True when accepted."""
    body = json.dumps(message.payload, ensure_ascii=False).encode()
    kind = message.payload.get("type", "")
    for attempt in range(len(delays) + 1):
        if attempt:
            await asyncio.sleep(delays[attempt - 1])
        try:
            async with session.post(
                target.url, data=body, headers=headers_for(target, message.id, body),
                timeout=aiohttp.ClientTimeout(total=TIMEOUT_S),
                # A signed message goes to the address set up, and nowhere else.
                allow_redirects=False,
            ) as resp:
                if 200 <= resp.status < 300:
                    _LOGGER.debug("%s → %s accepted (%s)", kind, target.name, resp.status)
                    return True
                if resp.status < 500 and resp.status != 429:
                    # Will not change on retry: a wrong secret or route.
                    _LOGGER.error(
                        "Callback %s to %s refused with %s; check its URL and secret",
                        kind, target.name, resp.status,
                    )
                    return False
                _LOGGER.warning("Callback %s to %s answered %s", kind, target.name, resp.status)
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            _LOGGER.warning("Callback %s to %s unreachable: %s", kind, target.name, err)
    _LOGGER.error("Callback %s to %s not delivered after %d attempts", kind, target.name, len(delays) + 1)
    return False


@dataclass
class Pending:
    """One brew's callback: where it goes, and what to send back with it."""

    target: str
    context: Any = None
    progress: bool = False
    recipe: str | None = None
    total_pours: int | None = None
    fault: str | None = None


class Callbacks:
    """The callbacks of one install: armed per brew, sent in order."""

    def __init__(
        self, hass: HomeAssistant, targets: dict[str, Target],
        send: Callable[[Target, Message], Any] | None = None,
    ) -> None:
        self.hass = hass
        self.targets = targets
        self._pending: dict[str, Pending] = {}
        # The brew the machine is on now, which progress and faults belong to.
        self._running: str | None = None
        self._queues: dict[str, asyncio.Queue[Message]] = {name: asyncio.Queue() for name in targets}
        self._send = send
        # The switch reads low and the cup is not known to finish.
        self._water_short = False
        # Who started each brew that completed: the brew's rating, asked
        # later in a message of its own, goes back to the same caller.
        self._completed: dict[str, tuple[str, Any]] = {}

    # -- arming ------------------------------------------------------------

    def arm(self, run_id: str, target: str, context: Any, progress: bool) -> None:
        """Before the brew is dispatched, so no early event is missed."""
        self._pending[run_id] = Pending(target=target, context=context, progress=progress)

    def forget(self, run_id: str) -> None:
        """A run refused before it was dispatched: nothing will ever report it."""
        self._pending.pop(run_id, None)

    # -- what happens ------------------------------------------------------

    def _enqueue(self, run_id: str, pending: Pending, event: str, final: bool, data: dict) -> None:
        # The context goes once, beside data; the recipe once, as `recipe`.
        facts = {
            k: v for k, v in data.items()
            if k not in ("context", "recipe_name") and v is not None
        }
        self._put(Message(pending.target, {
            # type / timestamp / data is the envelope Standard Webhooks recommends.
            "type": f"xbloom.brew.{event}",
            "timestamp": dt_util.utcnow().isoformat(),
            "data": {"event": event, "final": final, "run_id": run_id,
                     "recipe": pending.recipe, **facts},
            "context": pending.context,
        }))

    @callback
    def on_event(self, event: Event) -> None:
        run_id = event.data.get("run_id")
        pending = self._pending.get(run_id)
        if pending is None:
            return
        if event.event_type == "xbloom_brew_started":
            pending.recipe = event.data.get("recipe_name")
            pending.total_pours = event.data.get("total_pours")
            self._running = run_id
            return
        pending.recipe = pending.recipe or event.data.get("recipe_name")
        if FINAL[event.event_type] == "completed":
            self._completed[run_id] = (pending.target, pending.context)
            while len(self._completed) > KEEP_COMPLETED:
                del self._completed[next(iter(self._completed))]
        self._enqueue(run_id, pending, FINAL[event.event_type], True, dict(event.data))
        del self._pending[run_id]
        if self._running == run_id:
            self._running = None

    def caller_of(self, run_id: str | None) -> tuple[str, Any] | None:
        """The target and context a completed brew was started with, if any."""
        return self._completed.get(run_id) if run_id else None

    def send_rating_due(self, target: str, context: Any, questions: list[dict[str, Any]]) -> None:
        """Ask the caller how the coffee was: once it can have been tasted.

        A message of its own, after the brew's ending, so the coffee is not
        asked about in the call that says it is ready. One message for a
        sitting: `brews` holds each question, one per recipe, bag and version,
        with how many cups it covers. Facts only, as every callback; the
        receiver asks the person and keeps each answer with the coffee_lab
        tool's rate_brew, by its brew_id.
        """
        from .coffee_lab.lab import question_brews

        brews = question_brews(questions)
        first = brews[0]
        self._put(Message(target, {
            "type": "xbloom.rating.due",
            "timestamp": dt_util.utcnow().isoformat(),
            "data": {
                "event": "rating_due", "final": False, "run_id": questions[-1].get("run_id"),
                # The first brew's facts at the top level, as before there
                # could be several; `brews` holds them all.
                "brew_id": first["brew_id"], "recipe": first["recipe"],
                "bag": first["bag"], "changes": first["changes"], "brews": brews,
            },
            "context": context,
        }))

    def _current(self) -> tuple[str, Pending] | None:
        if self._running is None or self._running not in self._pending:
            return None
        return self._running, self._pending[self._running]

    @callback
    def on_brew_status(self, before: str | None, after: str | None) -> None:
        if (current := self._current()) and after == "grinding" and before != after:
            run_id, pending = current
            if pending.progress:
                self._enqueue(run_id, pending, "grinding", False, {})

    @callback
    def on_brew_event(self, attributes: dict[str, Any]) -> None:
        current = self._current()
        if current is None:
            return
        run_id, pending = current
        event_type = attributes.get("event_type")
        if event_type in WATER_EVENTS:
            # Low water the cup will finish on needs nobody; a shortfall or a
            # wait for water needs someone at the tank, progress or not.
            if event_type == "water_low" and attributes.get("enough_to_finish"):
                return
            facts = {k: v for k, v in attributes.items() if k.startswith("water_")}
            self._enqueue(run_id, pending, "water", False,
                          {"water_event": event_type, **facts})
            return
        if event_type != "pour_started":
            return
        index = attributes.get("pour_index")
        if pending.progress and isinstance(index, int):
            self._enqueue(run_id, pending, "pour", False,
                          {"pour": index + 1, "pours": pending.total_pours})

    @callback
    def on_brew_paused(self, before: str | None, after: str | None, reason: str | None) -> None:
        current = self._current()
        if current is None or before not in ("on", "off") or after not in ("on", "off"):
            return
        run_id, pending = current
        if not pending.progress or before == after:
            return
        if after == "off":
            self._enqueue(run_id, pending, "resumed", False, {})
        elif reason != "water" and not self._water_short:
            # A pause for water is the `water` message, with the amounts.
            self._enqueue(run_id, pending, "paused", False, {})

    @callback
    def on_machine_status(
        self, before: str | None, after: str | None, will_finish: bool = False,
    ) -> None:
        # Low water the cup is not known to finish on: a pause now is for water.
        self._water_short = after == WATER_STATUS and not will_finish
        current = self._current()
        if current is None or after in (None, "unknown", "unavailable") or before == after:
            return
        run_id, pending = current
        if after == spec.MACHINE_OK:
            if pending.fault is not None:
                self._enqueue(run_id, pending, "fault_cleared", False, {"status": pending.fault})
                pending.fault = None
            return
        if after == WATER_STATUS:
            # A brew Home Assistant started reports its tank as water events,
            # with the amounts; the status changes before those are known.
            return
        pending.fault = after
        # The machine waits on a person over a fault, so it is sent whether or
        # not progress was asked for.
        self._enqueue(run_id, pending, "fault", False, {"status": after})

    # -- sending -----------------------------------------------------------

    async def async_run(self) -> None:
        """One worker a target: a fault never overtakes the ending that follows
        it, and a target that is down holds up no other."""
        await asyncio.gather(*(self._async_deliver_to(t) for t in self.targets.values()))

    async def _async_deliver_to(self, target: Target) -> None:
        session = async_get_clientsession(self.hass)
        while True:
            message = await self._queues[target.name].get()
            try:
                await (self._send or partial(deliver, session))(target, message)
            except Exception:  # noqa: BLE001 — one message must not end the rest
                _LOGGER.exception("Callback %s to %s not sent",
                                  message.payload.get("type"), target.name)

    def _put(self, message: Message) -> None:
        if message.target not in self._queues:
            _LOGGER.error("No callback target called %s", message.target)
            return
        self._queues[message.target].put_nowait(message)

    def async_listen(self) -> Callable[[], None]:
        """Listen to the brew's events and entities; returns the call that stops it."""
        hass = self.hass
        unsubs = [hass.bus.async_listen(name, self.on_event)
                  for name in ("xbloom_brew_started", *FINAL)]
        registry = er.async_get(hass)
        watched = {
            registry.async_get_entity_id(platform, DOMAIN, unique_id): handler
            for platform, unique_id, handler in (
                ("sensor", "xbloom_brew_status", "status"),
                ("sensor", "xbloom_machine_status", "machine"),
                ("event", "xbloom_brew_event", "event"),
                ("binary_sensor", "xbloom_brew_paused", "paused"),
            )
        }
        watched.pop(None, None)

        @callback
        def _changed(event: Event[EventStateChangedData]) -> None:
            old, new = event.data["old_state"], event.data["new_state"]
            if new is None:
                return
            kind = watched[event.data["entity_id"]]
            before = old.state if old is not None else None
            if kind == "status":
                self.on_brew_status(before, new.state)
            elif kind == "machine":
                self.on_machine_status(
                    before, new.state, new.attributes.get("water_enough_to_finish") is True)
            elif kind == "paused":
                self.on_brew_paused(before, new.state, new.attributes.get("reason"))
            elif before not in (None, "unknown", "unavailable"):
                # An event entity's state is when it fired; one restored from
                # unavailable is not a firing.
                self.on_brew_event(dict(new.attributes))

        if watched:
            unsubs.append(async_track_state_change_event(hass, list(watched), _changed))

        def stop() -> None:
            for unsub in unsubs:
                unsub()

        return stop
