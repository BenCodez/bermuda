"""
Bermuda's internal representation of a bluetooth device.

Each discovered bluetooth device (ie, every found transmitter) will
have one of these entries created for it. These are not HA 'devices' but
our own internal thing. They directly correspond to the entries you will
see when calling the dump_devices service call.

Even devices which are not configured/tracked will get entries created
for them, so we can use them to contribute towards measurements.
"""

from __future__ import annotations

import binascii
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

from bluetooth_data_tools import monotonic_time_coarse
from homeassistant.components.bluetooth import (
    BaseHaRemoteScanner,
    BaseHaScanner,
    BluetoothChange,
    BluetoothServiceInfoBleak,
)
from homeassistant.components.private_ble_device import coordinator as pble_coordinator
from homeassistant.const import STATE_HOME, STATE_NOT_HOME
from homeassistant.core import callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import floor_registry as fr
from homeassistant.util import slugify

from .bermuda_advert import BermudaAdvert
from .const import (
    _LOGGER,
    _LOGGER_SPAM_LESS,
    ADDR_TYPE_IBEACON,
    ADDR_TYPE_PRIVATE_BLE_DEVICE,
    BDADDR_TYPE_NOT_MAC48,
    BDADDR_TYPE_OTHER,
    BDADDR_TYPE_RANDOM_RESOLVABLE,
    BDADDR_TYPE_RANDOM_STATIC,
    BDADDR_TYPE_RANDOM_UNRESOLVABLE,
    BDADDR_TYPE_UNKNOWN,
    CONF_DEVICES,
    CONF_DEVTRACK_TIMEOUT,
    DEFAULT_DEVTRACK_TIMEOUT,
    DOMAIN,
    ICON_DEFAULT_AREA,
    ICON_DEFAULT_FLOOR,
    METADEVICE_IBEACON_DEVICE,
    METADEVICE_PRIVATE_BLE_DEVICE,
    METADEVICE_TYPE_IBEACON_SOURCE,
)
from .profiles import receiver_value
from .util import mac_math_offset_carry, mac_norm

# Integrations that provide Bluetooth scanners. When two registry entries
# carry the same MAC - an ESPHome proxy and the router integration that also
# tracks it as a network client - the scanner's own entry is the one from
# one of these.
SCANNER_DOMAINS: Final = frozenset({"bluetooth", "esphome", "shelly", "ruuvi_gateway"})

if TYPE_CHECKING:
    from bleak.backends.scanner import AdvertisementData

    from .coordinator import BermudaDataUpdateCoordinator


class BermudaDevice:
    """
    This class is to represent a single bluetooth "device" tracked by Bermuda.

    "device" in this context means a bluetooth receiver like an ESPHome
    running bluetooth_proxy or a bluetooth transmitter such as a beacon,
    a thermometer, watch or phone etc.

    We're not storing this as an Entity because we don't want all devices to
    become entities in homeassistant, since there might be a _lot_ of them.
    """

    def __hash__(self) -> int:
        """A BermudaDevice can be uniquely identified by the address used."""
        return hash(self.address)

    def __init__(self, address: str, coordinator: BermudaDataUpdateCoordinator) -> None:
        """Initial (empty) data."""
        _address = mac_norm(address)
        self.name: str = f"{DOMAIN}_{slugify(_address)}"  # "preferred" name built by Bermuda.
        self.name_bt_serviceinfo: str | None = None  # From serviceinfo.device.name
        self.name_bt_local_name: str | None = None  # From service_info.advertisement.local_name
        self.name_devreg: str | None = None  # From device registry, for other integrations like scanners, pble devices
        self.name_by_user: str | None = None  # Any user-defined (in the HA UI) name discovered for a device.
        self.address: Final[str] = _address
        self.address_ble_mac: str = _address
        self.address_wifi_mac: str | None = None
        # We use a weakref to avoid any possible GC issues (only likely if we add a __del__ method, but *shrug*)
        self._coordinator: BermudaDataUpdateCoordinator = coordinator
        self.ref_power: float = 0  # If non-zero, use in place of global ref_power.
        self.ref_power_changed: float = 0  # Stamp for last change to ref_power, for cache zapping.
        self.model_revision: int = 0  # Each entity consumes a radio change once, even after delayed reads.
        self.model_selection_pending: bool = False  # Closest output must reflect the new model before consumption.
        self.options = self._coordinator.options
        self.unique_id: str | None = _address  # mac address formatted.
        self.address_type = BDADDR_TYPE_UNKNOWN

        self.ar = ar.async_get(self._coordinator.hass)
        self.fr = fr.async_get(self._coordinator.hass)

        self.area: ar.AreaEntry | None = None
        self.area_id: str | None = None
        self.area_name: str | None = None
        self.area_icon: str = ICON_DEFAULT_AREA
        self.area_last_seen: str | None = None
        self.area_last_seen_id: str | None = None
        self.area_last_seen_icon: str = ICON_DEFAULT_AREA

        self.area_distance: float | None = None  # how far this dev is from that area
        self.area_rssi: float | None = None  # rssi from closest scanner
        self.area_advert: BermudaAdvert | None = None  # currently closest BermudaScanner

        self.floor: fr.FloorEntry | None = None
        self.floor_id: str | None = None
        self.floor_name: str | None = None
        self.floor_icon: str = ICON_DEFAULT_FLOOR
        self.floor_level: str | None = None

        self.zone: str = STATE_NOT_HOME  # STATE_HOME or STATE_NOT_HOME
        self.manufacturer: str | None = None
        self._hascanner: BaseHaRemoteScanner | BaseHaScanner | None = None  # HA's scanner
        self._is_scanner: bool = False
        self._is_remote_scanner: bool | None = None
        self.scanner_binding: dict[str, Any] | None = None
        self.entity_id_address: str | None = None
        self._scanner_identity_resolved = False
        self.stamps: dict[str, float] = {}
        self.metadevice_type: set = set()
        self.metadevice_sources: list[str] = []  # list of MAC addresses that have/should match this beacon
        self.beacon_unique_id: str | None = None  # combined uuid_major_minor for *really* unique id
        self.beacon_uuid: str | None = None
        self.beacon_major: str | None = None
        self.beacon_minor: str | None = None
        self.beacon_power: float | None = None

        self.entry_id: str | None = None  # used for scanner devices
        self.create_sensor: bool = False  # Create/update a sensor for this device
        self.create_sensor_done: bool = False  # Sensor should now exist
        self.create_tracker_done: bool = False  # device_tracker should now exist
        self.create_number_done: bool = False
        self.create_button_done: bool = False
        self.create_all_done: bool = False  # All platform entities are done and ready.
        self.last_seen: float = 0  # stamp from most recent scanner spotting. monotonic_time_coarse
        self.diag_area_switch: str | None = None  # saves output of AreaTests
        self.adverts: dict[
            tuple[str, str], BermudaAdvert
        ] = {}  # str will be a scanner address OR a deviceaddress__scanneraddress
        self._async_process_address_type()

    def _async_process_address_type(self):
        """
        Identify the address type (MAC, IRK, iBeacon etc) and perform any setup.

        This will set the self.address_type and metadevice-related properties,
        as well as register for PBLE updates for IRK resolution.
        Note that we don't have an advertisement yet, so we can only do the things
        that we can infer from the address alone.
        """
        # BLE MAC addresses (https://www.bluetooth.com/specifications/core54-html/) can
        # be differentiated by the top two MSBs of the 48bit MAC address. At our end at
        # least, this means the first character of the MAC address in aa:bb:cc:dd:ee:ff
        # I have no idea what the distinction between public and random is by bitwise ident,
        # because the random addresstypes cover the entire address-space.
        #
        # - ?? Public
        # - 0b00 (0x00 - 0x3F) Random Private Non-resolvable
        # - 0b01 (0x40 - 0x7F) Random Private Resolvable (ie, IRK devices)
        # - 0x10 (0x80 - 0xBF) ~* Reserved *~ (Is this where ALL Publics live?)
        # - 0x11 (0xC0 - 0xFF) Random Static (may change on power cycle only)
        #
        # What we are really interested in tracking is IRK devices, since they rotate
        # so rapidly (typically )
        #
        # A given device entry (ie, address) won't change, so we only update
        # it once, and also only if it looks like a MAC address
        #
        if self.address_type is BDADDR_TYPE_UNKNOWN:
            if self.address.count(":") != 5:
                # Doesn't look like an actual MAC address - should be some sort of metadevice.

                if re.match("^[A-Fa-f0-9]{32}_[A-Fa-f0-9]*_[A-Fa-f0-9]*$", self.address):
                    # It's an iBeacon uuid_major_minor
                    self.address_type = ADDR_TYPE_IBEACON
                    self.metadevice_type.add(METADEVICE_IBEACON_DEVICE)
                    self.beacon_unique_id = self.address
                elif re.match("^[A-Fa-f0-9]{32}$", self.address):
                    # 32-char hex-string is an IRK
                    self.metadevice_type.add(METADEVICE_PRIVATE_BLE_DEVICE)
                    self.address_type = ADDR_TYPE_PRIVATE_BLE_DEVICE
                    self.beacon_unique_id = self.address
                    # If we've been given a private BLE address, then the integration must be up.
                    # register to get callbacks for address changes.
                    _irk_bytes = binascii.unhexlify(self.address)
                    _pble_coord = pble_coordinator.async_get_coordinator(self._coordinator.hass)
                    self._coordinator.config_entry.async_on_unload(
                        _pble_coord.async_track_service_info(self.async_handle_pble_callback, _irk_bytes)
                    )
                    _LOGGER.debug("Private BLE callback registered for IRK %s...", self.address[:4])
                    #
                    # Also register a callback with our own, which can fake the PBLE callbacks.
                    self._coordinator.config_entry.async_on_unload(
                        self._coordinator.irk_manager.register_irk_callback(self.async_handle_pble_callback, _irk_bytes)
                    )
                    self._coordinator.irk_manager.add_irk(_irk_bytes)
                    # Core calls back only on a subsequent changed advert. A
                    # device already heard before reload should be placed from
                    # the current sighting immediately.
                    if current := pble_coordinator.async_last_service_info(self._coordinator.hass, _irk_bytes):
                        self.async_handle_pble_callback(current, BluetoothChange.ADVERTISEMENT)
                else:
                    # We have no idea, currently.
                    # Mark it as such so we don't spend time testing it again.
                    self.address_type = BDADDR_TYPE_NOT_MAC48
            elif len(self.address) == 17:
                top_bits = int(self.address[0:1], 16) >> 2
                # The two MSBs of the first octet dictate the random type. These
                # are EQUALITY tests: this used to use `&`, under which
                # `top_bits & 0b00` is never true (non-resolvable addresses stayed
                # UNKNOWN), `top_bits & 0b01` matched 0b11 as well (every random
                # STATIC address was labelled resolvable and fed to the IRK
                # resolver, which can never resolve it), and the 0b11 branch was
                # unreachable, so BDADDR_TYPE_RANDOM_STATIC was never assigned.
                if top_bits == 0b00:  # First char will be in [0 1 2 3]
                    self.address_type = BDADDR_TYPE_RANDOM_UNRESOLVABLE
                elif top_bits == 0b01:  # Addresses where the first char will be 4,5,6 or 7
                    _LOGGER.debug("Identified Resolvable Private (potential IRK source) Address on %s", self.address)
                    self.address_type = BDADDR_TYPE_RANDOM_RESOLVABLE
                    self._coordinator.irk_manager.check_mac(self.address)
                elif top_bits == 0b10:
                    self.address_type = "reserved"
                    _LOGGER.debug("Hey, got one of those reserved MACs, %s", self.address)
                else:  # 0b11, first char in [c d e f]
                    self.address_type = BDADDR_TYPE_RANDOM_STATIC

            else:
                # This is a normal MAC address.
                self.address_type = BDADDR_TYPE_OTHER
                name, generic = self._coordinator.get_manufacturer_from_id(self.address[:8])
                if name and (self.manufacturer is None or not generic):
                    self.manufacturer = name

    @property
    def is_scanner(self):
        return self._is_scanner

    @property
    def is_remote_scanner(self):
        return self._is_remote_scanner

    def async_as_scanner_nolonger(self):
        """Call when this device is unregistered as a BaseHaScanner."""
        self._is_scanner = False
        self._is_remote_scanner = False
        self._coordinator.scanner_list_del(self)

    def async_as_scanner_init(self, ha_scanner: BaseHaScanner, *, force: bool = False):
        """
        Configure this device as a scanner device.

        Use to set up a device as a scanner. With force, a scanner that is
        already set up re-reads its device registry entries (area, name).
        """
        if self._hascanner is ha_scanner:
            # Actual object has not changed, but what the user has set on its
            # device registry entries may have.
            if force:
                was_unresolved = self.address_wifi_mac is None
                self.async_as_scanner_resolve_device_entries()
                if self._is_remote_scanner and was_unresolved and self.address_wifi_mac is not None:
                    # The sensor platform skipped this receiver while its
                    # registry address was missing. Announce its eligibility
                    # only after the refresh has resolved its metadata.
                    self._coordinator.scanner_list_add(self)
            return

        # If we don't already have a self._hascanner, then this must be our
        # first initialisation. Otherwise we're just updating with a (potentially) new
        # hascanner.
        _first_init = self._hascanner is None

        self._hascanner = ha_scanner
        self._is_scanner = True
        # Only Remote ha scanners provide explicit timestamps...
        if isinstance(self._hascanner, BaseHaRemoteScanner):
            self._is_remote_scanner = True
        else:
            self._is_remote_scanner = False

        # Find the relevant device entries in HA for this scanner and apply the names, addresses etc
        # This must happen before scanner_list_add(), which tells the sensor platform the roster
        # changed. The platform skips scanners whose wifi mac hasn't resolved yet, and a scanner
        # that arrives after startup gets no other signal, so it would otherwise go without its
        # per-scanner entities until the integration is reloaded.
        self.async_as_scanner_resolve_device_entries()
        self._coordinator.scanner_list_add(self)

        # Call the per-update processor as well, but only
        # if this is our first ha_scanner.
        # This is because we must avoid an infinite loop in the case
        # where the scanner_update might call us.
        if _first_init:
            self.async_as_scanner_update(ha_scanner)

    def _from_scanner_integration(self, devreg_device) -> bool:
        """
        Whether a device-registry entry belongs to an integration that
        provides Bluetooth scanners (SCANNER_DOMAINS).
        """
        hass = getattr(self._coordinator, "hass", None)
        get_entry = getattr(getattr(hass, "config_entries", None), "async_get_entry", None)
        if get_entry is None:
            return False
        # A device belongs to one config entry from Home Assistant 2026.10
        # (``config_entry_id``); reading ``config_entries`` there is deprecated
        # (removed in 2027.10), so it is only the fallback for older cores.
        entry_id = getattr(devreg_device, "config_entry_id", None)
        entry_ids = (entry_id,) if entry_id else getattr(devreg_device, "config_entries", None) or ()
        for entry_id in entry_ids:
            entry = get_entry(entry_id)
            if getattr(entry, "domain", None) in SCANNER_DOMAINS:
                return True
        return False

    def _scanner_registry_proofs(self) -> tuple[dict[str, str], str | None]:
        """
        Find explicit ESPHome BLE→base MAC proof and an optional manual binding.

        ESPHome persists the Bluetooth MAC independently of its network MAC.
        This proof can resolve different interfaces without inventing an offset
        or matching a friendly name. A manual association changes metadata only:
        scanner addresses, beacon ownership and existing entity IDs stay intact.
        """
        hass = getattr(self._coordinator, "hass", None)
        entries = getattr(getattr(hass, "config_entries", None), "async_entries", None)
        proofs: dict[str, str] = {}
        if callable(entries):
            for entry in entries("esphome"):
                data = getattr(entry, "data", None)
                if not isinstance(data, Mapping):
                    continue
                info = getattr(getattr(entry, "runtime_data", None), "device_info", None)
                bluetooth_mac = data.get("bluetooth_mac_address") or getattr(info, "bluetooth_mac_address", None)
                base_mac = getattr(info, "mac_address", None) or getattr(entry, "unique_id", None)
                if (
                    isinstance(bluetooth_mac, str)
                    and mac_norm(bluetooth_mac) == self.address
                    and isinstance(base_mac, str)
                    and re.fullmatch(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}", mac_norm(base_mac))
                ):
                    proofs[entry.entry_id] = mac_norm(base_mac)
        namespace = self.options.get("measurement_toolkit", {})
        bindings = namespace.get("scanner_bindings", {}) if isinstance(namespace, Mapping) else {}
        binding = receiver_value(bindings, self.address) if isinstance(bindings, Mapping) else None
        registry_id = binding.get("device_registry_id") if isinstance(binding, Mapping) else None
        return proofs, registry_id if isinstance(registry_id, str) else None

    def _registry_entry_ids(self, device) -> tuple[str, ...]:
        entry_id = getattr(device, "config_entry_id", None)
        if isinstance(entry_id, str):
            return (entry_id,)
        return tuple(getattr(device, "config_entries", ()) or ())

    def _is_bermuda_registry_entry(self, device) -> bool:
        """Recognize our own per-scanner entry, not a native shared entry."""
        hass = getattr(self._coordinator, "hass", None)
        get_entry = getattr(getattr(hass, "config_entries", None), "async_get_entry", None)
        if get_entry is None:
            return False
        domains = {getattr(get_entry(entry_id), "domain", None) for entry_id in self._registry_entry_ids(device)}
        return DOMAIN in domains and domains.isdisjoint(SCANNER_DOMAINS)

    def _registry_mac_rank(self, device, mac: str, proofs: dict[str, str], manual_id: str | None) -> int:
        """Rank explicit associations before the legacy interface heuristics."""
        if device.id == manual_id:
            return -2
        if any(proofs.get(entry_id) == mac_norm(mac) for entry_id in self._registry_entry_ids(device)):
            return -1
        if any(conn[0] == "bluetooth" and conn[1].lower() == self.address for conn in device.connections):
            return 0
        if mac_math_offset_carry(mac, 2) == self.address:
            return 1
        if mac_math_offset_carry(mac, -1) == self.address:
            return 2
        return 3

    def _freeze_scanner_identity(self, proposed_id: str, network_address: str | None) -> None:
        """Retain entity identity through re-resolution and managed reloads."""
        if self._scanner_identity_resolved:
            return
        toolkit = getattr(self._coordinator, "toolkit", None)
        if (
            getattr(self._coordinator, "scanner_identity_pending", False) is True
            or getattr(toolkit, "scanner_identity_ready", True) is False
        ):
            # Bluetooth callbacks may discover receivers while their persisted
            # identities are still loading. Keep packets and binding metadata,
            # then freeze the identity when that state is available.
            return
        self.unique_id = proposed_id
        self.entity_id_address = network_address or self.address
        identity_hook = getattr(toolkit, "scanner_identity", None)
        if callable(identity_hook):
            identity = identity_hook(self.address, proposed_id)
            if isinstance(identity, Mapping):
                if isinstance(identity.get("unique_id"), str):
                    self.unique_id = identity["unique_id"]
                if isinstance(identity.get("entity_id_address"), str):
                    self.entity_id_address = identity["entity_id_address"]
        self._scanner_identity_resolved = True

    @staticmethod
    def _bound_scanner_candidates(manual_device, bluetooth_candidates, mac_candidates):
        """An explicit registry binding owns both interface metadata choices."""
        if manual_device is None:
            return bluetooth_candidates, mac_candidates
        return (
            [candidate for candidate in bluetooth_candidates if candidate[2].id == manual_device.id],
            [candidate for candidate in mac_candidates if candidate[3].id == manual_device.id],
        )

    def _prefer_native_scanner_candidates(self, devices, manual_device, bt_candidates, mac_candidates):
        """Return primary candidates, area fallbacks and any exact BLE shadow."""
        if manual_device is not None:
            return bt_candidates, mac_candidates, mac_candidates, None
        shadow_metadata = None
        bermuda_entry_ids = {device.id for device in devices if self._is_bermuda_registry_entry(device)}
        mac_area_candidates = mac_candidates
        if bermuda_entry_ids:
            # A generated Bermuda entry can carry an exact BLE address and a stale
            # network address. Prefer credible native matches, but don't replace a
            # shadow with an unrelated router's address or a Bluetooth neighbour.
            native_mac_candidates = [
                candidate
                for candidate in mac_candidates
                if candidate[3].id not in bermuda_entry_ids
                and (candidate[0] == -1 or (candidate[1] == 0 and candidate[0] <= 2))
            ]
            exact_ble_candidates = [
                candidate
                for candidate in bt_candidates
                if candidate[2].id not in bermuda_entry_ids and candidate[0] == 0
            ]
            if native_mac_candidates or exact_ble_candidates:
                # A router can still supplement the area of the *same* selected
                # hardware, but cannot supply the primary address or association.
                mac_area_candidates = [
                    candidate for candidate in mac_candidates if candidate[3].id not in bermuda_entry_ids
                ]
                # Keep explicitly set metadata from an owned entry only as a
                # last resort, and only when its BLE address identifies this
                # scanner. Never use the shadow's network address or device ID.
                shadow_matches = [
                    candidate
                    for candidate in bt_candidates
                    if candidate[2].id in bermuda_entry_ids and candidate[0] == 0
                ]
                if shadow_matches:
                    shadow_metadata = min(shadow_matches, key=lambda c: c[:2])[2]
                mac_candidates = native_mac_candidates
                bt_candidates = exact_ble_candidates
        return bt_candidates, mac_candidates, mac_area_candidates, shadow_metadata

    def _apply_scanner_registry_metadata(self, manual_device, name, name_by_user, area_id, *, shadow=None) -> None:
        """Apply explicit metadata before refreshing existing advert copies."""
        previous = (self.name, self.area_id, self.area_name, self.is_remote_scanner)
        if manual_device is not None:
            name, name_by_user, area_id = manual_device.name, manual_device.name_by_user, manual_device.area_id
            self.entry_id = manual_device.id
        elif shadow is not None:
            name_by_user = name_by_user or shadow.name_by_user
            area_id = area_id or shadow.area_id
        self.name_devreg = name
        self.name_by_user = name_by_user
        self.make_name()
        self._update_area_and_floor(area_id)
        if previous == (self.name, self.area_id, self.area_name, self.is_remote_scanner):
            return
        devices = getattr(self._coordinator, "devices", None)
        if not isinstance(devices, Mapping):
            return
        for device in devices.values():
            adverts = getattr(device, "adverts", None)
            if isinstance(adverts, Mapping):
                for advert in adverts.values():
                    if isinstance(advert, BermudaAdvert) and advert.scanner_address == self.address:
                        advert.apply_new_scanner(self)

    def async_as_scanner_resolve_device_entries(self):
        """From the known MAC address, resolve any relevant device entries and names etc."""
        # As of 2025.2.0 The bluetooth integration creates its own device entries
        # for all HaScanners, not just local adaptors. So since there are two integration
        # pages where a user might apply an area setting (eg, the bluetooth page or the shelly/esphome pages)
        # we should check both to see if the user has applied an area (or name) anywhere, and
        # prefer the bluetooth one if both are set.

        # espressif devices have a base_mac
        # https://docs.espressif.com/projects/esp-idf/en/latest/esp32/api-reference/system/misc_system_api.html#local-mac-addresses
        # base_mac (WiFi STA), +1 (AP), +2 (BLE), +3 (Ethernet)
        # Also possible for them to use LocalMAC, where the AP and Ether MACs are derived from STA and BLE
        # MACs, with first octet having bitvalue0x2 set, or if it was already, bitvalue0x4 XORd
        #
        # core Bluetooth now reports the BLE MAC address, while ESPHome (and maybe Shelly?) use
        # the ethernet or wifi MAC for their connection links. We want both devices (if present) so that
        # we can let the user apply name and area settings to either device.

        if self._hascanner is None:
            _LOGGER.warning("Scanner %s has no ha_scanner, can not resolve devices.", self.__repr__())
            return

        # scanner_ha: BaseHaScanner from HA's bluetooth backend
        # scanner_devreg_bt: DeviceEntry from HA's device_registry from Bluetooth integration
        # scanner_devreg_mac: DeviceEntry from HA's *other* integrations, like ESPHome, Shelly.

        connlist = set()  # For macthing against device_registry connections
        maclist = set()  # For matching against device_registry identifier

        # The device registry devices for the bluetooth and ESPHome/Shelly devices.
        scanner_devreg_bt = None
        scanner_devreg_mac = None
        scanner_devreg_mac_address = None
        scanner_devreg_bt_address = None
        esphome_proofs, manual_registry_id = self._scanner_registry_proofs()

        # We don't know which address is being reported/used. So create the full
        # range of possible addresses, and see what we find in the device registry,
        # on the *assumption* that there won't be overlap between devices.
        for offset in range(-3, 3):
            if (altmac := mac_math_offset_carry(self.address, offset)) is not None:
                connlist.add(("bluetooth", altmac.upper()))
                connlist.add(("mac", altmac))
                maclist.add(altmac)

        for base_mac in esphome_proofs.values():
            connlist.add(("mac", base_mac))
            maclist.add(base_mac)

        if hasattr(self._coordinator.dr, "async_get_devices"):
            devreg_devices = self._coordinator.dr.async_get_devices(connections=connlist)
        else:
            # Compatibility with older HA versions (minimum 2025.3), before
            # the public multi-device lookup replaced direct container access.
            devreg_devices = self._coordinator.dr.devices.get_entries(None, connections=connlist)
        devreg_devices = list(devreg_devices)
        manual_device = None
        if manual_registry_id:
            manual_device = self._coordinator.dr.async_get(manual_registry_id)
            if manual_device is not None and all(device.id != manual_registry_id for device in devreg_devices):
                devreg_devices.append(manual_device)
        devreg_count = 0  # can't len() an iterable.
        devreg_stringlist = ""  # for debug logging
        # Rank the matches rather than letting the LAST one iterated win.
        # The +-3 octet window is wide enough to also catch a NEIGHBOUR's
        # registry entry: an ESPHome proxy at BLE dc:..:4a (WiFi ..:48) and an
        # unrelated ESPHome light at WiFi ..:4c both match, and whichever the
        # registry happened to return last became this scanner's name,
        # unique_id and wifi mac - measured in production as a bedroom proxy
        # reported as a basement light, so it could never be placed as the
        # bedroom receiver it is. Prefer, in order: a device whose bluetooth
        # connection IS this address; then the espressif rule this window
        # exists for (BLE = WiFi + 2); then Ethernet (BLE = Ether - 1); then
        # anything else. Registry order only breaks exact ties.
        # Equal ranks go to the entry from an integration that provides
        # Bluetooth scanners: a router integration (TP-Link, UniFi, Fritz)
        # can register the same hardware under the same WiFi MAC, with its
        # own name ("linux") and no area (#722).
        bt_candidates: list[tuple[int, int, Any, str]] = []
        mac_candidates: list[tuple[int, int, int, Any, str]] = []
        selected_proof = "manual" if manual_device is not None else "legacy_mac_offset"
        for devreg_device in devreg_devices:
            devreg_count += 1
            # _LOGGER.debug("DevregScanner: %s", devreg_device)
            devreg_stringlist += f"** {devreg_device.name_by_user or devreg_device.name}\n"
            for conn in devreg_device.connections:
                if conn[0] == "bluetooth":
                    # Bluetooth component's device!
                    addr = conn[1].lower()
                    rank = -2 if devreg_device.id == manual_registry_id else 0 if addr == self.address else 1
                    bt_candidates.append((rank, devreg_count, devreg_device, addr))
                if conn[0] == "mac":
                    # ESPHome, Shelly
                    rank = self._registry_mac_rank(devreg_device, conn[1], esphome_proofs, manual_registry_id)
                    foreign = 0 if self._from_scanner_integration(devreg_device) else 1
                    mac_candidates.append((rank, foreign, devreg_count, devreg_device, conn[1]))
        bt_candidates, mac_candidates = self._bound_scanner_candidates(manual_device, bt_candidates, mac_candidates)
        bt_candidates, mac_candidates, mac_area_candidates, shadow_metadata = self._prefer_native_scanner_candidates(
            devreg_devices, manual_device, bt_candidates, mac_candidates
        )
        if bt_candidates:
            _rank, _order, scanner_devreg_bt, scanner_devreg_bt_address = min(bt_candidates, key=lambda c: c[:2])
        if mac_candidates:
            _rank, _foreign, _order, scanner_devreg_mac, scanner_devreg_mac_address = min(
                mac_candidates, key=lambda c: c[:3]
            )
            selected_proof = "esphome_bluetooth_mac" if _rank == -1 else selected_proof

        if devreg_count not in (1, 2, 3):
            # We expect just the bt, or bt and another like esphome/shelly, or
            # two bt's and shelly/esphome, the second bt being the alternate
            # MAC address.
            _LOGGER_SPAM_LESS.warning(
                f"multimatch_devreg_{self._hascanner.source}",
                "Unexpectedly got %d device registry matches for %s: %s\n",
                devreg_count,
                self._hascanner.name,
                devreg_stringlist,
            )

        if scanner_devreg_bt is None and scanner_devreg_mac is None and manual_device is None:
            _LOGGER_SPAM_LESS.error(
                f"scanner_not_in_devreg_{self.address:s}",
                "Failed to find scanner %s (%s) in Device Registry",
                self._hascanner.name,
                self._hascanner.source,
            )
            # A removed or compensated binding must not retain its last registry
            # winner. Its source and frozen entity identities remain unchanged.
            had_association = (
                self.entry_id is not None or self.address_wifi_mac is not None or self.scanner_binding is not None
            )
            self.entry_id = None
            self.address_wifi_mac = None
            self.address_ble_mac = self.address
            self.scanner_binding = None
            if had_association:
                self._apply_scanner_registry_metadata(None, None, None, None)
            return

        # We found the device entry and have created our scannerdevice,
        # now update any fields that might be new from the device reg.
        # First clear the existing to make prioritising the bt/mac matches
        # easier (feel free to refactor, bear in mind we prefer bt first)
        _area_id = None
        # A re-resolve (a registry change) starts from nothing: the entry_id
        # of an earlier, wrong winner - a router's entry for the same MAC -
        # must not survive next to the new winner's name and area.
        self.entry_id = None

        _bt_name = None
        _mac_name = None
        _bt_name_by_user = None
        _mac_name_by_user = None

        if scanner_devreg_bt is not None:
            _area_id = scanner_devreg_bt.area_id
            self.entry_id = scanner_devreg_bt.id
            _bt_name_by_user = scanner_devreg_bt.name_by_user
            _bt_name = scanner_devreg_bt.name
        if scanner_devreg_mac is not None:
            # Only apply if the bt device entry hasn't been applied:
            _area_id = _area_id or scanner_devreg_mac.area_id
            self.entry_id = self.entry_id or scanner_devreg_mac.id
            _mac_name = scanner_devreg_mac.name
            _mac_name_by_user = scanner_devreg_mac.name_by_user
            if _area_id is None:
                # Still no area: another entry for the same hardware (the
                # same MAC) may have one - the user put the device in a room
                # once, on whichever integration's page they found it.
                for cand in sorted(mac_area_candidates, key=lambda c: c[:3]):
                    if cand[4].lower() == str(scanner_devreg_mac_address).lower() and cand[3].area_id:
                        _area_id = cand[3].area_id
                        break

        # As of ESPHome 2025.3.0 (via aioesphomeapi 29.3.1) ESPHome proxies now
        # report their BLE MAC address instead of their WIFI MAC in the hascanner
        # details.
        # To work around breaking the existing distance_to entities, retain the
        # ESPHome / Shelly integration's MAC as the unique_id
        proposed_id = scanner_devreg_mac_address or scanner_devreg_bt_address or self._hascanner.source
        self._freeze_scanner_identity(proposed_id, scanner_devreg_mac_address)
        # A proven ESPHome source is its BLE address even when the Bluetooth
        # registry entry is not present yet; never substitute the network MAC.
        self.address_ble_mac = (
            self.address
            if selected_proof in {"esphome_bluetooth_mac", "manual"}
            else (scanner_devreg_bt_address or scanner_devreg_mac_address or self._hascanner.source)
        )
        self.address_wifi_mac = scanner_devreg_mac_address
        self.scanner_binding = {
            "method": selected_proof,
            "source_id": self.address,
            "device_registry_id": scanner_devreg_mac.id if scanner_devreg_mac is not None else self.entry_id,
            "configured_registry_id": manual_registry_id,
            "status": "missing_manual_binding" if manual_registry_id and selected_proof != "manual" else "resolved",
        }

        # Populate the possible metadevice source MACs so that we capture any
        # data the scanner is sending (Shelly's already send broadcasts, and
        # future ESPHome Bermuda templates will, too). We can't easily tell
        # if our base address is the wifi mac, ble mac or ether mac, so whack
        # 'em all in and let the loop sort it out.
        source_macs = (
            (
                self.address_ble_mac,  # BLE mac, if known
                mac_math_offset_carry(self.address_wifi_mac, 2),  # WIFI+2=BLE
                mac_math_offset_carry(self.address_wifi_mac, -1),  # ETHER-1=BLE
            )
            if selected_proof == "legacy_mac_offset"
            else (self.address,)
        )
        for mac in source_macs:
            if (
                mac is not None
                and mac not in self.metadevice_sources
                and mac != self.address  # because it won't need to be a metadevice
            ):
                self.metadevice_sources.append(mac)

        # Bluetooth integ names scanners by address, so prefer the source integration's
        # autogenerated name over that.
        # Bluetooth metadata remains the legacy preference unless the user has
        # explicitly bound this source to a different device registry entry.
        self._apply_scanner_registry_metadata(
            manual_device,
            _mac_name or _bt_name,
            _bt_name_by_user or _mac_name_by_user,
            _area_id,
            shadow=shadow_metadata,
        )
        if manual_device is not None:
            self.scanner_binding["device_registry_id"] = manual_device.id

    def _update_area_and_floor(self, area_id: str | None):
        """Given an area_id, update the area and floor properties."""
        if area_id is None:
            self.area = None
            self.area_id = None
            self.area_name = None
            self.area_icon = ICON_DEFAULT_AREA
            self.floor = None
            self.floor_id = None
            self.floor_name = None
            self.floor_icon = ICON_DEFAULT_FLOOR
            self.floor_level = None
            return

        # Look up areas
        if area := self.ar.async_get_area(area_id):
            self.area = area
            self.area_id = area_id
            self.area_name = area.name
            self.area_icon = area.icon or ICON_DEFAULT_AREA
            self.floor_id = area.floor_id
            if self.floor_id is not None:
                self.floor = self.fr.async_get_floor(self.floor_id)
                if self.floor is not None:
                    self.floor_name = self.floor.name
                    self.floor_icon = self.floor.icon or ICON_DEFAULT_FLOOR
                    self.floor_level = self.floor_level
                else:
                    # floor_id was invalid
                    _LOGGER_SPAM_LESS.warning(
                        f"floor_id invalid for {self.__repr__()}",
                        "Update of area for %s has invalid floor_id of %s",
                        self.__repr__(),
                        self.floor_id,
                    )
                    self.floor_id = None
                    self.floor_name = "Invalid Floor ID"
                    self.floor_icon = ICON_DEFAULT_FLOOR
                    self.floor_level = None
            else:
                # Floor_id is none
                self.floor = None
                self.floor_name = None
                self.floor_icon = ICON_DEFAULT_FLOOR
        else:
            _LOGGER_SPAM_LESS.warning(
                f"no_area_on_update{self.name}",
                "Setting area of %s with invalid area id of %s",
                self.__repr__(),
                area_id,
            )
            self.area = None
            self.area_name = f"Invalid Area for {self.name}"
            self.area_icon = ICON_DEFAULT_AREA
            self.floor = None
            self.floor_id = None
            self.floor_name = None
            self.floor_icon = ICON_DEFAULT_FLOOR

    def async_as_scanner_update(self, ha_scanner: BaseHaScanner):
        """
        Fast update of scanner details per update-cycle.

        Typically only performs fast-update tasks (like refreshing the stamps list)
        but if a new ha_scanner is passed it will first call the init function. This
        can be avoided by separately re-calling async_as_scanner_init() first.
        """
        if self._hascanner is not ha_scanner:
            # The ha_scanner instance is new or we never had one, let's [re]init ourselves.
            if self._hascanner is not None:
                # Ordinarily we'd expect init to have been called first, so...
                _LOGGER.info("Received replacement ha_scanner object for %s", self.__repr__)
            self.async_as_scanner_init(ha_scanner)

        # This needs to be recalculated each run, since we don't have access to _last_update
        # and need to use a derived value rather than reference.
        scannerstamp = 0 - ha_scanner.time_since_last_detection() + monotonic_time_coarse()
        if scannerstamp > self.last_seen:
            self.last_seen = scannerstamp
        elif self.last_seen - scannerstamp > 0.8:  # For some reason small future-offsets are common.
            _LOGGER.debug(
                "Scanner stamp for %s went backwards %.2fs. new %f < last %f",
                self.name,
                self.last_seen - scannerstamp,
                scannerstamp,
                self.last_seen,
            )

        # Populate the local copy of timestamps, if applicable
        # Only Remote ha scanners provide explicit timestamps...
        if self.is_remote_scanner:
            # Set typing ignore to avoid cost of an if isinstance, since is_remote_scanner already implies
            # that ha_scanner is a BaseHaRemoteScanner.
            # New API in 2025.4.0
            if self._coordinator.hass_version_min_2025_4:
                self.stamps = self._hascanner.discovered_device_timestamps  # type: ignore
            else:
                # pylint: disable=W0212,C0301
                self.stamps = self._hascanner._discovered_device_timestamps  # type: ignore # noqa: SLF001

    def async_as_scanner_get_stamp(self, address: str) -> float | None:
        """
        Returns the latest known timestamp for the given address from this scanner.

        Does *not* pull directly from backend, but will be current as at the
        last update cycle as the data is copied in at that time. Returns None
        if the scanner has no current stamp for that device or if the scanner
        itself does not provide stamps (such as usb Bluetooth / BlueZ devices).
        """
        if self.is_remote_scanner:
            if self.stamps is None:
                _LOGGER_SPAM_LESS.debug(
                    f"remote_no_stamps{self.address}", "Remote Scanner %s has no stamps dict", self.__repr__()
                )
                return None
            if len(self.stamps) == 0:
                _LOGGER_SPAM_LESS.debug(
                    f"remote_stamps_empty{self.address}", "Remote scanner %s has an empty stamps dict", self.__repr__()
                )
                return None
            try:
                return self.stamps[address.upper()]
            except (KeyError, AttributeError):
                # No current record, device might have "stale"d out.
                return None
        # Probably a usb / BlueZ device.
        return None

    @callback
    def async_handle_pble_callback(
        self,
        service_info: BluetoothServiceInfoBleak,
        change: BluetoothChange,
    ) -> None:
        """
        If this is an IRK device, this callback will be called on IRK updates.

        This method gets registered with core's Private BLE Device integration,
        and will be called each time that its co-ordinator sees a new MAC address
        for this IRK.
        """
        address = mac_norm(service_info.address)
        if address not in self.metadevice_sources:
            self.metadevice_sources.insert(0, address)
            _LOGGER.debug("Got %s callback for new IRK address %s", change, address)
            # Add the new mac/irk pair to our internal tracker so we don't spend
            # time calculating it on the update. Be wary of causing a loop here, should
            # be fine because our irk_manager will only fire another callback if the mac is new.
            self._coordinator.irk_manager.add_macirk(address, bytes.fromhex(self.address))

    def make_name(self):
        """
        Refreshes self.name, sets and returns it, based on naming preferences.

        Will prefer the friendly names sent by bluetooth advert, but will fall back
        to manufacturer name and bluetooth address.
        """
        _newname = (
            self.name_by_user
            or self.name_devreg
            or self.name_bt_local_name
            or self.name_bt_serviceinfo
            or self.beacon_unique_id
        )

        if _newname is not None:
            self.name = _newname
        elif self.address_type != BDADDR_TYPE_NOT_MAC48:
            # Couldn't find anything nice, we'll have to use the address.
            # At least see if we can prefix it with manufacturer name
            if self.manufacturer:
                _prefix = f"{slugify(self.manufacturer)}"
            else:
                _prefix = DOMAIN
            self.name = f"{_prefix}_{slugify(self.address)}"

        return self.name

    def set_ref_power(self, new_ref_power: float, *, invalidate_model: bool = False):
        """
        Set a new reference power for this device and immediately apply
        an interim distance calculation.

        This gets called by the calibration routines, but also by metadevice
        updates, as they need to apply their own ref_power if necessary.
        Number updates invalidate advisory evidence after mutation, before election.
        """
        if new_ref_power != self.ref_power:
            # The Number can change before the next coordinator batch. Split
            # simultaneous tracked aliases before this owner's direct update.
            toolkit = getattr(self._coordinator, "toolkit", None)
            prepare = getattr(toolkit, "prepare_update", None)
            if callable(prepare):
                prepare()
            # it's actually changed, proceed...
            self.ref_power = new_ref_power
            nearest_distance = 9999  # running tally to find closest scanner
            nearest_scanner = None
            uses_filter = getattr(toolkit, "advert_uses_optional_filter", None)
            optional_filter = False
            has_limit = getattr(toolkit, "receiver_has_limit", None)
            configured_selection = (
                bool(self.adverts) and getattr(toolkit, "settings", {}).get("reliability_weighting", False) is True
            )
            for advert in self.adverts.values():
                distance = advert.set_ref_power(new_ref_power)
                if callable(uses_filter) and uses_filter(advert):
                    optional_filter = True
                if callable(has_limit) and has_limit(advert.scanner_address) is True:
                    configured_selection = True
                if distance is not None and distance < nearest_distance:
                    nearest_distance = distance
                    nearest_scanner = advert
            invalidate = getattr(toolkit, "invalidate_model", None)
            if invalidate_model and callable(invalidate):
                invalidate()
            # Even though the actual scanner should not have changed (it should
            # remain none or a given scanner, since the relative distances won't have
            # changed due to ref_power), we still call apply so that the new area_distance
            # gets applied.
            # if nearest_scanner is not None:
            if optional_filter or configured_selection:
                # Optional filters and configured receiver policies use ordinary
                # eligibility, caps, reliability and area-election hysteresis.
                self._coordinator._refresh_area_by_min_distance(self)  # noqa: SLF001
            else:
                self.apply_scanner_selection(nearest_scanner)
            # Update the stamp so that the BermudaEntity can clear the cache and show the
            # new measurement(s) immediately.
            self.ref_power_changed = monotonic_time_coarse()
            self.model_revision += 1

    def apply_scanner_selection(self, bermuda_advert: BermudaAdvert | None):
        """
        Given a BermudaAdvert entry, apply the distance and area attributes
        from it to this device.

        Used to apply a "winning" scanner's data to the device for setting closest Area.
        """
        old_area = self.area_name
        if bermuda_advert is not None and bermuda_advert.rssi_distance is not None:
            # We found a winner
            self.area_advert = bermuda_advert
            self._update_area_and_floor(bermuda_advert.area_id)
            self.area_distance = bermuda_advert.rssi_distance
            self.area_rssi = bermuda_advert.rssi
            self.area_last_seen = self.area_name
            self.area_last_seen_id = self.area_id
            self.area_last_seen_icon = self.area_icon
        else:
            # Not close to any scanners, or closest scanner has timed out!
            self.area_advert = None
            self._update_area_and_floor(None)
            self.area_distance = None
            self.area_rssi = None

        if (old_area != self.area_name) and self.create_sensor:
            _LOGGER.debug(
                "Device %s was in '%s', now '%s'",
                self.name,
                old_area,
                self.area_name,
            )
        self.model_selection_pending = False

    def get_scanner(self, scanner_address) -> BermudaAdvert | None:
        """
        Given a scanner address, return the most recent BermudaDeviceScanner (advert) that matches.

        This is required as the list of device.scanners is keyed by [address, scanner], and
        a device might switch back and forth between multiple addresses.
        """
        _stamp = 0
        _found_scanner = None
        for advert in self.adverts.values():
            if advert.scanner_address == scanner_address:
                # we have matched the scanner, but is it the most recent address?
                if _stamp == 0 or (advert.stamp is not None and advert.stamp > _stamp):
                    _found_scanner = advert
                    _stamp = _found_scanner.stamp or 0

        return _found_scanner

    def calculate_data(self):
        """
        Call after doing update_scanner() calls so that distances
        etc can be freshly smoothed and filtered.

        """
        # Run calculate_data on each child scanner of this device:
        for advert in self.adverts.values():
            if isinstance(advert, BermudaAdvert):
                # in issue #355 someone had an empty dict instead of a scanner object.
                # it may be due to a race condition during startup, but we check now
                # just in case. Was not able to reproduce.
                advert.calculate_data()
            else:
                _LOGGER_SPAM_LESS.error(
                    "scanner_not_instance", "Scanner device is not a BermudaDevice instance, skipping."
                )

        # Update whether this device has been seen recently, for device_tracker:
        if (
            self.last_seen is not None
            and monotonic_time_coarse() - self.options.get(CONF_DEVTRACK_TIMEOUT, DEFAULT_DEVTRACK_TIMEOUT)
            < self.last_seen
        ):
            self.zone = STATE_HOME
        else:
            self.zone = STATE_NOT_HOME

        if self.address.upper() in self.options.get(CONF_DEVICES, []):
            # We are a device we track. Flag for set-up:
            self.create_sensor = True

    def process_advertisement(self, scanner_device: BermudaDevice, advertisementdata: AdvertisementData):
        """
        Add/Update a scanner/advert entry pair on this device, indicating a received advertisement.

        This gets called every time a scanner is deemed to have received an advert for
        this device. It only loads data into the structure, all calculations are done
        with calculate_data()

        """
        scanner_address = mac_norm(scanner_device.address)
        device_address = self.address
        # Ensure this is used for referencing self.scanners[], as self.address might point elsewhere!
        advert_tuple = (device_address, scanner_address)

        if len(self.metadevice_sources) > 0 and not self._is_scanner:
            # If we're a metadevice we should never be in this function,
            # unless we _used_ to be a scanner but are no longer. Shelly proxies
            # seem to do this when they go offline. See #608
            _LOGGER_SPAM_LESS.debug(
                f"meta_{self.address}_{advert_tuple}",
                "process_advertisement called on a metadevice (%s) - probably a dead proxy. Advert tuple: (%s)",
                self.__repr__(),
                advert_tuple,
            )
            return

        if advert_tuple in self.adverts:
            # Device already exists, update it
            self.adverts[advert_tuple].update_advertisement(advertisementdata, scanner_device)
            device_advert = self.adverts[advert_tuple]
        else:
            # Create it
            device_advert = self.adverts[advert_tuple] = BermudaAdvert(
                self,
                advertisementdata,
                self.options,
                scanner_device,
            )

        # Let's see if we should update our last_seen based on this...
        if device_advert.stamp is not None and self.last_seen < device_advert.stamp:
            self.last_seen = device_advert.stamp

    def process_manufacturer_data(self, advert: BermudaAdvert):
        """Parse manufacturer data for maker name and iBeacon etc."""
        # Only override existing manufacturer name if it's "better"

        # ==== Check service uuids (type 0x16)
        _want_name_update = False
        for uuid in advert.service_uuids:
            name, generic = self._coordinator.get_manufacturer_from_id(uuid[4:8])
            # We'll use the name if we don't have one already, or if it's non-generic.
            if name and (self.manufacturer is None or not generic):
                self.manufacturer = name
                _want_name_update = True
        if _want_name_update:
            self.make_name()

        # ==== Check manfuacturer data (type 0xFF)
        for manudict in advert.manufacturer_data:
            for company_code, man_data in manudict.items():
                name, generic = self._coordinator.get_manufacturer_from_id(company_code)
                if name and (self.manufacturer is None or not generic):
                    self.manufacturer = name

                if company_code == 0x004C:  # 76 Apple Inc
                    if man_data[:1] == b"\x02":  # iBeacon: Almost always 0x0215, but 0x15 is the length part
                        # iBeacon / UUID Support

                        # Bermuda supports iBeacons by creating a "metadevice", which
                        # looks just like any other Bermuda device, but its address is
                        # the iBeacon full uuid_maj_min and it has helpers that gather
                        # together the advertisements from a set of source_devices - this
                        # device instance is about to become just such a metadevice.source_device

                        # At least one(!) iBeacon out there sends only 22 bytes (it has no tx_power field)
                        # which is weird. So Let's just decode what we can that exists, and blindly proceed
                        # otherwise. We could reject it, but it can still be useful, so...
                        if len(man_data) >= 22:
                            # Proper iBeacon packet has 23 bytes.
                            self.metadevice_type.add(METADEVICE_TYPE_IBEACON_SOURCE)
                            self.beacon_uuid = man_data[2:18].hex().lower()
                            self.beacon_major = str(int.from_bytes(man_data[18:20], byteorder="big"))
                            self.beacon_minor = str(int.from_bytes(man_data[20:22], byteorder="big"))
                        if len(man_data) >= 23:
                            # There really is at least one out there that lacks this! See #466
                            self.beacon_power = int.from_bytes([man_data[22]], signed=True)

                        # The irony of adding major/minor is that the
                        # UniversallyUniqueIDentifier is not even unique
                        # locally, so we need to make one :-)

                        if len(man_data) < 22:
                            # Too short to hold the uuid, major and minor: there is no
                            # id to make, and registering it would create a bogus
                            # "None_None_None" beacon metadevice.
                            continue
                        self.beacon_unique_id = f"{self.beacon_uuid}_{self.beacon_major}_{self.beacon_minor}"
                        # Note: it's possible that a device sends multiple
                        # beacons. We are only going to process the latest
                        # one in any single update cycle, so we ignore that
                        # possibility for now. Given we re-process completely
                        # each cycle it should *just work*, for the most part.

                        # Create a metadevice for this beacon. Metadevices get updated
                        # after all adverts are processed and distances etc are calculated
                        # for the sources.
                        self.make_name()
                        self._coordinator.register_ibeacon_source(self)

    def to_dict(self):
        """Convert class to serialisable dict for dump_devices."""
        out = {}
        for var, val in vars(self).items():
            if val is None:
                # Catch the Nones first, as otherwise they might match some other objects below if
                # they are None (like self._hascanner), which will prevent them showing at all.
                out[var] = val
                continue
            if val in [self._coordinator, self.floor, self.area, self.ar, self.fr]:
                # Objects to ignore completely.
                continue
            if val in [self._hascanner, self.area, self.floor, self.ar, self.fr]:
                if hasattr(val, "__repr__"):
                    out[var] = val.__repr__()
                continue
            if val is self.adverts:
                advertout = {}
                for advert in self.adverts.values():
                    advertout[f"{advert.device_address}__{advert.scanner_address}"] = advert.to_dict()
                out[var] = advertout
                continue
            if val is self.area_advert:
                # A BermudaAdvert, which is not JSON-serialisable. It is already
                # dumped in full under `adverts` above, so emit just its
                # identifying repr here to show which one won the area.
                out[var] = val.__repr__()
                continue
            out[var] = val
        return out

    def __repr__(self) -> str:
        """Help debug devices and figure out what device it is at a glance."""
        return f"{self.name} [{self.address}]"
