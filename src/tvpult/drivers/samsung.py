"""Samsung Tizen TV driver (REST :8001 + WebSocket :8002) (#12)."""

from __future__ import annotations

import contextlib
import ipaddress
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import requests

from .. import config as paths
from .. import discovery
from ..catalog import app_catalog, normalize_key
from ..config import TvConfig
from ..wol import send_wol, subnet_broadcast
from .base import TvBrand

log = logging.getLogger(__name__)


def _devmod():
    # Looked up lazily so tests monkeypatching tvpult.devices._port_open or cache constants keep working.
    from .. import devices

    return devices


class SamsungTv:
    def __init__(
        self,
        cfg: TvConfig,
        extra_apps: dict[str, list[str]] | None = None,
        wifi_names: dict[str, str] | None = None,
        keep_alive: bool = False,
        host: str | None = None,
    ):
        devmod = _devmod()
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
        self._identity = devmod._Identity()
        self._arp_fn = discovery.read_arp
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
        if not _devmod()._port_open(self.host, 8001):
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
        if time.time() - self._apps_at >= _devmod().APP_CACHE_SECONDS and self._apps_refreshing.acquire(blocking=False):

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
        devmod = _devmod()
        if not self.online():
            raise devmod.DeviceError(code="offline", name=self.cfg.name)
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
            raise devmod.DeviceError(code="device_failed", name=self.cfg.name, detail=result["error"])
        return [{"id": str(a.get("appId")), "name": str(a.get("name"))} for a in result.get("apps") or []]

    def _visible(self, app: dict[str, str]) -> bool:
        try:
            st = self._rest(f"applications/{app['id']}", timeout=_devmod().APP_CHECK_TIMEOUT)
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
        if now - self._scan_at < _devmod().APP_SCAN_SECONDS:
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
        if not _devmod()._port_open(self.host, 8001):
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
    def _remote(self):
        from samsungtvws import SamsungTVWS

        devmod = _devmod()
        if self._ws is None:
            paths.data_dir().mkdir(parents=True, exist_ok=True)
            devmod._owner_only(self.cfg.token_file)  # tightens a token an older version left readable (#67)
            # key_press_delay defaults to 1 s *after every key* in samsungtvws — that
            # was the remote's lag. We space multi-key sequences ourselves instead.
            self._ws = SamsungTVWS(
                host=self.host,
                port=8002,
                token_file=str(self.cfg.token_file),
                name=devmod.REMOTE_NAME,
                timeout=8,
                key_press_delay=0,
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
                _devmod()._owner_only(self.cfg.token_file)  # the TV may have re-issued it while connecting (#67)

        threading.Thread(target=go, daemon=True).start()

    def _with_remote(self, fn):
        devmod = _devmod()
        with self._lock:
            try:
                for attempt in (1, 2):
                    try:
                        return fn(self._remote())
                    except Exception as e:  # dropped socket: reconnect once
                        log.warning("remote %s failed (attempt %d): %s", self.cfg.id, attempt, e)
                        if self._ws is not None:
                            with contextlib.suppress(Exception):
                                self._ws.close()
                        self._ws = None
                        if attempt == 2:
                            raise devmod.DeviceError(code="device_failed", name=self.cfg.name, detail=e) from e
            finally:
                devmod._owner_only(self.cfg.token_file)  # a TV that re-issued the token wrote it the library's way

    def _require_online(self) -> None:
        devmod = _devmod()
        if not self.online():
            if self.wrong_device:
                raise devmod.DeviceError(code="wrong_device", name=self.cfg.name, host=self.host)
            if self._identity.reason:  # #55: no proof of identity — say which confirmation is missing
                raise devmod.DeviceError(code=self._identity.reason, name=self.cfg.name)
            raise devmod.DeviceError(code="offline", name=self.cfg.name)

    def pair(self, timeout: float = 45) -> None:
        """Open the remote channel; the TV shows an Allow prompt the first time."""
        from samsungtvws import SamsungTVWS

        devmod = _devmod()
        self._require_online()
        paths.data_dir().mkdir(parents=True, exist_ok=True)
        tv = SamsungTVWS(
            host=self.host,
            port=8002,
            token_file=str(self.cfg.token_file),
            name=devmod.REMOTE_NAME,
            timeout=timeout,
        )
        try:
            tv.open()
        except Exception as e:  # declined, timed out, connection dropped — all mean "not paired"
            raise devmod.DeviceError(code="not_allowed", name=self.cfg.name, detail=e) from e
        finally:
            with contextlib.suppress(Exception):
                tv.close()
            devmod._owner_only(self.cfg.token_file)  # a token written just now by the library (#67)
        if not self.cfg.token_file.exists():
            raise devmod.DeviceError(code="no_token")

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

    def send_text(self, text: str, submit: bool = False, progress: Any = None) -> int:
        """Type into the text field currently open on the TV (search box, password...).

        progress belongs to one request (#92): whoever asks for the typing keeps it and hands the same
        object over when the action is tried again after a search found the TV at another address, so the
        text already in the field stays there and only the confirm goes out a second time. Without it this
        call keeps its own: a reconnect inside the call does not type twice, but the next request types
        from scratch.
        """
        devmod = _devmod()
        if not text or len(text) > 256:
            raise devmod.DeviceError(code="text_length")
        self._require_online()
        if progress is None:
            progress = devmod.TextProgress()  # a call on its own remembers what it typed (#56)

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
        devmod = _devmod()
        for a in self.installed_apps():
            if app.lower() in (a["alias"].lower(), a["name"].lower()):
                return a["id"]
        if app in self._catalog:
            raise devmod.DeviceError(code="app_not_installed", app=app, name=self.cfg.name)
        if app.isdigit() or "." in app:
            return app
        raise devmod.DeviceError(code="unknown_app", app=app)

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
            raise _devmod().DeviceError(code="offline", name=self.cfg.name) from e

    def power_on(self) -> str:
        if self.online():
            state = self._power_state()
            if state == "on":
                return "already on"
            self.send_keys(["KEY_POWER"])  # 2022 sets in network standby
            return "woken from standby"
        if not self.cfg.wake_on_lan or not self.cfg.mac:
            raise _devmod().DeviceError(code="no_wol", name=self.cfg.name)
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


SAMSUNG = TvBrand(
    id="samsung",
    label="Samsung Tizen",
    driver_cls=SamsungTv,
    discover=discovery.find_tvs,
    identify=discovery.identify_tv,
)
