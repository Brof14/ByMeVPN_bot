"""Same-origin browser session adapter for the ByMeVPN web cabinet.

The native API continues to use Bearer tokens. This router keeps those tokens
inside Secure, HttpOnly cookies for browser sessions and exposes only the
small set of account operations needed by the public cabinet.
"""
from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response

import api_router as core

router = APIRouter(prefix="/web", tags=["web-portal"])

ACCESS_COOKIE = "bymevpn_web_access"
REFRESH_COOKIE = "bymevpn_web_refresh"
COOKIE_PATH = "/api/v1/web"
# Share the session with my.<base-domain>; email verification may open on the base host.
COOKIE_DOMAIN = os.getenv("WEB_PORTAL_COOKIE_DOMAIN", "").strip().lstrip(".")
ACCESS_MAX_AGE = 30 * 24 * 60 * 60
REFRESH_MAX_AGE = 90 * 24 * 60 * 60

PLAN_ALIASES = {"month": "1m", "m3": "3m", "m6": "6m", "m12": "12m"}
GIFT_PERIODS = {"1m": 1, "3m": 3, "6m": 6, "12m": 12}
GIFT_DESIGNS = {"largo", "birthday", "thanks", "friend"}


def _site_url(path: str) -> str:
    from config import APP_PUBLIC_URL

    base = str(APP_PUBLIC_URL or "").rstrip("/")
    if not base.startswith("https://"):
        return ""
    return f"{base}{path}"


def _set_session_cookies(response: Response, tokens: dict[str, str]) -> None:
    common = {
        "path": COOKIE_PATH,
        **({"domain": COOKIE_DOMAIN} if COOKIE_DOMAIN else {}),
        "secure": True,
        "httponly": True,
        "samesite": "lax",
    }
    response.set_cookie(
        ACCESS_COOKIE, tokens["access"], max_age=ACCESS_MAX_AGE, **common,
    )
    response.set_cookie(
        REFRESH_COOKIE, tokens["refresh"], max_age=REFRESH_MAX_AGE, **common,
    )
    response.headers["Cache-Control"] = "no-store"


def _clear_session_cookies(response: Response) -> None:
    common = {
        "path": COOKIE_PATH,
        **({"domain": COOKIE_DOMAIN} if COOKIE_DOMAIN else {}),
        "secure": True,
        "httponly": True,
        "samesite": "lax",
    }
    response.delete_cookie(ACCESS_COOKIE, **common)
    response.delete_cookie(REFRESH_COOKIE, **common)
    response.headers["Cache-Control"] = "no-store"


def _assert_same_origin(request: Request) -> None:
    """Reject cross-origin browser mutations; SameSite=Lax is a second layer."""
    origin = request.headers.get("origin")
    if not origin:
        # Non-browser clients and same-origin form submissions may omit Origin.
        # The cookie is HttpOnly and SameSite=Lax; browser cross-site fetches
        # are additionally rejected by Sec-Fetch-Site below.
        fetch_site = request.headers.get("sec-fetch-site", "").casefold()
        if fetch_site in {"cross-site", "same-site"}:
            raise HTTPException(status_code=403, detail="Запрос отклонён")
        return
    from urllib.parse import urlsplit

    parsed = urlsplit(origin)
    if (
        parsed.scheme != request.url.scheme
        or parsed.scheme not in {"https", "http"}
        or parsed.hostname != request.url.hostname
        or parsed.port != request.url.port
        or parsed.username
        or parsed.password
    ):
        raise HTTPException(status_code=403, detail="Запрос отклонён")


async def get_web_user_id(request: Request, response: Response) -> int:
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    token = request.cookies.get(ACCESS_COOKIE, "")
    if not token:
        raise HTTPException(status_code=401, detail="Войдите в аккаунт")
    try:
        return await core.get_current_user_id(f"Bearer {token}")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="Не удалось проверить сессию") from None


def _safe_auth_result(result: dict, response: Response) -> dict:
    access = result.get("access") or result.get("access_token")
    refresh = result.get("refresh") or result.get("refresh_token")
    if access and refresh:
        _set_session_cookies(response, {"access": access, "refresh": refresh})
    # Never expose credentials to JavaScript.
    return {key: value for key, value in result.items()
            if key not in {"access", "refresh", "access_token", "refresh_token"}}


@router.post("/auth/login")
async def web_login(req: core.LoginRequest, request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    _assert_same_origin(request)
    result = await core.login(req, request)
    return _safe_auth_result(result, response)


@router.post("/auth/register")
async def web_register(req: core.RegisterRequest, request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    _assert_same_origin(request)
    result = await core.register(req, request)
    return _safe_auth_result(result, response)


@router.post("/auth/telegram/create-session")
async def web_create_telegram_session(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    _assert_same_origin(request)
    return await core.create_telegram_session(response, request)


@router.post("/auth/telegram/check-session")
async def web_check_telegram_session(
    req: core.TelegramSessionCheckRequest,
    request: Request,
    response: Response,
):
    _assert_same_origin(request)
    response.headers["Cache-Control"] = "no-store"
    result = await core.check_telegram_session_body(req, request, response)
    if hasattr(result, "model_dump"):
        payload = result.model_dump(exclude_none=True)
    elif hasattr(result, "dict"):
        payload = result.dict(exclude_none=True)
    else:
        payload = dict(result)
    if payload.get("status") == "authenticated":
        _set_session_cookies(response, {
            "access": payload.pop("access_token"),
            "refresh": payload.pop("refresh_token"),
        })
    return payload


@router.post("/auth/telegram/qr")
async def web_telegram_qr(
    req: core.TelegramSessionCheckRequest,
    request: Request,
    response: Response,
):
    _assert_same_origin(request)
    response.headers["Cache-Control"] = "no-store"
    await core.require_auth_quota(request, "telegram_qr_ip", limit=30, window_seconds=600)
    token = str(req.token or "")
    if not re.fullmatch(r"auth_[A-Za-z0-9_-]{32,64}", token):
        raise HTTPException(status_code=422, detail="Некорректная сессия Telegram")
    try:
        import qrcode
        from qrcode.image.svg import SvgPathImage

        qr = qrcode.QRCode(
            box_size=7,
            border=2,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
        )
        qr.add_data(f"https://t.me/ByMeVPNbot?start={token}")
        qr.make(fit=True)
        svg = qr.make_image(image_factory=SvgPathImage).to_string().decode("utf-8")
    except Exception:
        raise HTTPException(status_code=503, detail="Не удалось сформировать QR-код") from None
    return {"qr_svg": svg}


@router.post("/auth/refresh")
async def web_refresh(request: Request, response: Response):
    _assert_same_origin(request)
    refresh = request.cookies.get(REFRESH_COOKIE, "")
    if not refresh:
        _clear_session_cookies(response)
        response.status_code = 401
        return {"detail": "Сессия истекла"}
    try:
        result = await core.refresh_token(core.RefreshRequest(refresh=refresh))
    except HTTPException as exc:
        if exc.status_code == 401:
            _clear_session_cookies(response)
        response.status_code = exc.status_code
        return {"detail": exc.detail}
    access = result.get("access") or result.get("access_token")
    rotated_refresh = result.get("refresh") or result.get("refresh_token")
    if not access or not rotated_refresh:
        _clear_session_cookies(response)
        response.status_code = 503
        return {"detail": "Не удалось обновить сессию"}
    _set_session_cookies(response, {"access": access, "refresh": rotated_refresh})
    return {"status": "ok"}


@router.post("/auth/logout")
async def web_logout(
    request: Request,
    response: Response,
    user_id: int = Depends(get_web_user_id),
):
    _assert_same_origin(request)
    token = request.cookies.get(ACCESS_COOKIE, "")
    await core.logout(f"Bearer {token}", user_id)
    _clear_session_cookies(response)
    return {"status": "ok"}


@router.post("/auth/password-reset/request")
async def web_password_reset_request(req: core.EmailActionRequest, request: Request):
    _assert_same_origin(request)
    return await core.request_password_reset(req, request)


@router.post("/auth/password-reset/confirm")
async def web_password_reset_confirm(req: core.EmailResetConfirmRequest, request: Request):
    _assert_same_origin(request)
    return await core.confirm_password_reset(req, request)


@router.post("/auth/email/verify")
async def web_email_verify(
    req: core.EmailTokenRequest, request: Request, response: Response,
):
    _assert_same_origin(request)
    result = await core.complete_email_verification(req, request)
    return _safe_auth_result(result, response)


@router.get("/me")
async def web_me(user_id: int = Depends(get_web_user_id)):
    return await core.get_me(user_id)


@router.get("/profile")
async def web_profile(user_id: int = Depends(get_web_user_id)):
    """Legacy cabinet profile fields, sourced only from real account records."""
    db = await core.database.get_db()
    email = ""
    has_password = False
    for table in ("app_users", "google_accounts"):
        try:
            row = await (await db.execute(
                f"SELECT email,name FROM {table} WHERE user_id=? LIMIT 1", (user_id,),
            )).fetchone()
        except Exception:
            row = None
        if row:
            email = str(row[0] or "")
            has_password = table == "app_users"
            break
    telegram_user = await core.database.find_user_by_id(user_id)
    telegram = None
    # Email/Google accounts use random 62-bit IDs; Telegram users retain their
    # Telegram numeric ID. Do not treat every generic users row as a Telegram link.
    if telegram_user and user_id < 1_000_000_000_000:
        telegram = {
            "id": user_id,
            "username": str(telegram_user.get("username") or ""),
            "first_name": str(telegram_user.get("first_name") or telegram_user.get("full_name") or ""),
        }
    return {"email": email, "telegram": telegram, "password": has_password}


@router.get("/bootstrap")
async def web_bootstrap(
    request: Request,
    response: Response,
    user_id: int = Depends(get_web_user_id),
):
    """Build the cabinet home view from verified subscription and ledger data."""
    subscription = await core.get_subscription_status(request, response, user_id)
    payments = await core.database.get_user_payments(user_id)
    telegram_identity = user_id < 1_000_000_000_000
    referrals = await core.database.get_referral_stats_enhanced(user_id) if telegram_identity else None
    active = subscription.get("status") in {"active", "trial", "grace"}
    from constants import validate_device_limit
    max_devices = validate_device_limit(subscription.get("max_devices") or 2)
    plans = await core.get_plans(max_devices)
    seconds = max(0, int(subscription.get("seconds_remaining") or 0))
    days_left = (seconds + 86399) // 86400
    plan_code = str(subscription.get("plan_code") or "")
    period = plan_code.split("_d", 1)[0]
    plan_titles = {
        "1m": "1 месяц",
        "3m": "3 месяца",
        "6m": "6 месяцев",
        "12m": "12 месяцев",
    }
    title = "Пробный тариф" if subscription.get("status") == "trial" else plan_titles.get(period, "Подписка")
    plan = next((item for item in plans["plans"] if item["code"] == period), None)
    mapped_sub = None
    if active:
        mapped_sub = {
            "status": "active",
            "is_trial": subscription.get("status") == "trial",
            "expire_at": subscription.get("expires_at_utc") or subscription.get("expires_at"),
            "days_left": days_left,
            "devices": None,
            "devices_limit": max_devices,
            "renew_soon": bool(active and days_left <= 3),
            "tier": {2: "green", 5: "silver", 10: "gold"}.get(max_devices, "green"),
            "last_plan": ({"code": period, "title": title, "rub": int(plan["price_rub"])} if plan and active else None),
            "url": subscription.get("subscription_url"),
        }
    successful = sum(1 for item in payments if item.get("status") == "success" and int(item.get("amount") or 0) > 0)
    invited = int((referrals or {}).get("total_registrations") or 0)
    earned_kop = int((referrals or {}).get("balance_rub") or 0) * 100
    from constants import get_price_for_months
    monthly_price, _ = get_price_for_months(1, max_devices)
    return {
        "balance_kop": 0,
        "paid_count": successful,
        "trial_available": bool(subscription.get("trial_available")),
        "month_rub": monthly_price,
        "friends": ({"invited": invited, "earned_kop": earned_kop} if referrals is not None else None),
        "subscription": mapped_sub,
    }


@router.get("/partner")
async def web_partner(user_id: int = Depends(get_web_user_id)):
    if user_id >= 1_000_000_000_000:
        return {
            "available": False,
            "reason": "Партнёрская программа доступна для аккаунтов, созданных через Telegram. Привязка Telegram к email-аккаунту пока не поддерживается.",
        }
    stats = await core.database.get_referral_stats_enhanced(user_id)
    return {
        "available": True,
        "link": f"https://t.me/ByMeVPNbot?start=ref_{user_id}",
        "invited": int(stats.get("total_registrations") or 0),
        "paying": int(stats.get("paid_clients") or 0),
        "partner_kop": int(stats.get("balance_rub") or 0) * 100,
        "hold_kop": 0,
        "percent": 50,
        "hold_days": 0,
        "min_withdraw_kop": 20000,
    }


@router.get("/subscription/status")
async def web_subscription_status(
    request: Request,
    response: Response,
    user_id: int = Depends(get_web_user_id),
):
    return await core.get_subscription_status(request, response, user_id)


@router.get("/plans")
async def web_plans(devices: int = 2):
    from constants import get_price_for_months
    if devices not in (2, 5, 10):
        raise HTTPException(status_code=422, detail="Выберите 2, 5 или 10 устройств")
    catalog = await core.get_plans(devices)
    periods = {
        "1m": ("month", 1, "green"),
        "3m": ("m3", 3, "green"),
        "6m": ("m6", 6, "silver"),
        "12m": ("m12", 12, "gold"),
    }
    tariffs = []
    for item in catalog["plans"]:
        code, paid_months, tier = periods[item["code"]]
        included_months = max(1, round(int(item["days"]) / 30))
        tariffs.append({
            "code": code,
            "title": item["name"],
            "months": paid_months,
            "days": int(item["days"]),
            "rub": int(item["price_rub"]),
            "per_month": round(int(item["price_rub"]) / included_months),
            "save": int(item["discount_percent"]),
            "tier": tier,
            "gift_rub": int(item["price_rub"]),
        })
    base_price, _ = get_price_for_months(1, devices)
    return {
        "tariffs": tariffs,
        "devices": {
            "base": 2, "extra": 0, "available": False,
            "reason": None,
            "month_rub": 0, "rub": 0,
        },
        "topup": {"amounts": [], "min": 0, "max": 0},
        "balance_kop": 0,
        "discount": 0,
        "methods": {"yookassa": True, "crypto": True, "test": False},
        "fees": {"yookassa": 0, "crypto": 0},
        "month_rub": base_price,
    }


@router.post("/quote")
async def web_quote(payload: dict):
    code = str(payload.get("code") or "")
    if code.startswith("gift:"):
        period = PLAN_ALIASES.get(code.split(":", 1)[1], code.split(":", 1)[1])
        months = GIFT_PERIODS.get(period)
        if not months:
            raise HTTPException(status_code=400, detail="Неизвестный период подарка")
        catalog = await core.get_plans(2)
        selected = next((item for item in catalog["plans"] if item["code"] == period), None)
        if not selected:
            raise HTTPException(status_code=400, detail="Неизвестный тариф")
        amount = int(selected["price_rub"])
        total_kop = amount * 100
        return {
            "code": code,
            "lines": [{"title": f"Подарок: {selected['name']}", "rub": amount}],
            "total": amount,
            "rub": amount,
            "discount": 0,
            "note": "Подарочная карта на 2 устройства",
            "methods": {"yookassa": True, "crypto": False},
            "fees": {"yookassa": 0, "crypto": 0},
            "pay": {
                "yookassa": {"fee_kop": 0, "total_kop": total_kop},
            },
            "devices": None,
            "tariff": selected,
        }
    if code.startswith("topup:") or code == "device":
        raise HTTPException(status_code=501, detail="Этот тип покупки пока недоступен в кабинете")
    period = PLAN_ALIASES.get(code, code)
    devices = payload.get("devices")
    if devices is None:
        devices = 2
    if devices not in (2, 5, 10):
        raise HTTPException(status_code=422, detail="Выберите 2, 5 или 10 устройств")
    catalog = await core.get_plans(int(devices))
    selected = next((item for item in catalog["plans"] if item["code"] == period), None)
    if not selected:
        raise HTTPException(status_code=400, detail="Неизвестный тариф")
    amount = int(selected["price_rub"])
    total_kop = amount * 100
    return {
        "code": code,
        "lines": [{"title": selected["name"], "rub": amount}],
        "total": amount,
        "rub": amount,
        "discount": 0,
        "note": "",
        "methods": {"yookassa": True, "crypto": True},
        "fees": {"yookassa": 0, "crypto": 0},
        "pay": {
            "yookassa": {"fee_kop": 0, "total_kop": total_kop},
            "crypto": {"fee_kop": 0, "total_kop": total_kop},
        },
        "devices": {
            "base": 2, "extra": 0, "available": True, "reason": None,
            "month_rub": 0, "rub": 0, "value": int(devices),
            "min": 2, "max": 10, "total": int(devices),
            "options": [2, 5, 10],
        },
        "tariff": selected,
    }


@router.post("/subscription/trial")
async def web_trial(
    req: core.TrialRequest,
    request: Request,
    response: Response,
    user_id: int = Depends(get_web_user_id),
):
    _assert_same_origin(request)
    return await core.activate_trial(req, request, response, user_id)


@router.get("/devices")
async def web_devices(
    request: Request,
    response: Response,
    user_id: int = Depends(get_web_user_id),
):
    result = await core.get_devices(request, response, user_id)
    return {
        "devices": [
            {
                "key": item["id"],
                "name": item["device_model"],
                "platform": item["platform"],
                "seen_at": item["last_active"],
                "added_at": None,
                "is_current": item["is_current"],
            }
            for item in result["devices"]
        ],
        "limit": result["device_limit"],
    }


@router.post("/devices/{device_id}/unlink")
async def web_unlink_device(
    device_id: str,
    request: Request,
    user_id: int = Depends(get_web_user_id),
):
    _assert_same_origin(request)
    return await core.delete_device(device_id, user_id)


async def _create_web_gift(period: str, payload: dict, user_id: int) -> dict:
    """Create a real YooKassa gift invoice owned by the signed-in customer."""
    if os.getenv("MOBILE_V2_WEBHOOK_GUARD_ENABLED") != "1":
        raise HTTPException(status_code=503, detail="Покупка подарков временно недоступна")
    months = GIFT_PERIODS.get(period)
    if not months:
        raise HTTPException(status_code=400, detail="Неизвестный период подарка")
    catalog = await core.get_plans(2)
    selected = next((item for item in catalog["plans"] if item["code"] == period), None)
    if not selected:
        raise HTTPException(status_code=400, detail="Неизвестный тариф")
    amount_rub = int(selected["price_rub"])
    days = int(selected["days"])
    design = str(payload.get("design") or "largo").strip().lower()
    if design not in GIFT_DESIGNS:
        design = "largo"
    message = str(payload.get("message") or "").strip()[:200]

    from miniapp_gifts import (
        attach_gift_invoice, create_gift_order, get_gift_by_code,
        new_gift_code, normalize_gift_code,
    )
    from payments import create_yookassa_payment

    requested_code = normalize_gift_code(payload.get("gift_code"))
    code = requested_code or new_gift_code()
    existing = await get_gift_by_code(code) if requested_code else None
    if existing:
        if (
            int(existing.get("buyer_user_id") or 0) != int(user_id)
            or str(existing.get("plan_code") or "") != period
            or int(existing.get("days") or 0) != days
            or int(existing.get("amount_rub") or 0) != amount_rub
            or int(existing.get("devices") or 0) != 2
        ):
            raise HTTPException(status_code=409, detail="Подарочный заказ не совпадает с выбранным сроком")
        if existing.get("status") != "pending":
            raise HTTPException(status_code=409, detail="Этот подарочный заказ уже завершён")
    else:
        await create_gift_order(
            user_id, period, months, days, 2, amount_rub, code, design, message,
        )
    stable_key = hashlib.sha256(
        f"bymevpn-web-gift:{user_id}:{code}".encode()
    ).hexdigest()
    created = await create_yookassa_payment(
        amount_rub=amount_rub,
        description=f"ByMeVPN — подарок {days} дней",
        user_id=user_id,
        days=days,
        devices=2,
        months=months,
        extra_metadata={
            "app_payment": "1",
            "purpose": "gift",
            "gift_code": code,
            "gift_days": str(days),
            "gift_devices": "2",
            "plan_code": f"{period}_d2",
        },
        idempotency_key=stable_key,
        return_payment_details=True,
        save_payment_method=False,
        return_url=_site_url("/my/gifts?paid=1") or None,
    )
    if not isinstance(created, dict) or not created.get("payment_url") or not created.get("payment_id"):
        raise HTTPException(status_code=502, detail="Не удалось создать платёж. Попробуйте позже")
    await attach_gift_invoice(code, str(created["payment_id"]))
    return {
        "payment_url": created["payment_url"],
        "invoice_id": str(created["payment_id"]),
        "provider": "yookassa",
        "code": code,
        "days": days,
        "devices": 2,
        "amount_rub": amount_rub,
        "months": months,
    }


@router.post("/payment/create")
async def web_create_payment(
    payload: dict,
    request: Request,
    user_id: int = Depends(get_web_user_id),
):
    _assert_same_origin(request)
    code = str(payload.get("code") or "")
    provider = str(payload.get("provider") or "yookassa")
    if code.startswith("gift:"):
        period = PLAN_ALIASES.get(code.split(":", 1)[1], code.split(":", 1)[1])
        return await _create_web_gift(period, payload, user_id)
    if code.startswith("topup:") or code == "device":
        raise HTTPException(status_code=501, detail="Этот тип покупки пока недоступен в кабинете")
    period = PLAN_ALIASES.get(code, code)
    devices = payload.get("devices", 2)
    if devices not in (2, 5, 10):
        raise HTTPException(status_code=422, detail="Выберите 2, 5 или 10 устройств")
    request_id = str(payload.get("request_id") or "")
    if not request_id:
        raise HTTPException(status_code=400, detail="Не удалось создать запрос на оплату. Повторите попытку")
    plan_code = f"{period}_d{devices}"
    result = await core.api_create_payment(
        core.PaymentCreateRequest(
            plan_code=plan_code,
            request_id=request_id,
            provider=provider,
        ),
        user_id,
        return_url=_site_url("/my/pay?paid=1") or None,
    )
    return {
        "payment_url": result["payment_url"],
        "invoice_id": result["invoice_id"],
        "provider": result["provider"],
    }


@router.get("/payment/check")
async def web_check_payment(
    request: Request,
    invoice_id: str,
    provider: str,
    user_id: int = Depends(get_web_user_id),
):
    return await core.api_check_payment(request, invoice_id, provider, user_id)


@router.get("/payment/history")
async def web_payment_history(
    response: Response,
    limit: int = 50,
    user_id: int = Depends(get_web_user_id),
):
    result = await core.miniapp_payment_history(response, limit, user_id)
    return {
        "items": [
            {
                "id": item["id"],
                "title": item.get("tariff") or "Покупка ByMeVPN",
                "method": item.get("method") or "—",
                "amount": f'{item.get("amount", 0)} {item.get("currency", "RUB")}',
                "created_at": datetime.fromtimestamp(int(item.get("created") or 0), timezone.utc).isoformat(),
                "refunded": item.get("status") == "refunded",
                "status": item.get("status"),
            }
            for item in result["items"]
        ],
    }


def _gift_status(value: str | None) -> str:
    if value == "paid":
        return "active"
    return value or "pending"


async def _gift_titles() -> dict[str, str]:
    catalog = await core.get_plans(2)
    return {item["code"]: item["name"] for item in catalog["plans"]}


@router.get("/gifts")
async def web_gifts(user_id: int = Depends(get_web_user_id)):
    from miniapp_gifts import list_gift_orders

    orders = await list_gift_orders(user_id)
    titles = await _gift_titles()
    return {
        "gifts": [
            {
                "code": item["code"],
                "title": titles.get(item["plan_code"], item["plan_code"]),
                "design": item.get("design") or "largo",
                "message": item.get("message") or "",
                "status": _gift_status(item.get("status")),
                "days": int(item.get("days") or 0),
                "created_at": int(item.get("created_at") or 0),
                "link": _site_url(f"/my/gift#{item['code']}"),
            }
            for item in orders
        ],
    }


@router.get("/gift/{code}")
async def web_gift_detail(
    code: str,
    user_id: int = Depends(get_web_user_id),
):
    from miniapp_gifts import get_gift_by_code

    gift = await get_gift_by_code(code)
    if not gift:
        raise HTTPException(status_code=404, detail="Подарочный код не найден")
    titles = await _gift_titles()
    return {
        "code": gift["code"],
        "title": titles.get(gift["plan_code"], gift["plan_code"]),
        "design": gift.get("design") or "largo",
        "message": gift.get("message") or "",
        "status": _gift_status(gift.get("status")),
        "days": int(gift.get("days") or 0),
        "mine": int(gift["buyer_user_id"]) == int(user_id),
    }


@router.post("/gift/{code}/redeem")
async def web_gift_redeem(
    code: str,
    request: Request,
    user_id: int = Depends(get_web_user_id),
):
    _assert_same_origin(request)
    return await core.miniapp_gift_redeem(
        core.MiniAppGiftRedeemRequest(code=code), request, user_id,
    )


@router.get("/connection")
async def web_connection(
    request: Request,
    response: Response,
    user_id: int = Depends(get_web_user_id),
):
    return await core.miniapp_connection(request, response, user_id)
