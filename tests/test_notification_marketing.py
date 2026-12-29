"""Customer-facing expiry and promotional notification checks."""
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from notifications import _send_urgent_notification, _send_warning_notification, _send_autorenew_upcoming, _checkout_recovery_pass


class TestNotificationMarketing(unittest.IsolatedAsyncioTestCase):
    async def test_checkout_recovery_is_one_clear_message_with_opt_out(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        item = {"user_id": 990, "months": 3, "devices": 5, "updated_at": 12345}
        with (
            patch("database.get_due_checkout_recovery_candidates", new=AsyncMock(return_value=[item])),
            patch("database.claim_checkout_recovery_delivery", new=AsyncMock(return_value=True)),
            patch("database.finish_checkout_recovery_delivery", new=AsyncMock()) as finish,
            patch("notifications.is_promotional_opted_out", new=AsyncMock(return_value=False)),
        ):
            self.assertEqual(await _checkout_recovery_pass(bot), 1)
        message = bot.send_message.await_args.args[1]
        self.assertIn("Оплата не завершена", message)
        self.assertIn("Вернитесь к оформлению", message)
        self.assertIn("Если вы уже оплатили заказ, повторно оформлять его не нужно", message)
        buttons = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(buttons[0][0].callback_data, "checkout_resume")
        self.assertEqual(buttons[1][0].callback_data, "marketing_optout")
        finish.assert_awaited_once_with(990, 12345, "sent")

    async def test_checkout_recovery_respects_promotional_opt_out(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        item = {"user_id": 991, "months": 1, "devices": 2, "updated_at": 12346}
        with (
            patch("database.get_due_checkout_recovery_candidates", new=AsyncMock(return_value=[item])),
            patch("notifications.is_promotional_opted_out", new=AsyncMock(return_value=True)),
            patch("database.claim_checkout_recovery_delivery", new=AsyncMock()) as claim,
        ):
            self.assertEqual(await _checkout_recovery_pass(bot), 0)
        claim.assert_not_awaited()
        bot.send_message.assert_not_awaited()

    async def test_expiry_does_not_distribute_blanket_thirty_percent_discount(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        item = {"user_id": 901, "expiry": int(time.time()) + 2 * 86400}
        with (
            patch("notifications._get_active_autorenew", new=AsyncMock(return_value=None)),
        ):
            self.assertTrue(await _send_urgent_notification(bot, item))
        text = bot.send_message.await_args.args[1]
        self.assertIn("Подписка закончится через", text)
        self.assertIn("Продлите подписку заранее, чтобы не потерять оставшиеся дни.", text)
        self.assertNotIn("30% скидки", text)
        keyboard = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(keyboard[0][0].callback_data, "buy_vpn")
        self.assertEqual(keyboard[1][0].callback_data, "my_keys")
        self.assertEqual(keyboard[1][1].callback_data, "free_vpn")

    async def test_autorenew_reminder_can_open_cancellation_in_one_tap(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        item = {"user_id": 902, "key_id": 42, "expiry": int(time.time()) + 2 * 86400}
        sub = {
            "key_id": 42, "amount_rub": 89, "days": 30, "devices": 2,
            "payment_method_type": "bank_card",
        }
        self.assertTrue(await _send_autorenew_upcoming(bot, item, sub))
        keyboard = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(keyboard[0][0].callback_data, "autorenew_unbind_prompt:42")
        self.assertEqual(keyboard[1][0].callback_data, "my_keys")
        self.assertIn("Оплаченный доступ сохранится", bot.send_message.await_args.args[1])

    async def test_trial_message_is_delayed_until_last_day(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        item = {"user_id": 901, "expiry": int(time.time()) + 2 * 86400, "is_trial": True}
        with patch("notifications._get_active_autorenew", new=AsyncMock()) as auto:
            self.assertFalse(await _send_urgent_notification(bot, item))
        auto.assert_not_awaited()
        bot.send_message.assert_not_awaited()

    async def test_opted_out_customer_gets_service_reminder_without_promo(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        item = {"user_id": 902, "expiry": int(time.time()) + 10 * 86400}
        with (
            patch("notifications._get_active_autorenew", new=AsyncMock(return_value=None)),
            patch("notifications.is_promotional_opted_out", new=AsyncMock(return_value=True)),
        ):
            await _send_warning_notification(bot, item)

        text = bot.send_message.await_args.args[1]
        self.assertIn("Подписка скоро закончится", text)
        self.assertNotIn("30% скидки", text)
    
    async def test_provider_canceled_checkout_uses_sixty_minute_atomic_claim(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        item = {
            "user_id": 992, "months": 1, "devices": 2,
            "updated_at": 12347, "provider_cancelled": True,
        }
        with (
            patch("database.get_due_checkout_recovery_candidates",
                  new=AsyncMock(side_effect=[[item], []])) as candidates,
            patch("database.claim_checkout_recovery_delivery", new=AsyncMock(return_value=True)) as claim,
            patch("database.finish_checkout_recovery_delivery", new=AsyncMock()),
            patch("notifications.is_promotional_opted_out", new=AsyncMock(return_value=False)),
        ):
            self.assertEqual(await _checkout_recovery_pass(bot), 1)
        self.assertEqual(candidates.await_count, 2)
        claim.assert_awaited_once_with(
            992, 12347, delay_seconds=3600, require_provider_cancellation=True,
        )
        self.assertIn("Счёт отменён или истёк", bot.send_message.await_args.args[1])

    async def test_autorenew_lookup_failure_does_not_offer_manual_checkout(self):
        from notifications import (
            NotificationPreflightError,
            _send_urgent_notification,
        )

        bot = SimpleNamespace(send_message=AsyncMock())
        item = {
            "user_id": 903,
            "key_id": 44,
            "expiry": int(time.time()) + 2 * 86400,
        }
        with patch(
            "database.get_auto_renew_subscription",
            new=AsyncMock(side_effect=OSError("database unavailable")),
        ):
            with self.assertRaises(NotificationPreflightError):
                await _send_urgent_notification(bot, item)

        bot.send_message.assert_not_awaited()

    async def test_autorenew_payment_method_title_is_html_escaped(self):
        from notifications import _send_autorenew_upcoming

        bot = SimpleNamespace(send_message=AsyncMock())
        item = {"user_id": 904, "key_id": 45, "expiry": int(time.time()) + 86400}
        sub = {
            "key_id": 45,
            "amount_rub": 119,
            "days": 30,
            "devices": 2,
            "payment_method_title": "<Card & wallet>",
        }
        await _send_autorenew_upcoming(bot, item, sub)

        text = bot.send_message.await_args.args[1]
        self.assertIn("&lt;Card &amp; wallet&gt;", text)
        self.assertNotIn("<Card & wallet>", text)
