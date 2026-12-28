"""Exercise the first data-bearing refresh, including HA's registry-aware restore API."""

import asyncio
import json
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from bluetooth_data_tools import monotonic_time_coarse
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BaseHaRemoteScanner
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import area_registry, device_registry, entity_registry, floor_registry
from homeassistant.helpers.json import json_dumps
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


ROOT = Path(__file__).resolve().parents[1]
STAGE = (ROOT / "stage.txt").read_text() if (ROOT / "upgrade.py").exists() and (ROOT / "stage.txt").exists() else None
REGISTRIES = (device_registry, entity_registry, area_registry, floor_registry)
GLOBAL_COUNTS = ("sensor.bermuda_global_active_proxy_count", "sensor.bermuda_global_total_device_count")
WAVES = {
    "waves": (8, 19, 31, 19, 25, 31),
    "combined": (8, 19, 31, 19, 25, 31),
    "single": (30, 31),
    "batch": (8, 31),
    "metadata": (8, 31),
}


@pytest.fixture
def load_registries(monkeypatch):
    """The HA fixture normally forces empty stores. Feed its real loaders the last process's data."""
    if STAGE and (ROOT / "registries.json").exists():
        saved = json.loads((ROOT / "registries.json").read_text())
        for cls in (
            device_registry.DeviceRegistry,
            entity_registry.EntityRegistry,
            area_registry.AreaRegistry,
            floor_registry.FloorRegistry,
        ):

            async def load(registry, original=cls._async_load, data=saved[cls.__name__]):
                with patch.object(registry._store, "async_load", AsyncMock(return_value=data)):
                    await original(registry)

            monkeypatch.setattr(cls, "_async_load", load)
    return True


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


async def reconnect_waves(hass, c, scanners, connect, disconnect, sources, counts):
    """Wait for HA polls between roster changes, without manually refreshing Bermuda."""
    for count in counts:
        previous = c.stamp_last_update
        while len(scanners) > count:
            disconnect()
        while len(scanners) < count:
            connect()
        send(scanners, 0, monotonic_time_coarse() - 0.05)
        async with asyncio.timeout(8):
            while c.last_update_success and c.stamp_last_update == previous:
                await asyncio.sleep(0.05)
        await hass.async_block_till_done()
        assert all(hass.states.get(name).state.isdigit() for name in GLOBAL_COUNTS)
        assert c.last_update_success, (count, c.last_exception)
        assert c.scanner_list == set(sources[:count])
        assert c.count_active_scanners() == count
        trackers = hass.states.async_all("device_tracker")
        assert len(trackers) == 5 and all(t.state == "home" for t in trackers)


async def stress_reconnects(hass, c, scanners, connect, disconnect, sources, plan):
    """Exercise scheduled polls, including those occurring during a staggered join."""
    failures = []
    demoted = set()
    fresh_counts = []

    def observe():
        if not c.last_update_success:
            failures.append(repr(c.last_exception))

    remove = c.async_add_listener(observe)
    try:
        for n, step in enumerate([{}, *plan["steps"]]):
            context = (plan["seed"], n, step)
            print("Stress wave", context, flush=True)
            await asyncio.sleep(step.get("delay_ms", 0) / 1000)
            for i in step.get("drop", []):
                disconnect(i)
            for i in step.get("join", []):
                await asyncio.sleep(step["gap_ms"] / 1000)
                connect(i, replace=i in step["replace"])
            scanners.sort(key=lambda radio: radio.source)
            expected = {r.source.lower() for r in scanners}
            stamp = monotonic_time_coarse() - 0.02
            previous = c.stamp_last_update
            send(scanners, 0, stamp)
            async with asyncio.timeout(8):
                while not failures and c.stamp_last_update == previous:
                    await asyncio.sleep(0.03)
            await hass.async_block_till_done()
            assert not failures, (context, failures)
            joining = {sources[i] for i in step.get("join", [])}
            if STAGE == "historical-intact":
                # Released versions retain the demoted binding until HA
                # replaces the scanner object, even across multiple cycles.
                demoted.update(sources[i] for i in step.get("drop", []))
                demoted.difference_update(sources[i] for i in step.get("replace", []))
            roster = expected - demoted
            assert c.scanner_list == roster and c.count_active_scanners() == len(roster), context
            trackers = hass.states.async_all("device_tracker")
            assert len(trackers) == 5 and all(t.state == "home" for t in trackers), context
            assert all(hass.states.get(name).state.isdigit() for name in GLOBAL_COUNTS), context
            rows = snapshot_observations(async_get_advert_snapshot(hass))
            fresh = {
                (r["scanner_id"], r["device_id"])
                for r in rows
                if r["filtered_distance"] and r["filtered_distance"] > 0 and abs(r["stamp"] - stamp) < 0.01
            }
            pairs = {(source, tag) for source in expected for tag in (*TAGS, ALIAS)}
            if STAGE == "historical-intact":
                # A scheduled poll during a join can refresh the cached clock
                # mode before the first packet. Always require steady receivers.
                assert fresh <= pairs, context
                assert all(source in demoted | joining for source, _ in pairs - fresh), context
                fresh_counts.append(len(fresh))
            else:
                assert fresh == pairs, context
        assert expected == set(sources)
        if STAGE == "historical-intact":
            (ROOT / "transition.txt").write_text(json.dumps(fresh_counts))
    finally:
        remove()


async def check_historical_failure(hass, entry, ready, caplog):
    """Only accept the known HA restore API error, before the first disconnect."""
    if entry.state == ConfigEntryState.SETUP_RETRY:
        transition = "setup retry"
    else:
        assert entry.state == ConfigEntryState.LOADED
        await asyncio.wait_for(ready.wait(), timeout=10)
        coordinator = entry.runtime_data.coordinator
        async with asyncio.timeout(8):
            while coordinator.last_update_success:
                await asyncio.sleep(0.03)
        assert isinstance(coordinator.last_exception, AttributeError)
        transition = "loaded, failed poll"
    assert "in _range_entity_sources" in caplog.text
    assert "AttributeError: 'RestoreStateData' object has no attribute 'last_states'" in caplog.text
    (ROOT / "transition.txt").write_text(transition)
    if entry.state == ConfigEntryState.LOADED:
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_tracking_startup(hass, monkeypatch, hass_storage, caplog):
    root = ROOT
    stage = STAGE
    fixed = stage in ("initial", "historical", "return", "fixed", "fixed-rollback")
    waves = WAVES.get(stage)
    plan = (
        json.loads((root / "stress.json").read_text())
        if stage in ("stress", "historical-stress", "historical-intact")
        else None
    )
    fixed = fixed or bool(waves) or bool(plan) or stage == "partial"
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
        if stage in ("baseline", "initial"):
            config.write_text(json.dumps(options))
        assert json.loads(config.read_text()) == options
        options = json.loads(config.read_text())
    entry = MockConfigEntry(domain=DOMAIN, options=options, title="Bermuda", entry_id="tracking")
    entry.add_to_hass(hass)
    proxy = MockConfigEntry(domain="bluetooth", entry_id="proxies")
    proxy.add_to_hass(hass)
    registry = device_registry.async_get(hass)
    scanners = []
    registry_ids = {}
    path = root / "scanner_ids.json"
    saved_ids = json.loads(path.read_text()) if fixed and stage != "initial" else {}
    with ExitStack() as stack:
        for i, source in enumerate(sources):
            if fixed and stage != "initial":
                device = registry.async_get(saved_ids[source])
                assert ("bluetooth", source.upper()) in device.connections
                assert device is not None and device.area_id == f"room_{i}"
            else:
                floor = floor_registry.async_get(hass).async_create(f"Level {i}")
                area = area_registry.async_get(hass).async_create(f"Room {i}", floor_id=floor.floor_id)
                device = registry.async_get_or_create(
                    config_entry_id=proxy.entry_id, connections={("bluetooth", source.upper())}, name=f"Proxy {i}"
                )
                registry.async_update_device(device.id, area_id=area.id)
            registry_ids[source] = device.id

        radios = {}
        unregister = {}

        def connect(i=None, *, replace=False):
            if i is None:
                i = len(scanners)
            assert i not in unregister
            if i not in radios or replace:
                address = sources[i].upper()
                radios[i] = BaseHaRemoteScanner(address, address)
                stack.callback(radios[i].async_setup())
            scanner = radios[i]
            release = stack.enter_context(ExitStack())
            release.callback(bluetooth.async_register_scanner(hass, scanner))
            unregister[i] = release
            scanners.append(scanner)

        def disconnect(i=None):
            if i is None:
                i = len(scanners) - 1
            unregister.pop(i).close()
            scanners.remove(radios[i])

        for i in plan["order"] if plan else range(waves[0] if waves else count):
            connect(i)
        scanners.sort(key=lambda radio: radio.source)
        # Restrict the real HA manager to the fixture radios, excluding the default test adapter.
        manager = bluetooth.api._get_manager(hass)

        def current():
            return [scanner for scanner in manager.async_current_scanners() if scanner in radios.values()]

        monkeypatch.setattr(
            "custom_components.bermuda.coordinator._get_manager",
            lambda hass: SimpleNamespace(async_current_scanners=current),
        )
        if fixed:
            if stage == "initial":
                path.write_text(json.dumps(registry_ids))
            assert registry_ids == json.loads(path.read_text())
        stamp = monotonic_time_coarse() - (0.5 if fixed else 2)
        if not fixed or not (root / "late").exists():
            send(scanners, 0, stamp)
        assert await async_setup_component(hass, DOMAIN, {})
        await hass.async_block_till_done()
        if stage == "historical-stress":
            await check_historical_failure(hass, entry, ready, caplog)
            return
        assert entry.state == ConfigEntryState.LOADED
        for near in range(2):
            if near:
                ready.clear()
                send(scanners, near, monotonic_time_coarse() - 0.3 if fixed else stamp + 1)
                assert await hass.config_entries.async_reload(entry.entry_id)
            c = entry.runtime_data.coordinator
            if stage:
                await hass.async_block_till_done()
                await asyncio.wait_for(ready.wait(), timeout=10)
                assert c.member_uuids and c.company_uuids
                if fixed:
                    if not near and plan:
                        await stress_reconnects(hass, c, scanners, connect, disconnect, sources, plan)
                        if stage == "historical-intact":
                            assert await hass.config_entries.async_unload(entry.entry_id)
                            return
                    if not near and waves:
                        with monkeypatch.context() as visibility:
                            if stage == "metadata":
                                # Keep the device ID and connection unchanged. Only delay
                                # discovery by connection until the radio is already active.
                                lookup = registry.async_get_devices
                                delayed_id = registry_ids[sources[-1]]

                                def visible_devices(*args, **kwargs):
                                    return [d for d in lookup(*args, **kwargs) if d.id != delayed_id]

                                visibility.setattr(registry, "async_get_devices", visible_devices)
                            await reconnect_waves(hass, c, scanners, connect, disconnect, sources, waves)
                        if stage == "metadata":
                            assert c.devices[sources[-1]].entry_id is None
                            assert sources[-1] not in c.toolkit._identities
                            hass.bus.async_fire(
                                "device_registry_updated", {"action": "create", "device_id": delayed_id}
                            )
                            await hass.async_block_till_done()
                            await reconnect_waves(hass, c, scanners, connect, disconnect, sources, (31, 31))
                    if not near and (root / "late").exists():
                        send(scanners, near, monotonic_time_coarse() - 0.25)
                    # Allow the HA scheduler and Bluetooth callbacks to drive startup.
                    # A forced refresh here could hide an entry stuck after setup.
                    async with asyncio.timeout(8):
                        while c.last_update_success and (
                            not c.stamp_last_update
                            or len(hass.states.async_all("device_tracker")) != 5
                            or not all(t.state == "home" for t in hass.states.async_all("device_tracker"))
                            or len(snapshot_observations(async_get_advert_snapshot(hass))) != 5 * count
                        ):
                            await asyncio.sleep(0.05)
                    assert c.last_update_success and c.stamp_last_update
                    await hass.async_block_till_done()
                    assert c.toolkit._identities == {
                        source: {"unique_id": source, "entity_id_address": source} for source in sources
                    }
                    for source in sources:
                        assert c.devices[source].entry_id == registry_ids[source]
                        assert c.devices[source].unique_id == source
                    counts = GLOBAL_COUNTS
                    assert all(hass.states.get(name).state.isdigit() for name in counts)
                    # Global entities cache the initial value for one minute. Advance
                    # only their reporting clock; do not age the Bluetooth packets.
                    with patch(
                        "custom_components.bermuda.entity.monotonic_time_coarse",
                        return_value=monotonic_time_coarse() + 61,
                    ):
                        c.async_update_listeners()
                    assert int(hass.states.get(counts[0]).state) == count
                    assert int(hass.states.get(counts[1]).state) == len(c.devices)
                else:
                    await c.async_refresh()
            assert c.last_update_success and c.count_active_scanners() == count
            for delta in (0.1, 0.2):
                packet_stamp = monotonic_time_coarse() - 0.25 + delta if fixed else stamp + near + delta
                send(scanners, near, packet_stamp)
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
            if fixed:
                tracker_ids = {t.entity_id: c.er.async_get(t.entity_id).id for t in trackers}
                tracker_path = root / "tracker_ids.json"
                if stage == "initial" and not near:
                    tracker_path.write_text(json.dumps(tracker_ids))
                assert tracker_ids == json.loads(tracker_path.read_text())
            snapshot = async_get_advert_snapshot(hass)
            assert len(snapshot["scanners"]) == count
            rows = snapshot_observations(snapshot)
            assert len(rows) == 5 * count
            assert all(row["filtered_distance"] > 0 and abs(row["stamp"] - packet_stamp) < 0.01 for row in rows)
        if fixed:
            data = {}
            for module in REGISTRIES:
                reg = module.async_get(hass)
                data[type(reg).__name__] = reg._data_to_save()
            (root / "registries.json").write_text(json_dumps(data))
        with monkeypatch.context() as clock:
            clock.setattr(bermuda_device, "monotonic_time_coarse", lambda: packet_stamp + 60)
            await c.async_refresh()
            assert all(c.devices[tag].zone == "not_home" for tag in TAGS)
        assert await hass.config_entries.async_unload(entry.entry_id)
        if stage:
            assert entry.options == json.loads(config.read_text())
            if waves or plan or stage in ("upgrade", "restart", "fixed", "partial"):
                assert "Bermuda toolkit cleanup failed" not in caplog.text
        else:
            assert set(hass_storage[c.toolkit.store.key]["data"]["identities"]) == set(sources)
