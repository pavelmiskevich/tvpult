"""Talking to the actual devices: Samsung TVs (REST + WebSocket) and a Cast soundbar.

Each device has a current address (`host`) that starts from devices.toml, is overridden by the
address book (addresses.json in the data folder) and is changed by discovery when the device moves. Before a
device is used, its identity is checked (TV: Wi-Fi MAC; soundbar: Cast UUID), so commands never go
to whatever else happens to answer at an old address. When the config has nothing to confirm against
(TV without a MAC, soundbar that named no UUID and without a backup MAC), the device stays closed and
the remote says which confirmation is missing.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import hmac
import ipaddress
import logging
import os
import re
import secrets
import socket
import ssl
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import requests

from . import config as paths
from . import discovery
from .catalog import app_catalog, normalize_key
from .config import Config, SoundbarConfig, TvConfig
from .errors import TvpultError
from .wol import send_wol, subnet_broadcast

log = logging.getLogger(__name__)

REMOTE_NAME = "tvpult"
APP_CACHE_SECONDS = 600
IDENTITY_CACHE_SECONDS = 60
STATUS_SECONDS = 2.5  # one status per device this long, shared by every open page
APP_SCAN_SECONDS = 15  # with nothing (or something unknown) on screen, look at every app this often
APP_CHECK_TIMEOUT = 1.5
RESCAN_SECONDS = 60
# While a device stays missing, the background search backs off: a TV that is simply off is the normal state
# for most of the day, and a scan of the networks is thousands of connection attempts.
SEARCH_BACKOFF = (60, 120, 300, 900)
SEARCH_SECONDS = 10  # a search asked for by hand (settings page)


def _port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _owner_only(path: Path) -> None:
    """Make a pairing token readable by its owner alone (#67).

    samsungtvws writes the file with a plain `open(…, "w")`, so a token arrives in whatever mode the umask
    gives — 0644 on a typical Linux — and every other local user of that computer then holds a full remote
    for the TV. The path is ours, so the mode is ours to set: before the library is handed it (an older
    tvpult left it readable), and after a connection, for a token written just now. A file that is not there,
    or not ours to chmod, is left alone.
    """
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


def _write_owner_only(path: Path, data: bytes) -> None:
    """Write a token of our own making, created 0600 so it is never readable by anyone else — a file we
    write ourselves needn't be open to others even for a moment, unlike one the library creates (#67)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    _owner_only(path)  # the mode was kept from an older file we did not create


class DeviceError(TvpultError):
    """Something went wrong with a device; DeviceError(code="offline", name=…) — see errors.py."""


class CertPinError(RuntimeError):
    """The TV's TLS certificate on port 8002 is missing or does not match the pinned fingerprint (#14)."""


_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def cert_fingerprint(der: bytes) -> str:
    """SHA-256 hex fingerprint of a DER-encoded TLS peer certificate."""
    return hashlib.sha256(der).hexdigest()


def read_cert_pin(path: Path, name: str = "") -> str | None:
    """Read a pinned SHA-256 certificate fingerprint; None if not pinned yet, DeviceError if corrupt/unreadable."""
    try:
        raw = path.read_text(encoding="utf-8").strip().lower()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        raise DeviceError(code="cert_unreadable", name=name or path.name) from e
    if not _HEX64.fullmatch(raw):
        raise DeviceError(code="cert_unreadable", name=name or path.name)
    return raw


def write_cert_pin(path: Path, fingerprint: str) -> None:
    """Write a pinned SHA-256 fingerprint (owner-only permissions on POSIX)."""
    fp = fingerprint.strip().lower()
    if not _HEX64.fullmatch(fp):
        raise ValueError(f"invalid SHA-256 fingerprint: {fingerprint!r}")
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_owner_only(path, (fp + "\n").encode("ascii"))


def open_pinned_tls(host: str, port: int, timeout: float | None, expected: str | None) -> tuple[ssl.SSLSocket, str]:
    """Open TLS to the TV and verify its peer certificate fingerprint before any application data is sent (#14)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    raw = socket.create_connection((host, port), timeout=timeout)
    try:
        tls = ctx.wrap_socket(raw, server_hostname=host)
    except Exception:
        with contextlib.suppress(OSError):
            raw.close()
        raise
    try:
        der = tls.getpeercert(binary_form=True)
        if not der:
            raise CertPinError("no peer certificate")
        fp = cert_fingerprint(der)
        if expected is not None and not hmac.compare_digest(fp, expected):
            raise CertPinError(f"certificate changed: expected {expected[:12]}, got {fp[:12]}")
    except Exception:
        with contextlib.suppress(OSError):
            tls.close()
        raise
    return tls, fp


def _make_samsung_ws(
    *,
    host: str,
    port: int,
    token_file: str,
    name: str,
    timeout: float | None,
    key_press_delay: float = 0,
    expected_fp: str | None = None,
    on_fingerprint=None,
    tls_opener=open_pinned_tls,
):
    """Build a samsungtvws client that verifies the TV's TLS certificate before sending the WebSocket Upgrade."""
    import samsungtvws
    import samsungtvws.connection as conn_mod
    import websocket
    from samsungtvws import exceptions as ws_exc
    from samsungtvws import helper as ws_helper
    from samsungtvws.event import (
        IGNORE_EVENTS_AT_STARTUP,
        MS_CHANNEL_CONNECT_EVENT,
        MS_CHANNEL_UNAUTHORIZED,
    )

    base = samsungtvws.SamsungTVWS
    if not (isinstance(base, type) and issubclass(base, conn_mod.SamsungTVWSConnection)):
        return base(
            host=host,
            port=port,
            token_file=token_file,
            name=name,
            timeout=timeout,
            key_press_delay=key_press_delay,
        )

    class _PinnedSamsungTVWS(base):  # type: ignore[valid-type, misc]
        def open(self):
            if self.connection:
                return self.connection
            if not self._is_ssl_connection():
                return super().open()

            # Verify TLS peer certificate BEFORE building/sending the WebSocket Upgrade carrying ?token=....
            tls_sock, fp = tls_opener(self.host, self.port, self.timeout, expected_fp)
            url = self._format_websocket_url(self.endpoint)
            try:
                ws = websocket.create_connection(
                    url,
                    self.timeout,
                    socket=tls_sock,
                    connection="Connection: Upgrade",
                )
            except Exception:
                with contextlib.suppress(OSError):
                    tls_sock.close()
                raise

            event: str | None = None
            try:
                while event is None or event in IGNORE_EVENTS_AT_STARTUP:
                    data = ws.recv()
                    response = ws_helper.process_api_response(data)
                    event = response.get("event", "*")
                    assert event
                    self._websocket_event(event, response)

                if event == MS_CHANNEL_UNAUTHORIZED:
                    raise ws_exc.UnauthorizedError(response)
                if event != MS_CHANNEL_CONNECT_EVENT:
                    raise ws_exc.ConnectionFailure(response)
            except Exception:
                with contextlib.suppress(Exception):
                    ws.close()
                raise

            self._check_for_token(response)
            self.connection = ws
            if on_fingerprint is not None:
                on_fingerprint(fp)
            return ws

    return _PinnedSamsungTVWS(
        host=host,
        port=port,
        token_file=token_file,
        name=name,
        timeout=timeout,
        key_press_delay=key_press_delay,
    )


class _Identity:
    """Remembers that the device at a host was checked and is the right one."""

    def __init__(self):
        self.host: str | None = None
        self.at = 0.0
        self.wrong_host: str | None = None
        self.reason: str | None = None  # why a check could not confirm the device (an err.* code)

    def fresh(self, host: str) -> bool:
        return self.host == host and time.time() - self.at < IDENTITY_CACHE_SECONDS

    def ok(self, host: str) -> None:
        self.host, self.at, self.wrong_host, self.reason = host, time.time(), None, None

    def wrong(self, host: str) -> None:
        self.host, self.at, self.wrong_host, self.reason = None, 0.0, host, None

    def unverified(self, reason: str) -> None:
        """Couldn't check anything (the config has no identifier, the device didn't answer).

        Not our device and not accused of being another one: simply not confirmed, so no commands.
        """
        self.host, self.at, self.wrong_host, self.reason = None, 0.0, None, reason

    def reset(self) -> None:
        self.host, self.at, self.wrong_host, self.reason = None, 0.0, None, None


class TextProgress:
    """How far one text-typing request has come (#92) — kept by the one who asked for the typing.

    One object belongs to one request and is handed to both its tries, so a retry repeats only the
    confirming key. Nothing is remembered on the TV: a second page typing something else gets its own
    progress and cannot make the first request type its string all over again.
    """

    def __init__(self) -> None:
        self.text: str | None = None  # in the TV's field already, waiting for the confirm


class SamsungTv:
    def __init__(
        self,
        cfg: TvConfig,
        extra_apps: dict[str, list[str]] | None = None,
        wifi_names: dict[str, str] | None = None,
        keep_alive: bool = False,
        host: str | None = None,
    ):
        self.cfg = cfg
        self.host = host or cfg.host
        self._wifi_names = wifi_names or {}
        # Only the long-running server pre-opens the remote channel. One-shot CLI
        # commands must not: every new connection can make the TV ask "Allow?" again.
        self.keep_alive = keep_alive
        self._extra_apps = extra_apps or {}
        self._catalog = app_catalog(self._extra_apps)  # which aliases exist; the probing order depends on the year
        self.year: int | None = None  # model year, from the platform code the TV reports ("22_…" -> 2022)
        self._http = requests.Session()
        self._http.trust_env = False  # never route LAN calls through a proxy
        self._lock = threading.Lock()
        self._ws = None
        self._apps: list[dict[str, str]] | None = None
        self._apps_at = 0.0
        self._apps_refreshing = threading.Lock()  # held while the list is refreshed in the background
        self._last_app: dict[str, str] | None = None  # the app last seen on screen: asked first
        self._scan_at = 0.0  # when every app was last asked
        self._scan_running = threading.Lock()  # held while every app is asked in the background
        self._identity = _Identity()
        self._arp_fn = discovery.read_arp
        self._tls_opener = open_pinned_tls
        self.switched_off = False  # turned off from the remote: missing on purpose, not searched for

    # --- address ----------------------------------------------------------------
    def set_host(self, host: str) -> None:
        """Move to a new address: drop the old connection and everything learnt there."""
        with self._lock:
            if host == self.host:
                return
            if self._ws is not None:
                with contextlib.suppress(Exception):  # already broken: closing may fail, that's fine
                    self._ws.close()
            self._ws = None
            self.host = host
            self._apps, self._apps_at = None, 0.0
            self._last_app, self._scan_at = None, 0.0
            self._identity.reset()

    @property
    def wrong_device(self) -> bool:
        """True when the last check found a different device at our address."""
        return self._identity.wrong_host == self.host

    @property
    def identity_reason(self) -> str | None:
        """Why the last check could not confirm the device (an err.* code); None when it confirmed."""
        return self._identity.reason

    # --- REST (no pairing needed) ---------------------------------------------
    def _rest(self, path: str, timeout: float = 3.0) -> dict[str, Any] | None:
        r = self._http.get(f"http://{self.host}:8001/api/v2/{path}", timeout=timeout)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def info(self) -> dict[str, Any]:
        data = self._rest("") or {}
        return data.get("device", {})

    def _check_identity(self, dev: dict[str, Any]) -> bool:
        self.year = discovery.model_year(dev.get("model")) or self.year
        want = discovery.normalize_mac(self.cfg.mac)
        if not want:
            # Nothing to check the device's own claim against (#55): the address may have moved to
            # anything, so an open port alone proves nothing — no commands until a MAC is configured.
            log.warning("%s: no MAC configured — identity can't be checked, commands are refused", self.cfg.id)
            self._identity.unverified("tv_mac_missing")
            return False
        claimed = discovery.normalize_mac(dev.get("wifiMac"))
        if claimed != want:
            log.warning("%s: %s is a different device (MAC %s)", self.cfg.id, self.host, dev.get("wifiMac"))
            self._identity.wrong(self.host)
            return False
        if self._identity.fresh(self.host):  # the ARP table agreed less than a minute ago
            return True
        # The claim is the device's own answer; the ARP table must agree before the pairing token or
        # any keys/text go there (a LAN device could otherwise pose as our TV).
        seen = discovery.arp_mac(self.host, self._arp_fn)
        if not seen or seen not in {want, discovery.normalize_mac(self.cfg.lan_mac)}:
            log.warning("%s: %s claims our MAC but ARP disagrees — not trusted", self.cfg.id, self.host)
            self._identity.wrong(self.host)
            return False
        self._identity.ok(self.host)
        return True

    def online(self) -> bool:
        """Reachable *and* it is our TV."""
        if not _port_open(self.host, 8001):
            return False
        if self._identity.fresh(self.host):
            return True
        try:
            return self._check_identity(self.info())
        except (requests.RequestException, ValueError):
            return False

    def installed_apps(self, refresh: bool = False) -> list[dict[str, str]]:
        """The catalog apps this TV has. Asked once; later refreshed in the background (the old list is
        returned meanwhile), so a status request never waits for every catalog id. refresh=True: ask now."""
        if refresh or self._apps is None:
            return self._probe_apps()
        if time.time() - self._apps_at >= APP_CACHE_SECONDS and self._apps_refreshing.acquire(blocking=False):

            def run() -> None:
                try:
                    self._probe_apps()
                except Exception:  # a background refresh must never take anything down
                    log.debug("%s: app list refresh failed", self.cfg.id, exc_info=True)
                finally:
                    self._apps_refreshing.release()

            threading.Thread(target=run, daemon=True, name=f"apps-{self.cfg.id}").start()
        return self._apps

    def _probe_apps(self) -> list[dict[str, str]]:
        found = []
        for alias, ids in app_catalog(self._extra_apps, self.year).items():  # ids seen on this year first
            for app_id in ids:
                try:
                    st = self._rest(f"applications/{app_id}")
                except requests.RequestException:
                    continue
                if st:
                    found.append({"alias": alias, "id": app_id, "name": st.get("name") or alias})
                    break
        have = {a["alias"] for a in found}
        for alias, app_id in self.cfg.assume_apps.items():
            if alias not in have:
                found.append({"alias": alias, "id": app_id, "name": alias})
        self._apps, self._apps_at = found, time.time()
        return found

    def discover_apps(self, timeout: float = 20) -> list[dict[str, str]] | None:
        """Ask the TV for its installed apps (works on older sets; 2022+ never answer).

        Returns None when the TV doesn't reply in time.
        """
        if not self.online():
            raise DeviceError(code="offline", name=self.cfg.name)
        result: dict[str, Any] = {}

        def worker():
            try:
                result["apps"] = self._remote().app_list()
            except Exception as e:  # reported below
                result["error"] = e

        with self._lock:
            t = threading.Thread(target=worker, daemon=True)
            t.start()
            t.join(timeout)
            if t.is_alive():
                self._ws = None  # abandon the stuck socket; a fresh one is opened next time
                return None
        if "error" in result:
            raise DeviceError(code="device_failed", name=self.cfg.name, detail=result["error"])
        return [{"id": str(a.get("appId")), "name": str(a.get("name"))} for a in result.get("apps") or []]

    def _visible(self, app: dict[str, str]) -> bool:
        try:
            st = self._rest(f"applications/{app['id']}", timeout=APP_CHECK_TIMEOUT)
        except requests.RequestException:
            return False
        return bool(st and st.get("visible"))

    def current_app(self, wait_for_scan: bool = True) -> str | None:
        """The app on screen. The last one seen is asked first (one request while it stays there).

        The other apps are asked by a scan, no more often than APP_SCAN_SECONDS: live TV or HDMI shows none
        of them, and asking each one by one every few seconds was most of the traffic to the TV.
        `wait_for_scan` says whether the caller can wait for it. The command line asks once and prints the
        answer, so it does. The page polls every five seconds and must not: a TV that answers slowly holds
        each app for APP_CHECK_TIMEOUT, so a full scan was seconds of a status request that showed nothing
        (#69). Without waiting, the scan runs in the background and the app it finds comes with the next poll.
        """
        if self._last_app is not None and self._visible(self._last_app):
            return self._last_app["name"]
        self._last_app = None
        now = time.time()
        if now - self._scan_at < APP_SCAN_SECONDS:
            return None
        self._scan_at = now
        apps = self._apps or []
        if not apps:
            return None
        if wait_for_scan:
            return self._scan(apps)
        if self._scan_running.acquire(blocking=False):  # one scan per TV at a time, however many polls ask
            threading.Thread(
                target=self._scan_in_background, args=(apps,), daemon=True, name=f"app-scan-{self.cfg.id}"
            ).start()
        return None

    def _scan(self, apps: list[dict[str, str]]) -> str | None:
        """Ask every app which one is on screen; the one that is gets asked first from now on."""
        with ThreadPoolExecutor(max_workers=min(8, len(apps))) as ex:
            seen = list(ex.map(self._visible, apps))
        self._last_app = next((a for a, on in zip(apps, seen, strict=True) if on), None)
        return self._last_app["name"] if self._last_app else None

    def _scan_in_background(self, apps: list[dict[str, str]]) -> None:
        try:
            self._scan(apps)
        except Exception:  # a background scan must never take anything down
            log.debug("%s: app scan failed", self.cfg.id, exc_info=True)
        finally:
            self._scan_running.release()

    def status(self, wait_for_scan: bool = True) -> dict[str, Any]:
        """wait_for_scan: see current_app — a status for the page's poll does not wait for a full scan."""
        out: dict[str, Any] = {
            "id": self.cfg.id,
            "kind": "tv",
            "name": self.cfg.name,
            "host": self.host,
            "online": False,
            "power": "off",
            "paired": self.cfg.token_file.exists(),
            "wake_on_lan": self.cfg.wake_on_lan,
            "has_mac": bool(self.cfg.mac),
        }
        if not _port_open(self.host, 8001):
            return out
        try:
            dev = self.info()
            if not self._check_identity(dev):
                if self._identity.reason:  # not another device: there was nothing to confirm
                    out["identity"] = self._identity.reason
                else:
                    out["wrong_device"] = True
                return out
            out["online"] = True
            out["model"] = dev.get("modelName")
            out["network"] = self.network_label(dev)
            out["wired"] = dev.get("networkType") == "wired"  # the page and the CLI say "cable" in their language
            # 2017 sets don't report PowerState; if they answer at all, they're on.
            out["power"] = dev.get("PowerState", "on")
            if out["power"] == "on":
                self.warm_up()
                out["apps"] = self.installed_apps()
                out["current_app"] = self.current_app(wait_for_scan=wait_for_scan)
        except (requests.RequestException, ValueError) as e:
            out["error"] = str(e)
        return out

    def network_label(self, dev: dict[str, Any]) -> str:
        """'Wi-Fi Home', or the raw access-point MAC when it has no label; '' for a cable (see "wired")."""
        if dev.get("networkType") == "wired":
            return ""
        bssid = str(dev.get("ssid") or "").lower()
        if not bssid:
            return "Wi-Fi"
        return "Wi-Fi " + self._wifi_names.get(bssid, bssid)

    # --- WebSocket remote (paired) --------------------------------------------
    def _expected_cert_pin(self) -> str | None:
        return read_cert_pin(self.cfg.cert_file, self.cfg.name)

    def _save_cert_pin(self, fp: str) -> None:
        try:
            current = read_cert_pin(self.cfg.cert_file, self.cfg.name)
        except DeviceError:
            current = None
        if current != fp:
            write_cert_pin(self.cfg.cert_file, fp)

    def _remote(self):
        if self._ws is None:
            paths.data_dir().mkdir(parents=True, exist_ok=True)
            _owner_only(self.cfg.token_file)  # tightens a token an older version left readable (#67)
            expected = self._expected_cert_pin()
            # key_press_delay defaults to 1 s *after every key* in samsungtvws — that
            # was the remote's lag. We space multi-key sequences ourselves instead.
            self._ws = _make_samsung_ws(
                host=self.host,
                port=8002,
                token_file=str(self.cfg.token_file),
                name=REMOTE_NAME,
                timeout=8,
                key_press_delay=0,
                expected_fp=expected,
                on_fingerprint=self._save_cert_pin if expected is None else None,
                tls_opener=self._tls_opener,
            )
        return self._ws

    def warm_up(self) -> None:
        """Open the remote channel in the background so the first press is instant.

        Only for paired TVs: on an unpaired one this would pop up the Allow prompt.
        """
        if not self.keep_alive or self._ws is not None or not self.cfg.token_file.exists():
            return

        def go():
            if not self._lock.acquire(blocking=False):
                return
            try:
                if self._ws is None:
                    self._remote().open()
            except Exception as e:
                log.info("warm-up %s failed: %s", self.cfg.id, e)
                self._ws = None
            finally:
                self._lock.release()
                _owner_only(self.cfg.token_file)  # the TV may have re-issued it while connecting (#67)

        threading.Thread(target=go, daemon=True).start()

    def _with_remote(self, fn):
        with self._lock:
            try:
                for attempt in (1, 2):
                    try:
                        return fn(self._remote())
                    except CertPinError as e:
                        # Never retry or downgrade when the TV's TLS certificate changed (#14).
                        log.warning("remote %s certificate check failed: %s", self.cfg.id, e)
                        if self._ws is not None:
                            with contextlib.suppress(Exception):
                                self._ws.close()
                        self._ws = None
                        raise DeviceError(code="cert_changed", name=self.cfg.name, host=self.host) from e
                    except DeviceError:
                        raise
                    except Exception as e:  # dropped socket: reconnect once
                        log.warning("remote %s failed (attempt %d): %s", self.cfg.id, attempt, e)
                        if self._ws is not None:
                            with contextlib.suppress(Exception):
                                self._ws.close()
                        self._ws = None
                        if attempt == 2:
                            raise DeviceError(code="device_failed", name=self.cfg.name, detail=e) from e
            finally:
                _owner_only(self.cfg.token_file)  # a TV that re-issued the token wrote it the library's way (#67)

    def _require_online(self) -> None:
        if not self.online():
            if self.wrong_device:
                raise DeviceError(code="wrong_device", name=self.cfg.name, host=self.host)
            if self._identity.reason:  # #55: no proof of identity — say which confirmation is missing
                raise DeviceError(code=self._identity.reason, name=self.cfg.name)
            raise DeviceError(code="offline", name=self.cfg.name)

    def pair(self, timeout: float = 45) -> None:
        """Open the remote channel; the TV shows an Allow prompt the first time."""
        self._require_online()
        paths.data_dir().mkdir(parents=True, exist_ok=True)
        # A pin that already exists is checked like on any connection (#14): pairing again must not quietly
        # trust a different certificate and hand it the old token. Only Home.repair() drops the pin first.
        expected = self._expected_cert_pin()
        seen_fp: list[str] = []
        tv = _make_samsung_ws(
            host=self.host,
            port=8002,
            token_file=str(self.cfg.token_file),
            name=REMOTE_NAME,
            timeout=timeout,
            expected_fp=expected,
            on_fingerprint=seen_fp.append,
            tls_opener=self._tls_opener,
        )
        try:
            tv.open()
        except CertPinError as e:
            log.warning("pairing %s certificate check failed: %s", self.cfg.id, e)
            raise DeviceError(code="cert_changed", name=self.cfg.name, host=self.host) from e
        except Exception as e:  # declined, timed out, connection dropped — all mean "not paired"
            raise DeviceError(code="not_allowed", name=self.cfg.name, detail=e) from e
        finally:
            with contextlib.suppress(Exception):
                tv.close()
            _owner_only(self.cfg.token_file)  # a token written just now by the library (#67)
        if not self.cfg.token_file.exists():
            raise DeviceError(code="no_token")
        if seen_fp and expected is None:
            write_cert_pin(self.cfg.cert_file, seen_fp[-1])

    def send_keys(self, keys: list[str]) -> list[str]:
        norm = [normalize_key(k) for k in keys]
        self._require_online()

        sent: list[str] = []

        def go(tv):
            # After a reconnect (_with_remote tries twice) carry on from the key that failed: the ones
            # already sent must not be sent again ("vol+ vol+ vol+" failing at the third made five).
            for k in norm[len(sent) :]:
                if sent:
                    time.sleep(0.15)  # spacing only between keys of one sequence
                tv.send_key(k)
                sent.append(k)
            return norm

        return self._with_remote(go)

    def send_text(self, text: str, submit: bool = False, progress: TextProgress | None = None) -> int:
        """Type into the text field currently open on the TV (search box, password...).

        progress belongs to one request (#92): whoever asks for the typing keeps it and hands the same
        object over when the action is tried again after a search found the TV at another address, so the
        text already in the field stays there and only the confirm goes out a second time. Without it this
        call keeps its own: a reconnect inside the call does not type twice, but the next request types
        from scratch.
        """
        if not text or len(text) > 256:
            raise DeviceError(code="text_length")
        self._require_online()
        if progress is None:
            progress = TextProgress()  # a call on its own remembers what it typed (#56)

        def go(tv):
            # #56: typing and the confirming end_text() are separate steps. Once the text is through, a
            # retry repeats the confirm only — retyping doubled the string in the field (like the
            # carried-over key list in send_keys). Both retries read the same progress: the one
            # _with_remote makes after a reconnect and the handler's second try after a search.
            # An error while typing leaves it untouched: that retry types everything.
            if progress.text != text:
                tv.send_text(text)
                progress.text = text  # #92: in the field now, so any retry of this request knows
            if submit:
                tv.end_text()
            return len(text)

        return self._with_remote(go)

    def resolve_app(self, app: str) -> str:
        for a in self.installed_apps():
            if app.lower() in (a["alias"].lower(), a["name"].lower()):
                return a["id"]
        if app in self._catalog:
            raise DeviceError(code="app_not_installed", app=app, name=self.cfg.name)
        if app.isdigit() or "." in app:
            return app
        raise DeviceError(code="unknown_app", app=app)

    def launch(self, app: str) -> str:
        self._require_online()
        app_id = self.resolve_app(app)
        # Built-in apps (org.tizen.*) start as native apps, store apps as deep links.
        app_type = "DEEP_LINK" if app_id.isdigit() else "NATIVE_LAUNCH"
        self._with_remote(lambda tv: tv.run_app(app_id, app_type=app_type))
        known = next((a for a in self._apps or [] if a["id"] == app_id), None)
        if known:
            self._last_app = known  # the next status asks this one first
        return app_id

    def wol_targets(self) -> tuple[str, ...]:
        """Broadcast addresses for Wake-on-LAN: the TV's last network, the laptop's, and the generic one.

        The laptop's network has its real mask (from the adapter); a TV in it uses the same broadcast.
        Anything else is taken as a /24.
        """
        local = discovery.default_local_ip()
        net = discovery.adapter_network(local, discovery.adapter_addresses()) if local else None
        tv_in_net = net is not None and ipaddress.IPv4Address(self.host) in net
        targets = [str(net.broadcast_address) if tv_in_net else subnet_broadcast(self.host)]
        if net is not None:
            targets.append(str(net.broadcast_address))
        elif local:
            targets.append(subnet_broadcast(local))
        targets.append("255.255.255.255")
        return tuple(dict.fromkeys(targets))

    def _power_state(self) -> str:
        """What the TV says about its power; a TV that dropped off since online() is just offline."""
        try:
            return self.info().get("PowerState", "on")
        except (requests.RequestException, ValueError) as e:
            raise DeviceError(code="offline", name=self.cfg.name) from e

    def power_on(self) -> str:
        if self.online():
            state = self._power_state()
            if state == "on":
                return "already on"
            self.send_keys(["KEY_POWER"])  # 2022 sets in network standby
            return "woken from standby"
        if not self.cfg.wake_on_lan or not self.cfg.mac:
            raise DeviceError(code="no_wol", name=self.cfg.name)
        send_wol(self.cfg.mac, self.wol_targets())
        self.switched_off = False
        return "wake-on-lan sent"

    def power_off(self) -> str:
        if not self.online() or self._power_state() != "on":
            return "already off"
        self.send_keys(["KEY_POWER"])
        self.switched_off = True
        return "turned off"

    def close(self) -> None:
        with self._lock:
            if self._ws is not None:
                try:
                    self._ws.close()
                finally:
                    self._ws = None


class CastSoundbar:
    def __init__(self, cfg: SoundbarConfig, host: str | None = None):
        self.cfg = cfg
        self.host = host or cfg.host
        self._lock = threading.Lock()
        self._cc = None
        self._identity = _Identity()
        self._arp_fn = discovery.read_arp

    def set_host(self, host: str) -> None:
        with self._lock:
            if host == self.host:
                return
            if self._cc is not None:
                with contextlib.suppress(Exception):
                    self._cc.disconnect(timeout=2)
            self._cc = None
            self.host = host
            self._identity.reset()

    @property
    def wrong_device(self) -> bool:
        return self._identity.wrong_host == self.host

    @property
    def identity_reason(self) -> str | None:
        """Why the last check could not confirm the device (an err.* code); None when it confirmed."""
        return self._identity.reason

    def online(self) -> bool:
        """Reachable *and* it is our soundbar (Cast UUID matches)."""
        if not _port_open(self.host, self.cfg.port):
            return False
        if self._identity.fresh(self.host):
            return True
        found = discovery.identify_cast(self.host)
        if found is not None and found != discovery.normalize_uuid(self.cfg.uuid):
            log.warning("%s: %s is a different Cast device", self.cfg.id, self.host)
            self._identity.wrong(self.host)
            return False
        if self.cfg.mac:  # the UUID is self-reported: the ARP table must confirm our MAC there
            if not discovery.mac_confirmed(self.host, self.cfg.mac, self._arp_fn):
                log.warning("%s: %s is not our soundbar (ARP disagrees)", self.cfg.id, self.host)
                self._identity.wrong(self.host)
                return False
        elif found is None:
            # No MAC to fall back to and the identity endpoint is silent (#55): an open port alone can't
            # tell us this is our bar — a temporary outage means "not confirmed", not "allowed".
            log.warning(
                "%s: %s named no Cast UUID and no MAC is configured — commands are refused", self.cfg.id, self.host
            )
            self._identity.unverified("cast_unconfirmed")
            return False
        self._identity.ok(self.host)
        return True

    def _cast(self):
        import pychromecast

        if self._cc is None:
            cc = pychromecast.get_chromecast_from_host(
                (self.host, self.cfg.port, uuid.UUID(self.cfg.uuid), None, self.cfg.name),
                tries=1,
                timeout=8,
            )
            try:
                cc.wait(timeout=8)
            except Exception:
                # the library's worker thread is already running: without this the client leaks past the retry
                with contextlib.suppress(Exception):
                    cc.disconnect(timeout=2)
                raise
            self._cc = cc
        return self._cc

    def _with_cast(self, fn):
        with self._lock:
            for attempt in (1, 2):
                try:
                    return fn(self._cast())
                except Exception as e:
                    log.warning("cast %s failed (attempt %d): %s", self.cfg.id, attempt, e)
                    if self._cc is not None:
                        with contextlib.suppress(Exception):
                            self._cc.disconnect(timeout=2)
                    self._cc = None
                    if attempt == 2:
                        raise DeviceError(code="device_failed", name=self.cfg.name, detail=e) from e

    def status(self, wait_for_scan: bool = True) -> dict[str, Any]:
        """wait_for_scan: nothing to scan here — the shape Home asks every device in (see SamsungTv.status)."""
        out: dict[str, Any] = {
            "id": self.cfg.id,
            "kind": "soundbar",
            "name": self.cfg.name,
            "host": self.host,
            "online": self.online(),
        }
        if self.wrong_device:
            out["wrong_device"] = True
        if not out["online"]:
            if self._identity.reason:  # not another device: there was nothing to confirm
                out["identity"] = self._identity.reason
            return out
        try:
            st = self._with_cast(lambda cc: cc.status)
            out["volume"] = round((st.volume_level or 0) * 100)
            out["muted"] = bool(st.volume_muted)
            out["app"] = st.display_name
        except DeviceError as e:
            out["error"] = str(e)
        return out

    def _require_online(self) -> None:
        if not self.online():
            if self.wrong_device:
                raise DeviceError(code="wrong_device", name=self.cfg.name, host=self.host)
            if self._identity.reason:  # #55: no proof of identity — say which confirmation is missing
                raise DeviceError(code=self._identity.reason, name=self.cfg.name)
            raise DeviceError(code="offline", name=self.cfg.name)

    def set_volume(self, level: int) -> int:
        level = max(0, min(100, int(level)))
        self._require_online()

        def go(cc):
            cc.set_volume(level / 100)
            return level

        return self._with_cast(go)

    def change_volume(self, delta: int) -> int:
        self._require_online()
        current = self._with_cast(lambda cc: round((cc.status.volume_level or 0) * 100))
        return self.set_volume(current + delta)

    def set_muted(self, muted: bool | None = None) -> bool:
        self._require_online()

        def go(cc):
            target = (not cc.status.volume_muted) if muted is None else muted
            cc.set_volume_muted(target)
            return target

        return self._with_cast(go)

    def close(self) -> None:
        with self._lock:
            if self._cc is not None:
                try:
                    self._cc.disconnect(timeout=2)
                finally:
                    self._cc = None


@contextlib.contextmanager
def _try_lock(lock: threading.Lock, busy: str):
    """Hold the lock, or refuse right away (DeviceError with the code `busy`) if someone else holds it."""
    if not lock.acquire(blocking=False):
        raise DeviceError(code=busy)
    try:
        yield
    finally:
        lock.release()


PAIRING_BUSY = "busy_pairing"  # error code

# A candidate of the setup wizard is numbered `c1.<search>`: the place in the list plus a token this one search
# got. The token is not a secret — it only tells the searches apart, so an id an older page still holds can
# never name a TV of a newer list (where the same number is another TV). Token and list are one snapshot,
# published together, so the token an id carries is always the token of the list it is checked against (#87).
CANDIDATE_ID = re.compile(r"c\d{1,4}\.([0-9a-f]{12})")


def _search_of(cid: Any) -> str | None:
    """Which search a candidate id came from (None: an id that was never ours, e.g. the bare `c1`)."""
    m = CANDIDATE_ID.fullmatch(cid) if isinstance(cid, str) else None
    return m.group(1) if m else None


class _Snapshot:
    """One device's last status (Home._status_of)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.result: dict[str, Any] | None = None
        self.host = ""
        self.at = 0.0


class Home:
    """All devices from the config, at their current addresses."""

    def __init__(
        self,
        config: Config,
        keep_alive: bool = False,
        book_path: Path | None = None,
        locate_fn=None,
        local_ip_fn=None,
        adapters_fn=None,
        find_tvs_fn=None,
    ):
        self.config = config
        self.book = discovery.AddressBook.load(book_path or paths.data_dir() / "addresses.json")
        known = self.book.hosts
        self.tvs = {
            k: SamsungTv(v, config.extra_apps, config.wifi_names, keep_alive, known.get(k))
            for k, v in config.tvs.items()
        }
        self.bars = {k: CastSoundbar(v, known.get(k)) for k, v in config.soundbars.items()}
        self._locate = locate_fn or discovery.locate
        self._local_ip = local_ip_fn or discovery.default_local_ip
        self._adapters = adapters_fn or discovery.adapter_addresses
        self._find_tvs = find_tvs_fn or discovery.find_tvs
        self._relocate_lock = threading.Lock()
        self._wall = time.time
        self._misses: dict[str, int] = {}  # device id -> background searches in a row that didn't find it
        self._next_search: dict[str, float] = {}  # device id -> not searched for in the background before
        self._searched_from: str | None = None  # this computer's address at the last search
        self._snapshots: dict[str, _Snapshot] = {}
        self._snapshots_lock = threading.Lock()
        self._clock = time.monotonic
        self._keep_alive = keep_alive
        self._search: tuple[str, dict[str, dict[str, Any]]] = ("", {})  # the wizard's last search: token and its list
        self._setup_lock = threading.Lock()  # one pairing at a time (wizard and re-pairing)
        self._config_lock = threading.Lock()  # one writer of devices.toml at a time
        # devices.toml couldn't be read (app mode starts anyway and the page shows this); nothing is written then
        self.config_error: paths.ConfigError | None = None

    def devices(self) -> list[SamsungTv | CastSoundbar]:
        return [*self.tvs.values(), *self.bars.values()]

    # --- setup wizard -------------------------------------------------------------
    @property
    def setup_needed(self) -> bool:
        return self.config.empty and self.config_error is None

    def setup_scan(self) -> list[dict[str, Any]]:
        """Find every TV for the wizard; each gets a candidate id (`cid`) for setup_pair.

        Pairing later accepts only these ids — never an address from the page. An id also says which
        search it came from, so a page that searched earlier cannot pair a TV its id now points at.
        Token and list are published in one step (#87): two pages that search at the same moment can
        take turns inside this method, and neither may be handed an id of the other's list.
        """
        found = self.scan_tvs()
        token = secrets.token_hex(6)  # a token for this search, guessed by nobody
        candidates = {f"c{i}.{token}": t for i, t in enumerate(found, 1)}  # the token stays this search's own
        self._search = (token, candidates)  # one assignment: a token without its list is never published
        return [{**t, "cid": cid} for cid, t in candidates.items()]

    def setup_pair(self, cid: str, name: str, timeout: float = 45) -> dict[str, Any]:
        """Pair a candidate from the last scan, then add it to devices.toml (only after the TV said yes).

        An id of an older search is refused (`search_stale`): another page searched meanwhile, and in the
        list we have now that number is another TV — precisely the one the person didn't choose.
        """
        token, candidates = self._search  # one search read: the id is checked against the list it came with (#87)
        if _search_of(cid) != token:
            raise DeviceError(code="search_stale" if token else "not_in_search")
        t = candidates.get(cid)
        if t is None:
            raise DeviceError(code="not_in_search")
        if t["configured"]:
            return {"id": t["configured"], "already": True}
        if not t["confirmed"]:
            raise DeviceError(code=t.get("note_code") or "not_confirmed")
        if self.config_error is not None:
            raise DeviceError(code="config_broken")
        if not self._setup_lock.acquire(blocking=False):
            raise DeviceError(code=PAIRING_BUSY)
        try:
            name = " ".join(name.split())[:40] or t["model"] or "TV"
            tv_id = paths.slugify(name, taken={*self.tvs, *self.bars})
            mac = ":".join(t["mac"][i : i + 2] for i in range(0, 12, 2))
            cfg = TvConfig(
                id=tv_id,
                name=name,
                host=t["host"],
                mac=mac,
                # an assumption: our 2017 set didn't wake over Wi-Fi; editable in settings
                wake_on_lan=(t["year"] or 0) >= 2018,
            )
            tv = SamsungTv(cfg, self.config.extra_apps, self.config.wifi_names, self._keep_alive)
            tv.pair(timeout)  # the TV asks "Allow?"; DeviceError if declined / timed out
            with self._config_lock:
                paths.add_tv_to_config(cfg)
            self.config.tvs[tv_id] = cfg
            self.tvs[tv_id] = tv
            t["configured"] = tv_id
            self.book.hosts[tv_id] = cfg.host
            with contextlib.suppress(OSError):
                self.book.save()
            return {"id": tv_id, "already": False}
        finally:
            self._setup_lock.release()

    # --- settings page ------------------------------------------------------------------
    def _device(self, kind: str, dev_id: str) -> SamsungTv | CastSoundbar:
        if kind == "tv":
            return self.tv(dev_id)
        if kind == "soundbar":
            return self.bar(dev_id)
        raise DeviceError(code="unknown_kind", kind=kind)

    def _write_config(self, fn, *args, **kwargs) -> None:
        """Change devices.toml; a config error becomes a DeviceError and the file stays as it was."""
        if self.config_error is not None:
            raise DeviceError(code="config_broken")
        with self._config_lock:
            try:
                fn(*args, **kwargs)
            except (KeyError, ValueError, OSError, paths.ConfigError) as e:
                raise DeviceError(code="config_not_changed", detail=e) from e

    def update_device(
        self, kind: str, dev_id: str, name: str | None = None, wake_on_lan: bool | None = None
    ) -> dict[str, Any]:
        """Rename a device and/or switch a TV's Wake-on-LAN; saved to devices.toml."""
        dev = self._device(kind, dev_id)
        if wake_on_lan and not dev.cfg.mac:
            raise DeviceError(code="wol_no_mac", name=dev.cfg.name)
        self._write_config(paths.update_device, kind, dev_id, name=name, wake_on_lan=wake_on_lan)
        changes: dict[str, Any] = {}
        if name is not None:
            changes["name"] = paths.clean_name(name)
        if wake_on_lan is not None:
            changes["wake_on_lan"] = bool(wake_on_lan)
        dev.cfg = dataclasses.replace(dev.cfg, **changes)
        (self.config.tvs if kind == "tv" else self.config.soundbars)[dev_id] = dev.cfg
        self.forget_status(dev_id)
        return {"id": dev_id, **changes}

    def remove_device(self, kind: str, dev_id: str) -> dict[str, Any]:
        """Forget a device: its section in devices.toml, its pairing token and its remembered address."""
        dev = self._device(kind, dev_id)
        self._write_config(paths.remove_device, kind, dev_id)
        with contextlib.suppress(Exception):
            dev.close()
        if kind == "tv":
            self.tvs.pop(dev_id, None)
            self.config.tvs.pop(dev_id, None)
            dev.cfg.token_file.unlink(missing_ok=True)
            dev.cfg.cert_file.unlink(missing_ok=True)
        else:
            self.bars.pop(dev_id, None)
            self.config.soundbars.pop(dev_id, None)
        self._search = ("", {})  # the last search's "already connected" marks are stale now
        if self.book.hosts.pop(dev_id, None) is not None:
            with contextlib.suppress(OSError):
                self.book.save()
        return {"removed": dev_id}

    def unpair(self, tv_id: str) -> dict[str, Any]:
        """Forget the TV's pairing token. The TV keeps tvpult in its own device list until removed there."""
        tv = self.tv(tv_id)
        with _try_lock(self._setup_lock, PAIRING_BUSY):
            try:
                tv.close()
            finally:
                had = tv.cfg.token_file.exists()
                tv.cfg.token_file.unlink(missing_ok=True)
                tv.cfg.cert_file.unlink(missing_ok=True)
        return {"id": tv_id, "unpaired": had}

    def repair(self, tv_id: str, timeout: float = 45) -> dict[str, Any]:
        """Pair a configured TV again (the TV may ask "Allow?"). If that fails, the old token comes back."""
        tv = self.tv(tv_id)
        with _try_lock(self._setup_lock, PAIRING_BUSY):
            token = tv.cfg.token_file
            cert = tv.cfg.cert_file
            old = token.read_bytes() if token.exists() else None
            old_cert = cert.read_bytes() if cert.exists() else None
            tv.close()
            token.unlink(missing_ok=True)
            cert.unlink(missing_ok=True)
            try:
                tv.pair(timeout)
            except Exception:
                if old is not None and not token.exists():
                    _write_owner_only(token, old)  # ours now, not the library's (#67)
                if old_cert is not None and not cert.exists():
                    _write_owner_only(cert, old_cert)
                raise
        return {"id": tv_id, "paired": True}

    def set_quick_apps(self, aliases: list[str]) -> list[str]:
        """The quick-launch row (app aliases, in order); saved to devices.toml."""
        self._write_config(paths.set_quick_apps, aliases)
        self.config.quick_apps[:] = list(dict.fromkeys(aliases))
        return list(self.config.quick_apps)

    def search(self) -> dict[str, str] | None:
        """ "Search again" from the settings: look for every device now.

        At most once per SEARCH_SECONDS: None means "searched a moment ago, not again yet".
        """
        if self._wall() - self.book.scanned_at < SEARCH_SECONDS:
            return None
        self.search_soon()
        return {dev_id: f.host for dev_id, f in self.relocate(force=True).items()}

    def tv(self, tv_id: str) -> SamsungTv:
        try:
            return self.tvs[tv_id]
        except KeyError:
            raise DeviceError(code="no_tv", id=tv_id, have=", ".join(self.tvs)) from None

    def bar(self, bar_id: str | None = None) -> CastSoundbar:
        if bar_id is None:
            if len(self.bars) == 1:
                return next(iter(self.bars.values()))
            raise DeviceError(code="which_soundbar" if self.bars else "no_soundbars", have=", ".join(self.bars))
        try:
            return self.bars[bar_id or ""]
        except KeyError:
            raise DeviceError(code="no_soundbar", id=bar_id, have=", ".join(self.bars)) from None

    # --- discovery --------------------------------------------------------------
    def _wanted(self) -> list[discovery.Wanted]:
        return [discovery.Wanted(t.cfg.id, "tv", mac=t.cfg.mac, lan_mac=t.cfg.lan_mac) for t in self.tvs.values()] + [
            discovery.Wanted(b.cfg.id, "cast", mac=b.cfg.mac, uuid=b.cfg.uuid, port=b.cfg.port)
            for b in self.bars.values()
        ]

    def subnets(self):
        return discovery.candidate_subnets(
            [self._local_ip()], [d.host for d in self.devices()], self.config.scan_subnets, self._adapters()
        )

    def scan_tvs(self) -> list[dict[str, Any]]:
        """Every Samsung TV on the network, configured or not (for `find --all` and the setup wizard).

        Each entry says which configured TV it is (`configured`: id or None).
        """
        by_mac = {discovery.normalize_mac(t.cfg.mac): t.cfg.id for t in self.tvs.values() if t.cfg.mac}
        out = []
        for s in self._find_tvs(self.subnets()):
            out.append(
                {
                    "host": s.host,
                    "mac": s.mac,
                    "model": s.model,
                    "name": s.name,
                    "year": s.year,
                    "confirmed": s.confirmed,
                    "note": s.note,
                    "note_code": s.note_code,
                    "configured": by_mac.get(s.mac),
                }
            )
        return out

    def relocate(self, force: bool = False) -> dict[str, discovery.Found]:
        """Search the network for the devices and move them to where they are now.

        Rate-limited (once per RESCAN_SECONDS, shared between processes through the address book)
        unless force. Only one search runs at a time. Returns what was found.
        """
        if not self._relocate_lock.acquire(blocking=False):
            return {}
        try:
            if not force and self._wall() - self.book.scanned_at < RESCAN_SECONDS:
                return {}
            self._searched_from = self._local_ip()
            hints = {d.cfg.id: d.host for d in self.devices()}
            found = self._locate(self._wanted(), self.subnets(), hints=hints)
            by_id = {d.cfg.id: d for d in self.devices()}
            for dev_id, where in found.items():
                dev = by_id.get(dev_id)
                if dev is None:
                    continue
                if dev.host != where.host:
                    log.warning("%s moved: %s -> %s (by %s)", dev_id, dev.host, where.host, where.how)
                    dev.set_host(where.host)
                self.book.hosts[dev_id] = where.host
            self.book.scanned_at = self._wall()
            try:
                self.book.save()
            except OSError as e:
                log.warning("address book not saved: %s", e)
            return found
        finally:
            self._relocate_lock.release()

    def relocate_in_background(self, missing: list[str] | None = None) -> None:
        threading.Thread(target=self._search_for, args=(missing or [],), daemon=True).start()

    def _search_for(self, missing: list[str]) -> None:
        """A background search for missing devices; those it doesn't find are looked for less often."""
        before = self.book.scanned_at
        found = self.relocate()
        if self.book.scanned_at == before:  # it didn't run (another search, or one a moment ago)
            return
        now = self._wall()
        for dev_id in missing:
            if dev_id in found:
                self._misses.pop(dev_id, None)
                self._next_search.pop(dev_id, None)
            else:
                misses = self._misses[dev_id] = self._misses.get(dev_id, 0) + 1
                self._next_search[dev_id] = now + SEARCH_BACKOFF[min(misses, len(SEARCH_BACKOFF)) - 1]

    def search_soon(self, dev_id: str | None = None) -> None:
        """Someone wants the device (a page opened, a button, "search again"): no backing off for it now."""
        for table in (self._misses, self._next_search):
            if dev_id is None:
                table.clear()
            else:
                table.pop(dev_id, None)

    def _search_due(self, missing: list[str]) -> bool:
        """Should the background search run for these missing devices now?"""
        if self._searched_from is not None and self._local_ip() != self._searched_from:
            self.search_soon()  # this computer moved to another network: everything may be elsewhere
            return True
        now = self._wall()
        return any(now >= self._next_search.get(dev_id, 0.0) for dev_id in missing)

    def ensure(self, dev: SamsungTv | CastSoundbar) -> bool:
        """Make sure dev is reachable; if not, search once. True if reachable now."""
        if dev.online():
            return True
        self.relocate()
        return dev.online()

    # --- status -------------------------------------------------------------------
    def status(self, rediscover: str = "none", wait_for_scan: bool = True) -> list[dict[str, Any]]:
        """rediscover: 'none' | 'background' (server) | 'wait' (CLI) — what to do about missing devices.

        wait_for_scan: see SamsungTv.current_app — the page's poll does not wait for a scan of the catalog.
        """
        devs = self.devices()
        with ThreadPoolExecutor(max_workers=len(devs) or 1) as ex:
            result = list(ex.map(lambda d: self._status_of(d, wait_for_scan), devs))
        for r in result:
            if r.get("online"):  # here again: start from the first step next time it goes missing
                self.search_soon(r["id"])
                if r["id"] in self.tvs:
                    self.tvs[r["id"]].switched_off = False
        missing = [
            d.cfg.id
            for d, r in zip(devs, result, strict=True)
            if not r.get("online") and not getattr(d, "switched_off", False)
        ]
        if missing and rediscover == "background":
            if self._search_due(missing):
                self.relocate_in_background(missing)
        elif missing and rediscover == "wait" and self.relocate():
            self.forget_status()
            with ThreadPoolExecutor(max_workers=len(devs) or 1) as ex:
                result = list(ex.map(lambda d: self._status_of(d, wait_for_scan), devs))
        return result

    def _status_of(self, dev: SamsungTv | CastSoundbar, wait_for_scan: bool = True) -> dict[str, Any]:
        """The device's status, asked at most once per STATUS_SECONDS whatever the number of open pages.

        Callers arriving while it is being asked wait for that answer instead of asking again, so a slow TV
        can't make requests pile up.
        """
        with self._snapshots_lock:
            snap = self._snapshots.setdefault(dev.cfg.id, _Snapshot())
        with snap.lock:
            now = self._clock()
            if snap.result is None or snap.host != dev.host or now - snap.at >= STATUS_SECONDS:
                snap.result, snap.host = dev.status(wait_for_scan), dev.host
                snap.at = self._clock()
            return snap.result

    def forget_status(self, dev_id: str | None = None) -> None:
        """After an action or a change: the next status asks the device again."""
        with self._snapshots_lock:
            for key, snap in self._snapshots.items():
                if dev_id is None or key == dev_id:
                    snap.result = None

    def close(self) -> None:
        for d in self.devices():
            d.close()
