"""The Firmware entity: the installed version beside the latest one, and no Install."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.xbloom.const import CONF_PRODUCT_ID
from custom_components.xbloom.update import XBloomFirmwareUpdate

# --------------------------------------------------------------------------- #
# Fakes                                                                       #
# --------------------------------------------------------------------------- #
def _make_entry(
    *,
    serial: str | None = "J15ABC123",
    logged_in: bool = True,
    installed: str | None = None,
):
    coordinator = MagicMock()
    coordinator.cloud_logged_in = logged_in
    coordinator.async_add_listener = MagicMock(return_value=lambda: None)

    runtime = SimpleNamespace(
        coordinator=coordinator,
        cloud=AsyncMock(),
        installed_fw_version=installed,
    )

    entry = MagicMock()
    entry.data = {CONF_PRODUCT_ID: serial}
    entry.entry_id = "test_entry"
    entry.runtime_data = runtime
    return entry


def _make_entity(**kwargs) -> XBloomFirmwareUpdate:
    entry = _make_entry(**kwargs)
    entity = XBloomFirmwareUpdate(entry)
    entity.hass = MagicMock()
    # Entity plumbing that normally arrives via async_added_to_hass.
    entity.async_write_ha_state = MagicMock()
    entity.schedule_update_ha_state = MagicMock()
    entity.async_schedule_update_ha_state = MagicMock()
    entity.async_on_remove = MagicMock()
    return entity


def test_it_never_offers_to_install() -> None:
    assert not getattr(_make_entity(), "supported_features", 0)
    assert not hasattr(XBloomFirmwareUpdate, "async_install")


# --------------------------------------------------------------------------- #
# available — firmware comparison is a cloud feature                          #
# --------------------------------------------------------------------------- #
def test_unavailable_when_logged_out() -> None:
    entity = _make_entity(logged_in=False)
    entity._latest = "1.2.3"
    assert entity.available is False


def test_unavailable_without_serial() -> None:
    entity = _make_entity(serial=None)
    entity._latest = "1.2.3"
    assert entity.available is False


def test_unavailable_before_latest_is_known() -> None:
    entity = _make_entity()
    assert entity._latest is None
    assert entity.available is False


def test_available_when_logged_in_with_serial_and_latest() -> None:
    entity = _make_entity()
    entity._latest = "1.2.3"
    assert entity.available is True


# --------------------------------------------------------------------------- #
# installed_version — captured from the BLE status reply                      #
# --------------------------------------------------------------------------- #
def test_ble_event_captures_firmware_version() -> None:
    entity = _make_entity()
    entity._on_ble_event({"fw_version": "1.2.0"})
    assert entity.installed_version == "1.2.0"
    entity.schedule_update_ha_state.assert_called_once()


def test_ble_event_without_version_is_ignored() -> None:
    """Most notifications carry no fw_version — they must not write state."""
    entity = _make_entity()
    entity._on_ble_event({"weight": 18.2})
    assert entity.installed_version is None
    entity.schedule_update_ha_state.assert_not_called()


def test_repeated_same_version_does_not_rewrite_state() -> None:
    """Every connection reports the version again; only a *change* is worth a state write."""
    entity = _make_entity(installed="1.2.0")
    entity._on_ble_event({"fw_version": "1.2.0"})
    entity.schedule_update_ha_state.assert_not_called()


def test_ble_event_uses_threadsafe_state_write() -> None:
    """Notifications can arrive off-loop, so the direct write would be unsafe."""
    entity = _make_entity()
    entity._on_ble_event({"fw_version": "9.9.9"})
    entity.schedule_update_ha_state.assert_called_once()
    entity.async_write_ha_state.assert_not_called()


# --------------------------------------------------------------------------- #
# Login-state transitions                                                     #
# --------------------------------------------------------------------------- #
def test_login_transition_triggers_refresh() -> None:
    """Latest version should appear right after login, not 6 hours later."""
    entity = _make_entity(logged_in=False)
    entity._was_logged_in = False
    entity._entry.runtime_data.coordinator.cloud_logged_in = True
    entity._on_coordinator_update()
    entity.async_schedule_update_ha_state.assert_called_once_with(force_refresh=True)


def test_logout_clears_latest_version() -> None:
    entity = _make_entity()
    entity._was_logged_in = True
    entity._latest = "1.2.3"
    entity._entry.runtime_data.coordinator.cloud_logged_in = False
    entity._on_coordinator_update()
    assert entity._latest is None


def test_coordinator_update_without_transition_does_nothing() -> None:
    """Recipe changes also tick the coordinator — don't call the cloud for those."""
    entity = _make_entity(logged_in=True)
    entity._was_logged_in = True
    entity._on_coordinator_update()
    entity.async_schedule_update_ha_state.assert_not_called()
    entity.async_write_ha_state.assert_not_called()


# --------------------------------------------------------------------------- #
# async_update — cloud poll                                                   #
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_update_populates_from_cloud() -> None:
    entity = _make_entity()
    entity._entry.runtime_data.cloud.firmware_check = AsyncMock(
        return_value={
            "version": "1.3.0",
            "version_id": 42,
            "notes_en": "Fixes grinding",
            "download_url": "https://example.invalid/fw.bin",
        }
    )
    await entity.async_update()
    assert entity.latest_version == "1.3.0"
    assert entity.release_summary == "Fixes grinding"
    assert "release_url" not in type(entity).__dict__, "a file to download, not a page to read"


@pytest.mark.asyncio
async def test_update_skips_cloud_when_logged_out() -> None:
    entity = _make_entity(logged_in=False)
    entity._latest = "stale"
    await entity.async_update()
    assert entity.latest_version is None
    entity._entry.runtime_data.cloud.firmware_check.assert_not_called()


@pytest.mark.asyncio
async def test_update_falls_back_to_chinese_notes() -> None:
    """notes_en is often empty; the zh notes are better than no summary."""
    entity = _make_entity()
    entity._entry.runtime_data.cloud.firmware_check = AsyncMock(
        return_value={"version": "1.3.0", "notes_en": "", "notes_zh": "修复"}
    )
    await entity.async_update()
    assert entity.release_summary == "修复"


@pytest.mark.asyncio
async def test_update_survives_cloud_error() -> None:
    """A failed poll must not blow up the entity or wipe a known version."""
    from xbloom.exceptions import XBloomAPIError

    entity = _make_entity()
    entity._latest = "1.2.3"
    entity._entry.runtime_data.cloud.firmware_check = AsyncMock(
        side_effect=XBloomAPIError("boom")
    )
    await entity.async_update()
    assert entity.latest_version == "1.2.3"


# --------------------------------------------------------------------------- #
# The first cloud check                                                       #
# --------------------------------------------------------------------------- #
async def _add(entity) -> None:
    entity.async_get_last_state = AsyncMock(return_value=None)
    with patch("custom_components.xbloom.update.async_dispatcher_connect",
               MagicMock(return_value=lambda: None)):
        await entity.async_added_to_hass()


@pytest.mark.asyncio
async def test_the_latest_version_is_asked_for_at_startup() -> None:
    # It was asked for on the 6-hour poll and on a login transition, neither of
    # which happens at startup — so the entity read `unavailable` for up to six
    # hours after every restart, with no latest version to compare against.
    entity = _make_entity(logged_in=True)
    await _add(entity)
    entity.async_schedule_update_ha_state.assert_called_once_with(force_refresh=True)


@pytest.mark.asyncio
async def test_no_cloud_call_at_startup_when_logged_out() -> None:
    entity = _make_entity(logged_in=False)
    await _add(entity)
    entity.async_schedule_update_ha_state.assert_not_called()
