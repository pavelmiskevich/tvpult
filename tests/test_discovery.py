"""Auto-discovery: identifiers, where to look, scanning, matching, address book, relocation, retries."""

import ipaddress
import json
import struct
import threading
from dataclasses import replace

import pytest

from tvpult import discovery
from tvpult.config import Config, SoundbarConfig, TvConfig
from tvpult.devices import CastSoundbar, DeviceError, Home, SamsungTv
from tvpult.discovery import (
    AddressBook,
    Found,
    Wanted,
    candidate_subnets,
    find_tvs,
    locate,
    normalize_mac,
    parse_arp,
)
from tvpult.server import ApiError, Presence, dispatch

real_read_arp = discovery.read_arp  # taken before conftest replaces the module's one

TV_A_MAC = "02:00:00:00:55:01"
TV_B_MAC = "02:00:00:00:32:01"
BAR_UUID = "6f1c2a3b-1d2e-4f50-8a6b-00000000ba01"
BAR_MAC = "02:00:00:00:BA:01"
N = ipaddress.IPv4Network


# --- identifiers -----------------------------------------------------------------
@pytest.mark.parametrize("raw", ["02:00:00:00:55:01", "02-00-00-00-55-01", "020000005501", " 02:00:00:00:55:01 "])
def test_normalize_mac_formats(raw):
    assert normalize_mac(raw) == "020000005501"


@pytest.mark.parametrize("raw", ["", None, "00:00:00:00:00:00", "02:00:00", "zz:zz:zz:zz:zz:zz", "02000000550111"])
def test_normalize_mac_rejects_junk(raw):
    assert normalize_mac(raw) == ""


def test_normalize_uuid():
    assert discovery.normalize_uuid("6F1C2A3B-1D2E-4F50-8A6B-00000000BA01") == "6f1c2a3b1d2e4f508a6b00000000ba01"


# --- what one device answers on the search port --------------------------------------
class _Answer:
    """One HTTP answer with a canned JSON body."""

    ok = True

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


class _WebService:
    """A fake http session answering every GET with the canned JSON of that host —
    #58: not every service on a search port is a TV or a Cast device."""

    def __init__(self, by_host):
        self.by_host = by_host

    def get(self, url, timeout=None):
        host = url.split("//", 1)[1].split(":", 1)[0]
        return _Answer(self.by_host[host])


@pytest.mark.parametrize(
    "answer",
    [
        {"device": None},  # "device": null
        {"device": "not a device"},
        {"device": 7},
        {"device": []},
        [{"device": {"wifiMac": TV_A_MAC}}],  # JSON array instead of an object
        None,  # body "null"
        {"device": {"wifiMac": {"a": 1}}},  # a field that isn't a string
        {"device": {"wifiMac": [TV_A_MAC], "model": {"y": 1}}},
    ],
)
def test_identify_tv_skips_unexpected_answer(answer):
    # #58: a correct JSON answer of another shape must skip the host, not raise out of the search
    assert discovery.identify_tv("192.0.2.1", http=_WebService({"192.0.2.1": answer})) is None


@pytest.mark.parametrize(
    "answer",
    [
        [],  # JSON array instead of an object
        [{"ssdp_udn": BAR_UUID}],
        None,  # body "null"
        {"ssdp_udn": {"a": 1}},  # a field that isn't a string
        {"ssdp_udn": 7},
        {"ssdp_udn": ["x"]},
    ],
)
def test_identify_cast_skips_unexpected_answer(answer):
    assert discovery.identify_cast("192.0.2.2", http=_WebService({"192.0.2.2": answer})) is None


def test_identify_tv_reads_a_wellformed_answer():
    http = _WebService(
        {
            "192.0.2.1": {
                "device": {
                    "wifiMac": TV_A_MAC,
                    "modelName": "QE55Q70A",
                    "name": "Living TV",
                    "model": "22_PONTUSM_QTV",
                    "networkType": "wired",
                }
            }
        }
    )
    assert discovery.identify_tv("192.0.2.1", http=http) == {
        "mac": normalize_mac(TV_A_MAC),
        "model": "QE55Q70A",
        "name": "Living TV",
        "year": 2022,
        "wired": True,
    }


def test_identify_cast_reads_a_wellformed_answer():
    http = _WebService({"192.0.2.2": {"ssdp_udn": BAR_UUID, "name": "Bar"}})
    assert discovery.identify_cast("192.0.2.2", http=http) == discovery.normalize_uuid(BAR_UUID)


def test_find_tvs_skips_a_host_with_unexpected_answer_and_keeps_searching():
    # criterion of #58: the broken answer of the first node is skipped, the healthy TV is still found
    http = _WebService({"192.0.2.1": {"device": None}, "192.0.2.2": {"device": {"wifiMac": TV_A_MAC}}})
    found = find_tvs(
        [N("192.0.2.0/24")],
        scan_fn=lambda s, p: [("192.0.2.1", 8001), ("192.0.2.2", 8001)],
        identify_tv_fn=lambda h: discovery.identify_tv(h, http=http),
        arp_fn=lambda: {"192.0.2.2": normalize_mac(TV_A_MAC)},
    )
    assert [t.host for t in found] == ["192.0.2.2"]
    assert found[0].mac == normalize_mac(TV_A_MAC) and found[0].confirmed


# --- #93: a field of the wrong type must not reach the wizard's card as Python text ---------------
def test_identify_tv_keeps_a_device_whose_name_is_not_a_string():
    # the Wi-Fi MAC is real, so this is a TV and it stays in the list; only the two text fields are
    # containers, which str() turned into "['QE55Q70A']" and "{'room': 'Living'}" on the card
    http = _WebService(
        {
            "192.0.2.1": {
                "device": {
                    "wifiMac": TV_A_MAC,
                    "modelName": ["QE55Q70A"],
                    "name": {"room": "Living"},
                    "model": "22_PONTUSM_QTV",
                }
            }
        }
    )
    assert discovery.identify_tv("192.0.2.1", http=http) == {
        "mac": normalize_mac(TV_A_MAC),
        "model": "",  # an unusable optional field: the default, not a repr of the container
        "name": "",
        "year": 2022,
        "wired": False,
    }


@pytest.mark.parametrize("junk", [None, 7, True, ["x"], {"a": 1}])
def test_identify_tv_text_fields_accept_only_strings(junk):
    # "name": null used to read as the word "None" on the card; a number or a flag reads as its digits
    http = _WebService({"192.0.2.1": {"device": {"wifiMac": TV_A_MAC, "name": junk, "modelName": junk}}})
    got = discovery.identify_tv("192.0.2.1", http=http)
    assert got is not None and got["name"] == "" and got["model"] == ""


def test_find_tvs_keeps_a_tv_with_an_unusable_name_alongside_a_normal_one():
    # criterion: the device whose answer fails the type check is skipped field by field, not host by host —
    # the healthy TV next to it stays listed, and so does the half-broken one, with an empty name
    http = _WebService(
        {
            "192.0.2.1": {"device": {"wifiMac": TV_A_MAC, "name": ["oops"], "modelName": "QE55Q70A"}},
            "192.0.2.2": {"device": {"wifiMac": TV_B_MAC, "name": "Kitchen TV", "modelName": "QE43Q60A"}},
        }
    )
    found = find_tvs(
        [N("192.0.2.0/24")],
        scan_fn=lambda s, p: [("192.0.2.1", 8001), ("192.0.2.2", 8001)],
        identify_tv_fn=lambda h: discovery.identify_tv(h, http=http),
        arp_fn=lambda: {"192.0.2.1": normalize_mac(TV_A_MAC), "192.0.2.2": normalize_mac(TV_B_MAC)},
    )
    assert [(t.name, t.model, t.confirmed) for t in found] == [
        ("", "QE55Q70A", True),
        ("Kitchen TV", "QE43Q60A", True),
    ]


def test_locate_skips_a_cast_host_with_unexpected_answer_and_keeps_searching():
    http = _WebService({"192.0.2.5": [], "192.0.2.6": {"ssdp_udn": BAR_UUID}})
    found = locate(
        WANTED,
        [N("192.0.2.0/24")],
        scan_fn=lambda s, p: [("192.0.2.5", 8009), ("192.0.2.6", 8009)],
        identify_tv_fn=lambda h: None,
        identify_cast_fn=lambda h: discovery.identify_cast(h, http=http),
        arp_fn=lambda: {"192.0.2.6": normalize_mac(BAR_MAC)},
    )
    assert found == {"bar": Found("192.0.2.6", "uuid")}


# --- where to look ------------------------------------------------------------------
def test_candidate_subnets_local_first_then_known_hosts():
    nets = candidate_subnets(["192.168.1.20"], ["192.168.1.50", "192.168.2.40"])
    assert nets == [N("192.168.1.0/24"), N("192.168.2.0/24")]


def test_candidate_subnets_never_public_loopback_linklocal_or_cgnat():
    nets = candidate_subnets(["8.8.8.8", "127.0.0.1", "169.254.3.4", "100.118.198.62", None, "junk"], [])
    assert nets == []


def test_candidate_subnets_extra_only_private_and_small():
    nets = candidate_subnets([], [], ["192.168.5.0/24", "10.0.0.0/8", "1.2.3.0/24", "nonsense", "192.168.6.0/25"])
    assert nets == [N("192.168.5.0/24"), N("192.168.6.0/25")]


def test_candidate_subnets_capped():
    hosts = [f"192.168.{i}.1" for i in range(10)]
    assert len(candidate_subnets([], hosts)) == discovery.MAX_SUBNETS


def test_default_local_ip_is_private_or_none():
    ip = discovery.default_local_ip()
    assert ip is None or ipaddress.IPv4Address(ip)


# --- scanning -----------------------------------------------------------------------------
def test_scan_only_probes_given_subnets_and_ports():
    probed = []

    def fake_connect(host, port):
        probed.append((host, port))
        return (host, port) in {("192.168.2.50", 8001), ("192.168.2.60", 8009)}

    hits = discovery.scan([N("192.168.2.0/24")], (8001, 8009), connect=fake_connect, workers=8)
    assert sorted(hits) == [("192.168.2.50", 8001), ("192.168.2.60", 8009)]
    assert len(probed) == 254 * 2
    assert all(h.startswith("192.168.2.") and p in (8001, 8009) for h, p in probed)
    assert ("192.168.2.0", 8001) not in probed and ("192.168.2.255", 8001) not in probed


def test_scan_nothing_to_do():
    assert discovery.scan([], (8001,)) == []


# --- ARP ----------------------------------------------------------------------------------------
WINDOWS_ARP = """
Interface: 192.168.1.20 --- 0x9
  Internet Address      Physical Address      Type
  192.168.1.1           02-00-00-00-a9-20     dynamic
  192.168.1.60          02-00-00-00-ba-01     dynamic
  192.168.1.255         ff-ff-ff-ff-ff-ff     static
  224.0.0.22            01-00-5e-00-00-16     static
"""
LINUX_ARP = """
? (192.168.2.60) at 02:00:00:00:ba:01 [ether] on wlan0
router.lan (192.168.2.1) at 02:00:00:00:a9:20 [ether] on wlan0
? (192.168.2.77) at <incomplete> on wlan0
"""


MACOS_ARP = """
? (192.168.1.1) at 8c:79:f5:a:1b:2c on en0 ifscope [ethernet]
? (192.168.1.30) at aa:bb:cc:dd:ee:ff on en0 ifscope [ethernet]
? (192.168.1.40) at 0:1c:42:0:0:8 on en0 ifscope [ethernet]
? (192.168.1.41) at (incomplete) on en0 ifscope [ethernet]
? (192.168.1.255) at ff:ff:ff:ff:ff:ff on en0 ifscope [ethernet]
? (224.0.0.251) at 1:0:5e:0:0:fb on en0 ifscope permanent [ethernet]
"""
IP_NEIGH = """
192.168.2.1 dev wlan0 lladdr 02:00:00:00:a9:20 REACHABLE
192.168.2.60 dev wlan0 lladdr 02:00:00:00:ba:01 STALE
192.168.2.77 dev wlan0 FAILED
fe80::1 dev wlan0 lladdr 02:00:00:00:a9:20 router STALE
"""
PROC_NET_ARP = """IP address       HW type     Flags       HW address            Mask     Device
192.168.2.1      0x1         0x2         02:00:00:00:a9:20     *        wlan0
192.168.2.77     0x1         0x0         00:00:00:00:00:00     *        wlan0
192.168.2.60     0x1         0x2         02:00:00:00:ba:01     *        wlan0
"""


def test_parse_arp_windows():
    t = parse_arp(WINDOWS_ARP)
    assert t["192.168.1.60"] == "02000000ba01"
    assert "ffffffffffff" not in t.values() and "01005e000016" not in t.values()


def test_parse_arp_unix():
    t = parse_arp(LINUX_ARP)
    assert t == {"192.168.2.60": "02000000ba01", "192.168.2.1": "02000000a920"}


def test_parse_arp_macos_short_octets():
    # #28: macOS drops leading zeros; one TV in three has such an octet
    t = parse_arp(MACOS_ARP)
    assert t == {"192.168.1.1": "8c79f50a1b2c", "192.168.1.30": "aabbccddeeff", "192.168.1.40": "001c42000008"}


def test_parse_ip_neigh_and_proc_net_arp():
    want = {"192.168.2.60": "02000000ba01", "192.168.2.1": "02000000a920"}
    assert parse_arp(IP_NEIGH) == want  # the IPv6 line and the FAILED one are skipped
    assert parse_arp(PROC_NET_ARP) == want  # an incomplete entry has an all-zero MAC


def test_normalize_mac_pads_short_octets():
    assert normalize_mac("8c:79:f5:a:1b:2c") == normalize_mac("8C-79-F5-0A-1B-2C") == "8c79f50a1b2c"
    assert normalize_mac("8c:79:f5:a:1b") == "" and normalize_mac("8c:79:f5:abc:1b:2c") == ""


def test_one_mac_at_two_addresses_keeps_both():
    # #29: a device that moved keeps its old entry for a while; Windows lists the lower address first
    t = parse_arp("  192.168.1.20   02-00-00-00-55-01   dynamic\n  192.168.1.77   02-00-00-00-55-01   dynamic")
    assert t == {"192.168.1.20": "020000005501", "192.168.1.77": "020000005501"}


# --- reading the table on this system ------------------------------------------------------------
def _sources(monkeypatch, *outputs):
    def reader(out):
        def read():
            if isinstance(out, Exception):
                raise out
            return out

        return read

    monkeypatch.setattr(discovery, "_arp_sources", lambda: [(f"src{i}", reader(o)) for i, o in enumerate(outputs)])


def test_read_arp_takes_the_first_source_that_works(monkeypatch):
    _sources(monkeypatch, FileNotFoundError("/proc/net/arp"), OSError("ip exited with 1"), LINUX_ARP)
    t = real_read_arp()
    assert t.available and t["192.168.2.60"] == "02000000ba01"


def test_read_arp_says_when_nothing_works(monkeypatch, caplog):
    # #28: a Linux machine without net-tools used to look like "no ARP entry" for every TV
    monkeypatch.setattr(discovery, "_arp_warned", False)
    _sources(monkeypatch, FileNotFoundError("x"), FileNotFoundError("ip"), FileNotFoundError("arp"))
    t = real_read_arp()
    assert t == {} and t.available is False
    assert "can't read the ARP table" in caplog.text
    found = find_tvs(
        [N("192.168.1.0/24")],
        scan_fn=lambda s, p: [("192.168.1.50", 8001)],
        identify_tv_fn=lambda h: {"mac": normalize_mac(TV_A_MAC), "model": "", "name": "", "year": None},
        arp_fn=lambda: t,
    )
    assert not found[0].confirmed and found[0].note_code == "tv_arp_unavailable"


def test_arp_sources_per_system(monkeypatch):
    monkeypatch.setattr(discovery.sys, "platform", "win32")
    assert [n for n, _ in discovery._arp_sources()] == ["arp -a"]
    monkeypatch.setattr(discovery.sys, "platform", "linux")
    assert [n for n, _ in discovery._arp_sources()] == ["/proc/net/arp", "ip neigh", "arp -an"]


# --- matching ------------------------------------------------------------------------------------
WANTED = [
    Wanted("tv_a", "tv", mac=TV_A_MAC),
    Wanted("tv_b", "tv", mac=TV_B_MAC),
    Wanted("bar", "cast", mac=BAR_MAC, uuid=BAR_UUID),
]


def _honest_arp(tvs, casts):
    """An ARP table that agrees with what the devices say about themselves (ip -> mac)."""
    arp = {host: normalize_mac(mac) for host, mac in tvs.items()}
    arp.update({host: normalize_mac(BAR_MAC) for host, u in casts.items() if u == BAR_UUID})
    return arp


def _locate(open_ports, tvs, casts, arp=None, hints=None, slow=()):
    table = _honest_arp(tvs, casts) if arp is None else arp
    return locate(
        WANTED,
        [N("192.168.2.0/24")],
        hints=hints,
        scan_fn=lambda subnets, ports: open_ports,
        slow_connect=lambda h, p: (h, p) in slow,
        identify_tv_fn=lambda h: {"mac": normalize_mac(tvs[h])} if h in tvs else None,
        identify_cast_fn=lambda h: discovery.normalize_uuid(casts.get(h)) or None,
        arp_fn=lambda: table,
    )


def test_locate_matches_tvs_by_mac_even_when_addresses_swapped():
    found = _locate(
        [("192.168.2.50", 8001), ("192.168.2.51", 8001)], {"192.168.2.50": TV_B_MAC, "192.168.2.51": TV_A_MAC}, {}
    )
    assert found["tv_a"] == Found("192.168.2.51", "mac")
    assert found["tv_b"] == Found("192.168.2.50", "mac")


def test_locate_ignores_foreign_tv_and_unanswering_hosts():
    found = _locate([("192.168.2.30", 8001), ("192.168.2.31", 8001)], {"192.168.2.30": "11:22:33:44:55:66"}, {})
    assert found == {}


def test_locate_cast_by_uuid():
    found = _locate([("192.168.2.60", 8009)], {}, {"192.168.2.60": BAR_UUID})
    assert found == {"bar": Found("192.168.2.60", "uuid")}


def test_locate_cast_falls_back_to_arp_only_for_a_cast_host():
    arp = {"192.168.2.60": normalize_mac(BAR_MAC)}
    # uuid endpoint silent, but ARP says our MAC is there and 8009 is open there -> accept
    assert _locate([("192.168.2.60", 8009)], {}, {}, arp) == {"bar": Found("192.168.2.60", "arp")}
    # ARP points at a host without Cast -> reject
    assert _locate([("192.168.2.11", 8009)], {}, {}, arp) == {}


def test_locate_other_cast_device_is_not_our_bar():
    found = _locate([("192.168.2.60", 8009)], {}, {"192.168.2.60": "ffffffff-0000-0000-0000-000000000000"})
    assert found == {}


def test_locate_retries_last_address_slowly_when_fast_scan_missed_it():
    # the fast scan missed the sleepy living-room TV at its old address; the slow retry finds it
    found = _locate([], {"192.168.1.50": TV_A_MAC}, {}, hints={"tv_a": "192.168.1.50"}, slow={("192.168.1.50", 8001)})
    assert found == {"tv_a": Found("192.168.1.50", "mac")}


def test_locate_slow_retry_still_checks_identity():
    found = _locate([], {"192.168.1.50": TV_B_MAC}, {}, hints={"tv_a": "192.168.1.50"}, slow={("192.168.1.50", 8001)})
    assert found == {"tv_b": Found("192.168.1.50", "mac")}  # it's the bedroom TV now — not the living-room TV


def test_locate_slow_retry_runs_alongside_scan_without_duplicates():
    identified = []

    def ident(h):
        identified.append(h)
        return {"mac": normalize_mac(TV_A_MAC)}

    found = locate(
        WANTED,
        [],
        hints={"tv_a": "192.168.2.51"},
        scan_fn=lambda s, p: [("192.168.2.51", 8001)],
        slow_connect=lambda h, p: True,  # the slow retry also sees it
        identify_tv_fn=ident,
        identify_cast_fn=lambda h: None,
        arp_fn=lambda: {"192.168.2.51": normalize_mac(TV_A_MAC)},
    )
    assert found == {"tv_a": Found("192.168.2.51", "mac")}
    assert identified == ["192.168.2.51"]  # asked once, not twice


def test_locate_slow_retry_overlaps_scan_in_time():
    import threading

    started = threading.Event()

    def slow_scan(s, p):
        assert started.wait(2), "slow retry did not start while the scan was running"
        return []

    locate(
        WANTED,
        [],
        hints={"tv_a": "192.168.2.51"},
        scan_fn=slow_scan,
        slow_connect=lambda h, p: started.set() or False,
        identify_tv_fn=lambda h: None,
        identify_cast_fn=lambda h: None,
        arp_fn=dict,
    )


# --- address book ------------------------------------------------------------------------------
def test_address_book_roundtrip(tmp_path):
    book = AddressBook(tmp_path / "a.json", {"tv_a": "192.168.2.51"})
    book.mark_scanned()
    book.save()
    again = AddressBook.load(tmp_path / "a.json")
    assert again.hosts == {"tv_a": "192.168.2.51"} and again.scanned_at == pytest.approx(book.scanned_at)


@pytest.mark.parametrize("content", ["not json", '{"hosts": {"tv_a": "evil.example"}}', '["list"]', ""])
def test_address_book_rejects_corrupt_or_non_ip(tmp_path, content):
    path = tmp_path / "a.json"
    path.write_text(content, encoding="utf-8")
    assert AddressBook.load(path).hosts == {}


def test_address_book_missing_file(tmp_path):
    assert AddressBook.load(tmp_path / "nope.json").hosts == {}


# --- identity checks on devices ------------------------------------------------------------------
def _tv(mac=TV_A_MAC, host="192.168.1.50", arp_mac=TV_A_MAC, lan_mac=""):
    tv = SamsungTv(TvConfig(id="tv_a", name="Living room", host=host, mac=mac, lan_mac=lan_mac))
    tv._arp_fn = lambda: {host: normalize_mac(arp_mac)} if arp_mac else {}
    return tv


def test_tv_identity_ok(monkeypatch):
    tv = _tv()
    monkeypatch.setattr("tvpult.devices._port_open", lambda h, p, timeout=1.0: True)
    calls = []
    tv.info = lambda: calls.append(1) or {"wifiMac": TV_A_MAC}
    assert tv.online() and tv.online()
    assert len(calls) == 1  # identity cached
    assert not tv.wrong_device


def test_tv_wrong_device_at_address(monkeypatch):
    tv = _tv()
    monkeypatch.setattr("tvpult.devices._port_open", lambda h, p, timeout=1.0: True)
    tv.info = lambda: {"wifiMac": TV_B_MAC}  # the bedroom TV now has the living-room TV's old address
    assert not tv.online()
    assert tv.wrong_device
    with pytest.raises(DeviceError, match="another device"):
        tv.send_keys(["ok"])


def test_tv_without_configured_mac_is_not_trusted(monkeypatch):
    # #55: the old rule "no MAC: nothing to check, so allowed" is closed — without a confirmation
    # an open port alone must not open the device; the reason is visible in the status.
    tv = _tv(mac="")
    monkeypatch.setattr("tvpult.devices._port_open", lambda h, p, timeout=1.0: True)
    tv.info = lambda: {"wifiMac": TV_B_MAC}
    assert not tv.online() and not tv.wrong_device
    assert tv.status()["identity"] == "tv_mac_missing"


def test_tv_status_marks_wrong_device(monkeypatch):
    tv = _tv()
    monkeypatch.setattr("tvpult.devices._port_open", lambda h, p, timeout=1.0: True)
    tv.info = lambda: {"wifiMac": TV_B_MAC, "PowerState": "on"}
    st = tv.status()
    assert st["online"] is False and st["wrong_device"] is True


def test_set_host_resets_connection_and_caches(monkeypatch):
    tv = _tv()
    closed = []
    tv._ws = type("WS", (), {"close": lambda self: closed.append(1)})()
    tv._apps, tv._identity.host = [{"alias": "x"}], "192.168.1.50"
    tv.set_host("192.168.2.51")
    assert tv.host == "192.168.2.51" and tv._ws is None and closed == [1]
    assert tv._apps is None and tv._identity.host is None


def test_bar_identity(monkeypatch):
    bar = CastSoundbar(SoundbarConfig(id="bar", name="JBL", host="192.168.1.60", uuid=BAR_UUID))
    bar._arp_fn = dict
    monkeypatch.setattr("tvpult.devices._port_open", lambda h, p, timeout=1.0: True)
    monkeypatch.setattr(discovery, "identify_cast", lambda h, http=None: "0" * 32)
    assert not bar.online() and bar.wrong_device
    monkeypatch.setattr(discovery, "identify_cast", lambda h, http=None: discovery.normalize_uuid(BAR_UUID))
    bar._identity.reset()
    assert bar.online() and not bar.wrong_device


def test_wol_targets_include_tv_and_laptop_networks(monkeypatch):
    tv = _tv(host="192.168.1.50")
    monkeypatch.setattr(discovery, "default_local_ip", lambda: "192.168.2.25")
    assert tv.wol_targets() == ("192.168.1.255", "192.168.2.255", "255.255.255.255")


# --- relocation in Home --------------------------------------------------------------------------
def _config():
    return Config(
        tvs={
            "tv_a": TvConfig(id="tv_a", name="Living room", host="192.168.1.50", mac=TV_A_MAC),
            "tv_b": TvConfig(id="tv_b", name="Bedroom", host="192.168.1.51", mac=TV_B_MAC),
        },
        soundbars={"bar": SoundbarConfig(id="bar", name="JBL", host="192.168.1.60", uuid=BAR_UUID, mac=BAR_MAC)},
    )


def test_home_uses_remembered_addresses(tmp_path):
    (tmp_path / "a.json").write_text(json.dumps({"hosts": {"tv_a": "192.168.2.51"}}), encoding="utf-8")
    home = Home(_config(), book_path=tmp_path / "a.json")
    assert home.tv("tv_a").host == "192.168.2.51"
    assert home.tv("tv_b").host == "192.168.1.51"  # not remembered: from devices.toml


def test_relocate_moves_devices_saves_and_rate_limits(tmp_path):
    calls = []

    def fake_locate(wanted, subnets, hints=None):
        calls.append((list(wanted), list(subnets), hints))
        return {"tv_a": Found("192.168.2.51", "mac"), "bar": Found("192.168.2.60", "uuid")}

    home = Home(_config(), book_path=tmp_path / "a.json", locate_fn=fake_locate, local_ip_fn=lambda: "192.168.2.25")
    found = home.relocate()
    assert set(found) == {"tv_a", "bar"}
    assert home.tv("tv_a").host == "192.168.2.51" and home.bar().host == "192.168.2.60"
    assert home.tv("tv_b").host == "192.168.1.51"  # not found (off): left where it was
    wanted, subnets, hints = calls[0]
    assert hints == {"tv_a": "192.168.1.50", "tv_b": "192.168.1.51", "bar": "192.168.1.60"}
    assert {w.id for w in wanted} == {"tv_a", "tv_b", "bar"}
    assert subnets[0] == N("192.168.2.0/24")  # the laptop's network first
    saved = json.loads((tmp_path / "a.json").read_text(encoding="utf-8"))
    assert saved["hosts"] == {"tv_a": "192.168.2.51", "bar": "192.168.2.60"}

    assert home.relocate() == {} and len(calls) == 1  # rate-limited
    home.relocate(force=True)
    assert len(calls) == 2


def test_relocate_rate_limit_shared_through_address_book(tmp_path):
    calls = []

    def fake(w, s, hints=None):
        calls.append(1)
        return {}

    Home(_config(), book_path=tmp_path / "a.json", locate_fn=fake).relocate()
    Home(_config(), book_path=tmp_path / "a.json", locate_fn=fake).relocate()  # another process, a moment later
    assert len(calls) == 1


def test_relocate_unchanged_host_keeps_connection(tmp_path):
    home = Home(
        _config(),
        book_path=tmp_path / "a.json",
        locate_fn=lambda w, s, hints=None: {"tv_a": Found("192.168.1.50", "mac")},
    )
    tv = home.tv("tv_a")
    sentinel = object()
    tv._ws = sentinel
    home.relocate()
    assert tv._ws is sentinel


def test_ensure_searches_once_when_unreachable(tmp_path, monkeypatch):
    home = Home(
        _config(),
        book_path=tmp_path / "a.json",
        locate_fn=lambda w, s, hints=None: {"tv_a": Found("192.168.2.51", "mac")},
    )
    tv = home.tv("tv_a")
    monkeypatch.setattr(SamsungTv, "online", lambda self: self.host == "192.168.2.51")
    assert home.ensure(tv) and tv.host == "192.168.2.51"


# --- a soundbar on a configured port (#59) ---------------------------------------------------------
def _bar_wanted(port):
    return [Wanted("bar", "cast", mac=BAR_MAC, uuid=BAR_UUID, port=port)]


def test_locate_scans_the_configured_cast_port_too():
    asked = []

    def scan_fn(subnets, ports):
        asked.append(tuple(ports))
        return []

    locate(
        _bar_wanted(9009),
        [N("192.0.2.0/24")],
        scan_fn=scan_fn,
        slow_connect=lambda h, p: False,
        identify_tv_fn=lambda h: None,
        identify_cast_fn=lambda h: None,
        arp_fn=dict,
    )
    assert {8001, 8009, 9009} <= set(asked[0])


def test_locate_scans_only_default_ports_for_default_config():
    asked = []

    def scan_fn(subnets, ports):
        asked.append(tuple(ports))
        return []

    locate(
        WANTED,
        [N("192.0.2.0/24")],
        scan_fn=scan_fn,
        slow_connect=lambda h, p: False,
        identify_tv_fn=lambda h: None,
        identify_cast_fn=lambda h: None,
        arp_fn=dict,
    )
    assert set(asked[0]) == {8001, 8009}  # nothing extra gets probed when no port is configured


def test_locate_finds_soundbar_that_moved_with_nondefault_port():
    new = "192.0.2.61"  # a fresh address after the move; no hint yet

    def scan_fn(subnets, ports):  # the bar answers only where it was configured
        return [(new, 9009)] if 9009 in ports else []

    found = locate(
        _bar_wanted(9009),
        [N("192.0.2.0/24")],
        scan_fn=scan_fn,
        slow_connect=lambda h, p: False,
        identify_tv_fn=lambda h: None,
        identify_cast_fn=lambda h: discovery.normalize_uuid(BAR_UUID) if h == new else None,
        arp_fn=lambda: {new: normalize_mac(BAR_MAC)},
    )
    assert found == {"bar": Found(new, "uuid")}


def test_locate_still_finds_soundbar_on_default_port():
    # regression insurance for #59: the same move with the default port — green before and after
    def scan_fn(subnets, ports):
        return [("192.0.2.60", 8009)] if 8009 in ports else []

    bar = [Wanted("bar", "cast", mac=BAR_MAC, uuid=BAR_UUID)]
    found = locate(
        bar,
        [N("192.0.2.0/24")],
        scan_fn=scan_fn,
        slow_connect=lambda h, p: False,
        identify_tv_fn=lambda h: None,
        identify_cast_fn=lambda h: discovery.normalize_uuid(BAR_UUID),
        arp_fn=lambda: {"192.0.2.60": normalize_mac(BAR_MAC)},
    )
    assert found == {"bar": Found("192.0.2.60", "uuid")}


def test_locate_retry_at_hint_uses_configured_port():
    old = "192.0.2.60"
    calls = []

    def slow_connect(h, p):
        calls.append((h, p))
        return (h, p) == (old, 9009)

    found = locate(
        _bar_wanted(9009),
        [],
        hints={"bar": old},
        scan_fn=lambda s, p: [],
        slow_connect=slow_connect,
        identify_tv_fn=lambda h: None,
        identify_cast_fn=lambda h: discovery.normalize_uuid(BAR_UUID),
        arp_fn=lambda: {old: normalize_mac(BAR_MAC)},
    )
    assert found == {"bar": Found(old, "uuid")}
    assert calls == [(old, 9009)]  # the slow retry knocks on the configured port, not 8009


def test_locate_arp_only_fallback_requires_the_configured_port():
    # the ARP MAC shows at a host open on 8009, but our bar lives on 9009: not proof it is ours
    arp = {"192.0.2.62": normalize_mac(BAR_MAC)}
    found = locate(
        _bar_wanted(9009),
        [],
        scan_fn=lambda s, p: [("192.0.2.62", 8009)],
        slow_connect=lambda h, p: False,
        identify_tv_fn=lambda h: None,
        identify_cast_fn=lambda h: None,  # the info endpoint stays silent: only ARP could point at it
        arp_fn=lambda: arp,
    )
    assert found == {}


def test_locate_uuid_match_needs_the_configured_port_open():
    # #91: the UUID is our bar and ARP agrees, but 9009 — the port control dials — stays closed and
    # only 8009 answered. "Found" over a dead control port means a device that never works; the ARP
    # fallback already refuses this, the UUID branch must too.
    found = locate(
        _bar_wanted(9009),
        [N("192.0.2.0/24")],
        scan_fn=lambda s, p: [("192.0.2.63", 8009)],
        slow_connect=lambda h, p: False,
        identify_tv_fn=lambda h: None,
        identify_cast_fn=lambda h: discovery.normalize_uuid(BAR_UUID),
        arp_fn=lambda: {"192.0.2.63": normalize_mac(BAR_MAC)},
    )
    assert found == {}


def test_locate_uuid_match_on_the_configured_port_is_kept():
    # and when that very port answers, the same answer is our bar at a working address
    found = locate(
        _bar_wanted(9009),
        [N("192.0.2.0/24")],
        scan_fn=lambda s, p: [("192.0.2.63", 9009)],
        slow_connect=lambda h, p: False,
        identify_tv_fn=lambda h: None,
        identify_cast_fn=lambda h: discovery.normalize_uuid(BAR_UUID),
        arp_fn=lambda: {"192.0.2.63": normalize_mac(BAR_MAC)},
    )
    assert found == {"bar": Found("192.0.2.63", "uuid")}


def test_home_wanted_carries_the_soundbar_port(tmp_path):
    cfg = _config()
    cfg.soundbars["bar"] = replace(cfg.soundbars["bar"], port=9009)
    home = Home(cfg, book_path=tmp_path / "a.json")
    assert {w.id: w.control_port() for w in home._wanted()} == {"tv_a": 8001, "tv_b": 8001, "bar": 9009}


# --- server retries after relocation ---------------------------------------------------------------
class MovingTv:
    """Fails until it has been 'found' at its new address."""

    def __init__(self):
        self.moved = False
        self.sent = []

    def online(self):
        return self.moved

    def send_keys(self, keys):
        if not self.moved:
            raise DeviceError("off or unreachable")
        self.sent.append(keys)
        return keys

    def power_on(self):
        raise DeviceError("cannot")


class MovingHome:
    def __init__(self, finds=True):
        self.t = MovingTv()
        self.finds = finds
        self.relocations = 0

    def tv(self, i):
        if i != "tv_a":
            raise DeviceError("no TV")
        return self.t

    def relocate(self, force=False):
        self.relocations += 1
        if self.finds:
            self.t.moved = True
            return {"tv_a": Found("192.168.2.51", "mac")}
        return {}


def test_dispatch_retries_after_device_found_elsewhere():
    home = MovingHome()
    assert dispatch(home, "POST", "/api/tv/tv_a/key", {"keys": ["ok"]}) == {"sent": ["ok"]}
    assert home.relocations == 1


def test_dispatch_reports_when_not_found():
    home = MovingHome(finds=False)
    with pytest.raises(ApiError) as e:
        dispatch(home, "POST", "/api/tv/tv_a/key", {"keys": ["ok"]})
    assert e.value.status == 409 and home.relocations == 1


def test_dispatch_power_never_searches():
    home = MovingHome()
    with pytest.raises(ApiError):
        dispatch(home, "POST", "/api/tv/tv_a/power", {"on": True})
    assert home.relocations == 0


def test_dispatch_unknown_device_never_searches():
    home = MovingHome()
    with pytest.raises(ApiError) as e:
        dispatch(home, "POST", "/api/tv/tv99/key", {"keys": ["ok"]})
    assert e.value.status == 409 and home.relocations == 0


# --- presence (desktop-shortcut mode) -----------------------------------------------------------------
class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


CID = "0123456789abcdef0123456789abcdef"


def test_presence_disabled_never_exits():
    c = Clock()
    p = Presence(idle_exit=False, clock=c)
    c.t += 10_000
    assert not p.should_exit()


def test_presence_exits_after_last_page_closes_with_grace():
    c = Clock()
    p = Presence(idle_exit=True, grace=8, clock=c)
    p.hello(CID)
    assert not p.should_exit()
    assert p.bye(CID)
    c.t += 5
    assert not p.should_exit()  # a reload says bye then hello within the grace
    c.t += 4
    assert p.should_exit()


def test_presence_reload_cancels_exit():
    c = Clock()
    p = Presence(idle_exit=True, grace=8, clock=c)
    p.hello(CID)
    p.bye(CID)
    c.t += 1
    p.hello("f" * 32)
    c.t += 60
    assert not p.should_exit()


def test_presence_stale_tab_is_dropped():
    c = Clock()
    p = Presence(idle_exit=True, grace=8, stale=180, clock=c)
    p.hello(CID)
    c.t += 181
    assert not p.should_exit()  # just noticed it's gone: grace starts now
    c.t += 9
    assert p.should_exit()


def test_presence_page_never_opened():
    c = Clock()
    p = Presence(idle_exit=True, startup=120, clock=c)
    c.t += 100
    assert not p.should_exit()
    c.t += 30
    assert p.should_exit()


def test_presence_bye_only_for_known_ids():
    p = Presence(idle_exit=True)
    assert not p.bye(CID)  # never said hello: a foreign page can't stop the server
    assert not p.valid("../etc") and not p.valid("ABC") and not p.valid(None) and p.valid(CID)


# --- icon -------------------------------------------------------------------------------------------------
def test_icon_is_valid_ico(tmp_path):
    from tvpult.icon import write_icon

    data = write_icon(tmp_path / "t.ico").read_bytes()
    reserved, kind, count = struct.unpack("<HHH", data[:6])
    w, h, _, _, planes, bpp, size, offset = struct.unpack("<BBBBHHII", data[6:22])
    assert (reserved, kind, count) == (0, 1, 1)
    assert (w, h, planes, bpp) == (64, 64, 1, 32)
    assert offset == 22 and offset + size == len(data)
    hdr = struct.unpack("<IiiHHIIiiII", data[22:62])
    assert hdr[0] == 40 and hdr[1] == 64 and hdr[2] == 128 and hdr[4] == 32
    assert any(data[62 + i * 4 + 3] for i in range(64 * 64))  # something is drawn


# --- desktop shortcut (Windows) ---------------------------------------------------------------------------
def test_windows_shortcut_passes_cyrillic_and_quotes(tmp_path, monkeypatch):
    from tvpult import shortcuts
    from tvpult.cli import _make_shortcut, shortcut_name

    seen = {}
    desktop = tmp_path / "O'Neil" / "Desktop"
    data = tmp_path / "O'Neil" / "AppData" / "tvpult"
    monkeypatch.setattr(
        "tvpult.cli.shortcut_target", lambda platform=None: (r"C:\Users\O'Neil\pythonw.exe", "-m tvpult app")
    )
    monkeypatch.setattr(shortcuts, "windows_desktop_dir", lambda: desktop)

    def capture(path, target, arguments, workdir, icon, description):
        seen.update(path=path, target=target, arguments=arguments, workdir=workdir, icon=icon, description=description)
        return path

    monkeypatch.setattr(shortcuts, "write_windows_lnk", capture)
    made = _make_shortcut(platform="win32", data_dir=data)
    assert made == [str(desktop / "Пульт ТВ.lnk")] and shortcut_name() == "Пульт ТВ"  # tests run in Russian (conftest)
    assert seen["description"] == "Пульт для телевизоров и саундбара"
    assert seen["target"] == r"C:\Users\O'Neil\pythonw.exe"
    assert seen["workdir"] == data
    assert seen["icon"] == data / "tvpult.ico" and (data / "tvpult.ico").is_file()
    assert f"--data-dir {data}" in seen["arguments"]


# --- spoofing: a LAN device claiming to be our TV / soundbar ---------------------------------------------------
IMPOSTOR_MAC = "de:ad:be:ef:00:01"


def test_locate_rejects_impostor_claiming_tv_mac():
    # a compromised plug at .66 answers the TV API with the living-room TV's Wi-Fi MAC; ARP knows its real MAC
    found = _locate(
        [("192.168.2.66", 8001)], {"192.168.2.66": TV_A_MAC}, {}, arp={"192.168.2.66": normalize_mac(IMPOSTOR_MAC)}
    )
    assert found == {}


def test_locate_rejects_tv_claim_without_arp_entry():
    found = _locate([("192.168.2.66", 8001)], {"192.168.2.66": TV_A_MAC}, {}, arp={})
    assert found == {}


def test_locate_picks_real_tv_over_impostor():
    found = _locate(
        [("192.168.2.66", 8001), ("192.168.2.51", 8001)],
        {"192.168.2.66": TV_A_MAC, "192.168.2.51": TV_A_MAC},
        {},
        arp={"192.168.2.66": normalize_mac(IMPOSTOR_MAC), "192.168.2.51": normalize_mac(TV_A_MAC)},
    )
    assert found == {"tv_a": Found("192.168.2.51", "mac")}


def test_locate_rejects_impostor_claiming_cast_uuid():
    found = _locate(
        [("192.168.2.66", 8009)], {}, {"192.168.2.66": BAR_UUID}, arp={"192.168.2.66": normalize_mac(IMPOSTOR_MAC)}
    )
    assert found == {}


def test_locate_finds_a_tv_that_moved_while_the_old_entry_is_still_there():
    # #29: the ARP table still holds the old address (.20) as well as the new one (.77)
    arp = {"192.168.2.20": normalize_mac(TV_A_MAC), "192.168.2.77": normalize_mac(TV_A_MAC)}
    found = _locate([("192.168.2.77", 8001)], {"192.168.2.77": TV_A_MAC}, {}, arp=arp)
    assert found == {"tv_a": Found("192.168.2.77", "mac")}


def test_cast_fallback_checks_every_address_of_its_mac():
    arp = {"192.168.2.20": normalize_mac(BAR_MAC), "192.168.2.60": normalize_mac(BAR_MAC)}
    assert _locate([("192.168.2.60", 8009)], {}, {}, arp) == {"bar": Found("192.168.2.60", "arp")}


def test_locate_accepts_cabled_tv_by_lan_mac():
    lan = "aa:bb:cc:00:11:22"
    wanted = [Wanted("tv_a", "tv", mac=TV_A_MAC, lan_mac=lan)]
    found = locate(
        wanted,
        [],
        scan_fn=lambda s, p: [("192.168.2.51", 8001)],
        slow_connect=lambda h, p: False,
        identify_tv_fn=lambda h: {"mac": normalize_mac(TV_A_MAC)},  # still reports Wi-Fi MAC
        identify_cast_fn=lambda h: None,
        arp_fn=lambda: {"192.168.2.51": normalize_mac(lan)},
    )
    assert found == {"tv_a": Found("192.168.2.51", "mac")}


def test_tv_identity_rejects_impostor_and_never_opens_remote(monkeypatch):
    tv = _tv(arp_mac=IMPOSTOR_MAC)
    monkeypatch.setattr("tvpult.devices._port_open", lambda h, p, timeout=1.0: True)
    tv.info = lambda: {"wifiMac": TV_A_MAC}  # the claim is right, the ARP table isn't
    opened = []
    tv._remote = lambda: opened.append(1)

    class NoNetwork:  # pair() builds its own client: it must never reach a real TV from a test
        def __init__(self, *a, **k):
            opened.append(1)
            raise AssertionError("tried to connect")

    import samsungtvws

    monkeypatch.setattr(samsungtvws, "SamsungTVWS", NoNetwork)
    assert not tv.online() and tv.wrong_device
    with pytest.raises(DeviceError):
        tv.send_keys(["ok"])
    with pytest.raises(DeviceError):
        tv.send_text("my wifi password")
    with pytest.raises(DeviceError):
        tv.pair()
    assert opened == []  # the pairing token never went anywhere


def test_tv_identity_rejects_missing_arp_entry(monkeypatch):
    tv = _tv(arp_mac="")
    monkeypatch.setattr("tvpult.devices._port_open", lambda h, p, timeout=1.0: True)
    tv.info = lambda: {"wifiMac": TV_A_MAC}
    assert not tv.online()


def test_tv_identity_accepts_cabled_tv(monkeypatch):
    lan = "aa:bb:cc:00:11:22"
    tv = _tv(arp_mac=lan, lan_mac=lan)
    monkeypatch.setattr("tvpult.devices._port_open", lambda h, p, timeout=1.0: True)
    tv.info = lambda: {"wifiMac": TV_A_MAC}
    assert tv.online()


def test_status_does_not_warm_up_impostor(monkeypatch):
    tv = _tv(arp_mac=IMPOSTOR_MAC)
    tv.keep_alive = True
    monkeypatch.setattr("tvpult.devices._port_open", lambda h, p, timeout=1.0: True)
    tv.info = lambda: {"wifiMac": TV_A_MAC, "PowerState": "on"}
    warmed = []
    tv.warm_up = lambda: warmed.append(1)
    st = tv.status()
    assert st["online"] is False and st.get("wrong_device") and warmed == []


def test_bar_with_mac_requires_arp(monkeypatch):
    bar = CastSoundbar(SoundbarConfig(id="bar", name="JBL", host="192.168.1.60", uuid=BAR_UUID, mac=BAR_MAC))
    monkeypatch.setattr("tvpult.devices._port_open", lambda h, p, timeout=1.0: True)
    monkeypatch.setattr(discovery, "identify_cast", lambda h, http=None: discovery.normalize_uuid(BAR_UUID))
    bar._arp_fn = lambda: {"192.168.1.60": normalize_mac(IMPOSTOR_MAC)}
    assert not bar.online() and bar.wrong_device
    bar._identity.reset()
    bar._arp_fn = lambda: {"192.168.1.60": normalize_mac(BAR_MAC)}
    assert bar.online()


def test_arp_mac_lookup():
    table = {"192.168.1.50": normalize_mac(TV_A_MAC)}
    assert discovery.arp_mac("192.168.1.50", lambda: table) == normalize_mac(TV_A_MAC)
    assert discovery.arp_mac("192.168.1.99", lambda: table) == ""
    assert discovery.mac_confirmed("192.168.1.50", TV_A_MAC, lambda: table)
    assert not discovery.mac_confirmed("192.168.1.50", "", lambda: table)


# --- #117: AddressBook thread safety, unique temp file, and Windows os.replace retry --------------------------
def test_addressbook_save_uses_unique_temp_retries_and_cleans_up(tmp_path, monkeypatch):
    import os

    book_path = tmp_path / "addresses.json"
    book = discovery.AddressBook(book_path, {"tv1": "192.168.1.50"}, 100.0)
    seen_tmps = []
    real_replace = os.replace
    attempts = 0

    def flaky_replace(src, dst):
        nonlocal attempts
        attempts += 1
        seen_tmps.append(str(src))
        if attempts == 1:
            raise PermissionError(5, "locked")
        return real_replace(src, dst)

    monkeypatch.setattr(discovery.os, "replace", flaky_replace)
    monkeypatch.setattr(discovery.time, "sleep", lambda _: None)
    book.save()
    assert attempts == 2
    assert seen_tmps[0] != str(book_path.with_suffix(".tmp"))
    assert discovery.AddressBook.load(book_path).hosts == {"tv1": "192.168.1.50"}
    assert not list(tmp_path.glob("*.tmp"))

    def always_locked(src, dst):
        raise PermissionError(5, "locked")

    monkeypatch.setattr(discovery.os, "replace", always_locked)
    with pytest.raises(PermissionError):
        book.save()
    assert not list(tmp_path.glob("*.tmp"))


def test_addressbook_concurrent_saves_use_distinct_temp_files(tmp_path, monkeypatch):
    book_path = tmp_path / "addresses.json"
    book = discovery.AddressBook(book_path, {"tv1": "192.168.1.50"}, 100.0)
    errors = []
    tmps = []
    tmps_lock = threading.Lock()
    real_mkstemp = discovery.tempfile.mkstemp

    def record_mkstemp(*a, **k):
        fd, name = real_mkstemp(*a, **k)
        with tmps_lock:
            tmps.append(name)
        return fd, name

    monkeypatch.setattr(discovery.tempfile, "mkstemp", record_mkstemp)

    def writer(idx: int):
        try:
            for j in range(15):
                book.hosts[f"tv-{idx}-{j}"] = "192.168.1.50"
                book.save()
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(10)
    assert errors == []
    assert len(tmps) == 60 and len(set(tmps)) == 60  # one unique temp file per save
    assert not list(tmp_path.glob("*.tmp"))


def test_home_relocate_and_book_updates_hold_book_lock(tmp_path, monkeypatch):
    cfg = Config(tvs={"tv1": TvConfig(id="tv1", name="TV", host="192.168.1.50", mac=TV_A_MAC)})
    home = Home(
        cfg,
        book_path=tmp_path / "addresses.json",
        local_ip_fn=lambda: None,
        adapters_fn=list,
        locate_fn=lambda wanted, subnets, hints=None: {},
    )
    assert hasattr(home, "_book_lock")
    # Save must not run while another thread holds _book_lock.
    acquired = threading.Event()
    done = threading.Event()

    def run_relocate():
        home.relocate(force=True)
        done.set()

    with home._book_lock:
        t = threading.Thread(target=run_relocate)
        t.start()
        acquired.wait(0.1)
        assert not done.is_set()
    t.join(5)
    assert done.is_set()
