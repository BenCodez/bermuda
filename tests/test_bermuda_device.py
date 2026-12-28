"""
Tests for BermudaDevice class in bermuda_device.py.
"""

import json
import pytest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from homeassistant.components.bluetooth import BaseHaScanner, BaseHaRemoteScanner
from homeassistant.helpers.json import JSONEncoder
from custom_components.bermuda.bermuda_device import BermudaDevice
from custom_components.bermuda.const import ICON_DEFAULT_AREA, ICON_DEFAULT_FLOOR


@pytest.fixture
def mock_coordinator():
    """Fixture for mocking BermudaDataUpdateCoordinator."""
    coordinator = MagicMock()
    coordinator.options = {}
    coordinator.hass_version_min_2025_4 = True
    return coordinator


@pytest.fixture
def mock_scanner():
    """Fixture for mocking BaseHaScanner."""
    scanner = MagicMock(spec=BaseHaScanner)
    scanner.time_since_last_detection.return_value = 5.0
    scanner.source = "mock_source"
    return scanner


@pytest.fixture
def mock_remote_scanner():
    """Fixture for mocking BaseHaRemoteScanner."""
    scanner = MagicMock(spec=BaseHaRemoteScanner)
    scanner.time_since_last_detection.return_value = 5.0
    scanner.source = "mock_source"
    return scanner


@pytest.fixture
def bermuda_device(mock_coordinator):
    """Fixture for creating a BermudaDevice instance."""
    return BermudaDevice(address="AA:BB:CC:DD:EE:FF", coordinator=mock_coordinator)


@pytest.fixture
def bermuda_scanner(mock_coordinator):
    """Fixture for creating a BermudaDevice Scanner instance."""
    return BermudaDevice(address="11:22:33:44:55:66", coordinator=mock_coordinator)


def test_bermuda_device_initialization(bermuda_device):
    """Test BermudaDevice initialization."""
    assert bermuda_device.address == "aa:bb:cc:dd:ee:ff"
    assert bermuda_device.name.startswith("bermuda_")
    assert bermuda_device.area_icon == ICON_DEFAULT_AREA
    assert bermuda_device.floor_icon == ICON_DEFAULT_FLOOR
    assert bermuda_device.zone == "not_home"


def test_async_as_scanner_init(bermuda_scanner, mock_scanner):
    """Test async_as_scanner_init method."""
    bermuda_scanner.async_as_scanner_init(mock_scanner)
    assert bermuda_scanner._hascanner == mock_scanner
    assert bermuda_scanner.is_scanner is True
    assert bermuda_scanner.is_remote_scanner is False


def test_same_scanner_reconnect(bermuda_scanner, mock_coordinator, mock_remote_scanner):
    """A re-registered HA scanner object must rejoin the roster and refresh its timestamps."""
    address = "02:00:00:00:00:01"
    mock_remote_scanner.discovered_device_timestamps = {address: 10.0}
    with patch.object(bermuda_scanner, "async_as_scanner_resolve_device_entries") as resolve:
        bermuda_scanner.async_as_scanner_init(mock_remote_scanner)
        assert bermuda_scanner.async_as_scanner_get_stamp(address) == 10.0
        bermuda_scanner.async_as_scanner_nolonger()
        assert not bermuda_scanner.is_scanner
        assert bermuda_scanner.async_as_scanner_get_stamp(address) is None
        mock_remote_scanner.discovered_device_timestamps = {address: 20.0}
        bermuda_scanner.async_as_scanner_init(mock_remote_scanner)
        bermuda_scanner.async_as_scanner_init(mock_remote_scanner)
        assert bermuda_scanner.is_scanner and bermuda_scanner.is_remote_scanner
        assert bermuda_scanner.async_as_scanner_get_stamp(address) == 20.0
        assert resolve.call_count == 2
        mock_coordinator.scanner_list_del.assert_called_once_with(bermuda_scanner)
        assert mock_coordinator.scanner_list_add.call_count == 2


def test_async_as_scanner_init_force_rereads_registry_entries(bermuda_scanner, mock_coordinator, mock_scanner):
    """A forced init on a known scanner re-reads its registry entries.

    Changing a proxy's area in Home Assistant does not replace its scanner
    object, so an init that only reacts to a new object never saw the change
    (agittins/bermuda#856).
    """
    with patch.object(bermuda_scanner, "async_as_scanner_resolve_device_entries") as resolve:
        bermuda_scanner.async_as_scanner_init(mock_scanner)
        assert resolve.call_count == 1  # first set-up

        bermuda_scanner.async_as_scanner_init(mock_scanner)
        assert resolve.call_count == 1  # same object, not forced: nothing to do

        bermuda_scanner.async_as_scanner_init(mock_scanner, force=True)
        assert resolve.call_count == 2  # forced: read the registry again

    # Re-reading must not announce the scanner as new again.
    assert mock_coordinator.scanner_list_add.call_count == 1


def test_scanner_resolves_wifi_mac_before_announcing(bermuda_scanner, mock_coordinator, mock_remote_scanner):
    """The roster-changed signal must see the scanner's resolved wifi mac.

    scanner_list_add() dispatches SIGNAL_SCANNERS_CHANGED, and the sensor platform
    skips scanners whose wifi mac is still None. A scanner that registers after
    startup gets no other signal, so announcing it before resolving left it
    without per-scanner entities until a reload.
    """
    wifi_mac = "11:22:33:44:55:64"
    mock_coordinator.dr.async_get_devices.return_value = [
        SimpleNamespace(
            id="shelly_device",
            name="Shelly",
            name_by_user=None,
            area_id=None,
            connections={("mac", wifi_mac)},
        )
    ]
    seen_at_announce = []
    mock_coordinator.scanner_list_add.side_effect = lambda scanner: seen_at_announce.append(scanner.address_wifi_mac)

    bermuda_scanner.async_as_scanner_init(mock_remote_scanner)

    assert seen_at_announce == [wifi_mac]


def test_async_as_scanner_update(bermuda_scanner, mock_scanner):
    """Test async_as_scanner_update method."""
    bermuda_scanner.async_as_scanner_update(mock_scanner)
    assert bermuda_scanner.last_seen > 0


def test_async_as_scanner_get_stamp(bermuda_scanner, mock_scanner, mock_remote_scanner):
    """Test async_as_scanner_get_stamp method."""
    bermuda_scanner.async_as_scanner_init(mock_scanner)
    bermuda_scanner.stamps = {"AA:BB:CC:DD:EE:FF": 123.45}

    stamp = bermuda_scanner.async_as_scanner_get_stamp("AA:bb:CC:DD:EE:FF")
    assert stamp is None

    bermuda_scanner.async_as_scanner_init(mock_remote_scanner)

    stamp = bermuda_scanner.async_as_scanner_get_stamp("AA:bb:CC:DD:EE:FF")
    assert stamp == 123.45

    stamp = bermuda_scanner.async_as_scanner_get_stamp("AA:BB:CC:DD:E1:FF")
    assert stamp is None


def test_make_name(bermuda_device):
    """Test make_name method."""
    bermuda_device.name_by_user = "Custom Name"
    name = bermuda_device.make_name()
    assert name == "Custom Name"
    assert bermuda_device.name == "Custom Name"


def test_process_advertisement(bermuda_device, bermuda_scanner):
    """Test process_advertisement method."""
    advertisement_data = MagicMock()
    bermuda_device.process_advertisement(bermuda_scanner, advertisement_data)
    assert len(bermuda_device.adverts) == 1


# def test_process_manufacturer_data(bermuda_device):
#     """Test process_manufacturer_data method."""
#     mock_advert = MagicMock()
#     mock_advert.service_uuids = ["0000abcd-0000-1000-8000-00805f9b34fb"]
#     mock_advert.manufacturer_data = [{"004C": b"\x02\x15"}]
#     bermuda_device.process_manufacturer_data(mock_advert)
#     assert bermuda_device.manufacturer == "Apple Inc."


def test_to_dict(bermuda_device):
    """Test to_dict method."""
    device_dict = bermuda_device.to_dict()
    assert isinstance(device_dict, dict)
    assert device_dict["address"] == "aa:bb:cc:dd:ee:ff"


def test_to_dict_is_json_serialisable_with_area_advert(bermuda_device, bermuda_scanner):
    """to_dict() output must be JSON-serialisable, including area_advert.

    Regression test: to_dict() passed the area_advert BermudaAdvert object
    through unconverted. That happened to survive JSON encoding only because
    BermudaAdvert subclassed dict (it serialised as a useless empty {}).
    Once that unused dict base was removed, the dump_devices service call and
    the config-entry diagnostics download - which both serialise this output -
    failed outright with "Unable to serialize to JSON. Bad data found at
    $.service_response.<device>.area_advert".
    """
    advertisement_data = MagicMock()
    bermuda_device.process_advertisement(bermuda_scanner, advertisement_data)
    advert = next(iter(bermuda_device.adverts.values()))
    bermuda_device.area_advert = advert

    device_dict = bermuda_device.to_dict()

    # The advert must be reduced to an identifying string, not passed through
    # as a BermudaAdvert object (which the JSON encoder cannot handle, and
    # which the old dict-subclass behaviour silently rendered as an empty {}).
    assert isinstance(device_dict["area_advert"], str)
    assert device_dict["area_advert"] == repr(advert)

    # That field must survive the encoder HA serialises service responses with.
    json.dumps(device_dict["area_advert"], cls=JSONEncoder)


def test_repr(bermuda_device):
    """Test __repr__ method."""
    repr_str = repr(bermuda_device)
    assert repr_str == f"{bermuda_device.name} [{bermuda_device.address}]"


def test_irk_device_is_seeded_from_current_sighting(mock_coordinator):
    """An existing Private BLE sighting is used without awaiting a new advert."""
    info = MagicMock()
    info.address = "4A:BB:CC:DD:EE:FF"
    with patch("custom_components.bermuda.bermuda_device.pble_coordinator") as pble:
        pble.async_last_service_info.return_value = info
        device = BermudaDevice(address="0123456789abcdef0123456789abcdef", coordinator=mock_coordinator)
    assert device.metadevice_sources == ["4a:bb:cc:dd:ee:ff"]


def test_irk_device_without_current_sighting_starts_empty(mock_coordinator):
    with patch("custom_components.bermuda.bermuda_device.pble_coordinator") as pble:
        pble.async_last_service_info.return_value = None
        device = BermudaDevice(address="0123456789abcdef0123456789abcdef", coordinator=mock_coordinator)
    assert device.metadevice_sources == []


def test_scanner_registry_match_prefers_own_device_over_a_mac_neighbour(mock_coordinator, mock_remote_scanner):
    """Regression: the +-3 octet registry search also matches a NEIGHBOUR.

    An ESPHome proxy at BLE ..:4a (WiFi ..:48) and an unrelated ESPHome light
    at WiFi ..:4c both fall inside the window, and the last entry the
    registry returned used to win - so the proxy took the light's name,
    unique_id and wifi mac (and could never be placed as the receiver it is).
    The entry whose bluetooth connection IS the scanner address must win,
    whatever order the registry returns them in.
    """
    from types import SimpleNamespace

    proxy = SimpleNamespace(
        id="dev-proxy",
        name="Eilee Bedroom RRN00 4e8948",
        name_by_user=None,
        area_id="eilee_bedroom",
        connections={("mac", "dc:06:75:4e:89:48"), ("bluetooth", "dc:06:75:4e:89:4a")},
    )
    light = SimpleNamespace(
        id="dev-light",
        name="Basement Lumary 4e894c",
        name_by_user=None,
        area_id="basement",
        connections={("mac", "dc:06:75:4e:89:4c")},
    )
    for order in ([proxy, light], [light, proxy]):
        mock_coordinator.dr.async_get_devices = MagicMock(return_value=list(order))
        scanner = BermudaDevice(address="DC:06:75:4E:89:4A", coordinator=mock_coordinator)
        scanner._hascanner = mock_remote_scanner
        scanner.async_as_scanner_resolve_device_entries()
        assert scanner.unique_id == "dc:06:75:4e:89:48", order
        assert scanner.address_wifi_mac == "dc:06:75:4e:89:48"
        assert scanner.address_ble_mac == "dc:06:75:4e:89:4a"
        assert scanner.entry_id == "dev-proxy"
        assert scanner.name_devreg == "Eilee Bedroom RRN00 4e8948"


def test_scanner_registry_match_falls_back_to_the_wifi_plus_two_rule(mock_coordinator, mock_remote_scanner):
    """With no bluetooth entry at all (older cores), the espressif BLE = WiFi + 2
    neighbour beats any other offset."""
    from types import SimpleNamespace

    proxy = SimpleNamespace(
        id="p", name="Proxy", name_by_user=None, area_id=None, connections={("mac", "dc:06:75:4e:89:48")}
    )
    light = SimpleNamespace(
        id="l", name="Light", name_by_user=None, area_id=None, connections={("mac", "dc:06:75:4e:89:4c")}
    )
    mock_coordinator.dr.async_get_devices = MagicMock(return_value=[light, proxy])
    scanner = BermudaDevice(address="dc:06:75:4e:89:4a", coordinator=mock_coordinator)
    scanner._hascanner = mock_remote_scanner
    scanner.async_as_scanner_resolve_device_entries()
    assert scanner.unique_id == "dc:06:75:4e:89:48"
    assert scanner.name_devreg == "Proxy"


def test_scanner_registry_match_ignores_a_neighbour_two_above(mock_coordinator, mock_remote_scanner):
    """Issue #859: two ESP32-S3 proxies with adjacent MACs. Proxy A's BLE MAC
    (..:6e) is its own WiFi MAC (..:6c) + 2 and also proxy B's WiFi MAC
    (..:70) - 2, so both ESPHome entries fall in the +-3 window. A must keep
    its own name and WiFi MAC whatever order the registry returns them in."""
    from types import SimpleNamespace

    bluetooth_a = SimpleNamespace(
        id="bt-a",
        name="Bluetooth Proxy 44696c",
        name_by_user=None,
        area_id="bedroom",
        connections={("bluetooth", "1C:69:7A:44:69:6E")},
    )
    esphome_a = SimpleNamespace(
        id="esp-a",
        name="ESP32-S3 Bluetooth Proxy 44696c",
        name_by_user=None,
        area_id="bedroom",
        connections={("mac", "1c:69:7a:44:69:6c")},
    )
    esphome_b = SimpleNamespace(
        id="esp-b",
        name="ESP32-S3 Bluetooth Proxy 446970",
        name_by_user=None,
        area_id="bathroom",
        connections={("mac", "1c:69:7a:44:69:70")},
    )
    for order in (
        [bluetooth_a, esphome_a, esphome_b],
        [esphome_b, esphome_a, bluetooth_a],
        [bluetooth_a, esphome_b, esphome_a],
    ):
        mock_coordinator.dr.async_get_devices = MagicMock(return_value=list(order))
        scanner = BermudaDevice(address="1C:69:7A:44:69:6E", coordinator=mock_coordinator)
        scanner._hascanner = mock_remote_scanner
        scanner.async_as_scanner_resolve_device_entries()
        assert scanner.address_wifi_mac == "1c:69:7a:44:69:6c", order
        assert scanner.address_ble_mac == "1c:69:7a:44:69:6e"
        assert scanner.unique_id == "1c:69:7a:44:69:6c"
        assert scanner.name_devreg == "ESP32-S3 Bluetooth Proxy 44696c"


def _with_domains(mock_coordinator, domains):
    """Give the mock coordinator a config-entry lookup: entry id -> domain."""
    from types import SimpleNamespace

    mock_coordinator.hass.config_entries.async_get_entry = MagicMock(
        side_effect=lambda entry_id: SimpleNamespace(domain=domains[entry_id]) if entry_id in domains else None
    )


def test_scanner_registry_match_prefers_the_scanner_integration_over_a_router_with_the_same_mac(
    mock_coordinator, mock_remote_scanner
):
    """Issue #722: a router integration (TP-Link here) registers the same proxy
    under the same WiFi MAC, named "linux" and with no area. Both entries are
    the same distance from the BLE address, so registry order used to decide:
    router first meant no area (the repair) and the router's name. The
    ESPHome entry must win whatever the order, and with the core Bluetooth
    entry present the name must still be ESPHome's, not the router's."""
    from types import SimpleNamespace

    _with_domains(mock_coordinator, {"e-esp": "esphome", "e-tp": "tplink", "e-bt": "bluetooth"})
    esphome = SimpleNamespace(
        id="esp",
        name="TECHO5 proxy",
        name_by_user=None,
        area_id="office",
        connections={("mac", "aa:bb:cc:dd:ee:10")},
        config_entries={"e-esp"},
    )
    router = SimpleNamespace(
        id="tplink",
        name="linux",
        name_by_user=None,
        area_id=None,
        connections={("mac", "aa:bb:cc:dd:ee:10")},
        config_entries={"e-tp"},
    )
    bluetooth = SimpleNamespace(
        id="bt",
        name="Bluetooth proxy",
        name_by_user=None,
        area_id="office",
        connections={("bluetooth", "AA:BB:CC:DD:EE:12")},
        config_entries={"e-bt"},
    )
    for order, entry in (
        ([esphome, router], "esp"),
        ([router, esphome], "esp"),
        ([bluetooth, router, esphome], "bt"),
        ([router, esphome, bluetooth], "bt"),
    ):
        mock_coordinator.dr.async_get_devices = MagicMock(return_value=list(order))
        scanner = BermudaDevice(address="AA:BB:CC:DD:EE:12", coordinator=mock_coordinator)
        scanner._hascanner = mock_remote_scanner
        scanner.async_as_scanner_resolve_device_entries()
        ids = [d.id for d in order]
        assert scanner.entry_id == entry, ids
        assert scanner.area_id == "office", ids
        assert scanner.name_devreg == "TECHO5 proxy", ids
        assert scanner.address_wifi_mac == "aa:bb:cc:dd:ee:10", ids


def test_scanner_area_comes_from_another_entry_for_the_same_hardware(mock_coordinator, mock_remote_scanner):
    """The workaround people use for #722 - giving the router's entry an area -
    keeps working: the scanner's own entry has none, the same MAC's other
    entry has one, and that area is the scanner's."""
    from types import SimpleNamespace

    _with_domains(mock_coordinator, {"e-esp": "esphome", "e-tp": "tplink"})
    esphome = SimpleNamespace(
        id="esp",
        name="TECHO5 proxy",
        name_by_user=None,
        area_id=None,
        connections={("mac", "aa:bb:cc:dd:ee:10")},
        config_entries={"e-esp"},
    )
    router = SimpleNamespace(
        id="tplink",
        name="linux",
        name_by_user=None,
        area_id="office",
        connections={("mac", "aa:bb:cc:dd:ee:10")},
        config_entries={"e-tp"},
    )
    neighbour = SimpleNamespace(
        id="light",
        name="Hall light",
        name_by_user=None,
        area_id="hall",
        connections={("mac", "aa:bb:cc:dd:ee:14")},
        config_entries={"e-esp"},
    )
    for order in ([esphome, router, neighbour], [neighbour, router, esphome]):
        mock_coordinator.dr.async_get_devices = MagicMock(return_value=list(order))
        scanner = BermudaDevice(address="AA:BB:CC:DD:EE:12", coordinator=mock_coordinator)
        scanner._hascanner = mock_remote_scanner
        scanner.async_as_scanner_resolve_device_entries()
        assert scanner.entry_id == "esp" and scanner.name_devreg == "TECHO5 proxy"
        # The router's area (same MAC), never the neighbour light's (different MAC).
        assert scanner.area_id == "office", [d.id for d in order]


def test_a_re_resolve_replaces_an_earlier_winners_entry_id(mock_coordinator, mock_remote_scanner):
    """A scanner first resolved to the router's entry (the scanner
    integration's entry not registered yet), then re-resolved once it is,
    must carry the new winner's entry_id, not keep the router's."""
    from types import SimpleNamespace

    _with_domains(mock_coordinator, {"e-esp": "esphome", "e-tp": "tplink"})
    esphome = SimpleNamespace(
        id="esp",
        name="TECHO5 proxy",
        name_by_user=None,
        area_id="office",
        connections={("mac", "aa:bb:cc:dd:ee:10")},
        config_entries={"e-esp"},
    )
    router = SimpleNamespace(
        id="tplink",
        name="linux",
        name_by_user=None,
        area_id=None,
        connections={("mac", "aa:bb:cc:dd:ee:10")},
        config_entries={"e-tp"},
    )
    scanner = BermudaDevice(address="AA:BB:CC:DD:EE:12", coordinator=mock_coordinator)
    scanner._hascanner = mock_remote_scanner
    mock_coordinator.dr.async_get_devices = MagicMock(return_value=[router])
    scanner.async_as_scanner_resolve_device_entries()
    assert scanner.entry_id == "tplink"
    mock_coordinator.dr.async_get_devices = MagicMock(return_value=[router, esphome])
    scanner.async_as_scanner_resolve_device_entries()
    assert scanner.entry_id == "esp" and scanner.name_devreg == "TECHO5 proxy" and scanner.area_id == "office"


@pytest.mark.parametrize(
    ("first_char", "expected"),
    [(c, "bd_addr_random_unresolvable") for c in "0123"]
    + [(c, "bd_addr_random_resolvable") for c in "4567"]
    + [(c, "reserved") for c in "89ab"]
    + [(c, "bd_addr_random_static") for c in "cdef"],
)
def test_address_type_classifier_uses_the_top_two_bits(mock_coordinator, first_char, expected):
    """Regression: the classifier tested the top two bits with `&` where it
    meant `==`, so 0b00 addresses stayed unknown, every random-static (0b11)
    address was labelled resolvable and handed to the IRK resolver, and
    BDADDR_TYPE_RANDOM_STATIC was never assigned at all."""
    device = BermudaDevice(address=f"{first_char}a:bb:cc:dd:ee:ff", coordinator=mock_coordinator)
    assert device.address_type == expected
    if expected == "bd_addr_random_resolvable":
        mock_coordinator.irk_manager.check_mac.assert_called_once_with(f"{first_char}a:bb:cc:dd:ee:ff")
    else:
        mock_coordinator.irk_manager.check_mac.assert_not_called()


@pytest.mark.parametrize("modern_registry", [True, False])
@pytest.mark.parametrize("device_types", [("bluetooth",), ("mac",), ("bluetooth", "mac"), ()])
def test_scanner_resolves_all_device_entries(
    bermuda_scanner, mock_coordinator, mock_scanner, modern_registry, device_types
):
    """Preserve scanner identity and metadata with both registry lookup APIs."""
    entries = {
        "bluetooth": SimpleNamespace(
            id="bluetooth_device",
            connections={("bluetooth", "11:22:33:44:55:66")},
            name="Bluetooth scanner",
            name_by_user="Bluetooth user name",
            area_id="bluetooth_area",
        ),
        "mac": SimpleNamespace(
            id="network_device",
            connections={("mac", "11:22:33:44:55:64")},
            name="ESPHome scanner",
            name_by_user="ESPHome user name",
            area_id="network_area",
        ),
    }
    lookup = MagicMock(return_value=[entries[key] for key in device_types])
    if modern_registry:
        # No devices attribute: any deprecated container access must fail.
        registry = SimpleNamespace(async_get_devices=lookup)
    else:
        registry = SimpleNamespace(devices=SimpleNamespace(get_entries=lookup))
    mock_coordinator.dr = registry
    bermuda_scanner._hascanner = mock_scanner

    with patch.object(bermuda_scanner, "_update_area_and_floor") as update_area:
        bermuda_scanner.async_as_scanner_resolve_device_entries()

    expected_connections = {
        (kind, f"11:22:33:44:55:{suffix:02x}") for kind in ("bluetooth", "mac") for suffix in range(0x63, 0x69)
    }
    if modern_registry:
        lookup.assert_called_once_with(connections=expected_connections)
    else:
        lookup.assert_called_once_with(None, connections=expected_connections)
    if not device_types:
        update_area.assert_not_called()
        return

    preferred = entries["bluetooth" if "bluetooth" in device_types else "mac"]
    update_area.assert_called_once_with(preferred.area_id)
    assert bermuda_scanner.entry_id == preferred.id
    assert bermuda_scanner.name_by_user == preferred.name_by_user
    assert bermuda_scanner.name_devreg == entries["mac" if "mac" in device_types else "bluetooth"].name
    assert bermuda_scanner.unique_id == ("11:22:33:44:55:64" if "mac" in device_types else "11:22:33:44:55:66")
    assert bermuda_scanner.address_ble_mac == (
        "11:22:33:44:55:66" if "bluetooth" in device_types else "11:22:33:44:55:64"
    )
    assert bermuda_scanner.address_wifi_mac == ("11:22:33:44:55:64" if "mac" in device_types else None)


async def test_scanner_resolves_real_registry(
    hass, device_registry, bermuda_scanner, mock_coordinator, mock_scanner, caplog
):
    """Resolve separate Bluetooth and ESPHome devices through HA's registry."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    for domain, address in (("bluetooth", "11:22:33:44:55:66"), ("esphome", "11:22:33:44:55:64")):
        entry = MockConfigEntry(domain=domain)
        entry.add_to_hass(hass)
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            connections={("bluetooth" if domain == "bluetooth" else "mac", address)},
            name=domain,
        )

    mock_coordinator.dr = device_registry
    bermuda_scanner._hascanner = mock_scanner
    bermuda_scanner.async_as_scanner_resolve_device_entries()

    assert bermuda_scanner.unique_id == "11:22:33:44:55:64"
    assert bermuda_scanner.address_ble_mac == "11:22:33:44:55:66"
    assert bermuda_scanner.name_devreg == "esphome"
    assert "uses `device_registry.devices`" not in caplog.text


async def test_scanner_resolves_real_registry_across_mac_octet_rollover(
    hass, device_registry, mock_coordinator, mock_remote_scanner
):
    """WiFi+2 scanner matching carries into the preceding octet and beats a neighbour."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(domain="esphome")
    entry.add_to_hass(hass)
    own_wifi = "aa:bb:cc:dd:ee:ff"
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={("mac", own_wifi)},
        name="Rollover proxy",
    )
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={("mac", "aa:bb:cc:dd:ef:03")},
        name="Neighbour device",
    )

    mock_coordinator.dr = device_registry
    scanner = BermudaDevice(address="aa:bb:cc:dd:ef:01", coordinator=mock_coordinator)
    scanner._hascanner = mock_remote_scanner
    scanner.async_as_scanner_resolve_device_entries()

    assert scanner.address_wifi_mac == own_wifi
    assert scanner.name_devreg == "Rollover proxy"


def test_scanner_integration_is_read_from_config_entry_id_on_current_cores(mock_coordinator):
    """From Home Assistant 2026.10 a device has one ``config_entry_id`` and
    reading ``config_entries`` is deprecated: use the new attribute, and do
    not touch the old one when the new one is there."""
    from types import SimpleNamespace

    class NewCoreDevice:
        config_entry_id = "e-esp"

        @property
        def config_entries(self):
            raise AssertionError("config_entries read on a core that has config_entry_id")

    _with_domains(mock_coordinator, {"e-esp": "esphome", "e-tp": "tplink"})
    scanner = BermudaDevice(address="AA:BB:CC:DD:EE:12", coordinator=mock_coordinator)
    assert scanner._from_scanner_integration(NewCoreDevice()) is True
    # An older core: no config_entry_id, the set of entries is read instead.
    assert scanner._from_scanner_integration(SimpleNamespace(config_entries={"e-tp"})) is False
    assert scanner._from_scanner_integration(SimpleNamespace(config_entries={"e-tp", "e-esp"})) is True


@pytest.mark.parametrize("shadow_mac", ["aa:bb:cc:dd:ee:10", "aa:bb:cc:dd:ee:13"])
@pytest.mark.parametrize("association", ["heuristic", "esphome_bluetooth_mac", "manual"])
@pytest.mark.parametrize("legacy_registry", [False, True])
def test_scanner_prefers_native_registry_metadata_over_bermuda_shadow(
    mock_coordinator, mock_remote_scanner, shadow_mac, association, legacy_registry
):
    """The generated device must not win by exact BLE address or registry order."""
    from itertools import permutations

    ble, wifi = "aa:bb:cc:dd:ee:12", "aa:bb:cc:dd:ee:10"
    _with_domains(mock_coordinator, {"e-esp": "esphome", "e-bt": "bluetooth", "e-own": "bermuda"})

    def device(device_id, config_id, name, area, connections):
        config = {"config_entries": {config_id}} if legacy_registry else {"config_entry_id": config_id}
        return SimpleNamespace(
            id=device_id, name=name, name_by_user=None, area_id=area, connections=connections, **config
        )

    esp = device("esp", "e-esp", "ESPHome proxy", "office", {("mac", wifi)})
    bt = device("bt", "e-bt", "Bluetooth proxy", None, {("bluetooth", ble.upper())})
    own = device("own", "e-own", "Bermuda shadow", None, {("bluetooth", ble.upper()), ("mac", shadow_mac)})
    if association == "esphome_bluetooth_mac":
        mock_coordinator.hass.config_entries.async_entries.return_value = [
            SimpleNamespace(entry_id="e-esp", unique_id=wifi, data={"bluetooth_mac_address": ble}),
        ]
    elif association == "manual":
        mock_coordinator.options = {"measurement_toolkit": {"scanner_bindings": {ble: {"device_registry_id": "esp"}}}}
        mock_coordinator.dr.async_get.return_value = esp

    for order in permutations((esp, bt, own)):
        mock_coordinator.dr.async_get_devices.return_value = order
        scanner = BermudaDevice(address=ble, coordinator=mock_coordinator)
        scanner._hascanner = mock_remote_scanner
        scanner.async_as_scanner_resolve_device_entries()

        assert scanner.scanner_binding["device_registry_id"] == "esp"
        assert scanner.scanner_binding["method"] == ("legacy_mac_offset" if association == "heuristic" else association)
        assert scanner.entry_id == ("esp" if association == "manual" else "bt")
        assert scanner.address_ble_mac == ble
        assert scanner.address_wifi_mac == wifi
        assert scanner.name_devreg == "ESPHome proxy"
        assert scanner.area_id == "office"
        assert scanner.entity_id_address == wifi

    # The real Bluetooth entry still wins user metadata over ESPHome. Manual
    # binding intentionally owns both interface choices instead.
    bt.area_id = "living_room"
    bt.name_by_user = "User named proxy"
    scanner.async_as_scanner_resolve_device_entries()
    assert scanner.area_id == ("office" if association == "manual" else "living_room")
    assert scanner.name == ("ESPHome proxy" if association == "manual" else "User named proxy")
    assert scanner.entity_id_address == wifi


def test_scanner_keeps_frozen_range_identity_after_native_receiver_appears(mock_coordinator, mock_remote_scanner):
    """Keep the only-self fallback and the original sensor ID after re-resolution."""
    from custom_components.bermuda.sensor import BermudaSensorScannerRange

    ble, wifi, stale_mac = "aa:bb:cc:dd:ee:12", "aa:bb:cc:dd:ee:10", "aa:bb:cc:dd:ee:13"
    _with_domains(mock_coordinator, {"e-esp": "esphome", "e-own": "bermuda", "e-router": "unifi"})
    own = SimpleNamespace(
        id="own",
        config_entry_id="e-own",
        name="Bermuda shadow",
        name_by_user=None,
        area_id=None,
        connections={("bluetooth", ble.upper()), ("mac", stale_mac)},
    )
    esp = SimpleNamespace(
        id="esp",
        config_entry_id="e-esp",
        name="ESPHome proxy",
        name_by_user=None,
        area_id="office",
        connections={("mac", wifi)},
    )
    router = SimpleNamespace(
        id="router",
        config_entry_id="e-router",
        name="Router entry",
        name_by_user=None,
        area_id=None,
        connections={("mac", wifi)},
    )
    scanner = BermudaDevice(address=ble, coordinator=mock_coordinator)
    scanner._hascanner = mock_remote_scanner
    range_view = SimpleNamespace(_device=SimpleNamespace(unique_id="tag"), _scanner=scanner)
    range_id = BermudaSensorScannerRange.unique_id.fget

    for entries in ((own,), (router, own)):
        mock_coordinator.dr.async_get_devices.return_value = entries
        scanner.async_as_scanner_resolve_device_entries()
        assert scanner.entry_id == "own"
        assert scanner.address_wifi_mac == stale_mac
        assert range_id(range_view) == f"tag_{stale_mac}_range"

    mock_coordinator.dr.async_get_devices.return_value = (router, own, esp)
    scanner.async_as_scanner_resolve_device_entries()
    assert scanner.entry_id == "esp"
    assert scanner.scanner_binding["device_registry_id"] == "esp"
    assert scanner.address_wifi_mac == wifi
    assert scanner.area_id == "office"
    assert range_id(range_view) == f"tag_{stale_mac}_range"


def test_scanner_exact_bluetooth_match_does_not_inherit_router_mac(mock_coordinator, mock_remote_scanner):
    """The router may not become the winner when an owned shadow is filtered out."""
    from itertools import permutations

    ble, stale_mac, router_mac = "aa:bb:cc:dd:ee:12", "aa:bb:cc:dd:ee:13", "aa:bb:cc:dd:ee:10"
    _with_domains(mock_coordinator, {"e-bt": "bluetooth", "e-own": "bermuda", "e-router": "unifi"})
    bt = SimpleNamespace(
        id="bt",
        config_entry_id="e-bt",
        name="Bluetooth proxy",
        name_by_user=None,
        area_id="office",
        connections={("bluetooth", ble.upper())},
    )
    own = SimpleNamespace(
        id="own",
        config_entry_id="e-own",
        name="Bermuda shadow",
        name_by_user=None,
        area_id=None,
        connections={("bluetooth", ble.upper()), ("mac", stale_mac)},
    )
    router = SimpleNamespace(
        id="router",
        config_entry_id="e-router",
        name="Router entry",
        name_by_user=None,
        area_id="outside",
        connections={("mac", router_mac)},
    )
    for order in permutations((bt, own, router)):
        mock_coordinator.dr.async_get_devices.return_value = order
        scanner = BermudaDevice(address=ble, coordinator=mock_coordinator)
        scanner._hascanner = mock_remote_scanner
        scanner.async_as_scanner_resolve_device_entries()
        assert scanner.entry_id == "bt"
        assert scanner.scanner_binding["device_registry_id"] == "bt"
        assert scanner.address_wifi_mac is None
        assert scanner.entity_id_address == ble
        assert scanner.area_id == "office"
        assert scanner.name == "Bluetooth proxy"


@pytest.mark.parametrize("shadow_mac", ["aa:bb:cc:dd:ee:10", "aa:bb:cc:dd:ee:13", None])
def test_scanner_uses_exact_shadow_only_as_metadata_fallback(mock_coordinator, mock_remote_scanner, shadow_mac):
    """Keep user metadata without selecting a shadow address or registry ID."""
    ble, wifi = "aa:bb:cc:dd:ee:12", "aa:bb:cc:dd:ee:10"
    _with_domains(mock_coordinator, {"esp": "esphome", "own": "bermuda", "router": "unifi"})
    esp = SimpleNamespace(
        id="esp",
        config_entry_id="esp",
        name="ESPHome proxy",
        name_by_user=None,
        area_id=None,
        connections={("mac", wifi)},
    )
    own = SimpleNamespace(
        id="own",
        config_entry_id="own",
        name="Bermuda shadow",
        name_by_user="User named proxy",
        area_id="office",
        connections={("bluetooth", ble.upper())},
    )
    if shadow_mac is not None:
        own.connections.add(("mac", shadow_mac))
    router = SimpleNamespace(
        id="router",
        config_entry_id="router",
        name="Router entry",
        name_by_user=None,
        area_id=None,
        connections={("mac", wifi)},
    )
    mock_coordinator.dr.async_get_devices.return_value = [own, esp, router]
    scanner = BermudaDevice(address=ble, coordinator=mock_coordinator)
    scanner._hascanner = mock_remote_scanner
    scanner.async_as_scanner_resolve_device_entries()

    assert scanner.entry_id == "esp"
    assert scanner.address_wifi_mac == wifi
    assert scanner.entity_id_address == wifi
    assert scanner.name_devreg == "ESPHome proxy"
    assert scanner.name == "User named proxy"
    assert scanner.area_id == "office"

    router.area_id = "living_room"
    esp.name_by_user = "Native user name"
    scanner.async_as_scanner_resolve_device_entries()
    assert scanner.area_id == "living_room"
    assert scanner.name == "Native user name"

    # An owned neighbour in the same lookup window cannot hand us an area.
    router.area_id = None
    esp.name_by_user = None
    own.connections.remove(("bluetooth", ble.upper()))
    own.connections.add(("bluetooth", "AA:BB:CC:DD:EE:11"))
    scanner.async_as_scanner_resolve_device_entries()
    assert scanner.area_id is None
    assert scanner.name == "ESPHome proxy"
