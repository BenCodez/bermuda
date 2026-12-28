"""Exercise the first data-bearing refresh, including HA's registry-aware restore API."""

import asyncio
import json
from pathlib import Path
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock

from bluetooth_data_tools import monotonic_time_coarse
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BaseHaRemoteScanner
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import area_registry, device_registry, floor_registry
from homeassistant.helpers.storage import Store
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bermuda import bermuda_device, toolkit
from custom_components.bermuda.api import async_get_advert_snapshot, snapshot_observations
from custom_components.bermuda.const import CONF_DEVICES, DOMAIN
from custom_components.bermuda.coordinator import BermudaDataUpdateCoordinator
from custom_components.bermuda.toolkit_store import DurableToolkitStore

from .const import MOCK_OPTIONS

TAGS = [f"02:00:00:00:00:0{i}" for i in range(1, 5)]
ALIAS = "11" * 16 + "_1_1"
# Capture before the component test fixtures replace the loader and disk I/O.
LOAD = BermudaDataUpdateCoordinator.async_load_manufacturer_ids
READ = Store._async_load
WRITE = Store._async_write_data


async def test_store_io_invalidation(hass, hass_storage, monkeypatch):
    store = DurableToolkitStore(hass, 1, "bermuda.io_test")
    invalidate = Mock()
    monkeypatch.setattr(store, "_io", SimpleNamespace(async_invalidate_cache=invalidate), raising=False)
    monkeypatch.delattr(store, "_manager", raising=False)
    await store.async_save({"sample": 1})
    invalidate.assert_called_once_with()
    assert hass_storage[store.key]["data"] == {"sample": 1}


def send(scanners, near, stamp):
    for i, scanner in enumerate(scanners):
        for j, tag in enumerate(TAGS):
            # One MAC and its iBeacon alias share a packet. Others have singleton readings.
            payload = {76: bytes.fromhex("0215" + "11" * 16 + "00010001c5")} if not j else {}
            scanner._async_on_advertisement(
                tag, -51 if i == near else -86, f"BCPro {j}", [], {}, payload, -59, {}, stamp
            )


async def test_tracking_startup(hass, monkeypatch, hass_storage, caplog):
    root = Path(__file__).resolve().parents[1]
    stage_file = root / "stage.txt"
    stage = stage_file.read_text() if stage_file.exists() and (root / "upgrade.py").exists() else None
    count = (30 if stage == "baseline" else 31) if stage else 2
    sources = [f"02:00:00:00:{i:02x}:00" for i in range(1, count + 1)]

    ready = asyncio.Event()

    async def loaded(coordinator):
        if stage:
            await LOAD(coordinator)
        else:
            coordinator._waitingfor_load_manufacturer_ids = False
        ready.set()

    if stage:
        hass.config.config_dir = str(root)
        monkeypatch.setattr(DurableToolkitStore, "_async_load", READ)
        monkeypatch.setattr(DurableToolkitStore, "_async_write_data", WRITE)
    monkeypatch.setattr(BermudaDataUpdateCoordinator, "async_load_manufacturer_ids", loaded)
    # Older CI cores only have last_states. Expose the newer interface to Bermuda alone.
    if not hasattr(toolkit.restore_state.async_get(hass), "async_get_stored_state"):
        restore = SimpleNamespace(async_get_stored_state=lambda entity_id: None)
        monkeypatch.setattr(toolkit, "restore_state", SimpleNamespace(async_get=lambda hass: restore))
    options = {**MOCK_OPTIONS, CONF_DEVICES: [*TAGS, ALIAS]}
    if stage:
        config = root / "options.json"
        if stage == "baseline":
            config.write_text(json.dumps(options))
        assert json.loads(config.read_text()) == options
        options = json.loads(config.read_text())
    entry = MockConfigEntry(domain=DOMAIN, options=options, title="Bermuda", entry_id="tracking")
    entry.add_to_hass(hass)
    proxy = MockConfigEntry(domain="bluetooth")
    proxy.add_to_hass(hass)
    registry = device_registry.async_get(hass)
    scanners = []
    with ExitStack() as stack:
        for i, source in enumerate(sources):
            floor = floor_registry.async_get(hass).async_create(f"Level {i}")
            area = area_registry.async_get(hass).async_create(f"Room {i}", floor_id=floor.floor_id)
            device = registry.async_get_or_create(
                config_entry_id=proxy.entry_id, connections={("bluetooth", source.upper())}, name=f"Proxy {i}"
            )
            registry.async_update_device(device.id, area_id=area.id)
            scanner = BaseHaRemoteScanner(source.upper(), source.upper())
            stack.callback(scanner.async_setup())
            stack.callback(bluetooth.async_register_scanner(hass, scanner))
            scanners.append(scanner)
        monkeypatch.setattr(
            "custom_components.bermuda.coordinator._get_manager",
            lambda hass: SimpleNamespace(async_current_scanners=lambda: scanners),
        )
        stamp = monotonic_time_coarse() - 2
        send(scanners, 0, stamp)
        assert await async_setup_component(hass, DOMAIN, {})
        await hass.async_block_till_done()
        assert entry.state == ConfigEntryState.LOADED
        for near in range(2):
            if near:
                ready.clear()
                send(scanners, near, stamp + 1)
                assert await hass.config_entries.async_reload(entry.entry_id)
            c = entry.runtime_data.coordinator
            if stage:
                await hass.async_block_till_done()
                await asyncio.wait_for(ready.wait(), timeout=10)
                assert c.member_uuids and c.company_uuids
                await c.async_refresh()
            assert c.last_update_success and c.count_active_scanners() == count
            for delta in (0.1, 0.2):
                send(scanners, near, stamp + near + delta)
                await c.async_refresh()
                await hass.async_block_till_done()
                assert c.last_update_success
            assert entry.options == options
            for key in options[CONF_DEVICES]:
                device = c.devices[key]
                assert device.zone == "home"
                assert device.area_id == f"room_{near}"
                assert device.floor_id == f"level_{near}"
                assert 0 < device.area_distance < 20
            trackers = hass.states.async_all("device_tracker")
            assert len(trackers) == 5 and all(t.state == "home" for t in trackers)
            snapshot = async_get_advert_snapshot(hass)
            assert len(snapshot["scanners"]) == count
            rows = snapshot_observations(snapshot)
            assert len(rows) == 5 * count
            assert all(row["filtered_distance"] > 0 and row["stamp"] > stamp + near for row in rows)
        with monkeypatch.context() as clock:
            clock.setattr(bermuda_device, "monotonic_time_coarse", lambda: stamp + 60)
            await c.async_refresh()
            assert all(c.devices[tag].zone == "not_home" for tag in TAGS)
        assert await hass.config_entries.async_unload(entry.entry_id)
        if stage:
            assert entry.options == json.loads(config.read_text())
            if stage in ("upgrade", "restart"):
                assert "Bermuda toolkit cleanup failed" not in caplog.text
        else:
            assert set(hass_storage[c.toolkit.store.key]["data"]["identities"]) == set(sources)
