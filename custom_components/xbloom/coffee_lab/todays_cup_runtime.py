"""Today's cup, kept current: read once, picked (todays_cup.py), and used.

Recomputed when Coffee Lab changes, when the Drink setting changes, at local
midnight, and when a brew ends — never while one runs, so what was picked for
it stays put. Each recompute reads the bags and a year of brews once; a store
that cannot be reached leaves the last pick as it was.

Using it picks the bag, then the recipe (adding a community one to the library
first), then the dose — the same picks made by hand on the Brew tab, which
prepare the machine. The brew itself is started by the person.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util
from xbloom import spec

from ..community import of_drink
from ..suggestions import HISTORY_DAYS, rank
from ..tool_common import fail
from .habits import habits
from .lab import STORE_UNREACHABLE, CoffeeLab
from .inventory import DEFAULT_FINISHED_BELOW_G, kind_of_cup
from .models import Bean
from .opening import USUAL_DAYS, last_cup_dose, usual_dose
from .stock import pace
from .stats import TEA, made_coffee, moment
from .todays_cup import OwnRecipe, Pick, candidates, due, shows_from

_LOGGER = logging.getLogger(__name__)

SIGNAL_TODAYS_CUP = "xbloom_todays_cup"
# Fired when the set of cups on offer changes.
EVENT_PICKS_CHANGED = "xbloom_todays_cup_picks_changed"
BREW_STATUS = "sensor.xbloom_studio_brew_status"
RECIPE_SELECT = "select.xbloom_studio_recipe"
DOSE_NUMBER = "number.xbloom_studio_brew_dose"
# The dashboard's switch that shows the manual brew controls, when it has one.
SHOW_MANUAL = "input_boolean.xbloom_show_manual_brew"
BUSY = ("grinding", "brewing")
# How long the dose slider is given to follow the recipe just picked.
SEED_WAIT_S = 2.0
# A refresh waits this long for a burst of changes to settle.
SETTLE_S = 5
# Routine refreshes no closer together than this.
MIN_INTERVAL_S = 600


def refresh_delay(last: float | None, now: float, force: bool) -> float:
    """Seconds until the next refresh: a routine one waits its turn.

    Every Coffee Lab change asks for a refresh — and with Notion so does the
    re-read every few minutes — while each refresh reads a year of brews.
    """
    if force or last is None or now - last >= MIN_INTERVAL_S:
        return SETTLE_S
    return MIN_INTERVAL_S - (now - last)


class TodaysCup:
    def __init__(self, hass: HomeAssistant, lab: CoffeeLab, browser: Any,
                 library: Callable[[], list[dict[str, Any]]]) -> None:
        self.hass = hass
        self.lab = lab
        self.browser = browser
        self._library = library
        self.picks: list[Pick] = []
        self.index = 0
        # A refresh asked for during a brew, run once it ends.
        self.waiting = False
        # The coffee used a day, last worked out.
        self.daily_g: float | None = None
        self._brews: list = []
        # The usual dose for the drink at the last refresh; None for iced with no habit.
        self._usual: float | None = None
        # A coffee recorded since the brews were last read.
        self._last_coffee: datetime | None = None
        self._refreshing = asyncio.Lock()
        # The cups on offer at the last refresh, as (bag id, recipe); None
        # before the first, which reports nothing.
        self._cups: frozenset[tuple[str, str | None]] | None = None
        self._pending: Callable[[], None] | None = None
        self._last_refresh: float | None = None
        self._due: float | None = None
        # Whether the refresh waiting was asked for by a brew, the drink or
        # the day: it starts again from the best cup.
        self._reset = False
        # A reset whose refresh ended before it could be applied (the store
        # unreachable, a brew started): the next refresh applies it.
        self._reset_owed = False

    @callback
    def schedule(self, *_: Any) -> None:
        """Refresh after a routine change: at most every MIN_INTERVAL_S."""
        self._schedule(force=False)

    @callback
    def schedule_now(self, *_: Any) -> None:
        """Refresh after a brew ends, the drink changes or the day turns."""
        self._schedule(force=True)

    @callback
    def schedule_start(self) -> None:
        """Refresh at once at startup, keeping the cup chosen before it."""
        self._schedule(force=True, reset=False)

    @callback
    def _schedule(self, force: bool, reset: bool | None = None) -> None:
        reset = force if reset is None else reset
        now = time.monotonic()
        delay = refresh_delay(self._last_refresh, now, force)
        due_at = now + delay
        # A sooner refresh already waiting stays: a routine change never
        # pushes back the one after a brew.
        if self._pending is not None and self._due is not None and self._due <= due_at:
            self._reset = self._reset or reset
            return
        if self._pending is not None:
            self._pending()
        self._due, self._reset = due_at, self._reset or reset
        self._pending = async_call_later(self.hass, delay, self._run)

    async def _run(self, _now: Any) -> None:
        reset, self._pending, self._due, self._reset = self._reset, None, None, False
        try:
            await self.async_refresh(reset=reset)
        except Exception:  # noqa: BLE001 — a failed pick must not stop anything else
            _LOGGER.exception("Coffee Lab: today's cup could not be worked out")

    @callback
    def stop(self) -> None:
        if self._pending is not None:
            self._pending()
            self._pending = None

    def due(self) -> bool:
        """Whether the card is offered now: once a day, from the usual time,
        unless Another cup hid it for the day."""
        now = dt_util.now()
        if self.lab.todays_cup_kept.get("hidden_on") == now.date().isoformat():
            return False
        return self.pick is not None and due(self._brews, now, self._last_coffee)

    @callback
    def brew_recorded(self, brew: Any) -> None:
        """A brew was just written: a coffee hides the card at once, and the
        next cup is worked out as after a brew — not when the throttle allows."""
        if made_coffee(brew) and brew.dripper != TEA and brew.dose_g:
            when = moment(brew.brewed_at or brew.recorded_at, dt_util.now().tzinfo)
            if when is not None and (self._last_coffee is None or when > self._last_coffee):
                self._last_coffee = when
            self._changed()
            self.schedule_now()

    def shows_from(self) -> datetime | None:
        return shows_from(self._brews, dt_util.now())

    @property
    def pick(self) -> Pick | None:
        return self.picks[self.index] if self.picks else None

    @property
    def usual_dose_g(self) -> float | None:
        """The usual dose for the drink at the last refresh; None for iced with no habit."""
        return self._usual

    def busy(self) -> bool:
        state = self.hass.states.get(BREW_STATUS)
        return state is not None and state.state in BUSY

    def _changed(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_TODAYS_CUP)

    async def async_refresh(self, reset: bool = False) -> None:
        """Work today's cup out again.

        A cup moved to with Suggest another is kept while it is still on
        offer, across a restart too, unless `reset`: after a brew, a change of
        drink or a new day the best cup is offered again.
        """
        if self.busy():
            self.waiting = True
            self._reset_owed = self._reset_owed or reset
            return
        async with self._refreshing:
            # Under the lock: a refresh that just failed may have left one owed.
            # Owed until applied, so a return or a raise below keeps it.
            reset = self._reset_owed = reset or self._reset_owed
            self.waiting = False
            now = dt_util.now()
            try:
                beans = await self.lab.store.async_list_beans(selectable_only=False)
                brews = await self.lab.store.async_list_brews(since=now - timedelta(days=HISTORY_DAYS))
            except STORE_UNREACHABLE as err:
                _LOGGER.warning("Coffee Lab: today's cup kept as it was: %s", err)
                return
            # A brew started while the store was read keeps its pick.
            if self.busy():
                self.waiting = True
                return
            drink = "iced" if getattr(self.browser, "drink", "any") == "iced" else "hot"
            library = of_drink(self._library() or [], drink)
            own = {
                b.id: [OwnRecipe(o.name, any(v.get("verdict") == "again" for v in o.versions), o.matched)
                       for o in rank(b, beans, brews, library)]
                for b in beans if b.kind == "coffee" and b.status in ("open", "unopened")
            }
            dose = self._dose(drink, brews, now)
            rules = self.lab.opening
            # The coffee used a day, as the stock reckons it; one dose a day
            # with too few brews to tell.
            rate = pace("coffee", beans, brews, now)
            daily_g = rate[1] if rate else (dose or 15.0)
            self.daily_g = daily_g
            self._usual = dose
            picks = candidates(beans, brews, own, {}, drink, now, rules, dose or 15.0, daily_g)
            first = picks[0] if picks else None
            if first is not None and first.recipe is None:
                bag = next(b for b in beans if b.id == first.bag_id)
                try:
                    hub = await self.browser.async_community_for(bag, drink)
                except Exception as err:  # noqa: BLE001 — the hub is optional here
                    _LOGGER.info("Coffee Lab: no community recipe for today's cup: %s", err)
                    hub = None
                if hub:
                    picks = candidates(beans, brews, own, {bag.id: hub}, drink, now, rules,
                                       dose or 15.0, daily_g)
            # Kept for when the card is due: it changes with the clock, not the store.
            self._brews = brews
            self._last_coffee = None
            chosen = None if reset else self._chosen(now)
            if reset and self.lab.todays_cup_kept.get("chosen"):
                await self.lab.async_keep_todays_cup(chosen=None)
            left = {b.id: b.remaining_g for b in beans}
            self.picks = [self._fit_dose(p, dose, left=left.get(p.bag_id)) for p in picks]
            self._report_cups()
            self.index = next((i for i, p in enumerate(self.picks) if chosen is not None
                               and (p.bag_id, p.recipe) == chosen), 0)
            self._reset_owed = False
            self._last_refresh = time.monotonic()
            self._changed()

    def _report_cups(self) -> None:
        """Fire the picks event when the cups on offer differ from the last
        refresh's; their order alone is not a change."""
        cups = frozenset((p.bag_id, p.recipe) for p in self.picks)
        if self._cups is not None and cups != self._cups:
            self.hass.bus.async_fire(EVENT_PICKS_CHANGED, {"cups": [
                {"bag_id": p.bag_id, "bag": p.bag, "recipe": p.recipe} for p in self.picks]})
        self._cups = cups

    def _dose(self, drink: str, brews: list, now: datetime) -> float | None:
        """The usual dose for the drink; None for iced with no habit: the recipe's then."""
        if drink == "hot":
            return usual_dose(brews, now)
        usual = habits(brews, [], now - timedelta(days=USUAL_DAYS), now)["usual"].get("iced")
        return float(usual["dose_g"]) if usual else None

    def _fit_dose(self, pick: Pick, dose: float | None, left: float | None = None) -> Pick:
        """The dose within what the recipe's cup takes; a recipe's own without a usual one.

        A last cup the cup cannot take all of (more than a brew finishes by
        itself would be left in the bag) is offered as a usual cup instead.
        """
        recipe = next((r for r in self._library() or [] if r.get("name") == pick.recipe), None)
        if "last_cup" in pick.reasons:
            value = pick.dose_g
        else:
            value = dose if dose is not None else float((recipe or {}).get("dose_g") or 15.0)
        try:
            window = spec.CUP_DOSE.get(int(recipe["cup_type"])) if recipe else None
        except (TypeError, ValueError, KeyError):
            window = None
        if window is not None:
            value = min(max(value, float(window.min)), float(window.max))
        if "last_cup" in pick.reasons and left is not None and left - value > DEFAULT_FINISHED_BELOW_G:
            usual = replace(pick, reasons=tuple(r for r in pick.reasons if r != "last_cup"))
            return self._fit_dose(usual, dose)
        return replace(pick, dose_g=float(value))

    def _chosen(self, now: datetime) -> tuple[str, str | None] | None:
        """The cup moved to with Suggest another today: held, or kept from
        before a restart."""
        if self.index > 0 and self.pick is not None:
            return self.pick.bag_id, self.pick.recipe
        kept = self.lab.todays_cup_kept.get("chosen")
        if kept and kept.get("day") == now.date().isoformat() and kept.get("bag_id"):
            return kept["bag_id"], kept.get("recipe")
        return None

    async def async_another(self) -> None:
        """The next cup on offer; the one passed over is counted for later."""
        if len(self.picks) < 2:
            return
        await self.lab.async_count_skip(self.pick.bag_id, self.pick.recipe)
        self.index = (self.index + 1) % len(self.picks)
        try:
            await self.lab.async_keep_todays_cup(chosen={
                "day": dt_util.now().date().isoformat(),
                "bag_id": self.pick.bag_id, "recipe": self.pick.recipe})
        finally:
            self._changed()

    async def async_hide(self) -> None:
        """Hide the card for the rest of the day: another cup is chosen by hand."""
        await self.lab.async_keep_todays_cup(hidden_on=dt_util.now().date().isoformat())
        self._changed()

    def rest_of_bag_dose(self, bean: Bean | None) -> float | None:
        """The dose that uses the rest of `bean` with the picked recipe; else None.

        Offered for a bag short of two of the recipe's own doses, and only when
        what the cup takes leaves no more than a brew finishes by itself.
        """
        if bean is None or self.busy():
            return None
        picked = self.hass.states.get(RECIPE_SELECT)
        recipe = next((r for r in self._library() or []
                       if picked is not None and r.get("name") == picked.state), None)
        if not recipe or not recipe.get("dose_g") or kind_of_cup(recipe.get("cup_type")) != "coffee":
            return None
        rest = last_cup_dose(bean, float(recipe["dose_g"]))
        slider = self.hass.states.get(DOSE_NUMBER)
        if rest is None or slider is None:
            return None
        try:
            low, high = float(slider.attributes["min"]), float(slider.attributes["max"])
        except (KeyError, TypeError, ValueError):
            return None
        # What the brew leaves in the bag, not in the rounded dose.
        if bean.remaining_g - high > DEFAULT_FINISHED_BELOW_G:
            return None
        return min(max(rest, low), high)

    async def async_use_rest(self) -> None:
        """Set the dose to the rest of the bag in use; nothing is started."""
        if self.busy():
            raise fail("refused_machine_busy")
        dose = self.rest_of_bag_dose(await self.lab.async_active_bean())
        if dose is None:
            raise fail("rest_none")
        await self.hass.services.async_call(
            "number", "set_value", {"entity_id": DOSE_NUMBER, "value": dose}, blocking=True,
        )

    async def async_by_hand(self) -> None:
        """Today's bag and grams for a brew by hand; the tool is the person's.

        The grams are the usual dose, or all of the bag on its last cup, with
        no machine to limit them. Nothing on the xBloom is touched.
        """
        pick = self.pick
        if pick is None:
            raise fail("todays_cup_none")
        bean = await self.lab.async_select(pick.bag_id)
        base = self._usual or pick.dose_g
        rest = last_cup_dose(bean, base) if bean is not None else None
        await self.lab.async_set_manual_dose(rest if rest is not None else base)
        if self.hass.states.get(SHOW_MANUAL) is not None:
            await self.hass.services.async_call(
                "input_boolean", "turn_on", {"entity_id": SHOW_MANUAL}, blocking=True,
            )

    async def async_use(self) -> None:
        """Pick the bag, the recipe and the dose on the Brew tab; nothing is started."""
        pick = self.pick
        if pick is None:
            raise fail("todays_cup_none")
        if self.busy():
            raise fail("refused_machine_busy")
        await self.lab.async_select(pick.bag_id)
        if pick.recipe is None:
            return
        if pick.recipe_source == "community":
            await self.browser.async_add_and_use_recipe({"id": pick.hub_id, "name": pick.recipe})
        else:
            await self.browser.async_use(pick.recipe)
        # The dose slider takes the recipe's dose when the recipe is picked;
        # the usual dose is set once it has.
        for _ in range(int(SEED_WAIT_S / 0.1)):
            state = self.hass.states.get(RECIPE_SELECT)
            if state is not None and state.state == pick.recipe:
                break
            await asyncio.sleep(0.1)
        # Within what the slider takes now: a community recipe's cup was not
        # known until it was added.
        dose = pick.dose_g
        slider = self.hass.states.get(DOSE_NUMBER)
        if slider is not None:
            try:
                low, high = float(slider.attributes["min"]), float(slider.attributes["max"])
                dose = min(max(dose, low), high)
            except (KeyError, TypeError, ValueError):
                pass
        await self.hass.services.async_call(
            "number", "set_value", {"entity_id": DOSE_NUMBER, "value": dose}, blocking=True,
        )
