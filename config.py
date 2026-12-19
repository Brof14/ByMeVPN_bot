"""
Configuration Module for ByMeVPN Bot

This module loads all configuration from environment variables using python-dotenv.
All sensitive credentials should be stored in the .env file (not committed to git).

Environment Variables (.env file):
    BOT_TOKEN: Telegram bot token from BotFather
    Support contact is fixed to @ByMeVPNSupportBot.
    MENU_PHOTO: URL or file ID for menu photo
    DB_FILE: Database file path (default: data/vpnbot.db)
    ADMIN_IDS: Comma-separated list of admin Telegram user IDs
    XUI_URL: 3x-ui panel PUBLIC URL (shown to users in subscription links)
    XUI_API_URL: 3x-ui panel URL the BOT uses for API calls (use 127.0.0.1 if same server)
    XUI_USERNAME: 3x-ui admin username
    XUI_PASSWORD: 3x-ui admin password
    XUI_INBOUND_IDS: Comma-separated inbound IDs (e.g., "2,3")
    XUI_SUB_PATH: path for subscriptions (default: sub)
    YOOKASSA_SHOP_ID: YooKassa payment shop ID
    YOOKASSA_SECRET_KEY: YooKassa payment secret key
    YOOKASSA_SOURCE_IP: Optional local source IP for outbound YooKassa API requests
    SMTP_HOST: SMTP server host for email auth
    SMTP_PORT: SMTP server port (default: 465)
    SMTP_USER: SMTP username
    SMTP_PASSWORD: SMTP password
    WEBHOOK_HOST: Webhook server host (default: 0.0.0.0)
    WEBHOOK_PORT: Webhook server port (default: 8080)
    APP_PUBLIC_URL: Public base URL for the /app/login handover page
    YOOKASSA_WEBHOOK_ALLOWED_IPS: Comma-separated YooKassa webhook IP ranges
"""

import os
import logging as _logging
from urllib.parse import urlparse

from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

# ============================================================================
# Telegram Bot Configuration
# ============================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
from bot_instance import normalize_bot_instance_mode
BOT_INSTANCE_MODE = normalize_bot_instance_mode(os.getenv("BOT_INSTANCE_MODE"))
REDIS_URL = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
SUPPORT_USERNAME = "@ByMeVPNSupportBot"
# The bot must be an administrator of this channel for getChatMember checks.
CHANNEL_BONUS_CHAT_ID = os.getenv("CHANNEL_BONUS_CHAT_ID", "@ByMeVPN").strip() or "@ByMeVPN"
CHANNEL_BONUS_URL = os.getenv("CHANNEL_BONUS_URL", "https://t.me/ByMeVPN").strip() or "https://t.me/ByMeVPN"
MENU_PHOTO = os.getenv("MENU_PHOTO", "")
# DB_FILE is NOT defined independently here anymore — database.py is the single
# source of truth (it reads the same .env var). Re-exporting it avoids the old
# bug where config.DB_FILE and database.DB_FILE pointed at two different files.
from database import DB_FILE  # noqa: E402

# Admin configuration - supports multiple admins via comma-separated list
ADMIN_IDS = [
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", os.getenv("ADMIN_ID", "0")).split(",")
    if x.strip()
]
ADMIN_ID = ADMIN_IDS[0] if ADMIN_IDS else 0  # Legacy single admin support

# ============================================================================
# 3x-ui Panel Configuration (VPN Management via py3xui HTTP API)
# ============================================================================
XUI_URL = os.getenv("XUI_URL", "")

# XUI_API_URL — the URL the bot uses for panel API calls.
# If not set, falls back to XUI_URL (public URL).
# For same-server deployments, set to: http://127.0.0.1:<PORT>/<SECRET_PATH>
XUI_API_URL = os.getenv("XUI_API_URL", "")

# Validate: XUI_API_URL must look like a URL.
if XUI_API_URL and not XUI_API_URL.startswith(("http://", "https://")):
    _logging.getLogger(__name__).warning(
        "XUI_API_URL value %r is not a valid URL — ignoring. "
        "Check your .env: XUI_API_URL must start with http:// or https://. "
        "Falling back to XUI_URL for API calls.",
        XUI_API_URL,
    )
    XUI_API_URL = ""
if not XUI_API_URL:
    XUI_API_URL = XUI_URL

XUI_USERNAME = os.getenv("XUI_USERNAME", "")
XUI_PASSWORD = os.getenv("XUI_PASSWORD", "")
# TLS certificate verification is enabled by default. Set XUI_TLS_VERIFY=false
# only for a deliberately self-signed/private panel certificate.
XUI_TLS_VERIFY = os.getenv("XUI_TLS_VERIFY", "true").strip().lower() not in {"0", "false", "no", "off"}

# A common deployment mistake is reaching an HTTPS panel through localhost.
# The panel then redirects to TLS with a certificate issued for its public
# hostname, which cannot validate against 127.0.0.1/localhost.
_api_parsed = urlparse(XUI_API_URL)
_public_parsed = urlparse(XUI_URL)
if (
    XUI_TLS_VERIFY
    and _api_parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    and _public_parsed.scheme == "https"
    and _public_parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
):
    _logging.getLogger(__name__).warning(
        "XUI_API_URL points to localhost while XUI_URL uses HTTPS. If the local "
        "endpoint redirects to HTTPS, use the panel hostname in XUI_API_URL so "
        "TLS certificate verification matches; do not disable verification."
    )

# Inbound set is configurable for controlled panel migrations; production defaults
# to the currently used client subscription set (verified 2026-12-08).
_DEFAULT_XUI_INBOUND_IDS = "85,106,108,109,111,113,115,118,121"


def _parse_xui_inbound_ids(value: str | None) -> list[int]:
    """Parse configured panel inbounds; default to the current production set."""
    raw = (value or _DEFAULT_XUI_INBOUND_IDS).strip()
    try:
        inbound_ids = [int(item.strip()) for item in raw.split(",") if item.strip()]
    except ValueError as exc:
        raise ValueError("XUI_INBOUND_IDS must be comma-separated positive integers") from exc
    if (
        not inbound_ids
        or any(item <= 0 for item in inbound_ids)
        or len(set(inbound_ids)) != len(inbound_ids)
    ):
        raise ValueError("XUI_INBOUND_IDS must contain unique positive integers")
    return inbound_ids


XUI_INBOUND_IDS: list[int] = _parse_xui_inbound_ids(os.getenv("XUI_INBOUND_IDS"))
# Sweden is part of the current app's server pool even when an older VPS .env
# explicitly lists the previous inbound set. Keep both node types provisioned.
for _required_sweden_inbound in (118, 121):
    if _required_sweden_inbound not in XUI_INBOUND_IDS:
        XUI_INBOUND_IDS.append(_required_sweden_inbound)
# XUI_INBOUND_ID is accepted only as a derived compatibility alias. The plural
# list is authoritative: an old singular value must never override a configured
# subscription set during a panel migration.
_legacy_inbound_id = (os.getenv("XUI_INBOUND_ID") or "").strip()
if _legacy_inbound_id:
    _legacy_inbound_id_value: int | None = None
    try:
        _legacy_inbound_id_value = int(_legacy_inbound_id)
    except ValueError:
        pass
    if _legacy_inbound_id_value is not None and _legacy_inbound_id_value not in XUI_INBOUND_IDS:
        _logging.getLogger(__name__).warning(
            "Ignoring legacy XUI_INBOUND_ID=%s; XUI_INBOUND_IDS=%s is authoritative",
            _legacy_inbound_id_value,
            ",".join(map(str, XUI_INBOUND_IDS)),
        )
XUI_INBOUND_ID = XUI_INBOUND_IDS[0]  # primary (обратная совместимость)
# Dedicated inbound for paid white-list data packages. Never append this to
# XUI_INBOUND_IDS: regular unlimited subscriptions must not receive this route.
XUI_WHITELIST_INBOUND_ID = int(os.getenv("XUI_WHITELIST_INBOUND_ID", "117"))
if XUI_WHITELIST_INBOUND_ID <= 0 or XUI_WHITELIST_INBOUND_ID in XUI_INBOUND_IDS:
    raise ValueError("XUI_WHITELIST_INBOUND_ID must be positive and separate from XUI_INBOUND_IDS")
# Current panel remarks, verified against the live inbounds on 2026-12-08.
# The panel remark is preferred at runtime; these labels are a safe fallback.
XUI_INBOUND_NAMES = {
    12: "🇩🇪Germany-1",
    13: "🇩🇪Germany-2",
    14: "🇩🇪Germany-3",
    15: "🇩🇪Germany-4",
    40: "ByMeVPN · 40",
    # Current panel inbounds. Live remarks still take priority; these labels
    # keep client remarks readable if the remark lookup is skipped.
    85: "🇩🇪Germany Резерв",
    106: "🇵🇱Poland",
    108: "🇵🇱Poland",
    109: "🇪🇸Spain",
    111: "🇪🇸Spain",
    113: "🇩🇪Germany",
    115: "🇩🇪Germany",
    117: "ByMeVPN · Белые списки",
    118: "🇸🇪Sweden",
    121: "🇸🇪Sweden Mobile",
}
# Dedicated inbound for capped white-list data packages. Never add this to XUI_INBOUND_IDS.
WHITELIST_INBOUND_ID = int(os.getenv("XUI_WHITELIST_INBOUND_ID", "117"))
if WHITELIST_INBOUND_ID <= 0:
    raise ValueError("XUI_WHITELIST_INBOUND_ID must be a positive integer")

XUI_SUB_PATH = os.getenv("XUI_SUB_PATH", "sub")
# Keep XHTTP/2 sessions warm across short mobile idle gaps (carrier NAT timeouts
# are commonly around 30 seconds). Shared by native sessions and JSON profiles.
XHTTP_KEEPALIVE_SECONDS = 15

# ============================================================================
# YooKassa Payment Configuration
# ============================================================================
YOOKASSA_SHOP_ID = os.getenv("YOOKASSA_SHOP_ID", "")
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "")
YOOKASSA_SOURCE_IP = os.getenv("YOOKASSA_SOURCE_IP", "").strip()

# ============================================================================
# Crypto Bot Payment Configuration (@send)
# ============================================================================
CRYPTO_BOT_TOKEN = os.getenv("CRYPTO_BOT_TOKEN", "")

# ============================================================================
# Email Authentication Configuration
# ============================================================================
# One Brevo-compatible transactional SMTP identity shared by native email OTP
# and the Telegram bot's existing email-confirmation flow. The From address must
# be verified in the Brevo account; it is not the SMTP login.
SMTP_HOST = os.getenv("EMAIL_SMTP_HOST", os.getenv("SMTP_HOST", "")).strip()
SMTP_PORT = int(os.getenv("EMAIL_SMTP_PORT", os.getenv("SMTP_PORT", "587")))
SMTP_USER = os.getenv("EMAIL_SMTP_USERNAME", os.getenv("SMTP_USER", "")).strip()
SMTP_PASSWORD = os.getenv("EMAIL_SMTP_PASSWORD", os.getenv("SMTP_PASSWORD", ""))
SMTP_FROM = os.getenv("EMAIL_SMTP_FROM", "").strip()

# ============================================================================
# Webhook Server Configuration
# ============================================================================
WEBHOOK_HOST = os.getenv("WEBHOOK_HOST") or "0.0.0.0"
WEBHOOK_PORT = int(os.getenv("WEBHOOK_PORT") or "8080")
TELEGRAM_WEBHOOK_SECRET = (os.getenv("TELEGRAM_WEBHOOK_SECRET") or "").strip()
# YooKassa documents these source ranges for incoming HTTP notifications.
# Keep this overrideable so the allowlist can be updated without code changes.
YOOKASSA_WEBHOOK_ALLOWED_IPS = os.getenv(
    "YOOKASSA_WEBHOOK_ALLOWED_IPS",
    "185.71.76.0/27,185.71.77.0/27,77.75.153.0/25,77.75.156.11,"
    "77.75.156.35,77.75.154.128/25,2a02:5180::/32",
)
WEBHOOK_URL = (
    os.getenv("WEBHOOK_URL") or "https://bymevpn.duckdns.org:8443/webhook/telegram"
)

# The app handover page may carry a secret subscription URL.
# Default to the SAME public HTTPS origin used for the webhook, rather than
# an unencrypted :8080 URL. Explicit overrides are checked in app_links.py.
_webhook_origin = urlparse(WEBHOOK_URL)
APP_PUBLIC_URL = (
    os.getenv("APP_PUBLIC_URL")
    or f"{_webhook_origin.scheme}://{_webhook_origin.netloc}"
).rstrip("/")

# The connection chooser has its own explicit public origin. Do not infer it
# from WEBHOOK_URL: deployments may use an internal or placeholder webhook
# address that is not a browser-accessible HTTPS origin.
APP_CONNECT_PAGE_URL = (os.getenv("APP_CONNECT_PAGE_URL") or "").strip().rstrip("/")

# Optional public base for the JSON subscription endpoint (/sub/{sub_id}).
# When empty (default), user-facing links keep pointing at the raw 3x-ui feed
# and nothing changes. Example: https://bymevpn.duckdns.org
PUBLIC_SUB_BASE_URL = (os.getenv("PUBLIC_SUB_BASE_URL") or "").strip().rstrip("/")

APP_CONNECT_TLS_HOST = os.getenv("APP_CONNECT_TLS_HOST") or "0.0.0.0"
APP_CONNECT_TLS_PORT = int(os.getenv("APP_CONNECT_TLS_PORT") or "8443")
APP_CONNECT_TLS_CERT_FILE = os.getenv("APP_CONNECT_TLS_CERT_FILE") or ""
APP_CONNECT_TLS_KEY_FILE = os.getenv("APP_CONNECT_TLS_KEY_FILE") or ""

# ============================================================================
# Trial and Referral Configuration
# ============================================================================
TRIAL_DAYS = 7
TRIAL_PRICE = 10

# ============================================================================
# Pricing Configuration
# Compatibility constants for the 2-device tier. The canonical price matrix
# and all total calculations live in constants.py.
# ============================================================================
from constants import get_total_price, TARIFF_DAYS

PRICE_1_MONTH = get_total_price(1, 2)
PRICE_3_MONTHS = get_total_price(3, 2)
PRICE_6_MONTHS = get_total_price(6, 2)
PRICE_12_MONTHS = get_total_price(12, 2)

DAYS_1M  = TARIFF_DAYS[1]   # 30
DAYS_3M  = TARIFF_DAYS[3]   # 90
DAYS_6M  = TARIFF_DAYS[6]   # 180
DAYS_12M = TARIFF_DAYS[12]  # 360

# ============================================================================
# Logging
# ============================================================================
_logging.getLogger(__name__).info(
    "3x-ui config → api_url=%s username=%s inbounds=%s",
    XUI_API_URL,
    XUI_USERNAME,
    XUI_INBOUND_IDS,
)
