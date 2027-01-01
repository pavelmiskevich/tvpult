"""Desktop shortcuts on Windows (.lnk via IShellLinkW), Linux (.desktop) and macOS (an app bundle).

Windows: a `.lnk` on the desktop written directly through the Unicode COM interfaces `IShellLinkW` and
`IPersistFile` (avoiding `WScript.Shell`, which goes through `IShellLinkA` and replaces non-ANSI characters
with `?`). Linux (and other freedesktop systems): a `.desktop` file in the applications menu, and a copy on
the desktop when there is one. macOS: a small app bundle in ~/Applications whose executable is a shell script.
All three run the Python of the environment tvpult runs in with `-m tvpult app`, without a console or terminal.
"""

from __future__ import annotations

import os
import re
import shlex
import stat
import subprocess
import uuid
from functools import cache
from pathlib import Path
from xml.sax.saxutils import escape

from .icon import icns_bytes, png_bytes, write_icon

BUNDLE_ID = "io.github.pavelmiskevich.tvpult"
DESKTOP_FILE = "tvpult.desktop"

# Desktop Entry spec, "The Exec key": an argument with any of these must be quoted.
_EXEC_RESERVED = re.compile(r"""[\s"'\\><~|&;$*?#()`]""")


def _exec_arg(arg: str) -> str:
    if arg and not _EXEC_RESERVED.search(arg):
        return arg
    return '"' + re.sub(r'(["`$\\])', r"\\\1", arg) + '"'


def _desktop_value(value: str) -> str:
    """A Desktop Entry string value: backslash and control characters escaped."""
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace("\t", "\\t").replace("\r", "\\r")


def desktop_entry(python: str, args: list[str], name: str, comment: str, icon: Path, workdir: Path) -> str:
    """The text of the .desktop file."""
    command = " ".join(_exec_arg(a) for a in [python, *args]).replace("%", "%%")
    return "\n".join(
        [
            "[Desktop Entry]",
            "Type=Application",
            "Version=1.0",
            f"Name={_desktop_value(name)}",
            f"Comment={_desktop_value(comment)}",
            f"Exec={_desktop_value(command)}",
            f"Path={_desktop_value(str(workdir))}",
            f"Icon={_desktop_value(str(icon))}",
            "Terminal=false",
            "Categories=AudioVideo;Utility;",
            "",
        ]
    )


def _is_dir(path: Path) -> bool:
    """A folder, by the path's own metadata (#122) — not `is_dir()`, whose answers differ between Python versions."""
    try:
        return stat.S_ISDIR(path.stat().st_mode)
    except OSError:
        return False


def linux_dirs(env: dict[str, str] | None = None, home: Path | None = None) -> tuple[Path, Path | None]:
    """(applications menu folder, desktop folder or None), the XDG way."""
    env = os.environ if env is None else env
    home = home or Path.home()
    data = Path(env.get("XDG_DATA_HOME") or home / ".local/share")
    desktop: Path | None = home / "Desktop"
    user_dirs = Path(env.get("XDG_CONFIG_HOME") or home / ".config") / "user-dirs.dirs"
    try:
        for line in user_dirs.read_text(encoding="utf-8").splitlines():
            m = re.fullmatch(r'\s*XDG_DESKTOP_DIR="(.*)"\s*', line)
            if m:
                desktop = Path(m.group(1).replace("$HOME", str(home)))
    except (OSError, UnicodeDecodeError):
        pass
    if desktop is None or desktop == home or not _is_dir(desktop):
        desktop = None
    return data / "applications", desktop


def make_linux_shortcut(
    python: str, args: list[str], name: str, comment: str, data_dir: Path, apps_dir: Path, desktop_dir: Path | None
) -> list[Path]:
    """Write the icon and the .desktop file(s); returns where they went."""
    icon = data_dir / "tvpult.png"
    icon.parent.mkdir(parents=True, exist_ok=True)
    icon.write_bytes(png_bytes(128))
    text = desktop_entry(python, args, name, comment, icon, data_dir)
    made = []
    for folder in [apps_dir, desktop_dir]:
        if folder is None:
            continue
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / DESKTOP_FILE
        path.write_text(text, encoding="utf-8", newline="\n")
        path.chmod(0o755)  # a launcher on the desktop has to be executable to start
        made.append(path)
    return made


def info_plist(name: str, version: str) -> str:
    def s(value: str) -> str:
        return f"<string>{escape(value)}</string>"

    return "\n".join(
        [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">',
            '<plist version="1.0">',
            "<dict>",
            f"  <key>CFBundleName</key>{s(name)}",
            f"  <key>CFBundleDisplayName</key>{s(name)}",
            f"  <key>CFBundleIdentifier</key>{s(BUNDLE_ID)}",
            f"  <key>CFBundleVersion</key>{s(version)}",
            f"  <key>CFBundleShortVersionString</key>{s(version)}",
            f"  <key>CFBundlePackageType</key>{s('APPL')}",
            f"  <key>CFBundleExecutable</key>{s('tvpult')}",
            f"  <key>CFBundleIconFile</key>{s('tvpult')}",
            # A server with no window of its own: the remote opens in the browser. No Dock icon for it.
            "  <key>LSUIElement</key><true/>",
            "</dict>",
            "</plist>",
            "",
        ]
    )


def launcher_script(python: str, args: list[str], workdir: Path) -> str:
    """The bundle's executable."""
    command = " ".join(shlex.quote(a) for a in [python, *args])
    return f"#!/bin/sh\ncd {shlex.quote(str(workdir))} || exit 1\nexec {command}\n"


def make_mac_app(python: str, args: list[str], name: str, version: str, data_dir: Path, apps_dir: Path) -> Path:
    """Write `<name>.app` into apps_dir (~/Applications); returns the bundle's path."""
    app = apps_dir / f"{name}.app"
    contents = app / "Contents"
    (contents / "MacOS").mkdir(parents=True, exist_ok=True)
    (contents / "Resources").mkdir(parents=True, exist_ok=True)
    (contents / "Info.plist").write_text(info_plist(name, version), encoding="utf-8", newline="\n")
    (contents / "Resources/tvpult.icns").write_bytes(icns_bytes())
    exe = contents / "MacOS/tvpult"
    exe.write_text(launcher_script(python, args, data_dir), encoding="utf-8", newline="\n")
    exe.chmod(0o755)
    data_dir.mkdir(parents=True, exist_ok=True)
    return app


@cache
def _win_com() -> dict:
    """Lazy Windows COM bindings and GUIDs (kept inside a function so POSIX imports never fail)."""
    import ctypes
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

        @classmethod
        def from_str(cls, text: str) -> GUID:
            u = uuid.UUID(text)
            return cls(u.time_low, u.time_mid, u.time_hi_version, (ctypes.c_ubyte * 8)(*u.bytes[8:]))

    ole32 = ctypes.WinDLL("ole32")
    shell32 = ctypes.WinDLL("shell32")
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None
    shell32.SHGetKnownFolderPath.argtypes = [
        ctypes.POINTER(GUID),
        wintypes.DWORD,
        wintypes.HANDLE,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    shell32.SHGetKnownFolderPath.restype = ctypes.c_long
    return {
        "GUID": GUID,
        "ole32": ole32,
        "shell32": shell32,
        "FOLDERID_Desktop": GUID.from_str("{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}"),
        "CLSID_ShellLink": GUID.from_str("{00021401-0000-0000-C000-000000000046}"),
        "IID_IShellLinkW": GUID.from_str("{000214F9-0000-0000-C000-000000000046}"),
        "IID_IPersistFile": GUID.from_str("{0000010b-0000-0000-C000-000000000046}"),
    }


def _check_hr(hr: int, step: str) -> None:
    if hr >= 0:
        return
    import ctypes

    msg = ctypes.FormatError(hr).strip() or f"0x{hr & 0xFFFFFFFF:08x}"
    raise OSError(f"{step}: {msg}")


def _com_vtable(obj) -> object:
    import ctypes

    return ctypes.cast(ctypes.c_void_p.from_address(obj.value), ctypes.POINTER(ctypes.c_void_p))


def windows_desktop_dir() -> Path:
    """The user's Desktop folder via SHGetKnownFolderPath(FOLDERID_Desktop)."""
    import ctypes

    com = _win_com()
    ptr = ctypes.c_void_p()
    try:
        hr = com["shell32"].SHGetKnownFolderPath(ctypes.byref(com["FOLDERID_Desktop"]), 0, None, ctypes.byref(ptr))
        _check_hr(hr, "SHGetKnownFolderPath")
        return Path(ctypes.wstring_at(ptr))
    finally:
        if ptr.value:
            com["ole32"].CoTaskMemFree(ptr)


def write_windows_lnk(path: Path, target: str, arguments: str, workdir: Path, icon: Path, description: str) -> Path:
    """Write a Windows .lnk shortcut using IShellLinkW + IPersistFile so Unicode survives in every field."""
    import ctypes
    from ctypes import wintypes

    com = _win_com()
    ole32 = com["ole32"]
    hr = ole32.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
    need_uninit = hr in (0, 1)
    if hr < 0 and (hr & 0xFFFFFFFF) != 0x80010106:  # RPC_E_CHANGED_MODE: COM already initialized on this thread
        _check_hr(hr, "CoInitializeEx")
    sl = ctypes.c_void_p()
    pf = ctypes.c_void_p()
    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(com["CLSID_ShellLink"]), None, 1, ctypes.byref(com["IID_IShellLinkW"]), ctypes.byref(sl)
        )
        _check_hr(hr, "CoCreateInstance(IShellLinkW)")
        vt = _com_vtable(sl)
        _check_hr(
            ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPCWSTR)(vt[20])(sl, str(target)), "SetPath"
        )
        _check_hr(
            ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPCWSTR)(vt[11])(sl, arguments), "SetArguments"
        )
        _check_hr(
            ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPCWSTR)(vt[9])(sl, str(workdir)),
            "SetWorkingDirectory",
        )
        _check_hr(
            ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_int)(vt[17])(
                sl, str(icon), 0
            ),
            "SetIconLocation",
        )
        _check_hr(
            ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPCWSTR)(vt[7])(sl, description),
            "SetDescription",
        )
        qi = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(com["GUID"]), ctypes.POINTER(ctypes.c_void_p)
        )(vt[0])
        _check_hr(qi(sl, ctypes.byref(com["IID_IPersistFile"]), ctypes.byref(pf)), "QueryInterface(IPersistFile)")
        pvt = _com_vtable(pf)
        path.parent.mkdir(parents=True, exist_ok=True)
        save = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.LPCWSTR, wintypes.BOOL)(pvt[6])
        _check_hr(save(pf, str(path), True), "IPersistFile.Save")
        return path
    finally:
        release_type = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
        for obj in (pf, sl):
            if obj.value:
                release_type(_com_vtable(obj)[2])(obj)
        if need_uninit:
            ole32.CoUninitialize()


def make_windows_shortcut(
    target: str, args: list[str], name: str, comment: str, data_dir: Path, desktop_dir: Path
) -> Path:
    """Write the icon and `<name>.lnk` into desktop_dir; returns the shortcut path."""
    icon = data_dir / "tvpult.ico"
    write_icon(icon)
    arguments = subprocess.list2cmdline(args)
    return write_windows_lnk(desktop_dir / f"{name}.lnk", target, arguments, data_dir, icon, comment)
