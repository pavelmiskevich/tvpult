"""PIN sign-in for phones on the home network (`serve --lan`).

The remote normally listens only on this computer. With --lan it also listens on the LAN address, and
there every API call needs a session: a phone enters a 6-digit PIN once (shown only on the computer itself)
and gets a random session token in an HttpOnly cookie. Only SHA-256 hashes of tokens are stored on disk,
so the sessions file alone can't be used to sign in. Sessions can be revoked from the computer. Two
instances may share one data dir: the file is the truth about sessions, so the list is re-read from it
before it is read or changed — a revocation in one instance reaches the other, and a write there can't
resurrect what this one revoked. Changing it happens while `sessions.json.lock` next to it is held, so two
instances signing a phone in at the same moment keep both phones (#86) rather than writing over each other.
A file that cannot be read right now (a scanner, a folder sync) is left exactly as it is: the instance works
from its last good list and writes nothing until a read works again.

Brute force: 5 wrong PINs from one address lock that address for 10 minutes. A device on the Wi-Fi isn't
limited to one address, so there is an overall limit too: 20 wrong PINs from all addresses together within an
hour pause sign-in for everyone until someone presses "New PIN" on the computer, whose page says why. So no
more than 20 guesses are ever checked against one PIN (a 1 in 50,000 chance), however many addresses they
come from.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .errors import TvpultError

if os.name == "nt":  # the two ways to hold a file for one writer; the OS takes it back if a process dies
    import msvcrt
else:
    import fcntl

log = logging.getLogger(__name__)

COOKIE = "tvpult_session"
SESSION_DAYS = 30
PER_ADDRESS_FAILS = 5
LOCK_SECONDS = 600
TOTAL_FAILS = 20  # wrong PINs from all addresses together …
TOTAL_WINDOW = 3600  # … within this time pause sign-in until a new PIN is made on the computer
SAVE_TRIES = 5  # attempts to move a freshly written file over the store …
SAVE_WAIT = 0.02  # … with this tiny pause: on Windows a reader of the store blocks the move (WinError 5)
LOCK_TRIES = 200  # attempts to hold the store while the other tvpult of this data dir writes …
LOCK_WAIT = 0.02  # … so at most 4 s: writing the list takes milliseconds, so this only waits out a stuck one


def new_pin() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def device_label(user_agent: str | None) -> str:
    """A readable name for a session from the browser's User-Agent: 'iPhone · Safari', 'Android · Chrome'."""
    ua = user_agent or ""
    device = next(
        (
            name
            for key, name in (
                ("iPhone", "iPhone"),
                ("iPad", "iPad"),
                ("Android", "Android"),
                ("Windows", "Windows"),
                ("Macintosh", "Mac"),
                ("Linux", "Linux"),
            )
            if key in ua
        ),
        "",
    )
    browser = next(
        (
            name
            for key, name in (
                ("YaBrowser", "Yandex"),
                ("Edg/", "Edge"),
                ("OPR/", "Opera"),
                ("Firefox/", "Firefox"),
                ("SamsungBrowser", "Samsung Internet"),
                ("Chrome/", "Chrome"),
                ("CriOS", "Chrome"),
                ("Safari/", "Safari"),
            )
            if key in ua
        ),
        "",
    )
    return " · ".join(p for p in (device, browser) if p)  # empty: the page shows "Phone" in its language


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _hold(fd: int) -> bool:
    """One try at holding this file for writing; False while another writer has it. The OS takes the lock
    back when the process dies, so a crashed instance can never leave the store locked behind it."""
    try:
        if os.name == "nt":
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # one byte of an empty file is enough to hold the whole of it
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # per open file: two instances, two locks
        return True
    except OSError:  # WinError 33 / EAGAIN: the other tvpult of this data dir is in the middle of a write
        return False


def _release(fd: int) -> None:
    try:
        if os.name == "nt":
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:  # closing the file below lets go of the lock anyway, and that is the same thing
        pass


class SignInError(TvpultError):
    def __init__(self, status: int, code: str):
        super().__init__(code=code)
        self.status = status


@dataclass
class Session:
    id: str  # short public id (for listing / revoking) — not the token
    token_hash: str
    created: float
    label: str


class LanAuth:
    def __init__(self, store: Path, clock: Callable[[], float] = time.time, pin: str | None = None):
        self.store = store
        self._clock = clock
        self.pin = pin or new_pin()
        self._lock = threading.Lock()
        self._fails: dict[str, list[float]] = {}  # address -> times of wrong PINs (last LOCK_SECONDS)
        self._all_fails: list[float] = []  # times of wrong PINs from every address (last TOTAL_WINDOW)
        self.paused = False  # too many wrong PINs: nobody signs in until renew_pin()
        loaded = self._load()
        self._write_blocked = loaded is None  # the store is there but unreadable: stay read-only
        self._sessions: list[Session] = [] if loaded is None else loaded

    # --- persistence --------------------------------------------------------------
    @contextmanager
    def _writing_store(self) -> Iterator[None]:
        """Hold the store while this instance reads it, changes the list and writes it back (#86).

        `self._lock` only ever serializes this process, so over one shared data dir the other instance
        could write its list while we stood between reading and replacing ours — and whichever write
        landed last quietly dropped the phone the other one had just signed in. The lock lives in a file
        of its own next to the store (replacing sessions.json would move a lock taken on it out from
        under whoever holds it), and the OS takes it back from a process that dies, so a crash cannot
        leave every phone locked out. Readers need no lock: a replacement is one step, and _load() of a
        half-open file is what the retries in _reload() are for.
        """
        self.store.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.store.with_name(self.store.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            for _ in range(LOCK_TRIES):
                if _hold(fd):
                    break
                time.sleep(LOCK_WAIT)
            else:  # far longer than a write takes: only a stuck or wedged process holds the store this long
                raise OSError(f"{self.store} is held by another tvpult — try again in a moment")
            try:
                yield
            finally:
                _release(fd)
        finally:
            os.close(fd)

    def _load(self) -> list[Session] | None:
        """The sessions on disk, or None when the file could not be read or parsed right now. The
        difference matters: "no file yet" really means no sessions, while "unreadable" (an antivirus
        or folder-sync moment) must never be taken for empty — an instance that confused the two
        would empty the store for every phone on its next save."""
        try:
            raw = json.loads(self.store.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []  # the store was not created yet: legitimately no sessions
        except (OSError, ValueError):
            return None  # an existing file we could not read or parse at this moment
        try:
            sessions = [
                Session(str(s["id"]), str(s["token_hash"]), float(s["created"]), str(s.get("label", "")))
                for s in raw.get("sessions", [])
            ]
        except (ValueError, KeyError, TypeError, AttributeError):
            return []  # parseable, but not our document shape: like a fresh store, nothing of ours there
        cutoff = self._clock() - SESSION_DAYS * 86400
        return [s for s in sessions if s.created >= cutoff and len(s.token_hash) == 64]

    def _reload(self) -> None:
        """The file on disk is the truth about sessions: another `serve --lan` over the same data dir
        may have signed a phone in or revoked one since our last call. Re-read under self._lock (which
        only ever serializes this process) before every read or write of the list, so _save() unions
        with the disk instead of overwriting it with a stale copy (#65). Rate-limit state stays
        per-instance on purpose: it guards one port, not the shared file."""
        loaded = self._load()
        if loaded is None:
            # a concurrent replace by another instance leaves the store a moment too young to open;
            # two tiny retries make that hair's breadth window almost impossible, while a really
            # broken or held file still ends up blocking writes below
            for _ in range(2):
                time.sleep(SAVE_WAIT)
                loaded = self._load()
                if loaded is not None:
                    break
        if loaded is None:
            self._write_blocked = True  # keep the last good list; _save() refuses until a read works
        else:
            self._sessions = loaded
            self._write_blocked = False

    def _save(self) -> None:
        if self._write_blocked:
            raise OSError(f"{self.store} could not be read just now — refusing to write over it")
        self.store.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps({"sessions": [s.__dict__ for s in self._sessions]}, indent=2)
        # a unique temp name per write: the old shared "sessions.tmp" was contended by the two
        # instances (WinError 32) or moved away by the other one's replace, putting its content on
        # our store
        fd, tmp = tempfile.mkstemp(dir=self.store.parent, prefix=self.store.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(data)
            for _ in range(SAVE_TRIES - 1):
                try:
                    os.replace(tmp, self.store)
                    return
                except (PermissionError, FileNotFoundError):  # on Windows a reader holds the store open
                    time.sleep(SAVE_WAIT)
            os.replace(tmp, self.store)  # last try: a broken request beats a silently lost write
        finally:
            Path(tmp).unlink(missing_ok=True)  # every path ends here; after a move the name is gone

    # --- sign-in ----------------------------------------------------------------------
    def _forget_old(self, now: float) -> None:
        """Failures age out; addresses without recent failures and expired sessions are dropped."""
        self._fails = {
            a: kept for a, times in self._fails.items() if (kept := [t for t in times if now - t < LOCK_SECONDS])
        }
        self._all_fails = [t for t in self._all_fails if now - t < TOTAL_WINDOW]
        cutoff = now - SESSION_DAYS * 86400
        self._sessions = [s for s in self._sessions if s.created >= cutoff]

    def sign_in(self, address: str, pin: object, label: str = "") -> str:
        """Check the PIN; return a new session token, or raise SignInError (401 wrong, 429 locked or paused).

        Checking the PIN is memory work, so the store is only asked for once the PIN has proved right (#86).
        Taken before the check, the file lock let a store held past the timeout — or a lock file whose name
        someone else owns — answer an ordinary typo with an OSError, and /api/login catches SignInError: the
        phone would lose the connection instead of getting the refusal it is owed. The refusals about
        attempts are in-memory state too, so they stay on this side of the store.
        """
        now = self._clock()
        with self._lock:
            self._forget_old(now)
            if self.paused:  # even the right PIN: otherwise the pause wouldn't stop a guesser
                raise SignInError(429, "pin_paused")
            if len(self._fails.get(address, [])) >= PER_ADDRESS_FAILS:
                raise SignInError(429, "pin_locked")
            if not isinstance(pin, str) or not hmac.compare_digest(pin.strip().encode(), self.pin.encode()):
                self._fails.setdefault(address, []).append(now)
                self._all_fails.append(now)
                if len(self._all_fails) >= TOTAL_FAILS:
                    self.paused = True
                    log.warning(
                        "%d wrong PINs within %d minutes — sign-in paused until a new PIN is made on the computer",
                        len(self._all_fails),
                        TOTAL_WINDOW // 60,
                    )
                raise SignInError(401, "wrong_pin")
            return self._open_session(address, label, now)

    def _open_session(self, address: str, label: str, now: float) -> str:
        """The right PIN: read the store, add this phone, write it back — one writer at a time (#86).

        A sign-in touches the file only here, so this is the only place that holds it: between the read and
        the replace nobody may write their own list over ours, which is how two `serve --lan` over one data
        dir used to lose a phone. A write that cannot be made stays an OSError on purpose — the person is
        told the sign-in failed and tries again, while a token whose session never reached the disk would be
        a phone that believes it signed in and gets 401 until it gives up.
        """
        token = secrets.token_hex(32)
        session = Session(secrets.token_hex(4), _hash(token), now, label[:60])
        with self._writing_store():
            self._reload()
            self._sessions.append(session)
            try:
                self._save()
            except OSError:
                self._sessions.remove(session)  # never advertise a token that did not reach the file
                raise
        # Earlier typos stop counting, but only for a sign-in the file agreed to: one that broke on the way
        # there leaves the counters as they were, because nothing about this attempt was a success.
        self._fails.pop(address, None)
        self._all_fails.clear()
        log.info("a phone signed in (%s)", label[:60] or address)
        return token

    def valid(self, token: str | None) -> bool:
        if not isinstance(token, str) or len(token) != 64 or not token.isascii():
            return False
        h = _hash(token)
        cutoff = self._clock() - SESSION_DAYS * 86400
        with self._lock:
            self._reload()
            return any(hmac.compare_digest(s.token_hash, h) and s.created >= cutoff for s in self._sessions)

    # --- management (computer only) ---------------------------------------------------
    def sessions(self) -> list[dict[str, object]]:
        with self._lock:
            self._reload()
            self._forget_old(self._clock())
            return [{"id": s.id, "created": s.created, "label": s.label} for s in self._sessions]

    def wrong_pins(self) -> int:
        """Wrong PINs from all addresses within the last TOTAL_WINDOW (shown on the computer)."""
        with self._lock:
            self._forget_old(self._clock())
            return len(self._all_fails)

    def revoke(self, session_id: str) -> bool:
        with self._lock, self._writing_store():  # the same one-writer rule as sign_in: a phone signed in
            self._reload()  # next door is removed here, not left behind by a write that started earlier
            was = list(self._sessions)
            self._sessions = [s for s in self._sessions if s.id != session_id]
            if len(self._sessions) == len(was):
                return False
            try:
                self._save()
            except OSError:
                self._sessions = was  # the store kept the session, so our list must keep it too
                raise
            return True

    def renew_pin(self) -> str:
        """A new PIN (pressed on the computer); also ends a pause after too many wrong PINs."""
        with self._lock:
            self.pin = new_pin()
            self._all_fails.clear()
            self.paused = False
            return self.pin


def cookie_token(header: str | None) -> str | None:
    """The session token from a Cookie header, if any."""
    for part in (header or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE:
            return value
    return None


def set_cookie(token: str) -> str:
    return f"{COOKIE}={token}; Path=/; Max-Age={SESSION_DAYS * 86400}; HttpOnly; SameSite=Strict"
