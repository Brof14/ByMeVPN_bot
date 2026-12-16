"""
Constants and General Settings for ByMeVPN Bot

This module contains all constant values, pricing configuration,
and utility functions for formatting and validation.
"""

from datetime import datetime

# ============================================================================
# Time Constants
# ============================================================================
TRIAL_DAYS = 7          # Paid trial period in days
SECONDS_PER_DAY = 86400  # Seconds in a day
CAPTION_LIMIT = 1024    # Telegram caption character limit

# Approved referral reward: +15 days when a referred user first starts the bot.
REFERRAL_SIGNUP_BONUS_DAYS = 15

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

# Base monthly prices for 2 devices
BASE_MONTHLY_PRICES = {
    1: 119,
    3: 109,
    6: 99,
    12: 89,
}

# Fixed device price extra per month relative to 2 devices (no multipliers, no percentages)
DEVICE_PRICE_EXTRA = {
    2: 0,
    5: 30,
    10: 130,
}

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
    Formula: BASE_MONTHLY_PRICES[months] + DEVICE_PRICE_EXTRA[devices]
    """
    dev = validate_device_limit(devices)
    m = months if months in BASE_MONTHLY_PRICES else 1
    return BASE_MONTHLY_PRICES[m] + DEVICE_PRICE_EXTRA[dev]


def get_monthly_display(months: int, devices: int = DEFAULT_DEVICE_LIMIT) -> int:
    """Alias for get_monthly_price for tariff buttons."""
    return get_monthly_price(months, devices)


def get_total_price(months: int, devices: int = DEFAULT_DEVICE_LIMIT) -> int:
    """
    Actual purchase price to be charged at payment.
    The monthly rate is charged for each selected month; no bonus months are added.
    Formula: get_monthly_price(months, devices) * selected months.
    """
    m = months if months in BASE_MONTHLY_PRICES else 1
    return get_monthly_price(m, devices) * m


def get_tariff_days(months: int) -> int:
    """Get total days granted for given subscription period."""
    return TARIFF_DAYS.get(months, TARIFF_DAYS[1])


LEGACY_TARIFF_BONUS_MONTHS = {1: 0, 3: 1, 6: 2, 12: 3}
LEGACY_TARIFF_DAYS = {1: 30, 3: 120, 6: 240, 12: 450}


def get_legacy_price_for_months(months: int, devices: int = DEFAULT_DEVICE_LIMIT) -> tuple[int, int]:
    """Return the original quote for already-created orders and existing consent."""
    m = months if months in BASE_MONTHLY_PRICES else 1
    return get_monthly_price(m, devices) * (m + LEGACY_TARIFF_BONUS_MONTHS[m]), LEGACY_TARIFF_DAYS[m]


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
    2: {
        "name": "2 устройства",
        "badge": "Базовый",
        "description": "Смартфон + Ноутбук",
        "prices": {
            1: (get_total_price(1, 2), TARIFF_DAYS[1]),    # (89, 30)
            3: (get_total_price(3, 2), TARIFF_DAYS[3]),    # (316, 120)
            6: (get_total_price(6, 2), TARIFF_DAYS[6]),    # (552, 240)
            12: (get_total_price(12, 2), TARIFF_DAYS[12]), # (885, 450)
        },
        "monthly_display": {
            1: get_monthly_price(1, 2),   # 89
            3: get_monthly_price(3, 2),   # 79
            6: get_monthly_price(6, 2),   # 69
            12: get_monthly_price(12, 2), # 59
        },
    },
    5: {
        "name": "5 устройств",
        "badge": "Оптимальный",
        "description": "Для всей семьи или нескольких гаджетов",
        "prices": {
            1: (get_total_price(1, 5), TARIFF_DAYS[1]),    # (109, 30)
            3: (get_total_price(3, 5), TARIFF_DAYS[3]),    # (396, 120)
            6: (get_total_price(6, 5), TARIFF_DAYS[6]),    # (712, 240)
            12: (get_total_price(12, 5), TARIFF_DAYS[12]), # (1185, 450)
        },
        "monthly_display": {
            1: get_monthly_price(1, 5),   # 109
            3: get_monthly_price(3, 5),   # 99
            6: get_monthly_price(6, 5),   # 89
            12: get_monthly_price(12, 5), # 79
        },
    },
    10: {
        "name": "10 устройств",
        "badge": "Семейный",
        "description": "Максимальный доступ для всех устройств и друзей",
        "prices": {
            1: (get_total_price(1, 10), TARIFF_DAYS[1]),    # (129, 30)
            3: (get_total_price(3, 10), TARIFF_DAYS[3]),    # (476, 120)
            6: (get_total_price(6, 10), TARIFF_DAYS[6]),    # (872, 240)
            12: (get_total_price(12, 10), TARIFF_DAYS[12]), # (1485, 450)
        },
        "monthly_display": {
            1: get_monthly_price(1, 10),   # 129
            3: get_monthly_price(3, 10),   # 119
            6: get_monthly_price(6, 10),   # 109
            12: get_monthly_price(12, 10), # 99
        },
    },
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
