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

    def test_login_requests_email_code_without_creating_a_session(self):
        accepted = {"status": "accepted", "expires_in": 600}
        with patch.object(api_router, "request_email_login_code", new=AsyncMock(return_value=accepted)) as request_code:
            response = self.client.post(
                "/api/v1/web/auth/login",
                headers={"Origin": "https://cabinet.example.test"},
                json={"email": "user@example.test"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), accepted)
        self.assertEqual(response.headers.get_list("set-cookie"), [])
        request_code.assert_awaited_once()

    def test_cross_origin_login_is_rejected_before_email_code_send(self):
        request_code = AsyncMock(return_value={"status": "accepted"})
        with patch.object(api_router, "request_email_login_code", new=request_code):
            response = self.client.post(
                "/api/v1/web/auth/login",
                headers={"Origin": "https://attacker.example"},
                json={"email": "user@example.test"},
            )
        self.assertEqual(response.status_code, 403)
        request_code.assert_not_awaited()

    def test_verified_email_code_sets_secure_httponly_cookies(self):
        result = {
            "access": "opaque-access-value",
            "refresh": "opaque-refresh-value",
            "user": {"id": "42", "email": "user@example.test"},
            "subscription": {"status": "active"},
        }
        with patch.object(api_router, "verify_email_login_code", new=AsyncMock(return_value=result)):
            response = self.client.post(
                "/api/v1/web/auth/email/verify-code",
                headers={"Origin": "https://cabinet.example.test"},
                json={"email": "user@example.test", "code": "012345"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("access", response.json())
        self.assertNotIn("refresh", response.json())
        self.assertEqual(response.json()["user"]["id"], "42")
        cookies = response.headers.get_list("set-cookie")
        self.assertEqual(len(cookies), 2)
        for cookie in cookies:
            self.assertIn("HttpOnly", cookie)
            self.assertIn("Secure", cookie)
            self.assertIn("SameSite=lax", cookie)
            self.assertIn("Path=/api/v1/web", cookie)
        self.assertTrue(any(cookie.startswith("bymevpn_web_access=") for cookie in cookies))
        self.assertTrue(any(cookie.startswith("bymevpn_web_refresh=") for cookie in cookies))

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


class WebPortalGiftTests(unittest.TestCase):
    """Paid gifts use the same server-priced YooKassa flow as the bot."""

    CATALOG = {
        "plans": [{
            "code": "3m",
            "name": "4 месяца (3+1)",
            "price_rub": 359,
            "days": 120,
            "devices": 2,
            "discount_percent": 10,
        }],
    }

    def setUp(self):
        app = FastAPI()
        app.include_router(web_portal_api.router, prefix="/api/v1")
        app.dependency_overrides[web_portal_api.get_web_user_id] = lambda: 42
        self.client = TestClient(app, base_url="https://cabinet.example.test")

    def test_gift_quote_uses_two_device_price(self):
        with patch.object(api_router, "get_plans", new=AsyncMock(return_value=self.CATALOG)) as get_plans:
            response = self.client.post(
                "/api/v1/web/quote",
                json={"code": "gift:m3", "devices": None},
            )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["rub"], 359)
        self.assertIsNone(body["devices"])
        self.assertTrue(body["methods"]["yookassa"])
        self.assertFalse(body["methods"]["crypto"])
        get_plans.assert_awaited_once_with(2)

    def test_unknown_gift_period_is_rejected(self):
        response = self.client.post(
            "/api/v1/web/quote",
            json={"code": "gift:2y", "devices": None},
        )
        self.assertEqual(response.status_code, 400)

    def test_gift_checkout_creates_yookassa_invoice_with_personalisation(self):
        create_order = AsyncMock()
        attach = AsyncMock()
        provider = AsyncMock(return_value={
            "payment_url": "https://pay.example.test/invoice",
            "payment_id": "pay-gift-1",
        })
        with (
            patch.dict(os.environ, {"MOBILE_V2_WEBHOOK_GUARD_ENABLED": "1"}),
            patch.object(api_router, "get_plans", new=AsyncMock(return_value=self.CATALOG)),
            patch("miniapp_gifts.new_gift_code", return_value="ABCDE-12345"),
            patch("miniapp_gifts.create_gift_order", new=create_order),
            patch("miniapp_gifts.attach_gift_invoice", new=attach),
            patch("payments.create_yookassa_payment", new=provider),
            patch.object(web_portal_api, "_site_url", return_value="https://site.test/my/gifts?paid=1"),
        ):
            response = self.client.post(
                "/api/v1/web/payment/create",
                headers={"Origin": "https://cabinet.example.test"},
                json={
                    "code": "gift:m3",
                    "provider": "yookassa",
                    "design": "birthday",
                    "message": "  С днём рождения  ",
                    "request_id": "web_gift_request",
                },
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["payment_url"], "https://pay.example.test/invoice")
        self.assertEqual(body["invoice_id"], "pay-gift-1")
        self.assertEqual(body["code"], "ABCDE-12345")
        self.assertEqual(body["amount_rub"], 359)
        self.assertEqual(body["days"], 120)
        self.assertEqual(create_order.await_args.args[:8], (
            42, "3m", 3, 120, 2, 359, "ABCDE-12345", "birthday",
        ))
        self.assertEqual(create_order.await_args.args[8], "С днём рождения")
        attach.assert_awaited_once_with("ABCDE-12345", "pay-gift-1")
        provider.assert_awaited_once()
        self.assertEqual(provider.await_args.kwargs["return_url"], "https://site.test/my/gifts?paid=1")
        self.assertEqual(provider.await_args.kwargs["extra_metadata"]["purpose"], "gift")
        self.assertEqual(provider.await_args.kwargs["extra_metadata"]["gift_code"], "ABCDE-12345")

    def test_regular_checkout_returns_the_cabinet_after_payment(self):
        create = AsyncMock(return_value={
            "payment_url": "https://pay.example.test/plan",
            "invoice_id": "pay-plan-1",
            "provider": "yookassa",
        })
        with (
            patch.object(api_router, "api_create_payment", new=create),
            patch.object(web_portal_api, "_site_url", return_value="https://site.test/my/pay?paid=1"),
        ):
            response = self.client.post(
                "/api/v1/web/payment/create",
                headers={"Origin": "https://cabinet.example.test"},
                json={"code": "m3", "devices": 5, "provider": "yookassa", "request_id": "web_plan_request"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["payment_url"], "https://pay.example.test/plan")
        self.assertEqual(create.await_args.args[0].plan_code, "3m_d5")
        self.assertEqual(create.await_args.kwargs["return_url"], "https://site.test/my/pay?paid=1")

    def test_gift_checkout_is_disabled_without_the_payment_guard(self):
        with (
            patch.dict(os.environ, {"MOBILE_V2_WEBHOOK_GUARD_ENABLED": "0"}),
            patch.object(api_router, "get_plans", new=AsyncMock(return_value=self.CATALOG)),
            patch("payments.create_yookassa_payment", new=AsyncMock()) as provider,
        ):
            response = self.client.post(
                "/api/v1/web/payment/create",
                headers={"Origin": "https://cabinet.example.test"},
                json={"code": "gift:m3", "provider": "yookassa", "request_id": "web_gift_request"},
            )
        self.assertEqual(response.status_code, 503)
        provider.assert_not_awaited()

    def test_gift_list_maps_provider_status_and_keeps_owner_link(self):
        orders = [
            {
                "code": "ABCDE-12345", "plan_code": "3m", "design": "birthday",
                "message": "С праздником", "status": "paid", "days": 120, "created_at": 1,
            },
            {
                "code": "FGHIJ-67890", "plan_code": "1m", "design": "largo",
                "message": "", "status": "pending", "days": 30, "created_at": 2,
            },
        ]
        with (
            patch.object(api_router, "get_plans", new=AsyncMock(return_value=self.CATALOG)),
            patch("miniapp_gifts.list_gift_orders", new=AsyncMock(return_value=orders)),
            patch.object(web_portal_api, "_site_url", side_effect=lambda path: f"https://site.test{path}"),
        ):
            response = self.client.get("/api/v1/web/gifts")
        self.assertEqual(response.status_code, 200)
        gifts = response.json()["gifts"]
        self.assertEqual(gifts[0]["status"], "active")
        self.assertEqual(gifts[1]["status"], "pending")
        self.assertEqual(gifts[0]["title"], "4 месяца (3+1)")
        self.assertEqual(gifts[0]["link"], "https://site.test/my/gift#ABCDE-12345")

    def test_gift_detail_reports_owner_and_redeemed_state(self):
        gift = {
            "code": "ABCDE-12345", "buyer_user_id": 42, "plan_code": "3m",
            "design": "thanks", "message": "Спасибо", "status": "paid", "days": 120,
        }
        with (
            patch.object(api_router, "get_plans", new=AsyncMock(return_value=self.CATALOG)),
            patch("miniapp_gifts.get_gift_by_code", new=AsyncMock(return_value=gift)),
        ):
            response = self.client.get("/api/v1/web/gift/ABCDE-12345")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["mine"])
        self.assertEqual(body["status"], "active")
        self.assertEqual(body["design"], "thanks")

    def test_gift_detail_hides_unknown_codes(self):
        with patch("miniapp_gifts.get_gift_by_code", new=AsyncMock(return_value=None)):
            response = self.client.get("/api/v1/web/gift/ZZZZZ-ZZZZZ")
        self.assertEqual(response.status_code, 404)

    def test_gift_redeem_requires_same_origin_and_delegates_to_core(self):
        redeem = AsyncMock(return_value={"status": "redeemed", "days": 120})
        with patch.object(api_router, "miniapp_gift_redeem", new=redeem):
            response = self.client.post(
                "/api/v1/web/gift/ABCDE-12345/redeem",
                headers={"Origin": "https://cabinet.example.test"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "redeemed")
        args = redeem.await_args.args
        self.assertEqual(args[0].code, "ABCDE-12345")
        self.assertEqual(args[2], 42)

    def test_gift_redeem_rejects_cross_origin(self):
        redeem = AsyncMock()
        with patch.object(api_router, "miniapp_gift_redeem", new=redeem):
            response = self.client.post(
                "/api/v1/web/gift/ABCDE-12345/redeem",
                headers={"Origin": "https://attacker.example"},
            )
        self.assertEqual(response.status_code, 403)
        redeem.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
