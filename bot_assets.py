"""Curated silent MP4 animations for customer-facing ByMeVPN sections."""
from pathlib import Path

_ASSETS = Path(__file__).resolve().parent / "assets" / "animations"


def _asset(name: str) -> str:
    return str(_ASSETS / f"{name}.mp4")


# Universal fallback: every customer screen without a dedicated clip.
MENU = _asset("default")

# Dedicated section animations supplied for these areas.
ABOUT = LEGAL = _asset("about")
REFERRALS = AD_PROGRAM = MY_INVITATIONS = _asset("partner")
PLANS = RENEWAL = PAYMENT = PROMO_CODE = AUTO_RENEWAL = _asset("subscription")

# All other screens intentionally use the first, universal animation.
SUPPORT = FREE_VPN = KEY = DEVICES = CONNECTION = MENU
ANDROID = IPHONE = WINDOWS = LINUX = MENU

_SECTION_ANIMATIONS = frozenset({MENU, ABOUT, REFERRALS, PLANS})


def display_animation(animation: str | None) -> str:
    """Return a dedicated bundled animation or the universal fallback."""
    return animation if animation in _SECTION_ANIMATIONS else MENU


# Backward-compatible name used by handlers that still pass photo=.
display_artwork = display_animation
