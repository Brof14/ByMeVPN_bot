"""Tests for the public JSON subscription endpoint and Xray profile builders."""
import base64
import json
import os
import secrets
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = str(Path(__file__).resolve().parent.parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("DB_FILE", "/tmp/test_json_subscription.db")
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))

from starlette.requests import Request
import json_subscription
import api_router
import xui_client

UUID = "11111111-1111-4111-8111-111111111111"
SUB_ID = "abcdef1234567890"

SNIFFING = {
    "enabled": True,
    "destOverride": ["http", "tls", "quic"],
    "routeOnly": True,
}
BURST_OBSERVATORY = {
    "subjectSelector": ["node-"],
    "pingConfig": {
        "destination": "https://www.gstatic.com/generate_204",
        "connectivity": "",
        "interval": "10s",
        "sampling": 1,
        "timeout": "3s",
        "httpMethod": "GET",
    },
}
MOBILE_BURST_OBSERVATORY = {
    **BURST_OBSERVATORY,
    "pingConfig": {
        **BURST_OBSERVATORY["pingConfig"],
        "interval": "10s",
        "sampling": 1,
    },
}
BALANCER_SETTINGS = {
    "maxRTT": "2s",
    "tolerance": 0.5,
}
BALANCER = {
    "tag": "least-ping",
    "selector": ["node-"],
    "fallbackTag": "node-0",
    "strategy": {
        "type": "leastLoad",
        "settings": {
            "expected": 2,
            **BALANCER_SETTINGS,
        },
    },
}
MOBILE_BALANCER = {
    **BALANCER,
    "strategy": {
        "type": "leastLoad",
        "settings": {
            "expected": 1,
            **BALANCER_SETTINGS,
        },
    },
}
BALANCER_RULE = {
    "type": "field",
    "network": "tcp,udp",
    "balancerTag": "least-ping",
}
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
QUIC_BLOCK_RULE = {
    "type": "field",
    "network": "udp",
    "port": "443",
    "outboundTag": "block",
}
ADBLOCK_RULE = {
    "type": "field",
    "domain": ["domain:" + domain for domain in json_subscription.ADBLOCK_DOMAINS],
    "outboundTag": "block",
}
META_BALANCER_RULE = {
    "type": "field",
    "domain": META_DOMAINS,
    "balancerTag": "least-ping",
}
META_PROXY_RULE = {
    "type": "field",
    "domain": META_DOMAINS,
    "outboundTag": "proxy",
}
DNS_DIRECT_RULE = {
    "type": "field",
    "inboundTag": ["dns-in"],
    "ip": [json_subscription.RU_DNS_NETWORK] + list(json_subscription.PRIVATE_IPS),
    "outboundTag": "direct",
}
DNS_BALANCER_RULE = {
    "type": "field",
    "inboundTag": ["dns-in"],
    "balancerTag": "least-ping",
}
DNS_PROXY_RULE = {
    "type": "field",
    "inboundTag": ["dns-in"],
    "outboundTag": "proxy",
}
DIRECT_EXTRA_RULE = {
    "type": "field",
    "domain": list(json_subscription.DIRECT_EXTRA_DOMAINS),
    "outboundTag": "direct",
}
RU_DOMAIN_RULE = {
    "type": "field",
    "domain": list(json_subscription.RU_DNS_DOMAINS),
    "outboundTag": "direct",
}
RU_IP_RULE = {
    "type": "field",
    "ip": (
        list(json_subscription.PRIVATE_IPS)
        + list(json_subscription.RU_IPS)
        + list(json_subscription.RU_IPS_V6)
    ),
    "outboundTag": "direct",
}
PROXY_RULE = {
    "type": "field",
    "network": "tcp,udp",
    "outboundTag": "proxy",
}
DNS = {
    "servers": [
        {
            "address": "77.88.8.8",
            "domains": list(json_subscription.RU_DNS_DOMAINS),
            "skipFallback": True,
        },
        {
            "address": "https://1.1.1.1/dns-query",
            "skipFallback": True,
        },
    ],
    "queryStrategy": "UseIPv4",
    "tag": "dns-in",
}
BALANCED_RULES = [
    QUIC_BLOCK_RULE,
    ADBLOCK_RULE,
    META_BALANCER_RULE,
    DIRECT_EXTRA_RULE,
    DNS_DIRECT_RULE,
    DNS_BALANCER_RULE,
    RU_DOMAIN_RULE,
    RU_IP_RULE,
    BALANCER_RULE,
]
SINGLE_RULES = [
    QUIC_BLOCK_RULE,
    ADBLOCK_RULE,
    META_PROXY_RULE,
    DIRECT_EXTRA_RULE,
    DNS_DIRECT_RULE,
    DNS_PROXY_RULE,
    RU_DOMAIN_RULE,
    RU_IP_RULE,
    PROXY_RULE,
]


def _request(headers=None, path=f"/sub/{SUB_ID}"):
    return Request({
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [
            (key.lower().encode(), value.encode())
            for key, value in (headers or {}).items()
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("test.invalid", 443),
    })


def _link(host, remark, port=443, network="tcp"):
    query = "security=reality&type=" + network
    if network == "tcp":
        query += "&flow=xtls-rprx-vision"
    if network == "grpc":
        query += "&serviceName=grpc-main"
    if network == "xhttp":
        query += "&path=/xhttp-mobile&mode=packet-up"
    return (
        f"vless://{UUID}@{host}:{port}?{query}"
        "&sni=cdn.example.com&pbk=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        f"&sid=0123abcd&fp=chrome#{remark}"
    )


def _base64_body(*links):
    return base64.b64encode("\n".join(links).encode()).decode()


class FakeResponse:
    def __init__(self, status_code=200, text="", headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}
        self.content = text.encode()


class FakeClient:
    def __init__(self, response, calls):
        self.response = response
        self.calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, headers=None):
        self.calls.append((url, dict(headers or {})))
        return self.response


class JsonSubscriptionBuilderTests(unittest.TestCase):
    def setUp(self):
        self.nodes = json_subscription.parse_supported_nodes(
            _base64_body(
                _link("pl.example.com", "🇵🇱Poland"),
                _link("es.example.com", "🇪🇸Spain", network="grpc"),
                _link("nl.example.com", "🇳🇱Netherlands", network="xhttp"),
            )
        )

    def test_parses_only_vless_nodes_and_keeps_remarks(self):
        self.assertEqual(len(self.nodes), 3)
        self.assertEqual(self.nodes[0]["remark"], "🇵🇱Poland")
        self.assertEqual(self.nodes[1]["remark"], "🇪🇸Spain")
        self.assertEqual(self.nodes[2]["remark"], "🇳🇱Netherlands")

    def test_least_ping_profile_has_balancer_and_burst_observatory(self):
        profiles = json_subscription.build_profiles(self.nodes)
        self.assertEqual(len(profiles), 4)

        auto = profiles[0]
        self.assertEqual(auto["remarks"], "🇪🇺Авто · Самый быстрый")
        # TCP Reality and gRPC Reality compete in the auto pool; XHTTP is mobile only.
        self.assertEqual(
            [item["tag"] for item in auto["outbounds"]],
            ["node-0", "node-1", "direct", "block"],
        )
        self.assertEqual(auto["burstObservatory"], BURST_OBSERVATORY)
        self.assertNotIn("observatory", auto)
        self.assertEqual(auto["routing"]["domainStrategy"], "IPIfNonMatch")
        self.assertEqual(auto["log"], {"loglevel": "none"})
        self.assertEqual(
            auto["routing"]["balancers"],
            [{**BALANCER, "fallbackTag": "node-0"}],
        )
        self.assertEqual(auto["routing"]["rules"], BALANCED_RULES)
        self.assertEqual(auto["dns"], DNS)
        self.assertEqual(
            {inbound["port"] for inbound in auto["inbounds"]},
            {10808, 10809},
        )
        self.assertEqual(
            {inbound["listen"] for inbound in auto["inbounds"]},
            {"127.0.0.1"},
        )
        for inbound in auto["inbounds"]:
            self.assertEqual(inbound["sniffing"], SNIFFING)

    def test_meta_and_quic_rules_run_before_ru_ip_split(self):
        auto = json_subscription.build_least_ping_config(self.nodes)
        rules = auto["routing"]["rules"]
        self.assertEqual(rules[0], QUIC_BLOCK_RULE)
        self.assertEqual(rules[1], ADBLOCK_RULE)
        self.assertEqual(rules[2], META_BALANCER_RULE)
        self.assertLess(rules.index(ADBLOCK_RULE), rules.index(META_BALANCER_RULE))
        self.assertLess(rules.index(META_BALANCER_RULE), rules.index(RU_IP_RULE))
        self.assertLess(rules.index(ADBLOCK_RULE), rules.index(RU_DOMAIN_RULE))
        self.assertEqual(auto["dns"]["servers"][0]["address"], "77.88.8.8")
        self.assertEqual(
            auto["dns"]["servers"][1]["address"], "https://1.1.1.1/dns-query"
        )
        self.assertNotIn("domains", auto["dns"]["servers"][1])
        self.assertEqual(auto["dns"]["queryStrategy"], "UseIPv4")
        self.assertEqual(
            auto["burstObservatory"]["pingConfig"]["destination"],
            "https://www.gstatic.com/generate_204",
        )
        self.assertEqual(
            auto["burstObservatory"]["pingConfig"]["timeout"], "3s"
        )
        self.assertEqual(
            auto["burstObservatory"]["pingConfig"]["interval"], "10s"
        )
        self.assertEqual(
            auto["burstObservatory"]["pingConfig"]["sampling"], 1
        )

    def test_no_unsupported_geoip_negation_or_localhost_dns(self):
        profiles = json_subscription.build_profiles(self.nodes)
        for profile in profiles:
            routing = json.dumps(profile["routing"], ensure_ascii=False)
            dns = json.dumps(profile.get("dns", {}), ensure_ascii=False)
            self.assertNotIn("!geoip", routing)
            for server in profile["dns"]["servers"]:
                self.assertNotIn("localhost", server["address"])
            self.assertIn("77.88.8.8", dns)
            self.assertIn("UseIPv4", dns)

    def test_profiles_do_not_require_geosite_or_geoip_sections(self):
        """Happ's trimmed dat bundles abort Xray on unknown sections."""
        profiles = json_subscription.build_profiles(self.nodes)
        for profile in profiles:
            blob = json.dumps(profile, ensure_ascii=False)
            self.assertNotIn("geosite:", blob)
            self.assertNotIn("geoip:", blob)
        rules = profiles[0]["routing"]["rules"]
        adblock = next(
            rule for rule in rules
            if rule.get("outboundTag") == "block" and rule.get("domain")
        )
        self.assertIn("domain:doubleclick.net", adblock["domain"])
        self.assertIn("domain:ads.youtube.com", adblock["domain"])
        self.assertIn("domain:youtube.112.2o7.net", adblock["domain"])
        self.assertIn("domain:googleads.g.doubleclick.net", adblock["domain"])
        self.assertIn("domain:pagead2.googlesyndication.com", adblock["domain"])
        self.assertIn("domain:pubads.g.doubleclick.net", adblock["domain"])
        # The video CDN also serves the content itself and must stay reachable.
        self.assertNotIn("domain:googlevideo.com", adblock["domain"])
        self.assertNotIn("geosite:category-ads-all", adblock["domain"])
        ru_domain = next(
            rule for rule in rules
            if rule.get("outboundTag") == "direct"
            and "domain:ru" in (rule.get("domain") or [])
        )
        for value in ("domain:ru", "domain:su", "domain:xn--p1ai", "domain:yandex"):
            self.assertIn(value, ru_domain["domain"])
        direct_extra = next(
            rule for rule in rules
            if rule.get("outboundTag") == "direct"
            and "domain:ipinfo.io" in (rule.get("domain") or [])
        )
        for value in ("domain:ipinfo.io", "domain:ip-api.com", "domain:2ip.ru"):
            if value == "domain:2ip.ru":
                continue
            self.assertIn(value, direct_extra["domain"])
        # Ad block runs before the direct-IP-check rule so trackers stay blocked.
        self.assertLess(rules.index(adblock), rules.index(direct_extra))
        ru_ip = next(
            rule for rule in rules
            if rule.get("outboundTag") == "direct"
            and rule.get("ip")
            and "inboundTag" not in rule
        )
        for value in ("10.0.0.0/8", "192.168.0.0/16"):
            self.assertIn(value, ru_ip["ip"])

    def test_mobile_profile_uses_only_xhttp_nodes(self):
        profiles = json_subscription.build_profiles(self.nodes)
        mobile = profiles[1]
        self.assertEqual(mobile["remarks"], "🇪🇺Авто · Мобильный интернет")
        self.assertEqual(
            [item["tag"] for item in mobile["outbounds"]],
            ["node-0", "direct", "block"],
        )
        node = mobile["outbounds"][0]
        self.assertEqual(node["streamSettings"]["network"], "xhttp")
        self.assertEqual(
            node["streamSettings"]["xhttpSettings"]["path"], "/xhttp-mobile"
        )
        self.assertEqual(
            node["streamSettings"]["xhttpSettings"]["xmux"],
            {"hKeepAlivePeriod": 15},
        )
        self.assertEqual(mobile["burstObservatory"], MOBILE_BURST_OBSERVATORY)
        self.assertEqual(mobile["routing"]["domainStrategy"], "IPIfNonMatch")
        self.assertEqual(mobile["log"], {"loglevel": "none"})
        self.assertEqual(mobile["routing"]["balancers"], [MOBILE_BALANCER])
        self.assertEqual(mobile["routing"]["rules"], BALANCED_RULES)
        self.assertEqual(mobile["dns"], DNS)
        for inbound in mobile["inbounds"]:
            self.assertEqual(inbound["sniffing"], SNIFFING)

    def test_fastest_pool_uses_tcp_and_grpc_reality_without_xhttp(self):
        auto = json_subscription.build_least_ping_config(self.nodes)
        self.assertEqual(
            [item["tag"] for item in auto["outbounds"]],
            ["node-0", "node-1", "direct", "block"],
        )
        self.assertEqual(
            [item["streamSettings"]["network"] for item in auto["outbounds"][:2]],
            ["tcp", "grpc"],
        )
        # The XHTTP-only node belongs to the mobile profile, not the auto pool.
        self.assertEqual(
            auto["routing"]["balancers"][0]["fallbackTag"], "node-0"
        )

    def test_mobile_profile_is_skipped_without_xhttp_nodes(self):
        nodes = json_subscription.parse_supported_nodes(
            _base64_body(
                _link("pl.example.com", "🇵🇱Poland"),
                _link("es.example.com", "🇪🇸Spain", network="grpc"),
            )
        )
        self.assertIsNone(json_subscription.build_mobile_config(nodes))
        profiles = json_subscription.build_profiles(nodes)
        self.assertEqual(len(profiles), 3)
        self.assertEqual(profiles[1]["remarks"], "🇵🇱Poland")
        self.assertEqual(profiles[2]["remarks"], "🇪🇸Spain")

    def test_auto_fallback_is_sticky_per_subscription_and_spread_without_country_bias(self):
        nodes = json_subscription.parse_supported_nodes(
            _base64_body(
                _link("es.example.com", "🇪🇸Spain", network="xhttp"),
                _link("pl.example.com", "🇵🇱Poland", network="xhttp"),
                _link("se.example.com", "🇸🇪Sweden", network="xhttp"),
                _link("de.example.com", "🇩🇪Germany", network="xhttp"),
                _link("nl.example.com", "🇳🇱Netherlands", network="xhttp"),
            )
        )
        valid = {f"node-{index}" for index in range(len(nodes))}
        # Re-fetching the same subscription must never move its fallback.
        for seed in ("sub-abc", "sub-def", ""):
            first = json_subscription._fallback_tag(nodes, seed)
            self.assertIn(first, valid)
            self.assertEqual(
                first,
                json_subscription._fallback_tag(nodes, seed),
            )
        # Different subscriptions still spread cold starts across the pool.
        fallbacks = {
            json_subscription._fallback_tag(nodes, f"subscription-{index:02d}")
            for index in range(40)
        }
        self.assertTrue(fallbacks.issubset(valid))
        self.assertGreaterEqual(len(fallbacks), 3)
        auto = json_subscription.build_least_ping_config(nodes, "sub-abc")
        self.assertEqual(
            auto["routing"]["balancers"][0]["fallbackTag"],
            json_subscription._fallback_tag(nodes, "sub-abc"),
        )
        self.assertEqual(
            auto["routing"]["balancers"][0]["strategy"],
            {
                "type": "leastLoad",
                "settings": {"expected": 2, **BALANCER_SETTINGS},
            },
        )
        self.assertEqual(
            auto["routing"]["balancers"][0]["fallbackTag"],
            json_subscription._fallback_tag(nodes, "sub-abc"),
        )
        self.assertEqual(
            auto,
            json_subscription.build_least_ping_config(nodes, "sub-abc"),
        )

    def test_balancer_expected_count_spreads_but_stays_within_pool(self):
        auto = json_subscription.build_least_ping_config(self.nodes)
        settings = auto["routing"]["balancers"][0]["strategy"]["settings"]
        self.assertGreater(settings["expected"], 1)
        self.assertEqual(settings["expected"], 2)

        mobile = json_subscription.build_mobile_config(self.nodes)
        self.assertEqual(
            mobile["routing"]["balancers"][0]["strategy"]["settings"]["expected"],
            1,
        )

        nodes = json_subscription.parse_supported_nodes(
            _base64_body(
                _link("es.example.com", "🇪🇸Spain", network="xhttp"),
                _link("pl.example.com", "🇵🇱Poland", network="xhttp"),
                _link("se.example.com", "🇸🇪Sweden", network="xhttp"),
                _link("de.example.com", "🇩🇪Germany", network="xhttp"),
            )
        )
        mobile = json_subscription.build_mobile_config(nodes)
        self.assertEqual(
            mobile["routing"]["balancers"][0]["strategy"]["settings"]["expected"],
            2,
        )
        auto = json_subscription.build_least_ping_config(nodes)
        self.assertEqual(
            auto["routing"]["balancers"][0]["strategy"]["settings"]["expected"],
            2,
        )

    def test_profiles_keep_fallback_stable_for_same_subscription(self):
        first = json_subscription.build_profiles(self.nodes, "abcdef1234567890")
        second = json_subscription.build_profiles(self.nodes, "abcdef1234567890")
        self.assertEqual(first, second)
        self.assertEqual(
            first[0]["routing"]["balancers"][0]["fallbackTag"],
            json_subscription._fallback_tag(
                json_subscription.auto_nodes(self.nodes),
                "abcdef1234567890",
            ),
        )
        self.assertEqual(
            first[1]["routing"]["balancers"][0]["fallbackTag"],
            json_subscription._fallback_tag(
                json_subscription.xhttp_nodes(self.nodes),
                "abcdef1234567890",
            ),
        )

    def test_grpc_inbound_is_exposed_as_standalone_profile(self):
        profiles = json_subscription.build_profiles(self.nodes)
        remarks = [profile["remarks"] for profile in profiles]
        self.assertIn("🇪🇸Spain", remarks)
        profile = profiles[remarks.index("🇪🇸Spain")]
        self.assertEqual(
            profile["outbounds"][0]["streamSettings"]["network"], "grpc"
        )
        self.assertEqual(profile["routing"]["rules"], SINGLE_RULES)

    def test_grpc_reality_stays_in_automatic_fastest_pool(self):
        auto = json_subscription.build_least_ping_config(self.nodes)
        self.assertIn(
            "grpc",
            [
                item["streamSettings"]["network"]
                for item in auto["outbounds"]
                if item["tag"].startswith("node-")
            ],
        )

    def test_country_profiles_follow_requested_order(self):
        nodes = json_subscription.parse_supported_nodes(
            _base64_body(
                _link("es.example.com", "🇪🇸Испания"),
                _link("pl.example.com", "🇵🇱Польша"),
                _link("se.example.com", "🇸🇪Швеция", network="grpc"),
                _link("de.example.com", "🇩🇪Германия"),
                _link("se2.example.com", "🇸🇪Швеция (mobile)", network="xhttp"),
            )
        )
        profiles = json_subscription.build_profiles(nodes)
        self.assertEqual(
            [profile["remarks"] for profile in profiles[2:]],
            ["🇩🇪Германия", "🇸🇪Швеция", "🇵🇱Польша", "🇪🇸Испания"],
        )

    def test_adblock_rule_is_present_in_every_profile(self):
        profiles = json_subscription.build_profiles(self.nodes)
        for profile in profiles:
            rules = profile["routing"]["rules"]
            self.assertIn(ADBLOCK_RULE, rules)
            # Ads must be blocked before the Russian ``direct`` rule and the
            # final catch-all, otherwise a Russian ad domain goes direct.
            self.assertEqual(rules.index(ADBLOCK_RULE), 1)
            self.assertLess(rules.index(ADBLOCK_RULE), rules.index(RU_DOMAIN_RULE))
        self.assertEqual(profiles[0]["routing"]["rules"], BALANCED_RULES)
        self.assertEqual(profiles[2]["routing"]["rules"], SINGLE_RULES)

    def test_country_profiles_keep_only_tcp_reality_nodes(self):
        profiles = json_subscription.build_profiles(self.nodes)
        # auto + mobile + one TCP country profile + the gRPC reserve profile.
        self.assertEqual(len(profiles), 4)
        self.assertEqual(
            [profile["remarks"] for profile in profiles[2:]],
            ["🇵🇱Poland", "🇪🇸Spain"],
        )
        self.assertNotIn(
            "🇳🇱Netherlands", [profile["remarks"] for profile in profiles]
        )
        for profile in profiles[2:]:
            self.assertNotIn("observatory", profile)
            self.assertNotIn("burstObservatory", profile)
            self.assertEqual(profile["routing"]["domainStrategy"], "IPIfNonMatch")
            self.assertEqual(profile["routing"]["rules"], SINGLE_RULES)
            self.assertEqual(profile["dns"], DNS)
            self.assertEqual(profile["log"], {"loglevel": "none"})
            for inbound in profile["inbounds"]:
                self.assertEqual(inbound["sniffing"], SNIFFING)

    def test_country_profiles_fall_back_to_all_nodes_without_tcp_reality(self):
        nodes = json_subscription.parse_supported_nodes(
            _base64_body(
                _link("es.example.com", "🇪🇸Spain", network="grpc"),
                _link("nl.example.com", "🇳🇱Netherlands", network="xhttp"),
            )
        )
        profiles = json_subscription.build_profiles(nodes)
        # auto + mobile + both fallback country profiles.
        self.assertEqual(len(profiles), 4)
        self.assertEqual(
            [profile["remarks"] for profile in profiles[2:]],
            ["🇪🇸Spain", "🇳🇱Netherlands"],
        )

    def test_least_ping_keeps_only_non_xhttp_reality_without_tcp_nodes(self):
        nodes = json_subscription.parse_supported_nodes(
            _base64_body(
                _link("es.example.com", "🇪🇸Spain", network="grpc"),
                _link("nl.example.com", "🇳🇱Netherlands", network="xhttp"),
            )
        )
        auto = json_subscription.build_least_ping_config(nodes)
        self.assertEqual(
            [item["tag"] for item in auto["outbounds"]],
            ["node-0", "direct", "block"],
        )
        self.assertEqual(
            auto["routing"]["balancers"][0]["fallbackTag"], "node-0"
        )

    def test_individual_profile_uses_original_remark_and_one_node(self):
        profiles = json_subscription.build_profiles(self.nodes)
        self.assertEqual(profiles[2]["remarks"], "🇵🇱Poland")
        self.assertEqual(profiles[2]["outbounds"][0]["tag"], "proxy")
        self.assertEqual(len(profiles[2]["outbounds"]), 3)
        self.assertNotIn("observatory", profiles[2])
        self.assertNotIn("burstObservatory", profiles[2])
        self.assertEqual(profiles[2]["dns"], DNS)

    def test_reality_tcp_stream_settings(self):
        outbound = json_subscription.build_outbound(self.nodes[0], "node-0")
        stream = outbound["streamSettings"]
        self.assertEqual(stream["network"], "tcp")
        self.assertEqual(stream["security"], "reality")
        self.assertEqual(stream["realitySettings"]["serverName"], "cdn.example.com")
        self.assertEqual(stream["realitySettings"]["shortId"], "0123abcd")
        self.assertEqual(outbound["settings"]["vnext"][0]["users"][0]["flow"],
                         "xtls-rprx-vision")

    def test_grpc_stream_settings(self):
        outbound = json_subscription.build_outbound(self.nodes[1], "node-1")
        stream = outbound["streamSettings"]
        self.assertEqual(stream["network"], "grpc")
        self.assertEqual(stream["grpcSettings"]["serviceName"], "grpc-main")
        self.assertNotIn("flow", outbound["settings"]["vnext"][0]["users"][0])

    def test_xhttp_stream_settings(self):
        outbound = json_subscription.build_outbound(self.nodes[2], "node-2")
        stream = outbound["streamSettings"]
        self.assertEqual(stream["network"], "xhttp")
        self.assertEqual(stream["xhttpSettings"]["path"], "/xhttp-mobile")
        self.assertEqual(stream["xhttpSettings"]["mode"], "packet-up")
        self.assertEqual(
            stream["xhttpSettings"]["xmux"], {"hKeepAlivePeriod": 15}
        )
        self.assertNotIn("flow", outbound["settings"]["vnext"][0]["users"][0])


class JsonSubscriptionEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_forwards_device_headers_and_passthrough_headers(self):
        calls = []
        response = FakeResponse(
            status_code=200,
            text=_base64_body(
                _link("pl.example.com", "🇵🇱Poland"),
                _link("es.example.com", "🇪🇸Spain"),
                _link("nl.example.com", "🇳🇱Netherlands", network="xhttp"),
            ),
            headers={
                "Subscription-Userinfo": "upload=1; download=2; total=0; expire=1800000000",
                "Profile-Title": "base64:QnlNZVZQTg==",
                "Profile-Update-Interval": "1",
                "Support-Url": "https://t.me/ByMeVPNBot",
                "Profile-Web-Page-Url": "https://t.me/ByMeVPNBot",
                "Announce": "base64:aGVsbG8=",
                "Cache-Control": "no-cache, no-store, must-revalidate",
            },
        )
        request = _request({
            "X-HWID": "test-installation",
            "X-Device-OS": "Android",
            "X-Ver-OS": "15",
            "X-Device-Model": "Phone X",
            "User-Agent": "Happ/2.0",
            "Authorization": "Bearer must-not-forward",
        })

        with patch.object(json_subscription.httpx, "AsyncClient",
                          return_value=FakeClient(response, calls)):
            result = await json_subscription.json_subscription(SUB_ID, request)

        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.headers["content-type"].startswith("application/json"))
        profiles = json.loads(result.body)
        self.assertEqual(len(profiles), 4)
        self.assertEqual(profiles[0]["remarks"], "🇪🇺Авто · Самый быстрый")
        self.assertEqual(profiles[1]["remarks"], "🇪🇺Авто · Мобильный интернет")
        self.assertEqual(
            [profile["remarks"] for profile in profiles[2:]],
            ["🇵🇱Poland", "🇪🇸Spain"],
        )

        self.assertEqual(
            result.headers["subscription-userinfo"],
            "upload=1; download=2; total=0; expire=1800000000",
        )
        self.assertEqual(result.headers["profile-update-interval"], "1")
        self.assertEqual(result.headers["support-url"], "https://t.me/ByMeVPNBot")
        self.assertEqual(result.headers["cache-control"], "no-cache, no-store, must-revalidate")

        url, upstream_headers = calls[0]
        sub_path = json_subscription.XUI_SUB_PATH.strip("/")
        self.assertTrue(url.endswith(f"/{sub_path}/{SUB_ID}"))
        self.assertTrue(url.startswith("https://127.0.0.1:"))
        self.assertEqual(upstream_headers["X-HWID"], "test-installation")
        self.assertEqual(upstream_headers["X-Device-OS"], "Android")
        self.assertEqual(upstream_headers["X-Ver-OS"], "15")
        self.assertEqual(upstream_headers["X-Device-Model"], "Phone X")
        self.assertEqual(upstream_headers["User-Agent"], "Happ/2.0")
        self.assertNotIn("Authorization", upstream_headers)

    async def test_browser_request_proxies_custom_subscription_page_html(self):
        calls = []
        response = FakeResponse(
            status_code=200,
            text="<!doctype html><html><body>custom template</body></html>",
            headers={"Content-Type": "text/html; charset=utf-8"},
        )
        request = _request({"Accept": "text/html,application/xhtml+xml", "User-Agent": "Mozilla/5.0"})

        with patch.object(json_subscription.httpx, "AsyncClient",
                          return_value=FakeClient(response, calls)):
            result = await json_subscription.json_subscription(SUB_ID, request)

        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.headers["content-type"].startswith("text/html"))
        self.assertIn(b"custom template", result.body)
        self.assertEqual(result.headers["cache-control"], "no-store, max-age=0")
        url, upstream_headers = calls[0]
        sub_path = json_subscription.XUI_SUB_PATH.strip("/")
        self.assertTrue(url.endswith(f"/{sub_path}/{SUB_ID}"))
        self.assertEqual(upstream_headers["Host"], json_subscription._panel_origin()[1])
        self.assertEqual(upstream_headers["X-Forwarded-Proto"], "https")
        self.assertIn("text/html", upstream_headers["Accept"])

    async def test_proxies_hwid_404_and_hwid_headers(self):
        calls = []
        response = FakeResponse(
            status_code=404,
            headers={
                "X-Hwid-Limit": "true",
                "X-Hwid-Max-Devices-Reached": "true",
            },
        )
        request = _request({"X-HWID": "unknown-device"})

        with patch.object(json_subscription.httpx, "AsyncClient",
                          return_value=FakeClient(response, calls)):
            result = await json_subscription.json_subscription(SUB_ID, request)

        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers["x-hwid-limit"], "true")
        self.assertEqual(result.headers["x-hwid-max-devices-reached"], "true")
        self.assertIn("base64:", result.headers["announce"])
        self.assertIn("no-store", result.headers["cache-control"])
        profile = json.loads(result.body)[0]
        self.assertEqual(profile["remarks"], "⚠️ Лимит устройств исчерпан")
        self.assertEqual(profile["outbounds"][0]["protocol"], "blackhole")
        message = base64.b64decode(
            result.headers["announce"].removeprefix("base64:")
        ).decode("utf-8")
        self.assertIn("Превышен лимит устройств", message)
        self.assertIn("@ByMeVPNbot", message)

    async def test_over_limit_hwid_with_panel_http_200_still_gets_warning_profile(self):
        calls = []
        response = FakeResponse(
            status_code=200,
            text="panel placeholder content",
            headers={"X-Hwid-Limit": "true", "X-Hwid-Max-Devices-Reached": "true"},
        )
        request = _request({"X-HWID": "third-device"})

        with patch.object(json_subscription.httpx, "AsyncClient",
                          return_value=FakeClient(response, calls)):
            result = await json_subscription.json_subscription(SUB_ID, request)

        self.assertEqual(result.status_code, 200)
        profile = json.loads(result.body)[0]
        self.assertEqual(profile["remarks"], "⚠️ Лимит устройств исчерпан")
        self.assertEqual(profile["outbounds"][0]["protocol"], "blackhole")
        self.assertIn("@ByMeVPNbot", base64.b64decode(
            result.headers["announce"].removeprefix("base64:")
        ).decode("utf-8"))

    async def test_missing_hwid_falls_back_to_authenticated_links(self):
        calls = []
        response = FakeResponse(
            status_code=404,
            headers={
                "X-Hwid-Active": "true",
                "X-Hwid-Not-Supported": "true",
            },
        )
        links = [
            _link("pl.example.com", "🇵🇱Poland"),
            _link("nl.example.com", "🇳🇱Netherlands", network="xhttp"),
        ]
        request = _request({"User-Agent": "INCY/2.1.0/Android"})

        fallback = AsyncMock(return_value=links)
        metadata = AsyncMock(return_value={
            "up": 1024,
            "down": 2048,
            "total_bytes": 1073741824,
            "expiry_ts": 1800000000,
            "enable": True,
        })
        with patch.object(json_subscription.httpx, "AsyncClient",
                          return_value=FakeClient(response, calls)), \
                patch("xui_client.get_sub_server_links", new=fallback), \
                patch("xui_client.get_subscription_client_metadata", new=metadata):
            result = await json_subscription.json_subscription(SUB_ID, request)

        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.headers["content-type"].startswith("application/json"))
        self.assertEqual(
            result.headers["cache-control"], "no-cache, no-store, must-revalidate",
        )
        self.assertEqual(
            result.headers["subscription-userinfo"],
            "upload=1024; download=2048; total=1073741824; expire=1800000000",
        )
        self.assertEqual(result.headers["profile-update-interval"], "1")
        self.assertEqual(
            result.headers["profile-title"],
            "base64:" + base64.b64encode(b"ByMeVPN").decode("ascii"),
        )
        self.assertEqual(result.headers["support-url"], "https://t.me/ByMeVPNbot")
        self.assertEqual(
            result.headers["profile-web-page-url"], "https://t.me/ByMeVPNbot",
        )
        profiles = json.loads(result.body)
        self.assertEqual(
            [profile["remarks"] for profile in profiles],
            ["🇪🇺Авто · Самый быстрый", "🇪🇺Авто · Мобильный интернет", "🇵🇱Poland"],
        )
        fallback.assert_awaited_once_with(SUB_ID)
        metadata.assert_awaited_once_with(SUB_ID)

    async def test_missing_hwid_fallback_keeps_refresh_headers_without_panel_metadata(self):
        response = FakeResponse(
            status_code=404,
            headers={
                "X-Hwid-Active": "true",
                "X-Hwid-Not-Supported": "true",
            },
        )
        request = _request({"User-Agent": "INCY/2.1.0/Android"})
        links = [_link("pl.example.com", "🇵🇱Poland")]
        with patch.object(json_subscription.httpx, "AsyncClient",
                          return_value=FakeClient(response, [])), \
                patch("xui_client.get_sub_server_links",
                      new=AsyncMock(return_value=links)), \
                patch("xui_client.get_subscription_client_metadata",
                      new=AsyncMock(return_value=None)):
            result = await json_subscription.json_subscription(SUB_ID, request)

        self.assertEqual(result.status_code, 200)
        self.assertNotIn("subscription-userinfo", result.headers)
        self.assertEqual(result.headers["profile-update-interval"], "1")
        self.assertEqual(result.headers["support-url"], "https://t.me/ByMeVPNbot")

    async def test_missing_hwid_fallback_failure_is_retryable(self):
        calls = []
        response = FakeResponse(
            status_code=404,
            headers={"X-Hwid-Not-Supported": "true"},
        )
        request = _request({"User-Agent": "INCY/2.1.0/Android"})

        with patch.object(json_subscription.httpx, "AsyncClient",
                          return_value=FakeClient(response, calls)), \
                patch("xui_client.get_sub_server_links",
                      new=AsyncMock(return_value=None)), \
                patch("xui_client.get_subscription_client_metadata",
                      new=AsyncMock(return_value=None)):
            result = await json_subscription.json_subscription(SUB_ID, request)

        self.assertEqual(result.status_code, 502)
        self.assertEqual(json.loads(result.body), {"error": "panel_unavailable"})

    async def test_blocked_hwid_is_not_bypassed_by_fallback(self):
        calls = []
        response = FakeResponse(
            status_code=404,
            headers={"X-Hwid-Active": "true", "X-Hwid-Blocked": "true"},
        )
        request = _request({"X-HWID": "known-blocked-device"})

        fallback = AsyncMock()
        with patch.object(json_subscription.httpx, "AsyncClient",
                          return_value=FakeClient(response, calls)), \
                patch("xui_client.get_sub_server_links", new=fallback):
            result = await json_subscription.json_subscription(SUB_ID, request)

        self.assertEqual(result.status_code, 404)
        self.assertEqual(result.headers["x-hwid-blocked"], "true")
        fallback.assert_not_awaited()

    async def test_device_id_alias_is_forwarded_as_hwid(self):
        calls = []
        response = FakeResponse(
            status_code=200,
            text=_base64_body(_link("pl.example.com", "🇵🇱Poland")),
        )
        request = _request({
            "X-Device-ID": "incy-android-device",
            "User-Agent": "INCY/2.1.0/Android",
        })

        with patch.object(json_subscription.httpx, "AsyncClient",
                          return_value=FakeClient(response, calls)):
            result = await json_subscription.json_subscription(SUB_ID, request)

        self.assertEqual(result.status_code, 200)
        _, upstream_headers = calls[0]
        self.assertEqual(upstream_headers["X-HWID"], "incy-android-device")

    async def test_rejects_malformed_sub_id_without_calling_panel(self):
        calls = []
        request = _request()
        with patch.object(json_subscription.httpx, "AsyncClient",
                          return_value=FakeClient(FakeResponse(), calls)):
            result = await json_subscription.json_subscription("../etc/passwd", request)

        self.assertEqual(result.status_code, 404)
        self.assertEqual(calls, [])

    async def test_unparseable_body_fails_closed(self):
        calls = []
        response = FakeResponse(status_code=200, text="not-a-subscription")
        with patch.object(json_subscription.httpx, "AsyncClient",
                          return_value=FakeClient(response, calls)):
            result = await json_subscription.json_subscription(SUB_ID, _request())

        self.assertEqual(result.status_code, 502)
        self.assertEqual(json.loads(result.body), {"error": "no_supported_nodes"})

    def test_http_subscription_response_is_gzip_compressed(self):
        import gzip
        from fastapi.testclient import TestClient

        import webhook

        response = FakeResponse(
            status_code=200,
            text=_base64_body(
                _link("pl.example.com", "🇵🇱Poland"),
                _link("es.example.com", "🇪🇸Spain", network="xhttp"),
            ),
            headers={
                "Subscription-Userinfo": "upload=1; download=2; total=0; expire=1800000000",
                "Profile-Update-Interval": "1",
                "Support-Url": "https://t.me/ByMeVPNbot",
            },
        )
        with patch.object(json_subscription.httpx, "AsyncClient",
                          return_value=FakeClient(response, [])):
            result = TestClient(webhook.app).get(
                f"/sub/{SUB_ID}",
                headers={"X-HWID": "gzip-test-device", "Accept-Encoding": "gzip"},
            )
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers.get("content-encoding"), "gzip")
        self.assertEqual(result.headers.get("profile-update-interval"), "1")
        self.assertEqual(result.headers.get("support-url"), "https://t.me/ByMeVPNbot")
        profiles = json.loads(result.content)
        self.assertEqual(profiles[0]["remarks"], "🇪🇺Авто · Самый быстрый")

    async def test_default_subscription_headers_include_happ_resolve_headers(self):
        """Verify _default_subscription_headers() includes the Happ server-address-resolve headers."""
        headers = json_subscription._default_subscription_headers()
        self.assertIn("server-address-resolve-enable", headers)
        self.assertIn("server-address-resolve-dns-domain", headers)
        self.assertIn("server-address-resolve-dns-ip", headers)
        self.assertEqual(headers["server-address-resolve-enable"], "true")
        self.assertEqual(headers["server-address-resolve-dns-domain"], "https://cloudflare-dns.com/dns-query")
        self.assertEqual(headers["server-address-resolve-dns-ip"], "1.1.1.1")

    async def test_subscription_headers_include_happ_resolve_headers_in_response(self):
        """Verify that the Happ resolve headers are included in the /sub response headers."""
        response = FakeResponse(
            status_code=200,
            text=_base64_body(_link("pl.example.com", "🇵🇱Poland")),
        )
        request = _request()
        with patch.object(json_subscription.httpx, "AsyncClient",
                          return_value=FakeClient(response, [])):
            result = await json_subscription.json_subscription(SUB_ID, request)

        # Verify the new headers are present in the response
        self.assertIn("server-address-resolve-enable", result.headers)
        self.assertIn("server-address-resolve-dns-domain", result.headers)
        self.assertIn("server-address-resolve-dns-ip", result.headers)
        self.assertEqual(result.headers["server-address-resolve-enable"], "true")
        self.assertEqual(result.headers["server-address-resolve-dns-domain"], "https://cloudflare-dns.com/dns-query")
        self.assertEqual(result.headers["server-address-resolve-dns-ip"], "1.1.1.1")

        # Also verify other existing headers are still there
        self.assertEqual(result.headers["profile-update-interval"], "1")
        self.assertEqual(result.headers["support-url"], "https://t.me/ByMeVPNbot")

    async def test_subscription_headers_include_happ_resolve_headers_in_hwid_fallback(self):
        """Verify that the Happ resolve headers are included in fallback path headers."""
        response = FakeResponse(
            status_code=404,
            headers={
                "X-Hwid-Active": "true",
                "X-Hwid-Not-Supported": "true",
            },
        )
        request = _request({"User-Agent": "INCY/2.1.0/Android"})
        links = [_link("pl.example.com", "🇵🇱Poland")]

        with patch.object(json_subscription.httpx, "AsyncClient",
                          return_value=FakeClient(response, [])), \
                patch("xui_client.get_sub_server_links",
                      new=AsyncMock(return_value=links)), \
                patch("xui_client.get_subscription_client_metadata",
                      new=AsyncMock(return_value=None)):
            result = await json_subscription.json_subscription(SUB_ID, request)

        # Verify the new headers are present in the fallback response
        self.assertIn("server-address-resolve-enable", result.headers)
        self.assertIn("server-address-resolve-dns-domain", result.headers)
        self.assertIn("server-address-resolve-dns-ip", result.headers)
        self.assertEqual(result.headers["server-address-resolve-enable"], "true")
        self.assertEqual(result.headers["server-address-resolve-dns-domain"], "https://cloudflare-dns.com/dns-query")
        self.assertEqual(result.headers["server-address-resolve-dns-ip"], "1.1.1.1")

        # Also verify other fallback-specific headers are still there
        self.assertEqual(result.headers["profile-update-interval"], "1")
        self.assertEqual(result.headers["support-url"], "https://t.me/ByMeVPNbot")


class OwnerWhitelistMergeTests(unittest.IsolatedAsyncioTestCase):
    WL_LINK = (
        "vless://22222222-2222-4222-8222-222222222222@yo.parahin.space:8080"
        "?security=none&type=xhttp&path=%2Fnotban%2Fme&mode=packet-up"
        "#🇸🇪Швеция Обход Глушилок 1"
    )

    async def _run_main(self, response, *, key, latest, links, traffic):
        calls = []
        patches = [
            patch.object(json_subscription.httpx, "AsyncClient",
                         return_value=FakeClient(response, calls)),
            patch.object(xui_client, "XUI_SUB_PATH", "yay"),
            patch("database.get_key_by_subscription_token",
                  new=AsyncMock(return_value=key)),
            patch("whitelist_packages.get_latest_fulfilled_order_for_user",
                  new=AsyncMock(return_value=latest)),
            patch("xui_client.get_sub_server_links",
                  new=AsyncMock(side_effect=links)),
            patch("xui_client.get_xui_client_traffic_by_email",
                  new=AsyncMock(return_value=traffic)),
        ]
        from contextlib import ExitStack
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            return await json_subscription.json_subscription(SUB_ID, _request())

    async def test_main_subscription_merges_owner_whitelist_and_quota(self):
        response = FakeResponse(
            status_code=200,
            text=_base64_body(
                _link("pl.example.com", "🇵🇱Poland"),
                _link("es.example.com", "🇪🇸Spain"),
            ),
            headers={
                "Subscription-Userinfo": "upload=1; download=2; total=0; expire=1800000000",
                "Announce": "base64:aGVsbG8=",
            },
        )
        result = await self._run_main(
            response,
            key={"user_id": 777},
            latest={
                "panel_email": "wl_777_abc",
                "subscription_url": "https://bymevpn.duckdns.org/yay/wlsub123",
            },
            links=lambda sub_id: [self.WL_LINK] if sub_id == "wlsub123" else [],
            traffic={
                "up_bytes": 100,
                "down_bytes": 200,
                "used_bytes": 300,
                "limit_gb": 3,
                "limit_bytes": 3 * (1024 ** 3),
            },
        )
        self.assertEqual(result.status_code, 200)
        profiles = json.loads(result.body)
        self.assertEqual(
            [profile["remarks"] for profile in profiles][-1],
            "🇸🇪Швеция Обход Глушилок 1",
        )
        self.assertIn("🇵🇱Poland", [profile["remarks"] for profile in profiles])
        self.assertEqual(
            result.headers["subscription-userinfo"],
            f"upload=100; download=200; total={3 * (1024 ** 3)}; expire=1800000000",
        )
        announce = base64.b64decode(result.headers["announce"][7:]).decode("utf-8")
        self.assertIn("hello", announce)
        self.assertIn("лимит ГБ расходует только он", announce)

    async def test_hwid_fallback_also_merges_whitelist_and_keeps_quota(self):
        response = FakeResponse(
            status_code=404,
            headers={"X-Hwid-Not-Supported": "true"},
        )
        regular_link = _link("pl.example.com", "🇵🇱Poland")
        result = await self._run_main(
            response,
            key={"user_id": 777},
            latest={
                "panel_email": "wl_777_abc",
                "subscription_url": "https://bymevpn.duckdns.org/sub/wlsub123",
            },
            links=lambda sub_id: [regular_link] if sub_id == SUB_ID else [self.WL_LINK],
            traffic={
                "up_bytes": 7,
                "down_bytes": 9,
                "used_bytes": 16,
                "limit_gb": 3,
                "limit_bytes": 3 * (1024 ** 3),
            },
        )
        self.assertEqual(result.status_code, 200)
        profiles = json.loads(result.body)
        self.assertEqual(profiles[-1]["remarks"], "🇸🇪Швеция Обход Глушилок 1")
        self.assertEqual(
            result.headers["subscription-userinfo"],
            f"upload=7; download=9; total={3 * (1024 ** 3)}; expire=0",
        )

    async def test_missing_whitelist_link_does_not_mark_regular_vpn_as_limited(self):
        response = FakeResponse(
            status_code=200,
            text=_base64_body(_link("pl.example.com", "🇵🇱Poland")),
            headers={"Subscription-Userinfo": "upload=1; download=2; total=0; expire=1800000000"},
        )
        result = await self._run_main(
            response,
            key={"user_id": 777},
            latest={
                "panel_email": "wl_777_abc",
                "subscription_url": "https://bymevpn.duckdns.org/yay/wlsub123",
            },
            links=lambda sub_id: [],
            traffic={"limit_gb": 3, "limit_bytes": 3 * (1024 ** 3)},
        )
        self.assertEqual(result.status_code, 200)
        profiles = json.loads(result.body)
        self.assertNotIn(
            "🇸🇪Швеция Обход Глушилок 1",
            [profile["remarks"] for profile in profiles],
        )
        self.assertEqual(
            result.headers["subscription-userinfo"],
            "upload=1; download=2; total=0; expire=1800000000",
        )
        self.assertNotIn("announce", {k.lower() for k in result.headers})
        announce = result.headers.get("announce", "")
        self.assertNotIn("Обход Глушилок", announce)


    async def test_unowned_subscription_never_receives_whitelist_profile(self):
        response = FakeResponse(
            status_code=200,
            text=_base64_body(_link("pl.example.com", "🇵🇱Poland")),
            headers={"Subscription-Userinfo": "upload=1; download=2; total=0; expire=1800000000"},
        )
        result = await self._run_main(
            response,
            key=None,
            latest={"panel_email": "wl_777_abc", "subscription_url": "https://x/wlsub123"},
            links=lambda sub_id: [self.WL_LINK],
            traffic={"limit_gb": 3, "limit_bytes": 3 * (1024 ** 3)},
        )
        profiles = json.loads(result.body)
        self.assertNotIn(
            "🇸🇪Швеция Обход Глушилок 1",
            [profile["remarks"] for profile in profiles],
        )
        self.assertEqual(
            result.headers["subscription-userinfo"],
            "upload=1; download=2; total=0; expire=1800000000",
        )


class SubscriptionClientMetadataTests(unittest.IsolatedAsyncioTestCase):
    async def test_metadata_uses_single_subscription_lookup(self):
        paths = []

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "success": True,
                    "obj": [{
                        "client": {
                            "subId": SUB_ID,
                            "totalGB": 0,
                            "expiryTime": 1800000000123,
                            "enable": True,
                        },
                        "usedTraffic": 27060856992,
                    }],
                }

        class Client:
            def _url(self, path):
                return "http://panel/" + path

            async def _get(self, url, headers):
                paths.append(url)
                return Response()

        class Api:
            client = Client()

        with patch.object(xui_client, "_get_api", new=AsyncMock(return_value=Api())):
            metadata = await xui_client.get_subscription_client_metadata(SUB_ID)

        self.assertEqual(
            paths,
            [f"http://panel/panel/api/clients/get/subId/{SUB_ID}"],
        )
        self.assertEqual(
            metadata,
            {
                "up": 0,
                "down": 27060856992,
                "total_bytes": 0,
                "expiry_ts": 1800000000,
                "enable": True,
            },
        )

    async def test_metadata_falls_back_to_client_list_and_keeps_bytes(self):
        paths = []

        class Response:
            def __init__(self, payload):
                self.payload = payload

            def raise_for_status(self):
                return None

            def json(self):
                return self.payload

        class Client:
            def _url(self, path):
                return "http://panel/" + path

            async def _get(self, url, headers):
                paths.append(url)
                if "get/subId/" in url:
                    return Response({"success": True, "obj": []})
                return Response({
                    "success": True,
                    "obj": [{
                        "subId": SUB_ID,
                        "enable": True,
                        "totalGB": 1073741824,
                        "expiryTime": 1800000000000,
                        "traffic": {
                            "up": 5,
                            "down": 7,
                            "total": 1073741824,
                            "expiryTime": 1800000000000,
                        },
                    }],
                })

        class Api:
            client = Client()

        with patch.object(xui_client, "_get_api", new=AsyncMock(return_value=Api())):
            metadata = await xui_client.get_subscription_client_metadata(SUB_ID)

        self.assertEqual(
            paths,
            [
                f"http://panel/panel/api/clients/get/subId/{SUB_ID}",
                "http://panel/panel/api/clients/list",
            ],
        )
        self.assertEqual(metadata["up"], 5)
        self.assertEqual(metadata["down"], 7)
        self.assertEqual(metadata["total_bytes"], 1073741824)
        self.assertEqual(metadata["expiry_ts"], 1800000000)


class PublicSubscriptionUrlTests(unittest.TestCase):
    def test_public_url_is_opt_in(self):
        with (
            patch.object(xui_client, "PUBLIC_SUB_BASE_URL", ""),
            patch.object(xui_client, "XUI_SUB_PATH", "yay"),
        ):
            self.assertEqual(
                xui_client.build_public_sub_url("abc123"),
                xui_client._build_sub_url("abc123"),
            )
        with (
            patch.object(xui_client, "PUBLIC_SUB_BASE_URL", "https://bymevpn.example"),
            patch.object(xui_client, "XUI_SUB_PATH", "sub"),
        ):
            self.assertEqual(
                xui_client.build_public_sub_url("abc123"),
                "https://bymevpn.example/sub/abc123",
            )

    def test_public_url_uses_configured_panel_path(self):
        with (
            patch.object(xui_client, "PUBLIC_SUB_BASE_URL", "https://bymevpn.example"),
            patch.object(xui_client, "XUI_SUB_PATH", "yay"),
        ):
            self.assertEqual(
                xui_client.build_public_sub_url("abc123"),
                "https://bymevpn.example/yay/abc123",
            )

    def test_internal_fetch_maps_json_url_back_to_panel_feed(self):
        with (
            patch.object(api_router, "PUBLIC_SUB_BASE_URL", "https://bymevpn.example"),
            patch.object(api_router, "XUI_SUB_PATH", "yay"),
            patch.object(xui_client, "XUI_SUB_PATH", "yay"),
        ):
            for url in (
                "https://bymevpn.example/sub/abc123",
                "https://bymevpn.example/yay/abc123",
            ):
                self.assertEqual(
                    api_router._panel_feed_url(url),
                    xui_client._build_sub_url("abc123"),
                )
        panel = xui_client._build_sub_url("abc123")
        self.assertEqual(api_router._panel_feed_url(panel), panel)

    def test_subscription_id_is_extracted_from_both_url_shapes(self):
        self.assertEqual(
            xui_client.subscription_sub_id("https://bymevpn.example/sub/abc123"),
            "abc123",
        )
        self.assertEqual(
            xui_client.subscription_sub_id(xui_client._build_sub_url("abc123")),
            "abc123",
        )
        self.assertEqual(xui_client.subscription_sub_id("https://example.test/"), "")



class RussianDirectRoutingTests(unittest.TestCase):
    def test_all_russian_ipv4_networks_are_routed_direct(self):
        import ipaddress

        networks = [ipaddress.ip_network(value) for value in json_subscription.RU_IPS]
        self.assertGreaterEqual(len(networks), 13000)
        self.assertTrue(all(net.version == 4 for net in networks))
        self.assertTrue(any(net.prefixlen > 18 for net in networks))
        # Major Russian providers/CDNs used by Wildberries, Avito, Ozon, Sber,
        # Alfa-Bank and VTB.  The old /18 cap dropped all of these allocations,
        # so raw-IP app traffic leaked through the proxy.
        for cidr in (
            "185.62.200.0/22",
            "176.114.112.0/20",
            "185.73.192.0/22",
            "84.252.144.0/21",
            "217.12.96.0/20",
            "195.242.82.0/23",
        ):
            self.assertIn(cidr, json_subscription.RU_IPS)

    def test_russian_ipv6_networks_are_routed_direct(self):
        import ipaddress

        networks = [
            ipaddress.ip_network(value)
            for value in json_subscription.RU_IPS_V6
        ]
        self.assertGreaterEqual(len(networks), 12000)
        self.assertTrue(all(net.version == 6 for net in networks))
        for cidr in ("2001:470:5:5c::/64",):
            self.assertIn(cidr, json_subscription.RU_IPS_V6)

    def test_russian_domains_cover_suffixes_and_major_non_ru_services(self):
        self.assertEqual(
            list(json_subscription.RU_DOMAIN_SUFFIXES),
            ["domain:ru", "domain:su", "domain:xn--p1ai"],
        )
        domains = set(json_subscription.RU_DOMAINS)
        for domain in (
            "yandex.com",
            "vk.com",
            "ozon.com",
            "sberbank.com",
            "vtb.com",
            "wildberries.com",
            "wbcdn.net",
            "tbank.com",
            "tinkoff.com",
            "alfabank.com",
            "alfa.bank",
            "pobeda.aero",
            "vk-video.com",
        ):
            self.assertIn("domain:" + domain, domains)

    def test_profiles_route_all_russian_destinations_and_dns_direct(self):
        nodes = json_subscription.parse_supported_nodes(
            _base64_body(
                _link("pl.example.com", "🇵🇱Poland"),
                _link("de.example.com", "🇩🇪Germany", network="xhttp"),
            )
        )
        expected_domains = (
            list(json_subscription.RU_DOMAIN_SUFFIXES)
            + list(json_subscription.PRIVATE_DOMAINS)
            + list(json_subscription.RU_DOMAINS)
        )
        expected_ips = (
            list(json_subscription.PRIVATE_IPS)
            + list(json_subscription.RU_IPS)
            + list(json_subscription.RU_IPS_V6)
        )
        for profile in json_subscription.build_profiles(nodes):
            rules = profile["routing"]["rules"]
            direct_domain = next(
                rule for rule in rules
                if rule.get("outboundTag") == "direct"
                and "domain:ru" in (rule.get("domain") or [])
            )
            direct_ip = next(
                rule for rule in rules
                if rule.get("outboundTag") == "direct" and rule.get("ip") and "inboundTag" not in rule
            )
            self.assertEqual(direct_domain["domain"], expected_domains)
            self.assertEqual(direct_ip["ip"], expected_ips)
            self.assertEqual(profile["dns"]["servers"][0]["address"], "77.88.8.8")
            self.assertEqual(
                profile["dns"]["servers"][0]["domains"],
                json_subscription.RU_DNS_DOMAINS,
            )
            self.assertEqual(
                json_subscription.RU_DNS_DOMAINS,
                expected_domains,
            )


if __name__ == "__main__":
    unittest.main()
