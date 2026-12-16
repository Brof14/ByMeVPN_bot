"""Public adapter for the dedicated white-list XHTTP inbound (panel inbound 117).

The raw 3x-ui subscription feed describes this inbound as a local loopback node
(``yo.parahin.space:8080`` with ``security=none``).  Customers must only receive
the public CDN/TLS endpoint, and the full XHTTP ``extra`` object must survive.
The JSON subscription and the native app API both funnel through this helper so
they cannot drift apart.
"""
from __future__ import annotations

import copy
from typing import Any, Mapping

WHITELIST_REMARK = "🇸🇪Швеция Обход Глушилок 1"
WHITELIST_LOCAL_HOST = "yo.parahin.space"
WHITELIST_LOCAL_PORT = 8080
WHITELIST_PATH = "/notban/me"
WHITELIST_PUBLIC_HOST = "cdn.yo.parahin.space"
WHITELIST_PUBLIC_PORT = 443
WHITELIST_PUBLIC_SNI = "cdn.yo.parahin.space"
WHITELIST_PUBLIC_FINGERPRINT = "firefox"
WHITELIST_MODE = "packet-up"


def _norm(value: Any) -> str:
    return str(value or "").strip().casefold()


def is_whitelist_local_node(config: Mapping[str, Any], remark: str = "") -> bool:
    """True only for the raw local feed entry of inbound 117."""
    if _norm(config.get("network")) != "xhttp":
        return False
    if _norm(config.get("security")) != "none":
        return False
    if str(config.get("transport_path") or "").rstrip("/") != WHITELIST_PATH:
        return False
    if str(remark or "").strip() == WHITELIST_REMARK:
        return True
    try:
        port = int(config.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    return _norm(config.get("server")) == WHITELIST_LOCAL_HOST and port == WHITELIST_LOCAL_PORT


def is_whitelist_node(node: Mapping[str, Any]) -> bool:
    """Identify a parsed white-list node (raw or already transformed)."""
    remark = str(node.get("remark") or node.get("display_name") or "").strip()
    if remark == WHITELIST_REMARK:
        return True
    config = node.get("config") or {}
    return (
        _norm(config.get("server")) == WHITELIST_PUBLIC_HOST
        and _norm(config.get("server_name")) == WHITELIST_PUBLIC_SNI
        and str(config.get("transport_path") or "") == WHITELIST_PATH
        and _norm(config.get("transport_mode")) == WHITELIST_MODE
        and _norm(config.get("network")) == "xhttp"
    )


def apply_whitelist_public_settings(node: dict) -> dict:
    """Rewrite a parsed local 117 node into its public CDN/TLS client view."""
    config = node.setdefault("config", {})
    if not is_whitelist_local_node(config, str(node.get("remark") or "")):
        return node

    extra = config.get("transport_extra")
    exact_extra = copy.deepcopy(extra) if isinstance(extra, dict) else {}

    config["server"] = WHITELIST_PUBLIC_HOST
    config["port"] = WHITELIST_PUBLIC_PORT
    config["security"] = "tls"
    config["server_name"] = WHITELIST_PUBLIC_SNI
    config["fingerprint"] = WHITELIST_PUBLIC_FINGERPRINT
    config["network"] = "xhttp"
    config["transport_path"] = WHITELIST_PATH
    config["transport_host"] = WHITELIST_PUBLIC_HOST
    config["transport_mode"] = WHITELIST_MODE
    config["transport_extra"] = exact_extra
    config["public_key"] = ""
    config["short_id"] = ""
    config["alpn"] = ""

    node["protocol"] = "VLESS TLS"
    node["remark"] = WHITELIST_REMARK
    node["display_name"] = WHITELIST_REMARK
    node["transport"] = "xhttp"
    node["purpose"] = "country"
    node["hidden_from_country_list"] = False
    return node
