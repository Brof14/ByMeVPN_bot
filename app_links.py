"""Helpers for opening the ByMeVPN mobile app directly from Telegram.

Telegram only accepts HTTP(S) or ``tg://`` URLs in inline URL buttons, so a
``bymevpn://`` deep link cannot be attached to a button directly.  Instead the
bot points the button at our small ``/app/login`` page, which tries to launch
the app immediately and keeps a manual button as a fallback.
"""
from __future__ import annotations

import html
import re
from functools import lru_cache
from pathlib import Path
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from urllib.parse import quote, urlencode, urlsplit

from config import APP_CONNECT_PAGE_URL, APP_PUBLIC_URL, BOT_TOKEN

APP_SCHEME = "bymevpn"

# The handover page is intentionally locked down. The brand mark is served from
# the same origin, so only ``img-src 'self'`` is added to the otherwise closed
# default policy; without it browsers hide the logo and show its alt text.
APP_LOGIN_CONTENT_SECURITY_POLICY = (
    "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; "
    "script-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'none'"
)

# Keep the redirect page small and predictable; these limits also protect the
# endpoint from unusually long query strings.
MAX_SUBSCRIPTION_URL_LENGTH = 2048
MAX_USER_NAME_LENGTH = 128


def _login_params(subscription_url: str = "", user_name: str = "") -> dict[str, str]:
    params: dict[str, str] = {}
    if subscription_url:
        params["sub"] = subscription_url
    if user_name:
        params["name"] = user_name
    return params


def build_app_login_url(subscription_url: str = "", user_name: str = "") -> str:
    """Build the deep link understood by the ByMeVPN app."""
    query = urlencode(_login_params(subscription_url, user_name))
    return f"{APP_SCHEME}://login" + (f"?{query}" if query else "")


def build_app_telegram_auth_url() -> str:
    """Start the app's own Telegram-confirmed sign-in without exposing a VPN key."""
    return f"{APP_SCHEME}://login?auth=telegram"


def build_app_redirect_url(subscription_url: str = "", user_name: str = "") -> str:
    """Hand a short-lived encrypted ticket to the trusted HTTPS app opener."""
    base = urlsplit(APP_PUBLIC_URL)
    if subscription_url and (
        base.scheme != "https" or not base.hostname or base.username is not None
        or base.password is not None or base.query or base.fragment
    ):
        raise ValueError("APP_PUBLIC_URL must be a secure HTTPS origin for app handover")
    query = urlencode({"ticket": build_connect_ticket(subscription_url, user_name)} if subscription_url else {})
    return f"{APP_PUBLIC_URL}/app/login" + (f"?{query}" if query else "")


def build_android_intent_url(deep_link: str) -> str:
    """Android intent URL; more reliable than a bare custom scheme in Chrome."""
    parts = urlsplit(deep_link)
    target = f"{parts.netloc}{parts.path}"
    query = f"?{parts.query}" if parts.query else ""
    return f"intent://{target}{query}#Intent;scheme={parts.scheme};end"


def _js_string(value: str) -> str:
    """Encode a value for inline JavaScript without allowing </script> breaks."""
    return (
        json.dumps(value)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_app_open_page(deep_link: str) -> str:
    """Render the page that hands the user over from the browser to the app."""
    if not deep_link.startswith(f"{APP_SCHEME}://"):
        raise ValueError("invalid app deep link")

    escaped_link = html.escape(deep_link, quote=True)
    js_link = _js_string(deep_link)
    js_intent = _js_string(build_android_intent_url(deep_link))

    install_url = html.escape(APP_PUBLIC_URL.rstrip("/") + "/app", quote=True)
    return f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>Открываем ByMeVPN…</title>
<style>
  /* Hallmark · v2.0.0 · custom brand direction: quiet navy, electric blue and green */
  /* Critique: one clear handoff action, with the subscription-safe deep link preserved. */
  :root {{
    color-scheme: dark;
    --font-ui: Inter, system-ui, -apple-system, "Segoe UI", sans-serif;
    --color-bg: #07111d;
    --color-surface: #101d2b;
    --color-line: #273747;
    --color-ink: #f3f7fb;
    --color-muted: #a9b9c8;
    --color-quiet: #8194a6;
    --color-blue: #158fff;
    --color-cyan: #27d5e8;
    --color-green: #6be6bc;
    --color-focus: #80dfff;
    --color-shadow: rgb(0 0 0 / 34%);
    --radius-card: 12px;
    --radius-control: 9px;
  }}
  *, *::before, *::after {{ box-sizing: border-box; }}
  html, body {{ overflow-x: clip; }}
  body {{
    margin: 0; min-height: 100svh; display: grid; place-items: center;
    padding: clamp(16px, 5vw, 40px);
    font-family: var(--font-ui); background: var(--color-bg); color: var(--color-ink);
  }}
  main {{ width: min(100%, 440px); min-width: 0; }}
  .panel {{ position: relative; overflow: clip; padding: clamp(24px, 6vw, 40px); border: 1px solid var(--color-line); border-radius: var(--radius-card); background: var(--color-surface); text-align: center; }}
  .panel::before {{ position: absolute; inset: 0 0 auto; height: 3px; background: linear-gradient(112deg, var(--color-blue), var(--color-cyan) 54%, var(--color-green)); content: ""; }}
  .logo {{
    display: block; width: min(36vw, 132px); height: auto; aspect-ratio: 1; object-fit: contain;
    margin: 0 auto 24px; border: 1px solid var(--color-line); border-radius: 12px;
  }}
  h1 {{ font-size: clamp(1.4rem, 6vw, 1.8rem); line-height: 1.2; overflow-wrap: break-word; min-width: 0; margin: 0 0 12px; }}
  p {{ color: var(--color-muted); line-height: 1.55; margin: 0 0 22px; }}
  .button {{
    display: flex; min-height: 54px; align-items: center; justify-content: center;
    padding: 14px 18px; border: 1px solid var(--color-green); border-radius: var(--radius-control);
    background: var(--color-green); color: var(--color-bg); font-size: 17px;
    font-weight: 750; text-decoration: none;
  }}
  .button:hover {{ filter: brightness(1.08); }}
  a:focus-visible {{ outline: 3px solid var(--color-focus); outline-offset: 4px; }}
  .hint {{ margin: 18px 0 0; color: var(--color-quiet); font-size: .9rem; }}
  .hint a {{ color: var(--color-blue); }}
  @media (prefers-reduced-motion: reduce) {{ html {{ scroll-behavior: auto; }} }}
</style>
</head>
<body>
<main><section class="panel">
  <img class="logo" src="/app/logo" alt="Логотип ByMeVPN" width="132" height="132">
  <h1>Открываем приложение…</h1>
  <p>Откройте ByMeVPN и добавьте подписку. После этого включите VPN в приложении.</p>
  <a id="open-app" class="button" href="{escaped_link}">Открыть ByMeVPN</a>
  <p class="hint">Если приложение не открылось, попробуйте ещё раз или установите его по ссылке ниже. <a href="{install_url}">Скачать ByMeVPN для Android</a> · <a href="https://t.me/ByMeVPNSupportBot">Поддержка</a></p>
</section></main>
<script>
(function () {{
  var deepLink = {js_link};
  var target = /Android/i.test(navigator.userAgent) ? {js_intent} : deepLink;
  var button = document.getElementById("open-app");
  if (button) button.href = target;
  window.setTimeout(function () {{ window.location.href = target; }}, 150);
}})();
</script>
</body>
</html>"""


CONNECT_TICKET_TTL_SECONDS = 60 * 60
LEGACY_CONNECT_TICKET_TTL_SECONDS = 15 * 60


def _connect_aead():
    """Use the shared API secret so primary and secondary bots can serve the same page."""
    handoff_secret = os.getenv("APP_HANDOFF_SECRET") or os.getenv("JWT_SECRET") or BOT_TOKEN
    if not handoff_secret:
        raise RuntimeError("connection page secret is not configured")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = hashlib.sha256(b"bymevpn-connect-page-v1\0" + handoff_secret.encode("utf-8")).digest()
    return AESGCM(key)


def build_connect_ticket(subscription_url: str, user_name: str = "", *, now: int | None = None) -> str:
    """Encrypt the subscription link in a short-lived browser handover ticket."""
    value = subscription_url.strip()
    parsed = urlsplit(value)
    if (
        len(value) > MAX_SUBSCRIPTION_URL_LENGTH or parsed.scheme != "https"
        or not parsed.hostname or parsed.username is not None or parsed.password is not None
    ):
        raise ValueError("invalid secure subscription URL")
    issued = int(now if now is not None else time.time())
    payload = json.dumps({
        "sub": value,
        "name": "".join(ch for ch in user_name if ch.isprintable())[:MAX_USER_NAME_LENGTH],
        "iat": issued,
        "exp": issued + CONNECT_TICKET_TTL_SECONDS,
    }, separators=(",", ":")).encode("utf-8")
    nonce = os.urandom(12)
    encrypted = _connect_aead().encrypt(nonce, payload, b"bymevpn-connect-ticket-v1")
    return base64.urlsafe_b64encode(nonce + encrypted).decode("ascii").rstrip("=")


def read_connect_ticket(ticket: str, *, now: int | None = None) -> dict[str, str]:
    """Decrypt and validate a time-limited handover ticket."""
    if not ticket or len(ticket) > 4096:
        raise ValueError("invalid connection ticket")
    try:
        raw = base64.urlsafe_b64decode(ticket + "=" * (-len(ticket) % 4))
        if len(raw) < 29:
            raise ValueError
        payload = _connect_aead().decrypt(raw[:12], raw[12:], b"bymevpn-connect-ticket-v1")
        value = json.loads(payload)
        expiry = int(value.get("exp", 0))
        current = int(now if now is not None else time.time())
        if "iat" in value:
            issued = int(value["iat"])
            if issued > current + 5 or expiry != issued + CONNECT_TICKET_TTL_SECONDS:
                raise ValueError
        else:
            # Tickets created by the earlier 15-minute release remain usable for
            # up to one hour from issue, including links already sent by the bot.
            if expiry > current + LEGACY_CONNECT_TICKET_TTL_SECONDS + 5:
                raise ValueError
            expiry += CONNECT_TICKET_TTL_SECONDS - LEGACY_CONNECT_TICKET_TTL_SECONDS
        if current >= expiry:
            raise ValueError("connection ticket expired")
        subscription_url = str(value.get("sub", ""))
        parsed = urlsplit(subscription_url)
        if (
            parsed.scheme != "https" or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or len(subscription_url) > MAX_SUBSCRIPTION_URL_LENGTH
        ):
            raise ValueError
        return {
            "subscription_url": subscription_url,
            "user_name": "".join(ch for ch in str(value.get("name", "")) if ch.isprintable())[:MAX_USER_NAME_LENGTH],
        }
    except Exception as exc:
        raise ValueError("invalid or expired connection ticket") from exc


WHITELIST_CHECKOUT_TTL_SECONDS = 20 * 60
_VALID_WHITELIST_PACKAGES = frozenset({10, 20, 50, 100})
_VALID_CHECKOUT_PROVIDERS = frozenset({"yookassa", "stars", "cryptobot"})
CONNECT_CHECKOUT_TTL_SECONDS = 30 * 60
CONNECT_DEVICE_DELETE_TTL_SECONDS = 7 * 24 * 60 * 60
_VALID_PLAN_MONTHS = frozenset({1, 3, 6, 12})
_VALID_PLAN_DEVICES = frozenset({2, 5, 10})
_VALID_PLAN_PROVIDERS = frozenset({"yookassa", "stars", "crypto"})


def _connect_public_origin() -> str:
    """Return the configured HTTPS origin used by signed customer handoff pages."""
    base = urlsplit(APP_CONNECT_PAGE_URL)
    if (
        base.scheme != "https" or not base.hostname or base.path
        or base.query or base.fragment or base.username is not None
        or base.password is not None
    ):
        raise RuntimeError("APP_CONNECT_PAGE_URL must be a public HTTPS origin")
    return APP_CONNECT_PAGE_URL.rstrip("/")


def _read_signed_checkout_payload(
    ticket: str,
    *,
    aad: bytes,
    ttl_seconds: int,
    now: int | None = None,
) -> dict:
    if not ticket or len(ticket) > 4096:
        raise ValueError("invalid checkout ticket")
    try:
        raw = base64.urlsafe_b64decode(ticket + "=" * (-len(ticket) % 4))
        if len(raw) < 29:
            raise ValueError
        plaintext = _connect_aead().decrypt(raw[:12], raw[12:], aad)
        value = json.loads(plaintext)
        current = int(now if now is not None else time.time())
        issued, expiry = int(value["iat"]), int(value["exp"])
        if issued > current + 5 or expiry != issued + ttl_seconds or current >= expiry:
            raise ValueError
        return value
    except Exception as exc:
        raise ValueError("invalid or expired checkout ticket") from exc


def _build_signed_checkout_ticket(payload: dict, *, aad: bytes) -> str:
    plaintext = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    nonce = os.urandom(12)
    encrypted = _connect_aead().encrypt(nonce, plaintext, aad)
    return base64.urlsafe_b64encode(nonce + encrypted).decode("ascii").rstrip("=")


def build_whitelist_checkout_url(
    user_id: int,
    package_gb: int,
    provider: str,
    *,
    order_ref: str | None = None,
    return_path: str = "",
    now: int | None = None,
) -> str:
    """Create an encrypted, short-lived one-click redirect to a white-list invoice."""
    uid, gb = int(user_id), int(package_gb)
    method = str(provider or "").strip().lower()
    if uid <= 0 or gb not in _VALID_WHITELIST_PACKAGES or method not in _VALID_CHECKOUT_PROVIDERS:
        raise ValueError("invalid white-list checkout terms")
    reference = str(order_ref or secrets.token_urlsafe(18)).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", reference):
        raise ValueError("invalid white-list order reference")
    path = _safe_return_path(return_path)
    issued = int(now if now is not None else time.time())
    ticket = _build_signed_checkout_ticket({
        "uid": uid, "gb": gb, "provider": method, "ref": reference, "rp": path,
        "iat": issued, "exp": issued + WHITELIST_CHECKOUT_TTL_SECONDS,
    }, aad=b"bymevpn-whitelist-checkout-v1")
    return f"{_connect_public_origin()}/whitelist/checkout?ticket={quote(ticket, safe='')}"


def read_whitelist_checkout_ticket(ticket: str, *, now: int | None = None) -> dict:
    """Verify ownership, package, provider and expiry for a one-click invoice redirect."""
    value = _read_signed_checkout_payload(
        ticket, aad=b"bymevpn-whitelist-checkout-v1",
        ttl_seconds=WHITELIST_CHECKOUT_TTL_SECONDS, now=now,
    )
    try:
        uid = int(value["uid"])
        gb = int(value["gb"])
        provider = str(value["provider"])
        reference = str(value["ref"])
        path = _safe_return_path(str(value.get("rp") or ""))
    except (KeyError, TypeError, ValueError):
        raise ValueError("invalid checkout ticket") from None
    if (
        uid <= 0 or gb not in _VALID_WHITELIST_PACKAGES
        or provider not in _VALID_CHECKOUT_PROVIDERS
        or not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", reference)
    ):
        raise ValueError("invalid checkout ticket")
    return {
        "user_id": uid, "package_gb": gb, "provider": provider,
        "order_ref": reference, "return_path": path,
    }


def _safe_return_path(value: str) -> str:
    path = str(value or "")
    if not path:
        return ""
    if (
        len(path) > 512 or not path.startswith("/connect")
        or "//" in path or "\\" in path
        or any(ord(ch) < 32 for ch in path)
    ):
        raise ValueError("invalid return path")
    return path


def build_connect_checkout_ticket(
    user_id: int,
    months: int,
    devices: int,
    *,
    return_path: str = "",
    now: int | None = None,
) -> str:
    """Sign a short-lived regular-plan checkout for the connection page."""
    uid, term, limit = int(user_id), int(months), int(devices)
    if uid <= 0 or term not in _VALID_PLAN_MONTHS or limit not in _VALID_PLAN_DEVICES:
        raise ValueError("invalid plan checkout terms")
    path = _safe_return_path(return_path)
    issued = int(now if now is not None else time.time())
    payload = {
        "uid": uid, "months": term, "devices": limit,
        "ref": secrets.token_urlsafe(18), "rp": path,
        "iat": issued, "exp": issued + CONNECT_CHECKOUT_TTL_SECONDS,
    }
    return _build_signed_checkout_ticket(payload, aad=b"bymevpn-connect-checkout-v1")


def read_connect_checkout_ticket(ticket: str, *, now: int | None = None) -> dict:
    """Verify plan, owner and expiry for a connection-page checkout."""
    value = _read_signed_checkout_payload(
        ticket, aad=b"bymevpn-connect-checkout-v1",
        ttl_seconds=CONNECT_CHECKOUT_TTL_SECONDS, now=now,
    )
    try:
        uid, term, limit = int(value["uid"]), int(value["months"]), int(value["devices"])
        reference = str(value["ref"])
        path = _safe_return_path(str(value.get("rp") or ""))
    except (KeyError, TypeError, ValueError):
        raise ValueError("invalid checkout ticket") from None
    if (
        uid <= 0 or term not in _VALID_PLAN_MONTHS or limit not in _VALID_PLAN_DEVICES
        or not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", reference)
    ):
        raise ValueError("invalid checkout ticket")
    return {
        "user_id": uid, "months": term, "devices": limit,
        "order_ref": reference, "return_path": path,
    }


def build_connect_device_delete_ticket(
    user_id: int, device_id: int, *, now: int | None = None,
) -> str:
    """Sign one owner-bound device removal for the connection page."""
    uid, did = int(user_id), int(device_id)
    if uid <= 0 or did <= 0:
        raise ValueError("invalid device removal terms")
    issued = int(now if now is not None else time.time())
    payload = {
        "uid": uid, "did": did,
        "iat": issued, "exp": issued + CONNECT_DEVICE_DELETE_TTL_SECONDS,
    }
    return _build_signed_checkout_ticket(payload, aad=b"bymevpn-connect-device-delete-v1")


def read_connect_device_delete_ticket(ticket: str, *, now: int | None = None) -> dict:
    value = _read_signed_checkout_payload(
        ticket, aad=b"bymevpn-connect-device-delete-v1",
        ttl_seconds=CONNECT_DEVICE_DELETE_TTL_SECONDS, now=now,
    )
    try:
        uid, did = int(value["uid"]), int(value["did"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("invalid device ticket") from None
    if uid <= 0 or did <= 0:
        raise ValueError("invalid device ticket")
    return {"user_id": uid, "device_id": did}


_VPN_CLIENT_HINTS = (
    ("v2rayng", "v2rayNG", ("v2rayng",)),
    ("v2rayn", "v2rayN", ("v2rayn",)),
    ("v2raytun", "v2rayTun", ("v2raytun", "v2ray tun")),
    ("hiddify", "Hiddify", ("hiddify",)),
    ("singbox", "sing-box", ("sing-box", "singbox")),
    ("koala", "Koala Clash", ("koala",)),
    ("bymevpn", "ByMeVPN", ("bymevpn", "byme vpn")),
    ("incy", "INCY", ("incy",)),
    ("happ", "Happ", ("happ",)),
)


def _device_client_from_user_agent(user_agent: str) -> tuple[str, str]:
    """Best-effort VPN client label and icon from the panel user agent."""
    value = str(user_agent or "").lower()
    for icon, label, hints in _VPN_CLIENT_HINTS:
        if any(hint in value for hint in hints):
            return label, icon
    return "", ""


def _device_os_from_user_agent(user_agent: str) -> str:
    value = str(user_agent or "").lower()
    if "android" in value:
        return "Android"
    if any(hint in value for hint in ("iphone", "ipad", "ios")):
        return "iOS"
    if "windows" in value:
        return "Windows"
    if any(hint in value for hint in ("macintosh", "mac os", "macos", "darwin")):
        return "macOS"
    if "linux" in value:
        return "Linux"
    return ""


def _permanent_connect_signature(
    user_id: int, subscription_url: str, key_id: int | None = None,
    *, link_seed: str = "",
) -> str:
    """Sign a key-specific permanent page link with its durable rotation epoch.

    Legacy v2 MACs remain readable only until the first successful reissue.
    New v3 MACs include an individual random DB epoch, revoked on reissue.
    """
    secret = os.getenv("APP_HANDOFF_SECRET") or os.getenv("JWT_SECRET") or BOT_TOKEN
    if not secret or int(user_id) <= 0 or not subscription_url:
        raise ValueError("connection link cannot be signed")
    parsed = urlsplit(subscription_url)
    if parsed.scheme != "https" or not parsed.hostname or len(subscription_url) > MAX_SUBSCRIPTION_URL_LENGTH:
        raise ValueError("invalid VPN subscription URL")
    fingerprint = hashlib.sha256(subscription_url.encode("utf-8")).hexdigest()
    if link_seed:
        try:
            if len(link_seed) != 64 or len(bytes.fromhex(link_seed)) != 32:
                raise ValueError
        except ValueError:
            raise ValueError("invalid connection link epoch") from None
        payload = f"connect-v3:{int(user_id)}:{int(key_id or 0)}:{fingerprint}:{link_seed}"
    else:
        payload = f"connect-v2:{int(user_id)}:{int(key_id or 0)}:{fingerprint}"
    return hmac.new(
        hashlib.sha256(secret.encode()).digest(), payload.encode(), hashlib.sha256,
    ).hexdigest()


def build_connect_page_url(
    subscription_url: str, user_name: str = "", *,
    user_id: int | None = None, key_id: int | None = None,
    link_seed: str = "",
) -> str:
    if not APP_CONNECT_PAGE_URL:
        raise RuntimeError("APP_CONNECT_PAGE_URL must be configured for secure connection handover")
    base = urlsplit(APP_CONNECT_PAGE_URL)
    if base.scheme != "https" or not base.hostname or base.path or base.username is not None or base.password is not None:
        raise ValueError("APP_CONNECT_PAGE_URL must be an HTTPS origin")
    if user_id is not None:
        uid, kid = int(user_id), int(key_id or 0)
        signature = _permanent_connect_signature(uid, subscription_url, kid, link_seed=link_seed)
        return f"{APP_CONNECT_PAGE_URL}/connect?u={uid}&k={kid}&s={signature}"
    ticket = build_connect_ticket(subscription_url, user_name)
    return f"{APP_CONNECT_PAGE_URL}/connect?ticket={quote(ticket)}"


async def build_user_connect_page_url(
    subscription_url: str, user_name: str = "", *,
    user_id: int, key_id: int | None = None,
) -> str:
    """Use the same random connection-link epoch on every screen and worker."""
    from database import get_or_create_connect_link_seed
    seed = await get_or_create_connect_link_seed(user_id)
    return build_connect_page_url(
        subscription_url, user_name, user_id=user_id, key_id=key_id, link_seed=seed,
    )


def _family_connect_signature(
    user_id: int,
    key_id: int,
    subscription_url: str,
    inviter_name: str,
    *,
    link_seed: str,
) -> str:
    """Bind a family-facing connection page to one account, key and link epoch."""
    secret = os.getenv("APP_HANDOFF_SECRET") or os.getenv("JWT_SECRET") or BOT_TOKEN
    uid, kid = int(user_id), int(key_id)
    name = "".join(ch for ch in str(inviter_name or "") if ch.isprintable())[:MAX_USER_NAME_LENGTH]
    parsed = urlsplit(str(subscription_url or ""))
    if (
        not secret or uid <= 0 or kid < 0 or parsed.scheme != "https"
        or not parsed.hostname or parsed.username is not None or parsed.password is not None
        or len(str(subscription_url)) > MAX_SUBSCRIPTION_URL_LENGTH
    ):
        raise ValueError("invalid family connection terms")
    try:
        if len(link_seed) != 64 or len(bytes.fromhex(link_seed)) != 32:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("invalid connection link epoch") from None
    fingerprint = hashlib.sha256(str(subscription_url).encode("utf-8")).hexdigest()
    name_fingerprint = hashlib.sha256(name.encode("utf-8")).hexdigest()
    payload = f"connect-family-v1:{uid}:{kid}:{fingerprint}:{name_fingerprint}:{link_seed}"
    return hmac.new(
        hashlib.sha256(secret.encode("utf-8")).digest(),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def build_family_connect_page_url(
    subscription_url: str,
    inviter_name: str,
    *,
    user_id: int,
    key_id: int | None = None,
    link_seed: str,
) -> str:
    """Create a permanent, revocable link to the read-only family connection page."""
    base = urlsplit(APP_CONNECT_PAGE_URL)
    if (
        base.scheme != "https" or not base.hostname or base.path or base.query
        or base.fragment or base.username is not None or base.password is not None
    ):
        raise ValueError("APP_CONNECT_PAGE_URL must be an HTTPS origin")
    uid, kid = int(user_id), int(key_id or 0)
    name = "".join(ch for ch in str(inviter_name or "") if ch.isprintable())[:MAX_USER_NAME_LENGTH]
    signature = _family_connect_signature(
        uid, kid, subscription_url, name, link_seed=link_seed,
    )
    return (
        f"{APP_CONNECT_PAGE_URL}/connect?f=1&u={uid}&k={kid}"
        f"&n={quote(name, safe='')}&s={signature}"
    )


def verify_family_connect_token(
    user_id: int,
    key_id: int,
    subscription_url: str,
    inviter_name: str,
    signature: str,
    *,
    link_seed: str,
) -> bool:
    """Verify a family link without exposing a subscription URL in its address."""
    if len(str(signature or "")) != 64:
        return False
    try:
        expected = _family_connect_signature(
            user_id, key_id, subscription_url, inviter_name, link_seed=link_seed,
        )
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(expected, signature)


def verify_permanent_connect_token(
    user_id: int, signature: str, subscription_url: str = "", *,
    key_id: int | None = None, link_seed: str = "",
) -> bool:
    """Credential changes revoke previously shared permanent links."""
    if len(signature) != 64:
        return False
    try:
        expected = _permanent_connect_signature(user_id, subscription_url, key_id, link_seed=link_seed)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(expected, signature)


@lru_cache(maxsize=1)
def _connection_page_template() -> str:
    return (Path(__file__).resolve().parent / "templates" / "connect.html").read_text(encoding="utf-8")


def render_connection_choice_page(
    subscription_url: str,
    user_name: str = "",
    *,
    expires_at: int | None = None,
    user_id: int | None = None,
    device_limit: int = 0,
    devices: list[dict] | None = None,
    partner_balance: int = 0,
    invited_count: int = 0,
    paid_referrals: int = 0,
    referral_url: str = "",
    whitelist_links: list[dict] | None = None,
    whitelist_usage: list[dict] | None = None,
    return_path: str = "",
    family_mode: bool = False,
    inviter_name: str = "",
    family_url: str = "",
) -> str:
    """Render the owner page or its restricted, shareable family view."""
    from html import escape

    sub = _js_string(subscription_url)
    expiry = max(0, int(expires_at or 0))
    now = int(time.time())
    # Family pages are read-only: do not embed owner checkout or device controls.
    owner_id = 0 if family_mode else max(0, int(user_id or 0))
    try:
        safe_return_path = _safe_return_path(return_path)
    except ValueError:
        safe_return_path = ""
    qr_markup = '<div class="qr-placeholder">QR-код временно недоступен</div>'
    try:
        import io
        import qrcode
        from qrcode.image.svg import SvgPathImage

        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_H,
            box_size=8,
            border=2,
        )
        qr.add_data("happ://add/" + subscription_url)
        qr.make(fit=True)
        buffer = io.BytesIO()
        qr.make_image(
            image_factory=SvgPathImage,
            fill_color="#168CCB",
            back_color="#F3FBFF",
        ).save(buffer)
        qr_svg = buffer.getvalue().decode("utf-8")
        qr_svg = qr_svg[qr_svg.find("<svg"):]
        qr_svg = qr_svg.replace('fill="#000000"', 'fill="url(#qrInk)"', 1)
        gradient = (
            '<defs><linearGradient id="qrInk" x1="0" y1="0" x2="1" y2="1">'
            '<stop offset="0" stop-color="#1d7ff0"/>'
            '<stop offset=".55" stop-color="#22b8e6"/>'
            '<stop offset="1" stop-color="#25d9a4"/>'
            '</linearGradient></defs>'
        )
        marker = qr_svg.find(">") + 1
        qr_svg = qr_svg[:marker] + gradient + qr_svg[marker:]
        qr_markup = qr_svg
    except Exception:
        # Keep the existing manual import route available if the QR renderer is unavailable.
        pass

    encoded_sub = quote(subscription_url, safe="")
    tun = {
        "name": "v2RayTun", "icon": "v2raytun",
        "deep": "v2raytun://import/" + subscription_url,
        "download": "https://v2raytun.com/",
        "note": "Импортируйте ссылку подписки — v2RayTun поддерживает VLESS и другие протоколы Xray.",
    }
    tun_android = {
        "name": tun["name"], "icon": tun["icon"],
        "deep": tun["deep"],
        "download": "https://play.google.com/store/apps/details?id=com.v2raytun.android",
        "note": "Импортируйте ссылку подписки — v2RayTun поддерживает VLESS и другие протоколы Xray.",
    }
    hiddify = {
        "name": "Hiddify", "icon": "hiddify",
        "deep": "hiddify://install-sub?url=" + encoded_sub + "#ByMeVPN",
        "download": "https://github.com/hiddify/hiddify-app/releases/latest",
        "note": "Откройте ссылку и подтвердите добавление профиля.",
    }
    hiddify_android = {
        **hiddify,
        "download": "https://play.google.com/store/apps/details?id=app.hiddify.com",
    }
    hiddify_ios = {
        **hiddify,
        "download": "https://apps.apple.com/us/app/hiddify-proxy-vpn/id6596777532",
    }
    v2rayng = {
        "name": "v2rayNG", "icon": "v2rayng",
        "deep": "v2rayng://install-config/?url=" + encoded_sub,
        "download": "https://github.com/2dust/v2rayNG/releases/latest",
        "note": "Ссылка откроет импорт подписки в v2rayNG. Доступно для Android.",
    }
    v2box = {
        "name": "V2Box", "icon": "v2box", "manual": True,
        "note": "Скопируйте ссылку. В V2Box откройте Configs → + → Add Subscription и вставьте её.",
        "deep": "v2box://install-sub?url=" + encoded_sub + "#ByMeVPN",
        "download": "https://apps.apple.com/us/app/v2box-v2ray-client/id6446814690",
    }
    streisand = {
        "name": "Streisand", "icon": "streisand", "manual": True,
        "note": "Скопируйте ссылку. В Streisand нажмите + — приложение добавит профиль из буфера обмена.",
        "download": "https://apps.apple.com/us/app/streisand/id6450534064",
    }
    singbox = {
        "name": "sing-box", "icon": "singbox", "manual": True,
        "note": "Для sing-box нужна отдельная конфигурация JSON.",
        "download": "https://play.google.com/store/apps/details?id=io.nekohasekai.sfa",
    }
    v2rayn = {
        "name": "v2rayN", "icon": "v2rayn", "manual": True,
        "note": "Скопируйте ссылку и добавьте её в разделе «Подписки» v2rayN.",
        "download": "https://github.com/2dust/v2rayN/releases/latest",
    }
    koala = {
        "name": "Koala Clash", "icon": "koala", "manual": True,
        "note": "Скопируйте ссылку и добавьте её как профиль подписки в Koala Clash.",
        "download": "https://github.com/coolcoala/koala-clash/releases/latest",
    }
    apps = {
        "android": [
            {"name": "Happ", "icon": "happ", "deep": "happ://add/" + subscription_url, "download": "https://play.google.com/store/apps/details?id=com.happproxy"},
            {"name": "INCY", "icon": "incy", "deep": "incy://import/" + subscription_url, "download": "https://play.google.com/store/apps/details?id=llc.itdev.incy"},
            tun_android,
            v2rayng,
            hiddify_android,
            singbox,
        ],
        "ios": [
            {"name": "INCY", "icon": "incy", "deep": "incy://import/" + subscription_url, "download": "https://apps.apple.com/us/app/incy/id6756943388"},
            {"name": "Happ", "icon": "happ", "deep": "happ://add/" + subscription_url, "download": "https://apps.apple.com/us/app/happ-proxy-utility/id6504287215"},
            hiddify_ios,
            tun,
            streisand,
            v2box,
            {
                "name": "OneXray", "icon": "onexray", "manual": True,
                "note": "Скопируйте ссылку и добавьте её в разделе Subscriptions.",
                "download": "https://apps.apple.com/us/app/onexray/id6745748773",
            },
            {
                "name": "4net", "icon": "4net", "manual": True,
                "note": "Импортируйте совместимую Xray-подписку по ссылке или QR-коду.",
                "download": "https://apps.apple.com/us/app/4net-proxy-vless-xray-vpn/id6813498672",
            },
        ],
        "windows": [
            {"name": "Happ", "icon": "happ", "deep": "happ://add/" + subscription_url, "download": "https://github.com/Happ-proxy/happ-desktop/releases/latest/download/setup-Happ.x64.exe"},
            v2rayn,
            koala,
            tun,
            hiddify,
        ],
        "macos": [
            {"name": "Happ", "icon": "happ", "deep": "happ://add/" + subscription_url, "download": "https://github.com/Happ-proxy/happ-desktop/releases/latest/download/Happ.macOS.universal.dmg"},
            {"name": "INCY", "icon": "incy", "deep": "incy://import/" + subscription_url, "download": "https://docs.incy.cc/"},
            v2rayn,
            koala,
            tun,
            hiddify,
            v2box,
        ],
        "linux": [
            {"name": "Happ", "icon": "happ", "deep": "happ://add/" + subscription_url, "download": "https://github.com/Happ-proxy/happ-desktop/releases/latest"},
            v2rayn,
            koala,
            hiddify,
        ],
    }
    safe_devices = []
    for item in ([] if family_mode else (devices or []))[:20]:
        if not isinstance(item, dict):
            continue
        try:
            device_id = int(item.get("id") or 0)
        except (TypeError, ValueError):
            device_id = 0
        user_agent = str(item.get("user_agent") or "")[:200]
        client_name, client_icon = _device_client_from_user_agent(user_agent)
        os_name = str(item.get("os") or "").strip()[:40] or _device_os_from_user_agent(user_agent)
        delete_ticket = ""
        if owner_id and device_id > 0:
            try:
                delete_ticket = build_connect_device_delete_ticket(owner_id, device_id)
            except (RuntimeError, ValueError):
                delete_ticket = ""
        try:
            last_seen = max(0, int(item.get("last_seen") or 0))
        except (TypeError, ValueError):
            last_seen = 0
        safe_devices.append({
            "id": device_id,
            "name": str(item.get("model") or item.get("os") or "Устройство")[:80],
            "os": os_name,
            "os_version": str(item.get("os_version") or "")[:40],
            "last_seen": last_seen,
            "client": client_name,
            "client_icon": client_icon,
            "delete_ticket": delete_ticket,
        })

    from constants import (
        TARIFF_DAYS, VALID_DEVICE_LIMITS, WHITELIST_PACKAGES,
        get_monthly_display, get_price_for_months,
    )
    period_labels = {1: "1 месяц", 3: "3 месяца", 6: "6 месяцев", 12: "12 месяцев"}
    tariffs = []
    for limit in ([] if family_mode else sorted(VALID_DEVICE_LIMITS)):
        for months in (1, 3, 6, 12):
            price, days = get_price_for_months(months, limit)
            checkout_url = ""
            if owner_id:
                try:
                    ticket = build_connect_checkout_ticket(
                        owner_id, months, limit, return_path=safe_return_path,
                    )
                    checkout_url = "/connect/checkout?ticket=" + quote(ticket, safe="")
                except (RuntimeError, ValueError):
                    checkout_url = ""
            tariffs.append({
                "months": months,
                "devices": limit,
                "label": period_labels[months],
                "days": days or TARIFF_DAYS[months],
                "price": int(price),
                "per_month": int(get_monthly_display(months, limit)),
                "url": checkout_url,
            })

    links_by_gb: dict[int, list[dict]] = {}
    for item in ([] if family_mode else (whitelist_links or [])):
        if not isinstance(item, dict):
            continue
        try:
            gb = int(item.get("gb"))
        except (TypeError, ValueError):
            continue
        if gb not in WHITELIST_PACKAGES:
            continue
        urls = []
        for entry in item.get("urls") or []:
            if not isinstance(entry, dict):
                continue
            url = str(entry.get("url") or "")
            label = str(entry.get("label") or "")[:24]
            provider = str(entry.get("provider") or "").strip().lower()
            if provider not in _VALID_CHECKOUT_PROVIDERS:
                provider = ""
            if url.startswith("https://") and label:
                urls.append({"provider": provider, "label": label, "url": url})
        if urls:
            links_by_gb[gb] = urls
    whitelist_packages = [] if family_mode else [
        {"gb": int(gb), "price": int(price), "urls": links_by_gb.get(int(gb), [])}
        for gb, price in WHITELIST_PACKAGES.items()
    ]
    safe_whitelist_usage = []
    for item in ([] if family_mode else (whitelist_usage or []))[:5]:
        if not isinstance(item, dict):
            continue
        try:
            quota_gb = int(item.get("gb"))
            renew_gb = int(item.get("renew_gb"))
            used_gb = max(0.0, float(item.get("used_gb") or 0))
            remaining_gb = max(0.0, float(item.get("remaining_gb") or 0))
            remaining_percent = max(0, min(100, int(item.get("remaining_percent") or 0)))
        except (TypeError, ValueError, OverflowError):
            continue
        if quota_gb <= 0 or renew_gb not in WHITELIST_PACKAGES:
            continue
        safe_whitelist_usage.append({
            "gb": quota_gb,
            "renew_gb": renew_gb,
            "used_gb": round(used_gb, 3),
            "remaining_gb": round(remaining_gb, 3),
            "remaining_percent": remaining_percent,
            "enabled": bool(item.get("enabled")),
            "urls": links_by_gb.get(renew_gb, []),
        })

    apps_json = _js_string(json.dumps(apps, ensure_ascii=False))
    devices_json = _js_string(json.dumps(safe_devices, ensure_ascii=False))
    whitelist_json = _js_string(json.dumps(whitelist_packages, ensure_ascii=False))
    whitelist_usage_json = _js_string(json.dumps(safe_whitelist_usage, ensure_ascii=False))
    tariffs_json = _js_string(json.dumps(tariffs, ensure_ascii=False))
    user_label = escape(str(user_name or "").strip()[:80], quote=True)
    safe_inviter_name = "".join(
        ch for ch in str(inviter_name or "") if ch.isprintable()
    )[:MAX_USER_NAME_LENGTH]
    safe_family_url = ""
    if family_url:
        try:
            expected_prefix = _connect_public_origin() + "/connect?f=1&"
            if str(family_url).startswith(expected_prefix) and len(str(family_url)) <= 2048:
                safe_family_url = str(family_url)
        except RuntimeError:
            safe_family_url = ""
    return (
        _connection_page_template()
        .replace("__APPS__", apps_json, 1)
        .replace("__DEVICES__", devices_json, 1)
        .replace("__WHITELIST__", whitelist_json, 1)
        .replace("__WHITELIST_USAGE__", whitelist_usage_json, 1)
        .replace("__TARIFFS__", tariffs_json, 1)
        .replace("__USER_NAME__", user_label, 1)
        .replace("__EXPIRES_AT__", str(expiry), 1)
        .replace("__DEVICE_LIMIT__", str(max(0, int(device_limit or 0))), 1)
        .replace("__DEVICE_COUNT__", str(len(safe_devices)), 1)
        .replace("__USER_ID__", str(owner_id), 1)
        .replace("__FAMILY_MODE__", "true" if family_mode else "false", 1)
        .replace("__INVITER_NAME__", _js_string(safe_inviter_name), 1)
        .replace("__FAMILY_URL__", _js_string(safe_family_url), 1)
        .replace("__SUB__", sub, 1)
        .replace("__QR_SVG__", qr_markup, 1)
    )
