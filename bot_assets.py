"""Curated silent MP4 animations for customer-facing ByMeVPN sections."""
from pathlib import Path

_ASSETS = Path(__file__).resolve().parent / "assets" / "animations"


def _asset(name: str) -> str:
    return str(_ASSETS / f"{name}.mp4")


# Versioned names intentionally invalidate Telegram's persistent file_id cache.
MENU = _asset("default_v2")
ABOUT = _asset("about_v2")
REFERRALS = AD_PROGRAM = MY_INVITATIONS = _asset("partner_v2")
PLANS = RENEWAL = PAYMENT = PROMO_CODE = AUTO_RENEWAL = _asset("subscription_v2")

# All other screens intentionally use the universal animation.
SUPPORT = FREE_VPN = KEY = DEVICES = CONNECTION = LEGAL = MENU
ANDROID = IPHONE = WINDOWS = LINUX = MENU

_SECTION_ANIMATIONS = frozenset({MENU, ABOUT, REFERRALS, PLANS})


def display_animation(animation: str | None) -> str:
    """Return a dedicated bundled animation or the universal fallback."""
    return animation if animation in _SECTION_ANIMATIONS else MENU


# Backward-compatible name used by handlers that still pass photo=.
display_artwork = display_animation
