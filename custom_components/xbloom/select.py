"""Select entities for the xBloom Studio integration.

  * XBloomRecipeSelect — recipe library
  * XBloomLibraryRecipeSelect — a recipe to archive or delete, never prepared
  * XBloomArchivedRecipeSelect — the archived recipes, for Restore
  * XBloomModeSelect / XBloomWaterSourceSelect / XBloomTempUnitSelect /
    XBloomWeightUnitSelect — machine settings. Each calls
    the matching `xbloom.set_*` service and remembers the user's last value
    via RestoreEntity (we deliberately don't read state back from the
    machine).
"""
import logging

from homeassistant.components.select import SelectEntity
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .ble_entities import send_brewer_pattern_live, signal_event
from .tool_common import require_machine_control
from .const import DOMAIN, SIGNAL_TASTE, TASTE_GRIND
from .community_entities import entities_for as community_entities
from .coordinator import XBloomCoordinator
from .prepare import signal_clear_recipe
from .coffee_lab.entities import entities_for as coffee_lab_entities
from xbloom import spec

_LOGGER = logging.getLogger(__name__)
PARALLEL_UPDATES = 0  # coordinator manages all updates; select is read-only

# Live-session bus event (emitted by live_session.py) the pattern select uses.
EV_BREWER_SETTING = "xbloom_brewer_setting_changed"
# Module-entered event (live_session.py) — the mode select reflects off it, since
# the machine's screen tracks Auto/Pro 1:1 and arrives promptly (the 40521
# status reply that carries `mode` is sent only once per connection).
EV_MODULE_ENTERED = "xbloom_module_entered"
# Fired when the mode is changed from HA (dashboard/service) so the announce
# blueprint can speak it — a commanded 11511 emits no machine screen-event.
EV_MODE_CHANGED = "xbloom_mode_changed"

from .stories.entities import (
    XBloomBrewStoriesSelect, XBloomSpokenStoryPartsSelect, XBloomStoryLanguageSelect,
)

async def async_setup_entry(hass, entry, async_add_entities) -> None:
    """Set up the xBloom select entities from a config entry."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities([
        XBloomRecipeSelect(coordinator),
        XBloomLibraryRecipeSelect(coordinator),
        XBloomArchivedRecipeSelect(coordinator),
        # Machine setting selects — pass entry so they can sync their
        # current value from the machine's status reply (signal_event).
        XBloomModeSelect(entry),
        XBloomWaterSourceSelect(entry),
        XBloomTempUnitSelect(entry),
        XBloomWeightUnitSelect(entry),
        XBloomBrewPatternSelect(entry),
        XBloomTasteSelect(entry),
        XBloomBrewStoriesSelect(entry),
        XBloomStoryLanguageSelect(entry),
        XBloomSpokenStoryPartsSelect(entry),
    ])
    # Coffee Lab's, only while it is switched on.
    async_add_entities(coffee_lab_entities(entry.runtime_data.coffee_lab, "select"))
    async_add_entities(community_entities(entry, "select"))


def labelled(recipes: list[dict]) -> list[tuple[str, dict]]:
    """Each recipe with the label it is offered under.

    A select speaks in names and two recipes can share one — the same
    recipe saved twice is two recipes on purpose. The second and later of a
    shared name carry a counter, or picking one of them silently picked
    the first. The recipe's identity is still its id; this is only how it
    is spoken about.
    """
    seen: dict[str, int] = {}
    labels: list[tuple[str, dict]] = []
    for recipe in recipes:
        name = recipe["name"]
        seen[name] = seen.get(name, 0) + 1
        labels.append((name if seen[name] == 1 else f"{name} ({seen[name]})", recipe))
    return labels


def _device() -> DeviceInfo:
    return DeviceInfo(identifiers={(DOMAIN, "xbloom_studio")})


class XBloomLibraryRecipeSelect(CoordinatorEntity, SelectEntity):
    """A recipe to archive or delete, picked apart from the one to brew.

    Picking it changes nothing on the machine, unlike the Recipe select,
    which prepares what it holds. Held by id; nothing is picked until one is,
    so a dashboard shows the recipe's actions only then.
    """

    _attr_entity_registry_visible_default = False  # see workflow_entities.py

    _attr_has_entity_name = True
    _attr_translation_key = "library_recipe"
    _attr_unique_id = "xbloom_library_recipe_select"
    _attr_icon = "mdi:book-open-variant"

    def __init__(self, coordinator: XBloomCoordinator) -> None:
        super().__init__(coordinator)
        self._current_id: str | None = None

    @property
    def device_info(self) -> DeviceInfo:
        return _device()

    def _labels(self) -> list[tuple[str, dict]]:
        return labelled(self.coordinator.data or [])

    def _pick(self) -> tuple[str, dict] | None:
        return next((lr for lr in self._labels() if str(lr[1].get("id")) == self._current_id), None)

    @property
    def options(self) -> list[str]:
        return [label for label, _ in self._labels()]

    @property
    def current_option(self) -> str | None:
        picked = self._pick()
        return picked[0] if picked else None

    @property
    def extra_state_attributes(self) -> dict | None:
        picked = self._pick()
        return {"id": str(picked[1].get("id"))} if picked else None

    async def async_select_option(self, option: str) -> None:
        self._current_id = next(
            (str(recipe.get("id")) for label, recipe in self._labels() if label == option), None,
        )
        self.async_write_ha_state()


class XBloomArchivedRecipeSelect(CoordinatorEntity, SelectEntity):
    """The archived recipes; the pick is what Restore Archived Recipe brings back.

    Held by id, like the recipe select. The whole archived recipe is its
    attributes, so a dashboard can show what is being restored.
    """

    _attr_entity_registry_visible_default = False  # see workflow_entities.py

    _attr_has_entity_name = True
    _attr_translation_key = "archived_recipe"
    _attr_unique_id = "xbloom_archived_recipe_select"
    _attr_icon = "mdi:archive"

    def __init__(self, coordinator: XBloomCoordinator) -> None:
        super().__init__(coordinator)
        self._current_id: str | None = None

    @property
    def device_info(self) -> DeviceInfo:
        return _device()

    def _labels(self) -> list[tuple[str, dict]]:
        return labelled([e["recipe"] for e in self.coordinator.archive.entries])

    def _pick(self) -> tuple[str, dict] | None:
        """The picked archived recipe, or the first one when none is.

        Never nothing while the archive holds something, so the select reads
        `unknown` exactly when the archive is empty — which is what a
        dashboard hides the archive by.
        """
        labels = self._labels()
        picked = next((lr for lr in labels if str(lr[1].get("id")) == self._current_id), None)
        return picked or (labels[0] if labels else None)

    @property
    def options(self) -> list[str]:
        return [label for label, _ in self._labels()]

    @property
    def current_option(self) -> str | None:
        picked = self._pick()
        return picked[0] if picked else None

    @property
    def extra_state_attributes(self) -> dict | None:
        picked = self._pick()
        if picked is None:
            return None
        entry = self.coordinator.archive.get(str(picked[1].get("id")))
        return {**entry["recipe"], "archived_at": entry["archived_at"], "cloud": entry["cloud"]}

    async def async_select_option(self, option: str) -> None:
        for label, recipe in self._labels():
            if label == option:
                self._current_id = str(recipe.get("id"))
                break
        self.async_write_ha_state()


class XBloomRecipeSelect(CoordinatorEntity, SelectEntity):
    """Select entity that lists all recipes from the xBloom library.

    Selecting a recipe stores its name as state. The full recipe dict
    (all 20+ fields) is exposed via extra_state_attributes so the brew path
    can read grinder_size, pours, dose_g, etc. without an extra API call.

    Contract: the brew path reads extra_state_attributes['id'] (not the
    entity state string) to determine which recipe to brew. The entity state
    is the recipe name for human display only.

    The pick is held by recipe id — two recipes can share a name. It does not
    survive a restart: picking a recipe is what prepares it on the machine,
    and nothing is prepared at startup, so a restored pick would show a recipe
    Start Brew could not start at once. A finished brew unpicks it the same way.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "recipe"
    _attr_unique_id = "xbloom_recipe_select"

    def __init__(self, coordinator: XBloomCoordinator) -> None:
        super().__init__(coordinator)
        self._current_id: str | None = None

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info to group entity under 'xBloom Studio' device card."""
        return DeviceInfo(
            identifiers={(DOMAIN, "xbloom_studio")},
            name="xBloom Studio",
            manufacturer="xBloom",
            model="Studio",
        )

    def _selected(self) -> dict | None:
        """The picked recipe, if the library holds it."""
        if self._current_id is None:
            return None
        for recipe in self.coordinator.data or []:
            if str(recipe.get("id")) == self._current_id:
                return recipe
        return None

    def _labels(self) -> list[tuple[str, dict]]:
        return labelled(self.coordinator.data or [])

    @property
    def options(self) -> list[str]:
        """Return the recipes as select options."""
        return [label for label, _ in self._labels()]

    @property
    def current_option(self) -> str | None:
        """Return the label the selected recipe is offered under."""
        current = self._current_id
        for label, recipe in self._labels():
            if str(recipe.get("id")) == current:
                return label
        return None

    @property
    def extra_state_attributes(self) -> dict | None:
        """Return full recipe detail as attributes when a recipe is selected.

        All Recipe TypedDict fields are JSON-safe primitives and lists of dicts.
        """
        recipe = self._selected()
        return dict(recipe) if recipe else None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        @callback
        def _unpick() -> None:
            # A brew over, or a change of mind: the next brew starts from a
            # fresh pick.
            self._current_id = None
            self.async_write_ha_state()

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_clear_recipe(self.coordinator.config_entry.entry_id), _unpick,
            )
        )

    async def async_select_option(self, option: str) -> None:
        """Handle recipe selection from the HA UI or service call.

        By label first, so the second of a shared name is reachable; then by
        plain name, which is what a script or an agent passes.
        """
        for label, recipe in self._labels():
            if label == option:
                self._current_id = str(recipe.get("id"))
                break
        else:
            for recipe in self.coordinator.data or []:
                if recipe["name"] == option:
                    self._current_id = str(recipe.get("id"))
                    break
        self.async_write_ha_state()

    def _handle_coordinator_update(self) -> None:
        """Let go of the pick if a refresh removed it from the library.

        Prevents HA warning: 'current_option X is not in options [...]'. A
        library that has not loaded yet removes nothing — a restored pick
        waits for it.
        """
        if self._current_id and self.coordinator.data and self._selected() is None:
            _LOGGER.debug(
                "Selected recipe id %s no longer in library after refresh; resetting",
                self._current_id,
            )
            self._current_id = None
        super()._handle_coordinator_update()


# ---------------------------------------------------------------------------
# Machine setting selects
#
# Each calls a single xbloom.set_* service on change. It now ALSO syncs its
# current value from the machine's RD_MachineInfo status reply (cmd 40521, via
# signal_event), which the machine sends once per handshake — so the select
# reflects the machine's ACTUAL state as of the last connection, not just "what
# HA last asked for". Selecting an option updates optimistically and sends the
# command; the next connection's status reply confirms.
# (This supersedes the old "no read-back" stance now that the
# status reply field map is app-confirmed — see ble.decode_notification.)
# ---------------------------------------------------------------------------
class _XBloomSettingSelect(SelectEntity, RestoreEntity):
    """Shared base for the machine setting selects."""

    _attr_has_entity_name = True
    _service: str = ""           # xbloom.<name>
    _service_arg: str = ""       # name of the call.data key
    _attr_options: list[str] = []
    _attr_entity_category = None  # default — show in the main UI
    # Status reply field (from ble.decode_notification) this select mirrors.
    # None for pure-storage selects (e.g. brew pattern) that never read the
    # machine.
    _status_key: str | None = None

    def __init__(self, entry=None) -> None:
        self._entry = entry
        self._current_option: str | None = None

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, "xbloom_studio")},
            name="xBloom Studio",
            manufacturer="xBloom",
            model="Studio",
        )

    @property
    def current_option(self) -> str | None:
        return self._current_option

    async def async_added_to_hass(self) -> None:
        """Restore the last option, then keep it synced to the machine's status reply."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state in self._attr_options:
            self._current_option = last.state

        if self._status_key and self._entry is not None:
            @callback
            def _on_event(decoded: dict) -> None:
                val = decoded.get(self._status_key)
                if val in self._attr_options and val != self._current_option:
                    self._current_option = val
                    self.async_write_ha_state()

            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass, signal_event(self._entry.entry_id), _on_event,
                )
            )

    async def async_select_option(self, option: str) -> None:
        if option not in self._attr_options:
            _LOGGER.warning(
                "%s: ignoring out-of-range option %r (allowed: %s)",
                self._attr_unique_id, option, self._attr_options,
            )
            return
        # Refused here, before the option is shown as set: the service call
        # below does not wait, so a refusal raised there would only be logged
        # while the select showed (and the mode select announced) a change
        # that never happened.
        if self._entry is not None:
            from .tool_common import require_machine_control

            require_machine_control(self._entry)
        await self.hass.services.async_call(
            DOMAIN, self._service, {self._service_arg: option}, blocking=False,
        )
        self._current_option = option
        self.async_write_ha_state()


class XBloomModeSelect(_XBloomSettingSelect):
    """Auto (Easy) vs Pro mode (BLE cmd 11511)."""

    _attr_translation_key = "mode"
    _attr_unique_id = "xbloom_mode_select"
    _attr_icon = "mdi:cog"
    _attr_options = list(spec.MODES)
    _service = "set_mode"
    _service_arg = "mode"
    # The status reply (40521) carries the authoritative "auto"/"pro", but it
    # is sent only once per connection — kept as the backstop. Prompt
    # reflection comes from the module screen below.
    _status_key = "mode"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()   # restore + status reply reflect

        # PROMPT REFLECT: the machine has no async mode notify and the mode-
        # carrying status reply comes only once per connection, so a
        # machine-side switch (triple-press the centre knob) wasn't moving
        # this dropdown. The SCREEN tracks
        # the mode 1:1 and is reported at once via xbloom_module_entered: the
        # Auto/EasyMode screen == Auto mode; every Pro screen (home/grinder/
        # brewer/scale) == Pro mode. Reflect that SILENTLY — the module path
        # already speaks the screen, so firing our own announce here would
        # double it. The status reply stays the authoritative backstop.
        @callback
        def _on_module(event) -> None:
            module = event.data.get("module")
            if module == "auto":
                mode = "auto"
            elif module in ("home", "grinder", "brewer", "scale"):
                mode = "pro"
            else:
                return
            if mode in self._attr_options and mode != self._current_option:
                self._current_option = mode
                self.async_write_ha_state()

        self.async_on_remove(
            self.hass.bus.async_listen(EV_MODULE_ENTERED, _on_module)
        )

    async def async_select_option(self, option: str) -> None:
        await super().async_select_option(option)   # sends 11511 + optimistic set
        # ANNOUNCE (HA/dashboard path only): a commanded mode switch produces no
        # machine screen-event, so nothing would otherwise be announced.
        # Fire a dedicated event the announce blueprint speaks. A
        # machine-side switch is voiced via the module path instead, so this
        # fires ONLY here — no double announce.
        if option in self._attr_options:
            self.hass.bus.async_fire(EV_MODE_CHANGED, {"mode": option})


class XBloomWaterSourceSelect(_XBloomSettingSelect):
    """Internal tank vs external tap (BLE cmd 4508)."""

    _attr_translation_key = "water_source"
    _attr_unique_id = "xbloom_water_source_select"
    _attr_icon = "mdi:water"
    _attr_options = list(spec.WATER_SOURCE_CODES)
    _service = "set_water_source"
    _service_arg = "source"
    _status_key = "water_source"  # status reply "tank"/"tap"


class XBloomTempUnitSelect(_XBloomSettingSelect):
    """Display temperature unit (BLE cmd 8010)."""

    _attr_translation_key = "temperature_unit"
    _attr_unique_id = "xbloom_temp_unit_select"
    _attr_icon = "mdi:thermometer"
    _attr_options = list(spec.TEMP_UNIT_CODES)
    _service = "set_temp_unit"
    _service_arg = "unit"
    _status_key = "temp_unit"     # status reply "c"/"f"


class XBloomWeightUnitSelect(_XBloomSettingSelect):
    """Display weight unit (BLE cmd 8005)."""

    _attr_translation_key = "weight_unit"
    _attr_unique_id = "xbloom_weight_unit_select"
    _attr_icon = "mdi:scale"
    _attr_options = list(spec.WEIGHT_UNIT_CODES)
    _service = "set_weight_unit"
    _service_arg = "unit"
    _status_key = "weight_unit"   # status reply "g"/"oz"/"ml"


class XBloomBrewPatternSelect(_XBloomSettingSelect):
    """Pour pattern — two-way, like the grinder/temperature sliders.

    REFLECT: mirrors the brewer's pattern knob (RD_BREWER_MODE 8107) while a
    Connect session streams. DRIVE: while Connected, choosing a pattern sends
    8016 (APP_BREWER_SET_PATTERN, pattern-only) — the app's live pattern command,
    independent of temperature — then speaks it. When not Connected it's a plain
    stored preference (read by the standalone brew button/service).
    """

    _attr_translation_key = "brew_pattern"
    _attr_unique_id = "xbloom_brew_pattern_select"
    _attr_icon = "mdi:rotate-3d-variant"
    _attr_options = list(spec.PATTERN_NAMES)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()   # restore last option
        if self._current_option is None:
            self._current_option = "spiral"   # sensible first-run default

        # REFLECT — the pattern knob fires xbloom_brewer_setting_changed
        # {setting:"pattern", value:<byte>, value_name:<name>}. Update directly
        # (never via async_select_option) so it can't re-drive the machine.
        @callback
        def _on_event(event) -> None:
            data = event.data
            if data.get("setting") != "pattern":
                return
            name = data.get("value_name") or spec.PATTERN_BYTE_TO_NAME.get(
                data.get("value")
            )
            if name in self._attr_options and name != self._current_option:
                self._current_option = name
                self.async_write_ha_state()

        self.async_on_remove(
            self.hass.bus.async_listen(EV_BREWER_SETTING, _on_event)
        )

    def _live_listener(self):
        listener = getattr(
            getattr(self._entry, "runtime_data", None),
            "live_session_listener", None,
        )
        return listener if (listener is not None and listener.is_running) else None

    async def async_select_option(self, option: str) -> None:
        if option not in self._attr_options:
            _LOGGER.warning(
                "%s: ignoring out-of-range option %r (allowed: %s)",
                self._attr_unique_id, option, self._attr_options,
            )
            return
        if self._live_listener() is not None:   # would drive the machine
            require_machine_control(self._entry)
        self._current_option = option
        self.async_write_ha_state()

        # DRIVE — only when a live session holds the link; else it's a setpoint.
        if self._live_listener() is None:
            return
        pattern_byte = spec.PATTERN_NAME_TO_BYTE.get(option)
        if pattern_byte is None:
            return
        # Pattern-only live set (cmd 8016), independent of temperature — the app's
        # brewer-screen pattern command.
        ok = await send_brewer_pattern_live(self._entry, pattern_byte)
        if ok:
            # Speak it (parity with a knob turn — a commanded set emits no
            # machine knob-event, so nothing would be announced).
            self.hass.bus.async_fire(
                EV_BREWER_SETTING,
                {"setting": "pattern", "value": pattern_byte, "value_name": option},
            )


class XBloomTasteSelect(SelectEntity):
    """Taste: a one-off grind change to the picked recipe, the recipe kept.

    Less sour grinds finer, less bitter coarser (const.TASTE_GRIND); the
    Brew Grind Size slider moves with it, so what will be sent is in sight.
    Kept until a brew has used its coffee or another bag is chosen
    (prepare.reset_taste), and not across a restart: a correction asked of
    one brew is not silently asked of the next.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "brew_taste"
    _attr_unique_id = "xbloom_brew_taste"
    _attr_icon = "mdi:emoticon-tongue-outline"
    _attr_options = list(TASTE_GRIND)

    def __init__(self, entry) -> None:
        self._entry = entry

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(identifiers={(DOMAIN, "xbloom_studio")})

    @property
    def _signal(self) -> str:
        return f"{SIGNAL_TASTE}_{self._entry.entry_id}"

    @property
    def current_option(self) -> str:
        return self._entry.runtime_data.taste

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, self._signal, self.async_write_ha_state)
        )

    async def async_select_option(self, option: str) -> None:
        self._entry.runtime_data.taste = option
        async_dispatcher_send(self.hass, self._signal)
