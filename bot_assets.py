"""Curated ByMeVPN banners for top-level customer sections.

Related operational subflows reuse their parent section's thematic banner.
Do not add another image solely to give every intermediate screen a unique file.
"""
from pathlib import Path

_ASSETS = Path(__file__).resolve().parent / "assets" / "sections"


def _asset(name: str) -> str:
    return str(_ASSETS / f"{name}.webp")


MENU = _asset("menu")
# One consistent image across the bot. MENU is the original main-screen artwork.
SUPPORT = ABOUT = FREE_VPN = REFERRALS = AD_PROGRAM = MENU
PLANS = KEY = DEVICES = CONNECTION = RENEWAL = PAYMENT = MENU

# Related screens reuse the closest parent section instead of duplicating
# the same banner with only a different baked-in heading.
MY_INVITATIONS = REFERRALS
ANDROID = CONNECTION
IPHONE = CONNECTION
WINDOWS = CONNECTION
LINUX = CONNECTION
PROMO_CODE = PLANS
LEGAL = ABOUT
AUTO_RENEWAL = PAYMENT

_SECTION_ARTWORK = frozenset({MENU})


def display_artwork(photo: str | None) -> str | None:
    """Use the original ByMeVPN artwork consistently on every illustrated screen."""
    return MENU if photo in _SECTION_ARTWORK else None
