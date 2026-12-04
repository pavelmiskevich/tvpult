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
