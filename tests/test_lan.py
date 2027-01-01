"""#7: phones on the home network sign in with a PIN; the PIN and sessions stay on the computer."""

import json
import os
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from tvpult import config
from tvpult.auth import (
    COOKIE,
    LOCK_SECONDS,
    PER_ADDRESS_FAILS,
    TOTAL_FAILS,
    TOTAL_WINDOW,
    LanAuth,
    SignInError,
    cookie_token,
    new_pin,
    set_cookie,
)
from tvpult.server import make_handler


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def auth(tmp_path, clock):
    return LanAuth(tmp_path / "sessions.json", clock=clock, pin="123456")


# --- the PIN and sessions --------------------------------------------------------------------
def test_new_pin_is_six_digits():
    pins = {new_pin() for _ in range(50)}
    assert all(len(p) == 6 and p.isdigit() for p in pins) and len(pins) > 1


def test_sign_in_gives_a_session(auth):
    token = auth.sign_in("192.168.1.30", "123456", "Phone")
    assert len(token) == 64 and auth.valid(token)
    assert not auth.valid("0" * 64) and not auth.valid(None) and not auth.valid("short")


def test_only_hashes_are_stored(auth, tmp_path):
    token = auth.sign_in("192.168.1.30", "123456")
    stored = (tmp_path / "sessions.json").read_text(encoding="utf-8")
    assert token not in stored and len(json.loads(stored)["sessions"][0]["token_hash"]) == 64


def test_sessions_survive_a_restart_and_expire(tmp_path, clock, auth):
    token = auth.sign_in("192.168.1.30", "123456")
    again = LanAuth(tmp_path / "sessions.json", clock=clock)
    assert again.valid(token)
    clock.t += 31 * 86400
    assert not again.valid(token)
    assert LanAuth(tmp_path / "sessions.json", clock=clock).sessions() == []


@pytest.mark.parametrize("pin", ["000000", "12345", "1234567", "", None, 123456, ["123456"]])
def test_wrong_pins_are_refused(auth, pin):
    with pytest.raises(SignInError) as e:
        auth.sign_in("192.168.1.30", pin)
    assert e.value.status == 401


def test_too_many_wrong_pins_lock_that_address_only(auth, clock):
    for _ in range(PER_ADDRESS_FAILS):
        with pytest.raises(SignInError):
            auth.sign_in("192.168.1.66", "000000")
    with pytest.raises(SignInError) as e:
        auth.sign_in("192.168.1.66", "123456")  # even the right PIN, while locked
    assert e.value.status == 429
    assert auth.valid(auth.sign_in("192.168.1.30", "123456"))  # someone else is fine
    clock.t += LOCK_SECONDS + 1
    assert auth.valid(auth.sign_in("192.168.1.66", "123456"))


def test_many_addresses_together_get_only_so_many_guesses(auth, clock):
    # #31: a device on the Wi-Fi can use every address of a /24; the per-address lock alone allowed
    # ~1,250 guesses per 10 minutes. Now at most TOTAL_FAILS are ever checked, whatever the addresses.
    checked = 0
    for minute in range(24 * 60):  # a day: 250 addresses, each trying as fast as its own lock allows
        clock.t += 60
        for host in range(1, 251):
            try:
                auth.sign_in(f"192.168.1.{host}", "000000")
            except SignInError as e:
                checked += e.code == "wrong_pin"
                if e.code == "pin_paused":
                    break  # (the rest of this minute's addresses would get the same answer)
    assert checked == TOTAL_FAILS and auth.paused  # the whole day long
    with pytest.raises(SignInError) as e:
        auth.sign_in("192.168.1.30", "123456")  # even the right PIN: paused for everyone
    assert e.value.status == 429 and e.value.code == "pin_paused"
    clock.t += 10 * TOTAL_WINDOW  # time alone doesn't end the pause …
    with pytest.raises(SignInError):
        auth.sign_in("192.168.1.30", "123456")
    pin = auth.renew_pin()  # … a new PIN on the computer does
    assert not auth.paused and auth.wrong_pins() == 0
    assert auth.valid(auth.sign_in("192.168.1.30", pin))


def test_wrong_pins_age_out_and_the_right_pin_clears_them(auth, clock):
    for i in range(TOTAL_FAILS - 1):
        with pytest.raises(SignInError):
            auth.sign_in(f"10.0.{i}.1", "000000")
    assert auth.wrong_pins() == TOTAL_FAILS - 1 and not auth.paused
    clock.t += TOTAL_WINDOW + 1
    assert auth.wrong_pins() == 0  # honest typos over a long-running server don't add up
    with pytest.raises(SignInError):
        auth.sign_in("10.0.0.1", "000000")
    auth.sign_in("10.0.0.2", "123456")
    assert auth.wrong_pins() == 0


def test_no_entry_is_kept_per_address_forever(auth, clock):
    with pytest.raises(SignInError):
        auth.sign_in("10.0.0.1", "000000")
    auth.sign_in("10.0.0.2", "123456")
    clock.t += LOCK_SECONDS + 1
    auth.wrong_pins()
    assert auth._fails == {}


def test_expired_sessions_leave_the_list(auth, clock):
    auth.sign_in("192.168.1.30", "123456")
    clock.t += 31 * 86400
    assert auth.sessions() == []


def test_revoke_and_renew(auth):
    token = auth.sign_in("192.168.1.30", "123456", "Phone")
    sid = auth.sessions()[0]["id"]
    assert sid not in token
    assert auth.revoke(sid) and not auth.valid(token) and not auth.revoke(sid)
    old = auth.pin
    assert auth.renew_pin() != old or auth.pin != old


# --- one data dir, two `serve --lan` instances (#65) ------------------------------------------------
# Two instances can share sessions.json. The file on disk is the truth about sessions: an instance
# re-reads it before touching the list, so a revocation in one takes effect in the other and the
# next write there unions with the disk instead of overwriting it with a stale copy.


@pytest.fixture
def store(tmp_path):
    return tmp_path / "sessions.json"


def test_signed_in_in_one_instance_is_valid_in_the_other(store, clock):
    a = LanAuth(store, clock=clock, pin="123456")
    b = LanAuth(store, clock=clock, pin="123456")
    token = a.sign_in("192.0.2.10", "123456", "Phone")
    assert b.valid(token)  # b sees the session a just wrote


def test_revoked_in_one_instance_stops_working_in_the_other(store, clock):
    a = LanAuth(store, clock=clock, pin="123456")
    token = a.sign_in("192.0.2.10", "123456")
    b = LanAuth(store, clock=clock, pin="123456")  # started after: it has the session, as any phone call showed
    assert a.revoke(a.sessions()[0]["id"])  # the phone is revoked at a's computer
    assert not b.valid(token)  # b drops it without a restart (#65: b kept answering from its copy)
    assert b.sessions() == []


def test_both_instances_keep_sessions_from_both(store, clock):
    a = LanAuth(store, clock=clock, pin="123456")
    b = LanAuth(store, clock=clock, pin="123456")
    ta = a.sign_in("192.0.2.10", "123456", "Phone 1")
    tb = b.sign_in("192.0.2.11", "123456", "Phone 2")  # on main this wrote b's stale copy over a's
    assert {s["label"] for s in a.sessions()} == {s["label"] for s in b.sessions()} == {"Phone 1", "Phone 2"}
    assert all(a.valid(t) and b.valid(t) for t in (ta, tb))
    assert len(json.loads(store.read_text(encoding="utf-8"))["sessions"]) == 2


def test_a_revoked_session_is_not_resurrected_by_the_other_writing(store, clock):
    a = LanAuth(store, clock=clock, pin="123456")
    tx = a.sign_in("192.0.2.10", "123456", "Phone 1")
    xid = a.sessions()[0]["id"]
    b = LanAuth(store, clock=clock, pin="123456")  # the second instance started later and saw x
    ty = b.sign_in("192.0.2.11", "123456", "Phone 2")
    assert a.revoke(xid)  # at a's computer
    tz = b.sign_in("192.0.2.12", "123456", "Phone 3")  # b writes again — on main its stale copy
    disk = {s["id"] for s in json.loads(store.read_text(encoding="utf-8"))["sessions"]}  # revived x
    assert xid not in disk
    assert disk == {s["id"] for s in b.sessions()}
    zid = next(s["id"] for s in b.sessions() if s["label"] == "Phone 3")
    assert b.revoke(zid)  # a later revoke by b must not revive x either
    assert xid not in {s["id"] for s in json.loads(store.read_text(encoding="utf-8"))["sessions"]}
    assert not b.valid(tx) and b.valid(ty) and not b.valid(tz)


def test_reopening_the_store_sees_only_live_sessions(store, clock):
    a = LanAuth(store, clock=clock, pin="123456")
    tx = a.sign_in("192.0.2.10", "123456")
    a.revoke(a.sessions()[0]["id"])
    b = LanAuth(store, clock=clock, pin="123456")
    tb = b.sign_in("192.0.2.11", "123456")
    again = LanAuth(store, clock=clock)
    assert again.valid(tb) and not again.valid(tx)
    assert [s["id"] for s in again.sessions()] == [s["id"] for s in b.sessions()]


def test_share_stays_per_instance(store, clock):
    # wrong-PIN protection guards one process/port; sharing it would shift the "5 per address" meaning,
    # so b keeps its own counters even over the same file
    a = LanAuth(store, clock=clock, pin="123456")
    b = LanAuth(store, clock=clock, pin="123456")
    for _ in range(PER_ADDRESS_FAILS):
        with pytest.raises(SignInError):
            a.sign_in("192.0.2.20", "000000")
    with pytest.raises(SignInError) as e:
        a.sign_in("192.0.2.20", "123456")
    assert e.value.status == 429
    assert b.valid(b.sign_in("192.0.2.20", "123456"))  # b never saw a's failures
    assert not b.paused and a.paused is False and a.wrong_pins() == PER_ADDRESS_FAILS


# --- a store briefly unreadable, and the write itself (#65 review) ---------------------------------
# An antivirus/indexer/folder-sync can hold or half-deliver sessions.json for a moment. "Unreadable"
# must never be mistaken for "no sessions": the instance keeps its last good list and writes nothing
# until a read works, and every write goes to its own temp file with retries (a shared one collided
# between the two instances on Windows).


def test_a_store_we_cannot_read_is_never_written_over(store, clock):
    a = LanAuth(store, clock=clock, pin="123456")
    token = a.sign_in("192.0.2.10", "123456", "Phone")
    broken = b'{"sessions": ['  # a scanner's torn look: from here the file is off-limits for a
    store.write_bytes(broken)
    assert a.valid(token)  # a keeps working from its last good list
    with pytest.raises(OSError):  # sign-in is refused rather than handing out a token the disk never sees
        a.sign_in("192.0.2.11", "123456", "Phone 2")
    with pytest.raises(OSError):
        a.revoke(a.sessions()[0]["id"])  # a revoke that cannot reach the disk is not a revoke
    assert store.read_bytes() == broken  # byte-for-byte: a wrote nothing over the unreadable file
    assert a.valid(token) and len(a.sessions()) == 1  # no phantom session lingered in the list


def test_writes_resume_when_the_store_can_be_read_again(store, clock):
    a = LanAuth(store, clock=clock, pin="123456")
    tx = a.sign_in("192.0.2.10", "123456", "Phone 1")
    good = store.read_bytes()
    store.write_bytes(b"{oops")
    with pytest.raises(OSError):
        a.sign_in("192.0.2.11", "123456", "Phone 2")  # blocked while unreadable …
    store.write_bytes(good)  # … and the scanner moves on
    tz = a.sign_in("192.0.2.12", "123456", "Phone 3")  # writes resume and still union with the disk
    ids = {s["id"] for s in json.loads(store.read_text(encoding="utf-8"))["sessions"]}
    assert len(ids) == 2 and ids == {s["id"] for s in a.sessions()}
    assert a.valid(tx) and a.valid(tz)


def test_a_save_retries_while_a_reader_holds_the_store(store, clock, monkeypatch):
    # on Windows os.replace onto a file another process is reading gives PermissionError (WinError 5)
    a = LanAuth(store, clock=clock, pin="123456")
    a.sign_in("192.0.2.10", "123456", "Phone 1")
    real_replace = os.replace
    tries = []

    def flaky_replace(src, dst, **kw):
        tries.append(src)
        if len(tries) == 1:
            raise PermissionError(13, "a reader holds the store open")
        return real_replace(src, dst, **kw)

    monkeypatch.setattr(os, "replace", flaky_replace)
    token = a.sign_in("192.0.2.11", "123456", "Phone 2")  # the tiny retry eats the one failure
    assert len(tries) >= 2 and a.valid(token)
    assert {s["label"] for s in json.loads(store.read_text(encoding="utf-8"))["sessions"]} == {"Phone 1", "Phone 2"}


def test_a_save_that_never_gets_through_leaves_the_store_alone(store, clock, monkeypatch):
    a = LanAuth(store, clock=clock, pin="123456")
    a.sign_in("192.0.2.10", "123456", "Phone")
    good = store.read_bytes()
    tries = []

    def always_held(src, dst, **kw):
        tries.append(src)
        raise PermissionError(13, "the reader never lets go")

    monkeypatch.setattr(os, "replace", always_held)
    with pytest.raises(PermissionError):  # the request breaks instead of losing sessions silently
        a.sign_in("192.0.2.11", "123456", "Phone 2")
    assert len(tries) >= 2  # it really retried
    assert store.read_bytes() == good  # the old file is intact
    assert not list(store.parent.glob("*.tmp"))  # and our own temp file was cleaned up
    assert len(a.sessions()) == 1  # the failed sign-in left nothing behind in the list


def test_two_instances_writing_at_once_keep_every_phone_and_leave_no_temp_file(store, clock):
    # the old shared "sessions.tmp" was overwritten or moved away by the other instance
    # (WinError 32 / FileNotFoundError / swapped contents); per-write temp names remove that. Since #86 a
    # write also holds the store, so a phone whose sign-in said yes is on disk afterwards — all of them
    a = LanAuth(store, clock=clock, pin="123456")
    b = LanAuth(store, clock=clock, pin="123456")
    errors = []

    def sign(instance, host):
        try:
            instance.sign_in(host, "123456", f"Phone {host}")
        except Exception as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=sign, args=(instance, f"192.0.2.{20 + i}")) for i, instance in enumerate((a, b) * 4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert not list(store.parent.glob("*.tmp"))
    disk = json.loads(store.read_text(encoding="utf-8"))["sessions"]
    assert len(disk) == 8 and {s["label"] for s in disk} == {f"Phone 192.0.2.{20 + i}" for i in range(8)}


def test_two_instances_signing_in_at_once_keep_both_phones(store, clock, monkeypatch):
    """#86: two tvpults over one data dir, two phones signed in at the same moment — both stay signed in.

    Each instance only ever had its own `self._lock`, so nothing stopped the second from writing its list
    while the first had read the store but not moved its own file over it yet: the write that landed last
    carried its own stale copy, and the other phone lost its session without a word. The hook moves the
    second sign-in into exactly that gap instead of waiting for two threads to meet in it.
    """
    a = LanAuth(store, clock=clock, pin="123456")
    b = LanAuth(store, clock=clock, pin="123456")
    about_to_write, other_finished = threading.Event(), threading.Event()
    main = threading.current_thread()
    real_replace = os.replace
    tokens = []

    def let_the_other_write_first(src, dst, **kw):
        if threading.current_thread() is main:  # our instance stands between reading the store and replacing it
            about_to_write.set()
            other_finished.wait(0.5)  # the other one writes into this gap on main; a held store makes it wait
        return real_replace(src, dst, **kw)

    def other_phone():
        about_to_write.wait(10)
        tokens.append(b.sign_in("192.0.2.11", "123456", "Phone 2"))
        other_finished.set()

    monkeypatch.setattr(os, "replace", let_the_other_write_first)
    phone = threading.Thread(target=other_phone)
    phone.start()
    ta = a.sign_in("192.0.2.10", "123456", "Phone 1")
    phone.join(30)

    assert [s["label"] for s in json.loads(store.read_text(encoding="utf-8"))["sessions"]] == ["Phone 1", "Phone 2"]
    again = LanAuth(store, clock=clock, pin="123456")  # what the criterion asks: reopening the store keeps both
    assert again.valid(ta) and again.valid(tokens[0])


def test_a_store_held_by_another_instance_is_never_written_over(store, clock, monkeypatch):
    """A sign-in that cannot have the store breaks instead of writing a list it never read (#86).

    The other tvpult of this data dir is normally in and out of the store in a few milliseconds; a wedged one
    holds it forever, and handing a phone a token whose session the disk never sees would be worse than the
    error the person can retry.
    """
    a = LanAuth(store, clock=clock, pin="123456")
    b = LanAuth(store, clock=clock, pin="123456")
    tx = a.sign_in("192.0.2.10", "123456", "Phone 1")
    good = store.read_bytes()
    monkeypatch.setattr("tvpult.auth.LOCK_TRIES", 3)  # a stuck holder: wait a moment, not the full 4 seconds
    with b._writing_store(), pytest.raises(OSError):  # b holds the store, the way the other instance does mid-write
        b.sign_in("192.0.2.11", "123456", "Phone 2")  # waiting for the store is the end of it: no token, no write
    assert store.read_bytes() == good  # b wrote nothing over what a had just written
    assert [s["label"] for s in b.sessions()] == ["Phone 1"]  # and kept no phantom session of its own
    tb = b.sign_in("192.0.2.11", "123456", "Phone 2")  # the holder let go: the phone signs in on the retry
    assert a.valid(tx) and b.valid(tb) and a.valid(tb)
    assert {s["label"] for s in json.loads(store.read_text(encoding="utf-8"))["sessions"]} == {
        "Phone 1",
        "Phone 2",
    }


# --- #86 review: the store is taken after the PIN proved right, not before the check ----------------------------
@pytest.fixture
def held_store(tmp_path, clock, monkeypatch):
    """An instance of ours facing a store it cannot have: a wedged tvpult next door holds it past our patience.

    `LOCK_TRIES` is cut to three, the same way the other test does it: waiting out the real four seconds of a
    stuck holder would only slow the check down, not say anything new about it.
    """
    monkeypatch.setattr("tvpult.auth.LOCK_TRIES", 3)
    busy = LanAuth(tmp_path / "sessions.json", clock=clock, pin="123456")
    signed_in = LanAuth(tmp_path / "sessions.json", clock=clock, pin="123456")
    signed_in.sign_in("192.0.2.10", "123456", "Phone 1")
    return busy, signed_in


def test_a_typo_is_answered_as_a_typo_while_the_store_is_busy(held_store):
    """The reviewer's case: a busy store must not turn an ordinary wrong PIN into an OSError.

    /api/login catches SignInError and nothing else, so an OSError out of sign_in is a dropped connection:
    the phone learns nothing, and the failure does not even count towards the limit that stops a guesser.
    """
    busy, other = held_store
    with other._writing_store(), pytest.raises(SignInError) as wrong:  # held, as a stuck instance holds it
        busy.sign_in("192.0.2.11", "000000", "Phone 2")
    assert (wrong.value.status, wrong.value.code) == (401, "wrong_pin")
    assert busy.wrong_pins() == 1  # the attempt counted, exactly as it does with a free store


def test_a_busy_store_keeps_the_two_refusals_about_attempts(held_store):
    """Both answers about attempts are made of in-memory state, so a busy store cannot reach them."""
    busy, other = held_store
    with other._writing_store():
        for _ in range(PER_ADDRESS_FAILS):  # one address: every typo is refused as a typo, as always
            with pytest.raises(SignInError) as refusal:
                busy.sign_in("192.0.2.12", "000000", "Phone 3")
            assert (refusal.value.status, refusal.value.code) == (401, "wrong_pin")

        # the limit stands in the way from here on, and it answers before the PIN: still 429, not an OSError
        with pytest.raises(SignInError) as locked:
            busy.sign_in("192.0.2.12", "123456", "Phone 3")
        assert (locked.value.status, locked.value.code) == (429, "pin_locked")

        busy.paused = True  # the right PIN after the pause: still refused, and still as a refusal
        with pytest.raises(SignInError) as paused:
            busy.sign_in("192.0.2.13", "123456", "Phone 4")
        assert (paused.value.status, paused.value.code) == (429, "pin_paused")


def test_a_lock_file_that_cannot_be_opened_does_not_answer_a_typo_with_an_oserror(tmp_path, clock):
    """The other way the store can be unavailable: something else already owns the lock file's name."""
    store = tmp_path / "sessions.json"
    (tmp_path / "sessions.json.lock").mkdir()  # a directory where the lock file would be: os.open fails
    a = LanAuth(store, clock=clock, pin="123456")
    with pytest.raises(SignInError) as wrong:
        a.sign_in("192.0.2.11", "000000", "Phone 2")
    assert (wrong.value.status, wrong.value.code) == (401, "wrong_pin")


def test_the_answer_to_a_right_pin_while_the_store_is_busy_is_still_an_error(held_store):
    """The order is not a way to avoid the wait: a sign-in that cannot write still says so.

    A refusal invented here would be worse than the OSError — the phone would hold a token whose session the
    disk never saw and get 401 on every request until it gave up (#86 as reviewed and merged).
    """
    busy, other = held_store
    good = other.store.read_bytes()
    with other._writing_store(), pytest.raises(OSError):  # a write it cannot make is not a token to hand out
        busy.sign_in("192.0.2.14", "123456", "Phone 5")
    assert [s["label"] for s in busy.sessions()] == ["Phone 1"]  # no phantom session of its own either
    assert busy.store.read_bytes() == good  # nothing was written over the other instance's list
    token = busy.sign_in("192.0.2.14", "123456", "Phone 5")  # the holder let go: the retry signs in
    assert busy.valid(token) and other.valid(token)


def test_a_wrong_pin_over_http_gets_its_401_while_the_store_is_busy(tmp_path, clock, monkeypatch):
    """The same thing as the phone sees it: /api/login answers, instead of the connection just ending.

    The handler catches SignInError and lets anything else through, so while another instance held the store a
    typo used to leave the request without a reply. LOCK_TRIES is cut short because a stuck holder is what is
    being reproduced; four seconds of waiting would only slow the check down.
    """
    monkeypatch.setattr("tvpult.auth.LOCK_TRIES", 3)
    auth = LanAuth(tmp_path / "sessions.json", clock=clock, pin="123456")
    other = LanAuth(tmp_path / "sessions.json", clock=clock, pin="123456")
    other.sign_in("192.0.2.10", "123456", "Phone 1")
    srv, base = _server("lan", auth)
    try:
        with other._writing_store():
            status, body = _call(base + "/api/login", {"pin": "000000"}, X)[:2]
        assert (status, body["code"]) == (401, "wrong_pin")
    finally:
        srv.shutdown()


def test_cookie_helpers():
    assert cookie_token(f"a=1; {COOKIE}=abc; b=2") == "abc"
    assert cookie_token(None) is None and cookie_token("x=1") is None
    c = set_cookie("tok")
    assert "HttpOnly" in c and "SameSite=Strict" in c and "Path=/" in c and c.startswith(f"{COOKIE}=tok")


# --- over HTTP, per listener role --------------------------------------------------------------
class FakeHome:
    config = None
    setup_needed = False

    def status(self, rediscover="none", wait_for_scan=True):
        return []

    def close(self):
        pass


def _server(role, auth):
    handler = make_handler(FakeHome(), {"127.0.0.1"}, role=role, auth=auth, lan_url="http://192.168.1.20:8765/")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _call(url, body=None, headers=None, cookie=None):
    h = {"Content-Type": "application/json", **(headers or {})}
    if cookie:
        h["Cookie"] = f"{COOKIE}={cookie}"
    req = urllib.request.Request(
        url,
        data=None if body is None else json.dumps(body).encode(),
        method="GET" if body is None else "POST",
        headers=h,
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5) as r:
            is_json = "json" in r.headers.get("Content-Type", "")
            return r.status, json.loads(r.read() or b"{}") if is_json else {}, r.headers
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}"), e.headers


X = {"X-Tvpult": "1"}


@pytest.fixture
def lan(auth):
    srv, base = _server("lan", auth)
    yield base, auth
    srv.shutdown()


@pytest.fixture
def local(auth):
    srv, base = _server("local", auth)
    yield base, auth
    srv.shutdown()


def test_lan_page_is_served_but_the_api_needs_a_pin(lan):
    base, _ = lan
    status, _, _ = _call(base + "/")
    assert status == 200
    status, body = _call(base + "/api/status")[:2]
    assert status == 401 and body["code"] == "pin_required"
    assert _call(base + "/api/tv/living/key", {"keys": ["ok"]}, X)[0] == 401
    assert _call(base + "/api/setup/scan", {}, X)[0] == 401
    assert _call(base + "/api/hello", {"client": "0" * 32}, X)[0] == 401
    assert _call(base + "/api/bye", {"client": "0" * 32})[0] == 401


def test_lan_never_shows_the_pin(lan):
    base, _ = lan
    assert _call(base + "/api/lan")[0] == 404
    assert _call(base + "/api/lan/pin", {}, X)[0] == 404
    assert _call(base + "/api/lan/revoke", {"id": "x"}, X)[0] == 404


# --- #89: what the running remote works with, for a CLI that asks before opening a second profile ----------------
def test_the_running_remote_names_both_its_places_in_full(local):
    status, body, _ = _call(local[0] + "/api/profile")
    assert status == 200
    assert body == {"config": str(config.config_file().resolve()), "data_dir": str(config.data_dir().resolve())}


def test_a_setting_named_without_its_folder_is_answered_with_one(local, monkeypatch, tmp_path):
    # "devices.toml" means a different file in every working folder, and the one that opened it is the
    # remote being asked, not the process asking (#89 review)
    from pathlib import Path

    here = tmp_path / "ann"
    here.mkdir()
    monkeypatch.chdir(here)
    config.use_paths(config_file="devices.toml")
    status, body, _ = _call(local[0] + "/api/profile")
    assert status == 200 and os.path.isabs(body["config"])
    assert Path(body["config"]) == here / "devices.toml"


def test_another_computer_never_sees_which_settings_are_open(lan):
    assert _call(lan[0] + "/api/profile")[0] == 404


def test_lan_sign_in_flow(lan):
    base, auth = lan
    assert _call(base + "/api/login", {"pin": "123456"})[0] == 403  # no custom header: a foreign page can't
    assert _call(base + "/api/login", {"pin": "000000"}, X)[0] == 401
    status, data, headers = _call(base + "/api/login", {"pin": "123456"}, X)
    assert (status, data) == (200, {"ok": True})
    cookie = headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    token = cookie_token(cookie.split(";")[0])
    assert _call(base + "/api/status", cookie=token)[0] == 200
    assert _call(base + "/api/hello", {"client": "a" * 32}, X, cookie=token)[0] == 200
    auth.revoke(auth.sessions()[0]["id"])
    assert _call(base + "/api/status", cookie=token)[0] == 401


def test_lan_locks_out_after_wrong_pins(lan):
    base, _ = lan
    for _ in range(PER_ADDRESS_FAILS):
        _call(base + "/api/login", {"pin": "999999"}, X)
    assert _call(base + "/api/login", {"pin": "123456"}, X)[0] == 429


def test_local_sees_pin_qr_and_sessions(local):
    base, auth = local
    status, info, _ = _call(base + "/api/lan")
    assert status == 200 and info["enabled"] and info["pin"] == "123456"
    assert info["url"] == "http://192.168.1.20:8765/" and info["qr"].startswith("data:image/svg+xml")
    assert _call(base + "/api/status")[0] == 200  # no PIN on this computer
    assert _call(base + "/api/login", {"pin": "123456"}, X)[0] == 404  # nothing to sign in to here
    auth.sign_in("192.168.1.30", "123456", "Phone")
    sid = _call(base + "/api/lan")[1]["sessions"][0]["id"]
    assert _call(base + "/api/lan/revoke", {"id": sid}, X)[1] == {"revoked": True}
    assert _call(base + "/api/lan/pin", {}, X)[1]["pin"] == auth.pin


def test_local_page_shows_wrong_pins_and_the_pause(local):
    base, auth = local
    assert _call(base + "/api/lan")[1]["wrong_pins"] == 0
    for i in range(TOTAL_FAILS):
        with pytest.raises(SignInError):
            auth.sign_in(f"10.0.{i}.1", "000000")
    info = _call(base + "/api/lan")[1]
    assert info["paused"] and info["wrong_pins"] == TOTAL_FAILS
    _call(base + "/api/lan/pin", {}, X)
    assert not _call(base + "/api/lan")[1]["paused"]


def test_local_without_lan_mode_reports_disabled():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(FakeHome(), {"127.0.0.1"}, role="local"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert _call(f"http://127.0.0.1:{srv.server_address[1]}/api/lan")[1] == {"enabled": False}
    finally:
        srv.shutdown()


def test_lan_listener_cannot_be_made_without_pin():
    with pytest.raises(ValueError):
        make_handler(FakeHome(), {"127.0.0.1"}, role="lan", auth=None)


def test_shortcut_with_lan_adds_the_flag(monkeypatch, tmp_path):
    from tvpult import cli, shortcuts

    seen = {}
    desktop = tmp_path / "Desktop"
    monkeypatch.setattr(cli, "shortcut_target", lambda platform=None: ("pythonw.exe", "-m tvpult app"))
    monkeypatch.setattr(shortcuts, "windows_desktop_dir", lambda: desktop)

    def capture(path, target, arguments, workdir, icon, description):
        seen["args"] = arguments
        return path

    monkeypatch.setattr(shortcuts, "write_windows_lnk", capture)
    cli._make_shortcut(lan=True, platform="win32")
    assert seen["args"] == "-m tvpult app --lan"


@pytest.mark.parametrize(
    "ua,label",
    [
        (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
            "Version/18.0 Mobile/15E148 Safari/604.1",
            "iPhone · Safari",
        ),
        (
            "Mozilla/5.0 (Linux; Android 14; 23053RN02Y) AppleWebKit/537.36 Chrome/130.0 Mobile Safari/537.36",
            "Android · Chrome",
        ),
        (
            "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 SamsungBrowser/26.0 Chrome/122.0 Mobile Safari/537.36",
            "Android · Samsung Internet",
        ),
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0 Safari/537.36 Edg/130.0",
            "Windows · Edge",
        ),
        ("", ""),
        (None, ""),
    ],
)
def test_device_label(ua, label):
    from tvpult.auth import device_label

    assert device_label(ua) == label


# --- #115: non-ASCII cookies and store OSErrors return HTTP responses instead of dropping -------------------
def test_non_ascii_cookie_is_rejected_without_raising(tmp_path, clock):
    auth = LanAuth(tmp_path / "sessions.json", clock=clock, pin="123456")
    bad_cookie = "\xe9" * 64
    assert auth.valid(bad_cookie) is False
    srv, base = _server("lan", auth)
    try:
        status, body = _call(base + "/api/status", headers={"Cookie": f"{COOKIE}={bad_cookie}"})[:2]
        assert (status, body["code"]) == (401, "pin_required")
    finally:
        srv.shutdown()


def test_login_and_revoke_return_500_when_store_is_unwritable(tmp_path, clock):
    store = tmp_path / "sessions.json"
    auth = LanAuth(store, clock=clock, pin="123456")
    auth.sign_in("192.0.2.10", "123456", "Phone 1")
    sid = auth.sessions()[0]["id"]
    # Corrupt the file so _reload() blocks writes and _save() raises OSError.
    store.write_text("{broken json", encoding="utf-8")
    lan_srv, lan_base = _server("lan", auth)
    local_srv, local_base = _server("local", auth)
    try:
        status, body = _call(lan_base + "/api/login", {"pin": "123456"}, X)[:2]
        assert (status, body["code"]) == (500, "internal")
        status, body = _call(local_base + "/api/lan/revoke", {"id": sid}, X)[:2]
        assert (status, body["code"]) == (500, "internal")
    finally:
        lan_srv.shutdown()
        local_srv.shutdown()
