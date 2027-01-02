"""#12: TV driver protocol, brand registry, and Samsung as the first registered driver."""

import ast
import ipaddress
from pathlib import Path

import pytest

from tvpult import config, devices, discovery, drivers
from tvpult.config import Config, ConfigError, TvConfig, add_tv_to_config, parse_config
from tvpult.devices import Home, SamsungTv
from tvpult.discovery import TvSighting, normalize_mac
from tvpult.i18n import strings, use_lang
from tvpult.server import dispatch


def test_samsung_is_registered_and_satisfies_protocol():
    assert "samsung" in drivers.brand_ids()
    brand = drivers.get("samsung")
    assert brand.id == "samsung"
    assert brand.driver_cls is SamsungTv
    assert callable(brand.discover) and callable(brand.identify)
    tv = SamsungTv(TvConfig(id="living", name="Living", host="192.168.1.50"))
    assert isinstance(tv, drivers.TvDriver)


def test_unknown_brand_raises_config_error_in_both_languages():
    text = '[tv.living]\nbrand = "nosuchbrand"\nhost = "192.168.1.50"\n'
    with pytest.raises(ConfigError) as e:
        parse_config(text)
    assert e.value.code == "config_bad_brand"
    assert e.value.params["where"] == "[tv.living] brand"
    assert "samsung" in e.value.params["brands"]
    use_lang("ru")
    assert "nosuchbrand" in e.value.localized() and "samsung" in e.value.localized()
    use_lang("en")
    assert "nosuchbrand" in e.value.localized() and "samsung" in e.value.localized()


def test_omitted_brand_defaults_to_samsung():
    cfg = parse_config('[tv.living]\nhost = "192.168.1.50"\n')
    assert cfg.tvs["living"].brand == "samsung"


def test_add_tv_to_config_omits_default_brand_and_writes_custom_brand(monkeypatch):
    class MockTv:
        def __init__(self, cfg, extra_apps=None, wifi_names=None, keep_alive=False, host=None):
            self.cfg = cfg
            self.host = host or cfg.host
            self.wrong_device = False
            self.identity_reason = None
            self.switched_off = False

        def set_host(self, host):
            self.host = host

        def online(self):
            return True

        def status(self, wait_for_scan=True):
            return {"id": self.cfg.id, "kind": "tv", "name": self.cfg.name, "online": True, "power": "on"}

        def pair(self, timeout=45):
            pass

        def send_keys(self, keys):
            return list(keys)

        def send_text(self, text, submit=False, progress=None):
            return len(text)

        def installed_apps(self, refresh=False):
            return [{"alias": "youtube", "id": "yt", "name": "YouTube"}]

        def discover_apps(self, timeout=20):
            return None

        def launch(self, app):
            return app

        def power_on(self):
            return "already on"

        def power_off(self):
            return "turned off"

        def close(self):
            pass

    brand = drivers.TvBrand(
        id="mocktv",
        label="Mock TV",
        driver_cls=MockTv,
        discover=lambda subnets: [],
        identify=lambda host: None,
    )
    monkeypatch.setitem(drivers.registry._BRANDS, "mocktv", brand)

    add_tv_to_config(TvConfig(id="sam", name="Samsung", host="192.168.1.50"))
    assert "brand =" not in config.config_file().read_text(encoding="utf-8")

    add_tv_to_config(TvConfig(id="mock", name="Mock", host="192.168.1.51", brand="mocktv"))
    assert 'brand = "mocktv"' in config.config_file().read_text(encoding="utf-8")

    loaded = config.load_config()
    assert loaded.tvs["sam"].brand == "samsung"
    assert loaded.tvs["mock"].brand == "mocktv"

    home = Home(loaded, local_ip_fn=lambda: None, adapters_fn=list, locate_fn=lambda *a, **k: {})
    monkeypatch.setattr(drivers.common, "port_open", lambda h, p, timeout=1.0: False)
    assert isinstance(home.tv("mock"), MockTv)
    assert isinstance(home.tv("mock"), drivers.TvDriver)
    assert dispatch(home, "POST", "/api/tv/mock/key", {"keys": ["KEY_ENTER"]}) == {"sent": ["KEY_ENTER"]}
    assert dispatch(home, "POST", "/api/tv/mock/launch", {"app": "youtube"}) == {"launched": "youtube"}
    assert dispatch(home, "POST", "/api/tv/mock/power", {"on": True}) == {"result": "already on"}
    statuses = {d["id"]: d for d in dispatch(home, "GET", "/api/status", {})["devices"]}
    assert statuses["mock"]["online"] is True


def test_scan_tvs_and_setup_wizard_use_all_registered_brands_and_pair_custom_brand(monkeypatch):
    paired = []
    called_discover = []

    class MockTv:
        def __init__(self, cfg, extra_apps=None, wifi_names=None, keep_alive=False, host=None):
            self.cfg = cfg
            self.host = host or cfg.host
            self.wrong_device = False
            self.identity_reason = None
            self.switched_off = False

        def set_host(self, host):
            self.host = host

        def online(self):
            return True

        def status(self, wait_for_scan=True):
            return {"id": self.cfg.id, "kind": "tv", "name": self.cfg.name, "online": True, "power": "on"}

        def pair(self, timeout=45):
            paired.append((self.cfg.id, self.cfg.brand, self.host))

        def send_keys(self, keys):
            return list(keys)

        def send_text(self, text, submit=False, progress=None):
            return len(text)

        def installed_apps(self, refresh=False):
            return []

        def discover_apps(self, timeout=20):
            return None

        def launch(self, app):
            return app

        def power_on(self):
            return "already on"

        def power_off(self):
            return "turned off"

        def close(self):
            pass

    def samsung_discover(subnets):
        called_discover.append("samsung")
        return []

    def mock_discover(subnets):
        called_discover.append("mocktv")
        return [
            TvSighting(
                "192.168.1.55",
                normalize_mac("02:00:00:00:66:01"),
                "MockModel",
                "Mock Living",
                2024,
                True,
                brand="mocktv",
            )
        ]

    def samsung_pair_boom(self, timeout=45):
        raise AssertionError("SamsungTv.pair must not be called for another brand")

    monkeypatch.setattr(discovery, "find_tvs", samsung_discover)
    monkeypatch.setattr(SamsungTv, "pair", samsung_pair_boom)
    brand = drivers.TvBrand(
        id="mocktv",
        label="Mock TV",
        driver_cls=MockTv,
        discover=mock_discover,
        identify=lambda host: None,
        port=3000,
    )
    monkeypatch.setitem(drivers.registry._BRANDS, "mocktv", brand)

    home = Home(Config(), local_ip_fn=lambda: "192.168.1.20", adapters_fn=list)
    cands = home.setup_scan()
    assert called_discover == ["samsung", "mocktv"]
    assert len(cands) == 1
    assert cands[0]["brand"] == "mocktv"

    added = home.setup_pair(cands[0]["cid"], "LG Living")
    assert added == {"id": "lg-living", "already": False}
    assert paired == [("lg-living", "mocktv", "192.168.1.55")]
    assert isinstance(home.tv("lg-living"), MockTv)
    assert config.load_config().tvs["lg-living"].brand == "mocktv"
    assert 'brand = "mocktv"' in config.config_file().read_text(encoding="utf-8")


def test_relocate_and_locate_use_brand_identify_port_and_arp_check(monkeypatch):
    mock_mac = "02:00:00:00:66:01"
    other_mac = "02:00:00:00:99:99"
    ident_calls = []
    scanned_ports = []

    class MockTv:
        def __init__(self, cfg, extra_apps=None, wifi_names=None, keep_alive=False, host=None):
            self.cfg = cfg
            self.host = host or cfg.host
            self.wrong_device = False
            self.identity_reason = None
            self.switched_off = False

        def set_host(self, host):
            self.host = host

        def online(self):
            return False

        def status(self, wait_for_scan=True):
            return {"id": self.cfg.id, "kind": "tv", "name": self.cfg.name, "online": False, "power": "off"}

        def pair(self, timeout=45):
            pass

        def send_keys(self, keys):
            return list(keys)

        def send_text(self, text, submit=False, progress=None):
            return len(text)

        def installed_apps(self, refresh=False):
            return []

        def discover_apps(self, timeout=20):
            return None

        def launch(self, app):
            return app

        def power_on(self):
            return "wake-on-lan sent"

        def power_off(self):
            return "already off"

        def close(self):
            pass

    def mock_identify(host):
        ident_calls.append(host)
        if host in ("192.168.1.77", "192.168.1.88"):
            return {"mac": normalize_mac(mock_mac)}
        return None

    def samsung_identify_boom(host, http=None):
        raise AssertionError("Samsung identify_tv must not be called for mocktv")

    brand = drivers.TvBrand(
        id="mocktv",
        label="Mock TV",
        driver_cls=MockTv,
        discover=lambda subnets: [],
        identify=mock_identify,
        port=3000,
    )
    monkeypatch.setitem(drivers.registry._BRANDS, "mocktv", brand)
    monkeypatch.setattr(discovery, "identify_tv", samsung_identify_boom)

    def fake_scan(subnets, ports):
        scanned_ports.append(tuple(ports))
        return [("192.168.1.77", 3000)]

    def fake_locate(wanted, subnets, hints=None):
        return discovery.locate(
            wanted,
            subnets,
            hints=hints,
            scan_fn=fake_scan,
            slow_connect=lambda h, p: False,
            arp_fn=lambda: {"192.168.1.77": normalize_mac(mock_mac)},
        )

    cfg = Config(tvs={"mock": TvConfig(id="mock", name="Mock", host="192.168.1.51", mac=mock_mac, brand="mocktv")})
    home = Home(cfg, local_ip_fn=lambda: "192.168.1.20", adapters_fn=list, locate_fn=fake_locate)
    found = home.relocate(force=True)
    assert scanned_ports and 3000 in scanned_ports[0]
    assert ident_calls == ["192.168.1.77"]
    assert found == {"mock": discovery.Found("192.168.1.77", "mac")}
    assert home.tv("mock").host == "192.168.1.77"
    assert home.book.hosts["mock"] == "192.168.1.77"

    # ARP mismatch must still reject a brand's identify() claim.
    rejected = discovery.locate(
        [discovery.Wanted("mock", "tv", mac=mock_mac, port=3000, brand="mocktv")],
        [ipaddress.IPv4Network("192.168.1.0/24")],
        scan_fn=lambda subnets, ports: [("192.168.1.88", 3000)],
        slow_connect=lambda h, p: False,
        arp_fn=lambda: {"192.168.1.88": normalize_mac(other_mac)},
    )
    assert rejected == {}


def test_drivers_package_has_no_reverse_dependency_on_devices():
    drivers_dir = Path(__file__).resolve().parent.parent / "src" / "tvpult" / "drivers"
    for path in drivers_dir.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module is None or "devices" not in node.module.split("."), (path.name, node.module)
                assert all(alias.name != "devices" for alias in node.names), (path.name, node.names)
            elif isinstance(node, ast.Import):
                assert all("devices" not in alias.name.split(".") for alias in node.names), (path.name, node.names)


def test_registry_get_unknown_raises_key_error():
    with pytest.raises(KeyError):
        drivers.get("no-such-brand")


def test_brand_error_key_in_both_languages():
    for lang in ("en", "ru"):
        text = strings(lang)["err.config_bad_brand"]
        assert "{where}" in text and "{value}" in text and "{brands}" in text


def test_devices_still_exports_samsung_tv_and_constants():
    assert devices.SamsungTv is drivers.SamsungTv
    for name in ("_port_open", "APP_CACHE_SECONDS", "IDENTITY_CACHE_SECONDS", "APP_SCAN_SECONDS", "APP_CHECK_TIMEOUT"):
        assert hasattr(devices, name)
    assert isinstance(Home(Config()), Home)
