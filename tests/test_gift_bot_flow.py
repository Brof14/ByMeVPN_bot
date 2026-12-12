"""Regression tests for the non-Mini-App Telegram gift flow."""
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


def callbacks(markup):
    return [
        button.callback_data
        for row in markup.inline_keyboard
        for button in row
        if button.callback_data is not None
    ]


class GiftBotFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_gift_catalog_uses_existing_two_device_tariff_prices(self):
        from handlers.gifts import cb_gift_buy

        callback = SimpleNamespace(from_user=SimpleNamespace(id=100))
        with (
            patch.dict(os.environ, {"MOBILE_V2_WEBHOOK_GUARD_ENABLED": "1"}),
            patch("handlers.gifts.safe_answer", new=AsyncMock()),
            patch(
                "handlers.gifts.get_price_for_months",
                side_effect=[(89, 30), (221, 125), (421, 250), (789, 500)],
            ),
            patch("handlers.gifts.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_gift_buy(callback, object())

        text = send.await_args.args[2]
        keyboard = send.await_args.args[3]
        self.assertIn("до 2 устройств", text)
        self.assertIn("без автопродления", text)
        self.assertEqual(
            callbacks(keyboard),
            ["gift_period:1", "gift_period:3", "gift_period:6", "gift_period:12", "gift_hub"],
        )
        self.assertEqual(keyboard.inline_keyboard[0][0].text, "1 месяц · 89 ₽")
        self.assertEqual(keyboard.inline_keyboard[1][0].text, "3 месяца · 221 ₽")

    async def test_gift_checkout_uses_existing_price_and_disables_recurring_billing(self):
        from handlers.gifts import cb_gift_pay

        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=321),
            data="gift_pay:3",
        )
        state = SimpleNamespace(
            get_data=AsyncMock(return_value={"gift_months": 3}),
            update_data=AsyncMock(),
        )
        with (
            patch.dict(os.environ, {"MOBILE_V2_WEBHOOK_GUARD_ENABLED": "1"}),
            patch("handlers.gifts.safe_answer", new=AsyncMock()),
            patch("handlers.gifts.get_price_for_months", return_value=(221, 125)),
            patch("miniapp_gifts.new_gift_code", return_value="ABCDE-FGHJK"),
            patch("miniapp_gifts.create_gift_order", new=AsyncMock()) as create_order,
            patch("miniapp_gifts.attach_gift_invoice", new=AsyncMock()) as attach_invoice,
            patch("payments.create_yookassa_payment", new=AsyncMock(return_value={
                "payment_url": "https://yookassa.ru/pay/123",
                "payment_id": "invoice-123",
            })) as create_payment,
            patch("handlers.gifts.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_gift_pay(callback, object(), state)

        create_order.assert_awaited_once_with(
            user_id=321,
            plan_code="3m",
            months=3,
            days=125,
            devices=2,
            amount_rub=221,
            code="ABCDE-FGHJK",
            design="largo",
            message="",
        )
        payment_args = create_payment.await_args.kwargs
        self.assertEqual(payment_args["amount_rub"], 221)
        self.assertFalse(payment_args["save_payment_method"])
        self.assertEqual(payment_args["extra_metadata"]["purpose"], "gift")
        self.assertEqual(payment_args["extra_metadata"]["app_payment"], "1")
        self.assertEqual(payment_args["extra_metadata"]["plan_code"], "3m_d2")
        attach_invoice.assert_awaited_once_with("ABCDE-FGHJK", "invoice-123")
        self.assertIn("gift_payment_url", state.update_data.await_args.kwargs)
        self.assertIn("без автопродления", send.await_args.args[2])
        self.assertEqual(send.await_args.args[3].inline_keyboard[0][0].url, "https://yookassa.ru/pay/123")

    async def test_duplicate_gift_checkout_reuses_existing_invoice(self):
        from handlers.gifts import cb_gift_pay

        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=321),
            data="gift_pay:3",
        )
        state = SimpleNamespace(
            get_data=AsyncMock(return_value={
                "gift_months": 3,
                "gift_payment_url": "https://yookassa.ru/pay/existing",
                "gift_created_at": 1000,
            }),
            update_data=AsyncMock(),
        )
        with (
            patch.dict(os.environ, {"MOBILE_V2_WEBHOOK_GUARD_ENABLED": "1"}),
            patch("handlers.gifts.safe_answer", new=AsyncMock()),
            patch("handlers.gifts.time.time", return_value=1001),
            patch("handlers.gifts.get_price_for_months", return_value=(221, 125)),
            patch("handlers.gifts.send_with_photo", new=AsyncMock()) as send,
            patch("miniapp_gifts.create_gift_order", new=AsyncMock()) as create_order,
        ):
            await cb_gift_pay(callback, object(), state)

        create_order.assert_not_awaited()
        self.assertEqual(send.await_args.args[3].inline_keyboard[0][0].url, "https://yookassa.ru/pay/existing")

    async def test_redeeming_own_gift_is_rejected(self):
        from handlers.gifts import msg_gift_redeem

        message = SimpleNamespace(
            text="ABCDE-FGHJK",
            from_user=SimpleNamespace(id=321),
            chat=SimpleNamespace(id=321),
            answer=AsyncMock(),
        )
        state = SimpleNamespace(clear=AsyncMock())
        with (
            patch("miniapp_gifts.get_gift_by_code", new=AsyncMock(return_value={
                "status": "paid",
                "buyer_user_id": 321,
                "redeemed_by": None,
                "days": 125,
                "devices": 2,
            })),
            patch("handlers.gifts.get_user_keys", new=AsyncMock()) as get_keys,
            patch("handlers.gifts.deliver_key", new=AsyncMock()) as deliver,
        ):
            await msg_gift_redeem(message, object(), state)

        get_keys.assert_not_awaited()
        deliver.assert_not_awaited()
        state.clear.assert_awaited_once()
        self.assertIn("купили сами", message.answer.await_args.args[0])

    async def test_gift_redemption_is_idempotent_and_preserves_higher_device_limit(self):
        from handlers.gifts import msg_gift_redeem

        message = SimpleNamespace(
            text="ABCDE-FGHJK",
            from_user=SimpleNamespace(id=456),
            chat=SimpleNamespace(id=456),
            answer=AsyncMock(),
        )
        state = SimpleNamespace(clear=AsyncMock())
        with (
            patch("handlers.gifts.time.time", return_value=1_800_000_000),
            patch("miniapp_gifts.get_gift_by_code", new=AsyncMock(return_value={
                "status": "redeemed",
                "buyer_user_id": 123,
                "redeemed_by": 456,
                "days": 125,
                "devices": 2,
            })),
            patch("handlers.gifts.get_user_keys", new=AsyncMock(return_value=[{
                "id": 9,
                "expiry": 1_900_000_000,
                "limit_ip": 10,
            }])),
            patch("handlers.gifts.deliver_key", new=AsyncMock(return_value=True)) as deliver,
        ):
            await msg_gift_redeem(message, object(), state)

        kwargs = deliver.await_args.kwargs
        self.assertEqual(kwargs["limit_ip"], 10)
        self.assertEqual(kwargs["method"], "gift")
        self.assertEqual(kwargs["payload"], "gift:ABCDE-FGHJK")
        self.assertTrue(kwargs["is_paid"])
        self.assertEqual(kwargs["amount"], 0)
        self.assertTrue(kwargs["skip_referral_bonus"])
        state.clear.assert_awaited_once()
        message.answer.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
