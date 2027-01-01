"""#33: the requests to a TV don't depend on how many pages are open, and a slow TV can't make them pile up."""

import threading
import time

from tvpult import devices
from tvpult.config import Config, TvConfig
from tvpult.devices import STATUS_SECONDS, Home, SamsungTv
from tvpult.server import dispatch


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _home():
    home = Home(
        Config(tvs={"living": TvConfig(id="living", name="L", host="192.168.1.50")}),
        local_ip_fn=lambda: None,
        adapters_fn=list,
    )
    asked = []

    def status(wait_for_scan=True):
        asked.append(home.tvs["living"].host)
        return {"id": "living", "kind": "tv", "online": True, "power": "on"}

    home.tvs["living"].status = status
    home.clock = home._clock = FakeClock()
    return home, asked


# --- one status per device, shared ---------------------------------------------------------------------
def _poll(pages: int, seconds: int = 30) -> int:
    home, asked = _home()
    start = home.clock.t
    for second in range(seconds + 1):
        home.clock.t = start + second
        for page in range(pages):
            if (second - page) % 5 == 0:  # each page polls every 5 s, a second apart from the others
                home.status()
    return len(asked)


def test_two_pages_ask_the_tv_no_more_than_one():
    assert _poll(pages=2) == _poll(pages=1) == 7  # 0, 5, … 30 s
    for pages in (4, 10):  # however many: never more than one request per STATUS_SECONDS
        assert _poll(pages) <= 30 / STATUS_SECONDS + 1


def test_callers_arriving_meanwhile_wait_for_the_same_answer():
    home, _ = _home()
    calls, gate = [], threading.Event()

    def slow_status(wait_for_scan=True):
        calls.append(1)
        gate.wait(2)
        return {"id": "living", "kind": "tv", "online": True}

    home.tvs["living"].status = slow_status
    results = []
    threads = [threading.Thread(target=lambda: results.append(home.status())) for _ in range(5)]
    for th in threads:
        th.start()
    time.sleep(0.2)
    gate.set()
    for th in threads:
        th.join(3)
    assert len(calls) == 1 and len(results) == 5


def test_an_action_or_a_move_asks_again():
    home, asked = _home()
    home.status()
    home.status()
    assert len(asked) == 1
    home.tvs["living"].send_keys = lambda keys: keys
    dispatch(home, "POST", "/api/tv/living/key", {"keys": ["ok"]})
    home.status()
    assert len(asked) == 2  # the page refreshes right after a button: it shows the result, not a snapshot
    home.tvs["living"].host = "192.168.1.77"
    home.status()
    assert asked[-1] == "192.168.1.77"
    home.clock.t += STATUS_SECONDS
    home.status()
    assert len(asked) == 4


# --- the app on screen ---------------------------------------------------------------------------------
APPS = [{"alias": a, "id": i, "name": a.title()} for a, i in (("youtube", "1"), ("netflix", "2"), ("okko", "3"))]


def _tv(on_screen, gate=None):
    """A TV with a catalog of three apps; `gate`, while closed, keeps it from answering any of them."""
    tv = SamsungTv(TvConfig(id="living", name="L", host="192.168.1.50"))
    tv._apps, tv._apps_at = list(APPS), time.time()
    asked = []

    def rest(path, timeout=3.0):
        app_id = path.rsplit("/", 1)[1]
        asked.append(app_id)
        if gate is not None:
            gate.wait(2)
        return {"visible": app_id == on_screen[0]}

    tv._rest = rest
    return tv, asked


def _wait_for(what, seconds: float = 3.0) -> bool:
    """A scan that runs in the background needs a moment; the answer it finds is what we wait for."""
    for _ in range(int(seconds / 0.02)):
        if what():
            return True
        time.sleep(0.02)
    return False


def _scanned(tv) -> bool:
    """The one who asked for a scan takes the lock and holds it until the scan is over, so once it is free the
    scan has really finished and what it found is in front of us."""
    return _wait_for(lambda: not tv._scan_running.locked())


def test_a_caller_that_waits_gets_the_app_at_once():
    """The command line asks once, prints the answer and leaves, so for it the scan is part of the ask."""
    tv, asked = _tv(["3"])
    assert tv.current_app() == "Okko" and sorted(asked) == ["1", "2", "3"]


def test_a_poll_is_not_held_by_a_scan():
    """#69: the page asks every five seconds, and a TV that answers nothing must not hold that answer back."""
    gate = threading.Event()
    tv, asked = _tv([None], gate)
    assert tv.current_app(wait_for_scan=False) is None  # answered, although the TV has answered nothing yet
    assert _wait_for(lambda: len(asked) == 3)  # the scan is on its way, just somewhere else
    gate.set()
    assert _scanned(tv)


def test_the_last_app_seen_is_asked_first_and_alone():
    on_screen = ["2"]
    tv, asked = _tv(on_screen)
    assert tv.current_app() == "Netflix" and sorted(asked) == ["1", "2", "3"]
    asked.clear()
    assert tv.current_app(wait_for_scan=False) == "Netflix" and asked == ["2"]  # one request while it stays


def test_an_app_found_in_the_background_shows_on_the_next_poll():
    on_screen = [None]
    tv, asked = _tv(on_screen)
    assert tv.current_app(wait_for_scan=False) is None
    assert _scanned(tv)  # the scan is over: nothing the catalog knows was on screen
    assert tv.current_app(wait_for_scan=False) is None and sorted(asked) == ["1", "2", "3"]  # asked once
    on_screen[0] = "3"  # someone opens Okko
    tv._scan_at -= devices.APP_SCAN_SECONDS  # a scan is due, as it is every APP_SCAN_SECONDS
    assert tv.current_app(wait_for_scan=False) is None  # again, the scan is no part of this answer
    assert _scanned(tv)
    asked.clear()
    assert tv.current_app(wait_for_scan=False) == "Okko" and asked == ["3"]  # the next poll says it


def test_live_tv_doesnt_ask_every_app_every_time():
    """#69: polls come every five seconds; the whole catalog is still asked once per APP_SCAN_SECONDS."""
    on_screen = [None]  # live TV or HDMI: no app visible
    tv, asked = _tv(on_screen)
    assert tv.current_app(wait_for_scan=False) is None
    assert _scanned(tv)
    for _ in range(4):  # polls keep coming, before APP_SCAN_SECONDS has passed
        assert tv.current_app(wait_for_scan=False) is None
    assert sorted(asked) == ["1", "2", "3"]  # not one request more


def test_a_scan_doesnt_stack_up_behind_a_slow_tv():
    """The worst case from the issue: a TV that answers slowly, with polls arriving the whole time."""
    tv = SamsungTv(TvConfig(id="living", name="L", host="192.168.1.50"))
    tv._apps, tv._apps_at = list(APPS), time.time()
    started, gate = [], threading.Event()

    def visible(app):
        started.append(app["id"])
        gate.wait(2)  # the TV is slow to answer every app
        return False

    tv._visible = visible
    assert tv.current_app(wait_for_scan=False) is None
    assert _wait_for(lambda: len(started) == 3)  # one scan is on its way
    for _ in range(5):  # polls keep arriving, each one saying a scan is due
        tv._scan_at -= devices.APP_SCAN_SECONDS
        assert tv.current_app(wait_for_scan=False) is None
    assert len(started) == 3  # and not one of them started a second scan behind the first
    gate.set()
    assert _wait_for(lambda: not tv._scan_running.locked())


def test_the_pages_poll_is_answered_without_waiting_for_a_scan():
    home, _ = _home()
    how = []

    def status(wait_for_scan=True):
        how.append(wait_for_scan)
        return {"id": "living", "kind": "tv", "online": True, "power": "on"}

    home.tvs["living"].status = status
    dispatch(home, "GET", "/api/status", {})
    assert how == [False]  # /api/status: the page asks every five seconds
    home.forget_status()
    home.status(rediscover="wait")  # the command line waits for the answer
    assert how == [False, True]


def _answered_home(monkeypatch):
    """A Home with a real TV in it, reachable and on, that reports nothing but is slow about the apps."""
    home = Home(
        Config(tvs={"living": TvConfig(id="living", name="L", host="192.168.1.50")}),
        local_ip_fn=lambda: None,
        adapters_fn=list,
    )
    monkeypatch.setattr(devices, "_port_open", lambda host, port: True)
    tv = home.tvs["living"]
    tv.info = lambda: {"modelName": "M", "networkType": "wired", "PowerState": "on"}
    tv._check_identity = lambda dev: True
    tv.warm_up = lambda: None
    return home, tv


def test_the_status_route_answers_while_a_tv_is_slow(monkeypatch):
    """#69: the whole catalog used to be asked inside /api/status — for seconds, on a TV that answers slowly.

    The gate is still closed when the route answers, which is only possible if it did not wait for the scan.
    """
    home, tv = _answered_home(monkeypatch)
    started, gate = [], threading.Event()

    def visible(app):
        started.append(app["id"])
        gate.wait(2)
        return False

    tv._visible, tv._apps, tv._apps_at = visible, list(APPS), time.time()
    device = dispatch(home, "GET", "/api/status", {})["devices"][0]
    assert device["online"] and device["current_app"] is None
    assert _wait_for(lambda: len(started) == 3)  # the scan is on its way, but not in this answer
    gate.set()
    assert _wait_for(lambda: not tv._scan_running.locked())


def test_an_app_started_from_the_remote_is_asked_first():
    tv, asked = _tv([None])
    tv._require_online = lambda: None
    tv._with_remote = lambda fn: None
    tv.launch("okko")
    assert tv._last_app["id"] == "3"


# --- the app list ------------------------------------------------------------------------------------------
def test_an_old_app_list_is_refreshed_in_the_background():
    tv = SamsungTv(TvConfig(id="living", name="L", host="192.168.1.50"))
    old = [APPS[0]]
    tv._apps, tv._apps_at = old, time.time() - devices.APP_CACHE_SECONDS - 1
    started, gate = [], threading.Event()

    def probe():
        started.append(1)
        gate.wait(2)
        tv._apps, tv._apps_at = list(APPS), time.time()
        return tv._apps

    tv._probe_apps = probe
    assert tv.installed_apps() is old  # at once, with the old list
    assert tv.installed_apps() is old and len(started) <= 1  # one refresh at a time
    gate.set()
    for _ in range(50):
        if tv._apps is not old:
            break
        time.sleep(0.02)
    assert tv.installed_apps() == APPS and len(started) == 1


def test_the_page_polls_one_at_a_time():
    page = (devices.paths.PACKAGE_DIR / "static" / "index.html").read_text(encoding="utf-8")
    assert "if (refreshing) { refreshAgain = true; return; }" in page


# --- #113: the app probe stops at a dead network and never caches what it did not learn -------------------------
def _probing_tv(reply):
    """A TV whose REST answers come from `reply(app_id, n)`; returns it with the list of ids asked."""
    tv = SamsungTv(TvConfig(id="living", name="L", host="192.168.1.50"))
    asked = []

    def rest(path, timeout=3.0):
        app_id = path.rsplit("/", 1)[1]
        asked.append(app_id)
        return reply(app_id, len(asked))

    tv._rest = rest
    return tv, asked


def test_probe_stops_on_the_first_network_failure_and_caches_nothing():
    import requests

    def dead(app_id, n):
        raise requests.ConnectTimeout("no answer")

    tv, asked = _probing_tv(dead)
    assert tv._probe_apps() == []
    assert len(asked) == 1  # not one timeout for each of the ~20 ids in the catalog
    assert tv._apps is None and tv._apps_at == 0.0  # the next ask probes again instead of trusting "no apps"


def test_a_failed_refresh_keeps_the_last_good_list():
    import requests

    def dead(app_id, n):
        raise requests.ConnectionError("gone")

    tv, asked = _probing_tv(dead)
    old = list(APPS)
    tv._apps, tv._apps_at = old, 123.0
    assert tv._probe_apps() == old
    assert tv._apps is old and tv._apps_at == 123.0  # the TV is back later: the buttons never went missing
    assert len(asked) == 1


def test_an_app_the_tv_refuses_is_skipped_not_taken_for_a_dead_network():
    import requests

    def reply(app_id, n):
        if n == 1:
            raise requests.HTTPError("500 for this one id")
        return {"name": "Something"}

    tv, asked = _probing_tv(reply)
    found = tv._probe_apps()
    assert found and tv._apps == found and tv._apps_at > 0
    assert len(asked) > 1  # it went on to the other ids


def test_the_startup_search_does_not_wait_for_an_app_scan():
    """The first page's status request waits behind this thread on the device's lock: it must not run a scan."""
    from tvpult import server

    asked = []
    done = threading.Event()

    class Home_:
        def status(self, rediscover="none", wait_for_scan=True):
            asked.append((rediscover, wait_for_scan))
            done.set()
            return []

        def close(self):
            pass

    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server.serve(Home_(), ["127.0.0.1"], port, presence=server.Presence(idle_exit=True, startup=-1))
    assert done.wait(5)
    assert asked == [("wait", False)]
