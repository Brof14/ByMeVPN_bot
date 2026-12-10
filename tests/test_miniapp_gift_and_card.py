"""Mini App product tests: paid gifts, saved-card replacement and device bans.

Every test uses a temporary SQLite database and provider stubs. No real
payment, card or panel data is touched.
"""
import os
import secrets
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiosqlite

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

os.environ.setdefault("DB_FILE", "/tmp/test_miniapp_gift_card.db")
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))

import database
import miniapp_cards
import miniapp_gifts
from fastapi import HTTPException
from starlette.requests import Request

import api_router


def _request(with_bot: bool = False) -> Request:
    scope = {
        "type": "http", "http_version": "1.1", "method": "GET",
        "scheme": "https", "path": "/api/v1/miniapp/gift/redeem",
        "raw_path": b"/api/v1/miniapp/gift/redeem", "query_string": b"",
        "headers": [], "client": ("127.0.0.1", 1234), "server": ("test.invalid", 443),
    }
    if with_bot:
        scope["app"] = SimpleNamespace(state=SimpleNamespace(bot=MagicMock()))
    return Request(scope)


class _MiniAppProductTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = await aiosqlite.connect(":memory:")
        await miniapp_gifts.ensure_miniapp_gift_schema(self.db)
        await miniapp_cards.ensure_miniapp_card_schema(self.db)
        patcher = patch.object(database, "get_db", new=AsyncMock(return_value=self.db))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.db.close)

    async def _paid_gift(self, buyer: int = 100, code: str = "ABCDE-12345"):
        await miniapp_gifts.create_gift_order(buyer, "6m", 6, 240, 2, 552, code)
        await miniapp_gifts.mark_gift_paid("invoice-" + code, code)
        return code


class TestMiniAppGiftCheckout(_MiniAppProductTestCase):
    async def test_checkout_is_disabled_without_the_payment_guard(self):
        payload = api_router.MiniAppGiftCheckoutRequest(plan_code="6m")
        with patch.dict(os.environ, {"MOBILE_V2_WEBHOOK_GUARD_ENABLED": "0"}):
            with self.assertRaises(HTTPException) as ctx:
                await api_router.miniapp_gift_checkout(payload, 100)
        self.assertEqual(ctx.exception.status_code, 503)

    async def test_checkout_creates_a_real_provider_invoice_and_an_order(self):
        payload = api_router.MiniAppGiftCheckoutRequest(plan_code="6m")
        created = {
            "payment_url": "https://yookassa.test/pay",
            "payment_id": "pay-gift-1",
            "status": "pending",
        }
        with (
            patch.dict(os.environ, {"MOBILE_V2_WEBHOOK_GUARD_ENABLED": "1"}),
            patch("payments.create_yookassa_payment", new=AsyncMock(return_value=created)) as create,
            patch("miniapp_gifts.attach_gift_invoice", new=AsyncMock()) as attach,
        ):
            result = await api_router.miniapp_gift_checkout(payload, 100)
        self.assertEqual(result["invoice_id"], "pay-gift-1")
        self.assertTrue(result["code"])
        self.assertEqual(result["days"], 240)
        self.assertEqual(result["amount_rub"], 552)
        self.assertEqual(create.await_args.kwargs["extra_metadata"]["purpose"], "gift")
        attach.assert_awaited_once()

    async def test_unknown_gift_period_is_rejected(self):
        payload = api_router.MiniAppGiftCheckoutRequest(plan_code="99m")
        with patch.dict(os.environ, {"MOBILE_V2_WEBHOOK_GUARD_ENABLED": "1"}):
            with self.assertRaises(HTTPException) as ctx:
                await api_router.miniapp_gift_checkout(payload, 100)
        self.assertEqual(ctx.exception.status_code, 400)


class TestMiniAppGiftConfirmation(_MiniAppProductTestCase):
    async def test_code_stays_unusable_until_the_provider_confirms_the_invoice(self):
        code = "AAAAA-BBBBB"
        await miniapp_gifts.create_gift_order(100, "6m", 6, 240, 2, 552, code)
        await miniapp_gifts.attach_gift_invoice(code, "inv-1")
        payload = api_router.MiniAppGiftInvoiceRequest(invoice_id="inv-1")
        with patch("payments.get_yookassa_payment_status", new=AsyncMock(return_value="pending")):
            result = await api_router.miniapp_gift_check(payload, 100)
        self.assertEqual(result["status"], "processing")
        gift = await miniapp_gifts.get_gift_by_code(code)
        self.assertEqual(gift["status"], "pending")

    async def test_provider_success_marks_the_gift_as_paid(self):
        code = "CCCCC-DDDDD"
        await miniapp_gifts.create_gift_order(100, "6m", 6, 240, 2, 552, code)
        await miniapp_gifts.attach_gift_invoice(code, "inv-2")
        payload = api_router.MiniAppGiftInvoiceRequest(invoice_id="inv-2")
        with patch("payments.get_yookassa_payment_status", new=AsyncMock(return_value="succeeded")):
            result = await api_router.miniapp_gift_check(payload, 100)
        self.assertEqual(result["status"], "paid")
        gift = await miniapp_gifts.get_gift_by_code(code)
        self.assertEqual(gift["status"], "paid")

    async def test_invoice_of_another_account_is_not_visible(self):
        await miniapp_gifts.create_gift_order(100, "6m", 6, 240, 2, 552, "EEEEE-FFFFF")
        await miniapp_gifts.attach_gift_invoice("EEEEE-FFFFF", "inv-3")
        payload = api_router.MiniAppGiftInvoiceRequest(invoice_id="inv-3")
        with self.assertRaises(HTTPException) as ctx:
            await api_router.miniapp_gift_check(payload, 999)
        self.assertEqual(ctx.exception.status_code, 404)


class TestMiniAppGiftRedeem(_MiniAppProductTestCase):
    async def test_unpaid_gift_cannot_be_redeemed(self):
        code = "GGGGG-HHHHH"
        await miniapp_gifts.create_gift_order(100, "6m", 6, 240, 2, 552, code)
        payload = api_router.MiniAppGiftRedeemRequest(code=code)
        with self.assertRaises(HTTPException) as ctx:
            await api_router.miniapp_gift_redeem(payload, _request(with_bot=True), 200)
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_buyer_cannot_redeem_their_own_gift(self):
        code = await self._paid_gift(buyer=100)
        payload = api_router.MiniAppGiftRedeemRequest(code=code)
        with self.assertRaises(HTTPException) as ctx:
            await api_router.miniapp_gift_redeem(payload, _request(with_bot=True), 100)
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_paid_gift_grants_the_paid_days_once(self):
        code = await self._paid_gift(buyer=100)
        payload = api_router.MiniAppGiftRedeemRequest(code=code.lower())
        with patch("subscription.deliver_key", new=AsyncMock(return_value=True)) as deliver:
            result = await api_router.miniapp_gift_redeem(payload, _request(with_bot=True), 200)
        self.assertEqual(result["status"], "redeemed")
        self.assertEqual(result["days"], 240)
        self.assertEqual(deliver.await_args.kwargs["days"], 240)
        self.assertEqual(deliver.await_args.kwargs["user_id"], 200)
        gift = await miniapp_gifts.get_gift_by_code(code)
        self.assertEqual(gift["status"], "redeemed")
        self.assertEqual(gift["redeemed_by"], 200)

        with self.assertRaises(HTTPException) as ctx:
            await api_router.miniapp_gift_redeem(payload, _request(with_bot=True), 300)
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_failed_provisioning_releases_the_claim(self):
        code = await self._paid_gift(buyer=100)
        payload = api_router.MiniAppGiftRedeemRequest(code=code)
        with patch("subscription.deliver_key", new=AsyncMock(return_value=False)):
            with self.assertRaises(HTTPException) as ctx:
                await api_router.miniapp_gift_redeem(payload, _request(with_bot=True), 200)
        self.assertEqual(ctx.exception.status_code, 503)
        gift = await miniapp_gifts.get_gift_by_code(code)
        self.assertEqual(gift["status"], "paid")
        self.assertIsNone(gift["redeemed_by"])


class TestMiniAppSavedCard(_MiniAppProductTestCase):
    async def test_link_creates_an_idempotent_provider_request(self):
        payload = api_router.MiniAppCardLinkRequest(request_id="card-request-0001")
        created = {
            "payment_url": "https://yookassa.test/card",
            "payment_id": "pay-card-1",
            "status": "pending",
            "recurring_requested": True,
        }
        with (
            patch.dict(os.environ, {"MOBILE_V2_WEBHOOK_GUARD_ENABLED": "1"}),
            patch("payments.create_yookassa_payment", new=AsyncMock(return_value=created)) as create,
        ):
            result = await api_router.miniapp_payment_method_link(payload, 100)
        self.assertEqual(result["invoice_id"], "pay-card-1")
        self.assertTrue(create.await_args.kwargs["save_payment_method"])
        self.assertEqual(create.await_args.kwargs["extra_metadata"]["purpose"], "card_verify")

    async def test_link_is_refused_when_the_shop_cannot_store_a_card(self):
        payload = api_router.MiniAppCardLinkRequest(request_id="card-request-0002")
        created = {
            "payment_url": "https://yookassa.test/card",
            "payment_id": "pay-card-2",
            "status": "pending",
            "recurring_requested": False,
        }
        with (
            patch.dict(os.environ, {"MOBILE_V2_WEBHOOK_GUARD_ENABLED": "1"}),
            patch("payments.create_yookassa_payment", new=AsyncMock(return_value=created)),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await api_router.miniapp_payment_method_link(payload, 100)
        self.assertEqual(ctx.exception.status_code, 503)

    async def test_check_only_accepts_an_invoice_of_the_same_account(self):
        await miniapp_cards.reserve_card_link(100, "card-request-0003", 10)
        await miniapp_cards.attach_card_invoice(100, "card-request-0003", "pay-card-3", "https://yookassa.test/card")
        payload = api_router.MiniAppGiftInvoiceRequest(invoice_id="pay-card-3")
        with self.assertRaises(HTTPException) as ctx:
            await api_router.miniapp_payment_method_link_check(payload, 999)
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_verified_invoice_stores_the_card_and_refunds_the_hold(self):
        await miniapp_cards.reserve_card_link(100, "card-request-0004", 10)
        await miniapp_cards.attach_card_invoice(100, "card-request-0004", "pay-card-4", "https://yookassa.test/card")
        await database.get_db()  # ensure the patched connection is used
        with (
            patch("miniapp_gifts.replace_auto_renew_payment_method", new=AsyncMock(return_value=True)) as replace,
            patch("payments.refund_yookassa_payment", new=AsyncMock(return_value={"id": "refund-1"})) as refund,
        ):
            payment = {
                "id": "pay-card-4",
                "status": "succeeded",
                "payment_method": {"id": "pm-1", "saved": True, "title": "Visa 4242", "type": "bank_card"},
                "metadata": {"user_id": "100", "purpose": "card_verify", "card_verify_amount_rub": "10"},
            }
            stored = await miniapp_cards.fulfil_card_verification(payment)
        self.assertTrue(stored)
        replace.assert_awaited_once()
        refund.assert_awaited_once_with("pay-card-4", 10)


class TestMiniAppDeviceBlocking(_MiniAppProductTestCase):
    async def test_block_bans_the_fingerprint_and_removes_the_panel_device(self):
        payload = api_router.MiniAppDeviceBlockRequest(device_id="1845")
        devices = {
            "devices": [
                {"id": 1844, "model": "DESKTOP", "fingerprint": "fp-desktop"},
                {"id": 1845, "model": "Xiaomi RedmiBook 15", "fingerprint": "fp-xiaomi"},
            ],
            "limit_hwid": 2,
        }
        with (
            patch("xui_client.get_xui_devices", new=AsyncMock(return_value=devices)),
            patch("xui_client.delete_xui_hwid_device", new=AsyncMock(return_value=True)) as remove,
        ):
            result = await api_router.miniapp_block_device(payload, 100)
        self.assertEqual(result["status"], "blocked")
        remove.assert_awaited_once()
        self.assertTrue(await miniapp_gifts.is_device_blocked(100, "fp-xiaomi"))
        self.assertFalse(await miniapp_gifts.is_device_blocked(100, "fp-desktop"))
        self.assertTrue(await miniapp_gifts.is_fingerprint_blocked_any("fp-xiaomi"))

    async def test_block_refuses_a_device_that_belongs_to_someone_else(self):
        payload = api_router.MiniAppDeviceBlockRequest(device_id="9999")
        devices = {"devices": [{"id": 1845, "model": "Xiaomi", "fingerprint": "fp-xiaomi"}], "limit_hwid": 2}
        with patch("xui_client.get_xui_devices", new=AsyncMock(return_value=devices)):
            with self.assertRaises(HTTPException) as ctx:
                await api_router.miniapp_block_device(payload, 100)
        self.assertEqual(ctx.exception.status_code, 404)


class TestMiniAppGiftSchemaOnDemand(unittest.IsolatedAsyncioTestCase):
    async def test_empty_gift_list_and_lookup_create_the_schema(self):
        db = await aiosqlite.connect(":memory:")
        self.addCleanup(db.close)
        with patch.object(database, "get_db", new=AsyncMock(return_value=db)):
            self.assertEqual(await miniapp_gifts.list_gift_orders(100), [])
            self.assertIsNone(await miniapp_gifts.get_gift_by_code("ABCDE-12345"))
            self.assertIsNone(await miniapp_gifts.get_gift_by_invoice("missing-invoice"))
        cursor = await db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='miniapp_gift_orders'"
        )
        self.assertIsNotNone(await cursor.fetchone())


class TestMiniAppGiftWebhookBranch(unittest.IsolatedAsyncioTestCase):
    async def test_gift_invoice_is_confirmed_and_the_buyer_is_notified(self):
        db = await aiosqlite.connect(":memory:")
        await miniapp_gifts.ensure_miniapp_gift_schema(db)
        patcher = patch.object(database, "get_db", new=AsyncMock(return_value=db))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(db.close)
        await miniapp_gifts.create_gift_order(100, "6m", 6, 240, 2, 552, "JJJJJ-KKKKK")
        await miniapp_gifts.attach_gift_invoice("JJJJJ-KKKKK", "pay-gift-9")
        bot = MagicMock()
        bot.send_message = AsyncMock()
        from webhook import _process_miniapp_gift_payment

        payment = {
            "id": "pay-gift-9",
            "status": "succeeded",
            "amount": {"value": "552.00", "currency": "RUB"},
            "metadata": {
                "service": "bymevpn", "user_id": "100", "days": "240", "devices": "2",
                "months": "6", "amount_rub": "552", "purpose": "gift",
            },
        }
        with patch("database.record_payment_idempotent", new=AsyncMock(return_value=(True, 1))):
            await _process_miniapp_gift_payment(bot, "pay-gift-9", payment)
        gift = await miniapp_gifts.get_gift_by_code("JJJJJ-KKKKK")
        self.assertEqual(gift["status"], "paid")
        self.assertTrue(bot.send_message.await_count >= 1)

    async def test_tampered_amount_never_marks_the_gift_as_paid(self):
        db = await aiosqlite.connect(":memory:")
        await miniapp_gifts.ensure_miniapp_gift_schema(db)
        patcher = patch.object(database, "get_db", new=AsyncMock(return_value=db))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(db.close)
        await miniapp_gifts.create_gift_order(100, "6m", 6, 240, 2, 552, "LLLLL-MMMMM")
        await miniapp_gifts.attach_gift_invoice("LLLLL-MMMMM", "pay-gift-10")
        bot = MagicMock()
        bot.send_message = AsyncMock()
        from webhook import _process_miniapp_gift_payment

        payment = {
            "id": "pay-gift-10",
            "status": "succeeded",
            # A one-ruble invoice cannot pay a 552-ruble gift.
            "amount": {"value": "1.00", "currency": "RUB"},
            "metadata": {"purpose": "gift", "gift_code": "LLLLL-MMMMM"},
        }
        with patch("database.record_payment_idempotent", new=AsyncMock()) as ledger:
            await _process_miniapp_gift_payment(bot, "pay-gift-10", payment)
        gift = await miniapp_gifts.get_gift_by_code("LLLLL-MMMMM")
        self.assertEqual(gift["status"], "pending")
        ledger.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
