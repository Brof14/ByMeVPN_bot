"""Regression tests for the dedicated white-list CDN profile (inbound 117)."""
import base64
import copy
import json
import os
import secrets
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

from starlette.requests import Request

ROOT = str(Path(__file__).resolve().parent.parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("DB_FILE", "/tmp/test_whitelist_node_117.db")
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))

import api_router
import json_subscription
import whitelist_node

UUID = "11111111-1111-4111-8111-111111111111"
WHITELIST_UUID = "22222222-2222-4222-8222-222222222222"
WHITELIST_REMARK = "🇸🇪Швеция Обход Глушилок 1"
WHITELIST_EXTRA = {
    "mode": "packet-up",
    "scMaxEachPostBytes": "8192",
    "scMinPostsIntervalMs": "10",
    "uplinkDataKey": "x-edge-data",
    "uplinkDataPlacement": "header",
    "uplinkHTTPMethod": "GET",
    "xPaddingBytes": "100-1000",
    "xPaddingHeader": "X-Cache",
    "xPaddingKey": "_dc",
    "xPaddingMethod": "tokenish",
    "xPaddingObfsMode": True,
    "xPaddingPlacement": "queryInHeader",
    "xmux": {
        "cMaxReuseTimes": 0,
        "hKeepAlivePeriod": 0,
        "hMaxRequestTimes": "5000-10000",
        "hMaxReusableSecs": "1800-3600",
        "maxConcurrency": "0",
        "maxConnections": 2,
    },
}


def _whitelist_link(uuid=WHITELIST_UUID, remark=WHITELIST_REMARK):
    extra = quote(json.dumps(WHITELIST_EXTRA, ensure_ascii=False, separators=(",", ":")))
    return (
        f"vless://{uuid}@yo.parahin.space:8080?"
        f"encryption=none&extra={extra}&mode=packet-up&path=%2Fnotban%2Fme"
        f"&security=none&type=xhttp&x_padding_bytes=100-1000#{remark}"
    )


def _regular_link(host, remark, network="tcp", uuid=UUID):
    query = "security=reality&type=" + network
    if network == "tcp":
        query += "&flow=xtls-rprx-vision"
    if network == "grpc":
        query += "&serviceName=grpc-main"
    if network == "xhttp":
        query += "&path=/xhttp-mobile&mode=packet-up"
    return (
        f"vless://{uuid}@{host}:443?{query}"
        "&sni=cdn.example.com&pbk=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        f"&sid=0123abcd&fp=chrome#{remark}"
    )


def _base64_body(*links):
    return base64.b64encode("\n".join(links).encode()).decode()


def _request():
    return Request({
        "type": "http", "method": "POST", "http_version": "1.1",
        "path": "/api/v1/vpn/session", "raw_path": b"/api/v1/vpn/session",
        "scheme": "https", "query_string": b"",
        "headers": [(b"x-device-os", b"Android")],
        "client": ("127.0.0.1", 1234), "server": ("test.invalid", 443),
    })


class WhitelistNodeParserTests(unittest.TestCase):
    def parse(self):
        node = api_router.parse_single_node_line(_whitelist_link(), 0)
        self.assertIsNotNone(node)
        return node

    def test_raw_117_entry_is_transformed_to_public_cdn_tls(self):
        node = self.parse()
        config = node["config"]
        self.assertEqual(node["remark"], WHITELIST_REMARK)
        self.assertEqual(node["display_name"], WHITELIST_REMARK)
        self.assertEqual(node["country_code"], "se")
        self.assertEqual(node["transport"], "xhttp")
        self.assertEqual(node["purpose"], "country")
        self.assertFalse(node["hidden_from_country_list"])

        self.assertEqual(config["uuid"], WHITELIST_UUID)
        self.assertEqual(config["server"], "cdn.yo.parahin.space")
        self.assertEqual(config["port"], 443)
        self.assertEqual(config["security"], "tls")
        self.assertEqual(config["server_name"], "cdn.yo.parahin.space")
        self.assertEqual(config["fingerprint"], "firefox")
        self.assertEqual(config["network"], "xhttp")
        self.assertEqual(config["transport_path"], "/notban/me")
        self.assertEqual(config["transport_host"], "cdn.yo.parahin.space")
        self.assertEqual(config["transport_mode"], "packet-up")
        self.assertEqual(config["transport_extra"], WHITELIST_EXTRA)

        serialized = json.dumps(config, ensure_ascii=False)
        self.assertNotIn("@yo.parahin.space", serialized)
        self.assertNotIn("yo.parahin.space:8080", serialized)
        self.assertNotIn(":8080", serialized)
        self.assertNotIn('"security": "none"', serialized)

    def test_raw_extra_is_preserved_verbatim(self):
        node = self.parse()
        self.assertEqual(node["config"]["transport_extra"], copy.deepcopy(WHITELIST_EXTRA))

    def test_regular_xhttp_keeps_raw_extra_and_keepalive_hint(self):
        line = _regular_link("nl.example.com", "🇳🇱Netherlands", network="xhttp")
        extra = quote(json.dumps({"mode": "packet-up", "xPaddingBytes": "100-1000"}))
        line = line.replace("&mode=packet-up", f"&extra={extra}&mode=packet-up")
        node = api_router.parse_single_node_line(line, 0)
        self.assertEqual(node["config"]["transport_extra"]["xPaddingBytes"], "100-1000")
        self.assertEqual(
            node["config"]["transport_extra"]["xmux"],
            {"hKeepAlivePeriod": 15},
        )


class WhitelistSubscriptionTests(unittest.TestCase):
    def setUp(self):
        self.links = [
            _regular_link("es-mobile.example.com", "🇪🇸Испания", network="xhttp"),
            _regular_link("es.example.com", "🇪🇸Испания"),
            _regular_link("de.example.com", "🇩🇪Германия"),
            _regular_link("se.example.com", "🇸🇪Швеция", network="grpc"),
            _regular_link("pl.example.com", "🇵🇱Польша"),
            _whitelist_link(),
        ]

    def profiles(self, links):
        nodes = json_subscription.parse_supported_nodes(_base64_body(*links))
        return nodes, json_subscription.build_profiles(nodes)

    def test_whitelist_is_dedicated_last_profile_after_spain(self):
        _, profiles = self.profiles(self.links)
        remarks = [profile["remarks"] for profile in profiles]
        self.assertEqual(remarks[0], "🇪🇺Авто · Самый быстрый")
        self.assertEqual(remarks[1], "🇪🇺Авто · Мобильный интернет")
        self.assertEqual(remarks[-1], WHITELIST_REMARK)
        self.assertEqual(
            remarks[2:],
            ["🇩🇪Германия", "🇸🇪Швеция", "🇵🇱Польша", "🇪🇸Испания", WHITELIST_REMARK],
        )
        self.assertEqual(remarks.count(WHITELIST_REMARK), 1)

    def test_whitelist_is_excluded_from_auto_and_mobile_balancers(self):
        nodes, profiles = self.profiles(self.links)
        for profile in profiles[:2]:
            for outbound in profile["outbounds"]:
                if not str(outbound.get("tag") or "").startswith("node-"):
                    continue
                config = outbound["settings"]["vnext"][0]
                self.assertNotEqual(config["users"][0]["id"], WHITELIST_UUID)
                self.assertNotEqual(outbound["streamSettings"].get("xhttpSettings", {}).get("path"), "/notban/me")
        mobile_outbounds = profiles[1]["outbounds"]
        self.assertEqual(
            [item["tag"] for item in mobile_outbounds],
            ["node-0", "direct", "block"],
        )
        self.assertNotEqual(
            mobile_outbounds[0]["settings"]["vnext"][0]["users"][0]["id"],
            WHITELIST_UUID,
        )
        self.assertFalse(any(whitelist_node.is_whitelist_node(node) for node in json_subscription.auto_nodes(nodes)))
        self.assertFalse(any(whitelist_node.is_whitelist_node(node) for node in json_subscription.xhttp_nodes(nodes)))

    def test_whitelist_profile_has_public_tls_and_exact_xhttp_extra(self):
        _, profiles = self.profiles(self.links)
        profile = profiles[-1]
        self.assertEqual(profile["remarks"], WHITELIST_REMARK)
        self.assertEqual(len(profile["outbounds"]), 3)
        outbound = profile["outbounds"][0]
        vnext = outbound["settings"]["vnext"][0]
        self.assertEqual(vnext["address"], "cdn.yo.parahin.space")
        self.assertEqual(vnext["port"], 443)
        self.assertEqual(vnext["users"][0]["id"], WHITELIST_UUID)
        self.assertNotIn("flow", vnext["users"][0])
        stream = outbound["streamSettings"]
        self.assertEqual(stream["network"], "xhttp")
        self.assertEqual(stream["security"], "tls")
        self.assertEqual(stream["tlsSettings"]["serverName"], "cdn.yo.parahin.space")
        self.assertEqual(stream["tlsSettings"]["fingerprint"], "firefox")
        self.assertFalse(stream["tlsSettings"]["allowInsecure"])
        xhttp = stream["xhttpSettings"]
        self.assertEqual(xhttp["host"], "cdn.yo.parahin.space")
        self.assertEqual(xhttp["path"], "/notban/me")
        self.assertEqual(xhttp["mode"], "packet-up")
        self.assertEqual(xhttp["extra"], WHITELIST_EXTRA)
        outbound_blob = json.dumps(outbound, ensure_ascii=False)
        self.assertNotIn("@yo.parahin.space", outbound_blob)
        self.assertNotIn(":8080", outbound_blob)
        blob = json.dumps(profile, ensure_ascii=False)
        self.assertNotIn("@yo.parahin.space", blob)
        self.assertNotIn("yo.parahin.space:8080", blob)
        self.assertNotIn("vless://", blob)

    def test_client_without_117_feed_does_not_receive_the_profile(self):
        _, profiles = self.profiles(self.links[:-1])
        remarks = [profile["remarks"] for profile in profiles]
        self.assertNotIn(WHITELIST_REMARK, remarks)
        blob = json.dumps(profiles, ensure_ascii=False)
        self.assertNotIn("/notban/me", blob)
        self.assertNotIn(WHITELIST_UUID, blob)


class WhitelistAppApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_session_serves_public_117_config(self):
        node = api_router.parse_single_node_line(_whitelist_link(), 0)
        with patch.object(
            api_router, "get_user_real_subscription",
            new=AsyncMock(return_value=("https://sub.invalid", [node], {})),
        ):
            actual = await api_router.create_vpn_session(
                api_router.SessionRequest(node_code=node["node_code"]),
                _request(), user_id=123,
            )
        self.assertEqual(actual["server"], "cdn.yo.parahin.space")
        self.assertEqual(actual["port"], 443)
        self.assertEqual(actual["security"], "tls")
        self.assertEqual(actual["server_name"], "cdn.yo.parahin.space")
        self.assertEqual(actual["fingerprint"], "firefox")
        self.assertEqual(actual["network"], "xhttp")
        self.assertEqual(actual["transport_path"], "/notban/me")
        self.assertEqual(actual["transport_host"], "cdn.yo.parahin.space")
        self.assertEqual(actual["transport_mode"], "packet-up")
        self.assertEqual(actual["transport_extra"], WHITELIST_EXTRA)
        self.assertEqual(actual["transport"], "xhttp")
        self.assertEqual(actual["purpose"], "country")
        self.assertFalse(actual["hidden_from_country_list"])
        self.assertEqual(actual["uuid"], WHITELIST_UUID)
        blob = json.dumps(actual, ensure_ascii=False)
        self.assertNotIn("@yo.parahin.space", blob)
        self.assertNotIn(":8080", blob)
        self.assertNotIn("vless://", blob)

    async def test_server_sort_keeps_117_last(self):
        regular = api_router.parse_single_node_line(
            _regular_link("de.example.com", "🇩🇪Германия"), 0,
        )
        whitelist = api_router.parse_single_node_line(_whitelist_link(), 1)
        ordered = sorted([whitelist, regular], key=api_router._server_sort_key)
        self.assertIs(ordered[-1], whitelist)


if __name__ == "__main__":
    unittest.main()
