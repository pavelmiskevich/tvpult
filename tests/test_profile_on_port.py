"""#89: the shortcut of a second profile does not show the devices of the remote already on the port.

The restart branch looked only at the port, so a second profile opened the first one's page and never read
the settings file it was given. The running remote now says which file it reads: the same profile is opened
again, a different one is named instead of being shown.
"""

import logging

from tvpult import cli, config
from tvpult.i18n import use_lang


def _close_log_files():
    # app mode logs to a file in the (temporary) data folder: let go of it
    for h in [h for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler)]:
        logging.getLogger().removeHandler(h)
        h.close()


def _already_running(monkeypatch, profile):
    """Some profile answers on the port; opening the browser is only recorded, never really done."""
    opened = []
    monkeypatch.setattr(cli, "_our_server_running", lambda port: True)
    monkeypatch.setattr(cli, "_running_with_lan", lambda port: True)
    monkeypatch.setattr(cli, "_running_profile", lambda port: profile)
    monkeypatch.setattr(cli, "_open_remote", opened.append)
    return opened


def test_the_same_profile_reopens_the_remote_that_is_running(monkeypatch, capsys):
    use_lang("en")
    opened = _already_running(monkeypatch, str(config.config_file()))
    try:
        assert cli.main(["app"]) == 0
    finally:
        _close_log_files()
    assert opened and "another profile" not in capsys.readouterr().err


def test_another_profile_on_the_port_names_the_one_holding_it(monkeypatch, capsys):
    use_lang("en")
    other = config.config_file().parent / "ann" / "devices.toml"
    opened = _already_running(monkeypatch, str(other))
    try:
        assert cli.main(["app"]) == 1
    finally:
        _close_log_files()
    err = capsys.readouterr().err
    assert str(other) in err and "--port" in err
    assert "Traceback" not in err
    assert not opened  # the other profile's devices are not this shortcut's to show


def test_the_conflict_reaches_the_log_file_the_shortcut_user_has(monkeypatch):
    use_lang("en")  # started from a shortcut nobody sees the console, so both files have to be in the log
    other = config.config_file().parent / "ann" / "devices.toml"
    _already_running(monkeypatch, str(other))
    try:
        assert cli.main(["app"]) == 1
    finally:
        _close_log_files()
    journal = cli.log_file().read_text(encoding="utf-8")
    assert str(other) in journal and str(config.config_file()) in journal


def test_a_running_remote_that_does_not_name_its_profile_is_simply_opened(monkeypatch):
    use_lang("en")  # an older version on the port: not knowing is no reason to refuse the window
    opened = _already_running(monkeypatch, None)
    try:
        assert cli.main(["app"]) == 0
    finally:
        _close_log_files()
    assert opened


def test_the_same_file_written_two_ways_is_one_profile(monkeypatch):
    here = config.config_file()
    here.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(here.parent)
    assert cli._same_profile("devices.toml", str(here))
    assert not cli._same_profile("ann/devices.toml", str(here))
