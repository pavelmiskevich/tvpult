"""Small HTTP server: the remote page plus a JSON API.

Security model: the server listens on localhost; optionally on the laptop's Tailscale address (the tailnet
authenticates who can reach it) and, with --lan, on the home-network address — where every API call needs a
PIN session (see auth.py). Everywhere, two checks stop a random web page in the browser from driving the TVs:
  * the Host header must be one of our own names (blocks DNS rebinding);
  * every POST must carry the custom header X-Tvpult: 1 (a cross-site page can't
    add it without a CORS preflight, which this server never approves).
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import secrets
import socket
import socketserver
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any
from urllib.parse import urlsplit

from .auth import LanAuth, SignInError, cookie_token, device_label, set_cookie
from .catalog import UnknownKey, app_names
from .config import APP_ALIAS, MAX_QUICK_APPS, SECTIONS, clean_name, config_file, data_dir
from .devices import CANDIDATE_ID, DeviceError, Home, TextProgress
from .errors import TvpultError
from .i18n import page_strings, t

log = logging.getLogger(__name__)

_ROUTE = re.compile(r"^/api/(tv|bar)/([A-Za-z0-9_-]+)/([a-z]+)$")
MAX_BODY = 16 * 1024
MAX_KEYS = 20  # keys in one request: each holds the TV's channel for a moment
REQUEST_TIMEOUT = 10  # seconds a connection may stay silent (a body promised and never sent holds a thread)

# Nothing may put the remote in a frame (clickjacking: the clicks would come from our own page and pass every
# check). The page gets a full policy: it loads nothing from anywhere, its one script carries a fresh nonce.
NO_FRAMES = {"X-Frame-Options": "DENY"}
API_CSP = "default-src 'none'; frame-ancestors 'none'"
PAGE_CSP = (
    "default-src 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'nonce-{nonce}'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
_DEV_ID = re.compile(r"[A-Za-z0-9_-]{1,40}")


class ApiError(TvpultError):
    """An HTTP error answer: ApiError(400, "bad_name") — a code from errors.py, with parameters."""

    def __init__(self, status: int, code: str | None = None, message: str | None = None, **params: Any):
        super().__init__(message, code=code, **params)
        self.status = status

    @classmethod
    def from_error(cls, status: int, e: TvpultError) -> ApiError:
        """A device error as an API answer: same code, parameters and English text."""
        return cls(status, e.code, str(e), **e.params)


def dispatch(home: Home, method: str, path: str, body: dict[str, Any]) -> Any:
    """Route one API call. Pure apart from the device calls, so it is easy to test."""
    if method == "GET" and path == "/api/status":
        quick = getattr(getattr(home, "config", None), "quick_apps", [])
        out = {
            "devices": home.status(rediscover="background", wait_for_scan=False),  # the poll answers now (#69)
            "quick": quick,
            "setup": bool(getattr(home, "setup_needed", False)),
        }
        if (broken := getattr(home, "config_error", None)) is not None:  # app mode with a wrong devices.toml
            out["config_error"] = {**broken.payload(), "file": str(config_file())}
        return out
    if method != "POST":
        raise ApiError(HTTPStatus.NOT_FOUND, "not_found")
    if path == "/api/setup/scan":
        return {"tvs": home.setup_scan()}
    if path == "/api/setup/pair":
        cid, name = body.get("cid"), body.get("name", "")
        if not isinstance(cid, str) or not CANDIDATE_ID.fullmatch(cid):
            raise ApiError(HTTPStatus.BAD_REQUEST, "bad_cid")
        if not isinstance(name, str) or len(name) > 40:
            raise ApiError(HTTPStatus.BAD_REQUEST, "bad_name")
        try:
            return home.setup_pair(cid, name)
        except DeviceError as e:
            raise ApiError.from_error(HTTPStatus.CONFLICT, e) from e
    if path.startswith("/api/settings/"):
        try:
            return _settings(home, path.removeprefix("/api/settings/"), body)
        except DeviceError as e:
            raise ApiError.from_error(HTTPStatus.CONFLICT, e) from e
    m = _ROUTE.match(path)
    if not m:
        raise ApiError(HTTPStatus.NOT_FOUND, "not_found")
    kind, dev_id, action = m.groups()
    if (soon := getattr(home, "search_soon", None)) is not None:
        soon(dev_id)  # someone wants this device: if it's missing, no backing off
    if (forget := getattr(home, "forget_status", None)) is not None:
        forget(dev_id)  # the page asks for the status right after an action: show its effect, not a snapshot
    progress = TextProgress()  # #92: how far this one request got — its two tries share it, nobody else does
    try:
        return _act(home, kind, dev_id, action, body, progress)
    except DeviceError as first:
        if _found_elsewhere(home, kind, dev_id, action):
            try:
                return _act(home, kind, dev_id, action, body, progress)
            except DeviceError as e:
                raise ApiError.from_error(HTTPStatus.CONFLICT, e) from e
        raise ApiError.from_error(HTTPStatus.CONFLICT, first) from first


def _settings(home: Home, action: str, body: dict[str, Any]) -> Any:
    """The settings page: everything that used to need editing devices.toml by hand."""
    if action == "quick":
        apps = body.get("apps")
        if (
            not isinstance(apps, list)
            or len(apps) > MAX_QUICK_APPS
            or not all(isinstance(a, str) and APP_ALIAS.fullmatch(a) for a in apps)
        ):
            raise ApiError(HTTPStatus.BAD_REQUEST, "bad_apps", max=MAX_QUICK_APPS)
        return {"quick": home.set_quick_apps(apps)}
    if action == "search":
        found = home.search()
        return {"found": found or {}, "recent": found is None}
    if action not in ("device", "remove", "unpair", "pair"):
        raise ApiError(HTTPStatus.NOT_FOUND, "not_found")
    kind, dev_id = body.get("kind"), body.get("id")
    if kind not in SECTIONS or not isinstance(dev_id, str) or not _DEV_ID.fullmatch(dev_id):
        raise ApiError(HTTPStatus.BAD_REQUEST, "bad_device_ref")
    if action == "remove":
        return home.remove_device(kind, dev_id)
    if action == "device":
        name, wol = body.get("name"), body.get("wake_on_lan")
        if name is not None and (not isinstance(name, str) or not clean_name(name) or len(name) > 40):
            raise ApiError(HTTPStatus.BAD_REQUEST, "bad_name")
        if wol is not None and (not isinstance(wol, bool) or kind != "tv"):
            raise ApiError(HTTPStatus.BAD_REQUEST, "bad_wol")
        if name is None and wol is None:
            raise ApiError(HTTPStatus.BAD_REQUEST, "nothing_to_change")
        return home.update_device(kind, dev_id, name=name, wake_on_lan=wol)
    if kind != "tv":
        raise ApiError(HTTPStatus.BAD_REQUEST, "only_tvs_pair")
    return home.unpair(dev_id) if action == "unpair" else home.repair(dev_id)


def _found_elsewhere(home: Home, kind: str, dev_id: str, action: str) -> bool:
    """After a failed action: is the device unreachable here, and did a search find it somewhere?

    Not for power: an off TV is unreachable by nature, and searching would only delay Wake-on-LAN.
    """
    relocate = getattr(home, "relocate", None)
    if relocate is None or (kind, action) == ("tv", "power"):
        return False
    try:
        dev = home.tv(dev_id) if kind == "tv" else home.bar(dev_id)
    except DeviceError:
        return False  # unknown device id: nothing to search for
    if dev.online():
        return False  # it's there; the failure was something else
    return dev_id in relocate()


def _number(value: object) -> bool:
    """A whole number from JSON — not true/false, which Python counts as int."""
    return isinstance(value, int) and not isinstance(value, bool)


def _act(
    home: Home, kind: str, dev_id: str, action: str, body: dict[str, Any], progress: TextProgress | None = None
) -> Any:
    """Run one action. DeviceError propagates (dispatch decides about retrying).

    progress belongs to the request, not to the device: dispatch makes one for a call and passes the same
    one to the retry after a search found the device elsewhere, so an action with progress of its own —
    typing text (#92) — carries on where it stopped instead of starting over.
    """
    try:
        if kind == "tv":
            tv = home.tv(dev_id)
            if action == "key":
                keys = body.get("keys") or ([body["key"]] if "key" in body else [])
                if not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "keys_required")
                if len(keys) > MAX_KEYS:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "too_many_keys", max=MAX_KEYS)
                return {"sent": tv.send_keys(keys)}
            if action == "launch":
                app = body.get("app")
                if not isinstance(app, str) or not app:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "app_required")
                return {"launched": tv.launch(app)}
            if action == "text":
                text = body.get("text")
                if not isinstance(text, str) or not text:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "text_required")
                return {"typed": tv.send_text(text, submit=bool(body.get("submit")), progress=progress)}
            if action == "power":
                on = body.get("on")
                if not isinstance(on, bool):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "bad_on")
                return {"result": tv.power_on() if on else tv.power_off()}
        else:
            bar = home.bar(dev_id)
            if action == "volume":
                if _number(body.get("level")):
                    return {"volume": bar.set_volume(body["level"])}
                if _number(body.get("delta")):
                    return {"volume": bar.change_volume(body["delta"])}
                raise ApiError(HTTPStatus.BAD_REQUEST, "bad_volume")
            if action == "mute":
                muted = body.get("muted")
                if muted is not None and not isinstance(muted, bool):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "bad_muted")
                return {"muted": bar.set_muted(muted)}
    except UnknownKey as e:
        raise ApiError(HTTPStatus.BAD_REQUEST, "key_not_allowed", key=e) from e
    raise ApiError(HTTPStatus.NOT_FOUND, "not_found")


class Presence:
    """Who has the remote page open — so the desktop-shortcut mode can stop when the last one closes.

    Pages say hello every ~20 s (browsers slow timers in hidden tabs to about once a minute, hence the
    generous `stale`) and say bye when closed. Client ids are random 128-bit values generated by the
    page; bye is accepted only for an id that said hello, so a foreign site can't stop the server.
    """

    _ID = re.compile(r"^[0-9a-f]{32}$")

    def __init__(
        self, idle_exit: bool = False, grace: float = 8.0, stale: float = 180.0, startup: float = 120.0, clock=None
    ):
        import time as _time

        self._clock = clock or _time.monotonic
        self.idle_exit = idle_exit
        self.grace, self.stale, self.startup = grace, stale, startup
        self._clients: dict[str, float] = {}
        self._started = self._clock()
        self._empty_since: float | None = None
        self._lock = threading.Lock()

    def valid(self, client: Any) -> bool:
        return isinstance(client, str) and bool(self._ID.match(client))

    def hello(self, client: str) -> bool:
        """True for a page that just opened."""
        with self._lock:
            new = client not in self._clients
            self._clients[client] = self._clock()
            self._empty_since = None
            if new:
                log.info("remote page opened (%d open)", len(self._clients))
            return new

    def bye(self, client: str) -> bool:
        with self._lock:
            if self._clients.pop(client, None) is None:
                return False
            if not self._clients:
                self._empty_since = self._clock()
            log.info("remote page closed (%d open)", len(self._clients))
            return True

    def count(self) -> int:
        with self._lock:
            return len(self._clients)

    def should_exit(self) -> bool:
        if not self.idle_exit:
            return False
        now = self._clock()
        with self._lock:
            for cid, seen in list(self._clients.items()):
                if now - seen > self.stale:  # tab gone without a bye (crash, sleep, killed browser)
                    del self._clients[cid]
                    if not self._clients:
                        self._empty_since = now
            if self._clients:
                return False
            if self._empty_since is None:  # nobody ever opened the page
                return now - self._started > self.startup
            return now - self._empty_since >= self.grace  # grace: a reload says bye then hello


def host_allowed(host_header: str | None, allowed: set[str]) -> bool:
    if not host_header:
        return False
    try:
        hostname = urlsplit("//" + host_header).hostname or ""
    except ValueError:
        return False
    return hostname.lower() in allowed


def origin_ok(origin: str | None, host_header: str | None) -> bool:
    if origin is None:
        return True
    try:
        return urlsplit(origin).netloc.lower() == (host_header or "").lower()
    except ValueError:
        return False


I18N_SLOT = b"/*TVPULT_I18N*/null"
APPS_SLOT = b"/*TVPULT_APPS*/null"


def _embed(value: Any) -> bytes:
    # "<" escaped so no text in the data can close the <script> element.
    return json.dumps(value, ensure_ascii=False).replace("<", "\\u003c").encode("utf-8")


def _page(nonce: str = "") -> bytes:
    """The page with both dictionaries and the app names embedded: works offline and before sign-in (PIN).

    nonce: the script's nonce for this response's Content-Security-Policy.
    """
    page = resources.files("tvpult").joinpath("static/index.html").read_bytes()
    page = page.replace(I18N_SLOT, _embed(page_strings()), 1).replace(APPS_SLOT, _embed(app_names()), 1)
    return page.replace(b"<script>", f'<script nonce="{nonce}">'.encode(), 1) if nonce else page


def qr_data_uri(text: str) -> str:
    """The URL as a QR code, an SVG data: URI (drawn locally, nothing fetched)."""
    import segno

    return segno.make(text, error="m").svg_data_uri(scale=5, border=2, dark="#111318", light="#ffffff")


def make_handler(
    home: Home,
    allowed_hosts: set[str],
    presence: Presence | None = None,
    role: str = "local",
    auth: LanAuth | None = None,
    lan_url: str | None = None,
):
    """role: 'local' (this computer: everything, including the PIN), 'tailnet' (Tailscale vouches for the
    caller), or 'lan' (home network: every API call needs a PIN session)."""
    presence = presence or Presence()
    if role == "lan" and auth is None:
        raise ValueError("the LAN listener needs PIN sign-in")

    class Handler(BaseHTTPRequestHandler):
        server_version = "tvpult"
        timeout = REQUEST_TIMEOUT  # the socket's timeout: a silent client is dropped, not waited for

        def log_message(self, fmt, *args):  # every request (a status poll each 5 s) only at debug level
            log.debug("%s %s", self.address_string(), fmt % args)

        def _send(self, status: int, payload: bytes, ctype: str, headers: dict[str, str] | None = None) -> None:
            self._sent = True
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            headers = {**NO_FRAMES, "Content-Security-Policy": API_CSP, **(headers or {})}
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(payload)

        def _json(self, status: int, obj: Any, headers: dict[str, str] | None = None) -> None:
            self._send(
                status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", headers
            )

        def _err(self, status: int, code: str) -> None:
            self._json(status, ApiError(status, code).payload())

        def _guard(self) -> bool:
            if not host_allowed(self.headers.get("Host"), allowed_hosts):
                self._err(HTTPStatus.FORBIDDEN, "host_not_allowed")
                return False
            return True

        def _signed_in(self) -> bool:
            """On the LAN listener every API call needs a session; elsewhere nothing extra is needed."""
            if role != "lan":
                return True
            if auth.valid(cookie_token(self.headers.get("Cookie"))):
                return True
            self._err(HTTPStatus.UNAUTHORIZED, "pin_required")
            return False

        def _lan_info(self) -> dict[str, Any]:
            if auth is None or not lan_url:
                return {"enabled": False}
            from . import discovery

            # The listener and the QR code keep the address of the start; after a move to another network
            # the page says so (a restart picks the new one).
            moved = urlsplit(lan_url).hostname != discovery.default_local_ip()
            return {
                "enabled": True,
                "url": lan_url,
                "pin": auth.pin,
                "qr": qr_data_uri(lan_url),
                "sessions": auth.sessions(),
                "paused": auth.paused,
                "wrong_pins": auth.wrong_pins(),
                "moved": moved,
            }

        def _safe(self, fn) -> None:
            self._sent = False
            try:
                fn()
            except Exception:  # keep the server alive; the details go to the log, not to the caller
                log.exception("unhandled error")
                if not self._sent:
                    with contextlib.suppress(OSError):
                        self._err(HTTPStatus.INTERNAL_SERVER_ERROR, "internal")

        def do_GET(self):
            self._safe(self._do_GET)

        def _do_GET(self):
            if not self._guard():
                return
            try:
                path = urlsplit(self.path).path
            except ValueError:
                self._err(HTTPStatus.BAD_REQUEST, "bad_request")
                return
            if path in ("/", "/index.html"):  # the page holds no secrets: served to everyone allowed in
                nonce = secrets.token_urlsafe(16)
                self._send(
                    HTTPStatus.OK,
                    _page(nonce),
                    "text/html; charset=utf-8",
                    {"Content-Security-Policy": PAGE_CSP.format(nonce=nonce)},
                )
                return
            if path == "/api/lan":  # the PIN and the sessions: this computer only
                if role != "local":
                    self._err(HTTPStatus.NOT_FOUND, "not_found")
                    return
                self._json(HTTPStatus.OK, self._lan_info())
                return
            if path == "/api/profile":  # what this remote works with, for a start that asks (#89)
                if role != "local":
                    self._err(HTTPStatus.NOT_FOUND, "not_found")
                    return
                # spelled out fully, and by this process: its working folder is the only one that knows
                # which file a name without a folder means, and the one asking has a different folder
                self._json(
                    HTTPStatus.OK,
                    {"config": str(config_file().resolve()), "data_dir": str(data_dir().resolve())},
                )
                return
            if not self._signed_in():
                return
            self._handle("GET", path, {})

        def do_POST(self):
            self._safe(self._do_POST)

        def _do_POST(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY:
                self.close_connection = True
                self._err(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "too_large")
                return
            # Read the body before any refusal, so the client gets the answer
            # instead of a reset connection.
            try:
                raw = self.rfile.read(length)
            except OSError:  # TimeoutError included: a body promised and never sent
                self.close_connection = True
                return
            if len(raw) < length:  # the client went away mid-body
                self.close_connection = True
                return
            if not self._guard():
                return
            try:
                path = urlsplit(self.path).path
            except ValueError:
                self._err(HTTPStatus.BAD_REQUEST, "bad_request")
                return
            if path == "/api/bye":
                # Sent by navigator.sendBeacon on page close, which can't add custom headers.
                # Safe without X-Tvpult: it only works for a random client id that said hello.
                if not self._signed_in():
                    return
                try:
                    client = json.loads(raw or b"{}").get("client")
                except (ValueError, AttributeError):
                    client = None
                ok = presence.valid(client) and (role != "local" or presence.bye(client))
                self._json(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, {"bye": bool(ok)})
                return
            if self.headers.get("X-Tvpult") != "1" or not origin_ok(
                self.headers.get("Origin"), self.headers.get("Host")
            ):
                self._err(HTTPStatus.FORBIDDEN, "forbidden")
                return
            try:
                body = json.loads(raw or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                self._err(HTTPStatus.BAD_REQUEST, "bad_json")
                return
            if path == "/api/login":
                if role != "lan":
                    self._err(HTTPStatus.NOT_FOUND, "not_found")
                    return
                try:
                    token = auth.sign_in(
                        self.client_address[0], body.get("pin"), label=device_label(self.headers.get("User-Agent"))
                    )
                except SignInError as e:
                    self._json(e.status, e.payload())
                    return
                self._json(HTTPStatus.OK, {"ok": True}, {"Set-Cookie": set_cookie(token)})
                return
            if path.startswith("/api/lan/"):  # managing phone access: this computer only
                if role != "local" or auth is None:
                    self._err(HTTPStatus.NOT_FOUND, "not_found")
                    return
                if path == "/api/lan/revoke" and isinstance(body.get("id"), str):
                    self._json(HTTPStatus.OK, {"revoked": auth.revoke(body["id"])})
                elif path == "/api/lan/pin":
                    auth.renew_pin()
                    self._json(HTTPStatus.OK, self._lan_info())
                else:
                    self._err(HTTPStatus.BAD_REQUEST, "bad_request")
                return
            if not self._signed_in():
                return
            if path == "/api/hello":
                if not presence.valid(body.get("client")):
                    self._err(HTTPStatus.BAD_REQUEST, "bad_client")
                    return
                # shortcut mode lives as long as a window on this computer, not a phone
                if role == "local" and presence.hello(body["client"]) and hasattr(home, "search_soon"):
                    home.search_soon()  # a page just opened: look for missing devices without waiting
                self._json(HTTPStatus.OK, {"hello": True, "auto_exit": presence.idle_exit})
                return
            self._handle("POST", path, body)

        def _handle(self, method: str, path: str, body: dict[str, Any]) -> None:
            try:
                self._json(HTTPStatus.OK, dispatch(home, method, path, body))
            except ApiError as e:
                self._json(e.status, e.payload())
            except Exception:  # keep the server alive; the details go to the log, not to the caller
                log.exception("unhandled error")
                self._err(HTTPStatus.INTERNAL_SERVER_ERROR, "internal")

    return Handler


class Listener(ThreadingHTTPServer):
    """The HTTP server for one address. A port in use is refused on every system.

    On Windows SO_REUSEADDR (which HTTPServer sets) lets a second server bind a port another one is already
    listening on — two tvpults would quietly share it. There the port is taken exclusively instead.
    """

    daemon_threads = True
    if sys.platform == "win32":
        allow_reuse_address = False

    def server_bind(self) -> None:
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # Not HTTPServer.server_bind: it looks the address up in reverse DNS (socket.getfqdn) for a name
        # nothing here uses — seconds of waiting at start for an address the resolver doesn't know.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def serve(
    home: Home,
    binds: list[str],
    port: int,
    extra_names: set[str] | None = None,
    presence: Presence | None = None,
    on_ready=None,
    lan: str | None = None,
    auth: LanAuth | None = None,
) -> None:
    """Serve until Ctrl+C — or, with presence.idle_exit, until the last page is closed.

    binds: 127.0.0.1 ('local') and, with --tailnet, the Tailscale address ('tailnet').
    lan: the home-network address to listen on too — with PIN sign-in (auth) required there.
    """
    import time

    presence = presence or Presence()
    allowed = {"localhost", "127.0.0.1", *binds, *(extra_names or set())}
    allowed = {a.lower() for a in allowed}
    lan_url = f"http://{lan}:{port}/" if lan else None
    servers: list[Listener] = []

    def listen(addr: str, handler) -> None:
        try:
            servers.append(Listener((addr, port), handler))
        except OSError as e:  # the port is taken (another program, or tvpult with other options)
            for s in servers:  # don't leave the listeners made so far open
                s.server_close()
            raise DeviceError(code="port_busy", address=addr, port=port, other=port + 1, detail=e) from e

    for addr in binds:
        role = "local" if addr in ("127.0.0.1", "localhost") else "tailnet"
        listen(addr, make_handler(home, allowed, presence, role=role, auth=auth, lan_url=lan_url))
    if lan:
        if auth is None:
            raise ValueError("listening on the home network needs PIN sign-in")
        listen(lan, make_handler(home, {lan.lower()}, presence, role="lan", auth=auth, lan_url=lan_url))
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in servers]
    for thread in threads:  # (not `t`: that is the translation function)
        thread.start()
    for addr in binds:
        print(f"  http://{addr}:{port}/")
    if lan and not getattr(sys.stdout, "tvpult_log", False):
        # #54: windowless start (the shortcut via pythonw) prints into tvpult.log — the PIN stays off the
        # journal; on this computer the page shows it, and an interactive console still gets this line.
        print(t("cli.lan_line", url=lan_url, pin=auth.pin))
    # Devices may have moved since last time: look for any that don't answer where we left them.
    threading.Thread(target=lambda: home.status(rediscover="wait"), daemon=True).start()
    if on_ready:
        on_ready()
    try:
        while not presence.should_exit():
            time.sleep(1)
        log.info("last page closed — stopping")
    except KeyboardInterrupt:
        pass
    finally:
        for s in servers:
            s.shutdown()
        home.close()
