"""Paid white-list data packages, isolated from the regular VPN subscription."""

from __future__ import annotations

import time

from database import get_db, _db_semaphore

PACKAGE_PRICES_RUB = {10: 39, 20: 69, 50: 139, 100: 249}
WHITELIST_INBOUND_ID = 117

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
    fulfilled_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_whitelist_orders_user
    ON whitelist_package_orders(user_id, created_at);
"""


async def _ensure_schema(db) -> None:
    await db.executescript(_SCHEMA)


async def create_order(payment_id: str, user_id: int, package_gb: int, amount_rub: int) -> bool:
    """Persist the exact provider invoice before exposing its payment URL."""
    payment_id = str(payment_id or "").strip()
    user_id, package_gb, amount_rub = int(user_id), int(package_gb), int(amount_rub)
    if (
        not payment_id or len(payment_id) > 128 or user_id <= 0
        or package_gb not in PACKAGE_PRICES_RUB
        or PACKAGE_PRICES_RUB[package_gb] != amount_rub
    ):
        return False

    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        await db.execute("BEGIN IMMEDIATE")
        row = await (await db.execute(
            "SELECT user_id,package_gb,amount_rub FROM whitelist_package_orders WHERE payment_id=?",
            (payment_id,),
        )).fetchone()
        if row:
            await db.commit()
            return tuple(map(int, row)) == (user_id, package_gb, amount_rub)
        await db.execute(
            "INSERT INTO whitelist_package_orders "
            "(payment_id,user_id,package_gb,amount_rub,created_at) VALUES(?,?,?,?,?)",
            (payment_id, user_id, package_gb, amount_rub, int(time.time())),
        )
        await db.commit()
        return True


async def get_order(payment_id: str) -> dict | None:
    payment_id = str(payment_id or "").strip()
    if not payment_id or len(payment_id) > 128:
        return None
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        row = await (await db.execute(
            "SELECT payment_id,user_id,package_gb,amount_rub,status,panel_email,"
            "subscription_url,created_at,fulfilled_at "
            "FROM whitelist_package_orders WHERE payment_id=?",
            (payment_id,),
        )).fetchone()
    if not row:
        return None
    keys = (
        "payment_id", "user_id", "package_gb", "amount_rub", "status",
        "panel_email", "subscription_url", "created_at", "fulfilled_at",
    )
    return dict(zip(keys, row))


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
