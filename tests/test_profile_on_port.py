"""#89: the shortcut of a second profile does not show the devices of the remote already on the port.

The restart branch looked only at the port, so a second profile opened the first one's page and never read
the settings file it was given. The remote on the port now names what it works with — its settings file and
its data folder, both spelled out fully by the process that opened them — and only a start that matches both
gets the running window back. A different profile is named instead, and a profile chosen by name is not
opened on a port that names nothing; the shared default one still gets its window.
"""

import logging

from tvpult import cli, config
from tvpult.i18n import use_lang


def _close_log_files():
    # app mode logs to a file in the (temporary) data folder: let go of it
    for h in [h for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler)]:
        logging.getLogger().removeHandler(h)
        h.close()


def _answer(config_file=None, data_dir=None):
    """What a remote on the port would answer for these two places; by default: exactly ours."""
    return {
        "config": str(config_file if config_file is not None else config.config_file().resolve()),
        "data_dir": str(data_dir if data_dir is not None else config.data_dir().resolve()),
    }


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
    opened = _already_running(monkeypatch, _answer())
    try:
        assert cli.main(["app"]) == 0
    finally:
        _close_log_files()
    assert opened and "another profile" not in capsys.readouterr().err


def test_another_settings_file_on_the_port_names_the_one_holding_it(monkeypatch, capsys):
    use_lang("en")
    other = config.config_file().parent / "ann" / "devices.toml"
    opened = _already_running(monkeypatch, _answer(config_file=other))
    try:
        assert cli.main(["app"]) == 1
    finally:
        _close_log_files()
    err = capsys.readouterr().err
    assert str(other) in err and "--port" in err
    assert "Traceback" not in err
    assert not opened  # the other profile's devices are not this shortcut's to show


def test_the_same_settings_file_with_another_data_folder_is_another_profile(monkeypatch, capsys):
    # two profiles do share one devices.toml and keep their tokens, sessions and log apart, so the data
    # folder has to match too: its remote shows and changes something else (#89 review)
    use_lang("en")
    other = config.data_dir().parent / "ann-data"
    opened = _already_running(monkeypatch, _answer(data_dir=other))
    try:
        assert cli.main(["app"]) == 1
    finally:
        _close_log_files()
    assert str(other) in capsys.readouterr().err
    assert not opened


def test_a_name_without_its_folder_is_not_a_confirmed_profile(monkeypatch, tmp_path, capsys):
    # both starts were given `--config devices.toml`, each from its own folder. A name that carries no
    # folder says nothing about which file the running remote opened, so its page stays closed (#89 review)
    use_lang("en")
    here = tmp_path / "mine"
    here.mkdir()
    monkeypatch.chdir(here)
    opened = _already_running(monkeypatch, {"config": "devices.toml", "data_dir": str(config.data_dir().resolve())})
    try:
        assert cli.main(["--config", "devices.toml", "app"]) == 1
    finally:
        _close_log_files()
    assert "does not say" in capsys.readouterr().err
    assert not opened


def test_a_chosen_profile_is_not_opened_on_a_port_that_names_nothing(monkeypatch, tmp_path, capsys):
    use_lang("en")  # an older version, or a program that only looks like ours: we cannot know whose it is
    here = tmp_path / "mine"
    here.mkdir()
    opened = _already_running(monkeypatch, None)
    try:
        assert cli.main(["--config", str(here / "devices.toml"), "app"]) == 1
    finally:
        _close_log_files()
    err = capsys.readouterr().err
    assert "does not say" in err and "--port" in err
    assert not opened


def test_a_profile_from_the_environment_is_a_chosen_one_too(monkeypatch, tmp_path, capsys):
    use_lang("en")  # TVPULT_DATA_DIR picks a profile just as surely as a flag does
    monkeypatch.setenv("TVPULT_DATA_DIR", str(tmp_path / "ann-data"))
    opened = _already_running(monkeypatch, None)
    try:
        assert cli.main(["app"]) == 1
    finally:
        _close_log_files()
    assert "does not say" in capsys.readouterr().err
    assert not opened


def test_an_older_remote_on_the_default_port_still_gets_its_window(monkeypatch, capsys):
    # nothing was chosen and nothing is named: the same folder everyone shares, so this is our own remote
    # of an older version. Refusing here would leave the plain user without a window after an upgrade (#89)
    use_lang("en")
    opened = _already_running(monkeypatch, None)
    try:
        assert cli.main(["app"]) == 0
    finally:
        _close_log_files()
    assert opened
    journal = cli.log_file().read_text(encoding="utf-8")
    assert "without naming its profile" in journal
    assert "another profile" not in capsys.readouterr().err


def test_the_conflict_reaches_the_log_file_the_shortcut_user_has(monkeypatch):
    use_lang("en")  # started from a shortcut nobody sees the console, so both places have to be in the log
    other = config.config_file().parent / "ann" / "devices.toml"
    _already_running(monkeypatch, _answer(config_file=other))
    try:
        assert cli.main(["app"]) == 1
    finally:
        _close_log_files()
    journal = cli.log_file().read_text(encoding="utf-8")
    assert str(other) in journal and str(config.config_file()) in journal


def test_the_confirmed_match_reaches_the_log_with_the_running_remote(monkeypatch):
    # nothing was refused here, but a person looking later should still see which remote answered the port
    use_lang("en")
    _already_running(monkeypatch, _answer())
    try:
        assert cli.main(["app"]) == 0
    finally:
        _close_log_files()
    journal = cli.log_file().read_text(encoding="utf-8")
    assert str(config.data_dir().resolve()) in journal


def test_each_side_spells_its_own_paths_out_fully(monkeypatch, tmp_path):
    # the remote answers with full paths, so only our own working folder can spell out the paths we were
    # given: the same file typed two ways stays one profile, a name without a folder never matches (#89)
    here = tmp_path / "mine"
    here.mkdir()
    data = tmp_path / "data"
    config.use_paths("devices.toml", data)
    monkeypatch.chdir(here)
    ours = cli._our_profile()
    assert cli._same_profile({"config": str(here / "devices.toml"), "data_dir": str(data)}, ours)
    assert not cli._same_profile({"config": str(here / "ann" / "devices.toml"), "data_dir": str(data)}, ours)
    assert not cli._same_profile({"config": "devices.toml", "data_dir": str(data)}, ours)
    assert not cli._names_a_profile({"config": "devices.toml", "data_dir": str(data)})
    assert cli._names_a_profile({"config": str(here / "devices.toml"), "data_dir": str(data)})
