"""Curated silent MP4 animations for customer-facing ByMeVPN sections."""
from pathlib import Path

_ASSETS = Path(__file__).resolve().parent / "assets" / "animations"


def _asset(name: str) -> str:
    return str(_ASSETS / f"{name}.mp4")


# Versioned names intentionally invalidate Telegram's persistent file_id cache.
MENU = _asset("default_v3")
ABOUT = _asset("about_v3")
REFERRALS = AD_PROGRAM = MY_INVITATIONS = _asset("partner_v3")
PLANS = RENEWAL = PAYMENT = PROMO_CODE = AUTO_RENEWAL = _asset("subscription_v3")

# All other screens intentionally use the universal animation.
SUPPORT = FREE_VPN = KEY = DEVICES = CONNECTION = LEGAL = MENU
ANDROID = IPHONE = WINDOWS = LINUX = MENU

_SECTION_ANIMATIONS = frozenset({MENU, ABOUT, REFERRALS, PLANS})

# Explicit dimensions/duration keep Telegram clients from downgrading the
# bundled silent clips to a generic video preview during send/edit requests.
_ANIMATION_METADATA: dict[str, dict[str, int]] = {
    "default_v3.mp4": {"width": 640, "height": 360, "duration": 3},
    "about_v3.mp4": {"width": 640, "height": 360, "duration": 3},
    "partner_v3.mp4": {"width": 640, "height": 360, "duration": 3},
    "subscription_v3.mp4": {"width": 640, "height": 360, "duration": 3},
}


def animation_metadata(animation: str | None) -> dict[str, int]:
    """Return Telegram animation metadata for a known bundled clip."""
    if not animation:
        return {}
    return dict(_ANIMATION_METADATA.get(Path(animation).name, {}))


def display_animation(animation: str | None) -> str:
    """Return a dedicated bundled animation or the universal fallback."""
    return animation if animation in _SECTION_ANIMATIONS else MENU


# Backward-compatible name used by handlers that still pass photo=.
display_artwork = display_animation
