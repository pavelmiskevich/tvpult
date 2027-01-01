"""#55: incomplete configuration — no proof of identity, no command.

A TV with no MAC in devices.toml and a Cast whose identity service didn't answer were treated as
ours by an open port alone: when the address later served another device, commands (and the pair
token) went to whoever answered. Now both must stay closed until identity is confirmed, and the
remote — the page and the command line — must say which confirmation is missing.
"""

import dataclasses
from types import SimpleNamespace

import pytest

from tvpult import cli, discovery
from tvpult import config as paths
from tvpult.config import SoundbarConfig, TvConfig
from tvpult.devices import IDENTITY_CACHE_SECONDS, CastSoundbar, DeviceError, SamsungTv
from tvpult.i18n import t, use_lang

TV_HOST = "192.0.2.10"
BAR_HOST = "192.0.2.20"
TV_MAC = "AA:BB:CC:00:00:01"
OTHER_MAC = "AA:BB:CC:00:00:02"
BAR_UUID = "6f1c2a3b-1d2e-4f50-8a6b-00000000ba01"


@pytest.fixture
def port_open(monkeypatch):
    """Both devices answer on their ports: an open port alone is exactly what must not be enough."""
    monkeypatch.setattr("tvpult.devices._port_open", lambda h, p, timeout=1.0: True)


def _tv(mac=""):
    tv = SamsungTv(TvConfig(id="tv", name="Living room", host=TV_HOST, mac=mac))
    tv._arp_fn = lambda: {TV_HOST: discovery.normalize_mac(mac)} if mac else {}
    return tv


def _bar(mac=""):
    return CastSoundbar(SoundbarConfig(id="bar", name="JBL", host=BAR_HOST, uuid=BAR_UUID, mac=mac))


def _answering(tv, **claims):
    """The TV at the address reports these fields about itself (its word alone proves nothing)."""
    tv.info = lambda: dict(claims)
    return tv


# --- hole 1: a TV with no configured MAC ------------------------------------------------------------------------
def test_tv_without_mac_is_not_online(port_open):
    tv = _answering(_tv(), wifiMac=OTHER_MAC)
    assert not tv.online()
    assert not tv.wrong_device  # nobody was accused: nothing was ever confirmed


def test_tv_without_mac_refuses_commands_and_never_opens_the_remote(port_open):
    tv = _answering(_tv(), wifiMac=OTHER_MAC)
    opened = []
    tv._remote = lambda: opened.append(1)
    with pytest.raises(DeviceError) as key:
        tv.send_keys(["KEY_POWER"])
    assert key.value.code == "tv_mac_missing"
    with pytest.raises(DeviceError) as text:
        tv.send_text("a phrase for the search box")
    assert text.value.code == "tv_mac_missing"
    assert opened == []  # no pairing token, no keys: the remote channel stayed shut


def test_tv_without_mac_pair_is_refused(port_open):
    tv = _answering(_tv(), wifiMac=OTHER_MAC)
    with pytest.raises(DeviceError) as e:
        tv.pair()
    assert e.value.code == "tv_mac_missing"


def test_tv_without_mac_status_shows_which_confirmation_is_missing(port_open):
    tv = _answering(_tv(), wifiMac=OTHER_MAC, PowerState="on")
    st = tv.status()
    assert st["online"] is False and st["power"] == "off"
    assert st["identity"] == "tv_mac_missing"
    assert "wrong_device" not in st and st["has_mac"] is False


def test_tv_is_open_after_a_mac_is_added_and_checks(port_open):
    tv = _answering(_tv(), wifiMac=TV_MAC)
    tv._rest = lambda path, timeout=3.0: None  # an on screen would otherwise make status probe the apps
    assert not tv.online()  # nothing to check the claim against yet
    tv.cfg = dataclasses.replace(tv.cfg, mac=TV_MAC)  # the user adds the MAC in devices.toml
    tv._arp_fn = lambda: {TV_HOST: discovery.normalize_mac(TV_MAC)}
    assert tv.online()
    assert "identity" not in tv.status()  # confirmed: the reason is gone


# --- hole 2: a Cast that never named its UUID -------------------------------------------------------------------
def test_identify_cast_is_silent_for_an_answer_without_uuid():
    class Resp:
        ok = True

        def json(self):  # the endpoint answers, but keeps its UUID to itself
            return {"name": "JBL Bar"}

    class Http:
        def get(self, url, timeout=None):
            return Resp()

    assert discovery.identify_cast(BAR_HOST, http=Http()) is None


def test_cast_without_mac_and_uuid_answer_stays_closed(port_open, monkeypatch):
    monkeypatch.setattr(discovery, "identify_cast", lambda h, http=None: None)  # service silent
    bar = _bar()
    used = []
    bar._cast = lambda: used.append(1)
    assert not bar.online()
    with pytest.raises(DeviceError) as e:
        bar.set_volume(30)
    assert e.value.code == "cast_unconfirmed"
    assert used == []


def test_cast_status_shows_which_confirmation_is_missing(port_open, monkeypatch):
    monkeypatch.setattr(discovery, "identify_cast", lambda h, http=None: None)
    st = _bar().status()
    assert st["online"] is False
    assert st["identity"] == "cast_unconfirmed"
    assert "wrong_device" not in st


def test_cast_with_matching_uuid_is_open_and_commands_pass(port_open, monkeypatch):
    monkeypatch.setattr(discovery, "identify_cast", lambda h, http=None: discovery.normalize_uuid(BAR_UUID))
    bar = _bar()
    calls = []

    class Cc:
        status = SimpleNamespace(volume_level=0.5, volume_muted=False, display_name="")

        def set_volume(self, level):
            calls.append(level)

    bar._cc = Cc()  # _cast() keeps an already opened channel
    assert bar.online() and not bar.wrong_device
    assert bar.set_volume(40) == 40 and calls == [0.4]  # after confirmation commands go through
    st = bar.status()
    assert st["online"] is True and "identity" not in st and st["volume"] == 50


def test_cast_outage_after_a_successful_check_closes_and_recovers(port_open, monkeypatch):
    answers = [discovery.normalize_uuid(BAR_UUID)]
    monkeypatch.setattr(discovery, "identify_cast", lambda h, http=None: answers[0])
    bar = _bar()
    assert bar.online()
    answers[0] = None  # the identity service stops answering
    assert bar.online()  # the check that succeeded a minute ago is still cached (as before)
    bar._identity.at -= IDENTITY_CACHE_SECONDS  # the cache ages out
    assert not bar.online()  # a temporary outage now means "not confirmed", not "allowed"
    answers[0] = discovery.normalize_uuid(BAR_UUID)
    assert bar.online() and not bar.wrong_device  # recovery: it named its UUID again


def test_cast_with_mac_still_needs_the_arp_table(port_open, monkeypatch):
    monkeypatch.setattr(discovery, "identify_cast", lambda h, http=None: discovery.normalize_uuid(BAR_UUID))
    bar = _bar(mac="AA:BB:CC:00:00:09")
    bar._arp_fn = lambda: {BAR_HOST: discovery.normalize_mac(OTHER_MAC)}  # the ARP table disagrees
    assert not bar.online() and bar.wrong_device
    with pytest.raises(DeviceError) as e:  # a wrong device says so, like the TV's path
        bar.set_volume(30)
    assert e.value.code == "wrong_device"


# --- hole 3: the remote shows what is missing -------------------------------------------------------------------
def test_cli_status_shows_the_missing_confirmation_for_a_tv(capsys):
    cli._print_status(
        [
            {
                "id": "tv",
                "kind": "tv",
                "name": "Living room",
                "host": TV_HOST,
                "online": False,
                "power": "off",
                "paired": True,
                "identity": "tv_mac_missing",
            }
        ]
    )
    out = capsys.readouterr().out
    assert t("err.tv_mac_missing", name="Living room") in out
    assert t("cli.st.off") not in out  # not the plain "off or not found": the real reason instead


def test_cli_status_shows_the_missing_confirmation_for_a_bar(capsys):
    cli._print_status(
        [
            {
                "id": "bar",
                "kind": "soundbar",
                "name": "JBL",
                "host": BAR_HOST,
                "online": False,
                "identity": "cast_unconfirmed",
            }
        ]
    )
    out = capsys.readouterr().out
    assert t("err.cast_unconfirmed", name="JBL") in out
    assert t("cli.st.unreachable") not in out


def test_cli_says_the_reason_in_english_too(capsys):
    use_lang("en")
    cli._print_status(
        [
            {
                "id": "tv",
                "kind": "tv",
                "name": "TV",
                "host": TV_HOST,
                "online": False,
                "power": "off",
                "identity": "tv_mac_missing",
            }
        ]
    )
    assert "no MAC address" in capsys.readouterr().out


def test_cli_command_explains_a_device_that_cannot_be_confirmed(port_open):
    tv = _answering(_tv(), wifiMac=OTHER_MAC)
    tv.online()  # the check runs and remembers why the device stays closed

    class NoSearch:  # home.ensure() already looked: the device is where it is, just unconfirmed
        def ensure(self, dev):
            return False

    with pytest.raises(DeviceError) as e:
        cli._ready(NoSearch(), tv)
    assert e.value.code == "tv_mac_missing"


def test_the_page_shows_the_missing_confirmation():
    page = (paths.PACKAGE_DIR / "static" / "index.html").read_text(encoding="utf-8")
    assert page.count("closedText(d,") >= 2  # both renderers (the TV and the soundbar) say why
    assert "d.identity" in page


# --- #114: unexpected JSON shapes on port :8001 -----------------------------------------------------------------
def _http_reply(payload):
    class Resp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            if isinstance(payload, Exception):
                raise payload
            return payload

    class Http:
        def get(self, url, timeout=None):
            return Resp()

    return Http()


@pytest.mark.parametrize(
    "payload",
    [
        [1],
        "text",
        42,
        None,
        {"device": None},
        {"device": []},
        {"device": {"model": 2022, "wifiMac": 12345}},
    ],
)
def test_unexpected_json_on_8001_does_not_crash_online_or_status(port_open, payload):
    tv = _tv(mac=TV_MAC)
    tv._http = _http_reply(payload)
    assert tv.online() is False
    st = tv.status()
    assert st["online"] is False
    assert st["wrong_device"] is True


def test_non_string_optional_fields_with_valid_mac_keep_tv_online(port_open):
    tv = _tv(mac=TV_MAC)
    tv._http = _http_reply(
        {
            "device": {
                "wifiMac": TV_MAC,
                "model": 2022,
                "modelName": ["QE65"],
                "PowerState": 1,
                "ssid": 12345,
                "networkType": ["wifi"],
            }
        }
    )
    tv._probe_apps = lambda: []
    st = tv.status()
    assert st["online"] is True
    assert st["model"] is None
    assert st["power"] == "on"
    assert st["network"] == "Wi-Fi"
    assert st["wired"] is False
    assert tv._power_state() == "on"


def test_home_status_survives_unexpected_json_from_one_tv(port_open):
    from tvpult.config import Config
    from tvpult.devices import Home

    cfg = Config(
        tvs={
            "bad": TvConfig(id="bad", name="Bad", host="192.0.2.10", mac=TV_MAC),
            "good": TvConfig(id="good", name="Good", host="192.0.2.11", mac=OTHER_MAC),
        }
    )
    home = Home(cfg, local_ip_fn=lambda: None, adapters_fn=list)
    home.tvs["bad"]._http = _http_reply([1])
    home.tvs["good"]._http = _http_reply({"device": {"wifiMac": OTHER_MAC, "PowerState": "standby"}})
    home.tvs["good"]._arp_fn = lambda: {"192.0.2.11": discovery.normalize_mac(OTHER_MAC)}
    results = {d["id"]: d for d in home.status()}
    assert results["bad"]["online"] is False and results["bad"]["wrong_device"] is True
    assert results["good"]["online"] is True and results["good"]["power"] == "standby"


@pytest.mark.parametrize("payload", [[1], ValueError("bad json"), {"name": 123}])
def test_probe_apps_and_visible_survive_unexpected_json(payload):
    tv = _tv(mac=TV_MAC)
    tv._http = _http_reply(payload)
    apps = tv._probe_apps()
    if isinstance(payload, dict):
        assert apps and all(isinstance(a["name"], str) and a["name"] for a in apps)
    else:
        assert apps == []
    assert tv._visible({"id": "1", "name": "YouTube"}) is False
