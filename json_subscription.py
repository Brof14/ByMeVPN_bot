"""Public JSON subscription profiles for third-party Xray clients.

The endpoint is intentionally separate from the authenticated mobile API and
from the raw 3x-ui feed:

* ``GET /sub/{sub_id}`` fetches the raw panel feed from loopback, forwards the
  device headers required by the 3x-ui HWID gate, and returns Xray JSON
  profiles (one stable least-load balancer profile plus one profile per node).  If
  the client sends no HWID at all, the same links are read through the
  authenticated panel API so a first import never fails with a bare 404.
* ``/api/v1/servers`` and ``/api/v1/vpn/session`` keep using the raw feed and
  the existing parser, so native clients are unchanged.

The subscription exposes exactly two automatic profiles (fast TCP Reality plus
gRPC Reality and mobile XHTTP) plus one single-node profile per country from
the TCP Reality pool. All profiles share clean remote DNS for foreign domains,
local DNS for Russian domains, explicit Meta/Instagram plus QUIC handling,
inlined Russian/private routing data (no client geosite/geoip sections are
required) and permanent ad-blocking for desktop and mobile clients.
"""
from __future__ import annotations

import base64
import binascii
import copy
import gzip
import hashlib
import json
import logging
import re
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import logging

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from config import XUI_SUB_PATH, XUI_URL, XHTTP_KEEPALIVE_SECONDS
import whitelist_node
from routing_data import (
    PRIVATE_DOMAINS,
    PRIVATE_IPS,
    RU_DOMAINS,
    RU_DOMAIN_SUFFIXES,
    RU_IPS,
    RU_IPS_V6,
)

AUTO_REMARKS = "🇪🇺Авто · Самый быстрый"
MOBILE_REMARKS = "🇪🇺Авто · Мобильный интернет"
# Requested customer-facing country order after the two automatic profiles.
COUNTRY_PROFILE_RANK = {"de": 0, "se": 1, "pl": 2, "es": 3}
PROBE_URL = "https://www.gstatic.com/generate_204"
# Xray clamps burstObservatory intervals below 10s, so 10s is the fastest real
# cadence. With one sample per round Xray's leastLoad deviation equals half of
# the measured RTT, so its candidate order is by real ping speed instead of by
# a noisy jitter average. Desktop and mobile use the same cadence; the mobile
# profile still contains only XHTTP nodes, which is what saves battery.
PROBE_INTERVAL = "10s"
MOBILE_PROBE_INTERVAL = "10s"
PROBE_TIMEOUT = "3s"
PROBE_SAMPLING = 1
MOBILE_PROBE_SAMPLING = 1
PROBE_METHOD = "GET"
DOMAIN_STRATEGY = "IPIfNonMatch"
# Xray's leastLoad strategy orders candidates by measured health-ping latency
# (with one probe sample) and picks uniformly at random among the first
# ``expected`` nodes on each new connection, while established connections stay
# on their chosen outbound. Keeping the fastest two candidates balances speed
# first and spreads new connections across the two fastest servers.
AUTO_EXPECTED_NODES = 2
MOBILE_EXPECTED_NODES = 2
BALANCER_BASE_SETTINGS = {
    # Two samples are kept, so allow one transient probe failure. A 5%
    # tolerance disqualified a node after a single lost probe and made the
    # balancer reconnect to another server during an active session.
    "maxRTT": "2s",
    "tolerance": 0.5,
}
BALANCER_STRATEGY = {
    "type": "leastLoad",
    "settings": {
        "expected": AUTO_EXPECTED_NODES,
        **BALANCER_BASE_SETTINGS,
    },
}
# Happ ships a trimmed ``geosite.dat`` with a few hundred brand sections only;
# ``geosite:category-ads-all`` is absent there and a missing section aborts the
# Xray core at startup.  The full category has ~205k domains, so it cannot be
# inlined: keep a curated list of the networks that serve ads and trackers.
ADBLOCK_DOMAINS = [
    # Google ads / analytics / tag manager
    "doubleclick.net",
    "googleadservices.com",
    "googlesyndication.com",
    "google-analytics.com",
    "googletagmanager.com",
    "googletagservices.com",
    "adservice.google.com",
    "2mdn.net",
    "admob.com",
    "app-measurement.com",
    # Google/YouTube ad decisioning and tracking endpoints. The video stream
    # itself lives on googlevideo.com, the same CDN as the content, so it must
    # stay reachable; guaranteed removal of in-stream YouTube ads requires a
    # client-side content filter or YouTube Premium, not a VPN/DNS block.
    "ads.youtube.com",
    "youtube.112.2o7.net",
    "googleads.g.doubleclick.net",
    "googleads4.g.doubleclick.net",
    "ad.doubleclick.net",
    "cm.g.doubleclick.net",
    "stats.g.doubleclick.net",
    "static.doubleclick.net",
    "securepubads.g.doubleclick.net",
    "pubads.g.doubleclick.net",
    "pagead2.googlesyndication.com",
    "tpc.googlesyndication.com",
    "www.googleadservices.com",
    "fundingchoicesmessages.google.com",
    "ads.google.com",
    # TikTok ad decisioning, measurement and telemetry. Content itself uses
    # tiktokcdn.com/tiktokv.com and stays reachable; blocking those shared
    # content hosts would break the feed, not remove the inserted ad.
    "ads.tiktok.com",
    "ads-api.tiktok.com",
    "ads-sg.tiktok.com",
    "business-api.tiktok.com",
    "analytics.tiktok.com",
    "ads.tiktokv.com",
    "log.tiktokv.com",
    "mon.tiktokv.com",
    "applog.tiktokv.com",
    "mon-va.tiktokv.com",
    "log-va.tiktokv.com",
    "applog-va.tiktokv.com",
    "mon.tiktokcdn.com",
    "log.tiktokcdn.com",
    "applog.tiktokcdn.com",
    "ads.tiktokcdn.com",
    # Social/display ad endpoints that are distinct from their content hosts.
    "ads.linkedin.com",
    "ads.pinterest.com",
    "ads.reddit.com",
    "ads.twitter.com",
    "ads.snapchat.com",
    "ads.facebook.com",
    "ads.instagram.com",
    "advertising.apple.com",
    "iad.apple.com",
    # Amazon / Microsoft
    "amazon-adsystem.com",
    "assoc-amazon.com",
    "ads.msn.com",
    "ads1.msn.com",
    "adsymptotic.com",
    "bat.bing.com",
    "clarity.ms",
    # Ad exchanges, SSP/DSP and verification
    "adnxs.com",
    "adform.net",
    "adloox.com",
    "adroll.com",
    "adsafeprotected.com",
    "adsrvr.org",
    "adtech.de",
    "advertising.com",
    "casalemedia.com",
    "criteo.com",
    "criteo.net",
    "demdex.net",
    "dotomi.com",
    "doubleverify.com",
    "equativ.com",
    "exelator.com",
    "eyeota.net",
    "flashtalking.com",
    "iasds01.com",
    "indexww.com",
    "innovid.com",
    "integralads.com",
    "krxd.net",
    "lijit.com",
    "mathtag.com",
    "media.net",
    "moatads.com",
    "mookie1.com",
    "openx.net",
    "pubmatic.com",
    "quantserve.com",
    "rubiconproject.com",
    "scorecardresearch.com",
    "serving-sys.com",
    "sharethrough.com",
    "sizmek.com",
    "smartadserver.com",
    "spotxchange.com",
    "teads.tv",
    "tremorhub.com",
    "triplelift.com",
    "turn.com",
    "undertone.com",
    "vidazoo.com",
    "yieldlab.net",
    "yieldmo.com",
    "zedo.com",
    "zemanta.com",
    # Native / pop / push ad networks
    "adcash.com",
    "adnium.com",
    "adskeeper.com",
    "clickadu.com",
    "content.ad",
    "exoclick.com",
    "hilltopads.net",
    "juicyads.com",
    "mgid.com",
    "outbrain.com",
    "plista.com",
    "popads.net",
    "propellerads.com",
    "revcontent.com",
    "taboola.com",
    "trafficjunky.com",
    "zergnet.com",
    # Mobile ad SDKs
    "adcolony.com",
    "applovin.com",
    "chartboost.com",
    "fyber.com",
    "inmobi.com",
    "ironsrc.com",
    "mintegral.com",
    "mopub.com",
    "pangle.io",
    "startapp.com",
    "supersonicads.com",
    "tapjoy.com",
    "unityads.unity3d.com",
    "vungle.com",
    # Product analytics and session replay
    "amplitude.com",
    "appsflyer.com",
    "chartbeat.com",
    "crazyegg.com",
    "fullstory.com",
    "go-mpulse.net",
    "heap.io",
    "hotjar.com",
    "inspectlet.com",
    "kissmetrics.com",
    "mixpanel.com",
    "mouseflow.com",
    "nr-data.net",
    "optimizely.com",
    "parsely.com",
    "segment.com",
    "segment.io",
    "smartlook.com",
    "vwo.com",
    # Russian ad networks and counters
    "adfox.ru",
    "adfox.yandex.ru",
    "adriver.ru",
    "ads.vk.com",
    "ad.mail.ru",
    "advmaker.net",
    "an.yandex.ru",
    "begun.ru",
    "buzzoola.com",
    "gdeslon.ru",
    "kadam.net",
    "lentainform.com",
    "luxup.ru",
    "marketgid.com",
    "mediasniper.ru",
    "mytracker.com",
    "relap.io",
    "smi2.net",
    "smi2.ru",
    "target.my.com",
    "top-fwz1.mail.ru",
    "yandexadexchange.net",
    "ad.mts.ru",
    "ads.sber.ru",
    "ads.yandex.ru",
    "ads.rustore.ru",
    "ads.wildberries.ru",
    "ads.x5.ru",
    "ads.x5media.ru",
    "adv.ozon.ru",
    "adv.rustore.ru",
    "adv.vk.ru",
    "advert-api.wb.ru",
    "advert-api.wildberries.ru",
    "advert-media-api.wb.ru",
    "advert-media-api.wildberries.ru",
    "analytics.wildberries.ru",
    "analytics.vk.ru",
    "appmetrica.yandex.ru",
    "counter.yandex.ru",
    "mc.yandex.ru",
    "metrika.yandex.ru",
    "top-fwz1.mail.ru",
    "vk-analytics.ru",
    "yandex-metrica.ru",
]
ADBLOCK_DOMAINS = list(dict.fromkeys(ADBLOCK_DOMAINS))
ADBLOCK_RULE = {
    "type": "field",
    # Bare host names expand to ``domain:`` suffix matches in the rule below.
    "domain": ["domain:" + domain for domain in ADBLOCK_DOMAINS],
    "outboundTag": "block",
}
FOREIGN_DNS = "https://1.1.1.1/dns-query"
# Yandex DNS is a Russian IP, so the first DNS routing rule sends it to
# ``direct``. ``localhost`` is not usable on iOS/Android, where no local
# resolver listens on 127.0.0.1:53 inside the tunnel.
RU_DNS = "77.88.8.8"
RU_DNS_NETWORK = "77.88.8.0/24"
# Russian and private domains are inlined from routing_data.py because Happ's
# trimmed geosite.dat has no ``category-ru``/``private`` sections.
RU_DNS_DOMAINS = list(RU_DOMAIN_SUFFIXES) + list(PRIVATE_DOMAINS) + list(RU_DOMAINS)
DNS_QUERY_STRATEGY = "UseIPv4"
DNS_TAG = "dns-in"
# Meta properties have their own domains/CDNs that are not always covered by
# the generic non-CN list, so route them explicitly before any IP rule. Use
# concrete domains instead of ``geosite:instagram`` and friends: Happ ships a
# trimmed geosite.dat without brand sections, and a missing section aborts the
# whole Xray core at startup.
META_DOMAINS = [
    "domain:instagram.com",
    "domain:cdninstagram.com",
    "domain:instagr.am",
    "domain:facebook.com",
    "domain:facebook.net",
    "domain:fb.com",
    "domain:fb.gg",
    "domain:fbcdn.net",
    "domain:fbsbx.com",
    "domain:messenger.com",
    "domain:m.me",
    "domain:threads.net",
    "domain:threads.com",
    "domain:whatsapp.com",
    "domain:whatsapp.net",
    "domain:whatsappbrand.com",
    "domain:wa.me",
]
# Public IP-echo and geolocation endpoints are often consulted by apps to
# decide whether the current connection is a VPN. Routing them directly means
# such checks see the real Russian address instead of the foreign exit node.
# They run after the ad block, so ad/tracking hosts still stay blocked.
DIRECT_EXTRA_DOMAINS = [
    "domain:ipinfo.io",
    "domain:ipapi.co",
    "domain:ipapi.com",
    "domain:ip-api.com",
    "domain:ipwho.is",
    "domain:ipdata.co",
    "domain:ipgeolocation.io",
    "domain:ip2location.com",
    "domain:maxmind.com",
    "domain:ipqualityscore.com",
    "domain:vpnapi.io",
    "domain:ifconfig.me",
    "domain:ifconfig.co",
    "domain:icanhazip.com",
    "domain:ipify.org",
    "domain:api.ipify.org",
    "domain:checkip.amazonaws.com",
    "domain:ipecho.net",
    "domain:whatismyip.akamai.com",
    "domain:whatismyip.com",
    "domain:api.myip.com",
    "domain:myip.com",
    "domain:ipaddress.com",
    "domain:checkip.org",
    "domain:ipchecker.net",
    "domain:freegeoip.app",
    "domain:whoer.net",
    "domain:browserleaks.com",
    "domain:ipleak.net",
    "domain:dnsleaktest.com",
]
DIRECT_EXTRA_RULE = {
    "type": "field",
    "domain": list(DIRECT_EXTRA_DOMAINS),
    "outboundTag": "direct",
}
QUIC_BLOCK_RULE = {
    "type": "field",
    "network": "udp",
    "port": "443",
    "outboundTag": "block",
}
SNIFFING = {
    "enabled": True,
    "destOverride": ["http", "tls", "quic"],
    "routeOnly": True,
}
SOCKS_PORT = 10808
HTTP_PORT = 10809

_SUB_ID_RE = re.compile(r"^[A-Za-z0-9]{8,64}$")
_FORWARD_HEADERS = (
    "X-HWID",
    "X-Device-ID",
    "X-Device-OS",
    "X-Ver-OS",
    "X-Device-Model",
    "User-Agent",
)
_PASSTHROUGH_HEADERS = (
    "Subscription-Userinfo",
    "Profile-Title",
    "Profile-Update-Interval",
    "Support-Url",
    "Profile-Web-Page-Url",
    "Announce",
    "Cache-Control",
)
_PROFILE_TITLE = "base64:" + base64.b64encode(b"ByMeVPN").decode("ascii")
_PROFILE_UPDATE_INTERVAL = "1"
_PROFILE_SUPPORT_URL = "https://t.me/ByMeVPNbot"
_PROFILE_WEB_PAGE_URL = _PROFILE_SUPPORT_URL

# Happ subscription MetaParams headers required for proxy-based ping.
# Without server-address-resolve-* the Happ client skips its proxy ping probe
# entirely (qn1.a() returns null when pref_resolve_server_before_start_dns_domain
# is unset), so no ping result is ever broadcast and the ping stays unmeasured.
_HAPP_RESOLVE_SERVER_ADDRESS_ENABLE = "true"
_HAPP_RESOLVE_SERVER_ADDRESS_DNS_DOMAIN = "https://cloudflare-dns.com/dns-query"
_HAPP_RESOLVE_SERVER_ADDRESS_DNS_IP = "1.1.1.1"


def _default_subscription_headers() -> Dict[str, str]:
    """Client refresh metadata, also used when the HWID-gated feed is bypassed."""
    return {
        "Profile-Title": _PROFILE_TITLE,
        "Profile-Update-Interval": _PROFILE_UPDATE_INTERVAL,
        "Support-Url": _PROFILE_SUPPORT_URL,
        "Profile-Web-Page-Url": _PROFILE_WEB_PAGE_URL,
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "server-address-resolve-enable": _HAPP_RESOLVE_SERVER_ADDRESS_ENABLE,
        "server-address-resolve-dns-domain": _HAPP_RESOLVE_SERVER_ADDRESS_DNS_DOMAIN,
        "server-address-resolve-dns-ip": _HAPP_RESOLVE_SERVER_ADDRESS_DNS_IP,
    }


def _with_subscription_defaults(headers: Dict[str, str]) -> Dict[str, str]:
    merged = _default_subscription_headers()
    merged.update(headers)
    return merged


async def _fallback_subscription_headers(sub_id: str) -> Dict[str, str]:
    """Refresh headers for subscriptions returned without the panel feed."""
    headers = _default_subscription_headers()
    try:
        from xui_client import get_subscription_client_metadata

        metadata = await get_subscription_client_metadata(sub_id)
    except Exception as exc:
        logger.warning("Subscription metadata fallback failed (%s)", type(exc).__name__)
        metadata = None
    if metadata:
        headers["Subscription-Userinfo"] = (
            f"upload={int(metadata.get('up') or 0)}; "
            f"download={int(metadata.get('down') or 0)}; "
            f"total={int(metadata.get('total_bytes') or 0)}; "
            f"expire={int(metadata.get('expiry_ts') or 0)}"
        )
    return headers

_WHITELIST_ANNOUNCE_LINE = (
    "• Профиль «Швеция Обход Глушилок 1» — Белые списки; "
    "лимит ГБ расходует только он."
)


def _decode_announce(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if raw.startswith("base64:"):
        try:
            return base64.b64decode(raw[7:]).decode("utf-8", "ignore").strip()
        except (binascii.Error, ValueError):
            return ""
    return raw


def _encode_announce(message: str) -> str:
    return "base64:" + base64.b64encode(message.encode("utf-8")).decode("ascii")


def _append_whitelist_announce(headers: Dict[str, str]) -> None:
    message = _decode_announce(headers.get("Announce", ""))
    if _WHITELIST_ANNOUNCE_LINE in message:
        return
    base = message or "ByMeVPN"
    headers["Announce"] = _encode_announce(
        base.rstrip() + "\n\n" + _WHITELIST_ANNOUNCE_LINE
    )


def _apply_whitelist_userinfo(headers: Dict[str, str], traffic: Dict[str, Any]) -> None:
    total_bytes = max(0, int(traffic.get("limit_bytes") or 0))
    if total_bytes <= 0:
        total_bytes = max(0, int(traffic.get("limit_gb") or 0)) * (1024 ** 3)
    if total_bytes <= 0:
        return
    expire = 0
    for part in str(headers.get("Subscription-Userinfo") or "").split(";"):
        key, sep, value = part.strip().partition("=")
        if sep and key.strip().lower() == "expire":
            try:
                expire = max(0, int(value.strip()))
            except (TypeError, ValueError):
                expire = 0
            break
    if "up_bytes" in traffic or "down_bytes" in traffic:
        uploaded = max(0, int(traffic.get("up_bytes") or 0))
        downloaded = max(0, int(traffic.get("down_bytes") or 0))
    else:
        uploaded = 0
        downloaded = max(0, int(traffic.get("used_bytes") or 0))
    headers["Subscription-Userinfo"] = (
        f"upload={uploaded}; download={downloaded}; "
        f"total={total_bytes}; expire={expire}"
    )


async def _owner_whitelist_access(sub_id: str) -> Optional[Dict[str, Any]]:
    """Resolve the account's active white-list profile for its main subscription."""
    try:
        from database import get_key_by_subscription_token
        from whitelist_packages import get_latest_fulfilled_order_for_user

        key = await get_key_by_subscription_token(sub_id)
        user_id = int((key or {}).get("user_id") or 0)
        if user_id <= 0:
            return None
        latest = await get_latest_fulfilled_order_for_user(user_id)
    except Exception as exc:
        logger.debug("White-list merge lookup skipped (%s)", type(exc).__name__)
        return None
    email = str((latest or {}).get("panel_email") or "")
    url = str((latest or {}).get("subscription_url") or "")
    if not email.startswith(f"wl_{user_id}_") or not url.startswith("https://"):
        return None
    try:
        from xui_client import (
            get_sub_server_links,
            get_xui_client_traffic_by_email,
            subscription_sub_id,
        )

        whitelist_sub_id = subscription_sub_id(url)
        if not whitelist_sub_id:
            return None
        traffic = await get_xui_client_traffic_by_email(email)
    except Exception as exc:
        logger.warning("White-list merge metadata failed (%s)", type(exc).__name__)
        return None
    if not isinstance(traffic, dict):
        return None
    total_bytes = int(traffic.get("limit_bytes") or 0)
    if total_bytes <= 0:
        total_bytes = int(traffic.get("limit_gb") or 0) * (1024 ** 3)
    if total_bytes <= 0:
        return None
    wl_nodes: List[Dict[str, Any]] = []
    try:
        links = await get_sub_server_links(whitelist_sub_id)
        if links:
            wl_nodes = [
                node for node in nodes_from_links(links)
                if whitelist_node.is_whitelist_node(node)
            ]
    except Exception as exc:
        logger.warning("White-list profile links unavailable (%s)", type(exc).__name__)
    return {"user_id": user_id, "traffic": traffic, "nodes": wl_nodes}


async def _merge_owner_whitelist(
    nodes: List[Dict[str, Any]],
    headers: Dict[str, str],
    sub_id: str,
) -> tuple[List[Dict[str, Any]], Dict[str, str]]:
    """Show all regular profiles and the separate quota-limited white-list profile.

    Traffic still terminates on the dedicated wl_ client, so only that profile
    consumes the GB allowance while the regular profiles remain unlimited.
    """
    access = await _owner_whitelist_access(sub_id)
    if not access:
        return nodes, headers
    merged_nodes = list(nodes)
    existing = {
        (
            str(node.get("remark") or ""),
            str((node.get("config") or {}).get("server") or ""),
            str((node.get("config") or {}).get("transport_path") or ""),
        )
        for node in merged_nodes
    }
    for node in access.get("nodes") or []:
        marker = (
            str(node.get("remark") or ""),
            str((node.get("config") or {}).get("server") or ""),
            str((node.get("config") or {}).get("transport_path") or ""),
        )
        if marker in existing:
            continue
        merged_nodes.append(node)
        existing.add(marker)
    # Only advertise the white-list quota when the dedicated white-list
    # profile is actually present; otherwise regular VPN must stay unlimited.
    if not any(whitelist_node.is_whitelist_node(node) for node in merged_nodes):
        return nodes, headers
    _apply_whitelist_userinfo(headers, access["traffic"])
    _append_whitelist_announce(headers)
    return merged_nodes, headers


def _balancer_strategy(expected: int, pool_size: int) -> Dict[str, Any]:
    """Keep the fastest stable nodes eligible while spreading new connections."""
    eligible = max(1, min(int(expected), max(1, int(pool_size))))
    return {
        "type": "leastLoad",
        "settings": {
            "expected": eligible,
            **BALANCER_BASE_SETTINGS,
        },
    }
_HWID_HEADERS = (
    "X-Hwid-Active",
    "X-Hwid-Blocked",
    "X-Hwid-Not-Supported",
    "X-Hwid-Limit",
    "X-Hwid-Max-Devices-Reached",
)

logger = logging.getLogger(__name__)

router = APIRouter()


# ---------------------------------------------------------------------------
# Panel feed
# ---------------------------------------------------------------------------

def _panel_origin() -> tuple[str, str]:
    """Return the loopback feed base URL and the Host header 3x-ui expects."""
    parsed = urlparse(XUI_URL)
    port = parsed.port or 2096
    host = parsed.netloc or "bymevpn.duckdns.org"
    base = f"https://127.0.0.1:{port}/{XUI_SUB_PATH.strip('/')}"
    return base, host


def panel_feed_url(sub_id: str) -> str:
    """Loopback URL of the raw 3x-ui feed for one subscription."""
    base, _ = _panel_origin()
    return f"{base}/{sub_id}"


def _forward_headers(request: Request) -> Dict[str, str]:
    headers = {
        name: value
        for name in _FORWARD_HEADERS
        if (value := request.headers.get(name))
    }
    # INCY documents X-Device-ID as an Android alias for x-hwid. 3x-ui only
    # reads X-HWID, so map the alias when the canonical header is absent.
    if not headers.get("X-HWID") and headers.get("X-Device-ID"):
        headers["X-HWID"] = headers["X-Device-ID"]
    return headers


async def fetch_panel_feed(sub_id: str, request: Request) -> httpx.Response:
    """Fetch the raw feed, preserving the device headers used by the HWID gate."""
    _, host = _panel_origin()
    headers = _forward_headers(request)
    headers["Host"] = host
    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        return await client.get(panel_feed_url(sub_id), headers=headers)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def decode_subscription_links(raw: str) -> List[str]:
    """Decode a base64 3x-ui body, tolerating an already plain-text body."""
    text = raw or ""
    compact = "".join(text.split())
    if compact:
        try:
            decoded = base64.b64decode(
                compact + "=" * (-len(compact) % 4), validate=False
            ).decode("utf-8", "ignore")
        except (binascii.Error, ValueError):
            decoded = ""
        if "://" in decoded:
            text = decoded
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def nodes_from_links(links: List[str]) -> List[Dict[str, Any]]:
    """Parse VLESS share links into node dicts, Reality entries first."""
    from api_router import parse_single_node_line

    nodes: List[Dict[str, Any]] = []
    for index, line in enumerate(links):
        clean = (line or "").strip()
        if not clean or clean.startswith("#"):
            continue
        node = parse_single_node_line(clean, index)
        if not node:
            continue
        if (node.get("config") or {}).get("protocol") != "vless":
            continue
        nodes.append(node)
    nodes.sort(
        key=lambda node: 0
        if (node.get("config") or {}).get("security") == "reality"
        else 1
    )
    return nodes


def parse_supported_nodes(raw: str) -> List[Dict[str, Any]]:
    """Parse all VLESS nodes from the feed; Xray JSON cannot express Hysteria2."""
    return nodes_from_links(decode_subscription_links(raw))


# ---------------------------------------------------------------------------
# Xray JSON builders
# ---------------------------------------------------------------------------

def _alpn(value: str) -> List[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def _stream_settings(config: Dict[str, Any], *, exact_xhttp_extra: bool = False) -> Dict[str, Any]:
    network = str(config.get("network") or "tcp").lower()
    security = str(config.get("security") or "none").lower()
    stream: Dict[str, Any] = {"network": network, "security": security}

    if security == "reality":
        stream["realitySettings"] = {
            "serverName": config.get("server_name") or "",
            "fingerprint": config.get("fingerprint") or "chrome",
            "publicKey": config.get("public_key") or "",
            "shortId": config.get("short_id") or "",
            "spiderX": "/",
        }
    elif security == "tls":
        tls: Dict[str, Any] = {
            "serverName": config.get("server_name") or "",
            "fingerprint": config.get("fingerprint") or "chrome",
            "allowInsecure": False,
        }
        alpn = _alpn(config.get("alpn") or "")
        if alpn:
            tls["alpn"] = alpn
        stream["tlsSettings"] = tls

    if network == "tcp":
        stream["tcpSettings"] = {"header": {"type": "none"}}
    elif network == "grpc":
        grpc: Dict[str, Any] = {"serviceName": config.get("transport_path") or ""}
        mode = str(config.get("transport_mode") or "").lower()
        if mode:
            grpc["multiMode"] = mode in ("multi", "true", "1")
        stream["grpcSettings"] = grpc
    elif network == "ws":
        ws: Dict[str, Any] = {"path": config.get("transport_path") or "/"}
        if config.get("transport_host"):
            ws["headers"] = {"Host": config["transport_host"]}
        stream["wsSettings"] = ws
    elif network == "httpupgrade":
        upgrade: Dict[str, Any] = {"path": config.get("transport_path") or "/"}
        if config.get("transport_host"):
            upgrade["host"] = config["transport_host"]
        stream["httpupgradeSettings"] = upgrade
    elif network == "xhttp":
        xhttp: Dict[str, Any] = {
            "path": config.get("transport_path") or "/",
            "mode": config.get("transport_mode") or "auto",
        }
        if config.get("transport_host"):
            xhttp["host"] = config["transport_host"]
        extra = config.get("transport_extra")
        if isinstance(extra, dict) and extra:
            if exact_xhttp_extra:
                # The dedicated white-list inbound requires the full panel
                # XHTTP ``extra`` object verbatim (padding, uplink method,
                # session reuse limits, etc.), not just a keepalive hint.
                xhttp["extra"] = copy.deepcopy(extra)
            else:
                for key, value in copy.deepcopy(extra).items():
                    xhttp[key] = value
        # Reuse the HTTP/2 session instead of reconnecting for every burst of
        # mobile traffic. This is a client-side hint only; the panel inbound
        # does not need any matching server-side option.
        if not exact_xhttp_extra and "xmux" not in xhttp:
            xhttp["xmux"] = {"hKeepAlivePeriod": XHTTP_KEEPALIVE_SECONDS}
        stream["xhttpSettings"] = xhttp
    # Keep NAT mappings and carrier idle timers alive so an already connected
    # server is not dropped during short pauses in traffic.
    stream["sockopt"] = {
        "tcpKeepAliveIdle": 45,
        "tcpKeepAliveInterval": 15,
    }
    return stream


def build_outbound(node: Dict[str, Any], tag: str) -> Dict[str, Any]:
    config = node.get("config") or {}
    user: Dict[str, Any] = {
        "id": config.get("uuid") or "",
        "encryption": config.get("encryption") or "none",
    }
    flow = config.get("flow") or ""
    if flow:
        user["flow"] = flow
    return {
        "tag": tag,
        "protocol": "vless",
        "settings": {
            "vnext": [
                {
                    "address": config.get("server") or "",
                    "port": int(config.get("port") or 443),
                    "users": [user],
                }
            ]
        },
        "streamSettings": _stream_settings(
            config, exact_xhttp_extra=whitelist_node.is_whitelist_node(node),
        ),
    }


def _inbounds() -> List[Dict[str, Any]]:
    return [
        {
            "tag": "socks-in",
            "listen": "127.0.0.1",
            "port": SOCKS_PORT,
            "protocol": "socks",
            "settings": {"auth": "noauth", "udp": True},
            "sniffing": dict(SNIFFING),
        },
        {
            "tag": "http-in",
            "listen": "127.0.0.1",
            "port": HTTP_PORT,
            "protocol": "http",
            "settings": {},
            "sniffing": dict(SNIFFING),
        },
    ]


def _base_config(remarks: str) -> Dict[str, Any]:
    return {
        "remarks": remarks,
        "log": {"loglevel": "none"},
        "inbounds": _inbounds(),
    }


def _regular_nodes(nodes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Nodes for the automatic/country pools, excluding the paid white-list."""
    return [node for node in nodes if not whitelist_node.is_whitelist_node(node)]


def fast_nodes(nodes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Nodes eligible for single-country profiles: fast TCP Reality only.

    Country profiles are stable single-node configs, so they are built from the
    TCP Reality pool and never from XHTTP. When there are no TCP Reality nodes
    at all, fall back to every regular node.
    """
    regular = _regular_nodes(nodes)
    selected = []
    for node in regular:
        config = node.get("config") or {}
        network = str(config.get("network") or "").lower()
        security = str(config.get("security") or "").lower()
        if network == "tcp" and security == "reality":
            selected.append(node)
    return selected or list(regular)


def xhttp_nodes(nodes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Nodes eligible for the mobile pool: regular XHTTP transport only."""
    selected = []
    for node in _regular_nodes(nodes):
        config = node.get("config") or {}
        if str(config.get("network") or "").lower() == "xhttp":
            selected.append(node)
    return selected


def auto_nodes(nodes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Nodes eligible for the automatic fastest profile.

    The fastest profile uses direct Reality transports only: TCP Reality from
    Germany, Poland and Spain plus the Sweden gRPC Reality inbound. XHTTP nodes
    belong to the separate mobile profile, so they never compete here. If an
    installation has no Reality transport at all, fall back to non-XHTTP regular
    nodes so the profile still works.
    """
    regular = _regular_nodes(nodes)
    selected = []
    for node in regular:
        config = node.get("config") or {}
        network = str(config.get("network") or "").lower()
        security = str(config.get("security") or "").lower()
        if network != "xhttp" and security == "reality":
            selected.append(node)
    if selected:
        return selected
    non_xhttp = [
        node for node in regular
        if str((node.get("config") or {}).get("network") or "").lower() != "xhttp"
    ]
    return non_xhttp or regular


def _country_profile_rank(node: Dict[str, Any]) -> int:
    """Sort country profiles as Germany, Sweden, Poland, Spain; unknown last."""
    from server_metadata import detect_server_geo

    remark = str(node.get("remark") or node.get("display_name") or "")
    _, country_code, _, _, _ = detect_server_geo(remark)
    return COUNTRY_PROFILE_RANK.get(country_code, len(COUNTRY_PROFILE_RANK))


def _dns_config() -> Dict[str, Any]:
    """Split DNS between a Russian resolver and clean remote DoH.

    Two flat servers only: no heavy ``geolocation-!cn`` list (it is costly on
    iOS and misclassifies some Russian services) and no ``localhost`` (not
    available on phones). ``77.88.8.8`` matches the first routing rule by its
    explicit ``77.88.8.0/24`` network and goes ``direct``; the DoH endpoint is
    contacted by IP so it needs no bootstrap and follows the proxy/balancer
    rule. IPv4-only resolution avoids broken mobile IPv6 and Happy Eyeballs
    delays.
    """
    return {
        "servers": [
            {
                "address": RU_DNS,
                "domains": list(RU_DNS_DOMAINS),
                "skipFallback": True,
            },
            {
                "address": FOREIGN_DNS,
                "skipFallback": True,
            },
        ],
        "queryStrategy": DNS_QUERY_STRATEGY,
        "tag": DNS_TAG,
    }


def _ru_rules() -> List[Dict[str, Any]]:
    """Direct routing for Russian domains/IPs and private networks.

    Everything is inlined from ``routing_data.py``: a client geosite/geoip
    bundle with trimmed sections (Happ) must never be required to start Xray.
    """
    return [
        {
            "type": "field",
            "domain": (
                list(RU_DOMAIN_SUFFIXES)
                + list(PRIVATE_DOMAINS)
                + list(RU_DOMAINS)
            ),
            "outboundTag": "direct",
        },
        {
            "type": "field",
            "ip": list(PRIVATE_IPS) + list(RU_IPS) + list(RU_IPS_V6),
            "outboundTag": "direct",
        },
    ]


def _edge_rules(*, use_balancer: bool) -> List[Dict[str, Any]]:
    """Rules that must run before the Russian/IP split and the final proxy.

    QUIC is blocked first so desktop browsers stop waiting for HTTP/3 and fall
    back to TCP immediately. Ads are blocked next, before Meta and Russian
    rules, so a Russian ad domain cannot win the ``direct`` rule and ad hosts
    that are subdomains of Meta properties are still blocked. Meta domains are
    then pinned to the proxy before any Russian-domain rule can accidentally
    capture a CDN. For DNS the
    first rule matches the Yandex resolver and private destinations and sends
    them ``direct``; the second catches every remaining DNS query, i.e. DoH.
    Xray does not support negation in IP rules, so the second rule relies on
    the first one already having consumed those destinations.
    """
    target = (
        {"balancerTag": "least-ping"}
        if use_balancer
        else {"outboundTag": "proxy"}
    )
    return [
        dict(QUIC_BLOCK_RULE),
        dict(ADBLOCK_RULE),
        {
            "type": "field",
            "domain": list(META_DOMAINS),
            **target,
        },
        dict(DIRECT_EXTRA_RULE),
        {
            "type": "field",
            "inboundTag": [DNS_TAG],
            "ip": [RU_DNS_NETWORK] + list(PRIVATE_IPS),
            "outboundTag": "direct",
        },
        {
            "type": "field",
            "inboundTag": [DNS_TAG],
            **target,
        },
    ]


def _fallback_tag(nodes: List[Dict[str, Any]], seed: str = "") -> str:
    """Pick one stable XHTTP/CDN fallback for a subscription, without country bias.

    The fallback is only used before probes exist or when every node fails. It
    used to rotate on every subscription fetch, which made clients reconnect to
    a different server after each refresh. Hashing the subscription id spreads
    cold starts across all XHTTP nodes while keeping one subscription on the
    same fallback every time. Once probes exist, leastLoad selects the most
    stable reachable node for each client's network.
    """
    candidates = [
        index
        for index, node in enumerate(nodes)
        if str((node.get("config") or {}).get("network") or "").lower() == "xhttp"
    ]
    if not candidates:
        return "node-0"
    if seed:
        digest = hashlib.sha256(seed.encode("utf-8")).digest()
        offset = int.from_bytes(digest[:8], "big")
    else:
        offset = 0
    return f"node-{candidates[offset % len(candidates)]}"


def _balanced_config(
    nodes: List[Dict[str, Any]],
    remarks: str,
    *,
    prefix_rules: Optional[List[Dict[str, Any]]] = None,
    dns: Optional[Dict[str, Any]] = None,
    extra_outbounds: Optional[List[Dict[str, Any]]] = None,
    probe_interval: str = PROBE_INTERVAL,
    probe_sampling: int = PROBE_SAMPLING,
    fallback_seed: str = "",
    expected_nodes: int = AUTO_EXPECTED_NODES,
) -> Dict[str, Any]:
    """Shared builder for the automatic profiles."""
    config = _base_config(remarks)
    outbounds = [
        build_outbound(node, f"node-{index}")
        for index, node in enumerate(nodes)
    ]
    outbounds.extend([
        {"tag": "direct", "protocol": "freedom", "settings": {}},
        {"tag": "block", "protocol": "blackhole", "settings": {}},
    ])
    if extra_outbounds:
        outbounds.extend(extra_outbounds)
    config["outbounds"] = outbounds
    # Burst observatory supports a hard per-probe timeout (unlike the older
    # background observatory). The initial check runs immediately, so a client
    # gets a usable leastLoad result within one 3-second timeout.
    config["burstObservatory"] = {
        "subjectSelector": ["node-"],
        "pingConfig": {
            "destination": PROBE_URL,
            "connectivity": "",
            "interval": probe_interval,
            "sampling": probe_sampling,
            "timeout": PROBE_TIMEOUT,
            "httpMethod": PROBE_METHOD,
        },
    }
    rules = list(prefix_rules or [])
    rules.extend(_edge_rules(use_balancer=True))
    rules.extend(_ru_rules())
    rules.append({
        "type": "field",
        "network": "tcp,udp",
        "balancerTag": "least-ping",
    })
    config["routing"] = {
        "domainStrategy": DOMAIN_STRATEGY,
        "balancers": [
            {
                "tag": "least-ping",
                "selector": ["node-"],
                "fallbackTag": _fallback_tag(nodes, fallback_seed),
                "strategy": _balancer_strategy(expected_nodes, len(nodes)),
            }
        ],
        "rules": rules,
    }
    config["dns"] = dns if dns is not None else _dns_config()
    return config


def build_least_ping_config(
    nodes: List[Dict[str, Any]], fallback_seed: str = "",
) -> Dict[str, Any]:
    """Full client config with every fast node behind a leastLoad balancer."""
    pool = auto_nodes(nodes)
    return _balanced_config(
        pool,
        AUTO_REMARKS,
        fallback_seed=fallback_seed,
        expected_nodes=min(AUTO_EXPECTED_NODES, len(pool)),
    )


def build_mobile_config(
    nodes: List[Dict[str, Any]], fallback_seed: str = "",
) -> Optional[Dict[str, Any]]:
    """Mobile profile: XHTTP nodes behind the same leastLoad balancer."""
    pool = xhttp_nodes(nodes)
    if not pool:
        return None
    return _balanced_config(
        pool,
        MOBILE_REMARKS,
        probe_interval=MOBILE_PROBE_INTERVAL,
        probe_sampling=MOBILE_PROBE_SAMPLING,
        fallback_seed=fallback_seed,
        expected_nodes=min(MOBILE_EXPECTED_NODES, len(pool)),
    )


def build_single_config(node: Dict[str, Any]) -> Dict[str, Any]:
    """Standalone config for one node, named after the panel remark."""
    remarks = str(node.get("remark") or node.get("display_name") or "ByMeVPN")
    config = _base_config(remarks)
    config["outbounds"] = [
        build_outbound(node, "proxy"),
        {"tag": "direct", "protocol": "freedom", "settings": {}},
        {"tag": "block", "protocol": "blackhole", "settings": {}},
    ]
    config["routing"] = {
        "domainStrategy": DOMAIN_STRATEGY,
        "rules": _edge_rules(use_balancer=False) + _ru_rules() + [
            {
                "type": "field",
                "network": "tcp,udp",
                "outboundTag": "proxy",
            },
        ],
    }
    config["dns"] = _dns_config()
    return config


def build_profiles(
    nodes: List[Dict[str, Any]], fallback_seed: str = "",
) -> List[Dict[str, Any]]:
    if not nodes:
        return []
    whitelist_nodes = [
        node for node in nodes if whitelist_node.is_whitelist_node(node)
    ]
    regular = _regular_nodes(nodes)
    profiles = []
    if regular:
        profiles.append(build_least_ping_config(nodes, fallback_seed))
        mobile = build_mobile_config(nodes, fallback_seed)
        if mobile is not None:
            profiles.append(mobile)
    # Country profiles mirror the fast TCP pool only: XHTTP lives in the
    # mobile automatic profile, so it must not duplicate countries here.
    # Every other enabled inbound (for example a gRPC reserve) still gets a
    # single-node profile, otherwise it would be invisible in the subscription.
    # Keep the requested country order after the two automatic profiles while
    # preserving relative order inside one country.
    countries = fast_nodes(regular)
    covered = countries + xhttp_nodes(regular)
    single_nodes = list(countries) + [
        node for node in regular if node not in covered
    ]
    single_nodes.sort(key=_country_profile_rank)
    profiles.extend(build_single_config(node) for node in single_nodes)
    # The paid white-list profile is always the dedicated last entry and is
    # never mixed into the automatic/mobile balancers.
    profiles.extend(build_single_config(node) for node in whitelist_nodes)
    return profiles


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------

# Serialized profiles are large (several MB before compression). Keep a small
# bounded cache keyed by subscription feed content so repeated client refreshes
# and multiple devices reuse the exact JSON/gzip body without rebuilding it.
_PROFILE_RESPONSE_CACHE: "OrderedDict[tuple[str, str], tuple[float, bytes, bytes]]" = OrderedDict()
_PROFILE_RESPONSE_CACHE_MAX = 256
_PROFILE_RESPONSE_CACHE_TTL = 120.0


def _profiles_cache_key(nodes: List[Dict[str, Any]]) -> str:
    """Hash stable node fields, ignoring the random SNI/shortId pick per feed."""
    canonical = []
    for node in nodes:
        config = dict(node.get("config") or {})
        config.pop("server_name", None)
        config.pop("short_id", None)
        canonical.append({"remark": node.get("remark"), "config": config})
    seed = json.dumps(
        canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _profiles_response(
    nodes: List[Dict[str, Any]],
    sub_id: str,
    headers: Dict[str, str],
    request: Request,
    *,
    cache_key: Optional[str] = None,
) -> Response:
    """Build or reuse the JSON subscription body, compressed when requested."""
    cache_token = (sub_id, cache_key) if cache_key is not None else None
    cached = _PROFILE_RESPONSE_CACHE.get(cache_token) if cache_token else None
    now = time.monotonic()
    if cached is not None and now - cached[0] > _PROFILE_RESPONSE_CACHE_TTL:
        _PROFILE_RESPONSE_CACHE.pop(cache_token, None)
        cached = None
    if cached is None:
        payload = json.dumps(
            build_profiles(nodes, sub_id),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
        compressed = gzip.compress(payload, compresslevel=6)
        cached = (now, payload, compressed)
        if cache_token is not None:
            _PROFILE_RESPONSE_CACHE[cache_token] = cached
            _PROFILE_RESPONSE_CACHE.move_to_end(cache_token)
            while len(_PROFILE_RESPONSE_CACHE) > _PROFILE_RESPONSE_CACHE_MAX:
                _PROFILE_RESPONSE_CACHE.popitem(last=False)
    elif cache_token is not None:
        _PROFILE_RESPONSE_CACHE.move_to_end(cache_token)
    _, payload, compressed = cached
    accept_encoding = request.headers.get("accept-encoding", "").lower()
    if len(payload) >= 500 and "gzip" in accept_encoding:
        response_headers = dict(headers)
        response_headers["Content-Encoding"] = "gzip"
        response_headers["Vary"] = "Accept-Encoding"
        return Response(
            content=compressed,
            media_type="application/json",
            headers=response_headers,
        )
    return Response(
        content=payload,
        media_type="application/json",
        headers=headers,
    )


def _hwid_rejection_headers(response: httpx.Response) -> Dict[str, str]:
    return {
        name: response.headers[name]
        for name in _HWID_HEADERS
        if name in response.headers
    }


def _device_limit_placeholder_profile() -> Dict[str, Any]:
    """A deliberately non-working Xray profile shown only to an over-limit device."""
    config = _base_config("⚠️ Лимит устройств исчерпан")
    config["outbounds"] = [{
        "tag": "device-limit-reached",
        "protocol": "blackhole",
        "settings": {},
    }]
    config["routing"] = {
        "domainStrategy": "AsIs",
        "rules": [{
            "type": "field",
            "network": "tcp,udp",
            "outboundTag": "device-limit-reached",
        }],
    }
    return config


def _device_limit_announce_header() -> str:
    """Encode the device-limit instructions for clients supporting Announce."""
    message = (
        "Превышен лимит устройств. Увеличить лимит или удалить устройство "
        "можно в боте @ByMeVPNbot: https://t.me/ByMeVPNbot"
    )
    return "base64:" + base64.b64encode(message.encode("utf-8")).decode("ascii")


def _max_hwid_limit_reached(response: httpx.Response) -> bool:
    return response.headers.get("X-Hwid-Max-Devices-Reached", "").lower() == "true"


def _missing_hwid_rejection(response: httpx.Response) -> bool:
    """True when 3x-ui refused only because the client sent no usable HWID.

    A blocked device or an exhausted device limit is intentionally excluded:
    those rejections must stay visible to the client instead of being bypassed.
    """
    if response.status_code != 404:
        return False
    if response.headers.get("X-Hwid-Not-Supported", "").lower() != "true":
        return False
    return not (
        response.headers.get("X-Hwid-Blocked")
        or response.headers.get("X-Hwid-Max-Devices-Reached")
    )


async def _fallback_nodes(sub_id: str) -> Optional[List[Dict[str, Any]]]:
    """Read the same links through the authenticated panel API.

    Used only when the public feed refused the request for a missing HWID.
    ``None`` means the panel API failed; an empty list means there are no
    enabled links for this subscription.
    """
    from xui_client import get_sub_server_links

    links = await get_sub_server_links(sub_id)
    if links is None:
        return None
    return nodes_from_links(links)


def _request_wants_html_page(request: Request) -> bool:
    accept = request.headers.get("accept", "").lower()
    return (
        "text/html" in accept
        or request.query_params.get("html") == "1"
        or str(request.query_params.get("view") or "").lower() == "html"
    )


async def _proxy_subscription_html(sub_id: str, request: Request) -> Response:
    """Render the browser subscription page through loopback 3x-ui."""
    _, host = _panel_origin()
    headers = {
        "Accept": "text/html,application/xhtml+xml",
        "Host": host,
        "X-Forwarded-Proto": "https",
    }
    user_agent = request.headers.get("user-agent")
    if user_agent:
        headers["User-Agent"] = user_agent
    accept_language = request.headers.get("accept-language")
    if accept_language:
        headers["Accept-Language"] = accept_language
    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        upstream = await client.get(panel_feed_url(sub_id), headers=headers)
    response_headers = {
        "Cache-Control": "no-store, max-age=0",
        "Referrer-Policy": "no-referrer",
        "X-Robots-Tag": "noindex, nofollow",
        "X-Content-Type-Options": "nosniff",
    }
    for name in _HWID_HEADERS:
        if name in upstream.headers:
            response_headers[name] = upstream.headers[name]
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        media_type="text/html; charset=utf-8",
        headers=response_headers,
    )


async def build_subscription_page_data(key: dict) -> dict:
    """Safe owner data for the buyer-facing subscription template."""
    from app_links import (
        build_connection_apps,
        build_connection_devices,
        build_connection_tariffs,
        build_connection_whitelist,
        build_connection_whitelist_usage,
        build_family_connect_page_url,
        build_whitelist_checkout_url,
    )
    from constants import WHITELIST_PACKAGES

    from urllib.parse import urlsplit

    user_id = int(key.get("user_id") or 0)
    subscription_url = str(key.get("key") or "")
    expires_at = int(key.get("expiry") or 0)
    now = int(time.time())
    return_path = ""
    try:
        from app_links import _safe_return_path
        return_path = _safe_return_path(urlsplit(subscription_url).path or "")
    except Exception:
        return_path = ""
    device_limit = 0
    devices: List[Dict[str, Any]] = []
    try:
        from xui_client import get_xui_devices

        info = await get_xui_devices(user_id)
        devices = list((info or {}).get("devices") or [])[:10]
        device_limit = max(
            0, int((info or {}).get("limit_hwid") or (info or {}).get("limit_ip") or 0),
        )
    except Exception as exc:
        logger.warning("Subscription page could not read devices (%s)", type(exc).__name__)
    if int(key.get("limit_ip") or 0) > 0:
        device_limit = int(key["limit_ip"])

    whitelist_links: List[Dict[str, Any]] = []
    if expires_at > now:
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
                            user_id, int(package_gb), provider,
                            return_path=return_path,
                        ),
                    })
                except Exception:
                    logger.warning("Could not prepare white-list URL for %s / %s", package_gb, provider)
            whitelist_links.append({
                "gb": int(package_gb), "price": int(price), "urls": providers,
            })
    whitelist_packages, links_by_gb = build_connection_whitelist(whitelist_links)

    usage_raw: List[Dict[str, Any]] = []
    if expires_at > now:
        try:
            from whitelist_packages import (
                get_latest_fulfilled_order_for_user,
                get_latest_paid_package_for_user,
            )
            from xui_client import get_xui_client_traffic_by_email

            latest_package = await get_latest_fulfilled_order_for_user(user_id)
            latest_paid_package = await get_latest_paid_package_for_user(user_id)
            panel_email = str((latest_package or {}).get("panel_email") or "")
            if panel_email:
                traffic = await get_xui_client_traffic_by_email(panel_email)
                quota_gb = int((traffic or {}).get("limit_gb") or 0)
                renewal_gb = int((latest_paid_package or {}).get("package_gb") or 0)
                if quota_gb > 0 and renewal_gb in {10, 20, 50, 100}:
                    used_bytes = max(0, int(traffic.get("used_bytes") or 0))
                    total_bytes = quota_gb * (1024 ** 3)
                    remaining_bytes = max(0, total_bytes - used_bytes)
                    usage_raw.append({
                        "gb": quota_gb,
                        "renew_gb": renewal_gb,
                        "used_gb": round(used_bytes / (1024 ** 3), 3),
                        "remaining_gb": round(remaining_bytes / (1024 ** 3), 3),
                        "remaining_percent": round(remaining_bytes / total_bytes * 100),
                        "enabled": bool(traffic.get("enable")),
                    })
        except Exception as exc:
            logger.warning("Subscription page could not read white-list usage (%s)", type(exc).__name__)
    whitelist_usage = build_connection_whitelist_usage(usage_raw, links_by_gb)

    family_url = ""
    if expires_at > now:
        try:
            import database

            owner_record = await database.find_user_by_id(user_id)
            username = str((owner_record or {}).get("username") or "").strip()
            inviter_name = f"@{username}" if username else "пользователь ByMeVPN"
            try:
                from webhook import app as webhook_app

                delivery_bot = getattr(webhook_app.state, "bot", None)
                if delivery_bot is not None:
                    owner_chat = await delivery_bot.get_chat(user_id)
                    display_name = " ".join(
                        part for part in (
                            str(getattr(owner_chat, "first_name", "") or "").strip(),
                            str(getattr(owner_chat, "last_name", "") or "").strip(),
                        ) if part
                    ).strip()
                    if display_name:
                        inviter_name = display_name[:128]
            except Exception:
                pass
            family_seed = await database.get_or_create_connect_link_seed(user_id)
            family_url = build_family_connect_page_url(
                subscription_url,
                inviter_name,
                user_id=user_id,
                key_id=int(key.get("id") or 0),
                link_seed=family_seed,
            )
        except Exception as exc:
            logger.warning("Subscription page could not build family link (%s)", type(exc).__name__)
            family_url = ""

    return {
        "subscriptionUrl": subscription_url,
        "apps": build_connection_apps(subscription_url),
        "devices": build_connection_devices(devices, user_id),
        "tariffs": build_connection_tariffs(user_id, return_path),
        "expiresAt": expires_at,
        "deviceLimit": device_limit,
        "familyMode": False,
        "inviterName": "",
        "familyUrl": family_url,
        "userId": user_id,
        "whitelist": whitelist_packages,
        "whitelistUsage": whitelist_usage,
    }


@router.get("/sub/{sub_id}/data", include_in_schema=False)
async def subscription_page_data(sub_id: str, request: Request):
    """Return live owner-page data only to someone holding the subscription token."""
    if not _SUB_ID_RE.fullmatch(sub_id or ""):
        return JSONResponse({"error": "invalid_subscription_id"}, status_code=404)
    try:
        from database import get_key_by_subscription_token, is_account_tombstoned

        key = await get_key_by_subscription_token(sub_id)
        if not key:
            return JSONResponse({"error": "not_found"}, status_code=404)
        if await is_account_tombstoned(int(key["user_id"])):
            return JSONResponse({"error": "account_closed"}, status_code=410)
        payload = await build_subscription_page_data(key)
    except Exception as exc:
        logger.warning("Subscription page data failed (%s)", type(exc).__name__)
        return JSONResponse({"error": "unavailable"}, status_code=503)
    return JSONResponse(payload, headers={
        "Cache-Control": "no-store, max-age=0",
        "Referrer-Policy": "no-referrer",
        "X-Robots-Tag": "noindex, nofollow",
        "X-Content-Type-Options": "nosniff",
    })


@router.get("/sub/{sub_id}", include_in_schema=False)
async def json_subscription(sub_id: str, request: Request):
    """Return Xray JSON profiles for a subscription without Bearer auth."""
    if not _SUB_ID_RE.fullmatch(sub_id or ""):
        return JSONResponse({"error": "invalid_subscription_id"}, status_code=404)

    # A device banned by its owner must not receive a fresh configuration,
    # even with a valid subscription link. The answer mirrors the panel's own
    # blocked-device rejection so clients show the same state.
    try:
        from miniapp_gifts import is_fingerprint_blocked_any

        blocked_fingerprint = ""
        for header in ("x-hwid", "x-device-id"):
            value = request.headers.get(header, "")
            if value:
                blocked_fingerprint = value.strip()[:256]
                break
        if blocked_fingerprint and await is_fingerprint_blocked_any(blocked_fingerprint):
            return Response(
                status_code=404,
                headers={
                    "X-Hwid-Blocked": "true",
                    "Cache-Control": "no-store",
                },
            )
    except Exception as exc:
        logger.warning("Blocked device check failed (%s)", type(exc).__name__)

    if _request_wants_html_page(request):
        try:
            return await _proxy_subscription_html(sub_id, request)
        except httpx.HTTPError:
            return JSONResponse({"error": "panel_unavailable"}, status_code=502)

    try:
        response = await fetch_panel_feed(sub_id, request)
    except httpx.HTTPError:
        return JSONResponse({"error": "panel_unavailable"}, status_code=502)

    # A rejected device gets one valid, deliberately non-working profile.
    # This makes the reason visible in clients that display profile remarks;
    # Announce is also understood by clients that support subscription notices.
    # No real inbound/server configuration is ever returned to an over-limit HWID.
    if _max_hwid_limit_reached(response):
        headers = _with_subscription_defaults({
            name: response.headers[name]
            for name in _PASSTHROUGH_HEADERS
            if name in response.headers
        })
        headers.update(_hwid_rejection_headers(response))
        headers["Announce"] = _device_limit_announce_header()
        headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return JSONResponse(
            content=[_device_limit_placeholder_profile()],
            headers=headers,
        )

    # HWID-gated feeds return 404 without a registered device. Clients that
    # leave HWID sending off (INCY defaults to opt-in) treat any 404 as
    # "provider deleted the subscription", so a first import would fail.
    # Fall back to the authenticated panel API for that one case; device
    # limits still apply to clients that send an HWID.
    if _missing_hwid_rejection(response):
        nodes = await _fallback_nodes(sub_id)
        if nodes:
            fallback_headers = await _fallback_subscription_headers(sub_id)
            nodes, fallback_headers = await _merge_owner_whitelist(
                nodes, fallback_headers, sub_id,
            )
            return _profiles_response(
                nodes,
                sub_id,
                fallback_headers,
                request,
            )
        if nodes is None:
            return JSONResponse({"error": "panel_unavailable"}, status_code=502)

    # Proxy other rejections and the HWID headers unchanged so the client can
    # show the same "device limit" state as the raw subscription.
    if response.status_code != 200:
        return Response(
            status_code=response.status_code,
            headers=_hwid_rejection_headers(response),
        )

    headers = _with_subscription_defaults({
        name: response.headers[name]
        for name in _PASSTHROUGH_HEADERS
        if name in response.headers
    })
    nodes = parse_supported_nodes(response.text)
    if not nodes:
        return JSONResponse(
            {"error": "no_supported_nodes"}, status_code=502, headers=headers,
        )
    nodes, headers = await _merge_owner_whitelist(nodes, headers, sub_id)
    return _profiles_response(
        nodes, sub_id, headers, request, cache_key=_profiles_cache_key(nodes),
    )
