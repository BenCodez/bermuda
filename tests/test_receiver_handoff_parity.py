"""Receiver lookup contract for the reviewed handoff."""

import pytest

from custom_components.bermuda.profiles import _parse_mac, canonical_mac, receiver_value

LOWER = "aa:bb:cc:dd:ee:ff"
UPPER = LOWER.upper()
MIXED = "Aa:Bb:Cc:Dd:Ee:Ff"


@pytest.mark.parametrize(
    ("mapping", "source", "expected"),
    [
        ({}, LOWER, "fallback"),
        ({"": 0}, "", 0),
        ({UPPER: None}, UPPER, None),
        ({LOWER: 1, UPPER: 2}, UPPER, 2),
        ({UPPER: 0}, MIXED, 0),
        ({UPPER: 1, LOWER: 2}, MIXED, "fallback"),
        ({LOWER: 2, UPPER: 1}, MIXED, "fallback"),
        ({"opaque": 1}, "OPAQUE", "fallback"),
        ({"aa:bb:cc:dd:ee:gg": 1}, "AA:BB:CC:DD:EE:GG", "fallback"),
        ({None: 2, UPPER: False}, MIXED, False),
    ],
)
def test_receiver_lookup_contract(mapping, source, expected):
    assert receiver_value(mapping, source, "fallback") == expected


def test_receiver_lookup_after_same_mapping_changes():
    values = {UPPER: 1}
    assert receiver_value(values, MIXED, 0) == 1
    values[LOWER] = 2
    assert receiver_value(values, MIXED, 0) == 0
    del values[UPPER]
    assert receiver_value(values, MIXED, 0) == 2


def test_identifier_cache_bounds_and_length_guard():
    for index in range(600):
        address = f"AA:BB:CC:DD:{index >> 8:02X}:{index & 255:02X}"
        assert canonical_mac(address) == address.lower()
    info = _parse_mac.cache_info()
    assert info.currsize == info.maxsize == 512
    assert canonical_mac("X" * 1024) is None
    assert _parse_mac.cache_info() == info
