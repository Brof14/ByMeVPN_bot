"""Owner-facing subscription page template and token-scoped data."""
import os
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

os.environ.setdefault("DB_FILE", "/tmp/test_subscription_page.db")
os.environ.setdefault("JWT_SECRET", "test-secret-for-subscription-page")

from starlette.requests import Request
import app_links
import database
import json_subscription

TOKEN = "abcdef1234567890"
KEY_URL = f"https://bymevpn.duckdns.org:2096/yay/{TOKEN}"


def _request(path, method="GET"):
    return Request({
        "type": "http", "http_version": "1.1", "method": method,
        "scheme": "https", "path": path, "raw_path": path.encode(),
        "query_string": b"", "headers": [(b"accept", b"application/json")],
        "client": ("127.0.0.1", 12345), "server": ("test.invalid", 443),
    })


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows

    async def fetchall(self):
        return self.rows


class FakeDB:
    def __init__(self, rows):
        self.rows = rows
        self.query = None

    async def execute(self, query, params=None):
        self.query = (query, params)
        return FakeCursor(self.rows)


class SubscriptionTokenLookupTests(unittest.IsolatedAsyncioTestCase):
    async def test_matches_mixed_public_subscription_url_shapes(self):
        for url in (
            f"https://bymevpn.duckdns.org:2096/yay/{TOKEN}",
            f"https://bymevpn.duckdns.org/sub/{TOKEN}",
            f"https://bymevpn.duckdns.org/yay/{TOKEN}",
        ):
            row = (7, 42, url, "key", "uuid", "sid", 30, 2, 1, 2)
            with patch.object(database, "get_db", new=AsyncMock(return_value=FakeDB([row]))):
                key = await database.get_key_by_subscription_token(TOKEN)
            self.assertEqual(key["id"], 7)
            self.assertEqual(key["user_id"], 42)

    async def test_rejects_unrelated_token_and_malformed_token(self):
        row = (7, 42, "https://bymevpn.duckdns.org/sub/othertoken99", "key", "u", "s", 1, 2, 1, 2)
        fake = FakeDB([row])
        with patch.object(database, "get_db", new=AsyncMock(return_value=fake)):
            self.assertIsNone(await database.get_key_by_subscription_token(TOKEN))
        with patch.object(database, "get_db", new=AsyncMock(return_value=FakeDB([]))) as get_db:
            self.assertIsNone(await database.get_key_by_subscription_token("bad/token"))
            get_db.assert_not_awaited()


class SubscriptionPageDataTests(unittest.IsolatedAsyncioTestCase):
    async def test_data_requires_known_token_and_non_closed_account(self):
        with patch("database.get_key_by_subscription_token", new=AsyncMock(return_value=None)):
            response = await json_subscription.subscription_page_data(TOKEN, _request(f"/sub/{TOKEN}/data"))
        self.assertEqual(response.status_code, 404)

        key = {"id": 7, "user_id": 42, "key": KEY_URL, "expiry": 2_000_000_000, "limit_ip": 2}
        with (
            patch("database.get_key_by_subscription_token", new=AsyncMock(return_value=key)),
            patch("database.is_account_tombstoned", new=AsyncMock(return_value=True)),
        ):
            response = await json_subscription.subscription_page_data(TOKEN, _request(f"/sub/{TOKEN}/data"))
        self.assertEqual(response.status_code, 410)

    async def test_data_returns_only_owner_page_data(self):
        key = {"id": 7, "user_id": 42, "key": KEY_URL, "expiry": 2_000_000_000, "limit_ip": 2}
        with (
            patch("database.get_key_by_subscription_token", new=AsyncMock(return_value=key)),
            patch("database.is_account_tombstoned", new=AsyncMock(return_value=False)),
            patch("xui_client.get_xui_devices", new=AsyncMock(return_value={
                "devices": [{"id": 11, "model": "Phone", "os": "Android", "last_seen": 100}],
                "limit_hwid": 2, "limit_ip": 1,
            })),
            patch("database.find_user_by_id", new=AsyncMock(return_value={"username": "owner"})),
            patch("database.get_or_create_connect_link_seed", new=AsyncMock(return_value="a" * 64)),
            patch.object(app_links, "APP_CONNECT_PAGE_URL", "https://bymevpn.duckdns.org"),
        ):
            response = await json_subscription.subscription_page_data(TOKEN, _request(f"/sub/{TOKEN}/data"))
        self.assertEqual(response.status_code, 200)
        import json
        payload = json.loads(response.body)
        self.assertEqual(payload["subscriptionUrl"], KEY_URL)
        self.assertEqual(payload["deviceLimit"], 2)
        self.assertEqual(len(payload["devices"]), 1)
        self.assertTrue(payload["devicesAvailable"])
        self.assertTrue(payload["devices"][0]["delete_ticket"])
        self.assertTrue(payload["tariffs"])
        self.assertTrue(all(t["url"].startswith("/connect/checkout?ticket=") for t in payload["tariffs"]))
        self.assertIn("/connect?f=1&", payload["familyUrl"])
        self.assertNotIn("uuid", payload)
        self.assertNotIn("panel_email", payload)
        self.assertNotIn("whitelist", payload)
        self.assertNotIn("whitelistUsage", payload)
        from urllib.parse import parse_qs, urlsplit
        from app_links import read_connect_checkout_ticket

        ticket = parse_qs(urlsplit(payload["tariffs"][0]["url"]).query)["ticket"][0]
        self.assertEqual(read_connect_checkout_ticket(ticket)["return_path"], f"/yay/{TOKEN}")

    async def test_data_marks_device_list_unavailable_when_panel_read_fails(self):
        key = {"id": 7, "user_id": 42, "key": KEY_URL, "expiry": 2_000_000_000, "limit_ip": 2}
        with (
            patch("database.get_key_by_subscription_token", new=AsyncMock(return_value=key)),
            patch("database.is_account_tombstoned", new=AsyncMock(return_value=False)),
            patch("xui_client.get_xui_devices", new=AsyncMock(side_effect=RuntimeError("panel offline"))),
            patch("database.find_user_by_id", new=AsyncMock(return_value={"username": "owner"})),
            patch("database.get_or_create_connect_link_seed", new=AsyncMock(return_value="a" * 64)),
            patch.object(app_links, "APP_CONNECT_PAGE_URL", "https://bymevpn.duckdns.org"),
        ):
            response = await json_subscription.subscription_page_data(TOKEN, _request(f"/sub/{TOKEN}/data"))
        self.assertEqual(response.status_code, 200)
        import json
        payload = json.loads(response.body)
        self.assertFalse(payload["devicesAvailable"])
        self.assertEqual(payload["devices"], [])
        self.assertEqual(payload["deviceLimit"], 2)

    def test_return_path_allows_only_connection_and_token_pages(self):
        self.assertEqual(app_links._safe_return_path("/connect?u=1"), "/connect?u=1")
        self.assertEqual(app_links._safe_return_path(f"/yay/{TOKEN}"), f"/yay/{TOKEN}")
        self.assertEqual(app_links._safe_return_path(f"/sub/{TOKEN}"), f"/sub/{TOKEN}")
        for bad in ("//evil.test/", "/other/" + TOKEN, "/connect//evil", "/yay/short", f"/yay/{TOKEN}/extra"):
            with self.assertRaises(ValueError, msg=bad):
                app_links._safe_return_path(bad)


class SubscriptionTemplateTests(unittest.TestCase):
    def test_subscription_link_template_uses_uploaded_brand_and_fixed_app_order(self):
        page = (Path(__file__).resolve().parents[1] / "templates" / "sub.html").read_text(encoding="utf-8")
        logo = "/app/assets/photo_2026-12-29_19-38-29.jpg?v=20261229.1"
        self.assertIn(f'<link rel="preload" as="image" href="{logo}" fetchpriority="high">', page)
        self.assertIn(f'src="{logo}" alt="Логотип ByMeVPN" width="56" height="56"', page)
        self.assertIn('bymevpn:"/app/assets/photo_2026-12-29_19-38-29.jpg?v=20261229.1"', page)
        self.assertIn('v2raytun:"/app/assets/unnamed.webp?v=20261229.1"', page)
        self.assertNotIn('class="brand-hat"', page)
        self.assertIn('<canvas class="snow-layer" id="snow-canvas" aria-hidden="true"></canvas>', page)
        self.assertIn('class="garland garland-drape garland-top"', page)
        self.assertIn("function initSnowfall()", page)
        self.assertIn("scheduleSnowfall();", page)
        self.assertNotIn('id="newyear-countdown"', page)
        self.assertIn("const shown=preferred.slice(0,2);", page)
        self.assertIn('download.textContent="Скачать";', page)
        self.assertIn(".download-row.app-switch-enter a", page)
        self.assertIn(".app-choice.app-switch-enter .client-card", page)
        self.assertIn(".section{margin-top:9px}", page)
        self.assertIn(".device-list{gap:6px;margin-top:8px}", page)
        self.assertIn("grid-template-columns:repeat(5,minmax(0,1fr))", page)
        self.assertIn('id="device-summary"', page)
        self.assertIn("Поделиться подпиской", page)

    def test_template_uses_go_context_and_token_relative_data(self):
        page = (Path(__file__).resolve().parents[1] / "templates" / "sub.html").read_text(encoding="utf-8")
        self.assertIn("{{.subUrl}}", page)
        self.assertIn("{{.expire}}", page)
        self.assertNotIn("__SUB__", page)
        self.assertNotIn("__APPS__", page)
        self.assertNotIn("__DEVICES__", page)
        self.assertNotIn("__TARIFFS__", page)
        self.assertIn('fetch(pageBase+"/data"', page)
        self.assertIn('fetch("/connect/device/delete"', page)
        self.assertIn('navigator.sendBeacon("/connect/metrics"', page)
        self.assertIn("retargetApps", page)
        self.assertIn('id="connect-primary"', page)
        self.assertIn('id="device-list"', page)


if __name__ == "__main__":
    unittest.main()
