"""#63 and #90: a devices.toml that can't be read (a folder, a denied file) becomes a ConfigError the page shows.

The handler in cli.py already prints a ConfigError and returns 1 (or keeps the shortcut's page up);
what load_config must do is not let an OSError escape. A missing file still means the setup wizard.

#90 is about how the loader learns whether the file is there. `exists()` and `is_dir()` are no help: Python
3.12 and 3.13 let PermissionError out of them, Python 3.14 answers `False` instead — for a denied file just
as for a missing one. So the loader asks for the file's own metadata: `FileNotFoundError` means first run,
any other denial is the same localized ConfigError, never a traceback and never the wizard.
"""

from pathlib import Path

import pytest

from tvpult import config
from tvpult.config import ConfigError, load_config
from tvpult.i18n import strings, use_lang
from tvpult.server import dispatch

NEW_CODES = ("config_not_file", "config_unreadable")


def _denied_stat(monkeypatch):
    """The OS refuses the metadata check: this is what a locked file or an unreadable folder does to us."""

    def denied(*a, **k):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(Path, "stat", denied)


def _says_absent(monkeypatch):
    """Python 3.14 answers `False` to exists()/is_dir() when the metadata check was denied."""
    monkeypatch.setattr(Path, "exists", lambda self, **k: False)
    monkeypatch.setattr(Path, "is_dir", lambda self: False)


# --- load_config ------------------------------------------------------------------------------------------
def test_a_folder_instead_of_a_file_names_itself(tmp_path):
    # `--config %TEMP%` is the likeliest slip; on Windows reading a folder says "permission denied"
    with pytest.raises(ConfigError) as e:
        load_config(tmp_path)
    assert e.value.code == "config_not_file"
    assert e.value.params["where"] == str(tmp_path)


def test_a_denied_read_keeps_the_os_reason(tmp_path, monkeypatch):
    # chmod 0o000 proves nothing on Windows or under root: fake what the OS would raise
    p = tmp_path / "devices.toml"
    p.write_text('[tv.a]\nname = "A"\n', encoding="utf-8")  # would be config_missing if it were read

    def denied(*a, **k):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(Path, "read_text", denied)
    with pytest.raises(ConfigError) as e:
        load_config(p)
    assert e.value.code == "config_unreadable"
    assert e.value.params["where"] == str(p)
    assert e.value.params["detail"] == "denied"


# --- #90: the OS may deny the metadata check itself, before any read ----------------------------------------
def test_a_denied_stat_becomes_a_config_error(tmp_path, monkeypatch):
    # e.g. an unreadable parent folder: the refusal is a denied file, not an absent one
    p = tmp_path / "private" / "devices.toml"
    _denied_stat(monkeypatch)
    with pytest.raises(ConfigError) as e:
        load_config(p)
    assert e.value.code == "config_unreadable"
    assert e.value.params["where"] == str(p)
    assert e.value.params["detail"] == "denied"


def test_a_denial_that_python_314_calls_absent_is_still_a_config_error(tmp_path, monkeypatch):
    # the case the check on exists()/is_dir() missed: 3.14 swallows the refusal and says "no such file",
    # which is the words for "start the wizard" — and a wizard would write over a file that only is locked
    p = tmp_path / "private" / "devices.toml"
    _denied_stat(monkeypatch)
    _says_absent(monkeypatch)
    with pytest.raises(ConfigError) as e:
        load_config(p)
    assert e.value.code == "config_unreadable"
    assert e.value.params["detail"] == "denied"


def test_a_folder_is_named_even_when_is_dir_does_not_see_it(tmp_path, monkeypatch):
    # same swallowing on the second check: 3.14 says "not a folder" about a folder it may not look into,
    # and the file's own metadata still says what it is
    _says_absent(monkeypatch)
    with pytest.raises(ConfigError) as e:
        load_config(tmp_path)
    assert e.value.code == "config_not_file"


# --- a genuinely missing file is first run, not an error ------------------------------------------------------
def test_a_file_that_is_really_absent_means_the_wizard(tmp_path):
    assert load_config(tmp_path / "devices.toml").empty


def test_a_path_through_a_file_means_the_wizard(tmp_path):
    # devices.toml inside something that is a plain file: the OS says NotADirectoryError, still no config yet
    holder = tmp_path / "notafolder"
    holder.write_text("x", encoding="utf-8")
    assert load_config(holder / "devices.toml").empty


# --- the command line and the shortcut page ------------------------------------------------------------------
def test_cli_status_with_a_denied_stat_exits_one_without_a_traceback(tmp_path, monkeypatch, capsys):
    from tvpult.cli import main

    _denied_stat(monkeypatch)
    _says_absent(monkeypatch)
    use_lang("en")
    assert main(["status"]) == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err and "PermissionError" not in err
    assert "can't read" in err and str(config.config_file()) in err  # the file, not the wizard
    assert "setup wizard" not in err  # a locked file is not an invitation to write a new one


def test_app_mode_with_a_denied_stat_starts_anyway(monkeypatch, tmp_path):
    from tvpult import cli, server

    started = {}
    monkeypatch.setattr(cli, "_our_server_running", lambda port: False)
    monkeypatch.setattr(server, "serve", lambda home, *a, **k: started.setdefault("home", home))

    _denied_stat(monkeypatch)
    _says_absent(monkeypatch)
    denied_path = str(tmp_path / "secret" / "devices.toml")
    try:
        assert cli.main(["--no-browser", "--config", denied_path, "app", "--port", "8797"]) == 0
    finally:
        import logging

        for h in [h for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler)]:
            logging.getLogger().removeHandler(h)
            h.close()
    home = started["home"]
    assert home.config_error is not None and home.config_error.code == "config_unreadable"
    assert not home.setup_needed  # the wizard would overwrite a file we failed to see


def test_a_missing_file_still_means_the_wizard(capsys):
    from tvpult.cli import main
    from tvpult.devices import Home

    assert not config.config_file().exists()
    cfg = load_config()  # first run, not an error
    assert cfg.empty
    assert Home(cfg, local_ip_fn=lambda: None, adapters_fn=list).setup_needed
    use_lang("en")
    assert main(["status"]) == 1
    assert "setup wizard" in capsys.readouterr().err


# --- the two new codes speak both languages -----------------------------------------------------------------
def test_both_new_codes_exist_in_both_dictionaries():
    for lang in ("en", "ru"):
        for code in NEW_CODES:
            assert f"err.{code}" in strings(lang)


def test_both_new_codes_are_translated():
    e1 = ConfigError(code="config_not_file", where="C:\\temp\\devices.toml")
    e2 = ConfigError(code="config_unreadable", where="C:\\temp\\devices.toml", detail="denied")
    for e in (e1, e2):
        use_lang("ru")
        ru = e.localized()
        use_lang("en")
        en = e.localized()
        assert ru.strip() and en.strip()
        assert ru != en
        assert "C:\\temp\\devices.toml" in ru and "C:\\temp\\devices.toml" in en
    assert "denied" in e2.localized()  # the OS reason survives in the translated line


def test_cli_status_with_a_folder_exits_one_with_a_message(tmp_path, capsys):
    from tvpult.cli import main

    use_lang("en")
    assert main(["--config", str(tmp_path), "status"]) == 1
    err = capsys.readouterr().err
    assert str(tmp_path) in err and "is a folder" in err and "Traceback" not in err


def test_cli_key_with_a_folder_exits_one(tmp_path, capsys):
    from tvpult.cli import main

    assert main(["--config", str(tmp_path), "key", "a", "ok"]) == 1
    assert "Traceback" not in capsys.readouterr().err


def test_app_mode_with_a_folder_starts_anyway_and_the_page_shows_the_reason(monkeypatch, tmp_path):
    from tvpult import cli, server

    started = {}
    monkeypatch.setattr(cli, "_our_server_running", lambda port: False)
    monkeypatch.setattr(server, "serve", lambda home, *a, **k: started.setdefault("home", home))
    try:
        assert cli.main(["--no-browser", "--config", str(tmp_path), "app", "--port", "8798"]) == 0
    finally:  # app mode logs to a file in the (temporary) data folder: let go of it
        import logging

        for h in [h for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler)]:
            logging.getLogger().removeHandler(h)
            h.close()
    home = started["home"]
    assert home.config_error is not None and home.config_error.code == "config_not_file"
    assert not home.setup_needed  # no wizard over an unreadable file
    status = dispatch(home, "GET", "/api/status", {})
    assert status["config_error"]["code"] == "config_not_file"
    assert status["config_error"]["file"] == str(tmp_path)
    page = (config.PACKAGE_DIR / "static" / "index.html").read_text(encoding="utf-8")
    assert "s.config_error" in page  # the page is built to show exactly this


# --- #122: the last exists()/is_dir() checks --------------------------------------------------------------------
def _deny(monkeypatch, target, *names):
    """Python 3.14 as seen from one file: exists()/is_dir() say False, and any real access to it is refused."""
    _says_absent(monkeypatch)

    def wrap(name):
        real = getattr(Path, name)

        def guarded(self, *a, **k):
            if self == target:
                raise PermissionError(13, "denied")
            return real(self, *a, **k)

        monkeypatch.setattr(Path, name, guarded)

    for name in names:
        wrap(name)


LOCKED = '# my notes\n[tv.living]\nname = "Living room"\nhost = "192.168.1.50"\n'


def _locked_config():
    path = config.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(LOCKED, encoding="utf-8")
    return path


def test_adding_a_tv_never_starts_a_new_file_over_a_denied_one(monkeypatch):
    path = _locked_config()
    _deny(monkeypatch, path, "read_text")
    with pytest.raises(PermissionError):
        config.add_tv_to_config(config.TvConfig(id="new", name="New", host="192.168.1.51"))
    monkeypatch.undo()
    assert path.read_text(encoding="utf-8") == LOCKED  # not replaced by a file of one TV


def test_editing_the_settings_never_starts_from_an_empty_document(monkeypatch):
    path = _locked_config()
    _deny(monkeypatch, path, "read_text")
    with pytest.raises(PermissionError):
        config.update_device("tv", "living", name="Other")
    monkeypatch.undo()
    assert path.read_text(encoding="utf-8") == LOCKED


def test_init_never_copies_the_example_over_a_denied_file(monkeypatch):
    path = _locked_config()
    _deny(monkeypatch, path, "stat")
    with pytest.raises(PermissionError):
        config.init_config(path)
    monkeypatch.undo()
    assert path.read_text(encoding="utf-8") == LOCKED


def test_init_leaves_an_existing_file_alone_even_when_exists_says_no(monkeypatch):
    path = _locked_config()
    _says_absent(monkeypatch)
    assert config.init_config(path) is False
    assert path.read_text(encoding="utf-8") == LOCKED


def test_init_still_creates_a_missing_file(tmp_path):
    path = tmp_path / "new" / "devices.toml"
    assert config.init_config(path) is True and path.read_bytes() == config.EXAMPLE_CONFIG.read_bytes()
    assert config.init_config(path) is False


def _home_with_token(text="old"):
    from tvpult.config import Config, TvConfig
    from tvpult.devices import Home

    cfg = TvConfig(id="living", name="Living room", host="192.168.1.50")
    home = Home(Config(tvs={"living": cfg}), local_ip_fn=lambda: None, adapters_fn=list)
    cfg.token_file.parent.mkdir(parents=True, exist_ok=True)
    cfg.token_file.write_text(text, encoding="utf-8")
    return home, cfg.token_file


def test_repair_does_not_drop_a_token_it_may_not_read(monkeypatch):
    from tvpult.devices import DeviceError, SamsungTv

    home, token = _home_with_token()
    monkeypatch.setattr(SamsungTv, "pair", lambda self, timeout=45: (_ for _ in ()).throw(AssertionError("paired")))
    _deny(monkeypatch, token, "read_bytes")
    with pytest.raises(DeviceError) as e:
        home.repair("living")
    assert e.value.code == "device_failed"
    monkeypatch.undo()
    assert token.read_text(encoding="utf-8") == "old"  # not unlinked on the strength of a False


def test_unpair_reports_a_token_that_exists_even_when_exists_says_no(monkeypatch):
    home, token = _home_with_token()
    _says_absent(monkeypatch)
    assert home.unpair("living") == {"id": "living", "unpaired": True}
    monkeypatch.undo()
    assert not token.exists()


def test_status_says_paired_for_a_token_exists_cannot_see(monkeypatch):
    home, _ = _home_with_token()
    monkeypatch.setattr("tvpult.devices._port_open", lambda h, p, timeout=1.0: False)
    _says_absent(monkeypatch)
    assert home.tv("living").status()["paired"] is True


def test_paths_does_not_call_a_denied_config_missing(monkeypatch, capsys):
    from tvpult.cli import main

    path = _locked_config()
    use_lang("en")
    _says_absent(monkeypatch)
    assert main(["paths"]) == 0
    assert "not yet" not in capsys.readouterr().out  # it is there
    _deny(monkeypatch, path, "stat")
    assert main(["paths"]) == 0
    assert "not yet" not in capsys.readouterr().out  # denied is not missing
