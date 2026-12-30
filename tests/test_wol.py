"""#119: Wake-on-LAN tries every broadcast address and reports a total failure as a device error."""

import errno
import logging

import pytest

from tvpult import config, wol
from tvpult.config import Config, TvConfig
from tvpult.devices import DeviceError, Home, SamsungTv
from tvpult.i18n import use_lang
from tvpult.server import ApiError, dispatch

MAC = "02:00:00:00:55:01"
BROADCASTS = ("192.168.1.255", "192.168.2.255", "255.255.255.255")


class _FakeSocket:
    """A UDP socket that refuses the listed addresses and records every attempt."""

    def __init__(self, fail_for=(), all_fail=False):
        self.fail_for = set(fail_for)
        self.all_fail = all_fail
        self.calls = []
        self.sent = []
        self.errors = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def setsockopt(self, *args):
        pass

    def sendto(self, pkt, target):
        self.calls.append(target)
        if self.all_fail or target[0] in self.fail_for:
            error = OSError(errno.ENETUNREACH, f"Network is unreachable ({target[0]}:{target[1]})")
            self.errors.append(error)
            raise error
        self.sent.append(target)


def _fake_socket(monkeypatch, fake):
    monkeypatch.setattr(wol.socket, "socket", lambda *args, **kwargs: fake)
    return fake


def test_send_wol_keeps_going_after_an_unreachable_broadcast_address(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="tvpult.wol")
    fake = _fake_socket(monkeypatch, _FakeSocket(fail_for={"192.168.1.255"}))
    wol.send_wol(MAC, BROADCASTS, repeat=1)
    # The old TV subnet failed, but the laptop's subnet and the generic broadcast still got every packet.
    assert fake.sent == [
        ("192.168.2.255", 9),
        ("192.168.2.255", 7),
        ("255.255.255.255", 9),
        ("255.255.255.255", 7),
    ]
    assert len(fake.calls) == 2 * len(BROADCASTS)
    # a partial failure has to leave a trace: this is the only evidence a "the TV won't wake up" report can quote
    assert "Wake-on-LAN send to 192.168.1.255:9 failed" in caplog.text


def test_send_wol_raises_the_last_error_when_no_packet_was_sent(monkeypatch):
    fake = _fake_socket(monkeypatch, _FakeSocket(all_fail=True))
    with pytest.raises(OSError) as e:
        wol.send_wol(MAC, BROADCASTS, repeat=2)
    assert e.value is fake.errors[-1]
    assert len(fake.calls) == 2 * len(BROADCASTS) * 2 and not fake.sent


def _off_tv():
    tv = SamsungTv(TvConfig(id="living", name="Living room", host="192.168.1.50", mac=MAC, wake_on_lan=True))
    tv.online = lambda: False
    tv.wol_targets = lambda: ("192.168.1.255", "255.255.255.255")
    return tv


def _fail_send_wol(*args, **kwargs):
    raise OSError(errno.ENETUNREACH, "Network is unreachable")


def test_power_on_reports_a_failed_wake_on_lan_send_as_a_device_error(monkeypatch):
    use_lang("en")
    monkeypatch.setattr("tvpult.devices.send_wol", _fail_send_wol)
    with pytest.raises(DeviceError) as e:
        _off_tv().power_on()
    assert e.value.code == "device_failed"
    expected = f"Living room: {OSError(errno.ENETUNREACH, 'Network is unreachable')}"
    assert e.value.localized() == expected


def test_the_api_answers_a_failed_wake_on_lan_send_as_a_device_error(monkeypatch):
    monkeypatch.setattr("tvpult.devices.send_wol", _fail_send_wol)
    monkeypatch.setattr(SamsungTv, "online", lambda self: False)
    monkeypatch.setattr(SamsungTv, "wol_targets", lambda self: ("192.168.1.255", "255.255.255.255"))
    home = Home(
        Config(
            tvs={"living": TvConfig(id="living", name="Living room", host="192.168.1.50", mac=MAC, wake_on_lan=True)}
        )
    )
    with pytest.raises(ApiError) as e:
        dispatch(home, "POST", "/api/tv/living/power", {"on": True})
    assert e.value.status == 409 and e.value.code == "device_failed"
    assert e.value.params["name"] == "Living room" and "Network is unreachable" in e.value.params["detail"]


def test_the_cli_prints_a_failed_wake_on_lan_send_as_an_error(capsys, monkeypatch):
    from tvpult import cli

    path = config.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '[tv.living]\nname = "Living room"\nhost = "192.168.1.50"\nmac = "02:00:00:00:55:01"\nwake_on_lan = true\n',
        encoding="utf-8",
    )
    use_lang("en")
    monkeypatch.setattr(SamsungTv, "online", lambda self: False)
    monkeypatch.setattr(SamsungTv, "wol_targets", lambda self: ("192.168.1.255", "255.255.255.255"))
    monkeypatch.setattr("tvpult.devices.send_wol", _fail_send_wol)
    assert cli.main(["on", "living"]) == 1
    expected = f"Error: Living room: {OSError(errno.ENETUNREACH, 'Network is unreachable')}"
    assert expected in capsys.readouterr().err
