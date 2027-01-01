"""#12: TV driver protocol, brand registry, and Samsung as the first registered driver."""

import pytest

from tvpult import config, devices, drivers
from tvpult.config import Config, ConfigError, TvConfig, add_tv_to_config, parse_config
from tvpult.devices import Home, SamsungTv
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

    home = Home(loaded, local_ip_fn=lambda: None, adapters_fn=list)
    assert isinstance(home.tv("mock"), MockTv)
    assert isinstance(home.tv("mock"), drivers.TvDriver)
    assert dispatch(home, "POST", "/api/tv/mock/key", {"keys": ["KEY_ENTER"]}) == {"sent": ["KEY_ENTER"]}
    assert dispatch(home, "POST", "/api/tv/mock/launch", {"app": "youtube"}) == {"launched": "youtube"}
    assert dispatch(home, "POST", "/api/tv/mock/power", {"on": True}) == {"result": "already on"}
    statuses = {d["id"]: d for d in dispatch(home, "GET", "/api/status", {})["devices"]}
    assert statuses["mock"]["online"] is True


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
