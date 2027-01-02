"""#13: automatic Google Cast discovery via mDNS, ARP identity check, wizard setup and CLI listing."""

import ipaddress
import threading
import time
import uuid
from pathlib import Path

import pytest

from tvpult import cli, config, discovery
from tvpult.config import Config, SoundbarConfig, add_soundbar_to_config, load_config
from tvpult.devices import DeviceError, Home
from tvpult.discovery import CastSighting, find_casts, normalize_mac
from tvpult.i18n import strings, use_lang
from tvpult.server import ApiError, dispatch

BAR_UUID = "6f1c2a3b-1d2e-4f50-8a6b-00000000ba01"
BAR_UUID_2 = "7a2d3b4c-2e3f-4061-9b7c-00000000ba02"
BAR_MAC = "02:00:00:00:BA:01"
BAR_MAC_2 = "02:00:00:00:BA:02"


def _entry(host="192.168.1.60", port=8009, bar_uuid=BAR_UUID, name="Living Bar", model="JBL Bar 500"):
    return {"host": host, "port": port, "uuid": bar_uuid, "name": name, "model": model}


# --- find_casts filtering, deduplication, and ARP confirmation ----------------------------------------------
def test_find_casts_filters_private_valid_dedups_and_sorts():
    entries = [
        _entry(host="192.168.1.70", bar_uuid=BAR_UUID_2, name="Kitchen"),
        _entry(host="192.168.1.60", bar_uuid=BAR_UUID, name="Living"),
        _entry(host="192.168.1.61", bar_uuid=BAR_UUID.upper(), name="Duplicate"),
        _entry(host="8.8.8.8", bar_uuid="88888888-8888-4888-8888-000000000001", name="Public"),
        _entry(host="192.168.1.62", bar_uuid="not-a-uuid", name="BadUUID"),
        _entry(host="192.168.1.63", port=0, bar_uuid="99999999-9999-4999-8999-000000000001", name="BadPort"),
        _entry(host="192.168.1.64", bar_uuid="aaaaaaaa-aaaa-4aaa-8aaa-000000000001", name="Unreachable"),
    ]
    found = find_casts(
        [ipaddress.IPv4Network("192.168.1.0/24")],
        browse_fn=lambda timeout=2.0: entries,
        connect_fn=lambda h, p: h != "192.168.1.64",
        arp_fn=lambda: {
            "192.168.1.60": normalize_mac(BAR_MAC),
            "192.168.1.70": normalize_mac(BAR_MAC_2),
        },
    )
    assert [c.host for c in found] == ["192.168.1.60", "192.168.1.70"]
    assert all(c.confirmed for c in found)
    assert found[0].mac == normalize_mac(BAR_MAC)
    assert found[0].uuid == discovery.normalize_uuid(BAR_UUID)


def test_find_casts_rejects_private_ips_outside_allowed_subnets(monkeypatch):
    probed = []
    entries = [
        _entry(host="10.8.0.5", bar_uuid="11111111-1111-4111-8111-000000000001", name="VPN"),
        _entry(host="172.16.0.5", bar_uuid="22222222-2222-4222-8222-000000000002", name="Virtual"),
        _entry(host="192.168.1.60", bar_uuid=BAR_UUID, name="LAN"),
    ]
    found = find_casts(
        [ipaddress.IPv4Network("192.168.1.0/24")],
        browse_fn=lambda: entries,
        connect_fn=lambda h, p: probed.append((h, p)) or True,
        arp_fn=lambda: {"192.168.1.60": normalize_mac(BAR_MAC)},
    )
    assert probed == [("192.168.1.60", 8009)]
    assert [c.host for c in found] == ["192.168.1.60"]

    called = []
    assert (
        find_casts(
            [],
            browse_fn=lambda: called.append("browse") or entries,
            connect_fn=lambda h, p: called.append("connect") or True,
            arp_fn=lambda: called.append("arp") or {},
        )
        == []
    )
    assert called == []

    seen_call = {}

    def fake_find_casts(subnets, **kwargs):
        seen_call["subnets"] = list(subnets)
        seen_call["interfaces"] = kwargs.get("interfaces")
        return []

    monkeypatch.setattr(discovery, "find_casts", fake_find_casts)
    home = Home(
        Config(),
        local_ip_fn=lambda: "192.168.1.20",
        adapters_fn=lambda: [("192.168.1.20", 24), ("10.8.0.2", 24), ("172.16.0.1", 24)],
        find_tvs_fn=lambda subnets: [],
    )
    assert home.scan_casts() == []
    assert seen_call["subnets"] == [ipaddress.IPv4Network("192.168.1.0/24")]
    assert seen_call["interfaces"] == ["192.168.1.20"]


def test_find_casts_deduplicates_after_arp_and_keeps_confirmed_ip():
    entries = [
        _entry(host="192.168.1.60", bar_uuid=BAR_UUID, name="First"),
        _entry(host="192.168.1.61", bar_uuid=BAR_UUID.upper(), name="Second"),
        _entry(host="192.168.1.60", bar_uuid=BAR_UUID, name="FirstDup"),
    ]
    probed = []
    found = find_casts(
        [ipaddress.IPv4Network("192.168.1.0/24")],
        browse_fn=lambda: entries,
        connect_fn=lambda h, p: probed.append((h, p)) or True,
        arp_fn=lambda: {"192.168.1.61": normalize_mac(BAR_MAC)},
    )
    assert probed == [("192.168.1.60", 8009), ("192.168.1.61", 8009)]
    assert len(found) == 1
    assert found[0].host == "192.168.1.61"
    assert found[0].confirmed is True
    assert found[0].mac == normalize_mac(BAR_MAC)


def test_find_casts_marks_unconfirmed_when_arp_missing_or_unavailable():
    class NoArp(dict):
        available = False

    entries = [_entry()]
    subnets = [ipaddress.IPv4Network("192.168.1.0/24")]
    no_entry = find_casts(subnets, browse_fn=lambda timeout=2.0: entries, connect_fn=lambda h, p: True, arp_fn=dict)
    assert len(no_entry) == 1 and not no_entry[0].confirmed and no_entry[0].note_code == "cast_no_arp"

    no_table = find_casts(subnets, browse_fn=lambda timeout=2.0: entries, connect_fn=lambda h, p: True, arp_fn=NoArp)
    assert len(no_table) == 1 and not no_table[0].confirmed and no_table[0].note_code == "tv_arp_unavailable"


# --- browse_cast_mdns with fake zeroconf --------------------------------------------------------------------
def test_browse_cast_mdns_reads_info_and_closes(monkeypatch):
    import zeroconf

    events = []
    init_kwargs = []

    class FakeInfo:
        port = 8009
        properties = {b"id": BAR_UUID.encode(), b"fn": b"Soundbar", b"md": b"JBL Bar"}

        def parsed_scoped_addresses(self, version=None):
            return ["10.8.0.5", "192.168.1.60%eth0", "fe80::1", "192.168.1.60"]

    class FakeZc:
        def __init__(self, **kwargs):
            init_kwargs.append(kwargs)

        def get_service_info(self, service_type, name):
            return FakeInfo()

        def close(self):
            events.append("close")

    class FakeBrowser:
        def __init__(self, zc, service_type, listener):
            assert service_type == discovery.CAST_MDNS_TYPE
            listener.add_service(zc, service_type, "JBL._googlecast._tcp.local.")

        def cancel(self):
            events.append("cancel")

    monkeypatch.setattr(zeroconf, "Zeroconf", FakeZc)
    monkeypatch.setattr(zeroconf, "ServiceBrowser", FakeBrowser)
    entries = discovery.browse_cast_mdns(timeout=0, interfaces=["192.168.1.20"])
    assert entries == [
        {"host": "10.8.0.5", "port": 8009, "uuid": BAR_UUID, "name": "Soundbar", "model": "JBL Bar"},
        {"host": "192.168.1.60", "port": 8009, "uuid": BAR_UUID, "name": "Soundbar", "model": "JBL Bar"},
    ]
    assert init_kwargs == [{"interfaces": ["192.168.1.20"]}]
    assert events == ["cancel", "close"]


def test_browse_cast_mdns_cancels_real_service_browser_without_leaking_threads(monkeypatch):
    import asyncio

    import zeroconf
    from zeroconf import DNSCache

    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    created: list[zeroconf.ServiceBrowser] = []
    real_browser = zeroconf.ServiceBrowser

    class TrackingBrowser(real_browser):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    class FakeZc:
        def __init__(self, **kwargs):
            self.cache = DNSCache()
            self.done = False
            self.loop = loop
            self.listeners = []

        def async_add_listener(self, listener, question):
            self.listeners.append(listener)

        def async_remove_listener(self, listener):
            if listener in self.listeners:
                self.listeners.remove(listener)

        def async_send(self, *args, **kwargs):
            pass

        def add_listener(self, listener, question):
            self.async_add_listener(listener, question)

        def remove_listener(self, listener):
            self.async_remove_listener(listener)

        def check_service(self, *args, **kwargs):
            pass

        def send(self, *args, **kwargs):
            pass

        def get_service_info(self, service_type, name):
            return None

        def close(self):
            self.done = True

    monkeypatch.setattr(zeroconf, "Zeroconf", FakeZc)
    monkeypatch.setattr(zeroconf, "ServiceBrowser", TrackingBrowser)
    try:
        for _ in range(2):
            assert discovery.browse_cast_mdns(timeout=0) == []
        for browser in created:
            browser.join(timeout=1.0)
        assert len(created) == 2
        assert [b for b in created if b.is_alive()] == []
    finally:
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=1.0)
        loop.close()


def test_browse_cast_mdns_returns_empty_on_oserror(monkeypatch):
    import zeroconf

    def boom(**kwargs):
        raise OSError("multicast blocked")

    monkeypatch.setattr(zeroconf, "Zeroconf", boom)
    assert discovery.browse_cast_mdns(timeout=0) == []


# --- add_soundbar_to_config ---------------------------------------------------------------------------------
def test_add_soundbar_creates_and_preserves_config():
    cfg_path = config.config_file()
    bar = SoundbarConfig(id="bar", name="Living Bar", host="192.168.1.60", uuid=BAR_UUID, port=8009, mac=BAR_MAC)
    add_soundbar_to_config(bar)
    loaded = load_config()
    assert loaded.soundbars["bar"].uuid == str(uuid.UUID(BAR_UUID))
    assert loaded.soundbars["bar"].mac == BAR_MAC.lower()
    assert "port =" not in cfg_path.read_text(encoding="utf-8")

    # Non-default port is persisted too, keeping earlier sections intact.
    bar2 = SoundbarConfig(id="bar-2", name="Kitchen", host="192.168.1.61", uuid=BAR_UUID_2, port=8010, mac="")
    add_soundbar_to_config(bar2)
    loaded2 = load_config()
    assert set(loaded2.soundbars) == {"bar", "bar-2"}
    assert loaded2.soundbars["bar-2"].port == 8010


def test_add_soundbar_refuses_bad_id():
    with pytest.raises(ValueError):
        add_soundbar_to_config(SoundbarConfig(id="bad id", name="B", host="192.168.1.60", uuid=BAR_UUID))
    assert not config.config_file().exists()


# --- Home setup wizard & API --------------------------------------------------------------------------------
def _home(sightings=(), bars=None):
    return Home(
        Config(soundbars=bars or {}),
        local_ip_fn=lambda: "192.168.1.20",
        adapters_fn=list,
        find_tvs_fn=lambda subnets: [],
        find_casts_fn=lambda subnets: list(sightings),
    )


def _cast(
    host="192.168.1.60",
    bar_uuid=BAR_UUID,
    mac=BAR_MAC,
    confirmed=True,
    note_code="",
    name="Living Bar",
    model="JBL",
):
    return CastSighting(
        host,
        8009,
        discovery.normalize_uuid(bar_uuid),
        name,
        model,
        normalize_mac(mac),
        confirmed,
        "",
        note_code,
    )


def test_api_scan_and_add_cast():
    home = _home([_cast()])
    res = dispatch(home, "POST", "/api/setup/scan", {})
    assert res["tvs"] == []
    assert len(res["casts"]) == 1 and res["casts"][0]["cid"].startswith("s1.")
    cid = res["casts"][0]["cid"]
    added = dispatch(home, "POST", "/api/setup/cast", {"cid": cid, "name": "Саундбар"})
    assert added == {"id": "saundbar", "already": False}
    assert "saundbar" in home.bars and "saundbar" in load_config().soundbars
    assert home.book.hosts["saundbar"] == "192.168.1.60"
    # Second call with same candidate returns already=True.
    assert dispatch(home, "POST", "/api/setup/cast", {"cid": cid, "name": "Other"}) == {
        "id": "saundbar",
        "already": True,
    }


def test_setup_add_cast_rejects_stale_and_unconfirmed():
    home = _home([_cast(confirmed=False, note_code="cast_no_arp")])
    cid = home.setup_scan_casts()[0]["cid"]
    with pytest.raises(DeviceError) as e:
        home.setup_add_cast(cid, "Bar")
    assert e.value.code == "cast_no_arp"

    home.setup_scan_casts()  # new scan invalidates old cid
    with pytest.raises(DeviceError) as e:
        home.setup_add_cast(cid, "Bar")
    assert e.value.code == "search_stale"

    with pytest.raises(ApiError) as api_err:
        dispatch(home, "POST", "/api/setup/cast", {"cid": "bad"})
    assert api_err.value.status == 400 and api_err.value.code == "bad_cid"


def test_setup_add_cast_concurrent_same_uuid_writes_once(monkeypatch):
    home = _home([_cast()])
    cid = home.setup_scan_casts()[0]["cid"]
    real_add = config.add_soundbar_to_config
    started = threading.Event()
    calls = []

    def slow_add(bar_cfg):
        calls.append(bar_cfg.id)
        started.set()
        time.sleep(0.05)
        real_add(bar_cfg)

    monkeypatch.setattr(config, "add_soundbar_to_config", slow_add)
    results = []
    errors = []

    def worker(label):
        try:
            results.append(home.setup_add_cast(cid, label))
        except Exception as e:
            errors.append(e)

    t1 = threading.Thread(target=worker, args=("Bar A",))
    t2 = threading.Thread(target=worker, args=("Bar B",))
    t1.start()
    assert started.wait(5)
    t2.start()
    t1.join(5)
    t2.join(5)

    assert not errors
    assert len(calls) == 1
    assert sorted(r["already"] for r in results) == [False, True]
    assert len({r["id"] for r in results}) == 1
    assert len(home.bars) == 1
    assert len(load_config().soundbars) == 1


def test_setup_add_cast_normalizes_long_mdns_name_and_rejects_overlong_input():
    long_name = "  Very   Long   Living   Room   Soundbar   With   Subwoofer  "
    home = _home([_cast(name=long_name, model="Fallback Model")])
    cid = home.setup_scan_casts()[0]["cid"]
    added = dispatch(home, "POST", "/api/setup/cast", {"cid": cid, "name": ""})
    assert added["already"] is False
    saved = load_config().soundbars[added["id"]]
    assert saved.name == config.clean_name(long_name)
    assert len(saved.name) == 40

    long_model = "  Super   Ultra   Dolby   Atmos   Wireless   Soundbar   Model  "
    home2 = _home([_cast(host="192.168.1.61", bar_uuid=BAR_UUID_2, mac=BAR_MAC_2, name="", model=long_model)])
    cid2 = home2.setup_scan_casts()[0]["cid"]
    added2 = dispatch(home2, "POST", "/api/setup/cast", {"cid": cid2, "name": ""})
    saved2 = load_config().soundbars[added2["id"]]
    assert saved2.name == config.clean_name(long_model)
    assert len(saved2.name) == 40

    with pytest.raises(ApiError) as api_err:
        dispatch(home2, "POST", "/api/setup/cast", {"cid": cid2, "name": "x" * 41})
    assert api_err.value.status == 400 and api_err.value.code == "bad_name"

    page = (Path(__file__).resolve().parent.parent / "src" / "tvpult" / "static" / "index.html").read_text(
        encoding="utf-8"
    )
    assert "name: input.value.trim() || c.name" not in page


def test_cli_find_shows_cast_devices(monkeypatch, capsys):
    sightings = [_cast()]

    class FakeHome(Home):
        def __init__(self, cfg, **kw):
            super().__init__(
                cfg,
                local_ip_fn=lambda: "192.168.1.20",
                adapters_fn=list,
                find_tvs_fn=lambda s: [],
                find_casts_fn=lambda s: sightings,
            )

    use_lang("en")
    monkeypatch.setattr(cli, "Home", FakeHome)
    assert cli.main(["find"]) == 0
    out = capsys.readouterr().out
    assert "192.168.1.60" in out and "Living Bar" in out and "No Samsung TVs found" not in out


def test_cast_discovery_i18n_keys_exist():
    for lang in ("en", "ru"):
        d = strings(lang)
        for key in (
            "err.cast_no_arp",
            "cli.find.casts",
            "page.setup.cast_add",
            "page.setup.cast_added",
            "page.setup.cast_name_ph",
            "page.setup.cast_name_aria",
            "page.setup.cast_default",
            "page.setup.cast_failed",
        ):
            assert key in d, (lang, key)


def test_no_real_zeroconf_allowed_in_tests():
    import zeroconf

    with pytest.raises(AssertionError, match="real network"):
        zeroconf.Zeroconf()
