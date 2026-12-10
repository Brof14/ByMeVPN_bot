"""HTTP contract tests for the browser-only HttpOnly session adapter."""
import os
import secrets
import sys
import unittest
from unittest.mock import AsyncMock, patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
os.environ.setdefault("DB_FILE", "/tmp/test_web_portal_import.db")
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))

from fastapi import FastAPI
from fastapi.testclient import TestClient

import api_router
import web_portal_api


class WebPortalSessionTests(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(web_portal_api.router, prefix="/api/v1")
        self.client = TestClient(app, base_url="https://cabinet.example.test")

    def test_login_sets_secure_httponly_cookies_and_never_returns_tokens(self):
        result = {
            "access": "opaque-access-value",
            "refresh": "opaque-refresh-value",
            "user": {"id": "42", "email": "user@example.test"},
        }
        with patch.object(api_router, "login", new=AsyncMock(return_value=result)):
            response = self.client.post(
                "/api/v1/web/auth/login",
                headers={"Origin": "https://cabinet.example.test"},
                json={"email": "user@example.test", "password": "valid-password"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("access", response.json())
        self.assertNotIn("refresh", response.json())
        cookies = response.headers.get_list("set-cookie")
        self.assertEqual(len(cookies), 2)
        for cookie in cookies:
            self.assertIn("HttpOnly", cookie)
            self.assertIn("Secure", cookie)
            self.assertIn("SameSite=lax", cookie)
            self.assertIn("Path=/api/v1/web", cookie)
        self.assertTrue(any(cookie.startswith("bymevpn_web_access=") for cookie in cookies))
        self.assertTrue(any(cookie.startswith("bymevpn_web_refresh=") for cookie in cookies))

    def test_cross_origin_login_is_rejected_before_authentication(self):
        authenticate = AsyncMock(return_value={})
        with patch.object(api_router, "login", new=authenticate):
            response = self.client.post(
                "/api/v1/web/auth/login",
                headers={"Origin": "https://attacker.example"},
                json={"email": "user@example.test", "password": "valid-password"},
            )
        self.assertEqual(response.status_code, 403)
        authenticate.assert_not_awaited()

    def test_authenticated_cookie_is_used_without_exposing_bearer_to_javascript(self):
        with (
            patch.object(api_router, "get_current_user_id", new=AsyncMock(return_value=42)),
            patch.object(api_router, "get_me", new=AsyncMock(return_value={
                "user": {"id": "42", "email": "user@example.test", "name": "User"},
            })),
        ):
            response = self.client.get(
                "/api/v1/web/me",
                cookies={"bymevpn_web_access": "opaque-access-value"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["user"]["id"], "42")

    def test_telegram_qr_contains_real_bot_login_link(self):
        with patch.object(api_router, "require_auth_quota", new=AsyncMock(return_value=None)):
            response = self.client.post(
                "/api/v1/web/auth/telegram/qr",
                headers={"Origin": "https://cabinet.example.test"},
                json={"token": "auth_" + "A" * 43},
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn("<svg", response.json()["qr_svg"])

    def test_telegram_qr_rejects_non_session_tokens(self):
        with patch.object(api_router, "require_auth_quota", new=AsyncMock(return_value=None)):
            response = self.client.post(
                "/api/v1/web/auth/telegram/qr",
                headers={"Origin": "https://cabinet.example.test"},
                json={"token": "not-a-session"},
            )
        self.assertEqual(response.status_code, 422)

    def test_telegram_polling_uses_post_and_sets_browser_cookies(self):
        result = api_router.TelegramCheckResponse(
            status="authenticated",
            access_token="telegram-access",
            refresh_token="telegram-refresh",
        )
        with patch.object(api_router, "check_telegram_session_body", new=AsyncMock(return_value=result)):
            response = self.client.post(
                "/api/v1/web/auth/telegram/check-session",
                headers={"Origin": "https://cabinet.example.test"},
                json={"token": "auth_one_time_state"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "authenticated"})
        cookies = response.headers.get_list("set-cookie")
        self.assertEqual(len(cookies), 2)
        self.assertTrue(any("bymevpn_web_access=telegram-access" in c for c in cookies))
        self.assertTrue(any("bymevpn_web_refresh=telegram-refresh" in c for c in cookies))

    def test_refresh_rotates_cookies_and_does_not_return_tokens(self):
        refresh = AsyncMock(return_value={
            "access_token": "rotated-access",
            "refresh_token": "rotated-refresh",
        })
        with patch.object(api_router, "refresh_token", new=refresh):
            response = self.client.post(
                "/api/v1/web/auth/refresh",
                headers={"Origin": "https://cabinet.example.test"},
                cookies={"bymevpn_web_refresh": "rf2_previous"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})
        refresh.assert_awaited_once()
        cookies = response.headers.get_list("set-cookie")
        self.assertEqual(len(cookies), 2)
        self.assertTrue(any("bymevpn_web_access=rotated-access" in c for c in cookies))
        self.assertTrue(any("bymevpn_web_refresh=rotated-refresh" in c for c in cookies))

    def test_invalid_refresh_clears_both_browser_cookies(self):
        from fastapi import HTTPException

        refresh = AsyncMock(side_effect=HTTPException(status_code=401, detail="expired"))
        with patch.object(api_router, "refresh_token", new=refresh):
            response = self.client.post(
                "/api/v1/web/auth/refresh",
                headers={"Origin": "https://cabinet.example.test"},
                cookies={"bymevpn_web_refresh": "rf2_invalid"},
            )
        self.assertEqual(response.status_code, 401)
        cookies = response.headers.get_list("set-cookie")
        self.assertEqual(len(cookies), 2)
        self.assertTrue(all("Max-Age=0" in cookie for cookie in cookies))

    def test_malformed_refresh_response_clears_cookies_without_exception(self):
        with patch.object(api_router, "refresh_token", new=AsyncMock(return_value={})):
            response = self.client.post(
                "/api/v1/web/auth/refresh",
                headers={"Origin": "https://cabinet.example.test"},
                cookies={"bymevpn_web_refresh": "rf2_previous"},
            )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(len(response.headers.get_list("set-cookie")), 2)

    def test_missing_refresh_clears_browser_cookies(self):
        response = self.client.post(
            "/api/v1/web/auth/refresh",
            headers={"Origin": "https://cabinet.example.test"},
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(len(response.headers.get_list("set-cookie")), 2)

    def test_initial_quote_defaults_to_two_devices_and_server_price(self):
        catalog = {
            "plans": [{
                "code": "1m",
                "name": "1 месяц",
                "price_rub": 89,
                "days": 30,
                "devices": 2,
                "discount_percent": 0,
            }],
        }
        with patch.object(api_router, "get_plans", new=AsyncMock(return_value=catalog)) as get_plans:
            response = self.client.post(
                "/api/v1/web/quote",
                json={"code": "month", "devices": None},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["rub"], 89)
        self.assertEqual(response.json()["devices"]["value"], 2)
        get_plans.assert_awaited_once_with(2)

    def test_missing_session_is_rejected(self):
        response = self.client.get("/api/v1/web/me")
        self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()
