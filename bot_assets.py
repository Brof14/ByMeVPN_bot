"""Curated ByMeVPN banners for top-level customer sections.

Related operational subflows reuse their parent section's thematic banner.
Do not add another image solely to give every intermediate screen a unique file.
"""
from pathlib import Path

_ASSETS = Path(__file__).resolve().parent / "assets" / "sections"


def _asset(name: str) -> str:
    return str(_ASSETS / f"{name}.png")


MENU = _asset("menu")
SUPPORT = _asset("support")
ABOUT = _asset("about")
FREE_VPN = _asset("free_vpn")
REFERRALS = _asset("referrals")
AD_PROGRAM = _asset("ad_program")
PLANS = _asset("plans")
KEY = _asset("key")
DEVICES = _asset("devices")
CONNECTION = _asset("connection")
RENEWAL = _asset("renewal")
PAYMENT = _asset("payment")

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

_SECTION_ARTWORK = frozenset({
    MENU, SUPPORT, ABOUT, FREE_VPN, REFERRALS, AD_PROGRAM, PLANS, KEY,
    DEVICES, CONNECTION, RENEWAL, PAYMENT,
})


def display_artwork(photo: str | None) -> str | None:
    """Return only a curated bundled ByMeVPN banner; reject arbitrary paths."""
    return photo if photo in _SECTION_ARTWORK else None
