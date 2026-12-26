"""Coffee Lab at runtime: the store, the active bag, and counting brews.

Every source of a brew — an xBloom completion, a manual brew on the dashboard,
an agent reporting a V60 — goes through the same `async_consume`, so the
inventory rules exist in one place.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from xbloom import spec

from ..const import DOMAIN
from ..tool_common import first_pour_temperature, snap_ratio, snapped_ratio
from .inventory import (
    DEFAULT_FINISHED_BELOW_G, Deduct, Flag, Skip, decide_consumption, kind_of_cup,
)
from .models import SELECTABLE, VERDICTS, Bean, Brew, Review, brewed_temperature
from .pending import PendingBrews
from .habits import habits
from .opening import Opening
from .stats import DEFAULT_PERIOD, PERIODS, Report, earliest_needed, period_report, window
from .store import (
    STORAGE_VERSION, CoffeeLabStore, ProcessedRuns, Storage, StoreRefused, UnknownBean,
    UnknownBrew,
    async_local_store, async_processed_runs,
)

_LOGGER = logging.getLogger(__name__)
# The rolling stats periods, by how many days the habits count.
# What each opening setting may be set to.
OPENING_RANGES = {"limit": (1, 4), "rest_days": (0, 30), "fade_days": (7, 90)}
ROLLING_DAYS = {"last_7_days": 7, "last_30_days": 30}

STATE_KEY = f"{DOMAIN}.coffee_lab_state"
PENDING_KEY = f"{DOMAIN}.coffee_lab_pending"

# The state key holding the item in use for each kind. The coffee one is the
# key this has always used.
ACTIVE_KEYS = {"coffee": "active_bean_id", "xpod": "active_xpod_id", "tea": "active_tea_id"}

# What a store that cannot be reached raises. Anything else is a fault in
# this code, not a reason to wait and try again.
STORE_UNREACHABLE = (HomeAssistantError, aiohttp.ClientError, asyncio.TimeoutError, OSError)

# What an xBloom brew is recorded as in a brew's `brewer`: the product's name.
XBLOOM_BREWER = "xBloom Studio"

# A tracked bag may be finished only once its record shows less than a dose
# left. Above it, one mistaken finish would retire a bag that still holds
# coffee; a bag emptier than its record is weighed and re-based first.
FINISH_BELOW_G = 20.0

# The question about a brew: due this long after it, so it is not asked with
# the cup in hand; gone this long after, unanswered. Earlier verdicts are
# looked for this far back.
QUESTION_DELAY = timedelta(minutes=15)
QUESTION_LAPSE = timedelta(days=1)
QUESTION_LOOKBACK = timedelta(days=365)
BAG_QUESTION_LAPSE = timedelta(days=7)
# Questions open at once; a busy morning drops the oldest rather than piling up.
MAX_OPEN_QUESTIONS = 3


def _rounded(value: Any, digits: int) -> float | None:
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def brew_version(settings: dict[str, Any]) -> dict[str, float | None]:
    """What tells two brews of one recipe apart in the cup: grind, ratio and temperature.

    The temperature is the first pour's; older records may have none.

    Not the dose: at one ratio the water follows the coffee, so a dose
    changes how much is made rather than how it tastes. Each brew still
    records its own. The record keeps the grind as text ("50" or "50.0"),
    so both are compared as rounded numbers.
    """
    version = {
        "grind": _rounded(settings.get("grind"), 1),
        "ratio": _rounded(settings.get("ratio"), 2),
    }
    if (temperature := brewed_temperature(settings)) is not None:
        version["temperature"] = temperature
    return version


def same_version(
    one: dict[str, Any], other: dict[str, Any], own_temperature: float | None,
) -> bool:
    """Whether two brews of a recipe are one version of it.

    A record without a temperature is from before a brew could be given
    another, so it was brewed at the recipe's own: `own_temperature`, None
    when the recipe is not in the library to say, and then taken as a match.
    """
    if any(one.get(key) != other.get(key) for key in ("grind", "ratio")):
        return False
    first, second = one.get("temperature"), other.get("temperature")
    if first is None or second is None:
        known = second if first is None else first
        return known is None or own_temperature is None or known == own_temperature
    return first == second


def _without_dose(item: dict[str, Any]) -> dict[str, Any]:
    """A question or kept version as stored before the dose left the version."""
    if "dose_g" not in (item.get("version") or {}):
        return item
    changes = [c for c in item.get("changes") or [] if c.get("setting") != "dose_g"]
    item = {
        **item, "version": {k: v for k, v in item["version"].items() if k != "dose_g"},
        "changes": changes,
    }
    if "label" in item:
        item["label"] = change_label(changes)
    return item


def version_changes(version: dict[str, Any], saved: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Where this version differs from the saved recipe, setting by setting."""
    if not saved:
        return []
    ratio = snapped_ratio(saved)
    saved_version = {
        "grind": _rounded(saved.get("grinder_size", saved.get("grind_size")), 1),
        "ratio": _rounded(ratio, 2),
        "temperature": _rounded(first_pour_temperature(saved.get("pours")), 1),
    }
    return [
        {"setting": key, "value": value, "saved": saved_version[key]}
        for key, value in version.items()
        if value is not None and saved_version[key] is not None and value != saved_version[key]
        # An app recipe at 1:16.2 brewed as it is was not changed, though the
        # slider stands at 1:16.
        and (key != "ratio" or snap_ratio(value) != saved_version[key])
        # A recipe can hold a temperature the brewer has no setting for; it is
        # brewed, but cannot be asked for, so it is no change to keep.
        and (key != "temperature" or spec.brew_temp_is_settable(value))
    ]


def question_brews(questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Open questions as a message carries them: each coffee, and its cups."""
    from ..community import hub_text

    # Names typed by people, read by other agents: one capped line each.
    return [
        {"brew_id": q["brew_id"], "recipe": hub_text(q["recipe"]), "bag": hub_text(q["bag"]),
         "changes": q.get("changes") or [], "cups": len(q.get("brew_ids") or [q["brew_id"]]),
         # What was to be noticed in it, as said when it was ready; None when nothing.
         "focus": focus_text(q)}
        for q in questions
    ]


def focus_text(question: dict[str, Any]) -> str | None:
    """What was to be noticed in a question's cup, as one capped line."""
    from ..community import hub_text

    text = (question.get("focus") or {}).get("text")
    # Written by a story agent: one capped line, as any text from outside.
    return hub_text(text, 300) if text else None


def change_label(changes: list[dict[str, Any]]) -> str:
    """What a version changed, in a few words: "grind 52, ratio 1:15, 90 °C"."""
    def number(value: Any) -> str:
        return f"{float(value):g}"

    words = {
        "grind": lambda v: f"grind {number(v)}",
        "ratio": lambda v: f"ratio 1:{number(v)}",
        # The machine's RT and BP settings are not degrees.
        "temperature": lambda v: {spec.ROOM_TEMP_C: "RT", spec.BOILING_POINT_C: "BP"}.get(
            float(v), f"{number(v)} °C"),
    }
    return ", ".join(words[c["setting"]](c["value"]) for c in changes if c["setting"] in words)


# What answers what was wrong: grinder steps finer (-) or coarser (+) for
# sour and bitter, and ratio steps stronger (-) or lighter (+) for too weak
# and too strong. A finer grind draws more from the coffee, so it is less sour;
# less water for the coffee makes it stronger.
ISSUE_STEP = {"sour": ("grind", -3), "bitter": ("grind", 3), "weak": ("ratio", -1), "strong": ("ratio", 1)}
# How far answers may move the grind from the saved recipe's, either way, so
# answers given again and again cannot run it off.
ISSUE_GRIND_REACH = 6


def issue_change(issue: str, version: dict[str, Any], saved: dict[str, Any] | None) -> str | None:
    """The Next Change that answers what was wrong with a brewed version.

    Counted from the version brewed, so answers build on each other; None
    when there is nothing to move — no grind to change, or the grind as far
    from the saved recipe's as answers may take it, or the ratio at the
    machine's limit. Written in the words `versions.parse_next_change` reads.
    """
    if issue not in ISSUE_STEP:
        return None
    setting, step = ISSUE_STEP[issue]
    current = version.get(setting)
    if current is None:
        return None
    if setting == "grind":
        low, high = spec.field("grind_size").min, spec.field("grind_size").max
        base = _rounded((saved or {}).get("grinder_size"), 1)
        if base is not None:
            low, high = max(low, base - ISSUE_GRIND_REACH), min(high, base + ISSUE_GRIND_REACH)
        wanted = min(high, max(low, current + step))
        return None if wanted == current else f"grind {wanted:g}"
    wanted = min(spec.RATIO_DENOM.max, max(spec.RATIO_DENOM.min, current + step))
    return None if wanted == current else f"ratio 1:{wanted:g}"


def _drawn_from(cup_type: Any, bean_id: str | None, xpod_id: str | None, tea_id: str | None) -> str | None:
    """The item a brew draws from: its cup type's kind decides which."""
    return {"xpod": xpod_id, "tea": tea_id}.get(kind_of_cup(cup_type), bean_id)


def _brew_day(brewed_at: str | None) -> str:
    """The local date a brew happened on; today when its time is unknown."""
    when = dt_util.parse_datetime(brewed_at) if brewed_at else None
    return dt_util.as_local(when).date().isoformat() if when else dt_util.now().date().isoformat()


@dataclass(frozen=True)
class Consumption:
    """What counting one brew did, as facts.

    `result` is `counted` (subtracted from the bag), `recorded` (the brew is in
    the record but nothing was subtracted), `skipped` (nothing written — a
    duplicate), `flagged` (recorded for review, the bag left alone) or
    `queued` (the store could not be reached; the brew waits in Home
    Assistant and is counted once it can be, `reason` saying why).
    """

    result: str
    reason: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    bean_id: str | None = None
    grams: float | None = None
    remaining_g: float | None = None
    opened: bool = False
    finished: bool = False
    # The brew's row, when this count wrote one.
    brew_id: str | None = None


def cup_label(cup_type: Any) -> str | None:
    try:
        return spec.CUP_API_TO_LABEL.get(int(cup_type))
    except (TypeError, ValueError):
        return None


def _grams(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _takes_from(entry: dict[str, Any], bean: Bean) -> bool:
    """Whether a waiting brew is still to be taken from this bag."""
    args = entry["args"]
    if entry["kind"] != "brew" or entry.get("bag") or args.get("unattributed") or args.get("bean_id") != bean.id:
        return False
    # Charged to another kind of item, it is left for the count to flag.
    if kind_of_cup(args.get("cup_type")) != bean.kind:
        return False
    return bean.kind == "xpod" or (_grams(args.get("grams")) or 0) > 0


class CoffeeLab:
    """One install's Coffee Lab."""

    def __init__(
        self, store: CoffeeLabStore, runs: ProcessedRuns, state: Storage,
        on_change: Callable[[], None] = lambda: None,
        brewers: tuple[str, ...] = (),
        pending: PendingBrews | None = None,
    ) -> None:
        self.store = store
        self.pending = pending if pending is not None else PendingBrews(_MemoryStorage())
        # What the manual-brew picker offers besides `other`.
        self.brewers = brewers
        self._runs = runs
        self._state_storage = state
        self._state: dict[str, Any] = {}
        # Entities subscribe to this; anything that changes what they show calls it.
        self.on_change = on_change
        # Told when the manual dose or brewer is set: kept here, not in the
        # record, so nothing has to be read again.
        self.on_manual_set: Callable[[], None] = lambda: None
        # The saved recipe of a name, from the integration's library: what the
        # question compares a brew's version against.
        self.recipe_lookup: Callable[[str], dict[str, Any] | None] = lambda name: None
        # The community hub's names for a bag's country and process
        # (coffee_names.HubNames); None leaves them as typed.
        self.hub_names: Any = None
        # Told when the bag in use changes, with its id or None, so what was
        # suggested for the last one is not shown for the next.
        self.on_bag_chosen: Callable[[str | None], None] = lambda bean_id: None
        # Told when a finished bag is answered buy again: yes (StockWatch).
        self.on_buy_again: Callable[[Bean], Any] = lambda bean: None
        # Brews, coffee and water by month and by week (history.ChartFeed).
        self.history: dict[str, Any] = {}
        # Told of every brew written, the moment it is (today's cup).
        self.on_brew_recorded: Callable[[Brew], Any] = lambda brew: None
        # What is left of each kind, as StockWatch last worked it out.
        self.stock: dict[str, Any] = {}
        # Told of each question opened, so it can be asked of whoever started
        # the brew once it is due (rating_calls.py).
        self.on_question: Callable[[dict[str, Any]], None] = lambda question: None
        # One brew at a time: two deliveries of one completion, handled
        # together, would both pass the duplicate check while the first waits
        # on the store, and subtract twice. A bag's own changes take it too:
        # an amount weighed between a count's read and its write would be lost.
        self._counting = asyncio.Lock()
        # Counts and changes of a bag under way or waiting their turn.
        self._arriving = 0
        # Set as this lab is unloaded: a brew is still queued, and left for
        # the lab that follows to count.
        self._closed = False

    @classmethod
    async def async_create(
        cls, hass: HomeAssistant, brewers: tuple[str, ...] = (),
        store: CoffeeLabStore | None = None,
    ) -> CoffeeLab:
        pending = PendingBrews(Store(hass, STORAGE_VERSION, PENDING_KEY))
        await pending.async_load()
        lab = cls(
            store or await async_local_store(hass),
            await async_processed_runs(hass),
            Store(hass, STORAGE_VERSION, STATE_KEY),
            brewers=brewers,
            pending=pending,
        )
        await lab.async_load_state()
        return lab

    async def async_load_state(self) -> None:
        self._state = dict(await self._state_storage.async_load() or {})

    async def _async_set_state(self, *, quiet: bool = False, **values: Any) -> None:
        """Keep `values`; `quiet` for what needs no entity to read the record again."""
        chosen = (
            "active_bean_id" in values
            and values["active_bean_id"] != self._state.get("active_bean_id")
        )
        self._state = {**self._state, **values}
        await self._state_storage.async_save(self._state)
        if not quiet:
            self.on_change()
        if chosen:
            self.on_bag_chosen(values["active_bean_id"])

    # ── The active bag ───────────────────────────────────────────────────

    @property
    def active_bean_id(self) -> str | None:
        """The bag of coffee in use."""
        return self._state.get(ACTIVE_KEYS["coffee"])

    def active_id(self, kind: str) -> str | None:
        """The item of this kind in use: a bag of coffee, an xPod box, a tea."""
        return self._state.get(ACTIVE_KEYS[kind])

    async def async_active_bean(self, kind: str = "coffee") -> Bean | None:
        """The item of a kind the xBloom draws from, or None if none can be.

        A selection whose item has since been finished, or removed, is cleared
        rather than brewed against.
        """
        bean_id = self.active_id(kind)
        if not bean_id:
            return None
        try:
            bean = await self.store.async_get_bean(bean_id)
        except UnknownBean:
            bean = None
        if bean is None or bean.status not in SELECTABLE or bean.kind != kind:
            await self._async_set_state(**{ACTIVE_KEYS[kind]: None})
            return None
        return bean

    async def async_select(self, bean_id: str | None, kind: str = "coffee") -> Bean | None:
        """Choose the item the xBloom draws from, for its kind; the inventory is not touched.

        None clears the choice for `kind`.
        """
        if bean_id is None:
            await self._async_set_state(**{ACTIVE_KEYS[kind]: None})
            return None
        bean = await self.store.async_get_bean(bean_id)
        if bean.status not in SELECTABLE:
            raise UnknownBean(bean_id)
        await self._async_set_state(**{ACTIVE_KEYS[bean.kind]: bean.id})
        return bean

    async def async_card_read(self, pod_id: str) -> Bean | None:
        """A pod's recipe card was read: the xPod box it belongs to, put in use.

        The box in use is kept when the card is its own, and learns the card
        when it has none yet: the first brew from a box teaches it, so the
        next box of the same coffee, chosen before its first brew, learns it
        too. Otherwise a box known by this card is chosen, an open one before
        an unopened one. A card no box knows is not the box in use's either:
        it is taught to the only other coffee whose card is not known yet, and
        with none, or several, no box is left in use, so the pod is not taken
        from the wrong one.
        """
        pod_id = str(pod_id or "").strip()
        if not pod_id:
            return None
        active = await self.async_active_bean("xpod")
        if active is not None and active.pod_id == pod_id:
            return active
        if active is not None and not active.pod_id:
            learnt = await self.store.async_update_bean(active.id, pod_id=pod_id)
            self.on_change()
            return learnt
        def open_first(box: Bean) -> bool:
            return box.status != "open"

        every = [b for b in await self.store.async_list_beans(selectable_only=False) if b.kind == "xpod"]
        boxes = [b for b in every if b.status in SELECTABLE]
        found = min((b for b in boxes if b.pod_id == pod_id), key=open_first, default=None)
        if found is None:
            # A finished box still says which coffee a card is.
            owner = next((b for b in every if b.pod_id == pod_id), None)
            if owner is not None:
                fresh = [b for b in boxes if not b.pod_id and b.same_coffee(owner)]
            else:
                known = [b for b in every if b.pod_id]
                fresh = [b for b in boxes if not b.pod_id and not any(b.same_coffee(k) for k in known)]
                if active is None or any(not b.same_coffee(fresh[0]) for b in fresh):
                    fresh = []
            if fresh:
                found = min(fresh, key=open_first)
                await self.store.async_update_bean(found.id, pod_id=pod_id)
            elif active is not None:
                await self.async_select(None, "xpod")
        if found is not None:
            await self.async_select(found.id)
        return found

    async def async_matching(self, name: str) -> list[Bean]:
        """The open or unopened bags called `name`, ignoring case.

        Two bags of the same coffee are two records on purpose, so more than
        one match is answered with the candidates, never a guess.
        """
        wanted = name.strip().lower()
        return [b for b in await self.store.async_list_beans() if b.name.lower() == wanted]

    # ── The dashboard's settings ─────────────────────────────────────────

    @property
    def stats_period(self) -> str:
        period = self._state.get("stats_period")
        return period if period in PERIODS else DEFAULT_PERIOD

    async def async_set_stats_period(self, period: str) -> None:
        if period not in PERIODS:
            raise ValueError(period)
        await self._async_set_state(stats_period=period)

    @property
    def manual_dose_g(self) -> float | None:
        return self._state.get("manual_dose_g")

    async def async_set_manual_dose(self, grams: float) -> None:
        await self._async_set_state(quiet=True, manual_dose_g=grams)
        self.on_manual_set()

    @property
    def manual_brewer(self) -> str | None:
        return self._state.get("manual_brewer")

    async def async_set_manual_brewer(self, brewer: str) -> None:
        await self._async_set_state(quiet=True, manual_brewer=brewer)
        self.on_manual_set()

    # ── How it was ───────────────────────────────────────────────────────
    #
    # A question per recipe, bag and version (grind, ratio) that has no
    # verdict yet. Cups of the same one brewed close together share their
    # question, and the answer is kept on each of them; a different recipe,
    # bag or version gets its own. Each is due a while after its last cup, so
    # it is not asked while the cup is in hand, and lapses after a day
    # unanswered. They are asked one at a time, oldest first.

    def _open_questions(self) -> list[dict[str, Any]]:
        now = dt_util.utcnow()
        questions = self._state.get("rating_questions")
        if questions is None and self._state.get("rating_question"):
            questions = [self._state["rating_question"]]  # kept by an earlier version
        open_ = []
        for question in questions or []:
            expires = dt_util.parse_datetime(question["expires_at"])
            if expires is None or now < expires:
                open_.append({"brew_ids": [question["brew_id"]], **_without_dose(question)})
        return open_

    async def _async_set_questions(self, questions: list[dict[str, Any]], **values: Any) -> None:
        await self._async_set_state(rating_questions=questions, rating_question=None, **values)

    @property
    def rating_questions(self) -> list[dict[str, Any]]:
        """Every open question, whether due yet or not, oldest first."""
        return [dict(q) for q in self._open_questions()]

    @property
    def rating_question(self) -> dict[str, Any] | None:
        """The oldest open question, whether due yet or not."""
        questions = self._open_questions()
        return dict(questions[0]) if questions else None

    def rating_questions_due(self, now: datetime | None = None) -> list[dict[str, Any]]:
        now = now or dt_util.utcnow()
        due = []
        for question in self._open_questions():
            when = dt_util.parse_datetime(question["due_at"])
            if when is None or now >= when:
                due.append(dict(question))
        return due

    def rating_question_due(self, now: datetime | None = None) -> dict[str, Any] | None:
        """The question to ask now: the oldest that is due."""
        due = self.rating_questions_due(now)
        return due[0] if due else None

    def question_of(self, brew_id: str) -> dict[str, Any] | None:
        """The open question a brew is one of the cups of."""
        return next((dict(q) for q in self._open_questions() if brew_id in q["brew_ids"]), None)

    async def async_note_question(self, brew_id: str, **changes: Any) -> None:
        """Keep something about the open question this brew is a cup of."""
        questions = self._open_questions()
        for i, question in enumerate(questions):
            if brew_id in question["brew_ids"]:
                questions[i] = {**question, **changes}
                await self._async_set_questions(questions)
                return

    async def _async_maybe_ask(self, run_id: str, args: dict[str, Any], done: Consumption) -> None:
        """Open, or join, the question for this brew, when it is worth asking about.

        Never lets counting fail: whatever goes wrong here is logged and the
        brew stands as counted.
        """
        if (
            done.result not in ("counted", "recorded") or not done.brew_id
            or args.get("brewer") != XBLOOM_BREWER or not args.get("recipe")
            or not done.bean_id
        ):
            return
        try:
            recipe = args["recipe"]
            version = brew_version(args.get("settings") or {})
            saved = self.recipe_lookup(recipe)
            own = _rounded(first_pour_temperature((saved or {}).get("pours")), 1)
            since = dt_util.utcnow() - QUESTION_LOOKBACK
            for brew in await self.store.async_list_brews(since=since):
                if (
                    brew.rating is not None and brew.bean_id == done.bean_id
                    and (brew.recipe or "").casefold() == recipe.casefold()
                    and same_version(brew_version(brew.settings), version, own)
                ):
                    return
            now = dt_util.utcnow()
            timing = {
                "brewed_at": args.get("brewed_at"),
                "due_at": (now + QUESTION_DELAY).isoformat(),
                "expires_at": (now + QUESTION_LAPSE).isoformat(),
            }
            # Read before the open questions are: an answer given while the
            # store is asked would otherwise be overwritten by this write.
            bean = await self.store.async_get_bean(done.bean_id)
            questions = self._open_questions()
            same = next((
                q for q in questions
                if q["bean_id"] == done.bean_id and same_version(q["version"], version, own)
                and q["recipe"].casefold() == recipe.casefold()
            ), None)
            if same is not None:
                # Another cup of the same coffee: one question for both, due
                # after the later one.
                question = {
                    **same, **timing, "brew_id": done.brew_id, "run_id": run_id,
                    "brew_ids": [*same["brew_ids"], done.brew_id],
                    # The later cup's focus, or the earlier one's.
                    "focus": args.get("focus") or same.get("focus"),
                }
                questions[questions.index(same)] = question
            else:
                question = {
                    "brew_id": done.brew_id, "brew_ids": [done.brew_id], "run_id": run_id,
                    "recipe": recipe, "bean_id": done.bean_id, "bag": bean.name,
                    "version": version,
                    "changes": version_changes(version, saved),
                    "focus": args.get("focus"),
                    **timing,
                }
                questions = [*questions, question][-MAX_OPEN_QUESTIONS:]
            await self._async_set_questions(questions)
            self.on_question(question)
        except Exception:  # noqa: BLE001 — asking must never undo a count
            _LOGGER.exception("Coffee Lab: could not open the question for brew %s", done.brew_id)

    def _saved_recipe(self, name: str | None) -> dict[str, Any] | None:
        return self.recipe_lookup(name) if name else None

    async def async_rate(
        self, *, verdict: str | None = None, brew_id: str | None = None,
        tasting: dict[str, str] | None = None, next_change: str | None = None,
        issue: str | None = None,
    ) -> Brew:
        """Keep what was said about a brew: the oldest due question's, unless named.

        A question's answer is kept on every cup it covers. With no question
        and no brew named, the most recent brew. `issue`, what was wrong
        (ISSUES), sets the Next Change from the version brewed unless one is
        given in words (`issue_change`). A verdict of Fine leaves
        what was wrong to be asked next (`issue_question`); an issue given
        alone answers that.
        """
        question = self.question_of(brew_id) if brew_id else (
            self.rating_question_due() or self.rating_question
        )
        follow = None
        if question is None and issue and (asked := self.issue_question) is not None and (
            brew_id is None or brew_id in asked["brew_ids"]
        ):
            follow = asked
        source = question or follow
        if source is not None:
            targets = source["brew_ids"]
        elif brew_id is not None:
            targets = [brew_id]
        else:
            latest = await self.store.async_list_brews(limit=1)
            if not latest:
                raise UnknownBrew("")
            targets = [latest[0].id]
        named = brew_id or (follow["brew_id"] if follow else targets[-1])
        if issue and next_change is None and source is not None:
            next_change = issue_change(
                issue, source.get("version") or {}, self._saved_recipe(source.get("recipe")),
            )
        rated = None
        for target in [t for t in targets if t != named] + [named]:
            try:
                rated = await self.store.async_rate_brew(
                    target, rating=VERDICTS[verdict] if verdict else None,
                    tasting=tasting, next_change=next_change,
                )
            except UnknownBrew:
                # A cup removed from the record since: the others are rated.
                if target == named:
                    raise
        if issue and next_change is None and source is None and rated is not None:
            # No question to read the version from: the brew's own record.
            change = issue_change(
                issue, brew_version(rated.settings), self._saved_recipe(rated.recipe),
            )
            if change:
                rated = await self.store.async_rate_brew(named, rating=None, tasting=None, next_change=change)
        if question is not None and verdict:
            questions = [q for q in self._open_questions() if q["brew_id"] != question["brew_id"]]
            keeps = self.versions_to_keep
            changes = question.get("changes") or []
            # A changed version liked enough to brew again is offered to keep,
            # as the recipe or beside it; the saved recipe is never changed
            # without being asked. Several are offered in turn.
            if verdict == "again" and changes and not any(
                k["recipe"] == question["recipe"] and k["version"] == question["version"]
                for k in keeps
            ):
                keeps.append({"recipe": question["recipe"], "version": question["version"],
                              "changes": changes, "label": change_label(changes)})
            # Close but needing a tweak, and nothing said about why: what was
            # wrong is asked next, for as long as the question would have
            # stayed open. Not after Not again: a recipe that does not suit
            # the coffee is left for another, not adjusted.
            follow_up = None
            if verdict == "fine" and not issue and next_change is None:
                follow_up = {
                    key: question.get(key) for key in ("brew_id", "brew_ids", "recipe", "bag", "version")
                } | {"expires_at": (dt_util.utcnow() + QUESTION_LAPSE).isoformat()}
            await self._async_set_questions(
                questions, versions_to_keep=keeps, version_to_keep=None, issue_question=follow_up,
            )
        elif follow is not None:
            await self._async_set_state(issue_question=None)
        self.on_change()
        return rated

    @property
    def issue_question(self) -> dict[str, Any] | None:
        """A brew rated Fine, waiting to be asked what was wrong."""
        asked = self._state.get("issue_question")
        if not asked:
            return None
        expires = dt_util.parse_datetime(asked.get("expires_at") or "")
        return dict(asked) if expires is None or dt_util.utcnow() < expires else None

    @property
    def versions_to_keep(self) -> list[dict[str, Any]]:
        """Changed versions rated Again, until each is kept or dismissed."""
        keeps = self._state.get("versions_to_keep")
        if keeps is None and self._state.get("version_to_keep"):
            keeps = [self._state["version_to_keep"]]  # kept by an earlier version
        # One that changed only the dose is no longer a version of its own.
        return [k for k in map(_without_dose, keeps or []) if k.get("changes")]

    @property
    def version_to_keep(self) -> dict[str, Any] | None:
        """The changed version to offer now: the first rated Again."""
        keeps = self.versions_to_keep
        return keeps[0] if keeps else None

    async def async_clear_version_to_keep(self) -> None:
        await self._async_set_state(versions_to_keep=self.versions_to_keep[1:], version_to_keep=None)

    # The one question a bag gets, when it is finished: would it be bought
    # again. Open for a week, and replaced by the next bag finished.

    @property
    def bag_question(self) -> dict[str, Any] | None:
        question = self._state.get("bag_question")
        if not question:
            return None
        expires = dt_util.parse_datetime(question["expires_at"])
        if expires is not None and dt_util.utcnow() >= expires:
            return None
        return dict(question)

    # A brew that leaves a bag short of another cup like it, yet above what a
    # brew finishes by itself, asks whether to finish the bag. Open as long as
    # the buy-again question, and only ever for one bag.

    @property
    def finish_question(self) -> dict[str, Any] | None:
        question = self._state.get("finish_question")
        if not question:
            return None
        expires = dt_util.parse_datetime(question["expires_at"])
        if expires is not None and dt_util.utcnow() >= expires:
            return None
        return dict(question)

    async def _async_note_leftover(
        self, bean: Bean, grams: float | None, left: float | None, finished: bool,
    ) -> None:
        if (not finished and grams and left is not None
                and DEFAULT_FINISHED_BELOW_G < left < min(grams, FINISH_BELOW_G)):
            await self._async_set_state(finish_question={
                "bean_id": bean.id, "name": bean.name, "remaining_g": left,
                "expires_at": (dt_util.utcnow() + BAG_QUESTION_LAPSE).isoformat(),
            })
        else:
            await self._async_drop_finish_question(bean.id)

    async def _async_drop_finish_question(self, bean_id: str) -> None:
        asked = self._state.get("finish_question")
        if asked and asked.get("bean_id") == bean_id:
            await self._async_set_state(finish_question=None)

    async def async_keep_asked(self) -> None:
        """Leave the bag the question names open, and stop asking."""
        await self._async_set_state(finish_question=None)

    # The bag picked on the Bags tab to finish; the Finish button acts on it.

    @property
    def finish_choice(self) -> str | None:
        return self._state.get("finish_choice")

    async def async_choose_to_finish(self, bean_id: str | None) -> None:
        await self._async_set_state(finish_choice=bean_id)

    async def _async_ask_about_bag(self, bean: Bean) -> None:
        if bean.buy_again:
            return
        # Buy it again means something only once the coffee is gone: with
        # another bag of it open or unopened, the last one is asked about.
        try:
            # Open and unopened bags only: the store filters, not this loop.
            beans = await self.store.async_list_beans()
        except STORE_UNREACHABLE as err:
            _LOGGER.info("Coffee Lab: other bags not checked before asking (%s)", err)
            beans = []
        if any(b.id != bean.id and b.same_coffee(bean) for b in beans):
            return
        await self._async_set_state(bag_question={
            "bean_id": bean.id, "name": bean.name,
            "expires_at": (dt_util.utcnow() + BAG_QUESTION_LAPSE).isoformat(),
        })

    async def async_rate_bag(self, answer: str, bean_id: str | None = None) -> Bean:
        """Would this coffee be bought again: the finished bag's, unless named."""
        question = self.bag_question
        target = bean_id or (question or {}).get("bean_id")
        if target is None:
            raise UnknownBean("")
        bean = await self.store.async_update_bean(target, buy_again=answer)
        if question and question["bean_id"] == target:
            await self._async_set_state(bag_question=None)
        self.on_change()
        if answer == "yes":
            # The answer is kept whatever the reminder does.
            try:
                told = self.on_buy_again(bean)
                if asyncio.iscoroutine(told):
                    await told
            except Exception:  # noqa: BLE001 — a reminder must never undo an answer
                _LOGGER.exception("Coffee Lab: the reminder to buy %s again failed", bean.name)
        return bean

    # ── Stock: the level set for each kind, and where it stands ──────────
    #
    # One level is kept per kind and measure, so a measure switched back
    # finds its own level again; the low state and the list item Coffee Lab
    # added are kept per kind, so a restart does not remind twice.

    def stock_measure(self, kind: str) -> str:
        from .stock import DEFAULT_MEASURE, MEASURES
        chosen = (self._state.get("stock_measure") or {}).get(kind)
        return chosen if chosen in MEASURES[kind] else DEFAULT_MEASURE[kind]

    def stock_level(self, kind: str) -> float:
        from .stock import default_level
        measure = self.stock_measure(kind)
        levels = (self._state.get("stock_levels") or {}).get(kind) or {}
        return float(levels.get(measure, default_level(kind, measure)))

    async def async_set_stock_measure(self, kind: str, measure: str) -> None:
        from .stock import MEASURES
        if measure not in MEASURES.get(kind, ()):
            raise ValueError(f"{kind} is not measured in {measure}")
        await self._async_set_state(
            stock_measure={**(self._state.get("stock_measure") or {}), kind: measure})

    async def async_set_stock_level(self, kind: str, level: float) -> None:
        levels = dict(self._state.get("stock_levels") or {})
        levels[kind] = {**(levels.get(kind) or {}), self.stock_measure(kind): float(level)}
        await self._async_set_state(stock_levels=levels)

    async def _async_write_brew(self, brew: Brew) -> Brew:
        written = await self.store.async_create_brew(brew)
        self.on_brew_recorded(written)
        return written

    @property
    def todays_cup_skips(self) -> dict[str, int]:
        """How often each cup was passed over with Another, by bag and recipe."""
        return dict(self._state.get("todays_cup_skips") or {})

    async def async_count_skip(self, bag_id: str, recipe: str | None) -> None:
        skips = self.todays_cup_skips
        key = f"{bag_id}|{recipe or ''}"
        skips[key] = skips.get(key, 0) + 1
        # Quiet: nothing shown depends on it, and today's cup must not be
        # worked out again because of it.
        await self._async_set_state(quiet=True, todays_cup_skips=skips)

    @property
    def todays_cup_kept(self) -> dict[str, Any]:
        """What today's cup keeps across a restart: the day its card was hidden
        (`hidden_on`) and the cup moved to with Suggest another (`chosen`)."""
        return dict(self._state.get("todays_cup_kept") or {})

    async def async_keep_todays_cup(self, **values: Any) -> None:
        # Quiet: today's cup tells its own entities, and must not be worked
        # out again because of it.
        await self._async_set_state(quiet=True, todays_cup_kept={**self.todays_cup_kept, **values})

    @property
    def opening(self) -> Opening:
        """How many bags may be open, how long one rests, when an open one fades."""
        return Opening(**{**asdict(Opening()), **(self._state.get("opening") or {})})

    async def async_set_opening(self, **values: int) -> None:
        for key, value in values.items():
            low, high = OPENING_RANGES[key]
            if not low <= int(value) <= high:
                raise ValueError(f"{key} out of range: {value}")
        await self._async_set_state(opening={**asdict(self.opening), **{k: int(v) for k, v in values.items()}})

    @property
    def stock_seeded(self) -> bool:
        """Whether stock has been looked at once: the first look only records."""
        return bool(self._state.get("stock_seeded"))

    # The stock's own bookkeeping is quiet: StockWatch tells the entities
    # itself, and a Coffee Lab change would only start another look.

    async def async_mark_stock_seeded(self) -> None:
        await self._async_set_state(quiet=True, stock_seeded=True)

    def buy_again_told(self, bean_id: str) -> bool:
        return bean_id in (self._state.get("buy_again_told") or [])

    async def async_mark_buy_again_told(self, bean_id: str) -> None:
        told = [b for b in (self._state.get("buy_again_told") or []) if b != bean_id]
        # The last few are enough: a bag is answered about once, when finished.
        await self._async_set_state(quiet=True, buy_again_told=[*told, bean_id][-50:])

    def stock_low_state(self, kind: str) -> bool | None:
        return (self._state.get("stock_low") or {}).get(kind)

    async def async_set_stock_low_state(self, kind: str, low: bool | None) -> None:
        await self._async_set_state(
            quiet=True, stock_low={**(self._state.get("stock_low") or {}), kind: low})

    def stock_item(self, kind: str) -> str | None:
        return (self._state.get("stock_items") or {}).get(kind)

    async def async_set_stock_item(self, kind: str, uid: str | None) -> None:
        await self._async_set_state(
            quiet=True, stock_items={**(self._state.get("stock_items") or {}), kind: uid})

    # ── Counting ─────────────────────────────────────────────────────────

    async def async_consume(
        self, *, bean_id: str | None, grams: Any, run_id: str | None = None,
        cup_type: Any = None, recipe: str | None = None,
        brewer: str | None = XBLOOM_BREWER, brewed_at: str | None = None,
        recipe_source: str | None = None, outcome: str | None = None,
        settings: dict[str, Any] | None = None, unattributed: bool = False,
        xpod_id: str | None = None, tea_id: str | None = None,
        focus: dict[str, Any] | None = None,
    ) -> Consumption:
        """Apply one brew to its bag and the record.

        The brew is queued first and counted from the queue, so a store that
        cannot be reached leaves it waiting rather than lost; see pending.py.
        `xpod_id` and `tea_id` are the xPod box and tea in use when it started:
        its cup type picks which of the three it draws from.
        """
        return await self._async_queue_and_count("brew", run_id, {
            "bean_id": _drawn_from(cup_type, bean_id, xpod_id, tea_id), "grams": grams, "cup_type": cup_type, "recipe": recipe,
            "brewer": brewer, "brewed_at": brewed_at, "recipe_source": recipe_source,
            "outcome": outcome, "settings": settings, "unattributed": unattributed,
            # What to notice in the cup, for the question about it.
            "focus": focus,
        })

    async def _async_queue_and_count(
        self, kind: str, run_id: str | None, args: dict[str, Any],
    ) -> Consumption:
        # A brew reported with no id of its own gets one, so its row can be
        # found again and a retry cannot write it twice.
        run_id = run_id or f"lab-{uuid.uuid4().hex}"
        # When it happened is fixed now, not when a retry finally writes it.
        args = {**args, "brewed_at": args.get("brewed_at") or dt_util.utcnow().isoformat()}
        async with self._turn():
            if self.pending.contains(run_id):
                result = Consumption("skipped", reason="already_queued")
            else:
                await self.pending.async_add(run_id, kind, args, dt_util.utcnow().isoformat())
                result = await self._async_drain(run_id)
            # Kept so a flagged or queued brew stays visible after a restart.
            # Also tells the entities to re-read.
            await self._async_set_state(last_count={
                **asdict(result), "run_id": run_id, "at": dt_util.utcnow().isoformat(),
            })
            return result

    async def async_retry_pending(self) -> int:
        """Count what is waiting, oldest first; how many are still waiting."""
        if not len(self.pending):
            return 0
        async with self._turn():
            await self._async_drain(None)
        self.on_change()
        return len(self.pending)

    async def _async_drain(self, wanted: str | None) -> Consumption:
        """Count the queue in order, stopping at the first that cannot be.

        Order is kept because each subtraction reads the bag the one before it
        left. `wanted` is the run whose result is returned; it is `queued`
        when it, or a brew ahead of it, could not reach the store.
        """
        result = Consumption("queued")
        for entry in self.pending.entries:
            if self._closed:
                break
            try:
                if entry["kind"] == "stopped":
                    done = await self._async_stopped(entry["run_id"], **entry["args"])
                else:
                    done = await self._async_consume(entry["run_id"], entry, **entry["args"])
            except StoreRefused as err:
                # The store refused this brew: kept, and tried again later,
                # but stepped past like a fault in this code.
                _LOGGER.warning("Coffee Lab: the store refused brew %s: %s", entry["run_id"], err)
                reason = str(err) or type(err).__name__
                await self.pending.async_update(
                    entry["run_id"], attempts=entry["attempts"] + 1, last_error=reason,
                )
                if entry["run_id"] == wanted:
                    result = Consumption("queued", reason=reason)
                continue
            except STORE_UNREACHABLE as err:
                reason = str(err) or type(err).__name__
                await self.pending.async_update(
                    entry["run_id"], attempts=entry["attempts"] + 1, last_error=reason,
                )
                if wanted is not None:
                    result = Consumption("queued", reason=reason)
                break
            except Exception as err:  # noqa: BLE001
                # A fault in this code, not the store: kept and tried again
                # later, but stepped past, so one brew that cannot be counted
                # does not hold back every brew after it.
                _LOGGER.exception("Coffee Lab: brew %s could not be counted", entry["run_id"])
                reason = f"{type(err).__name__}: {err}"
                await self.pending.async_update(
                    entry["run_id"], attempts=entry["attempts"] + 1, last_error=reason,
                )
                if entry["run_id"] == wanted:
                    result = Consumption("queued", reason=reason)
                continue
            await self.pending.async_remove(entry["run_id"])
            if entry["kind"] == "brew":
                await self._async_maybe_ask(entry["run_id"], entry["args"], done)
            if entry["run_id"] == wanted:
                result = done
            elif (self.last_count or {}).get("run_id") == entry["run_id"]:
                # The last brew shown as waiting is saved now: show what it did.
                await self._async_set_state(last_count={
                    **asdict(done), "run_id": entry["run_id"], "at": dt_util.utcnow().isoformat(),
                })
        return result

    @property
    def last_count(self) -> dict[str, Any] | None:
        """The last brew counted, as `Consumption`'s fields plus when."""
        return self._state.get("last_count")

    async def _async_consume(
        self, run_id: str, entry: dict[str, Any], *, bean_id: str | None, grams: Any,
        cup_type: Any, recipe: str | None, brewer: str | None,
        brewed_at: str | None, recipe_source: str | None, outcome: str | None,
        settings: dict[str, Any] | None, unattributed: bool,
        # Read by the question (`_async_maybe_ask`), not kept on the brew;
        # absent from a brew queued before it was carried.
        focus: dict[str, Any] | None = None,
    ) -> Consumption:
        def record(bag: str | None, review: Review | None = None) -> Brew:
            return Brew(
                id="",
                brewed_at=brewed_at or dt_util.utcnow().isoformat(),
                recorded_at=dt_util.utcnow().isoformat(),
                # An xPod or unattributed brew may arrive with no dose.
                dose_g=_grams(grams), brewer=brewer, bean_id=bag,
                water_ml=_grams((settings or {}).get("water_ml")),
                dripper=cup_label(cup_type), recipe=recipe,
                recipe_source=recipe_source, outcome=outcome, run_id=run_id,
                settings={k: v for k, v in (settings or {}).items() if v is not None},
                review=review,
            )

        # The bag's new amount was sent on an earlier try and its answer lost
        # — a timeout after Notion had written it. Read back, the amount shows
        # whether it landed: if it did, only the row is left to write.
        sent = entry.get("bag_sent")
        if sent and not entry.get("bag"):
            try:
                read = await self.store.async_get_bean(sent["bean_id"])
                now_g = read.pods_left if sent.get("unit") == "pods" else read.remaining_g
            except UnknownBean:
                now_g = None
            if now_g is not None and now_g == sent["remaining_g"] != sent["from_g"]:
                entry = {**entry, "bag": {k: v for k, v in sent.items() if k != "from_g"}}
                await self.pending.async_update(run_id, bag=entry["bag"])

        # The bag was taken from on an earlier try and only the row is
        # missing: finish that, without deciding the subtraction again.
        if entry.get("bag"):
            bag = entry["bag"]
            written = None
            if not await self.store.async_has_run(run_id):
                written = await self._async_write_brew(record(bag["bean_id"]))
            await self._runs.async_add(run_id)
            try:
                taken = await self.store.async_get_bean(bag["bean_id"])
            except UnknownBean:
                taken = None
            if taken is not None:
                if bag.get("finished") and taken.status == "finished":
                    await self._async_ask_about_bag(taken)
                if taken.kind == "coffee" and bag.get("remaining_g") is not None:
                    # As the bag is now: it may have been weighed or finished since.
                    await self._async_note_leftover(
                        taken, bag["grams"], taken.remaining_g,
                        bool(bag.get("finished")) or taken.status not in SELECTABLE)
            self.on_change()
            return Consumption(
                "counted", bean_id=bag["bean_id"], grams=bag["grams"],
                remaining_g=bag["remaining_g"], opened=bag["opened"], finished=bag["finished"],
                brew_id=written.id if written else None,
            )

        # Read the bag fresh: a cached amount is exactly what must not be stale
        # when subtracting from it.
        bean: Bean | None = None
        if bean_id:
            try:
                bean = await self.store.async_get_bean(bean_id)
            except UnknownBean:
                bean = None
        # Counted here before, or already in the record: Home Assistant's own
        # list of counted runs can be lost, the store's record of a brew cannot.
        already = self._runs.contains(run_id) or bool(
            run_id and await self.store.async_has_run(run_id)
        )
        decision = decide_consumption(
            bean=bean, grams=grams, cup_type=cup_type,
            already_processed=already, unattributed=unattributed,
        )

        if isinstance(decision, Skip):
            # A skipped subtraction is not a skipped brew: an untracked bag's
            # brew still happened, with a real dose, against a real bag.
            written = None
            if decision.record_brew:
                written = await self._async_write_brew(record(decision.bean_id))
            # Marked after writing: had the write failed, the queue retries it.
            await self._runs.async_add(run_id)
            self.on_change()
            return Consumption(
                "recorded" if decision.record_brew else "skipped",
                reason=decision.reason, bean_id=decision.bean_id,
                brew_id=written.id if written else None,
            )

        if isinstance(decision, Flag):
            # Recorded for review with the arithmetic left alone: a brew missing
            # from the record cannot be reconciled later by looking.
            await self._async_write_brew(
                record(bean_id if bean else None, Review(decision.reason, decision.detail))
            )
            await self._runs.async_add(run_id)
            self.on_change()
            return Consumption(
                "flagged", reason=decision.reason, detail=decision.detail, bean_id=bean_id,
            )

        assert isinstance(decision, Deduct)
        # Noted before it is sent: if the answer is lost, the next try reads
        # the bag back to learn whether this landed, rather than taking the
        # dose a second time.
        pods = decision.new_pods is not None
        await self.pending.async_update(run_id, bag_sent={
            "bean_id": decision.bean_id, "grams": decision.grams,
            "unit": "pods" if pods else "g",
            "from_g": (bean.pods_left if pods else bean.remaining_g) if bean else None,
            "remaining_g": decision.new_pods if pods else decision.new_remaining_g,
            "opened": decision.open_bag, "finished": decision.finish,
        })
        await self.store.async_apply_bean_update(
            decision.bean_id, remaining_g=decision.new_remaining_g,
            open_bag=decision.open_bag, finish=decision.finish,
            # The day it was brewed, not the day a waiting brew was saved.
            today=_brew_day(brewed_at), pods_left=decision.new_pods,
            start_tracking=decision.start_tracking,
        )
        # Noted at once, so a retry after a failed row write does not take
        # from the bag again.
        await self.pending.async_update(run_id, bag={
            "bean_id": decision.bean_id, "grams": decision.grams,
            "remaining_g": decision.new_remaining_g,
            "opened": decision.open_bag, "finished": decision.finish,
        })
        written = await self._async_write_brew(record(decision.bean_id))
        # Marked once both writes are in; until then the queue holds the run,
        # and a second delivery of it is refused there.
        await self._runs.async_add(run_id)
        if decision.finish and bean is not None:
            await self._async_ask_about_bag(bean)
        if bean is not None and bean.kind == "coffee":
            await self._async_note_leftover(bean, decision.grams, decision.new_remaining_g, decision.finish)
        self.on_change()
        return Consumption(
            "counted", bean_id=decision.bean_id, grams=decision.grams,
            remaining_g=decision.new_remaining_g,
            opened=decision.open_bag, finished=decision.finish, brew_id=written.id,
        )

    async def async_record_stopped(
        self, *, bean_id: str | None, grams: Any, run_id: str | None,
        cup_type: Any = None, recipe: str | None = None, brewed_at: str | None = None,
        unattributed: bool = False, xpod_id: str | None = None, tea_id: str | None = None,
    ) -> Consumption:
        """A brew stopped after grinding: its coffee is used, none was made.

        Recorded for someone to decide, with the bag left as it is — whether
        the grounds were brewed some other way or thrown out is not something
        the machine can say. Queued like a finished brew.
        """
        return await self._async_queue_and_count("stopped", run_id, {
            "bean_id": _drawn_from(cup_type, bean_id, xpod_id, tea_id), "grams": grams, "cup_type": cup_type,
            "recipe": recipe, "brewed_at": brewed_at, "unattributed": unattributed,
        })

    async def _async_stopped(
        self, run_id: str, *, bean_id: str | None, grams: Any, cup_type: Any,
        recipe: str | None, brewed_at: str | None, unattributed: bool,
    ) -> Consumption:
        if self._runs.contains(run_id) or await self.store.async_has_run(run_id):
            return Consumption("skipped", reason="already_counted")
        kind = kind_of_cup(cup_type)
        if unattributed or kind == "tea" or (kind == "xpod" and bean_id is None):
            # Nothing ground to put right: tea is not ground, and a brew from
            # no item has none. A pod is ground like a bag's coffee, so a
            # stopped xPod brew is recorded for review against its box.
            return Consumption("skipped", reason="no_bag_used")
        await self._async_write_brew(Brew(
            id="", brewed_at=brewed_at or dt_util.utcnow().isoformat(),
            recorded_at=dt_util.utcnow().isoformat(), dose_g=_grams(grams),
            brewer=XBLOOM_BREWER, bean_id=bean_id, dripper=cup_label(cup_type),
            recipe=recipe, outcome="stopped", run_id=run_id,
            review=Review("stopped_after_grinding", {"grams": _grams(grams)}),
        ))
        await self._runs.async_add(run_id)
        return Consumption(
            "flagged", reason="stopped_after_grinding",
            detail={"grams": _grams(grams)}, bean_id=bean_id,
        )

    @asynccontextmanager
    async def _turn(self) -> AsyncIterator[None]:
        """One count or change of a bag at a time, seen by `async_close`."""
        self._arriving += 1
        try:
            async with self._counting:
                yield
        finally:
            self._arriving -= 1

    async def async_change_bag(self, bean_id: str, **changes: Any) -> Bean:
        """Change a bag, never in the middle of a brew being taken from it."""
        async with self._turn():
            return await self.store.async_update_bean(bean_id, **changes)

    async def async_close(self) -> None:
        """Count nothing more, once the brew being counted now is written.

        The next lab starts from the same queue, so by the end of this every
        brew told to this one is either counted or in it, and none is both.
        """
        self._closed = True
        while True:
            async with self._counting:
                pass
            if not self._arriving:
                return
            await asyncio.sleep(0)

    async def async_start_tracking(
        self, bean_id: str, remaining_g: float | None = None, pods: int | None = None,
        *, reopen: bool = True,
    ) -> Bean:
        """Count a bag down from an amount someone measured — an xPod box from its pods.

        Accounting runs forward from this number and claims nothing about the
        bag before it. A bag a brew has just finished is open again when
        something was measured in it, unless `reopen` is off.
        """
        amount: dict[str, Any] = {"pods_left": int(pods)} if pods is not None else {"remaining_g": remaining_g}
        async with self._turn():
            before = await self.store.async_get_bean(bean_id)
            # Brews of it still waiting were made before it was weighed.
            waiting = [e for e in self.pending.entries if _takes_from(e, before)]
            if waiting and before.status == "unopened":
                amount["status"] = "open"
                if not before.opened_on:
                    amount["opened_on"] = min(_brew_day(e["args"].get("brewed_at")) for e in waiting)
            elif reopen and before.status == "finished" and (pods or remaining_g or 0) > 0:
                amount.update(status="open", finished_on="")
            bean = await self.store.async_update_bean(bean_id, tracked=True, **amount)
            for entry in waiting:
                # The amount measured is already without them: only their rows
                # are left to write.
                await self.pending.async_update(entry["run_id"], bag={
                    "bean_id": bean_id, "grams": _grams(entry["args"].get("grams")),
                    "remaining_g": remaining_g, "opened": False, "finished": False,
                })
            # Weighed again, the bag's amount is a new fact: the question asked
            # about the old one goes.
            await self._async_drop_finish_question(bean_id)
            if (bean.status != "finished"
                    and (self._state.get("bag_question") or {}).get("bean_id") == bean_id):
                # Asked of a finished bag; this one is not.
                await self._async_set_state(quiet=True, bag_question=None)
        self.on_change()
        return bean

    @staticmethod
    def finish_refusal(bean: Bean) -> str | None:
        """Why a bag may not be marked finished, as a code, or None."""
        if bean.status == "unopened":
            # With a coffee bought twice, the unopened bag is the one easiest
            # to finish by mistake.
            return "bag_unopened"
        if bean.kind == "xpod":
            if bean.tracked and bean.pods_left is not None and bean.pods_left >= 1:
                return "box_not_empty"
        elif bean.tracked and bean.remaining_g is not None and bean.remaining_g >= FINISH_BELOW_G:
            return "bag_not_empty"
        return None

    async def async_finish(self, bean_id: str) -> Bean:
        async with self._turn():
            bean = await self.store.async_finish_bag(bean_id, dt_util.now().date().isoformat())
            for key in ACTIVE_KEYS.values():
                if self._state.get(key) == bean_id:
                    await self._async_set_state(**{key: None})
            await self._async_drop_finish_question(bean_id)
            if self.finish_choice == bean_id:
                await self._async_set_state(finish_choice=None)
            await self._async_ask_about_bag(bean)
        self.on_change()
        return bean

    # ── Reading ──────────────────────────────────────────────────────────

    async def async_stats(self, period: str, now: datetime | None = None) -> Report:
        now = now or dt_util.now()
        # A day earlier than the window needs: a brew stored in UTC can already
        # be the next day locally.
        since = earliest_needed(period, now) - timedelta(days=1)
        records = await self.store.async_list_brews(since=since)
        w = window(period, now)
        report = period_report(records, period, now)
        try:
            beans = await self.store.async_list_beans(selectable_only=False)
        except STORE_UNREACHABLE as err:
            # The totals stand on the brews alone; the habits wait for the
            # next read rather than stop them.
            _LOGGER.warning("Coffee Lab: could not read the bags for the habits: %s", err)
            return report
        start = w.start
        if period in ROLLING_DAYS:
            # A rolling week from 10:00 seven days ago touches eight dates;
            # the habits count whole days, so theirs are the last seven.
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            start = midnight - timedelta(days=ROLLING_DAYS[period] - 1)
        return replace(report, habits=habits(records, beans, start, w.end))


class _MemoryStorage:
    """Storage that lives only in memory: for a lab built without Home Assistant."""

    def __init__(self) -> None:
        self._data: Any = None

    async def async_load(self) -> Any:
        return self._data

    async def async_save(self, data: Any) -> None:
        self._data = data
