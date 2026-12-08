"""#37: small rough edges of the command line and the shortcut mode, one test (or a written decision) each."""

import json
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler

import pytest
import requests

from tvpult import cli, config, discovery
from tvpult.auth import COOKIE, LanAuth
from tvpult.config import Config, TvConfig
from tvpult.devices import DeviceError, Home, SamsungTv
from tvpult.i18n import use_lang
from tvpult.server import ApiError, Listener, Presence, dispatch, make_handler, serve


# --- 1. a busy port: one line, not a traceback; no listener left open -------------------------------------------
def test_a_busy_port_says_which_and_suggests_another():
    holder = Listener(("127.0.0.1", 0), BaseHTTPRequestHandler)  # another program on the port
    port = holder.server_address[1]
    try:
        with pytest.raises(DeviceError) as e:
            serve(Home(Config()), ["127.0.0.1"], port)
        assert e.value.code == "port_busy" and e.value.params["port"] == str(port)
        assert f"--port {port + 1}" in str(e.value)
    finally:
        holder.server_close()


def test_a_second_tvpult_cannot_share_the_port():
    first = Listener(("127.0.0.1", 0), BaseHTTPRequestHandler)
    try:
        with pytest.raises(OSError):  # Windows: SO_REUSEADDR would have let it in
            Listener(("127.0.0.1", first.server_address[1]), BaseHTTPRequestHandler)
    finally:
        first.server_close()


def test_when_the_second_listener_fails_the_first_is_closed():
    probe = Listener(("127.0.0.1", 0), BaseHTTPRequestHandler)  # find a free port
    port = probe.server_address[1]
    probe.server_close()
    with pytest.raises(DeviceError):  # the first listener opens, the second can't have the same address
        serve(Home(Config()), ["127.0.0.1", "127.0.0.1"], port)
    Listener(("127.0.0.1", port), BaseHTTPRequestHandler).server_close()  # the first one was let go


def test_cli_busy_port_is_one_line(capsys):
    holder = Listener(("127.0.0.1", 0), BaseHTTPRequestHandler)
    try:
        use_lang("en")
        assert cli.main(["serve", "--port", str(holder.server_address[1])]) == 1
        err = capsys.readouterr().err
        assert "is taken by another program" in err and "Traceback" not in err
    finally:
        holder.server_close()


# --- 2. `app` when one already runs without --lan ----------------------------------------------------------------
@pytest.mark.parametrize(("has_lan", "warned"), [(False, True), (True, False)])
def test_app_lan_on_a_running_remote_without_lan_says_so(monkeypatch, capsys, has_lan, warned):
    opened = []
    same = {"config": str(config.config_file().resolve()), "data_dir": str(config.data_dir().resolve())}
    monkeypatch.setattr(cli, "_our_server_running", lambda port: True)
    monkeypatch.setattr(cli, "_running_with_lan", lambda port: has_lan)
    monkeypatch.setattr(cli, "_running_profile", lambda port: same)  # #89 asks who holds the port first
    monkeypatch.setattr(cli, "_open_remote", opened.append)
    use_lang("en")
    try:
        assert cli.main(["app", "--lan"]) == 0
    finally:
        import logging

        for h in [h for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler)]:
            logging.getLogger().removeHandler(h)
            h.close()
    assert opened  # the window opens either way
    assert ("without phone access" in capsys.readouterr().err) == warned


# --- 3. the TV drops between online() and info() ------------------------------------------------------------------
def _tv():
    return SamsungTv(TvConfig(id="living", name="Living room", host="192.168.1.50"))


@pytest.mark.parametrize("action", ["power_on", "power_off"])
def test_a_tv_dropping_mid_way_is_offline_not_a_traceback(action):
    tv = _tv()
    tv.online = lambda: True

    def gone():
        raise requests.ConnectionError("gone")

    tv.info = gone
    with pytest.raises(DeviceError) as e:
        getattr(tv, action)()
    assert e.value.code == "offline"


# --- 4. a key sequence is never sent twice --------------------------------------------------------------------------
def test_a_reconnect_carries_on_from_the_key_that_failed(monkeypatch):
    monkeypatch.setattr("tvpult.devices.time.sleep", lambda s: None)
    tv = _tv()
    tv._require_online = lambda: None
    sent, failed = [], []

    class Remote:
        def send_key(self, key):
            if len(sent) == 2 and not failed:
                failed.append(key)
                raise ConnectionError("socket dropped")
            sent.append(key)

        def close(self):
            pass

    tv._remote = lambda: Remote()
    tv.send_keys(["vol+", "vol+", "vol+"])
    assert len(sent) == 3  # not five


# --- 5. `vol` arguments and which soundbar ------------------------------------------------------------------------
BARS = (
    '[soundbar.a]\nhost = "192.168.1.60"\nuuid = "6f1c2a3b-1d2e-4f50-8a6b-00000000ba01"\n'
    '[soundbar.b]\nhost = "192.168.1.61"\nuuid = "6f1c2a3b-1d2e-4f50-8a6b-00000000ba02"\n'
)


@pytest.mark.parametrize(
    ("args", "text"),
    [
        (["vol", ""], "is not a volume"),
        (["vol", "loud"], '"loud" is not a volume'),
        (["vol", "30"], "say which with --bar (a, b)"),
    ],
)
def test_vol_explains_itself(capsys, args, text):
    path = config.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(BARS, encoding="utf-8")
    use_lang("en")
    assert cli.main(args) == 1
    err = capsys.readouterr().err
    assert text in err and "Traceback" not in err and "None" not in err


def test_no_soundbar_at_all():
    with pytest.raises(DeviceError) as e:
        Home(Config(tvs={"t": TvConfig(id="t", name="T", host="192.168.1.50")})).bar()
    assert e.value.code == "no_soundbars"


# --- 6, 7. phones and shortcut mode -----------------------------------------------------------------------------------
class FakeHome:
    config = None
    setup_needed = False

    def status(self, rediscover="none", wait_for_scan=True):
        return []


def _server(role, auth, presence):
    handler = make_handler(
        FakeHome(), {"127.0.0.1"}, presence, role=role, auth=auth, lan_url="http://192.168.1.20:8765/"
    )
    srv = Listener(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _post(url, body, cookie=None):
    headers = {"X-Tvpult": "1", "Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = f"{COOKIE}={cookie}"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5) as r:
        return json.loads(r.read())


def test_a_phone_doesnt_keep_shortcut_mode_alive(tmp_path):
    # Decision: shortcut mode is the window on this computer. A phone's page doesn't count for "last page
    # closed", so closing the window stops the server (and the LAN listener) as before.
    auth = LanAuth(tmp_path / "s.json", pin="123456")
    presence = Presence(idle_exit=True)
    srv, base = _server("lan", auth, presence)
    try:
        token = auth.sign_in("192.168.1.30", "123456")
        assert _post(base + "/api/hello", {"client": "a" * 32}, token)["hello"]
        assert presence.count() == 0
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize(("now", "moved"), [("192.168.1.20", False), ("10.0.0.5", True)])
def test_the_computer_page_says_when_the_lan_address_changed(tmp_path, monkeypatch, now, moved):
    monkeypatch.setattr(discovery, "default_local_ip", lambda: now)
    srv, base = _server("local", LanAuth(tmp_path / "s.json"), Presence())
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(base + "/api/lan", timeout=5) as r:
            assert json.loads(r.read())["moved"] is moved
    finally:
        srv.shutdown()
        srv.server_close()


# --- 8. Wake-on-LAN with the real mask -------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("tv_host", "targets"),
    [
        ("192.168.2.50", ("192.168.3.255", "255.255.255.255")),  # in the laptop's /22
        ("10.0.0.50", ("10.0.0.255", "192.168.3.255", "255.255.255.255")),  # elsewhere: taken as a /24
    ],
)
def test_wol_uses_the_networks_real_mask(monkeypatch, tv_host, targets):
    monkeypatch.setattr(discovery, "default_local_ip", lambda: "192.168.0.20")
    monkeypatch.setattr(discovery, "adapter_addresses", lambda: [("192.168.0.20", 22)])
    tv = SamsungTv(TvConfig(id="living", name="L", host=tv_host))
    assert tv.wol_targets() == targets


# --- 9. #56: after a dropped confirm the text is typed once, not twice ----------------------------------------------
def test_a_reconnect_after_a_failed_end_text_types_the_text_once():
    # send_text() did typing and confirming in one retryable operation: when the socket dropped at
    # end_text() after the text had got through, the retry typed the whole string a second time.
    tv = _tv()
    tv._require_online = lambda: None
    typed, ended, failed = [], [], []

    class Remote:
        def send_text(self, text):
            typed.append(text)

        def end_text(self):
            if not failed:
                failed.append(1)
                raise ConnectionError("socket dropped")
            ended.append(1)

        def close(self):
            pass

    tv._remote = lambda: Remote()
    assert tv.send_text("hi", submit=True) == 2
    assert typed == ["hi"]  # not ["hi", "hi"]
    assert ended == [1]  # the confirm went out after the reconnect
    assert tv.send_text("yo", submit=True) == 2
    assert typed == ["hi", "yo"]  # the next call types again: "already typed" did not leak into it


def test_a_failure_while_typing_still_retries_the_typing():
    # #56's other half: an error on the typing stage means the text never got through, so the full retry
    # stays right — the split must not skip typing after an attempt that failed before the text landed.
    tv = _tv()
    tv._require_online = lambda: None
    typed, attempts = [], []

    class Remote:
        def send_text(self, text):
            attempts.append(1)
            if len(attempts) == 1:
                raise ConnectionError("socket dropped")
            typed.append(text)

        def end_text(self):
            pass

        def close(self):
            pass

    tv._remote = lambda: Remote()
    assert tv.send_text("hi", submit=True) == 2
    assert typed == ["hi"]  # the retry typed it, the first attempt only dropped


def test_a_confirm_that_keeps_failing_raises_after_typing_once():
    # both the typing and two confirms went bad: the caller gets DeviceError, but the TV field holds the
    # text once — a retry of the confirm must never retype.
    tv = _tv()
    tv._require_online = lambda: None
    typed = []

    class Remote:
        def send_text(self, text):
            typed.append(text)

        def end_text(self):
            raise ConnectionError("socket dropped")

        def close(self):
            pass

    tv._remote = lambda: Remote()
    with pytest.raises(DeviceError):
        tv.send_text("hi", submit=True)
    assert typed == ["hi"]


# --- 10. #92: the retry after a search confirms the text, it does not type it again ------------------------------
class _MovingHome:
    """The TV answers here, the confirm fails, a search finds the same TV at another address."""

    def __init__(self, tv):
        self.tv_ = tv
        self.moves = 0

    def tv(self, dev_id):
        return self.tv_

    def relocate(self, force=False):
        self.moves += 1
        self.tv_.online = lambda: True  # found: the action is run again, at the new address
        return {"living": discovery.Found("192.168.1.51", "mac")}


def test_a_retry_after_a_search_types_the_text_once():
    # one HTTP request, two tries: typing got through, both confirms dropped, the handler found the TV
    # at a new address and ran the action again — from the start, so the field held "hihi" (#92).
    tv = _tv()
    tv.online = lambda: False  # the first try: unreachable here, which is what makes the handler search
    tv._require_online = lambda: None
    typed = []

    class Remote:
        def send_text(self, text):
            typed.append(text)

        def end_text(self):
            raise ConnectionError("socket dropped")  # the confirm never gets through

        def close(self):
            pass

    tv._remote = lambda: Remote()
    home = _MovingHome(tv)
    with pytest.raises(ApiError) as e:
        dispatch(home, "POST", "/api/tv/living/text", {"text": "hi", "submit": True})
    assert e.value.status == 409  # the failed confirm is still reported to the page
    assert home.moves == 1
    assert typed == ["hi"]  # once, not twice: the second try only repeats the confirm


def test_a_new_request_types_again_after_a_failed_confirm():
    # the progress belongs to one request: the next thing the person sends is typed from scratch,
    # even the same string — otherwise a field the TV had cleared would stay empty forever.
    tv = _tv()
    tv._require_online = lambda: None
    typed, confirms = [], []

    class Remote:
        def send_text(self, text):
            typed.append(text)

        def end_text(self):
            if len(confirms) < 2:
                confirms.append(1)
                raise ConnectionError("socket dropped")

        def close(self):
            pass

    tv._remote = lambda: Remote()
    with pytest.raises(DeviceError):
        tv.send_text("hi", submit=True)  # typed once, both confirms dropped
    assert tv.send_text("hi", submit=True) == 2  # a new request, and this time the confirm gets through
    assert typed == ["hi", "hi"]


# --- 11. #92 review: one request's progress is not the TV's progress --------------------------------------------
class _HomeWithSearch:
    """The TV answers here, the confirm fails, a search finds it at another address.

    A search is a gap in time: while it runs the server is free to serve another page, so
    `during_search` is called inside it — before the failed action is tried again.
    """

    def __init__(self, tv):
        self.tv_ = tv
        self.during_search = None
        self.searches = 0

    def tv(self, dev_id):
        return self.tv_

    def relocate(self, force=False):
        self.searches += 1
        if self.searches == 1 and self.during_search is not None:
            self.during_search()
        self.tv_.online = lambda: True
        return {"living": discovery.Found("192.168.1.51", "mac")}


def test_another_request_during_the_search_does_not_make_the_first_type_again():
    # Request A types "first" and loses the confirm; while the handler searches, request B arrives and
    # types "second"; A is tried again. Progress kept on the TV belongs to both at once: B has
    # overwritten it, so A types its own string a second time and the field ends up
    # "first second first" (#92 review).
    tv = _tv()
    tv.online = lambda: False
    tv._require_online = lambda: None
    typed = []

    class Remote:
        def send_text(self, text):
            typed.append(text)

        def end_text(self):
            raise ConnectionError("socket dropped")  # no confirm ever gets through

        def close(self):
            pass

    tv._remote = lambda: Remote()
    home = _HomeWithSearch(tv)

    def second_request():
        with pytest.raises(ApiError):
            dispatch(home, "POST", "/api/tv/living/text", {"text": "second", "submit": True})

    home.during_search = second_request
    with pytest.raises(ApiError) as e:
        dispatch(home, "POST", "/api/tv/living/text", {"text": "first", "submit": True})
    assert e.value.status == 409
    assert home.searches == 2  # both requests were retried at the new address
    assert typed == ["first", "second"]  # each request typed once, neither repeated the other
