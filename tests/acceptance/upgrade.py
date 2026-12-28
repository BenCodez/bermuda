"""Run each extracted integration in a fresh HA process with one temporary store."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]
BASELINE = "e9685c9f63d33079a9b918d56e37257d751b357d976e829a42ce8d17083aaa9d"
HISTORICAL = "d4448e3ab8e3a0573fb61c7f51713b8b59e3b9a0503669da118937b1c84f8cb9"
KEY = "bermuda.measurement_toolkit.tracking"


def run(baseline, candidate, historical=None, *, late=False, reconnect=False):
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
        if reconnect:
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
        first_count = 31 if historical or reconnect else 30
        saved = [f"02:00:00:00:{i:02x}:00" for i in range(1, first_count + 1)]
        identities = {s: {"unique_id": s, "entity_id_address": s} for s in saved}
        store.write_text(json.dumps({"key": KEY, "version": 1, "minor_version": 1, "data": {"identities": identities}}))
        component = root / "custom_components" / "bermuda"
        for stage, archive in stages:
            if component.exists():
                shutil.rmtree(component)
            with ZipFile(archive) as package:
                assert package.testzip() is None
                package.extractall(component)
            if first_count == 31:
                assert json.loads(store.read_text())["data"]["identities"] == identities
            # Leave the HA registries untouched. Only edit the temporary toolkit
            # payload, preserving the envelope and all other saved data.
            if stage in ("partial", "combined", "single", "batch", "metadata"):
                payload = json.loads(store.read_text())
                records = payload["data"]["identities"]
                if stage in ("partial", "combined"):
                    del records[saved[10]]
                    del records[saved[28]]["entity_id_address"]
                else:
                    # Same missing record, arriving alone or in a group.
                    del records[saved[30]]
                store.write_text(json.dumps(payload))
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
        args = parser.parse_args()
        if args.reconnect and args.historical:
            parser.error("--reconnect only needs the baseline and candidate ZIPs")
        run(**vars(args))
