"""Temporary Telegram-channel reward windows and safe revocation."""
from __future__ import annotations

import logging
import time
import aiosqlite

import database

logger = logging.getLogger(__name__)
BONUS_DAYS = 15
DAY_SECONDS = 86400


async def _ensure_table(db: aiosqlite.Connection) -> None:
    await db.execute("""
        CREATE TABLE IF NOT EXISTS channel_bonus_windows (
            user_id INTEGER PRIMARY KEY,
            baseline_expiry INTEGER NOT NULL,
            granted_expiry INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
            revoked_at INTEGER
        )
    """)


async def reserve_channel_bonus_window(
    user_id: int, baseline_expiry: int, granted_expiry: int,
) -> dict | None:
    """Persist the original bonus interval before provisioning starts.

    This keeps retries anchored to the same expiry window if a worker crashes
    after the panel accepted the grant but before the bonus ledger finalized.
    """
    user_id = int(user_id)
    baseline_expiry, granted_expiry = int(baseline_expiry), int(granted_expiry)
    if user_id <= 0 or granted_expiry <= baseline_expiry:
        return None
    async with aiosqlite.connect(database.DB_FILE, timeout=30) as db:
        await _ensure_table(db)
        await db.execute(
            """INSERT INTO channel_bonus_windows
               (user_id, baseline_expiry, granted_expiry, status)
               VALUES (?, ?, ?, 'pending')
               ON CONFLICT(user_id) DO NOTHING""",
            (user_id, baseline_expiry, granted_expiry),
        )
        row = await (await db.execute(
            "SELECT baseline_expiry, granted_expiry, status "
            "FROM channel_bonus_windows WHERE user_id=?",
            (user_id,),
        )).fetchone()
        await db.commit()
    if not row or str(row[2]) not in {"pending", "active"}:
        return None
    return {
        "baseline_expiry": int(row[0]),
        "granted_expiry": int(row[1]),
        "status": str(row[2]),
    }


async def activate_channel_bonus_window(user_id: int) -> bool:
    async with aiosqlite.connect(database.DB_FILE, timeout=30) as db:
        await _ensure_table(db)
        await db.execute(
            "UPDATE channel_bonus_windows SET status='active' "
            "WHERE user_id=? AND status='pending'",
            (int(user_id),),
        )
        row = await (await db.execute(
            "SELECT status FROM channel_bonus_windows WHERE user_id=?",
            (int(user_id),),
        )).fetchone()
        await db.commit()
    return bool(row and str(row[0]) == "active")


async def _mark_channel_bonus_revoked(db: aiosqlite.Connection, user_id: int, now: int) -> bool:
    cursor = await db.execute(
        "UPDATE channel_bonus_windows SET status='revoked', revoked_at=? "
        "WHERE user_id=? AND status='active'",
        (now, int(user_id)),
    )
    await db.execute(
        "UPDATE channel_subscription_bonus SET status='revoked' "
        "WHERE user_id=? AND status IN ('reserved', 'awarded')",
        (int(user_id),),
    )
    return cursor.rowcount == 1


async def revoke_channel_bonus(user_id: int) -> bool:
    """Remove only the unconsumed portion of the channel reward from access."""
    user_id = int(user_id)
    now = int(time.time())
    async with aiosqlite.connect(database.DB_FILE, timeout=30) as db:
        await _ensure_table(db)
        row = await (await db.execute(
            "SELECT baseline_expiry, granted_expiry, status "
            "FROM channel_bonus_windows WHERE user_id=?",
            (user_id,),
        )).fetchone()
    if not row or str(row[2]) != "active":
        return False

    baseline_expiry, granted_expiry = int(row[0]), int(row[1])
    remaining = max(0, min(BONUS_DAYS * DAY_SECONDS, granted_expiry - max(now, baseline_expiry)))
    if remaining <= 0:
        async with aiosqlite.connect(database.DB_FILE, timeout=30) as db:
            await _ensure_table(db)
            await _mark_channel_bonus_revoked(db, user_id, now)
            await db.commit()
        return True

    from database import get_user_keys, set_key_expiry
    from xui_client import get_xui_client_details, update_xui_user

    keys = await get_user_keys(user_id)
    if not keys:
        logger.warning("Cannot revoke channel bonus: no local key for user %d", user_id)
        return False
    latest = max(keys, key=lambda item: int(item.get("expiry") or 0))
    key_id = int(latest["id"])
    current_expiry = int(latest.get("expiry") or 0)

    panel = await get_xui_client_details(user_id, strict=True)
    if not panel:
        logger.warning("Cannot revoke channel bonus: panel client unavailable for user %d", user_id)
        return False
    panel_expiry = int(panel.get("expiry_time") or 0) // 1000
    if abs(current_expiry - panel_expiry) > 2:
        logger.error(
            "Cannot safely revoke channel bonus for user %d: local expiry=%d panel expiry=%d",
            user_id, current_expiry, panel_expiry,
        )
        return False
    target_expiry = max(1, panel_expiry - remaining)

    updated = await update_xui_user(
        user_id,
        new_expiry_ms=target_expiry * 1000,
        limit_ip=0,
        limit_hwid=int(latest.get("limit_ip") or 2),
    )
    if not updated:
        logger.error("Panel rejected channel bonus revocation for user %d", user_id)
        return False
    if not await set_key_expiry(key_id, target_expiry):
        logger.error("Local expiry update failed after panel revocation for user %d", user_id)
        return False

    async with aiosqlite.connect(database.DB_FILE, timeout=30) as db:
        await _ensure_table(db)
        revoked = await _mark_channel_bonus_revoked(db, user_id, now)
        await db.commit()
        return revoked
