"""Tests for XBloomOptionsFlow — create / edit / delete / write-to-slot.

Covers:
  - Create flow (recipe-level + pours step)
  - Edit flow (pick + pre-filled pours + replace path)
  - Delete flow (pick + confirm)
  - Write-to-slot sub-step (skip + service call)
  - Round-trip _build_recipe → validate_recipe (bypass int contract)

homeassistant is not installed in the dev environment; we inject minimal
sys.modules stubs (matching test_config_flow.py / test_storage_id_methods.py)
before importing config_flow.
"""
import sys
import types
from unittest.mock import AsyncMock, MagicMock

import pytest


# ---------------------------------------------------------------------------
# Inject minimal homeassistant stubs into sys.modules.
# ---------------------------------------------------------------------------

def _inject_stubs() -> None:
    def _mod(name: str):
        m = types.ModuleType(name)
        sys.modules.setdefault(name, m)
        return sys.modules[name]

    ha = _mod("homeassistant")  # noqa: F841

    core = _mod("homeassistant.core")
    core.HomeAssistant = MagicMock

    exc = _mod("homeassistant.exceptions")
    # ConfigEntryAuthFailed / ConfigEntryNotReady are defined once in
    # conftest.py. Re-creating them here would rebind the shared stub to a
    # NEW class object, so a module that imported the old one would no
    # longer match it in `except` / `pytest.raises`.

    # config_entries: ConfigFlow + OptionsFlow + ConfigEntry
    ce = _mod("homeassistant.config_entries")

    class _ConfigEntry:
        def __init__(self):
            self.data = {}
            self.entry_id = "stub"
            self.runtime_data = None
            self.options = {}

    ce.ConfigEntry = _ConfigEntry
    ce.SOURCE_REAUTH = "reauth"

    class _FlowBase:
        def __init__(self):
            self.hass = None

        def async_show_form(self, *, step_id, data_schema=None, errors=None,
                            description_placeholders=None):
            return {
                "type": "form",
                "step_id": step_id,
                "data_schema": data_schema,
                "errors": errors or {},
                "description_placeholders": description_placeholders or {},
            }

        def async_show_menu(self, *, step_id, menu_options):
            return {"type": "menu", "step_id": step_id, "menu_options": menu_options}

        def async_create_entry(self, *, title, data):
            return {"type": "create_entry", "title": title, "data": data}

        def async_abort(self, *, reason):
            return {"type": "abort", "reason": reason}

        def _abort_if_unique_id_configured(self):
            pass

        async def async_set_unique_id(self, uid):
            self.unique_id = uid

    class _ConfigFlow(_FlowBase):
        def __init_subclass__(cls, domain=None, **kw):
            super().__init_subclass__(**kw)
            cls._domain = domain

    class _OptionsFlow(_FlowBase):
        pass

    ce.ConfigFlow = _ConfigFlow
    ce.OptionsFlow = _OptionsFlow
    ce.FlowResult = dict

    def _callback(fn):
        return fn

    ce.callback = _callback

    # data_entry_flow
    def_mod = _mod("homeassistant.data_entry_flow")
    def_mod.FlowResult = dict

    # bluetooth
    bt = _mod("homeassistant.components.bluetooth")

    class _BluetoothServiceInfoBleak:
        pass

    bt.BluetoothServiceInfoBleak = _BluetoothServiceInfoBleak
    bt.async_discovered_service_info = MagicMock(return_value=[])

    # helpers
    helpers = _mod("homeassistant.helpers")  # noqa: F841

    aio_client = _mod("homeassistant.helpers.aiohttp_client")
    aio_client.async_get_clientsession = MagicMock()

    uc = _mod("homeassistant.helpers.update_coordinator")
    uc.UpdateFailed = Exception

    storage_mod = _mod("homeassistant.helpers.storage")

    class _StubStore:
        def __init__(self, hass, version, key):
            pass

        async def async_load(self):
            return None

        async def async_save(self, data):
            return None

        async def async_remove(self):
            return None

    storage_mod.Store = _StubStore

    # selector — passthrough stubs
    selector_mod = _mod("homeassistant.helpers.selector")

    class _PassthroughSelector:
        def __init__(self, *a, **kw):
            self.args = a
            self.kwargs = kw

        def __call__(self, value):
            return value

    selector_mod.NumberSelector = _PassthroughSelector
    selector_mod.NumberSelectorConfig = _PassthroughSelector
    selector_mod.SelectSelector = _PassthroughSelector
    selector_mod.SelectSelectorConfig = _PassthroughSelector
    selector_mod.BooleanSelector = _PassthroughSelector

    # components.button + select (touched by other modules but harmless here)
    _mod("homeassistant.components")
    button_comp = _mod("homeassistant.components.button")
    select_comp = _mod("homeassistant.components.select")


_inject_stubs()


from custom_components.xbloom.config_flow import XBloomOptionsFlow  # noqa: E402
from xbloom import spec  # noqa: E402
from xbloom.recipe_validate import (  # noqa: E402
    validate_recipe,
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeStore:
    def __init__(self, recipes=None):
        self._recipes = list(recipes or [])

    async def async_load(self):
        return list(self._recipes)


class FakeCoordinator:
    """Stand-in for XBloomCoordinator.

    PR #2's options flow pulls the recipe list from `coordinator.data` after an
    explicit `async_refresh()`, instead of reading the store directly, so that
    cloud-side edits made on the phone show up without waiting for the poll.
    The fake mirrors that contract: `async_refresh` really does repopulate
    `data` from the store, so a flow that forgets to refresh sees `data` as it
    was — not a mock that silently answers anything.
    """

    def __init__(self, recipes=None):
        self.store = FakeStore(recipes)
        self.data: list[dict] = []
        self.refresh_count = 0
        self.async_add_recipe = AsyncMock()
        self.async_replace_recipe = AsyncMock()
        self.async_delete_recipe = AsyncMock(return_value=True)

    async def async_refresh(self) -> None:
        self.refresh_count += 1
        self.data = await self.store.async_load()

    async def async_request_refresh(self) -> None:
        await self.async_refresh()


class FakeRuntimeData:
    def __init__(self, coordinator):
        self.coordinator = coordinator


class FakeEntry:
    def __init__(self, coordinator):
        self.runtime_data = FakeRuntimeData(coordinator)
        self.entry_id = "test_entry"
        self.options = {}


class FakeHass:
    def __init__(self):
        self.services = MagicMock()
        self.services.async_call = AsyncMock()


def _make_flow(recipes=None):
    coord = FakeCoordinator(recipes)
    entry = FakeEntry(coord)
    flow = XBloomOptionsFlow(entry)
    flow.config_entry = entry
    flow.hass = FakeHass()
    return flow, coord


_VALID_RECIPE_INPUT = {
    "name": "Test",
    "dose_g": 18.0,
    "ratio": "1:16",
    "grind_size": 40,
    "grinder_speed_rpm": 90,
    "pour_count": 3,
    "cup_type": "Omni dripper",
    "enable_bypass_water": False,
}


def _stored_recipe():
    return {
        "id": "local-test-1",
        "name": "Stored Recipe",
        "dose_g": 18.0,
        "ratio": "1:16",
        "water_ratio": 288.0,
        "grind_size": 40,
        "grinder_size": 40,
        "grinder_speed_rpm": 90,
        "rpm": 90,
        "pour_count": 3,
        "cup_type": 2,
        "cup_type_name": "Omni",
        "bypass_water_enabled": 2,
        "pours": [
            {
                "id": i,
                "recipe_id": 0,
                "name": "",
                "volume_ml": 96.0,
                "temperature_c": 92.0 - i,
                "pattern": 3,
                "flow_rate": 3.0,
                "pause_s": 0,
                "agitate_before": 2,
                "agitate_after": 2,
            }
            for i in range(3)
        ],
    }


def _pours_input(pours):
    """Build the form input dict create_recipe_pours expects."""
    out = {}
    # The form's own vocabulary, from spec: spiral is 2 and circular 3, which
    # a table typed out here had the wrong way round.
    pat_label = spec.PATTERN_API_TO_NAME
    for i, p in enumerate(pours):
        out[f"pour_{i}_volume_ml"] = p["volume_ml"]
        out[f"pour_{i}_temperature_c"] = p["temperature_c"]
        out[f"pour_{i}_pattern"] = pat_label[p["pattern"]]
        out[f"pour_{i}_flow_rate"] = p["flow_rate"]
        out[f"pour_{i}_pause_s"] = p["pause_s"]
        out[f"pour_{i}_vib_before"] = p["agitate_before"] == 1
        out[f"pour_{i}_vib_after"] = p["agitate_after"] == 1
    return out


# ---------------------------------------------------------------------------
# Create flow
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_recipe_renders_form_when_no_input():
    flow, _ = _make_flow()
    result = await flow.async_step_create_recipe(user_input=None)
    assert result["type"] == "form"
    assert result["step_id"] == "create_recipe"


@pytest.mark.asyncio
async def test_create_recipe_advances_to_pours_with_valid_input():
    flow, _ = _make_flow()
    result = await flow.async_step_create_recipe(user_input=_VALID_RECIPE_INPUT)
    assert result["step_id"] == "create_recipe_brew"
    result = await flow.async_step_create_recipe_brew(user_input=_VALID_RECIPE_INPUT)
    assert result["step_id"] == "create_recipe_pours"
    assert flow._draft is not None
    assert len(flow._draft["pours"]) == 3
    assert flow._draft["pours"][0]["temperature_c"] == 92.0


@pytest.mark.asyncio
async def test_create_recipe_pours_validation_error_returns_form():
    flow, coord = _make_flow()
    # Prime draft via valid recipe-level submit.
    await flow.async_step_create_recipe(user_input=_VALID_RECIPE_INPUT)
    await flow.async_step_create_recipe_brew(user_input=_VALID_RECIPE_INPUT)
    # Build pours input with all volumes 0 → volume_total_mismatch.
    pours_input = _pours_input(flow._draft["pours"])
    for k in list(pours_input):
        if k.endswith("_volume_ml"):
            pours_input[k] = 0.0
    result = await flow.async_step_create_recipe_pours(user_input=pours_input)
    assert result["type"] == "form"
    assert result["step_id"] == "create_recipe_pours"
    assert result["errors"].get("base") == "volume_total_mismatch"
    coord.async_add_recipe.assert_not_called()


@pytest.mark.asyncio
async def test_create_recipe_pours_save_calls_async_add_recipe():
    flow, coord = _make_flow()
    await flow.async_step_create_recipe(user_input=_VALID_RECIPE_INPUT)
    await flow.async_step_create_recipe_brew(user_input=_VALID_RECIPE_INPUT)
    pours_input = _pours_input(flow._draft["pours"])
    result = await flow.async_step_create_recipe_pours(user_input=pours_input)
    # Save success → write-to-slot sub-step appears.
    assert result["step_id"] == "write_to_slot"
    coord.async_add_recipe.assert_called_once()
    saved_recipe = coord.async_add_recipe.call_args[0][0]
    assert saved_recipe["id"].startswith("local-")


# ---------------------------------------------------------------------------
# Edit flow
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_edit_recipe_aborts_when_no_recipes():
    flow, _ = _make_flow(recipes=[])
    result = await flow.async_step_edit_recipe(user_input=None)
    assert result["type"] == "abort"
    assert result["reason"] == "no_recipes"


@pytest.mark.asyncio
async def test_edit_recipe_pre_fills_pours_and_save_uses_replace():
    stored = _stored_recipe()
    flow, coord = _make_flow(recipes=[stored])

    # First call: render the picker form.
    form = await flow.async_step_edit_recipe(user_input=None)
    assert form["step_id"] == "edit_recipe"

    # Pick the recipe by id → re-enters the create flow at step 1 (name/cup)
    # so name, cup, and brew params are editable too.
    advance = await flow.async_step_edit_recipe(user_input={"recipe_id": "local-test-1"})
    assert advance["step_id"] == "create_recipe"
    assert flow._draft is not None
    assert flow._draft.get("edit_existing") is True
    assert flow._draft["id"] == "local-test-1"

    # Walk steps 1-2 with the pre-filled draft values to reach the pours step.
    step1 = await flow.async_step_create_recipe(user_input={
        "name": flow._draft["name"],
        "cup_type": flow._draft["cup_type_label"],
    })
    assert step1["step_id"] == "create_recipe_brew"
    step2 = await flow.async_step_create_recipe_brew(user_input={
        "dose_g": flow._draft["dose_g"],
        "ratio": flow._draft["ratio"],
        "grind_size": flow._draft["grind_size"],
        "grinder_speed_rpm": flow._draft["grinder_speed_rpm"],
        "pour_count": flow._draft["pour_count"],
        "enable_bypass_water": False,
    })
    assert step2["step_id"] == "create_recipe_pours"

    # Submit the (already-valid) pours and verify replace path is used.
    pours_input = _pours_input(flow._draft["pours"])
    result = await flow.async_step_create_recipe_pours(user_input=pours_input)
    assert result["step_id"] == "write_to_slot"
    coord.async_replace_recipe.assert_called_once()
    coord.async_add_recipe.assert_not_called()
    replaced = coord.async_replace_recipe.call_args[0][0]
    assert replaced["id"] == "local-test-1"  # tableId preserved
    # Each pour keeps its pattern through the form. The stored recipe pours
    # circular (3); a table with spiral and circular swapped turns it into 2.
    assert [p["pattern"] for p in replaced["pours"]] == [3, 3, 3]


@pytest.mark.parametrize("ratio, volumes, dose, first, expected", [
    ("1:34", [85, 85], 5, 85, 34),
    ("1:34", [85, 85], 4, 85, 42.5),
    ("1:7", [85, 85], 3, 85, 56.7),
    ("1:7", [100, 70], 4, 100, 42.5),
    ("1:7", [100, 70], 4, 110, 45),
    ("1:34", [85, 85], 5, 110, 39),
])
async def test_editing_a_tea_keeps_the_water_set_per_pour(ratio, volumes, dose, first, expected):
    from xbloom.cloud import recipe_to_cloud_body
    from .test_tea import _tea, _pour

    tea = _tea(share_url="", water_ratio=34, ratio=ratio, pours=[_pour(v) for v in volumes])
    flow, coord = _make_flow([tea])
    await flow.async_step_edit_recipe({"recipe_id": tea["id"]})
    await flow.async_step_create_recipe({"name": "Renamed", "cup_type": "Tea"})
    step = await flow.async_step_create_recipe_brew({"dose_g": dose, "pour_count": 2})
    assert float(step["description_placeholders"]["total_ml"]) == 170
    assert [p["volume_ml"] for p in flow._draft["pours"]] == volumes
    inputs = _pours_input(flow._draft["pours"])
    inputs["pour_0_volume_ml"] = first
    await flow.async_step_create_recipe_pours(inputs)
    saved = coord.async_replace_recipe.await_args.args[0]
    assert saved["name"] == "Renamed" and saved["share_url"] == ""
    assert saved["dose_g"] == dose and saved["ratio"] == f"1:{expected:g}"
    assert [p["volume_ml"] for p in saved["pours"]] == [first, volumes[1]]
    assert [(p["temperature_c"], p["pause_s"]) for p in saved["pours"]] == [(98, 90)] * 2
    assert recipe_to_cloud_body(saved)["grandWater"] == expected


@pytest.mark.parametrize("cup, maximum", [("Tea", 120), ("Omni dripper", 59)])
async def test_form_pause_limit_follows_the_cup(cup, maximum, monkeypatch):
    from custom_components.xbloom import config_flow

    select = MagicMock(wraps=config_flow._num_selector)
    monkeypatch.setattr(config_flow, "_num_selector", select)
    flow, _ = _make_flow()
    await flow.async_step_create_recipe({"name": "Test", "cup_type": cup})
    await flow.async_step_create_recipe_brew({**_VALID_RECIPE_INPUT, "dose_g": 5})
    assert {call.args[0].max for call in select.call_args_list if call.args[0].unit == "s"} == {maximum}


async def test_changing_a_teas_pour_count_shares_out_the_same_water():
    from .test_tea import _tea, _pour

    tea = _tea(pours=[_pour(100), _pour(70)])
    flow, _ = _make_flow([tea])
    await flow.async_step_edit_recipe({"recipe_id": tea["id"]})
    await flow.async_step_create_recipe_brew({"dose_g": 4, "pour_count": 3})
    pours = flow._draft["pours"]
    assert len(pours) == 3 and sum(p["volume_ml"] for p in pours) == pytest.approx(170)


# ---------------------------------------------------------------------------
# Delete flow
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_recipe_aborts_when_no_recipes():
    flow, _ = _make_flow(recipes=[])
    result = await flow.async_step_delete_recipe(user_input=None)
    assert result["type"] == "abort"
    assert result["reason"] == "no_recipes"


@pytest.mark.asyncio
async def test_delete_recipe_confirm_calls_async_delete_recipe():
    stored = _stored_recipe()
    flow, coord = _make_flow(recipes=[stored])
    pick = await flow.async_step_delete_recipe(user_input={"recipe_id": "local-test-1"})
    assert pick["step_id"] == "delete_recipe_confirm"
    result = await flow.async_step_delete_recipe_confirm(user_input={"confirm": True})
    assert result["type"] == "create_entry"
    assert result["data"].get("_last_deleted") == "Stored Recipe"
    coord.async_delete_recipe.assert_called_once_with("local-test-1")


@pytest.mark.asyncio
async def test_delete_recipe_unconfirmed_does_not_delete():
    stored = _stored_recipe()
    flow, coord = _make_flow(recipes=[stored])
    await flow.async_step_delete_recipe(user_input={"recipe_id": "local-test-1"})
    result = await flow.async_step_delete_recipe_confirm(user_input={"confirm": False})
    assert result["type"] == "create_entry"
    assert result["data"].get("_cancelled") is True
    coord.async_delete_recipe.assert_not_called()


# ---------------------------------------------------------------------------
# Write-to-slot sub-step
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_write_to_slot_skip_returns_success():
    flow, _ = _make_flow()
    flow._post_save = {"action": "_last_created", "name": "Test"}
    result = await flow.async_step_write_to_slot(user_input={"slot": "skip"})
    assert result["type"] == "create_entry"
    assert result["data"].get("_last_created") == "Test"
    flow.hass.services.async_call.assert_not_called()


@pytest.mark.asyncio
async def test_write_to_slot_calls_xbloom_service():
    flow, _ = _make_flow()
    flow._post_save = {"action": "_last_created", "name": "Test"}
    result = await flow.async_step_write_to_slot(user_input={"slot": "A"})
    assert result["type"] == "create_entry"
    assert result["data"].get("_slot_written") == "A"
    flow.hass.services.async_call.assert_called_once_with(
        "xbloom",
        "write_slot",
        {"slot": "A", "recipe_name": "Test"},
        blocking=True,
    )


# ---------------------------------------------------------------------------
# Round-trip _build_recipe → validate_recipe (bypass int contract)
# ---------------------------------------------------------------------------


def test_build_recipe_bypass_disabled_passes_validator():
    flow, _ = _make_flow()
    draft = {
        "name": "Test",
        "dose_g": 18.0,
        "ratio": "1:16",
        "grind_size": 40,
        "grinder_speed_rpm": 90,
        "pour_count": 3,
        "cup_type_label": "Omni dripper",
        "bypass_water_enabled": False,
        "bypass_volume_ml": None,
        "bypass_temp_c": None,
    }
    pours = flow._auto_fill_pours(draft)
    recipe = flow._build_recipe(draft, pours)
    assert validate_recipe(recipe) == {}


def test_build_recipe_bypass_enabled_passes_validator_when_fields_present():
    flow, _ = _make_flow()
    draft = {
        "name": "Test",
        "dose_g": 18.0,
        "ratio": "1:16",
        "grind_size": 40,
        "grinder_speed_rpm": 90,
        "pour_count": 3,
        "cup_type_label": "Omni dripper",
        "bypass_water_enabled": True,
        "bypass_volume_ml": 80.0,
        "bypass_temp_c": 92.0,
    }
    pours = flow._auto_fill_pours(draft)
    recipe = flow._build_recipe(draft, pours)
    assert validate_recipe(recipe) == {}
