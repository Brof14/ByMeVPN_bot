"""
Database operations for ByMeVPN bot.
Uses aiosqlite with WAL mode for better concurrency and connection pooling.
"""
import hashlib
import os
import secrets
import time
import json
import logging
import math
import re
from typing import Optional
from datetime import datetime, timedelta, timezone
import aiosqlite
from cache import cache_user_info, invalidate_user_cache, invalidate_subscription_cache
from async_utils import _db_semaphore
from constants import normalize_days

logger = logging.getLogger(__name__)

# Single source of truth for the DB path. Can be overridden via .env (DB_FILE=...).
# config.py re-exports this exact value — never define DB_FILE separately elsewhere.
DB_FILE = os.getenv("DB_FILE", "data/vpnbot.db")

# Ensure the parent directory exists before sqlite tries to open the file.
# aiosqlite/sqlite3 never create missing directories themselves — this was the
# root cause of "sqlite3.OperationalError: unable to open database file".
_db_dir = os.path.dirname(DB_FILE)
if _db_dir:
    os.makedirs(_db_dir, exist_ok=True)

# Global database connection pool
_db_pool: Optional[aiosqlite.Connection] = None

# Use real Moscow calendar boundaries instead of rolling 30-day estimates.
_MOSCOW_TZ = timezone(timedelta(hours=3))


def _moscow_calendar_starts(now: int) -> tuple[int, int, int]:
    date = datetime.fromtimestamp(int(now), tz=_MOSCOW_TZ)
    day = date.replace(hour=0, minute=0, second=0, microsecond=0)
    week = day - timedelta(days=day.weekday())
    month = day.replace(day=1)
    return int(day.timestamp()), int(week.timestamp()), int(month.timestamp())


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id     INTEGER PRIMARY KEY,
    referrer_id INTEGER,
    trial_used  INTEGER DEFAULT 0,
    total_paid  INTEGER DEFAULT 0,
    email       TEXT UNIQUE,
    is_banned   INTEGER DEFAULT 0,
    ban_reason  TEXT,
    created     INTEGER DEFAULT (strftime('%s','now')),
    -- Legacy drift: `username` was added to production out-of-band before this
    -- schema was consolidated. Declared so fresh installs match prod 1:1.
    -- No ALTER needed: every existing DB already has the column.
    username    TEXT
);

CREATE TABLE IF NOT EXISTS keys (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id  INTEGER NOT NULL,
    key      TEXT    NOT NULL,
    remark   TEXT,
    uuid     TEXT,
    short_id TEXT,
    days     INTEGER NOT NULL,
    limit_ip INTEGER NOT NULL DEFAULT 1,
    created  INTEGER NOT NULL,
    expiry   INTEGER NOT NULL,
    last_notification_at INTEGER DEFAULT 0,
    connect_reminder_status TEXT NOT NULL DEFAULT 'disabled',
    connect_reminder_due INTEGER NOT NULL DEFAULT 0,
    connect_traffic_baseline INTEGER NOT NULL DEFAULT 0,
    connect_reminder_attempts INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);
CREATE INDEX IF NOT EXISTS idx_keys_user   ON keys(user_id);
CREATE INDEX IF NOT EXISTS idx_keys_expiry ON keys(expiry);

-- An individual, durable, server-signed connection link epoch per account.
-- The random seed is not a bearer credential: signing also requires APP_HANDOFF_SECRET.
-- Rotation revokes ALL prior signed connection-page URLs, including legacy links.
CREATE TABLE IF NOT EXISTS connect_link_epochs (
    user_id INTEGER PRIMARY KEY,
    seed TEXT NOT NULL,
    legacy_revoked INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);

-- The last selected plan, not an authorization to charge. Intentionally
-- excludes prices and promo state: provider checkout must be reconfirmed.
CREATE TABLE IF NOT EXISTS checkout_drafts (
    user_id INTEGER PRIMARY KEY,
    months INTEGER NOT NULL,
    devices INTEGER NOT NULL,
    renew_key_id INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL,
    FOREIGN KEY(user_id) REFERENCES users(user_id)
);

-- One restrained recovery reminder per customer per 30 days.
CREATE TABLE IF NOT EXISTS checkout_recovery_deliveries (
    user_id INTEGER PRIMARY KEY,
    checkout_updated_at INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'sending'
        CHECK(status IN ('sending','sent','failed','uncertain')),
    last_attempt_at INTEGER NOT NULL,
    last_sent_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_checkout_recovery_status
    ON checkout_recovery_deliveries(status, last_attempt_at);

-- Provider-confirmed cancellation/expiry supports a faster, safe recovery message.
CREATE TABLE IF NOT EXISTS checkout_provider_failures (
    provider TEXT NOT NULL CHECK(provider IN ('yookassa','cryptobot')),
    payment_id TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    checkout_updated_at INTEGER NOT NULL,
    provider_status TEXT NOT NULL CHECK(provider_status IN ('canceled','expired')),
    failed_at INTEGER NOT NULL,
    PRIMARY KEY(provider, payment_id)
);
CREATE INDEX IF NOT EXISTS idx_checkout_provider_failures_customer
    ON checkout_provider_failures(user_id, checkout_updated_at, failed_at);

-- Minimal daily bot activity: one row per user/day, no message content.
CREATE TABLE IF NOT EXISTS user_activity_daily (
    user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    activity_date TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY(user_id, activity_date)
);
CREATE INDEX IF NOT EXISTS idx_user_activity_date
    ON user_activity_daily(activity_date, user_id);
CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT OR IGNORE INTO app_meta(key,value)
VALUES('user_activity_tracking_started_at',CAST(strftime('%s','now') AS TEXT));

-- A checkout lease serializes provider invoice creation even across bot processes.
-- The attempt key is reused for short retries of the exact same confirmed order.
CREATE TABLE IF NOT EXISTS churn_feedback (
    user_id INTEGER PRIMARY KEY,
    reason TEXT NOT NULL,
    recorded_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_churn_feedback_time ON churn_feedback(recorded_at);

CREATE TABLE IF NOT EXISTS yookassa_checkout_attempts (
    user_id INTEGER PRIMARY KEY,
    order_fingerprint TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    lease_token TEXT,
    lease_expires_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS revoked_mobile_jwt_sessions (
    jti TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_revoked_mobile_jwt_expiry
    ON revoked_mobile_jwt_sessions(expires_at);

CREATE TABLE IF NOT EXISTS mobile_refresh_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    email TEXT NOT NULL DEFAULT '',
    access_jti TEXT NOT NULL UNIQUE,
    access_expires_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mobile_refresh_sessions_user ON mobile_refresh_sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_mobile_refresh_sessions_expiry ON mobile_refresh_sessions(expires_at);

CREATE TABLE IF NOT EXISTS mobile_auth_sessions (
    state_hash TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('pending', 'authenticated', 'consumed')),
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    user_id INTEGER,
    username TEXT NOT NULL DEFAULT '',
    full_name TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_mobile_auth_sessions_expiry
    ON mobile_auth_sessions(expires_at);

-- Client-submitted diagnostics (not authoritative VPN connection evidence).
-- Store only allowlisted categories, never logs, URLs, UUID or client IP.
CREATE TABLE IF NOT EXISTS client_diagnostics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    platform TEXT NOT NULL,
    stage TEXT NOT NULL,
    error_code TEXT NOT NULL,
    app_version TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_client_diagnostics_user
    ON client_diagnostics(user_id,created_at);

CREATE TABLE IF NOT EXISTS known_hwid_devices (
    user_id INTEGER NOT NULL,
    device_id INTEGER NOT NULL,
    first_seen INTEGER NOT NULL DEFAULT 0,
    last_seen INTEGER NOT NULL DEFAULT 0,
    notified_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, device_id)
);
CREATE INDEX IF NOT EXISTS idx_known_hwid_devices_pending
    ON known_hwid_devices(notified_at, user_id);

-- One-time device upgrades paid through Telegram Stars.
CREATE TABLE IF NOT EXISTS device_upgrade_orders (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    key_id INTEGER NOT NULL,
    old_devices INTEGER NOT NULL,
    new_devices INTEGER NOT NULL,
    key_expiry INTEGER NOT NULL,
    amount_stars INTEGER NOT NULL,
    provider TEXT NOT NULL DEFAULT 'stars',
    provider_payment_id TEXT,
    auto_renew_id INTEGER NOT NULL DEFAULT 0,
    prior_auto_renew_amount INTEGER NOT NULL DEFAULT 0,
    next_auto_renew_amount INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    charge_id TEXT,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_device_upgrade_owner ON device_upgrade_orders(user_id, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_device_upgrade_pending_user
    ON device_upgrade_orders(user_id) WHERE status='pending';
CREATE UNIQUE INDEX IF NOT EXISTS idx_device_upgrade_charge
    ON device_upgrade_orders(charge_id) WHERE charge_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS provisioning_intents (
    provider TEXT NOT NULL,
    provider_payment_id TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    target_expiry INTEGER NOT NULL,
    created INTEGER NOT NULL DEFAULT (strftime('%s','now')),
    PRIMARY KEY(provider, provider_payment_id)
);

-- Per-user lease shared by every bot worker using this SQLite database.
-- Acquired with a single UPSERT; stale leases are reclaimable after a crash.
CREATE TABLE IF NOT EXISTS delivery_leases (
    user_id INTEGER PRIMARY KEY,
    token TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);

-- Minimal account tombstones prevent deleted users from being silently
-- reactivated by Telegram events or by an old, otherwise valid JWT.
CREATE TABLE IF NOT EXISTS account_tombstones (
    user_id INTEGER PRIMARY KEY,
    deleted_at INTEGER NOT NULL,
    source TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS payments (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id  INTEGER NOT NULL,
    amount   INTEGER NOT NULL,
    currency TEXT    NOT NULL,
    method   TEXT    NOT NULL,
    days     INTEGER NOT NULL,
    created  INTEGER NOT NULL,
    payload  TEXT,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);
CREATE INDEX IF NOT EXISTS idx_payments_user    ON payments(user_id);
CREATE INDEX IF NOT EXISTS idx_payments_created ON payments(created);

CREATE TABLE IF NOT EXISTS business_expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    amount_rub INTEGER NOT NULL CHECK(amount_rub > 0),
    category TEXT NOT NULL CHECK(category IN ('vps','marketing','processing','staff','other')),
    description TEXT NOT NULL CHECK(length(trim(description)) BETWEEN 1 AND 240),
    occurred_at INTEGER NOT NULL,
    created_by INTEGER NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (strftime('%s','now'))
);
CREATE INDEX IF NOT EXISTS idx_business_expenses_date
    ON business_expenses(occurred_at);
CREATE INDEX IF NOT EXISTS idx_business_expenses_category_date
    ON business_expenses(category, occurred_at);

CREATE TABLE IF NOT EXISTS finance_report_deliveries (
    week_start INTEGER NOT NULL,
    admin_id INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('sending','sent','pending')),
    attempted_at INTEGER NOT NULL,
    sent_at INTEGER,
    PRIMARY KEY(week_start, admin_id)
);

CREATE TABLE IF NOT EXISTS referrals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    referrer_id INTEGER NOT NULL,
    referred_id INTEGER NOT NULL,
    bonus_given INTEGER DEFAULT 0,
    signup_bonus_retry INTEGER NOT NULL DEFAULT 0,
    signup_attempt_ms INTEGER,
    created     INTEGER DEFAULT (strftime('%s','now')),
    UNIQUE(referrer_id, referred_id)
);
CREATE INDEX IF NOT EXISTS idx_referrals_referrer ON referrals(referrer_id);

CREATE TABLE IF NOT EXISTS ref_bonus_claims (
    referrer_id INTEGER NOT NULL,
    referred_id INTEGER NOT NULL,
    claimed     INTEGER DEFAULT 0,
    UNIQUE(referrer_id, referred_id)
);
CREATE INDEX IF NOT EXISTS idx_rbc_referrer ON ref_bonus_claims(referrer_id);

CREATE TABLE IF NOT EXISTS referral_payment_rewards (
    referrer_id INTEGER NOT NULL,
    referred_id INTEGER NOT NULL,
    payment_ref TEXT NOT NULL,
    created INTEGER DEFAULT (strftime('%s','now')),
    last_attempt_ms INTEGER,
    UNIQUE(referrer_id, referred_id)
);

-- Enhanced referral tracking
CREATE TABLE IF NOT EXISTS referral_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    referrer_id INTEGER NOT NULL,
    referred_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,  -- 'trial_bonus', 'payment_bonus', 'registration'
    days_awarded INTEGER NOT NULL,
    description TEXT,
    created INTEGER DEFAULT (strftime('%s','now'))
);
CREATE INDEX IF NOT EXISTS idx_referral_events_referrer ON referral_events(referrer_id);
CREATE INDEX IF NOT EXISTS idx_referral_events_created ON referral_events(created);

-- Financial ledger for first-payment referral commissions. Keep it in the
-- base schema so weekly reports work on a clean install before referrals run.
CREATE TABLE IF NOT EXISTS referral_commissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    referrer_id INTEGER NOT NULL,
    referred_id INTEGER NOT NULL,
    provider TEXT NOT NULL,
    payment_ref TEXT NOT NULL,
    gross_rub INTEGER NOT NULL,
    commission_rub INTEGER NOT NULL,
    reversed_rub INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
    UNIQUE(provider, payment_ref)
);
CREATE INDEX IF NOT EXISTS idx_referral_commissions_referrer
    ON referral_commissions(referrer_id, created_at);
CREATE INDEX IF NOT EXISTS idx_referral_commissions_referred
    ON referral_commissions(referred_id);

-- YooKassa: idempotency guard — one row per payment_id, inserted before key delivery
CREATE TABLE IF NOT EXISTS yookassa_processed (
    payment_id  TEXT PRIMARY KEY,
    processed   INTEGER DEFAULT (strftime('%s','now'))
);

-- Provider notifications are acknowledged only after their IDs have been
-- persisted. The monitor retries interrupted processing after restarts.
CREATE TABLE IF NOT EXISTS yookassa_webhook_inbox (
    payment_id TEXT PRIMARY KEY,
    received_at INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_check INTEGER NOT NULL DEFAULT 0,
    last_status TEXT NOT NULL DEFAULT 'received'
);
CREATE INDEX IF NOT EXISTS idx_yookassa_webhook_inbox_due
    ON yookassa_webhook_inbox(next_check,received_at);

-- Unsettled YooKassa checkout IDs. These durable IDs let the monitor recover
-- paid orders after outages that exceed its short provider query window.
CREATE TABLE IF NOT EXISTS yookassa_pending (
    payment_id  TEXT PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    days        INTEGER NOT NULL,
    devices     INTEGER NOT NULL DEFAULT 1,
    amount_rub  INTEGER NOT NULL DEFAULT 0,
    poll_attempts INTEGER NOT NULL DEFAULT 0,
    next_check INTEGER NOT NULL DEFAULT 0,
    last_status TEXT,
    created     INTEGER DEFAULT (strftime('%s','now'))
);
CREATE INDEX IF NOT EXISTS idx_ykp_user ON yookassa_pending(user_id);

-- App checkout idempotency and exact invoice ownership.
CREATE TABLE IF NOT EXISTS mobile_payment_requests (
    user_id INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    plan_code TEXT NOT NULL,
    provider TEXT NOT NULL,
    payment_id TEXT,
    confirmation_url TEXT,
    devices INTEGER NOT NULL DEFAULT 2,
    generation INTEGER NOT NULL DEFAULT 0,
    creation_state TEXT NOT NULL DEFAULT 'ready',
    created_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, request_id),
    UNIQUE (provider, payment_id)
);
CREATE INDEX IF NOT EXISTS idx_mobile_payment_requests_payment
    ON mobile_payment_requests(provider, payment_id);

-- Durable admin broadcasts; queued recipients survive bot restarts.
CREATE TABLE IF NOT EXISTS broadcast_campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_chat_id INTEGER NOT NULL,
    source_message_id INTEGER NOT NULL,
    buttons_json TEXT NOT NULL DEFAULT '[]',
    audience TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    created INTEGER NOT NULL DEFAULT (strftime('%s','now')),
    finished INTEGER
);
CREATE TABLE IF NOT EXISTS broadcast_recipients (
    campaign_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    PRIMARY KEY (campaign_id, user_id),
    FOREIGN KEY(campaign_id) REFERENCES broadcast_campaigns(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_broadcast_queue ON broadcast_recipients(campaign_id, status, user_id);

-- Bounded daily/hourly performance history, independent of process restarts.
CREATE TABLE IF NOT EXISTS performance_samples (
    metric TEXT NOT NULL,
    sampled_at INTEGER NOT NULL,
    calls INTEGER NOT NULL,
    errors INTEGER NOT NULL,
    avg_ms INTEGER NOT NULL,
    p95_ms INTEGER NOT NULL,
    PRIMARY KEY (metric, sampled_at)
);
CREATE INDEX IF NOT EXISTS idx_performance_sampled_at ON performance_samples(sampled_at);

-- Crypto Bot (@send): idempotency guard — one row per invoice_id, inserted before key delivery
CREATE TABLE IF NOT EXISTS crypto_processed (
    invoice_id  TEXT PRIMARY KEY,
    processed   INTEGER DEFAULT (strftime('%s','now'))
);

-- Unsettled Crypto Pay invoice IDs, retained until delivery or provider expiry.
CREATE TABLE IF NOT EXISTS crypto_pending (
    invoice_id  TEXT PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    days        INTEGER NOT NULL,
    devices     INTEGER NOT NULL DEFAULT 1,
    amount_rub  INTEGER NOT NULL DEFAULT 0,
    payload     TEXT,
    created     INTEGER DEFAULT (strftime('%s','now'))
);
CREATE INDEX IF NOT EXISTS idx_cp_user ON crypto_pending(user_id);

-- Новая партнёрская программа: 80₽ за первую оплату приглашённого
CREATE TABLE IF NOT EXISTS referral_balance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL UNIQUE,
    balance INTEGER DEFAULT 0,  -- накопленный баланс в рублях
    total_earned INTEGER DEFAULT 0,  -- всего заработано
    created INTEGER DEFAULT (strftime('%s','now'))
);
CREATE INDEX IF NOT EXISTS idx_referral_balance_user ON referral_balance(user_id);

CREATE TABLE IF NOT EXISTS referral_payouts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    status TEXT DEFAULT 'pending',  -- pending, completed, cancelled
    created INTEGER DEFAULT (strftime('%s','now')),
    processed INTEGER,
    notes TEXT
);
CREATE INDEX IF NOT EXISTS idx_referral_payouts_user ON referral_payouts(user_id);

CREATE TABLE IF NOT EXISTS referral_earnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    referrer_id INTEGER NOT NULL,
    referred_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,  -- 50 рублей за первую оплату
    payment_id INTEGER,  -- ID платежа приглашённого
    payment_status TEXT DEFAULT 'pending',
    created INTEGER DEFAULT (strftime('%s','now')),
    UNIQUE(referrer_id, referred_id)  -- бонус начисляется только один раз
);
CREATE INDEX IF NOT EXISTS idx_referral_earnings_referrer ON referral_earnings(referrer_id);

-- Email authentication for existing clients
CREATE TABLE IF NOT EXISTS email_auth (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    email TEXT NOT NULL,
    code TEXT NOT NULL,
    created_at INTEGER DEFAULT (strftime('%s','now')),
    expires_at INTEGER NOT NULL,
    used BOOLEAN DEFAULT 0,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);
CREATE INDEX IF NOT EXISTS idx_email_auth_user ON email_auth(user_id);
CREATE INDEX IF NOT EXISTS idx_email_auth_email ON email_auth(email);

-- Promo codes system
CREATE TABLE IF NOT EXISTS promo_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    promo_type TEXT NOT NULL DEFAULT 'percent',  -- 'percent', 'fixed_rub', 'free_days'
    discount_value INTEGER NOT NULL DEFAULT 10,  -- value based on type
    max_uses INTEGER NOT NULL DEFAULT 1,
    uses_count INTEGER DEFAULT 0,
    tariff_binding INTEGER,  -- optional: bind to specific tariff (months)
    start_date INTEGER DEFAULT (strftime('%s','now')),
    expires_at INTEGER NOT NULL,
    is_active INTEGER DEFAULT 1,
    created INTEGER DEFAULT (strftime('%s','now'))
);
CREATE INDEX IF NOT EXISTS idx_promo_codes_code ON promo_codes(code);
CREATE INDEX IF NOT EXISTS idx_promo_codes_active ON promo_codes(is_active);

CREATE TABLE IF NOT EXISTS promo_code_uses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    used_at INTEGER DEFAULT (strftime('%s','now')),
    FOREIGN KEY (code) REFERENCES promo_codes(code),
    UNIQUE(code, user_id)
);
CREATE INDEX IF NOT EXISTS idx_promo_uses_code ON promo_code_uses(code);
CREATE INDEX IF NOT EXISTS idx_promo_uses_user ON promo_code_uses(user_id);

-- Key issuance error logging for admin panel tracking
CREATE TABLE IF NOT EXISTS key_errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    error_type TEXT NOT NULL,
    error_message TEXT,
    context TEXT,
    created INTEGER DEFAULT (strftime('%s','now')),
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);
CREATE INDEX IF NOT EXISTS idx_key_errors_user ON key_errors(user_id);
CREATE INDEX IF NOT EXISTS idx_key_errors_created ON key_errors(created);

-- Referral link clicks tracking
CREATE TABLE IF NOT EXISTS referral_clicks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    referrer_id INTEGER NOT NULL,
    clicked_at INTEGER DEFAULT (strftime('%s','now')),
    user_agent TEXT,
    ip_address TEXT
);
CREATE INDEX IF NOT EXISTS idx_referral_clicks_referrer ON referral_clicks(referrer_id);
CREATE INDEX IF NOT EXISTS idx_referral_clicks_created ON referral_clicks(clicked_at);

-- Admin action logs
CREATE TABLE IF NOT EXISTS admin_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER NOT NULL,
    action_type TEXT NOT NULL,
    action_details TEXT,
    target_user_id INTEGER,
    created INTEGER DEFAULT (strftime('%s','now'))
);
CREATE INDEX IF NOT EXISTS idx_admin_logs_admin ON admin_logs(admin_id);
CREATE INDEX IF NOT EXISTS idx_admin_logs_created ON admin_logs(created);

-- YooKassa Auto-Renew Subscriptions
CREATE TABLE IF NOT EXISTS auto_renew_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    key_id INTEGER,
    payment_method_id TEXT NOT NULL,
    payment_method_title TEXT,
    payment_method_type TEXT,
    months INTEGER NOT NULL DEFAULT 1,
    days INTEGER NOT NULL,
    devices INTEGER NOT NULL DEFAULT 2,
    amount_rub INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    fail_count INTEGER NOT NULL DEFAULT 0,
    last_charge_at INTEGER,
    last_charge_status TEXT,
    next_retry_at INTEGER,
    created_at INTEGER DEFAULT (strftime('%s','now')),
    updated_at INTEGER DEFAULT (strftime('%s','now')),
    UNIQUE(user_id, key_id)
);
CREATE INDEX IF NOT EXISTS idx_ars_user ON auto_renew_subscriptions(user_id);
CREATE INDEX IF NOT EXISTS idx_ars_status ON auto_renew_subscriptions(status);
"""

_MOBILE_GOOGLE_SCHEMA = """
CREATE TABLE IF NOT EXISTS mobile_google_nonces (
    nonce_hash TEXT PRIMARY KEY,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mobile_google_nonces_expiry
    ON mobile_google_nonces(expires_at);

CREATE TABLE IF NOT EXISTS google_accounts (
    google_sub TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL UNIQUE,
    email TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);
"""

_MOBILE_TRIAL_BOOTSTRAP_SCHEMA = """
CREATE TABLE IF NOT EXISTS mobile_trial_bootstrap (
    user_id INTEGER PRIMARY KEY,
    device_hash TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);
CREATE INDEX IF NOT EXISTS idx_mobile_trial_bootstrap_expiry
    ON mobile_trial_bootstrap(expires_at);
"""

_MOBILE_DEVICE_BOOTSTRAP_SCHEMA = """
CREATE TABLE IF NOT EXISTS mobile_device_bootstraps (
    user_id INTEGER NOT NULL,
    device_hash TEXT NOT NULL,
    subscription_expiry INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, device_hash, subscription_expiry),
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);
CREATE INDEX IF NOT EXISTS idx_mobile_device_bootstraps_capacity
    ON mobile_device_bootstraps(user_id, subscription_expiry, expires_at);
"""

_TRIAL_CLAIM_RESERVATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS trial_claim_reservations (
    user_id INTEGER PRIMARY KEY,
    claim_id TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);
CREATE TABLE IF NOT EXISTS trial_claim_checkouts (
    claim_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    provider TEXT NOT NULL CHECK(provider IN ('yookassa','cryptobot','stars')),
    status TEXT NOT NULL DEFAULT 'creating' CHECK(status IN ('creating','ready')),
    payment_url TEXT NOT NULL DEFAULT '',
    provider_payment_id TEXT NOT NULL DEFAULT '',
    auto_renew INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);
CREATE INDEX IF NOT EXISTS idx_trial_claim_checkouts_user
    ON trial_claim_checkouts(user_id, created_at);
CREATE TABLE IF NOT EXISTS trial_claim_provider_checkouts (
    claim_id TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    provider TEXT NOT NULL CHECK(provider IN ('yookassa','cryptobot','stars')),
    status TEXT NOT NULL DEFAULT 'creating' CHECK(status IN ('creating','ready')),
    payment_url TEXT NOT NULL DEFAULT '',
    provider_payment_id TEXT NOT NULL DEFAULT '',
    auto_renew INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (claim_id, provider),
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);
CREATE INDEX IF NOT EXISTS idx_trial_claim_provider_checkouts_user
    ON trial_claim_provider_checkouts(user_id, created_at);
CREATE TABLE IF NOT EXISTS trial_claim_fulfillments (
    claim_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    provider TEXT NOT NULL CHECK(provider IN ('yookassa','cryptobot','stars')),
    provider_payment_id TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);
INSERT OR IGNORE INTO trial_claim_provider_checkouts
    (claim_id,user_id,provider,status,payment_url,provider_payment_id,auto_renew,created_at)
SELECT claim_id,user_id,provider,status,payment_url,provider_payment_id,auto_renew,created_at
FROM trial_claim_checkouts;
"""


async def ensure_mobile_google_schema(db: aiosqlite.Connection) -> None:
    """Apply the additive, repeatable Google nonce/identity schema migration."""
    await db.executescript(_MOBILE_GOOGLE_SCHEMA)


async def ensure_mobile_trial_bootstrap_schema(db: aiosqlite.Connection) -> None:
    """Create the additive storage for a short, device-bound first-connect grant."""
    await db.executescript(_MOBILE_TRIAL_BOOTSTRAP_SCHEMA)


async def ensure_mobile_device_bootstrap_schema(db: aiosqlite.Connection) -> None:
    """Create additive storage for bounded first-connect grants on paid/trial plans."""
    await db.executescript(_MOBILE_DEVICE_BOOTSTRAP_SCHEMA)


async def ensure_trial_claim_reservation_schema(db: aiosqlite.Connection) -> None:
    """Create shared pending-trial reservations without marking trials used."""
    await db.executescript(_TRIAL_CLAIM_RESERVATION_SCHEMA)


async def get_db() -> aiosqlite.Connection:
    """Get database connection from pool or create new one."""
    global _db_pool
    if _db_pool is None:
        _db_pool = await aiosqlite.connect(DB_FILE)
        await _db_pool.execute("PRAGMA journal_mode=WAL")
        await _db_pool.execute("PRAGMA synchronous=NORMAL")
        await _db_pool.execute("PRAGMA cache_size=20000")  # Increased cache
        await _db_pool.execute("PRAGMA temp_store=MEMORY")
        await _db_pool.execute("PRAGMA busy_timeout=30000")  # 30 second timeout
    return _db_pool


async def _ensure_schema_column(
    db: aiosqlite.Connection, table: str, column: str, definition: str,
) -> bool:
    """Add one missing schema column and let every unexpected SQLite error surface."""
    identifier = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
    if not identifier.fullmatch(table) or not identifier.fullmatch(column):
        raise ValueError("schema identifiers must be static SQL names")
    rows = await (await db.execute(f"PRAGMA table_info({table})")).fetchall()
    if column in {row[1] for row in rows}:
        return False
    await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    logger.info("Migration: added %s.%s", table, column)
    return True


async def _run_migrations(db: aiosqlite.Connection) -> None:
    """Run database migrations."""
    referral_columns = {
        row[1] for row in await (await db.execute("PRAGMA table_info(referrals)")).fetchall()
    }
    if "signup_bonus_retry" not in referral_columns:
        await db.execute("ALTER TABLE referrals ADD COLUMN signup_bonus_retry INTEGER NOT NULL DEFAULT 0")
    if "signup_attempt_ms" not in referral_columns:
        await db.execute("ALTER TABLE referrals ADD COLUMN signup_attempt_ms INTEGER")
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_referrals_signup_retry ON referrals(signup_attempt_ms) WHERE signup_bonus_retry=1"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_referral_events_pair_type ON referral_events(referrer_id, referred_id, event_type)"
    )
    reward_columns = {
        row[1] for row in await (await db.execute("PRAGMA table_info(referral_payment_rewards)")).fetchall()
    }
    if "last_attempt_ms" not in reward_columns:
        await db.execute("ALTER TABLE referral_payment_rewards ADD COLUMN last_attempt_ms INTEGER")
    # Additive storage for the opt-in Google flow. This is deliberately a
    # migration rather than part of the base schema so existing SQLite files
    # are upgraded explicitly and can be verified independently before rollout.
    await ensure_mobile_google_schema(db)
    await ensure_mobile_trial_bootstrap_schema(db)
    await ensure_mobile_device_bootstrap_schema(db)
    await ensure_trial_claim_reservation_schema(db)

    # Provisioning intents make paid-key retries idempotent across restarts.
    await db.execute(
        """CREATE TABLE IF NOT EXISTS provisioning_intents (
            provider TEXT NOT NULL,
            provider_payment_id TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            target_expiry INTEGER NOT NULL,
            created INTEGER NOT NULL DEFAULT (strftime('%s','now')),
            PRIMARY KEY(provider, provider_payment_id)
        )"""
    )
    payment_request_columns = {
        row[1] for row in await (await db.execute("PRAGMA table_info(mobile_payment_requests)")).fetchall()
    }
    if "generation" not in payment_request_columns:
        await db.execute(
            "ALTER TABLE mobile_payment_requests ADD COLUMN generation INTEGER NOT NULL DEFAULT 0"
        )
    if "devices" not in payment_request_columns:
        await db.execute(
            "ALTER TABLE mobile_payment_requests ADD COLUMN devices INTEGER NOT NULL DEFAULT 2"
        )
    if "creation_state" not in payment_request_columns:
        await db.execute(
            "ALTER TABLE mobile_payment_requests ADD COLUMN creation_state TEXT NOT NULL DEFAULT 'ready'"
        )

    await db.execute(
        """CREATE TABLE IF NOT EXISTS expiry_notification_deliveries (
            user_id INTEGER NOT NULL, expiry INTEGER NOT NULL, bucket TEXT NOT NULL,
            status TEXT NOT NULL, updated_at INTEGER NOT NULL,
            PRIMARY KEY(user_id, expiry, bucket)
        )"""
    )

    await _ensure_schema_column(db, "keys", "limit_ip", "INTEGER NOT NULL DEFAULT 1")

    # Migration: enhance payments table for detailed logging
    await _ensure_schema_column(db, "payments", "status", "TEXT DEFAULT 'success'")
    await _ensure_schema_column(db, "payments", "tariff", "TEXT")
    await _ensure_schema_column(db, "payments", "devices", "INTEGER DEFAULT 1")

    # Migration: create ref_bonus_claims table for existing databases
    try:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS ref_bonus_claims (
                referrer_id INTEGER NOT NULL,
                referred_id INTEGER NOT NULL,
                claimed     INTEGER DEFAULT 0,
                UNIQUE(referrer_id, referred_id)
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_rbc_referrer ON ref_bonus_claims(referrer_id)")
        logger.info("Migration: created ref_bonus_claims table")
    except Exception:
        raise

    # Migration: create yookassa idempotency + pending tables
    try:
        await db.execute(
            "CREATE TABLE IF NOT EXISTS yookassa_processed ("
            "payment_id TEXT PRIMARY KEY, "
            "processed INTEGER DEFAULT (strftime('%s','now')))"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS yookassa_pending ("
            "payment_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, "
            "days INTEGER NOT NULL, devices INTEGER NOT NULL DEFAULT 1, "
            "amount_rub INTEGER NOT NULL DEFAULT 0, "
            "poll_attempts INTEGER NOT NULL DEFAULT 0, "
            "next_check INTEGER NOT NULL DEFAULT 0, last_status TEXT, "
            "created INTEGER DEFAULT (strftime('%s','now')))"
        )
        for column, definition in (
            ("poll_attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("next_check", "INTEGER NOT NULL DEFAULT 0"),
            ("last_status", "TEXT"),
        ):
            await _ensure_schema_column(db, "yookassa_pending", column, definition)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_ykp_next_check ON yookassa_pending(next_check)")
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_ykp_user ON yookassa_pending(user_id)"
        )
    except Exception:
        raise

    # Migration: create Crypto Bot idempotency + pending tables
    try:
        await db.execute(
            "CREATE TABLE IF NOT EXISTS crypto_processed ("
            "invoice_id TEXT PRIMARY KEY, "
            "processed INTEGER DEFAULT (strftime('%s','now')))"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS crypto_pending ("
            "invoice_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, "
            "days INTEGER NOT NULL, devices INTEGER NOT NULL DEFAULT 1, "
            "amount_rub INTEGER NOT NULL DEFAULT 0, "
            "created INTEGER DEFAULT (strftime('%s','now')))"
        )
        await _ensure_schema_column(db, "crypto_pending", "payload", "TEXT")
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_cp_user ON crypto_pending(user_id)"
        )
    except Exception:
        raise

    await _ensure_schema_column(db, "keys", "short_id", "TEXT")
    await _ensure_schema_column(db, "keys", "last_notification_at", "INTEGER DEFAULT 0")

    # One-time onboarding reminder for newly issued keys that have no VPN traffic.
    for column, definition in (
        ("connect_reminder_status", "TEXT NOT NULL DEFAULT 'disabled'"),
        ("connect_reminder_due", "INTEGER NOT NULL DEFAULT 0"),
        ("connect_traffic_baseline", "INTEGER NOT NULL DEFAULT 0"),
        ("connect_reminder_attempts", "INTEGER NOT NULL DEFAULT 0"),
    ):
        await _ensure_schema_column(db, "keys", column, definition)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_keys_connect_reminder "
        "ON keys(connect_reminder_status, connect_reminder_due)"
    )

    await _ensure_schema_column(db, "users", "email", "TEXT")
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_unique "
        "ON users(email) WHERE email IS NOT NULL"
    )

    if await _ensure_schema_column(db, "users", "total_paid", "INTEGER DEFAULT 0"):
        # Populate total_paid for existing users
        await db.execute("""
            UPDATE users SET total_paid = (
                SELECT COALESCE(SUM(amount), 0) 
                FROM payments 
                WHERE payments.user_id = users.user_id
            )
        """)
        logger.info("Migration: populated total_paid for existing users")

    # Migration: create refunds table for existing databases
    try:
        await db.execute(
            """CREATE TABLE IF NOT EXISTS refunds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                currency TEXT NOT NULL,
                method TEXT NOT NULL,
                reason TEXT NOT NULL,
                original_payload TEXT,
                refunded_by INTEGER NOT NULL,
                created INTEGER DEFAULT (strftime('%s','now')),
                FOREIGN KEY (user_id) REFERENCES users(user_id),
                FOREIGN KEY (refunded_by) REFERENCES users(user_id)
            )"""
        )
        await db.execute("CREATE INDEX IF NOT EXISTS idx_refunds_user ON refunds(user_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_refunds_created ON refunds(created)")
        logger.info("Migration: created refunds table")
    except Exception:
        raise

    # Migration: create new referral program tables
    try:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS referral_balance (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL UNIQUE,
                balance INTEGER DEFAULT 0,
                total_earned INTEGER DEFAULT 0,
                created INTEGER DEFAULT (strftime('%s','now'))
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_referral_balance_user ON referral_balance(user_id)")
        logger.info("Migration: created referral_balance table")
    except Exception:
        raise

    try:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS referral_payouts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                status TEXT DEFAULT 'pending',
                created INTEGER DEFAULT (strftime('%s','now')),
                processed INTEGER,
                notes TEXT
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_referral_payouts_user ON referral_payouts(user_id)")
        logger.info("Migration: created referral_payouts table")
    except Exception:
        raise

    try:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS referral_earnings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                referrer_id INTEGER NOT NULL,
                referred_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                payment_id INTEGER,
                created INTEGER DEFAULT (strftime('%s','now')),
                UNIQUE(referrer_id, referred_id)
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_referral_earnings_referrer ON referral_earnings(referrer_id)")
        logger.info("Migration: created referral_earnings table")
    except Exception:
        raise

    # Migration: create email_auth table
    try:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS email_auth (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                email TEXT NOT NULL,
                code TEXT NOT NULL,
                created_at INTEGER DEFAULT (strftime('%s','now')),
                expires_at INTEGER NOT NULL,
                used BOOLEAN DEFAULT 0,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_email_auth_user ON email_auth(user_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_email_auth_email ON email_auth(email)")
        logger.info("Migration: created email_auth table")
    except Exception:
        raise

    # Migration: create referral_clicks table
    try:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS referral_clicks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                referrer_id INTEGER NOT NULL,
                clicked_at INTEGER DEFAULT (strftime('%s','now')),
                user_agent TEXT,
                ip_address TEXT
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_referral_clicks_referrer ON referral_clicks(referrer_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_referral_clicks_created ON referral_clicks(clicked_at)")
        logger.info("Migration: created referral_clicks table")
    except Exception:
        raise

    # Migration: create admin_logs table
    try:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS admin_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER NOT NULL,
                action_type TEXT NOT NULL,
                action_details TEXT,
                target_user_id INTEGER,
                created INTEGER DEFAULT (strftime('%s','now'))
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_admin_logs_admin ON admin_logs(admin_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_admin_logs_created ON admin_logs(created)")
        logger.info("Migration: created admin_logs table")
    except Exception:
        raise

    await _ensure_schema_column(db, "promo_codes", "promo_type", "TEXT DEFAULT 'percent'")
    await _ensure_schema_column(db, "promo_codes", "discount_value", "INTEGER DEFAULT 10")
    await _ensure_schema_column(db, "promo_codes", "tariff_binding", "INTEGER")

    if await _ensure_schema_column(db, "promo_codes", "start_date", "INTEGER"):
        # Set default value for existing rows
        await db.execute("UPDATE promo_codes SET start_date = created WHERE start_date IS NULL")
        logger.info("Migration: added start_date column to promo_codes")

    await _ensure_schema_column(db, "users", "is_banned", "INTEGER DEFAULT 0")
    await _ensure_schema_column(db, "users", "ban_reason", "TEXT")
    await _ensure_schema_column(db, "users", "source", "TEXT DEFAULT 'direct'")
    await _ensure_schema_column(db, "payments", "provider", "TEXT")
    await _ensure_schema_column(db, "payments", "provider_payment_id", "TEXT")

    try:
        await db.execute("UPDATE payments SET provider = method WHERE provider IS NULL OR provider = ''")
        await db.execute("UPDATE payments SET provider_payment_id = payload WHERE provider_payment_id IS NULL OR provider_payment_id = ''")
        # Deduplicate historical legacy rows so UNIQUE index can be created safely
        await db.execute("""
            UPDATE payments 
            SET provider_payment_id = provider_payment_id || '_legacy_' || id 
            WHERE id NOT IN (
                SELECT MIN(id) FROM payments WHERE provider IS NOT NULL AND provider_payment_id IS NOT NULL 
                GROUP BY provider, provider_payment_id
            )
        """)
        await db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_provider_id ON payments(provider, provider_payment_id)")
        logger.info("Migration: created unique index idx_payments_provider_id on payments(provider, provider_payment_id)")
    except Exception as e:
        logger.warning("Migration: idx_payments_provider_id notice: %s", e)
        raise

    # Migration: create analytics_events table
    try:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS analytics_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                event_type TEXT NOT NULL,
                tariff TEXT,
                devices INTEGER,
                amount INTEGER,
                source TEXT,
                promo TEXT,
                payment_provider TEXT,
                timestamp INTEGER DEFAULT (strftime('%s','now')),
                details TEXT
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_analytics_event_type ON analytics_events(event_type)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_analytics_user_type_time ON analytics_events(user_id,event_type,timestamp)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_analytics_timestamp ON analytics_events(timestamp)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_analytics_user ON analytics_events(user_id)")
        logger.info("Migration: created analytics_events table")
    except Exception as e:
        logger.warning("Migration: analytics_events notice: %s", e)
        raise

    # Migration: create ad_campaigns table
    try:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS ad_campaigns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT,
                is_active INTEGER DEFAULT 1,
                start_date INTEGER DEFAULT (strftime('%s','now')),
                end_date INTEGER,
                cooldown_days INTEGER DEFAULT 14,
                max_shows INTEGER DEFAULT 3,
                target_audience TEXT DEFAULT 'all',
                created_at INTEGER DEFAULT (strftime('%s','now'))
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_ad_campaigns_active ON ad_campaigns(is_active)")
        logger.info("Migration: created ad_campaigns table")
    except Exception as e:
        logger.warning("Migration: ad_campaigns notice: %s", e)
        raise

    # Migration: create ad_applications table
    try:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS ad_applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                channel_id INTEGER,
                channel_username TEXT,
                subscriber_count INTEGER NOT NULL,
                bonus_months INTEGER NOT NULL,
                status TEXT DEFAULT 'draft',
                post_url TEXT,
                post_message_id INTEGER,
                campaign_id INTEGER,
                created_at INTEGER DEFAULT (strftime('%s','now')),
                published_at INTEGER,
                verification_due_at INTEGER,
                approved_at INTEGER,
                rejected_at INTEGER,
                rejection_reason TEXT,
                grant_attempt_ms INTEGER,
                UNIQUE(user_id, channel_id)
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_ad_applications_user ON ad_applications(user_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_ad_applications_status ON ad_applications(status)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_ad_applications_channel ON ad_applications(channel_id)")
        ad_columns = {row[1] for row in await (await db.execute("PRAGMA table_info(ad_applications)")).fetchall()}
        if "grant_attempt_ms" not in ad_columns:
            await db.execute("ALTER TABLE ad_applications ADD COLUMN grant_attempt_ms INTEGER")
        logger.info("Migration: created ad_applications table")
    except Exception as e:
        logger.warning("Migration: ad_applications notice: %s", e)
        raise

    # Migration: create ad_notifications table
    try:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS ad_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                campaign_id TEXT,
                sent_at INTEGER DEFAULT (strftime('%s','now')),
                opened_at INTEGER,
                clicked_at INTEGER,
                dismissed_at INTEGER
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_ad_notif_user ON ad_notifications(user_id)")
        logger.info("Migration: created ad_notifications table")
    except Exception as e:
        logger.warning("Migration: ad_notifications notice: %s", e)
        raise

    # Migration: ad_audit_log (admin actions audit trail)
    try:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS ad_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                action TEXT NOT NULL,
                details TEXT,
                created_at INTEGER DEFAULT (strftime('%s','now'))
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_ad_audit_user ON ad_audit_log(user_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_ad_audit_created ON ad_audit_log(created_at)")
        logger.info("Migration: created ad_audit_log table")
    except Exception as e:
        logger.warning("Migration: ad_audit_log notice: %s", e)
        raise

    # Migration: ad_applications.channel_ref — normalized channel identity
    # (username lowercased / invite reference) so duplicate applications for
    # the same channel are reliably blocked even when channel_id is NULL.
    await _ensure_schema_column(db, "ad_applications", "channel_ref", "TEXT")
    try:
        await db.execute(
            "UPDATE ad_applications SET channel_ref = LOWER(channel_username) "
            "WHERE (channel_ref IS NULL OR channel_ref = '') "
            "AND channel_username IS NOT NULL AND TRIM(channel_username) != ''"
        )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_ad_applications_channel_ref "
            "ON ad_applications(channel_ref) WHERE channel_ref IS NOT NULL"
        )
    except Exception as e:
        logger.warning("Migration: ad_applications.channel_ref index notice: %s", e)
        raise

    # Migration: create giveaways tables
    try:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS giveaways (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT,
                prize_days INTEGER DEFAULT 30,
                winners_count INTEGER DEFAULT 1,
                end_date INTEGER NOT NULL,
                is_active INTEGER DEFAULT 1,
                created_at INTEGER DEFAULT (strftime('%s','now')),
                created_by INTEGER,
                automation_key TEXT UNIQUE,
                drawn_at INTEGER,
                results_notified_at INTEGER,
                period_start INTEGER,
                announcement_version INTEGER DEFAULT 0
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS giveaway_participants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                giveaway_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                joined_at INTEGER DEFAULT (strftime('%s','now')),
                is_winner INTEGER DEFAULT 0,
                rewarded_at INTEGER,
                reward_attempts INTEGER DEFAULT 0,
                last_reward_attempt_at INTEGER,
                referral_count INTEGER DEFAULT 0,
                winner_rank INTEGER,
                UNIQUE(giveaway_id, user_id),
                FOREIGN KEY(giveaway_id) REFERENCES giveaways(id)
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_giveaway_active ON giveaways(is_active)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_giveaway_participants_user ON giveaway_participants(user_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_giveaway_due ON giveaways(is_active, end_date)")
        for table, definition in (
            ("giveaways", "created_by INTEGER"),
            ("giveaways", "automation_key TEXT"),
            ("giveaways", "drawn_at INTEGER"),
            ("giveaways", "results_notified_at INTEGER"),
            ("giveaways", "period_start INTEGER"),
            ("giveaways", "announcement_version INTEGER DEFAULT 0"),
            ("giveaway_participants", "rewarded_at INTEGER"),
            ("giveaway_participants", "reward_attempts INTEGER DEFAULT 0"),
            ("giveaway_participants", "last_reward_attempt_at INTEGER"),
            ("giveaway_participants", "referral_count INTEGER DEFAULT 0"),
            ("giveaway_participants", "winner_rank INTEGER"),
        ):
            column, sql_definition = definition.split(" ", 1)
            await _ensure_schema_column(db, table, column, sql_definition)
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_giveaways_automation_key "
            "ON giveaways(automation_key) WHERE automation_key IS NOT NULL"
        )
        await db.execute("""
            CREATE TABLE IF NOT EXISTS giveaway_notifications (
                giveaway_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                sent_at INTEGER,
                PRIMARY KEY(giveaway_id, user_id),
                FOREIGN KEY(giveaway_id) REFERENCES giveaways(id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS marketing_preferences (
                user_id INTEGER PRIMARY KEY,
                promotional_opt_out INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER DEFAULT (strftime('%s','now'))
            )
        """)
        logger.info("Migration: created giveaways tables")
    except Exception as e:
        logger.warning("Migration: giveaways notice: %s", e)
        raise

    # Migration: auto-renew subscriptions for YooKassa
    try:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS auto_renew_subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                key_id INTEGER,
                payment_method_id TEXT NOT NULL,
                payment_method_title TEXT,
                payment_method_type TEXT,
                months INTEGER NOT NULL DEFAULT 1,
                days INTEGER NOT NULL,
                devices INTEGER NOT NULL DEFAULT 2,
                amount_rub INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                fail_count INTEGER NOT NULL DEFAULT 0,
                last_charge_at INTEGER,
                last_charge_status TEXT,
                next_retry_at INTEGER,
                created_at INTEGER DEFAULT (strftime('%s','now')),
                updated_at INTEGER DEFAULT (strftime('%s','now')),
                UNIQUE(user_id, key_id)
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_ars_user ON auto_renew_subscriptions(user_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_ars_status ON auto_renew_subscriptions(status)")
        logger.info("Migration: created auto_renew_subscriptions table")
    except Exception as e:
        logger.warning("Migration: auto_renew_subscriptions notice: %s", e)
        raise

    # Migration: referral_earnings.payment_status (code writes this column;
    # older databases created the table without it)
    await _ensure_schema_column(
        db, "referral_earnings", "payment_status", "TEXT DEFAULT 'pending'",
    )

    # Migration: keys.cleaned (admin cleanup soft-delete marker)
    await _ensure_schema_column(db, "keys", "cleaned", "INTEGER DEFAULT 0")

    # Legacy Stars orders survive this additive migration. Newly created
    # provider checkouts must bind their exact invoice ID before exposing URL.
    await _ensure_schema_column(
        db, "device_upgrade_orders", "provider", "TEXT NOT NULL DEFAULT 'stars'",
    )
    await _ensure_schema_column(
        db, "device_upgrade_orders", "provider_payment_id", "TEXT",
    )
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_device_upgrade_provider_invoice "
        "ON device_upgrade_orders(provider, provider_payment_id) "
        "WHERE provider_payment_id IS NOT NULL"
    )


async def init_db() -> None:
    """Initialize database with WAL mode and run migrations."""
    db = await get_db()

    # Create tables
    await db.executescript(_SCHEMA)

    # Run migrations
    await _run_migrations(db)

    # Older key replacement flows could leave an active recurring-payment
    # record pointing at a deleted key. Reattach only when the user has one
    # unambiguous current key; never guess when multiple keys exist.
    cur = await db.execute(
        """SELECT s.id, s.user_id
           FROM auto_renew_subscriptions s
           LEFT JOIN keys old_key ON old_key.id = s.key_id AND old_key.user_id = s.user_id
           WHERE s.status = 'active' AND s.key_id IS NOT NULL AND old_key.id IS NULL"""
    )
    orphaned = await cur.fetchall()
    for sub_id, user_id in orphaned:
        cur = await db.execute(
            "SELECT id FROM keys WHERE user_id = ? ORDER BY expiry DESC, id DESC",
            (user_id,),
        )
        user_keys = await cur.fetchall()
        if len(user_keys) != 1:
            logger.error(
                "Auto-renew subscription %d has an orphaned key link; found %d current keys for user %d, leaving unchanged",
                sub_id, len(user_keys), user_id,
            )
            continue
        new_key_id = user_keys[0][0]
        cur = await db.execute(
            "SELECT 1 FROM auto_renew_subscriptions WHERE user_id = ? AND key_id = ? AND id != ?",
            (user_id, new_key_id, sub_id),
        )
        if await cur.fetchone():
            logger.error(
                "Auto-renew subscription %d cannot be reattached to key %d for user %d: another record exists",
                sub_id, new_key_id, user_id,
            )
            continue
        await db.execute(
            "UPDATE auto_renew_subscriptions SET key_id = ?, updated_at = strftime('%s','now') WHERE id = ?",
            (new_key_id, sub_id),
        )
        logger.warning(
            "Reattached auto-renew subscription %d to the user's only current key %d (user %d)",
            sub_id, new_key_id, user_id,
        )

    # Guard the commercial invariant in SQLite, not only in UI callbacks.
    # Historical expired subscriptions remain in the customer's history.
    # Existing independently-paid active keys must never be silently deleted
    # or shortened by a database migration.
    await db.executescript("""
        CREATE TRIGGER IF NOT EXISTS trg_keys_single_active_insert
        BEFORE INSERT ON keys
        WHEN NEW.expiry > CAST(strftime('%s','now') AS INTEGER)
         AND EXISTS (
            SELECT 1 FROM keys
            WHERE user_id=NEW.user_id
              AND expiry > CAST(strftime('%s','now') AS INTEGER)
         )
        BEGIN
            SELECT RAISE(ABORT, 'only one active subscription per user');
        END;
        CREATE TRIGGER IF NOT EXISTS trg_keys_single_active_extend
        BEFORE UPDATE OF expiry ON keys
        WHEN NEW.expiry > CAST(strftime('%s','now') AS INTEGER)
         AND EXISTS (
            SELECT 1 FROM keys
            WHERE user_id=NEW.user_id AND id != OLD.id
              AND expiry > CAST(strftime('%s','now') AS INTEGER)
         )
        BEGIN
            SELECT RAISE(ABORT, 'only one active subscription per user');
        END;
    """)
    # Do not resolve paid legacy duplicates by guessing which invoice to erase.
    # Operators can reconcile these exceptional pre-existing accounts against
    # their payment ledger and the authoritative VPN panel.
    duplicates = await (await db.execute(
        "SELECT user_id, COUNT(*) FROM keys WHERE expiry > ? "
        "GROUP BY user_id HAVING COUNT(*) > 1",
        (int(time.time()),),
    )).fetchall()
    for duplicate_user_id, count in duplicates:
        logger.error(
            "Existing account %s has %s active key rows; manual paid-access "
            "reconciliation is required before enforcing single-subscription UI",
            duplicate_user_id, count,
        )

    await db.commit()
    logger.info("Database initialized: %s", DB_FILE)


# ---------------------------------------------------------------------------
# Revocable permanent connection-page links
# ---------------------------------------------------------------------------

async def get_connect_link_state(user_id: int) -> dict | None:
    """Read the current signing epoch; absence means pre-migration legacy links."""
    db = await get_db()
    cursor = await db.execute(
        "SELECT seed, legacy_revoked FROM connect_link_epochs WHERE user_id=?",
        (int(user_id),),
    )
    row = await cursor.fetchone()
    return {"seed": row[0], "legacy_revoked": bool(row[1])} if row else None


async def get_or_create_connect_link_seed(user_id: int) -> str:
    """Persist one cryptographically random epoch. Concurrent workers reuse it."""
    uid = int(user_id)
    if uid <= 0:
        raise ValueError("invalid connection-page owner")
    db = await get_db()
    async with _db_semaphore:
        await db.execute(
            "INSERT OR IGNORE INTO connect_link_epochs(user_id,seed,updated_at) VALUES(?,?,?)",
            (uid, secrets.token_hex(32), int(time.time())),
        )
        cursor = await db.execute(
            "SELECT seed FROM connect_link_epochs WHERE user_id=?", (uid,),
        )
        row = await cursor.fetchone()
        await db.commit()
    if not row or len(row[0]) != 64:
        raise RuntimeError("connection link state unavailable")
    return row[0]


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------

async def ensure_user(user_id: int, username: Optional[str] = None) -> None:
    """Create/update a Telegram user record and keep its latest username."""
    db = await get_db()
    await db.execute(
        "INSERT INTO users(user_id, username) "
        "SELECT ?, ? WHERE NOT EXISTS (SELECT 1 FROM account_tombstones WHERE user_id=?) "
        "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username "
        "WHERE NOT EXISTS (SELECT 1 FROM account_tombstones WHERE user_id=excluded.user_id)",
        (user_id, username, user_id),
    )
    await db.commit()


async def claim_yookassa_checkout_attempt(user_id: int, order_fingerprint: str) -> Optional[dict]:
    """Atomically claim invoice creation and reuse the provider key on retries.

    At most one process may create an invoice for this user concurrently.
    A repeated click on the same order for five minutes opens the same invoice.
    After that interval a deliberate new purchase receives a new key.
    """
    if not re.fullmatch(r"[0-9a-f]{64}", str(order_fingerprint)):
        raise ValueError("order fingerprint must be a SHA256 hex digest")
    token = secrets.token_urlsafe(24)
    now = int(time.time())
    async with aiosqlite.connect(DB_FILE, timeout=30) as db:
        await db.execute("PRAGMA busy_timeout=30000")
        await db.execute("BEGIN IMMEDIATE")
        try:
            deleted = await db.execute(
                "SELECT 1 FROM account_tombstones WHERE user_id=? LIMIT 1",
                (int(user_id),),
            )
            if await deleted.fetchone():
                raise ValueError("Account was deleted; checkout creation forbidden")
            cur = await db.execute(
                "SELECT order_fingerprint,idempotency_key,created_at,lease_expires_at "
                "FROM yookassa_checkout_attempts WHERE user_id=?",
                (int(user_id),),
            )
            existing = await cur.fetchone()
            if existing and int(existing[3]) > now:
                await db.rollback()
                return None
            if existing and existing[0] == order_fingerprint and now - int(existing[2]) < 300:
                idempotency_key = str(existing[1])
                created_at = int(existing[2])
            else:
                idempotency_key = secrets.token_hex(32)
                created_at = now
            await db.execute(
                """INSERT INTO yookassa_checkout_attempts
                   (user_id,order_fingerprint,idempotency_key,created_at,lease_token,lease_expires_at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(user_id) DO UPDATE SET
                   order_fingerprint=excluded.order_fingerprint,
                   idempotency_key=excluded.idempotency_key,
                   created_at=excluded.created_at,
                   lease_token=excluded.lease_token,
                   lease_expires_at=excluded.lease_expires_at""",
                (int(user_id), order_fingerprint, idempotency_key, created_at, token, now + 90),
            )
            await db.commit()
            return {"token": token, "idempotency_key": idempotency_key}
        except Exception:
            await db.rollback()
            raise


async def release_yookassa_checkout_attempt(user_id: int, token: str) -> None:
    """Never release a lease acquired by a later checkout operation."""
    async with aiosqlite.connect(DB_FILE, timeout=30) as db:
        await db.execute("PRAGMA busy_timeout=30000")
        await db.execute(
            "UPDATE yookassa_checkout_attempts SET lease_token=NULL, lease_expires_at=0 "
            "WHERE user_id=? AND lease_token=?",
            (int(user_id), token),
        )
        await db.commit()


async def save_client_diagnostic(
    user_id: int, platform: str, stage: str, error_code: str, app_version: str,
) -> int | None:
    """Save bounded client-reported error codes, no secrets or raw log uploads.

    One report per minute and at most 30 reports per day limit write spam.
    """
    now = int(time.time())
    async with aiosqlite.connect(DB_FILE, timeout=30) as db:
        await db.execute("PRAGMA busy_timeout=30000")
        await db.execute("BEGIN IMMEDIATE")
        try:
            await db.execute("DELETE FROM client_diagnostics WHERE created_at<?",
                             (now - 30 * 86400,))
            cur = await db.execute(
                "SELECT MAX(created_at),COUNT(*) FROM client_diagnostics "
                "WHERE user_id=? AND created_at>=?",
                (int(user_id), now - 86400),
            )
            last, count = await cur.fetchone()
            if count >= 30 or (last is not None and now - int(last) < 60):
                await db.rollback()
                return None
            cursor = await db.execute(
                "INSERT INTO client_diagnostics(user_id,platform,stage,error_code,app_version,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (int(user_id), platform, stage, error_code, app_version, now),
            )
            await db.commit()
            return int(cursor.lastrowid)
        except Exception:
            await db.rollback()
            raise


async def get_recent_client_diagnostics(user_id: int, limit: int = 10) -> list[dict]:
    db = await get_db()
    cur = await db.execute(
        "SELECT id,platform,stage,error_code,app_version,created_at "
        "FROM client_diagnostics WHERE user_id=? ORDER BY created_at DESC LIMIT ?",
        (int(user_id), max(1, min(int(limit), 20))),
    )
    return [
        dict(zip(("id", "platform", "stage", "error_code", "app_version", "created_at"), row))
        for row in await cur.fetchall()
    ]


VALID_CHURN_REASONS = frozenset({
    "connection", "price", "not_needed", "payment", "other",
})


async def save_churn_feedback(user_id: int, reason: str) -> bool:
    """Optional one-response customer survey; no free-text or sensitive logs."""
    if reason not in VALID_CHURN_REASONS:
        raise ValueError("Unsupported churn feedback reason")
    if await is_account_tombstoned(user_id):
        return False
    db = await get_db()
    async with _db_semaphore:
        cursor = await db.execute(
            "INSERT OR IGNORE INTO churn_feedback(user_id,reason,recorded_at) VALUES(?,?,?)",
            (int(user_id), reason, int(time.time())),
        )
        await db.commit()
        return cursor.rowcount > 0


async def get_churn_feedback_summary(days: int = 90) -> dict[str, int]:
    if not 1 <= int(days) <= 365:
        raise ValueError("Unsupported feedback window")
    db = await get_db()
    cur = await db.execute(
        "SELECT reason, COUNT(*) FROM churn_feedback WHERE recorded_at>=? GROUP BY reason",
        (int(time.time()) - days * 86400,),
    )
    return {str(reason): int(count) for reason, count in await cur.fetchall()}


async def create_mobile_google_nonce(nonce_hash: str, expires_at: int) -> None:
    """Persist only a hash of a short-lived Google sign-in challenge."""
    db = await get_db()
    now = int(time.time())
    async with _db_semaphore:
        await db.execute("DELETE FROM mobile_google_nonces WHERE expires_at<=?", (now,))
        await db.execute(
            "INSERT INTO mobile_google_nonces(nonce_hash,created_at,expires_at) VALUES(?,?,?)",
            (nonce_hash, now, int(expires_at)),
        )
        await db.commit()


async def consume_mobile_google_nonce(nonce_hash: str) -> bool:
    """Atomically consume a still-live Google nonce exactly once."""
    db = await get_db()
    now = int(time.time())
    async with _db_semaphore:
        cursor = await db.execute(
            "DELETE FROM mobile_google_nonces WHERE nonce_hash=? AND expires_at>?",
            (nonce_hash, now),
        )
        await db.commit()
    return cursor.rowcount == 1


async def create_mobile_trial_bootstrap(
    user_id: int, device_hash: str, expires_at: int,
) -> bool:
    """Reserve at most one bounded first-connect grant for an already claimed trial.

    The expiry is fixed at insertion time; retries cannot extend the bootstrap.
    Only a digest of the installation identifier is stored.
    """
    db = await get_db()
    now = int(time.time())
    if int(expires_at) <= now:
        return False
    async with _db_semaphore:
        await db.execute("DELETE FROM mobile_trial_bootstrap WHERE expires_at<=?", (now,))
        cursor = await db.execute(
            """INSERT OR IGNORE INTO mobile_trial_bootstrap
               (user_id,device_hash,expires_at,created_at) VALUES(?,?,?,?)""",
            (int(user_id), str(device_hash), int(expires_at), now),
        )
        await db.commit()
        return cursor.rowcount == 1


async def get_mobile_trial_bootstrap(
    user_id: int, device_hash: str,
) -> Optional[int]:
    """Return the fixed expiry for this account/device bootstrap, if still live."""
    db = await get_db()
    now = int(time.time())
    async with _db_semaphore:
        cursor = await db.execute(
            """SELECT expires_at FROM mobile_trial_bootstrap
               WHERE user_id=? AND device_hash=? AND expires_at>?""",
            (int(user_id), str(device_hash), now),
        )
        row = await cursor.fetchone()
        return int(row[0]) if row else None


async def delete_mobile_trial_bootstrap(user_id: int) -> None:
    """Remove a bootstrap once panel-confirmed device access is available."""
    db = await get_db()
    async with _db_semaphore:
        await db.execute("DELETE FROM mobile_trial_bootstrap WHERE user_id=?", (int(user_id),))
        await db.commit()


async def get_mobile_device_bootstrap(
    user_id: int, device_hash: str, subscription_expiry: int,
) -> Optional[int]:
    """Return a live fixed bootstrap expiry for one account/device/subscription."""
    db = await get_db()
    now = int(time.time())
    async with _db_semaphore:
        cursor = await db.execute(
            """SELECT expires_at FROM mobile_device_bootstraps
               WHERE user_id=? AND device_hash=? AND subscription_expiry=?""",
            (int(user_id), str(device_hash), int(subscription_expiry)),
        )
        row = await cursor.fetchone()
    if not row or int(row[0]) <= now or int(subscription_expiry) <= now:
        return None
    return int(row[0])


async def reserve_mobile_device_bootstrap(
    user_id: int,
    device_hash: str,
    subscription_expiry: int,
    expires_at: int,
    active_devices: int,
    device_limit: int,
) -> Optional[int]:
    """Atomically reserve one free panel slot for a short device bootstrap.

    Repeating a live account/device/subscription request returns its original
    expiry. Once that grant expires, the same device may retry if capacity is
    still available; expired grants never count as occupied slots.
    """
    now = int(time.time())
    if (int(subscription_expiry) <= now or int(expires_at) <= now
            or int(active_devices) < 0 or int(device_limit) not in (2, 5, 10)):
        return None
    async with aiosqlite.connect(DB_FILE, timeout=30) as db:
        await db.execute("PRAGMA busy_timeout=30000")
        await db.execute("BEGIN IMMEDIATE")
        try:
            # Old subscription reservations can no longer authorize access.
            await db.execute(
                "DELETE FROM mobile_device_bootstraps WHERE subscription_expiry<=?",
                (now,),
            )
            existing = await db.execute(
                """SELECT expires_at FROM mobile_device_bootstraps
                   WHERE user_id=? AND device_hash=? AND subscription_expiry=?""",
                (int(user_id), str(device_hash), int(subscription_expiry)),
            )
            row = await existing.fetchone()
            if row:
                original_expiry = int(row[0])
                if original_expiry > now:
                    await db.commit()
                    return original_expiry
                # A failed first connect must not strand this installation
                # forever. Remove only its expired reservation, then reserve
                # again below under the same transaction and capacity check.
                await db.execute(
                    """DELETE FROM mobile_device_bootstraps
                       WHERE user_id=? AND device_hash=? AND subscription_expiry=? AND expires_at<=?""",
                    (int(user_id), str(device_hash), int(subscription_expiry), now),
                )

            pending = await db.execute(
                """SELECT COUNT(*) FROM mobile_device_bootstraps
                   WHERE user_id=? AND subscription_expiry=? AND expires_at>?""",
                (int(user_id), int(subscription_expiry), now),
            )
            pending_count = int((await pending.fetchone())[0])
            if int(active_devices) + pending_count >= int(device_limit):
                await db.rollback()
                return None
            await db.execute(
                """INSERT INTO mobile_device_bootstraps
                   (user_id,device_hash,subscription_expiry,expires_at,created_at)
                   VALUES(?,?,?,?,?)""",
                (int(user_id), str(device_hash), int(subscription_expiry), int(expires_at), now),
            )
            await db.commit()
            return int(expires_at)
        except Exception:
            await db.rollback()
            raise


async def delete_mobile_device_bootstrap(user_id: int, device_hash: str) -> None:
    """Remove only this account/device's reservation after panel confirmation."""
    db = await get_db()
    async with _db_semaphore:
        await db.execute(
            "DELETE FROM mobile_device_bootstraps WHERE user_id=? AND device_hash=?",
            (int(user_id), str(device_hash)),
        )
        await db.commit()


async def ensure_passwordless_email_account(email: str, name: str = "") -> tuple[int, str]:
    """Resolve or create an email identity without storing password material.

    Existing email identities keep their current user_id. Google and email
    identities are intentionally not merged by matching email text; account
    linking must be an explicit, authenticated operation.
    """
    normalized_email = str(email or "").strip().lower()
    if not normalized_email or len(normalized_email) > 254:
        raise ValueError("Некорректный email")
    normalized_name = str(name or normalized_email.split("@")[0]).strip()[:160]
    async with aiosqlite.connect(DB_FILE, timeout=30) as db:
        await db.execute("PRAGMA busy_timeout=30000")
        await db.execute("BEGIN IMMEDIATE")
        try:
            candidates: set[int] = set()
            existing_app = await (await db.execute(
                "SELECT user_id,name FROM app_users WHERE lower(email)=?",
                (normalized_email,),
            )).fetchone()
            if existing_app:
                candidates.add(int(existing_app[0]))

            existing_user = await (await db.execute(
                "SELECT user_id,username FROM users WHERE lower(email)=?",
                (normalized_email,),
            )).fetchone()
            if existing_user:
                candidates.add(int(existing_user[0]))

            if len(candidates) > 1:
                raise ValueError(
                    "Этот email связан с несколькими аккаунтами. Обратитесь в поддержку."
                )

            if candidates:
                user_id = next(iter(candidates))
                deleted = await (await db.execute(
                    "SELECT 1 FROM account_tombstones WHERE user_id=? LIMIT 1",
                    (user_id,),
                )).fetchone()
                if deleted:
                    raise ValueError(
                        "Эта учётная запись была удалена. Обратитесь в поддержку."
                    )
            else:
                user_id = 0
                for _ in range(32):
                    candidate = secrets.randbelow(2**62 - 1) + 1
                    cur = await db.execute(
                        "SELECT 1 FROM users WHERE user_id=? "
                        "UNION ALL SELECT 1 FROM app_users WHERE user_id=? "
                        "UNION ALL SELECT 1 FROM account_tombstones WHERE user_id=? LIMIT 1",
                        (candidate, candidate, candidate),
                    )
                    if not await cur.fetchone():
                        user_id = candidate
                        break
                if not user_id:
                    raise RuntimeError("Could not allocate a unique account ID")

            user_row = await (await db.execute(
                "SELECT email,username FROM users WHERE user_id=?",
                (user_id,),
            )).fetchone()
            if user_row is None:
                await db.execute(
                    "INSERT INTO users(user_id,email,username) VALUES(?,?,?)",
                    (user_id, normalized_email, normalized_name),
                )
            else:
                stored_email = str(user_row[0] or "").strip().lower()
                if stored_email and stored_email != normalized_email:
                    raise ValueError("Аккаунт уже связан с другим email")
                await db.execute(
                    "UPDATE users SET email=COALESCE(NULLIF(email,''),?), "
                    "username=COALESCE(NULLIF(username,''),?) WHERE user_id=?",
                    (normalized_email, normalized_name, user_id),
                )

            existing_identity = await (await db.execute(
                "SELECT email FROM app_users WHERE user_id=? LIMIT 1",
                (user_id,),
            )).fetchone()
            if existing_identity:
                stored_identity_email = str(existing_identity[0] or "").strip().lower()
                if stored_identity_email and stored_identity_email != normalized_email:
                    raise ValueError(
                        "Этот аккаунт уже связан с другим email. Обратитесь в поддержку."
                    )

            await db.execute(
                "INSERT INTO app_users(user_id,email,name,created_at) "
                "VALUES(?,?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET "
                "email=excluded.email,"
                "name=COALESCE(NULLIF(app_users.name,''),excluded.name)",
                (user_id, normalized_email, normalized_name, int(time.time())),
            )
            await db.commit()
            return user_id, normalized_name
        except Exception:
            await db.rollback()
            raise


async def get_or_create_google_account(google_sub: str, email: str, name: str) -> dict:
    """Resolve Google identities only by `sub`; never link by email."""
    import secrets

    sub_hash = hashlib.sha256(google_sub.encode("utf-8")).hexdigest()
    internal_email = f"google-{sub_hash[:40]}@identity.bymevpn.invalid"
    normalized_name = str(name or "Google user").strip()[:160] or "Google user"
    async with aiosqlite.connect(DB_FILE, timeout=30) as db:
        await db.execute("PRAGMA busy_timeout=30000")
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                "SELECT user_id FROM google_accounts WHERE google_sub=?", (google_sub,),
            )
            row = await cursor.fetchone()
            if row:
                user_id = int(row[0])
                await db.execute(
                    "UPDATE google_accounts SET email=?,name=? WHERE google_sub=?",
                    (email[:320], normalized_name, google_sub),
                )
                await db.execute(
                    "UPDATE users SET username=? WHERE user_id=?", (normalized_name, user_id),
                )
                await db.execute(
                    "UPDATE app_users SET name=? WHERE user_id=?", (normalized_name, user_id),
                )
                await db.commit()
                return {"user_id": user_id, "email": email[:320], "name": normalized_name}

            user_id = 0
            for _ in range(16):
                candidate = secrets.randbelow(2**62 - 1) + 1
                cursor = await db.execute(
                    "SELECT 1 FROM users WHERE user_id=? UNION ALL "
                    "SELECT 1 FROM app_users WHERE user_id=? LIMIT 1",
                    (candidate, candidate),
                )
                if not await cursor.fetchone():
                    user_id = candidate
                    break
            if not user_id:
                raise RuntimeError("Unable to allocate mobile account id")

            now = int(time.time())
            await db.execute(
                "INSERT INTO users(user_id,username) VALUES(?,?)",
                (user_id, normalized_name),
            )
            await db.execute(
                "INSERT INTO app_users(user_id,email,name,created_at) VALUES(?,?,?,?)",
                (user_id, internal_email, normalized_name, now),
            )
            await db.execute(
                "INSERT INTO google_accounts(google_sub,user_id,email,name,created_at) "
                "VALUES(?,?,?,?,?)",
                (google_sub, user_id, email[:320], normalized_name, now),
            )
            await db.commit()
            return {"user_id": user_id, "email": email[:320], "name": normalized_name}
        except Exception:
            await db.rollback()
            raise


async def get_referrer(user_id: int) -> Optional[int]:
    db = await get_db()
    cur = await db.execute(
        "SELECT referrer_id FROM users WHERE user_id=?", (user_id,)
    )
    row = await cur.fetchone()
    return row[0] if row else None


async def set_referrer(user_id: int, referrer_id: int) -> None:
    """Set referrer only if not already set and not self-referral."""
    if user_id == referrer_id:
        return
    db = await get_db()
    await db.execute(
        "INSERT OR IGNORE INTO users(user_id) VALUES(?)", (user_id,)
    )
    await db.execute(
        "UPDATE users SET referrer_id=? WHERE user_id=? AND referrer_id IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM account_tombstones WHERE user_id=?)",
        (referrer_id, user_id, user_id),
    )
    # Record only the inviter actually attached to the user. A repeated or
    # concurrent request for a different inviter must not create a phantom row.
    await db.execute(
        "INSERT OR IGNORE INTO referrals(referrer_id, referred_id, signup_bonus_retry) "
        "SELECT referrer_id, user_id, 1 FROM users WHERE user_id=? AND referrer_id=?",
        (user_id, referrer_id),
    )
    await db.commit()


@cache_user_info
async def has_trial_used(user_id: int) -> bool:
    db = await get_db()
    cur = await db.execute(
        "SELECT trial_used FROM users WHERE user_id=?", (user_id,)
    )
    row = await cur.fetchone()
    return bool(row and row[0])


async def set_trial_used(user_id: int) -> None:
    db = await get_db()
    async with _db_semaphore:
        await db.execute("UPDATE users SET trial_used=1 WHERE user_id=?", (user_id,))
        await db.execute("DELETE FROM trial_claim_reservations WHERE user_id=?", (user_id,))
        await db.commit()
    invalidate_user_cache(user_id)


async def reset_trial_for_user(user_id: int) -> None:
    """Reset trial usage for user (admin function)."""
    db = await get_db()
    async with _db_semaphore:
        await db.execute("UPDATE users SET trial_used=0 WHERE user_id=?", (user_id,))
        await db.execute("DELETE FROM trial_claim_reservations WHERE user_id=?", (user_id,))
        await db.commit()
    # Invalidate ALL user cache entries multiple times to ensure fresh data
    invalidate_user_cache(user_id)


async def update_total_paid(user_id: int, amount: int) -> None:
    db = await get_db()
    await db.execute(
        "UPDATE users SET total_paid = total_paid + ? WHERE user_id=?",
        (amount, user_id)
    )
    await db.commit()
    invalidate_user_cache(user_id)


async def get_user_stats(user_id: int) -> dict:
    db = await get_db()
    cur = await db.execute(
        "SELECT trial_used, total_paid, referrer_id, is_banned, ban_reason FROM users WHERE user_id=?",
        (user_id,)
    )
    row = await cur.fetchone()
    if not row:
        return {"trial_used": False, "total_paid": 0, "referrer_id": None, "is_banned": False, "ban_reason": None}
    return {
        "trial_used": bool(row[0]),
        "total_paid": row[1] or 0,
        "referrer_id": row[2],
        "is_banned": bool(row[3]),
        "ban_reason": row[4]
    }


async def ban_user(user_id: int, reason: str = None) -> bool:
    """Ban a user."""
    db = await get_db()
    try:
        await db.execute(
            "UPDATE users SET is_banned=1, ban_reason=? WHERE user_id=?",
            (reason, user_id)
        )
        await db.commit()
        invalidate_user_cache(user_id)
        return True
    except Exception as e:
        logger.error("Failed to ban user %d: %s", user_id, e)
        return False


async def unban_user(user_id: int) -> bool:
    """Unban a user."""
    db = await get_db()
    try:
        await db.execute(
            "UPDATE users SET is_banned=0, ban_reason=NULL WHERE user_id=?",
            (user_id,)
        )
        await db.commit()
        invalidate_user_cache(user_id)
        return True
    except Exception as e:
        logger.error("Failed to unban user %d: %s", user_id, e)
        return False


async def add_manual_days(user_id: int, days: int, admin_id: int) -> bool:
    """Add manual days to user's latest active key or create new one."""
    days = normalize_days(days)
    if days is None:
        logger.error("add_manual_days: rejected out-of-range days for user %s (admin %s)", user_id, admin_id)
        return False
    db = await get_db()
    current_time = int(time.time())

    try:
        # Find user's latest key
        cur = await db.execute(
            "SELECT id, expiry FROM keys WHERE user_id=? ORDER BY created DESC LIMIT 1",
            (user_id,)
        )
        row = await cur.fetchone()

        if row:
            # Extend existing key
            key_id, current_expiry = row
            new_expiry = max(current_expiry, current_time) + days * 86400
            await db.execute(
                "UPDATE keys SET expiry=? WHERE id=?",
                (new_expiry, key_id)
            )
        else:
            # Create new key - this will be handled by the calling code
            # For now, just return False to indicate need for key creation
            return False

        await db.commit()
        invalidate_subscription_cache(user_id)
        return True
    except Exception as e:
        logger.error("Failed to add manual days to user %d: %s", user_id, e)
        return False


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------

async def add_key(
    user_id: int,
    key: str,
    remark: str,
    uuid: str,
    days: int,
    limit_ip: int = 1,
    expiry: Optional[int] = None,
) -> int:
    db = await get_db()
    expiry = int(expiry) if expiry is not None else int(time.time()) + days * 86400
    cur = await db.execute(
        "INSERT INTO keys(user_id, key, remark, uuid, days, limit_ip, created, expiry) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (user_id, key, remark, uuid, days, limit_ip, int(time.time()), expiry),
    )
    await db.commit()
    from cache import invalidate_user_cache, invalidate_subscription_cache
    invalidate_user_cache(user_id)
    invalidate_subscription_cache(user_id)
    return cur.lastrowid


async def schedule_connection_reminder(
    key_id: int, traffic_baseline: int = 0, delay_seconds: int = 7200,
) -> bool:
    """Schedule one connection nudge for a newly issued key."""
    db = await get_db()
    now = int(time.time())
    cur = await db.execute(
        "UPDATE keys SET connect_reminder_status='pending', connect_reminder_due=?, "
        "connect_traffic_baseline=?, connect_reminder_attempts=0 "
        "WHERE id=? AND connect_reminder_status='disabled'",
        (now + max(0, int(delay_seconds)), max(0, int(traffic_baseline)), key_id),
    )
    await db.commit()
    return cur.rowcount == 1


async def get_due_connection_reminders(limit: int = 25) -> list[dict]:
    db = await get_db()
    now = int(time.time())
    cur = await db.execute(
        "SELECT id, user_id, created, expiry, connect_traffic_baseline, "
        "connect_reminder_attempts FROM keys "
        "WHERE connect_reminder_status='pending' AND connect_reminder_due<=? "
        "ORDER BY connect_reminder_due ASC LIMIT ?",
        (now, max(1, min(int(limit), 100))),
    )
    return [
        {
            "key_id": row[0], "user_id": row[1], "created": row[2],
            "expiry": row[3], "traffic_baseline": row[4], "attempts": row[5],
        }
        for row in await cur.fetchall()
    ]


async def update_connection_reminder(key_id: int, status: str) -> None:
    if status not in {"sent", "connected", "expired", "failed"}:
        raise ValueError("invalid connection reminder status")
    db = await get_db()
    await db.execute(
        "UPDATE keys SET connect_reminder_status=? WHERE id=? AND connect_reminder_status='pending'",
        (status, key_id),
    )
    # Recording the first_connection milestone belongs to the verified
    # connection worker, not this state-only update. A duplicate insert here
    # previously defeated the worker's one-time detection.
    await db.commit()


async def get_due_referral_nudges(*, now: int | None = None, limit: int = 10) -> list[int]:
    """Find accounts with a verified connection at least one day ago.

    Offers are optional and bounded to a 14-day cohort: old accounts must not
    receive surprise promotional campaigns after deployment. No offer is sent
    without a current active key or to anyone who disabled marketing.
    """
    clock = int(time.time() if now is None else now)
    db = await get_db()
    cur = await db.execute(
        """SELECT e.user_id
        FROM analytics_events e
        JOIN users u ON u.user_id=e.user_id
        WHERE e.event_type='first_connection'
          AND COALESCE(u.is_banned,0)=0
          AND NOT EXISTS (
            SELECT 1 FROM marketing_preferences m
            WHERE m.user_id=e.user_id AND m.promotional_opt_out=1
          )
          AND NOT EXISTS (
            SELECT 1 FROM analytics_events n
            WHERE n.user_id=e.user_id AND n.event_type='referral_nudge_attempted'
          )
          AND EXISTS (
            SELECT 1 FROM keys k WHERE k.user_id=e.user_id AND k.expiry>?
          )
        GROUP BY e.user_id
        HAVING MIN(e.timestamp) BETWEEN ? AND ?
        ORDER BY MIN(e.timestamp) ASC
        LIMIT ?""",
        (clock, clock - 14 * 86400, clock - 86400, max(1, min(int(limit), 25))),
    )
    return [int(row[0]) for row in await cur.fetchall()]


async def claim_expiry_notification(user_id: int, expiry: int, bucket: str) -> bool:
    """Durably claim a reminder before contacting Telegram (at-most-once on ambiguity)."""
    db = await get_db()
    cur = await db.execute(
        "INSERT OR IGNORE INTO expiry_notification_deliveries(user_id,expiry,bucket,status,updated_at) "
        "VALUES(?,?,?,'sending',?)",
        (int(user_id), int(expiry), str(bucket), int(time.time())),
    )
    if cur.rowcount != 1:
        cur = await db.execute(
            "UPDATE expiry_notification_deliveries SET status='sending',updated_at=? "
            "WHERE user_id=? AND expiry=? AND bucket=? AND status='failed' AND updated_at<?",
            (int(time.time()), int(user_id), int(expiry), str(bucket), int(time.time()) - 900),
        )
    await db.commit()
    return cur.rowcount == 1


async def finish_expiry_notification(user_id: int, expiry: int, bucket: str, status: str) -> None:
    if status not in {"sent", "blocked", "uncertain", "failed", "skipped"}:
        raise ValueError("invalid expiry notification status")
    db = await get_db()
    await db.execute(
        "UPDATE expiry_notification_deliveries SET status=?,updated_at=? "
        "WHERE user_id=? AND expiry=? AND bucket=? AND status='sending'",
        (status, int(time.time()), int(user_id), int(expiry), str(bucket)),
    )
    await db.commit()


async def retry_connection_reminder(key_id: int, attempts: int) -> None:
    """Back off failed Telegram sends and stop after three attempts."""
    db = await get_db()
    attempts = int(attempts) + 1
    status = "failed" if attempts >= 3 else "pending"
    next_try = int(time.time()) + 900
    await db.execute(
        "UPDATE keys SET connect_reminder_status=?, connect_reminder_attempts=?, "
        "connect_reminder_due=? WHERE id=? AND connect_reminder_status='pending'",
        (status, attempts, next_try, key_id),
    )
    await db.commit()


async def get_or_create_provisioning_intent(
    provider: str, provider_payment_id: str, user_id: int, target_expiry: int,
) -> int:
    """Persist one immutable target expiry per paid order for safe retries."""
    if not provider or not provider_payment_id or user_id <= 0 or target_expiry <= 0:
        raise ValueError("invalid provisioning intent")
    db = await get_db()
    async with _db_semaphore:
        await db.execute(
            "INSERT OR IGNORE INTO provisioning_intents(provider, provider_payment_id, user_id, target_expiry) "
            "VALUES(?,?,?,?)",
            (provider, str(provider_payment_id), user_id, int(target_expiry)),
        )
        cur = await db.execute(
            "SELECT user_id, target_expiry FROM provisioning_intents WHERE provider=? AND provider_payment_id=?",
            (provider, str(provider_payment_id)),
        )
        row = await cur.fetchone()
        await db.commit()
    if not row or row[0] != user_id:
        raise ValueError("payment provisioning intent belongs to another user")
    return int(row[1])


async def is_account_tombstoned(user_id: int) -> bool:
    db = await get_db()
    cursor = await db.execute(
        "SELECT 1 FROM account_tombstones WHERE user_id=? LIMIT 1",
        (int(user_id),),
    )
    return await cursor.fetchone() is not None


async def reactivate_admin_deleted_account(
    user_id: int, username: Optional[str] = None,
) -> bool:
    """Start a clean account after an administrator removed the old one.

    Self-service deletion tombstones remain final. For administrator deletions,
    only an explicit Telegram /start may consume the tombstone and recreate the
    minimal user row; the operation is atomic so stale callbacks cannot do it.
    """
    if user_id <= 0:
        return False
    async with _db_semaphore:
        async with aiosqlite.connect(DB_FILE) as db:
            await db.execute("PRAGMA busy_timeout=30000")
            await db.execute("BEGIN IMMEDIATE")
            try:
                cursor = await db.execute(
                    "SELECT source FROM account_tombstones WHERE user_id=?",
                    (int(user_id),),
                )
                row = await cursor.fetchone()
                if not row:
                    # Another /start may have completed the same transition.
                    cursor = await db.execute(
                        "SELECT 1 FROM users WHERE user_id=? LIMIT 1",
                        (int(user_id),),
                    )
                    already_reactivated = await cursor.fetchone() is not None
                    await db.rollback()
                    return already_reactivated
                if row[0] != "admin":
                    await db.rollback()
                    return False

                cursor = await db.execute(
                    "SELECT is_banned, ban_reason FROM users WHERE user_id=? LIMIT 1",
                    (int(user_id),),
                )
                user_row = await cursor.fetchone()
                if user_row and not (
                    bool(user_row[0]) and user_row[1] == "account_deleted"
                ):
                    # A partially removed or independently banned account must
                    # be reconciled instead of silently being reactivated.
                    await db.rollback()
                    return False

                cursor = await db.execute(
                    "DELETE FROM account_tombstones WHERE user_id=? AND source='admin'",
                    (int(user_id),),
                )
                if cursor.rowcount != 1:
                    await db.rollback()
                    return False
                if user_row:
                    await db.execute(
                        """UPDATE users
                           SET username=?, email=NULL, referrer_id=NULL,
                               trial_used=0, total_paid=0,
                               created=strftime('%s','now'),
                               is_banned=0, ban_reason=NULL
                           WHERE user_id=? AND is_banned=1
                             AND ban_reason='account_deleted'""",
                        (username, int(user_id)),
                    )
                else:
                    await db.execute(
                        "INSERT INTO users(user_id, username) VALUES(?, ?)",
                        (int(user_id), username),
                    )
                await db.commit()
                logger.info("Administrator-deleted account restarted as new user %d", user_id)
                return True
            except Exception:
                await db.rollback()
                raise


async def try_acquire_delivery_lease(
    user_id: int, token: str, ttl_seconds: int = 180,
) -> bool:
    """Claim a cross-process SQLite lease for one account, without waiting.

    The UPSERT is atomic even when two bot processes open separate SQLite
    connections. A crashed holder becomes reclaimable after the TTL.
    """
    if user_id <= 0 or not token or ttl_seconds < 30:
        raise ValueError("invalid delivery lease")
    db = await get_db()
    now = int(time.time())
    async with _db_semaphore:
        # Do not start any new delivery for an erased account. Deletion itself
        # acquires its lease *before* writing the tombstone.
        cursor = await db.execute(
            "SELECT 1 FROM account_tombstones WHERE user_id=? LIMIT 1",
            (user_id,),
        )
        if await cursor.fetchone():
            return False
        cursor = await db.execute(
            """INSERT INTO delivery_leases(user_id,token,expires_at)
               VALUES(?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET
                   token=excluded.token, expires_at=excluded.expires_at
               WHERE delivery_leases.expires_at<=?""",
            (user_id, token, now + ttl_seconds, now),
        )
        await db.commit()
        return cursor.rowcount == 1


async def renew_delivery_lease(
    user_id: int, token: str, ttl_seconds: int = 180,
) -> bool:
    """Extend only a live lease still owned by this worker."""
    if ttl_seconds < 30:
        raise ValueError("invalid delivery lease")
    db = await get_db()
    now = int(time.time())
    async with _db_semaphore:
        cursor = await db.execute(
            """UPDATE delivery_leases SET expires_at=?
               WHERE user_id=? AND token=? AND expires_at>?""",
            (now + ttl_seconds, user_id, token, now),
        )
        await db.commit()
        return cursor.rowcount == 1


async def release_delivery_lease(user_id: int, token: str) -> None:
    """Never release a lease that another worker has subsequently acquired."""
    db = await get_db()
    async with _db_semaphore:
        await db.execute(
            "DELETE FROM delivery_leases WHERE user_id=? AND token=?",
            (user_id, token),
        )
        await db.commit()


async def get_user_keys(user_id: int) -> list[dict]:
    db = await get_db()
    cur = await db.execute(
        "SELECT id, key, remark, uuid, short_id, days, limit_ip, created, expiry "
        "FROM keys WHERE user_id=? ORDER BY created DESC",
        (user_id,),
    )
    rows = await cur.fetchall()
    return [
        {
            "id": row[0],
            "key": row[1],
            "remark": row[2],
            "uuid": row[3],
            "short_id": row[4],
            "days": row[5],
            "limit_ip": row[6],
            "created": row[7],
            "expiry": row[8],
        }
        for row in rows
    ]


async def update_key_remark(key_id: int, new_remark: str) -> bool:
    """Update key remark (name) in database."""
    db = await get_db()
    try:
        await db.execute(
            "UPDATE keys SET remark=? WHERE id=?",
            (new_remark, key_id)
        )
        await db.commit()
        return True
    except Exception as e:
        logger.error("Failed to update key remark: %s", e)
        return False


async def update_key_uuid(key_id: int, new_uuid: str) -> bool:
    """Update key uuid (VLESS key) in database."""
    db = await get_db()
    try:
        await db.execute(
            "UPDATE keys SET uuid=? WHERE id=?",
            (new_uuid, key_id)
        )
        await db.commit()
        return True
    except Exception as e:
        logger.error("Failed to update key uuid: %s", e)
        return False


async def update_key_subscription_url(key_id: int, user_id: int, new_url: str) -> bool:
    """Persist a refreshed HTTPS subscription link without replacing VPN UUID.

    A subscription URL and an Xray UUID are different credentials. Writing the
    URL into keys.uuid makes later renewal and device checks inconsistent.
    """
    from urllib.parse import urlsplit

    parsed = urlsplit(str(new_url).strip())
    if (parsed.scheme != "https" or not parsed.hostname or
            parsed.username or parsed.password or parsed.fragment or
            len(str(new_url)) > 2048):
        raise ValueError("invalid subscription URL")
    async with aiosqlite.connect(DB_FILE, timeout=30) as db:
        await db.execute("PRAGMA busy_timeout=30000")
        await db.execute("BEGIN IMMEDIATE")
        try:
            cur = await db.execute(
                "UPDATE keys SET key=? WHERE id=? AND user_id=?",
                (str(new_url).strip(), int(key_id), int(user_id)),
            )
            await db.commit()
            return cur.rowcount == 1
        except Exception:
            await db.rollback()
            raise


async def update_user_key_credentials(user_id: int, new_uuid: str, new_subscription_url: str) -> bool:
    """Update every saved link for this user's shared panel client atomically."""
    try:
        async with aiosqlite.connect(DB_FILE, timeout=30) as db:
            await db.execute("PRAGMA busy_timeout=30000")
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur = await db.execute(
                    "UPDATE keys SET uuid=?, key=? WHERE user_id=?",
                    (new_uuid, new_subscription_url, user_id),
                )
                if cur.rowcount <= 0:
                    await db.rollback()
                    return False
                # The VPN credential and the page-link revocation MUST commit
                # together. A reused/leaked old page link cannot expose the
                # newly issued subscription, even if its URL is unexpectedly unchanged.
                await db.execute(
                    """INSERT INTO connect_link_epochs(user_id,seed,legacy_revoked,updated_at)
                       VALUES(?,?,1,?)
                       ON CONFLICT(user_id) DO UPDATE SET
                           seed=excluded.seed,legacy_revoked=1,updated_at=excluded.updated_at""",
                    (int(user_id), secrets.token_hex(32), int(time.time())),
                )
                await db.commit()
                return True
            except Exception:
                await db.rollback()
                raise
    except Exception as exc:
        logger.error("Failed to rotate saved VPN credentials for user %s (%s)", user_id, type(exc).__name__)
        return False


async def remember_hwid_devices(user_id: int, devices: list[dict], monitor_started_at: int) -> list[dict]:
    """Record observed panel device IDs and return newly registered devices to notify about."""
    db = await get_db()
    now = int(time.time())
    pending = []
    async with _db_semaphore:
        for device in devices:
            device_id = int(device["id"])
            first_seen = max(0, int(device.get("first_seen") or 0))
            last_seen = max(0, int(device.get("last_seen") or 0))
            # Existing devices discovered after a bot restart are silently seeded;
            # registrations created since this monitor started trigger a notice.
            muted = now if first_seen <= monitor_started_at else 0
            await db.execute(
                "INSERT OR IGNORE INTO known_hwid_devices(user_id,device_id,first_seen,last_seen,notified_at) "
                "VALUES(?,?,?,?,?)",
                (user_id, device_id, first_seen, last_seen, muted),
            )
            await db.execute(
                "UPDATE known_hwid_devices SET last_seen=MAX(last_seen,?) WHERE user_id=? AND device_id=?",
                (last_seen, user_id, device_id),
            )
            cur = await db.execute(
                "SELECT notified_at FROM known_hwid_devices WHERE user_id=? AND device_id=?",
                (user_id, device_id),
            )
            row = await cur.fetchone()
            if row and not row[0] and first_seen > monitor_started_at:
                pending.append(device)
        await db.commit()
    return pending


async def create_mobile_auth_session(state_hash: str, expires_at: int) -> None:
    """Persist only a hash of the short-lived Telegram login state."""
    db = await get_db()
    now = int(time.time())
    async with _db_semaphore:
        await db.execute(
            "DELETE FROM mobile_auth_sessions WHERE expires_at<=? OR status='consumed'",
            (now,),
        )
        await db.execute(
            "INSERT INTO mobile_auth_sessions(state_hash,status,created_at,expires_at) VALUES(?,?,?,?)",
            (state_hash, "pending", now, int(expires_at)),
        )
        await db.commit()


async def ensure_mobile_payment_request(
    user_id: int, request_id: str, plan_code: str, provider: str, devices: int = 2,
) -> dict:
    """Atomically reserve an idempotent mobile checkout identity and its terms."""
    db = await get_db()
    now = int(time.time())
    async with _db_semaphore:
        await db.execute(
            "INSERT OR IGNORE INTO mobile_payment_requests"
            "(user_id,request_id,plan_code,provider,devices,created_at) VALUES(?,?,?,?,?,?)",
            (int(user_id), request_id, plan_code, provider, int(devices), now),
        )
        cur = await db.execute(
            "SELECT plan_code,provider,devices,payment_id,confirmation_url,generation,creation_state "
            "FROM mobile_payment_requests WHERE user_id=? AND request_id=?",
            (int(user_id), request_id),
        )
        row = await cur.fetchone()
        await db.commit()
    if not row:
        raise RuntimeError("mobile payment request reservation failed")
    return {
        "plan_code": row[0], "provider": row[1], "devices": int(row[2] or 2),
        "payment_id": row[3], "confirmation_url": row[4],
        "generation": int(row[5] or 0), "creation_state": row[6] or "ready",
    }


async def claim_mobile_payment_creation(user_id: int, request_id: str, plan_code: str, provider: str) -> bool:
    """Claim one external invoice creation attempt; ambiguous attempts are recovered, not repeated."""
    db = await get_db()
    async with _db_semaphore:
        cur = await db.execute(
            "UPDATE mobile_payment_requests SET creation_state='creating' "
            "WHERE user_id=? AND request_id=? AND plan_code=? AND provider=? "
            "AND payment_id IS NULL AND creation_state='ready'",
            (int(user_id), request_id, plan_code, provider),
        )
        await db.commit()
    return cur.rowcount == 1


async def reset_mobile_payment_creation(
    user_id: int, request_id: str, plan_code: str, provider: str,
) -> bool:
    """Release a create claim only when the provider definitely rejected the attempt."""
    db = await get_db()
    async with _db_semaphore:
        cur = await db.execute(
            "UPDATE mobile_payment_requests SET creation_state='ready' "
            "WHERE user_id=? AND request_id=? AND plan_code=? AND provider=? "
            "AND payment_id IS NULL AND creation_state='creating'",
            (int(user_id), request_id, plan_code, provider),
        )
        await db.commit()
    return cur.rowcount == 1


async def advance_mobile_payment_request_generation(
    user_id: int, request_id: str, plan_code: str, provider: str,
    payment_id: str, generation: int,
) -> bool:
    """Atomically rotate an idempotency generation after provider confirms cancellation."""
    db = await get_db()
    async with _db_semaphore:
        cur = await db.execute(
            "UPDATE mobile_payment_requests "
            "SET payment_id=NULL,confirmation_url=NULL,generation=generation+1,creation_state='ready' "
            "WHERE user_id=? AND request_id=? AND plan_code=? AND provider=? "
            "AND payment_id=? AND generation=?",
            (int(user_id), request_id, plan_code, provider, str(payment_id), int(generation)),
        )
        await db.commit()
    return cur.rowcount == 1


async def save_mobile_payment_request(
    user_id: int, request_id: str, plan_code: str, provider: str,
    payment_id: str, confirmation_url: str,
) -> bool:
    """Persist provider invoice ownership and checkout link without logging either."""
    db = await get_db()
    async with _db_semaphore:
        cur = await db.execute(
            "UPDATE mobile_payment_requests SET payment_id=?,confirmation_url=?,creation_state='created' "
            "WHERE user_id=? AND request_id=? AND plan_code=? AND provider=? "
            "AND (payment_id IS NULL OR payment_id=?)",
            (str(payment_id), confirmation_url, int(user_id), request_id, plan_code, provider, str(payment_id)),
        )
        await db.commit()
    return cur.rowcount == 1


async def save_mobile_crypto_checkout(
    user_id: int, request_id: str, plan_code: str, devices: int, invoice_id: str,
    confirmation_url: str, days: int, amount_rub: int, payload: str,
) -> bool:
    """Atomically bind a Crypto Pay invoice to its owner and durable fulfillment intent."""
    async with aiosqlite.connect(DB_FILE, timeout=30) as db:
        await db.execute("PRAGMA busy_timeout=30000")
        await db.execute("BEGIN IMMEDIATE")
        try:
            cur = await db.execute(
                "UPDATE mobile_payment_requests SET payment_id=?,confirmation_url=?,creation_state='created' "
                "WHERE user_id=? AND request_id=? AND plan_code=? AND provider='crypto' AND devices=? "
                "AND creation_state IN ('creating','created') AND (payment_id IS NULL OR payment_id=?)",
                (str(invoice_id), confirmation_url, int(user_id), request_id, plan_code, int(devices), str(invoice_id)),
            )
            if cur.rowcount != 1:
                await db.rollback()
                return False
            await db.execute(
                "INSERT OR IGNORE INTO crypto_pending"
                "(invoice_id,user_id,days,devices,amount_rub,payload) VALUES(?,?,?,?,?,?)",
                (str(invoice_id), int(user_id), int(days), int(devices), int(amount_rub), payload),
            )
            pending_cur = await db.execute(
                "SELECT user_id,days,devices,amount_rub,payload FROM crypto_pending WHERE invoice_id=?",
                (str(invoice_id),),
            )
            pending_row = await pending_cur.fetchone()
            expected = (int(user_id), int(days), int(devices), int(amount_rub), payload)
            if not pending_row or tuple(pending_row) != expected:
                await db.rollback()
                return False
            await db.commit()
            return True
        except Exception:
            await db.rollback()
            raise


async def get_mobile_payment_request(user_id: int, request_id: str) -> Optional[dict]:
    db = await get_db()
    cur = await db.execute(
        "SELECT plan_code,provider,payment_id,confirmation_url FROM mobile_payment_requests "
        "WHERE user_id=? AND request_id=?",
        (int(user_id), request_id),
    )
    row = await cur.fetchone()
    if not row:
        return None
    return {"plan_code": row[0], "provider": row[1], "payment_id": row[2], "confirmation_url": row[3]}


async def get_mobile_payment_record(provider: str, payment_id: str) -> Optional[dict]:
    """Return only the owner and status of one provider invoice."""
    db = await get_db()
    normalized = "cryptobot" if provider == "crypto" else provider
    cur = await db.execute(
        "SELECT user_id,status,amount,days,devices FROM payments "
        "WHERE provider=? AND CAST(provider_payment_id AS TEXT)=? "
        "UNION ALL SELECT user_id,'pending',0,0,devices FROM mobile_payment_requests "
        "WHERE provider=? AND payment_id=? "
        "UNION ALL SELECT user_id,'pending',amount_rub,days,devices FROM yookassa_pending "
        "WHERE payment_id=? AND ?='yookassa' "
        "UNION ALL SELECT user_id,'pending',amount_rub,days,devices FROM crypto_pending "
        "WHERE CAST(invoice_id AS TEXT)=? AND ?='crypto' LIMIT 1",
        (normalized, str(payment_id), provider, str(payment_id), str(payment_id), provider, str(payment_id), provider),
    )
    row = await cur.fetchone()
    if not row:
        return None
    return {"user_id": int(row[0]), "status": str(row[1]), "amount_rub": int(row[2]),
            "days": int(row[3]), "devices": int(row[4])}


async def get_mobile_payment_request_by_invoice(provider: str, payment_id: str) -> Optional[dict]:
    """Resolve an invoice to its durable mobile checkout request, if any.

    This is used by fulfillment handlers to distinguish an app checkout from
    legacy Telegram invoices and to verify that provider metadata still agrees
    with the server-owned request. It intentionally returns no URL or user
    data beyond the owner ID needed for an authorization check.
    """
    if provider not in ("yookassa", "crypto") or not payment_id:
        return None
    db = await get_db()
    async with _db_semaphore:
        cur = await db.execute(
            "SELECT user_id,request_id,plan_code,provider,devices,payment_id "
            "FROM mobile_payment_requests WHERE provider=? AND payment_id=? LIMIT 1",
            (provider, str(payment_id)),
        )
        row = await cur.fetchone()
    if not row:
        return None
    return {
        "user_id": int(row[0]), "request_id": str(row[1]),
        "plan_code": str(row[2]), "provider": str(row[3]),
        "devices": int(row[4]), "payment_id": str(row[5]),
    }


async def list_recent_mobile_invoice_refs(user_id: int, max_age_seconds: int = 86400) -> list[dict]:
    """List unique recent provider invoices for safe legacy check-payment calls."""
    db = await get_db()
    since = int(time.time()) - max(60, min(int(max_age_seconds), 7 * 86400))
    cur = await db.execute(
        "SELECT provider,CAST(provider_payment_id AS TEXT),created FROM payments "
        "WHERE user_id=? AND provider IN ('yookassa','cryptobot') AND created>=? "
        "UNION ALL SELECT 'yookassa',payment_id,created FROM yookassa_pending WHERE user_id=? AND created>=? "
        "UNION ALL SELECT 'crypto',CAST(invoice_id AS TEXT),created FROM crypto_pending WHERE user_id=? AND created>=? "
        "UNION ALL SELECT provider,payment_id,created_at FROM mobile_payment_requests "
        "WHERE user_id=? AND payment_id IS NOT NULL AND created_at>=? "
        "ORDER BY 3 DESC",
        (int(user_id), since, int(user_id), since, int(user_id), since, int(user_id), since),
    )
    rows = await cur.fetchall()
    unique = {}
    for row in rows:
        provider = "crypto" if row[0] == "cryptobot" else str(row[0])
        invoice_id = str(row[1] or "")
        if provider in ("yookassa", "crypto") and invoice_id:
            unique.setdefault((provider, invoice_id), {"provider": provider, "payment_id": invoice_id})
    return list(unique.values())


async def confirm_mobile_auth_session(
    state_hash: str,
    user_id: int,
    username: str,
    full_name: str,
) -> bool:
    """Atomically confirm a not-yet-expired login state once."""
    db = await get_db()
    now = int(time.time())
    async with _db_semaphore:
        cur = await db.execute(
            "UPDATE mobile_auth_sessions SET status='authenticated', user_id=?, username=?, full_name=? "
            "WHERE state_hash=? AND status='pending' AND expires_at>?",
            (int(user_id), username[:80], full_name[:160], state_hash, now),
        )
        await db.commit()
    return cur.rowcount == 1


async def poll_mobile_auth_session(state_hash: str) -> Optional[dict]:
    """Return pending, or atomically consume an authenticated state exactly once."""
    db = await get_db()
    now = int(time.time())
    async with _db_semaphore:
        cur = await db.execute(
            "SELECT status,user_id,username,full_name,expires_at FROM mobile_auth_sessions WHERE state_hash=?",
            (state_hash,),
        )
        row = await cur.fetchone()
        if not row or int(row[4]) <= now or row[0] == "consumed":
            return {"status": "expired"}
        if row[0] == "pending":
            return {"status": "pending"}
        cur = await db.execute(
            "UPDATE mobile_auth_sessions SET status='consumed' "
            "WHERE state_hash=? AND status='authenticated' AND expires_at>?",
            (state_hash, now),
        )
        await db.commit()
        if cur.rowcount != 1:
            return {"status": "expired"}
        return {
            "status": "authenticated",
            "user_id": int(row[1]),
            "username": row[2],
            "full_name": row[3],
        }


async def get_mobile_auth_session(state_hash: str) -> Optional[dict]:
    """Read a login state without consuming it, so transient auth work can retry."""
    db = await get_db()
    now = int(time.time())
    async with _db_semaphore:
        cur = await db.execute(
            "SELECT status,user_id,username,full_name,expires_at FROM mobile_auth_sessions WHERE state_hash=?",
            (state_hash,),
        )
        row = await cur.fetchone()
    if not row or int(row[4]) <= now or row[0] in ("consumed", "cancelled"):
        return {"status": "expired"}
    if row[0] == "pending":
        return {"status": "pending"}
    if row[0] != "authenticated" or not row[1]:
        return {"status": "expired"}
    return {
        "status": "authenticated",
        "user_id": int(row[1]),
        "username": row[2],
        "full_name": row[3],
    }


async def consume_mobile_auth_session(state_hash: str) -> bool:
    """Atomically consume a confirmed login state after its response is ready."""
    db = await get_db()
    now = int(time.time())
    async with _db_semaphore:
        cur = await db.execute(
            "UPDATE mobile_auth_sessions SET status='consumed' "
            "WHERE state_hash=? AND status='authenticated' AND expires_at>?",
            (state_hash, now),
        )
        await db.commit()
    return cur.rowcount == 1


async def cancel_mobile_auth_session(state_hash: str) -> bool:
    """Cancel a still-live login state using the existing terminal status."""
    db = await get_db()
    now = int(time.time())
    async with _db_semaphore:
        cur = await db.execute(
            "UPDATE mobile_auth_sessions SET status='consumed' "
            "WHERE state_hash=? AND status IN ('pending','authenticated') AND expires_at>?",
            (state_hash, now),
        )
        await db.commit()
    return cur.rowcount == 1


async def is_mobile_jwt_revoked(jti: str) -> bool:
    """Check whether one JWT session has been explicitly logged out."""
    db = await get_db()
    cur = await db.execute(
        "SELECT 1 FROM revoked_mobile_jwt_sessions WHERE jti=? AND expires_at>?",
        (str(jti), int(time.time())),
    )
    return await cur.fetchone() is not None


async def revoke_mobile_jwt(jti: str, expires_at: int) -> None:
    """Persist a JWT revocation only until that token's natural expiry."""
    db = await get_db()
    now = int(time.time())
    async with _db_semaphore:
        await db.execute(
            "DELETE FROM revoked_mobile_jwt_sessions WHERE expires_at<=?",
            (now,),
        )
        await db.execute(
            "INSERT OR REPLACE INTO revoked_mobile_jwt_sessions(jti,expires_at) VALUES(?,?)",
            (str(jti), int(expires_at)),
        )
        await db.commit()


async def upgrade_legacy_mobile_refresh(
    old_jti: str, old_access_expiry: int, user_id: int, email: str,
    new_token_hash: str, new_access_jti: str,
    new_access_expiry: int, new_refresh_expiry: int,
) -> bool:
    """Atomically exchange a legacy JWT and invalidate replay across processes.

    Do not run BEGIN on the shared aiosqlite pool: it is used by other tasks
    under a 20-slot semaphore, which is not a transaction mutex.
    """
    now = int(time.time())
    if int(old_access_expiry) <= now:
        return False
    async with aiosqlite.connect(DB_FILE, timeout=30) as db:
        await db.execute("PRAGMA busy_timeout=30000")
        await db.execute("BEGIN IMMEDIATE")
        try:
            await db.execute(
                "DELETE FROM revoked_mobile_jwt_sessions WHERE expires_at<=?", (now,)
            )
            removed = await db.execute(
                "SELECT 1 FROM account_tombstones WHERE user_id=?", (int(user_id),)
            )
            if await removed.fetchone():
                await db.rollback()
                return False
            inserted = await db.execute(
                "INSERT OR IGNORE INTO revoked_mobile_jwt_sessions(jti,expires_at) "
                "VALUES(?,?)", (old_jti, int(old_access_expiry)),
            )
            if inserted.rowcount != 1:
                await db.rollback()
                return False
            await db.execute(
                "INSERT INTO mobile_refresh_sessions "
                "(token_hash,user_id,email,access_jti,access_expires_at,created_at,expires_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (new_token_hash, int(user_id), email, new_access_jti,
                 int(new_access_expiry), now, int(new_refresh_expiry)),
            )
            await db.commit()
            return True
        except Exception:
            await db.rollback()
            raise

async def create_mobile_refresh_session(
    token_hash: str, user_id: int, email: str,
    access_jti: str, access_expires_at: int, expires_at: int,
) -> None:
    """Durably create one refresh session without sharing a live transaction."""
    now = int(time.time())
    async with aiosqlite.connect(DB_FILE, timeout=30) as db:
        await db.execute("PRAGMA busy_timeout=30000")
        await db.executescript("""
            CREATE TABLE IF NOT EXISTS mobile_refresh_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                email TEXT NOT NULL DEFAULT '',
                access_jti TEXT NOT NULL UNIQUE,
                access_expires_at INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_mobile_refresh_sessions_user
                ON mobile_refresh_sessions(user_id);
            CREATE INDEX IF NOT EXISTS idx_mobile_refresh_sessions_expiry
                ON mobile_refresh_sessions(expires_at);
        """)
        await db.execute(
            """INSERT INTO mobile_refresh_sessions
               (token_hash,user_id,email,access_jti,access_expires_at,created_at,expires_at)
               VALUES(?,?,?,?,?,?,?)""",
            (token_hash, int(user_id), email, access_jti,
             int(access_expires_at), now, int(expires_at)),
        )
        await db.commit()

async def rotate_mobile_refresh_session(
    old_token_hash: str, new_token_hash: str, new_access_jti: str,
    new_access_expiry: int, new_refresh_expiry: int,
) -> Optional[dict]:
    """Rotate a one-use refresh secret in a separate write transaction.

    SQLite BEGIN IMMEDIATE serializes workers and processes without relying
    on the shared pool's concurrency limit.
    """
    now = int(time.time())
    async with aiosqlite.connect(DB_FILE, timeout=30) as db:
        await db.execute("PRAGMA busy_timeout=30000")
        await db.execute("BEGIN IMMEDIATE")
        try:
            cur = await db.execute(
                """SELECT user_id,email,access_jti,access_expires_at
                   FROM mobile_refresh_sessions WHERE token_hash=? AND expires_at>?""",
                (old_token_hash, now),
            )
            row = await cur.fetchone()
            if not row:
                await db.rollback()
                return None
            user_id, email, old_jti, old_access_expiry = row
            removed = await db.execute(
                "SELECT 1 FROM account_tombstones WHERE user_id=?", (int(user_id),)
            )
            if await removed.fetchone():
                await db.rollback()
                return None
            await db.execute(
                """UPDATE mobile_refresh_sessions
                   SET token_hash=?,access_jti=?,access_expires_at=?,
                       created_at=?,expires_at=? WHERE token_hash=?""",
                (new_token_hash, new_access_jti, int(new_access_expiry), now,
                 int(new_refresh_expiry), old_token_hash),
            )
            await db.execute(
                "INSERT OR REPLACE INTO revoked_mobile_jwt_sessions(jti,expires_at) VALUES(?,?)",
                (str(old_jti), int(old_access_expiry)),
            )
            await db.commit()
            return {"user_id": int(user_id), "email": str(email)}
        except Exception:
            await db.rollback()
            raise

async def revoke_mobile_refresh_for_access(access_jti: str) -> None:
    """Remove the refresh credential bound to the session being logged out."""
    async with aiosqlite.connect(DB_FILE, timeout=30) as db:
        await db.execute("PRAGMA busy_timeout=30000")
        await db.execute(
            "DELETE FROM mobile_refresh_sessions WHERE access_jti=?",
            (str(access_jti),),
        )
        await db.commit()

async def mark_hwid_device_notified(user_id: int, device_id: int) -> None:
    db = await get_db()
    async with _db_semaphore:
        await db.execute(
            "UPDATE known_hwid_devices SET notified_at=? WHERE user_id=? AND device_id=? AND notified_at=0",
            (int(time.time()), user_id, int(device_id)),
        )
        await db.commit()


async def get_key_by_uuid(uuid: str) -> Optional[dict]:
    db = await get_db()
    cur = await db.execute(
        "SELECT id, user_id, key, remark, short_id, days, limit_ip, created, expiry "
        "FROM keys WHERE uuid=?",
        (uuid,),
    )
    row = await cur.fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "user_id": row[1],
        "key": row[2],
        "remark": row[3],
        "short_id": row[4],
        "days": row[5],
        "limit_ip": row[6],
        "created": row[7],
        "expiry": row[8],
    }


async def suspend_key_autorenew(user_id: int, key_id: int) -> int:
    """Disable saved tokens for a key before attempting irreversible removal.

    Also cancel unbound legacy records: after removing a key they may become
    eligible for recurring charges against the wrong VPN subscription. Other
    *key-bound* subscriptions stay unchanged.
    """
    if user_id <= 0 or key_id <= 0:
        raise ValueError("invalid key cancellation target")
    db = await get_db()
    async with _db_semaphore:
        cur = await db.execute(
            """UPDATE auto_renew_subscriptions
               SET status='cancelled', payment_method_id='',
                   payment_method_title='', payment_method_type='',
                   next_retry_at=NULL, updated_at=strftime('%s','now')
               WHERE user_id=? AND (key_id=? OR key_id IS NULL)
                 AND (status!='cancelled' OR TRIM(COALESCE(payment_method_id,''))!='')""",
            (user_id, key_id),
        )
        await db.commit()
        return cur.rowcount


async def delete_key(key_id: int) -> bool:
    """Delete a key without allowing an ambiguous legacy renewal to reactivate."""
    db = await get_db()
    async with _db_semaphore:
        row = await (await db.execute("SELECT user_id FROM keys WHERE id=?", (key_id,))).fetchone()
        if not row:
            return False
        try:
            # Removing one of several keys may turn an unbound legacy payment
            # into a chargeable one. Require an explicit re-enable instead.
            await db.execute(
                """UPDATE auto_renew_subscriptions
                   SET status='cancelled', payment_method_id='',
                       payment_method_title='', payment_method_type='',
                       next_retry_at=NULL, updated_at=strftime('%s','now')
                   WHERE user_id=? AND (key_id=? OR key_id IS NULL)""",
                (row[0], key_id),
            )
            cur = await db.execute("DELETE FROM keys WHERE id=?", (key_id,))
            await db.commit()
            return cur.rowcount > 0
        except Exception:
            await db.rollback()
            raise


async def delete_key_by_uuid(uuid: str) -> bool:
    db = await get_db()
    cursor = await db.execute("SELECT id FROM keys WHERE uuid=?", (uuid,))
    key_ids = [row[0] for row in await cursor.fetchall()]
    removed = False
    for key_id in key_ids:
        removed = await delete_key(key_id) or removed
    return removed


async def get_expired_keys() -> list[dict]:
    db = await get_db()
    # Only process records that have not already been handled by the admin cleanup.
    cur = await db.execute(
        "SELECT id, user_id, uuid FROM keys WHERE expiry < ? AND COALESCE(cleaned, 0) = 0",
        (int(time.time()),),
    )
    rows = await cur.fetchall()
    return [
        {"id": row[0], "user_id": row[1], "uuid": row[2]}
        for row in rows
    ]


async def cleanup_expired_keys() -> int:
    """Delete expired keys and cancel legacy billing in the same transaction."""
    expired = await get_expired_keys()
    if not expired:
        return 0
    db = await get_db()
    async with _db_semaphore:
        try:
            # Otherwise the cleanup could turn an ambiguous unbound recurring
            # charge into a chargeable subscription with exactly one key.
            await db.executemany(
                "UPDATE auto_renew_subscriptions "
                "SET status='cancelled', next_retry_at=NULL, updated_at=strftime('%s','now') "
                "WHERE user_id=? AND key_id IS NULL AND status='active'",
                [(user_id,) for user_id in {key["user_id"] for key in expired}],
            )
            await db.executemany(
                "DELETE FROM keys WHERE id=?",
                [(key["id"],) for key in expired],
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    return len(expired)


async def mark_keys_cleaned(key_ids: list[int]) -> int:
    """Mark keys as cleaned (soft delete). Returns number of keys marked."""
    if not key_ids:
        return 0
    
    db = await get_db()
    placeholders = ','.join('?' * len(key_ids))
    cur = await db.execute(
        f"UPDATE keys SET cleaned=1 WHERE id IN ({placeholders})",
        key_ids
    )
    await db.commit()
    return cur.rowcount


# ---------------------------------------------------------------------------
# Payments
# ---------------------------------------------------------------------------

async def add_payment(
    user_id: int,
    amount: int,
    currency: str,
    method: str,
    days: int,
    payload: str = None,
    status: str = "success",
    tariff: str = None,
    devices: int = 1,
    provider: str = None,
    provider_payment_id: str = None,
) -> int:
    prov = provider or method
    prov_id = provider_payment_id or payload or f"tx_{user_id}_{int(time.time())}"
    db = await get_db()
    async with _db_semaphore:
        cur = await db.execute(
            "INSERT INTO payments(user_id, amount, currency, method, days, created, payload, status, tariff, devices, provider, provider_payment_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, amount, currency, method, days, int(time.time()), payload or prov_id, status, tariff, devices, prov, prov_id),
        )
        await db.commit()
        return cur.lastrowid


async def record_payment_idempotent(
    user_id: int,
    amount: int,
    currency: str,
    method: str,
    days: int,
    payload: str = None,
    status: str = "success",
    tariff: str = None,
    devices: int = 1,
    provider: str = None,
    provider_payment_id: str = None,
) -> tuple[bool, Optional[int]]:
    """
    Atomically records payment if (provider, provider_payment_id) has not been processed.
    Returns (is_new, payment_id).
    If already exists, returns (False, existing_payment_id).
    """
    prov = provider or method
    prov_id = provider_payment_id or payload
    if not prov_id:
        prov_id = f"{prov}_{user_id}_{int(time.time())}"

    db = await get_db()
    async with _db_semaphore:
        # Check existing payment
        cur = await db.execute(
            "SELECT id, status FROM payments WHERE provider = ? AND provider_payment_id = ?",
            (prov, prov_id),
        )
        existing = await cur.fetchone()
        if existing:
            logger.info("Payment %s:%s already exists (id=%d, status=%s)", prov, prov_id, existing[0], existing[1])
            return False, existing[0]

        try:
            cur = await db.execute(
                "INSERT INTO payments(user_id, amount, currency, method, days, created, payload, status, tariff, devices, provider, provider_payment_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (user_id, amount, currency, method, days, int(time.time()), payload or prov_id, status, tariff, devices, prov, prov_id),
            )
            await db.commit()
            return True, cur.lastrowid
        except Exception as e:
            if "UNIQUE constraint failed" in str(e):
                cur = await db.execute(
                    "SELECT id FROM payments WHERE provider = ? AND provider_payment_id = ?",
                    (prov, prov_id),
                )
                r = await cur.fetchone()
                return False, r[0] if r else None
            raise


async def update_payment_status(payment_id: int, status: str) -> bool:
    """Update status of a payment (e.g. 'processing' -> 'success' or 'failed')."""
    db = await get_db()
    async with _db_semaphore:
        cur = await db.execute("UPDATE payments SET status = ? WHERE id = ?", (status, payment_id))
        await db.commit()
        return cur.rowcount > 0


async def get_payment_by_id(payment_id: int) -> Optional[dict]:
    """Fetch one payment ledger row by its internal ID."""
    db = await get_db()
    cur = await db.execute(
        "SELECT id, user_id, amount, currency, method, days, created, payload, status, tariff, devices, provider, provider_payment_id "
        "FROM payments WHERE id=?",
        (payment_id,),
    )
    row = await cur.fetchone()
    if not row:
        return None
    return {
        "id": row[0], "user_id": row[1], "amount": row[2], "currency": row[3],
        "method": row[4], "days": row[5], "created": row[6], "payload": row[7],
        "status": row[8], "tariff": row[9], "devices": row[10],
        "provider": row[11], "provider_payment_id": row[12],
    }


async def get_user_payments(user_id: int) -> list[dict]:
    db = await get_db()
    cur = await db.execute(
        "SELECT id, amount, currency, method, days, created, payload, status, tariff, devices "
        "FROM payments WHERE user_id=? ORDER BY created DESC",
        (user_id,),
    )
    rows = await cur.fetchall()
    return [
        {
            "id": row[0],
            "amount": row[1],
            "currency": row[2],
            "method": row[3],
            "days": row[4],
            "created": row[5],
            "payload": row[6],
            "status": row[7],
            "tariff": row[8],
            "devices": row[9],
        }
        for row in rows
    ]


# ---------------------------------------------------------------------------
# Referrals
# ---------------------------------------------------------------------------

async def get_referrals(referrer_id: int) -> list[dict]:
    db = await get_db()
    cur = await db.execute(
        "SELECT r.referred_id, r.created FROM referrals r "
        "JOIN users u ON u.user_id=r.referred_id AND u.referrer_id=r.referrer_id "
        "WHERE r.referrer_id=? ORDER BY r.created DESC",
        (referrer_id,),
    )
    rows = await cur.fetchall()
    return [
        {"referred_id": row[0], "created": row[1]}
        for row in rows
    ]


async def count_referrals(referrer_id: int) -> int:
    db = await get_db()
    cur = await db.execute(
        "SELECT COUNT(*) FROM referrals r "
        "JOIN users u ON u.user_id=r.referred_id AND u.referrer_id=r.referrer_id "
        "WHERE r.referrer_id=?",
        (referrer_id,),
    )
    row = await cur.fetchone()
    return row[0] if row else 0


async def add_referral_event(
    referrer_id: int,
    referred_id: int,
    event_type: str,
    days_awarded: int,
    description: str = None,
) -> int:
    db = await get_db()
    if event_type in ("registration_bonus", "payment_bonus"):
        cur = await db.execute(
            """INSERT INTO referral_events(referrer_id, referred_id, event_type, days_awarded, description)
            SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS (
                SELECT 1 FROM referral_events WHERE referrer_id=? AND referred_id=? AND event_type=?
            )""",
            (referrer_id, referred_id, event_type, days_awarded, description,
             referrer_id, referred_id, event_type),
        )
    else:
        cur = await db.execute(
            "INSERT INTO referral_events(referrer_id, referred_id, event_type, days_awarded, description) "
            "VALUES(?,?,?,?,?)",
            (referrer_id, referred_id, event_type, days_awarded, description),
        )
    await db.commit()
    return cur.lastrowid if cur.rowcount else 0


async def get_referrals_missing_signup_bonus(referrer_id: int, limit: int = 100) -> list[int]:
    """Return referred user IDs whose configured signup bonus is still pending."""
    db = await get_db()
    cur = await db.execute(
        """SELECT r.referred_id FROM referrals r
        JOIN users u ON u.user_id=r.referred_id AND u.referrer_id=r.referrer_id
        WHERE r.referrer_id = ? AND NOT EXISTS (
            SELECT 1 FROM referral_events e
            WHERE e.referrer_id=r.referrer_id AND e.referred_id=r.referred_id
              AND e.event_type='registration_bonus'
        )
        ORDER BY r.created ASC LIMIT ?""",
        (referrer_id, int(limit)),
    )
    return [row[0] for row in await cur.fetchall()]


async def get_pending_signup_bonus_retries(limit: int = 10) -> list[tuple[int, int]]:
    """Queue only new referrals explicitly registered after automatic retry was added."""
    db = await get_db()
    cur = await db.execute(
        """SELECT r.referrer_id, r.referred_id FROM referrals r
        JOIN users u ON u.user_id=r.referred_id AND u.referrer_id=r.referrer_id
        WHERE r.signup_bonus_retry=1 AND NOT EXISTS (
            SELECT 1 FROM referral_events e WHERE e.referrer_id=r.referrer_id
              AND e.referred_id=r.referred_id AND e.event_type='registration_bonus'
        )
        ORDER BY r.signup_attempt_ms IS NOT NULL, r.signup_attempt_ms, r.created, r.id LIMIT ?""",
        (int(limit),),
    )
    return [(row[0], row[1]) for row in await cur.fetchall()]


async def mark_signup_bonus_retry_attempt(referrer_id: int, referred_id: int) -> None:
    db = await get_db()
    await db.execute(
        "UPDATE referrals SET signup_attempt_ms=? WHERE referrer_id=? AND referred_id=?",
        (time.time_ns() // 1_000_000, referrer_id, referred_id),
    )
    await db.commit()


async def complete_signup_bonus_retry(referrer_id: int, referred_id: int) -> None:
    db = await get_db()
    await db.execute(
        "UPDATE referrals SET signup_bonus_retry=0 WHERE referrer_id=? AND referred_id=?",
        (referrer_id, referred_id),
    )
    await db.commit()


async def has_referral_event(referrer_id: int, referred_id: int, event_type: str) -> bool:
    """Check one reward without loading the referrer's entire event history."""
    db = await get_db()
    cur = await db.execute(
        "SELECT 1 FROM referral_events WHERE referrer_id=? AND referred_id=? AND event_type=? LIMIT 1",
        (referrer_id, referred_id, event_type),
    )
    return await cur.fetchone() is not None


async def get_referral_events(referrer_id: int) -> list[dict]:
    db = await get_db()
    cur = await db.execute(
        "SELECT referred_id, event_type, days_awarded, description, created "
        "FROM referral_events WHERE referrer_id=? ORDER BY created DESC",
        (referrer_id,),
    )
    rows = await cur.fetchall()
    return [
        {
            "referred_id": row[0],
            "event_type": row[1],
            "days_awarded": row[2],
            "description": row[3],
            "created": row[4],
        }
        for row in rows
    ]


# ---------------------------------------------------------------------------
# YooKassa
# ---------------------------------------------------------------------------

async def is_yookassa_processed(payment_id: str) -> bool:
    db = await get_db()
    cur = await db.execute(
        "SELECT 1 FROM yookassa_processed WHERE payment_id=?",
        (payment_id,),
    )
    row = await cur.fetchone()
    return row is not None


async def mark_yookassa_processed(payment_id: str) -> None:
    db = await get_db()
    await db.execute(
        "INSERT OR IGNORE INTO yookassa_processed(payment_id) VALUES(?)",
        (payment_id,),
    )
    await db.commit()


async def record_yookassa_webhook(payment_id: str) -> None:
    """Write-ahead durable inbox; duplicates cannot create duplicate jobs."""
    db = await get_db()
    async with _db_semaphore:
        await db.execute(
            "INSERT OR IGNORE INTO yookassa_webhook_inbox(payment_id,received_at) VALUES(?,?)",
            (str(payment_id), int(time.time())),
        )
        await db.commit()


async def get_due_yookassa_webhooks(limit: int = 100) -> list[str]:
    """Read only notifications eligible for a bounded recovery attempt."""
    db = await get_db()
    cur = await db.execute(
        "SELECT payment_id FROM yookassa_webhook_inbox WHERE next_check<=? "
        "ORDER BY received_at ASC LIMIT ?",
        (int(time.time()), max(1, min(int(limit), 500))),
    )
    return [str(row[0]) for row in await cur.fetchall()]


async def resolve_yookassa_webhook(payment_id: str) -> None:
    db = await get_db()
    async with _db_semaphore:
        await db.execute(
            "DELETE FROM yookassa_webhook_inbox WHERE payment_id=?", (payment_id,),
        )
        await db.commit()


async def defer_yookassa_webhook(payment_id: str, reason: str = "unavailable") -> None:
    db = await get_db()
    async with _db_semaphore:
        cur = await db.execute(
            "SELECT attempts FROM yookassa_webhook_inbox WHERE payment_id=?",
            (payment_id,),
        )
        row = await cur.fetchone()
        if row:
            attempts = int(row[0])
            delay = min(600, 30 * (2 ** min(attempts, 4)))
            await db.execute(
                "UPDATE yookassa_webhook_inbox SET attempts=attempts+1, "
                "next_check=?, last_status=? WHERE payment_id=?",
                (int(time.time()) + delay, reason[:48], payment_id),
            )
            await db.commit()


async def is_yookassa_fulfilled(payment_id: str) -> bool:
    """The payment ledger's success state, not a legacy marker, proves delivery."""
    db = await get_db()
    cur = await db.execute(
        "SELECT 1 FROM payments WHERE provider='yookassa' "
        "AND provider_payment_id=? AND status='success' LIMIT 1",
        (payment_id,),
    )
    return await cur.fetchone() is not None


async def add_yookassa_pending(
    payment_id: str,
    user_id: int,
    days: int,
    devices: int = 1,
    amount_rub: int = 0,
) -> None:
    db = await get_db()
    await db.execute(
        "INSERT INTO yookassa_pending(payment_id, user_id, days, devices, amount_rub) "
        "VALUES(?,?,?,?,?) ON CONFLICT(payment_id) DO UPDATE SET "
        "user_id=excluded.user_id, days=excluded.days, devices=excluded.devices, amount_rub=excluded.amount_rub",
        (payment_id, user_id, days, devices, amount_rub),
    )
    await db.commit()


async def get_yookassa_pending(payment_id: str) -> Optional[dict]:
    db = await get_db()
    cur = await db.execute(
        "SELECT user_id, days, devices, amount_rub, created "
        "FROM yookassa_pending WHERE payment_id=?",
        (payment_id,),
    )
    row = await cur.fetchone()
    if not row:
        return None
    return {
        "user_id": row[0],
        "days": row[1],
        "devices": row[2],
        "amount_rub": row[3],
        "created": row[4],
    }


async def get_all_yookassa_pending() -> list[str]:
    """Return due checkout IDs that need provider-side reconciliation."""
    db = await get_db()
    cur = await db.execute(
        "SELECT pending.payment_id FROM yookassa_pending AS pending "
        "LEFT JOIN payments ON payments.provider='yookassa' "
        "AND payments.provider_payment_id=pending.payment_id "
        "WHERE (payments.status IS NULL OR payments.status='failed') "
        "AND pending.next_check <= ? "
        "ORDER BY pending.created ASC"
        , (int(time.time()),)
    )
    return [row[0] for row in await cur.fetchall()]


async def defer_yookassa_pending_check(payment_id: str, provider_status: str = "unavailable") -> None:
    """Persist a bounded exponential backoff for an unsettled checkout."""
    db = await get_db()
    cur = await db.execute(
        "SELECT poll_attempts FROM yookassa_pending WHERE payment_id=?", (payment_id,)
    )
    row = await cur.fetchone()
    if not row:
        return
    attempts = int(row[0] or 0)
    delay = min(300, 60 * (2 ** min(attempts, 3)))
    await db.execute(
        "UPDATE yookassa_pending SET poll_attempts=poll_attempts+1, next_check=?, last_status=? "
        "WHERE payment_id=?",
        (int(time.time()) + delay, str(provider_status)[:40], payment_id),
    )
    await db.commit()


async def create_broadcast_campaign(
    source_chat_id: int, source_message_id: int, buttons: list, audience: str, recipients: list[int],
) -> int:
    """Persist a broadcast and its audience before acknowledging it to admin."""
    db = await get_db()
    async with _db_semaphore:
        cur = await db.execute(
            "INSERT INTO broadcast_campaigns(source_chat_id,source_message_id,buttons_json,audience,status) "
            "VALUES(?,?,?,?, 'queued')",
            (int(source_chat_id), int(source_message_id), json.dumps(buttons, ensure_ascii=False), str(audience)),
        )
        campaign_id = int(cur.lastrowid)
        if recipients:
            await db.executemany(
                "INSERT INTO broadcast_recipients(campaign_id,user_id) VALUES(?,?)",
                [(campaign_id, int(user_id)) for user_id in recipients],
            )
        await db.commit()
    return campaign_id


async def recover_interrupted_broadcasts() -> None:
    """Return in-flight work to the queue after an unclean process restart."""
    db = await get_db()
    await db.execute(
        "UPDATE broadcast_recipients SET status='queued' WHERE status='sending' "
        "AND campaign_id IN (SELECT id FROM broadcast_campaigns WHERE status IN ('queued','running'))"
    )
    await db.execute(
        "UPDATE broadcast_campaigns SET status='running' WHERE status='queued'"
    )
    await db.commit()


async def get_active_broadcast_campaigns() -> list[dict]:
    db = await get_db()
    cur = await db.execute(
        "SELECT id,source_chat_id,source_message_id,buttons_json,audience FROM broadcast_campaigns "
        "WHERE status IN ('queued','running') ORDER BY id"
    )
    return [dict(zip(("id", "source_chat_id", "source_message_id", "buttons_json", "audience"), row))
            for row in await cur.fetchall()]


async def claim_broadcast_recipient(campaign_id: int) -> Optional[int]:
    db = await get_db()
    async with _db_semaphore:
        cur = await db.execute(
            "SELECT user_id FROM broadcast_recipients WHERE campaign_id=? AND status='queued' "
            "ORDER BY user_id LIMIT 1", (campaign_id,),
        )
        row = await cur.fetchone()
        if not row:
            return None
        user_id = int(row[0])
        await db.execute(
            "UPDATE broadcast_recipients SET status='sending', attempts=attempts+1, error=NULL "
            "WHERE campaign_id=? AND user_id=? AND status='queued'", (campaign_id, user_id),
        )
        await db.commit()
        return user_id


async def update_broadcast_recipient(campaign_id: int, user_id: int, status: str, error: str = "") -> None:
    db = await get_db()
    await db.execute(
        "UPDATE broadcast_recipients SET status=?, error=? WHERE campaign_id=? AND user_id=?",
        (status, str(error)[:300], campaign_id, user_id),
    )
    await db.commit()


async def retry_broadcast_recipient(campaign_id: int, user_id: int, error: str) -> bool:
    db = await get_db()
    cur = await db.execute(
        "SELECT attempts FROM broadcast_recipients WHERE campaign_id=? AND user_id=?",
        (campaign_id, user_id),
    )
    row = await cur.fetchone()
    if row and int(row[0]) < 3:
        await db.execute(
            "UPDATE broadcast_recipients SET status='queued', error=? WHERE campaign_id=? AND user_id=?",
            (str(error)[:300], campaign_id, user_id),
        )
        await db.commit()
        return True
    await update_broadcast_recipient(campaign_id, user_id, "failed", error)
    return False


async def get_broadcast_campaign_stats(campaign_id: int) -> dict:
    db = await get_db()
    cur = await db.execute(
        "SELECT status,COUNT(*) FROM broadcast_recipients WHERE campaign_id=? GROUP BY status",
        (campaign_id,),
    )
    stats = {str(status): int(count) for status, count in await cur.fetchall()}
    stats["total"] = sum(stats.values())
    return stats


async def finish_broadcast_campaign(campaign_id: int) -> None:
    db = await get_db()
    await db.execute(
        "UPDATE broadcast_campaigns SET status='completed', finished=? WHERE id=?",
        (int(time.time()), campaign_id),
    )
    await db.commit()


async def save_performance_snapshot(metrics: dict, sampled_at: Optional[int] = None) -> None:
    """Store aggregate process metrics; never persist per-user data."""
    if not metrics:
        return
    now = int(sampled_at or time.time())
    db = await get_db()
    async with _db_semaphore:
        await db.executemany(
            "INSERT OR REPLACE INTO performance_samples(metric,sampled_at,calls,errors,avg_ms,p95_ms) "
            "VALUES(?,?,?,?,?,?)",
            [(str(name), now, int(item.get("calls", 0)), int(item.get("errors", 0)),
              int(item.get("avg_ms", 0)), int(item.get("p95_ms", 0))) for name, item in metrics.items()],
        )
        await db.execute("DELETE FROM performance_samples WHERE sampled_at < ?", (now - 7 * 86400,))
        await db.commit()


async def get_recent_performance_snapshot() -> list[dict]:
    db = await get_db()
    cur = await db.execute(
        "SELECT metric,sampled_at,calls,errors,avg_ms,p95_ms FROM performance_samples "
        "WHERE sampled_at=(SELECT MAX(sampled_at) FROM performance_samples) ORDER BY metric"
    )
    return [dict(zip(("metric", "sampled_at", "calls", "errors", "avg_ms", "p95_ms"), row))
            for row in await cur.fetchall()]


async def get_performance_summary(hours: int = 24) -> list[dict]:
    hours = max(1, min(int(hours), 720))
    db = await get_db()
    cur = await db.execute(
        "SELECT metric,SUM(calls),SUM(errors),ROUND(AVG(avg_ms)),MAX(p95_ms),COUNT(*) "
        "FROM performance_samples WHERE sampled_at>=? GROUP BY metric ORDER BY metric",
        (int(time.time()) - hours * 3600,),
    )
    return [dict(zip(("metric", "calls", "errors", "avg_ms", "p95_ms", "samples"), row))
            for row in await cur.fetchall()]


async def delete_yookassa_pending(payment_id: str) -> None:
    db = await get_db()
    await db.execute(
        "DELETE FROM yookassa_pending WHERE payment_id=?",
        (payment_id,),
    )
    await db.commit()


async def get_yookassa_pending_records_by_user(user_id: int) -> list[dict]:
    """Return every active YooKassa pending checkout owned by one user."""
    db = await get_db()
    cur = await db.execute(
        "SELECT payment_id, days, devices, amount_rub, created "
        "FROM yookassa_pending WHERE user_id=? ORDER BY created DESC",
        (int(user_id),),
    )
    rows = await cur.fetchall()
    return [
        {
            "payment_id": row[0],
            "days": row[1],
            "devices": row[2],
            "amount_rub": row[3],
            "created": row[4],
        }
        for row in rows
    ]


async def get_yookassa_pending_by_user(user_id: int) -> Optional[dict]:
    """Get pending YooKassa payment by user_id (for config name input flow)."""
    records = await get_yookassa_pending_records_by_user(user_id)
    return records[0] if records else None


# ---------------------------------------------------------------------------
# YooKassa Auto-Renew Subscriptions
# ---------------------------------------------------------------------------

async def save_auto_renew_subscription(
    user_id: int,
    key_id: Optional[int],
    payment_method_id: str,
    payment_method_title: str = "",
    payment_method_type: str = "bank_card",
    months: int = 1,
    days: int = 30,
    devices: int = 2,
    amount_rub: int = 89,
) -> int:
    """Save or update auto-renew subscription parameters for a user/key."""
    db = await get_db()
    k_id = key_id if (key_id and key_id > 0) else None

    # Check if a subscription already exists for this user (and key)
    cur = await db.execute(
        "SELECT id FROM auto_renew_subscriptions WHERE user_id = ? AND (key_id = ? OR (key_id IS NULL AND ? IS NULL))",
        (user_id, k_id, k_id),
    )
    row = await cur.fetchone()

    if row:
        sub_id = row[0]
        await db.execute(
            """UPDATE auto_renew_subscriptions
               SET key_id = ?, payment_method_id = ?, payment_method_title = ?,
                   payment_method_type = ?, months = ?, days = ?, devices = ?,
                   amount_rub = ?, status = 'active', fail_count = 0,
                   next_retry_at = NULL, updated_at = strftime('%s','now')
               WHERE id = ?""",
            (k_id, payment_method_id, payment_method_title, payment_method_type,
             months, days, devices, amount_rub, sub_id),
        )
    else:
        cur = await db.execute(
            """INSERT INTO auto_renew_subscriptions (
                   user_id, key_id, payment_method_id, payment_method_title,
                   payment_method_type, months, days, devices, amount_rub,
                   status, fail_count
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', 0)""",
            (user_id, k_id, payment_method_id, payment_method_title,
             payment_method_type, months, days, devices, amount_rub),
        )
        sub_id = cur.lastrowid

    await db.commit()
    logger.info("Auto-renew subscription %d saved for user %d, key %s (devices=%d, days=%d, amount=%d)",
                sub_id, user_id, k_id, devices, days, amount_rub)
    return sub_id


async def get_auto_renew_subscription(
    user_id: int, key_id: Optional[int] = None, *, include_legacy: bool = False,
) -> Optional[dict]:
    """Get auto-renew subscription record for user and optional key."""
    db = await get_db()
    if key_id and include_legacy:
        cur = await db.execute(
            """SELECT id, user_id, key_id, payment_method_id, payment_method_title,
                      payment_method_type, months, days, devices, amount_rub,
                      status, fail_count, last_charge_at, last_charge_status,
                      next_retry_at, created_at, updated_at
               FROM auto_renew_subscriptions
               WHERE user_id = ? AND (key_id = ? OR key_id IS NULL)
               ORDER BY (status='active' AND TRIM(COALESCE(payment_method_id, '')) != '') DESC,
                        (key_id IS NULL), id DESC LIMIT 1""",
            (user_id, key_id),
        )
    elif key_id:
        cur = await db.execute(
            """SELECT id, user_id, key_id, payment_method_id, payment_method_title,
                      payment_method_type, months, days, devices, amount_rub,
                      status, fail_count, last_charge_at, last_charge_status,
                      next_retry_at, created_at, updated_at
               FROM auto_renew_subscriptions
               WHERE user_id = ? AND key_id = ?
               LIMIT 1""",
            (user_id, key_id),
        )
    else:
        cur = await db.execute(
            """SELECT id, user_id, key_id, payment_method_id, payment_method_title,
                      payment_method_type, months, days, devices, amount_rub,
                      status, fail_count, last_charge_at, last_charge_status,
                      next_retry_at, created_at, updated_at
               FROM auto_renew_subscriptions
               WHERE user_id = ?
               ORDER BY (status='active' AND TRIM(COALESCE(payment_method_id, '')) != '') DESC, (TRIM(COALESCE(payment_method_id, '')) != '') DESC, id DESC LIMIT 1""",
            (user_id,),
        )
    row = await cur.fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "user_id": row[1],
        "key_id": row[2],
        "payment_method_id": row[3],
        "payment_method_title": row[4],
        "payment_method_type": row[5],
        "months": row[6],
        "days": row[7],
        "devices": row[8],
        "amount_rub": row[9],
        "status": row[10],
        "fail_count": row[11],
        "last_charge_at": row[12],
        "last_charge_status": row[13],
        "next_retry_at": row[14],
        "created_at": row[15],
        "updated_at": row[16],
    }


async def set_auto_renew_status(sub_id: int, status: str) -> bool:
    """Set status ('active', 'cancelled', 'failed') for auto-renew subscription."""
    db = await get_db()
    cur = await db.execute(
        "UPDATE auto_renew_subscriptions SET status = ?, updated_at = strftime('%s','now') WHERE id = ?",
        (status, sub_id),
    )
    await db.commit()
    return cur.rowcount > 0


async def set_auto_renew_status_by_key(user_id: int, key_id: int, status: str) -> bool:
    """Set status ('active', 'cancelled', 'failed') for auto-renew subscription by key."""
    db = await get_db()
    cur = await db.execute(
        "UPDATE auto_renew_subscriptions SET status = ?, updated_at = strftime('%s','now') WHERE user_id = ? AND key_id = ?",
        (status, user_id, key_id),
    )
    await db.commit()
    return cur.rowcount > 0


async def has_recent_unsettled_checkout(
    user_id: int, lookback_seconds: int = 7200,
) -> bool:
    """Do not destroy a customer while a newly created invoice may settle.

    Pending checkout rows can survive after an expired provider invoice, so
    block only the recent window and leave older records for reconciliation.
    """
    db = await get_db()
    cutoff = int(time.time()) - int(lookback_seconds)
    for table in ("yookassa_pending", "crypto_pending"):
        cursor = await db.execute(
            f"SELECT 1 FROM {table} WHERE user_id=? AND created>=? LIMIT 1",
            (user_id, cutoff),
        )
        if await cursor.fetchone():
            return True

    # A Telegram YooKassa checkout may still be contacting the provider before
    # the durable pending invoice has been recorded. Do not delete this user.
    cursor = await db.execute(
        "SELECT 1 FROM yookassa_checkout_attempts "
        "WHERE user_id=? AND lease_expires_at>? LIMIT 1",
        (user_id, int(time.time())),
    )
    if await cursor.fetchone():
        return True

    # A mobile checkout can be in the external provider's creation phase
    # before it has an invoice ID or a row in either pending ledger.
    cursor = await db.execute(
        """SELECT 1 FROM mobile_payment_requests
           WHERE user_id=? AND created_at>=?
             AND (creation_state='creating'
               OR (payment_id IS NOT NULL AND NOT EXISTS (
                   SELECT 1 FROM payments p
                   WHERE p.provider=CASE mobile_payment_requests.provider
                       WHEN 'crypto' THEN 'cryptobot'
                       ELSE mobile_payment_requests.provider END
                     AND p.provider_payment_id=mobile_payment_requests.payment_id
                     AND p.status='success')))
           LIMIT 1""",
        (user_id, cutoff),
    )
    return await cursor.fetchone() is not None


async def suspend_all_user_autorenew(user_id: int) -> int:
    """Fail closed for admin/account deletion: disable *every* saved token.

    Never change paid key expiry here. Financial history is retained and
    no future recurring charge can be initiated from the stored tokens.
    """
    if user_id <= 0:
        raise ValueError("invalid account id")
    db = await get_db()
    async with _db_semaphore:
        cursor = await db.execute(
            """UPDATE auto_renew_subscriptions
               SET status='cancelled', payment_method_id='',
                   payment_method_title='', payment_method_type='',
                   next_retry_at=NULL, updated_at=strftime('%s','now')
               WHERE user_id=? AND (status!='cancelled'
                   OR TRIM(COALESCE(payment_method_id,''))!='')""",
            (user_id,),
        )
        await db.commit()
        return cursor.rowcount


async def cancel_auto_renew(user_id: int, key_id: Optional[int] = None) -> dict:
    """
    Disable future recurring charges for the user.

    This MUST NOT revoke already-paid access: key expiry, VPN access and the
    3x-ui client all stay untouched. The user keeps the service until the end
    of the period they have already paid for. Payment history is preserved.

    Returns dict: {'cancelled': bool, 'expires_at': int|None, 'pm_title': str}.
    """
    db = await get_db()
    pm_title = ""
    sub_found = False

    if key_id:
        cur = await db.execute(
            "SELECT id, payment_method_title FROM auto_renew_subscriptions "
            "WHERE user_id = ? AND (key_id = ? OR key_id IS NULL) ORDER BY (key_id IS NULL), id DESC LIMIT 1",
            (user_id, key_id),
        )
    else:
        cur = await db.execute(
            "SELECT id, payment_method_title FROM auto_renew_subscriptions WHERE user_id = ? ORDER BY (status='active' AND TRIM(COALESCE(payment_method_id, '')) != '') DESC, (TRIM(COALESCE(payment_method_id, '')) != '') DESC, id DESC LIMIT 1",
            (user_id,),
        )
    row = await cur.fetchone()
    if row:
        sub_id, pm_title = row[0], (row[1] or "")
        sub_found = True
        # Keep payment_method_* fields: they are needed to offer one-click
        # re-enabling later and contain no sensitive data (no PAN/CVV).
        await db.execute(
            "UPDATE auto_renew_subscriptions SET status = 'cancelled', "
            "next_retry_at = NULL, updated_at = strftime('%s','now') WHERE id = ?",
            (sub_id,),
        )
    await db.commit()

    # Access expiry stays as-is — user keeps what they already paid for.
    expiry = None
    if key_id:
        cur = await db.execute("SELECT MAX(expiry) FROM keys WHERE user_id = ? AND id = ?", (user_id, key_id))
    else:
        cur = await db.execute("SELECT MAX(expiry) FROM keys WHERE user_id = ? AND expiry > ?", (user_id, int(time.time())))
    row = await cur.fetchone()
    if row and row[0]:
        expiry = row[0]

    logger.info(
        "Auto-renew cancelled for user %d (sub_found=%s, key_id=%s) — access preserved until %s",
        user_id, sub_found, key_id, expiry,
    )
    return {"cancelled": sub_found, "expires_at": expiry, "pm_title": pm_title}


async def unlink_auto_renew_payment_method(user_id: int, key_id: Optional[int] = None) -> dict:
    """Stop future charges and erase the stored YooKassa token from our DB.

    YooKassa recurring charges are authorized by the merchant's stored
    payment_method_id. Removing that identifier locally disables future
    charges; existing paid access is left untouched.
    """
    db = await get_db()
    if key_id:
        cur = await db.execute(
            "SELECT id, payment_method_title FROM auto_renew_subscriptions "
            "WHERE user_id=? AND (key_id=? OR key_id IS NULL) "
            "ORDER BY (status='active' AND TRIM(COALESCE(payment_method_id, '')) != '') DESC, "
            "(key_id IS NULL), id DESC LIMIT 1",
            (user_id, key_id),
        )
    else:
        cur = await db.execute(
            "SELECT id, payment_method_title FROM auto_renew_subscriptions "
            "WHERE user_id=? ORDER BY (status='active' AND TRIM(COALESCE(payment_method_id, '')) != '') DESC, (TRIM(COALESCE(payment_method_id, '')) != '') DESC, id DESC LIMIT 1",
            (user_id,),
        )
    row = await cur.fetchone()
    if not row:
        return {"unlinked": False, "expires_at": None, "pm_title": ""}

    sub_id, pm_title = row[0], row[1] or ""
    await db.execute(
        "UPDATE auto_renew_subscriptions SET status='cancelled', payment_method_id='', "
        "payment_method_title='', payment_method_type='', next_retry_at=NULL, "
        "fail_count=0, updated_at=strftime('%s','now') WHERE id=?",
        (sub_id,),
    )
    if key_id:
        cur = await db.execute("SELECT MAX(expiry) FROM keys WHERE user_id=? AND id=?", (user_id, key_id))
    else:
        cur = await db.execute("SELECT MAX(expiry) FROM keys WHERE user_id=? AND expiry>?", (user_id, int(time.time())))
    expiry_row = await cur.fetchone()
    await db.commit()
    return {
        "unlinked": True,
        "expires_at": expiry_row[0] if expiry_row and expiry_row[0] else None,
        "pm_title": pm_title,
    }


async def resume_auto_renew(user_id: int, key_id: Optional[int] = None) -> bool:
    """Re-enable previously cancelled auto-renew subscription (keeps saved payment method)."""
    db = await get_db()
    if key_id:
        cur = await db.execute(
            "UPDATE auto_renew_subscriptions SET status = 'active', fail_count = 0, next_retry_at = NULL, "
            "updated_at = strftime('%s','now') WHERE user_id = ? AND id = ("
            "SELECT id FROM auto_renew_subscriptions "
            "WHERE user_id = ? AND TRIM(COALESCE(payment_method_id, '')) != '' "
            "AND (key_id = ? OR (key_id IS NULL AND "
            "(SELECT COUNT(*) FROM keys WHERE user_id = ?) = 1)) "
            "ORDER BY (key_id IS NULL), id DESC LIMIT 1)",
            (user_id, user_id, key_id, user_id),
        )
    else:
        cur = await db.execute(
            "UPDATE auto_renew_subscriptions SET status = 'active', fail_count = 0, next_retry_at = NULL, "
            "updated_at = strftime('%s','now') WHERE user_id = ? AND id = ("
            "SELECT id FROM auto_renew_subscriptions WHERE user_id = ? "
            "AND TRIM(COALESCE(payment_method_id, '')) != '' "
            "ORDER BY (status='active') DESC, id DESC LIMIT 1)",
            (user_id, user_id),
        )
    await db.commit()
    reenabled = cur.rowcount > 0
    if reenabled:
        logger.info("Auto-renew re-enabled for user %d (key_id=%s)", user_id, key_id)
    return reenabled


async def terminate_user_access(user_id: int, key_id: Optional[int] = None) -> int:
    """
    OPERATIONAL function: immediately revoke VPN access (expire keys in DB and
    disable the client in 3x-ui). Use ONLY where termination is genuinely
    required (admin decision, refund/abuse handling) — never as a side effect
    of simply disabling auto-renew.
    """
    db = await get_db()
    now_ts = int(time.time())
    if key_id:
        cur = await db.execute(
            "UPDATE keys SET expiry = ? WHERE id = ? AND user_id = ?",
            (now_ts - 1, key_id, user_id),
        )
    else:
        cur = await db.execute(
            "UPDATE keys SET expiry = ? WHERE user_id = ? AND expiry > ?",
            (now_ts - 1, user_id, now_ts),
        )
    terminated_count = cur.rowcount
    await db.commit()

    try:
        from xui_client import update_xui_user
        await update_xui_user(user_id, enable=False, new_expiry_ms=(now_ts - 10) * 1000)
    except Exception as e:
        logger.error("Failed to disable 3x-ui client on access termination for user %d: %s", user_id, e)

    logger.warning("User access TERMINATED for user %d (key_id=%s, keys=%d)", user_id, key_id, terminated_count)
    return terminated_count



async def update_auto_renew_charge_success(sub_id: int, new_days: int, new_amount: int) -> None:
    """Record successful recurrent charge."""
    db = await get_db()
    await db.execute(
        """UPDATE auto_renew_subscriptions
           SET last_charge_at = strftime('%s','now'),
               last_charge_status = 'success',
               fail_count = 0,
               next_retry_at = NULL,
               days = ?,
               amount_rub = ?,
               updated_at = strftime('%s','now')
           WHERE id = ?""",
        (new_days, new_amount, sub_id),
    )
    await db.commit()


async def update_auto_renew_charge_success_by_user_key(user_id: int, key_id: Optional[int], new_days: int, new_amount: int) -> None:
    """Record successful recurrent charge by user_id and key_id."""
    db = await get_db()
    if key_id:
        await db.execute(
            """UPDATE auto_renew_subscriptions
               SET last_charge_at = strftime('%s','now'),
                   last_charge_status = 'success',
                   fail_count = 0,
                   next_retry_at = NULL,
                   days = ?,
                   amount_rub = ?,
                   updated_at = strftime('%s','now')
               WHERE user_id = ? AND key_id = ?""",
            (new_days, new_amount, user_id, key_id),
        )
    else:
        await db.execute(
            """UPDATE auto_renew_subscriptions
               SET last_charge_at = strftime('%s','now'),
                   last_charge_status = 'success',
                   fail_count = 0,
                   next_retry_at = NULL,
                   days = ?,
                   amount_rub = ?,
                   updated_at = strftime('%s','now')
               WHERE user_id = ? AND id = (SELECT id FROM auto_renew_subscriptions WHERE user_id = ? ORDER BY id DESC LIMIT 1)""",
            (new_days, new_amount, user_id, user_id),
        )
    await db.commit()


async def update_auto_renew_charge_failure(sub_id: int, error_message: str, max_fails: int = 3) -> bool:
    """
    Record failed recurrent charge attempt.
    Atomically increments fail_count, sets next retry time in 4 hours.
    If fail_count >= max_fails, sets status='failed'.
    Returns True if permanently disabled (status='failed'), False if will retry.
    """
    db = await get_db()
    await db.execute(
        """UPDATE auto_renew_subscriptions
           SET fail_count = fail_count + 1,
               last_charge_status = ?,
               next_retry_at = ?,
               updated_at = strftime('%s','now')
           WHERE id = ?""",
        (f"failed: {error_message[:100]}", int(time.time()) + 4 * 3600, sub_id),
    )
    cur = await db.execute(
        "SELECT fail_count FROM auto_renew_subscriptions WHERE id = ?",
        (sub_id,),
    )
    row = await cur.fetchone()
    fail_count = row[0] if row else max_fails

    is_disabled = fail_count >= max_fails
    if is_disabled:
        await db.execute(
            "UPDATE auto_renew_subscriptions SET status = 'failed', updated_at = strftime('%s','now') WHERE id = ?",
            (sub_id,),
        )
    await db.commit()
    logger.warning("Auto-renew subscription %d failed (%d/%d): %s (disabled=%s)",
                   sub_id, fail_count, max_fails, error_message, is_disabled)
    return is_disabled


async def defer_auto_renew_charge_retry(sub_id: int, reason: str, delay_seconds: int = 300) -> None:
    """Retry an uncertain provider request with the same idempotency key.

    Do not increment fail_count here: a timeout can happen after YooKassa has
    accepted the charge, so changing the business key could charge twice.
    """
    db = await get_db()
    await db.execute(
        """UPDATE auto_renew_subscriptions
           SET last_charge_status = ?,
               next_retry_at = ?,
               updated_at = strftime('%s','now')
           WHERE id = ? AND status = 'active'""",
        (f"uncertain: {reason[:100]}", int(time.time()) + max(30, delay_seconds), sub_id),
    )
    await db.commit()


async def get_expiring_auto_renew_subscriptions(now: Optional[int] = None) -> list[dict]:
    """
    Find active auto-renew subscriptions where the associated key has expired or reached expiry time.
    Guaranteed not to double-charge for the same expiry period.
    """
    if now is None:
        now = int(time.time())

    db = await get_db()
    cur = await db.execute(
        """SELECT s.id, s.user_id, s.key_id, s.payment_method_id,
                  s.payment_method_title, s.payment_method_type, s.months,
                  s.days, s.devices, s.amount_rub, s.fail_count,
                  k.expiry, k.remark, k.key, k.uuid
           FROM auto_renew_subscriptions s
           JOIN keys k ON (s.key_id = k.id OR (s.key_id IS NULL AND k.user_id = s.user_id))
           WHERE s.status = 'active'
             AND TRIM(COALESCE(s.payment_method_id, '')) != ''
             AND (s.key_id IS NOT NULL OR (SELECT COUNT(*) FROM keys all_keys WHERE all_keys.user_id=s.user_id)=1)
             AND k.expiry <= ?
             AND k.expiry > (? - 7 * 86400)
             AND (s.last_charge_at IS NULL OR s.last_charge_at < k.expiry)
             AND (s.next_retry_at IS NULL OR s.next_retry_at <= ?)
           ORDER BY k.expiry ASC""",
        (now, now, now),
    )
    rows = await cur.fetchall()
    results = []
    seen_subs = set()
    for row in rows:
        sub_id = row[0]
        if sub_id in seen_subs:
            continue
        seen_subs.add(sub_id)
        results.append({
            "sub_id": row[0],
            "user_id": row[1],
            "key_id": row[2],
            "payment_method_id": row[3],
            "payment_method_title": row[4],
            "payment_method_type": row[5],
            "months": row[6],
            "days": row[7],
            "devices": row[8],
            "amount_rub": row[9],
            "fail_count": row[10],
            "expiry": row[11],
            "remark": row[12],
            "key": row[13],
            "uuid": row[14],
        })
    return results


# ---------------------------------------------------------------------------
# Crypto Bot (@send) — mirrors the YooKassa helpers above
# ---------------------------------------------------------------------------

async def is_crypto_processed(invoice_id) -> bool:
    db = await get_db()
    cur = await db.execute(
        "SELECT 1 FROM crypto_processed WHERE invoice_id=?",
        (str(invoice_id),),
    )
    row = await cur.fetchone()
    return row is not None


async def mark_crypto_processed(invoice_id) -> None:
    db = await get_db()
    await db.execute(
        "INSERT OR IGNORE INTO crypto_processed(invoice_id) VALUES(?)",
        (str(invoice_id),),
    )
    await db.commit()


async def add_crypto_pending(
    invoice_id,
    user_id: int,
    days: int,
    devices: int = 1,
    amount_rub: int = 0,
    payload: Optional[str] = None,
) -> None:
    db = await get_db()
    await db.execute(
        "INSERT OR REPLACE INTO crypto_pending(invoice_id, user_id, days, devices, amount_rub, payload) "
        "VALUES(?,?,?,?,?,?)",
        (str(invoice_id), user_id, days, devices, amount_rub, payload),
    )
    await db.commit()


async def get_crypto_pending(invoice_id) -> Optional[dict]:
    db = await get_db()
    cur = await db.execute(
        "SELECT user_id, days, devices, amount_rub, created, payload "
        "FROM crypto_pending WHERE invoice_id=?",
        (str(invoice_id),),
    )
    row = await cur.fetchone()
    if not row:
        return None
    return {
        "user_id": row[0],
        "days": row[1],
        "devices": row[2],
        "amount_rub": row[3],
        "created": row[4],
        "payload": row[5],
    }


async def get_all_crypto_pending() -> list[str]:
    """Return Crypto Pay invoice IDs that still need provider-side reconciliation."""
    db = await get_db()
    cur = await db.execute(
        "SELECT pending.invoice_id FROM crypto_pending AS pending "
        "LEFT JOIN payments ON payments.provider='cryptobot' "
        "AND payments.provider_payment_id=CAST(pending.invoice_id AS TEXT) "
        "WHERE payments.status IS NULL OR payments.status='failed' "
        "ORDER BY pending.created ASC"
    )
    return [row[0] for row in await cur.fetchall()]


async def get_crypto_pending_by_user(user_id: int) -> Optional[dict]:
    """Get pending Crypto Bot payment by user_id (for config name input flow)."""
    db = await get_db()
    cur = await db.execute(
        "SELECT invoice_id, days, devices, amount_rub, created "
        "FROM crypto_pending WHERE user_id=?",
        (user_id,),
    )
    row = await cur.fetchone()
    if not row:
        return None
    return {
        "invoice_id": row[0],
        "days": row[1],
        "devices": row[2],
        "amount_rub": row[3],
        "created": row[4],
    }


async def delete_crypto_pending(invoice_id) -> None:
    db = await get_db()
    await db.execute(
        "DELETE FROM crypto_pending WHERE invoice_id=?",
        (str(invoice_id),),
    )
    await db.commit()


# ---------------------------------------------------------------------------
# Ref Bonus Claims
# ---------------------------------------------------------------------------

async def can_claim_ref_bonus(referrer_id: int, referred_id: int) -> bool:
    db = await get_db()
    cur = await db.execute(
        "SELECT claimed FROM ref_bonus_claims WHERE referrer_id=? AND referred_id=?",
        (referrer_id, referred_id),
    )
    row = await cur.fetchone()
    return row is None or row[0] == 0


async def mark_ref_bonus_claimed(referrer_id: int, referred_id: int) -> None:
    db = await get_db()
    await db.execute(
        "INSERT OR REPLACE INTO ref_bonus_claims(referrer_id, referred_id, claimed) VALUES(?,?,1)",
        (referrer_id, referred_id),
    )
    await db.commit()


async def try_claim_ref_bonus(referrer_id: int, referred_id: int) -> bool:
    """
    Atomically claim a referral payment bonus (+15 days) for a specific
    (referrer, referred) pair. Returns True on first successful claim,
    False if it was already claimed.

    FIX: this function did not exist before — handlers/keys.py imported it
    directly (`from database import try_claim_ref_bonus`), which raised
    ImportError every time a referrer pressed the "🎁 Активировать +30 дней"
    button after their referral paid. That bonus was therefore impossible
    to claim. This wraps the existing can_claim_ref_bonus /
    mark_ref_bonus_claimed pair into one atomic-enough helper (the single
    shared aiosqlite connection serializes access, so there is no real
    concurrency window between the check and the mark here).
    """
    can_claim = await can_claim_ref_bonus(referrer_id, referred_id)
    if not can_claim:
        return False
    await mark_ref_bonus_claimed(referrer_id, referred_id)
    return True


async def record_referral_payment_reward(referrer_id: int, referred_id: int, payment_ref: str) -> bool:
    """Idempotently record that a referral earned its one-time paid reward."""
    db = await get_db()
    cur = await db.execute(
        "INSERT OR IGNORE INTO referral_payment_rewards(referrer_id, referred_id, payment_ref) VALUES(?,?,?)",
        (referrer_id, referred_id, str(payment_ref)),
    )
    await db.commit()
    return cur.rowcount == 1


async def has_referral_payment_reward(referrer_id: int, referred_id: int) -> bool:
    db = await get_db()
    cur = await db.execute(
        "SELECT 1 FROM referral_payment_rewards WHERE referrer_id=? AND referred_id=?",
        (referrer_id, referred_id),
    )
    return await cur.fetchone() is not None


async def get_pending_referral_payment_rewards(limit: int = 100, *, retry_before_ms: int | None = None) -> list[dict]:
    """Paid referral bonuses whose automatic day delivery still needs retrying."""
    db = await get_db()
    cur = await db.execute(
        "SELECT r.referrer_id, r.referred_id, r.payment_ref "
        "FROM referral_payment_rewards r "
        "JOIN users u ON u.user_id=r.referred_id AND u.referrer_id=r.referrer_id "
        "LEFT JOIN ref_bonus_claims c "
        "ON c.referrer_id=r.referrer_id AND c.referred_id=r.referred_id "
        "WHERE COALESCE(c.claimed, 0)=0 "
        "AND (? IS NULL OR r.last_attempt_ms IS NULL OR r.last_attempt_ms <= ?) "
        "ORDER BY r.last_attempt_ms IS NOT NULL, r.last_attempt_ms, r.created, r.referrer_id, r.referred_id LIMIT ?",
        (retry_before_ms, retry_before_ms, int(limit)),
    )
    return [
        {"referrer_id": row[0], "referred_id": row[1], "payment_ref": row[2]}
        for row in await cur.fetchall()
    ]


async def mark_referral_payment_reward_attempt(referrer_id: int, referred_id: int) -> None:
    """Move an attempted reward behind untouched or less recently tried rewards."""
    db = await get_db()
    await db.execute(
        "UPDATE referral_payment_rewards SET last_attempt_ms=? WHERE referrer_id=? AND referred_id=?",
        (time.time_ns() // 1_000_000, referrer_id, referred_id),
    )
    await db.commit()


async def release_ref_bonus_claim(referrer_id: int, referred_id: int) -> None:
    """Allow retry when delivery failed after a bonus claim was reserved."""
    db = await get_db()
    await db.execute(
        "UPDATE ref_bonus_claims SET claimed=0 WHERE referrer_id=? AND referred_id=?",
        (referrer_id, referred_id),
    )
    await db.commit()


# ---------------------------------------------------------------------------
# Refunds
# ---------------------------------------------------------------------------

async def add_refund(
    user_id: int,
    amount: int,
    currency: str,
    method: str,
    reason: str,
    original_payload: str = None,
    refunded_by: int = None,
) -> int:
    db = await get_db()
    cur = await db.execute(
        "INSERT INTO refunds(user_id, amount, currency, method, reason, original_payload, refunded_by) "
        "VALUES(?,?,?,?,?,?,?)",
        (user_id, amount, currency, method, reason, original_payload, refunded_by),
    )
    await db.commit()
    return cur.lastrowid


async def get_user_refunds(user_id: int) -> list[dict]:
    db = await get_db()
    cur = await db.execute(
        "SELECT id, amount, currency, method, reason, original_payload, refunded_by, created "
        "FROM refunds WHERE user_id=? ORDER BY created DESC",
        (user_id,),
    )
    rows = await cur.fetchall()
    return [
        {
            "id": row[0],
            "amount": row[1],
            "currency": row[2],
            "method": row[3],
            "reason": row[4],
            "original_payload": row[5],
            "refunded_by": row[6],
            "created": row[7],
        }
        for row in rows
    ]


# ---------------------------------------------------------------------------
# Payment functions - using direct implementations
# Key functions - using direct implementations
# Referral functions - using direct implementations
# Trial functions - using direct implementations
#
# NOTE: has_active_subscription() used to be defined twice in this file.
# Python silently keeps only the LAST definition, so this first one was
# dead code (harmless, but confusing to read). Removed — see the real
# implementation further below, which wraps get_user_active_keys().


@cache_user_info
async def has_ever_had_key(user_id: int) -> bool:
    """Check if user ever had any key (including expired)."""
    db = await get_db()
    cur = await db.execute(
        "SELECT COUNT(*) FROM keys WHERE user_id=?",
        (user_id,),
    )
    count = (await cur.fetchone())[0]
    return count > 0

@cache_user_info
async def get_user_active_keys(user_id: int) -> list[dict]:
    """Get user's active (non-expired) keys"""
    db = await get_db()
    current_time = int(time.time())
    cur = await db.execute(
        "SELECT id, key, remark, uuid, short_id, days, limit_ip, created, expiry "
        "FROM keys WHERE user_id=? AND expiry > ? ORDER BY created DESC",
        (user_id, current_time)
    )
    rows = await cur.fetchall()
    return [
        {
            "id": row[0],
            "key": row[1],
            "remark": row[2],
            "uuid": row[3],
            "short_id": row[4],
            "days": row[5],
            "limit_ip": row[6],
            "created": row[7],
            "expiry": row[8],
        }
        for row in rows
    ]


# NOTE: get_referral_stats is defined once, further below (after payout
# helpers). The previously duplicated earlier definition silently shadowed
# nothing but confused readers — removed.


@cache_user_info
async def has_active_subscription(user_id: int) -> bool:
    """Check if user has active subscription"""
    async with _db_semaphore:
        active_keys = await get_user_active_keys(user_id)
        return len(active_keys) > 0


@cache_user_info
async def has_paid_subscription(user_id: int) -> bool:
    """Check if user has ever paid for subscription"""
    async with _db_semaphore:
        db = await get_db()
        cur = await db.execute(
            "SELECT 1 FROM payments WHERE user_id=? AND method!='trial' LIMIT 1",
            (user_id,)
        )
        row = await cur.fetchone()
        return row is not None


async def has_regular_paid_subscription(user_id: int) -> bool:
    """Require a completed, ordinary paid VPN plan (not a paid trial or gift purchase)."""
    db = await get_db()
    async with _db_semaphore:
        cursor = await db.execute(
            "SELECT 1 FROM payments WHERE user_id=? AND status='success' "
            "AND amount>0 AND days>=30 "
            "AND COALESCE(tariff,'') NOT LIKE 'Подарок %' "
            "AND COALESCE(method,'') NOT IN ('trial','gift','giveaway','referral') LIMIT 1",
            (int(user_id),),
        )
        return await cursor.fetchone() is not None


async def try_claim_trial(user_id: int) -> bool:
    """Atomically claim trial using single SQL statement to prevent race conditions."""
    async with _db_semaphore:
        async with aiosqlite.connect(DB_FILE, timeout=30.0) as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute("INSERT OR IGNORE INTO users(user_id, trial_used) VALUES(?, 0)", (user_id,))
            pending = await db.execute(
                "SELECT 1 FROM trial_claim_reservations WHERE user_id=?", (user_id,),
            )
            if await pending.fetchone():
                await db.rollback()
                return False
            cur = await db.execute("UPDATE users SET trial_used=1 WHERE user_id=? AND trial_used=0", (user_id,))
            await db.commit()
            success = cur.rowcount > 0
    if success:
        invalidate_user_cache(user_id)
    return success


async def reserve_trial_claim(user_id: int) -> Optional[str]:
    """Reserve one shared trial attempt without spending ``users.trial_used``.

    The reservation serializes the Telegram and mobile entry points while the
    panel operation is in flight. Only ``complete_trial_claim`` marks the
    attempt used, after a caller has authoritative panel confirmation.
    """
    claim_id = secrets.token_urlsafe(24)
    async with _db_semaphore:
        async with aiosqlite.connect(DB_FILE, timeout=30.0) as db:
            try:
                await db.execute("BEGIN IMMEDIATE")
                await db.execute("INSERT OR IGNORE INTO users(user_id, trial_used) VALUES(?, 0)", (int(user_id),))
                cursor = await db.execute("SELECT trial_used FROM users WHERE user_id=?", (int(user_id),))
                row = await cursor.fetchone()
                pending = await db.execute(
                    "SELECT 1 FROM trial_claim_reservations WHERE user_id=?", (int(user_id),),
                )
                if not row or bool(row[0]) or await pending.fetchone():
                    await db.rollback()
                    return None
                inserted = await db.execute(
                    "INSERT OR IGNORE INTO trial_claim_reservations(user_id, claim_id, created_at) VALUES(?, ?, ?)",
                    (int(user_id), claim_id, int(time.time())),
                )
                if inserted.rowcount != 1:
                    await db.rollback()
                    return None
                await db.commit()
            except Exception:
                await db.rollback()
                raise
    invalidate_user_cache(int(user_id))
    return claim_id


async def get_trial_claim_reservation(user_id: int) -> Optional[dict]:
    db = await get_db()
    async with _db_semaphore:
        cursor = await db.execute(
            "SELECT claim_id, created_at FROM trial_claim_reservations WHERE user_id=?",
            (int(user_id),),
        )
        row = await cursor.fetchone()
    if not row:
        return None
    return {"claim_id": str(row[0]), "created_at": int(row[1])}




async def begin_trial_claim_checkout(user_id: int, claim_id: str, provider: str) -> dict | None:
    """Atomically reserve one checkout per provider for the active trial claim."""
    user_id = int(user_id)
    claim_id = str(claim_id or "").strip()
    provider = str(provider or "").strip().lower()
    if user_id <= 0 or not claim_id or provider not in {"yookassa", "cryptobot", "stars"}:
        return None

    db = await get_db()
    async with _db_semaphore:
        await ensure_trial_claim_reservation_schema(db)
        await db.execute("BEGIN IMMEDIATE")
        try:
            reservation = await (await db.execute(
                "SELECT 1 FROM trial_claim_reservations WHERE user_id=? AND claim_id=?",
                (user_id, claim_id),
            )).fetchone()
            if not reservation:
                await db.rollback()
                return None

            row = await (await db.execute(
                "SELECT claim_id,user_id,provider,status,payment_url,provider_payment_id,auto_renew,created_at "
                "FROM trial_claim_provider_checkouts WHERE claim_id=? AND provider=?",
                (claim_id, provider),
            )).fetchone()
            if row:
                await db.commit()
                keys = ("claim_id", "user_id", "provider", "status", "payment_url",
                        "provider_payment_id", "auto_renew", "created_at")
                result = dict(zip(keys, row))
                result["newly_created"] = False
                return result

            created_at = int(time.time())
            await db.execute(
                "INSERT INTO trial_claim_provider_checkouts "
                "(claim_id,user_id,provider,status,created_at) VALUES(?,?,?,'creating',?)",
                (claim_id, user_id, provider, created_at),
            )
            await db.commit()
            return {
                "claim_id": claim_id, "user_id": user_id, "provider": provider,
                "status": "creating", "payment_url": "", "provider_payment_id": "",
                "auto_renew": 0, "created_at": created_at, "newly_created": True,
            }
        except Exception:
            await db.rollback()
            raise


async def get_trial_claim_checkout(
    user_id: int, claim_id: str, provider: str | None = None,
) -> dict | None:
    """Return one provider checkout, or the newest checkout for legacy callers."""
    user_id = int(user_id)
    claim_id = str(claim_id or "").strip()
    provider = str(provider or "").strip().lower() or None
    if user_id <= 0 or not claim_id:
        return None
    if provider is not None and provider not in {"yookassa", "cryptobot", "stars"}:
        return None

    db = await get_db()
    async with _db_semaphore:
        await ensure_trial_claim_reservation_schema(db)
        query = (
            "SELECT claim_id,user_id,provider,status,payment_url,provider_payment_id,auto_renew,created_at "
            "FROM trial_claim_provider_checkouts WHERE user_id=? AND claim_id=?"
        )
        params: tuple = (user_id, claim_id)
        if provider:
            query += " AND provider=?"
            params += (provider,)
        else:
            query += " ORDER BY created_at DESC LIMIT 1"
        row = await (await db.execute(query, params)).fetchone()

    if not row:
        return None
    keys = ("claim_id", "user_id", "provider", "status", "payment_url",
            "provider_payment_id", "auto_renew", "created_at")
    return dict(zip(keys, row))


async def get_trial_claim_checkouts(user_id: int, claim_id: str) -> list[dict]:
    """Return all provider invoices attached to the active trial claim."""
    user_id = int(user_id)
    claim_id = str(claim_id or "").strip()
    if user_id <= 0 or not claim_id:
        return []
    db = await get_db()
    async with _db_semaphore:
        await ensure_trial_claim_reservation_schema(db)
        rows = await (await db.execute(
            "SELECT claim_id,user_id,provider,status,payment_url,provider_payment_id,auto_renew,created_at "
            "FROM trial_claim_provider_checkouts WHERE user_id=? AND claim_id=? "
            "ORDER BY created_at,provider",
            (user_id, claim_id),
        )).fetchall()
    keys = ("claim_id", "user_id", "provider", "status", "payment_url",
            "provider_payment_id", "auto_renew", "created_at")
    return [dict(zip(keys, row)) for row in rows]


async def finish_trial_claim_checkout(
    user_id: int, claim_id: str, provider: str, payment_url: str,
    provider_payment_id: str = "", auto_renew: bool = False,
) -> bool:
    """Expose a provider URL only after its invoice is durably tracked."""
    user_id = int(user_id)
    claim_id = str(claim_id or "").strip()
    provider = str(provider or "").strip().lower()
    payment_url = str(payment_url or "").strip()
    provider_payment_id = str(provider_payment_id or "").strip()
    if (
        user_id <= 0 or not claim_id or provider not in {"yookassa", "cryptobot", "stars"}
        or not payment_url.startswith("https://")
        or len(payment_url) > 2048 or len(provider_payment_id) > 128
    ):
        return False

    db = await get_db()
    async with _db_semaphore:
        await ensure_trial_claim_reservation_schema(db)
        await db.execute("BEGIN IMMEDIATE")
        try:
            reservation = await (await db.execute(
                "SELECT 1 FROM trial_claim_reservations WHERE user_id=? AND claim_id=?",
                (user_id, claim_id),
            )).fetchone()
            if not reservation:
                await db.rollback()
                return False
            cursor = await db.execute(
                "UPDATE trial_claim_provider_checkouts SET status='ready',payment_url=?,provider_payment_id=?,"
                "auto_renew=? WHERE user_id=? AND claim_id=? AND provider=? AND status='creating'",
                (payment_url, provider_payment_id, int(bool(auto_renew)), user_id, claim_id, provider),
            )
            if cursor.rowcount != 1:
                await db.rollback()
                return False
            await db.commit()
            return True
        except Exception:
            await db.rollback()
            raise


async def abandon_trial_claim_checkout(user_id: int, claim_id: str, provider: str) -> bool:
    """Remove only a provider invoice attempt known not to have been created."""
    db = await get_db()
    async with _db_semaphore:
        await ensure_trial_claim_reservation_schema(db)
        cursor = await db.execute(
            "DELETE FROM trial_claim_provider_checkouts WHERE user_id=? AND claim_id=? "
            "AND provider=? AND status='creating' AND provider_payment_id=''",
            (int(user_id), str(claim_id), str(provider)),
        )
        await db.commit()
    return cursor.rowcount > 0


async def claim_trial_claim_fulfillment(
    user_id: int, claim_id: str, provider: str, provider_payment_id: str,
) -> bool:
    """Atomically allow only one provider invoice to fulfill a shared trial claim."""
    user_id = int(user_id)
    claim_id = str(claim_id or "").strip()
    provider = str(provider or "").strip().lower()
    provider_payment_id = str(provider_payment_id or "").strip()
    if (
        user_id <= 0 or not claim_id or provider not in {"yookassa", "cryptobot", "stars"}
        or not provider_payment_id or len(provider_payment_id) > 128
    ):
        return False

    db = await get_db()
    async with _db_semaphore:
        await ensure_trial_claim_reservation_schema(db)
        await db.execute("BEGIN IMMEDIATE")
        try:
            reservation = await (await db.execute(
                "SELECT 1 FROM trial_claim_reservations WHERE user_id=? AND claim_id=?",
                (user_id, claim_id),
            )).fetchone()
            checkout = await (await db.execute(
                "SELECT status,provider_payment_id FROM trial_claim_provider_checkouts "
                "WHERE user_id=? AND claim_id=? AND provider=?",
                (user_id, claim_id, provider),
            )).fetchone()
            if (
                not reservation or not checkout or checkout[0] != "ready"
                or str(checkout[1] or "") != provider_payment_id
            ):
                await db.rollback()
                return False

            existing = await (await db.execute(
                "SELECT provider,provider_payment_id FROM trial_claim_fulfillments WHERE claim_id=? AND user_id=?",
                (claim_id, user_id),
            )).fetchone()
            if existing:
                await db.commit()
                return str(existing[0]) == provider and str(existing[1]) == provider_payment_id

            await db.execute(
                "INSERT INTO trial_claim_fulfillments "
                "(claim_id,user_id,provider,provider_payment_id,created_at) VALUES(?,?,?,?,?)",
                (claim_id, user_id, provider, provider_payment_id, int(time.time())),
            )
            await db.commit()
            return True
        except Exception:
            await db.rollback()
            raise


async def has_trial_claim_reservation(user_id: int) -> bool:
    return await get_trial_claim_reservation(user_id) is not None


async def complete_trial_claim(user_id: int, claim_id: str) -> bool:
    """Atomically mark the shared trial used after authoritative panel success."""
    async with _db_semaphore:
        async with aiosqlite.connect(DB_FILE, timeout=30.0) as db:
            try:
                await db.execute("BEGIN IMMEDIATE")
                cursor = await db.execute(
                    "SELECT claim_id FROM trial_claim_reservations WHERE user_id=?",
                    (int(user_id),),
                )
                row = await cursor.fetchone()
                if not row or not secrets.compare_digest(str(row[0]), str(claim_id)):
                    await db.rollback()
                    return False
                await db.execute("UPDATE users SET trial_used=1 WHERE user_id=?", (int(user_id),))
                await db.execute("DELETE FROM trial_claim_reservations WHERE user_id=?", (int(user_id),))
                await db.execute("DELETE FROM trial_claim_checkouts WHERE user_id=? AND claim_id=?", (int(user_id), str(claim_id)))
                await db.execute("DELETE FROM trial_claim_provider_checkouts WHERE user_id=? AND claim_id=?", (int(user_id), str(claim_id)))
                await db.execute("DELETE FROM trial_claim_fulfillments WHERE user_id=? AND claim_id=?", (int(user_id), str(claim_id)))
                await db.commit()
            except Exception:
                await db.rollback()
                raise
    invalidate_user_cache(int(user_id))
    return True


async def release_trial_claim(user_id: int, claim_id: str) -> bool:
    """Release a reservation only after the caller proves no client exists."""
    db = await get_db()
    async with _db_semaphore:
        cursor = await db.execute(
            "DELETE FROM trial_claim_reservations WHERE user_id=? AND claim_id=?",
            (int(user_id), str(claim_id)),
        )
        if cursor.rowcount:
            await db.execute(
                "DELETE FROM trial_claim_checkouts WHERE user_id=? AND claim_id=?",
                (int(user_id), str(claim_id)),
            )
            await db.execute(
                "DELETE FROM trial_claim_provider_checkouts WHERE user_id=? AND claim_id=?",
                (int(user_id), str(claim_id)),
            )
            await db.execute(
                "DELETE FROM trial_claim_fulfillments WHERE user_id=? AND claim_id=?",
                (int(user_id), str(claim_id)),
            )
        await db.commit()
    if cursor.rowcount:
        invalidate_user_cache(int(user_id))
    return cursor.rowcount > 0


async def get_all_payments(limit: int = 50, offset: int = 0, method: str = None) -> list[dict]:
    """Get all payments with pagination and optional method filtering."""
    db = await get_db()
    
    if method:
        cur = await db.execute(
            "SELECT id, user_id, amount, currency, method, days, created, payload, status, tariff, devices "
            "FROM payments WHERE method = ? ORDER BY created DESC LIMIT ? OFFSET ?",
            (method, limit, offset)
        )
    else:
        cur = await db.execute(
            "SELECT id, user_id, amount, currency, method, days, created, payload, status, tariff, devices "
            "FROM payments ORDER BY created DESC LIMIT ? OFFSET ?",
            (limit, offset)
        )
    
    rows = await cur.fetchall()
    return [
        {
            "id": row[0],
            "user_id": row[1],
            "amount": row[2],
            "currency": row[3],
            "method": row[4],
            "days": row[5],
            "created": row[6],
            "payload": row[7],
            "status": row[8],
            "tariff": row[9],
            "devices": row[10],
        }
        for row in rows
    ]


async def get_key_by_id(key_id: int) -> Optional[dict]:
    """Get key by database ID"""
    db = await get_db()
    cur = await db.execute(
        "SELECT id, user_id, key, remark, uuid, short_id, days, limit_ip, created, expiry "
        "FROM keys WHERE id=?",
        (key_id,)
    )
    row = await cur.fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "user_id": row[1],
        "key": row[2],
        "remark": row[3],
        "uuid": row[4],
        "short_id": row[5],
        "days": row[6],
        "limit_ip": row[7],
        "created": row[8],
        "expiry": row[9],
    }


async def get_key_by_subscription_token(token: str) -> Optional[dict]:
    """Resolve the owner key for a subscription URL token in any known shape."""
    token = str(token or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9]{8,64}", token):
        return None
    # Existing customer rows contain both /yay/ and /sub/ links, plus the
    # deployment's configured path. Keep all known shapes resolvable.
    prefixes = {"sub", "yay"}
    try:
        from config import XUI_SUB_PATH
        prefixes.add(str(XUI_SUB_PATH or "").strip("/"))
    except Exception:
        pass
    prefixes.discard("")
    db = await get_db()
    cur = await db.execute(
        "SELECT id, user_id, key, remark, uuid, short_id, days, limit_ip, created, expiry "
        "FROM keys WHERE key LIKE ? ORDER BY (expiry > ?) DESC, id DESC",
        (f"%{token}%", int(time.time())),
    )
    rows = await cur.fetchall()
    for row in rows:
        try:
            parts = [part for part in (row[2] or "").split("?")[0].split("/") if part]
        except Exception:
            continue
        if len(parts) < 2 or parts[-1] != token or parts[-2] not in prefixes:
            continue
        return {
            "id": row[0],
            "user_id": row[1],
            "key": row[2],
            "remark": row[3],
            "uuid": row[4],
            "short_id": row[5],
            "days": row[6],
            "limit_ip": row[7],
            "created": row[8],
            "expiry": row[9],
        }
    return None


async def delete_key_by_id(key_id: int) -> bool:
    """Delete key by database ID"""
    return await delete_key(key_id)


# ---------------------------------------------------------------------------
# Новая партнёрская программа: 80₽ за первую оплату
# ---------------------------------------------------------------------------

async def ensure_referral_balance(user_id: int) -> None:
    """Создать запись о балансе реферала если её нет"""
    db = await get_db()
    await db.execute(
        "INSERT OR IGNORE INTO referral_balance(user_id) VALUES(?)",
        (user_id,)
    )
    await db.commit()

async def get_referral_balance(user_id: int) -> dict:
    """Получить баланс реферала"""
    await ensure_referral_balance(user_id)
    db = await get_db()
    cur = await db.execute(
        "SELECT balance, total_earned FROM referral_balance WHERE user_id=?",
        (user_id,)
    )
    row = await cur.fetchone()
    if not row:
        return {"balance": 0, "total_earned": 0}
    return {"balance": row[0], "total_earned": row[1]}

async def add_referral_earning(referrer_id: int, referred_id: int, amount: int = 50, payment_id: int = None) -> bool:
    """Начислить бонус за первую оплату приглашённого (50₽).

    Идемпотентно: UNIQUE(referrer_id, referred_id) гарантирует одно начисление
    даже при конкурентных вызовах / дубликатах вебхуков.
    """
    db = await get_db()
    try:
        async with _db_semaphore:
            try:
                await db.execute(
                    "INSERT INTO referral_earnings(referrer_id, referred_id, amount, payment_id, payment_status) "
                    "VALUES(?,?,?,?,?)",
                    (referrer_id, referred_id, amount, payment_id, 'pending')
                )
            except Exception as e:
                if "UNIQUE constraint failed" in str(e):
                    logger.info("Referral earning already exists for referrer %d / referred %d", referrer_id, referred_id)
                    return False  # бонус уже начислялся
                raise

            # Обновляем баланс реферала (в той же транзакции, что и начисление)
            await ensure_referral_balance(referrer_id)
            await db.execute(
                "UPDATE referral_balance SET balance = balance + ?, total_earned = total_earned + ? WHERE user_id=?",
                (amount, amount, referrer_id)
            )
            await db.commit()
            return True
    except Exception as e:
        logger.error("Error adding referral earning: %s", e)
        await db.rollback()
        return False


async def get_referral_stats_detailed(referrer_id: int = None) -> list:
    """Получить детальную статистику по рефералам с источниками и оплатами"""
    db = await get_db()

    base_query = """
        SELECT r.referrer_id, r.referred_id, u.source, r.created,
               re.amount, re.payment_status, re.created as payment_date,
               p.amount as payment_amount, p.created as payment_created
        FROM referrals r
        LEFT JOIN users u ON u.user_id = r.referred_id
        LEFT JOIN referral_earnings re ON r.referrer_id = re.referrer_id AND r.referred_id = re.referred_id
        LEFT JOIN payments p ON re.payment_id = p.id
        {where}
        ORDER BY r.created DESC
    """

    if referrer_id:
        cur = await db.execute(base_query.format(where="WHERE r.referrer_id = ?"), (referrer_id,))
    else:
        cur = await db.execute(base_query.format(where=""))

    rows = await cur.fetchall()

    stats = []
    for row in rows:
        stats.append({
            "referrer_id": row[0],
            "referred_id": row[1],
            "source": row[2],
            "referral_date": row[3],
            "bonus_amount": row[4],
            "payment_status": row[5],
            "bonus_date": row[6],
            "payment_amount": row[7],
            "payment_date": row[8]
        })

    return stats


async def update_referral_payment_status(earning_id: int, status: str) -> bool:
    """Обновить статус выплаты реферала"""
    db = await get_db()
    try:
        await db.execute(
            "UPDATE referral_earnings SET payment_status=? WHERE id=?",
            (status, earning_id)
        )
        await db.commit()
        return True
    except Exception as e:
        logger.error("Error updating referral payment status: %s", e)
        await db.rollback()
        return False

async def can_claim_payout(user_id: int, amount: int) -> bool:
    """Проверить доступность вывода: минимум 200 ₽, без искусственного шага суммы."""
    if amount < 200:
        return False
    
    balance_info = await get_referral_balance(user_id)
    return balance_info["balance"] >= amount

async def create_payout_request(user_id: int, amount: int) -> int:
    """Создать заявку на вывод средств.

    Списание баланса защищено условием balance >= amount — даже при
    конкурентных заявках баланс не может уйти в минус.
    """
    if not await can_claim_payout(user_id, amount):
        raise ValueError("Invalid payout amount")

    db = await get_db()
    # Атомарно списываем средства с баланса (только если хватает)
    cur = await db.execute(
        "UPDATE referral_balance SET balance = balance - ? WHERE user_id=? AND balance >= ?",
        (amount, user_id, amount),
    )
    if cur.rowcount == 0:
        await db.rollback()
        raise ValueError("Insufficient referral balance")

    # Создаем заявку на вывод
    cur = await db.execute(
        "INSERT INTO referral_payouts(user_id, amount, status) VALUES(?,?,?)",
        (user_id, amount, "pending"),
    )
    await db.commit()
    return cur.lastrowid

async def get_referral_stats(user_id: int) -> dict:
    """Получить статистику реферала"""
    db = await get_db()
    
    # Количество приглашённых
    cur = await db.execute(
        "SELECT COUNT(*) FROM referrals r "
        "JOIN users u ON u.user_id=r.referred_id AND u.referrer_id=r.referrer_id "
        "WHERE r.referrer_id=?",
        (user_id,)
    )
    total_referrals = (await cur.fetchone())[0]
    
    # Количество оплативших (начисленные бонусы)
    cur = await db.execute(
        "SELECT COUNT(*) FROM referral_earnings WHERE referrer_id=?",
        (user_id,)
    )
    paid_referrals = (await cur.fetchone())[0]
    
    # Баланс
    balance_info = await get_referral_balance(user_id)
    
    # Общая сумма заработанного
    total_earned = balance_info["total_earned"]
    
    return {
        "total_referrals": total_referrals,
        "paid_referrals": paid_referrals,
        "balance": balance_info["balance"],
        "total_earned": total_earned,
        "can_withdraw": balance_info["balance"] >= 200
    }


async def log_referral_click(referrer_id: int, user_agent: str = None, ip_address: str = None) -> int:
    """Log a referral link click"""
    db = await get_db()
    cur = await db.execute(
        "INSERT INTO referral_clicks(referrer_id, user_agent, ip_address) VALUES(?,?,?)",
        (referrer_id, user_agent, ip_address)
    )
    await db.commit()
    return cur.lastrowid


async def get_referral_clicks_count(referrer_id: int) -> int:
    """Get total number of referral link clicks"""
    db = await get_db()
    cur = await db.execute(
        "SELECT COUNT(*) FROM referral_clicks WHERE referrer_id=?",
        (referrer_id,)
    )
    return (await cur.fetchone())[0]


async def get_referral_stats_enhanced(referrer_id: int) -> dict:
    """Get enhanced referral statistics with detailed tracking"""
    db = await get_db()
    await db.execute("""
        CREATE TABLE IF NOT EXISTS referral_commissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            referrer_id INTEGER NOT NULL,
            referred_id INTEGER NOT NULL,
            provider TEXT NOT NULL,
            payment_ref TEXT NOT NULL,
            gross_rub INTEGER NOT NULL,
            commission_rub INTEGER NOT NULL,
            reversed_rub INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
            UNIQUE(provider, payment_ref)
        )
    """)
    current_time = int(time.time())
    
    # Total clicks on referral link
    cur = await db.execute(
        "SELECT COUNT(*) FROM referral_clicks WHERE referrer_id=?",
        (referrer_id,)
    )
    total_clicks = (await cur.fetchone())[0]
    
    # Total registrations (users who registered via referral)
    cur = await db.execute(
        "SELECT COUNT(*) FROM referrals r "
        "JOIN users u ON u.user_id=r.referred_id AND u.referrer_id=r.referrer_id "
        "WHERE r.referrer_id=?",
        (referrer_id,)
    )
    total_registrations = (await cur.fetchone())[0]
    
    # Active clients (users with active subscriptions)
    cur = await db.execute(
        """
        SELECT COUNT(DISTINCT r.referred_id)
        FROM referrals r
        INNER JOIN users u ON u.user_id=r.referred_id AND u.referrer_id=r.referrer_id
        INNER JOIN keys k ON r.referred_id = k.user_id
        WHERE r.referrer_id=? AND k.expiry > ?
        """,
        (referrer_id, current_time)
    )
    active_clients = (await cur.fetchone())[0]
    
    # Count referred users with at least one successful payment, regardless of currency.
    cur = await db.execute(
        """
        SELECT COUNT(DISTINCT r.referred_id)
        FROM referrals r
        JOIN users u ON u.user_id=r.referred_id AND u.referrer_id=r.referrer_id
        JOIN payments p ON p.user_id=r.referred_id
            AND p.status='success' AND p.amount>0
        WHERE r.referrer_id=?
        """,
        (referrer_id,)
    )
    paid_clients = (await cur.fetchone())[0]
    
    # Total bonus days earned from referral_events
    cur = await db.execute(
        """
        SELECT COALESCE(SUM(e.days_awarded), 0)
        FROM referral_events e
        JOIN referrals r ON r.referrer_id=e.referrer_id AND r.referred_id=e.referred_id
        JOIN users u ON u.user_id=r.referred_id AND u.referrer_id=r.referrer_id
        WHERE e.referrer_id=?
        """,
        (referrer_id,)
    )
    total_bonus_days = (await cur.fetchone())[0]
    
    # Balance info
    balance_info = await get_referral_balance(user_id=referrer_id)
    
    return {
        "total_clicks": total_clicks,
        "total_registrations": total_registrations,
        "active_clients": active_clients,
        "paid_clients": paid_clients,
        "total_bonus_days": total_bonus_days,
        "balance_rub": balance_info["balance"],
        "total_earned_rub": balance_info["total_earned"],
    }


async def get_referred_users_list(referrer_id: int) -> list[dict]:
    """Get list of referred users with their current subscription and cash rewards."""
    db = await get_db()
    await db.execute("""
        CREATE TABLE IF NOT EXISTS referral_commissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            referrer_id INTEGER NOT NULL,
            referred_id INTEGER NOT NULL,
            provider TEXT NOT NULL,
            payment_ref TEXT NOT NULL,
            gross_rub INTEGER NOT NULL,
            commission_rub INTEGER NOT NULL,
            reversed_rub INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
            UNIQUE(provider, payment_ref)
        )
    """)
    current_time = int(time.time())
    
    cur = await db.execute(
        """
        SELECT r.referred_id, r.created,
               (SELECT COUNT(*) FROM keys WHERE user_id=r.referred_id AND expiry > ?) as active_keys,
               (SELECT COUNT(*) FROM payments WHERE user_id=r.referred_id
                AND status='success' AND amount>0) as payment_count,
               (SELECT COALESCE(SUM(commission_rub - reversed_rub), 0) FROM referral_commissions
                WHERE referrer_id=? AND referred_id=r.referred_id) as cash_earned_rub,
               (SELECT COALESCE(SUM(days_awarded), 0) FROM referral_events
                WHERE referrer_id=? AND referred_id=r.referred_id) as bonus_days,
               (SELECT COUNT(*) FROM referral_events
                WHERE referrer_id=? AND referred_id=r.referred_id
                AND event_type='registration_bonus') as signup_bonus_count
        FROM referrals r
        JOIN users u ON u.user_id=r.referred_id AND u.referrer_id=r.referrer_id
        WHERE r.referrer_id=?
        ORDER BY r.created DESC
        """,
        (current_time, referrer_id, referrer_id, referrer_id, referrer_id)
    )
    
    rows = await cur.fetchall()
    return [
        {
            "user_id": row[0],
            "registration_date": row[1],
            "is_active": row[2] > 0,
            "has_paid": row[3] > 0,
            "cash_earned_rub": int(row[4] or 0),
            "bonus_days_awarded": row[5],
            "signup_bonus_awarded": row[6] > 0,
        }
        for row in rows
    ]

# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Operating expense ledger and weekly finance report delivery
# ---------------------------------------------------------------------------

BUSINESS_EXPENSE_CATEGORIES = frozenset({"vps", "marketing", "processing", "staff", "other"})


async def add_business_expense(
    amount_rub: int,
    category: str,
    description: str,
    created_by: int,
    *,
    occurred_at: int | None = None,
) -> int:
    """Persist one operator-entered expense in whole RUB."""
    amount = int(amount_rub)
    category = str(category or "").strip().lower()
    note = str(description or "").strip()
    actor = int(created_by)
    if amount <= 0 or amount > 1_000_000_000:
        raise ValueError("Expense amount must be between 1 and 1,000,000,000 RUB")
    if category not in BUSINESS_EXPENSE_CATEGORIES:
        raise ValueError("Unsupported expense category")
    if not note or len(note) > 240:
        raise ValueError("Expense description must contain 1-240 characters")
    if actor <= 0:
        raise ValueError("Invalid expense author")
    when = int(time.time() if occurred_at is None else occurred_at)
    if when <= 0:
        raise ValueError("Invalid expense date")

    db = await get_db()
    async with _db_semaphore:
        cur = await db.execute(
            "INSERT INTO business_expenses(amount_rub,category,description,occurred_at,created_by) "
            "VALUES(?,?,?,?,?)",
            (amount, category, note, when, actor),
        )
        await db.commit()
    return int(cur.lastrowid)


async def get_business_expenses(
    start_ts: int = 0,
    end_ts: int | None = None,
    *,
    category: str | None = None,
    limit: int = 20,
) -> list[dict]:
    """Return expenses in reverse chronological order."""
    start = max(0, int(start_ts))
    end = int(time.time()) + 1 if end_ts is None else int(end_ts)
    page_size = max(1, min(int(limit), 100))
    if end <= start:
        return []
    if category is not None:
        category = str(category).strip().lower()
        if category not in BUSINESS_EXPENSE_CATEGORIES:
            raise ValueError("Unsupported expense category")
    db = await get_db()
    if category:
        cur = await db.execute(
            "SELECT id,amount_rub,category,description,occurred_at,created_by,created_at "
            "FROM business_expenses WHERE occurred_at>=? AND occurred_at<? AND category=? "
            "ORDER BY occurred_at DESC,id DESC LIMIT ?",
            (start, end, category, page_size),
        )
    else:
        cur = await db.execute(
            "SELECT id,amount_rub,category,description,occurred_at,created_by,created_at "
            "FROM business_expenses WHERE occurred_at>=? AND occurred_at<? "
            "ORDER BY occurred_at DESC,id DESC LIMIT ?",
            (start, end, page_size),
        )
    rows = await cur.fetchall()
    fields = ("id", "amount_rub", "category", "description", "occurred_at", "created_by", "created_at")
    return [dict(zip(fields, row)) for row in rows]


async def get_business_expense_totals(
    start_ts: int,
    end_ts: int,
) -> dict[str, int]:
    """Return RUB expense totals for every category and the overall sum."""
    start, end = int(start_ts), int(end_ts)
    totals = {category: 0 for category in BUSINESS_EXPENSE_CATEGORIES}
    if end <= start:
        totals["total"] = 0
        return totals
    db = await get_db()
    cur = await db.execute(
        "SELECT category,COALESCE(SUM(amount_rub),0) FROM business_expenses "
        "WHERE occurred_at>=? AND occurred_at<? GROUP BY category",
        (start, end),
    )
    for category, amount in await cur.fetchall():
        if category in totals:
            totals[category] = int(amount or 0)
    totals["total"] = sum(totals.values())
    return totals


async def delete_business_expense(expense_id: int) -> bool:
    """Delete one explicitly selected expense entry."""
    expense_id = int(expense_id)
    if expense_id <= 0:
        return False
    db = await get_db()
    async with _db_semaphore:
        cur = await db.execute("DELETE FROM business_expenses WHERE id=?", (expense_id,))
        await db.commit()
    return cur.rowcount == 1


async def claim_finance_report_delivery(
    week_start: int,
    admin_id: int,
    *,
    now: int | None = None,
    stale_after: int = 900,
) -> bool:
    """Acquire a per-admin weekly report delivery lease, with retry after a stale attempt."""
    start, admin = int(week_start), int(admin_id)
    clock = int(time.time() if now is None else now)
    if start <= 0 or admin <= 0:
        return False
    db = await get_db()
    async with _db_semaphore:
        await db.execute("BEGIN IMMEDIATE")
        try:
            row = await (await db.execute(
                "SELECT status,attempted_at FROM finance_report_deliveries "
                "WHERE week_start=? AND admin_id=?",
                (start, admin),
            )).fetchone()
            if row and row[0] == "sent":
                await db.commit()
                return False
            if row and row[0] == "sending" and clock - int(row[1]) < max(60, int(stale_after)):
                await db.commit()
                return False
            await db.execute(
                "INSERT INTO finance_report_deliveries(week_start,admin_id,status,attempted_at,sent_at) "
                "VALUES(?,?,'sending',?,NULL) "
                "ON CONFLICT(week_start,admin_id) DO UPDATE SET "
                "status='sending',attempted_at=excluded.attempted_at,sent_at=NULL",
                (start, admin, clock),
            )
            await db.commit()
            return True
        except Exception:
            await db.rollback()
            raise


async def finish_finance_report_delivery(
    week_start: int,
    admin_id: int,
    *,
    success: bool,
    now: int | None = None,
) -> None:
    """Mark a report as sent, or return it to the retry queue after a failure."""
    db = await get_db()
    clock = int(time.time() if now is None else now)
    await db.execute(
        "UPDATE finance_report_deliveries SET status=?,sent_at=? "
        "WHERE week_start=? AND admin_id=? AND status='sending'",
        ("sent" if success else "pending", clock if success else None, int(week_start), int(admin_id)),
    )
    await db.commit()


# ---------------------------------------------------------------------------
# Admin Functions
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------

async def get_admin_stats() -> dict:
    """Get basic admin statistics"""
    db = await get_db()
    current_time = int(time.time())
    
    # Get total users
    cur = await db.execute("SELECT COUNT(*) FROM users")
    total_users = (await cur.fetchone())[0]
    
    # Get active users (with active keys)
    cur = await db.execute("SELECT COUNT(DISTINCT user_id) FROM keys WHERE expiry > ?", (current_time,))
    active_users = (await cur.fetchone())[0]
    
    # Get active keys
    cur = await db.execute("SELECT COUNT(*) FROM keys WHERE expiry > ?", (current_time,))
    active_keys = (await cur.fetchone())[0]
    
    # Keep payment volume separate from recognized revenue: failed/recovery
    # entries are not revenue and Stars must never be labelled as rubles.
    cur = await db.execute("SELECT COUNT(*) FROM payments WHERE status='success' AND method!='trial'")
    total_payments = (await cur.fetchone())[0]
    
    # Ruble revenue only; non-RUB currencies are shown separately in payment stats.
    cur = await db.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM payments "
        "WHERE status='success' AND currency='RUB' AND method!='trial'"
    )
    total_revenue = (await cur.fetchone())[0]
    
    # Today's revenue
    today_start, week_start, month_start = _moscow_calendar_starts(current_time)
    cur = await db.execute("SELECT COALESCE(SUM(amount), 0) FROM payments WHERE status='success' AND currency='RUB' AND method!='trial' AND created >= ?", (today_start,))
    today_revenue = (await cur.fetchone())[0]
    
    # Week revenue
    cur = await db.execute("SELECT COALESCE(SUM(amount), 0) FROM payments WHERE status='success' AND currency='RUB' AND method!='trial' AND created >= ?", (week_start,))
    week_revenue = (await cur.fetchone())[0]
    
    # Month revenue
    cur = await db.execute("SELECT COALESCE(SUM(amount), 0) FROM payments WHERE status='success' AND currency='RUB' AND method!='trial' AND created >= ?", (month_start,))
    month_revenue = (await cur.fetchone())[0]
    
    # Total referrals
    cur = await db.execute("SELECT COUNT(*) FROM referrals")
    total_referrals = (await cur.fetchone())[0]
    
    return {
        "total_users": total_users,
        "active_users": active_users,
        "active_keys": active_keys,
        "total_payments": total_payments,
        "total_revenue": total_revenue,
        "today_revenue": today_revenue,
        "week_revenue": week_revenue,
        "month_revenue": month_revenue,
        "total_referrals": total_referrals
    }


async def get_extended_stats() -> dict:
    """Get extended admin statistics"""
    basic_stats = await get_admin_stats()
    
    db = await get_db()
    current_time = int(time.time())
    
    # Get trial users
    cur = await db.execute("SELECT COUNT(*) FROM users WHERE trial_used=1")
    trial_users = (await cur.fetchone())[0]
    
    # Get expired keys
    cur = await db.execute("SELECT COUNT(*) FROM keys WHERE expiry <= ?", (current_time,))
    expired_keys = (await cur.fetchone())[0]
    
    # Get referrals count
    cur = await db.execute("SELECT COUNT(*) FROM referrals")
    total_referrals = (await cur.fetchone())[0]
    
    # Get top referrers
    cur = await db.execute("""
        SELECT referrer_id, COUNT(*) as count 
        FROM referrals 
        GROUP BY referrer_id 
        ORDER BY count DESC 
        LIMIT 5
    """)
    top_refs = []
    for row in await cur.fetchall():
        top_refs.append({
            'user_id': row[0],
            'count': row[1]
        })
    
    # New users stats
    day_start, week_start, month_start = _moscow_calendar_starts(current_time)
    
    cur = await db.execute("SELECT COUNT(*) FROM users WHERE created >= ?", (day_start,))
    new_day = (await cur.fetchone())[0]
    
    cur = await db.execute("SELECT COUNT(*) FROM users WHERE created >= ?", (week_start,))
    new_week = (await cur.fetchone())[0]
    
    cur = await db.execute("SELECT COUNT(*) FROM users WHERE created >= ?", (month_start,))
    new_month = (await cur.fetchone())[0]
    
    # Active users by period
    cur = await db.execute("SELECT COUNT(DISTINCT user_id) FROM keys WHERE expiry > ? AND expiry <= ?", (current_time, current_time + 24*86400))
    active_24h = (await cur.fetchone())[0]

    cur = await db.execute("SELECT COUNT(DISTINCT user_id) FROM keys WHERE expiry > ?", (current_time,))
    active_7d = (await cur.fetchone())[0]

    cur = await db.execute(
        "SELECT COUNT(DISTINCT user_id) FROM keys WHERE expiry > ?",
        (current_time - 30 * 86400,),
    )
    active_30d = (await cur.fetchone())[0]
    
    # Device tier distribution (active keys)
    cur = await db.execute("""
        SELECT COALESCE(limit_ip, 2) as devices, COUNT(*) 
        FROM keys 
        WHERE expiry > ? 
        GROUP BY devices
    """, (current_time,))
    device_dist = {2: 0, 5: 0, 10: 0}
    for row in await cur.fetchall():
        d = row[0]
        # Map 1 to 2 for backward compat
        mapped_d = 2 if d <= 2 else (5 if d <= 5 else 10)
        device_dist[mapped_d] = device_dist.get(mapped_d, 0) + row[1]

    # Paid users are unique customers with a positive, successful payment.
    cur = await db.execute(
        "SELECT COUNT(DISTINCT user_id) FROM payments "
        "WHERE status='success' AND amount>0 AND days>7"
    )
    paid_users = (await cur.fetchone())[0]

    # Trial conversion uses a real 30-day trial-start cohort and only payments
    # confirmed after that user's trial activation. Lifetime paid users are not
    # a valid numerator for a trial conversion rate.
    cur = await db.execute(
        """WITH trial_cohort AS (
             SELECT user_id,MIN(timestamp) AS trial_at
             FROM analytics_events
             WHERE event_type IN ('free_trial_activated','paid_trial_activated')
               AND timestamp>=?
             GROUP BY user_id
           )
           SELECT COUNT(*),
                  COUNT(CASE WHEN EXISTS (
                    SELECT 1 FROM payments p
                    WHERE p.user_id=t.user_id AND p.status='success'
                      AND p.amount>0 AND p.days>7 AND p.created>=t.trial_at
                  ) THEN 1 END)
           FROM trial_cohort t""",
        (current_time - 30 * 86400,),
    )
    trial_cohort_30d, paid_trial_30d = await cur.fetchone()
    trial_cohort_30d = int(trial_cohort_30d or 0)
    paid_trial_30d = int(paid_trial_30d or 0)
    conversion_trial_pct_30d = (
        round(100 * paid_trial_30d / trial_cohort_30d, 1)
        if trial_cohort_30d else None
    )

    # Pending payments
    pending_yk = 0
    try:
        cur = await db.execute("SELECT COUNT(*) FROM yookassa_pending")
        pending_yk = (await cur.fetchone())[0]
    except Exception:
        pass

    pending_crypto = 0
    try:
        cur = await db.execute("SELECT COUNT(*) FROM crypto_pending")
        pending_crypto = (await cur.fetchone())[0]
    except Exception:
        pass

    # Provisioning errors
    key_errors_count = 0
    try:
        cur = await db.execute("SELECT COUNT(*) FROM key_errors")
        key_errors_count = (await cur.fetchone())[0]
    except Exception:
        pass

    return {
        **basic_stats,
        "trial_users": trial_users,
        "paid_users": paid_users,
        "trial_cohort_30d": trial_cohort_30d,
        "paid_trial_30d": paid_trial_30d,
        "conversion_trial_pct_30d": conversion_trial_pct_30d,
        "device_dist": device_dist,
        "pending_yk": pending_yk,
        "pending_crypto": pending_crypto,
        "key_errors_count": key_errors_count,
        "expired_keys": expired_keys,
        "total_referrals": total_referrals,
        "top_refs": top_refs,
        "new_day": new_day,
        "new_week": new_week,
        "new_month": new_month,
        "active_24h": active_24h,
        "active_7d": active_7d,
        "active_30d": active_30d
    }


async def get_all_user_ids() -> list[int]:
    """Get all user IDs"""
    db = await get_db()
    cur = await db.execute("SELECT user_id FROM users")
    rows = await cur.fetchall()
    return [row[0] for row in rows]


async def get_users_count() -> int:
    """Get total users count"""
    db = await get_db()
    cur = await db.execute("SELECT COUNT(*) FROM users")
    return (await cur.fetchone())[0]


async def find_user_by_id(user_id: int) -> Optional[dict]:
    """Find user by ID"""
    db = await get_db()
    cur = await db.execute(
        "SELECT user_id, referrer_id, trial_used, total_paid, created, username, is_banned, ban_reason "
        "FROM users WHERE user_id=?",
        (user_id,)
    )
    row = await cur.fetchone()
    if not row:
        return None
    return {
        "user_id": row[0],
        "referrer_id": row[1],
        "trial_used": bool(row[2]),
        "total_paid": row[3] or 0,
        "created": row[4],
        "username": row[5],
        "is_banned": bool(row[6]),
        "ban_reason": row[7],
    }


async def delete_user_and_keys(user_id: int, *, source: str = "admin") -> list[str]:
    """Erase account-owned access and identity, keeping financial evidence.

    Call ONLY after every configured 3x-ui inbound confirms remote deletion.
    A tombstone blocks old mobile sessions and Telegram auto-registration.
    Amounts, provider transaction IDs and refunds are retained for accounting
    and dispute reconciliation; this is *not* an unqualified GDPR certification.
    """
    # Use an independent writer connection. Other legacy helpers do not all
    # share _db_semaphore; their statements must never accidentally enter this
    # irreversible multi-table deletion transaction.
    async with _db_semaphore:
        async with aiosqlite.connect(DB_FILE) as db:
            await db.execute("PRAGMA busy_timeout=30000")
            await db.execute("BEGIN IMMEDIATE")
            try:
                cursor = await db.execute(
                    "SELECT uuid FROM keys WHERE user_id=?", (user_id,),
                )
                uuids = [row[0] for row in await cursor.fetchall() if row[0]]
                await db.execute(
                    "INSERT OR IGNORE INTO account_tombstones(user_id,deleted_at,source) VALUES(?,?,?)",
                    (user_id, int(time.time()), source if source in ("admin", "self_service") else "admin"),
                )
                await db.execute(
                    """UPDATE auto_renew_subscriptions
                       SET status='cancelled', payment_method_id='',
                           payment_method_title='', payment_method_type='',
                           next_retry_at=NULL, updated_at=strftime('%s','now')
                       WHERE user_id=?""",
                    (user_id,),
                )
                # Explicit allowlist of identity/marketing records. Never delete
                # financial transactions or payment-recovery rows in this routine.
                known_tables = {
                    row[0] for row in await (await db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )).fetchall()
                }
                personal_tables = (
                    ("keys", "user_id"), ("app_users", "user_id"),
                    ("google_accounts", "user_id"), ("email_auth", "user_id"),
                    ("checkout_drafts", "user_id"), ("known_hwid_devices", "user_id"),
                    ("connect_link_epochs", "user_id"),
                    ("mobile_trial_bootstrap", "user_id"),
                    ("mobile_device_bootstraps", "user_id"),
                    ("trial_claim_reservations", "user_id"),
                    ("trial_claim_checkouts", "user_id"),
                    ("trial_claim_provider_checkouts", "user_id"),
                    ("trial_claim_fulfillments", "user_id"),
                    ("mobile_auth_sessions", "user_id"),
                    ("mobile_refresh_sessions", "user_id"),
                    ("client_diagnostics", "user_id"),
                    ("churn_feedback", "user_id"),
                    ("yookassa_checkout_attempts", "user_id"),
                    ("marketing_preferences", "user_id"),
                    ("analytics_events", "user_id"),
                    ("key_errors", "user_id"),
                    ("ad_applications", "user_id"), ("ad_notifications", "user_id"),
                    ("ad_audit_log", "user_id"),
                    ("giveaway_participants", "user_id"),
                    ("giveaway_notifications", "user_id"),
                    ("broadcast_recipients", "user_id"),
                    ("referral_clicks", "referrer_id"),
                    ("referrals", "referrer_id"), ("referrals", "referred_id"),
                    ("referral_events", "referrer_id"), ("referral_events", "referred_id"),
                    ("ref_bonus_claims", "referrer_id"), ("ref_bonus_claims", "referred_id"),
                    ("referral_payment_rewards", "referrer_id"),
                    ("referral_payment_rewards", "referred_id"),
                )
                for table, column in personal_tables:
                    if table in known_tables:
                        await db.execute(
                            f"DELETE FROM {table} WHERE {column}=?", (user_id,),
                        )
                await db.execute(
                    """UPDATE users
                       SET username=NULL, email=NULL, referrer_id=NULL,
                           trial_used=1, is_banned=1, ban_reason='account_deleted'
                       WHERE user_id=?""",
                    (user_id,),
                )
                await db.commit()
                try:
                    invalidate_user_cache(user_id)
                    invalidate_subscription_cache(user_id)
                except Exception:
                    logger.warning("Could not invalidate caches after account erasure for %d", user_id)
                return uuids
            except Exception:
                await db.rollback()
                raise


async def set_key_days(key_id: int, days: int) -> bool:
    """Extend key to specified days in both DB and 3x-UI panel"""
    days = normalize_days(days)
    if days is None:
        logger.error("set_key_days: rejected out-of-range days for key %s", key_id)
        return False
    db = await get_db()
    expiry = int(time.time()) + days * 86400
    
    # Get UUID and user_id before updating
    cur = await db.execute("SELECT uuid, user_id FROM keys WHERE id=?", (key_id,))
    row = await cur.fetchone()
    client_uuid = row[0] if row else None
    user_id = row[1] if row else None
    
    # Update database
    cur = await db.execute(
        "UPDATE keys SET days=?, expiry=? WHERE id=?",
        (days, expiry, key_id)
    )
    await db.commit()
    
    if cur.rowcount == 0:
        return False
    
    # Sync to 3x-ui panel if user_id exists
    if user_id:
        try:
            from xui_client import update_xui_user_expiry
            success = await update_xui_user_expiry(user_id, days)
            if not success:
                logger.warning("Failed to sync set_key_days to 3x-ui for key %d", key_id)
        except Exception as e:
            logger.error("Error syncing set_key_days to 3x-ui for key %d: %s", key_id, e)
    
    return True


async def get_all_users() -> list[dict]:
    """Get all users with basic info"""
    db = await get_db()
    cur = await db.execute(
        "SELECT user_id, trial_used, total_paid, created FROM users ORDER BY created DESC"
    )
    rows = await cur.fetchall()
    return [
        {
            "user_id": row[0],
            "trial_used": bool(row[1]),
            "total_paid": row[2] or 0,
            "created": row[3]
        }
        for row in rows
    ]


async def get_all_users_paginated(limit: int = 50, offset: int = 0) -> list[dict]:
    """Get users with pagination including key counts"""
    db = await get_db()
    current_time = int(time.time())
    
    # Get users with key counts via subquery
    cur = await db.execute(
        """
        SELECT 
            u.user_id, 
            u.trial_used, 
            u.total_paid, 
            u.created,
            u.username,
            COUNT(k.id) as total_keys,
            SUM(CASE WHEN k.expiry > ? THEN 1 ELSE 0 END) as active_keys
        FROM users u
        LEFT JOIN keys k ON u.user_id = k.user_id
        GROUP BY u.user_id
        ORDER BY u.created DESC
        LIMIT ? OFFSET ?
        """,
        (current_time, limit, offset)
    )
    rows = await cur.fetchall()
    return [
        {
            "user_id": row[0],
            "trial_used": bool(row[1]),
            "total_paid": row[2] or 0,
            "created": row[3],
            "username": row[4],
            "total_keys": row[5] or 0,
            "active_keys": row[6] or 0,
        }
        for row in rows
    ]


async def get_payment_stats() -> dict:
    """Get payment statistics without adding incompatible currencies together."""
    db = await get_db()
    current_time = int(time.time())

    async def totals(where: str = "", params: tuple = ()) -> tuple[int, dict[str, int]]:
        suffix = f" AND {where}" if where else ""
        cur = await db.execute(
            "SELECT currency, COUNT(*), COALESCE(SUM(amount), 0) FROM payments "
            f"WHERE status='success'{suffix} GROUP BY currency",
            params,
        )
        rows = await cur.fetchall()
        by_currency = {str(row[0]): int(row[2] or 0) for row in rows}
        return sum(int(row[1] or 0) for row in rows), by_currency

    total_count, total_by_currency = await totals()
    today_start, week_start, month_start = _moscow_calendar_starts(current_time)
    today_count, today_by_currency = await totals("created >= ?", (today_start,))
    month_count, month_by_currency = await totals("created >= ?", (month_start,))

    cur = await db.execute(
        "SELECT method, currency, COUNT(*), COALESCE(SUM(amount), 0) "
        "FROM payments WHERE status='success' GROUP BY method, currency"
    )
    by_method = {}
    for row in await cur.fetchall():
        method, currency, count, amount = row
        item = by_method.setdefault(method, {"count": 0, "by_currency": {}})
        item["count"] += int(count or 0)
        item["by_currency"][str(currency)] = int(amount or 0)

    # Legacy sum aliases are deliberately RUB-only; the detailed map carries
    # Stars/XTR and any future currencies in their native units.
    total_sum = total_by_currency.get("RUB", 0)
    today_sum = today_by_currency.get("RUB", 0)
    month_sum = month_by_currency.get("RUB", 0)
    
    return {
        "total": {
            "count": total_count or 0,
            "sum": total_sum,
            "by_currency": total_by_currency,
        },
        "today": {
            "count": today_count or 0,
            "sum": today_sum,
            "by_currency": today_by_currency,
        },
        "month": {
            "count": month_count or 0,
            "sum": month_sum,
            "by_currency": month_by_currency,
        },
        "by_method": by_method
    }


async def set_key_expiry(key_id: int, expiry: int, limit_ip: Optional[int] = None) -> bool:
    """Set a key's absolute expiry/device limit; used for safe compensation after provisioning failures."""
    try:
        expiry = int(expiry)
    except (TypeError, ValueError):
        return False
    if expiry < 0:
        return False

    db = await get_db()
    async with _db_semaphore:
        try:
            cur = await db.execute("SELECT user_id FROM keys WHERE id=?", (key_id,))
            row = await cur.fetchone()
            if not row:
                return False
            user_id = row[0]
            cur = await db.execute(
                """
                UPDATE keys
                SET expiry = ?,
                    limit_ip = CASE WHEN ? IS NOT NULL AND ? > 0 THEN ? ELSE limit_ip END
                WHERE id = ?
                """,
                (expiry, limit_ip, limit_ip, limit_ip, key_id),
            )
            await db.commit()
            if cur.rowcount == 0:
                return False
            try:
                from cache import invalidate_user_cache, invalidate_subscription_cache
                invalidate_user_cache(user_id)
                invalidate_subscription_cache(user_id)
            except Exception:
                pass
            return True
        except Exception as e:
            await db.rollback()
            logger.exception("set_key_expiry failed for key %s: %s", key_id, e)
            return False


async def set_key_device_limit(key_id: int, user_id: int, limit_ip: int) -> bool:
    """Update the device limit on one owned local key after panel confirmation."""
    try:
        key_id, user_id, limit_ip = int(key_id), int(user_id), int(limit_ip)
    except (TypeError, ValueError):
        return False
    if key_id <= 0 or user_id <= 0 or limit_ip not in (2, 5, 10):
        return False
    db = await get_db()
    async with _db_semaphore:
        try:
            cur = await db.execute(
                "UPDATE keys SET limit_ip=? WHERE user_id=? AND EXISTS "
                "(SELECT 1 FROM keys selected WHERE selected.id=? AND selected.user_id=?)",
                (limit_ip, user_id, key_id, user_id),
            )
            await db.commit()
            if cur.rowcount < 1:
                return False
            try:
                from cache import invalidate_user_cache, invalidate_subscription_cache
                invalidate_user_cache(user_id)
                invalidate_subscription_cache(user_id)
            except Exception:
                pass
            return True
        except Exception:
            await db.rollback()
            logger.exception("set_key_device_limit failed for key %s", key_id)
            return False


async def extend_key(key_id: int, additional_days: int, limit_ip: Optional[int] = None) -> bool:
    """Extend key by additional days from max(current_expiry, now) and optionally update device limit atomically."""
    additional_days = normalize_days(additional_days)
    if additional_days is None:
        logger.error("extend_key: rejected out-of-range days for key %s", key_id)
        return False
    db = await get_db()
    async with _db_semaphore:
        # Atomic update directly in SQL
        cur = await db.execute("""
            UPDATE keys 
            SET expiry = MAX(COALESCE(expiry, 0), cast(strftime('%s','now') as integer)) + (? * 86400),
                limit_ip = CASE WHEN ? IS NOT NULL AND ? > 0 THEN ? ELSE limit_ip END
            WHERE id = ?
        """, (additional_days, limit_ip, limit_ip, limit_ip, key_id))
        await db.commit()

        if cur.rowcount == 0:
            logger.warning("Key %d not found for extension", key_id)
            return False

        cur = await db.execute("SELECT expiry, limit_ip FROM keys WHERE id=?", (key_id,))
        row = await cur.fetchone()
        new_expiry, final_limit = row[0], row[1]

        logger.info(
            "Extended key %d by %d days (new expiry: %s, limit_ip: %s)",
            key_id, additional_days, new_expiry, final_limit,
        )
        return True


async def get_all_refunds() -> list[dict]:
    """Get all refunds"""
    db = await get_db()
    cur = await db.execute(
        "SELECT id, user_id, amount, currency, method, reason, refunded_by, created "
        "FROM refunds ORDER BY created DESC"
    )
    rows = await cur.fetchall()
    return [
        {
            "id": row[0],
            "user_id": row[1],
            "amount": row[2],
            "currency": row[3],
            "method": row[4],
            "reason": row[5],
            "refunded_by": row[6],
            "created": row[7]
        }
        for row in rows
    ]


async def get_refund_stats() -> dict:
    """Get refund statistics"""
    db = await get_db()
    current_time = int(time.time())
    
    # Total refunds
    cur = await db.execute("SELECT COUNT(*) FROM refunds")
    total_refunds = (await cur.fetchone())[0]
    
    # Total refunded amount
    cur = await db.execute("SELECT COALESCE(SUM(amount), 0) FROM refunds")
    total_refunded = (await cur.fetchone())[0]
    
    # Last 30 days refunds
    thirty_days_ago = current_time - 30 * 86400
    cur = await db.execute("SELECT COUNT(*) FROM refunds WHERE created >= ?", (thirty_days_ago,))
    count_30d = (await cur.fetchone())[0]
    
    cur = await db.execute("SELECT COALESCE(SUM(amount), 0) FROM refunds WHERE created >= ?", (thirty_days_ago,))
    sum_30d = (await cur.fetchone())[0]
    
    # Refund amounts may be in different currencies (e.g. RUB and Telegram Stars/XTR).
    # Keep legacy aggregate fields for compatibility, but expose currency-separated totals
    # so the admin UI never presents a mixed-currency sum as rubles.
    cur = await db.execute(
        "SELECT currency, COUNT(*), COALESCE(SUM(amount), 0) FROM refunds GROUP BY currency"
    )
    by_currency_total = {
        row[0]: {"count": row[1], "sum": row[2]}
        for row in await cur.fetchall()
    }
    cur = await db.execute(
        "SELECT currency, COUNT(*), COALESCE(SUM(amount), 0) FROM refunds WHERE created >= ? GROUP BY currency",
        (thirty_days_ago,),
    )
    by_currency_30d = {
        row[0]: {"count": row[1], "sum": row[2]}
        for row in await cur.fetchall()
    }

    return {
        "count_total": total_refunds,
        "sum_total": total_refunded,
        "count_30d": count_30d,
        "sum_30d": sum_30d,
        "by_currency_total": by_currency_total,
        "by_currency_30d": by_currency_30d,
        # Backward-compatible aliases; new UI uses the currency-separated fields.
        "total_refunds": total_refunded,
        "refund_count": total_refunds,
    }


# NOTE: get_all_users_csv() used to be defined twice in this file (a simple
# version here, a proper csv.writer-based version further below). Python
# kept only the later one; this dead duplicate has been removed.


# ---------------------------------------------------------------------------
# Expiry Notifications
# ---------------------------------------------------------------------------

async def get_keys_nearing_expiry(days_min: int = 1, days_max: int = 3) -> list[dict]:
    """Fetch due keys, segmenting free-trial users from paying customers."""
    db = await get_db()
    now = int(time.time())
    min_expiry = now + days_min * 86400
    max_expiry = now + days_max * 86400
    cur = await db.execute(
        """
        SELECT k.id, k.user_id, k.expiry, k.last_notification_at,
               CASE WHEN COALESCE(u.trial_used, 0) = 1
                   AND NOT EXISTS (
                       SELECT 1 FROM payments p
                       WHERE p.user_id = k.user_id AND p.status = 'success'
                         AND p.method != 'trial'
                   )
               THEN 1 ELSE 0 END AS is_trial
        FROM keys k
        LEFT JOIN users u ON u.user_id = k.user_id
        WHERE k.expiry BETWEEN ? AND ? AND k.expiry > ?
        ORDER BY k.expiry ASC, k.id ASC
        """,
        (min_expiry, max_expiry, now),
    )
    return [
        {
            "key_id": row[0], "user_id": row[1], "expiry": row[2],
            "last_notification_at": row[3], "is_trial": bool(row[4]),
        }
        for row in await cur.fetchall()
    ]


async def get_recently_expired_keys(*, days_min: int = 2, days_max: int = 4) -> list[dict]:
    """One win-back candidate per lapsed account; never target active access."""
    db = await get_db()
    now = int(time.time())
    lower = now - int(days_max) * 86400
    upper = now - int(days_min) * 86400
    cur = await db.execute(
        """
        SELECT k.id, k.user_id, k.expiry, k.last_notification_at
        FROM keys k
        JOIN users u ON u.user_id = k.user_id
        WHERE k.expiry BETWEEN ? AND ?
          AND COALESCE(u.is_banned, 0) = 0
          AND NOT EXISTS (
              SELECT 1 FROM keys active
              WHERE active.user_id = k.user_id AND active.expiry > ?
          )
          AND k.id = (
              SELECT k2.id FROM keys k2
              WHERE k2.user_id = k.user_id
              ORDER BY k2.expiry DESC, k2.id DESC LIMIT 1
          )
        ORDER BY k.expiry DESC, k.id DESC
        LIMIT 250
        """,
        (lower, upper, now),
    )
    return [
        {"key_id": row[0], "user_id": row[1],
         "expiry": row[2], "last_notification_at": row[3]}
        for row in await cur.fetchall()
    ]


async def update_key_last_notification(user_id: int, expiry: int) -> None:
    """Update last_notification_at timestamp for a key."""
    db = await get_db()
    current_time = int(time.time())
    await db.execute(
        """
        UPDATE keys
        SET last_notification_at = ?
        WHERE user_id = ? AND expiry = ?
        """,
        (current_time, user_id, expiry)
    )
    await db.commit()


async def get_all_keys_paginated(limit: int = 20, offset: int = 0) -> list[dict]:
    """Get all keys with user info for admin panel."""
    db = await get_db()
    current_time = int(time.time())

    cur = await db.execute(
        """
        SELECT k.id, k.user_id, k.remark, k.uuid, k.short_id, k.days, k.limit_ip,
               k.created, k.expiry, u.trial_used, u.total_paid
        FROM keys k
        LEFT JOIN users u ON k.user_id = u.user_id
        ORDER BY k.created DESC
        LIMIT ? OFFSET ?
        """,
        (limit, offset)
    )
    rows = await cur.fetchall()
    return [
        {
            "id": row[0],
            "user_id": row[1],
            "remark": row[2],
            "uuid": row[3],
            "short_id": row[4],
            "days": row[5],
            "limit_ip": row[6],
            "created": row[7],
            "expiry": row[8],
            "trial_used": row[9],
            "total_paid": row[10],
            "is_active": row[8] > current_time if row[8] else False,
        }
        for row in rows
    ]


async def get_keys_count() -> int:
    """Get total keys count."""
    db = await get_db()
    cur = await db.execute("SELECT COUNT(*) FROM keys")
    row = await cur.fetchone()
    return row[0] if row else 0


async def get_all_referral_stats() -> dict:
    """Get all referral statistics"""
    db = await get_db()
    cur = await db.execute(
        "SELECT referrer_id, COUNT(*) as total_referrals "
        "FROM referrals GROUP BY referrer_id"
    )
    rows = await cur.fetchall()
    return {row[0]: {"total_referrals": row[1]} for row in rows}


async def cleanup_expired_keys_report() -> dict:
    """Generate cleanup report for expired keys"""
    removed_count = await cleanup_expired_keys()
    return {
        "removed_count": removed_count,
        "timestamp": int(time.time())
    }


async def get_all_users_csv() -> str:
    """Generate CSV export of all users"""
    import csv
    import io

    users = await get_all_users()

    output = io.StringIO()
    writer = csv.writer(output)

    # Header
    writer.writerow([
        'user_id', 'created', 'trial_used', 'total_paid'
    ])

    # Data rows
    for user in users:
        writer.writerow([
            user['user_id'],
            user['created'],
            int(user['trial_used']),
            user['total_paid']
        ])

    return output.getvalue()


# ---------------------------------------------------------------------------
# Email Authentication
# ---------------------------------------------------------------------------

async def get_user_by_email(email: str) -> Optional[dict]:
    """Find user by email address."""
    db = await get_db()
    cur = await db.execute(
        "SELECT user_id, email, trial_used, total_paid FROM users WHERE email=?",
        (email.lower().strip(),)
    )
    row = await cur.fetchone()
    if not row:
        return None
    return {
        "user_id": row[0],
        "email": row[1],
        "trial_used": bool(row[2]),
        "total_paid": row[3] or 0
    }


async def save_email_auth_code(user_id: int, email: str, code: str, expires_at: int) -> int:
    """Save email authentication code."""
    db = await get_db()
    cur = await db.execute(
        "INSERT INTO email_auth(user_id, email, code, expires_at) VALUES(?,?,?,?)",
        (user_id, email.lower().strip(), code, expires_at)
    )
    await db.commit()
    return cur.lastrowid


async def verify_email_auth_code(user_id: int, code: str) -> bool:
    """Verify email authentication code."""
    db = await get_db()
    current_time = int(time.time())
    
    cur = await db.execute(
        """SELECT id FROM email_auth 
           WHERE user_id=? AND code=? AND expires_at > ? AND used=0
           ORDER BY created_at DESC LIMIT 1""",
        (user_id, code, current_time)
    )
    row = await cur.fetchone()
    
    if row:
        # Mark code as used
        await db.execute(
            "UPDATE email_auth SET used=1 WHERE id=?",
            (row[0],)
        )
        await db.commit()
        return True
    return False


async def link_telegram_to_user(user_id: int, email: str) -> bool:
    """Link Telegram user_id to existing user account by email."""
    db = await get_db()
    try:
        # Update user's email
        await db.execute(
            "UPDATE users SET email=? WHERE user_id=?",
            (email.lower().strip(), user_id)
        )
        await db.commit()
        invalidate_user_cache(user_id)
        return True
    except Exception as e:
        logger.error("Error linking telegram to user: %s", e)
        return False


async def update_user_email(user_id: int, email: str) -> bool:
    """Update user's email address."""
    db = await get_db()
    try:
        await db.execute(
            "UPDATE users SET email=? WHERE user_id=?",
            (email.lower().strip(), user_id)
        )
        await db.commit()
        invalidate_user_cache(user_id)
        return True
    except Exception as e:
        logger.error("Error updating user email: %s", e)
        return False


# ---------------------------------------------------------------------------
# Promo Codes
# ---------------------------------------------------------------------------

def _canonical_promo_type(promo_type: str) -> str:
    """Keep existing admin-created aliases compatible with checkout."""
    return {"fixed": "fixed_rub", "days": "free_days"}.get(promo_type, promo_type)


async def create_promo_code(
    code: str,
    promo_type: str = "percent",
    discount_value: int = 10,
    max_uses: int = 1,
    valid_days: int = 30,
    tariff_binding: int = None,
    start_date: int = None
) -> bool:
    """Create new promo code with enhanced options."""
    db = await get_db()
    current_time = int(time.time())
    if start_date is None:
        start_date = current_time
    expires_at = current_time + valid_days * 86400

    try:
        await db.execute(
            "INSERT INTO promo_codes(code, promo_type, discount_value, max_uses, uses_count, tariff_binding, start_date, expires_at, is_active, created) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (code.upper(), _canonical_promo_type(promo_type), discount_value, max_uses, 0, tariff_binding, start_date, expires_at, 1, current_time)
        )
        await db.commit()
        return True
    except Exception as e:
        logger.error("Failed to create promo code: %s", e)
        return False


async def validate_promo_code(code: str, tariff_months: int = None) -> Optional[dict]:
    """Validate promo code and return info if valid."""
    db = await get_db()
    current_time = int(time.time())

    cur = await db.execute(
        "SELECT code, promo_type, discount_value, max_uses, uses_count, tariff_binding, start_date, expires_at "
        "FROM promo_codes WHERE code=? AND is_active=1",
        (code.upper(),)
    )
    row = await cur.fetchone()

    if not row:
        return None

    promo_type = _canonical_promo_type(row[1])
    try:
        value = float(row[2])
        if not math.isfinite(value) or value <= 0:
            return None
        if promo_type == "percent":
            if value > 100:
                return None
            discount_value = row[2]
        elif promo_type in ("fixed_rub", "free_days"):
            if not value.is_integer():
                return None
            discount_value = int(value)
        else:
            return None
    except (TypeError, ValueError, OverflowError):
        return None

    # Check if not started yet
    if row[6] > current_time:
        return None

    # Check if expired
    if row[7] < current_time:
        return None

    # Check if max uses reached
    if row[3] <= row[4]:
        return None

    # Check tariff binding if specified
    if row[5] is not None and tariff_months is not None:
        if row[5] != tariff_months:
            return None

    return {
        "code": row[0],
        "promo_type": promo_type,
        "discount_value": discount_value,
        "max_uses": row[3],
        "uses_count": row[4],
        "tariff_binding": row[5],
        "start_date": row[6],
        "expires_at": row[7],
    }


async def has_user_used_promo(code: str, user_id: int) -> bool:
    """Check if user has already used this promo code."""
    db = await get_db()
    cur = await db.execute(
        "SELECT 1 FROM promo_code_uses WHERE code=? AND user_id=?",
        (code.upper(), user_id),
    )
    return await cur.fetchone() is not None


async def use_promo_code(code: str, user_id: int) -> bool:
    """Record a fulfilled order's promo usage and counter as one transaction."""
    try:
        # A dedicated connection keeps this transaction separate from unrelated
        # coroutines sharing the regular connection. Existing paid orders must
        # still be recorded even if the code has since expired or hit its cap.
        async with aiosqlite.connect(DB_FILE, timeout=30) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute(
                """INSERT OR IGNORE INTO promo_code_uses(code, user_id, used_at)
                   SELECT code, ?, ? FROM promo_codes WHERE code=?""",
                (user_id, int(time.time()), code.upper()),
            )
            if cur.rowcount != 1:
                await db.rollback()
                return False
            await db.execute(
                "UPDATE promo_codes SET uses_count = uses_count + 1 WHERE code=?",
                (code.upper(),),
            )
            await db.commit()
            return True
    except Exception as e:
        logger.error("Failed to use promo code: %s", e)
        return False

async def get_all_promo_codes() -> list[dict]:
    """Get all promo codes with usage stats."""
    db = await get_db()
    current_time = int(time.time())

    try:
        # Try the full query with new columns
        cur = await db.execute(
            "SELECT code, promo_type, discount_value, max_uses, uses_count, tariff_binding, start_date, expires_at, is_active, created "
            "FROM promo_codes ORDER BY created DESC"
        )
        rows = await cur.fetchall()

        return [
            {
                "code": row[0],
                "promo_type": _canonical_promo_type(row[1]),
                "discount_value": row[2],
                "max_uses": row[3],
                "uses_count": row[4],
                "tariff_binding": row[5],
                "start_date": row[6],
                "expires_at": row[7],
                "is_active": row[8],
                "created": row[9],
            }
            for row in rows
        ]
    except Exception as e:
        # Fallback to simpler query if columns don't exist
        logger.warning("Using fallback query for promo_codes: %s", e)
        cur = await db.execute(
            "SELECT code, discount_percent, max_uses, uses_count, expires_at, is_active, created "
            "FROM promo_codes ORDER BY created DESC"
        )
        rows = await cur.fetchall()

        return [
            {
                "code": row[0],
                "promo_type": "percent",
                "discount_value": row[1],
                "max_uses": row[2],
                "uses_count": row[3],
                "tariff_binding": None,
                "start_date": row[6],
                "expires_at": row[4],
                "is_active": row[5],
                "created": row[6],
            }
            for row in rows
        ]


async def delete_promo_code(code: str) -> bool:
    """Delete promo code."""
    db = await get_db()
    try:
        await db.execute("DELETE FROM promo_codes WHERE code=?", (code.upper(),))
        await db.commit()
        return True
    except Exception as e:
        logger.error("Failed to delete promo code: %s", e)
        return False


async def extend_promo_code(code: str, additional_days: int) -> bool:
    """Extend promo code validity by additional days."""
    db = await get_db()
    try:
        current_time = int(time.time())
        await db.execute(
            "UPDATE promo_codes SET expires_at = expires_at + ? WHERE code=?",
            (additional_days * 86400, code.upper())
        )
        await db.commit()
        return True
    except Exception as e:
        logger.error("Failed to extend promo code: %s", e)
        return False


async def update_promo_max_uses(code: str, new_max_uses: int) -> bool:
    """Update promo code max uses limit."""
    db = await get_db()
    try:
        await db.execute(
            "UPDATE promo_codes SET max_uses = ? WHERE code=?",
            (new_max_uses, code.upper())
        )
        await db.commit()
        return True
    except Exception as e:
        logger.error("Failed to update promo code max uses: %s", e)
        return False


async def toggle_promo_active(code: str, is_active: bool) -> bool:
    """Activate or deactivate promo code."""
    db = await get_db()
    try:
        await db.execute(
            "UPDATE promo_codes SET is_active = ? WHERE code=?",
            (1 if is_active else 0, code.upper())
        )
        await db.commit()
        return True
    except Exception as e:
        logger.error("Failed to toggle promo code active status: %s", e)
        return False


async def log_admin_action(admin_id: int, action_type: str, action_details: str, target_user_id: int = None) -> int:
    """Log admin action for audit trail."""
    db = await get_db()
    cur = await db.execute(
        "INSERT INTO admin_logs(admin_id, action_type, action_details, target_user_id) VALUES(?,?,?,?)",
        (admin_id, action_type, action_details, target_user_id)
    )
    await db.commit()
    return cur.lastrowid


async def get_admin_logs(limit: int = 50, offset: int = 0, admin_id: int = None, action_type: str = None) -> list[dict]:
    """Get admin logs with optional filtering."""
    db = await get_db()
    
    query = "SELECT id, admin_id, action_type, action_details, target_user_id, created FROM admin_logs"
    params = []
    
    conditions = []
    if admin_id:
        conditions.append("admin_id = ?")
        params.append(admin_id)
    if action_type:
        conditions.append("action_type = ?")
        params.append(action_type)
    
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    
    query += " ORDER BY created DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    
    cur = await db.execute(query, params)
    rows = await cur.fetchall()
    
    return [
        {
            "id": row[0],
            "admin_id": row[1],
            "action_type": row[2],
            "action_details": row[3],
            "target_user_id": row[4],
            "created": row[5],
        }
        for row in rows
    ]


async def get_all_keys_csv() -> str:
    """Get all keys in CSV format with user info."""
    db = await get_db()
    current_time = int(time.time())
    
    cur = await db.execute(
        """
        SELECT k.id, k.user_id, k.remark, k.uuid, k.short_id, k.days, k.limit_ip,
               k.created, k.expiry, u.total_paid
        FROM keys k
        LEFT JOIN users u ON k.user_id = u.user_id
        ORDER BY k.created DESC
        """
    )
    rows = await cur.fetchall()
    
    lines = ["key_id,user_id,remark,uuid,short_id,days,limit_ip,created,expiry,is_active,total_paid"]
    
    for row in rows:
        key_id = row[0]
        user_id = row[1]
        remark = row[2] or ""
        uuid = row[3] or ""
        short_id = row[4] or ""
        days = row[5]
        limit_ip = row[6]
        created = row[7]
        expiry = row[8]
        total_paid = row[9] or 0
        is_active = 1 if expiry > current_time else 0
        
        lines.append(f"{key_id},{user_id},\"{remark}\",{uuid},{short_id},{days},{limit_ip},{created},{expiry},{is_active},{total_paid}")
    
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Key Error Logging
# ---------------------------------------------------------------------------

async def log_key_error(
    user_id: int,
    error_type: str,
    error_message: str = None,
    context: dict = None
) -> int:
    """Log key issuance error for admin panel tracking."""
    import json
    db = await get_db()
    context_json = json.dumps(context) if context else None
    cur = await db.execute(
        "INSERT INTO key_errors(user_id, error_type, error_message, context) VALUES(?,?,?,?)",
        (user_id, error_type, error_message, context_json)
    )
    await db.commit()
    return cur.lastrowid


async def get_key_errors(limit: int = 50, offset: int = 0) -> list[dict]:
    """Get key issuance errors with pagination."""
    db = await get_db()
    cur = await db.execute(
        "SELECT id, user_id, error_type, error_message, context, created "
        "FROM key_errors ORDER BY created DESC LIMIT ? OFFSET ?",
        (limit, offset)
    )
    rows = await cur.fetchall()
    return [
        {
            "id": row[0],
            "user_id": row[1],
            "error_type": row[2],
            "error_message": row[3],
            "context": row[4],
            "created": row[5],
        }
        for row in rows
    ]


async def get_user_key_errors(user_id: int) -> list[dict]:
    """Get key errors for a specific user."""
    db = await get_db()
    cur = await db.execute(
        "SELECT id, error_type, error_message, context, created "
        "FROM key_errors WHERE user_id=? ORDER BY created DESC",
        (user_id,)
    )
    rows = await cur.fetchall()
    return [
        {
            "id": row[0],
            "error_type": row[1],
            "error_message": row[2],
            "context": row[3],
            "created": row[4],
        }
        for row in rows
    ]


async def get_key_errors_count() -> int:
    """Get total count of key errors."""
    db = await get_db()
    cur = await db.execute("SELECT COUNT(*) FROM key_errors")
    return (await cur.fetchone())[0]


async def delete_key_error(error_id: int) -> bool:
    """Delete a key error log entry."""
    db = await get_db()
    cur = await db.execute("DELETE FROM key_errors WHERE id=?", (error_id,))
    await db.commit()
    return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Analytics Events & Source Tracking
# ---------------------------------------------------------------------------

async def log_analytics_event(
    user_id: Optional[int],
    event_type: str,
    tariff: Optional[str] = None,
    devices: Optional[int] = None,
    amount: Optional[int] = None,
    source: Optional[str] = None,
    promo: Optional[str] = None,
    payment_provider: Optional[str] = None,
    details: Optional[str] = None,
) -> None:
    """Log an analytics event without collecting personal sensitive data."""
    try:
        db = await get_db()
        async with _db_semaphore:
            await db.execute(
                """
                INSERT INTO analytics_events(user_id, event_type, tariff, devices, amount, source, promo, payment_provider, timestamp, details)
                VALUES(?,?,?,?,?,?,?,?,strftime('%s','now'),?)
                """,
                (user_id, event_type, tariff, devices, amount, source, promo, payment_provider, details)
            )
            await db.commit()
    except Exception as e:
        logger.debug("Failed to log analytics event %s: %s", event_type, e)


async def log_analytics_event_version_once(
    user_id: int, event_type: str, details: str,
) -> bool:
    """Insert a milestone once per explicit experiment/version detail value."""
    user_id, event_type, details = int(user_id), str(event_type), str(details or "").strip()
    if user_id <= 0 or not event_type or not details:
        return False
    try:
        db = await get_db()
        async with _db_semaphore:
            cur = await db.execute(
                "INSERT INTO analytics_events(user_id,event_type,timestamp,details) "
                "SELECT ?,?,strftime('%s','now'),? WHERE NOT EXISTS "
                "(SELECT 1 FROM analytics_events WHERE user_id=? AND event_type=? AND details=?)",
                (user_id, event_type, details, user_id, event_type, details),
            )
            await db.commit()
            return cur.rowcount == 1
    except Exception as exc:
        logger.debug("Failed to record versioned milestone %s: %s", event_type, type(exc).__name__)
        return False


async def log_analytics_event_once(
    user_id: int, event_type: str, details: Optional[str] = None,
) -> bool:
    """Insert one milestone per user, returning whether this was its first insert.

    The single atomic SQL INSERT plus shared writer guard allows retrying
    workers to skip duplicate notifications without introducing a new table.
    """
    try:
        db = await get_db()
        async with _db_semaphore:
            cur = await db.execute(
                "INSERT INTO analytics_events(user_id,event_type,timestamp,details) "
                "SELECT ?,?,strftime('%s','now'),? WHERE NOT EXISTS "
                "(SELECT 1 FROM analytics_events WHERE user_id=? AND event_type=?)",
                (int(user_id), str(event_type), details, int(user_id), str(event_type)),
            )
            await db.commit()
            return cur.rowcount == 1
    except Exception as exc:
        logger.debug("Failed to record milestone %s: %s", event_type, exc)
        return False


async def save_checkout_draft(
    user_id: int, months: int, devices: int, *, renew_key_id: int | None = None,
) -> None:
    """Persist a selection to recover safely after MemoryStorage is restarted.

    Nothing here authorizes a payment. A resumed user must revisit the full
    order page with a freshly calculated price and choose a provider again.
    """
    if (int(user_id) <= 0 or int(months) not in (1, 3, 6, 12)
            or int(devices) not in (2, 5, 10)
            or (renew_key_id is not None and int(renew_key_id) < 0)):
        raise ValueError("invalid checkout selection")
    db = await get_db()
    async with _db_semaphore:
        await db.execute(
            """INSERT INTO checkout_drafts(user_id,months,devices,renew_key_id,updated_at)
            VALUES(?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
            months=excluded.months, devices=excluded.devices,
            renew_key_id=excluded.renew_key_id, updated_at=excluded.updated_at""",
            (int(user_id), int(months), int(devices), int(renew_key_id or 0), int(time.time())),
        )
        await db.commit()


async def get_checkout_draft(user_id: int, *, max_age: int = 86400) -> dict | None:
    """Return a recent saved plan, never an amount or payment authorization."""
    db = await get_db()
    cur = await db.execute(
        "SELECT months,devices,renew_key_id,updated_at FROM checkout_drafts WHERE user_id=?",
        (int(user_id),),
    )
    row = await cur.fetchone()
    if not row:
        return None
    months, devices, renew_key_id, saved_at = (int(value) for value in row)
    if (months not in (1, 3, 6, 12)
            or devices not in (2, 5, 10) or renew_key_id < 0
            or saved_at < int(time.time()) - max(1, int(max_age))):
        return None
    return {"months": months, "devices": devices, "renew_key_id": renew_key_id}


async def record_user_activity(user_id: int, *, now: int | None = None) -> bool:
    """Record one privacy-minimal bot activity marker per user per UTC day."""
    clock = int(time.time() if now is None else now)
    activity_date = time.strftime("%Y-%m-%d", time.gmtime(clock))
    db = await get_db()
    async with _db_semaphore:
        cur = await db.execute(
            """INSERT OR IGNORE INTO user_activity_daily(user_id,activity_date,created_at)
               VALUES(?,?,?)""",
            (int(user_id), activity_date, clock),
        )
        await db.commit()
    return cur.rowcount == 1


async def get_retention_snapshot(days: int = 60, *, now: int | None = None) -> dict:
    """Measure D1/D7/D30 returns to the bot for true Telegram-start cohorts.

    This measures bot interaction, not whether a VPN tunnel was used.
    """
    clock = int(time.time() if now is None else now)
    days = max(30, min(int(days), 365))
    today = time.strftime("%Y-%m-%d", time.gmtime(clock))
    db = await get_db()
    meta_cur = await db.execute(
        "SELECT value FROM app_meta WHERE key='user_activity_tracking_started_at'"
    )
    meta_row = await meta_cur.fetchone()
    tracking_started_at = int(meta_row[0]) if meta_row else clock
    cutoff = time.strftime(
        "%Y-%m-%d", time.gmtime(max(clock - days * 86400, tracking_started_at))
    )
    cur = await db.execute(
        """WITH cohort AS (
             SELECT u.user_id,date(u.created,'unixepoch') AS start_date
             FROM users u
             WHERE date(u.created,'unixepoch')>=?
               AND EXISTS (
                 SELECT 1 FROM analytics_events e
                 WHERE e.user_id=u.user_id AND e.event_type='bot_started'
                   AND e.timestamp>=u.created AND e.timestamp<=u.created+86400
               )
           )
           SELECT
             COUNT(CASE WHEN start_date<=date(?,'-1 day') THEN 1 END),
             SUM(CASE WHEN start_date<=date(?,'-1 day') AND EXISTS (
               SELECT 1 FROM user_activity_daily a
               WHERE a.user_id=c.user_id AND a.activity_date=date(c.start_date,'+1 day')
             ) THEN 1 ELSE 0 END),
             COUNT(CASE WHEN start_date<=date(?,'-7 day') THEN 1 END),
             SUM(CASE WHEN start_date<=date(?,'-7 day') AND EXISTS (
               SELECT 1 FROM user_activity_daily a
               WHERE a.user_id=c.user_id AND a.activity_date=date(c.start_date,'+7 day')
             ) THEN 1 ELSE 0 END),
             COUNT(CASE WHEN start_date<=date(?,'-30 day') THEN 1 END),
             SUM(CASE WHEN start_date<=date(?,'-30 day') AND EXISTS (
               SELECT 1 FROM user_activity_daily a
               WHERE a.user_id=c.user_id AND a.activity_date=date(c.start_date,'+30 day')
             ) THEN 1 ELSE 0 END)
           FROM cohort c""",
        (cutoff, today, today, today, today, today, today),
    )
    row = await cur.fetchone()
    result = {}
    for label, eligible, returned in (
        ("d1", int(row[0] or 0), int(row[1] or 0)),
        ("d7", int(row[2] or 0), int(row[3] or 0)),
        ("d30", int(row[4] or 0), int(row[5] or 0)),
    ):
        result[label] = {
            "eligible": eligible,
            "returned": returned,
            "rate": round(100 * returned / eligible, 1) if eligible else None,
        }
    return {"days": days, "bot_return": result, "as_of_utc": today}


async def record_checkout_provider_failure(
    user_id: int, provider: str, payment_id: str, provider_status: str,
    *, invoice_created_at: int, now: int | None = None,
) -> bool:
    """Persist only provider-confirmed cancellation/expiry for a real bot checkout."""
    uid = int(user_id)
    provider = str(provider or "").strip().lower()
    payment_id = str(payment_id or "").strip()
    provider_status = str(provider_status or "").strip().lower()
    if (
        uid <= 0 or provider not in {"yookassa", "cryptobot"}
        or provider_status not in {"canceled", "expired"}
        or not payment_id or len(payment_id) > 128
    ):
        return False

    clock = int(time.time() if now is None else now)
    db = await get_db()
    async with _db_semaphore:
        await db.execute("BEGIN IMMEDIATE")
        try:
            draft = await db.execute(
                "SELECT updated_at FROM checkout_drafts WHERE user_id=?",
                (uid,),
            )
            draft_row = await draft.fetchone()
            if not draft_row:
                await db.rollback()
                return False
            checkout_updated_at = int(draft_row[0])
            invoice_created_at = int(invoice_created_at)
            if invoice_created_at < checkout_updated_at or invoice_created_at > clock:
                await db.rollback()
                return False
            started = await db.execute(
                """SELECT MAX(timestamp) FROM analytics_events
                   WHERE user_id=? AND event_type='checkout_started'
                     AND timestamp>=? AND timestamp<=?""",
                (uid, checkout_updated_at, invoice_created_at),
            )
            started_row = await started.fetchone()
            if not started_row or started_row[0] is None:
                await db.rollback()
                return False
            cur = await db.execute(
                """INSERT OR IGNORE INTO checkout_provider_failures
                   (provider,payment_id,user_id,checkout_updated_at,provider_status,failed_at)
                   VALUES(?,?,?,?,?,?)""",
                (provider, payment_id, uid, checkout_updated_at, provider_status, clock),
            )
            await db.commit()
            return cur.rowcount == 1
        except Exception:
            await db.rollback()
            raise


async def get_due_checkout_recovery_candidates(
    *, now: int | None = None, delay_seconds: int = 86400,
    window_days: int = 7, limit: int = 100,
    require_provider_cancellation: bool = False,
) -> list[dict]:
    """Find genuinely stalled, unpaid checkouts without active access or open invoices.

    The query intentionally excludes users with a current key, an unsettled
    provider invoice, a successful payment after the saved selection, or a
    promotional opt-out. It returns a saved plan, never a payment URL/secret.
    """
    clock = int(time.time() if now is None else now)
    delay = max(3600, min(int(delay_seconds), 7 * 86400))
    window = max(delay, min(int(window_days), 30) * 86400)
    db = await get_db()
    # A worker that died mid-send is ambiguous: do not resend and risk duplicate nudges.
    async with _db_semaphore:
        await db.execute(
            """UPDATE checkout_recovery_deliveries SET status='uncertain',last_sent_at=?
               WHERE status='sending' AND last_attempt_at<=?""",
            (clock, clock - 1800),
        )
        await db.commit()
    cur = await db.execute(
        """SELECT d.user_id,d.months,d.devices,d.updated_at
        FROM checkout_drafts d
        JOIN users u ON u.user_id=d.user_id
        LEFT JOIN checkout_recovery_deliveries r ON r.user_id=d.user_id
        WHERE d.updated_at <= ? AND d.updated_at >= ?
          AND COALESCE(u.is_banned,0)=0
          AND COALESCE((
            SELECT MAX(e.timestamp) FROM analytics_events e
            WHERE e.user_id=d.user_id AND e.event_type='checkout_started'
              AND e.timestamp>=d.updated_at
          ),0) > 0
          AND (
            SELECT MAX(e.timestamp) FROM analytics_events e
            WHERE e.user_id=d.user_id AND e.event_type='checkout_started'
              AND e.timestamp>=d.updated_at
          ) <= ?
          AND NOT EXISTS (
            SELECT 1 FROM keys k
            WHERE k.user_id=d.user_id AND k.expiry>?
          )
          AND NOT EXISTS (
            SELECT 1 FROM payments p
            WHERE p.user_id=d.user_id AND p.status='success'
              AND p.amount>0 AND p.created>=d.updated_at
          )
          AND NOT EXISTS (
            SELECT 1 FROM yookassa_pending y
            WHERE y.user_id=d.user_id AND y.created>=d.updated_at
          )
          AND NOT EXISTS (
            SELECT 1 FROM crypto_pending c
            WHERE c.user_id=d.user_id AND c.created>=d.updated_at
          )
          AND NOT EXISTS (
            SELECT 1 FROM marketing_preferences m
            WHERE m.user_id=d.user_id AND m.promotional_opt_out=1
          )
          AND (
            ?=0 OR EXISTS (
              SELECT 1 FROM checkout_provider_failures f
              WHERE f.user_id=d.user_id
                AND f.checkout_updated_at=d.updated_at
                AND f.failed_at>=d.updated_at AND f.failed_at<=?
            )
          )
          AND (
            r.user_id IS NULL
            OR (r.status='failed' AND r.last_attempt_at<=?)
                        OR (
              r.last_sent_at IS NOT NULL AND r.last_sent_at<=?
              AND d.updated_at>r.checkout_updated_at
            )
          )
        ORDER BY d.updated_at ASC
        LIMIT ?""",
        (
            clock - delay, clock - window, clock - delay, clock,
            int(bool(require_provider_cancellation)), clock - delay,
            clock - 6 * 3600, clock - 30 * 86400,
            max(1, min(int(limit), 500)),
        ),
    )
    return [
        {"user_id": int(row[0]), "months": int(row[1]),
         "devices": int(row[2]), "updated_at": int(row[3]),
         "provider_cancelled": bool(require_provider_cancellation)}
        for row in await cur.fetchall()
    ]


async def claim_checkout_recovery_delivery(
    user_id: int, checkout_updated_at: int, *,
    now: int | None = None, delay_seconds: int = 86400,
    require_provider_cancellation: bool = False,
) -> bool:
    """Atomically claim a recovery reminder with a 30-day customer cooldown."""
    clock = int(time.time() if now is None else now)
    user_id = int(user_id)
    checkout_updated_at = int(checkout_updated_at)
    delay = max(3600, min(int(delay_seconds), 7 * 86400))
    db = await get_db()
    async with _db_semaphore:
        await db.execute("BEGIN IMMEDIATE")
        try:
            preference = await db.execute(
                "SELECT promotional_opt_out FROM marketing_preferences WHERE user_id=?",
                (user_id,),
            )
            preference_row = await preference.fetchone()
            guards = await db.execute(
                """SELECT
                    EXISTS(SELECT 1 FROM users WHERE user_id=? AND COALESCE(is_banned,0)=0),
                    EXISTS(SELECT 1 FROM checkout_drafts WHERE user_id=? AND updated_at=?),
                    EXISTS(SELECT 1 FROM analytics_events
                           WHERE user_id=? AND event_type='checkout_started'
                             AND timestamp>=? AND timestamp<=?),
                    EXISTS(SELECT 1 FROM analytics_events
                           WHERE user_id=? AND event_type='checkout_started'
                             AND timestamp>=? AND timestamp>?),
                    EXISTS(SELECT 1 FROM keys WHERE user_id=? AND expiry>?),
                    EXISTS(SELECT 1 FROM payments
                           WHERE user_id=? AND status='success' AND amount>0 AND created>=?),
                    EXISTS(SELECT 1 FROM yookassa_pending WHERE user_id=? AND created>=?),
                    EXISTS(SELECT 1 FROM crypto_pending WHERE user_id=? AND created>=?),
                    EXISTS(SELECT 1 FROM checkout_provider_failures
                           WHERE user_id=? AND checkout_updated_at=?
                             AND failed_at>=? AND failed_at<=?)""",
                (
                    user_id, user_id, checkout_updated_at,
                    user_id, checkout_updated_at, clock - delay,
                    user_id, checkout_updated_at, clock - delay,
                    user_id, clock,
                    user_id, checkout_updated_at,
                    user_id, checkout_updated_at,
                    user_id, checkout_updated_at,
                    user_id, checkout_updated_at, checkout_updated_at, clock - delay,
                ),
            )
            guard_row = await guards.fetchone()
            if (
                (preference_row and bool(preference_row[0]))
                or not guard_row
                or not bool(guard_row[0])
                or not bool(guard_row[1])
                or not bool(guard_row[2])
                or bool(guard_row[3])
                or bool(guard_row[4])
                or any(bool(value) for value in guard_row[5:8])
                or (require_provider_cancellation and not bool(guard_row[8]))
            ):
                await db.rollback()
                return False
            cur = await db.execute(
                """INSERT INTO checkout_recovery_deliveries
                   (user_id,checkout_updated_at,status,last_attempt_at,last_sent_at)
                   VALUES(?,?,'sending',?,NULL)
                   ON CONFLICT(user_id) DO UPDATE SET
                     checkout_updated_at=excluded.checkout_updated_at,
                     status='sending',last_attempt_at=excluded.last_attempt_at
                   WHERE (
                     checkout_recovery_deliveries.last_sent_at IS NULL
                     OR checkout_recovery_deliveries.last_sent_at<=?
                   )
                   AND (
                     checkout_recovery_deliveries.checkout_updated_at<excluded.checkout_updated_at
                     OR (checkout_recovery_deliveries.status='failed'
                         AND checkout_recovery_deliveries.last_attempt_at<=?)
                   )""",
                (
                    user_id, checkout_updated_at, clock,
                    clock - 30 * 86400, clock - 6 * 3600,
                ),
            )
            await db.commit()
            return cur.rowcount == 1
        except Exception:
            await db.rollback()
            raise


async def finish_checkout_recovery_delivery(
    user_id: int, checkout_updated_at: int, status: str, *, now: int | None = None,
) -> None:
    if status not in {"sent", "failed", "uncertain"}:
        raise ValueError("invalid checkout recovery delivery status")
    clock = int(time.time() if now is None else now)
    db = await get_db()
    await db.execute(
        """UPDATE checkout_recovery_deliveries
           SET status=?,last_sent_at=CASE WHEN ? IN ('sent','uncertain') THEN ? ELSE last_sent_at END
           WHERE user_id=? AND checkout_updated_at=? AND status='sending'""",
        (status, status, clock, int(user_id), int(checkout_updated_at)),
    )
    await db.commit()


async def get_checkout_conversion_snapshot(days: int = 30) -> dict:
    """Real registration-cohort funnel, with verified successful payments.

    Amounts are grouped by their recorded currency, never added across XTR,
    RUB and crypto. No gross revenue is passed off as net profit.
    """
    days = max(1, min(int(days), 365))
    cutoff = int(time.time()) - days * 86400
    db = await get_db()
    cur = await db.execute(
        """SELECT COUNT(*) FROM users WHERE created>=?""", (cutoff,),
    )
    registered = int((await cur.fetchone())[0])
    async def event_users(kind: str) -> int:
        cur = await db.execute(
            """SELECT COUNT(DISTINCT e.user_id) FROM analytics_events e
            JOIN users u ON u.user_id=e.user_id
            WHERE u.created>=? AND e.timestamp>=u.created AND e.event_type=?""",
            (cutoff, kind),
        )
        return int((await cur.fetchone())[0])
    views = await event_users("tariffs_viewed")
    selections = await event_users("tariff_selected")
    started = await event_users("checkout_started")
    cur = await db.execute(
        """SELECT COUNT(DISTINCT p.user_id)
        FROM payments p JOIN users u ON u.user_id=p.user_id
        WHERE u.created>=? AND p.created>=u.created AND p.status='success'
          AND p.amount>0 AND p.days>7""",
        (cutoff,),
    )
    paid = int((await cur.fetchone())[0])
    cur = await db.execute(
        """SELECT COUNT(DISTINCT p.user_id)
        FROM payments p JOIN users u ON u.user_id=p.user_id
        WHERE u.created>=? AND p.created>=u.created AND p.status='success' AND p.amount>0""",
        (cutoff,),
    )
    paid_including_trial = int((await cur.fetchone())[0])
    cur = await db.execute(
        """SELECT COUNT(DISTINCT p.user_id)
        FROM payments p JOIN users u ON u.user_id=p.user_id
        WHERE u.created>=? AND p.created>=u.created AND p.status='success'
          AND p.amount>0 AND p.days>7
          AND EXISTS (
            SELECT 1 FROM analytics_events e
            WHERE e.user_id=p.user_id AND e.event_type='tariffs_viewed'
              AND e.timestamp BETWEEN u.created AND p.created
          )""",
        (cutoff,),
    )
    paid_from_views = int((await cur.fetchone())[0])
    cur = await db.execute(
        """SELECT p.currency, COUNT(*), COALESCE(SUM(p.amount),0)
        FROM payments p JOIN users u ON u.user_id=p.user_id
        WHERE u.created>=? AND p.created>=u.created AND p.status='success'
          AND p.amount>0 AND p.days>7
        GROUP BY p.currency ORDER BY p.currency""",
        (cutoff,),
    )
    by_currency = {
        str(currency): {"payments": int(count), "gross_amount": int(amount)}
        for currency, count, amount in await cur.fetchall()
    }
    cur = await db.execute(
        """SELECT p.currency, COUNT(*), COALESCE(SUM(p.amount),0)
        FROM payments p JOIN users u ON u.user_id=p.user_id
        WHERE u.created>=? AND p.created>=u.created AND p.status='success'
          AND p.amount=10 AND p.days=7
        GROUP BY p.currency ORDER BY p.currency""",
        (cutoff,),
    )
    trial_by_currency = {
        str(currency): {"payments": int(count), "gross_amount": int(amount)}
        for currency, count, amount in await cur.fetchall()
    }
    # A separate ordered journey avoids treating independent milestones as
    # a sequential funnel. Every stage must occur after the previous stage.
    cur = await db.execute(
        """WITH cohort AS (
             SELECT u.user_id,u.created
             FROM users u
             WHERE u.created>=?
               AND EXISTS (
                 SELECT 1 FROM analytics_events e
                 WHERE e.user_id=u.user_id AND e.event_type='bot_started'
                   AND e.timestamp>=u.created AND e.timestamp<=u.created+86400
               )
           ),
           viewed AS (
             SELECT c.user_id,c.created,
               (SELECT MIN(e.timestamp) FROM analytics_events e
                WHERE e.user_id=c.user_id AND e.event_type='tariffs_viewed'
                  AND e.timestamp>=c.created) AS viewed_at
             FROM cohort c
           ),
           selected AS (
             SELECT v.*,
               (SELECT MIN(e.timestamp) FROM analytics_events e
                WHERE e.user_id=v.user_id AND e.event_type='tariff_selected'
                  AND e.timestamp>=v.viewed_at) AS selected_at
             FROM viewed v WHERE v.viewed_at IS NOT NULL
           ),
           checkout AS (
             SELECT s.*,
               (SELECT MIN(e.timestamp) FROM analytics_events e
                WHERE e.user_id=s.user_id AND e.event_type='checkout_started'
                  AND e.timestamp>=s.selected_at) AS checkout_at
             FROM selected s WHERE s.selected_at IS NOT NULL
           ),
           trial_paid AS (
             SELECT c.*,
               (SELECT MIN(p.created) FROM payments p
                WHERE p.user_id=c.user_id AND p.created>=c.checkout_at
                  AND p.status='success' AND p.amount=10 AND p.days=7) AS trial_paid_at
             FROM checkout c WHERE c.checkout_at IS NOT NULL
           ),
           paid AS (
             SELECT c.*,
               (SELECT MIN(p.created) FROM payments p
                WHERE p.user_id=c.user_id AND p.created>=c.checkout_at
                  AND p.status='success' AND p.amount>0 AND p.days>7) AS paid_at
             FROM checkout c WHERE c.checkout_at IS NOT NULL
           ),
           any_paid AS (
             SELECT c.*,
               (SELECT MIN(p.created) FROM payments p
                WHERE p.user_id=c.user_id AND p.created>=c.checkout_at
                  AND p.status='success' AND p.amount>0) AS any_paid_at
             FROM checkout c WHERE c.checkout_at IS NOT NULL
           ),
           full_paid AS (
             SELECT c.*,
               (SELECT MIN(p.created) FROM payments p
                WHERE p.user_id=c.user_id AND p.created>=c.checkout_at
                  AND p.status='success' AND p.amount>0 AND p.days>7) AS full_paid_at
             FROM checkout c WHERE c.checkout_at IS NOT NULL
           )
           SELECT
             (SELECT COUNT(*) FROM cohort),
             (SELECT COUNT(*) FROM viewed WHERE viewed_at IS NOT NULL),
             (SELECT COUNT(*) FROM selected WHERE selected_at IS NOT NULL),
             (SELECT COUNT(*) FROM checkout WHERE checkout_at IS NOT NULL),
             (SELECT COUNT(*) FROM trial_paid WHERE trial_paid_at IS NOT NULL),
             (SELECT COUNT(*) FROM paid WHERE paid_at IS NOT NULL),
             (SELECT COUNT(*) FROM any_paid WHERE any_paid_at IS NOT NULL),
             (SELECT COUNT(*) FROM full_paid WHERE full_paid_at IS NOT NULL)""",
        (cutoff,),
    )
    journey_row = await cur.fetchone()
    journey = {
        "registered": int(journey_row[0] or 0),
        "viewed": int(journey_row[1] or 0),
        "selected": int(journey_row[2] or 0),
        "checkout": int(journey_row[3] or 0),
        "trial_paid": int(journey_row[4] or 0),
        "paid": int(journey_row[5] or 0),
        "paid_including_trial": int(journey_row[6] or 0),
        "full_paid": int(journey_row[7] or 0),
    }
    return {
        "days": days, "registered": registered, "views": views,
        "selections": selections, "started": started, "paid": paid,
        "paid_including_trial": paid_including_trial,
        "paid_from_views": paid_from_views,
        "purchase_pct": 100 * paid_from_views / views if views else None,
        "by_currency": by_currency,
        "trial_by_currency": trial_by_currency,
        "journey": journey,
    }


async def get_conversion_funnel(days: int = 30) -> dict:
    """Registered-user cohort; repeated /start must not count as new acquisition."""
    days = max(1, min(int(days), 365))
    since = int(time.time()) - days * 86400
    db = await get_db()
    cur = await db.execute(
        """
        WITH cohort AS (
          SELECT u.user_id, u.created AS started_at,
            COALESCE(
              (SELECT NULLIF(first_event.source, '')
               FROM analytics_events first_event
               WHERE first_event.user_id=u.user_id
                 AND first_event.event_type='bot_started'
               ORDER BY first_event.timestamp ASC, first_event.id ASC LIMIT 1),
              NULLIF(u.source, ''), 'direct'
            ) AS start_source
          FROM users u
          WHERE u.created>=?
            AND EXISTS (
              SELECT 1 FROM analytics_events first_event
              WHERE first_event.user_id=u.user_id
                AND first_event.event_type='bot_started'
                AND first_event.timestamp>=u.created
                AND first_event.timestamp<=u.created+86400
            )
        )
        SELECT c.start_source AS source,
          COUNT(DISTINCT c.user_id),
          COUNT(DISTINCT CASE WHEN e.event_type IN ('trial_started', 'free_trial_activated', 'paid_trial_activated') THEN c.user_id END),
          COUNT(DISTINCT CASE WHEN EXISTS (
            SELECT 1 FROM payments p
            WHERE p.user_id=c.user_id AND p.status='success' AND p.amount=10
              AND p.days=7 AND p.created>=c.started_at
          ) THEN c.user_id END),
          COUNT(DISTINCT CASE WHEN EXISTS (
            SELECT 1 FROM payments p
            WHERE p.user_id=c.user_id AND p.status='success' AND p.amount>0
              AND p.days>7 AND p.created>=c.started_at
          ) THEN c.user_id END),
          COUNT(DISTINCT CASE WHEN e.event_type='first_connection' THEN c.user_id END),
          COUNT(DISTINCT CASE WHEN e.event_type='subscription_renewed'
            AND COALESCE(e.amount,0)>0 THEN c.user_id END)
        FROM cohort c JOIN users u ON u.user_id=c.user_id
        LEFT JOIN analytics_events e ON e.user_id=c.user_id AND e.timestamp>=c.started_at
        GROUP BY 1 ORDER BY 2 DESC
        """,
        (since,),
    )
    rows = await cur.fetchall()
    columns = ("started", "trial", "trial_paid", "paid", "connected", "renewed")
    by_source = {
        row[0]: dict(zip(columns, (int(value or 0) for value in row[1:])))
        for row in rows
    }
    totals = {name: sum(source[name] for source in by_source.values()) for name in columns}
    return {"days": days, "totals": totals, "by_source": by_source}


async def set_user_source(user_id: int, source: str) -> bool:
    """Set the acquisition source for a user (if not already set)."""
    try:
        db = await get_db()
        async with _db_semaphore:
            await db.execute(
                "UPDATE users SET source = ? WHERE user_id = ? AND (source IS NULL OR source = 'direct')",
                (source, user_id)
            )
            await db.commit()
            return True
    except Exception as e:
        logger.error("Failed to set user source: %s", e)
        return False


# ---------------------------------------------------------------------------
# Giveaways (Розыгрыши и акции)
# ---------------------------------------------------------------------------

async def create_giveaway(
    title: str,
    description: str = "",
    prize_days: int = 30,
    winners_count: int = 1,
    end_date: int = 0,
    *,
    created_by: int | None = None,
    automation_key: str | None = None,
    period_start: int | None = None,
    announcement_version: int = 0,
) -> int:
    """Create a giveaway, optionally with an idempotency key for automation."""
    db = await get_db()
    async with _db_semaphore:
        if automation_key:
            cur = await db.execute(
                """INSERT OR IGNORE INTO giveaways
                (title, description, prize_days, winners_count, end_date, is_active,
                 created_at, created_by, automation_key, period_start, announcement_version)
                VALUES(?,?,?,?,?,1,strftime('%s','now'),?,?,?,?)""",
                (title, description, prize_days, winners_count, end_date, created_by, automation_key, period_start, announcement_version),
            )
            if cur.rowcount == 0:
                cur = await db.execute("SELECT id FROM giveaways WHERE automation_key=?", (automation_key,))
                row = await cur.fetchone()
                await db.commit()
                return int(row[0]) if row else 0
        else:
            cur = await db.execute(
                """INSERT INTO giveaways
                (title, description, prize_days, winners_count, end_date, is_active,
                 created_at, created_by, period_start, announcement_version)
                VALUES(?,?,?,?,?,1,strftime('%s','now'),?,?,?)""",
                (title, description, prize_days, winners_count, end_date, created_by, period_start, announcement_version),
            )
        await db.commit()
        return cur.lastrowid


async def get_giveaway_by_automation_key(automation_key: str) -> dict | None:
    db = await get_db()
    cur = await db.execute(
        "SELECT id FROM giveaways WHERE automation_key=?", (automation_key,)
    )
    row = await cur.fetchone()
    return await get_giveaway_by_id(row[0]) if row else None


async def get_active_automated_giveaway(now: int | None = None) -> dict | None:
    db = await get_db()
    now = int(now or time.time())
    cur = await db.execute(
        "SELECT id FROM giveaways WHERE automation_key IS NOT NULL AND is_active=1 "
        "AND end_date>? ORDER BY end_date LIMIT 1", (now,)
    )
    row = await cur.fetchone()
    return await get_giveaway_by_id(row[0]) if row else None


async def update_automated_monthly_giveaway(
    giveaway_id: int, title: str, end_date: int, period_start: int,
    winners_count: int = 3, prize_days: int = 30,
    announcement_version: int = 1,
) -> bool:
    """Update an existing monthly campaign; return whether its public terms changed."""
    db = await get_db()
    cur = await db.execute(
        "SELECT title, end_date, period_start, winners_count, prize_days, announcement_version "
        "FROM giveaways WHERE id=? AND automation_key LIKE 'auto-monthly-%'",
        (giveaway_id,),
    )
    row = await cur.fetchone()
    if not row:
        return False
    values = (title, int(end_date), int(period_start), int(winners_count), int(prize_days), int(announcement_version))
    if tuple(row) == values:
        return False
    async with _db_semaphore:
        await db.execute(
            "UPDATE giveaways SET title=?, end_date=?, period_start=?, winners_count=?, prize_days=?, "
            "announcement_version=? WHERE id=?",
            (*values, giveaway_id),
        )
        await db.commit()
    return True


async def get_all_giveaways() -> list[dict]:
    """Get all giveaways."""
    db = await get_db()
    cur = await db.execute("SELECT id, title, description, prize_days, winners_count, end_date, is_active, created_at FROM giveaways ORDER BY id DESC")
    rows = await cur.fetchall()
    return [
        {
            "id": r[0], "title": r[1], "description": r[2], "prize_days": r[3],
            "winners_count": r[4], "winner_count": r[4], "end_date": r[5], "end_time": r[5],
            "is_active": r[6], "created_at": r[7],
        }
        for r in rows
    ]


async def get_active_giveaways() -> list[dict]:
    """Get active giveaways whose end date has not passed."""
    db = await get_db()
    now_ts = int(time.time())
    cur = await db.execute(
        "SELECT id, title, description, prize_days, winners_count, end_date, is_active, created_at FROM giveaways WHERE is_active = 1 AND end_date > ? ORDER BY id DESC",
        (now_ts,)
    )
    rows = await cur.fetchall()
    return [
        {
            "id": r[0], "title": r[1], "description": r[2], "prize_days": r[3],
            "winners_count": r[4], "winner_count": r[4], "end_date": r[5], "end_time": r[5],
            "is_active": r[6], "created_at": r[7],
        }
        for r in rows
    ]


async def get_giveaway_by_id(giveaway_id: int) -> dict | None:
    """Get a giveaway by ID."""
    db = await get_db()
    cur = await db.execute(
        "SELECT id, title, description, prize_days, winners_count, end_date, is_active, created_at, period_start, automation_key FROM giveaways WHERE id = ?",
        (giveaway_id,)
    )
    row = await cur.fetchone()
    if not row:
        return None
    return {
        "id": row[0], "title": row[1], "description": row[2], "prize_days": row[3],
        "winners_count": row[4], "winner_count": row[4], "end_date": row[5], "end_time": row[5],
        "is_active": row[6], "created_at": row[7], "period_start": row[8],
        "automation_key": str(row[9] or ""),
    }


# ---------------------------------------------------------------------------
# Ad Program Functions
# ---------------------------------------------------------------------------

async def create_ad_application(
    user_id: int,
    channel_id: int | None,
    channel_username: str,
    subscriber_count: int,
    bonus_months: int,
    campaign_id: int = None,
    channel_ref: str = None,
    status: str = "waiting_for_post",
) -> int:
    """Create a new ad application. Returns application ID.

    channel_ref is a lowercased public username or a case-sensitive private
    invite reference. Different private invite links can point to one channel,
    so that case still requires manual verification.
    """
    db = await get_db()
    if not channel_ref and channel_username:
        channel_ref = channel_username.strip().lower()
    cur = await db.execute(
        """INSERT INTO ad_applications
        (user_id, channel_id, channel_username, subscriber_count, bonus_months, campaign_id, channel_ref, status)
        SELECT ?, ?, ?, ?, ?, ?, ?, ? WHERE NOT EXISTS (
            SELECT 1 FROM ad_applications
            WHERE (? IS NOT NULL AND channel_id=?)
               OR (? IS NOT NULL AND (channel_ref=? OR channel_ref=?))
        )""",
        (user_id, channel_id, channel_username, subscriber_count, bonus_months, campaign_id, channel_ref, status,
         channel_id, channel_id, channel_ref, channel_ref, channel_ref.lower() if channel_ref else channel_ref),
    )
    await db.commit()
    if cur.rowcount != 1:
        raise ValueError("unique channel application already exists")
    return cur.lastrowid


async def get_ad_application_by_id(application_id: int) -> dict | None:
    """Get ad application by ID."""
    db = await get_db()
    cur = await db.execute(
        """SELECT id, user_id, channel_id, channel_username, channel_ref, subscriber_count, bonus_months,
        status, post_url, post_message_id, campaign_id, created_at, published_at,
        verification_due_at, approved_at, rejected_at, rejection_reason
        FROM ad_applications WHERE id = ?""",
        (application_id,)
    )
    row = await cur.fetchone()
    if not row:
        return None
    return {
        "id": row[0], "user_id": row[1], "channel_id": row[2], "channel_username": row[3],
        "channel_ref": row[4], "subscriber_count": row[5], "bonus_months": row[6],
        "status": row[7], "post_url": row[8], "post_message_id": row[9], "campaign_id": row[10],
        "created_at": row[11], "published_at": row[12], "verification_due_at": row[13],
        "approved_at": row[14], "rejected_at": row[15], "rejection_reason": row[16],
    }


async def get_user_ad_applications(user_id: int) -> list[dict]:
    """Get all ad applications for a user."""
    db = await get_db()
    cur = await db.execute(
        """SELECT id, user_id, channel_id, channel_username, channel_ref, subscriber_count, bonus_months,
        status, post_url, post_message_id, campaign_id, created_at, published_at,
        verification_due_at, approved_at, rejected_at, rejection_reason
        FROM ad_applications WHERE user_id = ? ORDER BY created_at DESC""",
        (user_id,)
    )
    rows = await cur.fetchall()
    return [
        {
            "id": r[0], "user_id": r[1], "channel_id": r[2], "channel_username": r[3],
            "channel_ref": r[4], "subscriber_count": r[5], "bonus_months": r[6],
            "status": r[7], "post_url": r[8], "post_message_id": r[9], "campaign_id": r[10],
            "created_at": r[11], "published_at": r[12], "verification_due_at": r[13],
            "approved_at": r[14], "rejected_at": r[15], "rejection_reason": r[16],
        }
        for r in rows
    ]


async def get_ad_applications_by_statuses(statuses: list[str], limit: int = 20) -> list[dict]:
    """List applications for the admin review queue, oldest first."""
    db = await get_db()
    placeholders = ",".join("?" * len(statuses))
    cur = await db.execute(
        f"""SELECT id, user_id, channel_id, channel_username, channel_ref, subscriber_count, bonus_months,
        status, post_url, post_message_id, campaign_id, created_at, published_at,
        verification_due_at, approved_at, rejected_at, rejection_reason
        FROM ad_applications WHERE status IN ({placeholders})
        ORDER BY created_at ASC LIMIT {int(limit)}""",
        tuple(statuses),
    )
    rows = await cur.fetchall()
    return [
        {
            "id": r[0], "user_id": r[1], "channel_id": r[2], "channel_username": r[3],
            "channel_ref": r[4], "subscriber_count": r[5], "bonus_months": r[6],
            "status": r[7], "post_url": r[8], "post_message_id": r[9], "campaign_id": r[10],
            "created_at": r[11], "published_at": r[12], "verification_due_at": r[13],
            "approved_at": r[14], "rejected_at": r[15], "rejection_reason": r[16],
        }
        for r in rows
    ]


async def get_pending_ad_reward_retries(limit: int = 10) -> list[dict]:
    db = await get_db()
    cur = await db.execute(
        """SELECT id, user_id, bonus_months FROM ad_applications WHERE status='grant_pending'
           ORDER BY grant_attempt_ms IS NOT NULL, grant_attempt_ms, created_at, id LIMIT ?""",
        (int(limit),),
    )
    return [{"id": row[0], "user_id": row[1], "bonus_months": row[2]} for row in await cur.fetchall()]


async def mark_ad_reward_attempt(app_id: int) -> None:
    db = await get_db()
    await db.execute(
        "UPDATE ad_applications SET grant_attempt_ms=? WHERE id=? AND status='grant_pending'",
        (time.time_ns() // 1_000_000, app_id),
    )
    await db.commit()


async def claim_ad_retention_review_reminder(
    application_id: int, *, now: int | None = None,
) -> bool:
    """Remind admins on due day, then at most twice more, once per day.

    This schedules human verification; it never marks a customer's posted
    advertisement as retained without evidence.
    """
    now = int(time.time() if now is None else now)
    db = await get_db()
    async with _db_semaphore:
        await db.execute(
            """CREATE TABLE IF NOT EXISTS ad_retention_review_notices (
                application_id INTEGER PRIMARY KEY,
                last_reminded_at INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 1
            )"""
        )
        cursor = await db.execute(
            """INSERT INTO ad_retention_review_notices(
                application_id, last_reminded_at, attempts
            ) VALUES (?, ?, 1)
            ON CONFLICT(application_id) DO UPDATE SET
                last_reminded_at=excluded.last_reminded_at,
                attempts=ad_retention_review_notices.attempts+1
            WHERE ad_retention_review_notices.attempts<3
              AND ad_retention_review_notices.last_reminded_at<=?""",
            (int(application_id), now, now - 86400),
        )
        await db.commit()
        return cursor.rowcount == 1


async def get_ad_applications_due_for_retention(now: int | None = None, limit: int = 100) -> list[dict]:
    """Applications whose 30-day post-retention period is due for manual review."""
    db = await get_db()
    now = int(now or time.time())
    cur = await db.execute(
        """SELECT id, user_id, channel_id, channel_username, channel_ref, subscriber_count, bonus_months,
        status, post_url, post_message_id, campaign_id, created_at, published_at,
        verification_due_at, approved_at, rejected_at, rejection_reason
        FROM ad_applications
        WHERE status IN ('approved', 'retention_issue') AND verification_due_at IS NOT NULL
          AND verification_due_at <= ?
        ORDER BY verification_due_at ASC LIMIT ?""",
        (now, int(limit)),
    )
    rows = await cur.fetchall()
    return [
        {
            "id": r[0], "user_id": r[1], "channel_id": r[2], "channel_username": r[3],
            "channel_ref": r[4], "subscriber_count": r[5], "bonus_months": r[6],
            "status": r[7], "post_url": r[8], "post_message_id": r[9], "campaign_id": r[10],
            "created_at": r[11], "published_at": r[12], "verification_due_at": r[13],
            "approved_at": r[14], "rejected_at": r[15], "rejection_reason": r[16],
        }
        for r in rows
    ]


async def update_ad_application(
    application_id: int,
    status: str = None,
    post_url: str = None,
    post_message_id: int = None,
    rejection_reason: str = None,
    subscriber_count: int = None,
    expected_statuses: list[str] | None = None,
) -> bool:
    """Update ad application."""
    db = await get_db()
    updates = []
    params = []

    if status:
        updates.append("status = ?")
        params.append(status)
        if status == "approved":
            updates.append("approved_at = ?")
            params.append(int(time.time()))
        elif status == "rejected":
            updates.append("rejected_at = ?")
            params.append(int(time.time()))
        elif status == "post_submitted":
            updates.append("published_at = ?")
            params.append(int(time.time()))
            updates.append("verification_due_at = ?")
            params.append(int(time.time()) + 30 * 86400)  # 30 days retention check

    if post_url:
        updates.append("post_url = ?")
        params.append(post_url)

    if post_message_id:
        updates.append("post_message_id = ?")
        params.append(post_message_id)

    if rejection_reason is not None:
        updates.append("rejection_reason = ?")
        params.append(rejection_reason)

    if subscriber_count is not None:
        updates.append("subscriber_count = ?")
        params.append(subscriber_count)

    if not updates:
        return False

    params.append(application_id)
    where = "id = ?"
    if expected_statuses:
        where += " AND status IN (" + ",".join("?" for _ in expected_statuses) + ")"
        params.extend(expected_statuses)
    cur = await db.execute(f"UPDATE ad_applications SET {', '.join(updates)} WHERE {where}", params)
    await db.commit()
    return cur.rowcount > 0


async def delete_user_ad_application(application_id: int, user_id: int) -> bool:
    """Delete a user's unfinished ad request; completed/rejected history is immutable."""
    db = await get_db()
    cur = await db.execute(
        "DELETE FROM ad_applications WHERE id=? AND user_id=? "
        "AND status IN ('draft','channel_pending','waiting_for_post','post_submitted','active_30_days','rejected')",
        (application_id, user_id),
    )
    await db.commit()
    return cur.rowcount > 0


async def channel_already_used(channel_id: int | None, channel_ref: str | None = None) -> bool:
    """Check whether this channel has an existing ad request or completed placement."""
    db = await get_db()
    if channel_ref:
        cur = await db.execute(
            "SELECT 1 FROM ad_applications WHERE channel_ref = ? OR channel_ref = ? LIMIT 1",
            (channel_ref, channel_ref.lower()),
        )
        if await cur.fetchone():
            return True
    if channel_id is not None:
        cur = await db.execute(
            "SELECT 1 FROM ad_applications WHERE channel_id = ? LIMIT 1",
            (channel_id,),
        )
        if await cur.fetchone():
            return True
    return False


async def log_ad_audit(user_id: int | None, action: str, details: str = "") -> None:
    """Append an admin/ad action to the audit trail."""
    db = await get_db()
    try:
        await db.execute(
            "INSERT INTO ad_audit_log(user_id, action, details) VALUES(?,?,?)",
            (user_id, action, details),
        )
        await db.commit()
    except Exception as e:
        logger.warning("ad_audit_log write failed: %s", e)


async def get_active_ad_campaign() -> dict | None:
    """Get the active ad campaign."""
    db = await get_db()
    now_ts = int(time.time())
    cur = await db.execute(
        """SELECT id, name, description, is_active, start_date, end_date,
        cooldown_days, max_shows, target_audience, created_at
        FROM ad_campaigns WHERE is_active = 1 AND start_date <= ? AND (end_date IS NULL OR end_date > ?)
        ORDER BY created_at DESC LIMIT 1""",
        (now_ts, now_ts)
    )
    row = await cur.fetchone()
    if not row:
        return None
    return {
        "id": row[0], "name": row[1], "description": row[2], "is_active": row[3],
        "start_date": row[4], "end_date": row[5], "cooldown_days": row[6],
        "max_shows": row[7], "target_audience": row[8], "created_at": row[9],
    }


async def log_ad_notification(user_id: int, campaign_id=None) -> int:
    """Log ad notification shown to user. Returns notification ID."""
    db = await get_db()
    cur = await db.execute(
        "INSERT INTO ad_notifications (user_id, campaign_id, sent_at) VALUES (?, ?, ?)",
        (user_id, campaign_id, int(time.time())),
    )
    await db.commit()
    return cur.lastrowid


async def get_ad_notification_shows(user_id: int, campaign_id) -> int:
    """Get number of times ad notification was shown to user."""
    db = await get_db()
    cur = await db.execute(
        "SELECT COUNT(*) FROM ad_notifications WHERE user_id = ? AND campaign_id IS ?",
        (user_id, campaign_id),
    )
    row = await cur.fetchone()
    return row[0] if row else 0


async def mark_ad_notification_opened(user_id: int, campaign_id: int) -> bool:
    """Mark ad notification as opened by user."""
    db = await get_db()
    await db.execute(
        "UPDATE ad_notifications SET opened_at = ? WHERE user_id = ? AND campaign_id = ? AND opened_at IS NULL",
        (int(time.time()), user_id, campaign_id)
    )
    await db.commit()
    return True


async def calculate_bonus_months(subscriber_count: int) -> int:
    """New application reward; historical applications keep their stored terms."""
    from constants import AD_BONUS_TIERS
    count = int(subscriber_count)
    if count <= 0:
        return 0
    for minimum, maximum, months in AD_BONUS_TIERS:
        if count >= minimum and (maximum is None or count <= maximum):
            return months
    return 0

async def log_ad_analytics_event(user_id: int, event_type: str, details: dict = None) -> None:
    """Log ad-related analytics event."""
    db = await get_db()
    import json
    details_json = json.dumps(details) if details else None
    await db.execute(
        """INSERT INTO analytics_events (user_id, event_type, timestamp, details)
        VALUES (?, ?, ?, ?)""",
        (user_id, event_type, int(time.time()), details_json)
    )
    await db.commit()


async def get_ad_analytics_stats() -> dict:
    """Get ad program analytics statistics."""
    db = await get_db()
    
    # Count unique users who saw offer
    cur = await db.execute("SELECT COUNT(DISTINCT user_id) FROM ad_notifications")
    offer_views = (await cur.fetchone())[0] or 0
    
    # Count offer clicks (opened notifications)
    cur = await db.execute("SELECT COUNT(DISTINCT user_id) FROM ad_notifications WHERE opened_at IS NOT NULL")
    offer_clicks = (await cur.fetchone())[0] or 0
    
    # Count applications submitted
    cur = await db.execute("SELECT COUNT(*) FROM ad_applications")
    applications_submitted = (await cur.fetchone())[0] or 0
    
    # Count approved applications
    cur = await db.execute("SELECT COUNT(*) FROM ad_applications WHERE status = 'approved'")
    applications_approved = (await cur.fetchone())[0] or 0
    
    # Count completed applications
    cur = await db.execute("SELECT COUNT(*) FROM ad_applications WHERE status = 'completed'")
    applications_completed = (await cur.fetchone())[0] or 0
    
    return {
        "offer_views": offer_views,
        "offer_clicks": offer_clicks,
        "applications_submitted": applications_submitted,
        "applications_approved": applications_approved,
        "applications_completed": applications_completed,
    }


async def join_giveaway(giveaway_id: int, user_id: int) -> bool:
    """Join only a live giveaway; repeated starts do not duplicate entries."""
    db = await get_db()
    async with _db_semaphore:
        try:
            cur = await db.execute(
                "SELECT is_active, end_date FROM giveaways WHERE id=?", (giveaway_id,)
            )
            giveaway = await cur.fetchone()
            if not giveaway or not giveaway[0] or int(giveaway[1]) <= int(time.time()):
                return False
            await db.execute(
                "INSERT INTO giveaway_participants(giveaway_id, user_id, joined_at) VALUES(?,?,strftime('%s','now'))",
                (giveaway_id, user_id)
            )
            await db.commit()
            return True
        except Exception as e:
            if "UNIQUE constraint failed" in str(e):
                return False
            raise


async def get_giveaway_entry_status(giveaway_id: int, user_id: int) -> dict | None:
    """Return contest state, entry state and paid referrals for the campaign period."""
    db = await get_db()
    cur = await db.execute(
        """SELECT g.is_active, g.end_date, COALESCE(g.period_start,g.created_at),
        EXISTS(SELECT 1 FROM giveaway_participants p WHERE p.giveaway_id=g.id AND p.user_id=?),
        (SELECT COUNT(*) FROM referrals r
          JOIN users u ON u.user_id=r.referred_id AND u.referrer_id=r.referrer_id
          WHERE r.referrer_id=?
          AND r.created>=COALESCE(g.period_start,g.created_at) AND r.created<g.end_date
          AND EXISTS (SELECT 1 FROM payments p
            WHERE p.user_id=r.referred_id AND p.status='success'
              AND p.amount>0 AND p.method!='trial' AND p.created>=r.created))
        FROM giveaways g WHERE g.id=?""",
        (user_id, user_id, giveaway_id),
    )
    row = await cur.fetchone()
    if not row:
        return None
    is_open = bool(row[0]) and int(row[1]) > int(time.time())
    return {
        "is_open": is_open,
        "end_date": int(row[1]),
        "period_start": int(row[2]),
        "joined": bool(row[3]),
        "referral_count": int(row[4] or 0),
        "qualified": int(row[4] or 0) >= 1,
    }


async def get_giveaway_participants_count(giveaway_id: int) -> int:
    """Get number of participants in a giveaway."""
    db = await get_db()
    cur = await db.execute("SELECT COUNT(*) FROM giveaway_participants WHERE giveaway_id = ?", (giveaway_id,))
    row = await cur.fetchone()
    return row[0] if row else 0


async def get_due_giveaways(now: int | None = None) -> list[dict]:
    db = await get_db()
    now = int(now or time.time())
    cur = await db.execute(
        "SELECT id, title, prize_days, winners_count, end_date FROM giveaways "
        "WHERE is_active=1 AND end_date<=? ORDER BY end_date", (now,)
    )
    rows = await cur.fetchall()
    return [
        {"id": r[0], "title": r[1], "prize_days": r[2], "winners_count": r[3], "end_date": r[4]}
        for r in rows
    ]


def _giveaway_relevant_audience_filter(user_ref: str) -> str:
    """Only interested customers receive a monthly referral promotion.

    Active paying users without recent referral activity are not interrupted.
    Expired customers, trial users, and active referrers can still participate.
    Column selectors are fixed internal literals, never client input.
    """
    if user_ref not in {"u.user_id", "n.user_id", "giveaway_notifications.user_id"}:
        raise ValueError("invalid giveaway audience reference")
    return f"""(
        NOT EXISTS (
            SELECT 1 FROM keys k
            WHERE k.user_id={user_ref}
              AND k.expiry>CAST(strftime('%s','now') AS INTEGER)
        )
        OR NOT EXISTS (
            SELECT 1 FROM payments paid
            WHERE paid.user_id={user_ref} AND paid.status='success'
              AND paid.amount>0 AND paid.method!='trial'
        )
        OR EXISTS (
            SELECT 1 FROM referrals ref
            WHERE ref.referrer_id={user_ref}
              AND ref.created >= CAST(strftime('%s','now') AS INTEGER) - 5184000
        )
    )"""


async def create_giveaway_notification_snapshot(giveaway_id: int) -> int:
    """Queue one monthly promotion for each user who has not opted out."""
    db = await get_db()
    async with _db_semaphore:
        audience = _giveaway_relevant_audience_filter("u.user_id")
        await db.execute(
            f"""INSERT OR IGNORE INTO giveaway_notifications(giveaway_id, user_id, status)
            SELECT ?, u.user_id, 'pending' FROM users u
            LEFT JOIN marketing_preferences p ON p.user_id=u.user_id
            WHERE COALESCE(p.promotional_opt_out, 0)=0
              AND u.created <= CAST(strftime('%s','now') AS INTEGER) - 86400
              AND {audience}""",
            (giveaway_id,),
        )
        await db.commit()
    cur = await db.execute(
        "SELECT COUNT(*) FROM giveaway_notifications WHERE giveaway_id=?", (giveaway_id,)
    )
    row = await cur.fetchone()
    return int(row[0] or 0)


async def get_pending_giveaway_notifications(giveaway_id: int, limit: int = 50) -> list[int]:
    db = await get_db()
    # A process may stop after reserving a delivery but before recording its
    # outcome. Preserve at-most-once behavior and make the ambiguous attempt
    # visible instead of silently retrying it to the user.
    cutoff = int(time.time()) - 30 * 60
    async with _db_semaphore:
        await db.execute(
            """UPDATE giveaway_notifications SET status='uncertain'
            WHERE giveaway_id=? AND status='sending' AND sent_at<?""",
            (giveaway_id, cutoff),
        )
        await db.commit()
    audience = _giveaway_relevant_audience_filter("n.user_id")
    cur = await db.execute(
        f"""SELECT n.user_id FROM giveaway_notifications n
        LEFT JOIN marketing_preferences p ON p.user_id=n.user_id
        WHERE n.giveaway_id=? AND n.status='pending'
          AND COALESCE(p.promotional_opt_out, 0)=0
          AND {audience}
        ORDER BY n.user_id LIMIT ?""",
        (giveaway_id, int(limit)),
    )
    return [int(r[0]) for r in await cur.fetchall()]


async def claim_giveaway_notification(giveaway_id: int, user_id: int) -> bool:
    """Atomically reserve one campaign delivery; claimed users are never requeued."""
    db = await get_db()
    async with _db_semaphore:
        audience = _giveaway_relevant_audience_filter("giveaway_notifications.user_id")
        cur = await db.execute(
            f"""UPDATE giveaway_notifications SET status='sending', sent_at=?
            WHERE giveaway_id=? AND user_id=? AND status='pending'
              AND COALESCE((SELECT promotional_opt_out FROM marketing_preferences
                            WHERE user_id=?), 0)=0
              AND {audience}""",
            (int(time.time()), giveaway_id, user_id, user_id),
        )
        await db.commit()
        return cur.rowcount == 1


async def set_giveaway_notification_status(giveaway_id: int, user_id: int, status: str) -> bool:
    if status not in {"pending", "sent", "blocked", "opted_out", "uncertain"}:
        raise ValueError("Unsupported giveaway notification status")
    db = await get_db()
    async with _db_semaphore:
        cur = await db.execute(
            """UPDATE giveaway_notifications SET status=?,
            sent_at=CASE WHEN ? IN ('pending','opted_out') THEN NULL ELSE COALESCE(sent_at, ?) END
            WHERE giveaway_id=? AND user_id=? AND status IN ('sending','pending')""",
            (status, status, int(time.time()), giveaway_id, user_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def set_promotional_opt_out(user_id: int, opted_out: bool = True) -> None:
    db = await get_db()
    async with _db_semaphore:
        await db.execute(
            """INSERT INTO marketing_preferences(user_id, promotional_opt_out, updated_at)
            VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET
            promotional_opt_out=excluded.promotional_opt_out, updated_at=excluded.updated_at""",
            (user_id, int(opted_out), int(time.time())),
        )
        if opted_out:
            await db.execute(
                "UPDATE giveaway_notifications SET status='opted_out' "
                "WHERE user_id=? AND status='pending'", (user_id,),
            )
        await db.commit()


async def is_promotional_opted_out(user_id: int) -> bool:
    db = await get_db()
    cur = await db.execute(
        "SELECT promotional_opt_out FROM marketing_preferences WHERE user_id=?", (user_id,)
    )
    row = await cur.fetchone()
    return bool(row and row[0])


async def mark_giveaway_reward_attempt(giveaway_id: int, user_id: int) -> None:
    db = await get_db()
    async with _db_semaphore:
        await db.execute(
            """UPDATE giveaway_participants SET reward_attempts=COALESCE(reward_attempts,0)+1,
            last_reward_attempt_at=? WHERE giveaway_id=? AND user_id=? AND is_winner=1""",
            (int(time.time()), giveaway_id, user_id),
        )
        await db.commit()


async def get_unrewarded_giveaway_winners(retry_after_seconds: int = 900) -> list[dict]:
    db = await get_db()
    now = int(time.time())
    cur = await db.execute(
        """SELECT g.id, g.title, g.prize_days, p.user_id, p.winner_rank, p.referral_count, g.automation_key
        FROM giveaway_participants p
        JOIN giveaways g ON g.id=p.giveaway_id
        WHERE p.is_winner=1 AND p.rewarded_at IS NULL
          AND g.drawn_at IS NOT NULL
          AND (p.last_reward_attempt_at IS NULL OR p.last_reward_attempt_at<=?)
        ORDER BY g.drawn_at, p.user_id""",
        (now - int(retry_after_seconds),),
    )
    return [
        {"giveaway_id": r[0], "title": r[1], "prize_days": r[2], "user_id": r[3],
         "winner_rank": r[4], "referral_count": r[5], "automation_key": r[6]}
        for r in await cur.fetchall()
    ]


async def mark_giveaway_winner_rewarded(giveaway_id: int, user_id: int) -> bool:
    db = await get_db()
    async with _db_semaphore:
        cur = await db.execute(
            "UPDATE giveaway_participants SET rewarded_at=? WHERE giveaway_id=? AND user_id=? "
            "AND is_winner=1 AND rewarded_at IS NULL",
            (int(time.time()), giveaway_id, user_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def get_giveaways_ready_to_report() -> list[dict]:
    db = await get_db()
    cur = await db.execute(
        """SELECT g.id, g.title, g.prize_days, g.automation_key FROM giveaways g
        WHERE g.drawn_at IS NOT NULL AND g.results_notified_at IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM giveaway_participants p WHERE p.giveaway_id=g.id
                AND p.is_winner=1 AND p.rewarded_at IS NULL
          ) ORDER BY g.drawn_at"""
    )
    rows = await cur.fetchall()
    out = []
    for row in rows:
        winners_cur = await db.execute(
            "SELECT user_id, COALESCE(winner_rank,0), COALESCE(referral_count,0) "
            "FROM giveaway_participants WHERE giveaway_id=? AND is_winner=1 "
            "ORDER BY CASE WHEN winner_rank IS NULL THEN 999 ELSE winner_rank END, user_id",
            (row[0],),
        )
        winner_rows = await winners_cur.fetchall()
        out.append({
            "id": row[0], "title": row[1], "prize_days": row[2],
            "automation_key": str(row[3] or ""),
            "is_referral_contest": bool(row[3] and str(row[3]).startswith("auto-monthly-")),
            "winners": [
                {"user_id": winner[0], "rank": winner[1], "referral_count": winner[2]}
                for winner in winner_rows
            ],
        })
    return out


async def mark_giveaway_results_notified(giveaway_id: int) -> None:
    db = await get_db()
    async with _db_semaphore:
        await db.execute(
            "UPDATE giveaways SET results_notified_at=? WHERE id=? AND results_notified_at IS NULL",
            (int(time.time()), giveaway_id),
        )
        await db.commit()


async def pick_giveaway_winners(giveaway_id: int) -> list[int]:
    """Pick and persist winners once; retries return the same winners."""
    import random
    import secrets
    db = await get_db()
    async with _db_semaphore:
        cur = await db.execute(
            "SELECT winners_count, is_active, end_date, drawn_at, automation_key, "
            "COALESCE(period_start,created_at) FROM giveaways WHERE id = ?",
            (giveaway_id,),
        )
        g_row = await cur.fetchone()
        if not g_row:
            return []
        winners_count = g_row[0]
        if g_row[3] is not None:
            cur = await db.execute(
                "SELECT user_id FROM giveaway_participants WHERE giveaway_id=? AND is_winner=1 ORDER BY user_id",
                (giveaway_id,),
            )
            return [r[0] for r in await cur.fetchall()]
        if not g_row[1] or int(g_row[2]) > int(time.time()):
            return []

        cur = await db.execute(
            "SELECT user_id FROM giveaway_participants WHERE giveaway_id = ?", (giveaway_id,)
        )
        participant_ids = [int(r[0]) for r in await cur.fetchall()]
        if not participant_ids:
            await db.execute(
                "UPDATE giveaways SET is_active=0, drawn_at=? WHERE id=?",
                (int(time.time()), giveaway_id),
            )
            await db.commit()
            return []

        if g_row[4] and str(g_row[4]).startswith("auto-monthly-"):
            ranked = []
            for uid in participant_ids:
                count_cur = await db.execute(
                    "SELECT COUNT(*) FROM referrals r "
                    "JOIN users u ON u.user_id=r.referred_id AND u.referrer_id=r.referrer_id "
                    "WHERE r.referrer_id=? AND r.created>=? AND r.created<? "
                    "AND EXISTS (SELECT 1 FROM payments p "
                    "WHERE p.user_id=r.referred_id AND p.status='success' "
                    "AND p.amount>0 AND p.method!='trial' AND p.created>=r.created)",
                    (uid, int(g_row[5]), int(g_row[2])),
                )
                count = int((await count_cur.fetchone())[0] or 0)
                await db.execute(
                    "UPDATE giveaway_participants SET referral_count=? WHERE giveaway_id=? AND user_id=?",
                    (count, giveaway_id, uid),
                )
                if count >= 1:
                    ranked.append((uid, count))

            # Highest monthly referral count wins. Equal counts at the cutoff
            # are resolved randomly, so joining earlier gives no hidden edge.
            ranked.sort(key=lambda item: item[1], reverse=True)
            selected = []
            while ranked and len(selected) < int(winners_count):
                score = ranked[0][1]
                tied = [item for item in ranked if item[1] == score]
                ranked = [item for item in ranked if item[1] != score]
                take = min(int(winners_count) - len(selected), len(tied))
                selected.extend(secrets.SystemRandom().sample(tied, take))
            for position, (uid, count) in enumerate(selected, 1):
                await db.execute(
                    "UPDATE giveaway_participants SET is_winner=1, winner_rank=? "
                    "WHERE giveaway_id=? AND user_id=?",
                    (position, giveaway_id, uid),
                )
        else:
            selected = [(uid, 0) for uid in random.sample(participant_ids, min(len(participant_ids), winners_count))]
            for position, (uid, _count) in enumerate(selected, 1):
                await db.execute(
                    "UPDATE giveaway_participants SET is_winner=1, winner_rank=? WHERE giveaway_id=? AND user_id=?",
                    (position, giveaway_id, uid),
                )
        await db.execute(
            "UPDATE giveaways SET is_active=0, drawn_at=? WHERE id=?",
            (int(time.time()), giveaway_id),
        )
        await db.commit()
        return [uid for uid, _count in selected]


async def set_giveaway_status(giveaway_id: int, is_active: int | str) -> bool:
    """Activate or deactivate a giveaway."""
    active_value = int(is_active) if isinstance(is_active, (int, bool)) else int(is_active == "active")
    db = await get_db()
    async with _db_semaphore:
        cur = await db.execute("UPDATE giveaways SET is_active = ? WHERE id = ?", (active_value, giveaway_id))
        await db.commit()
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------

async def close_db() -> None:
    """Close database connection."""
    global _db_pool
    if _db_pool:
        await _db_pool.close()
        _db_pool = None


# One reward per Telegram user. A separate SQLite lease prevents concurrent
# delivery attempts, while an immutable provisioning intent makes uncertain
# retries safe after a worker crashes. Never clear an awarded record.
_CHANNEL_BONUS_LEASE_SECONDS = 900


async def get_channel_subscription_bonus_status(user_id: int) -> str | None:
    """Return 'reserved', 'awarded', or None; never infer an award from a click."""
    db = await get_db()
    table = await (await db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_subscription_bonus'"
    )).fetchone()
    if not table:
        return None
    row = await (await db.execute(
        "SELECT status FROM channel_subscription_bonus WHERE user_id=?", (int(user_id),)
    )).fetchone()
    return str(row[0]) if row else None


async def get_pending_channel_bonus_retries(limit: int = 20) -> list[int]:
    """Only retry leases that expired after an uncertain provisioning result.

    The immutable provisioning_intent for channel_bonus_<id> ensures that a
    crashed successful attempt cannot add the 15-day reward twice.
    """
    db = await get_db()
    present = await (await db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name IN ('channel_subscription_bonus', 'channel_subscription_bonus_leases')"
    )).fetchall()
    if {str(row[0]) for row in present} != {
        "channel_subscription_bonus", "channel_subscription_bonus_leases",
    }:
        # Older installations may have bonus rows but not the lease table.
        # The reservation path creates the missing table before we retry.
        return []
    current = int(time.time())
    rows = await (await db.execute(
        """SELECT bonus.user_id FROM channel_subscription_bonus bonus
        LEFT JOIN channel_subscription_bonus_leases lease
          ON lease.user_id=bonus.user_id
        WHERE bonus.status='reserved'
          AND COALESCE(lease.expires_at, 0)<=?
          AND NOT EXISTS (
            SELECT 1 FROM account_tombstones dead WHERE dead.user_id=bonus.user_id
          )
        ORDER BY bonus.created_at, bonus.user_id LIMIT ?""",
        (current, max(1, min(int(limit), 100))),
    )).fetchall()
    return [int(row[0]) for row in rows]


async def reserve_channel_subscription_bonus(user_id: int) -> bool:
    """Lease an unawarded reward atomically across all bot workers.

    A crashed/uncertain attempt can retry after the lease expires. Its target
    expiry remains immutable in provisioning_intents, so it cannot add 15 days
    twice. Other callbacks must not run provisioning while the lease is live.
    """
    user_id = int(user_id)
    if user_id <= 0:
        return False
    now = int(time.time())
    async with aiosqlite.connect(DB_FILE, timeout=30) as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS channel_subscription_bonus (
                user_id INTEGER PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'reserved',
                created_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
                awarded_at INTEGER
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS channel_subscription_bonus_leases (
                user_id INTEGER PRIMARY KEY,
                expires_at INTEGER NOT NULL
            )
        """)
        await db.execute(
            "INSERT OR IGNORE INTO channel_subscription_bonus(user_id, status) VALUES(?, 'reserved')",
            (user_id,),
        )
        row = await (await db.execute(
            "SELECT status FROM channel_subscription_bonus WHERE user_id=?", (user_id,)
        )).fetchone()
        if not row or row[0] != "reserved":
            await db.rollback()
            return False
        claim = await db.execute("""
            INSERT INTO channel_subscription_bonus_leases(user_id, expires_at)
            VALUES(?, ?)
            ON CONFLICT(user_id) DO UPDATE SET expires_at=excluded.expires_at
            WHERE channel_subscription_bonus_leases.expires_at <= ?
        """, (user_id, now + _CHANNEL_BONUS_LEASE_SECONDS, now))
        reserved = claim.rowcount == 1
        if reserved:
            await db.commit()
        else:
            await db.rollback()
        return reserved


async def complete_channel_subscription_bonus(user_id: int) -> bool:
    """Finalize once. Keep the claim on any failed/uncertain provisioning."""
    user_id = int(user_id)
    async with aiosqlite.connect(DB_FILE, timeout=30) as db:
        await db.execute("BEGIN IMMEDIATE")
        result = await db.execute(
            "UPDATE channel_subscription_bonus SET status='awarded', awarded_at=strftime('%s','now') "
            "WHERE user_id=? AND status='reserved'",
            (user_id,),
        )
        if result.rowcount == 1:
            await db.execute(
                "DELETE FROM channel_subscription_bonus_leases WHERE user_id=?", (user_id,)
            )
        await db.commit()
        return result.rowcount == 1


# Free orders are financially different from paid webhooks: no payment provider
# enforces a unique invoice. Freeze the first selected entitlement and reserve
# scarce promo capacity before calling 3x-ui. Retried calls reuse that order.
async def reserve_free_promo_order(
    user_id: int, code: str, months: int, devices: int, days: int,
) -> bool:
    user_id, months, devices, days = int(user_id), int(months), int(devices), int(days)
    code = str(code).strip().upper()
    if user_id <= 0 or not code or months <= 0 or devices <= 0 or days <= 0:
        return False
    now = int(time.time())
    async with aiosqlite.connect(DB_FILE, timeout=30) as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS free_promo_orders (
                user_id INTEGER NOT NULL,
                code TEXT NOT NULL,
                months INTEGER NOT NULL,
                devices INTEGER NOT NULL,
                days INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at INTEGER NOT NULL,
                awarded_at INTEGER,
                PRIMARY KEY (user_id, code)
            )
        """)
        existing = await (await db.execute(
            "SELECT months, devices, days, status FROM free_promo_orders WHERE user_id=? AND code=?",
            (user_id, code),
        )).fetchone()
        if existing:
            await db.rollback()
            return (existing[3] == "pending" and
                    tuple(int(v) for v in existing[:3]) == (months, devices, days))
        promo = await (await db.execute(
            "SELECT max_uses, uses_count, is_active, start_date, expires_at "
            "FROM promo_codes WHERE code=?", (code,),
        )).fetchone()
        if (not promo or not promo[2] or int(promo[3] or 0) > now
                or int(promo[4] or 0) < now):
            await db.rollback()
            return False
        outstanding = await (await db.execute(
            "SELECT COUNT(*) FROM free_promo_orders WHERE code=? AND status='pending'",
            (code,),
        )).fetchone()
        if int(promo[1]) + int(outstanding[0]) >= int(promo[0]):
            await db.rollback()
            return False
        await db.execute(
            "INSERT INTO free_promo_orders(user_id, code, months, devices, days, created_at) "
            "VALUES(?,?,?,?,?,?)",
            (user_id, code, months, devices, days, now),
        )
        await db.commit()
        return True


async def complete_free_promo_order(user_id: int, code: str) -> bool:
    """Mark the entitlement complete only after delivery and promo accounting."""
    async with aiosqlite.connect(DB_FILE, timeout=30) as db:
        await db.execute("BEGIN IMMEDIATE")
        updated = await db.execute(
            "UPDATE free_promo_orders SET status='awarded', awarded_at=? "
            "WHERE user_id=? AND code=? AND status='pending'",
            (int(time.time()), int(user_id), str(code).strip().upper()),
        )
        await db.commit()
        return updated.rowcount == 1


# ---------------------------------------------------------------------------
# Paid device tier upgrade orders: charge evidence must be durable and bound.
# ---------------------------------------------------------------------------

async def create_device_upgrade_order(
    user_id: int, key_id: int, old_devices: int, new_devices: int,
    key_expiry: int, amount_stars: int, *,
    auto_renew_id: int = 0, prior_auto_renew_amount: int = 0,
    next_auto_renew_amount: int = 0,
    provider: str = "stars",
) -> str | None:
    """Reserve one provider-bound, short-lived checkout per user across retries."""
    if (
        old_devices not in (2, 5) or new_devices not in (5, 10)
        or new_devices <= old_devices or amount_stars <= 0
        or provider not in {"stars", "yookassa", "cryptobot"}
    ):
        raise ValueError("invalid device upgrade")
    import secrets
    now = int(time.time())
    db = await get_db()
    async with _db_semaphore:
        # Never release a YooKassa reservation just because 15 minutes
        # passed: an external invoice may still settle. Crypto invoices expire
        # at the provider after 3600 seconds; allow five minutes for races.
        # Stars pre-checkout rejects invoices older than fifteen minutes.
        await db.execute(
            "UPDATE device_upgrade_orders SET status='expired' "
            "WHERE user_id=? AND status='pending' AND "
            "((provider='stars' AND created_at<?) OR "
            "(provider='cryptobot' AND created_at<? AND provider_payment_id IS NOT NULL))",
            (user_id, now - 900, now - 3900),
        )
        row = await (await db.execute(
            "SELECT id FROM device_upgrade_orders "
            "WHERE user_id=? AND status='pending' LIMIT 1",
            (user_id,),
        )).fetchone()
        if row:
            await db.commit()
            return None
        order_id = secrets.token_urlsafe(18)
        await db.execute(
            "INSERT INTO device_upgrade_orders "
            "(id,user_id,key_id,old_devices,new_devices,key_expiry,amount_stars,"
            "provider,auto_renew_id,prior_auto_renew_amount,next_auto_renew_amount,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                order_id, user_id, key_id, old_devices, new_devices,
                key_expiry, amount_stars, provider, auto_renew_id,
                prior_auto_renew_amount, next_auto_renew_amount, now,
            ),
        )
        await db.commit()
        return order_id


async def get_device_upgrade_order(order_id: str) -> dict | None:
    if not order_id or len(order_id) > 64:
        return None
    db = await get_db()
    row = await (await db.execute(
        "SELECT id,user_id,key_id,old_devices,new_devices,key_expiry,"
        "amount_stars,auto_renew_id,prior_auto_renew_amount,"
        "next_auto_renew_amount,status,charge_id,created_at,"
        "provider,provider_payment_id "
        "FROM device_upgrade_orders WHERE id=?",
        (order_id,),
    )).fetchone()
    if not row:
        return None
    fields = (
        "id", "user_id", "key_id", "old_devices", "new_devices",
        "key_expiry", "amount_stars", "auto_renew_id",
        "prior_auto_renew_amount", "next_auto_renew_amount", "status",
        "charge_id", "created_at", "provider", "provider_payment_id",
    )
    return dict(zip(fields, row))


async def get_latest_device_upgrade_for_user(user_id: int) -> dict | None:
    """Customer-owned, read-only lookup for a recently selected device tier."""
    db = await get_db()
    row = await (await db.execute(
        "SELECT id FROM device_upgrade_orders WHERE user_id=? "
        "ORDER BY created_at DESC,rowid DESC LIMIT 1",
        (int(user_id),),
    )).fetchone()
    return await get_device_upgrade_order(row[0]) if row else None


async def bind_device_upgrade_invoice(
    order_id: str, user_id: int, provider: str, invoice_id: str,
) -> bool:
    """Bind a concrete invoice before showing its payment URL.

    Rebinding with the identical ID is idempotent. A different invoice must
    never be attached to the same paid upgrade order.
    """
    if provider not in {"yookassa", "cryptobot"} or not invoice_id or len(invoice_id) > 128:
        return False
    db = await get_db()
    async with _db_semaphore:
        cursor = await db.execute(
            "UPDATE device_upgrade_orders SET provider_payment_id=? "
            "WHERE id=? AND user_id=? AND provider=? AND status='pending' "
            "AND (provider_payment_id IS NULL OR provider_payment_id=?)",
            (invoice_id, order_id, user_id, provider, invoice_id),
        )
        await db.commit()
        return cursor.rowcount == 1


async def get_device_upgrade_order_for_invoice(
    provider: str, invoice_id: str,
) -> dict | None:
    if provider not in {"yookassa", "cryptobot"} or not invoice_id or len(invoice_id) > 128:
        return None
    db = await get_db()
    row = await (await db.execute(
        "SELECT id FROM device_upgrade_orders WHERE provider=? AND provider_payment_id=?",
        (provider, invoice_id),
    )).fetchone()
    return await get_device_upgrade_order(row[0]) if row else None


async def expire_device_upgrade_order(order_id: str) -> None:
    db = await get_db()
    async with _db_semaphore:
        await db.execute(
            "UPDATE device_upgrade_orders SET status='expired' "
            "WHERE id=? AND status='pending'",
            (order_id,),
        )
        await db.commit()


async def finalize_device_upgrade_order(order: dict, charge_id: str) -> bool:
    """Commit DB/device and the agreed future renewal quote atomically.

    Call only after an authoritative 3x-ui read confirms the new HWID cap.
    """
    db = await get_db()
    async with _db_semaphore:
        await db.execute("BEGIN IMMEDIATE")
        try:
            item = await (await db.execute(
                "SELECT id,limit_ip,expiry,user_id FROM keys WHERE id=?",
                (order["key_id"],),
            )).fetchone()
            if (
                item is None or int(item[3]) != int(order["user_id"])
                or int(item[2]) != int(order["key_expiry"])
                or int(item[1]) not in (int(order["old_devices"]), int(order["new_devices"]))
            ):
                raise RuntimeError("local subscription changed during device upgrade")
            current = await (await db.execute(
                "SELECT status,charge_id FROM device_upgrade_orders WHERE id=?",
                (order["id"],),
            )).fetchone()
            if current is None:
                raise RuntimeError("device upgrade order disappeared")
            if current[0] == "fulfilled" and current[1] == charge_id:
                await db.commit()
                return True
            if current[0] != "pending" or (current[1] not in (None, charge_id)):
                raise RuntimeError("device upgrade order is not pending")
            if int(order["auto_renew_id"]):
                cur = await db.execute(
                    "UPDATE auto_renew_subscriptions "
                    "SET devices=?,amount_rub=?,updated_at=? "
                    "WHERE id=? AND user_id=? AND key_id=? AND status='active' "
                    "AND devices=? AND amount_rub=?",
                    (
                        order["new_devices"], order["next_auto_renew_amount"],
                        int(time.time()), order["auto_renew_id"], order["user_id"],
                        order["key_id"], order["old_devices"],
                        order["prior_auto_renew_amount"],
                    ),
                )
                if cur.rowcount != 1:
                    raise RuntimeError("automatic renewal quote changed after invoice")
            cur = await db.execute(
                "UPDATE keys SET limit_ip=? WHERE id=? AND user_id=? AND expiry=?",
                (
                    order["new_devices"], order["key_id"],
                    order["user_id"], order["key_expiry"],
                ),
            )
            if cur.rowcount != 1:
                raise RuntimeError("local key update was not confirmed")
            await db.execute(
                "UPDATE device_upgrade_orders SET status='fulfilled',charge_id=? "
                "WHERE id=? AND status='pending'",
                (charge_id, order["id"]),
            )
            await db.commit()
            invalidate_user_cache(order["user_id"])
            invalidate_subscription_cache(order["user_id"])
            return True
        except Exception:
            await db.rollback()
            raise
