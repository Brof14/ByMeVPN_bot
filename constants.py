"""
Constants and General Settings for ByMeVPN Bot

This module contains all constant values, pricing configuration,
and utility functions for formatting and validation.
"""

from datetime import datetime

# ============================================================================
# Time Constants
# ============================================================================
TRIAL_DAYS = 7          # Paid introductory period
SECONDS_PER_DAY = 86400  # Seconds in a day
CAPTION_LIMIT = 1024    # Telegram caption character limit

# Approved referral reward: +5 days when a referred user first starts the bot.
REFERRAL_SIGNUP_BONUS_DAYS = 5

# ============================================================================
# Days-grant safety bound (single source of truth)
# ============================================================================
# Upper bound for ANY single days-grant: admin grants/edits, promos,
# giveaways, referral bonuses, autorenewal periods. Prevents the historical
# "date value out of range" crash from unbounded input (e.g. days=99999999).
MAX_GRANT_DAYS = 3650  # 10 years — generous, but finite


def normalize_days(days) -> int | None:
    """Return a safe day count (1..MAX_GRANT_DAYS) or None if invalid.

    Every path that turns user/admin/metadata input into a key expiry must
    pass through this before touching datetime arithmetic.
    """
    try:
        d = int(days)
    except (TypeError, ValueError):
        return None
    if d < 1 or d > MAX_GRANT_DAYS:
        return None
    return d

# ============================================================================
# URLs and Links
# ============================================================================
LOGO_URL = "https://i.ibb.co/rG9F5PCS/logo.jpg"
SUPPORT_URL_TEMPLATE = "https://t.me/ByMeVPNSupportBot?text={}"

# ============================================================================
# Device Limits & Configuration (Single Source of Truth)
# ============================================================================
DEFAULT_DEVICE_LIMIT = 2
VALID_DEVICE_LIMITS = (2, 5, 10)

# Canonical total prices by device tier and billing period (RUB).
# Existing invoices and saved recurring consents retain their original terms.
TARIFF_TOTAL_PRICES = {
    2: {1: 119, 3: 327, 6: 594, 12: 1068},
    5: {1: 149, 3: 417, 6: 774, 12: 1428},
    10: {1: 249, 3: 717, 6: 1314, 12: 2388},
}
# Monthly-equivalent display values, rounded to the nearest ruble.
MONTHLY_PRICE_MATRIX = {
    devices: {
        months: round(total / months)
        for months, total in prices.items()
    }
    for devices, prices in TARIFF_TOTAL_PRICES.items()
}
BASE_MONTHLY_PRICES = MONTHLY_PRICE_MATRIX[2]
# Used only to quote prorated in-term device upgrades.
DEVICE_PRICE_EXTRA = {2: 0, 5: 30, 10: 130}

# One-time data packages for the separate white-list inbound (RUB).
WHITELIST_PACKAGES = {10: 39, 20: 69, 50: 139, 100: 249}

# Free white-list traffic included with paid VPN access.
# Trial is limited to 2 devices. Paid subscription bonuses depend on both
# the purchased period and the selected device tier; grants accumulate.
WHITELIST_TRIAL_BONUS_GB = 1
WHITELIST_SUBSCRIPTION_BONUS_GB_BY_DEVICES = {
    2: {1: 5, 3: 20, 6: 45, 12: 100},
    5: {1: 7, 3: 25, 6: 55, 12: 125},
    10: {1: 10, 3: 35, 6: 75, 12: 160},
}
WHITELIST_BONUS_GB_BY_DAYS_AND_DEVICES = {
    7: {2: WHITELIST_TRIAL_BONUS_GB},
    30: {2: 5, 5: 7, 10: 10},
    90: {2: 20, 5: 25, 10: 35},
    180: {2: 45, 5: 55, 10: 75},
    360: {2: 100, 5: 125, 10: 160},
}
# Legacy extended periods remain mapped for already-created historical orders.
WHITELIST_BONUS_GB_BY_DAYS = {
    7: WHITELIST_TRIAL_BONUS_GB,
    30: 5, 90: 20, 120: 10,
    180: 45, 240: 20, 360: 100, 450: 50,
}
WHITELIST_ALLOWED_PACKAGE_GB = frozenset({
    1, 3, 5, 7, 10, 20, 25, 35, 45, 50, 55, 75, 100, 125, 160,
})

# Days included per subscription period
TARIFF_DAYS = {
    1: 30,    # 1 мес.
    3: 90,    # 3 месяца
    6: 180,   # 6 месяцев
    12: 360,  # 12 месяцев
}

# Compatibility map for legacy checkout data. New purchases have no bonus months.
TARIFF_BONUS_MONTHS = {1: 0, 3: 0, 6: 0, 12: 0}

# Canonical Telegram-channel advertising rewards for NEW applications.
# Existing applications retain their stored bonus_months values.
# (minimum subscribers, maximum subscribers inclusive or None, months)
AD_BONUS_TIERS: tuple[tuple[int, int | None, int], ...] = (
    (1, 49, 1),
    (50, 99, 2),
    (100, 149, 3),
    (150, 249, 4),
    (250, 349, 6),
    (350, None, 12),
)




def validate_device_limit(limit: int) -> int:
    """
    Validate and normalize device limit.

    Args:
        limit: Requested device limit

    Returns:
        Validated device limit (2, 5, or 10).
        Defaults to DEFAULT_DEVICE_LIMIT (2) for invalid values.
    """
    try:
        limit = int(limit)
    except (ValueError, TypeError):
        return DEFAULT_DEVICE_LIMIT
    return limit if limit in VALID_DEVICE_LIMITS else DEFAULT_DEVICE_LIMIT


def get_monthly_price(months: int, devices: int = DEFAULT_DEVICE_LIMIT) -> int:
    """
    Per-month display price for tariff selection.
    The matrix is the single source of truth for all device tiers.
    """
    dev = validate_device_limit(devices)
    m = months if months in BASE_MONTHLY_PRICES else 1
    return MONTHLY_PRICE_MATRIX[dev][m]


def get_monthly_display(months: int, devices: int = DEFAULT_DEVICE_LIMIT) -> int:
    """Alias for get_monthly_price for tariff buttons."""
    return get_monthly_price(months, devices)


def get_total_price(months: int, devices: int = DEFAULT_DEVICE_LIMIT) -> int:
    """
    Actual purchase price to be charged at payment.
    The monthly rate is charged for each selected month; no bonus months are added.
    Formula: get_monthly_price(months, devices) * selected months.
    """
    m = months if months in TARIFF_TOTAL_PRICES[2] else 1
    dev = validate_device_limit(devices)
    return TARIFF_TOTAL_PRICES[dev][m]


def get_tariff_days(months: int) -> int:
    """Get total days granted for given subscription period."""
    return TARIFF_DAYS.get(months, TARIFF_DAYS[1])


LEGACY_TARIFF_BONUS_MONTHS = {1: 0, 3: 1, 6: 2, 12: 3}
LEGACY_TARIFF_DAYS = {1: 30, 3: 120, 6: 240, 12: 450}
# Previous standard catalogue totals (same periods, older prices). These
# remain valid for invoices/consents created before the latest price update.
PREVIOUS_TARIFF_TOTAL_PRICES = {
    2: {1: 119, 3: 329, 6: 599, 12: 1079},
    5: {1: 149, 3: 419, 6: 769, 12: 1379},
    10: {1: 249, 3: 699, 6: 1299, 12: 2299},
}

def get_previous_price_for_months(months: int, devices: int = DEFAULT_DEVICE_LIMIT) -> tuple[int, int]:
    """Return the immediately previous standard quote for an existing invoice."""
    m = months if months in TARIFF_DAYS else 1
    dev = validate_device_limit(devices)
    return PREVIOUS_TARIFF_TOTAL_PRICES[dev][m], TARIFF_DAYS[m]


# Frozen monthly equivalents from the previous catalogue. Webhook validation
# still accepts these exact quotes for invoices created before the price update.
LEGACY_MONTHLY_PRICE_MATRIX = {
    2: {1: 119, 3: 110, 6: 100, 12: 90},
    5: {1: 149, 3: 140, 6: 128, 12: 115},
    10: {1: 249, 3: 233, 6: 216, 12: 192},
}


def get_legacy_price_for_months(months: int, devices: int = DEFAULT_DEVICE_LIMIT) -> tuple[int, int]:
    """Return the original quote for already-created orders and existing consent."""
    m = months if months in LEGACY_TARIFF_BONUS_MONTHS else 1
    dev = validate_device_limit(devices)
    return (
        LEGACY_MONTHLY_PRICE_MATRIX[dev][m] * (m + LEGACY_TARIFF_BONUS_MONTHS[m]),
        LEGACY_TARIFF_DAYS[m],
    )


def get_price_for_months(months: int, devices: int = DEFAULT_DEVICE_LIMIT) -> tuple[int, int]:
    """
    Get actual total price and total days for a given subscription period and device tier.

    Args:
        months: Number of months (1, 3, 6, or 12)
        devices: Number of devices (2, 5, or 10)

    Returns:
        Tuple of (actual_total_price_in_rub, total_days)
    """
    m = months if months in BASE_MONTHLY_PRICES else 1
    dev = validate_device_limit(devices)
    return get_total_price(m, dev), get_tariff_days(m)


DEVICE_CONFIG = {
    devices: {
        "name": f"{devices} устройств",
        "badge": {2: "Базовый", 5: "Оптимальный", 10: "Семейный"}[devices],
        "description": {
            2: "Смартфон + ноутбук",
            5: "Для нескольких устройств",
            10: "Для семьи и всех устройств",
        }[devices],
        "prices": {
            months: (get_total_price(months, devices), TARIFF_DAYS[months])
            for months in (1, 3, 6, 12)
        },
        "monthly_display": {
            months: get_monthly_price(months, devices)
            for months in (1, 3, 6, 12)
        },
    }
    for devices in VALID_DEVICE_LIMITS
}

# Backward compatibility defaults (mapped to 2 devices base tier)
PRICE_CONFIG = DEVICE_CONFIG[2]["prices"]
MONTHLY_PRICE_DISPLAY = DEVICE_CONFIG[2]["monthly_display"]

# ============================================================================
# Period Labels (for display in UI)
# ============================================================================
PERIOD_LABELS = {
    1:  "1 мес.",
    3:  "3 мес.",
    6:  "6 мес.",
    12: "1 год",
}

# White-list plans: traffic in GB -> price in RUB.
WHITE_LIST_PLANS = {
    10: 39,
    20: 69,
    50: 139,
    100: 249,
}


def get_period_label(months: int) -> str:
    """Get display label for a subscription period."""
    return PERIOD_LABELS.get(months, f"{months} мес.")


def format_timestamp(ts: int) -> str:
    """
    Format Unix timestamp to readable date string.

    Args:
        ts: Unix timestamp

    Returns:
        Date string in format "DD.MM.YYYY"
        Returns "—" on error
    """
    try:
        return datetime.fromtimestamp(ts).strftime("%d.%m.%Y")
    except Exception:
        return "—"


def format_expiry_msk(timestamp: int) -> str:
    """Unambiguous customer-facing expiry in Moscow time, with minutes."""
    from datetime import timedelta, timezone
    try:
        dt = datetime.fromtimestamp(int(timestamp), tz=timezone(timedelta(hours=3)))
        return dt.strftime("%d.%m.%Y %H:%M МСК")
    except (OverflowError, OSError, TypeError, ValueError):
        return "—"


def format_days_left(expiry: int) -> str:
    """
    Format remaining time until key expiry.

    Args:
        expiry: Unix timestamp of expiry date

    Returns:
        String like "X дн." or "X ч." or "истёк"
    """
    import time
    left = expiry - int(time.time())
    if left <= 0:
        return "истёк"
    # A key that expires tomorrow still has one full day of access, so round
    # up like the customer-facing key screen instead of truncating 11d23h to
    # 11 days. Under 24 hours, keep the more precise hour display.
    if left >= SECONDS_PER_DAY:
        d = (left + SECONDS_PER_DAY - 1) // SECONDS_PER_DAY
        return f"{d} дн."
    h = max(1, left // 3600)
    return f"{h} ч."
