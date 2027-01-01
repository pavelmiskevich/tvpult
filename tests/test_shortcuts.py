"""#35: `tvpult shortcut` on Linux (.desktop) and macOS (an app in ~/Applications), and finding a browser there.

The platform is passed in, so every system CI runs on checks all three.
"""

import os
import plistlib
import shlex
import struct
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

from tvpult import cli, config, shortcuts
from tvpult.i18n import use_lang


def _entry(text: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def _entry_file(path: Path) -> dict[str, str]:
    """The .desktop file the way its reader sees it: the Exec key and the Desktop Entry value each double a
    backslash, which only a path on this host has — on Linux both layers leave the path exactly as written.
    """
    return _entry(path.read_text(encoding="utf-8").replace("\\\\", "\\").replace("\\\\", "\\"))


def test_desktop_entry_runs_this_python_without_a_terminal():
    data = PurePosixPath("/home/ann/.local/share/tvpult")
    text = shortcuts.desktop_entry(
        "/home/ann/.venv/bin/python", ["-m", "tvpult", "app"], "TV Remote", "Remote", data / "tvpult.png", data
    )
    assert text.startswith("[Desktop Entry]\n") and text.endswith("\n")
    e = _entry(text)
    assert e["Type"] == "Application" and e["Terminal"] == "false"
    assert e["Exec"] == "/home/ann/.venv/bin/python -m tvpult app"
    assert e["Name"] == "TV Remote" and e["Icon"] == f"{data}/tvpult.png" and e["Path"] == str(data)


def test_desktop_entry_quotes_what_the_spec_reserves(tmp_path):
    text = shortcuts.desktop_entry(
        '/home/o"neil/my $dir/100%/py', ["-m", "tvpult", "app", "--lan"], "Пульт ТВ", "x", tmp_path / "i.png", tmp_path
    )
    e = _entry(text)
    # quoted for the space, `"` and `$` escaped inside, `%` doubled, then the backslashes escaped as a string value
    assert e["Exec"] == '"/home/o\\\\"neil/my \\\\$dir/100%%/py" -m tvpult app --lan'
    assert e["Name"] == "Пульт ТВ"


def test_linux_shortcut_goes_to_the_menu_and_the_desktop(tmp_path):
    apps, desktop = tmp_path / "apps", tmp_path / "Desktop"
    desktop.mkdir()
    made = shortcuts.make_linux_shortcut(
        "/usr/bin/python3", ["-m", "tvpult", "app"], "TV", "c", tmp_path, apps, desktop
    )
    assert made == [apps / "tvpult.desktop", desktop / "tvpult.desktop"]
    assert made[0].read_bytes() == made[1].read_bytes() and b"\r\n" not in made[0].read_bytes()
    assert (tmp_path / "tvpult.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    if sys.platform != "win32":
        assert made[1].stat().st_mode & 0o111  # a desktop launcher must be executable


def test_linux_shortcut_without_a_desktop_folder(tmp_path):
    made = shortcuts.make_linux_shortcut("/usr/bin/python3", ["app"], "TV", "c", tmp_path, tmp_path / "apps", None)
    assert made == [tmp_path / "apps" / "tvpult.desktop"]


def test_linux_dirs_follow_xdg(tmp_path):
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    (home / "Рабочий стол").mkdir()
    (home / ".config/user-dirs.dirs").write_text('# comment\nXDG_DESKTOP_DIR="$HOME/Рабочий стол"\n', encoding="utf-8")
    apps, desktop = shortcuts.linux_dirs({}, home)
    assert apps == home / ".local/share/applications" and desktop == home / "Рабочий стол"
    apps, desktop = shortcuts.linux_dirs({"XDG_DATA_HOME": str(tmp_path / "data")}, tmp_path / "nobody")
    assert apps == tmp_path / "data/applications" and desktop is None  # no desktop folder: menu only


def test_mac_app_bundle(tmp_path):
    app = shortcuts.make_mac_app(
        "/Users/o'neil/.venv/bin/python", ["-m", "tvpult", "app"], "Пульт ТВ", "0.1.0", tmp_path / "data", tmp_path
    )
    assert app == tmp_path / "Пульт ТВ.app"
    info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    assert info["CFBundleExecutable"] == "tvpult" and info["CFBundleName"] == "Пульт ТВ"
    assert info["LSUIElement"] is True and info["CFBundleVersion"] == "0.1.0"
    script = (app / "Contents/MacOS/tvpult").read_text(encoding="utf-8")
    assert script.startswith("#!/bin/sh\n") and "\r" not in script
    assert "exec '/Users/o'\"'\"'neil/.venv/bin/python' -m tvpult app\n" in script
    icns = (app / "Contents/Resources/tvpult.icns").read_bytes()
    assert icns[:4] == b"icns" and struct.unpack(">I", icns[4:8])[0] == len(icns) and icns[8:12] == b"ic07"
    assert icns[16:24] == b"\x89PNG\r\n\x1a\n"
    again = shortcuts.make_mac_app("/py", ["app"], "Пульт ТВ", "0.1.0", tmp_path / "data", tmp_path)
    assert again == app and "exec /py app" in (app / "Contents/MacOS/tvpult").read_text(encoding="utf-8")


def test_outside_windows_the_shortcut_runs_this_python():
    assert cli.shortcut_target("/opt/venv/bin/python", platform="linux") == ("/opt/venv/bin/python", "-m tvpult app")
    assert cli.shortcut_target("/opt/venv/bin/python", platform="darwin") == ("/opt/venv/bin/python", "-m tvpult app")


@pytest.fixture
def home_dir(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return home


def test_make_shortcut_on_linux(home_dir):
    use_lang("en")
    (home_dir / "Desktop").mkdir()
    made = cli._make_shortcut(lan=True, platform="linux")
    assert made == [
        str(home_dir / ".local/share/applications/tvpult.desktop"),
        str(home_dir / "Desktop/tvpult.desktop"),
    ]
    e = _entry(Path(made[0]).read_text(encoding="utf-8"))
    assert e["Exec"].endswith(" -m tvpult app --lan") and e["Name"] == "TV Remote"


def test_make_shortcut_on_mac(home_dir):
    use_lang("en")
    made = cli._make_shortcut(platform="darwin")
    assert made == [str(home_dir / "Applications/TV Remote.app")]
    assert (home_dir / "Applications/TV Remote.app/Contents/MacOS/tvpult").is_file()


def test_a_folder_that_cant_be_written_is_one_error(home_dir):
    (home_dir / ".local").write_text("not a folder", encoding="utf-8")
    with pytest.raises(cli.DeviceError) as e:
        cli._make_shortcut(platform="linux")
    assert e.value.code == "shortcut"


@pytest.mark.parametrize(("platform", "hint"), [("linux", "Allow Launching"), ("darwin", "Launchpad")])
def test_cli_prints_every_place_and_a_hint(monkeypatch, capsys, platform, hint):
    use_lang("en")
    monkeypatch.setattr(
        cli,
        "_make_shortcut",
        lambda lan=False, config=None, data_dir=None, port=None: ["/a/tvpult.desktop", "/b/tvpult.desktop"],
    )
    monkeypatch.setattr(sys, "platform", platform)
    assert cli.main(["shortcut"]) == 0
    out = capsys.readouterr().out
    assert "Shortcut created: /a/tvpult.desktop" in out and "Shortcut created: /b/tvpult.desktop" in out
    assert hint in out


def test_linux_browser_is_found_on_the_path(monkeypatch):
    found = {"chromium": "/usr/bin/chromium"}
    monkeypatch.setattr(cli.shutil, "which", lambda name: found.get(name))
    assert cli._browser("linux") == "/usr/bin/chromium"
    found.clear()
    assert cli._browser("linux") is None  # an ordinary browser tab then


def test_mac_browser_in_the_users_applications(home_dir, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    exe = home_dir / "Applications/Chromium.app/Contents/MacOS/Chromium"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    if Path("/Applications/Google Chrome.app").exists():  # a real Mac with Chrome finds that first
        pytest.skip("Chrome is installed system-wide here")
    assert cli._browser("darwin") == str(exe)


# --- #62: the shortcut carries the --config/--data-dir it was given --------------------------------------


def test_shortcut_arguments_keeps_given_paths_absolute_and_before_the_command(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # a relative path is resolved from the current directory, at generation time
    cfg = Path("My Files") / "devices.toml"  # relative, with a space: the shortcut must get an absolute quoted path
    data = Path("My Data")
    args = cli.shortcut_arguments(config=cfg, data_dir=data, lan=True)
    assert args == [
        "-m",
        "tvpult",
        "--config",
        os.path.abspath("My Files/devices.toml"),
        "--data-dir",
        os.path.abspath("My Data"),
        "app",
        "--lan",
    ]
    assert args.index("--config") < args.index("app")  # tvpult's global options go before the subcommand
    assert args.index("--data-dir") < args.index("app")


def test_shortcut_arguments_stays_unchanged_without_paths():
    assert cli.shortcut_arguments() == ["-m", "tvpult", "app"]
    assert cli.shortcut_arguments(lan=True) == ["-m", "tvpult", "app", "--lan"]
    cfg = os.path.join(os.getcwd(), "c.toml")
    assert cli.shortcut_arguments(config="c.toml") == ["-m", "tvpult", "--config", cfg, "app"]  # --lan stays off


def test_linux_shortcut_quotes_the_given_path_for_the_desktop_spec():
    # a fixed POSIX path so the quoting is exactly the Desktop Entry spec on every runner
    data = PurePosixPath("/home/ann/.local/share/tvpult")
    args = ["-m", "tvpult", "--config", "/home/ann/My Files/devices.toml", "--data-dir", "/home/ann/My Data", "app"]
    e = _entry(shortcuts.desktop_entry("/home/ann/.venv/bin/python", args, "TV", "c", data / "i.png", data))
    assert e["Exec"] == (
        '/home/ann/.venv/bin/python -m tvpult --config "/home/ann/My Files/devices.toml"'
        ' --data-dir "/home/ann/My Data" app'
    )


def test_mac_shortcut_quotes_the_given_path_for_the_shell():
    # a fixed POSIX path so shlex quoting is exact on every runner
    script = shortcuts.launcher_script(
        "/Users/o'neil/.venv/bin/python",
        ["-m", "tvpult", "--config", "/Users/ann/My Files/devices.toml", "app"],
        PurePosixPath("/Users/ann/.local/share/tvpult"),
    )
    assert "exec '/Users/o'\"'\"'neil/.venv/bin/python' -m tvpult" in script
    assert " --config '/Users/ann/My Files/devices.toml' app\n" in script


def test_windows_arguments_quotes_the_path_for_the_lnk(tmp_path, monkeypatch):
    # the .lnk Arguments field is parsed like a Windows command line
    seen = {}

    def capture(path, target, arguments, workdir, icon, description):
        seen.update(path=path, target=target, arguments=arguments, workdir=workdir, icon=icon, description=description)
        return path

    monkeypatch.setattr(shortcuts, "write_windows_lnk", capture)
    data = tmp_path / "Data"
    desktop = tmp_path / "Desktop"
    lnk = shortcuts.make_windows_shortcut(
        r"C:\py\pythonw.exe",
        ["-m", "tvpult", "--config", r"C:\My Files\devices.toml", "app", "--lan"],
        "TV Remote",
        "Remote for TVs",
        data,
        desktop,
    )
    assert lnk == desktop / "TV Remote.lnk"
    assert (data / "tvpult.ico").is_file()
    assert seen["arguments"] == r'-m tvpult --config "C:\My Files\devices.toml" app --lan'
    assert seen["target"] == r"C:\py\pythonw.exe"
    assert seen["workdir"] == data
    assert seen["icon"] == data / "tvpult.ico"
    assert seen["description"] == "Remote for TVs"


def test_make_shortcut_on_linux_carries_the_explicit_paths(home_dir, tmp_path):
    use_lang("en")
    (home_dir / "Desktop").mkdir()
    cfg = tmp_path / "My Files" / "devices.toml"
    cfg.parent.mkdir()
    cfg.write_text("", encoding="utf-8")
    data = tmp_path / "My Data"
    data.mkdir()
    made = cli._make_shortcut(platform="linux", config=cfg, data_dir=data)
    exec_ = _entry(Path(made[0]).read_text(encoding="utf-8"))["Exec"]
    assert exec_.endswith(" app") and "--lan" not in exec_
    assert exec_.index("--config") < exec_.index("app") and "--data-dir" in exec_
    assert "My Files" in exec_ and "My Data" in exec_  # the absolute path (a no-separator segment) survived


def test_make_shortcut_on_mac_carries_the_explicit_paths(home_dir, tmp_path):
    use_lang("en")
    cfg = tmp_path / "My Files" / "devices.toml"
    cfg.parent.mkdir()
    cfg.write_text("", encoding="utf-8")
    data = tmp_path / "My Data"
    data.mkdir()
    cli._make_shortcut(platform="darwin", config=cfg, data_dir=data)
    script = (home_dir / "Applications/TV Remote.app/Contents/MacOS/tvpult").read_text(encoding="utf-8")
    assert script.rstrip("\n").endswith(" app")
    assert "--config" in script and "--data-dir" in script and "My Files" in script and "My Data" in script


def test_make_shortcut_on_windows_carries_the_explicit_paths(tmp_path, monkeypatch):
    seen = {}
    desktop = tmp_path / "Desktop"
    monkeypatch.setattr(cli, "shortcut_target", lambda platform=None: ("pythonw.exe", "-m tvpult app"))
    monkeypatch.setattr(shortcuts, "windows_desktop_dir", lambda: desktop)

    def capture(path, target, arguments, workdir, icon, description):
        seen.update(path=path, target=target, arguments=arguments, workdir=workdir, icon=icon, description=description)
        return path

    monkeypatch.setattr(shortcuts, "write_windows_lnk", capture)
    cfg = tmp_path / "My Files" / "devices.toml"
    cfg.parent.mkdir()
    cfg.write_text("", encoding="utf-8")
    data = tmp_path / "My Data"
    data.mkdir()
    made = cli._make_shortcut(platform="win32", config=cfg, data_dir=data, lan=True)
    assert made == [str(desktop / "Пульт ТВ.lnk")]
    assert (data / "tvpult.ico").is_file()
    arguments = seen["arguments"]
    assert arguments.endswith(" app --lan")
    assert arguments.index("--config") < arguments.index("app") and "--data-dir" in arguments
    assert "My Files" in arguments
    assert seen["description"] == "Пульт для телевизоров и саундбара"


def test_make_shortcut_ignores_paths_that_were_not_given(home_dir):
    use_lang("en")
    (home_dir / "Desktop").mkdir()
    made = cli._make_shortcut(platform="linux")  # no --config/--data-dir: the shortcut keeps the default profile
    exec_ = _entry(Path(made[0]).read_text(encoding="utf-8"))["Exec"]
    assert exec_.endswith(" -m tvpult app") and "--config" not in exec_ and "--data-dir" not in exec_


# --- #89: the shortcut of a second profile starts the remote on a port of its own ---------------------------
def test_shortcut_arguments_put_the_port_after_the_command():
    # --port belongs to `app`, like --lan, so it comes after it; --config/--data-dir stay before, as in a shell
    assert cli.shortcut_arguments(lan=True, port=8834) == ["-m", "tvpult", "app", "--port", "8834", "--lan"]


def test_a_shortcut_without_a_port_keeps_the_default_one():
    assert "--port" not in " ".join(cli.shortcut_arguments(lan=True))


def test_make_shortcut_on_linux_starts_the_remote_on_its_own_port(home_dir):
    use_lang("en")
    (home_dir / "Desktop").mkdir()
    made = cli._make_shortcut(platform="linux", port=8834)
    assert _entry(Path(made[0]).read_text(encoding="utf-8"))["Exec"].endswith("app --port 8834")


def test_a_port_out_of_range_is_refused_before_the_shortcut_is_written(monkeypatch, capsys):
    use_lang("en")

    def no_write(*a, **k):
        raise AssertionError("a test tried to write a shortcut for a port that cannot be listened on")

    monkeypatch.setattr(cli, "_make_shortcut", no_write)
    assert cli.main(["shortcut", "--port", "0"]) == 2
    assert "between 1 and 65535" in capsys.readouterr().err


# --- #88: a --data-dir typed as a relative path is absolute everywhere in the shortcut ------------------------
@pytest.fixture
def relative_profile(tmp_path, monkeypatch):
    """What `tvpult --data-dir "profile data" shortcut` leaves: the folder as the user typed it, in the cwd."""
    use_lang("en")
    workspace = tmp_path / "workspace"
    (workspace / "profile data").mkdir(parents=True)
    monkeypatch.chdir(workspace)
    config.use_paths(None, "profile data")  # main() does the same with that flag
    return "profile data"


def test_make_shortcut_on_linux_starts_in_an_absolute_folder(home_dir, relative_profile):
    (home_dir / "Desktop").mkdir()
    made = cli._make_shortcut(platform="linux", data_dir=relative_profile)
    absolute = str(Path.cwd() / relative_profile)
    entry = _entry_file(Path(made[0]))
    assert entry["Path"] == absolute  # not "profile data": a launcher from the menu has no working directory
    assert entry["Icon"] == str(Path(absolute) / "tvpult.png")  # the icon next to it, in the same folder
    assert entry["Exec"].endswith(f'--data-dir "{absolute}" app')  # one and the same folder in both lines
    assert f'--data-dir "{relative_profile}"' not in entry["Exec"]


def test_make_shortcut_on_mac_cd_s_into_an_absolute_folder(home_dir, relative_profile):
    cli._make_shortcut(platform="darwin", data_dir=relative_profile)
    script = (home_dir / "Applications/TV Remote.app/Contents/MacOS/tvpult").read_text(encoding="utf-8")
    absolute = str(Path.cwd() / relative_profile)
    # Finder starts the bundle from "/", so `cd 'profile data' || exit 1` stopped the launch before Python
    assert script.splitlines()[1] == f"cd '{absolute}' || exit 1"
    assert f"cd '{relative_profile}'" not in script
    assert f"--data-dir '{absolute}'" in script  # the command it execs names the same folder


def test_make_shortcut_on_windows_works_in_an_absolute_folder(tmp_path, monkeypatch, relative_profile):
    seen = {}
    desktop = tmp_path / "Desktop"

    def capture(path, target, arguments, workdir, icon, description):
        seen.update(arguments=arguments, workdir=workdir, icon=icon, description=description)
        return path

    monkeypatch.setattr(cli, "shortcut_target", lambda platform=None: ("pythonw.exe", "-m tvpult app"))
    monkeypatch.setattr(shortcuts, "windows_desktop_dir", lambda: desktop)
    monkeypatch.setattr(shortcuts, "write_windows_lnk", capture)
    made = cli._make_shortcut(platform="win32", data_dir=relative_profile)
    absolute = Path.cwd() / relative_profile
    assert made == [str(desktop / "TV Remote.lnk")]
    assert seen["workdir"] == absolute  # opened from any shortcut location
    assert seen["icon"] == absolute / "tvpult.ico"
    assert (absolute / "tvpult.ico").is_file()
    assert f'--data-dir "{absolute}"' in seen["arguments"]


# --- #88: a profile the environment named is absolute in the arguments too -----------------------------------
@pytest.fixture
def profile_named_by_the_environment(tmp_path, monkeypatch):
    """The documented setting typed as a relative path: TVPULT_DATA_DIR=profile-data, run from elsewhere.

    `main()` keeps what `default_paths()` read from the environment at import; this does the same.
    """
    use_lang("en")
    workspace = tmp_path / "workspace"
    (workspace / "profile data").mkdir(parents=True)
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("TVPULT_DATA_DIR", "profile data")
    config.use_paths(None, config.default_paths().data_dir)
    return "profile data"


def test_an_environment_profile_is_named_absolute_in_the_menu_entry(home_dir, profile_named_by_the_environment):
    # nothing was passed on the command line, so the shortcut used to carry no --data-dir at all
    (home_dir / "Desktop").mkdir()
    made = cli._make_shortcut(platform="linux")
    absolute = str(Path.cwd() / profile_named_by_the_environment)
    entry = _entry_file(Path(made[0]))
    assert entry["Exec"].endswith(f'--data-dir "{absolute}" app')  # the folder as this process sees it
    assert entry["Path"] == absolute  # the same folder to work in ...
    assert entry["Icon"] == str(Path(absolute) / "tvpult.png")  # ... and the icon inside it


def test_an_environment_profile_is_not_read_a_second_time(home_dir, profile_named_by_the_environment):
    """The launch argument, not the inherited variable, is what fixes the folder.

    A child that inherits TVPULT_DATA_DIR and starts in the shortcut's working folder resolves the relative
    value there and lands one level deeper (`profile-data/profile-data`); a child that does not inherit it
    opens the default profile. Naming the folder in the arguments settles both: --data-dir wins over the
    variable, and it is already the absolute path this process works in.
    """
    (home_dir / "Desktop").mkdir()
    made = cli._make_shortcut(platform="linux")
    entry = _entry_file(Path(made[0]))
    words = shlex.split(entry["Exec"])  # the shell's own reading of the Exec line
    named = Path(words[words.index("--data-dir") + 1])  # quoted or not, it is one token either way
    assert named == Path.cwd() / profile_named_by_the_environment
    assert (Path(entry["Path"]) / os.environ["TVPULT_DATA_DIR"]) != named  # the second reading, one level deep


def test_an_environment_profile_agrees_with_the_windows_folder_and_icon(monkeypatch, home_dir):
    """The three places a .lnk stores - arguments, working folder, icon - name one folder, from any cwd."""
    use_lang("en")
    workspace = home_dir / "elsewhere"
    (workspace / "profile data").mkdir(parents=True)
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("TVPULT_DATA_DIR", "profile data")
    config.use_paths(None, config.default_paths().data_dir)
    seen = {}
    desktop = home_dir / "Desktop"

    def capture(path, target, arguments, workdir, icon, description):
        seen.update(arguments=arguments, workdir=workdir, icon=icon, description=description)
        return path

    monkeypatch.setattr(cli, "shortcut_target", lambda platform=None: ("pythonw.exe", "-m tvpult app"))
    monkeypatch.setattr(shortcuts, "windows_desktop_dir", lambda: desktop)
    monkeypatch.setattr(shortcuts, "write_windows_lnk", capture)
    made = cli._make_shortcut(platform="win32")
    absolute = Path.cwd() / "profile data"
    assert made == [str(desktop / "TV Remote.lnk")]
    assert seen["arguments"].endswith(f'--data-dir "{absolute}" app')  # a space: list2cmdline quotes it
    assert seen["workdir"] == absolute
    assert seen["icon"] == absolute / "tvpult.ico"
    assert (absolute / "tvpult.ico").is_file()


def test_windows_shortcut_oserror_becomes_device_error(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "shortcut_target", lambda platform=None: ("pythonw.exe", "-m tvpult app"))
    monkeypatch.setattr(shortcuts, "windows_desktop_dir", lambda: tmp_path / "Desktop")

    def boom(*a, **k):
        raise OSError("IPersistFile.Save: disk full")

    monkeypatch.setattr(shortcuts, "write_windows_lnk", boom)
    with pytest.raises(cli.DeviceError) as e:
        cli._make_shortcut(platform="win32")
    assert e.value.code == "shortcut" and "disk full" in str(e.value)


def _read_windows_lnk(path: Path) -> dict[str, str]:
    import ctypes
    from ctypes import wintypes

    com = shortcuts._win_com()
    ole32 = com["ole32"]
    hr = ole32.CoInitializeEx(None, 2)
    need_uninit = hr in (0, 1)
    sl = ctypes.c_void_p()
    pf = ctypes.c_void_p()
    try:
        shortcuts._check_hr(
            ole32.CoCreateInstance(
                ctypes.byref(com["CLSID_ShellLink"]), None, 1, ctypes.byref(com["IID_IShellLinkW"]), ctypes.byref(sl)
            ),
            "CoCreateInstance",
        )
        vt = shortcuts._com_vtable(sl)
        qi = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(com["GUID"]), ctypes.POINTER(ctypes.c_void_p)
        )(vt[0])
        shortcuts._check_hr(qi(sl, ctypes.byref(com["IID_IPersistFile"]), ctypes.byref(pf)), "QueryInterface")
        pvt = shortcuts._com_vtable(pf)
        load = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPCWSTR, wintypes.DWORD)(pvt[5])
        shortcuts._check_hr(load(pf, str(path), 0), "IPersistFile.Load")
        buf = ctypes.create_unicode_buffer(1024)
        shortcuts._check_hr(
            ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, wintypes.LPWSTR, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD
            )(vt[3])(sl, buf, 1024, None, 0),
            "GetPath",
        )
        target = buf.value
        shortcuts._check_hr(
            ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPWSTR, ctypes.c_int)(vt[10])(sl, buf, 1024),
            "GetArguments",
        )
        arguments = buf.value
        shortcuts._check_hr(
            ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPWSTR, ctypes.c_int)(vt[8])(sl, buf, 1024),
            "GetWorkingDirectory",
        )
        workdir = buf.value
        icon_index = ctypes.c_int()
        shortcuts._check_hr(
            ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, wintypes.LPWSTR, ctypes.c_int, ctypes.POINTER(ctypes.c_int)
            )(vt[16])(sl, buf, 1024, ctypes.byref(icon_index)),
            "GetIconLocation",
        )
        icon = buf.value
        shortcuts._check_hr(
            ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPWSTR, ctypes.c_int)(vt[6])(sl, buf, 1024),
            "GetDescription",
        )
        description = buf.value
        return {
            "target": target,
            "arguments": arguments,
            "workdir": workdir,
            "icon": icon,
            "description": description,
        }
    finally:
        release_type = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
        for obj in (pf, sl):
            if obj.value:
                release_type(shortcuts._com_vtable(obj)[2])(obj)
        if need_uninit:
            ole32.CoUninitialize()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows COM IShellLinkW")
def test_windows_lnk_preserves_cyrillic_in_description_name_and_paths(tmp_path):
    """#124: Cyrillic in tooltip, filename and paths survives even on non-Cyrillic ANSI code pages."""
    data = tmp_path / "O'Neil" / "Кириллица"
    desktop = tmp_path / "Рабочий стол"
    cfg = tmp_path / "Настройки" / "devices.toml"
    target = str(Path(sys.executable))
    desc = "Пульт для телевизоров и саундбара"
    args = ["-m", "tvpult", "--config", str(cfg), "app"]
    lnk = shortcuts.make_windows_shortcut(target, args, "Пульт ТВ", desc, data, desktop)
    assert lnk == desktop / "Пульт ТВ.lnk" and lnk.is_file()
    info = _read_windows_lnk(lnk)
    assert info["description"] == desc
    assert info["arguments"] == subprocess.list2cmdline(args)
    assert info["workdir"] == str(data)
    assert info["icon"] == str(data / "tvpult.ico")
    assert info["target"] == target
    raw = lnk.read_bytes()
    assert desc.encode("utf-16-le") in raw
    assert b"?\x00?\x00?\x00" not in raw
    # Overwriting an existing shortcut updates fields cleanly.
    args_lan = [*args, "--lan"]
    lnk2 = shortcuts.make_windows_shortcut(target, args_lan, "Пульт ТВ", desc, data, desktop)
    assert lnk2 == lnk
    assert _read_windows_lnk(lnk2)["arguments"] == subprocess.list2cmdline(args_lan)


def test_linux_dirs_find_the_desktop_without_is_dir(tmp_path, monkeypatch):
    """#122: is_dir() differs between Python versions; the folder's own metadata decides."""
    home = tmp_path / "home"
    (home / "Desktop").mkdir(parents=True)
    monkeypatch.setattr(Path, "is_dir", lambda self: False)
    assert shortcuts.linux_dirs({}, home)[1] == home / "Desktop"
    real_stat = Path.stat

    def denied(self, *a, **k):
        if self == home / "Desktop":
            raise PermissionError(13, "denied")
        return real_stat(self, *a, **k)

    monkeypatch.setattr(Path, "stat", denied)
    assert shortcuts.linux_dirs({}, home)[1] is None  # a folder we may not look at is no desktop to write to
