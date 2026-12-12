"""Regression tests for receiver resolution in the Bermuda update loop."""

from custom_components.bermuda.profiles import receiver_value
from custom_components.bermuda.toolkit import _candidate_identity

_ADDRESS = "aA:bB:cc:00:01:02"


def test_receiver_lookup_reads_current_settings() -> None:
    """Updates, collisions and removal remain visible after a cached lookup."""
    values = {_ADDRESS.upper(): 1}
    assert receiver_value(values, _ADDRESS) == 1
    values[_ADDRESS.upper()] = 2
    assert receiver_value(values, _ADDRESS) == 2
    values[_ADDRESS.lower()] = 2
    assert receiver_value(values, _ADDRESS, "fallback") == "fallback"
    assert receiver_value(values, _ADDRESS.lower()) == 2
    del values[_ADDRESS.upper()]
    assert receiver_value(values, _ADDRESS) == 2
    values.clear()
    assert receiver_value(values, _ADDRESS) is None


def test_receiver_opaque_and_mac_identities() -> None:
    """Only complete hexadecimal MACs use case-insensitive fallback."""
    assert _candidate_identity(_ADDRESS) == _ADDRESS.lower()
    opaque = (
        "Opaque-ID",
        "AA-BB-CC-00-01-02",
        "RR:bb:cc:00:01:02",
        _ADDRESS + "\n",
        "AABBCC000102",
        "AA:BB:CC:DD:EE:\uff26F",
    )
    for key in opaque:
        assert _candidate_identity(key) == key
        assert receiver_value({key.lower(): 1}, key) is None
    assert receiver_value({1: 0, _ADDRESS.lower(): 1}, _ADDRESS) == 1
    assert receiver_value({_ADDRESS.lower(): None}, _ADDRESS, "fallback") is None
