"""Config flow for the xBloom Studio integration — BLE-only.

Setup is one screen:

  * Bluetooth-discovery card → one-click confirm with no fields.
  * Manual entry → pick from a dropdown of currently-discovered ``XBLOOM *``
    advertisers, or type the BLE name (printed in the iOS app under
    *Settings → Machine*) if HA's Bluetooth integration can't see the
    machine right now.

No serial number, no account, no MQTT broker. Recipes are added afterwards
via the integration's options flow ("Add recipe by share URL").
"""
from __future__ import annotations

import re

import logging
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_address_present,
    async_discovered_service_info,
)
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector

from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .callbacks import target_problem
from .coffee_lab.notion import NotionClient, SetupProblem, async_find_or_create, page_id_from
from .coffee_lab import actions as coffee_lab_actions
from .coffee_lab.entities import bag_labels
from .coffee_lab.models import KINDS
from .coffee_lab.models import STATUSES
from .recipe_edit import edited, set_tea_water
from .tool_common import water_ratio
from .water import recipe_water_ml
from .const import (
    CONF_BLE_ADDRESS,
    CONF_BLE_NAME,
    CONF_CLOUD,
    CONF_BREWERS,
    CONF_CALLBACK_TARGETS,
    CONF_COFFEE_LAB,
    CONF_COFFEE_LAB_STORE,
    CONF_STOCK_LIST,
    CONF_STOCK_NOTIFY,
    CONF_NOTION_BEANS,
    CONF_NOTION_BREWS,
    CONF_NOTION_PAGE,
    CONF_NOTION_TOKEN,
    CONF_CLOUD_EMAIL,
    CONF_CLOUD_MEMBER_ID,
    CONF_CLOUD_PASSWORD,
    CONF_CLOUD_REMEMBER,
    CONF_CLOUD_TOKEN,
    CONF_IDLE_TIMEOUT,
    CONF_STORY_AGENT,
    CONF_PRODUCT_ID,
    DEFAULT_BREWERS,
    DOMAIN,
)
from xbloom.mode_listener import IDLE_TIMEOUT_SEC
from xbloom import recipe_build, spec
from xbloom.recipe_validate import (
    denom_to_ratio_str,
    snap_ratio,
    validate_recipe,
)


def _num_selector(rng: spec.NumRange, *, mode: str = "slider") -> "selector.NumberSelector":
    """Declarative bridge: build an HA NumberSelector from a spec NumRange.

    This is the seam the adapter talks to the core through — the UI asks the
    spec for a field's bounds and renders a control, instead of hardcoding
    min/max/step a second time. `unit_of_measurement` is omitted when the
    field has no unit, matching how these selectors were written by hand.
    """
    cfg: dict = {"min": rng.min, "max": rng.max, "step": rng.step, "mode": mode}
    if rng.unit:
        cfg["unit_of_measurement"] = rng.unit
    return selector.NumberSelector(selector.NumberSelectorConfig(**cfg))

_LOGGER = logging.getLogger(__name__)

_BLE_NAME_PREFIX = "XBLOOM "  # advertiser-name pattern; suffix is per-machine


def _serial_suffix(ble_name: str) -> str:
    """Return the suffix portion of an ``XBLOOM <suffix>`` advertiser name."""
    if not ble_name or not ble_name.startswith(_BLE_NAME_PREFIX):
        return ""
    return ble_name[len(_BLE_NAME_PREFIX):].strip()


class XBloomConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Bluetooth-first setup. No MQTT, no account, no serial entry required."""

    VERSION = 3  # bumped from v2 when MQTT + status_source were dropped
    MINOR_VERSION = 2  # 3.2: the workflow entities are hidden (workflow_entities.py)

    def __init__(self) -> None:
        self._discovered_ble_name: str | None = None
        self._discovered_address: str | None = None

    # ------------------------------------------------------------------ #
    # Bluetooth auto-discovery entry                                      #
    # ------------------------------------------------------------------ #
    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> FlowResult:
        """HA spotted an ``XBLOOM <suffix>`` advertiser."""
        ble_name = (discovery_info.name or "").strip()
        suffix = _serial_suffix(ble_name)
        if not suffix:
            return self.async_abort(reason="not_supported")

        unique_id = f"xbloom-{suffix}"
        await self.async_set_unique_id(unique_id)
        existing = self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, unique_id)
        if existing is not None and self._keep_saved_address(existing, discovery_info.address):
            return self.async_abort(reason="already_configured")
        # A machine already set up keeps its address current from here.
        self._abort_if_unique_id_configured(
            updates={CONF_BLE_ADDRESS: discovery_info.address},
        )

        # The entities and actions are one machine's: a second would share them.
        if self._async_current_entries(include_ignore=False):
            return self.async_abort(reason="single_instance_allowed")

        self._discovered_ble_name = ble_name
        self._discovered_address = discovery_info.address
        self.context["title_placeholders"] = {"name": ble_name}
        return await self.async_step_confirm()

    def _keep_saved_address(self, entry, address: str) -> bool:
        """Whether a rediscovery at `address` leaves the entry's saved address alone.

        A Bluetooth proxy can attach the machine's name to a neighbour's
        advertisements, so the name turning up elsewhere does not mean the
        machine moved. An address a connect already found to be another device
        is never taken, and a saved address still being heard is kept. One
        that went quiet moves: a machine whose Bluetooth board was replaced
        keeps its name and gets a new address.
        """
        from . import wrong_addresses

        if address in wrong_addresses(self.hass, entry.entry_id):
            return True
        saved = entry.data.get(CONF_BLE_ADDRESS)
        return bool(
            saved and saved != address
            and async_address_present(self.hass, saved, connectable=True)
        )

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """One-click confirm of a discovered machine."""
        if self._async_current_entries(include_ignore=False):
            return self.async_abort(reason="single_instance_allowed")
        ble_name = self._discovered_ble_name or ""
        if user_input is not None:
            return self._create_entry(
                ble_name=ble_name, address=self._discovered_address,
            )

        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders={"name": ble_name},
        )

    # ------------------------------------------------------------------ #
    # Manual user step                                                    #
    # ------------------------------------------------------------------ #
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Pick from discovery, or type the BLE name manually."""
        if self._async_current_entries(include_ignore=False):
            return self.async_abort(reason="single_instance_allowed")
        errors: dict[str, str] = {}
        discovered = await _gather_discovered_xbloom_names(self.hass)

        existing_ids = {e.unique_id for e in self._async_current_entries()}
        discovered = [
            n for n in discovered
            if f"xbloom-{_serial_suffix(n)}" not in existing_ids
        ]

        if user_input is not None:
            ble_name = (user_input.get(CONF_BLE_NAME) or "").strip()
            if not ble_name:
                errors[CONF_BLE_NAME] = "ble_name_required"
            elif not ble_name.startswith(_BLE_NAME_PREFIX) or not _serial_suffix(ble_name):
                errors[CONF_BLE_NAME] = "ble_name_invalid"
            else:
                suffix = _serial_suffix(ble_name)
                await self.async_set_unique_id(f"xbloom-{suffix}")
                self._abort_if_unique_id_configured()
                return self._create_entry(ble_name=ble_name)

        if discovered:
            ble_field = vol.In({n: n for n in discovered})
        else:
            ble_field = str

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_BLE_NAME): ble_field}),
            errors=errors,
            description_placeholders={"discovered_count": str(len(discovered))},
        )

    # ------------------------------------------------------------------ #
    # Reauth — the stored session token is no longer valid and cannot be  #
    # refreshed (password not remembered, or the credentials changed).    #
    # ------------------------------------------------------------------ #
    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> FlowResult:
        """Entry point when HA requests re-authentication for this entry."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Prompt for the password again and mint a fresh session token."""
        from homeassistant.helpers.aiohttp_client import async_get_clientsession

        from xbloom.cloud import XBloomCloudClient, language_type_for
        from xbloom.exceptions import XBloomAPIError

        entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        existing = (entry.data.get(CONF_CLOUD) or {}) if entry else {}
        email = existing.get(CONF_CLOUD_EMAIL, "")
        errors: dict[str, str] = {}

        if user_input is not None:
            password = user_input.get("password") or ""
            remember = bool(user_input.get("remember", True))
            if not password:
                errors["base"] = "credentials_required"
            else:
                client = XBloomCloudClient(
                    async_get_clientsession(self.hass),
                    language_type=language_type_for(self.hass.config.language),
                )
                try:
                    creds = await client.login(email, password)
                except XBloomAPIError as err:
                    _LOGGER.warning("xbloom cloud reauth failed: %s", err)
                    errors["base"] = "cloud_login_failed"
                else:
                    new_cloud = {
                        CONF_CLOUD_EMAIL: email,
                        CONF_CLOUD_MEMBER_ID: creds["memberId"],
                        CONF_CLOUD_TOKEN: creds["token"],
                        CONF_CLOUD_REMEMBER: remember,
                    }
                    if remember:
                        new_cloud[CONF_CLOUD_PASSWORD] = password
                    self.hass.config_entries.async_update_entry(
                        entry, data={**entry.data, CONF_CLOUD: new_cloud}
                    )
                    await self.hass.config_entries.async_reload(entry.entry_id)
                    return self.async_abort(reason="reauth_successful")

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({
                vol.Required("password"): selector.TextSelector(
                    selector.TextSelectorConfig(type="password")
                ),
                vol.Required(
                    "remember",
                    default=bool(existing.get(CONF_CLOUD_REMEMBER, True)),
                ): selector.BooleanSelector(),
            }),
            errors=errors,
            description_placeholders={"email": email},
        )

    # ------------------------------------------------------------------ #
    def _create_entry(self, *, ble_name: str, address: str | None = None) -> FlowResult:
        suffix = _serial_suffix(ble_name)
        data: dict[str, Any] = {CONF_BLE_NAME: ble_name}
        if suffix:
            data[CONF_PRODUCT_ID] = suffix
        # A machine picked by name learns its address on first use instead.
        if address:
            data[CONF_BLE_ADDRESS] = address
        return self.async_create_entry(title=ble_name, data=data)

    @staticmethod
    @config_entries.callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> "XBloomOptionsFlow":
        return XBloomOptionsFlow(config_entry)


async def _gather_discovered_xbloom_names(hass) -> list[str]:
    """BLE advertiser names matching ``XBLOOM ...`` HA can see right now."""
    try:
        infos = async_discovered_service_info(hass)
    except Exception as err:  # bluetooth integration may not be loaded
        _LOGGER.debug("Bluetooth discovery unavailable: %s", err)
        return []
    names: set[str] = set()
    for info in infos:
        name = (info.name or "").strip()
        if name.startswith(_BLE_NAME_PREFIX) and _serial_suffix(name):
            names.add(name)
    return sorted(names)


def _ratio_options() -> list[str]:
    """Discrete '1:N' options over the ratio grid, derived from the spec."""
    r = spec.RATIO_DENOM
    count = int(round((r.max - r.min) / r.step)) + 1
    return [denom_to_ratio_str(r.min + r.step * i) for i in range(count)]


# --------------------------------------------------------------------- #
# Options flow — manage the local recipe library.                       #
# --------------------------------------------------------------------- #
class XBloomOptionsFlow(config_entries.OptionsFlow):
    """Add or remove recipes after initial setup."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        # HA 2025.x makes OptionsFlow.config_entry a framework-managed
        # read-only property. Don't assign it; the framework injects it.
        self._draft: dict | None = None
        self._delete_target: dict | None = None
        self._post_save: dict | None = None
        self._pending_login: dict | None = None
        self._reconcile_count: int = 0
        self._bag_id: str | None = None
        # The bag as its form first showed it: what the form gives back
        # unchanged is not an edit, though a brew may have changed it since.
        self._bag_shown: Any = None
        self._coffee_lab: dict[str, Any] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        coordinator = self.config_entry.runtime_data.coordinator
        # The cloud entry is contextual: offer login when logged out, and
        # logout when logged in. Everything else (recipe CRUD) is identical —
        # the coordinator routes it to the cloud or local storage transparently.
        cloud_option = "cloud_logout" if coordinator.cloud_logged_in else "cloud_login"
        # Bags are offered only while Coffee Lab is on.
        bag_options = (
            ["add_bag", "edit_bag"]
            if self.config_entry.runtime_data.coffee_lab is not None
            else []
        )
        callback_options = ["add_callback_target"] + (
            ["remove_callback_target"]
            if self.config_entry.data.get(CONF_CALLBACK_TARGETS) else []
        )
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "create_recipe",
                "edit_recipe",
                "delete_recipe",
                "add_recipe",
                *bag_options,
                cloud_option,
                "connection",
                "coffee_lab",
                "brew_stories",
                *callback_options,
                "done",
            ],
        )

    async def async_step_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Set the idle auto-disconnect window for a Connect (live) session.

        HA holds the BLE link server-side, so — unlike the phone app, which the
        OS disconnects when it backgrounds — a session that no one closes would
        keep the machine from the iOS app indefinitely. This window is HA's
        substitute: after this many seconds of silence the session auto-ends and
        the machine returns to the app.
        """
        entry = self.config_entry
        current = int(entry.data.get(CONF_IDLE_TIMEOUT, IDLE_TIMEOUT_SEC))
        if user_input is not None:
            seconds = int(user_input["idle_timeout_s"])
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_IDLE_TIMEOUT: seconds}
            )
            # Reload so the Connect switch rebuilds its listener with the new
            # window.
            self.hass.async_create_task(
                self.hass.config_entries.async_reload(entry.entry_id)
            )
            return self.async_create_entry(title="", data={"_idle_timeout": seconds})

        return self.async_show_form(
            step_id="connection",
            data_schema=vol.Schema({
                vol.Required(
                    "idle_timeout_s", default=current,
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=60, max=1800, step=30, mode="slider",
                        unit_of_measurement="s",
                    )
                ),
            }),
        )

    async def async_step_brew_stories(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """The AI task that writes brew stories when Brew Stories is set to agent."""
        entry = self.config_entry
        current = entry.data.get(CONF_STORY_AGENT)
        if user_input is not None:
            data = {k: v for k, v in entry.data.items() if k != CONF_STORY_AGENT}
            if agent := user_input.get(CONF_STORY_AGENT):
                data[CONF_STORY_AGENT] = agent
            self.hass.config_entries.async_update_entry(entry, data=data)
            # Rebuilt so the Brew Stories select offers the agent, or no longer does.
            self.hass.async_create_task(
                self.hass.config_entries.async_reload(entry.entry_id)
            )
            return self.async_create_entry(title="", data={})
        return self.async_show_form(
            step_id="brew_stories",
            data_schema=vol.Schema({
                vol.Optional(
                    CONF_STORY_AGENT, description={"suggested_value": current},
                ): selector.EntitySelector(selector.EntitySelectorConfig(domain="ai_task")),
            }),
        )

    async def async_step_coffee_lab(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Switch Coffee Lab on or off; off by default.

        Turning it off hides its tool and entities but keeps what was stored,
        so turning it back on picks up where it was.
        """
        entry = self.config_entry
        current = bool(entry.data.get(CONF_COFFEE_LAB))
        brewers = list(entry.data.get(CONF_BREWERS, DEFAULT_BREWERS))
        store = entry.data.get(CONF_COFFEE_LAB_STORE, "local")
        errors: dict[str, str] = {}
        stock_list = str(entry.data.get(CONF_STOCK_LIST) or "")
        stock_notify = str(entry.data.get(CONF_STOCK_NOTIFY) or "")
        if user_input is not None:
            stock_list = str(user_input.get("stock_list") or "").strip()
            stock_notify = str(user_input.get("stock_notify") or "").strip()
            # Where a reminder to buy is sent: a notify service, nothing else.
            if stock_notify and not re.fullmatch(r"notify\.[a-z0-9_]+", stock_notify):
                errors["stock_notify"] = "notify_service_invalid"
            # Checked when chosen: one saved earlier and since gone must not
            # stop every other Coffee Lab setting from being changed.
            elif (stock_notify and stock_notify != entry.data.get(CONF_STOCK_NOTIFY)
                  and not self.hass.services.has_service("notify", stock_notify[7:])):
                errors["stock_notify"] = "notify_service_unknown"
        if user_input is not None and not errors:
            enabled = bool(user_input.get("enable"))
            # Blank lines and repeats dropped, the order kept.
            chosen = list(dict.fromkeys(
                b.strip() for b in user_input.get("brewers", brewers) if b.strip()
            ))
            self._coffee_lab = {CONF_COFFEE_LAB: enabled, CONF_BREWERS: chosen}
            # Both optional; one left empty is dropped rather than kept as "".
            self._stock_choices = {
                k: v for k, v in ((CONF_STOCK_LIST, stock_list), (CONF_STOCK_NOTIFY, stock_notify)) if v}
            # Notion already connected, and not asked to connect again: the
            # rest is saved as it is, without asking for the token and page.
            connected = store == "notion" and all(
                entry.data.get(k) for k in (CONF_NOTION_TOKEN, CONF_NOTION_PAGE,
                                            CONF_NOTION_BEANS, CONF_NOTION_BREWS))
            if enabled and user_input.get("store", store) == "notion" and (
                    not connected or user_input.get("notion_reconnect")):
                return await self.async_step_coffee_lab_notion()
            # Kept while switched off too, so switching it on again finds the
            # same records.
            kept = "notion" if connected and user_input.get("store", store) == "notion" else "local"
            self.hass.config_entries.async_update_entry(
                entry, data={**self._without_stock(entry.data), **self._coffee_lab,
                             **self._stock_choices, CONF_COFFEE_LAB_STORE: kept}
            )
            # Reload so the entities and the tool follow the switch.
            self.hass.async_create_task(
                self.hass.config_entries.async_reload(entry.entry_id)
            )
            return self.async_create_entry(title="", data={"_coffee_lab": enabled})

        return self.async_show_form(
            step_id="coffee_lab",
            data_schema=vol.Schema({
                vol.Required("enable", default=current): selector.BooleanSelector(),
                vol.Optional("brewers", default=brewers): selector.TextSelector(
                    selector.TextSelectorConfig(multiple=True)
                ),
                vol.Required("store", default=store): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=["local", "notion"], translation_key="coffee_lab_store",
                    )
                ),
                vol.Optional("stock_list", description={"suggested_value": stock_list}):
                    selector.EntitySelector(selector.EntitySelectorConfig(domain="todo")),
                vol.Optional("stock_notify", description={"suggested_value": stock_notify}):
                    selector.TextSelector(),
                # Offered only once Notion is in use: the way back to its token and page.
                **({vol.Optional("notion_reconnect", default=False): selector.BooleanSelector()}
                   if store == "notion" else {}),
            }),
            errors=errors,
        )

    @staticmethod
    def _without_stock(data: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in data.items() if k not in (CONF_STOCK_LIST, CONF_STOCK_NOTIFY)}

    # ------------------------------------------------------------------ #
    # Coffee Lab bags                                                    #
    # ------------------------------------------------------------------ #
    @staticmethod
    def _bag_schema(bag: dict[str, Any], statuses: list[str]) -> vol.Schema:
        """The bag form. Blank optional fields stay blank, never zero."""
        grams = selector.NumberSelector(selector.NumberSelectorConfig(
            min=0, max=5000, step=0.1, mode="box", unit_of_measurement="g",
        ))

        def suggested(key: str) -> dict[str, Any]:
            value = bag.get(key)
            return {"suggested_value": value} if value not in (None, "") else {}

        return vol.Schema({
            vol.Required("name", default=bag.get("name", "")): selector.TextSelector(),
            # A bag of coffee or tea is counted in grams, a box of xPods in pods.
            vol.Required("kind", default=bag.get("kind", "coffee")): selector.SelectSelector(
                selector.SelectSelectorConfig(options=list(KINDS), translation_key="item_kind")
            ),
            vol.Optional("pods", description=suggested("pods_left")): selector.NumberSelector(
                selector.NumberSelectorConfig(min=0, max=500, step=1, mode="box")
            ),
            vol.Optional("remaining_g", description=suggested("remaining_g")): grams,
            vol.Optional("bag_size_g", description=suggested("bag_size_g")): grams,
            vol.Required("status", default=bag.get("status", statuses[0])): selector.SelectSelector(
                selector.SelectSelectorConfig(options=statuses, translation_key="bag_status")
            ),
            **{
                vol.Optional(key, description=suggested(key)): selector.TextSelector()
                for key in ("roaster", "country", "region", "producer", "process", "varietal", "roast")
            },
            vol.Optional("altitude_m", description=suggested("altitude_m")): selector.NumberSelector(
                selector.NumberSelectorConfig(min=0, max=3500, step=1, mode="box", unit_of_measurement="m")
            ),
            vol.Optional("altitude_max_m", description=suggested("altitude_max_m")): selector.NumberSelector(
                selector.NumberSelectorConfig(min=0, max=3500, step=1, mode="box", unit_of_measurement="m")
            ),
            vol.Optional("roast_date", description=suggested("roast_date")): selector.DateSelector(),
            vol.Optional("roaster_notes", description=suggested("roaster_notes")):
                selector.TextSelector(selector.TextSelectorConfig(multiline=True)),
            vol.Optional("product_url", description=suggested("product_url")):
                selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.URL)),
        })

    async def async_step_add_bag(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Add a bag. Given how much is in it, it is counted down from there."""
        lab = self.config_entry.runtime_data.coffee_lab
        errors: dict[str, str] = {}
        if user_input is not None:
            values = {k: v for k, v in user_input.items() if v not in (None, "")}
            if not str(values.get("name", "")).strip():
                errors["name"] = "required"
            elif coffee_lab_actions.altitude_range_wrong(
                    values.get("altitude_m"), values.get("altitude_max_m")):
                errors["altitude_max_m"] = "altitude_range"
            elif not coffee_lab_actions.is_product_link(values.get("product_url")):
                errors["product_url"] = "product_url"
            else:
                facts = await coffee_lab_actions.add_bean(lab, values)
                return self.async_create_entry(
                    title="", data={"_bag_added": facts["added"]["id"]}
                )
        return self.async_show_form(
            step_id="add_bag",
            data_schema=self._bag_schema(user_input or {}, ["unopened", "open"]),
            errors=errors,
        )

    async def async_step_edit_bag(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Pick the bag to edit, by id — two bags can share a name."""
        lab = self.config_entry.runtime_data.coffee_lab
        beans = await lab.store.async_list_beans(selectable_only=False)
        if not beans:
            return self.async_abort(reason="no_bags")
        if user_input is not None:
            self._bag_id, self._bag_shown = user_input["bag"], None
            return await self.async_step_edit_bag_details()
        return self.async_show_form(
            step_id="edit_bag",
            data_schema=vol.Schema({vol.Required("bag"): vol.In(bag_labels(beans))}),
        )

    async def async_step_edit_bag_details(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Correct a bag. A new amount starts counting it from there."""
        lab = self.config_entry.runtime_data.coffee_lab
        bean = await lab.store.async_get_bean(self._bag_id)
        shown = self._bag_shown = self._bag_shown or bean
        errors: dict[str, str] = {}
        if user_input is not None:
            name = str(user_input.get("name", "")).strip()
            if not name:
                errors["name"] = "required"
            elif coffee_lab_actions.altitude_range_wrong(
                    user_input.get("altitude_m"), user_input.get("altitude_max_m")):
                errors["altitude_max_m"] = "altitude_range"
            elif not coffee_lab_actions.is_product_link(user_input.get("product_url")):
                errors["product_url"] = "product_url"
            else:
                # A field emptied in the form is not sent at all, so every
                # field is set: absent means cleared.
                details = {k: user_input.get(k, "") for k in coffee_lab_actions.DESCRIPTIVE}
                details.update(producer=user_input.get("producer", ""),
                               roast_date=user_input.get("roast_date", ""),
                               altitude_m=user_input.get("altitude_m"),
                               altitude_max_m=user_input.get("altitude_max_m"))
                # Written only when it changed: a database's own "Product URL"
                # column of another type then stops no other edit.
                link = str(user_input.get("product_url") or "").strip()
                if link != bean.product_url:
                    details["product_url"] = link
                # The hub names coffee's countries and processes; a tea's are its own.
                if user_input.get("kind", bean.kind) != "tea":
                    await coffee_lab_actions.in_hub_words(lab, details)
                kind = user_input.get("kind", bean.kind)
                # Between pods and grams the old amount no longer holds.
                cleared = coffee_lab_actions.kind_changes(bean, kind)
                if user_input["status"] != shown.status:
                    details["status"] = user_input["status"]
                await lab.async_change_bag(
                    bean.id, name=name,
                    bag_size_g=user_input.get("bag_size_g"), kind=kind,
                    **details, **cleared,
                )
                lab.on_change()
                untracked = bool(cleared) or not bean.tracked
                if kind == "xpod":
                    if user_input.get("pods") not in (None, "") and (
                        int(user_input["pods"]) != shown.pods_left or untracked
                    ):
                        await lab.async_start_tracking(
                            bean.id, pods=int(user_input["pods"]), reopen=user_input["status"] != "finished")
                elif user_input.get("remaining_g") not in (None, "") and (
                    user_input["remaining_g"] != shown.remaining_g or untracked
                ):
                    await lab.async_start_tracking(
                        bean.id, float(user_input["remaining_g"]), reopen=user_input["status"] != "finished")
                return self.async_create_entry(title="", data={"_bag_edited": bean.id})
        current = coffee_lab_actions.bean_facts(bean)
        return self.async_show_form(
            step_id="edit_bag_details",
            data_schema=self._bag_schema(user_input or current, list(STATUSES)),
            errors=errors,
            description_placeholders={"name": bean.name},
        )

    async def async_step_coffee_lab_notion(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Notion: a token and one page shared with it; the rest is found there.

        Existing Coffee Beans and Brews in the page are used once every field
        is checked; with neither, both are created. Anything else is refused
        with what is wrong, before anything is saved.
        """
        entry = self.config_entry
        errors: dict[str, str] = {}
        detail = ""
        if user_input is not None:
            token = user_input["token"].strip()
            page = page_id_from(user_input["page"])
            if not page:
                errors["page"] = "notion_page"
            else:
                client = NotionClient(async_get_clientsession(self.hass), token)
                try:
                    databases = await async_find_or_create(client, page)
                except SetupProblem as problem:
                    errors["base"], detail = problem.error, problem.detail
                else:
                    self.hass.config_entries.async_update_entry(entry, data={
                        **self._without_stock(entry.data), **self._coffee_lab,
                        **getattr(self, "_stock_choices", {}),
                        CONF_COFFEE_LAB_STORE: "notion", CONF_NOTION_TOKEN: token,
                        CONF_NOTION_PAGE: page, CONF_NOTION_BEANS: databases.beans,
                        CONF_NOTION_BREWS: databases.brews,
                    })
                    self.hass.async_create_task(
                        self.hass.config_entries.async_reload(entry.entry_id)
                    )
                    return self.async_create_entry(title="", data={"_coffee_lab": "notion"})
        return self.async_show_form(
            step_id="coffee_lab_notion",
            data_schema=vol.Schema({
                vol.Required("token", default=entry.data.get(CONF_NOTION_TOKEN, "")):
                    selector.TextSelector(selector.TextSelectorConfig(
                        type=selector.TextSelectorType.PASSWORD)),
                vol.Required("page", default=entry.data.get(CONF_NOTION_PAGE, "")):
                    selector.TextSelector(),
            }),
            errors=errors,
            description_placeholders={"detail": detail},
        )

    # ------------------------------------------------------------------ #
    # Callback targets                                                   #
    # ------------------------------------------------------------------ #
    def _save_targets(self, targets: dict[str, Any], marker: dict[str, Any]) -> FlowResult:
        entry = self.config_entry
        self.hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_CALLBACK_TARGETS: targets}
        )
        # Reload so the callbacks, and the tool's list of targets, follow.
        self.hass.async_create_task(self.hass.config_entries.async_reload(entry.entry_id))
        return self.async_create_entry(title="", data=marker)

    async def async_step_add_callback_target(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """A receiver for brew callbacks: a name callers use, its URL, its secret."""
        targets = dict(self.config_entry.data.get(CONF_CALLBACK_TARGETS, {}))
        errors: dict[str, str] = {}
        if user_input is not None:
            name = user_input["name"].strip().lower()
            url, secret = user_input["url"].strip(), user_input["secret"].strip()
            errors = target_problem(name, url, secret)
            if not errors:
                targets[name] = {"url": url, "secret": secret}
                return self._save_targets(targets, {"_callback_added": name})
        return self.async_show_form(
            step_id="add_callback_target",
            data_schema=vol.Schema({
                vol.Required("name"): selector.TextSelector(),
                vol.Required("url"): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.URL)
                ),
                vol.Required("secret"): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
            }),
            errors=errors,
        )

    async def async_step_remove_callback_target(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        targets = dict(self.config_entry.data.get(CONF_CALLBACK_TARGETS, {}))
        if user_input is not None:
            targets.pop(user_input["name"], None)
            return self._save_targets(targets, {"_callback_removed": user_input["name"]})
        return self.async_show_form(
            step_id="remove_callback_target",
            data_schema=vol.Schema({vol.Required("name"): vol.In(sorted(targets))}),
        )

    # ------------------------------------------------------------------ #
    # Cloud account — login / first-login reconciliation / logout        #
    # ------------------------------------------------------------------ #
    async def async_step_cloud_login(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Log in to the xBloom cloud with email + password."""
        from xbloom.exceptions import XBloomAPIError

        errors: dict[str, str] = {}
        coordinator = self.config_entry.runtime_data.coordinator

        if user_input is not None:
            email = (user_input.get("email") or "").strip()
            password = user_input.get("password") or ""
            remember = bool(user_input.get("remember", True))
            if not email or not password:
                errors["base"] = "credentials_required"
            else:
                try:
                    creds = await coordinator.async_validate_login(email, password)
                except XBloomAPIError as err:
                    _LOGGER.warning("xbloom cloud login failed: %s", err)
                    errors["base"] = "cloud_login_failed"
                else:
                    self._pending_login = {
                        "email": email,
                        "password": password,
                        "member_id": creds["memberId"],
                        "token": creds["token"],
                        "remember": remember,
                    }
                    # Only prompt about recipes that are genuinely local (not
                    # already in the cloud). A pure cached mirror from a previous
                    # session needs no reconciliation — switch straight over.
                    local_only = await coordinator.async_local_only_recipes(
                        creds["memberId"], creds["token"]
                    )
                    if local_only:
                        self._reconcile_count = len(local_only)
                        return await self.async_step_cloud_reconcile()
                    await coordinator.async_finalize_login(
                        **self._pending_login, upload_local=False
                    )
                    self._pending_login = None
                    return self.async_create_entry(title="", data={"_cloud": "login"})

        return self.async_show_form(
            step_id="cloud_login",
            data_schema=vol.Schema({
                vol.Required("email"): selector.TextSelector(
                    selector.TextSelectorConfig(type="email")
                ),
                vol.Required("password"): selector.TextSelector(
                    selector.TextSelectorConfig(type="password")
                ),
                vol.Required("remember", default=True): selector.BooleanSelector(),
            }),
            errors=errors,
        )

    async def async_step_cloud_reconcile(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """First login with genuinely-local recipes — upload or discard them."""
        assert self._pending_login is not None
        return self.async_show_menu(
            step_id="cloud_reconcile",
            menu_options=["cloud_upload", "cloud_replace"],
            description_placeholders={"count": str(self._reconcile_count)},
        )

    async def async_step_cloud_upload(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Reconcile choice: upload local recipes to the cloud, then switch."""
        return await self._finalize_cloud_login(upload_local=True)

    async def async_step_cloud_replace(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Reconcile choice: discard local recipes, cloud becomes authoritative."""
        return await self._finalize_cloud_login(upload_local=False)

    async def _finalize_cloud_login(self, *, upload_local: bool) -> FlowResult:
        from .coordinator import CLOUD_UNUSABLE

        assert self._pending_login is not None
        coordinator = self.config_entry.runtime_data.coordinator
        try:
            refused = await coordinator.async_finalize_login(
                **self._pending_login, upload_local=upload_local
            )
        except CLOUD_UNUSABLE as err:
            _LOGGER.warning("xbloom cloud login not finished: %s", err)
            return self.async_abort(reason="cloud_upload_interrupted")
        finally:
            self._pending_login = None
        if refused:
            return self.async_abort(
                reason="cloud_upload_refused",
                description_placeholders={"recipes": ", ".join(refused)},
            )
        return self.async_create_entry(
            title="", data={"_cloud": "upload" if upload_local else "replace"}
        )

    async def async_step_cloud_logout(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm, then log out of the cloud and revert to the local library."""
        coordinator = self.config_entry.runtime_data.coordinator
        if user_input is not None:
            if user_input.get("confirm"):
                await coordinator.async_cloud_logout()
                return self.async_create_entry(title="", data={"_cloud": "logout"})
            return self.async_create_entry(title="", data={"_cancelled": True})

        return self.async_show_form(
            step_id="cloud_logout",
            data_schema=vol.Schema({
                vol.Required("confirm", default=False): selector.BooleanSelector(),
            }),
            description_placeholders={"email": coordinator.cloud_email or ""},
        )

    async def async_step_add_recipe(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Paste an xBloom share URL (or raw share id) to import the recipe."""
        errors: dict[str, str] = {}
        coordinator = self.config_entry.runtime_data.coordinator
        client = self.config_entry.runtime_data.client

        if user_input is not None:
            raw = (user_input.get("share_url_or_id") or "").strip()
            if not raw:
                errors["share_url_or_id"] = "required"
            else:
                try:
                    if raw.startswith("http"):
                        share_id = client.share_id_from_url(raw)
                    else:
                        share_id = raw
                    recipe = await client.get_recipe_by_share_id(share_id)
                    added = await coordinator.async_add_recipe(recipe)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("xbloom add_recipe: %s", err)
                    errors["share_url_or_id"] = "invalid_share"
                else:
                    return self.async_create_entry(
                        title="",
                        data={"_last_added": added},
                    )

        return self.async_show_form(
            step_id="add_recipe",
            data_schema=vol.Schema({vol.Required("share_url_or_id"): str}),
            errors=errors,
        )

    # ------------------------------------------------------------------ #
    # Create flow                                                        #
    # ------------------------------------------------------------------ #
    async def async_step_create_recipe(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 1 of create — pick name + cup type. Cup type gates dose range
        in the next step so the UI can lock dose to the cup's allowed values."""
        errors: dict[str, str] = {}
        # Draft may already be populated when coming from the edit flow.
        draft_name = (self._draft or {}).get("name", "")
        draft_cup = (self._draft or {}).get("cup_type_label", spec.DEFAULT_CUP_LABEL)

        if user_input is not None:
            name = (user_input.get("name") or "").strip()
            cup_label = user_input["cup_type"]
            if not name:
                errors["name"] = "name_required"
            if not errors:
                if self._draft is None:
                    # Fresh create — seed minimal draft.
                    self._draft = {}
                # Update name + cup; preserve any existing brew/pour data
                # so edit mode keeps the current values as defaults.
                self._draft["name"] = name
                self._draft["cup_type_label"] = cup_label
                return await self.async_step_create_recipe_brew()

        schema = vol.Schema({
            vol.Required("name", default=draft_name): str,
            vol.Required("cup_type", default=draft_cup): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    # Labels from the spec; the display order (Omni first) is a
                    # UI choice, expressed as cup api ids.
                    options=[spec.CUP_API_TO_LABEL[i] for i in (2, 1, 4, 3)],
                    mode="dropdown",
                )
            ),
        })
        return self.async_show_form(
            step_id="create_recipe",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_create_recipe_brew(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 2 of create — brew params with cup-locked dose stepper."""
        errors: dict[str, str] = {}
        cup_label = self._draft.get("cup_type_label", spec.DEFAULT_CUP_LABEL)
        cup = spec.CUP_LABEL_TO_API[cup_label]
        tea = cup == spec.TEA_CUP_API
        dose_rng = spec.CUP_DOSE[cup]

        if user_input is not None:
            if tea:
                self._draft.setdefault("ratio", denom_to_ratio_str(spec.RATIO_DENOM.default))
                for key in ("grind_size", "grinder_speed_rpm"):
                    self._draft.setdefault(key, spec.field(key).default)
            else:
                self._draft.update(ratio=str(user_input["ratio"]), grind_size=float(user_input["grind_size"]),
                                   grinder_speed_rpm=int(user_input["grinder_speed_rpm"]))
            self._draft.update({
                "dose_g": float(user_input["dose_g"]),
                "pour_count": int(user_input["pour_count"]),
                "bypass_water_enabled": bool(
                    user_input.get("enable_bypass_water", False)
                ),
                "bypass_volume_ml": user_input.get("bypass_volume_ml"),
                "bypass_temp_c": user_input.get("bypass_temp_c"),
            })
            if tea and not dose_rng.contains(self._draft["dose_g"]):
                errors["dose_g"] = "dose_out_of_range_for_cup"
            if self._draft["pour_count"] < 1:
                errors["pour_count"] = "pour_count_mismatch"
            if self._draft["bypass_water_enabled"]:
                if self._draft["bypass_volume_ml"] in (None, ""):
                    errors["bypass_volume_ml"] = "bypass_volume_required"
                if self._draft["bypass_temp_c"] in (None, ""):
                    errors["bypass_temp_c"] = "bypass_temp_required"
            if not errors:
                old_pours = self._draft.get("pours") or []
                old_pour_count = len(old_pours)
                new_pour_count = self._draft["pour_count"]
                if tea and old_pours:
                    if old_pour_count != new_pour_count:
                        total = recipe_water_ml(self._draft)
                        self._draft["pours"] = self._auto_fill_pours({
                            **self._draft, "ratio": denom_to_ratio_str(total / self._draft["dose_g"]),
                        })
                elif self._same_water():
                    pass   # a new name or grind moves no water
                elif not old_pours or old_pour_count != new_pour_count:
                    # No pours yet or count changed — full recalculate.
                    self._draft["pours"] = self._auto_fill_pours(self._draft)
                else:
                    # Count unchanged — move the existing pours onto the new
                    # total without levelling the user's distribution.
                    ratio_denom = float(self._draft["ratio"].split(":", 1)[1])
                    total_ml = round(float(self._draft["dose_g"]) * ratio_denom, 1)
                    self._draft["pours"] = recipe_build.redistribute_pours(
                        old_pours, total_ml=total_ml, pour_count=new_pour_count,
                    )
                return await self.async_step_create_recipe_pours()

        # Use draft values as defaults so edits pre-fill current recipe values.
        d = self._draft or {}
        bypass_enabled = d.get("bypass_water_enabled", False)
        schema_fields: dict = {
            vol.Required("dose_g", default=d.get("dose_g", dose_rng.default)): _num_selector(dose_rng),
        }
        if not tea:
            schema_fields.update({
                vol.Required("ratio", default=d.get("ratio", "1:16")): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=_ratio_options(), mode="dropdown",
                    )
                ),
                vol.Required("grind_size", default=d.get("grind_size", spec.field("grind_size").default)): _num_selector(spec.field("grind_size")),
                vol.Required("grinder_speed_rpm", default=d.get("grinder_speed_rpm", spec.field("grinder_speed_rpm").default)): _num_selector(spec.field("grinder_speed_rpm")),
            })
        schema_fields.update({
            vol.Required("pour_count", default=d.get("pour_count", spec.field("pour_count").default)): _num_selector(spec.field("pour_count")),
            vol.Required("enable_bypass_water", default=bypass_enabled): selector.BooleanSelector(),
        })
        if bypass_enabled:
            schema_fields[vol.Optional("bypass_volume_ml", default=d.get("bypass_volume_ml", vol.UNDEFINED))] = _num_selector(spec.field("bypass_volume_ml"))
            schema_fields[vol.Optional("bypass_temp_c", default=d.get("bypass_temp_c", vol.UNDEFINED))] = _num_selector(spec.field("bypass_temp_c"))
        schema = vol.Schema(schema_fields)
        return self.async_show_form(
            step_id="create_recipe_brew",
            data_schema=schema,
            errors=errors,
            description_placeholders={"cup": cup_label},
        )

    def _auto_fill_pours(self, draft: dict) -> list[dict]:
        """xbloom-app heuristic, verbatim."""
        return recipe_build.auto_fill_pours(draft)

    async def async_step_create_recipe_pours(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Tweak the auto-filled pours, validate, save."""
        assert self._draft is not None, "Draft missing — restart create flow"
        errors: dict[str, str] = {}
        pours_now = self._draft["pours"]
        tea = spec.CUP_LABEL_TO_API[self._draft["cup_type_label"]] == spec.TEA_CUP_API

        if user_input is not None:
            new_pours: list[dict] = []
            for i in range(len(pours_now)):
                new_pours.append({
                    **pours_now[i],
                    "volume_ml": float(user_input[f"pour_{i}_volume_ml"]),
                    "temperature_c": float(user_input[f"pour_{i}_temperature_c"]),
                    "pattern": spec.PATTERN_NAME_TO_API[
                        user_input[f"pour_{i}_pattern"]
                    ],
                    "flow_rate": float(user_input[f"pour_{i}_flow_rate"]),
                    "pause_s": int(user_input[f"pour_{i}_pause_s"]),
                    "agitate_before": 1 if user_input.get(f"pour_{i}_vib_before") else 2,
                    "agitate_after": 1 if user_input.get(f"pour_{i}_vib_after") else 2,
                })
            candidate = self._build_recipe(self._draft, new_pours)
            found = validate_recipe(candidate)
            stored = self._draft.get("stored")
            same_water = self._same_water(new_pours)
            if stored is not None:
                if same_water and found.get("pours") == "volume_total_mismatch":
                    # Its pours never added up to a round ratio, and still do not.
                    del found["pours"]
                candidate = edited(stored, candidate, same_water=same_water)
            errors = self._map_errors_to_form(found)
            if not errors:
                if tea and (not same_water or stored.get("cup_type") != spec.TEA_CUP_API):
                    candidate["grinder_size_enabled"] = 2
                    set_tea_water(candidate)
                coordinator = self.config_entry.runtime_data.coordinator
                if self._draft.get("edit_existing"):
                    await coordinator.async_replace_recipe(candidate)
                    result_key = "_last_edited"
                else:
                    candidate["name"] = await coordinator.async_add_recipe(candidate)
                    result_key = "_last_created"
                saved_name = candidate["name"]
                self._draft = None
                # Optional write-to-slot sub-step. Stash saved name so
                # async_step_write_to_slot can read it.
                self._post_save = {"action": result_key, "name": saved_name}
                return await self.async_step_write_to_slot()
            self._draft["pours"] = new_pours

        fields: dict = {}
        pause_range = spec.TEA_POUR_PAUSE_S if tea else spec.field("pour_pause_s")
        for i, p in enumerate(self._draft["pours"]):
            fields[vol.Required(f"pour_{i}_volume_ml", default=p["volume_ml"])] = (
                _num_selector(spec.field("pour_volume_ml"))
            )
            fields[vol.Required(f"pour_{i}_temperature_c", default=p["temperature_c"])] = (
                _num_selector(spec.field("pour_temperature_c"))
            )
            fields[vol.Required(f"pour_{i}_pattern", default=spec.PATTERN_API_TO_NAME[p["pattern"]])] = (
                selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(spec.PATTERN_NAMES), mode="dropdown"
                    )
                )
            )
            fields[vol.Required(f"pour_{i}_flow_rate", default=p["flow_rate"])] = (
                _num_selector(spec.field("pour_flow_rate"))
            )
            fields[vol.Required(f"pour_{i}_pause_s", default=p["pause_s"])] = (
                _num_selector(pause_range)
            )
            fields[vol.Required(
                f"pour_{i}_vib_before",
                default=(p["agitate_before"] == 1),
            )] = selector.BooleanSelector()
            fields[vol.Required(
                f"pour_{i}_vib_after",
                default=(p["agitate_after"] == 1),
            )] = selector.BooleanSelector()
        target = ""
        if not tea:
            ratio = float(self._draft["ratio"].split(":", 1)[1])
            dose = self._draft["dose_g"]
            target = f" / {round(dose * ratio, 1):g} ml ({dose:g} g × {ratio:g})"
        return self.async_show_form(
            step_id="create_recipe_pours",
            data_schema=vol.Schema(fields),
            errors=errors,
            description_placeholders={
                "total_ml": str(round(recipe_water_ml(self._draft), 1)),
                "target": target,
            },
        )

    def _build_recipe(self, draft: dict, pours: list[dict]) -> dict:
        """Assemble the final recipe dict to hand to the validator + store."""
        return recipe_build.assemble(draft, pours)

    def _map_errors_to_form(self, errors_map: dict[str, str]) -> dict[str, str]:
        """Translate validator field paths into form keys for the pours step.

        Pour-level paths like 'pours.0.temperature_c' become 'pour_0_temperature_c'.
        Top-level 'pours' (sum mismatch) attaches to 'base'.
        """
        out: dict[str, str] = {}
        for path, key in errors_map.items():
            if path.startswith("pours.") and path.count(".") == 2:
                _, idx, field = path.split(".")
                out[f"pour_{idx}_{field}"] = key
            elif path == "pours":
                out["base"] = key
            else:
                out[path] = key
        return out

    # ------------------------------------------------------------------ #
    # Recipe picker labels — shared by the edit and delete steps.         #
    # ------------------------------------------------------------------ #
    @staticmethod
    def _recipe_id_labels(recipes: list[dict]) -> dict[Any, str]:
        """Build the id → label map used by both the edit and delete pickers.

        Two recipes can carry the same name — most often a downloaded (shared)
        recipe sitting next to your own copy of it. A bare name is ambiguous,
        and two identical option labels are impossible to
        tell apart. So we make every label distinct and audible:

        * shared/downloaded recipes get a trailing ``(shared)`` tag, and
        * any labels that are *still* identical get a numeric ``(n)`` suffix.

        Both pickers go through here so they can never drift apart again (the
        old delete step listed duplicates with identical labels — D-?? ).
        """
        labels: dict[Any, str] = {}
        seen: dict[str, int] = {}
        for r in recipes:
            rid = r.get("id")
            if not rid:
                continue
            base = str(r.get("name") or rid)
            if r.get("shared"):
                base = f"{base} (shared)"
            n = seen.get(base, 0) + 1
            seen[base] = n
            labels[rid] = base if n == 1 else f"{base} ({n})"
        return labels

    # ------------------------------------------------------------------ #
    # Edit flow                                                          #
    # ------------------------------------------------------------------ #
    async def async_step_edit_recipe(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Pick a recipe to edit, then re-use the create_recipe_pours UI."""
        coordinator = self.config_entry.runtime_data.coordinator
        # Pull the latest list on entry so cloud-side edits (e.g. from the phone)
        # are reflected — event-driven, not waiting on the background poll.
        await coordinator.async_refresh()
        recipes: list[dict] = list(coordinator.data or [])
        if not recipes:
            return self.async_abort(reason="no_recipes")

        id_to_label = self._recipe_id_labels(recipes)

        if user_input is not None:
            table_id = user_input["recipe_id"]
            recipe = next((r for r in recipes if r.get("id") == table_id), None)
            if recipe is None:
                return self.async_abort(reason="no_recipes")
            self._draft = self._draft_from_recipe(recipe)
            # Route through all three steps so name/cup/brew are editable too.
            return await self.async_step_create_recipe()

        return self.async_show_form(
            step_id="edit_recipe",
            data_schema=vol.Schema({vol.Required("recipe_id"): vol.In(id_to_label)}),
        )

    def _draft_from_recipe(self, recipe: dict) -> dict:
        """Inverse of `_build_recipe` — produce the draft shape used by the
        pours step, pre-filled from a stored recipe."""
        cup_int = int(recipe.get("cup_type", 3))
        cup_label = spec.CUP_API_TO_LABEL.get(cup_int, "Other")
        return {
            "id": recipe.get("id"),                  # carries through; triggers replace path
            "name": recipe.get("name", ""),
            "dose_g": float(recipe.get("dose_g", 18)),
            # Snap rather than preserve: this value feeds a fixed dropdown, so
            # it must land on a real option. (normalize_recipe deliberately
            # keeps a malformed ratio instead — see recipe_validate.)
            "ratio": snap_ratio(f"1:{water_ratio(recipe) or 16}"),
            "grind_size": float(recipe.get("grinder_size", recipe.get("grind_size", 40))),
            "grinder_speed_rpm": int(recipe.get("grinder_speed_rpm", recipe.get("rpm", 90))),
            "pour_count": int(recipe.get("pour_count", len(recipe.get("pours") or []))),
            "cup_type_label": cup_label,
            "bypass_water_enabled": int(recipe.get("bypass_water_enabled", 2)) == 1,
            "bypass_volume_ml": recipe.get("bypass_volume_ml"),
            "bypass_temp_c": recipe.get("bypass_temp_c"),
            "pours": [
                {
                    "id": p.get("id", i),
                    "recipe_id": p.get("recipe_id", 0),
                    "name": p.get("name", ""),
                    "volume_ml": float(p.get("volume_ml", 0)),
                    "temperature_c": float(p.get("temperature_c", 92)),
                    "pattern": int(p.get("pattern", 3)),
                    "flow_rate": float(p.get("flow_rate", 3.0)),
                    "pause_s": int(p.get("pause_s", 0)),
                    "agitate_before": int(p.get("agitate_before", 2)),
                    "agitate_after": int(p.get("agitate_after", 2)),
                }
                for i, p in enumerate(recipe.get("pours") or [])
            ],
            "edit_existing": True,                   # marker; create_recipe_pours uses this
            "stored": recipe,                        # what the edit is laid over
        }

    def _same_water(self, pours: list[dict] | None = None) -> bool:
        """Whether an edit leaves the saved recipe's water as it was: dose, ratio and pours."""
        stored = self._draft.get("stored")
        if stored is None:
            return False
        before = self._draft_from_recipe(stored)
        now = self._draft["pours"] if pours is None else pours
        return (
            all(self._draft[k] == before[k] for k in ("dose_g", "ratio", "pour_count"))
            and [p["volume_ml"] for p in now] == [p["volume_ml"] for p in before["pours"]]
        )

    # ------------------------------------------------------------------ #
    # Delete flow                                                        #
    # ------------------------------------------------------------------ #
    async def async_step_delete_recipe(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Pick a recipe to delete (id-keyed for rename safety)."""
        coordinator = self.config_entry.runtime_data.coordinator
        # Pull the latest list on entry (see edit_recipe) so the dropdown is fresh.
        await coordinator.async_refresh()
        recipes: list[dict] = list(coordinator.data or [])
        if not recipes:
            return self.async_abort(reason="no_recipes")

        id_to_label = self._recipe_id_labels(recipes)

        if user_input is not None:
            self._delete_target = {
                "id": user_input["recipe_id"],
                "name": id_to_label.get(user_input["recipe_id"], user_input["recipe_id"]),
            }
            return await self.async_step_delete_recipe_confirm()

        return self.async_show_form(
            step_id="delete_recipe",
            data_schema=vol.Schema({vol.Required("recipe_id"): vol.In(id_to_label)}),
        )

    async def async_step_delete_recipe_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Two-step confirm before calling async_delete_recipe."""
        assert self._delete_target is not None
        if user_input is not None:
            if user_input.get("confirm"):
                coordinator = self.config_entry.runtime_data.coordinator
                deleted = await coordinator.async_delete_recipe(self._delete_target["id"])
                name = self._delete_target["name"]
                self._delete_target = None
                if deleted:
                    return self.async_create_entry(title="", data={"_last_deleted": name})
                return self.async_abort(reason="no_recipes")
            # User unchecked — abort cleanly
            self._delete_target = None
            return self.async_create_entry(title="", data={"_cancelled": True})

        return self.async_show_form(
            step_id="delete_recipe_confirm",
            data_schema=vol.Schema({
                vol.Required("confirm", default=False): selector.BooleanSelector(),
            }),
            description_placeholders={"recipe_name": self._delete_target["name"]},
        )

    # ------------------------------------------------------------------ #
    # Optional Write-to-slot sub-step                                     #
    # ------------------------------------------------------------------ #
    async def async_step_write_to_slot(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """After a successful create/edit, optionally push to slot A/B/C."""
        assert self._post_save is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            slot = user_input.get("slot")
            if slot in (None, "skip", ""):
                meta = self._post_save
                self._post_save = None
                return self.async_create_entry(
                    title="", data={meta["action"]: meta["name"]}
                )
            try:
                await self.hass.services.async_call(
                    "xbloom",
                    "write_slot",
                    {"slot": slot, "recipe_name": self._post_save["name"]},
                    blocking=True,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("xbloom write_slot failed: %s", err)
                errors["slot"] = "slot_write_failed"
            else:
                meta = self._post_save
                self._post_save = None
                return self.async_create_entry(
                    title="",
                    data={
                        meta["action"]: meta["name"],
                        "_slot_written": slot,
                    },
                )

        return self.async_show_form(
            step_id="write_to_slot",
            data_schema=vol.Schema({
                vol.Optional("slot", default="skip"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=["skip", "A", "B", "C"],
                        mode="dropdown",
                    )
                ),
            }),
            errors=errors,
            description_placeholders={"recipe_name": self._post_save["name"]},
        )

    async def async_step_done(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        return self.async_create_entry(title="", data={})
