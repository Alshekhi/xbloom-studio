"""An address a connect found to be another device is dropped and skipped.

A Bluetooth proxy can attach the machine's advertised name to a neighbour's
address, and an entry that saved that address connected to the neighbour on
every action. The connect itself tells: the neighbour has none of the
machine's characteristics. The address is then forgotten, the machine is looked
up by name again, and the neighbour is skipped from then on.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from custom_components.xbloom import (
    _resolve_ble_device,
    forget_wrong_address,
    machine_client,
    remember_address,
    wrong_addresses,
)
from custom_components.xbloom.const import CONF_BLE_ADDRESS, CONF_BLE_NAME

NAME = "XBLOOM ABC123"
MACHINE = "AA:BB:CC:00:00:01"
NEIGHBOUR = "AA:BB:CC:00:00:99"


def _entry(address=NEIGHBOUR, following_brew=False):
    entry = MagicMock(entry_id="e1")
    entry.data = {CONF_BLE_NAME: NAME, **({CONF_BLE_ADDRESS: address} if address else {})}
    entry.runtime_data.following_brew = following_brew
    entry.runtime_data.brew_reconnecting = False
    return entry


def _hass():
    hass = MagicMock()
    hass.data = {}
    return hass


def test_a_saved_address_found_wrong_is_dropped_and_the_entry_reloaded():
    hass, entry = _hass(), _entry()
    forget_wrong_address(hass, entry, NEIGHBOUR)
    hass.config_entries.async_update_entry.assert_called_once_with(entry, data={CONF_BLE_NAME: NAME})
    hass.config_entries.async_schedule_reload.assert_called_once_with("e1")
    assert NEIGHBOUR in wrong_addresses(hass, "e1")


def test_no_reload_while_a_brew_is_followed():
    hass, entry = _hass(), _entry(following_brew=True)
    forget_wrong_address(hass, entry, NEIGHBOUR)
    hass.config_entries.async_update_entry.assert_called_once()
    hass.config_entries.async_schedule_reload.assert_not_called()


def test_a_wrong_address_not_saved_leaves_the_entry_alone():
    hass, entry = _hass(), _entry(address=MACHINE)
    forget_wrong_address(hass, entry, NEIGHBOUR)
    hass.config_entries.async_update_entry.assert_not_called()
    assert NEIGHBOUR in wrong_addresses(hass, "e1")


def test_a_wrong_address_is_never_remembered():
    hass, entry = _hass(), _entry(address=None)
    wrong_addresses(hass, "e1").add(NEIGHBOUR)
    remember_address(hass, entry, NEIGHBOUR)
    hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.asyncio
async def test_the_lookup_by_name_skips_a_wrong_address():
    from homeassistant.components import bluetooth

    hass, entry = _hass(), _entry(address=None)
    wrong_addresses(hass, "e1").add(NEIGHBOUR)
    neighbour, machine = MagicMock(address=NEIGHBOUR), MagicMock(address=MACHINE)
    neighbour.name = machine.name = NAME
    with patch.object(bluetooth, "async_discovered_service_info",
                      MagicMock(return_value=[neighbour, machine])):
        device = await _resolve_ble_device(hass, entry, NAME)
    assert device is machine.device


def test_a_client_told_of_a_wrong_device_forgets_the_address():
    hass, entry = _hass(), _entry()
    client = machine_client(hass, entry, MagicMock(address=NEIGHBOUR))
    client._on_wrong_device(NEIGHBOUR)
    assert NEIGHBOUR in wrong_addresses(hass, "e1")
    hass.config_entries.async_update_entry.assert_called_once()
