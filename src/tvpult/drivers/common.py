"""Shared device constants, errors, and helper primitives used by core and drivers (#12)."""

from __future__ import annotations

import contextlib
import os
import socket
import time
from pathlib import Path

from ..errors import TvpultError

REMOTE_NAME = "tvpult"
APP_CACHE_SECONDS = 600
IDENTITY_CACHE_SECONDS = 60
APP_SCAN_SECONDS = 15  # with nothing (or something unknown) on screen, look at every app this often
APP_CHECK_TIMEOUT = 1.5


def port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def owner_only(path: Path) -> None:
    """Make a pairing token readable by its owner alone (#67).

    samsungtvws writes the file with a plain `open(…, "w")`, so a token arrives in whatever mode the umask
    gives — 0644 on a typical Linux — and every other local user of that computer then holds a full remote
    for the TV. The path is ours, so the mode is ours to set: before the library is handed it (an older
    tvpult left it readable), and after a connection, for a token written just now. A file that is not there,
    or not ours to chmod, is left alone.
    """
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


def write_owner_only(path: Path, data: bytes) -> None:
    """Write a token of our own making, created 0600 so it is never readable by anyone else — a file we
    write ourselves needn't be open to others even for a moment, unlike one the library creates (#67)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    owner_only(path)  # the mode was kept from an older file we did not create


class DeviceError(TvpultError):
    """Something went wrong with a device; DeviceError(code="offline", name=…) — see errors.py."""


class Identity:
    """Remembers that the device at a host was checked and is the right one."""

    def __init__(self) -> None:
        self.host: str | None = None
        self.at = 0.0
        self.wrong_host: str | None = None
        self.reason: str | None = None  # why a check could not confirm the device (an err.* code)

    def fresh(self, host: str) -> bool:
        return self.host == host and time.time() - self.at < IDENTITY_CACHE_SECONDS

    def ok(self, host: str) -> None:
        self.host, self.at, self.wrong_host, self.reason = host, time.time(), None, None

    def wrong(self, host: str) -> None:
        self.host, self.at, self.wrong_host, self.reason = None, 0.0, host, None

    def unverified(self, reason: str) -> None:
        """Couldn't check anything (the config has no identifier, the device didn't answer).

        Not our device and not accused of being another one: simply not confirmed, so no commands.
        """
        self.host, self.at, self.wrong_host, self.reason = None, 0.0, None, reason

    def reset(self) -> None:
        self.host, self.at, self.wrong_host, self.reason = None, 0.0, None, None


class TextProgress:
    """How far one text-typing request has come (#92) — kept by the one who asked for the typing.

    One object belongs to one request and is handed to both its tries, so a retry repeats only the
    confirming key. Nothing is remembered on the TV: a second page typing something else gets its own
    progress and cannot make the first request type its string all over again.
    """

    def __init__(self) -> None:
        self.text: str | None = None  # in the TV's field already, waiting for the confirm
