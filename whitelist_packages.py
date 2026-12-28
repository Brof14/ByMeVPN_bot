"""Paid white-list data packages with durable, provider-specific payment checks."""

from __future__ import annotations

import logging
import time
from decimal import Decimal, InvalidOperation

from database import get_db, _db_semaphore

PACKAGE_PRICES_RUB = {10: 39, 20: 69, 50: 139, 100: 249}
WHITELIST_INBOUND_ID = 117
_VALID_PROVIDERS = frozenset({"yookassa", "cryptobot", "stars"})
logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS whitelist_package_orders (
    payment_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    package_gb INTEGER NOT NULL CHECK(package_gb IN (10,20,50,100)),
    amount_rub INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','fulfilled','reconciliation_required')),
    panel_email TEXT,
    subscription_url TEXT,
    created_at INTEGER NOT NULL,
    fulfilled_at INTEGER,
    provider TEXT NOT NULL DEFAULT 'yookassa',
    provider_payment_id TEXT NOT NULL DEFAULT '',
    payment_url TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL DEFAULT 'RUB'
);
CREATE INDEX IF NOT EXISTS idx_whitelist_orders_user
    ON whitelist_package_orders(user_id, created_at);

CREATE TABLE IF NOT EXISTS whitelist_traffic_notifications (
    panel_email TEXT NOT NULL,
    quota_gb INTEGER NOT NULL CHECK(quota_gb > 0),
    threshold INTEGER NOT NULL CHECK(threshold IN (30,15,5,0)),
    status TEXT NOT NULL DEFAULT 'sending'
        CHECK(status IN ('sending','sent','failed','blocked','uncertain')),
    updated_at INTEGER NOT NULL,
    PRIMARY KEY(panel_email, quota_gb, threshold)
);

CREATE TABLE IF NOT EXISTS whitelist_traffic_notification_state (
    panel_email TEXT NOT NULL,
    quota_gb INTEGER NOT NULL CHECK(quota_gb > 0),
    last_notified_threshold INTEGER NOT NULL DEFAULT 101
        CHECK(last_notified_threshold IN (101,30,15,5,0)),
    updated_at INTEGER NOT NULL,
    PRIMARY KEY(panel_email, quota_gb)
);

CREATE TABLE IF NOT EXISTS whitelist_bonus_grants (
    grant_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    bonus_gb INTEGER NOT NULL CHECK(bonus_gb IN (1,3,5,7,10,15,20,25,30,35,40,45,50,55,60,75,80,90,100,120,125,150,160,180,200,240,400)),
    source TEXT NOT NULL CHECK(source IN ('trial','subscription')),
    source_ref TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','processing','fulfilled','reconciliation_required')),
    panel_email TEXT,
    subscription_url TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    fulfilled_at INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    notification_status TEXT NOT NULL DEFAULT 'pending'
        CHECK(notification_status IN ('pending','sending','sent','failed','blocked','uncertain')),
    notification_updated_at INTEGER NOT NULL DEFAULT 0,
    UNIQUE(source, source_ref)
);
CREATE INDEX IF NOT EXISTS idx_whitelist_bonus_user
    ON whitelist_bonus_grants(user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_whitelist_bonus_due
    ON whitelist_bonus_grants(status, next_retry_at);
"""


async def _ensure_schema(db) -> None:
    await db.executescript(_SCHEMA)

    # Expand the durable bonus ledger constraint without losing existing grants.
    # SQLite cannot alter CHECK constraints, so rebuild only the affected table.
    schema_row = await (await db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='whitelist_bonus_grants'"
    )).fetchone()
    schema_sql = str(schema_row[0] or "") if schema_row else ""
    if schema_sql and "400" not in schema_sql:
        await db.execute("ALTER TABLE whitelist_bonus_grants RENAME TO whitelist_bonus_grants_legacy")
        await db.execute("""
            CREATE TABLE whitelist_bonus_grants (
                grant_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                bonus_gb INTEGER NOT NULL CHECK(bonus_gb IN (1,3,5,7,10,15,20,25,30,35,40,45,50,55,60,75,80,90,100,120,125,150,160,180,200,240,400)),
                source TEXT NOT NULL CHECK(source IN ('trial','subscription')),
                source_ref TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending','processing','fulfilled','reconciliation_required')),
                panel_email TEXT,
                subscription_url TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                fulfilled_at INTEGER,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_retry_at INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                notification_status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(notification_status IN ('pending','sending','sent','failed','blocked','uncertain')),
                notification_updated_at INTEGER NOT NULL DEFAULT 0,
                UNIQUE(source, source_ref)
            )
        """)
        await db.execute("""
            INSERT INTO whitelist_bonus_grants (
                grant_id,user_id,bonus_gb,source,source_ref,status,panel_email,
                subscription_url,created_at,updated_at,fulfilled_at,attempts,
                next_retry_at,last_error,notification_status,notification_updated_at
            )
            SELECT grant_id,user_id,bonus_gb,source,source_ref,status,panel_email,
                subscription_url,created_at,updated_at,fulfilled_at,attempts,
                next_retry_at,last_error,notification_status,notification_updated_at
            FROM whitelist_bonus_grants_legacy
        """)
        await db.execute("DROP TABLE whitelist_bonus_grants_legacy")
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_whitelist_bonus_user "
            "ON whitelist_bonus_grants(user_id, created_at)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_whitelist_bonus_due "
            "ON whitelist_bonus_grants(status, next_retry_at)"
        )

    # Backfill progress from legacy sent alerts so the improved scheduler
    # never repeats a threshold that was already delivered before this upgrade.
    await db.execute(
        "INSERT OR IGNORE INTO whitelist_traffic_notification_state "
        "(panel_email,quota_gb,last_notified_threshold,updated_at) "
        "SELECT panel_email,quota_gb,MIN(threshold),MAX(updated_at) "
        "FROM whitelist_traffic_notifications WHERE status='sent' "
        "GROUP BY panel_email,quota_gb"
    )
    cursor = await db.execute("PRAGMA table_info(whitelist_package_orders)")
    columns = {str(row[1]) for row in await cursor.fetchall()}
    migrations = {
        "provider": "TEXT NOT NULL DEFAULT 'yookassa'",
        "provider_payment_id": "TEXT NOT NULL DEFAULT ''",
        "payment_url": "TEXT NOT NULL DEFAULT ''",
        "currency": "TEXT NOT NULL DEFAULT 'RUB'",
    }
    for name, definition in migrations.items():
        if name not in columns:
            await db.execute(
                f"ALTER TABLE whitelist_package_orders ADD COLUMN {name} {definition}"
            )
    await db.execute(
        "UPDATE whitelist_package_orders SET provider_payment_id=payment_id "
        "WHERE provider='yookassa' AND COALESCE(provider_payment_id,'')=''"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_whitelist_orders_provider "
        "ON whitelist_package_orders(provider, provider_payment_id)"
    )
    await db.commit()


def _order_from_row(row) -> dict | None:
    if not row:
        return None
    names = (
        "payment_id", "user_id", "package_gb", "amount_rub", "status",
        "panel_email", "subscription_url", "created_at", "fulfilled_at",
        "provider", "provider_payment_id", "payment_url", "currency",
    )
    result = dict(zip(names, row))
    result["provider"] = result.get("provider") or "yookassa"
    result["provider_payment_id"] = result.get("provider_payment_id") or result["payment_id"]
    result["payment_url"] = result.get("payment_url") or ""
    result["currency"] = result.get("currency") or "RUB"
    return result


async def get_latest_fulfilled_order_for_user(user_id: int) -> dict | None:
    """Return the latest paid or complimentary white-list profile for one account."""
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        row = await (await db.execute(
            "SELECT record_id,user_id,package_gb,amount_rub,status,panel_email,"
            "subscription_url,created_at,fulfilled_at,provider,provider_payment_id,"
            "payment_url,currency,source FROM ("
            "SELECT payment_id AS record_id,user_id,package_gb,amount_rub,status,"
            "panel_email,subscription_url,created_at,fulfilled_at,provider,"
            "provider_payment_id,payment_url,currency,'paid' AS source "
            "FROM whitelist_package_orders WHERE status='fulfilled' "
            "UNION ALL "
            "SELECT grant_id AS record_id,user_id,bonus_gb AS package_gb,0 AS amount_rub,"
            "status,panel_email,subscription_url,created_at,fulfilled_at,"
            "'bonus' AS provider,source_ref AS provider_payment_id,'' AS payment_url,"
            "'RUB' AS currency,'bonus' AS source "
            "FROM whitelist_bonus_grants WHERE status='fulfilled'"
            ") WHERE user_id=? AND COALESCE(panel_email,'')<>'' "
            "ORDER BY fulfilled_at DESC,created_at DESC,record_id DESC LIMIT 1",
            (int(user_id),),
        )).fetchone()
    if not row:
        return None
    item = _order_from_row(row[:13])
    item["source"] = str(row[13] or "paid")
    return item


async def get_latest_paid_package_for_user(user_id: int) -> dict | None:
    """Return the last purchased allowance; free bonuses must not change renewal size."""
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        row = await (await db.execute(
            "SELECT payment_id,user_id,package_gb,amount_rub,status,panel_email,"
            "subscription_url,created_at,fulfilled_at,provider,provider_payment_id,"
            "payment_url,currency FROM whitelist_package_orders "
            "WHERE user_id=? AND status='fulfilled' AND COALESCE(panel_email,'')<>'' "
            "ORDER BY fulfilled_at DESC,created_at DESC,payment_id DESC LIMIT 1",
            (int(user_id),),
        )).fetchone()
    return _order_from_row(row)


async def get_fulfilled_package_quota_for_profile(panel_email: str) -> int:
    """Sum paid and complimentary GB committed to one dedicated panel profile."""
    email = str(panel_email or "").strip()
    if not email or len(email) > 64:
        raise ValueError("Invalid white-list panel email")
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        row = await (await db.execute(
            "SELECT "
            "(SELECT COALESCE(SUM(package_gb),0) FROM whitelist_package_orders "
            " WHERE panel_email=? AND status='fulfilled') + "
            "(SELECT COALESCE(SUM(bonus_gb),0) FROM whitelist_bonus_grants "
            " WHERE panel_email=? AND status='fulfilled')",
            (email, email),
        )).fetchone()
    return max(0, int((row or [0])[0] or 0))


async def get_fulfilled_orders_for_monitor(limit: int = 100) -> list[dict]:
    """Return the latest active quota profile per user, including free-only profiles."""
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        cursor = await db.execute(
            "WITH records AS ("
            " SELECT payment_id AS record_id,user_id,package_gb,amount_rub,status,"
            " panel_email,subscription_url,created_at,fulfilled_at,provider,"
            " provider_payment_id,payment_url,currency,'paid' AS source "
            " FROM whitelist_package_orders WHERE status='fulfilled' "
            " AND COALESCE(panel_email,'')<>''"
            " UNION ALL "
            " SELECT grant_id AS record_id,user_id,bonus_gb AS package_gb,0 AS amount_rub,"
            " status,panel_email,subscription_url,created_at,fulfilled_at,"
            " 'bonus' AS provider,source_ref AS provider_payment_id,'' AS payment_url,"
            " 'RUB' AS currency,'bonus' AS source "
            " FROM whitelist_bonus_grants WHERE status='fulfilled' "
            " AND COALESCE(panel_email,'')<>''"
            "), ranked AS ("
            " SELECT records.*,ROW_NUMBER() OVER (PARTITION BY user_id "
            " ORDER BY fulfilled_at DESC,created_at DESC,record_id DESC) AS profile_rank "
            " FROM records"
            ") "
            "SELECT ranked.record_id,ranked.user_id,ranked.package_gb,ranked.amount_rub,"
            "ranked.status,ranked.panel_email,ranked.subscription_url,ranked.created_at,"
            "ranked.fulfilled_at,ranked.provider,ranked.provider_payment_id,"
            "ranked.payment_url,ranked.currency,ranked.source,"
            "COALESCE((SELECT package_gb FROM whitelist_package_orders paid "
            " WHERE paid.user_id=ranked.user_id AND paid.status='fulfilled' "
            " ORDER BY paid.fulfilled_at DESC,paid.created_at DESC,paid.payment_id DESC LIMIT 1),0) "
            "AS renewal_gb "
            "FROM ranked WHERE profile_rank=1 ORDER BY fulfilled_at DESC LIMIT ?",
            (max(1, min(int(limit), 500)),),
        )
        rows = await cursor.fetchall()
    output = []
    for row in rows:
        item = _order_from_row(row[:13])
        item["source"] = str(row[13] or "paid")
        item["renewal_gb"] = max(0, int(row[14] or 0))
        output.append(item)
    return output


async def create_free_bonus_grant(
    grant_id: str, user_id: int, bonus_gb: int, source: str, source_ref: str,
) -> bool:
    """Persist one complimentary allowance; (source, source_ref) is idempotent."""
    grant_id = str(grant_id or "").strip()
    source = str(source or "").strip().lower()
    source_ref = str(source_ref or "").strip()
    try:
        user_id, bonus_gb = int(user_id), int(bonus_gb)
    except (TypeError, ValueError):
        return False
    from constants import WHITELIST_ALLOWED_PACKAGE_GB
    if (
        not grant_id or len(grant_id) > 128 or user_id <= 0
        or bonus_gb not in WHITELIST_ALLOWED_PACKAGE_GB
        or source not in {"trial", "subscription"}
        or not source_ref or len(source_ref) > 128
    ):
        return False

    clock = int(time.time())
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        await db.execute("BEGIN IMMEDIATE")
        row = await (await db.execute(
            "SELECT grant_id,user_id,bonus_gb,source,source_ref "
            "FROM whitelist_bonus_grants WHERE grant_id=? OR (source=? AND source_ref=?) LIMIT 1",
            (grant_id, source, source_ref),
        )).fetchone()
        if row:
            await db.commit()
            # The first persisted amount is authoritative for this payment.
            # A policy change must not strand an older pending grant on retry.
            return (
                str(row[0]) == grant_id and int(row[1]) == user_id
                and str(row[3]) == source and str(row[4]) == source_ref
            )
        await db.execute(
            "INSERT INTO whitelist_bonus_grants "
            "(grant_id,user_id,bonus_gb,source,source_ref,created_at,updated_at,next_retry_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (grant_id, user_id, bonus_gb, source, source_ref, clock, clock, clock),
        )
        await db.commit()
    return True


async def get_bonus_grant(grant_id: str) -> dict | None:
    identity = str(grant_id or "").strip()
    if not identity or len(identity) > 128:
        return None
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        row = await (await db.execute(
            "SELECT grant_id,user_id,bonus_gb,source,source_ref,status,panel_email,"
            "subscription_url,created_at,updated_at,fulfilled_at,attempts,next_retry_at,"
            "last_error,notification_status,notification_updated_at "
            "FROM whitelist_bonus_grants WHERE grant_id=?",
            (identity,),
        )).fetchone()
    if not row:
        return None
    names = (
        "grant_id", "user_id", "bonus_gb", "source", "source_ref", "status",
        "panel_email", "subscription_url", "created_at", "updated_at",
        "fulfilled_at", "attempts", "next_retry_at", "last_error",
        "notification_status", "notification_updated_at",
    )
    return dict(zip(names, row))


async def claim_bonus_grant(grant_id: str, *, now: int | None = None) -> bool:
    """Claim provisioning safely, reclaiming only stale in-progress attempts."""
    identity = str(grant_id or "").strip()
    clock = int(time.time() if now is None else now)
    if not identity or len(identity) > 128:
        return False
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            "UPDATE whitelist_bonus_grants SET status='processing',attempts=attempts+1,"
            "updated_at=? WHERE grant_id=? AND "
            "((status='pending' AND next_retry_at<=?) OR "
            "(status='processing' AND updated_at<?))",
            (clock, identity, clock, clock - 900),
        )
        await db.commit()
    return cursor.rowcount == 1


async def finish_bonus_grant(
    grant_id: str, *, status: str, panel_email: str = "",
    subscription_url: str = "", error: str = "", now: int | None = None,
) -> None:
    """Commit a verified profile or schedule a transient provisioning retry."""
    identity = str(grant_id or "").strip()
    state = str(status or "").strip().lower()
    if state not in {"fulfilled", "pending", "reconciliation_required"}:
        raise ValueError("Invalid white-list bonus grant state")
    clock = int(time.time() if now is None else now)
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        if state == "fulfilled":
            if (
                not str(panel_email or "").startswith("wl_")
                or not str(subscription_url or "").startswith("https://")
            ):
                raise ValueError("Invalid white-list bonus profile")
            await db.execute(
                "UPDATE whitelist_bonus_grants SET status='fulfilled',panel_email=?,"
                "subscription_url=?,fulfilled_at=COALESCE(fulfilled_at,?),updated_at=?,"
                "next_retry_at=0,last_error='' WHERE grant_id=? "
                "AND status IN ('processing','fulfilled')",
                (str(panel_email), str(subscription_url), clock, clock, identity),
            )
        else:
            await db.execute(
                "UPDATE whitelist_bonus_grants SET status=?,updated_at=?,"
                "next_retry_at=?,last_error=? WHERE grant_id=? AND status='processing'",
                (state, clock, clock + 300, str(error or "")[:160], identity),
            )
        await db.commit()


async def get_due_bonus_grants(*, now: int | None = None, limit: int = 50) -> list[dict]:
    clock = int(time.time() if now is None else now)
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        cursor = await db.execute(
            "SELECT grant_id FROM whitelist_bonus_grants WHERE "
            "(status='pending' AND next_retry_at<=?) OR "
            "(status='processing' AND updated_at<?) OR "
            "(status='fulfilled' AND (notification_status='pending' OR "
            "(notification_status='failed' AND notification_updated_at<?) OR "
            "(notification_status='sending' AND notification_updated_at<?))) "
            "ORDER BY next_retry_at,created_at LIMIT ?",
            (clock, clock - 900, clock - 900, clock - 900, max(1, min(int(limit), 200))),
        )
        rows = await cursor.fetchall()
    output = []
    for row in rows:
        item = await get_bonus_grant(str(row[0]))
        if item:
            output.append(item)
    return output


async def claim_bonus_notification(grant_id: str, *, now: int | None = None) -> bool:
    """Claim the one-time bonus-ready customer message after profile verification."""
    identity = str(grant_id or "").strip()
    clock = int(time.time() if now is None else now)
    if not identity or len(identity) > 128:
        return False
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        # A worker may have died after claiming but before it could record the
        # Telegram result. Do not retry an ambiguous send and risk duplicates.
        await db.execute(
            "UPDATE whitelist_bonus_grants SET notification_status='uncertain',"
            "notification_updated_at=?,updated_at=? WHERE grant_id=? "
            "AND status='fulfilled' AND notification_status='sending' "
            "AND notification_updated_at<?",
            (clock, clock, identity, clock - 900),
        )
        cursor = await db.execute(
            "UPDATE whitelist_bonus_grants SET notification_status='sending',"
            "notification_updated_at=?,updated_at=? WHERE grant_id=? "
            "AND status='fulfilled' AND (notification_status='pending' OR "
            "(notification_status='failed' AND notification_updated_at<?))",
            (clock, clock, identity, clock - 900),
        )
        await db.commit()
    return cursor.rowcount == 1


async def finish_bonus_notification(grant_id: str, status: str, *, now: int | None = None) -> None:
    state = str(status or "").strip().lower()
    if state not in {"sent", "failed", "blocked", "uncertain"}:
        raise ValueError("Invalid white-list bonus notification status")
    clock = int(time.time() if now is None else now)
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        await db.execute(
            "UPDATE whitelist_bonus_grants SET notification_status=?,"
            "notification_updated_at=?,updated_at=? WHERE grant_id=? "
            "AND notification_status='sending'",
            (state, clock, clock, str(grant_id)),
        )
        await db.commit()


async def _notify_bonus_grant(bot, grant: dict) -> bool:
    """Tell the customer the free traffic is active, once per durable grant."""
    from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
    from aiogram.types import InlineKeyboardMarkup
    from bot_style import themed_button as InlineKeyboardButton

    grant_id = str(grant.get("grant_id") or "")
    if not await claim_bonus_notification(grant_id):
        return False
    try:
        bonus_gb = int(grant.get("bonus_gb") or 0)
        user_id = int(grant["user_id"])
        url = str(grant.get("subscription_url") or "")
        if bonus_gb <= 0 or not url.startswith("https://"):
            raise ValueError("Invalid fulfilled white-list bonus")
        # Importing the separate white-list link shows only the БС profile.
        # Send customers to their main subscription, where all regular
        # profiles and the white-list profile are now shown together.
        target_url = url
        try:
            from database import get_user_keys
            keys = await get_user_keys(user_id)
            now = int(time.time())
            usable = [
                item for item in keys
                if str(item.get("key") or "").startswith("https://")
            ]
            active = [
                item for item in usable
                if int(item.get("expiry") or 0) > now
            ]
            chosen = max(
                active or usable,
                key=lambda item: int(item.get("expiry") or 0),
                default=None,
            )
            if chosen:
                target_url = str(chosen.get("key") or url)
        except Exception:
            logger.warning("Could not resolve main subscription link for user %s", user_id)
        await bot.send_message(
            user_id,
            f"<b>Белые списки · +{bonus_gb} ГБ в подарок</b>\n"
            "Трафик добавлен в профиль «Белые списки» вашей подписки. "
            "Основной VPN остаётся безлимитным.\n"
            "Обновите список профилей в VPN-клиенте.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Открыть подписку", url=target_url, style="primary")],
                [InlineKeyboardButton(text="Моя подписка", callback_data="my_keys")],
            ]),
        )
    except TelegramForbiddenError:
        await finish_bonus_notification(grant_id, "blocked")
        return False
    except TelegramRetryAfter:
        await finish_bonus_notification(grant_id, "failed")
        return False
    except Exception:
        # A timeout can follow Telegram accepting the message; do not duplicate it.
        await finish_bonus_notification(grant_id, "uncertain")
        logger.warning(
            "White-list bonus notification uncertain for user %s",
            grant.get("user_id"), exc_info=True,
        )
        return False
    await finish_bonus_notification(grant_id, "sent")
    return True


async def _fulfill_bonus_grant(
    bot, grant: dict, *, delivery_lease_owned: bool = False,
) -> bool:
    """Provision one grant under the same per-account lease as VPN and paid top-ups."""
    from xui_client import create_xui_data_package

    grant_id = str(grant.get("grant_id") or "")
    if not await claim_bonus_grant(grant_id):
        current = await get_bonus_grant(grant_id)
        if current and current.get("status") == "fulfilled":
            await _notify_bonus_grant(bot, current)
            return True
        return False

    user_id = int(grant.get("user_id") or 0)
    lease_token = ""
    if not delivery_lease_owned:
        import secrets
        from database import try_acquire_delivery_lease
        lease_token = secrets.token_urlsafe(24)
        try:
            acquired = await try_acquire_delivery_lease(user_id, lease_token, ttl_seconds=300)
        except Exception as exc:
            logger.warning(
                "Could not acquire white-list bonus account lease for user %s (%s)",
                user_id, type(exc).__name__, exc_info=True,
            )
            acquired = False
        if not acquired:
            try:
                await finish_bonus_grant(
                    grant_id, status="pending", error="account_delivery_busy",
                )
            except Exception:
                logger.exception("Could not reschedule white-list bonus grant %s", grant_id)
            return False

    try:
        user_id = int(grant["user_id"])
        bonus_gb = int(grant["bonus_gb"])
        previous = await get_latest_fulfilled_order_for_user(user_id)
        previous_email = str((previous or {}).get("panel_email") or "")
        previous_quota = (
            await get_fulfilled_package_quota_for_profile(previous_email)
            if previous_email else 0
        )
        package = await create_xui_data_package(user_id, grant_id, bonus_gb)
        if not isinstance(package, dict):
            raise RuntimeError("3x-ui did not confirm the complimentary white-list allowance")
        email = str(package.get("email") or "")
        subscription_url = str(package.get("subscription_url") or "")
        expected_total = previous_quota + bonus_gb
        if (
            not email.startswith(f"wl_{user_id}_")
            or not subscription_url.startswith("https://")
            or int(package.get("inbound_id") or 0) != WHITELIST_INBOUND_ID
            or int(package.get("data_limit_gb") or 0) != expected_total
        ):
            raise RuntimeError("Complimentary white-list profile readback mismatch")
        await finish_bonus_grant(
            grant_id, status="fulfilled",
            panel_email=email, subscription_url=subscription_url,
        )
        current = await get_bonus_grant(grant_id)
        if current:
            await _notify_bonus_grant(bot, current)
        return True
    except Exception as exc:
        try:
            await finish_bonus_grant(
                grant_id, status="pending", error=type(exc).__name__,
            )
        except Exception:
            logger.exception("Could not persist white-list bonus retry for %s", grant_id)
        logger.warning(
            "White-list bonus provisioning deferred for user %s (%s)",
            grant.get("user_id"), type(exc).__name__, exc_info=True,
        )
        return False
    finally:
        if lease_token:
            try:
                from database import release_delivery_lease
                await release_delivery_lease(user_id, lease_token)
            except Exception:
                logger.exception("Could not release white-list bonus lease for user %s", user_id)


async def grant_subscription_whitelist_bonus(
    bot, user_id: int, *, days: int, method: str, amount: int,
    is_paid: bool, source_ref: str, devices: int = 2,
    delivery_lease_owned: bool = False,
) -> bool:
    """Grant complimentary white-list GB for paid access or a 7-day admin trial."""
    import hashlib
    from constants import (
        WHITELIST_BONUS_GB_BY_DAYS,
        WHITELIST_BONUS_GB_BY_DAYS_AND_DEVICES,
        validate_device_limit,
    )

    payment_method = str(method or "").strip().lower()
    allowed_methods = {"yookassa", "cryptobot", "stars", "card", "autorenew"}
    try:
        period_days = int(days)
        device_limit = validate_device_limit(devices)
        bonus_gb = int(
            WHITELIST_BONUS_GB_BY_DAYS_AND_DEVICES.get(period_days, {}).get(
                device_limit,
                WHITELIST_BONUS_GB_BY_DAYS.get(period_days, 0),
            )
        )
        paid_amount = int(amount)
        owner_id = int(user_id)
    except (TypeError, ValueError):
        return False
    # The paid-subscription rule stays strict. An admin-issued 7-day trial is
    # the one explicit free exception: it mirrors the 7-day/2-device paid trial
    # allowance (3 GB) instead of leaving the account without its БС profile.
    paid_access = (
        bool(is_paid)
        and paid_amount > 0
        and payment_method in allowed_methods
    )
    admin_trial = (
        payment_method == "admin_trial"
        and period_days == 7
        and not is_paid
        and paid_amount == 0
    )
    if owner_id <= 0 or not bonus_gb or not (paid_access or admin_trial):
        return False
    source = "trial" if int(days) == 7 else "subscription"
    raw_source_ref = str(source_ref or "").strip()
    source_ref = f"{payment_method}:{raw_source_ref}" if raw_source_ref else ""
    if not raw_source_ref or len(source_ref) > 128:
        logger.warning(
            "Skipping complimentary white-list grant without stable payment identity for user %s",
            user_id,
        )
        return False
    digest = hashlib.sha256(
        f"bymevpn-whitelist-bonus:{owner_id}:{source}:{source_ref}".encode("utf-8")
    ).hexdigest()[:32]
    grant_id = f"wlbonus_{digest}"
    if not await create_free_bonus_grant(grant_id, owner_id, bonus_gb, source, source_ref):
        logger.error("Could not persist complimentary white-list grant for user %s", owner_id)
        return False
    grant = await get_bonus_grant(grant_id)
    if not grant:
        return False
    if grant.get("status") == "fulfilled":
        await _notify_bonus_grant(bot, grant)
        return True
    return await _fulfill_bonus_grant(
        bot, grant, delivery_lease_owned=delivery_lease_owned,
    )


async def retry_pending_bonus_grants(bot, *, limit: int = 50) -> int:
    """Retry pending free grants after 3x-ui outages or interrupted workers."""
    processed = 0
    for grant in await get_due_bonus_grants(limit=limit):
        if await _fulfill_bonus_grant(bot, grant):
            processed += 1
    return processed


async def claim_traffic_notification(
    panel_email: str, quota_gb: int, threshold: int, *, now: int | None = None,
) -> bool:
    """Persist an at-most-once alert claim for one profile/quota/threshold."""
    email = str(panel_email or "").strip()
    quota, mark = int(quota_gb), int(threshold)
    if not email or len(email) > 64 or quota <= 0 or mark not in {30, 15, 5, 0}:
        raise ValueError("Invalid white-list notification identity")
    clock = int(time.time() if now is None else now)
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            "INSERT OR IGNORE INTO whitelist_traffic_notifications "
            "(panel_email,quota_gb,threshold,status,updated_at) "
            "VALUES(?,?,?,'sending',?)",
            (email, quota, mark, clock),
        )
        claimed = cursor.rowcount == 1
        if not claimed:
            cursor = await db.execute(
                "UPDATE whitelist_traffic_notifications "
                "SET status='sending',updated_at=? "
                "WHERE panel_email=? AND quota_gb=? AND threshold=? "
                "AND status='failed' AND updated_at<?",
                (clock, email, quota, mark, clock - 900),
            )
            claimed = cursor.rowcount == 1
        await db.commit()
    return claimed


async def claim_next_traffic_notification(
    panel_email: str, quota_gb: int, remaining_percent: float, *,
    now: int | None = None,
) -> int | None:
    """Claim only the next relevant warning, avoiding batches of stale alerts."""
    email = str(panel_email or "").strip()
    quota = int(quota_gb)
    remaining = max(0.0, min(100.0, float(remaining_percent)))
    clock = int(time.time() if now is None else now)
    if not email or len(email) > 64 or quota <= 0:
        raise ValueError("Invalid white-list notification identity")

    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        await db.execute("BEGIN IMMEDIATE")
        await db.execute(
            "INSERT OR IGNORE INTO whitelist_traffic_notification_state "
            "(panel_email,quota_gb,last_notified_threshold,updated_at) VALUES(?,?,101,?)",
            (email, quota, clock),
        )
        row = await (await db.execute(
            "SELECT last_notified_threshold FROM whitelist_traffic_notification_state "
            "WHERE panel_email=? AND quota_gb=?",
            (email, quota),
        )).fetchone()
        last = int(row[0]) if row and row[0] is not None else 101

        if remaining <= 0:
            threshold = 0 if last > 0 else None
        else:
            due = [mark for mark in (30, 15, 5) if remaining <= mark and mark < last]
            threshold = min(due) if due else None

        if threshold is None:
            await db.commit()
            return None

        # Expired "sending" leases are ambiguous: the message may have
        # reached Telegram before the worker died. Mark them uncertain,
        # never blindly replay them.
        stale_row = await (await db.execute(
            "SELECT MIN(threshold) FROM whitelist_traffic_notifications "
            "WHERE panel_email=? AND quota_gb=? AND status='sending' AND updated_at<?",
            (email, quota, clock - 900),
        )).fetchone()
        stale_threshold = (
            int(stale_row[0])
            if stale_row and stale_row[0] is not None else None
        )
        if stale_threshold is not None:
            await db.execute(
                "UPDATE whitelist_traffic_notifications SET status='uncertain',updated_at=? "
                "WHERE panel_email=? AND quota_gb=? AND status='sending' AND updated_at<?",
                (clock, email, quota, clock - 900),
            )
            # A worker may have died after Telegram accepted one of several
            # threshold alerts. Mark every stale claim uncertain and advance
            # through the most urgent attempted threshold without replaying it.
            await db.execute(
                "UPDATE whitelist_traffic_notification_state "
                "SET last_notified_threshold=MIN(last_notified_threshold,?),updated_at=? "
                "WHERE panel_email=? AND quota_gb=?",
                (stale_threshold, clock, email, quota),
            )
            last = min(last, stale_threshold)
            if remaining <= 0:
                threshold = 0 if last > 0 else None
            else:
                due = [mark for mark in (30, 15, 5) if remaining <= mark and mark < last]
                threshold = min(due) if due else None
            if threshold is None:
                await db.commit()
                return None
        cursor = await db.execute(
            "INSERT OR IGNORE INTO whitelist_traffic_notifications "
            "(panel_email,quota_gb,threshold,status,updated_at) "
            "VALUES(?,?,?,'sending',?)",
            (email, quota, threshold, clock),
        )
        claimed = cursor.rowcount == 1
        if not claimed:
            cursor = await db.execute(
                "UPDATE whitelist_traffic_notifications SET status='sending',updated_at=? "
                "WHERE panel_email=? AND quota_gb=? AND threshold=? "
                "AND status='failed' AND updated_at<?",
                (clock, email, quota, threshold, clock - 900),
            )
            claimed = cursor.rowcount == 1
        await db.commit()
    return threshold if claimed else None


async def finish_traffic_notification(
    panel_email: str, quota_gb: int, threshold: int, status: str,
) -> None:
    """Finish an alert claim without making a completed notification repeatable."""
    state = str(status or "").strip().lower()
    if state not in {"sent", "failed", "blocked", "uncertain"}:
        raise ValueError("Invalid white-list notification status")
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        clock = int(time.time())
        await db.execute(
            "UPDATE whitelist_traffic_notifications SET status=?,updated_at=? "
            "WHERE panel_email=? AND quota_gb=? AND threshold=? AND status='sending'",
            (state, clock, str(panel_email).strip(), int(quota_gb), int(threshold)),
        )
        if state in {"sent", "blocked", "uncertain"}:
            # Remember the smallest threshold attempted. A blocked or ambiguous
            # Telegram delivery must not stall later, more urgent warnings.
            await db.execute(
                "INSERT INTO whitelist_traffic_notification_state "
                "(panel_email,quota_gb,last_notified_threshold,updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(panel_email,quota_gb) DO UPDATE SET "
                "last_notified_threshold=MIN(last_notified_threshold,excluded.last_notified_threshold),"
                "updated_at=excluded.updated_at",
                (str(panel_email).strip(), int(quota_gb), int(threshold), clock),
            )
        await db.commit()


async def create_order(
    payment_id: str,
    user_id: int,
    package_gb: int,
    amount_rub: int,
    *,
    provider: str = "yookassa",
    provider_payment_id: str = "",
    payment_url: str = "",
    currency: str = "RUB",
) -> bool:
    """Persist the product terms before a provider invoice link is shown."""
    payment_id = str(payment_id or "").strip()
    provider = str(provider or "").strip().lower()
    currency = str(currency or "").strip().upper()
    user_id, package_gb, amount_rub = int(user_id), int(package_gb), int(amount_rub)
    provider_payment_id = str(provider_payment_id or "").strip()
    payment_url = str(payment_url or "").strip()
    if (
        not payment_id or len(payment_id) > 128 or user_id <= 0
        or provider not in _VALID_PROVIDERS
        or package_gb not in PACKAGE_PRICES_RUB
        or PACKAGE_PRICES_RUB[package_gb] != amount_rub
        or currency != ("XTR" if provider == "stars" else "RUB")
        or len(provider_payment_id) > 128
        or (payment_url and not payment_url.startswith("https://"))
    ):
        return False
    if provider == "yookassa" and not provider_payment_id:
        provider_payment_id = payment_id

    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        await db.execute("BEGIN IMMEDIATE")
        row = await (await db.execute(
            "SELECT user_id,package_gb,amount_rub,status,provider,provider_payment_id "
            "FROM whitelist_package_orders WHERE payment_id=?",
            (payment_id,),
        )).fetchone()
        if row:
            await db.commit()
            return (
                int(row[0]) == user_id
                and int(row[1]) == package_gb
                and int(row[2]) == amount_rub
                and str(row[4] or "yookassa") == provider
                and (not provider_payment_id or str(row[5] or "") == provider_payment_id)
            )
        await db.execute(
            "INSERT INTO whitelist_package_orders "
            "(payment_id,user_id,package_gb,amount_rub,created_at,provider,"
            "provider_payment_id,payment_url,currency) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                payment_id, user_id, package_gb, amount_rub, int(time.time()),
                provider, provider_payment_id, payment_url, currency,
            ),
        )
        await db.commit()
        return True


async def bind_provider_invoice(
    payment_id: str,
    provider_payment_id: str,
    payment_url: str,
    *,
    currency: str,
) -> bool:
    """Bind the externally created invoice before exposing its checkout URL."""
    payment_id = str(payment_id or "").strip()
    provider_payment_id = str(provider_payment_id or "").strip()
    payment_url = str(payment_url or "").strip()
    currency = str(currency or "").strip().upper()
    if (
        not payment_id or not provider_payment_id or len(provider_payment_id) > 128
        or not payment_url.startswith("https://") or len(payment_url) > 2048
        or currency not in {"RUB", "XTR"}
    ):
        return False
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        cursor = await db.execute(
            "UPDATE whitelist_package_orders SET provider_payment_id=?,payment_url=?,currency=? "
            "WHERE payment_id=? AND status='pending' AND "
            "(provider_payment_id='' OR provider_payment_id=?)",
            (provider_payment_id, payment_url, currency, payment_id, provider_payment_id),
        )
        await db.commit()
        return cursor.rowcount == 1


async def delete_unissued_order(payment_id: str) -> bool:
    """Delete an order only when the provider has definitely not issued an invoice."""
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        cursor = await db.execute(
            "DELETE FROM whitelist_package_orders WHERE payment_id=? "
            "AND status='pending' AND COALESCE(provider_payment_id,'')=''",
            (str(payment_id),),
        )
        await db.commit()
        return cursor.rowcount == 1


async def get_order(payment_id: str) -> dict | None:
    payment_id = str(payment_id or "").strip()
    if not payment_id or len(payment_id) > 128:
        return None
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        row = await (await db.execute(
            "SELECT payment_id,user_id,package_gb,amount_rub,status,panel_email,"
            "subscription_url,created_at,fulfilled_at,provider,provider_payment_id,"
            "payment_url,currency FROM whitelist_package_orders WHERE payment_id=?",
            (payment_id,),
        )).fetchone()
    return _order_from_row(row)


async def get_order_by_provider_payment_id(provider: str, provider_payment_id: str) -> dict | None:
    """Resolve a durable package order from its provider-side invoice ID."""
    provider = str(provider or "").strip().lower()
    provider_payment_id = str(provider_payment_id or "").strip()
    if provider not in _VALID_PROVIDERS or not provider_payment_id or len(provider_payment_id) > 128:
        return None
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        row = await (await db.execute(
            "SELECT payment_id,user_id,package_gb,amount_rub,status,panel_email,"
            "subscription_url,created_at,fulfilled_at,provider,provider_payment_id,"
            "payment_url,currency FROM whitelist_package_orders "
            "WHERE provider=? AND provider_payment_id=? ORDER BY created_at DESC LIMIT 1",
            (provider, provider_payment_id),
        )).fetchone()
    return _order_from_row(row)


async def create_checkout_invoice(
    bot,
    user_id: int,
    package_gb: int,
    provider: str,
    order_ref: str,
    *,
    return_url: str = "",
) -> dict:
    """Create or recover one owner-bound payment invoice for a website checkout ticket.

    A signed order reference is stable across browser retries. Provider-specific
    idempotency/reconciliation plus the shared checkout lease prevents duplicate
    provider invoices without inserting an intermediate Telegram message.
    """
    import hashlib

    from database import (
        add_crypto_pending,
        claim_yookassa_checkout_attempt,
        release_yookassa_checkout_attempt,
    )

    user_id = int(user_id)
    package_gb = int(package_gb)
    provider = str(provider or "").strip().lower()
    order_ref = str(order_ref or "").strip()
    amount_rub = PACKAGE_PRICES_RUB.get(package_gb)
    if (
        user_id <= 0 or not amount_rub or provider not in _VALID_PROVIDERS
        or not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", order_ref)
    ):
        raise ValueError("invalid white-list checkout terms")

    async def current_order() -> dict | None:
        item = await get_order(order_ref)
        if item and (
            int(item["user_id"]) != user_id
            or int(item["package_gb"]) != package_gb
            or item["provider"] != provider
            or int(item["amount_rub"]) != amount_rub
        ):
            raise ValueError("white-list order terms do not match")
        return item

    existing = await current_order()
    if existing:
        if existing["status"] == "fulfilled":
            raise ValueError("white-list package is already fulfilled")
        if existing["status"] == "pending" and str(existing.get("payment_url") or "").startswith("https://"):
            return existing
        if existing["status"] == "reconciliation_required":
            raise RuntimeError("white-list order requires provider reconciliation")

    fingerprint = hashlib.sha256(
        f"bymevpn-white-list-checkout:{user_id}:{package_gb}:{provider}:{order_ref}".encode()
    ).hexdigest()
    lease = await claim_yookassa_checkout_attempt(user_id, fingerprint)
    if not lease:
        # A concurrent click is already creating this exact invoice. Return the
        # persisted URL as soon as it appears; never create a second invoice.
        for _ in range(20):
            await __import__("asyncio").sleep(0.15)
            existing = await current_order()
            if existing and existing["status"] == "pending" and str(existing.get("payment_url") or "").startswith("https://"):
                return existing
            if existing and existing["status"] == "fulfilled":
                raise ValueError("white-list package is already fulfilled")
        raise RuntimeError("white-list invoice is currently being prepared")

    try:
        existing = await current_order()
        if existing:
            if existing["status"] == "fulfilled":
                raise ValueError("white-list package is already fulfilled")
            if existing["status"] == "pending" and str(existing.get("payment_url") or "").startswith("https://"):
                return existing
            if existing["status"] == "reconciliation_required":
                raise RuntimeError("white-list order requires provider reconciliation")

        if provider == "yookassa":
            from payments import create_yookassa_payment

            stable_key = hashlib.sha256(
                f"bymevpn-white-list-yookassa:{order_ref}".encode()
            ).hexdigest()
            created = await create_yookassa_payment(
                amount_rub,
                f"ByMeVPN · Белые списки, {package_gb} ГБ",
                user_id,
                days=0,
                devices=2,
                months=1,
                extra_metadata={
                    "purpose": "whitelist_package",
                    "package_gb": str(package_gb),
                },
                idempotency_key=stable_key,
                return_payment_details=True,
                save_payment_method=False,
                return_url=return_url or None,
            )
            if not isinstance(created, dict):
                raise RuntimeError("YooKassa invoice was not returned")
            invoice_id = str(created.get("payment_id") or "")
            payment_url = str(created.get("payment_url") or "")
            if not invoice_id or not payment_url.startswith("https://"):
                raise RuntimeError("YooKassa returned an incomplete invoice")
            saved = await create_order(
                order_ref, user_id, package_gb, amount_rub,
                provider="yookassa",
                provider_payment_id=invoice_id,
                payment_url=payment_url,
                currency="RUB",
            )
            if not saved:
                raise RuntimeError("YooKassa invoice could not be linked to its package order")
            return await get_order(order_ref)

        if provider == "cryptobot":
            from payments import (
                create_crypto_payment, CryptoPayCreateError,
                find_crypto_invoice_by_payload,
            )
            payload = f"wl1:{order_ref}"
            if not existing:
                if not await create_order(
                    order_ref, user_id, package_gb, amount_rub,
                    provider="cryptobot", currency="RUB",
                ):
                    raise RuntimeError("CryptoBot package order could not be persisted")

            # A previous network timeout may have happened after Crypto Pay
            # created the invoice. Recover it by the immutable payload first.
            found = None
            if existing:
                complete_scan, found = await find_crypto_invoice_by_payload(payload, max_pages=5)
                if not found and not complete_scan:
                    await mark_reconciliation_required(order_ref)
                    raise RuntimeError("CryptoBot invoice creation outcome is still unknown")
            else:
                complete_scan = True
            if not found:
                try:
                    result = await create_crypto_payment(
                        amount_rub,
                        f"ByMeVPN — Белые списки, {package_gb} ГБ",
                        user_id,
                        days=0,
                        devices=2,
                        external_payload=payload,
                        raise_errors=True,
                    )
                except CryptoPayCreateError as exc:
                    if not exc.outcome_unknown:
                        await delete_unissued_order(order_ref)
                        raise
                    complete_scan, found = await find_crypto_invoice_by_payload(payload, max_pages=5)
                    if found:
                        result = (
                            str(found.get("bot_invoice_url") or found.get("pay_url") or ""),
                            str(found.get("invoice_id") or ""),
                        )
                    elif complete_scan:
                        await delete_unissued_order(order_ref)
                        raise RuntimeError("CryptoBot did not create an invoice after reconciliation")
                    else:
                        await mark_reconciliation_required(order_ref)
                        raise RuntimeError("CryptoBot invoice creation outcome is still unknown")
                if not result:
                    await delete_unissued_order(order_ref)
                    raise RuntimeError("CryptoBot did not return an invoice")
                payment_url, invoice_id = map(str, result)
            else:
                payment_url = str(found.get("bot_invoice_url") or found.get("pay_url") or "")
                invoice_id = str(found.get("invoice_id") or "")
            if not payment_url.startswith("https://") or not invoice_id:
                await mark_reconciliation_required(order_ref)
                raise RuntimeError("CryptoBot returned an incomplete invoice")
            await add_crypto_pending(
                invoice_id, user_id, 0, 2, amount_rub, payload=payload,
            )
            if not await bind_provider_invoice(
                order_ref, invoice_id, payment_url, currency="RUB",
            ):
                await mark_reconciliation_required(order_ref)
                raise RuntimeError("CryptoBot invoice could not be bound to the order")
            return await get_order(order_ref)

        # Telegram Stars: 1 XTR per RUB is the existing ByMeVPN pricing
        # contract; validation is repeated in pre-checkout and successful-payment.
        if not existing:
            if not await create_order(
                order_ref, user_id, package_gb, amount_rub,
                provider="stars", currency="XTR",
            ):
                raise RuntimeError("Telegram Stars package order could not be persisted")
        payload = f"wlstars:{order_ref}"
        payment_url = ""
        if existing and str(existing.get("payment_url") or "").startswith("https://"):
            payment_url = str(existing["payment_url"])
        else:
            payment_url = str(await bot.create_invoice_link(
                title="ByMeVPN — Белые списки",
                description=f"Пакет трафика · {package_gb} ГБ",
                payload=payload,
                provider_token="",
                currency="XTR",
                prices=[__import__("aiogram.types", fromlist=["LabeledPrice"]).LabeledPrice(
                    label=f"Белые списки · {package_gb} ГБ",
                    amount=amount_rub,
                )],
            ) or "")
        if not payment_url.startswith("https://"):
            raise RuntimeError("Telegram Stars did not return a payment link")
        if not await bind_provider_invoice(
            order_ref, payload, payment_url, currency="XTR",
        ):
            raise RuntimeError("Telegram Stars invoice could not be bound to the order")
        return await get_order(order_ref)
    finally:
        try:
            await release_yookassa_checkout_attempt(user_id, lease["token"])
        except Exception:
            logger.debug("Could not release white-list checkout lease", exc_info=True)


async def get_latest_order_for_user(user_id: int) -> dict | None:
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        row = await (await db.execute(
            "SELECT payment_id,user_id,package_gb,amount_rub,status,panel_email,"
            "subscription_url,created_at,fulfilled_at,provider,provider_payment_id,"
            "payment_url,currency FROM whitelist_package_orders WHERE user_id=? "
            "ORDER BY created_at DESC,payment_id DESC LIMIT 1",
            (int(user_id),),
        )).fetchone()
    return _order_from_row(row)


async def get_latest_pending_order_for_user(user_id: int) -> dict | None:
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        row = await (await db.execute(
            "SELECT payment_id,user_id,package_gb,amount_rub,status,panel_email,"
            "subscription_url,created_at,fulfilled_at,provider,provider_payment_id,"
            "payment_url,currency FROM whitelist_package_orders "
            "WHERE user_id=? AND status IN ('pending','reconciliation_required') "
            "ORDER BY created_at DESC,payment_id DESC LIMIT 1",
            (int(user_id),),
        )).fetchone()
    return _order_from_row(row)


async def mark_fulfilled(payment_id: str, panel_email: str, subscription_url: str) -> bool:
    """Persist the deterministic panel identity after authoritative readback."""
    if not payment_id or not panel_email or not subscription_url.startswith("https://"):
        return False
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        await db.execute("BEGIN IMMEDIATE")
        current = await (await db.execute(
            "SELECT status,panel_email,subscription_url FROM whitelist_package_orders WHERE payment_id=?",
            (payment_id,),
        )).fetchone()
        if not current:
            await db.rollback()
            return False
        if current[0] == "fulfilled":
            await db.commit()
            return current[1] == panel_email and current[2] == subscription_url
        await db.execute(
            "UPDATE whitelist_package_orders SET status='fulfilled',panel_email=?,"
            "subscription_url=?,fulfilled_at=? WHERE payment_id=? "
            "AND status IN ('pending','reconciliation_required')",
            (panel_email, subscription_url, int(time.time()), payment_id),
        )
        await db.commit()
        return True


async def mark_reconciliation_required(payment_id: str) -> None:
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        await db.execute(
            "UPDATE whitelist_package_orders SET status='reconciliation_required' "
            "WHERE payment_id=? AND status='pending'",
            (str(payment_id),),
        )
        await db.commit()


async def _notify_whitelist_admin(bot, text: str) -> None:
    from config import ADMIN_IDS
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            pass


async def _cleanup_provider_receipt(provider: str, provider_payment_id: str) -> None:
    try:
        if provider == "yookassa":
            from database import delete_yookassa_pending, mark_yookassa_processed
            await mark_yookassa_processed(provider_payment_id)
            await delete_yookassa_pending(provider_payment_id)
        elif provider == "cryptobot":
            from database import delete_crypto_pending, mark_crypto_processed
            await mark_crypto_processed(provider_payment_id)
            await delete_crypto_pending(provider_payment_id)
    except Exception:
        logger.exception("White-list provider receipt cleanup failed (%s)", provider)


async def _payment_receipt_is_successful(
    user_id: int, amount: int, currency: str, provider: str, provider_payment_id: str,
) -> bool:
    db = await get_db()
    row = await (await db.execute(
        "SELECT user_id,amount,currency,status FROM payments "
        "WHERE provider=? AND provider_payment_id=?",
        (provider, str(provider_payment_id)),
    )).fetchone()
    return bool(
        row and int(row[0]) == int(user_id) and int(row[1]) == int(amount)
        and str(row[2]) == currency and str(row[3]) == "success"
    )


async def _fulfill_paid_order(
    bot,
    order: dict,
    *,
    provider: str,
    provider_payment_id: str,
    currency: str,
) -> bool:
    """Single idempotent fulfilment path for YooKassa, CryptoBot and Stars."""
    from database import (
        get_payment_by_id, is_account_tombstoned, record_payment_idempotent,
        release_delivery_lease, try_acquire_delivery_lease, update_payment_status,
    )

    order_ref = str(order["payment_id"])
    user_id = int(order["user_id"])
    package_gb = int(order["package_gb"])
    amount = int(order["amount_rub"])

    if order.get("status") == "fulfilled":
        if await _payment_receipt_is_successful(
            user_id, amount, currency, provider, provider_payment_id,
        ):
            await _cleanup_provider_receipt(provider, provider_payment_id)
            return True
        await _notify_whitelist_admin(
            bot,
            f"Пакет белых списков {order_ref}: профиль создан, но платёжный журнал не подтверждает завершение.",
        )
        return False

    token = __import__("secrets").token_urlsafe(24)
    if not await try_acquire_delivery_lease(user_id, token, ttl_seconds=300):
        logger.warning("White-list fulfilment blocked by account lease: user=%s", user_id)
        return False

    ledger_id = None
    try:
        if await is_account_tombstoned(user_id):
            raise RuntimeError("account was deleted before white-list fulfillment")

        is_new, ledger_id = await record_payment_idempotent(
            user_id=user_id,
            amount=amount,
            currency=currency,
            method="whitelist_package",
            days=0,
            payload=order_ref,
            status="processing",
            tariff=f"Белые списки {package_gb} ГБ",
            devices=2,
            provider=provider,
            provider_payment_id=provider_payment_id,
        )
        if not ledger_id:
            raise RuntimeError("payment ledger id unavailable")

        if not is_new:
            previous = await get_payment_by_id(ledger_id)
            previous_status = str((previous or {}).get("status") or "")
            if previous_status == "success":
                await update_payment_status(ledger_id, "recovery_required")
                await mark_reconciliation_required(order_ref)
                await _notify_whitelist_admin(
                    bot,
                    f"Платёж {provider_payment_id}: запись уже success, но пакет белых списков не завершён. Нужна сверка.",
                )
                return False
            if previous_status != "failed":
                await update_payment_status(ledger_id, "recovery_required")
                await mark_reconciliation_required(order_ref)
                await _notify_whitelist_admin(
                    bot,
                    f"Платёж {provider_payment_id}: неоднозначное состояние выдачи белых списков пользователю {user_id}. Нужна сверка.",
                )
                return False
            await update_payment_status(ledger_id, "processing")

        previous_profile = await get_latest_fulfilled_order_for_user(user_id)
        previous_email = str((previous_profile or {}).get("panel_email") or "")
        previous_quota = (
            await get_fulfilled_package_quota_for_profile(previous_email)
            if previous_email else 0
        )
        expected_total_quota = previous_quota + package_gb

        from xui_client import create_xui_data_package
        package = await create_xui_data_package(user_id, order_ref, package_gb)
        if not isinstance(package, dict):
            raise RuntimeError("panel did not confirm white-list package")

        email = str(package.get("email") or "")
        subscription_url = str(package.get("subscription_url") or "")
        if (
            not email.startswith(f"wl_{user_id}_")
            or not subscription_url.startswith("https://")
            or int(package.get("inbound_id") or 0) != WHITELIST_INBOUND_ID
            or int(package.get("data_limit_gb") or 0) != expected_total_quota
        ):
            raise RuntimeError("white-list panel readback mismatch")

        if not await mark_fulfilled(order_ref, email, subscription_url):
            raise RuntimeError("white-list ledger completion not confirmed")
        await update_payment_status(ledger_id, "success")
        await _cleanup_provider_receipt(provider, provider_payment_id)

        from aiogram.types import InlineKeyboardMarkup
        from bot_style import themed_button as InlineKeyboardButton
        try:
            await bot.send_message(
                user_id,
                f"<b>Белые списки · +{package_gb} ГБ добавлены</b>\n"
                "<blockquote>Лимит обновлён в текущем профиле. Обычный VPN остаётся безлимитным.</blockquote>\n"
                "Обновите список профилей в VPN-клиенте.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(
                        text="Открыть профиль белых списков",
                        url=subscription_url,
                        style="primary",
                        icon_custom_emoji_id="5877465816030515018",
                    )],
                    [InlineKeyboardButton(text="Моя подписка", callback_data="my_keys")],
                ]),
            )
        except Exception:
            logger.warning("White-list package confirmation was not delivered to user %s", user_id)
        return True

    except Exception as exc:
        logger.exception("Paid white-list package requires reconciliation: user=%s", user_id)
        if ledger_id:
            try:
                await update_payment_status(ledger_id, "recovery_required")
            except Exception:
                pass
        try:
            await mark_reconciliation_required(order_ref)
        except Exception:
            pass
        await _notify_whitelist_admin(
            bot,
            f"Оплаченный счёт белых списков {provider_payment_id}, пользователь {user_id}, "
            f"пакет {package_gb} ГБ: сверить панель, списание и журнал платежей ({type(exc).__name__}).",
        )
        try:
            await bot.send_message(
                user_id,
                "Оплата получена. Активацию пакета завершаем автоматически; повторно оплачивать не нужно.",
            )
        except Exception:
            logger.warning("Could not send white-list recovery message to user %s", user_id)
        return False
    finally:
        await release_delivery_lease(user_id, token)


async def process_whitelist_payment(bot, payment_id: str, payment: dict) -> bool:
    """Validate YooKassa metadata + pending row before issuing the data package."""
    from database import get_yookassa_pending

    payment_id = str(payment_id or "").strip()
    order = await get_order_by_provider_payment_id("yookassa", payment_id)
    if not order:
        # Legacy Telegram checkouts used the provider invoice ID as our order ID.
        order = await get_order(payment_id)
    if not order:
        logger.error("Paid white-list invoice %s has no durable order", payment_id)
        await _notify_whitelist_admin(
            bot,
            f"Оплаченный счёт белых списков {payment_id} не найден в журнале заказов. Нужна сверка.",
        )
        return False

    user_id = int(order["user_id"])
    package_gb = int(order["package_gb"])
    amount = int(order["amount_rub"])
    metadata = payment.get("metadata") if isinstance(payment, dict) else {}
    metadata = metadata if isinstance(metadata, dict) else {}

    try:
        amount_data = payment.get("amount") or {}
        value = Decimal(str(amount_data.get("value")))
        provider_confirmed = (
            payment.get("status") == "succeeded"
            and str(payment.get("id") or "") == payment_id
            and str(amount_data.get("currency")) == "RUB"
            and value.is_finite() and value == Decimal(amount)
            and str(metadata.get("purpose") or "") == "whitelist_package"
            and str(metadata.get("user_id") or "") == str(user_id)
            and str(metadata.get("package_gb") or "") == str(package_gb)
            and str(metadata.get("amount_rub") or "") == str(amount)
        )
    except (InvalidOperation, ValueError, TypeError):
        provider_confirmed = False

    if order.get("provider") != "yookassa" or str(order.get("provider_payment_id") or payment_id) != payment_id:
        provider_confirmed = False

    pending = await get_yookassa_pending(payment_id)
    try:
        pending_amount = int((pending or {}).get("amount_rub"))
        pending_days = int((pending or {}).get("days"))
    except (TypeError, ValueError):
        pending_amount, pending_days = -1, -1
    pending_matches = (
        isinstance(pending, dict)
        and int(pending.get("user_id") or 0) == user_id
        and pending_days == 0
        and pending_amount == amount
        and str(metadata.get("days") or "") == "0"
        and str(metadata.get("devices") or "") == "2"
        and str(metadata.get("months") or "") == "1"
    )

    if order.get("status") == "fulfilled":
        if provider_confirmed and await _payment_receipt_is_successful(
            user_id, amount, "RUB", "yookassa", payment_id,
        ):
            await _cleanup_provider_receipt("yookassa", payment_id)
            return True
        return False

    if not provider_confirmed or not pending_matches:
        await mark_reconciliation_required(payment_id)
        await _notify_whitelist_admin(
            bot,
            f"Оплаченный счёт белых списков {payment_id} не совпал с заказом пользователя {user_id}. Нужна сверка.",
        )
        return False

    return await _fulfill_paid_order(
        bot, order, provider="yookassa",
        provider_payment_id=payment_id, currency="RUB",
    )


async def process_whitelist_crypto_payment(bot, invoice_id: str, invoice: dict, pending: dict) -> bool:
    """Validate Crypto Pay fiat invoice and pending payload before fulfilment."""
    invoice_id = str(invoice_id or "").strip()
    pending_payload = str((pending or {}).get("payload") or "")
    prefix = "wl1:"
    if not pending_payload.startswith(prefix):
        return False
    order_ref = pending_payload[len(prefix):]
    order = await get_order(order_ref)
    if not order:
        await _notify_whitelist_admin(bot, f"CryptoBot: заказ белых списков {order_ref} не найден.")
        return False

    user_id = int(order["user_id"])
    amount = int(order["amount_rub"])
    package_gb = int(order["package_gb"])
    try:
        provider_amount = Decimal(str(invoice.get("amount")))
        provider_confirmed = (
            invoice.get("status") == "paid"
            and str(invoice.get("invoice_id")) == invoice_id
            and str(invoice.get("payload") or "") == pending_payload
            and str(invoice.get("currency_type") or "") == "fiat"
            and str(invoice.get("fiat") or "") == "RUB"
            and provider_amount.is_finite()
            and provider_amount == Decimal(amount)
            and int(pending.get("user_id") or 0) == user_id
            and int(pending.get("days")) == 0
            and int(pending.get("devices")) == 2
            and int(pending.get("amount_rub")) == amount
        )
    except (InvalidOperation, ValueError, TypeError):
        provider_confirmed = False

    if (
        order.get("provider") != "cryptobot"
        or str(order.get("provider_payment_id") or "") != invoice_id
        or order.get("currency") != "RUB"
    ):
        provider_confirmed = False
    if not provider_confirmed:
        await mark_reconciliation_required(order_ref)
        await _notify_whitelist_admin(
            bot,
            f"CryptoBot счёт белых списков {invoice_id} не совпал с заказом пользователя {user_id}, {package_gb} ГБ.",
        )
        return False

    return await _fulfill_paid_order(
        bot, order, provider="cryptobot",
        provider_payment_id=invoice_id, currency="RUB",
    )


async def validate_whitelist_stars_checkout(pre) -> str | None:
    """Confirm ownership and immutable product terms before Telegram accepts Stars."""
    from database import is_account_tombstoned

    invalid = "Счёт белых списков устарел. Откройте раздел и оформите заказ заново."
    payload = str(pre.invoice_payload or "")
    parts = payload.split(":")
    if len(parts) != 2 or parts[0] != "wlstars" or pre.currency != "XTR":
        return invalid
    order = await get_order(parts[1])
    if not order:
        return invalid
    if (
        int(order["user_id"]) != int(pre.from_user.id)
        or order.get("provider") != "stars"
        or order.get("provider_payment_id") != payload
        or order.get("status") != "pending"
        or order.get("currency") != "XTR"
        or int(order["amount_rub"]) != int(pre.total_amount)
        or int(pre.total_amount) != PACKAGE_PRICES_RUB.get(int(order["package_gb"]), -1)
    ):
        return invalid
    if await is_account_tombstoned(pre.from_user.id):
        return "Аккаунт удалён. Новые оплаты заблокированы."
    return None


async def process_whitelist_stars_payment(message, bot, payment, charge_id: str) -> bool:
    """Fulfil a Stars data package only for its previously issued, owner-bound invoice."""
    user_id = int(message.from_user.id)
    payload = str(payment.invoice_payload or "")
    parts = payload.split(":")
    order_ref = parts[1] if len(parts) == 2 and parts[0] == "wlstars" else ""
    order = await get_order(order_ref) if order_ref else None
    valid = bool(
        order
        and int(order["user_id"]) == user_id
        and order.get("provider") == "stars"
        and order.get("provider_payment_id") == payload
        and order.get("currency") == "XTR"
        and order.get("status") in {"pending", "reconciliation_required", "fulfilled"}
        and payment.currency == "XTR"
        and int(payment.total_amount) == int(order["amount_rub"])
        and int(payment.total_amount) == PACKAGE_PRICES_RUB.get(int(order["package_gb"]), -1)
    )
    if not valid:
        from database import record_payment_idempotent, update_payment_status
        amount = max(0, int(getattr(payment, "total_amount", 0) or 0))
        _, ledger_id = await record_payment_idempotent(
            user_id=user_id, amount=amount, currency="XTR", method="whitelist_package",
            days=0, payload=payload[:256], status="recovery_required",
            tariff="Белые списки Stars — ручная сверка", devices=2,
            provider="stars", provider_payment_id=charge_id,
        )
        if ledger_id:
            await update_payment_status(ledger_id, "recovery_required")
        await _notify_whitelist_admin(
            bot,
            f"Stars платёж белых списков {charge_id} не совпал с заказом пользователя {user_id}. Нужна сверка.",
        )
        try:
            await message.answer("Оплата получена. Проверяем данные заказа автоматически; повторно оплачивать не нужно.")
        except Exception:
            pass
        return False

    return await _fulfill_paid_order(
        bot, order, provider="stars",
        provider_payment_id=charge_id, currency="XTR",
    )
