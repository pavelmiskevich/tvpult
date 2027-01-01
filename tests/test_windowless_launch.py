"""#54: a windowless start (the shortcut via pythonw) prints into tvpult.log — the PIN stays off the journal.

The shortcut runs `pythonw -m tvpult app --lan`; with no console `_windowless_output()` sends print into
tvpult.log, and there the PIN line used to settle on disk. The PIN belongs to the screen: the local page
and an interactive console still show it, the journal must never carry it.
"""

import logging
import sys

import pytest

from tvpult import cli, discovery, server
from tvpult.auth import LanAuth
from tvpult.i18n import t


def _no_server(*a, **k):
    raise AssertionError("a bad port must not start the server or open the browser")


class _ExitAtOnce:
    """serve() must return right after its start-up lines: a test has no page that closes."""

    def __init__(self, **kw):
        pass

    def count(self):
        return 0

    def should_exit(self):
        return True


@pytest.fixture
def serve_returns_at_once(monkeypatch):
    real_listener = server.Listener
    monkeypatch.setattr(server, "Presence", _ExitAtOnce)
    # the LAN address is a documentation one and sits on no adapter here: listeners go to the loopback
    monkeypatch.setattr(server, "Listener", lambda addr, handler: real_listener(("127.0.0.1", 0), handler))


@pytest.fixture
def fake_lan_with_fixed_pin(monkeypatch):
    monkeypatch.setattr(discovery, "default_local_ip", lambda: "192.0.2.20")
    monkeypatch.setattr(discovery, "is_private_lan", lambda ip: True)
    real_auth = LanAuth
    monkeypatch.setattr("tvpult.auth.LanAuth", lambda store: real_auth(store, pin="123456"))


@pytest.fixture
def app_from_the_shortcut(monkeypatch):
    """`app --lan` as the shortcut starts it: no second instance, no browser, no proxy fiddling."""
    monkeypatch.setattr(cli, "_our_server_running", lambda port: False)
    monkeypatch.setattr(cli, "_no_proxy_for_lan", lambda: None)


def _let_go_of_the_log():
    # app mode keeps a log file handler open for the process; the test lets it go (as other app tests do)
    for h in [h for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler)]:
        logging.getLogger().removeHandler(h)
        h.close()


def test_windowless_app_lan_keeps_the_pin_out_of_the_log(
    monkeypatch, app_from_the_shortcut, serve_returns_at_once, fake_lan_with_fixed_pin
):
    monkeypatch.setattr(sys, "stdout", None, raising=False)  # what pythonw gives: no console at all
    monkeypatch.setattr(sys, "stderr", None, raising=False)
    try:
        assert cli.main(["--no-browser", "app", "--lan"]) == 0
        journal_stream = sys.stdout  # _windowless_output() turned print into the journal
    finally:
        _let_go_of_the_log()
    journal = cli.log_file().read_text(encoding="utf-8")
    journal_stream.close()
    assert "123456" not in journal and "PIN" not in journal
    assert "192.0.2.20" not in journal  # the whole line with the PIN is gone, not just its tail
    assert "http://127.0.0.1:8765/" in journal  # the plain addresses still help when something goes wrong


def test_app_lan_with_a_console_still_shows_the_pin(
    monkeypatch, capsys, app_from_the_shortcut, serve_returns_at_once, fake_lan_with_fixed_pin
):
    try:
        assert cli.main(["--no-browser", "app", "--lan"]) == 0
    finally:
        _let_go_of_the_log()
    out = capsys.readouterr().out
    assert "192.0.2.20" in out and "PIN: 123456" in out  # criterion: the interactive console keeps it
    assert "123456" not in cli.log_file().read_text(encoding="utf-8")  # and the log file never had it


def test_windowless_bad_port_reaches_the_log(monkeypatch):
    """#94: a bad --port without a console must still leave its reason in tvpult.log, with code 2.

    The range check runs ahead of the log setup - a bad port must never arrive behind a file error - so the
    windowless start writes this one line itself instead of waiting for a console that does not exist.
    Starting the server or opening the browser stays forbidden.
    """
    monkeypatch.setattr(sys, "stdout", None, raising=False)  # what pythonw gives: no console at all
    monkeypatch.setattr(sys, "stderr", None, raising=False)
    monkeypatch.setattr(server, "serve", _no_server)
    monkeypatch.setattr(cli, "_open_remote", _no_server)
    assert cli.main(["--no-browser", "app", "--port", "99999"]) == 2
    assert sys.stdout is None  # the order the check keeps: no console was invented, the log got the line
    journal = cli.log_file().read_text(encoding="utf-8")
    assert t("cli.bad_port", port=99999) in journal
    assert "ERROR" in journal  # it reads as a failure among the start-up lines, not as one of them


def test_bad_port_with_an_unusable_data_dir_is_still_one_line(monkeypatch, tmp_path, capsys):
    """#94: the check may not sit behind the file operations it was moved after.

    A plain file where the data folder should be made used to raise FileExistsError before the reason was
    printed. A bad port is one line and code 2, whatever the data folder is doing.
    """
    holder = tmp_path / "not-a-folder"
    holder.write_text("x", encoding="utf-8")
    monkeypatch.setattr(server, "serve", _no_server)
    assert cli.main(["--data-dir", str(holder), "app", "--port", "0"]) == 2
    err = capsys.readouterr().err
    assert t("cli.bad_port", port=0) in err
    assert "Traceback" not in err and "FileExistsError" not in err
    assert holder.read_text(encoding="utf-8") == "x"  # nothing was written over the file in the way


def test_windowless_bad_port_without_a_writeable_log_keeps_code_two(monkeypatch, tmp_path):
    """The other half of #94: no console and no log to write to still leaves the code that says what failed."""
    holder = tmp_path / "not-a-folder"
    holder.write_text("x", encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", None, raising=False)
    monkeypatch.setattr(sys, "stderr", None, raising=False)
    monkeypatch.setattr(server, "serve", _no_server)
    assert cli.main(["--no-browser", "--data-dir", str(holder), "app", "--port", "0"]) == 2
    assert holder.read_text(encoding="utf-8") == "x"  # the write that could not happen left no mess behind


def test_windowless_app_logs_startup_line_once_without_extra_file_handler(
    monkeypatch, app_from_the_shortcut, serve_returns_at_once
):
    """#121: _windowless_output() already sends stderr into tvpult.log, so app mode must not attach a FileHandler."""
    monkeypatch.setattr(sys, "stdout", None, raising=False)
    monkeypatch.setattr(sys, "stderr", None, raising=False)
    journal_stream = None
    try:
        assert cli.main(["--no-browser", "app"]) == 0
        journal_stream = sys.stdout
        extra_handlers = [h for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler)]
    finally:
        _let_go_of_the_log()
        if journal_stream is not None:
            journal_stream.close()
    assert extra_handlers == []
    journal = cli.log_file().read_text(encoding="utf-8")
    assert journal.count("tvpult app starting (port 8765)") == 1


def test_windowless_app_trims_oversized_log_cleanly(monkeypatch, app_from_the_shortcut, serve_returns_at_once):
    """#121: without a second FileHandler or open handle blocking unlink(), an oversized log starts fresh."""
    log_path = cli.log_file()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("x" * (cli.LOG_MAX_BYTES + 100), encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", None, raising=False)
    monkeypatch.setattr(sys, "stderr", None, raising=False)
    journal_stream = None
    try:
        assert cli.main(["--no-browser", "app"]) == 0
        journal_stream = sys.stdout
    finally:
        _let_go_of_the_log()
        if journal_stream is not None:
            journal_stream.close()
    journal = log_path.read_text(encoding="utf-8")
    assert len(journal) < cli.LOG_MAX_BYTES
    assert journal.count("tvpult app starting (port 8765)") == 1
