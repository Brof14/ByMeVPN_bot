"""One shared ByMeVPN brand image for all bot sections and screens."""
from pathlib import Path

_ASSETS = Path(__file__).resolve().parent / "assets" / "sections"


def _asset(name: str) -> str:
    return str(_ASSETS / f"{name}.webp")


MENU = _asset("menu")
SUPPORT = ABOUT = FREE_VPN = REFERRALS = AD_PROGRAM = MENU
PLANS = KEY = DEVICES = CONNECTION = RENEWAL = PAYMENT = MENU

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
    """Return the single approved brand image for customer-facing bot screens."""
    if not photo:
        return None
    return MENU if str(Path(photo)) in _SECTION_ARTWORK else None
