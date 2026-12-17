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


async def get_latest_order_for_user(user_id: int) -> dict | None:
    """Return the newest white-list package order owned by one customer."""
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        row = await (await db.execute(
            "SELECT payment_id,user_id,package_gb,amount_rub,status,panel_email,"
            "subscription_url,created_at,fulfilled_at "
            "FROM whitelist_package_orders WHERE user_id=? "
            "ORDER BY created_at DESC LIMIT 1",
            (int(user_id),),
        )).fetchone()
    if not row:
        return None
    keys = (
        "payment_id", "user_id", "package_gb", "amount_rub", "status",
        "panel_email", "subscription_url", "created_at", "fulfilled_at",
    )
    return dict(zip(keys, row))


async def _notify_whitelist_admin(bot, text: str) -> None:
    from config import ADMIN_IDS
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            pass


async def process_whitelist_payment(bot, payment_id: str, payment: dict) -> bool:
    """Fulfil one verified YooKassa white-list data package idempotently.

    The provider invoice must match the durable order ledger and pending
    checkout before the isolated inbound-117 profile is created. A successful
    panel readback is committed to the ledger before the customer receives the
    subscription link; ambiguous outcomes require manual reconciliation.
    """
    import logging
    from decimal import Decimal, InvalidOperation
    from database import (
        delete_yookassa_pending, get_payment_by_id, get_yookassa_pending,
        is_account_tombstoned, mark_yookassa_processed,
        record_payment_idempotent, release_delivery_lease,
        try_acquire_delivery_lease, update_payment_status,
    )

    logger = logging.getLogger(__name__)
    payment_id = str(payment_id or "").strip()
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

    def _provider_confirmed() -> bool:
        try:
            amount_data = payment.get("amount") or {}
            value = Decimal(str(amount_data.get("value")))
            return (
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
            return False

    if order["status"] == "fulfilled":
        if not _provider_confirmed() or not order.get("panel_email") or not order.get("subscription_url"):
            return False
        from database import get_db
        db = await get_db()
        receipt = await (await db.execute(
            "SELECT user_id,amount,currency,status FROM payments "
            "WHERE provider=? AND provider_payment_id=?",
            ("yookassa", payment_id),
        )).fetchone()
        if not (
            receipt and int(receipt[0]) == user_id and int(receipt[1]) == amount
            and receipt[2] == "RUB" and receipt[3] == "success"
        ):
            return False
        try:
            await mark_yookassa_processed(payment_id)
            await delete_yookassa_pending(payment_id)
        except Exception:
            logger.exception("Whitelist replay receipt cleanup failed for %s", payment_id)
        return True

    pending = await get_yookassa_pending(payment_id)
    try:
        raw_pending_amount = (pending or {}).get("amount_rub")
        raw_pending_days = (pending or {}).get("days")
        pending_amount = int(raw_pending_amount) if raw_pending_amount is not None else -1
        pending_days = int(raw_pending_days) if raw_pending_days is not None else -1
    except (TypeError, ValueError):
        pending_amount, pending_days = -1, -1
    if not (
        _provider_confirmed()
        and isinstance(pending, dict)
        and int(pending.get("user_id") or 0) == user_id
        and pending_days == 0
        and pending_amount == amount
        and str(metadata.get("days") or "") == "0"
        and str(metadata.get("devices") or "") == "2"
        and str(metadata.get("months") or "") == "1"
    ):
        logger.error("Provider white-list payment %s mismatches persisted order", payment_id)
        await mark_reconciliation_required(payment_id)
        await _notify_whitelist_admin(
            bot,
            f"Оплаченный счёт белых списков {payment_id} не совпал с заказом "
            f"пользователя {user_id}. Нужна ручная сверка.",
        )
        return False

    import secrets
    token = secrets.token_urlsafe(24)
    if not await try_acquire_delivery_lease(user_id, token, ttl_seconds=300):
        logger.warning("White-list package blocked by account lease: user=%s", user_id)
        return False
    ledger_id = None
    try:
        if await is_account_tombstoned(user_id):
            raise RuntimeError("account was deleted before white-list fulfillment")
        is_new, ledger_id = await record_payment_idempotent(
            user_id=user_id, amount=amount, currency="RUB",
            method="whitelist_package", days=0, payload=payment_id,
            status="processing", tariff=f"Белые списки {package_gb} ГБ",
            devices=2, provider="yookassa", provider_payment_id=payment_id,
        )
        if not ledger_id:
            raise RuntimeError("payment ledger id unavailable")
        previous = await get_payment_by_id(ledger_id)
        if not is_new:
            if previous and previous.get("status") == "success":
                await update_payment_status(ledger_id, "recovery_required")
                await _notify_whitelist_admin(
                    bot,
                    f"Платёж {payment_id}: success в журнале, но заказ белых списков "
                    f"ещё не выполнен; нужна сверка.",
                )
                return False
            if not previous or previous.get("status") != "failed":
                if previous and previous.get("status") == "processing":
                    await update_payment_status(ledger_id, "recovery_required")
                    await mark_reconciliation_required(payment_id)
                    await _notify_whitelist_admin(
                        bot,
                        f"Платёж {payment_id}: прерванная выдача белых списков "
                        f"пользователю {user_id}. Нужна ручная сверка.",
                    )
                return False
            await update_payment_status(ledger_id, "processing")

        if order["status"] not in ("pending", "reconciliation_required"):
            raise RuntimeError("order is not fulfillable")

        from xui_client import create_xui_data_package
        package = await create_xui_data_package(user_id, payment_id, package_gb)
        if not isinstance(package, dict):
            raise RuntimeError("panel did not confirm white-list package")
        email = str(package.get("email") or "")
        subscription_url = str(package.get("subscription_url") or "")
        if (
            not email.startswith(f"wl_{user_id}_")
            or not subscription_url.startswith("https://")
            or int(package.get("inbound_id") or 0) != WHITELIST_INBOUND_ID
            or int(package.get("data_limit_gb") or 0) != package_gb
        ):
            raise RuntimeError("white-list panel readback mismatch")
        if not await mark_fulfilled(payment_id, email, subscription_url):
            raise RuntimeError("white-list ledger completion not confirmed")
        await update_payment_status(ledger_id, "success")

        try:
            await mark_yookassa_processed(payment_id)
            await delete_yookassa_pending(payment_id)
        except Exception:
            logger.exception("White-list package paid, but receipt cleanup failed")

        from aiogram.types import InlineKeyboardMarkup
        from bot_style import themed_button as InlineKeyboardButton
        from keyboards import support_url
        try:
            await bot.send_message(
                user_id,
                f"<b>Белые списки · {package_gb} ГБ активированы</b>\n\n"
                f"Пакет доступен отдельным профилем «Белые списки» в вашей подписке. "
                f"Лимит трафика: <b>{package_gb} ГБ</b>.\n\n"
                "Откройте профиль по кнопке ниже и обновите подписку в приложении, "
                "если новый профиль ещё не появился.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(
                        text="Открыть профиль белых списков", url=subscription_url,
                        style="primary", icon_custom_emoji_id="5877465816030515018",
                    )],
                    [InlineKeyboardButton(text="Моя подписка", callback_data="my_keys")],
                    [InlineKeyboardButton(text="Поддержка", url=support_url("connection"))],
                ]),
            )
        except Exception:
            logger.warning("White-list package confirmation was not delivered to user %s", user_id)
        return True
    except Exception:
        logger.exception("Paid white-list package requires reconciliation: user=%s", user_id)
        if ledger_id:
            try:
                await update_payment_status(ledger_id, "recovery_required")
            except Exception:
                pass
        try:
            await mark_reconciliation_required(payment_id)
        except Exception:
            pass
        await _notify_whitelist_admin(
            bot,
            f"Оплаченный счёт белых списков {payment_id}, пользователь {user_id}, "
            f"пакет {package_gb} ГБ: сверить панель, списание и журнал платежей.",
        )
        try:
            await bot.send_message(
                user_id,
                "Оплата получена. Проверяем активацию пакета белых списков; "
                "статус появится автоматически. При необходимости можно обратиться в поддержку.",
            )
        except Exception:
            logger.warning("Could not send white-list recovery message to user %s", user_id)
        return False
    finally:
        await release_delivery_lease(user_id, token)
