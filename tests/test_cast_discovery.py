"""#13: automatic Google Cast discovery via mDNS, ARP identity check, wizard setup and CLI listing."""

import uuid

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


def test_find_casts_marks_unconfirmed_when_arp_missing_or_unavailable():
    class NoArp(dict):
        available = False

    entries = [_entry()]
    no_entry = find_casts(browse_fn=lambda timeout=2.0: entries, connect_fn=lambda h, p: True, arp_fn=dict)
    assert len(no_entry) == 1 and not no_entry[0].confirmed and no_entry[0].note_code == "cast_no_arp"

    no_table = find_casts(browse_fn=lambda timeout=2.0: entries, connect_fn=lambda h, p: True, arp_fn=NoArp)
    assert len(no_table) == 1 and not no_table[0].confirmed and no_table[0].note_code == "tv_arp_unavailable"


# --- browse_cast_mdns with fake zeroconf --------------------------------------------------------------------
def test_browse_cast_mdns_reads_info_and_closes(monkeypatch):
    import zeroconf

    closed = []

    class FakeInfo:
        port = 8009
        properties = {b"id": BAR_UUID.encode(), b"fn": b"Soundbar", b"md": b"JBL Bar"}

        def parsed_scoped_addresses(self, version=None):
            return ["192.168.1.60%eth0", "fe80::1"]

    class FakeZc:
        def get_service_info(self, service_type, name):
            return FakeInfo()

        def close(self):
            closed.append(True)

    class FakeBrowser:
        def __init__(self, zc, service_type, listener):
            assert service_type == discovery.CAST_MDNS_TYPE
            listener.add_service(zc, service_type, "JBL._googlecast._tcp.local.")

    monkeypatch.setattr(zeroconf, "Zeroconf", FakeZc)
    monkeypatch.setattr(zeroconf, "ServiceBrowser", FakeBrowser)
    entries = discovery.browse_cast_mdns(timeout=0)
    assert entries == [{"host": "192.168.1.60", "port": 8009, "uuid": BAR_UUID, "name": "Soundbar", "model": "JBL Bar"}]
    assert closed == [True]


def test_browse_cast_mdns_returns_empty_on_oserror(monkeypatch):
    import zeroconf

    def boom():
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
        find_casts_fn=lambda: list(sightings),
    )


def _cast(host="192.168.1.60", bar_uuid=BAR_UUID, mac=BAR_MAC, confirmed=True, note_code=""):
    return CastSighting(
        host,
        8009,
        discovery.normalize_uuid(bar_uuid),
        "Living Bar",
        "JBL",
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


def test_cli_find_shows_cast_devices(monkeypatch, capsys):
    sightings = [_cast()]

    class FakeHome(Home):
        def __init__(self, cfg, **kw):
            super().__init__(
                cfg,
                local_ip_fn=lambda: "192.168.1.20",
                adapters_fn=list,
                find_tvs_fn=lambda s: [],
                find_casts_fn=lambda: sightings,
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
