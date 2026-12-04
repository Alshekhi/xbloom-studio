"""Shared fixtures for xBloom integration tests.

homeassistant and voluptuous are NOT installed in this dev environment.
This conftest injects stub modules into sys.modules before pytest imports
any test module, so the component tree can be imported and exercised in
isolation. Individual test files still carry their own legacy
``_inject_stubs()`` blocks — those are harmless no-ops/attribute overrides
on top of the modules created here (they use ``sys.modules.setdefault``).

Every stub module gets a PEP 562 ``__getattr__`` fallback returning a
MagicMock, so a new name imported by the component does not break test
collection. Names that must be real classes (entity bases, ConfigFlow,
Store, …) are defined explicitly because MagicMock cannot serve as a base
class in multiple-inheritance combinations.
"""
import enum
from dataclasses import dataclass
import sys
import types
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


class _UpdateEntityFeature(enum.IntFlag):
    """Mirror of homeassistant.components.update.UpdateEntityFeature.

    Values match HA so `int(...)` comparisons in tests mean what they say.
    """

    INSTALL = 1
    SPECIFIC_VERSION = 2
    PROGRESS = 4
    BACKUP = 8
    RELEASE_NOTES = 16


# ---------------------------------------------------------------------------
# Central homeassistant / voluptuous stub injection
# ---------------------------------------------------------------------------

def _stub_mod(name: str) -> types.ModuleType:
    """Create (or return) a registered stub module with MagicMock fallback."""
    if name in sys.modules:
        return sys.modules[name]
    m = types.ModuleType(name)
    # PEP 562 module-level __getattr__: unknown names resolve to MagicMock()
    # so `from <stub> import <new_name>` keeps working as the component grows.
    m.__getattr__ = lambda attr, _n=name: MagicMock(name=f"{_n}.{attr}")
    sys.modules[name] = m
    return m


def _base_class(name: str) -> type:
    """A permissive, distinct base class (entity bases must not share a
    class object — `class X(RestoreSensor, SensorEntity)` needs two bases)."""

    async def _async_added_to_hass(self) -> None:
        """No-op terminator for `await super().async_added_to_hass()`.

        Real HA entities inherit this from Entity, and most of our entities
        call up to it; without it every subclass override raises AttributeError.
        """

    async def _async_will_remove_from_hass(self) -> None:
        """No-op terminator for the teardown counterpart."""

    async def _async_get_last_state(self):
        """RestoreEntity's hook. No prior state by default; tests override it
        when they want to exercise the restore path."""
        return None

    return type(name, (), {
        "__init__": lambda self, *a, **k: None,
        "__class_getitem__": classmethod(lambda cls, item: cls),
        "async_write_ha_state": lambda self: None,
        "async_on_remove": lambda self, fn: None,
        "async_added_to_hass": _async_added_to_hass,
        "async_will_remove_from_hass": _async_will_remove_from_hass,
        "async_get_last_state": _async_get_last_state,
        # CoordinatorEntity's hook, which our overrides call up to.
        "_handle_coordinator_update": lambda self: None,
        # HA's Entity declares these as class attributes, and several of our
        # entities read them before ever assigning (e.g. the dedup check
        # `value != self._attr_native_value` on the first event).
        "_attr_native_value": None,
        "_attr_is_on": None,
    })


def _inject_global_stubs() -> None:
    ha = _stub_mod("homeassistant")

    # -- config_entries ----------------------------------------------------
    ce = _stub_mod("homeassistant.config_entries")

    class _ConfigEntry:
        def __init__(self):
            self.data = {}
            self.options = {}
            self.entry_id = "stub"
            self.runtime_data = None

        def async_on_unload(self, fn):
            return fn

        def async_create_background_task(self, hass, coro, name=None, **kw):
            import asyncio
            return asyncio.get_event_loop().create_task(coro)

    class _FlowBase:
        """The flow-result helpers HA gives every flow.

        Each returns the plain dict HA's real helpers produce, so tests can
        assert on `result["type"]` / `["step_id"]` / `["errors"]` exactly as
        they would against a live flow.
        """

        def async_show_form(
            self, *, step_id, data_schema=None, errors=None,
            description_placeholders=None, last_step=None,
        ):
            return {
                "type": "form",
                "step_id": step_id,
                "data_schema": data_schema,
                "errors": errors or {},
                "description_placeholders": description_placeholders or {},
            }

        def async_show_menu(self, *, step_id, menu_options, **kw):
            return {"type": "menu", "step_id": step_id, "menu_options": menu_options}

        def async_create_entry(self, *, title, data, **kw):
            return {"type": "create_entry", "title": title, "data": data}

        def async_abort(self, *, reason, **kw):
            return {"type": "abort", "reason": reason}

    class _ConfigFlow(_FlowBase):
        def __init_subclass__(cls, domain=None, **kw):
            super().__init_subclass__(**kw)
            cls._domain = domain

    class _OptionsFlow(_FlowBase):
        pass

    ce.ConfigEntry = _ConfigEntry
    ce.ConfigFlow = _ConfigFlow
    ce.OptionsFlow = _OptionsFlow
    ce.SOURCE_REAUTH = "reauth"
    ce.FlowResult = dict
    ha.config_entries = ce

    # -- core / const / exceptions / data_entry_flow ------------------------
    core = _stub_mod("homeassistant.core")
    core.HomeAssistant = MagicMock
    core.ServiceCall = MagicMock
    core.SupportsResponse = MagicMock(name="SupportsResponse")
    core.Event = MagicMock(name="Event")  # supports Event[...] subscripting
    core.EventStateChangedData = MagicMock(name="EventStateChangedData")
    core.callback = lambda fn: fn

    const = _stub_mod("homeassistant.const")
    const.UnitOfMass = MagicMock(name="UnitOfMass")
    const.EVENT_STATE_CHANGED = "state_changed"

    exc_mod = _stub_mod("homeassistant.exceptions")
    exc_mod.ConfigEntryAuthFailed = type("ConfigEntryAuthFailed", (Exception,), {})
    exc_mod.ConfigEntryNotReady = type("ConfigEntryNotReady", (Exception,), {})
    class HomeAssistantError(Exception):
        """Carries HA's translation arguments, as the real one does."""

        def __init__(self, *args, translation_domain=None, translation_key=None,
                     translation_placeholders=None):
            super().__init__(*(args or (translation_key,)))
            self.translation_domain = translation_domain
            self.translation_key = translation_key
            self.translation_placeholders = translation_placeholders

    exc_mod.HomeAssistantError = HomeAssistantError
    exc_mod.ServiceValidationError = type("ServiceValidationError", (HomeAssistantError,), {})

    def_mod = _stub_mod("homeassistant.data_entry_flow")
    def_mod.FlowResult = dict

    # -- helpers -------------------------------------------------------------
    helpers = _stub_mod("homeassistant.helpers")
    helpers.selector = _stub_mod("homeassistant.helpers.selector")

    aio_client = _stub_mod("homeassistant.helpers.aiohttp_client")
    aio_client.async_get_clientsession = MagicMock()

    dev_reg = _stub_mod("homeassistant.helpers.device_registry")
    dev_reg.DeviceInfo = type("DeviceInfo", (dict,), {
        "__init__": lambda self, **kw: dict.__init__(self, **kw),
    })

    dispatcher = _stub_mod("homeassistant.helpers.dispatcher")
    dispatcher.async_dispatcher_connect = MagicMock(return_value=MagicMock())
    dispatcher.async_dispatcher_send = MagicMock()

    translation = _stub_mod("homeassistant.helpers.translation")
    translation.async_get_translations = AsyncMock(return_value={})

    hev = _stub_mod("homeassistant.helpers.event")
    hev.async_track_state_change_event = MagicMock(return_value=MagicMock())

    restore = _stub_mod("homeassistant.helpers.restore_state")
    restore.RestoreEntity = _base_class("RestoreEntity")

    storage = _stub_mod("homeassistant.helpers.storage")

    class _Store:
        """Home Assistant's Store with nothing behind it: loads nothing,
        saves nowhere. Without these methods a test passed only if another
        module had swapped in its own Store first."""

        def __init__(self, hass=None, version=None, key=None, *args, **kwargs):
            self.hass, self.version, self.key = hass, version, key

        async def async_load(self):
            return None

        async def async_save(self, data):
            return None

        def async_delay_save(self, data_func, delay=0):
            return None

        async def async_remove(self):
            return None

    storage.Store = _Store

    issues = _stub_mod("homeassistant.helpers.issue_registry")
    issues.async_create_issue = MagicMock()
    issues.async_delete_issue = MagicMock()
    issues.IssueSeverity = type("IssueSeverity", (), {"WARNING": "warning"})
    helpers.issue_registry = issues

    # The LLM API: real classes, because the integration subclasses them and a
    # MagicMock base turns the subclass into a mock.
    llm = _stub_mod("homeassistant.helpers.llm")

    class _Tool:
        name = ""
        description = None
        parameters = None

    class _API:
        def __init__(self, *, hass, id, name):
            self.hass, self.id, self.name = hass, id, name

    @dataclass
    class _APIInstance:
        api: object
        api_prompt: str
        llm_context: object
        tools: list

    @dataclass
    class _ToolInput:
        tool_name: str
        tool_args: dict

    llm.Tool = _Tool
    llm.API = _API
    llm.APIInstance = _APIInstance
    llm.ToolInput = _ToolInput
    llm.LLMContext = MagicMock
    llm.async_register_api = MagicMock(return_value=MagicMock(name="unregister_api"))
    helpers.llm = llm

    entity = _stub_mod("homeassistant.helpers.entity")
    entity.Entity = _base_class("Entity")
    helpers.entity = entity

    ent_reg = _stub_mod("homeassistant.helpers.entity_registry")
    ent_reg.async_get = MagicMock()
    helpers.entity_registry = ent_reg

    uc = _stub_mod("homeassistant.helpers.update_coordinator")
    uc.DataUpdateCoordinator = _base_class("DataUpdateCoordinator")
    coordinator_entity = _base_class("CoordinatorEntity")

    def _coordinator_init(self, coordinator=None, *args, **kwargs):
        # Real CoordinatorEntity keeps its coordinator; entities read it.
        self.coordinator = coordinator

    coordinator_entity.__init__ = _coordinator_init
    uc.CoordinatorEntity = coordinator_entity
    uc.UpdateFailed = type("UpdateFailed", (Exception,), {})

    # -- components -----------------------------------------------------------
    components = _stub_mod("homeassistant.components")
    ha.components = components

    bt = _stub_mod("homeassistant.components.bluetooth")
    bt.BluetoothServiceInfoBleak = MagicMock
    bt.async_discovered_service_info = MagicMock(return_value=[])
    bt.async_ble_device_from_address = MagicMock(return_value=None)
    bt.async_address_present = MagicMock(return_value=False)
    bt.async_scanner_count = MagicMock(return_value=1)
    bt.async_register_callback = MagicMock(return_value=lambda: None)
    bt.async_track_unavailable = MagicMock(return_value=lambda: None)
    bt.BluetoothScanningMode = MagicMock(name="BluetoothScanningMode")
    components.bluetooth = bt

    entity_bases = {
        "homeassistant.components.button": {"ButtonEntity": _base_class("ButtonEntity")},
        "homeassistant.components.event": {"EventEntity": _base_class("EventEntity")},
        "homeassistant.components.number": {
            "NumberEntity": _base_class("NumberEntity"),
            "NumberMode": MagicMock(name="NumberMode"),
        },
        "homeassistant.components.select": {"SelectEntity": _base_class("SelectEntity")},
        "homeassistant.components.sensor": {
            "SensorEntity": _base_class("SensorEntity"),
            "RestoreSensor": _base_class("RestoreSensor"),
            "SensorDeviceClass": MagicMock(name="SensorDeviceClass"),
            "SensorStateClass": MagicMock(name="SensorStateClass"),
        },
        "homeassistant.components.switch": {"SwitchEntity": _base_class("SwitchEntity")},
        "homeassistant.components.binary_sensor": {
            "BinarySensorEntity": _base_class("BinarySensorEntity"),
            "BinarySensorDeviceClass": MagicMock(name="BinarySensorDeviceClass"),
        },
        "homeassistant.components.text": {"TextEntity": _base_class("TextEntity")},
        "homeassistant.components.update": {
            "UpdateEntity": _base_class("UpdateEntity"),
            # A real IntFlag, not a MagicMock: update.py returns
            # `UpdateEntityFeature(0)` to hide Install, and a mock would make
            # that indistinguishable from INSTALL | PROGRESS.
            "UpdateEntityFeature": _UpdateEntityFeature,
        },
    }
    for mod_name, attrs in entity_bases.items():
        m = _stub_mod(mod_name)
        for attr, value in attrs.items():
            setattr(m, attr, value)
        setattr(components, mod_name.rsplit(".", 1)[1], m)

    # -- util ------------------------------------------------------------------
    # ble_entities does `from homeassistant.util import dt as dt_util` and calls
    # dt_util.utcnow() for event timestamps. A MagicMock would satisfy the
    # import but produce non-comparable timestamps, so hand back real UTC time.
    util = _stub_mod("homeassistant.util")
    dt_stub = _stub_mod("homeassistant.util.dt")
    dt_stub.utcnow = lambda: datetime.now(timezone.utc)
    dt_stub.now = lambda: datetime.now(timezone.utc)
    dt_stub.as_local = lambda value: value
    dt_stub.parse_datetime = lambda text: datetime.fromisoformat(text) if text else None
    dt_stub.UTC = timezone.utc
    util.dt = dt_stub
    util.json = _stub_mod("homeassistant.util.json")
    ha.util = util

    recorder = _stub_mod("homeassistant.components.recorder")
    recorder.history = _stub_mod("homeassistant.components.recorder.history")
    components.recorder = recorder

    # -- voluptuous ------------------------------------------------------------
    vol = _stub_mod("voluptuous")
    vol.Schema = MagicMock(name="vol.Schema")
    vol.Required = MagicMock(name="vol.Required")
    vol.Optional = MagicMock(name="vol.Optional")
    vol.All = MagicMock(name="vol.All")
    vol.Coerce = MagicMock(name="vol.Coerce")
    vol.Range = MagicMock(name="vol.Range")
    vol.In = MagicMock(name="vol.In")
    vol.UNDEFINED = object()


_inject_global_stubs()

from homeassistant.config_entries import ConfigEntry as _ConfigEntry  # noqa: E402

_CONFIG_ENTRY_SPEC = _ConfigEntry

MOCK_CONFIG_ENTRY_DATA = {
    "access_token": "test_access_token_abc123",
    "refresh_token": "test_refresh_token_def456",
    "mqtt_host": "192.168.1.100",
    "mqtt_port": 1883,
    "device_id": "test_device_001",
    "product_id": "test_product_001",
}


@pytest.fixture
def mock_config_entry():
    """Return a mock ConfigEntry with token, MQTT and device data."""
    entry = MagicMock(spec=_CONFIG_ENTRY_SPEC) if _CONFIG_ENTRY_SPEC else MagicMock()
    entry.data = MOCK_CONFIG_ENTRY_DATA.copy()
    entry.entry_id = "test_entry_id_001"
    entry.async_on_unload = MagicMock()
    return entry


@pytest.fixture
def mock_xbloom_client():
    """Return a mock XBloomClient with async methods patched."""
    client = AsyncMock()
    client.get_recipes = AsyncMock(return_value=[
        {
            "id": "recipe_001",
            "name": "Test Espresso",
            "dose": 18.0,
            "grand_water": 36.0,
            "grinder_size": 3,
            "pour_count": 2,
            "pour_list": [],
            "cup_type": 1,
            "cup_type_name": "Espresso",
            "the_color": "#000000",
            "adapted_model": "Studio",
            "create_time_stamp": 1700000000,
            "is_default": True,
            "is_shortcuts": False,
            "sub_set_type": 0,
            "the_subset_id": "",
            "share_recipe_link": "",
            "is_enable_bypass_water": False,
        }
    ])
    return client


@pytest.fixture
def mock_mqtt_message():
    """Return a factory for mock MQTT ReceiveMessage objects."""
    def _make_message(topic: str, payload: str):
        msg = MagicMock()
        msg.topic = topic
        msg.payload = payload
        return msg
    return _make_message
