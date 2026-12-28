"""Run each extracted integration in a fresh HA process with one temporary store."""

import argparse
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import random
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]
BASELINE = "e9685c9f63d33079a9b918d56e37257d751b357d976e829a42ce8d17083aaa9d"
INTERMEDIATE = "d83f1d28f137477d748018983f438236630ce8b09e6192a118cce8031a2dbc56"
HISTORICAL = "d4448e3ab8e3a0573fb61c7f51713b8b59e3b9a0503669da118937b1c84f8cb9"
KEY = "bermuda.measurement_toolkit.tracking"


def stress_plan(seed, cycles):
    """Generate the whole schedule up front so async timing cannot alter later choices."""
    rng = random.Random(seed)
    order = list(range(31))
    rng.shuffle(order)
    damaged = rng.sample(order, rng.randint(2, 30))
    split = rng.randrange(1, len(damaged))
    steps = []
    # Guarantee each receiver drops at least once, then draw arbitrary subsets.
    coverage = order.copy()
    rng.shuffle(coverage)
    for cycle in range(cycles):
        if cycle < 2:
            down = coverage[cycle::2]
        else:
            down = rng.sample(order, rng.randint(1, 30))
        steps.append({"drop": down.copy()})
        rng.shuffle(down)
        while down:
            batch = [down.pop() for _ in range(rng.randint(1, len(down)))]
            steps.append({"join": batch, "replace": rng.sample(batch, rng.randint(0, len(batch)))})
    for step in steps:
        step["delay_ms"] = rng.choice([0, 5, 30, 120, 400, 950, 1100])
        step["gap_ms"] = rng.choice([0, 1, 5, 15])
    return {"seed": seed, "order": order, "missing": damaged[:split], "incomplete": damaged[split:], "steps": steps}


def install(archive, root):
    component = root / "custom_components" / "bermuda"
    if component.exists():
        shutil.rmtree(component)
    with ZipFile(archive) as package:
        assert package.testzip() is None
        package.extractall(component)


def compare_releases(root, baseline, intermediate, historical, stage):
    """Fork the same v1.0.7 checkpoint before any target can rewrite it."""
    targets = (
        ("1.0.7", baseline, BASELINE),
        ("1.0.8", intermediate, INTERMEDIATE),
        ("1.0.9", historical, HISTORICAL),
    )

    def replay(target):
        version, archive, digest = target
        assert hashlib.sha256(archive.read_bytes()).hexdigest() == digest
        with TemporaryDirectory() as tmp:
            clone = Path(tmp) / "ha"
            shutil.copytree(root, clone, ignore=shutil.ignore_patterns("custom_components", "__pycache__"))
            install(archive, clone)
            print(f"Testing {stage} from {archive.name}", flush=True)
            subprocess.run([sys.executable, "upgrade.py", stage], cwd=clone, check=True)
            return (clone / "transition.txt").read_text()

    # Each process owns its copy of the registries and toolkit. Run the three
    # real-time schedules concurrently to keep the daily job bounded.
    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        results = list(pool.map(replay, targets))
    if stage == "historical-intact":
        traces = [json.loads(result) for result in results]
        for n, counts in enumerate(zip(*traces, strict=True)):
            if len(set(counts)) != 1:
                print(f"First differing fresh pair counts at wave {n} (v1.0.7/8/9): {counts}", flush=True)
                break
        else:
            print("Identical fresh pair counts across all release waves", flush=True)
    else:
        for (version, _, _), result in zip(targets, results, strict=True):
            print(f"v{version} {stage}: {result}", flush=True)


def run(baseline, candidate, historical=None, *, late=False, reconnect=False, seed=None, cycles=8, compare=None):
    assert hashlib.sha256(baseline.read_bytes()).hexdigest() == BASELINE
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        if late:
            (root / "late").touch()
        tests = root / "tests"
        tests.mkdir()
        for name in ("__init__.py", "conftest.py", "const.py", "test_tracking_startup.py"):
            shutil.copy(ROOT / "tests" / name, tests)
        shutil.copy(ROOT / "pytest.ini", root)
        shutil.copy(Path(__file__), root / "upgrade.py")
        store = root / ".storage" / KEY
        store.parent.mkdir()
        if seed is not None:
            plan = stress_plan(seed, cycles)
            (root / "stress.json").write_text(json.dumps(plan))
            print(
                f"Replay --seed {seed} --cycles {cycles}: {len(plan['missing'])} missing, "
                f"{len(plan['incomplete'])} incomplete, {len(plan['steps'])} waves, "
                f"{sum(len(step.get('join', [])) for step in plan['steps'])} reconnects",
                flush=True,
            )
            stages = [("initial", baseline), ("stress", candidate), ("fixed", candidate), ("fixed-rollback", baseline)]
        elif reconnect:
            stages = [
                ("initial", baseline),
                ("waves", candidate),
                ("partial", candidate),
                ("combined", candidate),
                ("single", candidate),
                ("batch", candidate),
                ("metadata", candidate),
                ("fixed", candidate),
                ("fixed-rollback", baseline),
            ]
        elif historical:
            assert hashlib.sha256(historical.read_bytes()).hexdigest() == HISTORICAL
            stages = [
                ("initial", baseline),
                ("historical", historical),
                ("return", baseline),
                ("fixed", candidate),
                ("fixed-rollback", baseline),
            ]
        else:
            stages = [("baseline", baseline), ("upgrade", candidate), ("restart", candidate), ("rollback", baseline)]
        first_count = 31 if historical or reconnect or seed is not None else 30
        saved = [f"02:00:00:00:{i:02x}:00" for i in range(1, first_count + 1)]
        identities = {s: {"unique_id": s, "entity_id_address": s} for s in saved}
        store.write_text(json.dumps({"key": KEY, "version": 1, "minor_version": 1, "data": {"identities": identities}}))
        for stage, archive in stages:
            if first_count == 31:
                assert json.loads(store.read_text())["data"]["identities"] == identities
            # Leave the HA registries untouched. Only edit the temporary toolkit
            # payload, preserving the envelope and all other saved data.
            if stage in ("partial", "combined", "single", "batch", "metadata", "stress"):
                if stage == "stress" and compare:
                    compare_releases(root, baseline, *compare, "historical-intact")
                payload = json.loads(store.read_text())
                records = payload["data"]["identities"]
                if stage == "stress":
                    for i in plan["missing"]:
                        del records[saved[i]]
                    for i in plan["incomplete"]:
                        del records[saved[i]]["unique_id" if i % 2 else "entity_id_address"]
                elif stage in ("partial", "combined"):
                    del records[saved[10]]
                    del records[saved[28]]["entity_id_address"]
                else:
                    # Same missing record, arriving alone or in a group.
                    del records[saved[30]]
                store.write_text(json.dumps(payload))
            if stage == "stress" and compare:
                compare_releases(root, baseline, *compare, "historical-stress")
            install(archive, root)
            print(f"Testing {stage} from {archive.name}", flush=True)
            subprocess.run([sys.executable, "upgrade.py", stage], cwd=root, check=True)
            after = json.loads(store.read_text())["data"]["identities"]
            assert all(after[k] == v for k, v in identities.items())
            assert len(after) == (30 if stage == "baseline" else 31)


def stage_test(stage):
    # Import core before pytest plugins so core installs its httpx alias first.
    from homeassistant.components import logger
    from importlib.metadata import version
    import pytest

    assert version("homeassistant") == "2026.12.2"
    assert version("habluetooth") == "7.2.1"

    # The pinned fixture package imports this obsolete logger test helper.
    # Never silently stub a call: the tracking tests must not depend on it.
    def unused(*args):
        raise AssertionError("Unexpected logger fixture usage")

    logger._clear_logger_overwrites = unused
    Path("stage.txt").write_text(stage)
    sys.exit(pytest.main(["-q", "tests/test_tracking_startup.py::test_tracking_startup"]))


if __name__ == "__main__":
    if len(sys.argv) == 2 and (Path.cwd() / "upgrade.py").resolve() == Path(__file__).resolve():
        stage_test(sys.argv[1])
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("baseline", type=Path)
        parser.add_argument("candidate", type=Path)
        parser.add_argument("historical", type=Path, nargs="?")
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--late", action="store_true")
        mode.add_argument("--reconnect", action="store_true")
        mode.add_argument("--seed", type=int, help="Replay a randomized 31-proxy stress sequence")
        parser.add_argument("--cycles", type=int, default=8)
        parser.add_argument("--compare", type=Path, nargs=2, metavar=("V108", "V109"))
        args = parser.parse_args()
        if args.compare and args.seed is None:
            parser.error("--compare requires --seed")
        if args.seed is not None and (args.historical or args.cycles < 2):
            parser.error("--seed requires baseline, candidate and at least two cycles")
        if args.reconnect and args.historical:
            parser.error("--reconnect only needs the baseline and candidate ZIPs")
        run(**vars(args))
