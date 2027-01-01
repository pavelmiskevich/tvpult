"""#3: first-run setup wizard — writing the config safely, pairing only scanned candidates, the API."""

import sys
import threading
import tomllib

import pytest

from tvpult import config, i18n
from tvpult.config import Config, TvConfig, add_tv_to_config, load_config, slugify, toml_string
from tvpult.devices import DeviceError, Home, SamsungTv
from tvpult.discovery import TvSighting, normalize_mac
from tvpult.server import ApiError, dispatch

TV_A = "02:00:00:00:55:01"
TV_B = "02:00:00:00:32:01"
# The wizard's own tests use the documentation range (192.0.2.0/24), so a test can never name a real network.
HOST_A = "192.0.2.51"
HOST_B = "192.0.2.52"


# --- ids and TOML ---------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "name,expected",
    [
        ("Гостиная", "gostinaya"),
        ("Living room", "living-room"),
        ("Детская №2", "detskaya-2"),
        ("!!!", "tv"),
        ("", "tv"),
        ("Spalnya", "spalnya"),
    ],
)
def test_slugify(name, expected):
    assert slugify(name) == expected


def test_slugify_unique_and_short():
    assert slugify("Гостиная", taken={"gostinaya"}) == "gostinaya-2"
    assert slugify("Гостиная", taken={"gostinaya", "gostinaya-2"}) == "gostinaya-3"
    assert len(slugify("x" * 100)) <= 24


@pytest.mark.parametrize("value", ['say "hi"', "back\\slash", "line\nbreak", "tab\there", "bell\x07", "Пульт ✓"])
def test_toml_string_roundtrips(value):
    assert tomllib.loads(f"v = {toml_string(value)}")["v"] == value


# --- writing the config ------------------------------------------------------------------------------
def _tv(tv_id="living", name="Living room", host="192.168.1.50", mac=TV_A, wol=True):
    return TvConfig(id=tv_id, name=name, host=host, mac=mac, wake_on_lan=wol)


def test_add_tv_creates_a_new_config():
    add_tv_to_config(_tv())
    cfg = load_config()
    assert cfg.tvs["living"].host == "192.168.1.50" and cfg.tvs["living"].wake_on_lan
    assert "written by the setup wizard" in config.config_file().read_text(encoding="utf-8")


def test_add_tv_keeps_everything_already_there():
    path = config.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    original = (
        '# my notes — keep me\n[tv.bedroom]\nname = "Bedroom"\nhost = "192.168.1.51"\n'
        '[ui]\nquick_apps = ["youtube"]   # mine\n[apps]\nmyapp = "123"'
    )  # no newline at the end
    path.write_text(original, encoding="utf-8")
    add_tv_to_config(_tv(name='Tricky "name" \\ here'))
    text = path.read_text(encoding="utf-8")
    assert text.startswith(original)
    cfg = load_config()
    assert set(cfg.tvs) == {"bedroom", "living"}
    assert cfg.tvs["living"].name == 'Tricky "name" \\ here'
    assert cfg.quick_apps == ["youtube"] and cfg.extra_apps == {"myapp": ["123"]}


def test_add_tv_refuses_a_bad_id_and_writes_nothing():
    with pytest.raises(ValueError):
        add_tv_to_config(_tv(tv_id="bad id]\n[evil"))
    assert not config.config_file().exists()


def test_add_tv_duplicate_id_restores_the_old_file():
    add_tv_to_config(_tv())
    before = config.config_file().read_bytes()
    with pytest.raises(config.ConfigError):
        add_tv_to_config(_tv())  # same [tv.living] twice would break the file
    assert config.config_file().read_bytes() == before


# --- the wizard in Home ------------------------------------------------------------------------------
def _home(sightings, tvs=None):
    return Home(
        Config(tvs=tvs or {}),
        local_ip_fn=lambda: "192.168.1.20",
        adapters_fn=list,
        find_tvs_fn=lambda subnets: sightings,
    )


def _sighting(host="192.168.1.50", mac=TV_A, year=2022, confirmed=True, note="", note_code=""):
    return TvSighting(host, normalize_mac(mac), "QE65", "Samsung", year, confirmed, note, note_code)


def _tv_a():
    return _sighting(HOST_A, TV_A)


def _tv_b():
    return _sighting(HOST_B, TV_B, 2017)


def _scan(home):
    """The candidate ids of a search — tests take them from the search, they never write one out."""
    return [t["cid"] for t in home.setup_scan()]


def _place(cid, number):
    """An id of the same search but of another place in its list — one this search never gave out."""
    return f"c{number}.{cid.split('.')[1]}"


@pytest.fixture
def paired(monkeypatch):
    """Pretend the TV says yes; record what was paired."""
    calls = []

    def fake_pair(self, timeout=45):
        calls.append((self.cfg.id, self.host))
        self.cfg.token_file.parent.mkdir(parents=True, exist_ok=True)
        self.cfg.token_file.write_text("t", encoding="utf-8")

    monkeypatch.setattr(SamsungTv, "pair", fake_pair)
    return calls


def test_setup_needed_only_without_devices():
    assert _home([]).setup_needed
    assert not _home([], {"living": _tv()}).setup_needed


def test_scan_gives_candidate_ids():
    home = _home([_sighting(), _sighting("192.168.1.51", TV_B, 2017)])
    ids = _scan(home)
    assert [i.split(".")[0] for i in ids] == ["c1", "c2"]  # the place in this search
    assert len({i.split(".")[1] for i in ids}) == 1  # and one token saying which search it is (#53)


def test_pair_adds_the_tv_after_the_tv_agrees(paired):
    home = _home([_sighting(), _sighting("192.168.1.51", TV_B, 2017)])
    c1, c2 = _scan(home)
    assert home.setup_pair(c1, "  Гостиная  ") == {"id": "gostinaya", "already": False}
    assert home.setup_pair(c2, "Спальня") == {"id": "spalnya", "already": False}
    assert paired == [("gostinaya", "192.168.1.50"), ("spalnya", "192.168.1.51")]
    cfg = load_config()
    assert cfg.tvs["gostinaya"].name == "Гостиная" and cfg.tvs["gostinaya"].mac == TV_A
    assert cfg.tvs["gostinaya"].wake_on_lan and not cfg.tvs["spalnya"].wake_on_lan  # 2022 vs 2017
    assert set(home.tvs) == {"gostinaya", "spalnya"} and not home.setup_needed
    assert home.book.hosts["gostinaya"] == "192.168.1.50"


def test_pair_twice_is_already_configured(paired):
    home = _home([_sighting()])
    c1 = _scan(home)[0]
    home.setup_pair(c1, "A")
    assert home.setup_pair(c1, "B") == {"id": "a", "already": True}
    assert len(paired) == 1


def test_pair_same_name_gets_unique_ids(paired):
    home = _home([_sighting(), _sighting("192.168.1.51", TV_B)])
    c1, c2 = _scan(home)
    assert home.setup_pair(c1, "TV")["id"] == "tv"
    assert home.setup_pair(c2, "TV")["id"] == "tv-2"


def test_pair_skips_an_id_taken_by_a_soundbar(paired):
    bar = config.SoundbarConfig(id="bar", name="Bar", host="192.0.2.60", uuid="6f1c2a3b-1d2e-4f50-8a6b-00000000ba01")
    home = Home(
        Config(soundbars={"bar": bar}),
        local_ip_fn=lambda: "192.0.2.20",
        adapters_fn=list,
        find_tvs_fn=lambda subnets: [_sighting()],
    )
    cid = home.setup_scan()[0]["cid"]  # the id of this search, taken from its result — never written out by hand
    assert home.setup_pair(cid, "Бар")["id"] == "bar-2"  # the soundbar's id is taken: the wizard steps around it


def test_empty_name_falls_back_to_the_model(paired):
    home = _home([_sighting()])
    assert home.setup_pair(_scan(home)[0], "   ")["id"] == "qe65"


def test_pair_refuses_unknown_and_unconfirmed(paired):
    home = _home([_sighting(confirmed=False, note="the MAC it reports differs", note_code="tv_mac_differs")])
    c1 = _scan(home)[0]
    with pytest.raises(DeviceError, match="last search"):
        home.setup_pair(_place(c1, 9), "X")  # this search, a place in its list that isn't there
    with pytest.raises(DeviceError, match="differs"):
        home.setup_pair(c1, "X")
    assert paired == [] and not config.config_file().exists()


def test_declined_on_the_tv_writes_nothing(monkeypatch):
    def declined(self, timeout=45):
        raise DeviceError("not allowed on the TV")

    monkeypatch.setattr(SamsungTv, "pair", declined)
    home = _home([_sighting()])
    c1 = _scan(home)[0]
    with pytest.raises(DeviceError, match="not allowed"):
        home.setup_pair(c1, "X")
    assert not config.config_file().exists() and not home.tvs


def test_only_one_pairing_at_a_time(monkeypatch):
    started, release = threading.Event(), threading.Event()

    def slow_pair(self, timeout=45):
        started.set()
        release.wait(5)

    monkeypatch.setattr(SamsungTv, "pair", slow_pair)
    home = _home([_sighting(), _sighting("192.168.1.51", TV_B)])
    c1, c2 = _scan(home)
    t = threading.Thread(target=lambda: home.setup_pair(c1, "A"))
    t.start()
    assert started.wait(5)
    with pytest.raises(DeviceError, match="right now"):
        home.setup_pair(c2, "B")
    release.set()
    t.join(5)


# --- a candidate id belongs to one search (#53) ------------------------------------------------------------
def _home_between_two_searches(first, second):
    """A home where the network answers differently to the second search (a TV switched off between them)."""
    home = _home(first)
    left = [first, second]

    def find(subnets):
        if len(left) > 1:
            left.pop(0)
        return left[0]

    home._find_tvs = find
    return home


def test_the_old_tabs_id_no_longer_names_the_same_tv(paired):
    """Two tabs, two searches: the old tab's first id must not connect whatever is first now."""
    home = _home_between_two_searches([_tv_a(), _tv_b()], [_tv_b()])  # A switched off, so B is first now
    old = _scan(home)
    _scan(home)
    for cid in old:  # every id of the older search is dead, not only the one that moved
        with pytest.raises(DeviceError) as e:
            home.setup_pair(cid, "Гостиная")  # the old tab presses «Подключить», thinking it is still A
        assert e.value.code == "search_stale"
    assert paired == [] and not config.config_file().exists()  # nothing paired, devices.toml untouched
    for lang in ("ru", "en"):
        assert f"err.{e.value.code}" in i18n.strings(lang)  # the page and the command line can word it


def test_the_id_of_the_last_search_connects_that_tv(paired):
    """The other half of #53: a refused old id doesn't spoil the id this page has now."""
    home = _home_between_two_searches([_tv_a(), _tv_b()], [_tv_a(), _tv_b()])
    old = _scan(home)
    fresh = _scan(home)
    with pytest.raises(DeviceError) as e:
        home.setup_pair(old[0], "Гостиная")  # the old tab is still sure its first candidate is A
    assert e.value.code == "search_stale"
    assert home.setup_pair(fresh[0], "Гостиная") == {"id": "gostinaya", "already": False}
    assert paired == [("gostinaya", HOST_A)]  # the TV this search really found first
    assert load_config().tvs["gostinaya"].mac == TV_A


def test_two_searches_share_no_candidate_id(paired):
    """Every id says which search it came from, so one id can never mean two TVs; a bare `c1` is dead."""
    home = _home([_tv_a(), _tv_b()])
    first, second = _scan(home), _scan(home)
    assert not set(first) & set(second)
    assert all("." in cid and HOST_A not in cid and HOST_B not in cid for cid in first + second)  # never an address
    for dead in (first[0], "c1"):
        with pytest.raises(DeviceError) as e:
            home.setup_pair(dead, "X")
        assert e.value.code == "search_stale"
    assert paired == [] and not config.config_file().exists()


def test_a_stale_id_does_not_hold_up_the_current_one(monkeypatch):
    """Both tabs press «Подключить»: the older search's id is refused right away, the current one pairs."""
    started, release = threading.Event(), threading.Event()

    def slow_pair(self, timeout=45):
        started.set()
        release.wait(5)

    monkeypatch.setattr(SamsungTv, "pair", slow_pair)
    home = _home([_tv_a(), _tv_b()])
    old, fresh = _scan(home), _scan(home)
    t = threading.Thread(target=lambda: home.setup_pair(fresh[0], "A"))
    t.start()
    assert started.wait(5)
    with pytest.raises(DeviceError) as e:
        home.setup_pair(old[0], "B")  # the other tab, with an id of the search before
    assert e.value.code == "search_stale"  # not "another TV is being connected": this id was never one of ours
    release.set()
    t.join(5)
    assert set(home.tvs) == {"a"}


# --- two pages press «Искать» at the same moment (#87) ---------------------------------------------------------
SEARCH_ROUNDS = 200  # searches per page: the two only collide when they meet inside one search
HOST_A2 = "192.0.2.53"  # a second TV in page A's list: the list is put together one TV at a time
HOST_B2 = "192.0.2.54"


def _home_where_each_page_finds_its_own_tvs():
    """A home where every search answers with the TVs of the page that asked — two tabs, two lists."""
    home = _home([])
    seen = threading.local()
    home._find_tvs = lambda subnets: seen.tv  # each search sees its own TVs, as two searches on the LAN do
    return home, seen


def _page_a():
    return [_tv_a(), _sighting(HOST_A2, "02:00:00:00:55:02")]


def _page_b():
    return [_tv_b(), _sighting(HOST_B2, "02:00:00:00:32:02")]


def test_two_pages_searching_at_once_never_share_a_candidate_id(paired):
    """#87: two tabs search together and find different TVs — one id may never name two of them.

    The searches are repeated because the two threads only collide when they meet inside one search: a list has
    to be put together while the other search is publishing its own. An id both pages were given would pair one
    of them to a TV that page never saw.
    """
    home, seen = _home_where_each_page_finds_its_own_tvs()
    given, found = [[], []], [_page_a(), _page_b()]

    def search(which):
        seen.tv = found[which]
        for _ in range(SEARCH_ROUNDS):
            given[which] += [t["cid"] for t in home.setup_scan()]

    switches = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # let the two searches take turns, the way they do on a busy computer
    try:
        pages = [threading.Thread(target=search, args=(0,)), threading.Thread(target=search, args=(1,))]
        for page in pages:
            page.start()
        for page in pages:
            page.join(120)
    finally:
        sys.setswitchinterval(switches)

    assert given[0] and given[1] and not set(given[0]) & set(given[1]), "one id for the TVs of two searches"
    for cid, name, host in ((given[0][-1], "Таб A", HOST_A2), (given[1][-1], "Таб B", HOST_B2)):
        try:
            home.setup_pair(cid, name)  # and each page presses «Подключить» with the last id it was given
        except DeviceError as e:
            assert e.code == "search_stale", f"another page's list, said as {e.code}"
        else:
            assert paired[-1] == (slugify(name), host)  # the TV this page's own search showed it


def test_the_search_that_ends_last_owns_the_ids(paired):
    """The list published last is the one the ids name: the page that searched at the same moment is asked again."""
    home, seen = _home_where_each_page_finds_its_own_tvs()
    inside, finish = threading.Event(), threading.Event()
    slow = []

    def other_page():
        seen.tv = _page_a()
        inside.set()
        finish.wait(5)  # this page is still looking while the other one is already done
        slow.extend(t["cid"] for t in home.setup_scan())

    page = threading.Thread(target=other_page)
    page.start()
    assert inside.wait(5)
    seen.tv = _page_b()
    fast = [t["cid"] for t in home.setup_scan()]
    finish.set()
    page.join(5)

    for cid in fast:
        with pytest.raises(DeviceError) as e:
            home.setup_pair(cid, "Таб B")
        assert e.value.code == "search_stale"  # the slower search took these ids over when it ended
    assert home.setup_pair(slow[0], "Таб A")["already"] is False  # its own ids are the living ones now
    assert [host for _, host in paired] == [HOST_A]  # and only page A's first TV was paired


def test_samsung_pair_turns_library_errors_into_device_errors(monkeypatch):
    import samsungtvws

    class Refusing:
        def __init__(self, *a, **k):
            pass

        def open(self):
            raise RuntimeError("ms.channel.unauthorized")

        def close(self):
            pass

    monkeypatch.setattr(samsungtvws, "SamsungTVWS", Refusing)
    tv = SamsungTv(_tv())
    monkeypatch.setattr(tv, "online", lambda: True)
    with pytest.raises(DeviceError, match="not allowed"):
        tv.pair()


# --- the API ---------------------------------------------------------------------------------------------
def test_status_says_when_setup_is_needed():
    assert dispatch(_home([]), "GET", "/api/status", {})["setup"] is True


def test_api_scan_and_pair(paired):
    home = _home([_sighting()])
    tvs = dispatch(home, "POST", "/api/setup/scan", {})["tvs"]
    assert tvs[0]["cid"].startswith("c1.") and tvs[0]["confirmed"]
    assert dispatch(home, "POST", "/api/setup/pair", {"cid": tvs[0]["cid"], "name": "Кухня"})["id"] == "kuhnya"


OTHER_SEARCH = "0" * 12  # a search token of somebody else's search (the app's is random)


@pytest.mark.parametrize(
    "body,status,code",
    [
        ({}, 400, "bad_cid"),
        ({"cid": HOST_A}, 400, "bad_cid"),  # never an address from the page
        ({"cid": "c1", "name": "X"}, 400, "bad_cid"),  # an id that doesn't say which search it came from
        ({"cid": f"c1.{OTHER_SEARCH}", "name": "x" * 41}, 400, "bad_name"),
        ({"cid": f"c1.{OTHER_SEARCH}", "name": 5}, 400, "bad_name"),
        ({"cid": f"c7.{OTHER_SEARCH}", "name": "X"}, 409, "search_stale"),  # the id of an older search
    ],
)
def test_api_pair_validation(body, status, code):
    home = _home([_sighting()])
    home.setup_scan()
    with pytest.raises(ApiError) as e:
        dispatch(home, "POST", "/api/setup/pair", body)
    assert e.value.status == status and e.value.code == code


# --- #116: config write failure, orphan token, and TOCTOU under _setup_lock -----------------------------------
@pytest.mark.parametrize("exc", [PermissionError(13, "denied"), config.ConfigError(code="config_syntax", detail="bad")])
def test_setup_pair_config_write_error_cleans_token_and_returns_409(paired, monkeypatch, exc):
    def fail_add(cfg):
        raise exc

    monkeypatch.setattr(config, "add_tv_to_config", fail_add)
    home = _home([_sighting()])
    cid = _scan(home)[0]
    with pytest.raises(ApiError) as e:
        dispatch(home, "POST", "/api/setup/pair", {"cid": cid, "name": "Living"})
    assert e.value.status == 409 and e.value.code == "config_not_changed"
    assert not home.tvs
    assert not (config.data_dir() / "token-living.txt").exists()


def test_setup_pair_rechecks_configured_after_acquiring_lock(monkeypatch):
    home = _home([_sighting()])
    cid = _scan(home)[0]
    pair_calls = []

    def fake_pair(self, timeout=45):
        pair_calls.append(self.cfg.id)
        self.cfg.token_file.parent.mkdir(parents=True, exist_ok=True)
        self.cfg.token_file.write_text("t", encoding="utf-8")

    monkeypatch.setattr(SamsungTv, "pair", fake_pair)
    assert home.setup_pair(cid, "Living") == {"id": "living", "already": False}

    # Simulate a concurrent caller that observed t["configured"] == None before the first finished:
    # the candidate entry is cleared, and setup_pair must still detect the already-configured MAC under lock.
    token, candidates = home._search
    home._search = (token, {cid: {**candidates[cid], "configured": None}})
    assert home.setup_pair(cid, "Living") == {"id": "living", "already": True}
    assert pair_calls == ["living"]
    assert list(load_config().tvs) == ["living"]


def test_setup_pair_rechecks_search_snapshot_inside_lock(monkeypatch):
    home = _home([_sighting()])
    cid = _scan(home)[0]
    pair_calls = []
    monkeypatch.setattr(SamsungTv, "pair", lambda self, timeout=45: pair_calls.append(self.cfg.id))

    # Replace _search right as _setup_lock is acquired (simulating a rescan between pre-check and lock).
    real_lock = home._setup_lock

    class RescanOnAcquire:
        def acquire(self, blocking=True):
            ok = real_lock.acquire(blocking=blocking)
            if ok:
                home.setup_scan()
            return ok

        def release(self):
            real_lock.release()

    home._setup_lock = RescanOnAcquire()
    with pytest.raises(DeviceError) as e:
        home.setup_pair(cid, "Living")
    assert e.value.code == "search_stale"
    assert pair_calls == []
