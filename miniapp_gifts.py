"""Telegram Mini App extras: gift purchases, saved-card replacement, device bans.

Everything here is additive: it never changes the text bot, the existing
checkout flow or the tariff catalog. Gift orders are real paid orders — a
gift code is only issued after the provider confirms the invoice, and the
code grants access exactly once, through the same provisioning path the bot
uses for paid deliveries.
"""
from __future__ import annotations

import logging
import re
import secrets
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

GIFT_PLAN_CODES = ("1m", "3m", "6m", "12m")
GIFT_DEVICES = 2
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _now() -> int:
    return int(time.time())


def new_gift_code() -> str:
    """Human-friendly, unambiguous gift code (no I/O/0/1)."""
    raw = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(10))
    return f"{raw[:5]}-{raw[5:]}"


def normalize_gift_code(value: Any) -> str:
    """Accept a user-typed code in any sane format and return the canonical one."""
    text = str(value or "").strip().upper()
    text = re.sub(r"[^A-Z0-9]", "", text)
    if len(text) != 10:
        return ""
    return f"{text[:5]}-{text[5:]}"


async def ensure_miniapp_gift_schema(db) -> None:
    """Create the additive Mini App tables. Safe to run on every start."""
    await db.execute(
        """CREATE TABLE IF NOT EXISTS miniapp_gift_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            buyer_user_id INTEGER NOT NULL,
            invoice_id TEXT,
            plan_code TEXT NOT NULL,
            months INTEGER NOT NULL DEFAULT 1,
            days INTEGER NOT NULL,
            devices INTEGER NOT NULL DEFAULT 2,
            amount_rub INTEGER NOT NULL,
            code TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at INTEGER NOT NULL,
            paid_at INTEGER,
            redeemed_by INTEGER,
            redeemed_at INTEGER,
            design TEXT NOT NULL DEFAULT 'largo',
            message TEXT NOT NULL DEFAULT '',
            UNIQUE(code)
        )"""
    )
    # Existing installations predate the personalisation columns. SQLite has
    # no IF NOT EXISTS for ADD COLUMN, so apply each migration once.
    for column in (
        "design TEXT NOT NULL DEFAULT 'largo'",
        "message TEXT NOT NULL DEFAULT ''",
    ):
        try:
            await db.execute(f"ALTER TABLE miniapp_gift_orders ADD COLUMN {column}")
        except Exception as exc:
            if "duplicate column name" not in str(exc).lower():
                raise
    await db.execute(
        """CREATE TABLE IF NOT EXISTS miniapp_blocked_devices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            fingerprint TEXT NOT NULL,
            device_id TEXT,
            device_model TEXT,
            created_at INTEGER NOT NULL,
            UNIQUE(user_id, fingerprint)
        )"""
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_miniapp_gift_buyer ON miniapp_gift_orders(buyer_user_id, created_at DESC)"
    )
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_miniapp_gift_invoice ON miniapp_gift_orders(invoice_id) WHERE invoice_id IS NOT NULL"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_miniapp_blocked_fp ON miniapp_blocked_devices(user_id, fingerprint)"
    )
    await db.commit()


# --------------------------------------------------------------------- gifts

async def _ensure_tables() -> None:
    """Create the additive tables on demand.

    The statements are idempotent and cheap, so the Mini App also works when
    the runtime has not executed the startup migration for this database.
    """
    from database import get_db

    db = await get_db()
    await ensure_miniapp_gift_schema(db)


async def create_gift_order(
    user_id: int,
    plan_code: str,
    months: int,
    days: int,
    devices: int,
    amount_rub: int,
    code: str,
    design: str = "largo",
    message: str = "",
) -> dict:
    from database import get_db

    await _ensure_tables()
    db = await get_db()
    await db.execute(
        """INSERT INTO miniapp_gift_orders
               (buyer_user_id, plan_code, months, days, devices, amount_rub, code,
                status, created_at, design, message)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
        (user_id, plan_code, months, days, devices, amount_rub, code,
         _now(), design, message),
    )
    await db.commit()
    return await get_gift_by_code(code)


async def attach_gift_invoice(code: str, invoice_id: str) -> None:
    from database import get_db

    db = await get_db()
    await db.execute(
        "UPDATE miniapp_gift_orders SET invoice_id = ? WHERE code = ? AND status = 'pending'",
        (invoice_id, code),
    )
    await db.commit()


async def get_gift_by_code(code: str) -> Optional[dict]:
    from database import get_db

    canonical = normalize_gift_code(code)
    if not canonical:
        return None
    await _ensure_tables()
    db = await get_db()
    cursor = await db.execute(
        """SELECT id, buyer_user_id, invoice_id, plan_code, months, days, devices,
                  amount_rub, code, status, created_at, paid_at, redeemed_by, redeemed_at,
                  design, message
           FROM miniapp_gift_orders WHERE code = ?""",
        (canonical,),
    )
    row = await cursor.fetchone()
    return _gift_row_to_dict(row)


async def get_gift_by_invoice(invoice_id: str) -> Optional[dict]:
    from database import get_db

    if not invoice_id:
        return None
    await _ensure_tables()
    db = await get_db()
    cursor = await db.execute(
        """SELECT id, buyer_user_id, invoice_id, plan_code, months, days, devices,
                  amount_rub, code, status, created_at, paid_at, redeemed_by, redeemed_at,
                  design, message
           FROM miniapp_gift_orders WHERE invoice_id = ?""",
        (invoice_id,),
    )
    row = await cursor.fetchone()
    return _gift_row_to_dict(row)


async def list_gift_orders(user_id: int, limit: int = 20) -> list[dict]:
    from database import get_db

    await _ensure_tables()
    db = await get_db()
    cursor = await db.execute(
        """SELECT id, buyer_user_id, invoice_id, plan_code, months, days, devices,
                  amount_rub, code, status, created_at, paid_at, redeemed_by, redeemed_at,
                  design, message
           FROM miniapp_gift_orders WHERE buyer_user_id = ? ORDER BY created_at DESC LIMIT ?""",
        (user_id, max(1, min(int(limit or 20), 50))),
    )
    rows = await cursor.fetchall()
    return [_gift_row_to_dict(row) for row in rows]


def _gift_row_to_dict(row) -> Optional[dict]:
    if not row:
        return None
    return {
        "id": row[0],
        "buyer_user_id": row[1],
        "invoice_id": row[2],
        "plan_code": row[3],
        "months": row[4],
        "days": row[5],
        "devices": row[6],
        "amount_rub": row[7],
        "code": row[8],
        "status": row[9],
        "created_at": row[10],
        "paid_at": row[11],
        "redeemed_by": row[12],
        "redeemed_at": row[13],
        "design": row[14] if len(row) > 14 else "largo",
        "message": row[15] if len(row) > 15 else "",
    }


async def mark_gift_paid(invoice_id: str, code: str) -> Optional[dict]:
    """Mark a gift order as paid. Idempotent, and it never downgrades a paid order."""
    from database import get_db

    await _ensure_tables()
    db = await get_db()
    await db.execute(
        """UPDATE miniapp_gift_orders
           SET status = 'paid', paid_at = COALESCE(paid_at, ?)
           WHERE (invoice_id = ? OR code = ?) AND status = 'pending'""",
        (_now(), invoice_id, normalize_gift_code(code) or code),
    )
    await db.commit()
    gift = await get_gift_by_invoice(invoice_id) if invoice_id else None
    return gift or await get_gift_by_code(code)


async def mark_gift_redeemed(code: str, user_id: int) -> bool:
    """Claim a gift code for a user. Only a paid, unclaimed code can be claimed."""
    from database import get_db

    canonical = normalize_gift_code(code)
    if not canonical:
        return False
    await _ensure_tables()
    db = await get_db()
    cursor = await db.execute(
        "UPDATE miniapp_gift_orders SET status = 'redeemed', redeemed_by = ?, redeemed_at = ? "
        "WHERE code = ? AND status = 'paid' AND redeemed_by IS NULL",
        (user_id, _now(), canonical),
    )
    await db.commit()
    return cursor.rowcount > 0


async def release_gift_claim(code: str) -> None:
    """Return a claim to the paid state when provisioning failed."""
    from database import get_db

    canonical = normalize_gift_code(code)
    if not canonical:
        return
    db = await get_db()
    await db.execute(
        "UPDATE miniapp_gift_orders SET status = 'paid', redeemed_by = NULL, redeemed_at = NULL "
        "WHERE code = ? AND status = 'redeemed'",
        (canonical,),
    )
    await db.commit()


# ---------------------------------------------------------- blocked devices

async def block_device(user_id: int, fingerprint: str, device_id: str = "", device_model: str = "") -> None:
    from database import get_db

    value = str(fingerprint or "").strip()[:256]
    if not value:
        return
    await _ensure_tables()
    db = await get_db()
    await db.execute(
        """INSERT INTO miniapp_blocked_devices (user_id, fingerprint, device_id, device_model, created_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(user_id, fingerprint) DO UPDATE SET device_id = excluded.device_id,
               device_model = excluded.device_model""",
        (user_id, value, str(device_id or "")[:32], str(device_model or "")[:120], _now()),
    )
    await db.commit()


async def is_device_blocked(user_id: int, fingerprint: str) -> bool:
    from database import get_db

    value = str(fingerprint or "").strip()[:256]
    if not value:
        return False
    await _ensure_tables()
    db = await get_db()
    cursor = await db.execute(
        "SELECT 1 FROM miniapp_blocked_devices WHERE user_id = ? AND fingerprint = ? LIMIT 1",
        (user_id, value),
    )
    return await cursor.fetchone() is not None


async def is_fingerprint_blocked_any(fingerprint: str) -> bool:
    """True when a device fingerprint was banned by its owner.

    The check is global on purpose: a banned device must not receive a fresh
    configuration from any subscription feed, even if it knows a valid link.
    """
    from database import get_db

    value = str(fingerprint or "").strip()[:256]
    if not value:
        return False
    try:
        db = await get_db()
        cursor = await db.execute(
            "SELECT 1 FROM miniapp_blocked_devices WHERE fingerprint = ? LIMIT 1",
            (value,),
        )
        return await cursor.fetchone() is not None
    except Exception as exc:
        logger.warning("Blocked device lookup unavailable (%s)", type(exc).__name__)
        return False


async def list_blocked_devices(user_id: int) -> list[dict]:
    from database import get_db

    db = await get_db()
    cursor = await db.execute(
        """SELECT fingerprint, device_id, device_model, created_at
           FROM miniapp_blocked_devices WHERE user_id = ? ORDER BY created_at DESC""",
        (user_id,),
    )
    rows = await cursor.fetchall()
    return [
        {"fingerprint": row[0], "device_id": row[1], "device_model": row[2], "created_at": row[3]}
        for row in rows
    ]


async def replace_auto_renew_payment_method(
    user_id: int,
    payment_method_id: str,
    payment_method_title: str = "",
    payment_method_type: str = "bank_card",
) -> bool:
    """Swap the saved card without silently re-enabling recurring billing.

    The auto-renew status is preserved exactly as the customer left it: a
    cancelled subscription stays cancelled, an active one keeps charging the
    new card.
    """
    from database import get_db

    method_id = str(payment_method_id or "").strip()
    if not method_id:
        return False
    db = await get_db()
    cursor = await db.execute(
        "SELECT id FROM auto_renew_subscriptions WHERE user_id = ? ORDER BY id DESC LIMIT 1",
        (user_id,),
    )
    row = await cursor.fetchone()
    if not row:
        return False
    await db.execute(
        """UPDATE auto_renew_subscriptions
           SET payment_method_id = ?, payment_method_title = ?, payment_method_type = ?,
               fail_count = 0, next_retry_at = NULL, updated_at = strftime('%s','now')
           WHERE id = ?""",
        (method_id, str(payment_method_title or "")[:80], str(payment_method_type or "bank_card")[:32], row[0]),
    )
    await db.commit()
    return True