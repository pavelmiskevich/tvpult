"""#67: a pairing token stays private — off `tvpult.log`, readable by its owner only.

Two channels leak it. `samsungtvws` logs every new token at INFO (`connection.py`:
`_LOGGING.info("New token %s", token)`), and a start from the shortcut sets INFO and a file handler on
`tvpult.log` (`cli.py`) — the very file `.github/ISSUE_TEMPLATE/bug.yml` asks people to attach, so an
honest bug report published a full remote for the TV. And the library writes the token file with a plain
`open(..., "w")`, so under the usual umask it lands 0644: readable by every local user of that computer.

The token is what a TV hands out when it answers "Allow?", and it is what tvpult sends with every
command — the same circle of risk SECURITY.md describes for access to the computer's account.
"""

import logging
import os
import stat

import pytest

from tvpult import cli, config
from tvpult.config import TvConfig
from tvpult.devices import Home, SamsungTv

TOKEN = "tvpult-test-token-not-a-real-one"  # the TV's answer; the library keeps it verbatim
LIB_LOGGER = "samsungtvws.connection"  # the logger that writes the token line
POSIX = pytest.mark.skipif(os.name != "posix", reason="on Windows the mode bits say nothing about who may read a file")


def _tv(**kw):
    return TvConfig(**{"id": "living", "name": "Living room", "host": "192.0.2.51", **kw})


class _Journal(logging.Handler):
    """What a handler on the root logger would write to `tvpult.log`.

    It goes on after the production logging is set up: `cli.main()` rebuilds logging with `force=True`,
    which would drop pytest's own handler and let a test pass on "nothing was logged" instead of "the
    token was not logged". The marker line is what tells those apart.
    """

    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())

    @property
    def text(self):
        return "\n".join(self.lines)


@pytest.fixture
def journal(monkeypatch):
    """Logging exactly as a real start sets it, with a journal handler we can read back."""
    assert cli.main(["paths"]) == 0  # the same setup every command runs, `app` (INFO + file) included
    root = logging.getLogger()
    saved_level = root.level
    handler = _Journal()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)  # nothing may be hidden by a level above the loggers themselves
    try:
        yield handler
    finally:
        root.removeHandler(handler)
        root.setLevel(saved_level)


class _AnsweringTv:
    """Stands in for `samsungtvws.SamsungTVWS`: the TV answers "Allow?" with a token, and the library
    logs it at INFO and writes it into its file the way it really does — plain `open(..., "w")`.
    """

    def __init__(self, *a, **kw):
        self.token_file = kw["token_file"]

    def open(self):
        logging.getLogger(LIB_LOGGER).info("New token %s", TOKEN)
        with open(self.token_file, "w", encoding="utf-8") as f:
            f.write(TOKEN)

    def close(self):
        pass


class _ReissuingTv:
    """The library on the command path, keeping its instances so a test can read them back.

    `mode_when_handed_the_path` tells "tightened before the library got the path" apart from "tightened
    after the command". `send_key` stands for a TV that re-issues its token during the command: the file is
    written afresh with a plain `open(..., "w")` — when the file did not exist, that is the mode the umask
    gives, which is the one branch a tightening afterwards still has to catch.
    """

    instances = []

    def __init__(self, *a, **kw):
        self.token_file = kw["token_file"]
        self.mode_when_handed_the_path = stat.S_IMODE(os.stat(self.token_file).st_mode)
        type(self).instances.append(self)

    def send_key(self, key):
        os.remove(self.token_file)
        with open(self.token_file, "w", encoding="utf-8") as f:
            f.write(TOKEN)

    def open(self):
        pass

    def close(self):
        pass


@pytest.fixture
def pairing(monkeypatch):
    """A configured TV whose next pairing the library answers with a token."""
    import samsungtvws

    monkeypatch.setattr(samsungtvws, "SamsungTVWS", _AnsweringTv)
    tv = SamsungTv(_tv())
    monkeypatch.setattr(tv, "online", lambda: True)
    return tv


@pytest.fixture
def umask022():
    """The usual umask, so a file the library creates itself lands 0644 (Windows has no umask)."""
    if os.name != "posix":
        yield None
        return
    saved = os.umask(0o022)
    try:
        yield 0o022
    finally:
        os.umask(saved)


# --- the journal -----------------------------------------------------------------------------------------
def test_a_pairing_leaves_its_token_out_of_the_journal(pairing, journal):
    pairing.pair()
    logging.getLogger(LIB_LOGGER).warning("channel closed")  # the library is still heard, only quieter

    assert pairing.cfg.token_file.read_text(encoding="utf-8") == TOKEN  # the pairing itself happened
    assert "channel closed" in journal.text  # the journal really is being watched
    assert TOKEN not in journal.text
    assert "New token" not in journal.text


def test_the_libraries_own_token_line_is_the_one_that_disappears(journal):
    """The same through the real library, not a fake: an "Allow?" answer is handled by `_check_for_token`,
    which logs the token and writes it. If a future samsungtvws renames that method this test has to fail —
    it is the guard that the leak below is still the leak we measured.
    """
    from samsungtvws.remote import SamsungTVWS  # the real class; conftest patches only the package attribute

    path = _tv().token_file
    path.parent.mkdir(parents=True, exist_ok=True)
    tv = SamsungTVWS(host="192.0.2.51", port=8002, token_file=str(path), name="tvpult", timeout=1)
    tv._check_for_token({"data": {"token": TOKEN}})

    assert path.read_text(encoding="utf-8") == TOKEN
    assert TOKEN not in journal.text


# --- the token file --------------------------------------------------------------------------------------
@POSIX
def test_a_new_token_file_is_readable_by_its_owner_only(pairing, umask022):
    pairing.pair()

    mode = stat.S_IMODE(os.stat(pairing.cfg.token_file).st_mode)
    assert mode & 0o077 == 0, f"the pairing token is readable by others: {oct(mode)}"
    assert pairing.cfg.token_file.read_text(encoding="utf-8") == TOKEN


@POSIX
def test_a_token_left_open_by_an_older_version_gets_tightened(pairing):
    token = pairing.cfg.token_file
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text(TOKEN, encoding="utf-8")
    os.chmod(token, 0o644)  # how an older tvpult, or the library alone, would have left it

    pairing.pair()

    assert stat.S_IMODE(os.stat(token).st_mode) & 0o077 == 0
    assert token.read_text(encoding="utf-8") == TOKEN


@POSIX
def test_a_command_keeps_the_token_closed_before_and_after_the_library(pairing, monkeypatch, umask022):
    """The command path, not only pairing: `_remote()` tightens the file before the path is handed to the
    library, and after the command in case the TV issued a token that the library created itself."""
    import samsungtvws

    token = pairing.cfg.token_file
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text(TOKEN, encoding="utf-8")
    os.chmod(token, 0o644)
    _ReissuingTv.instances.clear()
    monkeypatch.setattr(samsungtvws, "SamsungTVWS", _ReissuingTv)

    assert pairing.send_keys(["power"])

    assert _ReissuingTv.instances[0].mode_when_handed_the_path & 0o077 == 0
    assert stat.S_IMODE(os.stat(token).st_mode) & 0o077 == 0
    assert token.read_text(encoding="utf-8") == TOKEN


@POSIX
def test_a_token_restored_after_a_refused_repair_is_owner_only(monkeypatch):
    """Repairing writes the old token back when the TV declines; that file never passes through the
    library, so its mode is ours to set as well."""
    config.add_tv_to_config(_tv())
    token = _tv().token_file
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text(TOKEN, encoding="utf-8")
    os.chmod(token, 0o644)

    def declined(self, timeout=45):
        raise RuntimeError("declined on the TV")  # repair has already taken the old token away

    monkeypatch.setattr(SamsungTv, "pair", declined)
    home = Home(config.load_config(), local_ip_fn=lambda: "192.0.2.20", adapters_fn=list)
    with pytest.raises(Exception, match="declined"):
        home.repair("living")

    assert token.read_text(encoding="utf-8") == TOKEN
    assert stat.S_IMODE(os.stat(token).st_mode) & 0o077 == 0
