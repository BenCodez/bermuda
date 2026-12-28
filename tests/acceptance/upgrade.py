"""Run each extracted integration in a fresh HA process with one temporary store."""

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
KEY = "bermuda.measurement_toolkit.tracking"


def run(baseline, candidate):
    assert hashlib.sha256(baseline.read_bytes()).hexdigest() == BASELINE
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        tests = root / "tests"
        tests.mkdir()
        for name in ("__init__.py", "conftest.py", "const.py", "test_tracking_startup.py"):
            shutil.copy(ROOT / "tests" / name, tests)
        shutil.copy(ROOT / "pytest.ini", root)
        shutil.copy(Path(__file__), root / "upgrade.py")
        store = root / ".storage" / KEY
        store.parent.mkdir()
        # A pre-existing installation knows 30 scanners. A new proxy joins at upgrade.
        saved = {f"02:00:00:00:{i:02x}:00": None for i in range(1, 31)}
        identities = {s: {"unique_id": s, "entity_id_address": s} for s in saved}
        store.write_text(json.dumps({"key": KEY, "version": 1, "minor_version": 1, "data": {"identities": identities}}))
        component = root / "custom_components" / "bermuda"
        for stage, archive in (
            ("baseline", baseline),
            ("upgrade", candidate),
            ("restart", candidate),
            ("rollback", baseline),
        ):
            if component.exists():
                shutil.rmtree(component)
            with ZipFile(archive) as package:
                assert package.testzip() is None
                package.extractall(component)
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
    if len(sys.argv) == 3:
        run(Path(sys.argv[1]), Path(sys.argv[2]))
    else:
        stage_test(sys.argv[1])
