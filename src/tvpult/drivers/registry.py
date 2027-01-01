"""Registry of TV brand drivers (#12)."""

from __future__ import annotations

from .base import TvBrand

_BRANDS: dict[str, TvBrand] = {}


def register(brand: TvBrand) -> TvBrand:
    """Register (or replace) a TV brand driver by its id."""
    _BRANDS[brand.id] = brand
    return brand


def get(brand_id: str) -> TvBrand:
    """Return the registered driver record for `brand_id`, or raise KeyError."""
    return _BRANDS[brand_id]


def all_brands() -> dict[str, TvBrand]:
    """Return a shallow copy of all registered TV brands."""
    return dict(_BRANDS)


def brand_ids() -> tuple[str, ...]:
    """Return the tuple of registered TV brand ids."""
    return tuple(_BRANDS)
