"""tvpult's command line: the remote page, the setup wizard, TV and soundbar commands, the desktop shortcut."""

from __future__ import annotations

import argparse
import base64
import contextlib
import ipaddress
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import config as paths
from .catalog import ALLOWED_KEYS, KEY_ALIASES, UnknownKey
from .config import Config, ConfigError, init_config, load_config
from .devices import DeviceError, Home
from .errors import TvpultError, localized
from .i18n import t
from .tools import run_tool

DEFAULT_PORT = 8765
LOG_MAX_BYTES = 1_000_000
# Commands that work without any configured device.
NO_DEVICES_NEEDED = {"keys", "catalog", "shortcut", "init", "paths", "serve", "app", "find"}


def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("tvpult")
    except PackageNotFoundError:  # running from a source tree that was never installed
        return "unknown"


def shortcut_name() -> str:
    """The desktop shortcut's name, in the system language: "TV Remote" / «Пульт ТВ»."""
    return t("shortcut.name")


def _print_sightings(tvs: list[dict]) -> None:
    """`find --all`: every Samsung TV seen, configured or new; unconfirmed ones with the reason."""
    if not tvs:
        print(t("cli.no_tvs"))
        return
    for tv in tvs:
        year = tv["year"] or "?"
        who = t("cli.configured_as", id=tv["configured"]) if tv["configured"] else t("cli.new")
        mac = ":".join(tv["mac"][i : i + 2] for i in range(0, 12, 2))
        note = localized(TvpultError(tv["note"], code=tv.get("note_code") or None))
        mark = "" if tv["confirmed"] else "  ⚠ " + note
        print(f"{tv['host']:<15} {tv['model'] or '?':<16} {year:<5} {mac}  {tv['name']}  [{who}]{mark}")


def _print_catalog() -> None:
    """`tvpult catalog`: every app tvpult looks for, e.g. `kinopoisk  Кинопоиск  RU  111399000037 (2017, 2022)`."""
    from . import i18n
    from .catalog import catalog

    for app in catalog().values():
        ids = "  ".join(i.id + (f" ({', '.join(map(str, i.seen))})" if i.seen else "") for i in app.ids)
        print(f"{app.alias:<10} {app.name(i18n.lang()):<14} {','.join(app.regions):<6} {ids}")


def log_file() -> Path:
    return paths.data_dir() / "tvpult.log"


def _trim_log() -> None:
    """Start the log afresh when it grows too big (missing or locked file: nothing to do)."""
    with contextlib.suppress(OSError):
        if log_file().stat().st_size > LOG_MAX_BYTES:
            log_file().unlink()


# Devices can move to any private address (see discovery), so all private ranges bypass proxies.
_LAN_NO_PROXY = ["localhost", "127.0.0.1", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]


def _no_proxy_for_lan() -> None:
    """websocket-client honours *_proxy variables; LAN traffic must never go through a proxy."""
    current = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    merged = ",".join(dict.fromkeys(filter(None, [*current.split(","), *_LAN_NO_PROXY])))
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = merged


def _windowless_output() -> None:
    """Started without a console (desktop shortcut via pythonw): print and log into a file instead."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    paths.data_dir().mkdir(parents=True, exist_ok=True)
    _trim_log()
    stream = open(log_file(), "a", encoding="utf-8", buffering=1)  # noqa: SIM115 — stays open for the process
    stream.tvpult_log = True  # #54: this is the journal on disk — what is printed here must never carry the PIN
    sys.stdout = sys.stdout or stream
    sys.stderr = sys.stderr or stream


def _tell_about_bad_port(port: int) -> int:
    """A port out of range: one line and exit code 2, with nothing else touched (#94).

    The line goes to the console when there is one. A windowless start (the shortcut runs pythonw) has no
    console, and the log is not open yet: the range check runs ahead of every file operation, so that a data
    folder we cannot open never hides the reason behind its own error. So this one line goes to the log
    directly; a log that will not take it leaves the exit code as the whole report.
    """
    reason = t("cli.bad_port", port=port)
    if sys.stderr is not None:
        print(reason, file=sys.stderr)
        return 2
    line = logging.Formatter("%(asctime)s %(levelname)s %(message)s").format(
        logging.LogRecord("tvpult", logging.ERROR, __name__, 0, reason, None, None)
    )
    with contextlib.suppress(OSError):
        paths.data_dir().mkdir(parents=True, exist_ok=True)
        with log_file().open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    return 2


def _tailscale_self() -> tuple[str | None, str | None]:
    exe = shutil.which("tailscale")
    if not exe:
        return None, None
    try:
        out = run_tool([exe, "status", "--json"], capture_output=True, text=True, timeout=10, check=True)
        me = json.loads(out.stdout).get("Self", {})
        ips = [ip for ip in me.get("TailscaleIPs", []) if "." in ip]
        name = (me.get("DNSName") or "").rstrip(".") or None
        return (ips[0] if ips else None), name
    except (subprocess.SubprocessError, ValueError, OSError):
        return None, None


def _print_status(devs: list[dict]) -> None:
    for d in devs:
        if d["kind"] == "tv":
            if d.get("identity"):  # #55: the remote says which confirmation is missing
                state = t(f"err.{d['identity']}", name=d["name"])
            elif d.get("wrong_device"):
                state = t("cli.st.wrong_device")
            elif not d["online"]:
                state = t("cli.st.off")
            elif d.get("power") != "on":
                state = t("cli.st.standby", power=d.get("power"))
            else:
                state = t("cli.st.on")
                if d.get("wired") or d.get("network"):
                    state += ", " + (t("cli.st.wired") if d.get("wired") else d["network"])
                if d.get("current_app"):
                    state += ", " + t("cli.st.on_screen", app=d["current_app"])
            pair = "" if d.get("paired") else "  [" + t("cli.st.not_paired", id=d["id"]) + "]"
            print(f"{d['id']:<6} {d['name']:<14} {d['host']:<15} {state}{pair}")
        else:
            if not d["online"]:
                reason = t(f"err.{d['identity']}", name=d["name"]) if d.get("identity") else t("cli.st.unreachable")
                print(f"{d['id']:<6} {d['name']:<14} {d['host']:<15} {reason}")
            else:
                mute = ", " + t("cli.st.muted") if d.get("muted") else ""
                app = ", " + t("cli.st.playing", app=d["app"]) if d.get("app") else ""
                vol = t("cli.st.volume", volume=d.get("volume"))
                print(f"{d['id']:<6} {d['name']:<14} {d['host']:<15} {vol}{mute}{app}")


def _ready(home: Home, dev):
    """Before acting on a device: if it doesn't answer where we left it, search for it once."""
    if not home.ensure(dev):
        if getattr(dev, "wrong_device", False):
            raise DeviceError(code="wrong_device", name=dev.cfg.name, host=dev.host)
        reason = getattr(dev, "identity_reason", None)  # #55: unconfirmed — name the missing proof
        if reason:
            raise DeviceError(code=reason, name=dev.cfg.name)
        raise DeviceError(code="offline", name=dev.cfg.name)
    return dev


def _our_server_running(port: int) -> bool:
    import requests

    s = requests.Session()
    s.trust_env = False
    try:
        r = s.get(f"http://127.0.0.1:{port}/", timeout=2)
        return r.ok and r.headers.get("Server", "").startswith("tvpult")
    except requests.RequestException:
        return False


def _running_with_lan(port: int) -> bool:
    """Does the tvpult already running on this port listen on the home network too?"""
    import requests

    s = requests.Session()
    s.trust_env = False
    try:
        r = s.get(f"http://127.0.0.1:{port}/api/lan", timeout=2)
        return bool(r.ok and r.json().get("enabled"))
    except (requests.RequestException, ValueError, AttributeError):
        return False


_PROFILE_KEYS = ("config", "data_dir")  # the two places a profile is made of (#89)


def _running_profile(port: int) -> dict[str, str] | None:
    """What the tvpult already on this port works with, or None when it does not say (#89).

    The answer is two full paths, named by the process that opened them: only its working folder knows
    which file a name without a folder means. Half an answer is no answer, one place can match by chance.
    """
    import requests

    s = requests.Session()
    s.trust_env = False
    try:
        r = s.get(f"http://127.0.0.1:{port}/api/profile", timeout=2)
        value = r.json() if r.ok else None
    except (requests.RequestException, ValueError, AttributeError):
        return None
    if not isinstance(value, dict):
        return None
    named = {k: v for k, v in value.items() if k in _PROFILE_KEYS and isinstance(v, str) and v}
    return named if len(named) == len(_PROFILE_KEYS) else None


def _our_profile() -> dict[str, Path]:
    """The two places this start was told to work with, as it was told (#89)."""
    return {"config": paths.config_file(), "data_dir": paths.data_dir()}


def _same_place(running: str | None, ours: Path) -> bool:
    """The same file named by two processes: the other one's answer is taken as it stands, ours is
    spelled out here, where our own working folder is known; on Windows letter case is no difference."""
    if not running or not os.path.isabs(running):
        return False
    return os.path.normcase(running) == os.path.normcase(str(ours.resolve()))


def _same_profile(running: dict[str, str] | None, ours: dict[str, Path]) -> bool:
    """Does the remote on the port work with the very places we were given?

    Both of them count (#89): two profiles often share one devices.toml and keep their tokens, sessions
    and log in a folder of their own. And nothing named is nothing confirmed — when the remote says
    nothing, or names a place without its folder, no window of it is ours to open.
    """
    if not running:
        return False
    return all(_same_place(running.get(key), ours[key]) for key in _PROFILE_KEYS)


def _names_a_profile(running: dict[str, str] | None) -> bool:
    """Did the remote name both places with full paths? Only such an answer can be shown as the holder."""
    return bool(running) and all(os.path.isabs(running.get(key) or "") for key in _PROFILE_KEYS)


def _chosen_profile(a) -> bool:
    """Was this start told which profile to work with? A flag or the environment both say yes (#89).

    Only such a start has a profile to confirm: the plain one works with the folder everyone shares, and
    a remote of an older version that answers nothing is then its own remote, not somebody else's.
    """
    return bool(a.config or a.data_dir or os.environ.get("TVPULT_CONFIG") or os.environ.get("TVPULT_DATA_DIR"))


_MAC_BROWSERS = [
    "Google Chrome.app/Contents/MacOS/Google Chrome",
    "Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "Chromium.app/Contents/MacOS/Chromium",
    "Brave Browser.app/Contents/MacOS/Brave Browser",
]
_LINUX_BROWSERS = [
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "microsoft-edge",
    "microsoft-edge-stable",
    "brave-browser",
]


def _browser(platform: str | None = None) -> str | None:
    """A Chromium-based browser (Edge, Chrome, Chromium), to open the remote as its own app window."""
    platform = platform or sys.platform
    if platform == "win32":
        candidates = [
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
            / "Microsoft/Edge/Application/msedge.exe",
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        ]
        names = ["msedge", "chrome"]
    elif platform == "darwin":
        roots = (Path("/Applications"), Path.home() / "Applications")
        candidates = [root / app for root in roots for app in _MAC_BROWSERS]
        names = []
    else:
        candidates, names = [], _LINUX_BROWSERS
    for c in candidates:
        if c.is_file():
            return str(c)
    return next((found for name in names if (found := shutil.which(name))), None)


def _open_remote(url: str) -> None:
    exe = _browser()
    if exe:
        subprocess.Popen([exe, f"--app={url}", "--window-size=440,940"], close_fds=True)
    else:
        import webbrowser

        webbrowser.open(url)


def shortcut_target(executable: str | None = None, platform: str | None = None) -> tuple[str, str]:
    """What the shortcut runs: the Python of *this* environment with `-m tvpult app`.

    Works the same for a source checkout (`uv run`) and an installed tool (`uv tool install`), and
    doesn't depend on where the code lives. On Windows it is the windowless `pythonw` next to it; elsewhere
    the shortcut itself says "no terminal".
    """
    if (platform or sys.platform) != "win32":
        return executable or sys.executable, "-m tvpult app"
    exe = Path(executable or sys.executable)
    for name in ("pythonw.exe", "pythonw"):
        candidate = exe.with_name(name)
        if candidate.is_file():
            return str(candidate), "-m tvpult app"
    raise DeviceError(code="no_pythonw", exe=exe)


def _launch_path(value: str | Path) -> str:
    """The absolute path for the shortcut to launch with: a relative one is resolved against the *current*
    directory (the shortcut will start elsewhere), and a symlink or UNC path is kept as given — resolving
    it now would pin the shortcut to wherever the link happens to point today.
    """
    return os.path.abspath(os.fspath(value))


def _shortcut_profile(config: str | Path | None, data_dir: str | Path | None) -> tuple[str | None, str | None]:
    """The places the shortcut must open, spelled out for the launch; None where it shares the default profile.

    A profile is named by `--config`/`--data-dir` or by TVPULT_CONFIG/TVPULT_DATA_DIR. A flag already goes
    into the launch tokens as an absolute path; an environment value did not, and the process the shortcut
    starts reads it again - a relative one resolves against wherever that process happens to begin, so
    `profile-data` became `profile-data/profile-data`, and a start that did not inherit the variable opens
    the default profile in silence. So a place that came from the environment is written out as this process
    sees it. A place nobody named stays unnamed: that is the shared default, and a shortcut made for it should
    follow it when the user moves the profile elsewhere.
    """
    kept: list[str | None] = []
    for given, env, chosen in (
        (config, "TVPULT_CONFIG", paths.config_file()),
        (data_dir, "TVPULT_DATA_DIR", paths.data_dir()),
    ):
        if given:
            kept.append(_launch_path(given))
        elif os.environ.get(env):
            kept.append(_launch_path(chosen))
        else:
            kept.append(None)
    return kept[0], kept[1]


def shortcut_arguments(
    base: str = "-m tvpult app",
    config: str | Path | None = None,
    data_dir: str | Path | None = None,
    lan: bool = False,
    port: int | None = None,
) -> list[str]:
    """The shortcut's launch tokens: `-m tvpult app` plus the profile it opens, if one is to be named.

    `--config`/`--data-dir` are tvpult's global options, so they go before the `app` subcommand (as on the
    command line); `--lan` and `--port` belong to `app` and come after. Paths are stored absolute so the
    shortcut opens the same profile from wherever it is started - the caller works out which those are,
    the flags or the places TVPULT_CONFIG/TVPULT_DATA_DIR pointed at (#88). With no profile named the command
    is just `base`.
    """
    tokens = base.split()
    command = tokens.pop()  # "app"; the global options have to come before it
    if config:
        tokens += ["--config", _launch_path(config)]
    if data_dir:
        tokens += ["--data-dir", _launch_path(data_dir)]
    tokens.append(command)
    if port is not None:  # #89: a second profile needs a port of its own — the default one is the first's
        tokens += ["--port", str(port)]
    if lan:
        tokens.append("--lan")
    return tokens


def _make_shortcut(
    lan: bool = False,
    platform: str | None = None,
    config: str | Path | None = None,
    data_dir: str | Path | None = None,
    port: int | None = None,
) -> list[str]:
    """Create the shortcut ("TV Remote" / «Пульт ТВ», by the system language); returns where it went.

    Windows: on the desktop. Linux: in the applications menu, and on the desktop if there is one.
    macOS: an app in ~/Applications. It starts the remote in its own window and stops when that is closed.

    lan: the shortcut also opens the remote to phones on the home network (PIN sign-in).
    config/data_dir: the paths the command was given (if any); with none, a profile the environment
    named is the one the shortcut keeps, so it opens that profile rather than the default one (#88).
    port: the port the shortcut starts the remote on (#89); a second profile needs one of its own,
    because the first remote already holds the default port.
    """
    from . import shortcuts
    from .icon import write_icon

    platform = platform or sys.platform
    target, base = shortcut_target(platform=platform)
    keep_config, keep_data = _shortcut_profile(config, data_dir)
    tokens = shortcut_arguments(base, keep_config, keep_data, lan, port)
    # #88: one absolute data folder for the whole shortcut - the launch argument, the working folder and the
    # icon name the same place. A .lnk, a .desktop entry or a Finder bundle says nothing about where it
    # starts, and the macOS launcher's `cd ... || exit 1` gave up on a relative folder before Python was
    # reached.
    data = Path(keep_data or _launch_path(paths.data_dir()))
    try:
        if platform == "darwin":
            app = shortcuts.make_mac_app(
                target, tokens, shortcut_name(), _version(), data, Path.home() / "Applications"
            )
            return [str(app)]
        if platform != "win32":
            apps, desktop = shortcuts.linux_dirs()
            made = shortcuts.make_linux_shortcut(
                target, tokens, shortcut_name(), t("shortcut.description"), data, apps, desktop
            )
            return [str(p) for p in made]
    except OSError as e:
        raise DeviceError(code="shortcut", detail=str(e)) from e
    icon = data / "tvpult.ico"
    write_icon(icon)
    # the .lnk stores one argument string, parsed like a Windows command line: quote each path as such
    arguments = subprocess.list2cmdline(tokens)
    script = shortcut_script(target, arguments, data, icon)
    # -EncodedCommand (UTF-16LE base64): the Cyrillic name survives; a plain -Command argument
    # turned it into '?', which Windows refuses in file names.
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    out = run_tool(
        ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded], capture_output=True, timeout=30
    )
    path = out.stdout.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
    if out.returncode != 0 or not Path(path[0]).is_file():
        err = out.stderr.decode("utf-8", "replace").strip() or out.stdout.decode("utf-8", "replace").strip()
        raise DeviceError(code="shortcut", detail=err) if err else DeviceError(code="powershell_silent")
    return [path[0]]


def _ps_quote(value: object) -> str:
    """A PowerShell single-quoted string literal."""
    return "'" + str(value).replace("'", "''") + "'"


def shortcut_script(target: str, arguments: str, workdir: Path, icon: Path) -> str:
    """PowerShell that creates the desktop shortcut and prints its path (UTF-8)."""
    return "\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            "[Console]::OutputEncoding = [Text.Encoding]::UTF8",
            "$d = [Environment]::GetFolderPath('Desktop')",
            f"$p = Join-Path $d {_ps_quote(shortcut_name() + '.lnk')}",
            # WScript.Shell saves through the ANSI code page, which may lack Cyrillic: save under an
            # ASCII name, then rename with PowerShell, which handles Unicode names.
            "$tmp = Join-Path $d 'tvpult-remote.lnk'",
            "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($tmp)",
            f"$s.TargetPath = {_ps_quote(target)}",
            f"$s.Arguments = {_ps_quote(arguments)}",
            f"$s.WorkingDirectory = {_ps_quote(workdir)}",
            f"$s.IconLocation = {_ps_quote(f'{icon},0')}",
            f"$s.Description = {_ps_quote(t('shortcut.description'))}",
            "$s.Save()",
            "Move-Item -LiteralPath $tmp -Destination $p -Force",
            "Write-Output $p",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tvpult", description=t("cli.description"))
    p.add_argument("--config", default=None, help=t("cli.opt.config"))
    p.add_argument("--data-dir", default=None, help=t("cli.opt.data_dir"))
    p.add_argument("--addresses", default=None, help=argparse.SUPPRESS)  # address book path (tests)
    p.add_argument("--no-browser", action="store_true", help=argparse.SUPPRESS)  # app mode without a window (tests)
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=f"tvpult {_version()}")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help=t("cli.cmd.status"))
    s = sub.add_parser("find", help=t("cli.cmd.find"))
    s.add_argument("--all", action="store_true", help=t("cli.cmd.find_all"))
    s = sub.add_parser("pair", help=t("cli.cmd.pair"))
    s.add_argument("tv")
    s = sub.add_parser("on", help=t("cli.cmd.on"))
    s.add_argument("tv")
    s = sub.add_parser("off", help=t("cli.cmd.off"))
    s.add_argument("tv")
    s = sub.add_parser("key", help=t("cli.cmd.key"))
    s.add_argument("tv")
    s.add_argument("keys", nargs="+")
    s = sub.add_parser("apps", help=t("cli.cmd.apps"))
    s.add_argument("tv")
    s = sub.add_parser("text", help=t("cli.cmd.text"))
    s.add_argument("tv")
    s.add_argument("text")
    s.add_argument("--no-submit", action="store_true", help=t("cli.cmd.no_submit"))
    s = sub.add_parser("discover", help=t("cli.cmd.discover"))
    s.add_argument("tv")
    s.add_argument("--grep", help=t("cli.cmd.grep"))
    s = sub.add_parser("launch", help=t("cli.cmd.launch"))
    s.add_argument("tv")
    s.add_argument("app")
    s = sub.add_parser("vol", help=t("cli.cmd.vol"))
    s.add_argument("value")
    s.add_argument("--bar")
    sub.add_parser("keys", help=t("cli.cmd.keys"))
    sub.add_parser("catalog", help=t("cli.cmd.catalog"))
    for name in ("serve", "app"):
        s = sub.add_parser(name, help=t(f"cli.cmd.{name}"))
        s.add_argument("--port", type=int, default=DEFAULT_PORT)
        s.add_argument("--tailnet", action="store_true", help=t("cli.cmd.tailnet"))
        s.add_argument("--lan", action="store_true", help=t("cli.cmd.lan"))
    s = sub.add_parser("shortcut", help=t("cli.cmd.shortcut", name=shortcut_name()))
    s.add_argument("--lan", action="store_true", help=t("cli.cmd.shortcut_lan"))
    s.add_argument("--port", type=int, default=None, help=t("cli.cmd.shortcut_port"))
    sub.add_parser("init", help=t("cli.cmd.init"))
    sub.add_parser("paths", help=t("cli.cmd.paths"))

    a = p.parse_args(argv)
    paths.use_paths(a.config, a.data_dir)
    if a.cmd in ("serve", "app", "shortcut") and a.port is not None and not 1 <= a.port <= 65535:
        # ahead of the log, the "already running?" check, the browser and the bind: a bad port is one line and
        # code 2, never hidden behind a file error (`shortcut` too: an out-of-range port would be written into
        # the shortcut and break it later). A windowless start has no console, so it gets its own write (#94).
        return _tell_about_bad_port(a.port)
    _windowless_output()
    logging.basicConfig(
        level=logging.INFO if (a.verbose or a.cmd == "app") else logging.WARNING,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
        force=True,
    )
    # samsungtvws logs every pairing token it gets or saves ("New token …", samsungtvws/connection.py), and
    # a start from the shortcut writes INFO into tvpult.log — the very file a bug report attaches. A token is
    # a full remote for the TV, so the library is only heard from WARNING up; --verbose included, since the
    # point is that the token never reaches the journal. Real troubles (a dropped channel, a refused
    # connection) are warnings and still come through.
    logging.getLogger("samsungtvws").setLevel(logging.WARNING)
    if a.cmd == "app":  # started from the shortcut: no console to read, so always keep a log file
        paths.data_dir().mkdir(parents=True, exist_ok=True)
        _trim_log()
        fh = logging.FileHandler(log_file(), encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logging.getLogger().addHandler(fh)
        logging.info("tvpult app starting (port %s)", a.port)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    if a.cmd == "keys":
        print(t("cli.aliases"), ", ".join(sorted(KEY_ALIASES)))
        print(t("cli.keys"), ", ".join(sorted(ALLOWED_KEYS)))
        return 0
    if a.cmd == "catalog":
        _print_catalog()
        return 0
    if a.cmd == "shortcut":
        try:
            for path in _make_shortcut(lan=a.lan, config=a.config, data_dir=a.data_dir, port=a.port):
                print(t("cli.shortcut_made"), path)
            if sys.platform == "darwin":
                print(t("cli.shortcut_mac_hint"))
            elif sys.platform != "win32":
                print(t("cli.shortcut_linux_hint"))
            return 0
        except DeviceError as e:
            print(t("cli.error", error=localized(e)), file=sys.stderr)
            return 1
    if a.cmd == "paths":
        missing = "" if paths.config_file().exists() else t("cli.paths.missing")
        print(t("cli.paths.config"), paths.config_file(), missing)
        print(t("cli.paths.data"), paths.data_dir())
        return 0
    if a.cmd == "init":
        if init_config():
            print(t("cli.init.created", path=paths.config_file()))
        else:
            print(t("cli.init.exists", path=paths.config_file()))
        return 0
    if a.cmd == "app" and _our_server_running(a.port):
        held, ours = _running_profile(a.port), _our_profile()  # #89: whose remote is it — ours may be opened again
        # from a shortcut nobody reads the console, so both sides of the answer go into the log file as well
        if _names_a_profile(held):
            if not _same_profile(held, ours):
                # another profile's devices are not ours to show: name the places that hold the port instead
                logging.warning(
                    "port %s is held by another profile (settings %s, data %s), this start asked for %s, %s",
                    a.port,
                    held["config"],
                    held["data_dir"],
                    ours["config"],
                    ours["data_dir"],
                )
                print(
                    t("cli.app_running_other_profile", port=a.port, config=held["config"], data=held["data_dir"]),
                    file=sys.stderr,
                )
                return 1
            logging.info(
                "port %s is held by this same profile (settings %s, data %s)",
                a.port,
                ours["config"],
                ours["data_dir"],
            )
        elif _chosen_profile(a):  # a profile was asked for by name, and a silent port cannot confirm one (#89)
            logging.warning(
                "port %s is held by a remote that names no profile, this start asked for %s, %s",
                a.port,
                ours["config"],
                ours["data_dir"],
            )
            print(t("cli.app_running_unknown_profile", port=a.port, config=ours["config"]), file=sys.stderr)
            return 1
        else:
            # nothing was asked for and nothing is named: our own remote of an older version, most likely, so
            # its window opens as it always did — with the port's silence left in the log for whoever looks
            logging.warning("port %s answers without naming its profile; opening it as the default remote", a.port)
        if a.lan and not _running_with_lan(a.port):  # asked for phones, but the running one has no LAN listener
            print(t("cli.app_running_no_lan"), file=sys.stderr)
            logging.warning("already running without --lan; this start asked for it")
        _open_remote(f"http://127.0.0.1:{a.port}/")  # already running: just show it
        return 0

    _no_proxy_for_lan()
    try:
        cfg, broken = load_config(), None
    except ConfigError as e:
        print(t("cli.config_error", path=paths.config_file(), error=localized(e)), file=sys.stderr)
        if a.cmd != "app":
            return 1
        # From the shortcut nobody sees the console: start anyway, the page shows what is wrong.
        logging.error("%s: %s", paths.config_file(), e)
        cfg, broken = Config(), e
    if cfg.empty and broken is None and a.cmd not in NO_DEVICES_NEEDED:
        print(t("cli.not_configured", path=paths.config_file()), file=sys.stderr)
        return 1
    home = Home(cfg, keep_alive=a.cmd in ("serve", "app"), book_path=Path(a.addresses) if a.addresses else None)
    home.config_error = broken
    try:
        if a.cmd == "status":
            _print_status(home.status(rediscover="wait"))
        elif a.cmd == "find":
            print(t("cli.find.networks"), ", ".join(str(n) for n in home.subnets()) or "—")
            if a.all or cfg.empty:
                _print_sightings(home.scan_tvs())
                return 0
            found = home.relocate(force=True)
            for d in home.devices():
                where = found.get(d.cfg.id)
                if where:
                    how = t(f"cli.find.by.{where.how}") if where.how in ("mac", "uuid", "arp") else where.how
                    line = f"{d.host:<15} " + t("cli.find.found", how=how)
                else:
                    line = t("cli.find.missing")
                print(f"{d.cfg.id:<6} {d.cfg.name:<14} {line}")
        elif a.cmd == "pair":
            tv = _ready(home, home.tv(a.tv))
            print(t("cli.pair.look"))
            tv.pair()
            print(t("cli.pair.done"))
        elif a.cmd == "on":
            print(home.tv(a.tv).power_on())
        elif a.cmd == "off":
            print(_ready(home, home.tv(a.tv)).power_off())
        elif a.cmd == "key":
            print(t("cli.pressed"), " ".join(_ready(home, home.tv(a.tv)).send_keys(a.keys)))
        elif a.cmd == "apps":
            for app in _ready(home, home.tv(a.tv)).installed_apps(refresh=True):
                print(f"{app['alias']:<10} {app['id']:<16} {app['name']}")
        elif a.cmd == "text":
            _ready(home, home.tv(a.tv)).send_text(a.text, submit=not a.no_submit)
            print(t("cli.text_sent"))
        elif a.cmd == "discover":
            apps = _ready(home, home.tv(a.tv)).discover_apps()
            if apps is None:
                print(t("cli.discover.none"), file=sys.stderr)
                return 1
            pat = (a.grep or "").lower()
            for app in sorted(apps, key=lambda x: x["name"].lower()):
                if pat and pat not in app["name"].lower():
                    continue
                print(f"{app['id']:<36} {app['name']}")
        elif a.cmd == "launch":
            print(t("cli.opened"), _ready(home, home.tv(a.tv)).launch(a.app))
        elif a.cmd == "vol":
            v = a.value.strip().lower()
            level = None
            if v not in ("mute", "unmute"):
                try:
                    level = int(v)
                except ValueError:
                    raise DeviceError(code="bad_volume_arg", value=a.value) from None
            bar = _ready(home, home.bar(a.bar))
            if level is None:
                print(t("cli.vol.muted") if bar.set_muted(v == "mute") else t("cli.vol.unmuted"))
            elif v[0] in "+-":
                print(t("cli.vol.level", volume=bar.change_volume(level)))
            else:
                print(t("cli.vol.level", volume=bar.set_volume(level)))
        elif a.cmd in ("serve", "app"):
            from .server import Presence, serve

            binds, names = ["127.0.0.1"], set()
            if a.tailnet:
                ip, name = _tailscale_self()
                if not ip:
                    print(t("cli.no_tailscale"), file=sys.stderr)
                    return 2
                binds.append(ip)
                if name:
                    names.add(name)
                    print(t("cli.tailnet_also", url=f"http://{name}:{a.port}/"))
            lan, auth = None, None
            if a.lan:  # phones on the home network, with PIN sign-in
                from . import discovery
                from .auth import LanAuth

                lan = discovery.default_local_ip()
                if not lan or not discovery.is_private_lan(ipaddress.IPv4Address(lan)):
                    print(t("cli.no_lan_ip"), file=sys.stderr)
                    return 2
                auth = LanAuth(paths.data_dir() / "sessions.json")
            url = f"http://127.0.0.1:{a.port}/"
            if a.cmd == "app":
                print(t("cli.app_open"))
                serve(
                    home,
                    binds,
                    a.port,
                    names,
                    Presence(idle_exit=True),
                    on_ready=None if a.no_browser else (lambda: _open_remote(url)),
                    lan=lan,
                    auth=auth,
                )
            else:
                print(t("cli.serve_open"))
                serve(home, binds, a.port, names, lan=lan, auth=auth)
        return 0
    except UnknownKey as e:
        print(t("cli.unknown_key", key=e), file=sys.stderr)
        return 2
    except (DeviceError, ValueError) as e:
        print(t("cli.error", error=localized(e)), file=sys.stderr)
        if a.cmd == "app":  # from the shortcut nobody sees the console: at least the log has it
            logging.error("%s", e)
        return 1
    finally:
        home.close()


if __name__ == "__main__":
    raise SystemExit(main())
