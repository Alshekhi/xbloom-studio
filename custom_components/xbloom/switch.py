"""Connect switch for the xBloom Studio integration.

Single switch that, when ON, opens a live session: it holds a long-lived
BLE connection (Method 2) and streams every interesting machine event onto
the HA bus. Those events are voice-agnostic — they drive sensors and the
dashboard, and optionally feed spoken announcements via a blueprint. The
switch itself has no opinion about speech; speaking is an automation's job.

The session is transient by design (starts OFF, auto-expires on idle) so
the machine returns to the iOS app when you walk away.

Replaces the previous three separate mode switches (Scale / Grinder /
Brewer) which conflicted with each other (only one BLE connection per
device). Now one toggle covers the whole live session.
"""
from __future__ import annotations

import logging

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.restore_state import RestoreEntity

from .community_entities import entities_for as community_entities
from .const import CONF_IDLE_TIMEOUT, DOMAIN
from .live_session import LiveSessionListener
from .tool_common import refuse, require_machine_control
from xbloom.mode_listener import IDLE_TIMEOUT_SEC

_LOGGER = logging.getLogger(__name__)


def _device_info() -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, "xbloom_studio")},
        name="xBloom Studio",
        manufacturer="xBloom",
        model="Studio",
    )


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    runtime = entry.runtime_data
    resolver = runtime.ble_device_resolver

    # Idle auto-disconnect window: the library default unless the user overrode it
    # in the integration's options (CONF_IDLE_TIMEOUT).
    idle_timeout = float(entry.data.get(CONF_IDLE_TIMEOUT, IDLE_TIMEOUT_SEC))
    live_listener = LiveSessionListener(
        hass, resolver, idle_timeout_s=idle_timeout, entry_id=entry.entry_id,
    )
    runtime.live_session_listener = live_listener

    async_add_entities([
        XBloomConnectSwitch(live_listener, entry),
        XBloomUseGrinderSwitch(),
        XBloomMachineControlSwitch(entry),
    ])
    async_add_entities(community_entities(entry, "switch"))


class XBloomUseGrinderSwitch(SwitchEntity, RestoreEntity):
    """Whether a recipe brew should run the grinder (ON) or skip it (OFF).

    OFF means the beans are already ground (pre-ground / external grinder), so
    the machine goes straight to pouring. This is a stored preference, not a BLE
    command; the ``xbloom.start_brew`` service reads it (as ``use_preground =
    not on``) unless the caller passes ``use_preground`` explicitly.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "use_grinder"
    _attr_unique_id = "xbloom_use_grinder"
    _attr_icon = "mdi:coffee-maker"

    def __init__(self) -> None:
        self._attr_is_on = True  # default: use the grinder

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == "on"

    async def async_turn_on(self, **_kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **_kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()


class XBloomMachineControlSwitch(SwitchEntity, RestoreEntity):
    """Whether Home Assistant may set the machine going (ON) or not (OFF).

    OFF refuses every command that starts, prepares or changes something on
    the machine, from any caller: services, buttons, the AI tools. Stop, pause,
    cancel and disconnect stay allowed, as does all recipe and data work.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "machine_control"
    _attr_unique_id = "xbloom_machine_control"
    _attr_icon = "mdi:remote"

    def __init__(self, entry) -> None:
        self._entry = entry
        self._attr_is_on = True

    @property
    def device_info(self) -> DeviceInfo:
        return _device_info()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == "on"
        self._entry.runtime_data.machine_control = self._attr_is_on

    async def async_turn_on(self, **_kwargs) -> None:
        self._set(True)

    async def async_turn_off(self, **_kwargs) -> None:
        self._set(False)

    def _set(self, on: bool) -> None:
        self._entry.runtime_data.machine_control = on
        self._attr_is_on = on
        self.async_write_ha_state()


class XBloomConnectSwitch(SwitchEntity):
    """When ON: HA opens a live session — holds BLE and streams machine
    events onto the bus (for sensors, dashboard, and optional announcements).
    Transient by design; auto-expires on idle so the iOS app can reclaim BLE."""

    _attr_has_entity_name = True
    _attr_translation_key = "connect"
    _attr_unique_id = "xbloom_connect_switch"
    _attr_icon = "mdi:bluetooth-connect"

    def __init__(self, listener: LiveSessionListener, entry=None) -> None:
        self._listener = listener
        self._entry = entry
        self._attr_is_on = False

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, "xbloom_studio")},
            name="xBloom Studio",
            manufacturer="xBloom",
            model="Studio",
        )

    async def async_added_to_hass(self) -> None:
        """Flip OFF on connect failure or idle timeout."""
        await super().async_added_to_hass()

        @callback
        def _on_failed(_event) -> None:
            if self._attr_is_on:
                _LOGGER.info("[connect] failed — flipping switch OFF")
                self._attr_is_on = False
                self.async_write_ha_state()

        @callback
        def _on_auto_stopped(_event) -> None:
            if self._attr_is_on:
                _LOGGER.info("[connect] idle auto-stopped — flipping switch OFF")
                self._attr_is_on = False
                self.async_write_ha_state()

        self.async_on_remove(
            self.hass.bus.async_listen("xbloom_connect_failed", _on_failed)
        )
        @callback
        def _on_stopped(_event) -> None:
            # Ended by something other than this switch — a recipe brew closes
            # the session before it connects. Turning it off here already
            # flipped the state, so this is then a no-op.
            if self._attr_is_on:
                _LOGGER.info("[connect] session ended — flipping switch OFF")
                self._attr_is_on = False
                self.async_write_ha_state()

        self.async_on_remove(
            self.hass.bus.async_listen(
                "xbloom_connect_auto_stopped", _on_auto_stopped,
            )
        )
        self.async_on_remove(
            self.hass.bus.async_listen("xbloom_connect_stopped", _on_stopped)
        )

    async def async_will_remove_from_hass(self) -> None:
        await self._listener.stop()

    async def async_turn_on(self, **_kwargs) -> None:
        require_machine_control(self._entry)
        if getattr(getattr(self._entry, "runtime_data", None), "brew_reconnecting", False) is True:
            # A brew is getting the machine back; it takes one connection.
            raise refuse("brew_reconnecting")
        await self._listener.start()
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **_kwargs) -> None:
        # Turned off by hand while a recipe is picked: that is an undo. The
        # prepared recipe is taken back while the session can still say so.
        preparer = getattr(getattr(self._entry, "runtime_data", None), "preparer", None)
        if preparer is not None and not preparer.releasing:
            await preparer.async_undo()
        await self._listener.stop()
        self._attr_is_on = False
        self.async_write_ha_state()
        # Signal session end so live-only consumers (e.g. current_module) clear.
        # Idle-timeout and failure paths already emit their own lifecycle events
        # from the listener; this covers an explicit/user disconnect.
        self.hass.bus.async_fire("xbloom_connect_stopped", {"reason": "user"})
