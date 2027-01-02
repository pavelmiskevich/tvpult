"""TV brand drivers and registry (#12)."""

from .base import TvBrand, TvDriver
from .registry import all_brands, brand_ids, get, register
from .samsung import SAMSUNG, SamsungTv

register(SAMSUNG)

__all__ = [
    "SAMSUNG",
    "SamsungTv",
    "TvBrand",
    "TvDriver",
    "all_brands",
    "brand_ids",
    "get",
    "register",
]
