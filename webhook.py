"""
Webhook server — runs alongside the Telegram bot as an asyncio task.

Handles:
  1. POST /webhook/telegram - Telegram bot updates
  2. POST /webhook/yookassa - YooKassa payment notifications

YooKassa Security model:
  1. Accept notifications only from YooKassa's documented source networks.
  2. Bound request size and validate the event envelope before scheduling work.
  3. NEVER trust the incoming body alone — always re-fetch the payment from
     YooKassa API using the payment_id from the body (prevents spoofing).
  4. Check payment status == "succeeded" on the verified response.
  5. Idempotency: mark payment_id as processed in DB before delivering key,
     so a duplicate webhook never gives a second key.
  6. Validate device counts against the current supported tiers.

Requires: fastapi, uvicorn[standard]  (added to requirements.txt)
Config:   WEBHOOK_HOST, WEBHOOK_PORT in .env
"""
import asyncio
import base64
import contextlib
import hmac
import ipaddress
import json
import logging
import re
import traceback
import time
import uuid
from decimal import Decimal, InvalidOperation
from typing import Optional
from urllib.parse import urlencode

import httpx
from starlette.middleware.gzip import GZipMiddleware
from yookassa_http import yookassa_client
import uvicorn
from aiogram import Bot, Dispatcher
from aiogram.types import InlineKeyboardMarkup, Update
from bot_style import themed_button as InlineKeyboardButton
from fastapi import FastAPI, Request, Response

from config import (
    BOT_TOKEN,
    YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY,
    WEBHOOK_HOST, WEBHOOK_PORT, ADMIN_ID, REDIS_URL, YOOKASSA_WEBHOOK_ALLOWED_IPS,
    TELEGRAM_WEBHOOK_SECRET,
    APP_CONNECT_TLS_HOST, APP_CONNECT_TLS_PORT,
    APP_CONNECT_TLS_CERT_FILE, APP_CONNECT_TLS_KEY_FILE,
)
from database import init_db, is_yookassa_processed, mark_yookassa_processed
from subscription import deliver_key

logger = logging.getLogger(__name__)


class _BackgroundUvicornServer(uvicorn.Server):
    """Leave process signals to aiogram's single polling lifecycle."""

    @contextlib.contextmanager
    def capture_signals(self):
        # Multiple embedded Uvicorn servers each install process-wide signal
        # handlers. In one event loop they overwrite and re-raise signals to
        # each other, making a normal container stop look like worker failure.
        yield

_PAYMENT_SECRET_FIELD_RE = re.compile(
    r"""(?ix)
    (["']?(?:authorization|token|secret|password|api[_-]?key|access[_-]?(?:key|token)|
       refresh[_-]?token|client[_-]?secret)["']?\s*[:=]\s*["']?)
    [^"'&,\s}]+
    """
)
_PAYMENT_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*")
_PAYMENT_CARD_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")


def _redact_payment_exception(error: Exception, *, limit: int = 1000) -> str:
    """Keep useful provider diagnostics in server logs while masking secrets."""
    message = str(error or "")[:max(0, int(limit))]
    message = _PAYMENT_BEARER_RE.sub("Bearer <redacted>", message)
    message = _PAYMENT_SECRET_FIELD_RE.sub(r"\1<redacted>", message)
    message = _PAYMENT_CARD_RE.sub("<redacted-number>", message)
    return message or "(empty exception message)"


MAX_YOOKASSA_WEBHOOK_BYTES = 64 * 1024
MAX_TELEGRAM_WEBHOOK_BYTES = 1024 * 1024
YOOKASSA_PAYMENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
YOOKASSA_ALLOWED_NETWORKS = tuple(
    ipaddress.ip_network(value.strip(), strict=False)
    for value in YOOKASSA_WEBHOOK_ALLOWED_IPS.split(",")
    if value.strip()
)


def _is_allowed_yookassa_source(source_ip: str | None) -> bool:
    """Accept only source addresses documented by YooKassa."""
    if not source_ip:
        return False
    try:
        address = ipaddress.ip_address(source_ip)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return any(address in network for network in YOOKASSA_ALLOWED_NETWORKS)

# Disable the schema endpoint as well as the interactive documentation pages.
# Setting only docs_url/redoc_url to None still leaves /openapi.json public.
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
# Subscriptions carry full inline Russian routing rules (several MB before
# compression). Compress JSON responses when the client advertises gzip so
# clients refresh subscriptions quickly without hitting response-size limits.
app.add_middleware(GZipMiddleware, minimum_size=500, compresslevel=6)


@app.on_event("startup")
async def _ensure_miniapp_schema() -> None:
    """Create the additive Mini App tables before the first request.

    Device-ban checks run on every subscription feed and fail open when their
    table is missing, so an untouched installation must not wait for the first
    gift purchase to create it. The statements are idempotent and only add
    tables/columns; existing rows are never rewritten.
    """
    try:
        from database import get_db
        from miniapp_gifts import ensure_miniapp_gift_schema

        await ensure_miniapp_gift_schema(await get_db())
    except Exception:
        logger.exception("Could not ensure the Mini App gift schema")


@app.on_event("startup")
async def _ensure_delivery_bot() -> None:
    """Give the API-only process a Bot client for access delivery.

    The web cabinet runs as ``uvicorn webhook:app`` without aiogram polling.
    Gift redemption still needs an authorized Bot instance to notify the
    customer, so create one lazily. The polling process installs its own bot
    before serving, and this handler leaves it untouched.
    """
    if getattr(app.state, "bot", None) is not None:
        return
    if not BOT_TOKEN:
        logger.warning("Delivery bot is unavailable: BOT_TOKEN is not configured")
        return
    app.state.bot = Bot(BOT_TOKEN)
    app.state.api_owned_bot = True
    logger.info("API delivery bot initialized")


@app.on_event("shutdown")
async def _close_delivery_bot() -> None:
    if not getattr(app.state, "api_owned_bot", False):
        return
    try:
        await app.state.bot.session.close()
    except Exception:
        logger.exception("Could not close the API delivery bot session")
    finally:
        app.state.bot = None
        app.state.api_owned_bot = False


async def collect_connection_page_metrics(request: Request) -> Response:
    """Accept sampled, coarse page timings without user or URL identifiers."""
    try:
        if int(request.headers.get("content-length", "0") or 0) > 512:
            return Response(status_code=413)
        payload = await request.json()
        if not isinstance(payload, dict) or payload.get("type") != "connect_page":
            return Response(status_code=400)
        timings = {}
        for field in ("ttfb", "dom", "load"):
            value = payload.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 120000:
                return Response(status_code=400)
            timings[field] = int(value)
        logger.info("connect_page_perf_ms %s", timings)
        return Response(status_code=204)
    except (ValueError, TypeError):
        return Response(status_code=400)
    except Exception:
        return Response(status_code=400)


app.add_api_route("/connect/metrics", collect_connection_page_metrics, methods=["POST"], include_in_schema=False)

try:
    from api_router import api_router
    app.include_router(api_router, prefix="/api/v1")
    from web_portal_api import router as web_portal_router
    app.include_router(web_portal_router, prefix="/api/v1")
except Exception as _router_err:
    raise RuntimeError("Required ByMeVPN API failed to initialize; check server configuration") from _router_err

from update_site import router as update_site_router
from download_routes import router as download_router
from json_subscription import router as json_subscription_router
app.include_router(update_site_router)
app.include_router(download_router)
app.include_router(json_subscription_router)



@app.get("/miniapp", include_in_schema=False)
async def telegram_miniapp_entry():
    """Serve the isolated Telegram Mini App without touching the native app page."""
    from pathlib import Path
    from fastapi import HTTPException
    from fastapi.responses import FileResponse

    path = Path(__file__).resolve().parent / "static" / "miniapp" / "index.html"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Mini App не найдена")
    return FileResponse(path, media_type="text/html; charset=utf-8", headers={
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "X-Robots-Tag": "noindex, nofollow",
    })


@app.get("/miniapp/assets/{asset_name}", include_in_schema=False)
async def telegram_miniapp_asset(asset_name: str):
    """Serve only the two first-party Mini App assets."""
    from pathlib import Path
    from fastapi import HTTPException
    from fastapi.responses import FileResponse

    allowed = {"app.js", "app.css"}
    root = (Path(__file__).resolve().parent / "static" / "miniapp" / "assets").resolve()
    path = (root / asset_name).resolve()
    if asset_name not in allowed or path.parent != root or not path.is_file():
        raise HTTPException(status_code=404, detail="Файл не найден")
    media_type = "text/javascript" if asset_name.endswith(".js") else "text/css"
    return FileResponse(path, media_type=media_type, headers={
        "Cache-Control": "public, max-age=31536000, immutable",
        "X-Content-Type-Options": "nosniff",
    })


@app.get("/healthz")
async def health_check():
    """Backward-compatible health endpoint; now also checks Redis readiness."""
    return await readiness_check()


@app.get("/livez")
async def liveness_check():
    """Liveness endpoint: process event loop and HTTP server are responding."""
    return {"status": "ok"}


@app.get("/readyz")
async def readiness_check():
    """Readiness endpoint for local state required to handle customer updates."""
    from database import get_db
    from fastapi import HTTPException
    from redis.asyncio import Redis

    try:
        db = await get_db()
        await db.execute("SELECT 1")
        redis = Redis.from_url(REDIS_URL, socket_connect_timeout=2, socket_timeout=2)
        try:
            await redis.ping()
        finally:
            await redis.aclose()
    except Exception as exc:
        logger.error("Readiness check failed: local dependency unavailable (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="local dependency unavailable") from exc
    return {"status": "ready"}


@app.get("/provisionz", include_in_schema=False)
async def provisioning_health_check(request: Request):
    """Operator-only provisioning health; no public 3x-ui probe or credentials."""
    import os
    from fastapi import HTTPException
    from xui_client import test_xui_connection

    token = os.getenv("BYMEVPN_MONITOR_TOKEN", "").strip()
    supplied = request.headers.get("X-ByMeVPN-Monitor-Token", "")
    if len(token) < 32 or not hmac.compare_digest(supplied, token):
        raise HTTPException(status_code=404, detail="Not found")

    try:
        connected, _ = await asyncio.wait_for(test_xui_connection(), timeout=8.0)
        if connected:
            return {"status": "ready", "provisioning": "ready"}
    except Exception as exc:
        logger.warning("Provisioning health probe unavailable (%s)", type(exc).__name__)
    raise HTTPException(status_code=503, detail="provisioning unavailable")


@app.get("/app/login")
async def app_login_redirect(sub: str = "", name: str = "", ticket: str = ""):
    """Open the ByMeVPN app from a Telegram inline button.

    Telegram rejects custom URL schemes in buttons, so the bot links here and
    this page immediately hands the user over to ``bymevpn://login``.
    """
    from fastapi.responses import HTMLResponse

    from app_links import (
        APP_LOGIN_CONTENT_SECURITY_POLICY,
        MAX_SUBSCRIPTION_URL_LENGTH,
        MAX_USER_NAME_LENGTH,
        build_app_login_url,
        read_connect_ticket,
        render_app_open_page,
    )
    if ticket:
        try:
            handoff = read_connect_ticket(ticket)
        except (ValueError, RuntimeError):
            return HTMLResponse(
                "Ссылка подключения истекла или недействительна. <a href='https://t.me/ByMeVPNSupportBot'>Откройте поддержку</a> или вернитесь в бот и запросите новую.",
                status_code=400,
                headers={
                    "Cache-Control": "no-store, max-age=0",
                    "Referrer-Policy": "no-referrer",
                    "X-Robots-Tag": "noindex, nofollow",
                    "X-Content-Type-Options": "nosniff",
                    "Content-Security-Policy": APP_LOGIN_CONTENT_SECURITY_POLICY,
                },
            )
        sub = handoff["subscription_url"]
        name = handoff["user_name"]
    elif sub:
        return HTMLResponse(
            "Ссылка устарела. <a href='https://t.me/ByMeVPNSupportBot'>Откройте поддержку</a> или вернитесь в бот и снова нажмите «Подключить VPN».",
            status_code=400,
            headers={
                "Cache-Control": "no-store, max-age=0",
                "Referrer-Policy": "no-referrer",
                "X-Robots-Tag": "noindex, nofollow",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": APP_LOGIN_CONTENT_SECURITY_POLICY,
            },
        )
    sub = sub.strip()
    name = "".join(ch for ch in name if ch.isprintable())[:MAX_USER_NAME_LENGTH].strip()

    if len(sub) > MAX_SUBSCRIPTION_URL_LENGTH:
        return HTMLResponse("Ссылка слишком длинная.", status_code=400)
    if sub and not sub.startswith(("http://", "https://")):
        return HTMLResponse("Некорректная ссылка подписки.", status_code=400)

    page = render_app_open_page(build_app_login_url(sub, name))
    return HTMLResponse(
        page,
        headers={
            "Cache-Control": "no-store, max-age=0",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": APP_LOGIN_CONTENT_SECURITY_POLICY,
        },
    )


def _same_subscription_url(left: str, right: str) -> bool:
    """Compare panel and public JSON links for the same subscription."""
    if left == right:
        return True
    try:
        from xui_client import subscription_sub_id
        left_id = subscription_sub_id(left)
        right_id = subscription_sub_id(right)
        return bool(left_id and right_id and left_id == right_id)
    except Exception:
        return False


@app.get("/connect")
async def connection_choice_page(request: Request, ticket: str = "", u: int = 0, s: str = "", k: int = 0, f: int = 0, n: str = ""):
    """Resolve the exact VPN subscription and validate a revocable link."""
    from fastapi.responses import HTMLResponse
    from app_links import (
        APP_LOGIN_CONTENT_SECURITY_POLICY, read_connect_ticket,
        render_connection_choice_page, verify_permanent_connect_token,
        verify_family_connect_token, build_family_connect_page_url,
        build_whitelist_checkout_url,
    )
    error_code = "invalid_link"
    expires_at = 0
    resolved_user_id = 0
    page_devices = []
    device_limit = 0
    whitelist_links = []
    whitelist_usage = []
    return_path = ""
    family_url = ""
    family_mode = f == 1
    family_inviter_name = "".join(
        ch for ch in str(n or "") if ch.isprintable()
    )[:128]
    if f not in (0, 1) or (family_mode and not family_inviter_name):
        return_path = ""
        error_code = "invalid_link"
    try:
        if error_code == "invalid_link" and (f not in (0, 1) or (family_mode and not family_inviter_name)):
            raise ValueError("invalid_link")
        if u and s:
            if not family_mode:
                return_path = "/connect?" + urlencode({"u": u, "k": k, "s": s})
            # Fast reject malformed public requests without querying the
            # database or VPN panel. The full credential-bound HMAC below is
            # still the actual authorization check.
            if u <= 0 or k < 0 or not re.fullmatch(r"[a-f0-9]{64}", s):
                raise ValueError("invalid_link")
            import database
            # A per-account epoch revokes old page links even if a panel
            # unexpectedly reuses the same subscription URL after rotation.
            link_state = await database.get_connect_link_state(u)

            def _link_is_current(subscription_url: str, key_id: int) -> bool:
                if family_mode:
                    return bool(
                        link_state and verify_family_connect_token(
                            u, key_id, subscription_url, family_inviter_name, s,
                            link_seed=link_state["seed"],
                        )
                    )
                if link_state and verify_permanent_connect_token(
                    u, s, subscription_url, key_id=key_id,
                    link_seed=link_state["seed"],
                ):
                    return True
                # Existing owner links remain usable until their signing epoch
                # is explicitly revoked by a subscription-link reset.
                return (
                    not link_state or not link_state["legacy_revoked"]
                ) and verify_permanent_connect_token(
                    u, s, subscription_url, key_id=key_id,
                )

            now = int(time.time())
            keys = await database.get_user_keys(u)
            chosen = None
            if k:
                chosen = next(
                    (item for item in keys if int(item.get("id") or 0) == k),
                    None,
                )
                if chosen is None:
                    raise ValueError("invalid_link")
            else:
                # An expired local record must not shadow a paid, active
                # server-only entitlement while SQLite synchronization lags.
                active = [
                    item for item in keys
                    if int(item.get("expiry") or 0) > now
                ]
                if len(active) > 1:
                    raise ValueError("duplicate_active")
                if active:
                    chosen = active[0]

            if chosen:
                subscription_url = str(chosen.get("key") or "")
                expires = int(chosen.get("expiry") or 0)
                if not _link_is_current(subscription_url, k):
                    raise ValueError("invalid_link")
                if expires <= now:
                    # Only a valid, signed link for this key can trigger a
                    # panel-side verification of a late subscription renewal.
                    from xui_client import get_xui_client_details
                    panel = await get_xui_client_details(u, strict=True)
                    if panel and str(panel.get("subscription_url") or ""):
                        if not _same_subscription_url(
                            str(panel.get("subscription_url") or ""), subscription_url
                        ):
                            raise ValueError("revoked")
                        if (
                            panel.get("enable") is not False
                            and int(panel.get("expiry_time") or 0) // 1000 > now
                        ):
                            expires = int(panel["expiry_time"]) // 1000
            else:
                from xui_client import get_xui_client_details
                panel = await get_xui_client_details(u, strict=True)
                if not panel or panel.get("enable") is False:
                    raise ValueError("invalid_link")
                subscription_url = str(panel.get("subscription_url") or "")
                expires = int(panel.get("expiry_time") or 0) // 1000
                if not _link_is_current(subscription_url, 0):
                    raise ValueError("invalid_link")

            # Keep the page reachable after expiry: it becomes a renewal screen,
            # while the signed token still proves ownership of this exact key.
            expires_at = expires
            resolved_user_id = int(u)
            payload = {"subscription_url": subscription_url, "user_name": ""}
        else:
            payload = read_connect_ticket(ticket)

        if resolved_user_id:
            import database
            if family_mode:
                # The shared page only needs the subscription's device allowance.
                # Never load or serialize the owner's registered devices.
                device_limit = max(0, int((chosen or {}).get("limit_ip") or 0))
            else:
                try:
                    from xui_client import get_xui_devices
                    device_info = await get_xui_devices(resolved_user_id)
                    page_devices = list(device_info.get("devices") or [])[:10]
                    device_limit = max(
                        0,
                        int(device_info.get("limit_hwid") or device_info.get("limit_ip") or 0),
                    )
                except Exception:
                    logger.warning("Connection page could not read device list for user %s", resolved_user_id, exc_info=True)
                    device_info = {}
                if chosen and int(chosen.get("limit_ip") or 0) > 0:
                    device_limit = int(chosen["limit_ip"])

            family_url = ""
            if resolved_user_id and not family_mode and expires_at > now:
                try:
                    owner_record = await database.find_user_by_id(resolved_user_id)
                    username = str((owner_record or {}).get("username") or "").strip()
                    family_inviter_name = f"@{username}" if username else "пользователь ByMeVPN"
                    delivery_bot = getattr(app.state, "bot", None)
                    if delivery_bot is not None:
                        owner_chat = await delivery_bot.get_chat(resolved_user_id)
                        display_name = " ".join(
                            part for part in (
                                str(getattr(owner_chat, "first_name", "") or "").strip(),
                                str(getattr(owner_chat, "last_name", "") or "").strip(),
                            ) if part
                        ).strip()
                        if display_name:
                            family_inviter_name = display_name[:128]
                    family_seed = (
                        link_state["seed"] if link_state
                        else await database.get_or_create_connect_link_seed(resolved_user_id)
                    )
                    selected_key_id = int(chosen.get("id") or 0) if chosen else 0
                    family_url = build_family_connect_page_url(
                        subscription_url,
                        family_inviter_name,
                        user_id=resolved_user_id,
                        key_id=selected_key_id,
                        link_seed=family_seed,
                    )
                except Exception:
                    logger.warning("Could not prepare family connection link for user %s", resolved_user_id, exc_info=True)
                    family_url = ""

            # White lists stay visible to everyone, but checkout is prepared
            # only while the regular VPN subscription is active (trial counts).
            eligible_for_white_lists = bool(resolved_user_id and expires_at > now and not family_mode)
            if eligible_for_white_lists:
                try:
                    from constants import WHITELIST_PACKAGES
                    for package_gb, price in WHITELIST_PACKAGES.items():
                        providers = []
                        for provider, label in (
                            ("yookassa", "ЮKassa"),
                            ("stars", "Stars"),
                            ("cryptobot", "CryptoBot"),
                        ):
                            try:
                                providers.append({
                                    "provider": provider,
                                    "label": label,
                                    "url": build_whitelist_checkout_url(
                                        resolved_user_id, int(package_gb), provider,
                                        return_path=return_path,
                                    ),
                                })
                            except Exception:
                                logger.warning("Could not prepare white-list URL for %s / %s", package_gb, provider)
                        whitelist_links.append({
                            "gb": int(package_gb),
                            "price": int(price),
                            "urls": providers,
                        })
                except Exception:
                    logger.warning("Connection page could not prepare white-list packages", exc_info=True)
        if resolved_user_id and not family_mode:
            try:
                from whitelist_packages import (
                    get_latest_fulfilled_order_for_user,
                    get_latest_paid_package_for_user,
                )
                from xui_client import get_xui_client_traffic_by_email
                # The latest fulfilled row identifies the current profile and
                # may be a free bonus; the paid row supplies the correct renewal
                # package size for the connection-page action.
                latest_package = await get_latest_fulfilled_order_for_user(resolved_user_id)
                latest_paid_package = await get_latest_paid_package_for_user(resolved_user_id)
                panel_email = str((latest_package or {}).get("panel_email") or "")
                if panel_email:
                    traffic = await get_xui_client_traffic_by_email(panel_email)
                    quota_gb = int((traffic or {}).get("limit_gb") or 0)
                    renewal_gb = int((latest_paid_package or {}).get("package_gb") or 0)
                    if quota_gb > 0 and renewal_gb in {10, 20, 50, 100}:
                        used_bytes = max(0, int(traffic.get("used_bytes") or 0))
                        total_bytes = quota_gb * (1024 ** 3)
                        remaining_bytes = max(0, total_bytes - used_bytes)
                        renewal_links = next(
                            (
                                item.get("urls", [])
                                for item in whitelist_links
                                if int(item.get("gb") or 0) == renewal_gb
                            ),
                            [],
                        )
                        whitelist_usage.append({
                            "gb": quota_gb,
                            "renew_gb": renewal_gb,
                            "used_gb": round(used_bytes / (1024 ** 3), 3),
                            "remaining_gb": round(remaining_bytes / (1024 ** 3), 3),
                            "remaining_percent": round(remaining_bytes / total_bytes * 100),
                            "enabled": bool(traffic.get("enable")),
                            "urls": renewal_links,
                        })
            except Exception:
                logger.warning("Connection page could not read white-list package usage", exc_info=True)

        page = render_connection_choice_page(
            payload["subscription_url"],
            payload["user_name"],
            expires_at=expires_at,
            user_id=resolved_user_id,
            device_limit=device_limit,
            devices=page_devices,
            whitelist_links=whitelist_links,
            whitelist_usage=whitelist_usage,
            return_path=return_path,
            family_mode=family_mode,
            inviter_name=family_inviter_name if family_mode else "",
            family_url=family_url if not family_mode else "",
        )
    except ValueError as exc:
        error_code = str(exc) if str(exc) in {"expired", "duplicate_active", "revoked"} else "invalid_link"
    except Exception:
        logger.exception("Unable to resolve the VPN connection page")
        error_code = "unavailable"
    else:
        return HTMLResponse(page, headers={
            "Cache-Control": "no-store, max-age=0",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": APP_LOGIN_CONTENT_SECURITY_POLICY,
        })

    # Do not reflect subscription URLs, signatures or internal exception text.
    pages = {
        "invalid_link": (
            "Ссылка недоступна",
            "Ссылка могла устареть после перевыпуска. Откройте подписку в боте, чтобы получить актуальную.",
        ),
        "expired": (
            "Подписка закончилась",
            "Продлите подписку в боте, чтобы снова подключить VPN.",
        ),
        "revoked": (
            "Подписка закончилась",
            "Ссылка на это подключение больше не действует. Откройте актуальную подписку в боте.",
        ),
        "choose_subscription": (
            "Выберите подписку",
            "У вас несколько подписок. Откройте нужную в боте и нажмите «Подключить».",
        ),
        "unavailable": (
            "Не удалось проверить подписку",
            "Проверка временно недоступна. Доступ и платежи не изменены; повторно платить не нужно.",
        ),
    }
    title, description = pages[error_code]
    from html import escape as html_escape
    primary_action = {
        "invalid_link": ("Открыть подписку в боте", "https://t.me/ByMeVPNbot"),
        "expired": ("Продлить подписку в боте", "https://t.me/ByMeVPNbot"),
        "duplicate_active": ("Открыть поддержку", "https://t.me/ByMeVPNSupportBot?start=help_subscription"),
        "revoked": ("Получить новую ссылку", "https://t.me/ByMeVPNbot"),
        "unavailable": ("Повторить проверку", ""),
    }[error_code]
    error_html = f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow"><title>{html_escape(title)} — ByMeVPN</title><style>body{{margin:0;background:#07111d;color:#f3f7fb;font:16px/1.5 system-ui,sans-serif}}main{{max-width:480px;margin:12vh auto;padding:24px}}h1{{font-size:24px}}p{{color:#a9b9c8}}a{{display:inline-block;margin:12px 0;color:#80dfff}}</style></head><body><main><img src="/app/assets/bymevpn-logo.png" width="44" height="44" alt="ByMeVPN"><h1>{html_escape(title)}</h1><p>{html_escape(description)}</p><p><a href="{html_escape(primary_action[1], quote=True)}">{html_escape(primary_action[0])}</a></p><p><a href="https://t.me/ByMeVPNSupportBot?start=help_connection">Поддержка</a></p></main></body></html>"""
    return HTMLResponse(error_html, status_code=503 if error_code == "unavailable" else 400, headers={
        "Cache-Control": "no-store, max-age=0",
        "Referrer-Policy": "no-referrer",
        "X-Robots-Tag": "noindex, nofollow",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": APP_LOGIN_CONTENT_SECURITY_POLICY,
    })


@app.get("/connect/checkout", include_in_schema=False)
async def connect_plan_checkout(request: Request, ticket: str = "", provider: str = ""):
    """Create one owner-bound regular-plan invoice and open its payment page."""
    from fastapi import HTTPException
    from fastapi.responses import HTMLResponse, RedirectResponse
    from app_links import (
        APP_LOGIN_CONTENT_SECURITY_POLICY, _connect_public_origin,
        read_connect_checkout_ticket,
    )

    headers = {
        "Cache-Control": "no-store, max-age=0",
        "Referrer-Policy": "no-referrer",
        "X-Robots-Tag": "noindex, nofollow",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": APP_LOGIN_CONTENT_SECURITY_POLICY,
    }
    back_path = "/connect"
    try:
        terms = read_connect_checkout_ticket(ticket)
        method = str(provider or "").strip().lower()
        if method not in {"yookassa", "stars", "crypto"}:
            raise ValueError("invalid provider")
        back_path = terms["return_path"] or "/connect"
        import database
        user_id = int(terms["user_id"])
        if await database.is_account_tombstoned(user_id):
            raise ValueError("account_closed")
        months, devices = int(terms["months"]), int(terms["devices"])
        from constants import get_price_for_months
        price, days = get_price_for_months(months, devices)
        if method in {"yookassa", "crypto"}:
            import api_router as core
            suffix = "yk" if method == "yookassa" else "cb"
            request_id = f"{terms['order_ref'][:48]}_{suffix}"
            return_url = ""
            if terms["return_path"]:
                try:
                    return_url = _connect_public_origin() + terms["return_path"]
                except RuntimeError:
                    return_url = ""
            created = await core.api_create_payment(
                core.PaymentCreateRequest(
                    plan_code=f"{months}m_d{devices}",
                    request_id=request_id,
                    provider=method,
                ),
                user_id,
                return_url=return_url or None,
            )
            url = str((created or {}).get("payment_url") or "")
        else:
            bot = getattr(app.state, "bot", None)
            if bot is None:
                from aiogram import Bot as _Bot
                from config import BOT_TOKEN as _BOT_TOKEN
                if not _BOT_TOKEN:
                    raise RuntimeError("delivery bot is not configured")
                bot = _Bot(_BOT_TOKEN)
                app.state.bot = bot
                app.state.api_owned_bot = True
            from aiogram.types import LabeledPrice
            payload = f"stars_{user_id}_{days}_{devices}_{months}__{int(time.time())}"
            url = str(await bot.create_invoice_link(
                title=f"ByMeVPN — {days} дней",
                description=f"Подписка на {days} дней, до {devices} устройств",
                payload=payload,
                provider_token="",
                currency="XTR",
                prices=[LabeledPrice(label=f"VPN на {days} дней", amount=int(price))],
            ) or "")
        if not url.startswith("https://"):
            raise RuntimeError("payment provider did not return an invoice URL")
        return RedirectResponse(url, status_code=303, headers=headers)
    except HTTPException as exc:
        message = str(exc.detail) if isinstance(exc.detail, str) and exc.detail else (
            "Не удалось открыть оплату. Вернитесь на страницу подключения и попробуйте ещё раз."
        )
    except ValueError as exc:
        message = (
            "Оплата недоступна для этого аккаунта." if str(exc) == "account_closed"
            else "Ссылка на оплату устарела. Вернитесь на страницу подключения и выберите тариф ещё раз."
        )
    except Exception:
        logger.exception("Connection page could not prepare a plan checkout")
        message = "Не удалось открыть оплату. Вернитесь на страницу подключения и попробуйте ещё раз."
    from html import escape as html_escape
    page = (
        "<!doctype html><html lang='ru'><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<meta name='robots' content='noindex,nofollow'>"
        "<title>Оплата · ByMeVPN</title>"
        "<body style='margin:0;padding:32px;background:#040a12;color:#eef7ff;font:16px/1.5 system-ui'>"
        "<main style='max-width:440px;margin:auto'>"
        "<img src='/app/assets/bymevpn-logo.png' width='44' height='44' alt='ByMeVPN'>"
        f"<h1 style='font-size:22px'>Оплата не открылась</h1><p style='color:#91a7ba'>{html_escape(message)}</p>"
        f"<p><a style='color:#42b9f5' href='{html_escape(back_path, quote=True)}'>← Вернуться на страницу подключения</a></p>"
        "</main></body></html>"
    )
    return HTMLResponse(page, status_code=400, headers=headers)


@app.post("/connect/device/delete", include_in_schema=False)
async def connect_device_delete(request: Request):
    """Remove one owner-bound HWID device from the signed connection page."""
    from fastapi.responses import JSONResponse
    from app_links import read_connect_device_delete_ticket

    headers = {
        "Cache-Control": "no-store, max-age=0",
        "Referrer-Policy": "no-referrer",
        "X-Robots-Tag": "noindex, nofollow",
        "X-Content-Type-Options": "nosniff",
    }
    if int(request.headers.get("content-length", "0") or 0) > 4096:
        return JSONResponse({"ok": False, "error": "Запрос слишком большой"}, status_code=413, headers=headers)
    try:
        payload = await request.json()
        ticket = str((payload or {}).get("ticket") or "") if isinstance(payload, dict) else ""
        terms = read_connect_device_delete_ticket(ticket)
    except (ValueError, TypeError):
        return JSONResponse(
            {"ok": False, "error": "Ссылка устарела. Обновите страницу и попробуйте ещё раз."},
            status_code=400, headers=headers,
        )

    try:
        import database
        if await database.is_account_tombstoned(terms["user_id"]):
            return JSONResponse(
                {"ok": False, "error": "Аккаунт закрыт. Устройство уже нельзя изменить."},
                status_code=410, headers=headers,
            )
        from xui_client import delete_xui_hwid_device
        deleted = await delete_xui_hwid_device(terms["user_id"], terms["device_id"])
        if not deleted:
            raise RuntimeError("panel did not confirm device removal")
        return JSONResponse({"ok": True}, headers=headers)
    except Exception as exc:
        from xui_client import XuiHwidDeleteUnsupported
        if isinstance(exc, XuiHwidDeleteUnsupported):
            return JSONResponse(
                {"ok": False, "error": str(exc)},
                status_code=501, headers=headers,
            )
        logger.warning("Connection page could not remove an HWID device", exc_info=True)
        return JSONResponse(
            {"ok": False, "error": "Не удалось удалить устройство. Попробуйте ещё раз."},
            status_code=502, headers=headers,
        )


@app.get("/whitelist/checkout", include_in_schema=False)
async def website_whitelist_checkout(request: Request, ticket: str = ""):
    """Verify a signed package ticket, create/reuse its invoice, then redirect to payment."""
    from fastapi.responses import HTMLResponse, RedirectResponse
    from app_links import (
        APP_LOGIN_CONTENT_SECURITY_POLICY, _connect_public_origin,
        read_whitelist_checkout_ticket,
    )

    headers = {
        "Cache-Control": "no-store, max-age=0",
        "Referrer-Policy": "no-referrer",
        "X-Robots-Tag": "noindex, nofollow",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": APP_LOGIN_CONTENT_SECURITY_POLICY,
    }
    back_path = ""
    try:
        checkout = read_whitelist_checkout_ticket(ticket)
        user_id = int(checkout["user_id"])
        back_path = str(checkout.get("return_path") or "")
        return_url = ""
        if back_path:
            try:
                return_url = _connect_public_origin() + back_path
            except RuntimeError:
                return_url = ""
        import database
        if await database.is_account_tombstoned(user_id):
            raise ValueError("account_closed")
        if not await database.has_active_subscription(user_id):
            page = (
                "<!doctype html><html lang='ru'><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>Белые списки · ByMeVPN</title>"
                "<body style='margin:0;padding:32px;background:#081522;color:#f4f8fc;font:16px/1.5 system-ui'>"
                "<main style='max-width:440px;margin:auto'><h1>Нужна активная подписка</h1>"
                "<p>Пакеты «Белые списки» доступны при активной VPN-подписке ByMeVPN. Вернитесь на страницу подключения и выберите тариф.</p>"
                "</main></body></html>"
            )
            return HTMLResponse(page, status_code=403, headers=headers)
        checkout_bot = getattr(app.state, "bot", None)
        if str(checkout["provider"]) == "stars" and checkout_bot is None:
            _ensure_delivery_bot()
            checkout_bot = getattr(app.state, "bot", None)
        invoice = await __import__("whitelist_packages").create_checkout_invoice(
            checkout_bot,
            user_id,
            int(checkout["package_gb"]),
            str(checkout["provider"]),
            str(checkout["order_ref"]),
            return_url=return_url,
        )
        url = str((invoice or {}).get("payment_url") or "")
        if not url.startswith("https://"):
            raise RuntimeError("payment provider did not return a secure invoice URL")
        return RedirectResponse(url, status_code=303, headers=headers)
    except ValueError as exc:
        if str(exc) == "white-list package is already fulfilled":
            title, message = "Пакет уже активирован", "Оплата подтверждена, профиль белых списков уже создан."
        elif str(exc) == "account_closed":
            title, message = "Аккаунт закрыт", "Новые покупки для этого аккаунта недоступны."
        else:
            title, message = "Ссылка недоступна", "Ссылка на оплату устарела. Вернитесь на страницу подключения и выберите пакет ещё раз."
        status = 403 if str(exc) == "account_closed" else 400
    except Exception:
        logger.exception("Website white-list invoice could not be prepared")
        title, message = "Не удалось открыть оплату", "Обновите страницу подключения и попробуйте ещё раз. Повторный счёт по уже сохранённому заказу не создаётся."
        status = 503
    back_label = "Вернуться на страницу подключения" if back_path else "Вернуться к ByMeVPN"
    back_href = back_path or "https://t.me/ByMeVPNbot?start=web_traffic"
    from html import escape as html_escape
    page = (
        "<!doctype html><html lang='ru'><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{title} · ByMeVPN</title>"
        "<body style='margin:0;padding:32px;background:#081522;color:#f4f8fc;font:16px/1.5 system-ui'>"
        f"<main style='max-width:440px;margin:auto'><h1>{title}</h1><p>{message}</p>"
        f"<a style='color:#75c8ef' href='{html_escape(back_href, quote=True)}'>{back_label}</a></main></body></html>"
    )
    return HTMLResponse(page, status_code=status, headers=headers)


@app.get("/app/logo")
async def app_login_logo():
    """Serve the official ByMeVPN mark used on the app handoff page."""
    from pathlib import Path

    from fastapi.responses import FileResponse

    logo_path = Path(__file__).resolve().parent / "static" / "bymevpn-mark.png"
    return FileResponse(
        logo_path,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/app/assets/{asset_name}", include_in_schema=False)
async def app_brand_asset(asset_name: str):
    """Serve the connection page's fixed set of public application icons."""
    from pathlib import Path
    from fastapi import HTTPException
    from fastapi.responses import FileResponse

    allowed = {
        "android.png", "apple.png", "bymevpn-logo.png", "bymevpn-mascot.webp", "happ.png", "incy.png",
        "koala.png", "linux.png", "v2raytun.png", "hiddify.png",
        "hiddify.svg", "v2rayn.png", "windows.png",
    }
    root = (Path(__file__).resolve().parent / "static" / "app" / "assets").resolve()
    path = (root / asset_name).resolve()
    if asset_name not in allowed or path.parent != root or not path.is_file():
        raise HTTPException(status_code=404, detail="Файл не найден")
    media_type = (
        "image/svg+xml" if asset_name.endswith(".svg")
        else "image/webp" if asset_name.endswith(".webp") else "image/png"
    )
    cache_control = "public, max-age=31536000, immutable" if asset_name in {"bymevpn-logo.png", "bymevpn-mascot.webp"} else "public, max-age=86400"
    return FileResponse(path, media_type=media_type, headers={
        "Cache-Control": cache_control, "X-Content-Type-Options": "nosniff",
    })

# Global dispatcher for Telegram webhook handling
dispatcher: Optional[Dispatcher] = None


# ---------------------------------------------------------------------------
# Telegram Webhook endpoint
# ---------------------------------------------------------------------------

@app.post("/webhook/telegram")
async def telegram_webhook(request: Request) -> Response:
    """
    Receive Telegram bot updates via webhook.
    Forwards updates to aiogram dispatcher for processing.
    """
    if not TELEGRAM_WEBHOOK_SECRET:
        logger.error("Telegram webhook disabled: secret token is not configured")
        return Response(status_code=503)

    supplied_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not hmac.compare_digest(supplied_secret, TELEGRAM_WEBHOOK_SECRET):
        return Response(status_code=401)

    if not dispatcher:
        logger.error("Telegram webhook unavailable: dispatcher not set")
        return Response(status_code=503)

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_TELEGRAM_WEBHOOK_BYTES:
                return Response(status_code=413)
        except ValueError:
            return Response(status_code=400)

    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_TELEGRAM_WEBHOOK_BYTES:
            return Response(status_code=413)
    try:
        update = Update.model_validate_json(body)
    except (ValueError, TypeError):
        logger.warning("Telegram webhook rejected: invalid update payload")
        return Response(status_code=400)

    try:
        await dispatcher.feed_update(app.state.bot, update)
        return Response(status_code=200)
    except Exception as exc:
        logger.error("Telegram webhook processing failed (%s)", type(exc).__name__)
        return Response(status_code=500)


# ---------------------------------------------------------------------------
# YooKassa API helper — verify payment by fetching it directly
# ---------------------------------------------------------------------------

async def _fetch_yookassa_payment(payment_id: str) -> Optional[dict]:
    """
    Fetch payment details from YooKassa API.
    Returns the payment dict on success, None on error.
    CRITICAL: always call this to verify — never trust the webhook body alone.
    """
    if not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY:
        logger.error("YooKassa credentials not configured")
        return None

    auth = base64.b64encode(
        f"{YOOKASSA_SHOP_ID}:{YOOKASSA_SECRET_KEY}".encode()
    ).decode()
    headers = {"Authorization": f"Basic {auth}"}

    try:
        async with yookassa_client(timeout=15.0) as client:
            resp = await client.get(
                f"https://api.yookassa.ru/v3/payments/{payment_id}",
                headers=headers,
            )
            resp.raise_for_status()
            return resp.json()
    except Exception as e:
        logger.error("Failed to fetch YooKassa payment %s: %s", payment_id, e)
        return None


# ---------------------------------------------------------------------------
# Webhook endpoint
# ---------------------------------------------------------------------------

@app.post("/webhook/yookassa")
async def yookassa_webhook(request: Request) -> Response:
    """
    Receive YooKassa payment notification.
    Always responds 200 quickly — heavy work runs as background task.
    """
    source_ip = request.client.host if request.client else None
    if not _is_allowed_yookassa_source(source_ip):
        logger.warning("YooKassa webhook rejected from non-allowlisted source %s", source_ip or "unknown")
        return Response(status_code=403)

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_YOOKASSA_WEBHOOK_BYTES:
                return Response(status_code=413)
        except ValueError:
            return Response(status_code=400)

    body_bytes = bytearray()
    async for chunk in request.stream():
        body_bytes.extend(chunk)
        if len(body_bytes) > MAX_YOOKASSA_WEBHOOK_BYTES:
            return Response(status_code=413)

    try:
        body = json.loads(body_bytes)
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
        logger.warning("YooKassa webhook rejected: invalid JSON")
        return Response(status_code=400)

    if not isinstance(body, dict):
        return Response(status_code=400)

    event = body.get("event", "")
    obj = body.get("object", {})
    if not isinstance(event, str) or not isinstance(obj, dict):
        return Response(status_code=400)
    payment_id = obj.get("id", "")
    if payment_id and (not isinstance(payment_id, str) or not YOOKASSA_PAYMENT_ID_RE.fullmatch(payment_id)):
        logger.warning("YooKassa webhook rejected: invalid payment id format")
        return Response(status_code=400)

    logger.info("YooKassa webhook received: event=%s payment_id=%s", event, payment_id or "-")

    # We only care about succeeded payments
    if event != "payment.succeeded" or not payment_id:
        logger.info("Webhook: skipping - not payment.succeeded or no payment_id")
        return Response(status_code=200)

    # Never acknowledge an event which is only in an in-memory task.
    # A terminated worker must be able to replay this event after a restart.
    from database import record_yookassa_webhook
    try:
        await record_yookassa_webhook(payment_id)
    except Exception as exc:
        logger.error("YooKassa inbox persistence failed (%s)", type(exc).__name__)
        return Response(status_code=503)

    bot: Bot = app.state.bot
    asyncio.create_task(_process_recorded_yookassa_webhook(bot, payment_id))
    return Response(status_code=200)


async def _process_recorded_yookassa_webhook(
    bot: Bot, payment_id: str, verified_payment: Optional[dict] = None,
) -> None:
    """Process a persisted notification; only discard after verified resolution."""
    from database import (
        defer_yookassa_webhook, is_yookassa_fulfilled, resolve_yookassa_webhook,
    )
    try:
        if await is_yookassa_fulfilled(payment_id):
            await resolve_yookassa_webhook(payment_id)
            return
        payment = verified_payment or await _fetch_yookassa_payment(payment_id)
        if not payment:
            await defer_yookassa_webhook(payment_id, "provider_unavailable")
            return
        status = payment.get("status")
        if status == "canceled":
            await resolve_yookassa_webhook(payment_id)
            return
        if status != "succeeded":
            await defer_yookassa_webhook(payment_id, str(status or "unknown"))
            return
        await _process_payment(bot, payment_id, verified_payment=payment)
        if await is_yookassa_fulfilled(payment_id):
            await resolve_yookassa_webhook(payment_id)
        else:
            # Keep quarantined/uncertain settlements visible to operators.
            await defer_yookassa_webhook(payment_id, "fulfillment_pending")
    except Exception as exc:
        logger.error("Durable webhook processing failed (%s)", type(exc).__name__)
        try:
            await defer_yookassa_webhook(payment_id, "processing_error")
        except Exception:
            logger.exception("Failed to defer persisted YooKassa event %s", payment_id)


async def _mobile_yookassa_order_matches(
    payment_id: str, user_id: int, days: int, devices: int,
    amount_rub: int, metadata: dict,
) -> bool:
    """Verify a settled app invoice against its durable request and catalog."""
    from database import get_mobile_payment_request_by_invoice
    from constants import TARIFF_DAYS

    order = await get_mobile_payment_request_by_invoice("yookassa", payment_id)
    months = {"1m": 1, "3m": 3, "6m": 6, "12m": 12}.get(order["plan_code"]) if order else None
    if not order or not months:
        return False
    # The provider's verified invoice metadata records the price at creation.
    # Do not reprice an already-created checkout when the catalog later changes.
    try:
        metadata_amount = int(metadata.get("amount_rub", 0))
        metadata_days = int(metadata.get("days", 0))
        metadata_months = int(metadata.get("months", 0))
    except (TypeError, ValueError):
        return False
    plan_code = f"{order['plan_code']}_d{order['devices']}"
    return all((
        order["user_id"] == user_id,
        order["provider"] == "yookassa",
        order["payment_id"] == payment_id,
        order["devices"] == devices,
        plan_code == metadata.get("plan_code"),
        metadata_months == months,
        TARIFF_DAYS[months] == days == metadata_days,
        amount_rub == metadata_amount > 0,
    ))


async def _mobile_v2_yookassa_order_matches(payment: dict) -> bool:
    """Validate the additive legacy-runtime V2 ledger before bot fulfillment."""
    if payment.get("status") != "succeeded":
        return False
    try:
        from mobile_v2_legacy import validate_yookassa_mobile_payment
        return bool(await validate_yookassa_mobile_payment(payment))
    except Exception as exc:
        logger.error("Mobile V2 YooKassa order validation unavailable (%s)", type(exc).__name__)
        return False


async def _mobile_yookassa_order_matches_for_payment(
    payment: dict,
    payment_id: str,
    user_id: int,
    days: int,
    devices: int,
    amount_rub: int,
    metadata: dict,
) -> bool:
    """Validate a mobile invoice against the ledger that created it.

    The current JWT API persists in ``mobile_payment_requests`` and sets both
    mobile markers for compatibility. Prefer that authoritative ledger when
    ``mobile_api_checkout`` is present; the older V2 adapter owns a different
    ``mobile_v2_orders`` table and remains only for invoices created by it.
    """
    if payment.get("status") != "succeeded":
        return False
    if metadata.get("mobile_api_checkout") == "1":
        return await _mobile_yookassa_order_matches(
            payment_id, user_id, days, devices, amount_rub, metadata,
        )
    if metadata.get("mobile_v2") == "1":
        return await _mobile_v2_yookassa_order_matches(payment)
    return True


def _uses_legacy_mobile_v2_order_ledger(metadata: dict) -> bool:
    """Only the legacy adapter needs its separate fulfilled-state marker."""
    return metadata.get("mobile_v2") == "1" and metadata.get("mobile_api_checkout") != "1"


async def _mark_mobile_v2_yookassa_fulfilled(payment_id: str) -> bool:
    """Record V2 fulfillment only after subscription delivery succeeded."""
    try:
        from mobile_v2_legacy import mark_mobile_order_fulfilled
        return bool(await mark_mobile_order_fulfilled("yookassa", payment_id))
    except Exception as exc:
        logger.error("Mobile V2 YooKassa fulfillment record unavailable (%s)", type(exc).__name__)
        return False


async def _mobile_crypto_order_matches(invoice_id: str, pending: dict) -> bool:
    """Verify a settled app Crypto Pay invoice against its durable request."""
    from database import get_mobile_payment_request_by_invoice
    from constants import TARIFF_DAYS

    order = await get_mobile_payment_request_by_invoice("crypto", invoice_id)
    months = {"1m": 1, "3m": 3, "6m": 6, "12m": 12}.get(order["plan_code"]) if order else None
    if not order or not months:
        return False
    return all((
        order["user_id"] == int(pending["user_id"]),
        order["provider"] == "crypto",
        order["payment_id"] == invoice_id,
        order["devices"] == int(pending["devices"]),
        TARIFF_DAYS[months] == int(pending["days"]),
        int(pending["amount_rub"]) > 0,
    ))


async def _quarantine_deleted_account_payment(
    bot: Bot, *, provider: str, payment_id: str, user_id: int,
    amount_rub: int, days: int, devices: int,
) -> bool:
    """Preserve verified late charges for refund review, never restore VPN."""
    from database import (
        is_account_tombstoned, record_payment_idempotent,
        update_payment_status, get_payment_by_id,
    )

    if not await is_account_tombstoned(user_id):
        return False

    is_new, row_id = await record_payment_idempotent(
        user_id=user_id, amount=amount_rub, currency="RUB",
        method=provider, days=days, payload=str(payment_id),
        status="recovery_required", tariff="Deleted account — refund review",
        devices=devices, provider=provider, provider_payment_id=str(payment_id),
    )
    payment = await get_payment_by_id(row_id)
    status = payment.get("status") if payment else None
    if status != "success":
        if status != "recovery_required":
            await update_payment_status(row_id, "recovery_required")
        if is_new or status != "recovery_required":
            from html import escape
            await _notify_admin(
                bot,
                f"⚠️ Оплата {escape(str(provider))} {escape(str(payment_id))} "
                f"поступила после удаления аккаунта {user_id}. "
                "Доступ не выдавался. Нужна ручная сверка и проверка возврата.",
            )
            try:
                await bot.send_message(
                    user_id,
                    "Платёж подтверждён после удаления аккаунта. "
                    "Доступ не будет активирован автоматически. "
                    "Не оплачивайте повторно; обратитесь в @ByMeVPNSupportBot "
                    "для проверки возврата.",
                )
            except Exception:
                logger.warning("Could not notify erased user %d about late payment", user_id)
    return True


def _recurring_terms_for_saved_method(metadata: dict, paid_amount: int, paid_days: int, devices: int) -> tuple[int, int] | None:
    """Validate the disclosed *future* billing quote, not today's promo amount.

    Legacy invoices without a quote keep the terms that were disclosed at
    their creation time. A mismatched new quote never becomes a recurring debit.
    """
    raw_amount = metadata.get("auto_renew_recurring_price_rub")
    raw_days = metadata.get("auto_renew_recurring_days")
    if raw_amount is None and raw_days is None:
        return (paid_amount, paid_days) if paid_amount > 0 and paid_days > 0 else None
    if raw_amount is None or raw_days is None:
        return None
    from constants import get_price_for_months, VALID_DEVICE_LIMITS
    try:
        months = int(metadata.get("months", 0))
        if months not in (1, 3, 6, 12) or int(devices) not in VALID_DEVICE_LIMITS:
            return None
        expected_quotes = {
            get_price_for_months(months, devices),
        }
        from constants import get_legacy_price_for_months, get_previous_price_for_months
        expected_quotes.add(get_legacy_price_for_months(months, devices))
        expected_quotes.add(get_previous_price_for_months(months, devices))
        quote = (int(raw_amount), int(raw_days))
        if quote not in expected_quotes:
            return None
        return quote
    except (ValueError, TypeError, OverflowError):
        return None


def _paid_trial_renewal_terms_valid(
    metadata: dict, paid_amount: int, paid_days: int, devices: int,
) -> bool:
    """Accept a trial with or without explicit auto-renew consent.

    A consented order must carry the canonical recurring quote. An order
    without consent must not carry any recurring quote metadata at all.
    """
    from constants import get_price_for_months

    has_renewal_consent = metadata.get("auto_renew_consent") == "1"
    recurring_quote = _recurring_terms_for_saved_method(
        metadata, paid_amount, paid_days, devices,
    )
    if has_renewal_consent:
        return recurring_quote == get_price_for_months(1, 2)
    return (
        metadata.get("auto_renew_recurring_price_rub") is None
        and metadata.get("auto_renew_recurring_days") is None
    )


def _is_bymevpn_payment_metadata(metadata) -> bool:
    """Return True only for invoices created by this bot.

    The merchant account can also receive invoices from other services that
    share the same YooKassa shop. Those are not ours to fulfil: they carry
    another CMS's metadata and must be skipped quietly instead of being
    reported as broken ByMeVPN payments.

    New invoices carry ``metadata["service"] == "bymevpn"``. Legacy invoices
    created before that marker existed always carry ``days`` (see
    ``payments.create_yookassa_payment`` / ``charge_yookassa_recurrent``).
    """
    if not isinstance(metadata, dict):
        return False
    if metadata.get("service") == "bymevpn":
        return True
    # Explicit markers written by the other CMS using the shared shop.
    if metadata.get("cms_name") or metadata.get("tariff_key"):
        return False
    return "days" in metadata


async def _process_miniapp_gift_payment(
    bot: Bot, payment_id: str, payment: dict,
) -> None:
    """Confirm a Mini App gift order and hand the gift code to its buyer."""
    from miniapp_gifts import get_gift_by_invoice, mark_gift_paid

    gift = await get_gift_by_invoice(payment_id)
    if not gift:
        logger.error("Gift invoice %s has no matching order", payment_id)
        await _notify_admin(bot, f"⚠️ Платёж подарка {payment_id}: заказ не найден. Требуется сверка.")
        return
    try:
        buyer = int(gift["buyer_user_id"])
        days = int(gift["days"])
        amount = int(gift["amount_rub"])
    except (TypeError, ValueError):
        logger.error("Gift invoice %s has invalid order data", payment_id)
        return
    # Bind the verified provider payment to the order it claims to pay. The
    # invoice id already links them, but a mismatched amount or gift code means
    # the order was tampered with and must be reconciled by hand.
    metadata = payment.get("metadata") if isinstance(payment, dict) else None
    metadata = metadata if isinstance(metadata, dict) else {}
    expected_code = str(metadata.get("gift_code") or "")
    try:
        paid_kop = int(round(float((payment.get("amount") or {}).get("value") or 0) * 100))
    except (TypeError, ValueError, AttributeError):
        paid_kop = 0
    if (expected_code and expected_code != str(gift["code"])) or paid_kop != amount * 100:
        logger.error(
            "Gift invoice %s does not match its verified payment (paid_kop=%s expected_kop=%s)",
            payment_id, paid_kop, amount * 100,
        )
        await _notify_admin(
            bot,
            f"⚠️ Платёж подарка {payment_id}: сумма или код не совпадают с заказом. Требуется сверка.",
        )
        return
    await mark_gift_paid(payment_id, gift["code"])
    try:
        from database import record_payment_idempotent

        await record_payment_idempotent(
            user_id=buyer,
            amount=amount,
            currency="RUB",
            method="yookassa",
            days=days,
            payload=payment_id,
            status="success",
            tariff=f"Подарок {days} дней ({int(gift['devices'])} устр.)",
            devices=int(gift["devices"]),
            provider="yookassa",
            provider_payment_id=payment_id,
        )
    except Exception as exc:
        logger.warning("Gift payment ledger write failed for %s (%s)", payment_id, type(exc).__name__)
    try:
        await bot.send_message(
            chat_id=buyer,
            text=(
                "🎁 <b>Подарок оплачен!</b>\n\n"
                f"Код подарка: <code>{gift['code']}</code>\n"
                f"Подписка: {days} дней на {int(gift['devices'])} устройства.\n\n"
                "Отправьте код другу в Telegram — он активирует подписку в своём аккаунте."
            ),
            parse_mode="HTML",
        )
    except Exception as notify_e:
        logger.debug("Gift notification failed for user %s: %s", buyer, notify_e)


async def _process_miniapp_card_verification(
    bot: Bot, payment_id: str, payment: dict,
) -> None:
    """Store the verified card for its owner and refund the verification hold."""
    from miniapp_cards import fulfil_card_verification

    linked = await fulfil_card_verification(payment)
    if not linked:
        await _notify_admin(
            bot,
            f"⚠️ Не удалось сохранить карту по платежу {payment_id}. Проверьте сохранённый способ оплаты.",
        )
        return
    metadata = payment.get("metadata") or {}
    try:
        user_id = int(metadata.get("user_id") or 0)
    except (TypeError, ValueError):
        user_id = 0
    try:
        await bot.send_message(
            chat_id=user_id,
            text=(
                "✅ <b>Новая карта привязана</b>\n\n"
                "Проверочный платёж вернётся в течение нескольких минут. "
                "Списания подписки теперь проходят по новой карте."
            ),
            parse_mode="HTML",
        )
    except Exception as notify_e:
        logger.debug("Card verification notification failed for user %s: %s", user_id, notify_e)


async def _process_payment(bot: Bot, payment_id: str, verified_payment: Optional[dict] = None) -> None:
    """
    Verify and process a succeeded YooKassa payment.
    Fully idempotent — safe to call multiple times for the same payment_id.
    """
    try:
        # ── Step 1: Re-fetch from YooKassa to verify (never trust webhook body) ──
        payment = verified_payment or await _fetch_yookassa_payment(payment_id)
        if not payment:
            logger.error("Webhook: could not verify payment %s", payment_id)
            return

        if payment.get("status") != "succeeded":
            logger.info("Webhook: payment %s status=%s, skipping", payment_id, payment.get("status"))
            if payment.get("status") == "canceled":
                # Stop polling a checkout that can no longer become paid.
                from database import delete_yookassa_pending
                await delete_yookassa_pending(payment_id)
            return

        # Device upgrades are a different, one-time zero-day product. Route
        # them BEFORE the ordinary subscription minimum-days validation.
        metadata_for_purpose = payment.get("metadata") or {}
        if isinstance(metadata_for_purpose, dict) and metadata_for_purpose.get("purpose") == "device_upgrade":
            from handlers.device_upgrades import process_provider_device_upgrade
            await process_provider_device_upgrade(
                bot, "yookassa", str(payment_id), payment,
            )
            return

        # Mini App products: a gift never extends the buyer's own access, and
        # a saved-card check only replaces the stored payment method. Both are
        # routed before the ordinary subscription fulfilment.
        purpose = str(metadata_for_purpose.get("purpose") or "") if isinstance(metadata_for_purpose, dict) else ""
        if purpose == "whitelist_package":
            from whitelist_packages import process_whitelist_payment
            await process_whitelist_payment(bot, str(payment_id), payment)
            return
        if purpose == "gift":
            await _process_miniapp_gift_payment(bot, str(payment_id), payment)
            return
        if purpose == "card_verify":
            await _process_miniapp_card_verification(bot, str(payment_id), payment)
            return

        # ── Step 2: Read the legacy processed marker, but do not trust it alone ──
        # Older code paths could write this marker before successful delivery.
        # The payment ledger below is the source of truth for fulfillment status.
        already_marked_processed = await is_yookassa_processed(payment_id)
        if already_marked_processed:
            logger.warning(
                "Webhook: payment %s has a processed marker; verifying ledger state",
                payment_id,
            )

        # ── Step 3: Extract metadata ──
        metadata = payment.get("metadata", {})
        # Provider metadata can contain PII and user-controlled text.
        # Only payment IDs and explicit validation outcomes belong in logs.
        logger.info("Webhook: verifying payment_id=%s", payment_id)

        # A shared merchant account may also receive invoices from another
        # service. They have no ByMeVPN fulfillment fields, so silently skip
        # them instead of alerting the owner on every monitor retry.
        if not _is_bymevpn_payment_metadata(metadata):
            logger.info(
                "Webhook: skipping foreign YooKassa payment %s (not created by ByMeVPN)",
                payment_id,
            )
            return

        try:
            user_id = int(metadata["user_id"])
            raw_days = int(metadata["days"])
            devices = int(metadata.get("devices", 1))
        except (KeyError, ValueError, TypeError) as e:
            logger.error("Webhook: invalid metadata for payment %s (%s)", payment_id, type(e).__name__)
            await _notify_admin(bot, f"⚠️ YooKassa payment {payment_id}: некорректные метаданные. Требуется сверка.")
            return

        from constants import normalize_days
        days = normalize_days(raw_days)
        if user_id <= 0 or days is None:
            logger.error("Webhook: invalid user_id/days for payment %s: user=%s days=%s", payment_id, user_id, raw_days)
            await _notify_admin(bot, f"⚠️ YooKassa payment {payment_id}: invalid user_id/days in metadata")
            return

        # Validate devices with single source of truth
        from constants import validate_device_limit
        devices = validate_device_limit(devices)

        amount_data = payment.get("amount") or {}
        amount_str = amount_data.get("value", "0")
        currency = amount_data.get("currency")
        try:
            amount_decimal = Decimal(str(amount_str))
        except (InvalidOperation, ValueError, TypeError):
            amount_decimal = Decimal("0")

        # A succeeded payment must still match our currency and integer-ruble
        # accounting model. Never truncate a fractional amount or silently
        # reinterpret a foreign-currency payment as RUB.
        if currency != "RUB" or not amount_decimal.is_finite() or amount_decimal <= 0 or amount_decimal != amount_decimal.to_integral_value():
            logger.error(
                "Webhook: invalid amount/currency for payment %s: amount=%r currency=%r",
                payment_id, amount_str, currency,
            )
            await _notify_admin(
                bot,
                f"⚠️ Платёж YooKassa {payment_id}: некорректная сумма/валюта ({amount_str} {currency}); автоматическая выдача остановлена.",
            )
            return
        amount_rub = int(amount_decimal)
        if metadata.get("paid_trial") == "1":
            claim_id = str(metadata.get("trial_claim_id") or "")
            renewal_terms_valid = _paid_trial_renewal_terms_valid(
                metadata, amount_rub, days, devices,
            )
            if (
                amount_rub != 10 or days != 7 or devices != 2
                or int(metadata.get("months") or 0) != 1
                or not renewal_terms_valid
                or not claim_id or len(claim_id) > 128
            ):
                logger.error("Paid trial invoice %s has invalid immutable terms", payment_id)
                await _notify_admin(
                    bot,
                    f"Платёж {payment_id}: параметры пробного тарифа не совпали с условиями. Автоматическая выдача остановлена.",
                )
                return
        expected_amount = metadata.get("amount_rub")
        if expected_amount is not None:
            try:
                expected_amount_decimal = Decimal(str(expected_amount))
            except (InvalidOperation, ValueError, TypeError):
                expected_amount_decimal = Decimal("0")
            if (
                not expected_amount_decimal.is_finite()
                or expected_amount_decimal <= 0
                or expected_amount_decimal != expected_amount_decimal.to_integral_value()
                or amount_decimal != expected_amount_decimal
            ):
                logger.error(
                    "Webhook: amount mismatch for payment %s: received=%s expected=%s",
                    payment_id, amount_str, expected_amount,
                )
                await _notify_admin(
                    bot,
                    f"⚠️ Платёж YooKassa {payment_id}: сумма {amount_str} ₽ не совпадает с ожидаемой {expected_amount} ₽. Автоматическая выдача остановлена.",
                )
                return

        # Mobile checkouts have a separate durable request record. Before
        # fulfillment, bind the verified invoice back to that owner and plan.
        # The amount stays the one recorded on the provider invoice at creation.
        # Telegram bot payments do not carry app_payment=1 and retain their
        # existing fulfillment contract.
        mobile_order_valid = await _mobile_yookassa_order_matches_for_payment(
            payment, payment_id, user_id, days, devices, amount_rub, metadata,
        )
        if not mobile_order_valid:
            logger.error("Mobile YooKassa invoice did not match its durable server-owned order")
            await _notify_admin(bot, "⚠️ Данные мобильного платежа не совпали с сохранённым тарифом. Автоматическая выдача остановлена.")
            return

        # Bind a renewal to the key selected when checkout started. Older
        # checkout metadata may omit it; in that case mirror deliver_key's
        # deterministic latest-expiry selection. Never use list position.
        target_key_id = None
        raw_key_id = metadata.get("key_id")
        if raw_key_id not in (None, ""):
            try:
                target_key_id = int(raw_key_id)
            except (TypeError, ValueError):
                target_key_id = 0
            from database import get_key_by_id
            selected_key = await get_key_by_id(target_key_id) if target_key_id > 0 else None
            if not selected_key or selected_key.get("user_id") != user_id:
                logger.error("YooKassa payment %s has invalid subscription binding", payment_id)
                await _notify_admin(bot, "⚠️ Платёж YooKassa содержит неверную привязку подписки. Автоматическая выдача остановлена.")
                return
        else:
            from database import get_user_keys
            now = int(time.time())
            existing_keys = await get_user_keys(user_id)
            extendable = [k for k in existing_keys if int(k.get("expiry") or 0) > now - 7 * 86400]
            if extendable:
                target_key_id = max(extendable, key=lambda k: int(k.get("expiry") or 0))["id"]

        is_autorenew = metadata.get("auto_renew") == "1"
        if is_autorenew and target_key_id is None:
            logger.error("Auto-renew payment %s has no unambiguous subscription binding", payment_id)
            await _notify_admin(bot, "⚠️ Автоплатёж YooKassa не связан с подпиской. Автоматическая выдача остановлена.")
            return

        logger.info(
            "Webhook: processing payment %s — user=%d days=%d devices=%d amount=%d",
            payment_id, user_id, days, devices, amount_rub,
        )

        if await _quarantine_deleted_account_payment(
            bot, provider="yookassa", payment_id=payment_id,
            user_id=user_id, amount_rub=amount_rub, days=days, devices=devices,
        ):
            return

        from database import (
            record_payment_idempotent, update_payment_status,
            delete_yookassa_pending,
        )

        # Idempotent DB record
        tariff_name = (
            "Пробный доступ · 7 дней"
            if metadata.get("paid_trial") == "1"
            else f"Подписка {days} дней ({devices} устр.)"
        )
        is_new, pay_db_id = await record_payment_idempotent(
            user_id=user_id,
            amount=amount_rub,
            currency="RUB",
            method="yookassa",
            days=days,
            payload=payment_id,
            status="processing",
            tariff=tariff_name,
            devices=devices,
            provider="yookassa",
            provider_payment_id=payment_id,
        )

        if is_new and already_marked_processed:
            # A legacy marker exists but there is no ledger row to prove whether
            # access was delivered. Never re-deliver blindly: this is ambiguous.
            await update_payment_status(pay_db_id, "recovery_required")
            logger.error(
                "Webhook: payment %s has a legacy processed marker but no ledger row; manual reconciliation required",
                payment_id,
            )
            await _notify_admin(
                bot,
                f"⚠️ Платёж YooKassa {payment_id}: есть старый processed-маркер, но нет записи в журнале платежей. Автоматическую выдачу остановил — нужна ручная сверка.",
            )
            return

        if not is_new:
            # A unique payment row may exist from an earlier attempt that
            # failed during provisioning. Only a confirmed success is safe to
            # acknowledge as processed. Retry explicit failures; quarantine an
            # interrupted "processing" row rather than silently losing a paid
            # order or blindly extending the subscription twice.
            from database import get_db
            db = await get_db()
            cur = await db.execute("SELECT status FROM payments WHERE id=?", (pay_db_id,))
            status_row = await cur.fetchone()
            existing_status = status_row[0] if status_row else None
            if existing_status == "success":
                logger.info("Webhook: payment %s already fulfilled in DB", payment_id)
                await mark_yookassa_processed(payment_id)
                return
            if existing_status == "failed":
                logger.warning("Webhook: retrying failed provisioning for payment %s", payment_id)
                await update_payment_status(pay_db_id, "processing")
            elif existing_status == "recovery_required":
                logger.warning("Webhook: payment %s awaits manual reconciliation", payment_id)
                return
            else:
                logger.error(
                    "Webhook: payment %s has interrupted status %r; requires reconciliation",
                    payment_id, existing_status,
                )
                await update_payment_status(pay_db_id, "recovery_required")
                await _notify_admin(
                    bot,
                    f"⚠️ Платёж {payment_id} уже записан со статусом {existing_status!r}, но не подтверждена выдача. Автоматически не повторяю, чтобы не продлить подписку дважды; нужна сверка.",
                )
                return

        if metadata.get("paid_trial") == "1":
            from database import claim_trial_claim_fulfillment
            if not await claim_trial_claim_fulfillment(
                user_id, claim_id, "yookassa", str(payment_id),
            ):
                await update_payment_status(pay_db_id, "recovery_required")
                await _notify_admin(
                    bot,
                    f"⚠️ Пробный платёж YooKassa {payment_id}: другая ссылка уже выбрана для выдачи. Нужна проверка/возврат.",
                )
                try:
                    await bot.send_message(
                        user_id,
                        "Оплата получена, но пробный доступ уже оформляется по другому счёту. Не оплачивайте повторно; обратитесь в @ByMeVPNSupportBot для проверки платежа.",
                    )
                except Exception:
                    pass
                return

        # Deliver or extend key immediately without blocking on user input
        success = await deliver_key(
            bot=bot,
            user_id=user_id,
            chat_id=user_id,
            config_name=f"ByMeVPN_{user_id}",
            days=days,
            limit_ip=devices,
            is_paid=True,
            amount=amount_rub,
            currency="RUB",
            method="yookassa",
            payload=payment_id,
            extend_existing=True,
            target_key_id=target_key_id,
        )

        if success:
            if metadata.get("paid_trial") == "1":
                from database import complete_trial_claim
                claim_id = str(metadata.get("trial_claim_id") or "")
                if not claim_id or not await complete_trial_claim(user_id, claim_id):
                    await update_payment_status(pay_db_id, "recovery_required")
                    await _notify_admin(
                        bot,
                        f"Пробный платёж {payment_id} выдан, но резерв пробного тарифа не подтверждён. Нужна ручная сверка.",
                    )
                    return
            if _uses_legacy_mobile_v2_order_ledger(metadata) and not await _mark_mobile_v2_yookassa_fulfilled(payment_id):
                await update_payment_status(pay_db_id, "recovery_required")
                await _notify_admin(bot, "⚠️ Подписка выдана, но мобильный статус платежа не удалось сохранить. Нужна ручная сверка.")
                return
            await update_payment_status(pay_db_id, "success")
            await mark_yookassa_processed(payment_id)
            if metadata.get("paid_trial") == "1":
                from database import log_analytics_event_once
                await log_analytics_event_once(
                    user_id, "paid_trial_activated", details=str(payment_id),
                )
            try:
                await delete_yookassa_pending(payment_id)
            except Exception:
                pass
            promo_code = metadata.get("promo_code")
            if promo_code:
                from payments import record_fulfilled_promo
                await record_fulfilled_promo(bot, promo_code, user_id, "yookassa", payment_id)
            logger.info("YooKassa payment %s successfully fulfilled for user %d", payment_id, user_id)

            # Auto-renew handling: use the exact key targeted by delivery.
            from database import (
                get_user_keys,
                save_auto_renew_subscription,
                update_auto_renew_charge_success_by_user_key,
            )
            user_keys = await get_user_keys(user_id)
            key_id = target_key_id
            if key_id is None and len(user_keys) == 1:
                key_id = user_keys[0]["id"]
            if key_id is None and user_keys:
                logger.warning(
                    "Skipping saved payment method for user %d: checkout has no unique subscription binding",
                    user_id,
                )

            if is_autorenew:
                await update_auto_renew_charge_success_by_user_key(user_id, key_id, days, amount_rub)
                try:
                    await bot.send_message(
                        chat_id=user_id,
                        text=(
                            f"🔄 <b>Автопродление выполнено успешно!</b>\n\n"
                            f"Сумма: <b>{amount_rub} ₽</b>\n"
                            f"Подписка продлена на: <b>{days} дней</b> ({devices} устр.)\n\n"
                            f"VPN продолжает работать без перебоев!"
                        ),
                        parse_mode="HTML",
                    )
                except Exception as notify_e:
                    logger.debug("Failed to send autorenew notification to user %d: %s", user_id, notify_e)
            else:
                pm = payment.get("payment_method") or {}
                recurring_terms = _recurring_terms_for_saved_method(
                    metadata, amount_rub, days, devices
                ) if metadata.get("auto_renew_consent") == "1" else None
                if metadata.get("auto_renew_consent") == "1" and recurring_terms is None:
                    logger.error("YooKassa payment %s has an invalid renewal quote; refusing recurring enrollment", payment_id)
                if (
                    pm.get("saved") and pm.get("id") and key_id is not None
                    and metadata.get("auto_renew_consent") == "1"
                    and recurring_terms is not None
                ):
                    pm_id = pm["id"]
                    pm_title = pm.get("title", "")
                    pm_type = pm.get("type", "bank_card")
                    months = int(metadata.get("months", 1))
                    await save_auto_renew_subscription(
                        user_id=user_id,
                        key_id=key_id,
                        payment_method_id=pm_id,
                        payment_method_title=pm_title,
                        payment_method_type=pm_type,
                        months=months,
                        days=recurring_terms[1],
                        devices=devices,
                        amount_rub=recurring_terms[0],
                    )
                    logger.info("Saved auto-renew subscription for user %d (key=%s)", user_id, key_id)
                    try:
                        await bot.send_message(
                            chat_id=user_id,
                            text=(
                                f"🔄 <b>Автопродление подключено</b>\n\n"
                                f"Следующее списание: <b>{recurring_terms[0]} ₽</b> "
                                f"за {recurring_terms[1]} дней по окончании оплаченного срока.\n"
                                "Отключить можно в настройках подписки."
                            ),
                            parse_mode="HTML",
                        )
                    except Exception as notify_e:
                        logger.debug("Failed to send autorenew confirmation to user %d: %s", user_id, notify_e)
                elif metadata.get("auto_renew_consent") == "1":
                    try:
                        await bot.send_message(
                            chat_id=user_id,
                            text=(
                                "Подписка активирована, но сохранить способ оплаты не удалось. "
                                "Автопродление не включено; после окончания срока продлите подписку вручную."
                            ),
                        )
                    except Exception as notify_e:
                        logger.debug("Failed to send one-time renewal fallback to user %d: %s", user_id, notify_e)

            # Introductory trial payments do not qualify for the referral purchase bonus.
            if metadata.get("paid_trial") != "1":
                from referral_system_new import award_referral_for_payment
                await award_referral_for_payment(
                    user_id, payment_id, amount=amount_rub, bot=bot,
                    provider="yookassa", currency="RUB",
                )
        else:
            await update_payment_status(pay_db_id, "failed")
            logger.error("YooKassa payment %s provisioning failed for user %d", payment_id, user_id)
            await _notify_admin(bot, f"⚠️ Не удалось выдать VPN по платежу YooKassa {payment_id} (user {user_id}). Статус помечен как failed.")

    except Exception as e:
        correlation_id = uuid.uuid4().hex[:12]
        logger.error(
            "Webhook payment processing failed: provider=YooKassa payment_id=%s correlation_id=%s error_type=%s error_detail=%s",
            payment_id, correlation_id, type(e).__name__, _redact_payment_exception(e),
        )
        try:
            await _notify_admin(
                bot, _format_admin_processing_error(
                    "YooKassa", payment_id, e, correlation_id=correlation_id,
                ),
            )
        except Exception as notify_error:
            logger.warning(
                "Could not send YooKassa processing alert: correlation_id=%s error_type=%s",
                correlation_id, type(notify_error).__name__,
            )


def _crypto_invoice_matches_pending(invoice: dict, pending: dict) -> bool:
    """Verify paid invoice amount and metadata against the server's durable order."""
    if invoice.get("currency_type") != "fiat" or invoice.get("fiat") != "RUB":
        return False
    try:
        actual = Decimal(str(invoice.get("amount")))
        expected = Decimal(str(pending.get("amount_rub")))
        if not actual.is_finite() or actual != expected:
            return False
    except (InvalidOperation, TypeError, ValueError):
        return False
    expected_payload = pending.get("payload")
    if expected_payload and invoice.get("payload") != expected_payload:
        return False
    return True


def _crypto_pending_promo(pending: dict) -> str | None:
    """Read a Telegram-order promo only from its verified durable payload."""
    payload = pending.get("payload") or ""
    parts = payload.split(":", 3)
    if len(parts) != 4:
        return None
    expected = (str(pending.get("user_id")), str(pending.get("days")), str(pending.get("devices")))
    if tuple(parts[:3]) != expected:
        return None
    return parts[3] or None


async def _process_crypto_invoice(bot: Bot, invoice: dict) -> None:
    """
    Process a Crypto Bot (@send) invoice reported as paid by CryptoPaymentMonitor.
    Fully idempotent — safe to call multiple times for the same invoice_id.

    Mirrors _process_payment() for YooKassa: verify status, deduplicate,
    and provision the paid subscription immediately without a post-payment
    input step.
    """
    from database import (
        is_crypto_processed, mark_crypto_processed,
        get_crypto_pending, add_crypto_pending,
    )

    invoice_id = invoice.get("invoice_id")
    if invoice_id is None:
        return

    try:
        if invoice.get("status") != "paid":
            return

        # A paid device upgrade never issues or extends a subscription.
        # Check BOTH the provider payload and our durable pending record so
        # a corrupted provider payload cannot fall through to normal delivery.
        pending_for_purpose = await get_crypto_pending(invoice_id)
        if (
            str(invoice.get("payload") or "").startswith("devup_")
            or str((pending_for_purpose or {}).get("payload") or "").startswith("devup_")
        ):
            from handlers.device_upgrades import process_provider_device_upgrade
            await process_provider_device_upgrade(
                bot, "cryptobot", str(invoice_id), invoice,
            )
            return

        already_marked_processed = await is_crypto_processed(invoice_id)

        # Look up the ledger before trusting a legacy marker. Successful ledger
        # records are authoritative; ambiguous/missing records must not be
        # blindly fulfilled because that could extend access twice.
        from database import get_db
        db = await get_db()
        cur = await db.execute(
            "SELECT id, status FROM payments WHERE provider = ? AND provider_payment_id = ?",
            ("cryptobot", str(invoice_id)),
        )
        ledger_row = await cur.fetchone()
        if already_marked_processed and ledger_row and ledger_row[1] == "success":
            logger.info("Crypto monitor: invoice %s already fulfilled in ledger", invoice_id)
            return
        if already_marked_processed and not ledger_row:
            logger.error("Crypto monitor: invoice %s has processed marker but no payment ledger row", invoice_id)
            await _notify_admin(
                bot,
                f"⚠️ Crypto Bot инвойс {invoice_id}: есть старый processed-маркер, но нет записи в журнале платежей. Нужна ручная сверка.",
            )
            return
        if already_marked_processed and ledger_row and ledger_row[1] == "recovery_required":
            logger.warning("Crypto monitor: invoice %s awaits manual reconciliation", invoice_id)
            return

        # Look up what we recorded when the invoice was created. Provider status
        # alone is not enough: the invoice must match the server-owned order.
        pending = await get_crypto_pending(invoice_id)
        if not pending:
            logger.error("Crypto monitor: no pending record for invoice %s — cannot deliver", invoice_id)
            await _notify_admin(bot, f"⚠️ Оплаченный Crypto Bot инвойс {invoice_id} без pending-записи")
            return
        if not _crypto_invoice_matches_pending(invoice, pending):
            from database import record_payment_idempotent, update_payment_status

            _, payment_row_id = await record_payment_idempotent(
                user_id=pending["user_id"],
                amount=pending["amount_rub"],
                currency="RUB",
                method="cryptobot",
                days=pending["days"],
                payload=str(invoice_id),
                status="recovery_required",
                tariff=f"Подписка {pending['days']} дней ({pending['devices']} устр.)",
                devices=pending["devices"],
                provider="cryptobot",
                provider_payment_id=str(invoice_id),
            )
            await update_payment_status(payment_row_id, "recovery_required")
            if not ledger_row or ledger_row[1] != "recovery_required":
                logger.error("Crypto invoice %s does not match its stored order; fulfillment blocked", invoice_id)
                await _notify_admin(
                    bot,
                    f"⚠️ Crypto Bot инвойс {invoice_id}: сумма, валюта или данные заказа не совпадают. Выдача остановлена для сверки.",
                )
            return

        trial_claim_id = None
        pending_payload = str(pending.get("payload") or "")
        if pending_payload.startswith("trial:"):
            trial_parts = pending_payload.split(":")
            if (
                len(trial_parts) != 3 or not trial_parts[1].isdigit()
                or int(trial_parts[1]) != int(pending["user_id"])
                or int(pending["days"]) != 7
                or int(pending["devices"]) != 2
                or int(pending["amount_rub"]) != 10
            ):
                logger.error("Crypto Bot trial invoice %s has invalid stored order terms", invoice_id)
                await _notify_admin(bot, f"⚠️ Crypto Bot пробник {invoice_id}: некорректные данные заказа.")
                return
            trial_claim_id = trial_parts[2]
        # Mobile Crypto Pay invoices carry an opaque per-request payload. Bind
        # those invoices to the owner-scoped mobile request and verify the
        # server catalog terms before the shared provisioning path runs.
        if str(pending.get("payload") or "").startswith("bm1_"):
            if not await _mobile_crypto_order_matches(str(invoice_id), pending):
                logger.error("Mobile Crypto invoice does not match its server-owned checkout terms")
                await _notify_admin(bot, "⚠️ Данные мобильного Crypto Bot платежа не совпали с тарифом. Выдача остановлена.")
                return

        user_id = pending["user_id"]
        days = pending["days"]
        devices = pending["devices"]
        amount_rub = pending["amount_rub"]

        logger.info(
            "Crypto monitor: processing invoice %s — user=%d days=%d devices=%d amount=%d",
            invoice_id, user_id, days, devices, amount_rub,
        )

        # Validate devices with single source of truth
        from constants import validate_device_limit
        devices = validate_device_limit(devices)

        from database import (
            record_payment_idempotent, update_payment_status,
            delete_crypto_pending,
        )

        if await _quarantine_deleted_account_payment(
            bot, provider="cryptobot", payment_id=str(invoice_id),
            user_id=user_id, amount_rub=amount_rub, days=days, devices=devices,
        ):
            return

        tariff_name = (
            "Пробный доступ · 7 дней"
            if trial_claim_id
            else f"Подписка {days} дней ({devices} устр.)"
        )
        is_new, pay_db_id = await record_payment_idempotent(
            user_id=user_id,
            amount=amount_rub,
            currency="RUB",
            method="cryptobot",
            days=days,
            payload=str(invoice_id),
            status="processing",
            tariff=tariff_name,
            devices=devices,
            provider="cryptobot",
            provider_payment_id=str(invoice_id),
        )

        if is_new and already_marked_processed:
            await update_payment_status(pay_db_id, "recovery_required")
            logger.error(
                "Crypto monitor: invoice %s has a legacy processed marker but no ledger row; manual reconciliation required",
                invoice_id,
            )
            await _notify_admin(
                bot,
                f"⚠️ Crypto Bot инвойс {invoice_id}: старый processed-маркер без записи в журнале платежей. Автоматическую выдачу остановил — нужна ручная сверка.",
            )
            return

        if not is_new:
            from database import get_db
            db = await get_db()
            cur = await db.execute("SELECT status FROM payments WHERE id=?", (pay_db_id,))
            status_row = await cur.fetchone()
            existing_status = status_row[0] if status_row else None
            if existing_status == "success":
                logger.info("Crypto monitor: invoice %s already fulfilled in DB", invoice_id)
                await mark_crypto_processed(invoice_id)
                return
            if existing_status == "failed":
                logger.warning("Crypto monitor: retrying failed provisioning for invoice %s", invoice_id)
                await update_payment_status(pay_db_id, "processing")
            elif existing_status == "recovery_required":
                logger.warning("Crypto monitor: invoice %s awaits manual reconciliation", invoice_id)
                return
            else:
                logger.error("Crypto monitor: invoice %s has interrupted status %r; requires reconciliation", invoice_id, existing_status)
                await update_payment_status(pay_db_id, "recovery_required")
                await _notify_admin(
                    bot,
                    f"⚠️ Crypto Bot инвойс {invoice_id} уже записан со статусом {existing_status!r}, но выдача не подтверждена. Нужна сверка.",
                )
                return

        if trial_claim_id:
            from database import claim_trial_claim_fulfillment
            if not await claim_trial_claim_fulfillment(
                user_id, trial_claim_id, "cryptobot", str(invoice_id),
            ):
                await update_payment_status(pay_db_id, "recovery_required")
                await _notify_admin(
                    bot,
                    f"⚠️ Пробный платёж CryptoBot {invoice_id}: другая ссылка уже выбрана для выдачи. Нужна проверка/возврат.",
                )
                try:
                    await bot.send_message(
                        user_id,
                        "Оплата получена, но пробный доступ уже оформляется по другому счёту. Не оплачивайте повторно; обратитесь в @ByMeVPNSupportBot для проверки платежа.",
                    )
                except Exception:
                    pass
                return

        success = await deliver_key(
            bot=bot,
            user_id=user_id,
            chat_id=user_id,
            config_name=f"ByMeVPN_{user_id}",
            days=days,
            limit_ip=devices,
            is_paid=True,
            amount=amount_rub,
            currency="RUB",
            method="cryptobot",
            payload=str(invoice_id),
            extend_existing=True,
        )

        if success:
            if trial_claim_id:
                from database import complete_trial_claim
                if not await complete_trial_claim(user_id, trial_claim_id):
                    await update_payment_status(pay_db_id, "recovery_required")
                    await _notify_admin(
                        bot,
                        f"⚠️ Crypto Bot пробник {invoice_id} выдан, но резерв не подтверждён. Нужна ручная сверка.",
                    )
                    return
            await update_payment_status(pay_db_id, "success")
            if trial_claim_id:
                from database import log_analytics_event_once
                await log_analytics_event_once(
                    user_id, "paid_trial_activated", details=str(invoice_id),
                )
            promo_code = _crypto_pending_promo(pending)
            if promo_code:
                from payments import record_fulfilled_promo
                await record_fulfilled_promo(bot, promo_code, user_id, "cryptobot", str(invoice_id))
            await mark_crypto_processed(invoice_id)
            try:
                await delete_crypto_pending(invoice_id)
            except Exception:
                pass
            logger.info("CryptoBot invoice %s successfully fulfilled for user %d", invoice_id, user_id)

            # Introductory trial payment does not count as a regular referral purchase.
            if not trial_claim_id:
                from referral_system_new import award_referral_for_payment
                await award_referral_for_payment(
                    user_id, str(invoice_id), amount=amount_rub, bot=bot,
                    provider="cryptobot", currency="RUB",
                )
        else:
            await update_payment_status(pay_db_id, "failed")
            logger.error("CryptoBot invoice %s provisioning failed for user %d", invoice_id, user_id)
            await _notify_admin(bot, f"⚠️ Не удалось выдать VPN по CryptoBot инвойсу {invoice_id} (user {user_id}). Статус помечен как failed.")

    except Exception as e:
        correlation_id = uuid.uuid4().hex[:12]
        logger.error(
            "CryptoBot invoice processing failed: payment_id=%s correlation_id=%s error_type=%s error_detail=%s",
            invoice_id, correlation_id, type(e).__name__, _redact_payment_exception(e),
        )
        try:
            await _notify_admin(
                bot, _format_admin_processing_error(
                    "CryptoBot", invoice_id, e, correlation_id=correlation_id,
                ),
            )
        except Exception as notify_error:
            logger.warning(
                "Could not send CryptoBot processing alert: correlation_id=%s error_type=%s",
                correlation_id, type(notify_error).__name__,
            )


def _format_admin_processing_error(
    provider: str, payment_id: str, error: Exception, *,
    correlation_id: str | None = None,
) -> str:
    """Build a bounded operator alert without raw exception/provider data."""
    from html import escape

    safe_provider = escape(str(provider)[:32])
    safe_payment_id = escape(str(payment_id)[:96])
    safe_error_type = escape(type(error).__name__[:64])
    safe_correlation_id = escape(str(correlation_id or uuid.uuid4().hex[:12])[:24])
    return (
        f"⚠️ Ошибка обработки платежа {safe_provider} "
        f"<code>{safe_payment_id}</code>. "
        f"Тип ошибки: <code>{safe_error_type}</code>. "
        f"ID для поиска: <code>{safe_correlation_id}</code>. "
        "Подробности доступны только в серверном логе."
    )


async def _notify_admin(bot: Bot, text: str) -> None:
    try:
        await bot.send_message(ADMIN_ID, text, parse_mode="HTML")
    except Exception as e:
        logger.error("Could not notify admin: %s", e)


# ---------------------------------------------------------------------------
# Server lifecycle
# ---------------------------------------------------------------------------

async def start_webhook_server(bot: Bot, dp: Dispatcher) -> None:
    """
    Start the uvicorn server as an asyncio task.

    NOTE: this only serves /webhook/yookassa (payment notifications).
    Telegram updates are received via long polling (see main.py,
    dp.start_polling) — we must NOT also call bot.set_webhook() for
    Telegram, since a bot cannot use both polling and a webhook at the
    same time (Telegram returns 409 Conflict on getUpdates once a webhook
    is set). The previous version of this function called bot.set_webhook()
    unconditionally, which silently broke polling for anyone running the
    bot the way main.py actually starts it.
    """
    global dispatcher
    dispatcher = dp
    app.state.bot = bot
    logger.info("Webhook module ready: dispatcher and bot registered for YooKassa processing")

    config = uvicorn.Config(
        app,
        host=WEBHOOK_HOST,
        port=WEBHOOK_PORT,
        log_level="warning",
        access_log=False,
    )
    server = _BackgroundUvicornServer(config)
    logger.info("Webhook server starting on %s:%d", WEBHOOK_HOST, WEBHOOK_PORT)
    await server.serve()


async def start_connection_tls_server() -> None:
    """Serve only the browser handoff pages over HTTPS on the dedicated port."""
    if not APP_CONNECT_TLS_CERT_FILE or not APP_CONNECT_TLS_KEY_FILE:
        raise RuntimeError("connection page TLS certificate is not configured")

    from pathlib import Path

    from fastapi import FastAPI, HTTPException
    from fastapi.responses import FileResponse, JSONResponse

    secure_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    secure_app.add_api_route("/connect", connection_choice_page, methods=["GET"])
    secure_app.add_api_route("/connect/metrics", collect_connection_page_metrics, methods=["POST"], include_in_schema=False)
    secure_app.add_api_route("/connect/checkout", connect_plan_checkout, methods=["GET"], include_in_schema=False)
    secure_app.add_api_route("/connect/device/delete", connect_device_delete, methods=["POST"], include_in_schema=False)
    secure_app.add_api_route("/whitelist/checkout", website_whitelist_checkout, methods=["GET"], include_in_schema=False)
    secure_app.add_api_route("/app/login", app_login_redirect, methods=["GET"])

    logo_path = Path(__file__).resolve().parent / "static" / "bymevpn-mark.png"
    asset_root = Path(__file__).resolve().parent / "static" / "app" / "assets"
    icon_assets = frozenset({
        "android.png", "apple.png", "bymevpn-logo.png", "bymevpn-mascot.webp", "happ.png", "incy.png", "koala.png", "linux.png",
        "v2raytun.png", "v2rayn.png", "windows.png",
        "hiddify.svg",
    })

    @secure_app.get("/app/logo", include_in_schema=False)
    async def secure_app_logo():
        if not logo_path.is_file():
            raise HTTPException(status_code=404, detail="Файл не найден")
        return FileResponse(
            logo_path,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"},
        )

    @secure_app.get("/app/assets/{asset_name}", include_in_schema=False)
    async def secure_app_brand_asset(asset_name: str):
        if asset_name not in icon_assets:
            raise HTTPException(status_code=404, detail="Файл не найден")
        root = asset_root.resolve()
        path = (root / asset_name).resolve()
        if path.parent != root or not path.is_file():
            raise HTTPException(status_code=404, detail="Файл не найден")
        media_type = (
            "image/svg+xml" if asset_name.endswith(".svg")
            else "image/webp" if asset_name.endswith(".webp") else "image/png"
        )
        cache_control = "public, max-age=31536000, immutable" if asset_name in {"bymevpn-logo.png", "bymevpn-mascot.webp"} else "public, max-age=86400"
        return FileResponse(
            path,
            media_type=media_type,
            headers={"Cache-Control": cache_control, "X-Content-Type-Options": "nosniff"},
        )

    @secure_app.get("/healthz")
    async def secure_health():
        return JSONResponse({"status": "ok"})

    config = uvicorn.Config(
        secure_app,
        host=APP_CONNECT_TLS_HOST,
        port=APP_CONNECT_TLS_PORT,
        ssl_certfile=APP_CONNECT_TLS_CERT_FILE,
        ssl_keyfile=APP_CONNECT_TLS_KEY_FILE,
        log_level="warning",
        access_log=False,
    )
    server = _BackgroundUvicornServer(config)
    logger.info("Connection page HTTPS server starting on %s:%d", APP_CONNECT_TLS_HOST, APP_CONNECT_TLS_PORT)
    await server.serve()
