"""Saved-card replacement for the Telegram Mini App.

The flow is a real provider operation: a small verification amount is
charged through YooKassa with `save_payment_method`, the card is stored for
the account, and the verification amount is refunded. Nothing is simulated:
if the provider does not confirm the payment, no card is stored.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,128}")


def _now() -> int:
    return int(time.time())


def valid_request_id(value: Any) -> str:
    text = str(value or "").strip()
    return text if _REQUEST_ID_RE.fullmatch(text) else ""


async def ensure_miniapp_card_schema(db) -> None:
    """Create the additive card-verification table. Safe to run on every start."""
    await db.execute(
        """CREATE TABLE IF NOT EXISTS miniapp_card_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            request_id TEXT NOT NULL,
            invoice_id TEXT,
            payment_url TEXT,
            amount_rub INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'created',
            payment_method_id TEXT,
            refunded INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE(user_id, request_id)
        )"""
    )
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_miniapp_card_invoice ON miniapp_card_links(invoice_id) WHERE invoice_id IS NOT NULL"
    )
    await db.commit()


async def _ensure_tables() -> None:
    """Create the additive table on demand (idempotent, no user data)."""
    from database import get_db

    db = await get_db()
    await ensure_miniapp_card_schema(db)


async def reserve_card_link(user_id: int, request_id: str, amount_rub: int) -> dict:
    """Reserve an idempotent card-check request for this customer."""
    from database import get_db

    await _ensure_tables()
    db = await get_db()
    await db.execute(
        """INSERT INTO miniapp_card_links
               (user_id, request_id, amount_rub, status, created_at, updated_at)
           VALUES (?, ?, ?, 'created', ?, ?)
           ON CONFLICT(user_id, request_id) DO NOTHING""",
        (user_id, request_id, int(amount_rub), _now(), _now()),
    )
    await db.commit()
    return await get_card_link_by_request(user_id, request_id)


async def attach_card_invoice(user_id: int, request_id: str, invoice_id: str, payment_url: str = "") -> None:
    from database import get_db

    await _ensure_tables()
    db = await get_db()
    await db.execute(
        """UPDATE miniapp_card_links SET invoice_id = ?, payment_url = ?, updated_at = ?
           WHERE user_id = ? AND request_id = ?""",
        (invoice_id, str(payment_url or "")[:512], _now(), user_id, request_id),
    )
    await db.commit()


async def get_card_link_by_request(user_id: int, request_id: str) -> Optional[dict]:
    from database import get_db

    db = await get_db()
    try:
        cursor = await db.execute(
            """SELECT id, user_id, request_id, invoice_id, payment_url, amount_rub, status,
                      payment_method_id, refunded, created_at, updated_at
               FROM miniapp_card_links WHERE user_id = ? AND request_id = ?""",
            (user_id, request_id),
        )
        return _card_row_to_dict(await cursor.fetchone())
    except Exception as exc:
        logger.warning("Saved-card lookup unavailable (%s)", type(exc).__name__)
        return None


async def get_card_link_by_invoice(invoice_id: str) -> Optional[dict]:
    from database import get_db

    if not invoice_id:
        return None
    db = await get_db()
    try:
        cursor = await db.execute(
            """SELECT id, user_id, request_id, invoice_id, payment_url, amount_rub, status,
                      payment_method_id, refunded, created_at, updated_at
               FROM miniapp_card_links WHERE invoice_id = ?""",
            (invoice_id,),
        )
        return _card_row_to_dict(await cursor.fetchone())
    except Exception as exc:
        logger.warning("Saved-card lookup unavailable (%s)", type(exc).__name__)
        return None


def _card_row_to_dict(row) -> Optional[dict]:
    if not row:
        return None
    return {
        "id": row[0],
        "user_id": row[1],
        "request_id": row[2],
        "invoice_id": row[3],
        "payment_url": row[4],
        "amount_rub": row[5],
        "status": row[6],
        "payment_method_id": row[7],
        "refunded": row[8],
        "created_at": row[9],
        "updated_at": row[10],
    }


async def mark_card_link_status(invoice_id: str, status: str, payment_method_id: str = "", refunded: bool = False) -> None:
    from database import get_db

    await _ensure_tables()
    db = await get_db()
    await db.execute(
        """UPDATE miniapp_card_links
           SET status = ?, payment_method_id = COALESCE(NULLIF(?, ''), payment_method_id),
               refunded = CASE WHEN ? THEN 1 ELSE refunded END,
               updated_at = ?
           WHERE invoice_id = ?""",
        (status, str(payment_method_id or ""), 1 if refunded else 0, _now(), invoice_id),
    )
    await db.commit()


async def fulfil_card_verification(payment: dict) -> bool:
    """Store the verified card for its owner and refund the verification hold.

    The provider invoice is the only accepted source of truth: the card is
    stored only when the invoice is paid and the provider reports a saved
    payment method.
    """
    if not isinstance(payment, dict):
        return False
    metadata = payment.get("metadata")
    if not isinstance(metadata, dict):
        return False
    if str(metadata.get("purpose") or "") != "card_verify":
        return False
    try:
        user_id = int(metadata.get("user_id") or 0)
        amount = int(metadata.get("card_verify_amount_rub") or 0)
    except (TypeError, ValueError):
        return False
    if user_id <= 0:
        return False
    payment_id = str(payment.get("id") or "")
    if not payment_id:
        return False

    link = await get_card_link_by_invoice(payment_id)
    if link and int(link["user_id"]) != user_id:
        logger.error("Card verification invoice %s belongs to a different account", payment_id)
        return False

    payment_method = payment.get("payment_method")
    if not isinstance(payment_method, dict):
        return False
    method_id = str(payment_method.get("id") or "")
    if not method_id or not payment_method.get("saved"):
        logger.warning("Card verification invoice %s has no saved payment method", payment_id)
        return False

    from miniapp_gifts import replace_auto_renew_payment_method

    stored = await replace_auto_renew_payment_method(
        user_id,
        method_id,
        str(payment_method.get("title") or ""),
        str(payment_method.get("type") or "bank_card"),
    )
    if not stored:
        logger.error("Card verification invoice %s could not be attached to an account", payment_id)
        return False

    refunded = False
    if amount > 0:
        from payments import refund_yookassa_payment

        refund = await refund_yookassa_payment(payment_id, amount)
        refunded = bool(refund)
        if not refunded:
            logger.error("Card verification refund failed for invoice %s", payment_id)

    await mark_card_link_status(payment_id, "linked", method_id, refunded)
    logger.info("Saved card replaced for user %s via invoice %s (refunded=%s)", user_id, payment_id, refunded)
    return True
