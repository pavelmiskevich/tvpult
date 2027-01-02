"""Cast client lifetime: a client whose status wait fails must not outlive the attempt that made it."""

import pychromecast
import pytest

from tvpult import discovery
from tvpult.config import SoundbarConfig
from tvpult.devices import CastSoundbar, DeviceError

BAR_UUID = "6f1c2a3b-1d2e-4f50-8a6b-00000000ba01"


class FakeCast:
    """A stand-in for pychromecast.Chromecast: it records what the soundbar does to it."""

    def __init__(self, wait_ok: bool):
        self.wait_ok = wait_ok
        self.disconnected = 0
        self.volumes: list[float] = []
        self.status = type("Status", (), {"volume_level": 0.5, "volume_muted": False, "display_name": "Cast"})()

    def wait(self, timeout=None):
        if not self.wait_ok:
            raise TimeoutError("the first status did not arrive")

    def disconnect(self, timeout=None):
        self.disconnected += 1

    def set_volume(self, level):
        self.volumes.append(level)


def _bar(monkeypatch, wait_results):
    """A soundbar whose i-th Cast client (in creation order) waits with `wait_results[i]`."""
    bar = CastSoundbar(SoundbarConfig(id="bar", name="JBL", host="192.0.2.60", uuid=BAR_UUID))
    monkeypatch.setattr("tvpult.drivers.common.port_open", lambda h, p, timeout=1.0: True)
    monkeypatch.setattr(discovery, "identify_cast", lambda h, http=None: discovery.normalize_uuid(BAR_UUID))
    made: list[FakeCast] = []

    def factory(*args, **kwargs):
        cc = FakeCast(wait_ok=wait_results[len(made)])
        made.append(cc)
        return cc

    monkeypatch.setattr(pychromecast, "get_chromecast_from_host", factory)
    return bar, made


def test_failed_wait_closes_every_created_client(monkeypatch):
    # both waits time out: each of the two clients the soundbar created must be closed, and still DeviceError
    bar, made = _bar(monkeypatch, [False, False])
    with pytest.raises(DeviceError) as err:
        bar.set_volume(50)
    assert err.value.code == "device_failed"
    assert len(made) == 2
    assert [cc.disconnected for cc in made] == [1, 1]


def test_timeout_then_success_closes_the_stale_client(monkeypatch):
    # the first status is late once: the timed-out client is closed, the working one stays open until close()
    bar, made = _bar(monkeypatch, [False, True])
    assert bar.set_volume(40) == 40
    assert made[0].disconnected == 1  # the client whose wait failed is gone
    assert made[1].disconnected == 0 and made[1].volumes == [0.4]  # the working client is the one in use
    bar.close()
    assert made[1].disconnected == 1  # and close() releases it as before


def test_first_try_success_closes_nothing_extra(monkeypatch):
    # nothing fails: exactly one client, opened once, released only by close()
    bar, made = _bar(monkeypatch, [True, True])
    assert bar.set_volume(60) == 60
    assert len(made) == 1 and made[0].disconnected == 0
    bar.close()
    assert made[0].disconnected == 1
