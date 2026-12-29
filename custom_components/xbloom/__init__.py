"""xBloom Studio integration for Home Assistant — BLE-only.

Architecture:

  * Recipe data comes from the public xBloom share endpoint
    (`RecipeDetail.html`) — no authentication.
  * Recipes the user wants in HA are stored in HA's local storage and added
    via the integration's options flow.
  * Brewing is BLE-only: connect-on-demand via HA's bluetooth integration.
    The recipe blob is built locally by `xbloom.ble.encode_recipe_blob`
    and the 5-frame brew sequence is written to the machine. Live status
    (scale weight, brew state, brew events) streams from FFE2 notifications
    during the brew, then HA disconnects so the iOS app can take BLE.

Earlier phases shipped a Pi MQTT bridge + cloud auth + always-on listener;
all gone. See `git log` for the full evolution.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import json

import aiohttp
import voluptuous as vol
from homeassistant.util import dt as dt_util
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)

from .const import (
    CONF_BLE_ADDRESS, CONF_BLE_NAME, CONF_BREWERS, CONF_CALLBACK_TARGETS, CONF_COFFEE_LAB,
    CONF_COFFEE_LAB_STORE, CONF_NOTION_BEANS, CONF_NOTION_BREWS, CONF_NOTION_TOKEN,
    COMMUNITY_MACHINE, CONF_PRODUCT_ID, DEFAULT_BREWERS, DOMAIN,
    DRINKS, SIGNAL_COFFEE_LAB_MANUAL, SIGNAL_COFFEE_LAB_UPDATED,
)
from .blueprint_install import async_install_blueprints
from .callbacks import Callbacks, targets_from
from .rating_calls import RatingAsker
from .coffee_lab.lab import STORE_UNREACHABLE, CoffeeLab
from .coffee_lab.listener import async_count_completed_brews
from .coffee_lab.notion import Databases, NotionClient, NotionStore
from .coffee_lab.store import UnknownBean
from .recipe_edit import edited, with_exact_ratio
from .prepare import (
    changes_from_recipe,
    reset_taste,
    temperature_slider_value,
    DOSE as PREP_DOSE,
    GRIND as PREP_GRIND,
    RATIO as PREP_RATIO,
    RECIPE as PREP_RECIPE,
    TEMPERATURE as PREP_TEMPERATURE,
    USE_GRINDER as PREP_USE_GRINDER,
    BREW_STATUS as PREP_BREW_STATUS,
    BUSY as PREP_BUSY,
    BrewPreparer,
    PrepareRefused,
)
from .tool_common import (
    check_temperature, first_pour_temperature, refuse, require_machine_control, water_ratio,
)
from .coffee_lab.history import ChartFeed
from .coffee_lab.inventory import kind_of_cup
from .coffee_lab.services import async_register_lab_services
from .coordinator import XBloomCoordinator
from .versions import VersionDesk
from .coffee_names import HubNames
from .community import (
    HUB_ERRORS, CommunityBrowser, NotForThisMachine, active_bag, bag_remaining_g, hub_text,
    library_name, studio_recipe, suggest, bag_coffee,
)
from . import llm_api
from xbloom.client import XBloomClient
from xbloom.cloud import XBloomCloudClient, language_type_for
from xbloom.community import (
    DEFAULT_PAGE_SIZE as COMMUNITY_PAGE_SIZE,
    KINDS as COMMUNITY_KINDS,
    SORTS as COMMUNITY_SORTS,
    SOURCES as COMMUNITY_SOURCES,
    XBloomCommunityClient,
)
from xbloom.exceptions import XBloomAPIError
from xbloom import recipe_build, spec
from xbloom.recipe_validate import normalize_recipe, validate_recipe

_LOGGER = logging.getLogger(__name__)


def _describe_errors(errors: dict[str, str]) -> str:
    """Flatten validate_recipe's field->key map into one human-readable line.

    Callers that can render per-field errors should read the `errors` key of
    the service response instead; this is the fallback for logs and for voice
    or REST callers that only surface a single message.
    """
    return "; ".join(f"{field}: {key}" for field, key in sorted(errors.items()))


def is_tea(recipe: dict) -> bool:
    return kind_of_cup(recipe.get("cup_type")) == "tea"


def _check_tea_water(recipe: dict) -> None:
    if is_tea(recipe):
        from xbloom.ble import recipe_as_sent
        if recipe_as_sent(recipe) is None:
            raise refuse("tea_water_not_encodable")


def _at_temperature(recipe: dict, temperature: float) -> dict:
    """The recipe with its first pour at `temperature` and the others moved with it."""
    from xbloom.brew_scale import with_first_pour_temperature

    check_temperature(temperature)
    return with_first_pour_temperature(recipe, temperature)


def _refused(err) -> HomeAssistantError:
    """The error a caller sees when the machine refuses a command.

    `err` is xbloom's CommandRefused; its reason is one of
    spec.REPLY_REFUSALS, and each has a translated message under
    `exceptions` in strings.json.
    """
    return HomeAssistantError(
        translation_domain=DOMAIN, translation_key=f"refused_{err.reason}",
    )


def _not_found(ble_name: str) -> HomeAssistantError:
    """The error a caller sees when HA's bluetooth has not seen the machine.

    Returning quietly instead answered the caller with success, and a status
    read afterwards got the sensor's last value — "ok" for a machine that was
    off.
    """
    return HomeAssistantError(
        translation_domain=DOMAIN, translation_key="machine_not_found",
        translation_placeholders={"name": ble_name},
    )


def _not_configured() -> HomeAssistantError:
    """The error a caller sees when the entry names no machine."""
    return HomeAssistantError(
        translation_domain=DOMAIN, translation_key="not_configured",
    )


PLATFORMS = [
    "select", "button", "number", "sensor", "binary_sensor", "event", "switch",
    "update", "text",
]

# A start_brew call within this many seconds of the previous dispatch is
# treated as a duplicate (e.g. a voice-agent HTTP retry) and ignored. A call
# after the window preempts the earlier session instead — see handle_start_brew.

# A brew stopped before pouring used its coffee only once the grinder ran
# this long: a full dose took 26-40 s to grind (2026-09-26/28), an empty
# hopper stops it after about 8 s, and a stop at the machine can come sooner.
GROUND_MIN_S = 10.0
BREW_DUP_WINDOW_S = 20.0
# How often a stop is sent over a brew's own link before another is tried.
STOP_ATTEMPTS = 3
# And how long the machine is then given to go home: its answers can be late.
STOP_LATE_S = 3.0


@dataclass(frozen=True)
class UnsentStop:
    """A brew cancelled before the machine was told: what to say once it is known."""

    stopped: dict      # xbloom_brew_stopped, when the stop went out
    unknown: dict      # xbloom_brew_timeout, when it did not
    used: bool         # whether its coffee was ground
    reached: bool      # whether anything of it can have reached the machine

# How long RD_ENJOY has to follow CMD_BREW_END before the brew is called
# complete without it. Measured across healthy brews, ENJOY lands 24-70 s
# behind BREW_END, so this clears the observed spread with margin.
#
# It is the backstop, not the decision: a machine that returns to its home
# screen after BREW_END has said ENJOY is not coming, and ends the wait there.
# Only a brew that sends neither runs this clock out.
BREW_END_GRACE_S = 120.0

# How long a brew that went home mid-way waits before it is called stopped by
# a person. A fault the machine gives up on — no beans — sends it home first
# and reports the fault a moment later; that fault is the real ending, and a
# stop decided at once would drop it.
BREW_STOP_GRACE_S = 10.0
# The longest a brew's window is extended for a wait for water. A brew
# left on the water screen beyond it is reported as a timeout, so it does not
# hold the machine's brew for good.
WATER_WAIT_MAX_S = 3600.0
# How long a brew is waited on for its end, before any time spent waiting for water.
BREW_ENJOY_WINDOW_S = 600.0

# A second grinder-start frame this soon after one that began a brew belongs to
# the same press: no brew is started again that quickly.
MACHINE_START_REPEAT_S = 30.0

# Allow for a quiet interval between pours. Tea also gets its longest steep.
BREW_HEARD_S = 90.0

# How long a brew already ended is given to report its cup before the next one.
BREW_OVER_S = 5.0

# How long a start the machine did not answer is given to show itself. Over a
# slow link the answer to execute has come after the wait for it ran out, with
# the brew's start frame a second later (2026-10-02): unanswered is not refused.
EXECUTE_LATE_S = 15.0

# How often Coffee Lab's entities re-read a Notion store. One query every ten
# minutes is far below any rate limit worth worrying about.
NOTION_REFRESH = timedelta(minutes=10)


def pour_time_s(first_pour: datetime | None, end: datetime | None) -> float | None:
    """Seconds from the first pour to the brew's end, when both were heard."""
    if first_pour is None or end is None:
        return None
    return round((end - first_pour).total_seconds(), 1)


# What `_await_brew_outcome` returns when the brew's link dropped before its
# end was heard: the machine brews on, so the brew is reconnected to.
LINK_LOST = "link_lost"
# Between failed reconnect attempts. Each attempt already spends its own time
# in the connect's retries; this only keeps a failing one from spinning.
RECONNECT_PAUSE_S = 5.0
# What the status reply to a reconnect's handshake says about the brew.
# System status (byte 34) decides: the official app reads 0 or 4 as the brew
# over, and it reads 3 while a recipe pours. The screen (UI state, byte 42)
# is the cross-check: 36 done, 1 and 65 home; 35 pouring, 31 recipe ready or
# paused, 12 water shortage, 34 grinding, 30 gear moving.
_STATUS_OVER = (0, 4)
_STATUS_RUNNING = (3, 12)
_SCREENS_OVER = (36, 1, 65)
_SCREENS_RUNNING = (35, 31, 12, 34, 30)


def brew_windows_s(recipe: dict) -> tuple[float, float]:
    """Time to finish and how long a running brew can go quiet between pours."""
    window, longest = BREW_ENJOY_WINDOW_S, 0
    if is_tea(recipe):
        for pour in (recipe.get("pours") or [])[:int(spec.field("pour_count").max)]:
            pause = pour.get("pause_s")
            if spec.TEA_POUR_PAUSE_S.contains(pause):
                window += pause
                longest = max(longest, pause)
            volume, flow = pour.get("volume_ml"), pour.get("flow_rate")
            if spec.field("pour_volume_ml").contains(volume) and spec.field("pour_flow_rate").contains(flow):
                window += volume / flow
    return window, BREW_HEARD_S + longest


def least_pour_s(recipe: dict) -> float:
    """The least a brew can take, in seconds: its pours and the waits between them.

    A fifth is left off, for a machine that pours a little faster than asked.
    """
    pours = recipe.get("pours") or []
    try:
        poured = sum(float(p["volume_ml"]) / float(p["flow_rate"]) for p in pours)
        waited = sum(float(p.get("pause_s") or 0) for p in pours[:-1])
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return 0.0
    return 0.8 * (poured + waited)


def brew_state_on_reconnect(status: dict) -> str:
    """`over`, `running` or `unknown`, from a reconnect's status reply.

    `unknown` is followed like `running`: a brew is never recorded as made on
    a reading nobody has mapped.
    """
    system = status.get("system_status")
    screen = status.get("ui_state")
    if system in _STATUS_OVER:
        return "over"
    if system in _STATUS_RUNNING:
        return "running"
    if screen in _SCREENS_OVER:
        return "over"
    if screen in _SCREENS_RUNNING:
        return "running"
    return "unknown"


async def _wait_for_enjoy(
    ble_client,
    extra_wait_s: Callable[[], float] | None = None,
    clock: Callable[[], float] | None = None,
    timeout: float = BREW_ENJOY_WINDOW_S,
    water_max: float = WATER_WAIT_MAX_S,
) -> bool:
    """RD_ENJOY within `timeout`, not counting time the brew waited for water.

    A brew that runs the tank dry waits until it is refilled and the knob
    pressed, however long that takes. `extra_wait_s` reports that waiting
    time; each budget that runs out while some of it accrued is extended by
    exactly that much, and no more, up to WATER_WAIT_MAX_S in all. A wait
    that ends before its budget is up means the client can no longer hear
    the end — its link is gone — so it is never extended.
    """
    if clock is None:
        clock = asyncio.get_running_loop().time
    extended = 0.0
    while True:
        before = extra_wait_s() if extra_wait_s is not None else 0.0
        started = clock()
        if await ble_client.wait_for_completion(timeout=timeout):
            return True
        if clock() - started < timeout:
            return False
        accrued = (extra_wait_s() - before) if extra_wait_s is not None else 0.0
        timeout = min(accrued, water_max - extended)
        if timeout <= 0:
            return False
        extended += timeout


async def _await_brew_outcome(
    ble_client,
    brew_end_seen: asyncio.Event,
    went_home: asyncio.Event,
    fault_stopped: asyncio.Event,
    stopped_home: asyncio.Event | None = None,
    extra_wait_s: Callable[[], float] | None = None,
    clock: Callable[[], float] | None = None,
    timeout: float = BREW_ENJOY_WINDOW_S,
    link_lost: Callable[[], bool] | None = None,
    water_max: float = WATER_WAIT_MAX_S,
) -> str | None:
    """Wait for the brew to end, and report which signal said so.

    RD_ENJOY is the machine's own "your coffee is ready" and is what every
    consumer wants — but it can go unheard. A brew was seen to grind, pour,
    emit CMD_BREW_END and never emit ENJOY; the machine had sent it, packed into
    one notification behind other frames, which xbloom-py before 0.3.0 dropped.
    It made coffee; the announcement never fired and the watcher read the
    resulting `idle` as "cancelled".

    So BREW_END opens a grace window rather than ending the wait outright: ENJOY
    landing inside it means `confirmed`, and the window closing first means
    `presumed` — complete, but on the weaker signal. Returns ``None`` when
    neither arrived, which is the genuinely-unknown case and must not be
    reported as a completion.

    A brew that goes back to the home screen while running, before BREW_END,
    was stopped at the machine: ``cancelled``, unless a fault it gives up on
    arrives within BREW_STOP_GRACE_S, which makes it ``stopped``.

    ``LINK_LOST`` when the wait for ENJOY ended because the link dropped
    (``link_lost`` says so) before any ending was heard.
    """
    enjoy = asyncio.ensure_future(
        _wait_for_enjoy(ble_client, extra_wait_s, clock, timeout, water_max))
    ended = asyncio.ensure_future(brew_end_seen.wait())
    stopped = asyncio.ensure_future(fault_stopped.wait())
    left = asyncio.ensure_future((stopped_home or asyncio.Event()).wait())
    try:
        done, _pending = await asyncio.wait(
            {enjoy, ended, stopped, left}, return_when=asyncio.FIRST_COMPLETED
        )
        if left in done and not ({enjoy, ended, stopped} & done):
            try:
                await asyncio.wait_for(asyncio.shield(stopped), BREW_STOP_GRACE_S)
            except TimeoutError:
                return "cancelled"
            return "stopped"
        if stopped in done and enjoy not in done and ended not in done:
            # The machine reported a fault it does not brew through. Waiting
            # for an ending it will never send leaves the caller, and the
            # dashboard, believing a brew is running.
            return "stopped"
        if enjoy in done:
            # ENJOY (or the safety net) resolved first.
            if enjoy.result():
                return "confirmed"
            return LINK_LOST if link_lost is not None and link_lost() else None
        # BREW_END came first — give ENJOY its usual head start before
        # deciding the machine is not going to send it. The machine returning
        # to its home screen ends that wait early: it cannot be about to
        # announce a brew it has already walked away from, and waiting out the
        # whole window leaves the caller in silence meanwhile.
        home = asyncio.ensure_future(went_home.wait())
        try:
            done, _pending = await asyncio.wait(
                {enjoy, home},
                timeout=BREW_END_GRACE_S,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if enjoy in done:
                return "confirmed" if enjoy.result() else "presumed"
            return "presumed"
        finally:
            if not home.done():
                home.cancel()
    finally:
        for task in (enjoy, ended, stopped, left):
            if not task.done():
                task.cancel()


# How often brews waiting for the store are retried, and how long one may
# wait before a repair says so.
PENDING_RETRY = timedelta(minutes=5)
# How long unloading waits for a brew being counted, in seconds: several calls
# to a slow store, but never a reload that hangs.
COUNT_SETTLE_S = 60
# How often the account's Trending, Tea and For You are read again.
ACCOUNT_REFRESH = timedelta(hours=6)
PENDING_REPAIR_AFTER = timedelta(hours=1)
PENDING_ISSUE = "brews_waiting"


def _report_waiting(hass: HomeAssistant, lab: CoffeeLab, waiting: int) -> None:
    """A repair while a brew has waited too long; gone once none waits."""
    from homeassistant.helpers import issue_registry as ir

    oldest = lab.pending.oldest
    queued = dt_util.parse_datetime(oldest["queued_at"]) if oldest else None
    if waiting and queued and dt_util.utcnow() - queued >= PENDING_REPAIR_AFTER:
        ir.async_create_issue(
            hass, DOMAIN, PENDING_ISSUE, is_fixable=False, severity=ir.IssueSeverity.WARNING,
            translation_key=PENDING_ISSUE,
            translation_placeholders={"count": str(waiting), "error": oldest.get("last_error") or ""},
        )
    elif not waiting:
        ir.async_delete_issue(hass, DOMAIN, PENDING_ISSUE)


@dataclass
class XBloomRuntimeData:
    """Runtime data stored on the config entry."""

    coordinator: XBloomCoordinator
    client: XBloomClient
    cloud: XBloomCloudClient
    # Installed firmware version as last reported by the machine over BLE
    # (RD_MachineInfo / ScanDeviceModel.theVersion). None until decoded — the
    # firmware update entity reads it for its `installed_version`. Wiring the
    # BLE decode that fills this is a follow-up; the cloud-side "latest version"
    # check works today regardless.
    installed_fw_version: str | None = None
    # BLE device resolver — set in async_setup_entry. The mode
    # listeners re-resolve on every start so adapter routing
    # stays correct after rediscovery.
    ble_device_resolver: object = None
    # Long-lived live-session listener — created by switch.py during platform
    # setup. Kept here so it's stoppable from async_unload_entry.
    live_session_listener: object = None
    # Set only while Coffee Lab is switched on for this entry.
    coffee_lab: CoffeeLab | None = None
    # Set only while callback targets are configured.
    callbacks: Callbacks | None = None
    # Keeps the picked recipe prepared on the machine (prepare.py).
    preparer: object = None
    # Off: commands that set the machine going are refused (switch.py).
    machine_control: bool = True
    # The dashboard's community hub search (community.py).
    community: CommunityBrowser | None = None
    # The Next Change and the version to keep (versions.py), with Coffee Lab.
    versions: object = None
    # The Brew tab's Taste (const.TASTE_GRIND), kept until a brew has used
    # its coffee or another bag is chosen (prepare.reset_taste).
    taste: str = "balanced"
    # Brew Stories (stories/runtime.py).
    stories: object = None
    # One announcement at a time for the blueprints (announce.py).
    announcements: object = None
    # Whether the recipe Home Assistant has put on the machine runs the
    # grinder: set when it is prepared or sent, None once it is dropped or its
    # brew ends. Brew Status reads it on the brew's first frame, which is the
    # same with the grinder or without (ble_entities.brew_skips_grinder).
    brew_grinds: bool | None = None
    # A brew Home Assistant started is under way: set once the machine has
    # taken it, cleared when its task ends. The Connect session reads it to
    # say a drop happened during a brew (live_session.py).
    following_brew: bool = False
    # That brew lost its link and is getting the machine back: other actions
    # are refused meanwhile, so none takes the one connection the machine
    # allows (`_resolve_ble_device`).
    brew_reconnecting: bool = False


type XBloomConfigEntry = ConfigEntry[XBloomRuntimeData]


def _brew_settings(recipe: dict) -> dict:
    """What this brew was made with, from the recipe as the machine got it.

    The recipe it names can be edited or deleted afterwards, so a record that
    keeps only a name and a dose cannot say what was in the cup. Everything
    here is the instruction the machine was given, known before the first pour
    — not a measurement of what happened.

    A value the pours disagree on is left out rather than picked from the first
    one: a brew with a 93 °C bloom and an 80 °C finish has no single
    temperature, and inventing one is worse than an empty column.
    """
    pours = recipe.get("pours") or []
    # The pours only. xbloom-py sends the bypass frame as zero on every brew,
    # so no bypass water is poured whatever the recipe says; counting it here
    # recorded water the machine was never told to pour.
    water = sum(float(p.get("volume_ml") or 0) for p in pours)
    dose = recipe.get("dose_g")

    def _shared(field: str) -> float | None:
        values = {p.get(field) for p in pours if p.get(field) is not None}
        return float(values.pop()) if len(values) == 1 else None

    return {
        "grind": recipe.get("grinder_size"),
        "water_ml": round(water, 1) if water else None,
        "ratio": round(water / float(dose), 2) if water and dose else None,
        "temperature_c": _shared("temperature_c"),
        "flow_rate": _shared("flow_rate"),
        # Known whether or not the pours share a temperature, so a brew moved
        # to another can be told from one at the recipe's own.
        "first_pour_c": first_pour_temperature(pours),
    }


def dose_window(recipe: dict) -> tuple[float, float] | None:
    """The doses a recipe can brew, from its cup type (xbloom.spec), or None when its cup is unknown."""
    try:
        found = spec.CUP_DOSE.get(int(recipe.get("cup_type")))
    except (TypeError, ValueError):
        return None
    return (found.min, found.max) if found else None


def check_dose(recipe: dict, dose: float) -> None:
    """Refuse a per-brew dose outside the recipe's cup window: the pours are
    scaled to it, so a dose the cup cannot take brews the wrong amount of water."""
    window = dose_window(recipe)
    if window is not None and not window[0] <= float(dose) <= window[1]:
        from .tool_common import refuse

        raise refuse("dose_out_of_range", dose=f"{float(dose):g}", min=f"{window[0]:g}", max=f"{window[1]:g}")


def brew_started_payload(recipe_name, total_pours: int, recipe: dict, meta: dict) -> dict:
    """What `xbloom_brew_started` carries. A public contract: add keys, never rename one."""
    from .brew_stage import pour_plan
    from .water import recipe_water_ml

    return {
        "recipe_name": recipe_name, "total_pours": total_pours,
        "recipe_water_ml": round(recipe_water_ml(recipe)),
        "pours": pour_plan(recipe),
        # What this brew is made with, so a change since the last brew of the
        # same recipe can be told from the record rather than guessed.
        "settings": {**_brew_settings(recipe), "dose_g": recipe.get("dose_g")},
        # What it is brewed in: a coffee cup draws from the bag, an xPod or
        # tea cup from the box or tea in use.
        "cup_type": recipe.get("cup_type"),
        **meta,
    }


def _resolve_ble_name(entry: ConfigEntry) -> str | None:
    """Pick a BLE advertiser name from entry data — explicit or derived."""
    name = entry.data.get(CONF_BLE_NAME)
    if name:
        return name
    serial = entry.data.get(CONF_PRODUCT_ID, "") or ""
    return f"XBLOOM {serial[-6:]}" if serial else None


async def _resolve_ble_device(
    hass: HomeAssistant, entry: ConfigEntry, ble_name: str, *, for_brew: bool = False,
):
    """Look up a connectable BLEDevice for this machine through HA's
    bluetooth integration.

    By address once it is known, by advertiser name until then. The name
    comes in the scan response, which HA's bluetooth may not have for minutes
    after a restart, and every action failed as "not seen" meanwhile. The
    address is in every advertisement, and the machine's is public, so it is
    saved the first time the name finds it. An entry is one machine — its
    name comes from the serial and cannot be changed — so a saved address is
    never traded back for the name.

    Going through HA's bluetooth coordination (instead of a direct
    `BleakScanner.find_device_by_name`) routes the connection via the
    correct adapter (local Pi BlueZ vs an ESPHome BLE proxy on the same
    network) and lets `bleak_retry_connector` clean up stale handles.
    """
    from homeassistant.components import bluetooth
    # A brew getting the machine back after its link dropped: the machine
    # takes one connection at a time, so anything else would take it from
    # the brew.
    if not for_brew and getattr(entry.runtime_data, "brew_reconnecting", False) is True:
        raise refuse("brew_reconnecting")
    # With no adapter able to connect, the lookups below still answer from
    # the machine's last advertisement, and the connect then retries for over
    # a minute — its retries take "no adapter" for a busy one — before
    # failing. Only "none at all" is final: an adapter forgets a device it
    # has not heard for a few minutes even while connected to it, so the
    # machine missing from every adapter's list right after a long link is
    # no reason to refuse.
    if bluetooth.async_scanner_count(hass, connectable=True) == 0:
        _LOGGER.warning("xbloom: no Bluetooth adapter or proxy can connect to %r", ble_name)
        return None
    address = entry.data.get(CONF_BLE_ADDRESS)
    if address:
        return bluetooth.async_ble_device_from_address(hass, address, connectable=True)
    wrong = wrong_addresses(hass, entry.entry_id)
    for info in bluetooth.async_discovered_service_info(hass, connectable=True):
        if info.name == ble_name and info.address not in wrong:
            remember_address(hass, entry, info.address)
            return info.device
    return None


# Addresses a connect found to be some other device, per entry. A Bluetooth
# proxy can attach the machine's name to a neighbour's advertisements, so the
# name alone can point at the wrong address. Kept in memory, not saved: a
# connect misjudged once must not lock the machine out for good.
_WRONG_ADDRESSES = "xbloom_wrong_addresses"


def wrong_addresses(hass: HomeAssistant, entry_id: str) -> set[str]:
    """Addresses known not to be this entry's machine."""
    return hass.data.setdefault(_WRONG_ADDRESSES, {}).setdefault(entry_id, set())


def forget_wrong_address(hass: HomeAssistant, entry: ConfigEntry, address: str) -> None:
    """A connect to `address` found another device: never use it for this machine again.

    A saved address that turned out wrong is dropped, so the next lookup finds
    the machine by name, and the entry is reloaded so In Range follows the
    machine instead of the neighbour. Not while a brew is followed: a reload
    would end the task following it.
    """
    wrong_addresses(hass, entry.entry_id).add(address)
    if entry.data.get(CONF_BLE_ADDRESS) != address:
        return
    _LOGGER.warning(
        "xbloom: %s is not %r — forgetting it and looking the machine up by name",
        address, entry.data.get(CONF_BLE_NAME),
    )
    data = {k: v for k, v in entry.data.items() if k != CONF_BLE_ADDRESS}
    hass.config_entries.async_update_entry(entry, data=data)
    runtime = getattr(entry, "runtime_data", None)
    if getattr(runtime, "following_brew", False) is not True:
        hass.config_entries.async_schedule_reload(entry.entry_id)


def machine_client(hass: HomeAssistant, entry: ConfigEntry, device, **kwargs):
    """A Bluetooth client for this machine that forgets an address found to be wrong."""
    from xbloom.ble import XBloomBleClient

    return XBloomBleClient(
        device, on_wrong_device=lambda address: forget_wrong_address(hass, entry, address),
        **kwargs,
    )


def remember_address(hass: HomeAssistant, entry: ConfigEntry, address: str) -> None:
    """Keep the machine's Bluetooth address on its entry (see above)."""
    if entry.data.get(CONF_BLE_ADDRESS) == address:
        return
    if address in wrong_addresses(hass, entry.entry_id):
        return
    _LOGGER.info(
        "xbloom: %r is at %s — saved for later lookups",
        entry.data.get(CONF_BLE_NAME), address,
    )
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_BLE_ADDRESS: address},
    )


async def async_setup_entry(hass: HomeAssistant, entry: XBloomConfigEntry) -> bool:
    """Set up xBloom Studio from a config entry."""
    session = async_get_clientsession(hass)
    client = XBloomClient(session)
    # Speak the user's HA language to the cloud so server-returned messages
    # match their locale (Arabic HA → Arabic API messages, etc.).
    cloud = XBloomCloudClient(
        session, language_type=language_type_for(hass.config.language)
    )
    # The community hub needs no account; its filter names come back in the
    # HA language, so callers search with the names they are shown.
    community = XBloomCommunityClient(session, language=hass.config.language)

    coordinator = XBloomCoordinator(hass, entry, cloud)
    await coordinator.async_config_entry_first_refresh()

    # BLE device resolver — captures `entry` so the switch platform doesn't
    # need to reach back here. Mode listeners call this on every start().
    async def _ble_device_for_listener():
        ble_name = _resolve_ble_name(entry)
        if not ble_name:
            return None
        try:
            return await _resolve_ble_device(hass, entry, ble_name)
        except ServiceValidationError:
            # A brew is getting the machine back; Connect waits its turn.
            return None

    entry.runtime_data = XBloomRuntimeData(
        coordinator=coordinator,
        client=client,
        cloud=cloud,
        ble_device_resolver=_ble_device_for_listener,
    )
    entry.runtime_data.community = CommunityBrowser(
        hass, entry.entry_id, community, client, coordinator,
        HubNames(session),
    )
    # The account's Trending, Tea and For You are read once the For You
    # sensor is added (community_entities.py), and again every few hours.
    browser = entry.runtime_data.community

    @callback
    def _reload_account(_now) -> None:
        hass.async_create_task(browser.async_load_account())

    entry.async_on_unload(async_track_time_interval(hass, _reload_account, ACCOUNT_REFRESH))
    if entry.data.get(CONF_COFFEE_LAB):
        store = None
        if entry.data.get(CONF_COFFEE_LAB_STORE) == "notion":
            store = NotionStore(
                NotionClient(async_get_clientsession(hass), entry.data[CONF_NOTION_TOKEN]),
                Databases(entry.data[CONF_NOTION_BEANS], entry.data[CONF_NOTION_BREWS]),
            )
        lab = await CoffeeLab.async_create(
            hass, tuple(entry.data.get(CONF_BREWERS, DEFAULT_BREWERS)), store
        )
        lab.on_change = lambda: async_dispatcher_send(hass, SIGNAL_COFFEE_LAB_UPDATED)
        lab.on_manual_set = lambda: async_dispatcher_send(hass, SIGNAL_COFFEE_LAB_MANUAL)
        lab.store.on_opened = lambda bean: hass.bus.async_fire(
            "xbloom_bag_opened", {"bean_id": bean.id, "name": bean.name, "kind": bean.kind},
        )
        entry.runtime_data.versions = VersionDesk(hass, entry.entry_id, lab, coordinator)
        # The question about a brew names what was changed from the saved recipe.
        lab.recipe_lookup = lambda name: next(
            (r for r in coordinator.data or [] if r.get("name") == name), None,
        )
        entry.runtime_data.coffee_lab = lab
        # A new bag's country and process are kept in the hub's words, and
        # choosing another bag replaces what was suggested for the last.
        browser = entry.runtime_data.community
        lab.hub_names = browser.names

        # A pod's card read at the machine finds, or teaches, its xPod box.
        async def _card_read(event) -> None:
            try:
                await lab.async_card_read(event.data.get("pod_id"))
            except STORE_UNREACHABLE as err:
                _LOGGER.info("Coffee Lab: the card's xPod box could not be looked up: %s", err)

        entry.async_on_unload(hass.bus.async_listen("xbloom_recipe_card_scanned", _card_read))
        def _bag_chosen(bean_id: str | None) -> None:
            reset_taste(hass, entry)
            browser.bag_chosen(lab, bean_id)
            # The recipe is picked next: a recipe added in the xBloom app
            # since the last read is in the list by then.
            if bean_id is not None and coordinator.cloud_logged_in is True:
                hass.async_create_task(coordinator.async_request_refresh())

        lab.on_bag_chosen = _bag_chosen
        # What is left of each kind, looked at again on every Coffee Lab
        # change, and the reminder to buy when it runs low.
        from .coffee_lab.stock_watch import StockWatch
        from .const import CONF_STOCK_LIST, CONF_STOCK_NOTIFY
        watch = StockWatch(hass, lab, todo_list=entry.data.get(CONF_STOCK_LIST),
                           notify=entry.data.get(CONF_STOCK_NOTIFY))
        lab.on_buy_again = watch.async_buy_again
        entry.async_on_unload(
            async_dispatcher_connect(hass, SIGNAL_COFFEE_LAB_UPDATED, watch.schedule))
        entry.async_on_unload(watch.stop)
        watch.schedule()
        # Today's cup: kept current on every change, a change of drink, at
        # midnight and when a brew ends (coffee_lab/todays_cup_runtime.py).
        from .coffee_lab.todays_cup_runtime import BREW_STATUS, BUSY, TodaysCup
        cup = TodaysCup(hass, lab, browser, lambda: coordinator.data or [])
        lab.todays_cup = cup
        lab.on_brew_recorded = cup.brew_recorded
        last_drink = [browser.drink]

        @callback
        def _drink_maybe_changed() -> None:
            if browser.drink != last_drink[0]:
                last_drink[0] = browser.drink
                cup.schedule_now()

        @callback
        def _brew_status(event) -> None:
            old, new = event.data.get("old_state"), event.data.get("new_state")
            if old is not None and old.state in BUSY and (new is None or new.state not in BUSY):
                cup.schedule_now()

        entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_COFFEE_LAB_UPDATED, cup.schedule))
        entry.async_on_unload(async_dispatcher_connect(hass, browser.signal, _drink_maybe_changed))
        entry.async_on_unload(async_track_state_change_event(hass, [BREW_STATUS], _brew_status))
        entry.async_on_unload(async_track_time_change(hass, cup.schedule_now, hour=0, minute=0, second=5))
        entry.async_on_unload(cup.stop)
        # At once, keeping a cup chosen with Suggest another before a restart.
        cup.schedule_start()
        entry.async_on_unload(async_count_completed_brews(hass, lab))
        # Brews that could not reach the store wait in Home Assistant and are
        # retried here, at startup and every few minutes (coffee_lab/pending.py).
        async def _retry_pending(_now=None) -> None:
            try:
                waiting = await lab.async_retry_pending()
            except Exception:  # noqa: BLE001 — a fault here must not stop the timer
                _LOGGER.exception("Coffee Lab: retrying waiting brews failed")
                return
            _report_waiting(hass, lab, waiting)

        entry.async_on_unload(async_track_time_interval(hass, _retry_pending, PENDING_RETRY))
        entry.async_create_background_task(hass, _retry_pending(), "xbloom coffee lab pending")
        entry.async_on_unload(async_register_lab_services(hass, lab))
        if store is not None:
            # Nothing tells Home Assistant of a bag added or edited in Notion
            # itself, so what the entities show is re-read on a timer.
            @callback
            def _reread(_now) -> None:
                lab.on_change()

            entry.async_on_unload(async_track_time_interval(hass, _reread, NOTION_REFRESH))
        # The brew record by month and by week, to be read, and — with a
        # recorder — as statistics for the dashboard's charts.
        charts = ChartFeed(hass, lab, charts="recorder" in hass.config.components)
        entry.async_on_unload(
            async_dispatcher_connect(hass, SIGNAL_COFFEE_LAB_UPDATED, charts.schedule)
        )
        entry.async_on_unload(charts.cancel)
        # A new day, week or month begins with no change to the record: at
        # midnight everything Coffee Lab shows is read again — the period's
        # figures and brews, and the history tables with them.
        @callback
        def _new_day(_now) -> None:
            lab.on_change()

        entry.async_on_unload(async_track_time_change(hass, _new_day, hour=0, minute=0, second=20))
        charts.schedule()

    # ------------------------------------------------------------------ #
    # Shared BLE-event dispatcher (piggyback refresh)                     #
    # Every integration BLE connection passes this as on_event, so the    #
    # machine's status reply + notifications reach the entities on ANY     #
    # connection (a tare, a grind, a status refresh — not just a brew or  #
    # a Connect session). Any action refreshes the sensors as a side      #
    # effect.                                                             #
    # ------------------------------------------------------------------ #
    from homeassistant.helpers.dispatcher import (
        async_dispatcher_send as _async_dispatcher_send,
    )
    from .ble_entities import signal_event as _signal_event

    async def _dispatch_ble_event(decoded: dict) -> None:
        _async_dispatcher_send(hass, _signal_event(entry.entry_id), decoded)

    # ------------------------------------------------------------------ #
    # Shared recipe-resolution helper                                    #
    # Source priority: share_url → share_id → recipe_name → select state #
    # Used by start_brew and write_slot.                                       #
    # ------------------------------------------------------------------ #
    async def _resolve_recipe(
        *,
        share_url: str | None = None,
        share_id: str | None = None,
        recipe_name: str | None = None,
        log_label: str = "xbloom",
    ) -> tuple[dict | None, str]:
        """Resolve a recipe dict + display name.

        Returns (recipe, name). If recipe is None the failure was already
        logged with `log_label` as the prefix.
        """
        api_client = entry.runtime_data.client

        if share_url or share_id:
            try:
                resolved_id = (
                    api_client.share_id_from_url(share_url) if share_url else share_id
                )
                recipe = await api_client.get_recipe_by_share_id(resolved_id)
                # A stranger's text, spoken and read by assistants: the same
                # clean line the library would keep.
                name = library_name(recipe.get("name")) or "(shared)"
                recipe = {**recipe, "name": name}
                _LOGGER.info(
                    "%s: resolved shared recipe '%s' (id=%s)",
                    log_label, name, recipe.get("id"),
                )
                return recipe, name
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("%s: share lookup failed: %s", log_label, err)
                return None, ""

        if recipe_name is None:
            select_state = hass.states.get("select.xbloom_studio_recipe")
            if (
                select_state is None
                or select_state.state in ("unknown", "unavailable", "")
            ):
                _LOGGER.error(
                    "%s: no recipe selected and no "
                    "share_url/share_id/recipe_name provided",
                    log_label,
                )
                return None, ""
            # By id, not by the label on screen: two recipes can share a name,
            # so the select offers the second as "<name> (2)" — which is no
            # recipe's name — and matching the plain name would pick the first.
            recipes = entry.runtime_data.coordinator.data or []
            selected_id = select_state.attributes.get("id")
            if selected_id is not None:
                picked = next(
                    (r for r in recipes if str(r.get("id")) == str(selected_id)), None
                )
                if picked is not None:
                    return picked, picked.get("name", "")
            recipe_name = select_state.state

        recipes: list[dict] = entry.runtime_data.coordinator.data or []
        recipe = next((r for r in recipes if r.get("name") == recipe_name), None)
        if recipe is None:
            _LOGGER.error(
                "%s: recipe '%s' not in local library — add it via the "
                "integration's Configure menu, or pass share_url",
                log_label, recipe_name,
            )
            return None, recipe_name
        return recipe, recipe_name

    # ------------------------------------------------------------------ #
    # Service: xbloom.start_brew                                         #
    # ------------------------------------------------------------------ #
    # Only one BLE brew session at a time. The session lives in a
    # background task so the service call returns immediately — voice-agent
    # callers (Sage) time out after ~10 s and retry, which used to start
    # overlapping brew sessions (observed June 2026: 6 calls for 3 brews).
    #
    # The guard is time-boxed, not permanent. A repeat within
    # BREW_DUP_WINDOW_S is a retry and is swallowed; a genuine later press
    # preempts the previous session (cancelling its task, which releases the
    # held BLE link) and starts fresh. Without this, a brew that never reaches
    # RD_ENJOY — low water, a machine fault, or a brew stopped from the app —
    # left the task blocked in wait_for_completion for the full 10-minute
    # timeout, holding both the guard and BLE so no restart was possible until
    # the integration reloaded.
    # `client` is the brew's own BLE link while it is held: a one-shot command
    # sent during a brew (pause, resume) travels over it, since a second link
    # to the machine tears the brew's down and nothing is heard after that.
    # `prepared` is the recipe sent ahead over a Connect session, and that
    # session: a start for the same recipe on the same session sends execute
    # alone, as the official app does on its second tap.
    brew_session: dict = {
        "task": None, "started_at": 0.0, "client": None, "unsent_stop": None, "stops": 0,
        # How long the brew is considered active after its last frame, and whether it is
        # paused, by hand or for water: a paused machine sends nothing.
        "heard_until": None, "paused": False,
        # Its BREW_END and its going home; and whether another takes its place.
        "over": None, "superseding": False,
        # A start from here has not gone out yet, and can be called off.
        "waiting": False, "home": None, "prepared": None, "prepared_brew": None,
        # A start from here the machine refused for water, already reported;
        # the water screen it shows next is that refusal, not another one.
        "water_refusal_reported": False,
    }

    def _prepared_key(session, recipe: dict) -> tuple:
        from xbloom.ble import build_brew_frames
        return (id(session), b"".join(build_brew_frames(recipe)[1:4]))

    async def _cancel_active_brew(reason: str, by: str | None = None, only=None) -> None:
        """Cancel the in-flight brew task (if any) and wait for it to unwind.

        Cancelling propagates through ``_run_brew``'s ``async with
        ble_client`` block, so the held BLE connection is released and the
        machine/app are free again. A no-op when nothing is running, or when
        `only`, the brew meant, has been replaced by a newer one.
        """
        active = brew_session["task"]
        if active is None or active.done() or (only is not None and active is not only):
            return
        _LOGGER.info("xbloom: cancelling active brew session (%s)", reason)
        # Read by the brew task as it unwinds, for its stopped event.
        brew_session["cancelled_by"] = by
        active.cancel()
        try:
            await active
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            _LOGGER.exception("xbloom: active brew task errored during cancel")
        finally:
            brew_session["task"] = None
            brew_session["cancelled_by"] = None

    def _by_link(data) -> bool:
        return bool(data.get("share_url") or data.get("share_id"))

    async def _brew_recipe(data, log_label: str) -> tuple[dict | None, str | None, dict | None]:
        """The recipe a brew sends: resolved, with its per-brew overrides.

        Shared by start_brew and prepare_brew, so a prepared recipe is exactly
        the one a start would have sent — that is what lets a start send
        execute alone. Also returns the recipe as saved, before the overrides.
        """
        recipe, recipe_name = await _resolve_recipe(
            share_url=data.get("share_url"),
            share_id=data.get("share_id"),
            recipe_name=data.get("recipe_name"),
            log_label=log_label,
        )
        if recipe is None:
            return None, recipe_name, None
        saved = recipe
        tea = is_tea(recipe)

        # Per-brew grinder override — does NOT modify the stored recipe.
        # Grinder choice: an explicit use_preground wins; otherwise fall back to
        # the switch.xbloom_studio_use_grinder toggle (OFF = pre-ground / skip).
        if "use_preground" in data:
            use_preground = bool(data["use_preground"])
        else:
            grinder_switch = hass.states.get("switch.xbloom_studio_use_grinder")
            use_preground = (
                grinder_switch is not None and grinder_switch.state == "off"
            )
        if use_preground and not tea:
            recipe = {**recipe, "grinder_size_enabled": 2}
            _LOGGER.info("%s: grinder skipped (pre-ground override)", log_label)

        # Brew-customizer overrides (one-off; never saved). Rescale the resolved
        # recipe's pours to the requested dose × ratio and override the grind.
        # A tea brews as saved: xbloom-py sends it with the grinder off and its
        # water set per pour, so dose, ratio and grind do not apply.
        overrides = {} if tea else data
        _ovr_dose = overrides.get("dose")
        _ovr_ratio = overrides.get("ratio")
        _ovr_grind = overrides.get("grind_size")
        # A changed dose must suit the cup; the recipe's own dose is the recipe's to keep.
        if _ovr_dose is not None and float(_ovr_dose) != float(recipe.get("dose_g") or -1):
            check_dose(recipe, _ovr_dose)
        if _ovr_dose is not None or _ovr_ratio is not None or _ovr_grind is not None:
            from xbloom.brew_scale import scale_recipe
            recipe = scale_recipe(
                recipe,
                dose_g=(float(_ovr_dose) if _ovr_dose is not None
                        else float(recipe.get("dose_g") or 0)),
                ratio=(float(_ovr_ratio) if _ovr_ratio is not None
                       else water_ratio(recipe) or 16.0),
                grind_size=(int(_ovr_grind) if _ovr_grind is not None else None),
            )
            _LOGGER.info(
                "%s: customizer overrides dose=%s ratio=%s grind=%s",
                log_label, _ovr_dose, _ovr_ratio, _ovr_grind,
            )
        if data.get("temperature") is not None:
            recipe = _at_temperature(recipe, data["temperature"])
            _LOGGER.info("%s: temperature override %s", log_label, data["temperature"])
        _check_tea_water(recipe)
        return recipe, recipe_name, saved

    async def _prepare_picks(data: dict) -> dict | None:
        """Send the dashboard's picks ahead, over the Connect session.

        `data` is what Start Brew would send now, so a later start for the same
        picks sends only execute. Connect is turned on first when it is off.
        """
        from xbloom.ble import CommandRefused, CommandUnanswered

        from .ble_entities import held_session, ready_session

        require_machine_control(entry)
        recipe, recipe_name, saved = await _brew_recipe(data, "xbloom.prepare_brew")
        if recipe is None:
            raise refuse("share_link_unreadable" if _by_link(data) else "no_recipe_selected")

        def _not_prepared(reason: str, error: HomeAssistantError) -> HomeAssistantError:
            # Carried on the error for the preparer, which says it out loud
            # once the picks settle: a recipe picked on the dashboard has no
            # caller to raise to, but an attempt the next one replaces is not
            # news. The same reason codes as xbloom_brew_failed.
            error.not_prepared = {"reason": reason, "recipe_name": recipe_name}
            return error

        if held_session(entry) is None:
            await preparer.async_hold_link()
        # Also when an earlier pick turned Connect on and it is still opening.
        session = await ready_session(entry)
        if session is None or not session.is_ready:
            raise _not_prepared("machine_not_found", HomeAssistantError(
                translation_domain=DOMAIN, translation_key="machine_unreachable",
            ))
        # Already on the machine, over this connection: sending it again only
        # makes a start wait for a round trip the machine does not need.
        if brew_session["prepared"] == _prepared_key(session, recipe):
            _LOGGER.info("xbloom.prepare_brew: '%s' is already prepared", recipe_name)
            return None
        _forget_prepared()
        try:
            await session.send_prepare(recipe)
        except CommandRefused as err:
            raise _not_prepared(err.reason, _refused(err)) from err
        except Exception as err:  # noqa: BLE001 — unanswered, or the link failing
            raise _not_prepared(
                "no_reply" if isinstance(err, CommandUnanswered) else "bluetooth_error",
                HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="recipe_not_prepared",
                    translation_placeholders={"reason": str(err) or type(err).__name__},
                ),
            ) from err
        brew_session["prepared"] = _prepared_key(session, recipe)
        entry.runtime_data.brew_grinds = (
            not is_tea(recipe) and recipe.get("grinder_size_enabled") != 2
        )
        # What the machine's own button would start, for following that brew.
        brew_session["prepared_brew"] = (recipe, recipe_name)
        _LOGGER.info("xbloom.prepare_brew: '%s' prepared, waiting for start", recipe_name)
        # What the machine now holds, for announcing once the picks settle.
        return {
            "recipe_name": recipe_name,
            "changes": changes_from_recipe(
                saved, recipe.get("dose_g"), water_ratio(recipe), recipe.get("grinder_size"),
                recipe.get("grinder_size_enabled") != 2,
                first_pour_temperature(recipe.get("pours")),
            ),
        }

    def _forget_prepared() -> None:
        brew_session["prepared"] = None
        brew_session["prepared_brew"] = None
        entry.runtime_data.brew_grinds = None

    async def _send_quit() -> None:
        """Drop a recipe that was sent but not started (the app's 8017)."""
        from xbloom.ble import packet_quit_recipe

        from .ble_entities import held_session

        _forget_prepared()
        session = held_session(entry)
        # One still opening holds no recipe to take back.
        if session is not None and session.is_ready:
            await session.send_confirmed("quit_recipe", packet_quit_recipe())

    def _brew_running() -> bool:
        task = brew_session["task"]
        return task is not None and not task.done()

    preparer = BrewPreparer(hass, entry, _prepare_picks, _brew_running, _send_quit)
    entry.runtime_data.preparer = preparer

    async def handle_prepare_brew(call) -> None:
        """Put a recipe and its settings on the dashboard's picks, and prepare them.

        For the AI tools and automations: the same picks the dashboard makes,
        so a start from anywhere afterwards sends execute alone, and a later
        change on the dashboard prepares from what was asked here. Answers only
        once the machine has accepted the recipe.
        """
        if brew_session["waiting"]:
            # A start is going out: two senders would read each other's answers.
            raise refuse("refused_machine_busy")
        temperature = call.data.get("temperature")
        if temperature is not None:
            check_temperature(temperature)   # before any pick is changed
        if name := call.data.get("recipe_name"):
            recipe_state = hass.states.get(PREP_RECIPE)
            options = recipe_state.attributes.get("options", []) if recipe_state else []
            names = [r.get("name") for r in (coordinator.data or [])]
            if name not in options and name not in names:
                raise refuse("recipe_not_found", name=name, available=", ".join(options))
            await hass.services.async_call(
                "select", "select_option", {"entity_id": PREP_RECIPE, "option": name}, blocking=True,
            )
        # The bag and the grinder first: choosing a bag resets the Taste and
        # turning the grinder on applies it, both moving the grind slider, so
        # the settings asked for here go last and are what is prepared.
        if (lab := entry.runtime_data.coffee_lab) is not None:
            if call.data.get("unattributed"):
                preparer.unattributed = True
            elif bean_id := call.data.get("bean_id"):
                await lab.async_select(bean_id)
        picked = hass.states.get(PREP_RECIPE)
        tea = picked is not None and is_tea(picked.attributes)
        if not tea and call.data.get("use_preground") is not None:
            wanted = "off" if call.data["use_preground"] else "on"
            current = hass.states.get(PREP_USE_GRINDER)
            if current is not None and current.state != wanted:
                # Put back once this brew is over: a request, not a setting.
                if preparer.grinder_before is None:
                    preparer.grinder_before = current.state
                await hass.services.async_call(
                    "switch", f"turn_{wanted}", {"entity_id": PREP_USE_GRINDER}, blocking=True,
                )
        for key, entity_id in (("dose", PREP_DOSE), ("ratio", PREP_RATIO), ("grind_size", PREP_GRIND)):
            if not tea and call.data.get(key) is not None:
                await hass.services.async_call(
                    "number", "set_value", {"entity_id": entity_id, "value": call.data[key]}, blocking=True,
                )
        if temperature is not None:
            await hass.services.async_call(
                "number", "set_value",
                {"entity_id": PREP_TEMPERATURE, "value": temperature_slider_value(temperature)},
                blocking=True,
            )
        try:
            if call.data.get("wait", True):
                await preparer.async_prepare_now()
            else:
                preparer.async_prepare_soon()
        except PrepareRefused as err:
            raise refuse({
                "no_recipe": "no_recipe_selected",
                "no_bag": "bag_required",
                "brewing": "refused_machine_busy",
                "machine_not_found": "machine_unreachable",
            }[err.reason]) from err

    async def handle_cancel_preparation(call) -> None:
        """Change of mind: drop the prepared recipe and unpick it; the bag stays."""
        await preparer.async_cancel()

    # Held from the duplicate check until the brew is dispatched: that takes
    # seconds while a preparation finishes or a bag is read, and a second start
    # in between passed the check too, cancelled the first and sent it again.
    start_lock = asyncio.Lock()

    async def _start_brew(data: dict, adopted: tuple[dict, str] | None = None) -> ServiceResponse:
        stops = brew_session["stops"]
        async with start_lock:
            brew_session["waiting"] = adopted is None
            try:
                return await _dispatch_brew(data, adopted, stops)
            finally:
                brew_session["waiting"] = False

    async def _dispatch_brew(
        data: dict, adopted: tuple[dict, str] | None, stops: int,
    ) -> ServiceResponse:
        """Validate + resolve the recipe, then brew in a background task:
        open BLE → send the brew frames → stream notifications → disconnect
        when RD_ENJOY arrives (or when the brew window runs out).

        Recipe source priority:
          1. share_url   — fetch fresh from share-h5 (no auth, no setup)
          2. share_id    — same, with the raw token
          3. recipe_name — lookup in coordinator data (locally stored)
          4. fallback    — current state of `select.xbloom_studio_recipe`

        `adopted` is a brew the machine's own button started on a prepared
        recipe — (recipe, name) as it was prepared. Nothing is sent: the brew
        is already running, and this follows it as if Home Assistant had
        started it, so it is announced, recorded and can be paused or
        cancelled the same way.
        """
        from homeassistant.helpers.dispatcher import async_dispatcher_send

        from .ble_entities import (
            ACTIVITY_BREWING,
            ACTIVITY_HOME_STATES,
            ACTIVITY_RECIPE_READY,
            ACTIVITY_WATER_SHORTAGE,
            BREW_STOPPING_FAULTS,
            CMD_BLOOM,
            CMD_BREW_END,
            CMD_ENJOY,
            CMD_RECIPE_BREW_START,
            CMD_GRINDER_STOP,
            CMD_MACHINE_ACTIVITY,
            FirstPourFromWater,
            signal_brew_lifecycle,
            signal_brew_reconnected,
            signal_event,
            signal_water,
        )
        from .water import WaterTracker, recipe_water_ml
        from .brew_stage import pour_plan
        from xbloom.ble import (
            NOTIFY_BREW_PAUSED,
            NOTIFY_BREW_RESUMED,
            NOTIFY_BREWER_PAUSED,
            NOTIFY_GRINDER_PAUSED,
            NOTIFY_MACHINE_RESUMED,
            NOTIFY_WATER_VOLUME,
            CommandRefused,
            CommandUnanswered,
        )

        from .ble_entities import SessionBrew, ready_session

        _PAUSED_FRAMES = (NOTIFY_BREW_PAUSED, NOTIFY_BREWER_PAUSED, NOTIFY_GRINDER_PAUSED)
        # What only a brew sends; the scale's weight comes on every screen.
        _BREWING_FRAMES = (
            CMD_RECIPE_BREW_START, CMD_GRINDER_STOP, CMD_BLOOM, NOTIFY_WATER_VOLUME,
            NOTIFY_MACHINE_RESUMED, NOTIFY_BREW_RESUMED, *_PAUSED_FRAMES,
        )

        active = brew_session["task"]
        if active is not None and not active.done() and adopted is None:
            elapsed = hass.loop.time() - brew_session["started_at"]
            if elapsed < BREW_DUP_WINDOW_S:
                _LOGGER.warning(
                    "xbloom.start_brew: a brew was dispatched %.1fs ago — "
                    "ignoring duplicate call (within %.0fs retry window)",
                    elapsed, BREW_DUP_WINDOW_S,
                )
                return {"run_id": None, "duplicate": True}
            heard_until = brew_session["heard_until"]
            if entry.runtime_data.following_brew and heard_until is not None and (
                    brew_session["paused"]
                    or hass.loop.time() < heard_until):
                # Not stuck: the machine is brewing, or waits on a person to
                # go on, and this brew would be left unfollowed and uncounted.
                raise refuse("brew_under_way")
            # A genuine later press: the previous session is stale or wedged
            # (e.g. stuck waiting on a brew that will never complete). We
            # preempt it below, once the new brew is confirmed dispatchable.
            _LOGGER.info(
                "xbloom.start_brew: previous session still active after "
                "%.0fs — preempting it", elapsed,
            )

        # A start must never send execute for a recipe older than the picks:
        # finish a preparation that is waiting or under way first. A brew
        # already running needs nothing sent, and re-preparing would be refused.
        if adopted is None:
            await preparer.async_settled()
            await ready_session(entry)
        brew_session["water_refusal_reported"] = False

        # Carried by every event of this brew, so a consumer can tell them
        # apart and route each back to whoever started it. The machine issues
        # no brew identifier, and a completion must be counted once, so one is
        # minted per call — here, so even a failure before the brew runs has it.
        meta: dict = {"run_id": uuid.uuid4().hex}
        if data.get("context") is not None:
            meta["context"] = data["context"]

        # A callback is checked and armed before anything can fire, so a brew
        # refused at once still reaches its caller.
        if target := data.get("notify_target"):
            callbacks = entry.runtime_data.callbacks
            if callbacks is None:
                raise refuse("callback_targets_none")
            if target not in callbacks.targets:
                raise refuse(
                    "callback_target_unknown", target=target,
                    targets=", ".join(sorted(callbacks.targets)),
                )
            callbacks.arm(
                meta["run_id"], target, meta.get("context"),
                bool(data.get("notify_progress")),
            )
            # Named on the brew's events, so an automation can leave to the
            # caller what the caller is already told.
            meta["notify_target"] = target

        # Coffee Lab: the bag is fixed now, as the brew starts. Choosing another
        # bag while it runs must not recharge this brew to it.
        # The coffee bag, xPod box and tea in use all ride on the brew; its cup
        # type picks which it draws from when it is counted. A bag named on
        # the brew takes the place of the one in use for its kind.
        if (lab := entry.runtime_data.coffee_lab) is not None:
            if data.get("unattributed"):
                meta["unattributed"] = True
            else:
                drawn = {kind: lab.active_id(kind) for kind in ("coffee", "xpod", "tea")}
                if named := data.get("bean_id"):
                    try:
                        named_bean = await lab.store.async_get_bean(named)
                    except (UnknownBean, *STORE_UNREACHABLE):
                        # Unknown, or the store not answering: the brew goes
                        # ahead, and the item is checked when it is counted.
                        drawn["coffee"] = named
                    else:
                        drawn[named_bean.kind] = named
                if drawn["coffee"]:
                    meta["bean_id"] = drawn["coffee"]
                    try:
                        meta["bean_name"] = (await lab.store.async_get_bean(drawn["coffee"])).name
                    except (UnknownBean, *STORE_UNREACHABLE):
                        pass
                if drawn["xpod"]:
                    meta["xpod_id"] = drawn["xpod"]
                if drawn["tea"]:
                    meta["tea_id"] = drawn["tea"]

        def _fire_failed(reason: str, recipe_name: str | None, **extra) -> None:
            # A brew that cannot run must say so on the bus, not only in the
            # log: a caller waiting on the outcome otherwise cannot tell
            # "failed" from "still going". A reason code, not prose — wording
            # belongs to the consumer.
            hass.bus.async_fire(
                "xbloom_brew_failed",
                {"reason": reason, "recipe_name": recipe_name, **meta, **extra},
            )

        ble_name = _resolve_ble_name(entry)
        if not ble_name:
            _LOGGER.error(
                "xbloom.start_brew: BLE name unknown — set ble_name or product_id"
            )
            _fire_failed("not_configured", data.get("recipe_name"))
            return {"run_id": meta["run_id"]}

        if adopted is not None:
            recipe, recipe_name = adopted
        else:
            try:
                recipe, recipe_name, _saved = await _brew_recipe(data, "xbloom.start_brew")
            except ServiceValidationError:
                # Refused before anything ran: no event will ever carry this run.
                if entry.runtime_data.callbacks is not None:
                    entry.runtime_data.callbacks.forget(meta["run_id"])
                raise
        if recipe is None:
            _fire_failed("share_link_unreadable" if _by_link(data) else "recipe_not_found",
                         data.get("recipe_name"))
            return {"run_id": meta["run_id"]}
        tea = is_tea(recipe)
        window, quiet_s = brew_windows_s(recipe)
        if tea:
            meta["is_tea"] = True

        # Set when the machine reports it has stopped brewing. This is the
        # signal that survives when RD_ENJOY does not.
        brew_end_seen = asyncio.Event()
        # Set only after BREW_END: an idle machine emits its home activity on
        # connect, and that says nothing about a brew that has not ended.
        went_home = asyncio.Event()
        # Which fault ended it, for the failure the caller is told about.
        fault_stopped = asyncio.Event()
        # The brew under way, then the machine back home before BREW_END: a
        # stop at the machine. Not before it runs — an idle machine reports
        # its home screen on connect.
        brew_running = asyncio.Event()
        stopped_home = asyncio.Event()
        # When the grinder started and stopped. A brew stopped once coffee
        # was ground has used it; one stopped seconds into grinding — an
        # empty hopper, or a stop at the machine straight away — has not.
        # The brew's start frame times the grind only when the brew grinds:
        # without the grinder it starts the brew alone.
        grind: dict[str, float] = {}
        grinds = not tea and recipe.get("grinder_size_enabled") != 2

        def coffee_ground() -> bool:
            if tea:
                return False
            if "first_pour" in heard:
                return True
            if "start" not in grind:
                return False
            end = grind.get("stop", time.monotonic())
            return end - grind["start"] >= GROUND_MIN_S
        stopped_by: dict[str, str] = {}
        # When the first pour, BREW_END and ENJOY arrived. A brew's time is
        # its pours: first pour to ENJOY, or to BREW_END when ENJOY never
        # comes — not the connecting, sending and grinding before them.
        heard: dict[str, datetime] = {}
        # The tank, unless the machine draws from the tap. What it decides goes
        # out on signal_water; amounts are re-sent only when one moves by
        # 10 ml or more, not on every volume frame.
        from .ble_entities import on_tap

        water = None if on_tap(hass) else WaterTracker(recipe_water_ml(recipe))
        water_sent: dict = {"state": None}

        def _water_key(state: dict | None) -> tuple | None:
            if state is None:
                return None
            return tuple((k, v // 10 if isinstance(v, int) and not isinstance(v, bool) else v)
                         for k, v in sorted(state.items()))

        def _send_water(event_type: str | None, attrs: dict, state: dict | None) -> None:
            water_sent["state"] = _water_key(state)
            async_dispatcher_send(
                hass, signal_water(entry.entry_id), (event_type, attrs, state))

        async def _observe(decoded: dict) -> None:
            """What this brew learns from a frame: its pours, its end, a fault."""
            cmd, screen = decoded.get("cmd"), decoded.get("activity")
            if cmd in _BREWING_FRAMES or (
                    cmd == CMD_MACHINE_ACTIVITY and screen in _SCREENS_RUNNING):
                brew_session["heard_until"] = hass.loop.time() + quiet_s
                if cmd in _PAUSED_FRAMES or screen == ACTIVITY_WATER_SHORTAGE:
                    brew_session["paused"] = True
                elif cmd in (NOTIFY_MACHINE_RESUMED, NOTIFY_BREW_RESUMED) or (
                        # The recipe screen is what a paused brew shows; the
                        # grinder stopping and a last water total follow a pause.
                        screen is not None and screen != ACTIVITY_RECIPE_READY):
                    brew_session["paused"] = False
            elif cmd == CMD_MACHINE_ACTIVITY and screen in _SCREENS_OVER:
                # Over, whether or not its end was heard.
                brew_session["heard_until"], brew_session["paused"] = None, False
            fault = spec.FAULTS.get(decoded.get("cmd"))
            if fault and fault[0] in BREW_STOPPING_FAULTS:
                stopped_by.setdefault("status", fault[0])
                fault_stopped.set()
            activity = decoded.get("activity")
            if decoded.get("cmd") == CMD_RECIPE_BREW_START:
                if grinds:
                    grind.setdefault("start", time.monotonic())
            elif decoded.get("cmd") == NOTIFY_GRINDER_PAUSED:
                # The grinder stopping next is the pause, not the grind done.
                grind["paused"] = True
            elif decoded.get("cmd") == NOTIFY_MACHINE_RESUMED:
                grind.pop("paused", None)
            elif (
                decoded.get("cmd") == CMD_GRINDER_STOP and "start" in grind
                and not grind.get("paused")
            ):
                grind.setdefault("stop", time.monotonic())
            moment = {CMD_BLOOM: "first_pour", CMD_BREW_END: "brew_end", CMD_ENJOY: "enjoy"}.get(
                decoded.get("cmd"))
            if moment is not None:
                heard.setdefault(moment, datetime.now(timezone.utc))
            if decoded.get("cmd") == CMD_RECIPE_BREW_START or (
                decoded.get("cmd") == CMD_MACHINE_ACTIVITY and activity == ACTIVITY_BREWING
            ):
                brew_running.set()
            elif (
                brew_running.is_set()
                and not brew_end_seen.is_set()
                and decoded.get("cmd") == CMD_MACHINE_ACTIVITY
                and activity in ACTIVITY_HOME_STATES
            ):
                stopped_home.set()
            if decoded.get("cmd") == CMD_BREW_END:
                brew_end_seen.set()
            elif (
                brew_end_seen.is_set()
                and decoded.get("cmd") == CMD_MACHINE_ACTIVITY
                and decoded.get("activity") in ACTIVITY_HOME_STATES
            ):
                went_home.set()
            # The tank last: what it decides must never cost the brew its
            # pours, its end or its faults.
            if water is not None:
                decision = water.feed(decoded, hass.loop.time())
                state = water.state
                if decision is not None:
                    _send_water(decision[0], decision[1], state)
                elif _water_key(state) != water_sent["state"]:
                    _send_water(None, {}, state)

        pours = FirstPourFromWater()

        async def _on_event(decoded: dict) -> None:
            # A link of the brew's own: nothing else passes its frames on.
            for frame in pours.frames(decoded):
                try:
                    await _observe(frame)
                finally:
                    async_dispatcher_send(hass, signal_event(entry.entry_id), frame)

        if adopted is not None:
            # The press that started it has already been heard, before this
            # brew was listening.
            if grinds:
                grind["start"] = time.monotonic()
            brew_running.set()

        total_pours = len(recipe.get("pours", []) or [])

        # How the picks are left afterwards: coffee made or used clears them; a
        # brew that used none keeps them, prepared again. `let_go`: Connect was
        # turned off, so nobody followed the brew to its end.
        ending: dict = {"used": False, "report": True, "let_go": False}

        def _stopped(by: str) -> dict:
            # Whether the grinder ran, and the dose it was told: a stopped brew
            # that ground has used its coffee even though it made none.
            return {
                "recipe_name": recipe_name, "by": by, "ground": coffee_ground(),
                "dose_g": recipe.get("dose_g"), "cup_type": recipe.get("cup_type"),
                "ended_at": datetime.now(timezone.utc).isoformat(), **meta,
            }

        def _water_wait() -> float:
            return water.paused_seconds(hass.loop.time()) if water is not None else 0.0

        async def _on_reconnected_event(decoded: dict) -> None:
            # Straight through: the first-pour-from-water stand-in is for a
            # brew heard from its start, and would take the water already
            # poured before the drop for the first pour.
            try:
                await _observe(decoded)
            finally:
                async_dispatcher_send(hass, signal_event(entry.entry_id), decoded)

        def _link_gone(client) -> bool:
            # The brew's own link says so itself; a Connect session has ended.
            return bool(getattr(client, "link_lost", False))

        async def _follow_after_drop(dropped, waiting_since: float) -> str | None:
            """Get the machine back after the brew's link dropped, and follow on.

            The machine brews on without the link, so the brew is reconnected
            to on a link of its own and followed to its end within the window
            it already had (including any tea pauses, plus the time it waited for
            water). Found already over — done or home — the coffee was made:
            `presumed`. Connect turned off on purpose lets go: no reconnect.
            Returns the outcome, or None when the window runs out first.
            """
            if getattr(dropped, "let_go", False):
                ending["let_go"] = True
                _LOGGER.info("xbloom.start_brew: Connect turned off — no longer following the brew")
                return None

            def left() -> float:
                water_s = min(_water_wait(), WATER_WAIT_MAX_S)
                return waiting_since + window + water_s - hass.loop.time()

            entry.runtime_data.brew_reconnecting = True
            brew_session["client"] = None
            _LOGGER.info("xbloom.start_brew: link lost mid-brew — reconnecting")
            try:
                while left() > 0:
                    device = await _resolve_ble_device(hass, entry, ble_name, for_brew=True)
                    client = None
                    try:
                        if device is not None:
                            client = machine_client(hass, entry, device, on_event=_on_reconnected_event)
                            await client.__aenter__()
                            # Before the handshake: the water readings it turns
                            # back on are what re-syncs Brew Stage's pour.
                            async_dispatcher_send(
                                hass, signal_brew_reconnected(entry.entry_id))
                            status = await client.read_status_snapshot()
                            if status is not None:
                                state = brew_state_on_reconnect(status)
                                _LOGGER.info(
                                    "xbloom.start_brew: reconnected — brew %s "
                                    "(system status %s, screen %s)",
                                    state, status.get("system_status"), status.get("ui_state"),
                                )
                                screen = status.get("ui_state")
                                if state == "over":
                                    # At home sooner than its pours could end,
                                    # it was stopped while the link was down.
                                    if (screen in ACTIVITY_HOME_STATES
                                            and not brew_end_seen.is_set()
                                            and hass.loop.time() - waiting_since
                                            < least_pour_s(recipe)):
                                        return "cancelled"
                                    return "presumed"
                                if water is not None:
                                    decision = water.screen_on_reconnect(screen, hass.loop.time())
                                    if decision is not None:
                                        _send_water(decision[0], decision[1], water.state)
                                if screen is not None and screen not in _SCREENS_OVER:
                                    # The machine sends no screen change for the
                                    # screen already showing, so the entities —
                                    # paused, Brew Stage — are told it here, as
                                    # the frame the drop swallowed would have.
                                    async_dispatcher_send(
                                        hass, signal_event(entry.entry_id),
                                        {"cmd": CMD_MACHINE_ACTIVITY, "activity": screen})
                                entry.runtime_data.brew_reconnecting = False
                                brew_session["client"] = client
                                outcome = await _await_brew_outcome(
                                    client, brew_end_seen, went_home, fault_stopped,
                                    stopped_home, extra_wait_s=_water_wait,
                                    clock=hass.loop.time, timeout=max(left(), 0.0),
                                    link_lost=lambda: client.link_lost,
                                    # The water wait already counted before the drop.
                                    water_max=WATER_WAIT_MAX_S - min(_water_wait(), WATER_WAIT_MAX_S),
                                )
                                if outcome != LINK_LOST:
                                    return outcome
                                entry.runtime_data.brew_reconnecting = True
                                brew_session["client"] = None
                                _LOGGER.info("xbloom.start_brew: link lost again — reconnecting")
                    except Exception as err:  # noqa: BLE001 — one attempt failing
                        _LOGGER.debug("xbloom.start_brew: reconnect attempt failed: %s", err)
                    finally:
                        if client is not None:
                            brew_session["client"] = None
                            await client.disconnect()
                    await asyncio.sleep(min(RECONNECT_PAUSE_S, max(left(), 0.0)))
                _LOGGER.info("xbloom.start_brew: the machine could not be reached again in time")
                return None
            finally:
                entry.runtime_data.brew_reconnecting = False

        async def _run_brew() -> None:
            # The machine issues no brew identifier, but consumers need one to
            # make completion processing idempotent — a duplicate completion
            # must not deduct the same dose twice. So mint one per run.
            started_at = datetime.now(timezone.utc).isoformat()
            started = False
            # Connect may have been turned on since the start was asked for.
            # Waited for before anything is told the brew has begun.
            session = await ready_session(entry)

            # The lifecycle signal arms the entities now — it is internal, and a
            # brew frame can arrive in the same instant the machine accepts the
            # last step. The public `xbloom_brew_started` waits until the
            # machine has taken the brew: see where it is fired below. A brew
            # the machine started is already under way, and the entities have
            # followed it from its first frame: resetting them now would put
            # Brew Status back to idle mid-grind. "followed" says only that its
            # tank and its end are reported from here.
            async_dispatcher_send(
                hass, signal_brew_lifecycle(entry.entry_id),
                "started" if adopted is None else "followed")

            # While Connect holds the link the brew runs over it: the machine
            # takes one connection at a time, and closing the session to open
            # another cost a disconnect, a connect and a handshake before the
            # first step. Without a session the brew opens a link of its own.
            ble_device = None
            if session is None and adopted is not None:
                # The session that heard the button is gone. A link of its own
                # would send the whole brew on top of the one running.
                _LOGGER.warning("xbloom: the brew started at the machine could not be followed")
                entry.runtime_data.brew_grinds = None
                async_dispatcher_send(hass, signal_brew_lifecycle(entry.entry_id), "ended")
                return
            if session is None:
                _LOGGER.info("xbloom.start_brew: looking up %r in HA bluetooth …", ble_name)
                ble_device = await _resolve_ble_device(hass, entry, ble_name)
            if session is None and ble_device is None:
                _LOGGER.error(
                    "xbloom.start_brew: HA bluetooth has not seen %r — "
                    "make sure the machine is on and within range",
                    ble_name,
                )
                _fire_failed("machine_not_found", recipe_name)
                async_dispatcher_send(hass, signal_brew_lifecycle(entry.entry_id), "ended")
                return
            # Set before the first frame is sent, and cleared in the finally.
            entry.runtime_data.brew_grinds = grinds
            try:
                if session is not None:
                    prepared = brew_session["prepared"] == _prepared_key(session, recipe)
                    brew_session["prepared"] = None
                    if adopted is not None:
                        _LOGGER.info(
                            "xbloom: following '%s', started at the machine", recipe_name,
                        )
                    else:
                        _LOGGER.info(
                            "xbloom.start_brew: brewing over the held Connect session%s …",
                            " — recipe already prepared, sending start only" if prepared else "",
                        )
                    ble_client = SessionBrew(
                        hass, entry.entry_id, session, _observe, prepared=prepared,
                        running=adopted is not None,
                    )
                else:
                    _LOGGER.info("xbloom.start_brew: ✓ found device %s", ble_device.address)
                    _LOGGER.info("xbloom.start_brew: opening BLE connection …")
                    ble_client = machine_client(hass, entry, ble_device, on_event=_on_event)
                async with ble_client:
                    brew_session["client"] = ble_client
                    _LOGGER.info("xbloom.start_brew: ✓ connected, sending brew frames …")
                    try:
                        await ble_client.brew(recipe)
                    except CommandUnanswered as err:
                        # Every step before execute was accepted, so the
                        # machine holds the recipe: if it starts, the brew is
                        # running whether or not its answer came in time.
                        if err.step != "execute":
                            raise
                        try:
                            await asyncio.wait_for(brew_running.wait(), EXECUTE_LATE_S)
                        except TimeoutError:
                            raise err from None
                        _LOGGER.info(
                            "xbloom.start_brew: execute went unanswered, but the brew started",
                        )
                    _LOGGER.info(
                        "xbloom.start_brew: ✓ frames sent, waiting for RD_ENJOY (%.0f s window) …", window
                    )
                    # Only now has the machine taken the brew — every step
                    # accepted, execute included. Fired at dispatch instead,
                    # this had the house announce "started preparing X" for
                    # three brews the machine refused outright (2026-09-20),
                    # and it is what the announcement blueprint speaks on. The
                    # event entity caches the recipe name from it for the
                    # eventual brew_done, and the current-recipe sensor reads
                    # it — both are wanted before the first pour, which is
                    # later than this.
                    hass.bus.async_fire(
                        "xbloom_brew_started",
                        brew_started_payload(recipe_name, total_pours, recipe, meta),
                    )
                    started = True
                    entry.runtime_data.following_brew = True
                    waiting_since = hass.loop.time()
                    outcome = await _await_brew_outcome(
                        ble_client, brew_end_seen, went_home, fault_stopped, stopped_home,
                        extra_wait_s=_water_wait,
                        clock=hass.loop.time, timeout=window,
                        link_lost=lambda: _link_gone(ble_client),
                    )
                if outcome == LINK_LOST:
                    outcome = await _follow_after_drop(ble_client, waiting_since)
                completed = outcome == "confirmed"
                # A fault the machine stops for (no beans) used no coffee even
                # though the grinder started: it found nothing to grind. A brew
                # someone stopped after grinding did use its coffee.
                ending["used"] = outcome in ("confirmed", "presumed", None) or (
                    outcome == "cancelled" and coffee_ground()
                )
                _LOGGER.info(
                    "xbloom.start_brew: '%s' over BLE '%s' (%s)",
                    recipe_name, ble_name,
                    {
                        "confirmed": "completed — RD_ENJOY",
                        "presumed": "completed — BREW_END, no RD_ENJOY",
                        "stopped": f"stopped by the machine — {stopped_by.get('status')}",
                    }.get(outcome, "timeout — disconnected anyway"),
                )
                if outcome == "stopped":
                    _fire_failed(stopped_by.get("status", "machine_fault"), recipe_name)
                elif outcome == "cancelled":
                    # Someone stopped it at the machine. Not a failure, and
                    # not a completion: no coffee is owed.
                    hass.bus.async_fire("xbloom_brew_stopped", _stopped(
                        # Going home is also how it answers Cancel Brew.
                        brew_session.get("cancelled_by") or "machine"))
                elif completed:
                    hass.bus.async_fire(
                        "xbloom_brew_done_ble", {"recipe_name": recipe_name}
                    )
                elif outcome is None:
                    # `timeout` means no ending was heard at all. A `presumed`
                    # outcome heard CMD_BREW_END — the coffee was made — so
                    # firing a timeout for it tells a consumer waiting on this
                    # brew that it failed, and a timeout is final: the
                    # completion that follows an instant later never reaches
                    # them. That is exactly the brew this contract exists for.
                    hass.bus.async_fire(
                        "xbloom_brew_timeout",
                        {"recipe_name": recipe_name,
                         **({"reason": "connect_off"} if ending["let_go"] else {}), **meta},
                    )
                # The end is the machine's own signal when it was heard, not
                # when this task got round to deciding.
                end = heard.get("enjoy" if outcome == "confirmed" else "brew_end")
                ended_at = (end or datetime.now(timezone.utc)).isoformat()
                if outcome in ("confirmed", "presumed"):
                    # The contract downstream builds on: announcements and
                    # inventory both key on this rather than on brew_done,
                    # which can fail to be heard even though the machine
                    # sent it.
                    hass.bus.async_fire(
                        "xbloom_brew_completed",
                        {
                            "recipe_id": str(recipe.get("id")) if recipe.get("id") else None,
                            "recipe_name": recipe_name,
                            # Effective dose: `recipe` has already been rescaled
                            # by the customizer overrides above, so this is what
                            # the machine was actually told to grind. It is the
                            # intended dose — the scale reads the cup, not the beans.
                            "dose_g": recipe.get("dose_g"),
                            # 1 = xPod: a sealed pod, so that coffee did not come
                            # out of a bag. Inventory consumers need this to know
                            # not to deduct it.
                            "cup_type": recipe.get("cup_type"),
                            "outcome": outcome,
                            "started_at": started_at,
                            "first_pour_at": (
                                heard["first_pour"].isoformat() if "first_pour" in heard else None
                            ),
                            "ended_at": ended_at,
                            # First pour to the end. Unknown, not guessed, when
                            # either frame went unheard.
                            "duration_s": pour_time_s(heard.get("first_pour"), end),
                            **_brew_settings(recipe),
                            # The tank, when its switch read low at the end.
                            **(water.completion_fields() if water is not None else {}),
                            # What to notice in this cup, or None when nothing
                            # (stories/focus.py).
                            "focus": (
                                stories.focus_of(meta["run_id"])
                                if (stories := getattr(entry.runtime_data, "stories", None))
                                else None
                            ),
                            **meta,
                        },
                    )
            except (CommandRefused, CommandUnanswered) as err:
                # The machine refused a step, or never answered one, so the
                # brew stopped before EXECUTE: executing on top of a recipe it
                # did not take grinds at whatever size it last held.
                _LOGGER.error(
                    "xbloom.start_brew: '%s' not started — %s", recipe_name, err,
                )
                extra = {"step": err.step}
                if err.reason == "no_water":
                    # What the recipe needs, so a refusal can say how much.
                    extra["water_needed_ml"] = round(recipe_water_ml(recipe))
                    brew_session["water_refusal_reported"] = True
                _fire_failed(err.reason, recipe_name, **extra)
            except Exception as err:  # noqa: BLE001
                _LOGGER.error(
                    "xbloom.start_brew: BLE dispatch failed for '%s': %s",
                    recipe_name, err,
                )
                _fire_failed("bluetooth_error", recipe_name, error=str(err))
            except asyncio.CancelledError:
                # Cancelled by Home Assistant: stop_brew, or a newer brew
                # taking over. Reported stopped even before the machine had
                # taken it, so a caller waiting on it hears an ending; not on
                # unload.
                by = brew_session.get("cancelled_by")
                if by == "unsent":
                    # The machine has not been told yet: handle_stop_brew says
                    # how it went, and ends the picks after.
                    brew_session["unsent_stop"] = UnsentStop(
                        stopped=_stopped("home_assistant"),
                        unknown={"recipe_name": recipe_name, **meta}, used=coffee_ground(),
                        reached=started or brew_session["client"] is not None)
                elif by:
                    hass.bus.async_fire("xbloom_brew_stopped", _stopped(by))
                ending["used"] = coffee_ground()
                # A newer brew takes over the picks; an unload leaves them.
                ending["report"] = by not in (None, "superseded", "unsent")
                raise
            finally:
                brew_session["client"] = None
                entry.runtime_data.brew_grinds = None
                entry.runtime_data.following_brew = False
                entry.runtime_data.brew_reconnecting = False
                if water is not None:
                    # Nobody reads the tank once the brew is over.
                    _send_water(None, {}, None)
                async_dispatcher_send(hass, signal_brew_lifecycle(entry.entry_id), "ended")
                # Superseded, its picks are the next brew's.
                if ending["report"] and not brew_session["superseding"]:
                    hass.async_create_task(preparer.async_brew_ended(
                        ending["used"] and not tea, made_tea=ending["used"] and tea,
                    ))

        # Preempt any still-running (stale/wedged) session now that we're
        # committed to dispatching a new brew. No-op on the normal path.
        previous, over = brew_session["task"], brew_session["over"]
        brew_session["superseding"] = True
        try:
            if previous is not None and not previous.done() and over and over[0].is_set():
                # It had ended, and only ENJOY was awaited: its cup was made.
                over[1].set()
                await asyncio.wait({previous}, timeout=BREW_OVER_S)
            await _cancel_active_brew("preempted by a new start_brew", by="superseded")
        finally:
            brew_session["superseding"] = False

        if adopted is None and brew_session["stops"] != stops:
            # Cancelled while it waited for a preparation, a bag or the brew before.
            hass.bus.async_fire("xbloom_brew_stopped", _stopped("home_assistant"))
            return {"run_id": meta["run_id"]}

        brew_session["task"] = entry.async_create_background_task(
            hass, _run_brew(), name=f"xbloom_brew_{recipe_name}"
        )
        brew_session["started_at"] = hass.loop.time()
        brew_session["home"] = stopped_home
        brew_session["over"] = (brew_end_seen, went_home)
        brew_session["heard_until"], brew_session["paused"] = None, False
        _LOGGER.info(
            "xbloom.start_brew: brew '%s' dispatched to background — "
            "service call returning", recipe_name,
        )
        # Which brew this was, so a caller can pick its events off the bus.
        return {"run_id": meta["run_id"]}

    async def handle_start_brew(call) -> ServiceResponse:
        return await _start_brew(call.data)

    # ------------------------------------------------------------------ #
    # A brew started with the machine's own button                        #
    # ------------------------------------------------------------------ #
    # On a prepared recipe the machine waits on its recipe screen (activity
    # 31), and its button starts it with 40502 — the same frame a start from
    # here produces. Nothing of Home Assistant's runs for that brew unless it
    # is followed, so it would go unannounced, unrecorded, and out of reach of
    # Pause and Cancel.
    from .ble_entities import (
        ACTIVITY_HOME_STATES,
        ACTIVITY_RECIPE_READY,
        ACTIVITY_WATER_SHORTAGE,
        CMD_RECIPE_BREW_START,
        CMD_MACHINE_ACTIVITY,
        held_session,
        module_screen_after,
    )

    machine_screen: dict = {"activity": None, "module": False, "followed_at": None}

    def _prepared_on_machine() -> tuple[dict, str] | None:
        prepared = brew_session["prepared_brew"]
        session = held_session(entry)
        if (prepared is not None and session is not None
                and brew_session["prepared"] == _prepared_key(session, prepared[0])):
            return prepared
        return None

    @callback
    def _follow_machine_start(decoded: dict) -> None:
        cmd = decoded.get("cmd")
        machine_screen["module"] = module_screen_after(decoded, machine_screen["module"])
        if cmd == CMD_MACHINE_ACTIVITY:
            before = machine_screen["activity"]
            machine_screen["activity"] = decoded.get("activity")
            if (decoded.get("activity") == ACTIVITY_WATER_SHORTAGE
                    and before == ACTIVITY_RECIPE_READY and not _brew_running()):
                _refused_for_water()
            elif (machine_screen["activity"] in ACTIVITY_HOME_STATES
                  and brew_session["prepared"] is not None and not _brew_running()):
                _forget_prepared()
                preparer.async_preparation_lost()
            return
        if cmd != CMD_RECIPE_BREW_START or _brew_running() or machine_screen["module"]:
            return
        # One press can reach here more than once before the brew following
        # it has started running.
        followed_at = machine_screen["followed_at"]
        if followed_at is not None and hass.loop.time() - followed_at < MACHINE_START_REPEAT_S:
            return
        machine_screen["followed_at"] = hass.loop.time()
        prepared = _prepared_on_machine()
        if machine_screen["activity"] == ACTIVITY_RECIPE_READY and prepared is not None:
            brew_session["prepared_brew"] = None
            data = {"unattributed": True} if preparer.unattributed else {}
            hass.async_create_task(_start_brew(data, adopted=prepared))
            return
        # A recipe Home Assistant did not send — one of the machine's own
        # slots: it cannot be followed, since what it brews is unknown here,
        # but that it started can still be said.
        hass.bus.async_fire("xbloom_machine_brew_started", {})

    @callback
    def _refused_for_water() -> None:
        # The recipe screen giving way to the water screen with nothing
        # poured: the button was refused for water. Home Assistant sent no
        # start, so no refusal reached it; say it the way a refused start
        # from here is said, with the recipe's water when Home Assistant
        # prepared it.
        if brew_session["water_refusal_reported"]:
            brew_session["water_refusal_reported"] = False
            return
        from .water import recipe_water_ml

        prepared = _prepared_on_machine()
        data: dict = {"reason": "no_water", "recipe_name": prepared[1] if prepared else None}
        if prepared is not None:
            data["water_needed_ml"] = round(recipe_water_ml(prepared[0]))
            if is_tea(prepared[0]):
                data["is_tea"] = True
        hass.bus.async_fire("xbloom_brew_failed", data)

    entry.async_on_unload(
        async_dispatcher_connect(hass, _signal_event(entry.entry_id), _follow_machine_start)
    )

    # ------------------------------------------------------------------ #
    # Service: xbloom.stop_brew                                          #
    # ------------------------------------------------------------------ #
    def _command_failed(err: Exception) -> HomeAssistantError:
        """What a caller is told when a command did not reach the machine."""
        return HomeAssistantError(
            translation_domain=DOMAIN, translation_key="connection_failed",
            translation_placeholders={"error": str(err) or type(err).__name__},
        )

    async def _until_answered(send, name: str, frame: bytes) -> bool:
        """Send a stop up to STOP_ATTEMPTS times, until the machine answers."""
        for _ in range(STOP_ATTEMPTS):
            if await send(name, frame):
                return True
        return False

    async def _send_stop(name: str, frame: bytes, dead=None) -> None:
        """Send a stop over the Connect session, or a link of its own; raise unless answered.

        `dead` is a session that just failed to carry it: Connect is turned off,
        for the machine to take another link. Only for a stop, which can be
        sent more than once.
        """
        from xbloom.ble import CommandRefused

        from .ble_entities import ready_session

        if dead is not None:
            await preparer.async_close_link()
            await dead.stop()
        session = await ready_session(entry)
        ble_device = None
        if session is None:
            ble_name = _resolve_ble_name(entry)
            if not ble_name:
                raise _not_configured()
            ble_device = await _resolve_ble_device(hass, entry, ble_name)
            if ble_device is None:
                raise _not_found(ble_name)
        try:
            if session is not None:
                answered = await _until_answered(session.send_confirmed, name, frame)
            else:
                ble_client = machine_client(hass, entry, ble_device, on_event=_dispatch_ble_event)
                async with ble_client:
                    answered = await _until_answered(ble_client.send_command, name, frame)
        except CommandRefused as err:
            raise _refused(err) from err
        except Exception as err:  # noqa: BLE001
            raise _command_failed(err) from err
        if not answered:
            raise _command_failed(TimeoutError("no answer"))

    async def _stop_over_the_brews_link(frame: bytes) -> bool:
        """Stop the brew under way over the link that follows it; True once the machine knows.

        A write to a link that died quietly raises nothing, so only an answer
        counts, or the machine going home.
        """
        from xbloom.ble import CommandRefused

        task, client, home = brew_session["task"], brew_session["client"], brew_session["home"]
        told = False

        def _forget(_task=None) -> None:
            brew_session["cancelled_by"] = None

        # Read by the brew, which can end on its own in answer to the stop.
        brew_session["cancelled_by"] = "home_assistant"
        try:
            told = await _until_answered(client.send_command, "stop_brew", frame)
            if not told and not home.is_set() and not task.done():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(home.wait(), STOP_LATE_S)
        except CommandRefused as err:
            if not home.is_set() and not task.done():
                _LOGGER.error("xbloom.stop_brew: %s", err)
                raise _refused(err) from err   # it brews on, and is still followed
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("xbloom.stop_brew: the brew's link did not carry the stop: %s", err)
        finally:
            told = told or home.is_set() or task.done()
            if told and not task.done():
                task.add_done_callback(_forget)   # once the brew has read it
            else:
                _forget()
        if told:
            await _cancel_active_brew("stop_brew requested", by="home_assistant", only=task)
        return told

    async def handle_stop_brew(call) -> None:
        """Cancel an in-progress brew: stop the machine, then stop following it.

        (40519 is the recipe/auto stop from AppJ15AutoManager; the standalone
        brewer's APP_BREWER_STOP 4507 is a different command for manual pours.)
        A brew under way is stopped over the link that follows it, before that
        link is let go: a brew is reported stopped only once the machine has
        been told. When it cannot be told that way, following ends, which frees
        a link a stuck brew was holding, and the stop goes over a new one. If
        that fails too the caller gets an error, and the brew ends as one whose
        outcome is unknown. A stop the machine refuses changes nothing.
        """
        from xbloom.ble import CMD_BREW_STOP, _build_frame

        from .ble_entities import held_session

        # A start still waiting to go out is called off (_dispatch_brew).
        brew_session["stops"] += 1
        stop_frame = _build_frame(CMD_BREW_STOP)  # 40519 full-process stop
        dead = None
        status = hass.states.get(PREP_BREW_STATUS)
        if (brew_session["waiting"] and not _brew_running()
                and (status is None or status.state not in PREP_BUSY)):
            # Nothing has reached the machine: calling the start off is all.
            _LOGGER.info("xbloom.stop_brew: called off a start that had not gone out")
            return
        # Before the machine has taken the brew, ending the task comes first:
        # a stop sent between two steps would be followed by execute.
        if entry.runtime_data.following_brew and brew_session["client"] is not None:
            session = held_session(entry)
            if await _stop_over_the_brews_link(stop_frame):
                _LOGGER.info("xbloom.stop_brew: stop sent over the brew's link")
                return
            dead = session if session is held_session(entry) else None

        brew_session["unsent_stop"] = None
        await _cancel_active_brew("stop_brew requested", by="unsent")
        unsent, brew_session["unsent_stop"] = brew_session["unsent_stop"], None
        try:
            if unsent is None or unsent.reached:
                await _send_stop("stop_brew", stop_frame, dead)
        except BaseException as err:
            _LOGGER.error("xbloom.stop_brew: the stop was not sent: %s", err)
            if unsent is not None:
                hass.bus.async_fire(
                    "xbloom_brew_timeout", {**unsent.unknown, "reason": "stop_failed"})
            raise
        else:
            _LOGGER.info("xbloom.stop_brew: stop sent")
            if unsent is not None:
                hass.bus.async_fire("xbloom_brew_stopped", unsent.stopped)
        finally:
            if unsent is not None:
                # Put off until now: it can turn Connect off.
                hass.async_create_task(preparer.async_brew_ended(unsent.used))

    # ------------------------------------------------------------------ #
    # Debug services: xbloom.ble_connect / xbloom.ble_disconnect         #
    # Probe the BLE link without touching the brew flow — useful when    #
    # diagnosing connection failures.                                     #
    # ------------------------------------------------------------------ #
    async def handle_ble_connect(call) -> None:
        """Open BLE → handshake (echo-gated) → disconnect. Logs every step.

        Doubles as the safe, no-coffee validation of the send-and-confirm
        (ACK-gating) layer: it drives the real send path for the harmless
        handshake (8100, no grind/brew/motion) and reports whether the
        machine's FFE2 echo arrived — confirming the echo stream works over
        this host's actual BLE stack without touching the brew flow.
        """
        from xbloom.ble import (
            CMD_HANDSHAKE,
            HANDSHAKE_DATA,
            _build_frame,
        )

        from .ble_entities import held_session

        # The probe exists to open a connection of its own, which would tear
        # a held Connect session down — and a held session already proves the
        # link works.
        if held_session(entry) is not None:
            _LOGGER.warning(
                "xbloom.ble_connect: the Connect session holds the link — "
                "not probing, it would tear the session down",
            )
            return

        ble_name = _resolve_ble_name(entry)
        if not ble_name:
            _LOGGER.error("xbloom.ble_connect: BLE name unknown")
            raise _not_configured()

        ble_device = await _resolve_ble_device(hass, entry, ble_name)
        if ble_device is None:
            _LOGGER.error("xbloom.ble_connect: HA bluetooth has not seen %r", ble_name)
            raise _not_found(ble_name)

        _LOGGER.info("xbloom.ble_connect: opening connection to %s …", ble_name)
        try:
            ble_client = machine_client(hass, entry, ble_device, on_event=_dispatch_ble_event)
            async with ble_client:
                _LOGGER.info("xbloom.ble_connect: ✓ connected")
                handshake = _build_frame(CMD_HANDSHAKE, list(HANDSHAKE_DATA))
                # send_command subscribes to FFE2 (best-effort) and waits for
                # the 8100 echo — the ACK layer exercised end-to-end, safely.
                confirmed = await ble_client.send_command("handshake", handshake)
                if confirmed:
                    _LOGGER.info(
                        "xbloom.ble_connect: ✓ handshake echo CONFIRMED on FFE2 "
                        "— send-and-confirm layer works on this BLE stack"
                    )
                elif ble_client._notify_active:  # noqa: SLF001
                    _LOGGER.warning(
                        "xbloom.ble_connect: ✗ FFE2 subscribed but NO handshake "
                        "echo arrived — echo stream is not delivering (brew will "
                        "degrade to fixed-delay pacing)"
                    )
                else:
                    _LOGGER.warning(
                        "xbloom.ble_connect: ✗ FFE2 start_notify failed — no echo "
                        "stream available (brew tolerates this via fixed delays)"
                    )
            _LOGGER.info("xbloom.ble_connect: ✓ disconnected cleanly")
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("xbloom.ble_connect: connection failed: %s", err)

    # ------------------------------------------------------------------ #
    # Simple-command services                                    #
    # tare / back_to_home / brew_pause / brew_resume — every one is a    #
    # single-frame BLE write with no parameters. Factor through one      #
    # helper so the connect-on-demand boilerplate isn't repeated.        #
    # ------------------------------------------------------------------ #
    async def _send_simple_command(*, label: str, packet: bytes) -> None:
        """Send a single FFE1 command frame to the machine.

        If a Connect (live) session is holding the BLE link, send the frame over
        THAT session and stop — the machine accepts only one connection, so
        opening our own would fight the live session and tear it down. (That is
        exactly what made the dashboard Back-to-home drop Connect mid-navigation:
        the standalone service opened a second link and, on disconnect, killed
        the session, silencing every announcement after it.) When no session is
        held, fall back to the one-shot connect → echo-gated write → disconnect.
        A command that did not go out is an error to the caller: answered as
        done, a pause that never reached the machine read as one that had.
        """
        from xbloom.ble import CommandRefused

        from .ble_entities import ready_session, send_live_frame

        if brew_session["client"] is None:
            session = await ready_session(entry)
            if session is not None and not session.is_ready:
                # A link of its own would fight the one still opening.
                raise _command_failed(TimeoutError("no answer"))

        # Machine control is checked where each service is registered
        # (`_machine`), so pause, which is always allowed, is not refused here.
        if await send_live_frame(entry, packet, guarded=False):
            _LOGGER.info("xbloom.%s: ✓ sent over the held Connect session", label)
            return

        brew_client = brew_session["client"]
        if brew_client is not None:
            try:
                confirmed = await brew_client.send_command(label, packet)
            except CommandRefused as err:
                _LOGGER.error("xbloom.%s: %s", label, err)
                raise _refused(err) from err
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("xbloom.%s: BLE dispatch failed: %s", label, err)
                raise _command_failed(err) from err
            _LOGGER.info(
                "xbloom.%s: ✓ sent over the brew's link (echo %s)",
                label, "confirmed" if confirmed else "unconfirmed",
            )
            return

        ble_name = _resolve_ble_name(entry)
        if not ble_name:
            _LOGGER.error("xbloom.%s: BLE name unknown", label)
            raise _not_configured()

        ble_device = await _resolve_ble_device(hass, entry, ble_name)
        if ble_device is None:
            _LOGGER.error(
                "xbloom.%s: HA bluetooth has not seen %r", label, ble_name,
            )
            raise _not_found(ble_name)

        try:
            ble_client = machine_client(hass, entry, ble_device, on_event=_dispatch_ble_event)
            async with ble_client:
                confirmed = await ble_client.send_command(label, packet)
            _LOGGER.info(
                "xbloom.%s: ✓ command sent over BLE %r (echo %s)",
                label, ble_name, "confirmed" if confirmed else "unconfirmed",
            )
        except CommandRefused as err:
            _LOGGER.error("xbloom.%s: %s", label, err)
            raise _refused(err) from err
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("xbloom.%s: BLE dispatch failed: %s", label, err)
            raise _command_failed(err) from err

    async def handle_tare(call) -> None:
        from xbloom.ble import packet_tare
        await _send_simple_command(label="tare", packet=packet_tare())

    async def handle_back_to_home(call) -> None:
        # 8022 is state-gated: the firmware REJECTS it from a live module screen
        # (grinder/brewer/scale) — it only exits from home/standby — yet still
        # echoes 8022, which previously read as a FALSE "home" while the machine
        # stayed on the module. The app leaves a module with its QUIT command
        # (grinder 8012 / brewer 8013 / scale 8014), which the fw routes home
        # (fw:1769-1783) and then emits 8023 activity=1. Pick the quit that
        # matches where we are; fall back to 8022 only from home/unknown.
        from xbloom.ble import (
            packet_back_to_home, packet_quit_brewer,
            packet_quit_grinder, packet_quit_scale,
        )
        st = hass.states.get("sensor.xbloom_studio_current_module")
        module = st.state if st and st.state not in ("unknown", "unavailable") else None
        builder = {
            "grinder": packet_quit_grinder,
            "brewer": packet_quit_brewer,
            "scale": packet_quit_scale,
        }.get(module, packet_back_to_home)
        await _send_simple_command(
            label=f"back_to_home({module or 'home'})", packet=builder(),
        )

    async def handle_brew_pause(call) -> None:
        from xbloom.ble import packet_brew_pause
        await _send_simple_command(
            label="brew_pause", packet=packet_brew_pause(),
        )

    async def handle_brew_resume(call) -> None:
        from xbloom.ble import packet_brew_resume
        await _send_simple_command(
            label="brew_resume", packet=packet_brew_resume(),
        )

    # ------------------------------------------------------------------ #
    # Standalone grinder + mode/source/unit set-* services       #
    # ------------------------------------------------------------------ #
    async def handle_grind(call) -> None:
        """xbloom.grind {size, speed, seconds} — 3-frame standalone grind.

        Holds BLE for the full grind duration (enter → start → sleep(seconds)
        → stop → disconnect). Caller sets `seconds`; only the stop frame ends
        the grind, so it is sent whatever interrupts the wait.
        """
        import asyncio as _asyncio

        from xbloom.ble import (
            CommandRefused, packets_grind,
        )

        from .ble_entities import ready_session

        size = int(call.data.get("size", 63))
        speed = int(call.data.get("speed", 100))
        seconds = float(call.data.get("seconds", 5))

        # While Connect holds the link the grind goes over it: a second link
        # would tear the session down and leave the dashboard on the grinder.
        session = await ready_session(entry)
        ble_device = None
        if session is None:
            ble_name = _resolve_ble_name(entry)
            if not ble_name:
                _LOGGER.error("xbloom.grind: BLE name unknown")
                raise _not_configured()
            ble_device = await _resolve_ble_device(hass, entry, ble_name)
            if ble_device is None:
                _LOGGER.error(
                    "xbloom.grind: HA bluetooth has not seen %r", ble_name,
                )
                raise _not_found(ble_name)

        enter, start, stop = packets_grind(size, speed)

        running = {"on": False}

        async def _grind(send) -> None:
            # enter → start are confirmed; the grind DURATION between start and
            # stop is caller-controlled. Both routes re-send only while the
            # machine sleeps — safe for a motion command like grind_start: it
            # never re-sends while the machine is awake, so it can't
            # double-start a grind.
            await send("grind_enter", enter)
            running["on"] = True
            try:
                await send("grind_start", start)
                _LOGGER.info(
                    "xbloom.grind: grinding for %.1fs (size=%d, speed=%d)",
                    seconds, size, speed,
                )
                await _asyncio.sleep(seconds)
            except CommandRefused:
                running["on"] = False   # nothing was started
                raise
            except BaseException:
                # Interrupted, or the start's answer lost: the grinder may be
                # running, and without a stop it runs until its chamber is empty.
                with contextlib.suppress(Exception):
                    running["on"] = not await send("grind_stop", stop)
                raise
            if not await _until_answered(send, "grind_stop", stop):
                # A link that died quietly raises nothing: stopped over another.
                raise TimeoutError("no answer to the stop")
            running["on"] = False

        try:
            if session is not None:
                await _grind(session.send_confirmed)
            else:
                ble_client = machine_client(hass, entry, ble_device, on_event=_dispatch_ble_event)
                async with ble_client:
                    await _grind(ble_client.send_command)
                    # Small post-stop hold so the machine settles before the
                    # link is dropped.
                    await _asyncio.sleep(1.5)
            _LOGGER.info("xbloom.grind: ✓ done")
        except asyncio.CancelledError:
            if running["on"]:
                with contextlib.suppress(HomeAssistantError):
                    await _send_stop("grind_stop", stop, session)
            raise
        except CommandRefused as err:
            _LOGGER.error("xbloom.grind: %s", err)
            raise _refused(err) from err
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("xbloom.grind: BLE dispatch failed: %s", err)
            if running["on"]:
                # The link died with the grinder on: stop it over another.
                with contextlib.suppress(HomeAssistantError):
                    await _send_stop("grind_stop", stop, session)
            raise _command_failed(err) from err

    async def handle_brew_standalone(call) -> None:
        """xbloom.brew_standalone — brew using standalone brewer mode (CMD 4506).

        Pours what the brewer entities hold: volume, flow rate, temperature,
        pattern and water source. A setting that cannot be read stops the pour
        rather than falling back to a default — this service once read ids no
        entity had, and poured 120 ml for every request without a word.
        """
        from xbloom.ble import (
            CommandRefused, build_brewer_standalone_frame,
        )

        from .ble_entities import ready_session

        settings = {
            "flow_rate": "number.xbloom_studio_brew_flow_rate",
            "volume": "number.xbloom_studio_brew_volume",
            "temperature": "number.xbloom_studio_brew_temperature",
            "pattern": "select.xbloom_studio_brew_pattern",
            "water_source": "select.xbloom_studio_water_source",
        }
        values: dict[str, str] = {}
        for key, entity_id in settings.items():
            s = hass.states.get(entity_id)
            if s is None or s.state in ("unknown", "unavailable"):
                _LOGGER.error(
                    "xbloom.brew_standalone: %s has no value — not pouring", entity_id,
                )
                raise refuse("setting_missing", entity=entity_id)
            values[key] = s.state

        flow_rate = float(values["flow_rate"])
        volume_ml = float(values["volume"])
        # The slider is the display scale (39 = RT … 96 = BP); 4506 takes wire °C.
        temp_c = spec.brew_temp_display_to_wire(float(values["temperature"]))
        pattern_name = values["pattern"]
        pattern_code = spec.PATTERN_NAME_TO_BYTE[pattern_name]
        water_source = values["water_source"]
        water_feed = spec.WATER_SOURCE_CODES[water_source]

        try:
            frame = build_brewer_standalone_frame(
                flow_rate, volume_ml, temp_c, water_feed, pattern_code,
            )
        except ValueError as err:
            _LOGGER.error("xbloom.brew_standalone: not pouring — %s", err)
            raise refuse("pour_refused", error=str(err)) from err

        # While Connect holds the link the pour goes over it: a second link
        # would tear the session down and leave the dashboard on the brewer.
        session = await ready_session(entry)
        ble_device = None
        if session is None:
            ble_name = _resolve_ble_name(entry)
            if not ble_name:
                _LOGGER.error("xbloom.brew_standalone: BLE name unknown")
                raise _not_configured()
            ble_device = await _resolve_ble_device(hass, entry, ble_name)
            if ble_device is None:
                _LOGGER.error(
                    "xbloom.brew_standalone: HA bluetooth has not seen %r", ble_name,
                )
                raise _not_found(ble_name)

        # brew_standalone (4506) is a motion command: both routes re-send only
        # while the machine sleeps, never while it is awake, so a pour cannot
        # be started twice.
        try:
            if session is not None:
                confirmed = await session.send_confirmed("brew_standalone", frame)
            else:
                ble_client = machine_client(hass, entry, ble_device, on_event=_dispatch_ble_event)
                async with ble_client:
                    confirmed = await ble_client.send_command("brew_standalone", frame)
        except CommandRefused as err:
            _LOGGER.error("xbloom.brew_standalone: %s", err)
            raise _refused(err) from err
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("xbloom.brew_standalone: BLE dispatch failed: %s", err)
            raise _command_failed(err) from err
        _LOGGER.info(
            "xbloom.brew_standalone: ✓ sent %s (flow=%.1f, vol=%.0fml, temp=%.0f°C, "
            "pattern=%s, water=%s, echo %s)",
            "over the held Connect session" if session is not None else "over its own link",
            flow_rate, volume_ml, temp_c, pattern_name, water_source,
            "confirmed" if confirmed else "unconfirmed",
        )

    async def handle_set_mode(call) -> None:
        from xbloom.ble import packet_mode
        mode = call.data["mode"]
        await _send_simple_command(
            label=f"set_mode[{mode}]", packet=packet_mode(mode),
        )

    async def handle_set_water_source(call) -> None:
        from xbloom.ble import packet_water_source
        source = call.data["source"]
        await _send_simple_command(
            label=f"set_water_source[{source}]",
            packet=packet_water_source(source),
        )

    async def handle_set_temp_unit(call) -> None:
        from xbloom.ble import packet_temp_unit
        unit = call.data["unit"]
        await _send_simple_command(
            label=f"set_temp_unit[{unit}]", packet=packet_temp_unit(unit),
        )

    async def handle_set_weight_unit(call) -> None:
        from xbloom.ble import packet_weight_unit
        unit = call.data["unit"]
        await _send_simple_command(
            label=f"set_weight_unit[{unit}]", packet=packet_weight_unit(unit),
        )

    # ------------------------------------------------------------------ #
    # Easy Mode slot writer                                              #
    # Push any locally-stored recipe (or a freshly-fetched share URL) to #
    # one of the machine's 3 on-device slots A/B/C.                      #
    # ------------------------------------------------------------------ #
    async def handle_write_slot(call) -> None:
        from xbloom.ble import (
            SLOT_INDEX, CommandRefused, packet_slot_write,
        )

        from .ble_entities import ready_session

        slot_letter = call.data["slot"].upper()
        slot_index = SLOT_INDEX[slot_letter]
        scale_on = bool(call.data.get("scale_on", True))

        recipe, recipe_name = await _resolve_recipe(
            share_url=call.data.get("share_url"),
            share_id=call.data.get("share_id"),
            recipe_name=call.data.get("recipe_name"),
            log_label=f"xbloom.write_slot[{slot_letter}]",
        )
        if recipe is None:
            return

        ble_name = _resolve_ble_name(entry)
        if not ble_name:
            _LOGGER.error("xbloom.write_slot: BLE name unknown")
            raise _not_configured()
        ble_device = await _resolve_ble_device(hass, entry, ble_name)
        if ble_device is None:
            _LOGGER.error(
                "xbloom.write_slot: HA bluetooth has not seen %r", ble_name,
            )
            raise _not_found(ble_name)

        try:
            packet = packet_slot_write(slot_index, recipe, scale_on=scale_on)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error(
                "xbloom.write_slot: failed to encode slot packet for '%s': %s",
                recipe_name, err,
            )
            if is_tea(recipe):
                with contextlib.suppress(ValueError, TypeError, OverflowError, AttributeError):
                    _check_tea_water(recipe)
                raise refuse("recipe_not_prepared", reason=str(err) or type(err).__name__) from err
            return

        # While Connect holds the link the write goes over it: a second link
        # would tear the session down.
        session = await ready_session(entry)
        try:
            if session is not None:
                await session.send_confirmed("write_slot", packet)
            else:
                ble_client = machine_client(hass, entry, ble_device, on_event=_dispatch_ble_event)
                async with ble_client:
                    await ble_client.send_command("write_slot", packet)
            _LOGGER.info(
                "xbloom.write_slot: ✓ '%s' written to slot %s on %s "
                "(%d bytes, scale=%s)",
                recipe_name, slot_letter, ble_name, len(packet), scale_on,
            )
        except CommandRefused as err:
            _LOGGER.error("xbloom.write_slot: %s", err)
            raise _refused(err) from err
        except Exception as err:  # noqa: BLE001
            _LOGGER.error(
                "xbloom.write_slot: BLE dispatch failed for '%s' → slot %s: %s",
                recipe_name, slot_letter, err,
            )

    async def handle_ble_disconnect(call) -> None:
        """Force-disconnect any HA-held BLE link to the machine (best-effort).

        We don't keep a long-lived client; this is mostly useful if a previous
        brew left a stale handle.
        """
        ble_name = _resolve_ble_name(entry)
        if not ble_name:
            _LOGGER.error("xbloom.ble_disconnect: BLE name unknown")
            raise _not_configured()

        ble_device = await _resolve_ble_device(hass, entry, ble_name)
        if ble_device is None:
            _LOGGER.warning("xbloom.ble_disconnect: HA bluetooth has not seen %r", ble_name)
            return

        try:
            from bleak import BleakClient
            client = BleakClient(ble_device)
            if client.is_connected:
                await client.disconnect()
                _LOGGER.info("xbloom.ble_disconnect: ✓ disconnected %s", ble_name)
            else:
                _LOGGER.info("xbloom.ble_disconnect: %s was already disconnected", ble_name)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("xbloom.ble_disconnect: %s", err)

    async def handle_refresh_status(call) -> None:
        """Briefly open BLE, capture the status reply snapshot, then disconnect.

        This is Method 1 (snapshot), decoupled from the Connect session: it
        refreshes the machine's status sensors (water, grind size, mode, water
        source, units, voltage, …) on demand — no persistent session required.
        Awaitable, so an automation can call this and *then* act on fresh data.
        The machine takes one connection at a time, so when a brew's own link
        or a Connect session already holds it, the handshake goes over that
        link instead: a second connection would tear it down.
        """

        from .ble_entities import held_session

        brew_client = brew_session["client"]
        if brew_client is not None and not entry.runtime_data.following_brew:
            # The brew is still sending its steps; its own handshake brings the
            # status reply, and a second one now would cross its answers.
            _LOGGER.info("xbloom.refresh_status: a brew is starting — its status reply is on the way")
            return
        holder = (
            brew_client if hasattr(brew_client, "read_status_snapshot")
            else held_session(entry)
        )
        if holder is not None:
            try:
                snap = await holder.read_status_snapshot(timeout=4.0)
            except RuntimeError:
                # The link holding the machine is still opening (its own
                # handshake brings the status reply) or has just closed.
                _LOGGER.info("xbloom.refresh_status: the link holding the machine is not ready — not refreshed")
                return
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("xbloom.refresh_status: BLE dispatch failed: %s", err)
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="connection_failed",
                    translation_placeholders={"error": str(err)},
                ) from err
            if snap is None:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_status")
            _LOGGER.info("xbloom.refresh_status: ✓ refreshed over the link already held")
            return

        ble_name = _resolve_ble_name(entry)
        if not ble_name:
            _LOGGER.error("xbloom.refresh_status: BLE name unknown")
            raise _not_configured()
        ble_device = await _resolve_ble_device(hass, entry, ble_name)
        if ble_device is None:
            _LOGGER.error(
                "xbloom.refresh_status: HA bluetooth has not seen %r", ble_name,
            )
            raise _not_found(ble_name)
        # Both failures are errors to the caller: returned as success, they
        # left the status sensors at their last value, which a caller then read
        # as the machine's state now.
        try:
            ble_client = machine_client(hass, entry, ble_device, on_event=_dispatch_ble_event)
            async with ble_client:
                snap = await ble_client.read_status_snapshot(timeout=4.0)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("xbloom.refresh_status: BLE dispatch failed: %s", err)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="connection_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        if snap is None:
            _LOGGER.warning(
                "xbloom.refresh_status: connected but no status reply captured "
                "(FFE2 notify may be unavailable)"
            )
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="no_status",
            )
        _LOGGER.info("xbloom.refresh_status: ✓ refreshed from the status reply")

    def _machine(handler):
        """The handler, refused while Machine Control is off."""
        async def guarded(call):
            require_machine_control(entry)
            return await handler(call)
        return guarded

    hass.services.async_register(
        DOMAIN,
        "start_brew",
        _machine(handle_start_brew),
        supports_response=SupportsResponse.OPTIONAL,
        schema=vol.Schema({
            vol.Optional("recipe_name"): str,
            vol.Optional("share_url"): str,
            vol.Optional("share_id"): str,
            vol.Optional("use_preground"): bool,
            # Brew-customizer one-off overrides (scale pours to dose×ratio).
            vol.Optional("dose"): vol.Coerce(float),
            vol.Optional("ratio"): vol.Coerce(float),
            vol.Optional("grind_size"): vol.Coerce(int),
            vol.Optional("temperature"): vol.Coerce(float),
            # Coffee Lab: the bag this brew's coffee comes from, or none.
            vol.Optional("bean_id"): str,
            vol.Optional("unattributed"): bool,
            # Anything; returned unchanged in every event of this brew.
            vol.Optional("context"): object,
            # A configured callback target, told how this brew goes.
            vol.Optional("notify_target"): str,
            vol.Optional("notify_progress"): bool,
        }),
    )
    hass.services.async_register(
        DOMAIN,
        "prepare_brew",
        _machine(handle_prepare_brew),
        schema=vol.Schema({
            vol.Optional("recipe_name"): str,
            vol.Optional("use_preground"): bool,
            vol.Optional("dose"): vol.Coerce(float),
            vol.Optional("ratio"): vol.Coerce(float),
            vol.Optional("grind_size"): vol.Coerce(int),
            vol.Optional("temperature"): vol.Coerce(float),
            vol.Optional("bean_id"): str,
            vol.Optional("unattributed"): bool,
            # False: answer once preparing has started; Recipe Ready says how
            # it went, and a start waits for it.
            vol.Optional("wait", default=True): bool,
        }),
    )
    hass.services.async_register(DOMAIN, "cancel_preparation", handle_cancel_preparation)
    hass.services.async_register(DOMAIN, "stop_brew", handle_stop_brew)
    hass.services.async_register(DOMAIN, "ble_connect", _machine(handle_ble_connect))
    hass.services.async_register(DOMAIN, "ble_disconnect", handle_ble_disconnect)
    hass.services.async_register(DOMAIN, "refresh_status", handle_refresh_status)
    hass.services.async_register(DOMAIN, "tare", _machine(handle_tare))
    hass.services.async_register(DOMAIN, "back_to_home", _machine(handle_back_to_home))
    hass.services.async_register(DOMAIN, "brew_pause", handle_brew_pause)
    hass.services.async_register(DOMAIN, "brew_resume", _machine(handle_brew_resume))

    # Standalone grind + mode/source/unit setters
    hass.services.async_register(
        DOMAIN, "grind", _machine(handle_grind),
        schema=vol.Schema({
            vol.Optional("size", default=63): vol.All(
                vol.Coerce(int),
                vol.Range(
                    min=int(spec.field("grind_size").min),
                    max=int(spec.field("grind_size").max),
                ),
            ),
            vol.Optional("speed", default=100): vol.All(
                vol.Coerce(int),
                vol.Range(
                    min=int(spec.field("grinder_speed_rpm").min),
                    max=int(spec.field("grinder_speed_rpm").max),
                ),
            ),
            vol.Optional("seconds", default=5): vol.All(
                vol.Coerce(float), vol.Range(min=1, max=30),
            ),
        }),
    )
    hass.services.async_register(DOMAIN, "brew_standalone", _machine(handle_brew_standalone))
    hass.services.async_register(
        DOMAIN, "set_mode", _machine(handle_set_mode),
        schema=vol.Schema({vol.Required("mode"): vol.In(list(spec.MODES))}),
    )
    hass.services.async_register(
        DOMAIN, "set_water_source", _machine(handle_set_water_source),
        schema=vol.Schema({vol.Required("source"): vol.In(list(spec.WATER_SOURCE_CODES))}),
    )
    hass.services.async_register(
        DOMAIN, "set_temp_unit", _machine(handle_set_temp_unit),
        schema=vol.Schema({vol.Required("unit"): vol.In(list(spec.TEMP_UNIT_CODES))}),
    )
    hass.services.async_register(
        DOMAIN, "set_weight_unit", _machine(handle_set_weight_unit),
        schema=vol.Schema({vol.Required("unit"): vol.In(list(spec.WEIGHT_UNIT_CODES))}),
    )

    # Easy Mode slot writer
    hass.services.async_register(
        DOMAIN, "write_slot", _machine(handle_write_slot),
        schema=vol.Schema({
            vol.Required("slot"): vol.In(list(spec.SLOTS)),
            vol.Optional("recipe_name"): str,
            vol.Optional("share_url"): str,
            vol.Optional("share_id"): str,
            vol.Optional("scale_on", default=True): bool,
        }),
    )

    # ── Recipe CRUD services (voice OS / external callers) ────────────────
    # All five return response data so REST callers get results directly.

    async def handle_list_recipes(call) -> dict:
        coordinator = entry.runtime_data.coordinator
        return {"recipes": coordinator.data or []}

    async def handle_get_recipe(call) -> dict:
        name = call.data["name"]
        coordinator = entry.runtime_data.coordinator
        recipe = next(
            (r for r in (coordinator.data or []) if r.get("name") == name), None
        )
        # The doses its cup can brew, so a caller can offer only those.
        window = dose_window(recipe) if recipe else None
        return {"recipe": recipe, "dose_range": {"min": window[0], "max": window[1]} if window else None}

    # -- Community hub: recipes others shared, read without an account ----- #
    # A hub recipe is brewed or slotted through its share_url, which the brew
    # services already take, so nothing here writes to the machine.

    async def handle_search_community(call) -> dict:
        filters = {
            arg: call.data[arg]
            for arg in (
                "keyword", "kind", "source", "origins", "varietals",
                "processes", "roasts", "flavors", "cup_types", "sort", "page", "page_size",
            )
            if arg in call.data
        }
        try:
            result = await community.search(machine=COMMUNITY_MACHINE, **filters)
        except ValueError as err:  # a filter name the hub does not list
            return {"ok": False, "error": str(err)}
        except HUB_ERRORS as err:
            _LOGGER.warning("xbloom.search_community: %s", err)
            return {"ok": False, "error": hub_text(str(err))}
        return {"ok": True, **result}

    async def handle_get_community_recipe(call) -> dict:
        # An id can come from anywhere, so the search's Studio filter is not
        # enough: studio_recipe refuses a recipe for another machine too.
        try:
            recipe = await studio_recipe(community, call.data["recipe_id"])
        except NotForThisMachine as err:
            return {"ok": False, "error": str(err)}
        except HUB_ERRORS as err:
            _LOGGER.warning("xbloom.get_community_recipe: %s", err)
            return {"ok": False, "error": hub_text(str(err))}
        return {"ok": True, "recipe": recipe}

    async def handle_suggest_community(call) -> dict:
        """Community recipes to try, for the bag in use unless told otherwise."""
        bag = None
        country, process = call.data.get("origin"), call.data.get("process")
        coffee = {k: call.data.get(k) for k in ("varietal", "roast")}
        if not (country or process or any(coffee.values())):
            try:
                bag = await active_bag(entry.runtime_data.coffee_lab)
            except STORE_UNREACHABLE as err:
                return {"ok": False, "error": str(err) or type(err).__name__}
            country, process = getattr(bag, "country", None), getattr(bag, "process", None)
            coffee = bag_coffee(bag)
        try:
            found = await suggest(
                community, entry.runtime_data.coordinator.data or [], country, process,
                bag_remaining_g(bag), entry.runtime_data.community.names, **coffee,
                drink=call.data.get("drink", entry.runtime_data.community.drink),
            )
        except HUB_ERRORS as err:
            _LOGGER.warning("xbloom.suggest_community: %s", err)
            return {"ok": False, "error": hub_text(str(err))}
        return {"ok": True, "bag": getattr(bag, "name", None), **found}

    async def handle_build_recipe(call) -> dict:
        """Snap loose recipe fields onto the machine's grid, then validate.

        The entry point for callers who have a recipe in the shape a person
        described it — a web recipe, something asked for out loud — rather
        than a form-validated draft. Values that are merely off the grid are
        moved onto it and reported in `adjustments`, so the caller can say
        what changed; only faults that cannot be snapped away come back as
        `errors`. With `save`, the result is stored in one round trip:
        replacing the recipe named by `id` when one is given, otherwise
        adding a new one.
        """
        fields = dict(call.data)
        save = bool(fields.pop("save", False))
        apply_defaults = bool(fields.pop("apply_brew_defaults", True))
        # The rest of the service surface calls this field `dose`; the recipe
        # dict and the validator call it `dose_g`.
        if "dose" in fields:
            fields["dose_g"] = fields.pop("dose")
        raw_pours = fields.pop("pours_json", None)
        if raw_pours is not None:
            try:
                pours = json.loads(raw_pours)
            except json.JSONDecodeError as err:
                return {"ok": False, "error": f"Invalid pours_json: {err}"}
            if not isinstance(pours, list):
                return {"ok": False, "error": "pours_json must be a JSON array"}
            fields["pours"] = pours

        result = recipe_build.build(fields, apply_brew_defaults=apply_defaults)
        payload: dict = {
            "ok": result.ok,
            "recipe": result.recipe,
            "adjustments": result.adjustments,
            "errors": result.errors,
        }
        if not result.ok:
            payload["error"] = _describe_errors(result.errors)
            _LOGGER.warning("xbloom.build_recipe: rejected — %s", result.errors)
            return payload
        if result.adjustments:
            _LOGGER.info(
                "xbloom.build_recipe: adapted '%s' — %s",
                result.recipe["name"], "; ".join(result.adjustments),
            )
        if save:
            coordinator = entry.runtime_data.coordinator
            try:
                if recipe_id := call.data.get("id"):
                    stored = next(
                        (r for r in coordinator.data or [] if str(r.get("id")) == str(recipe_id)), None)
                    saved = result.recipe
                    if stored is not None:
                        # This service has no word for bypass water: it stays as saved.
                        saved = edited(stored, {
                            k: v for k, v in saved.items() if not k.startswith("bypass_")})
                    await coordinator.async_replace_recipe(saved)
                    payload["recipe"] = saved
                else:
                    result.recipe["name"] = await coordinator.async_add_recipe(result.recipe)
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("xbloom.build_recipe: save failed: %s", err)
                return {**payload, "ok": False, "error": str(err)}
            _LOGGER.info("xbloom.build_recipe: saved '%s'", result.recipe["name"])
        payload["saved"] = save
        payload["name"] = result.recipe["name"]
        return payload

    async def handle_add_recipe(call) -> dict:
        try:
            recipe = json.loads(call.data["recipe_json"])
        except (json.JSONDecodeError, KeyError) as err:
            return {"ok": False, "error": f"Invalid recipe_json: {err}"}
        recipe = normalize_recipe(recipe)
        errors = validate_recipe(recipe)
        if errors:
            _LOGGER.warning("xbloom.add_recipe: rejected — %s", errors)
            return {"ok": False, "error": _describe_errors(errors), "errors": errors}
        coordinator = entry.runtime_data.coordinator
        name = await coordinator.async_add_recipe(
            with_exact_ratio(recipe), replace=call.data["replace"])
        _LOGGER.info("xbloom.add_recipe: added '%s'", name)
        return {"ok": True, "name": name}

    def _water_of(recipe: dict) -> tuple:
        return (recipe.get("dose_g"), recipe.get("ratio"), recipe.get("water_ratio"),
                [p.get("volume_ml") for p in recipe.get("pours") or []])

    async def handle_update_recipe(call) -> dict:
        try:
            recipe = json.loads(call.data["recipe_json"])
        except (json.JSONDecodeError, KeyError) as err:
            return {"ok": False, "error": f"Invalid recipe_json: {err}"}
        recipe = normalize_recipe(recipe)
        errors = validate_recipe(recipe)
        coordinator = entry.runtime_data.coordinator
        stored = next((r for r in coordinator.data or []
                       if str(r.get("id")) == str(recipe.get("id"))), None)
        # An app recipe can hold water off this validator's half steps (1:16.2);
        # an edit that leaves its water alone is not refused for it.
        if stored is not None and _water_of(normalize_recipe(stored)) == _water_of(recipe):
            if errors.get("pours") == "volume_total_mismatch":
                del errors["pours"]
            # Nor is its ratio rounded: the account and the sliders read it.
            recipe = {k: v for k, v in recipe.items() if k not in ("ratio", "water_ratio")} | {
                k: stored[k] for k in ("ratio", "water_ratio") if k in stored}
        if errors:
            _LOGGER.warning("xbloom.update_recipe: rejected — %s", errors)
            return {"ok": False, "error": _describe_errors(errors), "errors": errors}
        await coordinator.async_replace_recipe(with_exact_ratio(recipe))
        _LOGGER.info("xbloom.update_recipe: updated '%s'", recipe.get("name"))
        return {"ok": True, "name": recipe["name"].strip()}

    async def handle_save_scaled_recipe(call) -> dict:
        """Brew customizer 'Save as new recipe': scale the selected recipe by the
        customizer's dose/ratio/grind/temperature and save it as a NEW recipe (local when
        logged out; cloud + local mirror when logged in). Never overwrites the
        source (the id is stripped)."""
        from xbloom.brew_scale import scale_recipe

        new_name = (call.data.get("new_name") or "").strip()
        if not new_name:
            return {"ok": False, "error": "new_name is required"}
        recipe, _ = await _resolve_recipe(
            recipe_name=call.data.get("recipe_name"),
            log_label="xbloom.save_scaled_recipe",
        )
        if recipe is None:
            return {"ok": False, "error": "recipe not found"}
        tea = is_tea(recipe)
        if tea:
            scaled = recipe.copy()
        else:
            # As for a brew: the recipe's own dose is the recipe's to keep.
            if call.data["dose"] != float(recipe.get("dose_g") or -1):
                check_dose(recipe, call.data["dose"])
            scaled = scale_recipe(
                recipe,
                dose_g=float(call.data["dose"]),
                ratio=float(call.data["ratio"]),
                grind_size=int(call.data["grind_size"]),
            )
        if call.data.get("temperature") is not None:
            scaled = _at_temperature(scaled, call.data["temperature"])
        scaled["name"] = new_name
        scaled.pop("id", None)          # a NEW recipe, not an overwrite
        coordinator = entry.runtime_data.coordinator
        try:
            new_name = await coordinator.async_add_recipe(scaled)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("xbloom.save_scaled_recipe: %s", err)
            return {"ok": False, "error": str(err)}
        _LOGGER.info("xbloom.save_scaled_recipe: saved '%s'", new_name)
        return {"ok": True, "name": new_name, **({"is_tea": True} if tea else {})}

    async def handle_delete_recipe(call) -> dict:
        name = call.data["name"]
        coordinator = entry.runtime_data.coordinator
        removed = await coordinator.async_remove_recipe(name)
        if removed:
            _LOGGER.info("xbloom.delete_recipe: deleted '%s'", name)
        else:
            _LOGGER.warning("xbloom.delete_recipe: '%s' not found", name)
        return {"ok": removed, "name": name}

    def _recipe_id(recipes: list[dict], call, not_found: str) -> str:
        """The id a call names, by `id` or by exact name."""
        if call.data.get("id"):
            return str(call.data["id"])
        name = call.data.get("name")
        if not name:
            raise refuse("recipe_required")
        match = next((r for r in recipes if r.get("name") == name), None)
        if match is None:
            raise refuse(not_found, name=name,
                         available=", ".join(r["name"] for r in recipes))
        return str(match["id"])

    async def handle_archive_recipe(call) -> dict:
        coordinator = entry.runtime_data.coordinator
        recipe_id = _recipe_id(coordinator.data or [], call, "recipe_not_found")
        archived = await coordinator.async_archive_recipe(
            recipe_id, call.data["remove_from_cloud"]
        )
        return {"name": archived["recipe"]["name"], "id": recipe_id, "cloud": archived["cloud"]}

    async def handle_restore_recipe(call) -> dict:
        coordinator = entry.runtime_data.coordinator
        archived = [e["recipe"] for e in coordinator.archive.entries]
        recipe_id = _recipe_id(archived, call, "archived_recipe_not_found")
        how = await coordinator.async_restore_recipe(recipe_id)
        return {"id": recipe_id, "restored": how}

    async def handle_list_archived_recipes(call) -> dict:
        coordinator = entry.runtime_data.coordinator
        await coordinator.archive.async_load()
        return {"recipes": [
            {"id": e["recipe"].get("id"), "name": e["recipe"].get("name"),
             "archived_at": e["archived_at"], "cloud": e["cloud"]}
            for e in coordinator.archive.entries
        ]}

    hass.services.async_register(
        DOMAIN, "archive_recipe", handle_archive_recipe,
        schema=vol.Schema({
            vol.Optional("name"): str,
            vol.Optional("id"): str,
            vol.Optional("remove_from_cloud", default=False): bool,
        }),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN, "restore_recipe", handle_restore_recipe,
        schema=vol.Schema({vol.Optional("name"): str, vol.Optional("id"): str}),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN, "list_archived_recipes", handle_list_archived_recipes,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, "list_recipes", handle_list_recipes,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, "get_recipe", handle_get_recipe,
        schema=vol.Schema({vol.Required("name"): str}),
        supports_response=SupportsResponse.ONLY,
    )

    def _names(value) -> list[str]:
        """A list of hub names, from a list or one comma-separated string."""
        items = value if isinstance(value, list) else str(value).split(",")
        return [str(v).strip() for v in items if str(v).strip()]

    hass.services.async_register(
        DOMAIN, "search_community", handle_search_community,
        schema=vol.Schema({
            vol.Optional("keyword"): str,
            vol.Optional("kind"): vol.In(list(COMMUNITY_KINDS)),
            vol.Optional("source"): vol.In(list(COMMUNITY_SOURCES)),
            **{
                vol.Optional(arg): _names
                for arg in ("origins", "varietals", "processes", "roasts", "flavors", "cup_types")
            },
            vol.Optional("sort", default="date"): vol.In(list(COMMUNITY_SORTS)),
            vol.Optional("page", default=1): vol.All(vol.Coerce(int), vol.Range(min=1)),
            vol.Optional("page_size", default=COMMUNITY_PAGE_SIZE): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=50),
            ),
        }),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, "suggest_community", handle_suggest_community,
        schema=vol.Schema({
            **{vol.Optional(key): str for key in ("origin", "process", "varietal", "roast")},
            vol.Optional("drink"): vol.In(list(DRINKS)),
        }),
        supports_response=SupportsResponse.ONLY,
    )
    async def handle_xbloom_picks(call) -> dict:
        """For You, Trending or Tea for the signed-in account."""
        recipes = await entry.runtime_data.community.async_picks(call.data["kind"])
        return {"ok": True, "kind": call.data["kind"], "recipes": recipes}

    async def handle_save_shared_recipe(call) -> dict:
        """The recipe an xBloom share link holds, put in the library."""
        name = await entry.runtime_data.community.async_save_link(call.data["share_url"])
        return {"ok": True, "name": name} if call.return_response else None

    hass.services.async_register(
        DOMAIN, "xbloom_picks", handle_xbloom_picks,
        schema=vol.Schema({vol.Required("kind"): vol.In(["for_you", "trending", "tea"])}),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, "save_shared_recipe", handle_save_shared_recipe,
        schema=vol.Schema({vol.Required("share_url"): str}),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN, "get_community_recipe", handle_get_community_recipe,
        schema=vol.Schema({vol.Required("recipe_id"): vol.Coerce(int)}),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, "build_recipe", handle_build_recipe,
        # `name` is deliberately Optional here: the builder reports a missing
        # name as a structured `name_required` error the caller can relay,
        # which is more use to a voice agent than a schema exception.
        schema=vol.Schema({
            vol.Optional("name"): str,
            vol.Optional("dose"): vol.Coerce(float),
            vol.Optional("ratio"): vol.Any(str, vol.Coerce(float)),
            vol.Optional("grind_size"): vol.Coerce(int),
            vol.Optional("grinder_speed_rpm"): vol.Coerce(int),
            vol.Optional("cup_type"): vol.Any(str, vol.Coerce(int)),
            vol.Optional("pour_count"): vol.Coerce(int),
            vol.Optional("pours_json"): str,
            vol.Optional("id"): str,
            vol.Optional("save", default=False): bool,
            vol.Optional("apply_brew_defaults", default=True): bool,
        }),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, "add_recipe", handle_add_recipe,
        schema=vol.Schema({
            vol.Required("recipe_json"): str,
            vol.Optional("replace", default=True): bool,
        }),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, "update_recipe", handle_update_recipe,
        schema=vol.Schema({vol.Required("recipe_json"): str}),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, "delete_recipe", handle_delete_recipe,
        schema=vol.Schema({vol.Required("name"): str}),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, "save_scaled_recipe", handle_save_scaled_recipe,
        schema=vol.Schema({
            vol.Required("new_name"): str,
            vol.Required("dose"): vol.Coerce(float),
            vol.Required("ratio"): vol.Coerce(float),
            vol.Required("grind_size"): vol.Coerce(int),
            vol.Optional("temperature"): vol.Coerce(float),
            vol.Optional("recipe_name"): str,
        }),
        supports_response=SupportsResponse.ONLY,
    )

    # One announcement at a time for every xBloom blueprint (announce.py).
    from .announce import AnnouncementQueue
    from .announce import media_players as announce_media_players
    from .announce import notify_service as announce_notify_service
    from .announce import script_entity as announce_script
    from .announce import tts_engine as announce_tts_engine
    entry.runtime_data.announcements = AnnouncementQueue(
        hass.services.async_call,
        create_task=lambda coro: entry.async_create_background_task(
            hass, coro, "xbloom announcements"),
    )
    entry.async_on_unload(lambda: entry.runtime_data.announcements.stop())

    async def handle_announce(call) -> None:
        entry.runtime_data.announcements.add({
            "message": str(call.data["message"]), "method": call.data.get("method", "alexa"),
            "targets": announce_media_players(call.data.get("targets")),
            "tts_engine": announce_tts_engine(call.data.get("tts_engine")),
            "notify_service": announce_notify_service(call.data.get("notify_service")),
            "script": announce_script(call.data.get("script")),
            "language": call.data.get("language") or "",
            "problem": call.data.get("problem", False),
            "alexa_type": call.data.get("alexa_type") or "tts",
            "kind": call.data.get("kind") or "announcement",
            "context": call.context,
        })

    async def handle_wait_for_announcements(call) -> None:
        await entry.runtime_data.announcements.async_wait_quiet(
            timeout=float(call.data.get("timeout_s", 60)))

    hass.services.async_register(
        DOMAIN, "announce", handle_announce,
        schema=vol.Schema({
            # A message rendered from a template may arrive as a number.
            vol.Required("message"): vol.Coerce(str),
            vol.Optional("method", default="alexa"): vol.In(["alexa", "tts", "notify", "script"]),
            vol.Optional("targets"): announce_media_players,
            vol.Optional("tts_engine"): announce_tts_engine,
            vol.Optional("notify_service"): announce_notify_service,
            vol.Optional("script"): announce_script,
            # For a script: the message's language, and whether it is a
            # problem (a brew that failed, a machine fault) rather than news.
            vol.Optional("language", default=""): vol.Any("", "en", "ar"),
            # A blueprint renders it from a template, as text.
            vol.Optional("problem", default=False): vol.All(
                vol.Coerce(str), vol.Lower, vol.In(["true", "false"]), lambda v: v == "true"),
            vol.Optional("alexa_type", default="tts"): vol.In(["tts", "announce"]),
            vol.Optional("kind", default="announcement"): vol.In(["announcement", "story"]),
        }),
    )
    hass.services.async_register(
        DOMAIN, "wait_for_announcements", handle_wait_for_announcements,
        schema=vol.Schema({vol.Optional("timeout_s", default=60): vol.Coerce(float)}),
    )

    for svc in (
        "announce", "wait_for_announcements",
        "start_brew", "prepare_brew", "cancel_preparation", "stop_brew", "ble_connect", "ble_disconnect",
        "refresh_status",
        "tare", "back_to_home", "brew_pause", "brew_resume",
        "brew_standalone",
        "grind", "set_mode", "set_water_source",
        "set_temp_unit", "set_weight_unit",
        "write_slot",
        "build_recipe",
        "list_recipes", "get_recipe", "add_recipe", "update_recipe", "delete_recipe",
        "archive_recipe", "restore_recipe", "list_archived_recipes",
        "search_community", "suggest_community", "get_community_recipe",
        "xbloom_picks", "save_shared_recipe",
        "save_scaled_recipe",
    ):
        entry.async_on_unload(
            lambda s=svc: hass.services.async_remove(DOMAIN, s)
        )

    # The AI tools call the services above, so they come and go with them.
    entry.async_on_unload(llm_api.async_register(hass, entry))

    # Brew Stories follow brews from here on; their entities read it.
    from .stories.runtime import StoryRuntime
    entry.runtime_data.stories = StoryRuntime(hass, entry)
    await entry.runtime_data.stories.async_setup()

    _LOGGER.debug("xbloom: loading platforms %s", PLATFORMS)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # The picks are kept prepared from here on, and a session that ends takes
    # what it held with it.
    entry.async_on_unload(preparer.async_start())

    @callback
    def _link_lost(_event) -> None:
        _forget_prepared()
        preparer.async_link_lost()

    for phase in ("stopped", "auto_stopped", "failed"):
        entry.async_on_unload(hass.bus.async_listen(f"xbloom_connect_{phase}", _link_lost))

    # After the platforms: callbacks follow the brew's entities by id.
    if targets := targets_from(entry.data.get(CONF_CALLBACK_TARGETS, {})):
        callbacks = Callbacks(hass, targets)
        entry.runtime_data.callbacks = callbacks
        entry.async_on_unload(callbacks.async_listen())
        entry.async_create_background_task(hass, callbacks.async_run(), "xbloom callbacks")
    # How each brew was is asked later, once it can have been tasted: on Home
    # Assistant's bus, and in a message to whoever started it (rating_calls.py).
    if entry.runtime_data.coffee_lab is not None:
        asker = RatingAsker(hass, entry.runtime_data.coffee_lab, entry.runtime_data.callbacks)
        asker.start()
        entry.async_on_unload(asker.stop)

    # Off the setup path: Home Assistant's blueprint store and the automations
    # it reloads need not be ready for the machine to be.
    entry.async_create_background_task(hass, _install_blueprints(hass), "xbloom blueprints")
    return True


async def _install_blueprints(hass: HomeAssistant) -> None:
    try:
        await async_install_blueprints(hass)
    except Exception:  # noqa: BLE001 — the integration works without them
        _LOGGER.exception("xbloom: the announcement blueprints were not installed")


async def async_unload_entry(hass: HomeAssistant, entry: XBloomConfigEntry) -> bool:
    """Unload a config entry — make sure the live session is stopped first."""
    runtime = entry.runtime_data
    listener = getattr(runtime, "live_session_listener", None)
    if listener is not None:
        try:
            await listener.stop()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Failed to stop live session during unload")
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    lab = getattr(runtime, "coffee_lab", None)
    if unloaded and lab is not None:
        # A reload starts another Coffee Lab from the same queue: a brew still
        # being written here would be written there as well.
        try:
            async with asyncio.timeout(COUNT_SETTLE_S):
                await lab.async_close()
        except TimeoutError:
            _LOGGER.warning("Coffee Lab: still counting a brew after %s s; unloading anyway", COUNT_SETTLE_S)
    return unloaded


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate older config entries to the current schema.

    v1 (cloud era):  access_token, refresh_token, device_id, product_id,
                     ble_name, mqtt_host, mqtt_port
    v2 (transition): same minus tokens/device_id, plus optional status_source
    v3 (BLE-only):   product_id + ble_name (mqtt_* / status_source dropped)
    v3.2:            the workflow entities hidden once, retired ones removed
                     (workflow_entities.py)
    """
    if entry.version < 3:
        _migrate_to_v3(hass, entry)
    if entry.version == 3 and entry.minor_version < 2:
        from homeassistant.helpers import entity_registry as er

        from .workflow_entities import hide_workflow_entities, remove_retired_entities

        registry = er.async_get(hass)
        entries = er.async_entries_for_config_entry(registry, entry.entry_id)
        hide_workflow_entities(registry, entries, er.RegistryEntryHider.INTEGRATION)
        remove_retired_entities(registry, entries)
        hass.config_entries.async_update_entry(entry, minor_version=2)
    return True


def _migrate_to_v3(hass: HomeAssistant, entry: ConfigEntry) -> None:
    drop = {
        "access_token", "refresh_token", "device_id",
        "mqtt_host", "mqtt_port", "status_source",
    }
    new_data = {k: v for k, v in entry.data.items() if k not in drop}
    _LOGGER.info(
        "Migrating xBloom config entry %s from v%s to v3 (BLE-only); kept keys: %s",
        entry.entry_id, entry.version, sorted(new_data.keys()),
    )
    hass.config_entries.async_update_entry(entry, data=new_data, version=3, minor_version=1)
