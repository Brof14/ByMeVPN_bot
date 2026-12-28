"""
3x-ui API wrapper — управление VPN-пользователями через панель 3x-ui.
Использует py3xui AsyncApi (HTTP API).
"""

import logging
import uuid as uuid_lib
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse, quote
from ipaddress import ip_address
import asyncio
from contextvars import ContextVar

import httpx

from py3xui import AsyncApi, Client

from config import (
    PUBLIC_SUB_BASE_URL,
    XUI_API_URL,
    XUI_INBOUND_IDS,
    XUI_INBOUND_NAMES,
    XUI_PASSWORD,
    XUI_SUB_PATH,
    XUI_TLS_VERIFY,
    XUI_WHITELIST_INBOUND_ID,
    XUI_URL,
    XUI_USERNAME,
)

logger = logging.getLogger(__name__)

_GIB = 1024 ** 3
device_lookup_correlation = ContextVar("device_lookup_correlation", default="")


class XuiDeviceClientNotFound(ValueError):
    """The panel explicitly reports that the requested client does not exist."""


class XuiHwidDeleteUnsupported(RuntimeError):
    """The installed panel cannot remove one HWID without clearing other devices."""


def _device_client_not_found(exc: Exception) -> bool:
    return isinstance(exc, ValueError) and str(exc).strip().casefold() == (
        "response status is not successful, message: obtain (record not found)"
    )


def _inbound_record_missing(exc: Exception) -> bool:
    """The panel explicitly says the configured inbound no longer exists.

    Deleted inbounds must not turn a healthy provisioning run into a partial
    failure, but transport/auth errors still have to fail closed.
    """
    return isinstance(exc, ValueError) and "record not found" in str(exc).casefold()


def _device_lookup_failure(stage: str, exc: Exception) -> None:
    correlation = device_lookup_correlation.get()
    if not correlation:
        return
    if _device_client_not_found(exc):
        code = "record_not_found"
    elif isinstance(exc, (ValueError, TypeError)):
        code = "invalid_value"
    else:
        code = "unavailable"
    logger.warning("Device lookup stage=%s code=%s correlation_id=%s", stage, code, correlation)


def _inbound_name(inbound_id: int, inbound=None) -> str:
    """Prefer the live panel remark; use the verified map for safe fallback."""
    remark = getattr(inbound, "remark", None) if inbound is not None else None
    if isinstance(remark, str) and remark.strip():
        return remark.strip()
    return XUI_INBOUND_NAMES.get(inbound_id, f"ByMeVPN · {inbound_id}")


def _is_vless_inbound(inbound) -> bool:
    return str(getattr(inbound, "protocol", "")).strip().lower() == "vless"

# Connection pool for 3x-ui API
_api_pool: Optional[AsyncApi] = None
_api_lock = asyncio.Lock()
_API_LOGIN_ATTEMPTS = 3


def _is_authentication_error(exc: Exception) -> bool:
    """Return True for errors that make the cached panel session unusable."""
    status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    message = str(exc).lower()
    return (
        status in (401, 403)
        or "unauthorized" in message
        or "unauthenticated" in message
        or "session expired" in message
        or "csrf" in message
    )


def _invalidate_api_pool() -> None:
    """Force the next operation to authenticate with a fresh API instance."""
    global _api_pool
    if _api_pool is not None:
        logger.warning("3x-ui API session invalidated; next call will re-authenticate")
        _api_pool = None


async def _close_failed_api(api: AsyncApi) -> None:
    """Close a candidate session when authentication fails."""
    session = getattr(api, "session", None)
    if session is not None and not getattr(session, "closed", True):
        try:
            await session.close()
        except Exception as close_error:
            logger.debug("Could not close failed 3x-ui API session: %s", close_error)


async def _refresh_csrf_after_login(api: AsyncApi) -> None:
    """Bind the CSRF token to the session that exists *after* login.

    3x-ui 3.12 clears the anonymous session on a successful login. That removes
    the pre-login CSRF token and sets a new authenticated session cookie, while
    py3xui 0.7.0 keeps the pre-login token cached. Sending that stale token and
    the new cookie makes every unsafe request fail with 403 ("CSRF validation
    failed"). Re-read the token through the authenticated cookie and publish
    both values to every py3xui sub-client.
    """
    client_api = getattr(api, "client", None)
    if client_api is None:
        return
    refresh = getattr(client_api, "_get_csrf_token", None)
    if not callable(refresh):
        # Older panels/SDK builds have no CSRF extension at all.
        return

    await refresh()

    # AsyncApi setters propagate the refreshed values (including the session
    # cookie) to client/inbound/database/server sub-clients.
    api.session = client_api.session
    api.csrf_token = client_api.csrf_token
    api.cookie_name = client_api.cookie_name


async def _get_api() -> AsyncApi:
    """Get or create an authenticated pooled 3x-ui API connection."""
    global _api_pool

    async with _api_lock:
        if _api_pool is not None:
            return _api_pool

        api_url = XUI_API_URL or XUI_URL
        last_error: Optional[Exception] = None

        for attempt in range(_API_LOGIN_ATTEMPTS):
            candidate = AsyncApi(
                api_url,
                username=XUI_USERNAME,
                password=XUI_PASSWORD,
                use_tls_verify=XUI_TLS_VERIFY,
                logger=logger,
            )
            try:
                # Publish the candidate only after authentication succeeds. A failed
                # login must never poison the global pool for the process lifetime.
                await candidate.login()
                # 3x-ui rotates the CSRF token when login upgrades the anonymous
                # session; py3xui 0.7.0 does not fetch the replacement itself.
                await _refresh_csrf_after_login(candidate)
            except Exception as exc:
                last_error = exc
                await _close_failed_api(candidate)
                if attempt < _API_LOGIN_ATTEMPTS - 1:
                    delay = 0.5 * (2 ** attempt)
                    logger.warning(
                        "3x-ui login failed (attempt %d/%d): %s; retrying in %.1fs",
                        attempt + 1,
                        _API_LOGIN_ATTEMPTS,
                        exc,
                        delay,
                    )
                    await asyncio.sleep(delay)
                continue

            _api_pool = candidate
            logger.info("3x-ui API connection pooled and authenticated")
            return _api_pool

        raise last_error or RuntimeError("3x-ui authentication failed")


async def _api_call_with_retry(func, *args, max_retries=3, base_delay=0.5, **kwargs):
    """Execute API call with exponential backoff retry logic."""
    import time
    from async_utils import perf_metrics
    started = time.perf_counter()
    failed = False
    for attempt in range(max_retries):
        try:
            result = await func(*args, **kwargs)
            perf_metrics.observe("xui_api_call", time.perf_counter() - started, failed)
            return result
        except Exception as e:
            failed = True
            # A missing panel record is a definitive response, not a transient
            # network failure. Retrying it only delays customer screens.
            if isinstance(e, ValueError) and "record not found" in str(e).lower():
                perf_metrics.observe("xui_api_call", time.perf_counter() - started, True)
                raise
            if _is_authentication_error(e):
                _invalidate_api_pool()
                logger.error("3x-ui API authentication failed: %s", e)
                perf_metrics.observe("xui_api_call", time.perf_counter() - started, True)
                raise

            if attempt == max_retries - 1:
                logger.error("API call failed after %d retries: %s", max_retries, e)
                perf_metrics.observe("xui_api_call", time.perf_counter() - started, True)
                raise

            delay = base_delay * (2 ** attempt)  # Exponential backoff
            logger.warning("API call failed (attempt %d/%d): %s, retrying in %.1fs",
                          attempt + 1, max_retries, e, delay)
            await asyncio.sleep(delay)


async def update_xui_client_settings(
    user_id: int | str,
    *,
    limit_ip: Optional[int] = None,
    limit_hwid: Optional[int] = None,
    expiry_ms: Optional[int] = None,
    enable: Optional[bool] = None,
    total_gb: Optional[int] = None,
) -> bool:
    """Update selected 3x-ui fields while preserving the full panel client row."""
    if (
        limit_ip is None and limit_hwid is None and expiry_ms is None
        and enable is None and total_gb is None
    ):
        return True
    if limit_ip is not None and int(limit_ip) < 0:
        raise ValueError("IP limit must be zero or greater")
    if limit_hwid is not None and int(limit_hwid) < 0:
        raise ValueError("HWID limit must be zero or greater")
    if total_gb is not None and int(total_gb) < 0:
        raise ValueError("Traffic limit must be zero or greater")

    api = await _get_api()
    client_api = api.client
    email = quote(str(user_id), safe="")

    async def request_json(method: str, path: str, payload: Optional[dict] = None) -> dict:
        url = client_api._url(path)
        if method == "POST":
            response = await client_api._post(url, {"Accept": "application/json"}, payload or {})
        else:
            response = await client_api._get(url, {"Accept": "application/json"})
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not data.get("success"):
            raise RuntimeError("3x-ui client-limit update was rejected")
        return data

    try:
        current = await _api_call_with_retry(request_json, "GET", f"panel/api/clients/get/{email}")
        obj = current.get("obj")
        client = obj.get("client") if isinstance(obj, dict) else None
        if not isinstance(client, dict):
            raise RuntimeError("3x-ui client details are unavailable")
        payload = dict(client)
        # 3x-ui 3.11 GET includes a numeric database id and a separate UUID.
        # The update endpoint expects the protocol id as a string. Preserve
        # that existing UUID; never let the panel generate a replacement.
        if not isinstance(payload.get("id"), str):
            existing_uuid = payload.get("uuid")
            if not isinstance(existing_uuid, str) or not existing_uuid.strip():
                raise RuntimeError("Panel client UUID is unavailable")
            uuid_lib.UUID(existing_uuid)
            payload["id"] = existing_uuid
        # ClientRecord stores WireGuard allowed IPs as comma-separated text;
        # the update endpoint accepts the Client representation (a list).
        allowed_ips = payload.get("allowedIPs")
        if isinstance(allowed_ips, str):
            payload["allowedIPs"] = [part.strip() for part in allowed_ips.split(",") if part.strip()]
        elif allowed_ips is not None and (
            not isinstance(allowed_ips, list) or not all(isinstance(item, str) for item in allowed_ips)
        ):
            raise RuntimeError("Panel client allowed IPs have an unsupported format")
        if limit_ip is not None:
            payload["limitIp"] = int(limit_ip)
        if limit_hwid is not None:
            payload["limitHwid"] = int(limit_hwid)
        if expiry_ms is not None:
            payload["expiryTime"] = int(expiry_ms)
        if enable is not None:
            payload["enable"] = bool(enable)
        if total_gb is not None:
            # 3x-ui stores totalGB as bytes; expose total_gb here as whole GB.
            payload["totalGB"] = int(total_gb) * _GIB
        await _api_call_with_retry(request_json, "POST", f"panel/api/clients/update/{email}", payload)
        verified = await _api_call_with_retry(request_json, "GET", f"panel/api/clients/get/{email}")
        verified_obj = verified.get("obj")
        verified_client = verified_obj.get("client") if isinstance(verified_obj, dict) else None
        if not isinstance(verified_client, dict):
            return False
        return (
            (limit_ip is None or int(verified_client.get("limitIp") or 0) == int(limit_ip))
            and (limit_hwid is None or int(verified_client.get("limitHwid") or 0) == int(limit_hwid))
            and (expiry_ms is None or int(verified_client.get("expiryTime") or 0) == int(expiry_ms))
            and (enable is None or bool(verified_client.get("enable")) == bool(enable))
            and (
                total_gb is None
                or int(verified_client.get("totalGB") or 0) == int(total_gb) * _GIB
            )
        )
    except Exception as exc:
        logger.error("3x-ui client-limit update failed (%s)", type(exc).__name__)
        return False


async def set_xui_client_limits(
    user_id: int,
    *,
    limit_ip: Optional[int] = None,
    limit_hwid: Optional[int] = None,
) -> bool:
    return await update_xui_client_settings(user_id, limit_ip=limit_ip, limit_hwid=limit_hwid)


def _build_sub_url(sub_id: str) -> str:
    parsed = urlparse(XUI_URL)
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    return f"{base_url}/{XUI_SUB_PATH.strip('/')}/{sub_id}"


def build_public_sub_url(sub_id: str) -> str:
    """User-facing subscription URL.

    ``_build_sub_url`` stays the raw 3x-ui feed used by internal fetches.
    When ``PUBLIC_SUB_BASE_URL`` is configured, users receive the JSON endpoint
    served by the API container instead; otherwise behaviour is unchanged.
    """
    if PUBLIC_SUB_BASE_URL:
        return f"{PUBLIC_SUB_BASE_URL}/{XUI_SUB_PATH.strip('/')}/{sub_id}"
    return _build_sub_url(sub_id)


def subscription_sub_id(url: str) -> str:
    """Extract the subscription identifier from a panel or public JSON URL."""
    try:
        parsed = urlparse(url)
        parts = [part for part in (parsed.path or "").split("/") if part]
        if len(parts) >= 2 and parts[-2] in ("sub", XUI_SUB_PATH.strip("/")):
            return parts[-1]
    except Exception:
        pass
    return ""


def _ms_to_ts(ms: int) -> int:
    return ms // 1000 if ms else 0


def validate_xui_config() -> tuple[bool, str]:
    errors: list[str] = []
    if not XUI_API_URL:
        errors.append("XUI_API_URL не указан")
    if not XUI_USERNAME:
        errors.append("XUI_USERNAME не указан")
    if not XUI_PASSWORD:
        errors.append("XUI_PASSWORD не указан")
    if not XUI_INBOUND_IDS:
        errors.append("XUI_INBOUND_IDS не указан")
    return (False, "; ".join(errors)) if errors else (True, "")


async def test_xui_connection() -> tuple[bool, str]:
    is_valid, err = validate_xui_config()
    if not is_valid:
        return False, f"Ошибка конфигурации: {err}"
    try:
        api = await _get_api()
        ids_str = ",".join(map(str, XUI_INBOUND_IDS))
        # Only probe the inbounds used for provisioning. Listing every panel
        # inbound can fail on unrelated malformed entries and adds retries to
        # startup, while the per-ID endpoint is the path key operations use.
        results = await asyncio.gather(
            *(_api_call_with_retry(api.inbound.get_by_id, iid) for iid in XUI_INBOUND_IDS),
            return_exceptions=True,
        )
        working = [
            iid for iid, result in zip(XUI_INBOUND_IDS, results)
            if not isinstance(result, Exception) and result is not None
        ]
        if not working:
            failures = [str(result)[:120] for result in results if isinstance(result, Exception)]
            raise RuntimeError(
                "No configured 3x-ui inbound responded"
                + (f": {'; '.join(failures)}" if failures else "")
            )
        if len(working) != len(XUI_INBOUND_IDS):
            logger.warning("Only configured 3x-ui inbounds %s respond; expected %s", working, ids_str)
        return True, f"Соединение с 3x-ui успешно. Рабочие настроенные инбаунды: {working}, настроенные: {ids_str}"
    except Exception as e:
        logger.exception("test_xui_connection failed: %s", e)
        return False, f"Ошибка подключения к 3x-ui API: {str(e)}"


async def _find_client_uuid(api: AsyncApi, email: str, inbound_ids: Optional[List[int]] = None) -> Optional[str]:
    """
    Ищет UUID клиента по email через все возможные методы (parallel).
    Возвращает UUID или None.
    """
    # Run both methods in parallel for speed
    tasks = []
    
    # Метод 1: get_by_email
    async def method1():
        try:
            client = await _api_call_with_retry(api.client.get_by_email, email)
            if client and client.uuid:
                logger.info("Found panel client for user %s", email)
                return client.uuid
        except Exception as e:
            logger.debug("get_by_email failed for %s (%s)", email, type(e).__name__)
        return None
    
    # Method 2: search only configured inbounds. A hard-coded inbound can
    # silently miss an existing client after a panel migration.
    async def method2():
        for inbound_id in (inbound_ids or XUI_INBOUND_IDS):
            try:
                inbound = await _api_call_with_retry(api.inbound.get_by_id, inbound_id)
                for c in (inbound.client_stats or []) if inbound else []:
                    if c.email == email and c.uuid:
                        logger.info("Found client %s in configured inbound %d", email, inbound_id)
                        return c.uuid
            except Exception as e:
                logger.debug("Failed to search configured inbound %d for %s (%s)", inbound_id, email, type(e).__name__)
        return None
    
    tasks = [method1(), method2()]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    
    # Return first non-None result
    for result in results:
        if isinstance(result, str) and result:
            return result
    
    logger.warning("Client %s not found anywhere", email)
    return None


async def _find_client_sub_id(api: AsyncApi, email: str, inbound_ids: Optional[List[int]] = None) -> Optional[str]:
    """
    Ищет sub_id клиента по email через все возможные методы (parallel).
    Возвращает sub_id или None.
    """
    # Run methods in parallel for speed
    async def method1():
        try:
            client = await _api_call_with_retry(api.client.get_by_email, email)
            if client and client.sub_id:
                logger.info("Found panel subscription identifier for user %s", email)
                return client.sub_id
        except Exception as e:
            logger.debug("get_by_email failed for %s (%s)", email, type(e).__name__)
        return None
    
    async def method2():
        for inbound_id in (inbound_ids or XUI_INBOUND_IDS):
            try:
                inbound = await _api_call_with_retry(api.inbound.get_by_id, inbound_id)
                for c in (inbound.client_stats or []) if inbound else []:
                    if c.email == email and c.sub_id:
                        logger.info("Found client %s sub_id in configured inbound %d", email, inbound_id)
                        return c.sub_id
            except Exception as e:
                logger.debug("Failed to search configured inbound %d for %s (%s)", inbound_id, email, type(e).__name__)
        return None
    
    tasks = [method1(), method2()]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    
    # Return first non-None result
    for result in results:
        if isinstance(result, str) and result:
            return result
    
    # Метод 3: Если не нашли sub_id, но есть uuid, используем его для генерации sub_id
    try:
        client_uuid = await _find_client_uuid(api, email, inbound_ids)
        if client_uuid:
            # Генерируем sub_id из uuid (убираем дефисы и берем первые 16 символов)
            generated_sub_id = client_uuid.replace("-", "")[:16]
            logger.info("Recovered legacy panel subscription identifier for user %s", email)
            return generated_sub_id
    except Exception as e:
        logger.debug("Failed to generate legacy subscription ID for user %s (%s)", email, type(e).__name__)
    
    logger.warning("Client %s sub_id not found anywhere", email)
    return None


async def create_xui_user(
    user_id: int | str,
    days: int,
    data_limit_gb: int = 0,
    limit_ip: int = 0,
    limit_hwid: Optional[int] = None,
    new_expiry_ms: Optional[int] = None,
    *,
    client_email: Optional[str] = None,
    inbound_ids: Optional[List[int]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Создать клиента в инбаундах через py3xui HTTP API.
    
    Простой алгоритм:
    1. Принудительно удалить существующего клиента (если есть)
    2. Создать нового клиента в инбаундах из конфигурации
    3. Получить конкретную конфигурацию VLESS
    """
    email = str(client_email or user_id).strip()
    if not email or len(email) > 64:
        raise ValueError("Invalid 3x-ui client email")
    selected_inbounds = list(inbound_ids or XUI_INBOUND_IDS)
    if (not selected_inbounds or any(int(iid) <= 0 for iid in selected_inbounds)
            or len(set(selected_inbounds)) != len(selected_inbounds)):
        raise ValueError("Invalid 3x-ui inbound selection")
    # Clamp days to prevent "date value out of range" (max ~10 years).
    days = max(1, min(int(days), 3650))
    expiry_ms = (
        int(new_expiry_ms)
        if new_expiry_ms is not None
        else int((datetime.now() + timedelta(days=days)).timestamp() * 1000)
    )
    total_gb_limit = data_limit_gb  # 0 = безлимит
    inbound_ids = selected_inbounds  # Scoped callers never widen regular subscriptions.

    logger.info(
        "create_xui_user: email=%s days=%d limit_ip=%d inbounds=%s",
        email, days, limit_ip, inbound_ids,
    )

    try:
        api = await _get_api()

        # Шаг 1: Проверяем, существует ли уже клиент в 3x-ui
        existing_uuid = await _find_client_uuid(api, email, inbound_ids)
        
        if existing_uuid:
            logger.info("Client %s already exists in 3x-ui; preserving identity and updating", email)
            existing_sub_id = await _find_client_sub_id(api, email, inbound_ids) or existing_uuid.replace("-", "")[:16]
            update_res = await update_xui_user(
                email,
                days=days if new_expiry_ms is None else 0,
                new_expiry_ms=new_expiry_ms,
                limit_ip=limit_ip,
                limit_hwid=limit_hwid,
                inbound_ids=inbound_ids,
            )
            if update_res:
                update_res["created_new_client"] = False
                return update_res
            # Never fall through to client.add after finding a live account.
            # A partial add can leave inbounds with mixed expiry/device limits,
            # while falsely returning a successful subscription to the caller.
            logger.error(
                "Existing 3x-ui client %s could not be updated; refusing to create or mutate inbounds",
                email,
            )
            return None
        else:
            logger.info("No existing client found for %s, creating new", email)
            client_uuid = str(uuid_lib.uuid4())
            sub_id = client_uuid.replace("-", "")[:16]

        # Шаг 2: Создаем клиента в инбаундах (parallel)
        logger.info("Adding client %s in inbounds %s", email, inbound_ids)

        success_count = 0
        create_tasks = []
        
        for inbound_id in inbound_ids:
            async def create_in_inbound(iid):
                nonlocal success_count, sub_id, client_uuid
                logger.info("=== Starting creation for inbound %d ===", iid)
                try:
                    # Устанавливаем remark для каждого инбаунда отдельно
                    inbound_name = _inbound_name(iid)
                    logger.info("Inbound %d: name=%s, email=%s", iid, inbound_name, email)
                    
                    # Create client dict directly to avoid py3xui Client model issues
                    client_dict = {
                        "email": email,
                        "id": client_uuid,
                        "enable": True,
                        "expiry_time": expiry_ms,
                        "limit_ip": limit_ip,
                        "total_gb": total_gb_limit,
                        "sub_id": sub_id,
                        "remark": inbound_name,
                    }
                    logger.info("Inbound %d: client_dict prepared, calling API add...", iid)
                    
                    # Use API directly with dict
                    await _api_call_with_retry(api.client.add, iid, [Client(**client_dict)])
                    logger.info("✅ Successfully added client %s to inbound %d with remark %s", email, iid, inbound_name)
                    return True
                except Exception as e:
                    if _inbound_record_missing(e):
                        logger.warning(
                            "Inbound %d no longer exists; skipping it for %s",
                            iid, email,
                        )
                        return "missing"
                    err_str = str(e)
                    logger.error("❌ Inbound %d failed: %s", iid, err_str)
                    if "Duplicate" in err_str or "duplicate" in err_str.lower() or "already exists" in err_str.lower():
                        # Клиент уже существует - пробуем получить реальные данные из client_stats
                        logger.info("Client %s already exists in inbound %d, searching in client_stats", email, iid)
                        try:
                            inbound = await _api_call_with_retry(api.inbound.get_by_id, iid)
                            if inbound and inbound.client_stats:
                                for c in inbound.client_stats:
                                    if c.email == email:
                                        if c.sub_id:
                                            sub_id = c.sub_id
                                        if c.uuid:
                                            client_uuid = c.uuid
                                        logger.info("Recovered client identity from configured inbound %d", iid)
                                        return True
                        except Exception as get_err:
                            logger.warning("Failed to search client_stats: %s", get_err)
                    else:
                        logger.error("Failed to add client %s to inbound %d: %s", email, iid, e)
                return False
            
            create_tasks.append(create_in_inbound(inbound_id))
        
        results = await asyncio.gather(*create_tasks, return_exceptions=True)
        success_count = sum(1 for r in results if r is True)
        missing_inbounds = [
            iid for iid, result in zip(inbound_ids, results)
            if result == "missing"
        ]
        required_inbound_count = len(inbound_ids) - len(missing_inbounds)
        
        # Log detailed results
        logger.info("=== Creation results for %s ===", email)
        for idx, (iid, result) in enumerate(zip(inbound_ids, results)):
            if isinstance(result, Exception):
                logger.error("Inbound %d: Exception - %s", iid, str(result))
            elif result is True:
                logger.info("Inbound %d: ✅ SUCCESS", iid)
            elif result == "missing":
                logger.warning("Inbound %d: ⚠️ SKIPPED (removed from panel)", iid)
            else:
                logger.error("Inbound %d: ❌ FAILED (returned False)", iid)
        logger.info(
            "Total successful: %d/%d existing configured inbounds%s",
            success_count,
            required_inbound_count,
            f" (removed: {missing_inbounds})" if missing_inbounds else "",
        )
        
        # Remote nodes (7,8,10,11) need sync verification - check if client actually exists on remote node
        remote_inbounds = [iid for iid in inbound_ids if iid in (7, 8, 10, 11)]
        if remote_inbounds:
            logger.info("Verifying remote node sync for inbounds %s...", remote_inbounds)
            await asyncio.sleep(2)  # Small initial delay for sync to start
            
            # Track client state to detect disappear/reappear pattern
            client_state = {iid: None for iid in remote_inbounds}
            
            for attempt in range(15):  # Check up to 15 times (more attempts for longer monitoring)
                all_remote_ok = True
                state_changed = False
                
                for iid in remote_inbounds:
                    try:
                        inbound = await _api_call_with_retry(api.inbound.get_by_id, iid)
                        if inbound and inbound.client_stats:
                            client_exists = any(c.email == email for c in inbound.client_stats)
                            
                            if client_exists != client_state[iid]:
                                state_changed = True
                                if client_exists:
                                    logger.info("🔄 Remote inbound %d: client APPEARED (attempt %d)", iid, attempt + 1)
                                else:
                                    logger.warning("🔄 Remote inbound %d: client DISAPPEARED (attempt %d)", iid, attempt + 1)
                                client_state[iid] = client_exists
                            
                            if client_exists:
                                logger.debug("Remote inbound %d: client exists (attempt %d)", iid, attempt + 1)
                            else:
                                logger.warning("Remote inbound %d: client not found (attempt %d)", iid, attempt + 1)
                                all_remote_ok = False
                        else:
                            logger.warning("Remote inbound %d: no client_stats (attempt %d)", iid, attempt + 1)
                            all_remote_ok = False
                    except Exception as e:
                        logger.warning("Remote inbound %d: check failed (attempt %d): %s", iid, attempt + 1, e)
                        all_remote_ok = False
                
                if state_changed:
                    logger.info("Client state changed on attempt %d: %s", attempt + 1, client_state)
                
                if all_remote_ok and all(client_state.values()):
                    # Client exists on all remote inbounds - wait a bit more to ensure stability
                    logger.info("All remote inbounds have client, waiting 10s to verify stability...")
                    await asyncio.sleep(10)
                    
                    # Final check
                    final_ok = True
                    for iid in remote_inbounds:
                        try:
                            inbound = await _api_call_with_retry(api.inbound.get_by_id, iid)
                            if inbound and inbound.client_stats:
                                if not any(c.email == email for c in inbound.client_stats):
                                    logger.warning("Remote inbound %d: client disappeared during stability check!", iid)
                                    final_ok = False
                            else:
                                final_ok = False
                        except Exception as e:
                            logger.warning("Final check failed for inbound %d: %s", iid, e)
                            final_ok = False
                    
                    if final_ok:
                        logger.info("✅ All remote inbounds stable - sync verified")
                        break
                    else:
                        logger.warning("Client became unstable, continuing monitoring...")
                
                if attempt < 14:  # Don't sleep on last attempt
                    delay = 5  # Fixed 5s delay for consistent monitoring
                    logger.info("Waiting %ds before next sync check (attempt %d/15)...", delay, attempt + 1)
                    await asyncio.sleep(delay)
            
            # Final state report
            logger.info("Final remote node state: %s", client_state)
            if not all(client_state.values()):
                logger.warning("⚠️ Some remote inbounds still missing client after monitoring period")

        if required_inbound_count == 0 or success_count != required_inbound_count:
            logger.error(
                "Incomplete panel provisioning for user %s: %d/%d existing mandatory inbounds",
                email, success_count, required_inbound_count,
            )
            # Leave the partial panel state for deterministic reconciliation;
            # never return a paid-access success from an incomplete write.
            return None

        if limit_hwid is not None and not await set_xui_client_limits(
            user_id, limit_ip=limit_ip, limit_hwid=limit_hwid,
        ):
            logger.error("Could not verify HWID limit for newly provisioned client")
            return None

        # Проверяем что клиент реально создан и получаем его uuid (no sleep needed)
        logger.info("Verifying client creation and getting uuid for %s", email)
        try:
            existing_client = await _api_call_with_retry(api.client.get_by_email, email)
            if existing_client and existing_client.uuid:
                if str(existing_client.uuid) != client_uuid:
                    logger.error("Panel client identity mismatch for user %s", email)
                    return None
                logger.info("Verified new client identity against panel")
            else:
                logger.error("New client identity could not be verified against panel")
                return None
        except Exception as e:
            logger.warning("Failed to verify new client identity (%s)", type(e).__name__)
            return None

        # No hand-crafted VLESS links: TLS/REALITY/port/flow must come from
        # the authoritative 3x-ui subscription, not guessed defaults.
        vless_links = []
        # Генерируем ссылку на подписку
        subscription_url = build_public_sub_url(sub_id)
        logger.info("Resolved subscription URL for user %s", email)

        return {
            "subscription_url": subscription_url,
            "username": email,
            "vless_links": vless_links,
            "uuid": client_uuid,
            "sub_id": sub_id,
            "created_new_client": True,
        }

    except Exception as e:
        logger.exception("create_xui_user FAILED for user=%d: %s", user_id, e)
        return None


async def create_xui_data_package(
    user_id: int, payment_id: str, data_limit_gb: int,
) -> Optional[Dict[str, Any]]:
    """Create or safely recover one isolated, quota-limited white-list profile.

    Each paid invoice gets a deterministic panel email and subscription ID.
    The client is created only on the dedicated white-list inbound; it is
    never added to the regular unlimited subscription inbounds.
    """
    import hashlib

    from constants import WHITELIST_ALLOWED_PACKAGE_GB

    user_id = int(user_id)
    payment_id = str(payment_id or "").strip()
    data_limit_gb = int(data_limit_gb)
    if user_id <= 0 or not payment_id or data_limit_gb not in WHITELIST_ALLOWED_PACKAGE_GB:
        raise ValueError("invalid white-list package identity or quota")

    suffix = hashlib.sha256(payment_id.encode("utf-8")).hexdigest()[:16]
    email = f"wl_{user_id}_{suffix}"
    client_uuid = str(uuid_lib.uuid5(uuid_lib.NAMESPACE_URL, f"bymevpn:whitelist:{payment_id}"))
    sub_id = hashlib.sha256(f"bymevpn-sub:{payment_id}".encode("utf-8")).hexdigest()[:16]
    inbound_id = int(XUI_WHITELIST_INBOUND_ID)

    try:
        api = await _get_api()
        # Validate the configured dedicated inbound before creating anything.
        inbound = await _api_call_with_retry(api.inbound.get_by_id, inbound_id)
        if inbound is None:
            raise RuntimeError("white-list inbound is unavailable")

        try:
            from whitelist_packages import (
                get_fulfilled_package_quota_for_profile,
                get_latest_fulfilled_order_for_user,
            )
            previous_order = await get_latest_fulfilled_order_for_user(user_id)
        except Exception:
            logger.exception("Could not resolve the current white-list package for user %s", user_id)
            return None

        previous_email = str((previous_order or {}).get("panel_email") or "")
        if previous_email.startswith(f"wl_{user_id}_"):
            # Never extend a similarly named client unless the dedicated
            # white-list inbound itself confirms its ownership.
            previous_panel_client = next(
                (
                    item for item in (getattr(inbound, "client_stats", None) or [])
                    if str(getattr(item, "email", "")) == previous_email
                ),
                None,
            )
            if previous_panel_client is None:
                # The ledger already owns a dedicated profile. Never silently
                # create a second one when the expected profile is absent from
                # the configured inbound; require reconciliation instead.
                logger.error(
                    "Existing white-list profile %s is missing from inbound %s",
                    previous_email, inbound_id,
                )
                return None

            if previous_panel_client is not None:
                expected_current_gb = await get_fulfilled_package_quota_for_profile(previous_email)
                current_stats = await get_xui_client_traffic_by_email(previous_email)
                if current_stats is None:
                    return None
                actual_current_gb = int(current_stats.get("limit_gb") or 0)
                actual_current_bytes = int(current_stats.get("limit_bytes") or 0)
                target_total_gb = expected_current_gb + data_limit_gb
                # Older package code sent the integer GB value directly to
                # totalGB. 3x-ui stores bytes, so an old 10 GB package may be
                # present as 10 bytes; repair that exact legacy value on the
                # next paid top-up without resetting the traffic counters.
                legacy_unconverted_limit = actual_current_bytes == expected_current_gb
                if actual_current_gb == expected_current_gb or legacy_unconverted_limit:
                    updated = await update_xui_client_settings(
                        previous_email, total_gb=target_total_gb, enable=True,
                    )
                    if not updated:
                        return None
                elif actual_current_gb != target_total_gb:
                    # An interrupted webhook may have applied the quota before
                    # persisting the order. Reconcile only the exact old/new state.
                    logger.error(
                        "White-list quota reconciliation required for %s: panel=%sGB/%s bytes ledger=%sGB target=%sGB",
                        previous_email, actual_current_gb, actual_current_bytes, expected_current_gb, target_total_gb,
                    )
                    return None

                verified_stats = await get_xui_client_traffic_by_email(previous_email)
                if (
                    not verified_stats
                    or int(verified_stats.get("limit_gb") or 0) != target_total_gb
                    or not bool(verified_stats.get("enable"))
                ):
                    logger.error("White-list quota top-up readback failed for %s", previous_email)
                    return None
                return {
                    "email": previous_email,
                    "uuid": str(verified_stats.get("uuid") or ""),
                    "sub_id": str(verified_stats.get("sub_id") or ""),
                    "data_limit_gb": target_total_gb,
                    "package_gb": data_limit_gb,
                    "inbound_id": inbound_id,
                    "subscription_url": str(
                        (previous_order or {}).get("subscription_url")
                        or build_public_sub_url(str(verified_stats.get("sub_id") or ""))
                    ),
                }

        existing = None
        try:
            existing = await _api_call_with_retry(api.client.get_by_email, email)
        except Exception as exc:
            if not _device_client_not_found(exc) and not _inbound_record_missing(exc):
                raise
        if existing is None:
            client_dict = {
                "email": email,
                "id": client_uuid,
                "enable": True,
                "expiry_time": 0,
                "limit_ip": 0,
                "total_gb": data_limit_gb * _GIB,
                "sub_id": sub_id,
                "remark": "ByMeVPN · Белые списки",
            }
            await _api_call_with_retry(api.client.add, inbound_id, [Client(**client_dict)])
            existing = await _api_call_with_retry(api.client.get_by_email, email)

        actual_uuid = str(getattr(existing, "uuid", "") or "")
        actual_sub_id = str(getattr(existing, "sub_id", "") or "")
        actual_limit_bytes = int(getattr(existing, "total_gb", 0) or 0)
        actual_enabled = getattr(existing, "enable", None)
        if (
            not existing or actual_uuid != client_uuid or actual_sub_id != sub_id
            or actual_limit_bytes != data_limit_gb * _GIB
            or actual_enabled is False
        ):
            logger.error("White-list package readback mismatch for payment %s", payment_id)
            return None

        return {
            "email": email,
            "uuid": actual_uuid,
            "sub_id": actual_sub_id,
            "data_limit_gb": actual_limit_bytes // _GIB,
            "inbound_id": inbound_id,
            "subscription_url": build_public_sub_url(actual_sub_id),
        }
    except Exception as exc:
        logger.exception(
            "White-list package provisioning failed for payment %s (%s)",
            payment_id, type(exc).__name__,
        )
        return None


async def get_xui_client_traffic_by_email(email: str) -> Optional[Dict[str, Any]]:
    """Read traffic and quota for a dedicated panel client without touching the account's main profile."""
    email = str(email or "").strip()
    if not email or len(email) > 64:
        raise ValueError("Invalid 3x-ui client email")
    try:
        api = await _get_api()
        client = await _api_call_with_retry(api.client.get_by_email, email)
        if not client or not getattr(client, "uuid", None):
            return None
        uploaded = max(0, int(getattr(client, "up", 0) or 0))
        downloaded = max(0, int(getattr(client, "down", 0) or 0))
        total_bytes = max(0, int(getattr(client, "total_gb", 0) or 0))
        limit_gb = total_bytes // _GIB
        return {
            "email": email,
            "uuid": str(client.uuid),
            "sub_id": str(getattr(client, "sub_id", "") or client.uuid.replace("-", "")[:16]),
            "up_bytes": uploaded,
            "down_bytes": downloaded,
            "used_bytes": uploaded + downloaded,
            "limit_gb": limit_gb,
            "limit_bytes": total_bytes,
            "expiry_time": int(getattr(client, "expiry_time", 0) or 0),
            "enable": bool(getattr(client, "enable", False)),
        }
    except Exception as exc:
        logger.warning("Could not read dedicated 3x-ui client %s (%s)", email, type(exc).__name__)
        raise


async def get_xui_user(user_id: int) -> Optional[Dict[str, Any]]:
    email = str(user_id)
    try:
        api = await _get_api()

        client: Optional[Client] = await _api_call_with_retry(api.client.get_by_email, email)
        if client is None:
            logger.debug("get_xui_user: client %s not found", email)
            return None

        used_traffic = (client.up or 0) + (client.down or 0)
        expiry_sec = _ms_to_ts(client.expiry_time or 0)
        data_limit_bytes = (client.total_gb or 0) * (1024 ** 3)

        return {
            "used_traffic": used_traffic,
            "expire": expiry_sec,
            "data_limit": data_limit_bytes,
        }

    except ValueError as e:
        # Expected case: user not found in 3x-ui panel
        if "record not found" in str(e).lower():
            logger.debug("get_xui_user: user %d not found in panel", user_id)
        else:
            logger.warning("get_xui_user: ValueError for user=%d: %s", user_id, e)
        return None
    except Exception as e:
        logger.error("get_xui_user FAILED for user=%d: %s", user_id, e)
        return None


async def get_xui_connection_info(user_id: int) -> Dict[str, Any]:
    """Return the profile-level online state and remembered source IPs.

    3x-ui exposes online state per VPN profile, not per IP/device. Its IP API
    returns source addresses with last-seen timestamps, so callers must not
    present individual IPs as currently online devices.
    """
    api = await _get_api()
    client_api = api.client
    email = str(user_id)

    async def post_json(path: str) -> dict:
        url = client_api._url(path)
        response = await client_api._post(url, {"Accept": "application/json"}, {})
        payload = response.json()
        if not isinstance(payload, dict) or not payload.get("success"):
            raise RuntimeError("3x-ui returned an unsuccessful response")
        return payload

    encoded_email = quote(email, safe="")
    ip_payload, online_payload = await asyncio.gather(
        _api_call_with_retry(post_json, f"panel/api/clients/ips/{encoded_email}"),
        _api_call_with_retry(post_json, "panel/api/clients/onlines"),
    )

    raw_ips = ip_payload.get("obj")
    if isinstance(raw_ips, str):
        import json
        try:
            raw_ips = json.loads(raw_ips)
        except (TypeError, ValueError):
            raw_ips = [raw_ips]
    if isinstance(raw_ips, dict):
        raw_ips = [raw_ips]
    if not isinstance(raw_ips, list):
        raw_ips = []

    ips = []
    for item in raw_ips:
        raw_ip = ""
        timestamp = 0
        if isinstance(item, dict):
            raw_ip = str(item.get("ip") or item.get("address") or "").strip()
            try:
                timestamp = int(item.get("timestamp") or item.get("lastSeen") or 0)
            except (TypeError, ValueError):
                timestamp = 0
        elif isinstance(item, str):
            # Current 3x-ui API format: "address (unix timestamp)".
            value = item.strip()
            if value.endswith(")") and " (" in value:
                raw_ip, raw_time = value.rsplit(" (", 1)
                try:
                    timestamp = int(raw_time[:-1])
                except ValueError:
                    timestamp = 0
            else:
                raw_ip = value
        try:
            normalized_ip = str(ip_address(raw_ip))
        except ValueError:
            continue
        ips.append({"ip": normalized_ip, "last_seen": timestamp})

    raw_online = online_payload.get("obj")
    is_online = isinstance(raw_online, list) and email in {str(value) for value in raw_online}
    ips.sort(key=lambda row: row["last_seen"], reverse=True)
    return {"is_online": is_online, "ips": ips}


async def clear_xui_client_ips(user_id: int) -> bool:
    """Clear all remembered source IPs for this user's shared VPN profile."""
    api = await _get_api()
    client_api = api.client
    email = quote(str(user_id), safe="")
    url = client_api._url(f"panel/api/clients/clearIps/{email}")

    async def clear() -> bool:
        response = await client_api._post(url, {"Accept": "application/json"}, {})
        payload = response.json()
        if not isinstance(payload, dict) or not payload.get("success"):
            raise RuntimeError("3x-ui could not clear the IP list")
        return True

    return await _api_call_with_retry(clear)


async def get_xui_devices(user_id: int) -> Dict[str, Any]:
    """Read the registered Happ HWID devices and actual device limits."""
    try:
        api = await _get_api()
    except Exception as exc:
        _device_lookup_failure("panel_connection", exc)
        raise
    client_api = api.client
    email = quote(str(user_id), safe="")

    async def request_json(method: str, path: str, payload: Optional[dict] = None) -> dict:
        url = client_api._url(path)
        if method == "POST":
            response = await client_api._post(url, {"Accept": "application/json"}, payload or {})
        else:
            response = await client_api._get(url, {"Accept": "application/json"})
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not data.get("success"):
            raise RuntimeError("3x-ui device API returned an unsuccessful response")
        return data

    async def read_panel(stage, *args):
        try:
            return await _api_call_with_retry(request_json, *args)
        except Exception as exc:
            _device_lookup_failure(stage, exc)
            if stage == "client_read" and _device_client_not_found(exc):
                raise XuiDeviceClientNotFound("Panel client not found") from None
            raise

    client_data = await read_panel("client_read", "GET", f"panel/api/clients/get/{email}")
    hwid_data = await read_panel("device_read", "POST", f"panel/api/clients/hwids/{email}", {})
    client_obj = client_data.get("obj") or {}
    client_obj = client_obj.get("client") if isinstance(client_obj, dict) else None
    if not isinstance(client_obj, dict):
        exc = RuntimeError("3x-ui client details are unavailable")
        _device_lookup_failure("client_decode", exc)
        raise exc

    raw_devices = hwid_data.get("obj")
    if raw_devices is None:
        raw_devices = []
    elif not isinstance(raw_devices, list):
        exc = RuntimeError("3x-ui returned invalid device data")
        _device_lookup_failure("device_decode", exc)
        raise exc
    devices = []
    for item in raw_devices:
        if not isinstance(item, dict):
            continue
        try:
            device_id = int(item.get("id"))
            first_seen = max(0, int(item.get("firstSeen") or 0) // 1000)
            last_seen = max(0, int(item.get("lastSeen") or 0) // 1000)
        except (TypeError, ValueError):
            continue
        devices.append({
            "id": device_id,
            "first_seen": first_seen,
            "last_seen": last_seen,
            "blocked": item.get("blocked") is True,
            "model": str(item.get("deviceModel") or "").strip()[:120],
            "os": str(item.get("deviceOs") or "").strip()[:80],
            "os_version": str(item.get("osVersion") or "").strip()[:80],
            "user_agent": str(item.get("userAgent") or "").strip()[:160],
            # Retain the panel fingerprint only for an in-process current-device
            # comparison; the API never sends it back to the mobile client.
            "fingerprint": str(item.get("fingerprint") or "").strip()[:256],
        })
    devices.sort(key=lambda item: item["last_seen"], reverse=True)
    try:
        limit_hwid = max(0, int(client_obj.get("limitHwid") or 0))
        limit_ip = max(0, int(client_obj.get("limitIp") or 0))
    except (ValueError, TypeError) as exc:
        _device_lookup_failure("panel_limits", exc)
        raise
    return {"devices": devices, "limit_hwid": limit_hwid, "limit_ip": limit_ip}


async def has_xui_client(user_id: int) -> bool:
    """Check client presence without swallowing panel errors as "not found"."""
    api = await _get_api()
    client = await _api_call_with_retry(api.client.get_by_email, str(int(user_id)))
    return bool(client and getattr(client, "uuid", None))


async def get_xui_online_user_ids() -> set[int]:
    """Return numeric Telegram IDs with an active VPN connection."""
    api = await _get_api()
    client_api = api.client

    async def request() -> set[int]:
        response = await client_api._post(
            client_api._url("panel/api/clients/onlines"), {"Accept": "application/json"}, {},
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not payload.get("success"):
            raise RuntimeError("3x-ui online-clients API returned an unsuccessful response")
        raw = payload.get("obj")
        result = set()
        if isinstance(raw, list):
            for value in raw:
                try:
                    result.add(int(value))
                except (TypeError, ValueError):
                    continue
        return result

    return await _api_call_with_retry(request)


async def delete_xui_hwid_device(user_id: int, device_id: int) -> bool:
    """Remove one owner-verified HWID, then confirm the slot was released."""
    device_id = int(device_id)
    if device_id <= 0:
        raise ValueError("Device id must be positive")

    current = await get_xui_devices(user_id)
    devices = current.get("devices") or []
    target = next(
        (device for device in devices if int(device.get("id", 0)) == device_id),
        None,
    )
    if target is None:
        return True

    api = await _get_api()
    client_api = api.client
    email = quote(str(user_id), safe="")
    verify = client_api.use_tls_verify
    if verify and client_api.custom_certificate_path:
        verify = client_api.custom_certificate_path

    async def panel_request(method: str, path: str, payload: dict | None = None) -> None:
        url = client_api._url(path)
        headers = client_api._generate_headers({"Accept": "application/json"})
        async with httpx.AsyncClient(
            cookies=client_api.cookies,
            verify=verify,
            follow_redirects=True,
            timeout=15.0,
        ) as client:
            if method == "POST":
                response = await client.post(url, headers=headers, json=payload or {})
            elif method == "DELETE":
                response = await client.delete(url, headers=headers)
            else:
                raise ValueError("Unsupported HWID request method")
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict) or not result.get("success"):
            raise RuntimeError("3x-ui rejected the HWID operation")

    base_path = f"panel/api/clients/hwids/{email}"
    device_path = f"{base_path}/{device_id}"

    async def remove_one() -> None:
        # A blocked HWID cannot be deleted. The owner explicitly requested
        # removal, so first lift only that device's block, then delete it.
        if target.get("blocked") is True:
            await panel_request("POST", f"{device_path}/block", {"blocked": False})
        await panel_request("DELETE", device_path)

    try:
        await _api_call_with_retry(remove_one)
    except httpx.HTTPStatusError as exc:
        # Some older 3x-ui releases only expose "clear all unblocked HWIDs".
        # Never use that operation while another device is registered.
        if exc.response.status_code not in {404, 405, 501}:
            remaining = await get_xui_devices(user_id)
            if not any(int(device.get("id", 0)) == device_id for device in remaining["devices"]):
                return True
            raise

        remaining = await get_xui_devices(user_id)
        remaining_devices = remaining.get("devices") or []
        if not any(int(device.get("id", 0)) == device_id for device in remaining_devices):
            return True
        latest_target = next(
            (device for device in remaining_devices if int(device.get("id", 0)) == device_id),
            None,
        )
        if latest_target is not None and latest_target.get("blocked") is True:
            raise XuiHwidDeleteUnsupported(
                "Панель не поддерживает снятие блокировки и удаление одного устройства."
            ) from None
        if len(remaining_devices) != 1:
            raise XuiHwidDeleteUnsupported(
                "Текущая версия 3x-ui не поддерживает удаление одного устройства. "
                "Обновите панель до версии с удалением HWID по ID."
            ) from None

        # Safe legacy compatibility: the old clear-all endpoint is equivalent
        # to deleting the selected item only when it is the sole registered,
        # unblocked HWID for this owner.
        try:
            await _api_call_with_retry(lambda: panel_request("DELETE", base_path))
        except httpx.HTTPStatusError as clear_error:
            if clear_error.response.status_code in {404, 405, 501}:
                raise XuiHwidDeleteUnsupported(
                    "Панель 3x-ui не поддерживает удаление HWID. Обновите её и повторите попытку."
                ) from None
            raise

    except Exception:
        # A lost response may follow a successful mutation. Read the owner's
        # current list before reporting failure or asking the user to retry.
        remaining = await get_xui_devices(user_id)
        if not any(int(device.get("id", 0)) == device_id for device in remaining["devices"]):
            return True
        raise

    for attempt in range(3):
        remaining = await get_xui_devices(user_id)
        if not any(int(device.get("id", 0)) == device_id for device in remaining["devices"]):
            return True
        if attempt < 2:
            await asyncio.sleep(0.2 * (attempt + 1))
    return False


async def _xui_user_absent_on_all_inbounds(api: AsyncApi, email: str) -> bool:
    """Verify absence on every configured inbound; unreadable data is failure."""
    if not XUI_INBOUND_IDS:
        return False
    for inbound_id in XUI_INBOUND_IDS:
        try:
            inbound = await _api_call_with_retry(api.inbound.get_by_id, inbound_id)
        except Exception as exc:
            if _inbound_record_missing(exc):
                # A removed inbound cannot contain the client. Treat it as
                # absent instead of blocking deletion verification forever.
                continue
            raise
        clients = getattr(inbound, "client_stats", None)
        if clients is None:
            raise RuntimeError(f"Cannot verify 3x-ui inbound {inbound_id}")
        if any(str(getattr(client, "email", "")) == email for client in clients):
            return False
    return True


async def delete_xui_user(user_id: int) -> bool:
    """Delete and verify all configured instances, safely repeatable after timeouts."""
    email = str(int(user_id))
    if not XUI_INBOUND_IDS:
        logger.error("Refusing unverified deletion: no configured 3x-ui inbounds")
        return False

    try:
        api = await _get_api()
        client_uuid = await _find_client_uuid(api, email)
        if client_uuid:
            # 3x-ui deletes a client by email across all inbounds, so a single
            # successful call is usually enough. Trying the configured inbounds
            # one by one keeps this idempotent on older panels and avoids
            # concurrent duplicate deletes that can look like a partial failure.
            for inbound_id in XUI_INBOUND_IDS:
                try:
                    await _api_call_with_retry(api.client.delete, inbound_id, client_uuid)
                except Exception as exc:
                    # A lost acknowledgement may follow a successful mutation.
                    # The verified readback below determines the real outcome.
                    logger.warning(
                        "User %s deletion on inbound %d needs reconciliation (%s)",
                        email, inbound_id, type(exc).__name__,
                    )

                try:
                    if await _xui_user_absent_on_all_inbounds(api, email):
                        logger.info("3x-ui user %s deleted and verified", email)
                        return True
                except Exception as exc:
                    # Keep trying other inbounds; the final readback below
                    # still fails closed if the panel never becomes readable.
                    logger.warning(
                        "3x-ui deletion readback for user %s failed (%s)",
                        email, type(exc).__name__,
                    )

        verified = await _xui_user_absent_on_all_inbounds(api, email)
        if not verified:
            logger.error("3x-ui user %s remains on at least one inbound", email)
        return verified
    except Exception as exc:
        logger.error(
            "Unable to confirm 3x-ui deletion for user %s: %s", email, exc
        )
        return False


async def update_xui_user(
    user_id: int | str,
    days: int = 0,
    limit_ip: Optional[int] = None,
    limit_hwid: Optional[int] = None,
    new_expiry_ms: Optional[int] = None,
    enable: Optional[bool] = None,
    inbound_ids: Optional[List[int]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Safely update client in 3x-ui WITHOUT deleting or changing UUID/sub_id.
    Updates expiry, the IP limit, the independent HWID limit, and enable state.
    """
    email = str(user_id)
    logger.info("update_xui_user: email=%s days=%d limit_ip=%s new_expiry_ms=%s enable=%s", email, days, limit_ip, new_expiry_ms, enable)

    try:
        api = await _get_api()
        client_uuid = await _find_client_uuid(api, email, inbound_ids)

        if not client_uuid:
            logger.info("update_xui_user: client %s not found in 3x-ui", email)
            return None

        # Получаем текущие настройки клиента
        client = None
        try:
            client = await _api_call_with_retry(api.client.get_by_email, email)
        except Exception as e:
            logger.warning("update_xui_user: failed to get client settings for %s: %s", email, e)

        # UUID alone is not enough to safely update an existing client: without
        # the current object we cannot preserve its expiry, device limit, traffic
        # cap, or subscription ID. Fail closed instead of resetting fields.
        if not client or not getattr(client, "uuid", None):
            logger.error("update_xui_user: refusing partial update for %s; full client details unavailable", email)
            return None

        current_limit_ip = int(getattr(client, "limit_ip", 0) or 0)
        current_sub_id = client.sub_id if (client and client.sub_id) else ""
        sub_id = current_sub_id or client_uuid.replace("-", "")[:16]

        final_limit_ip = limit_ip if limit_ip is not None else current_limit_ip

        import time
        now_ms = int(time.time() * 1000)
        current_expiry_ms = (client.expiry_time or 0) if client else 0

        if new_expiry_ms is not None:
            final_expiry_ms = new_expiry_ms
        else:
            base_ms = max(current_expiry_ms, now_ms)
            final_expiry_ms = base_ms + days * 86400 * 1000

        is_enabled = enable if enable is not None else True

        if not await update_xui_client_settings(
            user_id,
            limit_ip=final_limit_ip,
            limit_hwid=limit_hwid,
            expiry_ms=final_expiry_ms,
            enable=is_enabled,
        ):
            logger.error("3x-ui did not confirm client update")
            return None
        logger.info(
            "update_xui_user: %s updated (uuid=%s, limit_ip=%d, expiry=%s)",
            email,
            client_uuid,
            final_limit_ip,
            (datetime.fromtimestamp(final_expiry_ms / 1000).strftime("%d.%m.%Y") if final_expiry_ms else "без срока"),
        )

        subscription_url = build_public_sub_url(sub_id)
        return {
            "subscription_url": subscription_url,
            "username": email,
            "uuid": client_uuid,
            "sub_id": sub_id,
            "expiry_time": final_expiry_ms,
            "limit_ip": final_limit_ip,
        }

    except Exception as e:
        logger.exception("update_xui_user FAILED for user=%d: %s", user_id, e)
        return None


async def update_xui_user_expiry(
    user_id: int, days: int, limit_ip: Optional[int] = None, limit_hwid: Optional[int] = None,
) -> bool:
    """Backward-compatible wrapper to update client expiry and optional limit_ip."""
    res = await update_xui_user(user_id, days=days, limit_ip=limit_ip, limit_hwid=limit_hwid)
    return res is not None


async def get_xui_client_details(
    user_id: int, *, strict: bool = False,
) -> Optional[Dict[str, Any]]:
    """Get full details of client in 3x-ui including UUID and sub_id."""
    email = str(user_id)
    try:
        api = await _get_api()
        client = await _api_call_with_retry(api.client.get_by_email, email)
        if not client or not client.uuid:
            # The panel's aggregate client endpoint can return no object while
            # one of the configured inbounds still has the client. Recover
            # read-only from those inbounds so key management and reissue do
            # not report a false missing profile.
            scans = await asyncio.gather(
                *(_api_call_with_retry(api.inbound.get_by_id, inbound_id)
                  for inbound_id in XUI_INBOUND_IDS),
                return_exceptions=True,
            )
            candidates = [
                item
                for inbound in scans if not isinstance(inbound, Exception)
                for item in (getattr(inbound, "client_stats", None) or [])
                if str(getattr(item, "email", "")) == email and getattr(item, "uuid", None)
            ]
            identities = {
                (str(item.uuid), int(item.expiry_time or 0), bool(item.enable))
                for item in candidates
            }
            if len(identities) != 1:
                return None
            uuid_value, expiry_value, enabled_value = next(iter(identities))
            client = candidates[0].model_copy(update={
                "uuid": uuid_value,
                "expiry_time": expiry_value,
                "enable": enabled_value,
            })
            logger.info("Recovered client profile from configured inbound data")
        sub_id = client.sub_id or client.uuid.replace("-", "")[:16]
        limit_hwid = 0
        try:
            device_state = await get_xui_devices(user_id)
            limit_hwid = int(device_state.get("limit_hwid", 0))
        except Exception:
            logger.warning("Could not read HWID limit for a client")
        return {
            "uuid": client.uuid,
            "sub_id": sub_id,
            "email": email,
            "limit_ip": int(client.limit_ip or 0),
            "limit_hwid": limit_hwid,
            "expiry_time": client.expiry_time or 0,
            "subscription_url": _build_sub_url(sub_id),
            "enable": client.enable,
        }
    except Exception as e:
        # The installed 3x-ui client raises ValueError("...record not found")
        # for a normal absent client instead of returning None. Treat only
        # that explicit response as absence so a first-time trial can proceed;
        # strict callers must still fail closed on transport/auth/API errors.
        if isinstance(e, ValueError) and "record not found" in str(e).lower():
            return None
        logger.debug("get_xui_client_details failed for user %d: %s", user_id, e)
        if strict:
            raise
        return None


async def get_user_subscription_links(user_id: int) -> Optional[List[str]]:
    email = str(user_id)
    try:
        api = await _get_api()

        sub_id: Optional[str] = None
        try:
            client = await _api_call_with_retry(api.client.get_by_email, email)
            if client:
                sub_id = client.sub_id
        except Exception as e:
            logger.debug("get_user_subscription_links: get_by_email failed for %s (%s)", email, type(e).__name__)

        if not sub_id:
            # Fallback across exactly the inbounds used to build subscriptions.
            for inbound_id in XUI_INBOUND_IDS:
                try:
                    inbound = await _api_call_with_retry(api.inbound.get_by_id, inbound_id)
                    for c in (inbound.client_stats or []) if inbound else []:
                        if c.email == email and c.sub_id:
                            sub_id = c.sub_id
                            break
                except Exception as e:
                    logger.debug("get_user_subscription_links: inbound %d failed for %s (%s)", inbound_id, email, type(e).__name__)
                if sub_id:
                    break

        if not sub_id:
            logger.warning("get_user_subscription_links: client %s has no sub_id", email)
            return []

        url = build_public_sub_url(sub_id)
        logger.info("get_user_subscription_links: resolved URL for user %s", email)
        return [url]

    except Exception as e:
        logger.error("get_user_subscription_links FAILED for user=%d (%s)", user_id, type(e).__name__)
        return None


async def _fetch_sub_links(client_api, sub_id: str) -> List[str]:
    """Fetch panel-generated share links for a subscription id.

    ``subLinks`` mirrors the subscription view: it contains only inbounds that
    are currently enabled, so disabled standbys are not advertised.  The call
    takes the authenticated panel API and is therefore not subject to the
    public subscription listener's HWID gate.
    """
    async def request(path: str) -> List[str]:
        url = client_api._url(path)
        response = await client_api._get(url, {"Accept": "application/json"})
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not payload.get("success"):
            raise RuntimeError("3x-ui links API returned an unsuccessful response")
        raw = payload.get("obj")
        if not isinstance(raw, list):
            return []
        return [
            item.strip()
            for item in raw
            if isinstance(item, str) and "://" in item
        ]

    return await _api_call_with_retry(
        request,
        f"panel/api/clients/subLinks/{quote(sub_id, safe='')}",
    )


async def get_subscription_client_metadata(sub_id: str) -> Optional[Dict[str, Any]]:
    """Return traffic and expiry metadata for one subscription id.

    The public 3x-ui feed refuses requests without a registered HWID, while the
    authenticated panel API has the same client row.  Callers use this to keep
    ``Subscription-Userinfo`` available on the no-HWID fallback path without
    ever exposing the subscription id or client credentials in logs.
    """
    clean_id = str(sub_id or "").strip()
    if not clean_id:
        return None
    try:
        api = await _get_api()
        client_api = api.client

        async def fetch_json(path: str):
            async def request():
                url = client_api._url(path)
                response = await client_api._get(url, {"Accept": "application/json"})
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict) or not payload.get("success"):
                    raise RuntimeError("3x-ui client metadata request failed")
                return payload.get("obj")

            return await _api_call_with_retry(request)

        # The subscription-scoped endpoint returns one ~1 KB record instead of
        # streaming every panel client on each subscription refresh. Fall back
        # to the full list only if an older panel lacks the dedicated route.
        try:
            obj = await fetch_json(
                f"panel/api/clients/get/subId/{quote(clean_id, safe='')}"
            )
            candidates = obj if isinstance(obj, list) else [obj] if isinstance(obj, dict) else []
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                client = candidate.get("client") if isinstance(candidate.get("client"), dict) else candidate
                row_sub_id = str(client.get("subId") or "")
                if row_sub_id != clean_id:
                    continue
                traffic = client.get("traffic") if isinstance(client.get("traffic"), dict) else {}
                used = max(0, int(candidate.get("usedTraffic") or 0))
                total_bytes = max(0, int(client.get("totalGB") or traffic.get("total") or 0))
                expiry_raw = int(client.get("expiryTime") or traffic.get("expiryTime") or 0)
                expiry_ts = expiry_raw // 1000 if expiry_raw >= 10**11 else expiry_raw
                return {
                    "up": max(0, int(traffic.get("up") or 0)),
                    "down": max(0, int(traffic.get("down") or used)),
                    "total_bytes": total_bytes,
                    "expiry_ts": max(0, expiry_ts),
                    "enable": bool(client.get("enable", True)),
                }
        except Exception:
            pass

        items = await fetch_json("panel/api/clients/list")
    except Exception as exc:
        logger.warning(
            "get_subscription_client_metadata failed for sub=%s (%s)",
            clean_id[:4], type(exc).__name__,
        )
        return None

    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        traffic = item.get("traffic") if isinstance(item.get("traffic"), dict) else {}
        row_sub_id = str(item.get("subId") or traffic.get("subId") or "")
        if row_sub_id != clean_id:
            continue
        uploaded = max(0, int(traffic.get("up") or 0))
        downloaded = max(0, int(traffic.get("down") or 0))
        total_bytes = max(0, int(traffic.get("total") or 0))
        if total_bytes <= 0:
            total_bytes = max(0, int(item.get("totalGB") or 0))
        expiry_raw = int(item.get("expiryTime") or traffic.get("expiryTime") or 0)
        # Newer panels report milliseconds; older rows used Unix seconds.
        expiry_ts = expiry_raw // 1000 if expiry_raw >= 10**11 else expiry_raw
        return {
            "up": uploaded,
            "down": downloaded,
            "total_bytes": total_bytes,
            "expiry_ts": max(0, expiry_ts),
            "enable": bool(item.get("enable", True)),
        }
    return None


async def get_sub_server_links(sub_id: str) -> Optional[List[str]]:
    """Return share links for a subscription id without the HWID gate.

    Callers use this as a fallback when the public feed answers ``404`` with
    ``X-Hwid-Not-Supported`` because the importing client did not send an
    HWID yet.  ``None`` means the panel API itself failed; an empty list means
    the panel confirmed that the subscription currently has no links.
    """
    clean_id = str(sub_id or "").strip()
    if not clean_id:
        return []
    try:
        api = await _get_api()
        return await _fetch_sub_links(api.client, clean_id)
    except Exception as e:
        logger.warning(
            "get_sub_server_links failed for sub=%s (%s)",
            clean_id[:4], type(e).__name__,
        )
        return None


async def get_user_server_links(user_id: int) -> Optional[List[str]]:
    """Return panel-generated share links for one client.

    The public subscription listener enforces the HWID gate, so a server-side
    fetch without the device headers can legitimately return 404. The
    authenticated panel API already knows the client's inbounds and returns
    the same links, which lets callers still show the active servers.
    """
    email = str(int(user_id))
    try:
        api = await _get_api()
        client_api = api.client

        sub_id = ""
        try:
            client = await _api_call_with_retry(client_api.get_by_email, email)
            sub_id = getattr(client, "sub_id", "") or ""
        except Exception as e:
            logger.debug(
                "get_user_server_links: get_by_email failed for %s (%s)",
                email, type(e).__name__,
            )

        # subLinks mirrors the subscription view: it contains only inbounds
        # that are currently enabled, so disabled standbys are not advertised.
        if sub_id:
            try:
                return await _fetch_sub_links(client_api, sub_id)
            except Exception as e:
                logger.debug(
                    "get_user_server_links: subLinks failed for %s (%s)",
                    email, type(e).__name__,
                )

        async def request(path: str) -> List[str]:
            url = client_api._url(path)
            response = await client_api._get(url, {"Accept": "application/json"})
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or not payload.get("success"):
                raise RuntimeError("3x-ui links API returned an unsuccessful response")
            raw = payload.get("obj")
            if not isinstance(raw, list):
                return []
            return [
                item.strip()
                for item in raw
                if isinstance(item, str) and "://" in item
            ]

        return await _api_call_with_retry(
            request, f"panel/api/clients/links/{quote(email, safe='')}",
        )
    except Exception as e:
        logger.warning("get_user_server_links failed for user=%d (%s)", user_id, type(e).__name__)
        return None


def format_traffic(bytes_used: int) -> str:
    if bytes_used < 1024 * 1024:
        return f"{bytes_used / 1024:.2f} КБ"
    elif bytes_used < 1024 * 1024 * 1024:
        return f"{bytes_used / (1024 * 1024):.2f} МБ"
    else:
        return f"{bytes_used / (1024 * 1024 * 1024):.2f} ГБ"


def get_api_client():
    """Stub для совместимости с main.py (3x-ui не требует pre-init)"""
    return None
