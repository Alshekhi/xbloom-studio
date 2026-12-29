"""Reading again after a change, one read at a time.

A change reported while a read is under way does not start another beside it:
one more read follows when it ends, however many changes came in between. A
number stepped many times a second is then read as often as the store can
answer, not once for every step.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any
from weakref import WeakSet

from homeassistant.core import callback

_LOGGER = logging.getLogger(__name__)

# The tasks now reading only what is shown. Held by task and not in a context
# variable: a context is copied into every task and timer started from it, and
# an automation set off by what was read may go on to count a brew.
_patient: WeakSet[asyncio.Task] = WeakSet()


@contextmanager
def patient() -> Iterator[None]:
    """Reads made here, by this task alone, may wait for a store that asks to
    be left alone for a while.

    Never where a brew is counted or a bag changed: what is written there is
    worked out from what was just read, and by the end of a wait that could be
    old. Those fail at once, and a brew is queued.
    """
    task = asyncio.current_task()
    if task is None or task in _patient:
        yield
        return
    _patient.add(task)
    try:
        yield
    finally:
        _patient.discard(task)


def is_patient() -> bool:
    return asyncio.current_task() in _patient


class Rereads:
    def __init__(self, read: Callable[[], Awaitable[None]]) -> None:
        self._read = read
        self._task: asyncio.Task | None = None
        # The run under way, or None.
        self._current: object | None = None
        self._again = False

    @callback
    def request(self, hass: Any) -> None:
        if self._current is not None:
            self._again = True
            return
        self._current = run = object()
        self._task = hass.async_create_task(self._run(run))

    @callback
    def stop(self) -> None:
        self._current = None
        if self._task is not None and not self._task.done():
            self._task.cancel()

    async def _run(self, run: object) -> None:
        try:
            self._again = True
            while self._again:
                self._again = False
                try:
                    with patient():
                        await self._read()
                except Exception:  # noqa: BLE001 — a change that came in meanwhile is still read
                    _LOGGER.exception("Coffee Lab: could not read again")
        finally:
            if self._current is run:
                self._current = None
