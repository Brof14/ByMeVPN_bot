"""Curated silent MP4 animations for customer-facing ByMeVPN sections."""
from pathlib import Path

_ASSETS = Path(__file__).resolve().parent / "assets" / "animations"


def _asset(name: str) -> str:
    return str(_ASSETS / f"{name}.mp4")


# The welcome clip is reserved for the first main-menu screen of new users.
WELCOME = _asset("welcome_v3")

# Holiday animation is the default for every non-payment customer screen.
NEW_YEAR = _asset("new_year_v3")
MENU = NEW_YEAR
ABOUT = SUPPORT = FREE_VPN = NEW_YEAR
REFERRALS = AD_PROGRAM = MY_INVITATIONS = NEW_YEAR
PLANS = NEW_YEAR
KEY = DEVICES = CONNECTION = LEGAL = NEW_YEAR
IPHONE = WINDOWS = LINUX = NEW_YEAR

# Payment-specific screens keep a dedicated animation throughout checkout.
PAYMENT = _asset("payment_v3")
RENEWAL = PROMO_CODE = AUTO_RENEWAL = PAYMENT

_SECTION_ANIMATIONS = frozenset({WELCOME, NEW_YEAR, PAYMENT})

# Explicit metadata helps Telegram preserve animation rendering and autoplay.
_ANIMATION_METADATA: dict[str, dict[str, int]] = {
    "welcome_v3.mp4": {"width": 640, "height": 360, "duration": 3},
    "new_year_v3.mp4": {"width": 640, "height": 360, "duration": 3},
    "payment_v3.mp4": {"width": 640, "height": 360, "duration": 3},
}


def animation_metadata(animation: str | None) -> dict[str, int]:
    """Return Telegram animation metadata for a known bundled clip."""
    if not animation:
        return {}
    return dict(_ANIMATION_METADATA.get(Path(animation).name, {}))


def display_animation(animation: str | None) -> str:
    """Return one of the three approved clips; otherwise use the New Year clip."""
    return animation if animation in _SECTION_ANIMATIONS else NEW_YEAR


# Backward-compatible name used by handlers that still pass photo=.
display_artwork = display_animation
