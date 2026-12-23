"""Cash commissions and manually approved referral payouts.

All money movements are ledger-backed and idempotent. Only the first
verified full RUB payment from a referred user earns commission. Non-RUB
providers are excluded.
"""
from __future__ import annotations

import time
import aiosqlite

import database


async def _ensure_tables(db: aiosqlite.Connection) -> None:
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
    await db.execute("""
        CREATE TABLE IF NOT EXISTS referral_payout_details (
            payout_id INTEGER PRIMARY KEY,
            payout_method TEXT NOT NULL,
            requisites TEXT NOT NULL,
            bank_name TEXT,
            FOREIGN KEY(payout_id) REFERENCES referral_payouts(id)
        )
    """)
    # Keep message references separately from sensitive payout requisites.
    # This lets the bot update the same user/admin messages after moderation
    # without retaining bank details after a payout is processed.
    await db.execute("""
        CREATE TABLE IF NOT EXISTS referral_payout_messages (
            payout_id INTEGER PRIMARY KEY,
            user_chat_id INTEGER NOT NULL,
            user_message_id INTEGER NOT NULL,
            admin_chat_id INTEGER,
            admin_message_id INTEGER,
            updated_at INTEGER NOT NULL,
            FOREIGN KEY(payout_id) REFERENCES referral_payouts(id)
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_referral_commissions_referrer "
        "ON referral_commissions(referrer_id, created_at)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_referral_commissions_referred "
        "ON referral_commissions(referred_id)"
    )


async def record_payment_commission(
    referrer_id: int,
    referred_id: int,
    provider: str,
    payment_ref: str,
    amount_rub: int,
) -> int:
    """Credit 50% of the first settled RUB payment from this referred user only.

    The transaction lock makes the per-user first-payment check atomic. Provider
    payment ID uniqueness still protects retries of the same webhook.
    """
    referrer_id, referred_id, amount_rub = int(referrer_id), int(referred_id), int(amount_rub)
    provider, payment_ref = str(provider).strip().lower(), str(payment_ref).strip()
    if referrer_id <= 0 or referred_id <= 0 or amount_rub <= 0 or not provider or not payment_ref:
        return 0
    commission = amount_rub // 2
    if commission <= 0:
        return 0

    async with aiosqlite.connect(database.DB_FILE, timeout=30) as db:
        await _ensure_tables(db)
        await db.commit()
        await db.execute("BEGIN IMMEDIATE")
        prior_paid_subscription = await (await db.execute(
            """SELECT 1 FROM payments
            WHERE user_id=? AND status='success' AND amount>0 AND days>7
              AND UPPER(COALESCE(currency, ''))='RUB'
              AND COALESCE(tariff, '') NOT LIKE 'Подарок%'
              AND COALESCE(tariff, '') NOT LIKE 'Пробный%'
              AND NOT (
                  (COALESCE(provider, '')=? AND COALESCE(provider_payment_id, '')=?)
                  OR COALESCE(payload, '')=?
              )
            LIMIT 1""",
            (referred_id, provider, payment_ref, payment_ref),
        )).fetchone()
        prior_commission = await (await db.execute(
            "SELECT 1 FROM referral_commissions WHERE referred_id=? LIMIT 1",
            (referred_id,),
        )).fetchone()
        legacy_paid_reward = await (await db.execute(
            "SELECT 1 FROM referral_earnings WHERE referred_id=? LIMIT 1",
            (referred_id,),
        )).fetchone()
        legacy_paid_day_reward = await (await db.execute(
            "SELECT 1 FROM referral_payment_rewards WHERE referred_id=? LIMIT 1",
            (referred_id,),
        )).fetchone()
        if prior_paid_subscription or prior_commission or legacy_paid_reward or legacy_paid_day_reward:
            await db.rollback()
            return 0
        refunded = await (await db.execute(
            "SELECT 1 FROM refunds WHERE original_payload=? AND currency='RUB' LIMIT 1",
            (payment_ref,),
        )).fetchone()
        if refunded:
            await db.rollback()
            return 0
        cursor = await db.execute(
            """INSERT OR IGNORE INTO referral_commissions
               (referrer_id, referred_id, provider, payment_ref, gross_rub, commission_rub)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (referrer_id, referred_id, provider, payment_ref, amount_rub, commission),
        )
        if cursor.rowcount != 1:
            await db.rollback()
            return 0
        await db.execute(
            "INSERT OR IGNORE INTO referral_balance(user_id, balance, total_earned) VALUES(?, 0, 0)",
            (referrer_id,),
        )
        await db.execute(
            "UPDATE referral_balance SET balance=balance+?, total_earned=total_earned+? WHERE user_id=?",
            (commission, commission, referrer_id),
        )
        await db.commit()
    return commission


async def reverse_payment_commission(provider: str, payment_ref: str) -> dict | None:
    """Reverse a full RUB commission after an administrator confirms a refund.

    The commission is removed from the referrer's available balance even if
    it was already withdrawn; a negative balance is offset by future rewards.
    The row-level reversed_rub guard makes duplicate admin confirmations safe.
    """
    provider = str(provider).strip().lower()
    payment_ref = str(payment_ref).strip()
    if not provider or not payment_ref:
        return None

    async with aiosqlite.connect(database.DB_FILE, timeout=30) as db:
        await db.execute("BEGIN IMMEDIATE")
        await _ensure_tables(db)
        row = await (await db.execute(
            "SELECT referrer_id, commission_rub, reversed_rub "
            "FROM referral_commissions WHERE provider=? AND payment_ref=?",
            (provider, payment_ref),
        )).fetchone()
        if not row:
            await db.rollback()
            return None
        referrer_id, commission_rub, reversed_rub = int(row[0]), int(row[1]), int(row[2] or 0)
        reversal = commission_rub - reversed_rub
        if reversal <= 0:
            await db.rollback()
            return None
        cursor = await db.execute(
            "UPDATE referral_commissions SET reversed_rub=commission_rub "
            "WHERE provider=? AND payment_ref=? AND reversed_rub=?",
            (provider, payment_ref, reversed_rub),
        )
        if cursor.rowcount != 1:
            await db.rollback()
            return None
        await db.execute(
            "UPDATE referral_balance SET balance=balance-?, "
            "total_earned=MAX(0, total_earned-?) WHERE user_id=?",
            (reversal, reversal, referrer_id),
        )
        balance_row = await (await db.execute(
            "SELECT balance FROM referral_balance WHERE user_id=?",
            (referrer_id,),
        )).fetchone()
        await db.commit()
    return {
        "referrer_id": referrer_id,
        "reversed_rub": reversal,
        "balance_rub": int(balance_row[0]) if balance_row else 0,
    }


async def create_payout_request(
    user_id: int,
    amount: int,
    payout_method: str,
    requisites: str,
    bank_name: str = "",
) -> int:
    """Reserve balance and create one pending manual payout request."""
    user_id, amount = int(user_id), int(amount)
    payout_method = str(payout_method).strip().lower()
    requisites, bank_name = str(requisites).strip(), str(bank_name).strip()
    if user_id <= 0 or amount < 200 or payout_method not in {"sbp", "card"} or not requisites:
        raise ValueError("Invalid payout request")

    async with aiosqlite.connect(database.DB_FILE, timeout=30) as db:
        await db.execute("BEGIN IMMEDIATE")
        await _ensure_tables(db)
        await db.execute(
            "INSERT OR IGNORE INTO referral_balance(user_id, balance, total_earned) VALUES(?, 0, 0)",
            (user_id,),
        )
        pending = await (await db.execute(
            "SELECT 1 FROM referral_payouts WHERE user_id=? AND status='pending' LIMIT 1",
            (user_id,),
        )).fetchone()
        if pending:
            await db.rollback()
            raise ValueError("Pending payout already exists")

        debit = await db.execute(
            "UPDATE referral_balance SET balance=balance-? WHERE user_id=? AND balance>=?",
            (amount, user_id, amount),
        )
        if debit.rowcount != 1:
            await db.rollback()
            raise ValueError("Insufficient referral balance")

        cursor = await db.execute(
            "INSERT INTO referral_payouts(user_id, amount, status) VALUES(?, ?, 'pending')",
            (user_id, amount),
        )
        payout_id = int(cursor.lastrowid)
        await db.execute(
            """INSERT INTO referral_payout_details(payout_id, payout_method, requisites, bank_name)
               VALUES (?, ?, ?, ?)""",
            (payout_id, payout_method, requisites, bank_name or None),
        )
        await db.commit()
    return payout_id


async def get_user_payout_history(user_id: int, limit: int = 50) -> list[dict]:
    """Return a read-only payout timeline without exposing saved bank requisites."""
    safe_limit = max(1, min(int(limit), 100))
    async with aiosqlite.connect(database.DB_FILE, timeout=30) as db:
        await _ensure_tables(db)
        rows = await (await db.execute(
            "SELECT id, amount, status, created FROM referral_payouts "
            "WHERE user_id=? ORDER BY created DESC, id DESC LIMIT ?",
            (int(user_id), safe_limit),
        )).fetchall()
    return [
        {"id": int(row[0]), "amount": int(row[1]), "status": str(row[2]), "created": int(row[3])}
        for row in rows
    ]


async def get_payout_request(payout_id: int) -> dict | None:
    async with aiosqlite.connect(database.DB_FILE, timeout=30) as db:
        await _ensure_tables(db)
        row = await (await db.execute(
            """SELECT p.id, p.user_id, p.amount, p.status, p.created,
                      d.payout_method, d.requisites, d.bank_name
               FROM referral_payouts p
               LEFT JOIN referral_payout_details d ON d.payout_id=p.id
               WHERE p.id=?""",
            (int(payout_id),),
        )).fetchone()
    if not row:
        return None
    return {
        "id": int(row[0]), "user_id": int(row[1]), "amount": int(row[2]),
        "status": str(row[3]), "created": int(row[4]),
        "method": str(row[5] or ""), "requisites": str(row[6] or ""),
        "bank_name": str(row[7] or ""),
    }


async def set_payout_message_refs(
    payout_id: int,
    user_chat_id: int,
    user_message_id: int,
    admin_chat_id: int | None = None,
    admin_message_id: int | None = None,
) -> None:
    """Persist editable status-message references for a payout request."""
    if int(payout_id) <= 0 or int(user_chat_id) <= 0 or int(user_message_id) <= 0:
        raise ValueError("Invalid payout message reference")
    async with aiosqlite.connect(database.DB_FILE, timeout=30) as db:
        await _ensure_tables(db)
        await db.execute(
            """INSERT INTO referral_payout_messages
               (payout_id, user_chat_id, user_message_id, admin_chat_id, admin_message_id, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(payout_id) DO UPDATE SET
                   user_chat_id=excluded.user_chat_id,
                   user_message_id=excluded.user_message_id,
                   admin_chat_id=excluded.admin_chat_id,
                   admin_message_id=excluded.admin_message_id,
                   updated_at=excluded.updated_at""",
            (
                int(payout_id), int(user_chat_id), int(user_message_id),
                int(admin_chat_id) if admin_chat_id else None,
                int(admin_message_id) if admin_message_id else None,
                int(time.time()),
            ),
        )
        await db.commit()


async def get_payout_message_refs(payout_id: int) -> dict | None:
    """Return user/admin message IDs without touching the payout's private details."""
    async with aiosqlite.connect(database.DB_FILE, timeout=30) as db:
        await _ensure_tables(db)
        row = await (await db.execute(
            """SELECT user_chat_id, user_message_id, admin_chat_id, admin_message_id
               FROM referral_payout_messages WHERE payout_id=?""",
            (int(payout_id),),
        )).fetchone()
    if not row:
        return None
    return {
        "user_chat_id": int(row[0]),
        "user_message_id": int(row[1]),
        "admin_chat_id": int(row[2]) if row[2] is not None else None,
        "admin_message_id": int(row[3]) if row[3] is not None else None,
    }


async def mark_payout_paid(payout_id: int) -> dict | None:
    async with aiosqlite.connect(database.DB_FILE, timeout=30) as db:
        await db.execute("BEGIN IMMEDIATE")
        await _ensure_tables(db)
        cursor = await db.execute(
            "UPDATE referral_payouts SET status='completed', processed=? "
            "WHERE id=? AND status='pending'",
            (int(time.time()), int(payout_id)),
        )
        if cursor.rowcount != 1:
            await db.rollback()
            return None
        await db.execute("DELETE FROM referral_payout_details WHERE payout_id=?", (int(payout_id),))
        await db.commit()
    return await get_payout_request(payout_id)


async def cancel_payout_request(payout_id: int) -> dict | None:
    async with aiosqlite.connect(database.DB_FILE, timeout=30) as db:
        await db.execute("BEGIN IMMEDIATE")
        await _ensure_tables(db)
        row = await (await db.execute(
            "SELECT user_id, amount FROM referral_payouts WHERE id=? AND status='pending'",
            (int(payout_id),),
        )).fetchone()
        if not row:
            await db.rollback()
            return None
        user_id, amount = int(row[0]), int(row[1])
        cursor = await db.execute(
            "UPDATE referral_payouts SET status='cancelled', processed=? "
            "WHERE id=? AND status='pending'",
            (int(time.time()), int(payout_id)),
        )
        if cursor.rowcount != 1:
            await db.rollback()
            return None
        await db.execute(
            "UPDATE referral_balance SET balance=balance+? WHERE user_id=?",
            (amount, user_id),
        )
        await db.execute("DELETE FROM referral_payout_details WHERE payout_id=?", (int(payout_id),))
        await db.commit()
    return await get_payout_request(payout_id)
