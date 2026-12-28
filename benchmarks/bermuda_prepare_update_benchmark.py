# ruff: noqa: INP001, SLF001, T201
"""
Measure the actual synchronous toolkit preparation, using synthetic HA fixtures.

Run this script with the same interpreter and arguments in both checkouts, e.g.:
    PYTHONPATH=/path/to/baseline python /path/to/candidate/benchmarks/bermuda_prepare_update_benchmark.py
    PYTHONPATH=/path/to/candidate python /path/to/candidate/benchmarks/bermuda_prepare_update_benchmark.py
Alternate run order and compare digests. Timing and traced peak allocations are
measured separately. These are fixture results, not live radio or HA latency.
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import hashlib
import json
import statistics
import tracemalloc
from time import perf_counter_ns

from bermuda_event_loop_benchmark import _address, _runtime

from custom_components.bermuda import toolkit
from custom_components.bermuda.bermuda_device import BermudaDevice
from custom_components.bermuda.const import CONF_DEVICES


def _digest(coordinator, manager) -> str:
    fields = (
        "ref_power",
        "rssi",
        "stamp",
        "new_stamp",
        "rssi_distance_raw",
        "rssi_distance",
        "hist_distance",
        "hist_distance_by_interval",
        "hist_rssi",
        "hist_stamp",
        "hist_interval",
        "hist_velocity",
    )
    observations = [
        (
            key,
            [
                (
                    pair,
                    manager._owners.get(advert),
                    getattr(advert, "_source_advert", advert).device_address,
                    getattr(advert, "_source_advert", None) is not None,
                    [getattr(advert, field) for field in fields],
                )
                for pair, advert in device.adverts.items()
            ],
        )
        for key, device in coordinator.devices.items()
    ]
    return hashlib.sha256(repr(observations).encode()).hexdigest()


async def _run(workload: str, devices: int, scanners: int, cycles: int) -> dict:
    async with _runtime(devices, scanners, 4) as (coordinator, manager, _scanners, _clock):
        if manager._background is not None:
            await manager._background
        physical = [device for device in coordinator.devices.values() if device.adverts]
        for index, device in enumerate(physical):
            device.create_sensor = workload != "mixed" or index % 4 == 0
            if workload == "custom":
                manager.settings["beacon_profiles"][device.address] = {
                    "reference_power": -60.0 - index % 5,
                    "attenuation": 2.3,
                }
            aliases = 2 if workload == "all-alias" else int(workload == "mixed" and index % 8 == 0)
            for number in range(aliases):
                key = _address(0xB4 + number, index + 1)
                alias = BermudaDevice(key, coordinator)
                alias.create_sensor = True
                alias.adverts = dict(device.adverts)
                alias.area_advert = device.area_advert
                alias.ref_power = -62.0 + number
                coordinator.devices[key] = alias
                manager.settings["beacon_profiles"][alias.address] = {
                    "reference_power": -62.0 + number,
                    "attenuation": 2.0 + number / 10,
                }
        coordinator.options[CONF_DEVICES] = [
            device.address for device in coordinator.devices.values() if device.create_sensor
        ]

        def batch() -> None:
            with manager.advert_model_batch():
                manager.prepare_update()

        for _ in range(3):
            batch()
        gc.collect()
        durations = []
        for _ in range(cycles):
            start = perf_counter_ns()
            batch()
            durations.append((perf_counter_ns() - start) / 1e6)
        peaks = []
        for _ in range(3):
            gc.collect()
            tracemalloc.start()
            try:
                batch()
                peaks.append(tracemalloc.get_traced_memory()[1])
            finally:
                tracemalloc.stop()
        return {
            "mean_ms": statistics.mean(durations),
            "p95_ms": sorted(durations)[int(0.95 * (len(durations) - 1))],
            "peak_bytes": int(statistics.median(peaks)),
            "digest": _digest(coordinator, manager),
            "physical_devices": len(physical),
            "advert_references": sum(len(device.adverts) for device in coordinator.devices.values()),
        }


async def _main(args: argparse.Namespace) -> None:
    results = {
        scenario: await _run(scenario, args.devices, args.scanners, args.cycles)
        for scenario in ("mixed", "all-alias", "custom")
    }
    print(json.dumps({"source": toolkit.__file__, "results": results}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--devices", type=int, default=48)
    parser.add_argument("--scanners", type=int, default=6)
    parser.add_argument("--cycles", type=int, default=60)
    args = parser.parse_args()
    if min(args.devices, args.scanners, args.cycles) <= 0:
        parser.error("device, scanner and cycle counts must be positive")
    asyncio.run(_main(args))
