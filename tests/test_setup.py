"""Regression tests for startup on Home Assistant 2026.12 and Python 3.14."""

import asyncio
import os
from importlib import import_module
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from homeassistant.config_entries import ConfigEntry, current_entry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import frame

from custom_components import reolink_nvr
from custom_components.reolink_nvr.const import DOMAIN, PLATFORMS
from custom_components.reolink_nvr.coordinator import ReolinkNvrCoordinator


@pytest_asyncio.fixture
async def setup_context(tmp_path, monkeypatch):
    """Use a real HA device registry with mocked NVR discovery."""
    hass = HomeAssistant(str(tmp_path))
    entry = ConfigEntry(
        data={"host": "192.0.2.1", "username": "admin", "password": "test"},
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        minor_version=1,
        options={},
        source="user",
        subentries_data=None,
        title="NVR",
        unique_id="nvr-serial",
        version=1,
    )
    entry_token = current_entry.set(entry)
    monkeypatch.setattr(frame._hass, "hass", hass)
    hass.config_entries = Mock()
    hass.config_entries.async_get_entry.return_value = entry
    hass.data[DOMAIN] = {}
    dr.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    monkeypatch.setattr(
        dr, "report_usage", Mock(side_effect=AssertionError("Deprecated registry API"))
    )
    coordinator = ReolinkNvrCoordinator(hass, entry)
    coordinator.api.serial = "nvr-serial"
    coordinator.api.nvr_name = "NVR"
    coordinator.api.model = "RLN16"
    coordinator.api.sw_version = "firmware"
    coordinator.data = {
        channel: {
            "online": True,
            "name": f"Camera {channel}",
            "model": "Camera",
            "ptz_supported": True,
            "has_speaker": True,
        }
        for channel in range(15)
    }
    monkeypatch.setattr(coordinator, "async_setup", AsyncMock())
    monkeypatch.setattr(coordinator, "async_config_entry_first_refresh", AsyncMock())
    monkeypatch.setattr(coordinator, "async_save_cache", AsyncMock())
    monkeypatch.setattr(coordinator, "async_full_refresh", AsyncMock())
    monkeypatch.setattr(coordinator.api, "login", AsyncMock())
    monkeypatch.setattr(
        reolink_nvr, "ReolinkNvrCoordinator", Mock(return_value=coordinator)
    )
    try:
        yield hass, entry, coordinator
    finally:
        await hass.async_stop(force=True)
        current_entry.reset(entry_token)


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [False, True])
async def test_parent_registered_before_all_platforms(
    setup_context, monkeypatch, cached
):
    """All 15 channels link to the same parent without deprecated calls."""
    hass, entry, coordinator = setup_context
    coordinator._loaded_from_cache = cached
    registry = dr.async_get(hass)
    camera_entities = []

    async def forward_entry_setups(config_entry, platforms):
        assert config_entry is entry
        assert platforms == PLATFORMS
        parent = registry.async_get_device_by_identifier(
            (DOMAIN, "nvr-serial"), entry.entry_id
        )
        assert parent is not None
        assert parent.name == "NVR"
        assert parent.model == "RLN16"
        assert parent.sw_version == "firmware"
        for platform_name in ("camera", "button", "number", "select", "switch"):
            platform = import_module(f"custom_components.reolink_nvr.{platform_name}")
            entities = []
            await platform.async_setup_entry(hass, entry, entities.extend)
            assert entities
            for entity in entities:
                assert entity.device_info.via_device_id == parent.id
                device = registry.async_get_or_create_from_info(
                    config_entry_id=entry.entry_id, device_info=entity.device_info
                )
                assert device.via_device_id == parent.id
                assert entity.available
            if platform_name == "camera":
                camera_entities.extend(entities)

    hass.config_entries.async_forward_entry_setups = AsyncMock(
        side_effect=forward_entry_setups
    )
    assert await reolink_nvr.async_setup_entry(hass, entry)
    await hass.async_block_till_done()
    assert len(camera_entities) == 15
    assert {entity.unique_id for entity in camera_entities} == {
        f"nvr-serial_{channel}_camera" for channel in range(15)
    }
    assert len(dr.async_entries_for_config_entry(registry, entry.entry_id)) == 16
    dr.report_usage.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["1.2.1", None])
async def test_frontend_uses_loaded_metadata_and_executor(
    setup_context, monkeypatch, version
):
    """Filesystem checks run off-thread; version comes from HA's metadata."""
    from homeassistant.components import frontend

    hass, _, _ = setup_context
    hass.http = SimpleNamespace(async_register_static_paths=AsyncMock())
    add_js = Mock()
    monkeypatch.setattr(frontend, "add_extra_js_url", add_js)
    metadata = AsyncMock(return_value=SimpleNamespace(version=version))
    monkeypatch.setattr(reolink_nvr, "async_get_integration", metadata)
    real_isfile = os.path.isfile
    checked_files = []

    def checked_isfile(file_path):
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        checked_files.append(file_path)
        return real_isfile(file_path)

    monkeypatch.setattr(os.path, "isfile", checked_isfile)
    with monkeypatch.context() as context:
        context.setattr(
            "builtins.open", Mock(side_effect=AssertionError("Manifest read"))
        )
        await reolink_nvr._async_register_frontend(hass)

    metadata.assert_awaited_once_with(hass, DOMAIN)
    assert len(checked_files) == 3
    paths = hass.http.async_register_static_paths.call_args.args[0]
    assert len(paths) == 3
    suffix = f"?v={version}" if version else ""
    assert [call.args[1] for call in add_js.call_args_list] == [
        f"{item.url_path}{suffix}" for item in paths
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("card_files", [[], ["reolink-camera-card.js"]])
async def test_frontend_registers_only_existing_assets(
    setup_context, monkeypatch, card_files
):
    """Missing cards are neither served nor injected into the frontend."""
    from homeassistant.components import frontend

    hass, _, _ = setup_context
    hass.http = SimpleNamespace(async_register_static_paths=AsyncMock())
    add_js = Mock()
    monkeypatch.setattr(frontend, "add_extra_js_url", add_js)
    monkeypatch.setattr(
        reolink_nvr, "_get_frontend_files", Mock(return_value=card_files)
    )
    monkeypatch.setattr(
        reolink_nvr,
        "async_get_integration",
        AsyncMock(return_value=SimpleNamespace(version="1.2.1")),
    )
    await reolink_nvr._async_register_frontend(hass)
    assert add_js.call_count == len(card_files)
    if card_files:
        paths = hass.http.async_register_static_paths.call_args.args[0]
        assert [Path(item.path).name for item in paths] == card_files
    else:
        hass.http.async_register_static_paths.assert_not_awaited()


def test_no_deprecated_via_device_arguments():
    """Guard the entire integration, including shared DeviceInfo construction."""
    import ast

    integration_dir = Path(reolink_nvr.__file__).parent
    for source_file in integration_dir.rglob("*.py"):
        tree = ast.parse(source_file.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                assert all(keyword.arg != "via_device" for keyword in node.keywords), (
                    source_file
                )
