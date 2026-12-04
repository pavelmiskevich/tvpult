"""#64: --port takes only 1-65535, checked before the server starts and the browser opens."""

import logging

import pytest

from tvpult import cli, server
from tvpult.i18n import use_lang


def _nothing_starts(monkeypatch):
    """Neither the server nor the browser may be reached: reaching one fails the test."""

    def boom(*a, **k):
        raise AssertionError("a test tried to start the server or open the browser")

    monkeypatch.setattr(server, "serve", boom)
    monkeypatch.setattr(cli, "_open_remote", boom)


def _close_log_files():
    # app mode logs to a file in the (temporary) data folder: let go of it
    for h in [h for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler)]:
        logging.getLogger().removeHandler(h)
        h.close()


def test_serve_rejects_port_zero(monkeypatch, capsys):
    _nothing_starts(monkeypatch)
    use_lang("en")
    try:
        assert cli.main(["serve", "--port", "0"]) == 2
    finally:
        _close_log_files()
    err = capsys.readouterr().err
    assert "between 1 and 65535" in err and "got 0" in err
    assert "Traceback" not in err and "OverflowError" not in err


def test_serve_rejects_port_above_the_range(monkeypatch, capsys):
    _nothing_starts(monkeypatch)
    assert cli.main(["serve", "--port", "65536"]) == 2
    err = capsys.readouterr().err
    assert "65535" in err and "65536" in err
    assert "Traceback" not in err and "OverflowError" not in err


def test_app_rejects_a_negative_port(monkeypatch, capsys):
    _nothing_starts(monkeypatch)
    try:
        assert cli.main(["app", "--port", "-1"]) == 2
    finally:
        _close_log_files()
    err = capsys.readouterr().err
    assert "65535" in err and "-1" in err
    assert "Traceback" not in err and "OverflowError" not in err


@pytest.mark.parametrize("port", ["1", "65535"])
def test_the_boundaries_are_accepted(port, monkeypatch):
    seen = {}

    def fake_serve(home, binds, srv_port, *a, **k):
        seen["port"] = srv_port

    monkeypatch.setattr(server, "serve", fake_serve)
    monkeypatch.setattr(cli, "_open_remote", lambda url: seen.setdefault("opened", url))
    assert cli.main(["serve", "--port", port]) == 0
    assert seen["port"] == int(port)
