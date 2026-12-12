"""Regression tests for iBeacons changing UUID without changing transmitter MAC."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from custom_components.bermuda.bermuda_advert import BermudaAdvert
from custom_components.bermuda.bermuda_device import BermudaDevice

STILL = "11111111111111111111111111111111"
MOVING = "22222222222222222222222222222222"


def _packet(uuid: str | None) -> SimpleNamespace:
    """Create an iBeacon or a non-iBeacon Apple advertisement."""
    payload = b"\x10" if uuid is None else b"\x02\x15" + bytes.fromhex(uuid) + b"\x00\x01\x00\x02\xc5"
    return SimpleNamespace(
        rssi=-65,
        tx_power=None,
        local_name=None,
        manufacturer_data={0x004C: payload},
        service_data={},
        service_uuids=[],
    )


def _device(hass):
    coordinator = MagicMock()
    coordinator.hass = hass
    coordinator.options = {}
    coordinator.metadevices.__contains__.return_value = True
    coordinator.get_manufacturer_from_id.return_value = (None, False)
    return BermudaDevice(address="02:00:00:00:00:01", coordinator=coordinator), coordinator


class _Scanner:
    """Feed timestamped packets through a real per-scanner advert."""

    def __init__(self, address):
        self.address = address
        self.name = address
        self.area_id = self.area_name = None
        self.is_remote_scanner = True
        self.last_seen = self.stamp = 0
        self.advert = None

    def async_as_scanner_get_stamp(self, _address):
        return self.stamp

    def send(self, device, uuid, stamp):
        self.stamp = stamp
        packet = _packet(uuid)
        if self.advert is None:
            self.advert = BermudaAdvert(device, packet, {}, self)
        else:
            self.advert.update_advertisement(packet, self)


def test_switch_and_return_to_uuid_already_in_history(hass):
    device, coordinator = _device(hass)
    scanner = _Scanner("02:00:00:00:00:02")
    applied = []
    coordinator.register_ibeacon_source.side_effect = lambda source: applied.append(source.beacon_unique_id)

    scanner.send(device, STILL, 1)
    scanner.send(device, MOVING, 2)
    scanner.send(device, STILL, 3)

    assert applied == [f"{STILL}_1_2", f"{MOVING}_1_2", f"{STILL}_1_2"]
    assert device.beacon_uuid == STILL


def test_other_scanner_cannot_restore_stale_uuid_from_history(hass):
    device, coordinator = _device(hass)
    a = _Scanner("02:00:00:00:00:02")
    b = _Scanner("02:00:00:00:00:03")
    applied = []
    coordinator.register_ibeacon_source.side_effect = lambda source: applied.append(source.beacon_unique_id)

    b.send(device, STILL, 1)
    b.send(device, MOVING, 2)
    a.send(device, STILL, 3)
    b.send(device, None, 4)

    assert applied == [f"{STILL}_1_2", f"{MOVING}_1_2", f"{STILL}_1_2"]
    assert device.beacon_uuid == STILL


def test_unchanged_scanner_payload_updates_source_identity_and_timestamp(hass):
    device, _ = _device(hass)
    a = _Scanner("02:00:00:00:00:02")
    b = _Scanner("02:00:00:00:00:03")

    a.send(device, STILL, 1)
    b.send(device, MOVING, 2)
    a.send(device, STILL, 3)  # Fresh packet, unchanged on scanner A.
    assert device.beacon_uuid == STILL

    a.send(device, STILL, 5)  # Same active UUID still advances its timestamp.
    b.send(device, MOVING, 4)  # Older stamp, polled after A.
    assert device.beacon_uuid == STILL


def test_short_ibeacon_is_discovered_without_borrowing_previous_power(hass):
    device, coordinator = _device(hass)
    coordinator.get_manufacturer_from_id.return_value = ("Apple, Inc.", False)
    scanner = _Scanner("02:00:00:00:00:02")
    scanner.send(device, STILL, 1)
    assert device.beacon_power == -59
    assert device.manufacturer == "Apple, Inc."

    short = _packet(MOVING)
    short.manufacturer_data[0x004C] = short.manufacturer_data[0x004C][:-1]
    scanner.stamp = 2
    scanner.advert.update_advertisement(short, scanner)

    assert device.beacon_uuid == MOVING
    assert device.beacon_power is None
    coordinator.register_ibeacon_source.assert_called_with(device)


def test_same_uuid_rediscovers_pruned_metadevice(hass):
    device, coordinator = _device(hass)
    scanner = _Scanner("02:00:00:00:00:02")
    scanner.send(device, STILL, 1)
    scanner.send(device, STILL, 2)
    assert coordinator.register_ibeacon_source.call_count == 1

    coordinator.metadevices.__contains__.return_value = False
    scanner.send(device, STILL, 3)
    assert coordinator.register_ibeacon_source.call_count == 2
