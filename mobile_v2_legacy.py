"""Additive mobile V2 adapter for the legacy ByMeVPN API runtime.

This module is intentionally separate from the Telegram payment flow. Payment
creation stays disabled until the legacy webhook calls both validation/finalize
hooks and MOBILE_V2_WEBHOOK_GUARD_ENABLED is explicitly enabled.
"""
from __future__ import annotations

import hashlib
import base64
import os
import re
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel

from constants import get_price_for_months


CATALOG = {
    f"{period}_d{devices}": {
        "plan_code": f"{period}_d{devices}",
        "months": months,
        "devices": devices,
        "days": days,
        "price_rub": get_price_for_months(months, devices)[0],
    }
    for period, months, days in (("1m", 1, 30), ("3m", 3, 90), ("6m", 6, 180), ("12m", 12, 360))
    for devices in (2, 5, 10)
}


class CreateOrder(BaseModel):
    plan_code: str
    request_id: str
    provider: str = "yookassa"

    class Config:
        extra = "forbid"


class CreateWhitelistOrder(BaseModel):
    package_gb: int
    request_id: str
    provider: str = "yookassa"

    class Config:
        extra = "forbid"

class CreatePaidTrial(BaseModel):
    request_id: str
    provider: str = "yookassa"
    auto_renew_consent: bool = False

    class Config:
        extra = "forbid"


def _runtime():
    import database
    import config
    return database, config


async def current_user_id(authorization: Optional[str] = Header(default=None)) -> int:
    # Deferred import avoids a cycle when the legacy api_router includes this
    # router at the bottom of the module. Forward FastAPI's parsed header value;
    # calling the dependency with no argument passes the Header marker itself.
    from api_router import get_current_user_id
    return await get_current_user_id(authorization)


async def _db():
    import aiosqlite
    database, _ = _runtime()
    # Dedicated connections keep the multi-statement reservation transaction
    # isolated from Telegram's long-lived shared aiosqlite connection.
    db = await aiosqlite.connect(database.DB_FILE, timeout=15)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA busy_timeout=15000")
    await db.execute("""
        CREATE TABLE IF NOT EXISTS mobile_v2_orders (
            user_id INTEGER NOT NULL,
            request_id TEXT NOT NULL,
            plan_code TEXT NOT NULL,
            provider TEXT NOT NULL,
            amount_rub INTEGER NOT NULL,
            days INTEGER NOT NULL,
            devices INTEGER NOT NULL,
            payment_id TEXT,
            payment_url TEXT,
            provider_payload TEXT,
            state TEXT NOT NULL DEFAULT 'creating',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY(user_id, request_id),
            UNIQUE(provider, payment_id)
        )
    """)
    await db.execute("CREATE INDEX IF NOT EXISTS idx_mobile_v2_orders_invoice ON mobile_v2_orders(provider, payment_id)")
    await db.commit()
    return db


def _catalog_response(devices: int = 2) -> dict[str, Any]:
    payment_enabled = os.getenv("MOBILE_V2_WEBHOOK_GUARD_ENABLED") == "1"
    labels = {"1m": ("month", "1 месяц", False),
              "3m": ("quarter", "3 месяца", True),
              "6m": ("half_year", "6 месяцев", False),
              "12m": ("year", "12 месяцев", False)}
    base_month_price = CATALOG["1m_d2"]["price_rub"] if devices == 2 else CATALOG[f"1m_d{devices}"]["price_rub"]
    plans = []
    for period, (desktop_code, name, popular) in labels.items():
        options = [{"plan_code": f"{period}_d{d}", "devices": d,
                    "price_rub": CATALOG[f"{period}_d{d}"]["price_rub"],
                    "days": CATALOG[f"{period}_d{d}"]["days"]} for d in (2, 5, 10)]
        selected = next(option for option in options if option["devices"] == devices)
        months = CATALOG[selected["plan_code"]]["months"]
        discount = round(100 * (1 - selected["price_rub"] / (base_month_price * months)))
        plans.append({"code": selected["plan_code"], "desktop_code": desktop_code,
                      "name": name, "price": f"{selected['price_rub']} ₽",
                      "price_rub": selected["price_rub"], "days": selected["days"],
                      "devices": devices, "device_options": options,
                      "discount_percent": discount, "is_popular": popular,
                      "purchase_enabled": payment_enabled})
    return {"trial": {"available": payment_enabled, "code": "paid_trial",
                       "name": "7 дней за 10 ₽", "price": "10 ₽",
                       "price_rub": 10, "days": 7, "devices": 2,
                       "renewal": "119 ₽ за 30 дней через ЮKassa",
                       "checkout": "native",
                        "providers": ["yookassa"]},
            "plans": plans, "payment_enabled": payment_enabled,
            "purchase_enabled": payment_enabled}


def create_router() -> APIRouter:
    router = APIRouter()

    @router.get("/plans")
    async def plans(devices: int = 2):
        if devices not in (2, 5, 10):
            raise HTTPException(422, "Недопустимое количество устройств")
        return _catalog_response(devices)

    @router.post("/payment/create")
    async def create_payment(req: CreateOrder, user_id: int = Depends(current_user_id)):
        if os.getenv("MOBILE_V2_WEBHOOK_GUARD_ENABLED") != "1":
            raise HTTPException(503, "Мобильная оплата временно недоступна")
        plan = CATALOG.get(req.plan_code)
        if not plan or req.provider not in ("yookassa", "crypto"):
            raise HTTPException(400, "Неизвестный тариф или способ оплаты")
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", req.request_id or ""):
            raise HTTPException(422, "Некорректный request_id")

        db = await _db()
        now = int(time.time())
        order_hash = hashlib.sha256(f"{user_id}:{req.request_id}".encode()).hexdigest()[:24]
        payload = "bmv2_" + order_hash if req.provider == "crypto" else order_hash
        # BEGIN IMMEDIATE serializes competing request_id reservations across
        # connections. Unique(user_id, request_id) is the final idempotency guard.
        await db.execute("BEGIN IMMEDIATE")
        try:
            inserted = await db.execute(
                "INSERT OR IGNORE INTO mobile_v2_orders"
                "(user_id,request_id,plan_code,provider,amount_rub,days,devices,provider_payload,state,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,'creating',?,?)",
                (user_id, req.request_id, req.plan_code, req.provider, plan["price_rub"],
                 plan["days"], plan["devices"], payload, now, now),
            )
            cur = await db.execute(
                "SELECT plan_code,provider,payment_id,payment_url,state FROM mobile_v2_orders WHERE user_id=? AND request_id=?",
                (user_id, req.request_id),
            )
            row = await cur.fetchone()
            if not row or row[0] != req.plan_code or row[1] != req.provider:
                await db.rollback()
                await db.close()
                raise HTTPException(409, "request_id уже использован для другого заказа")
            if row[2] and row[3]:
                await db.commit()
                await db.close()
                return {"payment_url": row[3], "invoice_id": row[2], "provider": req.provider,
                        "request_id": req.request_id}
            retry_existing = not inserted.rowcount
            await db.commit()
        except HTTPException:
            raise
        except Exception:
            await db.rollback()
            await db.close()
            raise
        await db.close()

        database, config = _runtime()
        description = f"ByMeVPN — {plan['days']} дней, {plan['devices']} устройства"
        if req.provider == "yookassa":
            # Stable YooKassa idempotency key safely reconciles ambiguous retries.
            result = await _create_yookassa(
                config, plan, user_id, description, order_hash,
                return_url=f"bymevpn://payment?plan={req.plan_code}&days={plan['days']}",
            )
            if not result or not result.get("id") or not result.get("url"):
                raise HTTPException(502, "Провайдер не подтвердил создание счёта")
            invoice_id, payment_url = str(result["id"]), str(result["url"])
        else:
            if retry_existing:
                from payments import find_crypto_invoice_by_payload
                scan_complete, found = await find_crypto_invoice_by_payload(payload)
                if not scan_complete:
                    raise HTTPException(503, "Проверяем создание счёта; попробуйте позже")
                if found:
                    found_url = (found.get("bot_invoice_url") or found.get("web_app_invoice_url")
                                 or found.get("pay_url"))
                    found_id = found.get("invoice_id")
                    if not found_url or found_id is None:
                        raise HTTPException(503, "Найденный счёт пока недоступен; попробуйте позже")
                    result = (str(found_url), str(found_id))
                else:
                    result = await _create_crypto(config, plan, description, payload)
            else:
                result = await _create_crypto(config, plan, description, payload)
            if not result or len(result) != 2:
                raise HTTPException(502, "Провайдер не подтвердил создание счёта")
            payment_url, invoice_id = str(result[0]), str(result[1])

        db = await _db()
        await db.execute(
            "UPDATE mobile_v2_orders SET payment_id=?,payment_url=?,provider_payload=?,"
            "state=CASE WHEN state='fulfilled' THEN state ELSE 'pending' END,updated_at=? "
            "WHERE user_id=? AND request_id=? AND plan_code=? AND provider=?",
            (invoice_id, payment_url, payload, int(time.time()), user_id, req.request_id, req.plan_code, req.provider),
        )
        cur = await db.execute(
            "SELECT state FROM mobile_v2_orders WHERE user_id=? AND request_id=?",
            (user_id, req.request_id),
        )
        state_row = await cur.fetchone()
        order_fulfilled = bool(state_row and state_row[0] == "fulfilled")
        await db.commit()
        await db.close()
        if req.provider == "yookassa" and order_fulfilled:
            # A very fast verified webhook can fulfill the order before the
            # provider response is persisted here. Do not recreate the legacy
            # pending row after the webhook has already removed it.
            await database.delete_yookassa_pending(invoice_id)
        elif req.provider == "yookassa":
            await database.add_yookassa_pending(invoice_id, user_id, plan["days"], plan["devices"], plan["price_rub"])
            # Close the remaining race where the webhook fulfills immediately
            # after the first read but before the legacy pending row is added.
            db = await _db()
            try:
                cur = await db.execute(
                    "SELECT state FROM mobile_v2_orders WHERE user_id=? AND request_id=?",
                    (user_id, req.request_id),
                )
                latest_state = await cur.fetchone()
            finally:
                await db.close()
            if latest_state and latest_state[0] == "fulfilled":
                await database.delete_yookassa_pending(invoice_id)
        else:
            await database.add_crypto_pending(invoice_id, user_id, plan["days"], plan["devices"], plan["price_rub"])
        return {"payment_url": payment_url, "invoice_id": invoice_id,
                "provider": req.provider, "request_id": req.request_id}

    @router.post("/trial/payment/create")
    async def create_paid_trial_payment(
        req: CreatePaidTrial,
        user_id: int = Depends(current_user_id),
    ):
        if os.getenv("MOBILE_V2_WEBHOOK_GUARD_ENABLED") != "1":
            raise HTTPException(503, "Мобильная оплата временно недоступна")
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", req.request_id or ""):
            raise HTTPException(400, "Создайте новый запрос на оплату")
        if req.provider != "yookassa":
            raise HTTPException(400, "В приложении доступна прямая оплата через ЮKassa")
        if not req.auto_renew_consent:
            raise HTTPException(400, "Подтвердите автопродление 119 ₽ за 30 дней")

        database, _ = _runtime()
        try:
            if await database.is_account_tombstoned(user_id):
                raise HTTPException(403, "Аккаунт закрыт")
            reservation = await database.get_trial_claim_reservation(user_id)
            if not reservation:
                claim_id = await database.reserve_trial_claim(user_id)
                if not claim_id:
                    raise HTTPException(409, "Пробный тариф уже использован или оформляется")
                reservation = await database.get_trial_claim_reservation(user_id)
            claim_id = str((reservation or {}).get("claim_id") or "")
            if not claim_id:
                raise HTTPException(503, "Не удалось подтвердить оформление пробного тарифа")

            checkout = await database.begin_trial_claim_checkout(user_id, claim_id, req.provider)
            if not checkout:
                raise HTTPException(409, "Не удалось начать оформление пробного тарифа")
            if not checkout.get("newly_created"):
                if str(checkout.get("provider") or "") != req.provider:
                    raise HTTPException(409, "Пробный заказ уже привязан к другому способу оплаты")
                if (
                    checkout.get("status") == "ready"
                    and str(checkout.get("payment_url") or "").startswith("https://")
                    and str(checkout.get("provider_payment_id") or "").strip()
                ):
                    return {
                        "payment_url": str(checkout["payment_url"]),
                        "invoice_id": str(checkout["provider_payment_id"]),
                        "provider": req.provider,
                        "claim_id": claim_id,
                        "status": "pending",
                        "auto_renew": bool(checkout.get("auto_renew")),
                    }
                raise HTTPException(
                    409,
                    "Счёт уже создаётся или требует сверки. Не оплачивайте повторно; обратитесь в поддержку.",
                )

            from handlers.buy import _create_yookassa_checkout_link
            params = {
                "price_rub": 10,
                "days": 7,
                "months": 1,
                "devices": 2,
                "promo_code": "",
                "renew_key_id": None,
                "autorenew_enabled": True,
                "paid_trial": True,
                "trial_claim_id": claim_id,
                "return_url": "bymevpn://payment?plan=paid_trial&days=7",
            }
            payment_url, recurring, invoice_id = await _create_yookassa_checkout_link(user_id, params)
            if not payment_url or not str(payment_url).startswith("https://") or not invoice_id:
                raise HTTPException(503, "Не удалось создать счёт. Не оплачивайте повторно; попробуйте позже")
            if not await database.finish_trial_claim_checkout(
                user_id,
                claim_id,
                req.provider,
                payment_url,
                provider_payment_id=invoice_id,
                auto_renew=bool(recurring),
            ):
                raise HTTPException(503, "Не удалось сохранить платёж. Обратитесь в поддержку")
            return {
                "payment_url": payment_url,
                "invoice_id": invoice_id,
                "provider": req.provider,
                "claim_id": claim_id,
                "status": "pending",
                "auto_renew": bool(recurring),
            }
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(503, "Не удалось создать счёт. Не оплачивайте повторно; попробуйте позже") from None

    @router.get("/whitelist/packages")
    async def whitelist_packages_catalog():
        from whitelist_packages import PACKAGE_PRICES_RUB
        return {
            "purchase_enabled": True,
            "packages": [
                {"package_gb": gb, "price_rub": price}
                for gb, price in sorted(PACKAGE_PRICES_RUB.items())
            ],
        }

    @router.post("/whitelist/payment/create")
    async def create_whitelist_payment(
        req: CreateWhitelistOrder,
        user_id: int = Depends(current_user_id),
    ):
        import database

        if req.package_gb not in (10, 20, 50, 100):
            raise HTTPException(400, "Неизвестный пакет трафика")
        if req.provider != "yookassa":
            raise HTTPException(400, "В приложении доступна прямая оплата через ЮKassa")
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", req.request_id or ""):
            raise HTTPException(422, "Некорректный request_id")

        try:
            if await database.is_account_tombstoned(user_id):
                raise HTTPException(403, "Аккаунт закрыт")
            if not await database.has_active_subscription(user_id):
                raise HTTPException(403, "Для покупки пакета нужна активная основная подписка")
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(503, "Не удалось проверить подписку. Попробуйте позже") from None

        order_ref = hashlib.sha256(
            f"bymevpn-mobile-whitelist:{user_id}:{req.package_gb}:{req.provider}:{req.request_id}".encode()
        ).hexdigest()[:32]
        try:
            from whitelist_packages import create_checkout_invoice
            order = await create_checkout_invoice(
                None,
                user_id,
                req.package_gb,
                req.provider,
                order_ref,
                return_url=f"bymevpn://whitelist-payment?order_id={order_ref}",
            )
        except ValueError as exc:
            raise HTTPException(409, "Этот заказ уже нельзя оплатить. Создайте новый запрос") from exc
        except Exception as exc:
            raise HTTPException(503, "Не удалось создать счёт. Повторите попытку позже") from None

        if not order or not str(order.get("payment_url") or "").startswith("https://"):
            raise HTTPException(503, "Провайдер не вернул ссылку на оплату")
        return {
            "order_id": order_ref,
            "invoice_id": str(order.get("provider_payment_id") or ""),
            "payment_url": str(order["payment_url"]),
            "provider": req.provider,
            "package_gb": req.package_gb,
            "price_rub": int(order.get("amount_rub") or 0),
            "status": str(order.get("status") or "pending"),
        }

    @router.get("/whitelist/payment/check")
    async def check_whitelist_payment(
        order_id: str,
        user_id: int = Depends(current_user_id),
    ):
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", order_id or ""):
            raise HTTPException(400, "Некорректный номер заказа")
        from whitelist_packages import get_order
        order = await get_order(order_id)
        if not order or int(order.get("user_id") or 0) != user_id:
            raise HTTPException(404, "Заказ не найден")
        return {
            "status": str(order.get("status") or "pending"),
            "package_gb": int(order.get("package_gb") or 0),
            "price_rub": int(order.get("amount_rub") or 0),
            "subscription_url": order.get("subscription_url") if order.get("status") == "fulfilled" else None,
        }

    @router.get("/payment/check")
    async def check_payment(request: Request, invoice_id: str, provider: str,
                            user_id: int = Depends(current_user_id)):
        if provider not in ("yookassa", "crypto") or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", invoice_id):
            raise HTTPException(400, "Некорректный счёт")
        db = await _db()
        cur = await db.execute("SELECT state FROM mobile_v2_orders WHERE provider=? AND payment_id=? AND user_id=?",
                               (provider, invoice_id, user_id))
        row = await cur.fetchone()
        await db.close()
        if not row:
            raise HTTPException(404, "Счёт не найден")
        # A provider-side paid status does not activate access. The webhook hook
        # marks this order fulfilled only after the existing delivery succeeds.
        active = row[0] == "fulfilled"
        return {"status": "succeeded" if active else "pending", "is_active": active,
                "subscription": None, "invoice_id": invoice_id, "provider": provider}

    return router


async def _create_yookassa(
    config,
    plan: dict,
    user_id: int,
    description: str,
    order_hash: str,
    *,
    return_url: str,
):
    """Use YooKassa's stable idempotency key without changing Telegram callers."""
    import httpx
    shop_id = getattr(config, "YOOKASSA_SHOP_ID", "")
    secret = getattr(config, "YOOKASSA_SECRET_KEY", "")
    if not shop_id or not secret:
        return None
    auth = base64.b64encode(f"{shop_id}:{secret}".encode()).decode()
    body = {"amount": {"value": f"{plan['price_rub']}.00", "currency": "RUB"},
            "confirmation": {"type": "redirect", "return_url": return_url},
            "capture": True, "description": description,
            "metadata": {"user_id": str(user_id), "days": str(plan["days"]),
                         "devices": str(plan["devices"]), "months": str(plan["months"]),
                         "amount_rub": str(plan["price_rub"]), "mobile_v2": "1",
                         "plan_code": plan["plan_code"], "mobile_order": order_hash}}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                "https://api.yookassa.ru/v3/payments", json=body,
                headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json",
                         "Idempotence-Key": f"mobile-v2-{order_hash}"})
            response.raise_for_status()
            result = response.json()
            url = (result.get("confirmation") or {}).get("confirmation_url")
            if not result.get("id") or not url:
                return None
            return {"id": str(result["id"]), "url": str(url)}
    except Exception:
        return None


async def _create_crypto(config, plan: dict, description: str, opaque_payload: str):
    """Create a Crypto Pay invoice tagged with an opaque, non-user payload."""
    import httpx
    token = getattr(config, "CRYPTO_BOT_TOKEN", "")
    if not token:
        return None
    body = {"currency_type": "fiat", "fiat": "RUB", "amount": str(plan["price_rub"]),
            "accepted_assets": "USDT,TON,BTC", "description": description,
            "paid_btn_name": "openBot", "paid_btn_url": "https://t.me/ByMeVPNbot",
            "expires_in": 3600, "hidden_message": "Оплата подписки ByMeVPN",
            "payload": opaque_payload}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post("https://pay.crypt.bot/api/createInvoice", json=body,
                                         headers={"Crypto-Pay-API-Token": token})
            response.raise_for_status()
            result = (response.json().get("result") or {})
            url = result.get("bot_invoice_url") or result.get("web_app_invoice_url") or result.get("pay_url")
            invoice_id = result.get("invoice_id")
            return (str(url), str(invoice_id)) if url and invoice_id is not None else None
    except Exception:
        return None


async def validate_yookassa_mobile_payment(payment: dict) -> bool:
    """Call before legacy YooKassa fulfillment; non-mobile payments pass through."""
    metadata = payment.get("metadata") or {}
    invoice = str(payment.get("id") or "")
    db = await _db()
    try:
        cur = await db.execute("SELECT user_id,plan_code,amount_rub,days,devices,state,payment_id,provider_payload,request_id FROM mobile_v2_orders WHERE provider='yookassa' AND payment_id=?", (invoice,))
        row = await cur.fetchone()
        if not row:
            if metadata.get("mobile_v2") != "1":
                return True
            cur = await db.execute("SELECT user_id,plan_code,amount_rub,days,devices,state,payment_id,provider_payload,request_id FROM mobile_v2_orders WHERE provider='yookassa' AND provider_payload=?", (str(metadata.get("mobile_order") or ""),))
            row = await cur.fetchone()
        if not row or metadata.get("mobile_v2") != "1" or payment.get("status") != "succeeded":
            return False
        if row[6] not in (None, invoice) or row[5] not in ("creating", "pending", "fulfilled"):
            return False
        plan = CATALOG.get(row[1])
        amount = Decimal(str((payment.get("amount") or {}).get("value", "0")))
        valid = bool(plan and metadata.get("mobile_order") == row[7] == hashlib.sha256(
            f"{row[0]}:{row[8]}".encode()
        ).hexdigest()[:24] and int(metadata.get("user_id", -1)) == row[0]
            and int(metadata.get("days", -1)) == row[3]
            and int(metadata.get("devices", -1)) == row[4]
            and metadata.get("plan_code") == row[1]
            and int(metadata.get("months", -1)) == plan["months"]
            # Days and amount are the durable values captured when this invoice
            # was created. Do not reject an existing invoice after catalog changes.
            and plan["devices"] == row[4]
            and amount.is_finite() and amount == Decimal(row[2])
            and (payment.get("amount") or {}).get("currency") == "RUB")
        if valid and row[6] is None:
            linked = await db.execute("UPDATE mobile_v2_orders SET payment_id=?,state='pending',updated_at=? WHERE provider='yookassa' AND user_id=? AND request_id=? AND payment_id IS NULL", (invoice, int(time.time()), row[0], row[8]))
            if linked.rowcount != 1:
                cur = await db.execute("SELECT payment_id FROM mobile_v2_orders WHERE provider='yookassa' AND user_id=? AND request_id=?", (row[0], row[8]))
                current = await cur.fetchone()
                if not current or current[0] != invoice:
                    return False
            await db.commit()
        return valid
    except (TypeError, ValueError, InvalidOperation):
        return False
    finally:
        await db.close()


async def validate_crypto_mobile_invoice(invoice: dict) -> bool:
    """Call before legacy Crypto Pay fulfillment; non-mobile invoices pass through."""
    payload = str(invoice.get("payload") or "")
    invoice_id = str(invoice.get("invoice_id") or "")
    db = await _db()
    try:
        cur = await db.execute("SELECT request_id,user_id,plan_code,amount_rub,days,devices,state,payment_id,provider_payload FROM mobile_v2_orders WHERE provider='crypto' AND payment_id=?", (invoice_id,))
        row = await cur.fetchone()
        if not row:
            if not payload.startswith("bmv2_"):
                return True
            cur = await db.execute("SELECT request_id,user_id,plan_code,amount_rub,days,devices,state,payment_id,provider_payload FROM mobile_v2_orders WHERE provider='crypto' AND provider_payload=?", (payload,))
            row = await cur.fetchone()
        if not row or not payload.startswith("bmv2_"):
            return False
        if row[7] not in (None, invoice_id) or row[8] != payload or row[6] not in ("creating", "pending", "fulfilled"):
            return False
        plan = CATALOG.get(row[2])
        amount = Decimal(str(invoice.get("amount", "0")))
        valid = bool(plan and payload == "bmv2_" + hashlib.sha256(f"{row[1]}:{row[0]}".encode()).hexdigest()[:24]
                    and plan["devices"] == row[5] and amount.is_finite() and amount == Decimal(row[3])
                    and invoice.get("status") == "paid" and invoice.get("currency_type") == "fiat"
                    and invoice.get("fiat") == "RUB")
        if valid and row[7] is None:
            linked = await db.execute("UPDATE mobile_v2_orders SET payment_id=?,state='pending',updated_at=? WHERE provider='crypto' AND user_id=? AND request_id=? AND payment_id IS NULL", (invoice_id, int(time.time()), row[1], row[0]))
            if linked.rowcount != 1:
                cur = await db.execute("SELECT payment_id FROM mobile_v2_orders WHERE provider='crypto' AND user_id=? AND request_id=?", (row[1], row[0]))
                current = await cur.fetchone()
                if not current or str(current[0]) != invoice_id:
                    return False
            await db.commit()
            database, _ = _runtime()
            await database.add_crypto_pending(invoice_id, row[1], row[4], row[5], row[3], payload)
        return valid
    except (TypeError, ValueError, InvalidOperation):
        return False
    finally:
        await db.close()


async def mark_mobile_order_fulfilled(provider: str, invoice_id: str) -> bool:
    db = await _db()
    try:
        cur = await db.execute(
            "UPDATE mobile_v2_orders SET state='fulfilled',updated_at=? "
            "WHERE provider=? AND payment_id=? AND state IN ('pending','fulfilled')",
            (int(time.time()), provider, str(invoice_id)),
        )
        await db.commit()
        return cur.rowcount == 1
    finally:
        await db.close()
