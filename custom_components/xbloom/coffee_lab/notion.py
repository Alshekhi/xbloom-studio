"""Coffee Lab in Notion: the Coffee Beans and Brews databases.

Chosen instead of Home Assistant's own storage, never beside it: one store per
install, never mirrored. Set up with an internal integration token and one page
shared with that integration; the two databases are found inside the page, or
created there with every field Coffee Lab uses. Fields Coffee Lab does not use —
tasting notes, ratings — are left to whoever fills them in.

Everything is addressed by page id: two bags of one coffee are two pages.

Calls use Home Assistant's own HTTP session and time out, because this code
runs inside Home Assistant: a call that hung would hold up whatever waited on
it.
"""
from __future__ import annotations

from homeassistant.util import dt as dt_util

import asyncio
import json
import logging
import random
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

import aiohttp

from ..tool_common import fail
from .models import TASTE_SCALES, REVIEW_REASONS, SELECTABLE, Bean, Brew, Review
from .reread import is_patient, patient
from .stats import moment
from ..const import DOMAIN
from .store import StoreRefused, UnknownBrew, CoffeeLabStore, UnknownBean, _check_changes

_LOGGER = logging.getLogger(__name__)

API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
TIMEOUT = aiohttp.ClientTimeout(total=15)
# Notion takes about three database queries a second from one integration, and
# answers 429 with how long to wait past that. So reads that only refresh what
# is shown (reread.patient) go out a few at a time, and one told to wait does,
# up to this many seconds in all.
CALLS_AT_ONCE = 3
WAIT_MAX_S = 30

BEANS_TITLE = "Coffee Beans"
BREWS_TITLE = "Brews"

# The fields Coffee Lab reads and writes, and their Notion types. A database
# found in the page must have each of them; one created there gets exactly
# these (and the relation between the two).
BEAN_FIELDS = {
    "Bean": "title", "Status": "select", "Remaining g": "number",
    "Bag Size g": "number", "Inventory Tracking": "select", "Roaster": "rich_text",
    "Country": "rich_text", "Region": "rich_text", "Process": "select",
    "Roaster Notes": "rich_text", "Opened Date": "date", "Finished Date": "date",
}
BREW_FIELDS = {
    "Brew": "title", "Brewed At": "date", "Dose g": "number", "Brewer": "select",
    "Dripper": "select", "Bean": "relation", "Recipe": "rich_text",
    "Needs Review": "checkbox", "Outcome": "select", "Grind": "rich_text",
    "Ratio": "number", "Water g": "number", "Temperature C": "number",
    "Flow Rate": "number", "Total Time sec": "number",
    "Review Reason": "select", "Run ID": "rich_text",
}

# Notion's option names for the store-neutral values, both ways.
STATUS = {"unopened": "Unopened", "open": "Open", "finished": "Finished", "archived": "Archived"}
TRACKING = {True: "Tracked", False: "Untracked"}
OUTCOME = {"confirmed": "Confirmed", "presumed": "Presumed", "stopped": "Stopped"}
# Cup labels from spec, onto the dripper options the database has used.
DRIPPER = {"xPod": "XPod", "Omni dripper": "Omni", "Other": "Other", "Tea": "Tea"}
# A brew with no brewer is written as Other, and Other reads back as none.
OTHER = "Other"

SETTINGS = {
    "grind": "Grind", "ratio": "Ratio", "temperature_c": "Temperature C",
    "flow_rate": "Flow Rate", "duration_s": "Total Time sec",
    "first_pour_c": "First Pour C",
}
# Added to the database by the first brew that has one. A brew is recorded
# without it when the column cannot be added or written.
FIRST_POUR_COLUMN = SETTINGS["first_pour_c"]

# How a brew was, onto the Brews database's columns. None of them is needed
# to set Coffee Lab up: a column a database lacks is added the first time a
# brew is rated (`_ensure_columns`), so an older database keeps working.
RATING = "Rating"
BUY_AGAIN_COLUMN = "Buy Again"
# An item's kind and an xPod box's pods. Added to the database the first time
# one is written, so an older database needs nothing.
KIND_COLUMN, PODS_COLUMN, POD_ID_COLUMN = "Kind", "Pods Left", "Pod ID"
KIND = {"coffee": "Coffee", "xpod": "xPod", "tea": "Tea"}
# A bag's varieties (a multi-select, one option each) and roast, added the
# same way the first time one is written.
VARIETAL_COLUMN, ROAST_COLUMN = "Variety", "Roast"
# Where and when a bag's coffee was made, added the same way.
ROAST_DATE_COLUMN, PRODUCER_COLUMN, ALTITUDE_COLUMN = "Roast Date", "Producer", "Altitude m"
ALTITUDE_MAX_COLUMN = "Altitude Max m"
PRODUCT_URL_COLUMN = "Product URL"
# A Notion page id: 32 hex digits, with or without its dashes.
_PAGE_ID = re.compile(r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}")
NEXT_CHANGE = "Next Change"
TASTE_COLUMNS = {
    "body": "Body", "acidity": "Acidity", "sweetness": "Sweetness", "clarity": "Clarity",
    "hot_notes": "Hot Notes", "warm_notes": "Warm Notes", "cool_notes": "Cool Notes",
    "overall_notes": "Overall Notes", "finish": "Finish",
}


# Answers worth waiting out: a conflict, a rate limit, Notion itself failing.
# Any other answer is a refusal that will not change on its own.
TRANSIENT = {409, 429, 500, 502, 503, 504, 529}
# Of those, the ones that say when to send the call again.
LIMITED = {429, 529}


class NotionError(Exception):
    """Notion refused or could not be reached; its message names what."""

    def __init__(self, status: int | None, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.status = status
        # Seconds Notion asked to be left alone for; None when it did not.
        self.retry_after = retry_after


def _retry_after(status: int, headers: Any) -> float | None:
    if status not in LIMITED:
        return None
    try:
        return max(float(headers.get("Retry-After")), 0.0)
    except (TypeError, ValueError):
        return None


@dataclass
class NotionClient:
    session: aiohttp.ClientSession
    token: str
    _slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(CALLS_AT_ONCE))
    # Until when Notion asked for no calls, on the event loop's clock, and the
    # answer that said so.
    _resume_at: float = 0.0
    _limited: NotionError | None = None

    async def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict:
        """One call. A patient read is sent again when Notion asks to wait;
        anything else goes out at once and says what Notion answered."""
        clock = asyncio.get_running_loop().time
        if not is_patient() or not (method == "GET" or path.endswith("/query")):
            try:
                return await self._send(method, path, body)
            except NotionError as err:
                self._note_limit(err, clock())
                raise
        deadline = clock() + WAIT_MAX_S
        while True:
            if (pause := self._resume_at - clock()) > 0:
                if self._limited is not None and self._resume_at > deadline:
                    raise NotionError(self._limited.status, str(self._limited), self._limited.retry_after)
                # Not all at the same instant once the wait is over.
                await asyncio.sleep(pause + random.uniform(0, 0.25))
                continue
            async with self._slots:
                if self._resume_at > clock():
                    continue
                try:
                    return await self._send(method, path, body)
                except NotionError as err:
                    self._note_limit(err, clock())
                    if err.retry_after is None or clock() >= deadline:
                        raise

    def _note_limit(self, err: NotionError, now: float) -> None:
        """Hold the patient reads back for as long as Notion asked."""
        if err.retry_after is not None:
            # A wait of 0 would be asked again at once, and refused again.
            self._resume_at = max(self._resume_at, now + max(err.retry_after, 1.0))
            self._limited = err

    async def _send(self, method: str, path: str, body: dict[str, Any] | None) -> dict:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        }
        try:
            async with self.session.request(
                method, f"{API}{path}", headers=headers, json=body, timeout=TIMEOUT
            ) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    # Notion's message names the property or permission at
                    # fault, which is the whole diagnosis for most failures.
                    raise NotionError(resp.status, text[:300], _retry_after(resp.status, resp.headers))
                return dict(await resp.json()) if text else {}
        except (aiohttp.ClientError, TimeoutError) as err:
            raise NotionError(None, str(err) or type(err).__name__) from err

    async def query(self, database_id: str, body: dict[str, Any], limit: int | None = None) -> list[dict]:
        """Every page the query matches, following Notion's cursor."""
        body = {**body, "page_size": min(limit or 100, 100)}
        pages: list[dict] = []
        while True:
            res = await self.call("POST", f"/databases/{database_id}/query", body)
            pages.extend(res.get("results", []))
            if limit is not None and len(pages) >= limit:
                return pages[:limit]
            if not res.get("has_more") or not res.get("next_cursor"):
                return pages
            body = {**body, "start_cursor": res["next_cursor"]}


# ── Reading and writing property values ─────────────────────────────────────


def _plain(prop: dict | None) -> str:
    parts = (prop or {}).get("title") or (prop or {}).get("rich_text") or []
    return "".join(p.get("plain_text", "") for p in parts)


def _select(prop: dict | None) -> str | None:
    return ((prop or {}).get("select") or {}).get("name")


def _int(value: float | None) -> int | None:
    return None if value is None else int(value)


def _number(prop: dict | None) -> float | None:
    value = (prop or {}).get("number")
    return float(value) if isinstance(value, (int, float)) else None


def _date(prop: dict | None) -> str:
    return (((prop or {}).get("date")) or {}).get("start") or ""


def _text(value: str) -> dict:
    return {"rich_text": [{"text": {"content": value}}]} if value else {"rich_text": []}


def _choice(value: str | None) -> dict:
    return {"select": {"name": value} if value else None}


def _same_type(column: str, found: str | None, wanted: str) -> None:
    """Refuse a column that exists as another type: writing would change it.

    Notion turns a column into the type a write asks for, and what the
    column held is lost in the change; a column added by hand under one of
    these names is left as it is.
    """
    if found is not None and found != wanted:
        raise StoreRefused(
            translation_domain=DOMAIN, translation_key="notion_column_type",
            translation_placeholders={"column": column, "type": found},
        )


def _one_option(value: Any) -> str | None:
    """Typed text as one select option: Notion refuses a comma in one."""
    text = " / ".join(p.strip() for p in str(value or "").split(",") if p.strip())
    return text or None


def bean_from_page(page: dict) -> Bean:
    props = page.get("properties") or {}
    status = {v: k for k, v in STATUS.items()}.get(_select(props.get("Status")) or "", "unopened")
    return Bean(
        id=str(page.get("id", "")),
        name=_plain(props.get("Bean")),
        status=status,
        remaining_g=_number(props.get("Remaining g")),
        bag_size_g=_number(props.get("Bag Size g")),
        # Absent means untracked: a balance nobody established is not
        # counted down from a default.
        tracked=_select(props.get("Inventory Tracking")) == TRACKING[True],
        roaster=_plain(props.get("Roaster")),
        country=_plain(props.get("Country")),
        region=_plain(props.get("Region")),
        process=_select(props.get("Process")) or "",
        varietal=", ".join(
            o.get("name", "") for o in (props.get(VARIETAL_COLUMN) or {}).get("multi_select") or []
        ),
        roast=_select(props.get(ROAST_COLUMN)) or "",
        roaster_notes=_plain(props.get("Roaster Notes")),
        roast_date=_date(props.get(ROAST_DATE_COLUMN)),
        producer=_plain(props.get(PRODUCER_COLUMN)),
        product_url=(props.get(PRODUCT_URL_COLUMN) or {}).get("url") or "",
        altitude_m=_number(props.get(ALTITUDE_COLUMN)),
        altitude_max_m=_number(props.get(ALTITUDE_MAX_COLUMN)),
        opened_on=_date(props.get("Opened Date")),
        finished_on=_date(props.get("Finished Date")),
        buy_again=(_select(props.get(BUY_AGAIN_COLUMN)) or "").lower(),
        # No Kind is a bag of coffee: every item before kinds existed was one.
        kind={v: k for k, v in KIND.items()}.get(_select(props.get(KIND_COLUMN)) or "", "coffee"),
        pods_left=_int(_number(props.get(PODS_COLUMN))),
        pod_id=_plain(props.get(POD_ID_COLUMN)),
    )


def bean_properties(values: dict[str, Any]) -> dict[str, Any]:
    """The Notion properties for the bag fields in `values`."""
    out: dict[str, Any] = {}
    for key, value in values.items():
        if key == "name":
            out["Bean"] = {"title": [{"text": {"content": value}}]}
        elif key == "status":
            out["Status"] = _choice(STATUS[value])
        elif key == "tracked":
            out["Inventory Tracking"] = _choice(TRACKING[bool(value)])
        elif key in ("remaining_g", "bag_size_g"):
            out["Remaining g" if key == "remaining_g" else "Bag Size g"] = {"number": value}
        elif key == "process":
            out["Process"] = _choice(_one_option(value))
        elif key == "roast":
            out[ROAST_COLUMN] = _choice(_one_option(value))
        elif key == "varietal":
            # Notion refuses a comma in an option, and commas are what
            # separate a bag's varieties.
            out[VARIETAL_COLUMN] = {"multi_select": [
                {"name": part.strip()} for part in str(value or "").split(",") if part.strip()
            ]}
        elif key == "buy_again":
            # Added to the database with its option the first time it is
            # written (`_ensure_options`), so an older database needs nothing.
            out[BUY_AGAIN_COLUMN] = _choice(value.capitalize() if value else None)
        elif key == "kind":
            out[KIND_COLUMN] = _choice(KIND[value])
        elif key == "pods_left":
            out[PODS_COLUMN] = {"number": value}
        elif key == "pod_id":
            out[POD_ID_COLUMN] = _text(value or "")
        elif key in ("opened_on", "finished_on", "roast_date"):
            label = {"opened_on": "Opened Date", "finished_on": "Finished Date",
                     "roast_date": ROAST_DATE_COLUMN}[key]
            out[label] = {"date": {"start": value} if value else None}
        elif key in ("altitude_m", "altitude_max_m"):
            out[ALTITUDE_COLUMN if key == "altitude_m" else ALTITUDE_MAX_COLUMN] = {"number": value}
        elif key == "product_url":
            out[PRODUCT_URL_COLUMN] = {"url": value or None}
        else:
            label = {"roaster": "Roaster", "country": "Country", "region": "Region",
                     "roaster_notes": "Roaster Notes", "producer": PRODUCER_COLUMN}[key]
            out[label] = _text(value or "")
    return out


def brew_from_page(page: dict) -> Brew:
    props = page.get("properties") or {}
    brewer = _select(props.get("Brewer"))
    dripper = _select(props.get("Dripper"))
    relation = (props.get("Bean") or {}).get("relation") or []
    settings = {key: _number(props.get(name)) for key, name in SETTINGS.items() if key != "grind"}
    grind = _plain(props.get("Grind"))
    if grind:
        settings["grind"] = grind
    return Brew(
        id=str(page.get("id", "")),
        brewed_at=_date(props.get("Brewed At")),
        recorded_at=str(page.get("created_time") or ""),
        dose_g=_number(props.get("Dose g")),
        brewer=None if brewer in (None, OTHER) else brewer,
        bean_id=str(relation[0]["id"]) if relation else None,
        water_ml=_number(props.get("Water g")),
        dripper={v: k for k, v in DRIPPER.items()}.get(dripper or "", dripper),
        recipe=_plain(props.get("Recipe")) or None,
        # A brew stopped before Outcome said so is told by its review reason,
        # which stays when Needs Review is unticked.
        outcome={v: k for k, v in OUTCOME.items()}.get(_select(props.get("Outcome")) or "") or (
            "stopped" if _select(props.get("Review Reason")) == "stopped_after_grinding" else None),
        settings={k: v for k, v in settings.items() if v is not None},
        run_id=_plain(props.get("Run ID")) or None,
        review=(
            Review(_select(props.get("Review Reason")) or "needs_review")
            if (props.get("Needs Review") or {}).get("checkbox") else None
        ),
        rating=int(r) if (r := _number(props.get(RATING))) is not None else None,
        tasting={
            key: value for key, name in TASTE_COLUMNS.items()
            if (value := (
                (_select(props.get(name)) or "").lower() if key in TASTE_SCALES
                else _plain(props.get(name))
            ))
        },
        next_change=_plain(props.get(NEXT_CHANGE)),
    )


def rating_properties(
    rating: int | None, tasting: dict[str, str] | None, next_change: str | None,
) -> dict[str, Any]:
    """What is said about a brew, as the columns it is written to."""
    props: dict[str, Any] = {}
    if rating is not None:
        props[RATING] = {"number": rating}
    for key, value in (tasting or {}).items():
        name = TASTE_COLUMNS[key]
        props[name] = _choice(value.capitalize()) if key in TASTE_SCALES else _text(value)
    if next_change is not None:
        props[NEXT_CHANGE] = _text(next_change)
    return props


def brew_properties(brew: Brew) -> dict[str, Any]:
    props: dict[str, Any] = {
        # The recipe, else the brewer: something a person can tell rows by.
        "Brew": {"title": [{"text": {"content": brew.recipe or brew.brewer or ""}}]},
        "Brewed At": {"date": {"start": brew.brewed_at}},
        "Dose g": {"number": brew.dose_g},
        "Brewer": _choice(brew.brewer or OTHER),
    }
    if brew.bean_id:
        props["Bean"] = {"relation": [{"id": brew.bean_id}]}
    if brew.recipe:
        props["Recipe"] = _text(brew.recipe)
    if brew.dripper:
        props["Dripper"] = _choice(DRIPPER.get(brew.dripper, OTHER))
    if brew.outcome in OUTCOME:
        props["Outcome"] = _choice(OUTCOME[brew.outcome])
    if brew.review is not None:
        # Only when there is something to say, so the column filters well.
        props["Needs Review"] = {"checkbox": True}
        props["Review Reason"] = _choice(brew.review.reason)
    if brew.run_id:
        props["Run ID"] = _text(brew.run_id)
    if brew.water_ml is not None:
        props["Water g"] = {"number": brew.water_ml}
    for key, name in SETTINGS.items():
        value = brew.settings.get(key)
        if value is None:
            continue
        props[name] = _text(str(value)) if key == "grind" else {"number": float(value)}
    return props


# ── Finding or creating the two databases ───────────────────────────────────


@dataclass(frozen=True)
class Databases:
    beans: str
    brews: str


class SetupProblem(Exception):
    """Why the page cannot hold Coffee Lab, as a form error and its details."""

    def __init__(self, error: str, detail: str = "") -> None:
        super().__init__(error)
        self.error = error
        self.detail = detail


def page_id_from(text: str) -> str:
    """A page id from an id or a Notion URL, dashes or not."""
    tail = text.strip().rstrip("/").split("/")[-1].split("?")[0].split("#")[0]
    hexes = "".join(c for c in tail[-36:] if c in "0123456789abcdefABCDEF")
    return hexes[-32:].lower() if len(hexes) >= 32 else ""


def _missing(schema: dict[str, Any], wanted: dict[str, str]) -> list[str]:
    """Fields absent, or of the wrong type, as `Name (type)`."""
    return [
        f"{name} ({kind})" for name, kind in wanted.items()
        if (schema.get(name) or {}).get("type") != kind
    ]


async def _children(client: NotionClient, block_id: str) -> list[dict]:
    blocks: list[dict] = []
    path = f"/blocks/{block_id}/children?page_size=100"
    while True:
        res = await client.call("GET", path)
        blocks.extend(res.get("results", []))
        if not res.get("has_more"):
            return blocks
        path = f"/blocks/{block_id}/children?page_size=100&start_cursor={res['next_cursor']}"


async def _databases_in(client: NotionClient, page_id: str) -> list[dict]:
    """The page's databases, including those inside columns or toggles.

    A database laid out beside something else sits in a column block, not on
    the page itself. Sub-pages are other pages, and are not searched.
    """
    found: list[dict] = []
    pending = [page_id]
    while pending:
        for block in await _children(client, pending.pop()):
            if block.get("type") == "child_database":
                found.append(block)
            elif block.get("has_children") and block.get("type") != "child_page":
                pending.append(block["id"])
    return found


def _schema(fields: dict[str, str], relation_to: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, kind in fields.items():
        if kind == "relation":
            out[name] = {"relation": {"database_id": relation_to, "single_property": {}}}
        elif kind == "select":
            options = {
                "Status": list(STATUS.values()), "Inventory Tracking": list(TRACKING.values()),
                "Outcome": list(OUTCOME.values()), "Dripper": list(DRIPPER.values()),
                "Brewer": [OTHER], "Review Reason": list(REVIEW_REASONS),
            }.get(name, [])
            out[name] = {"select": {"options": [{"name": o} for o in options]}}
        else:
            out[name] = {kind: {}}
    return out


async def async_find_or_create(client: NotionClient, page_id: str) -> Databases:
    """The page's Coffee Beans and Brews, created if the page has neither.

    Both present: used, once every field is checked. One present without the
    other, or a title held by two databases: refused, never guessed.
    """
    try:
        blocks = await _databases_in(client, page_id)
    except NotionError as err:
        if err.status == 401:
            raise SetupProblem("notion_auth") from err
        if err.status in (403, 404):
            raise SetupProblem("notion_page") from err
        raise SetupProblem("notion_unreachable", str(err)) from err
    found: dict[str, list[str]] = {BEANS_TITLE: [], BREWS_TITLE: []}
    for block in blocks:
        title = (block.get("child_database") or {}).get("title")
        if block.get("type") == "child_database" and title in found:
            found[title].append(block["id"])
    if any(len(ids) > 1 for ids in found.values()):
        raise SetupProblem("notion_duplicate", ", ".join(t for t, ids in found.items() if len(ids) > 1))
    beans, brews = found[BEANS_TITLE], found[BREWS_TITLE]
    if bool(beans) != bool(brews):
        raise SetupProblem("notion_half", BEANS_TITLE if not beans else BREWS_TITLE)

    if not beans:
        parent = {"type": "page_id", "page_id": page_id}
        beans_db = await client.call("POST", "/databases", {
            "parent": parent, "title": [{"text": {"content": BEANS_TITLE}}],
            "properties": _schema(BEAN_FIELDS),
        })
        brews_db = await client.call("POST", "/databases", {
            "parent": parent, "title": [{"text": {"content": BREWS_TITLE}}],
            "properties": _schema(BREW_FIELDS, relation_to=beans_db["id"]),
        })
        return Databases(beans_db["id"], brews_db["id"])

    problems = []
    for db_id, wanted, title in ((beans[0], BEAN_FIELDS, BEANS_TITLE), (brews[0], BREW_FIELDS, BREWS_TITLE)):
        schema = (await client.call("GET", f"/databases/{db_id}")).get("properties") or {}
        if missing := _missing(schema, wanted):
            problems.append(f"{title}: {', '.join(missing)}")
    if problems:
        raise SetupProblem("notion_fields", "; ".join(problems))
    return Databases(beans[0], brews[0])


# ── The store ────────────────────────────────────────────────────────────────


class NotionStore(CoffeeLabStore):
    """Coffee Lab in two Notion databases."""

    remote = True

    def __init__(self, client: NotionClient, databases: Databases) -> None:
        self._client = client
        self._db = databases
        # A select option the database lacks is added before it is written:
        # Notion refuses a whole page sent an option it does not have.
        self._options: dict[tuple[str, str], set[str]] = {}
        # database id → column name → its type
        self._columns: dict[str, dict[str, str | None] | None] = {}
        self._schema_lock = asyncio.Lock()
        # Reads under way, by what they ask for.
        self._reads: dict[str, asyncio.Future] = {}

    async def _shared(self, key: str, read: Callable[[], Awaitable[Any]]) -> Any:
        """The answer of the same read already under way, or of a new one.

        One change has a dozen entities asking for the same bags at once. Only
        a read still under way is shared, never an answer kept from before,
        and never one that began before a write (`_call` forgets them), nor
        one that may wait with a reader that may not.
        """
        may_wait = is_patient()
        key = f"{may_wait} {key}"

        async def _read() -> Any:
            if not may_wait:
                return await read()
            with patient():
                return await read()

        task = self._reads.get(key)
        if task is None:
            task = self._reads[key] = asyncio.ensure_future(_read())

            def _done(done: asyncio.Future) -> None:
                if self._reads.get(key) is done:
                    del self._reads[key]
                if not done.cancelled():
                    done.exception()  # seen, even if nobody is left waiting

            task.add_done_callback(_done)
        # A reader that gives up leaves the read to the others.
        return await asyncio.shield(task)

    async def _query(self, database_id: str, body: dict[str, Any], limit: int | None = None) -> list[dict]:
        key = json.dumps([database_id, body, limit], sort_keys=True)
        return await self._shared(key, lambda: self._client.query(database_id, body, limit))

    async def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        if method == "GET":
            return await self._send(method, path, body)
        # What was being read may lack this write, whether or not its answer
        # comes back: nobody asking from here on is given it.
        self._reads.clear()
        try:
            return await self._send(method, path, body)
        finally:
            self._reads.clear()

    async def _send(self, method: str, path: str, body: dict | None) -> dict:
        try:
            return await self._client.call(method, path, body)
        except NotionError as err:
            if err.status is not None and err.status not in TRANSIENT:
                raise StoreRefused(
                    translation_domain=DOMAIN, translation_key="notion_failed",
                    translation_placeholders={"error": str(err)},
                ) from err
            raise fail("notion_failed", error=str(err)) from err

    async def _async_schema(self, database_id: str) -> dict[str, Any]:
        return (await self._call("GET", f"/databases/{database_id}")).get("properties") or {}

    async def _ensure_columns(self, database_id: str, props: dict[str, Any]) -> None:
        """Add the number, text, date and link columns `props` writes that the database lacks.

        Select columns are added by `_ensure_options` with their option.
        """
        kinds = {
            name: kind for name, value in props.items()
            for kind in ("number", "rich_text", "date", "url") if kind in value
        }
        async with self._schema_lock:
            columns = self._columns.get(database_id)
            if columns is None or any(n not in columns for n in kinds):
                # Read afresh before adding: a column added in Notion since,
                # as another type, would be turned into this one.
                columns = {n: (p or {}).get("type")
                           for n, p in (await self._async_schema(database_id)).items()}
                self._columns[database_id] = columns
            for name, kind in kinds.items():
                _same_type(name, columns.get(name), kind)
            missing = {n: k for n, k in kinds.items() if n not in columns}
            if not missing:
                return
            await self._call("PATCH", f"/databases/{database_id}", {"properties": {
                name: {kind: {}} for name, kind in missing.items()
            }})
            columns.update(missing)

    async def _ensure_options(self, database_id: str, props: dict[str, Any]) -> None:
        """Add the select and multi-select options `props` writes that the database lacks.

        A column it lacks altogether is added with them.
        """
        wanted: dict[str, tuple[str, set[str]]] = {}
        for name, value in props.items():
            if not isinstance(value, dict):
                continue
            if (value.get("select") or {}).get("name"):
                wanted[name] = ("select", {value["select"]["name"]})
            elif value.get("multi_select"):
                wanted[name] = ("multi_select", {o["name"] for o in value["multi_select"]})
        if not wanted:
            return
        async with self._schema_lock:
            if any(values - self._options.get((database_id, n), set())
                   for n, (_, values) in wanted.items()):
                # Read afresh before adding: Notion removes an option the new
                # list leaves out, from the column and from every row.
                schema = await self._async_schema(database_id)
                for name, (kind, _) in wanted.items():
                    _same_type(name, (schema.get(name) or {}).get("type"), kind)
                    options = ((schema.get(name) or {}).get(kind) or {}).get("options") or []
                    self._options[(database_id, name)] = {o["name"] for o in options}
            missing = {
                n: (kind, values - self._options[(database_id, n)])
                for n, (kind, values) in wanted.items()
                if values - self._options[(database_id, n)]
            }
            if not missing:
                return
            await self._call("PATCH", f"/databases/{database_id}", {"properties": {
                name: {kind: {"options": [
                    {"name": o} for o in sorted(self._options[(database_id, name)] | values)
                ]}} for name, (kind, values) in missing.items()
            }})
            for name, (_, values) in missing.items():
                self._options[(database_id, name)] |= values

    async def async_list_beans(self, *, selectable_only: bool = True) -> list[Bean]:
        body: dict[str, Any] = {}
        if selectable_only:
            body["filter"] = {"or": [
                {"property": "Status", "select": {"equals": STATUS[s]}} for s in SELECTABLE
            ]}
        try:
            pages = await self._query(self._db.beans, body)
        except NotionError as err:
            raise fail("notion_failed", error=str(err)) from err
        return [bean_from_page(p) for p in pages]

    async def async_get_bean(self, bean_id: str) -> Bean:
        try:
            page = await self._shared(
                f"page {bean_id}", lambda: self._client.call("GET", f"/pages/{bean_id}"))
        except NotionError as err:
            if err.status in (400, 404):
                raise UnknownBean(bean_id) from None
            raise fail("notion_failed", error=str(err)) from err
        parent = (page.get("parent") or {}).get("database_id", "").replace("-", "")
        if parent != self._db.beans.replace("-", "") or page.get("archived"):
            raise UnknownBean(bean_id)
        return bean_from_page(page)

    async def _async_add_bean(self, **values: Any) -> Bean:
        _check_changes(values)
        props = bean_properties({"status": "unopened", "tracked": False, **values})
        await self._ensure_columns(self._db.beans, props)
        await self._ensure_options(self._db.beans, props)
        page = await self._call("POST", "/pages", {
            "parent": {"database_id": self._db.beans}, "properties": props,
        })
        return bean_from_page(page)

    async def _async_update_bean(self, bean_id: str, **changes: Any) -> Bean:
        _check_changes(changes)
        props = bean_properties(changes)
        await self._ensure_columns(self._db.beans, props)
        await self._ensure_options(self._db.beans, props)
        page = await self._call("PATCH", f"/pages/{bean_id}", {"properties": props})
        return bean_from_page(page)

    async def async_list_brews(
        self, *, since: datetime | None = None, limit: int | None = None,
        bean_id: str | None = None, until: datetime | None = None,
    ) -> list[Brew]:
        body: dict[str, Any] = {"sorts": [{"property": "Brewed At", "direction": "descending"}]}
        bag = [{"property": "Bean", "relation": {"contains": bean_id}}] if bean_id is not None else []
        if since is None and until is None:
            if bag:
                body["filter"] = bag[0]
        else:
            # A day either side: a brew near midnight in UTC can be another
            # local day; the answer is trimmed exactly below. A row with no
            # Brewed At is found by when it was recorded. Built as one "or" of
            # two "and"s — Notion refuses compound filters nested deeper.
            dated = [{"property": "Brewed At", "date": {"is_not_empty": True}}]
            undated = [{"property": "Brewed At", "date": {"is_empty": True}}]
            if since is not None:
                day = (since - timedelta(days=1)).date().isoformat()
                dated.append({"property": "Brewed At", "date": {"on_or_after": day}})
                undated.append({"timestamp": "created_time", "created_time": {"on_or_after": day}})
            if until is not None:
                end = (until + timedelta(days=1)).date().isoformat()
                dated.append({"property": "Brewed At", "date": {"before": end}})
                undated.append({"timestamp": "created_time", "created_time": {"before": end}})
            body["filter"] = {"or": [{"and": bag + dated}, {"and": bag + undated}]}
        try:
            # With an end still to come, nothing lies after it and Notion can
            # take the limit; with one past, the limit is applied once the
            # answer is trimmed to it — newest first, the day after would fill it.
            ends_ahead = until is None or until >= dt_util.utcnow()
            pages = await self._query(self._db.brews, body, limit if ends_ahead else None)
        except NotionError as err:
            raise fail("notion_failed", error=str(err)) from err
        brews = [brew_from_page(p) for p in pages]
        if since is None and until is None:
            return brews
        # The query reached a day either side; the answer is exactly the window.
        zone = (since or until).tzinfo
        brews = [
            b for b in brews
            if (m := moment(b.brewed_at or b.recorded_at, zone)) is not None
            and (since is None or m >= since) and (until is None or m < until)
        ]
        return brews[:limit] if limit is not None else brews

    async def async_has_run(self, run_id: str) -> bool:
        try:
            pages = await self._client.query(self._db.brews, {
                "filter": {"property": "Run ID", "rich_text": {"equals": run_id}},
            }, limit=1)
        except NotionError as err:
            raise fail("notion_failed", error=str(err)) from err
        return bool(pages)

    async def async_rate_brew(
        self, brew_id: str, *, rating: int | None = None,
        tasting: dict[str, str] | None = None, next_change: str | None = None,
    ) -> Brew:
        # The id can come from an AI tool, so it goes into a page path only once
        # it is known to be a page id, and is written to only once that page is
        # a row of this Brews database: never a bag, or any other page the
        # integration can reach.
        if not _PAGE_ID.fullmatch(brew_id or ""):
            raise UnknownBrew(brew_id)
        try:
            page = await self._client.call("GET", f"/pages/{brew_id}")
        except NotionError as err:
            if err.status in (400, 404):
                raise UnknownBrew(brew_id) from None
            raise fail("notion_failed", error=str(err)) from err
        parent = (page.get("parent") or {}).get("database_id") or ""
        if parent.replace("-", "") != self._db.brews.replace("-", "") or page.get("archived"):
            raise UnknownBrew(brew_id)
        props = rating_properties(rating, tasting, next_change)
        await self._ensure_columns(self._db.brews, props)
        await self._ensure_options(self._db.brews, props)
        page = await self._call("PATCH", f"/pages/{brew_id}", {"properties": props})
        return brew_from_page(page)

    async def async_create_brew(self, brew: Brew) -> Brew:
        props = brew_properties(brew)
        await self._ensure_options(self._db.brews, props)

        async def _create() -> dict:
            return await self._call("POST", "/pages", {
                "parent": {"database_id": self._db.brews}, "properties": props,
            })

        first_pour = props.get(FIRST_POUR_COLUMN)
        if first_pour is None:
            page = await _create()
        else:
            try:
                await self._ensure_columns(self._db.brews, {FIRST_POUR_COLUMN: first_pour})
                page = await _create()
            except StoreRefused as err:
                # Another type, no permission, or a column deleted since: read
                # the database afresh next time, and keep the brew.
                self._columns.pop(self._db.brews, None)
                del props[FIRST_POUR_COLUMN]
                page = await _create()
                _LOGGER.warning("Coffee Lab: brew recorded without %s: %s", FIRST_POUR_COLUMN, err)
        return replace(brew, id=str(page.get("id", "")), recorded_at=str(page.get("created_time") or brew.recorded_at))
