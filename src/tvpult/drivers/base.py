"""Protocol and metadata describing a TV brand driver (#12)."""

from __future__ import annotations

import ipaddress
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from ..config import TvConfig
    from ..discovery import TvSighting


@runtime_checkable
class TvDriver(Protocol):
    """Common interface implemented by every TV brand driver.

    Samsung Tizen is the first implementation (`tvpult.drivers.samsung.SamsungTv`).
    Every driver must verify device identity against the network (for example, MAC vs ARP table)
    before sending commands or pairing credentials.
    """

    cfg: TvConfig
    host: str
    switched_off: bool

    @property
    def wrong_device(self) -> bool: ...

    @property
    def identity_reason(self) -> str | None: ...

    def set_host(self, host: str) -> None: ...

    def online(self) -> bool: ...

    def status(self, wait_for_scan: bool = True) -> dict[str, Any]: ...

    def pair(self, timeout: float = 45) -> None: ...

    def send_keys(self, keys: list[str]) -> list[str]: ...

    def send_text(self, text: str, submit: bool = False, progress: Any = None) -> int: ...

    def installed_apps(self, refresh: bool = False) -> list[dict[str, str]]: ...

    def discover_apps(self, timeout: float = 20) -> list[dict[str, str]] | None: ...

    def launch(self, app: str) -> str: ...

    def power_on(self) -> str: ...

    def power_off(self) -> str: ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class TvBrand:
    """Registration record for a supported TV brand."""

    id: str
    label: str
    driver_cls: type[TvDriver]
    discover: Callable[[list[ipaddress.IPv4Network]], list[TvSighting]]
    identify: Callable[[str], dict[str, Any] | None]
    port: int = 8001
