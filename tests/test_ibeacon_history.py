"""Regression tests for iBeacons changing UUID without changing transmitter MAC."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from custom_components.bermuda.bermuda_device import BermudaDevice

STILL = "11111111111111111111111111111111"
MOVING = "22222222222222222222222222222222"
OTHER = "33333333333333333333333333333333"


def _advert(*uuids: str) -> SimpleNamespace:
    """Mimic the newest-first manufacturer data retained by BermudaAdvert."""
    history = [{0x004C: b"\x02\x15" + bytes.fromhex(uuid) + b"\x00\x01\x00\x02\xc5"} for uuid in uuids]
    return SimpleNamespace(service_uuids=[], manufacturer_data=history)


def _device(hass):
    coordinator = MagicMock()
    coordinator.hass = hass
    coordinator.options = {}
    coordinator.get_manufacturer_from_id.return_value = (None, False)
    return BermudaDevice(address="02:00:00:00:00:01", coordinator=coordinator), coordinator


def test_latest_ibeacon_uuid_wins(hass):
    """Apply a movement UUID last while still processing the older payload."""
    device, coordinator = _device(hass)
    applied = []
    coordinator.register_ibeacon_source.side_effect = lambda source: applied.append(source.beacon_unique_id)

    device.process_manufacturer_data(_advert(MOVING, STILL))

    assert applied == [f"{STILL}_1_2", f"{MOVING}_1_2"]
    assert device.beacon_uuid == MOVING
    assert device.beacon_unique_id == f"{MOVING}_1_2"


def test_ibeacon_can_return_to_uuid_already_in_history(hass):
    """A returning UUID wins even when the same UUID appears earlier too."""
    device, coordinator = _device(hass)
    applied = []
    coordinator.register_ibeacon_source.side_effect = lambda source: applied.append(source.beacon_unique_id)

    device.process_manufacturer_data(_advert(STILL, MOVING, STILL, OTHER))

    assert applied == [f"{OTHER}_1_2", f"{STILL}_1_2", f"{MOVING}_1_2", f"{STILL}_1_2"]
    assert device.beacon_uuid == STILL
    assert device.beacon_unique_id == f"{STILL}_1_2"
