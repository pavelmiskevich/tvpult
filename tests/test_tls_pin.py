"""#14: trust-on-first-use TLS certificate pinning on port 8002."""

import hashlib
import os
import stat

import pytest
import samsungtvws
import samsungtvws.connection

from tvpult import config, devices
from tvpult.config import TvConfig
from tvpult.devices import (
    CertPinError,
    DeviceError,
    Home,
    SamsungTv,
    _make_samsung_ws,
    cert_fingerprint,
    open_pinned_tls,
    read_cert_pin,
    write_cert_pin,
)
from tvpult.i18n import strings

CERT_A = b"fake-tv-cert-der-a"
CERT_B = b"fake-tv-cert-der-b"
FP_A = hashlib.sha256(CERT_A).hexdigest()
FP_B = hashlib.sha256(CERT_B).hexdigest()


class _FakeTlsSocket:
    def __init__(self, der: bytes | None):
        self._der = der
        self.closed = False

    def getpeercert(self, binary_form: bool = False):
        assert binary_form is True
        return self._der

    def close(self):
        self.closed = True


class _FakeRawSocket:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _FakeSslContext:
    def __init__(self, tls_sock=None, error=None):
        self._tls_sock = tls_sock
        self._error = error
        self.check_hostname = True
        self.verify_mode = None

    def wrap_socket(self, sock, server_hostname=None):
        if self._error is not None:
            raise self._error
        return self._tls_sock


# --- fingerprint / pin file helpers -------------------------------------------------------------------------
def test_cert_fingerprint_matches_sha256_hex():
    assert cert_fingerprint(CERT_A) == FP_A
    assert len(FP_A) == 64


def test_read_and_write_cert_pin(tmp_path):
    pin = tmp_path / "cert-living.sha256"
    assert read_cert_pin(pin) is None
    write_cert_pin(pin, FP_A)
    assert read_cert_pin(pin) == FP_A
    if os.name == "posix":
        assert stat.S_IMODE(pin.stat().st_mode) == 0o600


@pytest.mark.parametrize("bad", ["", "not-a-hash", "g" * 64, FP_A[:63], FP_A + "0"])
def test_read_cert_pin_rejects_corrupt_content(tmp_path, bad):
    pin = tmp_path / "cert-living.sha256"
    pin.write_text(bad, encoding="utf-8")
    with pytest.raises(DeviceError) as e:
        read_cert_pin(pin)
    assert e.value.code == "cert_unreadable"


def test_read_cert_pin_rejects_unreadable_file(tmp_path, monkeypatch):
    pin = tmp_path / "cert-living.sha256"
    pin.write_text(FP_A, encoding="utf-8")

    def denied(self, *a, **k):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(type(pin), "read_text", denied)
    with pytest.raises(DeviceError) as e:
        read_cert_pin(pin)
    assert e.value.code == "cert_unreadable"


def test_write_cert_pin_rejects_invalid_hex(tmp_path):
    with pytest.raises(ValueError):
        write_cert_pin(tmp_path / "cert-living.sha256", "bad")


# --- open_pinned_tls ----------------------------------------------------------------------------------------
def test_open_pinned_tls_accepts_match_and_tofu(monkeypatch):
    raw = _FakeRawSocket()
    tls = _FakeTlsSocket(CERT_A)
    monkeypatch.setattr(devices.socket, "create_connection", lambda addr, timeout=None: raw)
    monkeypatch.setattr(devices.ssl, "SSLContext", lambda proto: _FakeSslContext(tls))

    sock, fp = open_pinned_tls("192.0.2.10", 8002, 5.0, None)
    assert sock is tls and fp == FP_A and not tls.closed

    sock2, fp2 = open_pinned_tls("192.0.2.10", 8002, 5.0, FP_A)
    assert sock2 is tls and fp2 == FP_A and not tls.closed


def test_open_pinned_tls_rejects_mismatch_and_missing_cert(monkeypatch):
    raw = _FakeRawSocket()
    tls = _FakeTlsSocket(CERT_B)
    monkeypatch.setattr(devices.socket, "create_connection", lambda addr, timeout=None: raw)
    monkeypatch.setattr(devices.ssl, "SSLContext", lambda proto: _FakeSslContext(tls))

    with pytest.raises(CertPinError, match="changed"):
        open_pinned_tls("192.0.2.10", 8002, 5.0, FP_A)
    assert tls.closed

    tls_empty = _FakeTlsSocket(None)
    monkeypatch.setattr(devices.ssl, "SSLContext", lambda proto: _FakeSslContext(tls_empty))
    with pytest.raises(CertPinError, match="no peer certificate"):
        open_pinned_tls("192.0.2.10", 8002, 5.0, None)
    assert tls_empty.closed


def test_open_pinned_tls_closes_raw_socket_on_wrap_error(monkeypatch):
    raw = _FakeRawSocket()
    monkeypatch.setattr(devices.socket, "create_connection", lambda addr, timeout=None: raw)
    monkeypatch.setattr(devices.ssl, "SSLContext", lambda proto: _FakeSslContext(error=OSError("handshake failed")))
    with pytest.raises(OSError):
        open_pinned_tls("192.0.2.10", 8002, 5.0, FP_A)
    assert raw.closed


# --- _PinnedSamsungTVWS verifies TLS before WebSocket upgrade / token ---------------------------------------
def _fake_ws_conn():
    class Conn:
        def __init__(self):
            self.closed = False

        def recv(self):
            return '{"event": "ms.channel.connect", "data": {"token": "tvpult-test-token-not-a-real-one"}}'

        def close(self):
            self.closed = True

    return Conn()


def _fake_tv_ws_base():
    class FakeBase(samsungtvws.connection.SamsungTVWSConnection):
        def __init__(self, host, token=None, token_file=None, port=8001, timeout=None, key_press_delay=1, name="x"):
            super().__init__(
                host,
                endpoint="samsung.remote.control",
                token=token,
                token_file=token_file,
                port=port,
                timeout=timeout,
                key_press_delay=key_press_delay,
                name=name,
            )

        def send_key(self, key):
            self.open()

    return FakeBase


def test_pinned_ws_refuses_mismatch_before_sending_token(monkeypatch, tmp_path):
    token_file = tmp_path / "token-living.txt"
    token_file.write_text("tvpult-test-token-not-a-real-one", encoding="utf-8")
    ws_called = []

    monkeypatch.setattr(samsungtvws, "SamsungTVWS", _fake_tv_ws_base())
    import websocket

    monkeypatch.setattr(websocket, "create_connection", lambda *a, **k: ws_called.append((a, k)))

    def mismatched_opener(host, port, timeout, expected):
        assert expected == FP_A
        raise CertPinError("certificate changed")

    seen = []
    client = _make_samsung_ws(
        host="192.0.2.10",
        port=8002,
        token_file=str(token_file),
        name="tvpult",
        timeout=5,
        key_press_delay=0,
        expected_fp=FP_A,
        on_fingerprint=seen.append,
        tls_opener=mismatched_opener,
    )
    with pytest.raises(CertPinError):
        client.open()
    assert ws_called == []  # token never left on the wire
    assert seen == []


def test_pinned_ws_passes_verified_socket_and_reports_fingerprint(monkeypatch, tmp_path):
    token_file = tmp_path / "token-living.txt"
    ws_kwargs = []
    fake_tls = _FakeTlsSocket(CERT_A)
    fake_conn = _fake_ws_conn()

    monkeypatch.setattr(samsungtvws, "SamsungTVWS", _fake_tv_ws_base())
    import websocket

    def create_conn(url, timeout, **kw):
        ws_kwargs.append((url, timeout, kw))
        return fake_conn

    monkeypatch.setattr(websocket, "create_connection", create_conn)

    seen = []
    client = _make_samsung_ws(
        host="192.0.2.10",
        port=8002,
        token_file=str(token_file),
        name="tvpult",
        timeout=5,
        key_press_delay=0,
        expected_fp=None,
        on_fingerprint=seen.append,
        tls_opener=lambda h, p, t, e: (fake_tls, FP_A),
    )
    assert client.open() is fake_conn
    assert ws_kwargs and ws_kwargs[0][2]["socket"] is fake_tls
    assert seen == [FP_A]
    assert token_file.read_text(encoding="utf-8") == "tvpult-test-token-not-a-real-one"


# --- SamsungTv & Home lifecycle -----------------------------------------------------------------------------
def _tv_with_fake_ws(monkeypatch, fps):
    cfg = TvConfig(id="living", name="Living", host="192.0.2.10", mac="02:00:00:00:55:01")
    tv = SamsungTv(cfg)
    monkeypatch.setattr(tv, "online", lambda: True)
    attempts = []

    monkeypatch.setattr(samsungtvws, "SamsungTVWS", _fake_tv_ws_base())
    import websocket

    def create_conn(url, timeout, **kw):
        return _fake_ws_conn()

    monkeypatch.setattr(websocket, "create_connection", create_conn)

    def opener(host, port, timeout, expected):
        attempts.append(expected)
        fp = fps[0]
        if expected is not None and fp != expected:
            raise CertPinError(f"certificate changed: expected {expected[:12]}, got {fp[:12]}")
        return _FakeTlsSocket(CERT_A if fp == FP_A else CERT_B), fp

    tv._tls_opener = opener
    return tv, attempts


def test_pair_pins_cert_only_after_token_is_issued(monkeypatch):
    fps = [FP_A]
    tv, _ = _tv_with_fake_ws(monkeypatch, fps)
    tv.pair()
    assert tv.cfg.cert_file.read_text(encoding="utf-8").strip() == FP_A
    assert tv.cfg.token_file.exists()


def test_pair_does_not_pin_cert_when_tv_refuses(monkeypatch):
    tv, attempts = _tv_with_fake_ws(monkeypatch, [FP_A])
    import websocket

    class UnauthorizedConn:
        def __init__(self):
            self.closed = False

        def recv(self):
            return '{"event": "ms.channel.unauthorized"}'

        def close(self):
            self.closed = True

    conn = UnauthorizedConn()
    monkeypatch.setattr(websocket, "create_connection", lambda url, timeout, **kw: conn)
    with pytest.raises(DeviceError) as e:
        tv.pair()
    assert e.value.code == "not_allowed"
    assert attempts == [None]  # the fake TLS opener was used: no real socket, so the refusal is the TV's
    assert conn.closed
    assert not tv.cfg.cert_file.exists()


def test_pair_refuses_corrupt_cert_pin(monkeypatch):
    tv, attempts = _tv_with_fake_ws(monkeypatch, [FP_A])
    tv.cfg.cert_file.parent.mkdir(parents=True, exist_ok=True)
    tv.cfg.cert_file.write_text("corrupt", encoding="utf-8")
    with pytest.raises(DeviceError) as e:
        tv.pair()
    assert e.value.code == "cert_unreadable"
    assert attempts == []


def test_pair_again_refuses_a_changed_cert_and_keeps_the_pin(monkeypatch):
    fps = [FP_A]
    tv, attempts = _tv_with_fake_ws(monkeypatch, fps)
    tv.pair()
    token_before = tv.cfg.token_file.read_text(encoding="utf-8")
    import websocket

    sent = []
    monkeypatch.setattr(websocket, "create_connection", lambda *a, **k: sent.append(a))
    fps[0] = FP_B  # another device answers on the address
    attempts.clear()
    with pytest.raises(DeviceError) as e:
        tv.pair()
    assert e.value.code == "cert_changed"
    assert attempts == [FP_A]  # the existing pin was enforced
    assert sent == []  # the old token never reached the other certificate
    assert read_cert_pin(tv.cfg.cert_file) == FP_A
    assert tv.cfg.token_file.read_text(encoding="utf-8") == token_before


def test_pair_again_with_the_same_cert_succeeds(monkeypatch):
    tv, attempts = _tv_with_fake_ws(monkeypatch, [FP_A])
    tv.pair()
    attempts.clear()
    tv.pair()
    assert attempts == [FP_A]
    assert read_cert_pin(tv.cfg.cert_file) == FP_A


def test_repair_is_the_explicit_way_to_trust_a_new_cert(monkeypatch):
    cfg_path = config.config_file()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        '[tv.living]\nname = "Living"\nhost = "192.0.2.10"\nmac = "02:00:00:00:55:01"\n', encoding="utf-8"
    )
    home = Home(config.load_config(), local_ip_fn=lambda: None, adapters_fn=list)
    tv, _ = _tv_with_fake_ws(monkeypatch, [FP_B])
    real = home.tv("living")
    real._tls_opener = tv._tls_opener
    monkeypatch.setattr(real, "online", lambda: True)
    write_cert_pin(real.cfg.cert_file, FP_A)
    real.cfg.token_file.write_text("old-token", encoding="utf-8")
    with pytest.raises(DeviceError) as e:
        real.pair()
    assert e.value.code == "cert_changed"
    assert home.repair("living") == {"id": "living", "paired": True}
    assert read_cert_pin(real.cfg.cert_file) == FP_B


def test_changed_cert_refused_immediately_without_retry(monkeypatch):
    fps = [FP_A]
    tv, attempts = _tv_with_fake_ws(monkeypatch, fps)
    tv.pair()
    attempts.clear()

    # Same cert works.
    tv.send_keys(["KEY_ENTER"])
    assert attempts == [FP_A]

    # Changed cert: drop cached socket, refuse on first attempt (no retry), never wrap into device_failed.
    tv._ws = None
    fps[0] = FP_B
    attempts.clear()
    with pytest.raises(DeviceError) as e:
        tv.send_keys(["KEY_ENTER"])
    assert e.value.code == "cert_changed"
    assert len(attempts) == 1


def test_corrupt_cert_pin_refused_without_retry(monkeypatch):
    fps = [FP_A]
    tv, attempts = _tv_with_fake_ws(monkeypatch, fps)
    tv.cfg.cert_file.parent.mkdir(parents=True, exist_ok=True)
    tv.cfg.cert_file.write_text("corrupt", encoding="utf-8")
    with pytest.raises(DeviceError) as e:
        tv.send_keys(["KEY_ENTER"])
    assert e.value.code == "cert_unreadable"
    assert attempts == []


def test_existing_paired_tv_without_pin_tofu_pins_on_first_connect(monkeypatch):
    fps = [FP_A]
    tv, attempts = _tv_with_fake_ws(monkeypatch, fps)
    tv.cfg.token_file.parent.mkdir(parents=True, exist_ok=True)
    tv.cfg.token_file.write_text("tvpult-test-token-not-a-real-one", encoding="utf-8")
    assert not tv.cfg.cert_file.exists()
    tv.send_keys(["KEY_ENTER"])
    assert attempts == [None]
    assert read_cert_pin(tv.cfg.cert_file) == FP_A


def test_home_unpair_remove_and_repair_manage_cert_file(monkeypatch):
    cfg_path = config.config_file()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        '[tv.living]\nname = "Living"\nhost = "192.0.2.10"\nmac = "02:00:00:00:55:01"\n',
        encoding="utf-8",
    )
    home = Home(config.load_config(), local_ip_fn=lambda: None, adapters_fn=list)
    tv = home.tv("living")
    write_cert_pin(tv.cfg.cert_file, FP_A)
    tv.cfg.token_file.write_text("old-token", encoding="utf-8")

    # Failed repair restores both token and cert pin.
    def declined(self, timeout=45):
        raise DeviceError(code="not_allowed", name=self.cfg.name, detail="declined")

    monkeypatch.setattr(SamsungTv, "pair", declined)
    with pytest.raises(DeviceError) as e:
        home.repair("living")
    assert e.value.code == "not_allowed"
    assert tv.cfg.token_file.read_text(encoding="utf-8") == "old-token"
    assert read_cert_pin(tv.cfg.cert_file) == FP_A

    # Unpair deletes both token and cert pin.
    assert home.unpair("living") == {"id": "living", "unpaired": True}
    assert not tv.cfg.token_file.exists() and not tv.cfg.cert_file.exists()

    # Remove deletes cert pin too.
    write_cert_pin(tv.cfg.cert_file, FP_A)
    assert home.remove_device("tv", "living") == {"removed": "living"}
    assert not tv.cfg.cert_file.exists()


def test_cert_error_keys_exist_in_both_languages():
    for lang in ("en", "ru"):
        d = strings(lang)
        assert "err.cert_changed" in d and "err.cert_unreadable" in d
        assert "{name}" in d["err.cert_changed"] and "{host}" in d["err.cert_changed"]
        assert "{name}" in d["err.cert_unreadable"]
