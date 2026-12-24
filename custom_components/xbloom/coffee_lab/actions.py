"""Coffee Lab's actions, shared by its services and its AI tool.

Each takes the lab and its arguments and returns facts, or raises a translated
refusal. The tool and the services are thin wrappers over these, so a rule —
which bag a name means, when a bag may be finished — exists once.

A bag is named by its name, or by its id. A coffee bought again keeps its
name, so several bags may share one: two physical bags of the same coffee.
Where a name chooses the bag coffee is drawn from — picking the bag in use,
brewing, coffee used elsewhere, finishing a bag — it means the bag in use
(`inventory.in_use`). Where it changes one bag's amount or details, a shared name is
refused rather than guessed.
"""
from __future__ import annotations

import re

import uuid
from dataclasses import asdict
from datetime import timedelta
from typing import Any

import aiohttp
from homeassistant.util import dt as dt_util

from homeassistant.exceptions import ServiceValidationError

from xbloom.exceptions import XBloomAPIError

from ..tool_common import refuse
from .lab import STORE_UNREACHABLE, CoffeeLab, Consumption, focus_text
from .inventory import CUP_OF_KIND, in_use as _in_use
from .models import TASTE_NOTES, TASTE_SCALES, VERDICT_OF, Bean, Brew
from .stats import PERIODS, UNKNOWN_BREWER as OTHER_BREWER, Totals
from .store import UnknownBean, UnknownBrew

DEFAULT_BREW_HISTORY = 10
# Asked for no period, stats answer for the month so far.
DEFAULT_STATS_PERIOD = "this_month"

# A bag's descriptive fields, which add_bean and update_bean both take.
DESCRIPTIVE = ("roaster", "country", "region", "process", "varietal", "roast", "roaster_notes")
# Where and when its coffee was made, which both take too. Not text alone:
# a date and a height.
ORIGIN = ("roast_date", "producer", "altitude_m", "altitude_max_m")
# Where it was bought: the shop's page for it.
LINK = ("product_url",)
# Those the community hub names, so a bag's are kept in its words.
HUB_FIELDS = ("country", "process", "varietal", "roast")


def bean_facts(bean: Bean) -> dict[str, Any]:
    """A bag as facts. An untracked bag has no amount left — not zero, unknown."""
    facts: dict[str, Any] = {
        "id": bean.id,
        "name": bean.name,
        "status": bean.status,
        "tracked": bean.tracked,
        "remaining_g": bean.remaining_g if bean.tracked else None,
        "bag_size_g": bean.bag_size_g,
        "opened_on": bean.opened_on or None,
        "finished_on": bean.finished_on or None,
        "buy_again": bean.buy_again or None,
        "kind": bean.kind,
    }
    if bean.kind == "xpod":
        # A box is counted in pods; its grams were never weighed.
        facts["pods_left"] = bean.pods_left if bean.tracked else None
        facts["remaining_g"] = None
    facts.update({key: getattr(bean, key) for key in (*DESCRIPTIVE, *ORIGIN, *LINK) if getattr(bean, key)})
    return facts


async def resolve_bean(
    lab: CoffeeLab, args: dict[str, Any], *, selectable_only: bool = True, in_use: bool = False,
) -> Bean:
    """The one bag `bean` (a name) or `bean_id` means, or a refusal.

    `in_use`: a name shared by several open or unopened bags means the bag in
    use (`inventory.in_use`), for callers that draw coffee from it.
    """
    if bean_id := args.get("bean_id"):
        try:
            bean = await lab.store.async_get_bean(bean_id)
        except UnknownBean:
            raise refuse("bag_not_found", name=bean_id) from None
        if selectable_only and bean.status not in ("open", "unopened"):
            raise refuse("bag_not_found", name=bean_id)
        return bean
    name = str(args.get("bean") or "").strip()
    wanted = name.lower()
    beans = await lab.store.async_list_beans(selectable_only=selectable_only)
    matches = [b for b in beans if b.name.lower() == wanted]
    if not matches:
        raise refuse("bag_not_found", name=name)
    # Only bags of one kind: a coffee and a tea under one name are two
    # different things, not one coffee bought again.
    if len(matches) > 1 and in_use and selectable_only and len({b.kind for b in matches}) == 1:
        matches = _in_use(matches)
    if len(matches) > 1:
        raise refuse("bag_ambiguous", name=name)
    return matches[0]


async def _bag_for_counting(lab: CoffeeLab, args: dict[str, Any]) -> tuple[str, Bean | None]:
    """The bag a brew is counted against: its id, and the bag when it can be read.

    A store that cannot be reached must not stop a brew from being queued,
    or the brew is lost before the queue ever sees it. When the id is known —
    given, or the bag in use — the brew is queued against it unread, and the
    bag is checked when the brew is counted. A refusal (no such bag) is still
    a refusal.
    """
    try:
        bean = await resolve_bean(lab, args, in_use=True)
    except ServiceValidationError:
        raise
    except STORE_UNREACHABLE:
        if not args.get("bean_id"):
            raise
        return args["bean_id"], None
    return bean.id, bean


def _consumption_facts(result: Consumption, bean: Bean | None) -> dict[str, Any]:
    facts = {k: v for k, v in asdict(result).items() if v not in (None, {}, False)}
    if bean is not None:
        facts["bag"] = bean.name
    return facts


# ── Reading ──────────────────────────────────────────────────────────────────


def stock_facts(lab: CoffeeLab) -> dict[str, Any]:
    """What is left of each kind the home has had, as Coffee Lab last worked it out.

    `value` is the figure in the chosen measure, or None while an item's
    amount is not known, when `at_least` gives what is counted.
    """
    from .stock import figure, floor

    def whole(value: float | None) -> int | None:
        return None if value is None else round(value)

    facts: dict[str, Any] = {}
    for kind, stock in lab.stock.items():
        if not stock.kept:
            continue
        measure, level = lab.stock_measure(kind), lab.stock_level(kind)
        value = figure(stock, measure)
        facts[kind] = {
            "measure": measure, "value": whole(value),
            "at_least": whole(floor(stock, measure)) if value is None else None,
            "low": bool(lab.stock_low_state(kind)) and value is not None and level > 0,
            "pods" if kind == "xpod" else "grams": whole(stock.amount),
            "bags": stock.bags, "cups": whole(stock.cups), "days": whole(stock.days),
        }
    return facts


async def list_beans(lab: CoffeeLab, args: dict[str, Any]) -> dict[str, Any]:
    return {"bags": [bean_facts(b) for b in await lab.store.async_list_beans()],
            "stock": stock_facts(lab)}


async def active_bean(lab: CoffeeLab, args: dict[str, Any]) -> dict[str, Any]:
    bean = await lab.async_active_bean()
    facts: dict[str, Any] = {"bag": bean_facts(bean) if bean else None, "stock": stock_facts(lab)}
    if questions := lab.rating_questions_due():
        facts["rating_questions"] = [question_facts(q) for q in questions]
    if (bag := lab.bag_question) is not None:
        facts["bag_question"] = {"bean_id": bag["bean_id"], "bag": bag["name"]}
    if (short := lab.finish_question) is not None:
        facts["finish_question"] = {
            "bean_id": short["bean_id"], "bag": short["name"], "remaining_g": short["remaining_g"],
        }
    return facts


async def rate_bag(lab: CoffeeLab, args: dict[str, Any]) -> dict[str, Any]:
    """Would this coffee be bought again: the finished bag in question, unless named."""
    bean_id = None
    if args.get("bean") or args.get("bean_id"):
        bean_id = (await resolve_bean(lab, args, selectable_only=False)).id
    try:
        bean = await lab.async_rate_bag(args["buy_again"], bean_id)
    except UnknownBean:
        raise refuse("bag_required") from None
    return {"bag": bean_facts(bean)}


def question_facts(question: dict[str, Any]) -> dict[str, Any]:
    return {
        "brew_id": question["brew_id"], "recipe": question["recipe"], "bag": question["bag"],
        "changed_from_recipe": question.get("changes") or [],
        "cups": len(question.get("brew_ids") or [question["brew_id"]]),
        # What the person was told to notice in it, when anything.
        "focus": focus_text(question),
    }


def _waiting_for_an_answer(lab: CoffeeLab) -> list[dict[str, Any]]:
    """The cups an answer could be about: each open question, and the one being
    asked what was wrong with it."""
    asked = lab.issue_question
    return [*lab.rating_questions, *([asked] if asked else [])]


async def rate_brew(lab: CoffeeLab, args: dict[str, Any]) -> dict[str, Any]:
    """What someone said about a brew: a verdict, how it tasted, what to change.

    Only what was said is written; nothing is filled in on their behalf.
    """
    tasting = {k: str(args[k]).strip().lower() for k in TASTE_SCALES if args.get(k)}
    tasting |= {k: str(args[k]).strip() for k in TASTE_NOTES if args.get(k)}
    next_change = str(args["next_change"]).strip() if args.get("next_change") else None
    issue = args.get("issue")
    if not (args.get("verdict") or tasting or next_change or issue):
        raise refuse("rate_brew_empty")
    if not args.get("brew_id") and len(waiting := _waiting_for_an_answer(lab)) > 1:
        from ..community import hub_text

        # Which cup was meant is for the person to say, not a guess.
        # Names short, and the ids apart: a message's values are cut at 200.
        raise refuse(
            "rate_brew_which",
            brews="; ".join(f"{n}. " + ", ".join(
                filter(None, (hub_text(q.get(key), 20) for key in ("recipe", "bag"))))
                for n, q in enumerate(waiting, 1)),
            ids="; ".join(f"{n}. {q['brew_id']}" for n, q in enumerate(waiting, 1)),
        )
    try:
        brew = await lab.async_rate(
            verdict=args.get("verdict"), brew_id=args.get("brew_id"),
            tasting=tasting or None, next_change=next_change, issue=issue,
        )
    except UnknownBrew:
        raise refuse("brew_not_found", brew=args.get("brew_id") or "") from None
    facts = {"brew": _brew_facts(brew, {})}
    if issue and issue != "none":
        # What the answer set for next time; none when nothing is left to move.
        facts["next_change"] = brew.next_change or None
    return facts


def _brew_facts(brew: Brew, names: dict[str, str]) -> dict[str, Any]:
    when = brew.brewed_at or None
    if when and (parsed := dt_util.parse_datetime(when)) is not None:
        when = dt_util.as_local(parsed).isoformat(timespec="minutes")
    facts = {
        "brewed_at": when,
        "recipe": brew.recipe,
        "bag": names.get(brew.bean_id) if brew.bean_id else None,
        "dose_g": brew.dose_g,
        "brewer": brew.brewer,
        "dripper": brew.dripper,
        "outcome": brew.outcome,
        "water_ml": brew.water_ml,
        # How it was brewed — grind, ratio, temperature_c, flow_rate, and
        # duration_s from the first pour to the end — as the record holds it.
        **brew.settings,
    }
    if brew.review is not None:
        facts["needs_review"] = {"reason": brew.review.reason, **brew.review.detail}
    if brew.rating is not None:
        facts["verdict"] = VERDICT_OF.get(brew.rating)
    if brew.tasting:
        facts["tasting"] = dict(brew.tasting)
    if brew.next_change:
        facts["next_change"] = brew.next_change
    facts["id"] = brew.id
    return {k: v for k, v in facts.items() if v is not None}


async def brew_history(lab: CoffeeLab, args: dict[str, Any]) -> dict[str, Any]:
    """What was brewed, newest first, with the bag it came from."""
    since = args.get("since")
    if days := args.get("days"):
        since = dt_util.now() - timedelta(days=int(days))
    brews = await lab.store.async_list_brews(
        since=since, until=args.get("until"), limit=int(args.get("limit") or DEFAULT_BREW_HISTORY)
    )
    names = {b.id: b.name for b in await lab.store.async_list_beans(selectable_only=False)}
    return {"brews": [_brew_facts(b, names) for b in brews]}


def _totals_facts(totals: Totals) -> dict[str, Any]:
    return {
        "brews": totals.brews,
        "coffee_g": totals.coffee_g,
        "water_ml": totals.water_ml if totals.brews_with_water else None,
        "by_brewer": dict(totals.by_brewer),
    }


async def todays_cup(lab: CoffeeLab, args: dict[str, Any]) -> dict[str, Any]:
    """The cup to brew next — bag, recipe, dose — and the reasons it was chosen."""
    cup = getattr(lab, "todays_cup", None)
    pick = cup.pick if cup is not None else None
    if pick is None:
        return {"todays_cup": None}
    facts = {"bag": pick.bag, "bag_id": pick.bag_id, "recipe": pick.recipe,
             "source": pick.recipe_source, "hub_id": pick.hub_id, "drink": pick.drink,
             "dose_g": pick.dose_g, "reasons": list(pick.reasons),
             # Whether the dashboard offers it now: not once the day's coffee
             # is brewed, nor before the usual time. Asked for, it is answered anyway.
             "due": cup.due() if callable(getattr(cup, "due", None)) else None}
    return {"todays_cup": {k: v for k, v in facts.items() if v is not None}}


_RECIPE_SOURCES = ("rated_again", "brewed_with_bag", "like_this_coffee", "community")


def _picks(lab: CoffeeLab) -> list[Any]:
    """Every cup today's cup has on offer, best first; none before its first refresh."""
    cup = getattr(lab, "todays_cup", None)
    return list(getattr(cup, "picks", None) or [])


async def _open_coffee(lab: CoffeeLab) -> dict[str, Bean]:
    beans = await lab.store.async_list_beans(selectable_only=False)
    return {b.id: b for b in beans if b.kind == "coffee" and b.status == "open"}


async def open_bags(lab: CoffeeLab, args: dict[str, Any]) -> dict[str, Any]:
    """The open coffee bags a cup can be brewed from, in today's cup's order.

    A bag today's cup offers alone, with no recipe for the current drink, is left out:
    bag_recipes would have nothing to offer for it.
    """
    opened = await _open_coffee(lab)
    seen: list[str] = []
    for pick in _picks(lab):
        if pick.recipe and pick.bag_id in opened and pick.bag_id not in seen:
            seen.append(pick.bag_id)
    return {"bags": [{"bean_id": i, "name": opened[i].name} for i in seen]}


async def bag_recipes(lab: CoffeeLab, args: dict[str, Any]) -> dict[str, Any]:
    """An open bag's recipes with the dose for each, in the order today's cup offers them."""
    opened = await _open_coffee(lab)
    bean_id = args.get("bean_id")
    if bean_id is None:
        name = str(args.get("bean") or "")
        matches = [b.id for b in opened.values() if b.name.casefold() == name.casefold()]
        if len(matches) > 1:
            raise refuse("bag_ambiguous", name=name)
        bean_id = matches[0] if matches else None
        if bean_id is None:
            raise refuse("bag_not_open", bag=name)
    if bean_id not in opened:
        raise refuse("bag_not_open", bag=str(bean_id))
    recipes = []
    for pick in _picks(lab):
        if pick.bag_id != bean_id or not pick.recipe:
            continue
        source = next((r for r in pick.reasons if r in _RECIPE_SOURCES), None)
        recipes.append({"recipe": pick.recipe, "dose": float(pick.dose_g), "source": source})
    return {"recipes": recipes}


async def stats(lab: CoffeeLab, args: dict[str, Any]) -> dict[str, Any]:
    period = args.get("period") or DEFAULT_STATS_PERIOD
    if period not in PERIODS:
        raise refuse("value_not_accepted", argument="period", accepted=", ".join(PERIODS))
    report = await lab.async_stats(period)
    return {
        "period": period,
        **_totals_facts(report.now),
        "previous_period": _totals_facts(report.before),
        "change_in_brews": report.change_in_brews,
        # How this period's cups were made: days brewed, the usual dose for
        # hot and iced, the coffee and recipe reached for most, the verdicts.
        "habits": report.habits,
    }


# ── Changing ─────────────────────────────────────────────────────────────────


async def set_active_bean(lab: CoffeeLab, args: dict[str, Any]) -> dict[str, Any]:
    bean = await resolve_bean(lab, args, in_use=True)
    await lab.async_select(bean.id)
    return {"active_bag": bean_facts(bean)}


async def consume(lab: CoffeeLab, args: dict[str, Any]) -> dict[str, Any]:
    """Coffee used by a brewer other than the xBloom — a V60, say.

    An xBloom brew counts itself when it completes; reporting it here too
    would take its coffee twice.
    """
    brewer = args.get("brewer")
    # Kept as a select option in Notion, which refuses a comma; a name it
    # refuses would wait in the queue to be saved and never be.
    if brewer is not None and ("," in str(brewer) or len(str(brewer)) > 100):
        raise refuse("brewer_invalid")
    bean_id, bean = await _bag_for_counting(lab, args)
    # Taken from a tea or an xPod box, it draws from that, not from a bag.
    kind = getattr(bean, "kind", "coffee")
    result = await lab.async_consume(
        bean_id=bean_id, grams=args["grams"], cup_type=CUP_OF_KIND.get(kind),
        xpod_id=bean_id if kind == "xpod" else None, tea_id=bean_id if kind == "tea" else None,
        # No brewer named is recorded as none, never as the xBloom.
        brewer=args.get("brewer"), recipe_source=args.get("source"),
    )
    return _consumption_facts(result, bean)


async def start_tracking(lab: CoffeeLab, args: dict[str, Any]) -> dict[str, Any]:
    """Count a bag down from an amount someone measured — never an estimate."""
    bean = await resolve_bean(lab, args)
    if bean.kind == "xpod":
        if args.get("pods") is None:
            raise refuse("missing_arguments", action="start_tracking", arguments="pods")
        return {"bag": bean_facts(await lab.async_start_tracking(bean.id, pods=int(args["pods"])))}
    if args.get("grams") is None:
        raise refuse("missing_arguments", action="start_tracking", arguments="grams")
    return {"bag": bean_facts(await lab.async_start_tracking(bean.id, float(args["grams"])))}


async def finish_bag(lab: CoffeeLab, args: dict[str, Any]) -> dict[str, Any]:
    bean = await resolve_bean(lab, args, in_use=True)
    if (why := CoffeeLab.finish_refusal(bean)) is not None:
        raise refuse(
            why, name=bean.name, remaining_g=f"{bean.remaining_g or 0:g}", pods=bean.pods_left or 0,
        )
    finished = await lab.async_finish(bean.id)
    # Its brews stay in the record; the amount it showed stays as it was.
    return {"finished": bean_facts(finished)}


def is_product_link(value: Any) -> bool:
    """Empty, or a web link: what a bag's shop page may be."""
    link = str(value or "").strip()
    # What the dashboard can show as a link: nothing that would end it early.
    return not link or re.match(r"https?://[^\s()<>]+$", link) is not None


def product_link(value: Any) -> str:
    """A shop's page as given, or "" to clear it; anything but a web link is refused."""
    if not is_product_link(value):
        raise refuse("not_a_link", argument="product_url")
    return str(value or "").strip()


def _bag_values(args: dict[str, Any]) -> dict[str, Any]:
    values = {key: args[key] for key in (*DESCRIPTIVE, *ORIGIN) if args.get(key) is not None}
    if args.get("product_url") is not None:
        values["product_url"] = product_link(args["product_url"])
    for key in ("bag_size_g", "status", "kind"):
        if args.get(key) is not None:
            values[key] = args[key]
    return values


async def in_hub_words(lab: CoffeeLab, values: dict[str, Any]) -> dict[str, Any]:
    """Rewrite a bag's country, process, variety and roast to the hub's names, in place.

    A variety may be several, comma-separated, and each is checked. Returns
    what the caller should hear: `not_on_hub`, the names the hub does not list
    (kept as typed), and `unchecked`, the fields the hub could not be asked
    about.
    """
    names, not_on_hub, unchecked = lab.hub_names, {}, []
    for field in HUB_FIELDS:
        text = str(values.get(field) or "").strip()
        if not text or names is None:
            continue
        if unchecked:
            # The hub did not answer for one field: it is not waited on again.
            unchecked.append(field)
            continue
        parts = [p.strip() for p in text.split(",") if p.strip()] if field == "varietal" else [text]
        try:
            canonical = [await names.async_canonical(field, p) for p in parts]
        except (XBloomAPIError, aiohttp.ClientError, TimeoutError):
            unchecked.append(field)
            continue
        values[field] = ", ".join(c or p for c, p in zip(canonical, parts))
        if missing := [p for c, p in zip(canonical, parts) if not c]:
            not_on_hub[field] = ", ".join(missing)
    return {k: v for k, v in (("not_on_hub", not_on_hub), ("unchecked", unchecked)) if v}


async def add_bean(lab: CoffeeLab, args: dict[str, Any]) -> dict[str, Any]:
    """A new bag. Given how much is in it, it is counted down from there."""
    values = {"status": "unopened", **_bag_values(args)}
    if values.get("kind") == "xpod":
        # A box of xPods is counted in pods.
        if args.get("pods") is not None:
            values.update(tracked=True, pods_left=int(args["pods"]))
    elif args.get("remaining_g") is not None:
        values.update(tracked=True, remaining_g=float(args["remaining_g"]))
    # The hub names coffee's countries and processes; a tea's are its own.
    check_altitude(values.get("altitude_m"), values.get("altitude_max_m"))
    checked = await in_hub_words(lab, values) if values.get("kind") != "tea" else {}
    name = str(args["name"]).strip()
    # The bags already under this name: the same coffee bought again, which
    # keeps its name. Read before the new bag joins them.
    same_name = [
        {"id": b.id, "status": b.status, "roast_date": b.roast_date or None}
        for b in await lab.store.async_list_beans()
        if b.name.strip().casefold() == name.casefold()
    ]
    bean = await lab.store.async_add_bean(name=name, **values)
    lab.on_change()
    return {"added": bean_facts(bean), **({"same_name": same_name} if same_name else {}), **checked}


def altitude_range_wrong(low: float | None, high: float | None) -> bool:
    """Whether a range's top is below its bottom."""
    return low is not None and high is not None and float(high) < float(low)


def check_altitude(low: float | None, high: float | None) -> None:
    if altitude_range_wrong(low, high):
        raise refuse("altitude_range", low=f"{float(low):g}", high=f"{float(high):g}")


def kind_changes(bean: Bean, kind: str | None) -> dict[str, Any]:
    """What an item's amount becomes when its kind changes.

    A box is counted in pods and a bag or tea in grams, so moving between the
    two leaves no amount: the item is untracked until one is given. Between
    coffee and tea the grams still hold.
    """
    if not kind or kind == bean.kind or "xpod" not in (kind, bean.kind):
        return {}
    return {"tracked": False, "remaining_g": None, "pods_left": None}


async def update_bean(lab: CoffeeLab, args: dict[str, Any]) -> dict[str, Any]:
    """Correct a bag's details. Its amount changes through start_tracking."""
    bean = await resolve_bean(lab, args, selectable_only=False)
    changes = _bag_values(args)
    if args.get("new_name"):
        changes["name"] = str(args["new_name"]).strip()
    changes.update(kind_changes(bean, changes.get("kind")))
    check_altitude(changes.get("altitude_m", bean.altitude_m),
                   changes.get("altitude_max_m", bean.altitude_max_m))
    # The hub names coffee's countries and processes; a tea's are its own.
    checked = await in_hub_words(lab, changes) if changes.get("kind", bean.kind) != "tea" else {}
    updated = await lab.store.async_update_bean(bean.id, **changes)
    lab.on_change()
    return {"updated": bean_facts(updated), **checked}


async def record_manual_brew(lab: CoffeeLab, args: dict[str, Any]) -> dict[str, Any]:
    """The dashboard's dose and brewer, against the active bag.

    Each press is its own brew, so two presses are two brews.
    """
    if lab.manual_dose_g is None:
        raise refuse("manual_dose_required")
    # The bag in use is known here even when the store cannot be reached.
    if lab.active_bean_id is None:
        raise refuse("bag_required")
    try:
        bean = await lab.async_active_bean()
    except STORE_UNREACHABLE:
        bean = None
    else:
        if bean is None:  # finished or removed since it was chosen
            raise refuse("bag_required")
    result = await lab.async_consume(
        bean_id=bean.id if bean else lab.active_bean_id,
        grams=lab.manual_dose_g, run_id=f"manual-{uuid.uuid4().hex}",
        # `other` is recorded as no brewer, which the stats count as other.
        brewer=lab.manual_brewer if lab.manual_brewer != OTHER_BREWER else None,
        recipe_source="dashboard",
    )
    return _consumption_facts(result, bean)
