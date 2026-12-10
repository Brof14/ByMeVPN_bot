"""Telegram Mini App API contract tests."""
import os
import secrets
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

os.environ.setdefault("DB_FILE", "/tmp/test_telegram_miniapp_api.db")
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))

import api_router
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response


def _request():
    return Request({
        "type": "http", "http_version": "1.1", "method": "GET",
        "scheme": "https", "path": "/api/v1/miniapp/connection",
        "raw_path": b"/api/v1/miniapp/connection", "query_string": b"",
        "headers": [], "client": ("127.0.0.1", 1234), "server": ("test.invalid", 443),
    })


class TestTelegramMiniAppStaticRoutes(unittest.TestCase):
    def test_entry_and_versioned_assets_are_served_separately_from_native_app(self):
        from fastapi.testclient import TestClient
        from webhook import app

        client = TestClient(app)
        entry = client.get("/miniapp")
        self.assertEqual(entry.status_code, 200)
        self.assertIn("ByMeVPN", entry.text)
        self.assertIn("/miniapp/assets/app.js?v=", entry.text)
        self.assertIn("/miniapp/assets/app.css?v=", entry.text)
        self.assertIn("no-store", entry.headers.get("cache-control", ""))

        js = client.get("/miniapp/assets/app.js?v=20261210.13")
        css = client.get("/miniapp/assets/app.css?v=20261210.13")
        self.assertEqual(js.status_code, 200)
        self.assertEqual(css.status_code, 200)
        self.assertIn("public", js.headers.get("cache-control", ""))
        self.assertIn("31536000", js.headers.get("cache-control", ""))

        native_asset = client.get("/app/assets/happ.png")
        self.assertEqual(native_asset.status_code, 200)


"""Telegram Mini App API contract tests."""
import os
import secrets
import sys
import unittest
from unittest.mock import AsyncMock, patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

os.environ.setdefault("DB_FILE", "/tmp/test_telegram_miniapp_api.db")
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))

import api_router
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response


def _request():
    return Request({
        "type": "http", "http_version": "1.1", "method": "GET",
        "scheme": "https", "path": "/api/v1/miniapp/connection",
        "raw_path": b"/api/v1/miniapp/connection", "query_string": b"",
        "headers": [], "client": ("127.0.0.1", 1234), "server": ("test.invalid", 443),
    })


class TestTelegramMiniAppStaticRoutes(unittest.TestCase):
    def test_entry_and_versioned_assets_are_served_separately_from_native_app(self):
        from fastapi.testclient import TestClient
        from webhook import app

        client = TestClient(app)
        entry = client.get("/miniapp")
        self.assertEqual(entry.status_code, 200)
        self.assertIn("ByMeVPN", entry.text)
        self.assertIn("/miniapp/assets/app.js?v=", entry.text)
        self.assertIn("/miniapp/assets/app.css?v=", entry.text)
        self.assertIn("no-store", entry.headers.get("cache-control", ""))

        js = client.get("/miniapp/assets/app.js?v=20261210.13")
        css = client.get("/miniapp/assets/app.css?v=20261210.13")
        self.assertEqual(js.status_code, 200)
        self.assertEqual(css.status_code, 200)
        self.assertIn("public", js.headers.get("cache-control", ""))
        self.assertIn("31536000", js.headers.get("cache-control", ""))

        native_asset = client.get("/app/assets/happ.png")
        self.assertEqual(native_asset.status_code, 200)


class TestTelegramMiniAppEmailLoginRequest(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_email_request_does_not_disclose_account_existence(self):
        payload = api_router.MiniAppEmailLoginRequest(email="unknown@example.com")
        with (
            patch.object(api_router, "require_auth_quota", new=AsyncMock()),
            patch.object(api_router.database, "get_user_by_email", new=AsyncMock(return_value=None)),
            patch.object(api_router.database, "get_db", new=AsyncMock(return_value=_FakeDatabaseConnection())),
        ):
            result = await api_router.miniapp_email_login_request(payload, _request())
        self.assertEqual(result, {"status": "sent", "expires_in": 300})

    async def test_known_email_request_sends_one_time_code(self):
        from handlers import auth as auth_handler

        payload = api_router.MiniAppEmailLoginRequest(email="user@example.com")
        with (
            patch.object(api_router, "require_auth_quota", new=AsyncMock()),
            patch.object(api_router.database, "get_user_by_email", new=AsyncMock(return_value={"user_id": 321})),
            patch.object(api_router.database, "get_db", new=AsyncMock(return_value=_FakeDatabaseConnection())),
            patch.object(api_router.database, "save_email_auth_code", new=AsyncMock()) as save_code,
            patch.object(auth_handler, "send_auth_email", new=AsyncMock(return_value=True)) as send_email,
        ):
            result = await api_router.miniapp_email_login_request(payload, _request())
        self.assertEqual(result["status"], "sent")
        save_code.assert_awaited_once()
        send_email.assert_awaited_once()
        self.assertEqual(send_email.await_args.args[0], "user@example.com")
        self.assertRegex(send_email.await_args.args[1], r"^\d{6}$")


class _FakeCursor:
    async def fetchone(self):
        return (77,)
    async def fetchall(self):
        return []


class _FakeDatabaseConnection:
    def __init__(self):
        self.statements = []
        self.committed = False

    async def execute(self, query, params=()):
        self.statements.append((query, params))
        return _FakeCursor()

    async def commit(self):
        self.committed = True

    async def rollback(self):
        self.committed = False


class TestTelegramMiniAppEmailLoginVerify(unittest.IsolatedAsyncioTestCase):
    async def test_valid_email_code_issues_existing_account_session(self):
        payload = api_router.MiniAppEmailLoginVerifyRequest(email="user@example.com", code="123456")
        db = _FakeDatabaseConnection()
        with (
            patch.object(api_router, "require_auth_quota", new=AsyncMock()),
            patch.object(api_router.database, "get_user_by_email", new=AsyncMock(return_value={"user_id": 321})),
            patch.object(api_router.database, "get_db", new=AsyncMock(return_value=db)),
            patch.object(api_router, "issue_session_tokens", new=AsyncMock(return_value={"access": "a", "refresh": "r"})) as issue,
            patch.object(api_router.database, "find_user_by_id", new=AsyncMock(return_value={"username": "ars"})),
        ):
            result = await api_router.miniapp_email_login_verify(payload, _request())

        self.assertTrue(db.committed)
        self.assertTrue(any("UPDATE email_auth SET used=1" in query for query, _ in db.statements))
        issue.assert_awaited_once_with(321, "user@example.com")
        self.assertEqual(result["access_token"], "a")
        self.assertEqual(result["refresh_token"], "r")
        self.assertEqual(result["user"]["id"], "321")


class TestTelegramMiniAppConnection(unittest.IsolatedAsyncioTestCase):
    async def test_active_subscription_returns_private_happ_and_incy_qr_codes(self):
        subscription_url = "https://vpn.example.test/sub/private-token"
        with (
            patch.object(
                api_router, "get_user_real_subscription",
                new=AsyncMock(return_value=(
                    subscription_url, [], {"status": "active", "expires_at": "2026-12-31"},
                )),
            ),
            patch(
                "app_links.build_user_connect_page_url",
                new=MagicMock(return_value="https://vpn.example.test/connect?u=123&k=1&s=" + "a" * 64),
            ),
        ):
            result = await api_router.miniapp_connection(_request(), Response(), user_id=123)

        self.assertEqual(result["happ_link"], "happ://add/" + subscription_url)
        self.assertEqual(result["incy_link"], "incy://import/" + subscription_url)
        self.assertIn("<svg", result["qr_svg"])
        self.assertIn("<svg", result["qr_incy_svg"])
        self.assertEqual(result["subscription_url"], subscription_url)
        self.assertTrue(result["connect_page_url"].startswith("https://"))

    async def test_inactive_subscription_cannot_get_connection_secret(self):
        with patch.object(
            api_router, "get_user_real_subscription",
            new=AsyncMock(return_value=(None, [], {"status": "none"})),
        ):
            with self.assertRaises(HTTPException) as error:
                await api_router.miniapp_connection(_request(), Response(), user_id=123)
        self.assertEqual(error.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
