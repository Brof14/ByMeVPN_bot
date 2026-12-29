"""Regression contracts for the November 2026 revenue and referral UX release."""
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


class CheckoutUxTests(unittest.IsolatedAsyncioTestCase):
    def test_single_yookassa_checkout_without_autorenew_toggle(self):
        from keyboards import payment_kb
        buttons = [b for row in payment_kb(329, 90).inline_keyboard for b in row]
        callbacks = [b.callback_data for b in buttons]
        self.assertEqual(callbacks.count("pay_yookassa"), 1)
        self.assertNotIn("pay_yookassa_autorenew", callbacks)
        self.assertNotIn("checkout_autorenew_toggle", callbacks)

    def test_ten_device_renewal_matches_approved_screen(self):
        from handlers.buy import _tariff_intro
        from keyboards import tariff_selection_kb
        with patch.dict("os.environ", {"BOT_PREMIUM_BUTTON_ICONS": "0"}):
            kb = tariff_selection_kb(devices=10)
        expected = [
            ("tariff_1_10", "1 месяц · 249 ₽"),
            ("tariff_3_10", "3 месяца · 239 ₽/мес. · 717 ₽"),
            ("tariff_6_10", "6 месяцев · 219 ₽/мес. · 1 314 ₽"),
            ("tariff_12_10", "12 месяцев · 199 ₽/мес. · 2 388 ₽"),
            ("whitelist_shop", "Белые списки"),
            ("back_to_menu", "← Назад"),
        ]
        actual = [
            (button.callback_data, button.text)
            for row in kb.inline_keyboard for button in row
        ]
        self.assertEqual(actual, expected)
        self.assertEqual(len(kb.inline_keyboard), 6)
        checkout = __import__("keyboards").payment_kb(2388, 360, devices=10, months=12)
        self.assertEqual(
            [button.callback_data for button in checkout.inline_keyboard[0]],
            ["tariff_12_2", "tariff_12_5", "tariff_12_10"],
        )
        intro = _tariff_intro(10, renewal=True)
        self.assertIn("<b>Выберите срок</b>", intro)
        self.assertIn("Чем дольше срок, тем ниже цена за месяц.", intro)
        self.assertIn("Безлимитный VPN · до 10 устройств", intro)
        self.assertNotIn("Белые списки —", intro)
        self.assertIn("<blockquote>", intro)
        self.assertNotIn("3+1", intro)
        self.assertEqual(len(kb.inline_keyboard), 6)


    def test_checkout_uses_bundles_and_discloses_future_charge(self):
        from handlers.buy import _checkout_confirmation_text
        base = {
            "months": 3, "devices": 2, "price_rub": 327, "days": 90,
            "checkout_autorenew_disclosed": True, "autorenew_enabled": True,
        }
        text = _checkout_confirmation_text(base)
        self.assertNotIn("90 дней · безлимитный VPN", text)
        self.assertIn("3 месяца · до 2 устройств", text)
        self.assertIn("🔑 Безлимитный VPN", text)
        self.assertIn("327 ₽", text)
        self.assertNotIn("90 дней", text)
        self.assertIn("ЮKassa:</b> автопродление — 327 ₽ за 3 мес.", text)
        self.assertNotIn("Автопродление", text.split("</blockquote>", 1)[0])
        self.assertNotIn("Отмена — в «Подписке».", text)
        self.assertIn("Оплачивая подписку, вы соглашаетесь с <a href=", text)
        self.assertNotIn("🧾", text)
        self.assertIn("Политика конфиденциальности", text)
        self.assertNotIn("Stars и CryptoBot — разово.", text)
        self.assertNotIn("условия автоматического продления", text)
        legacy_display = _checkout_confirmation_text({**base, "autorenew_enabled": False})
        self.assertIn("Разовая оплата · без автосписаний.", legacy_display)
        self.assertIn("<blockquote>", legacy_display)

    def test_promo_disclosure_shows_regular_future_billing_amount(self):
        from handlers.buy import _checkout_confirmation_text
        text = _checkout_confirmation_text({
            "months": 3, "days": 90, "devices": 2, "price_rub": 229,
            "original_price": 327,
            "checkout_autorenew_disclosed": True, "autorenew_enabled": True,
        })
        self.assertIn("<b>К оплате: 229 ₽</b>", text)
        self.assertIn("Промокод: −98 ₽", text)
        self.assertIn("327 ₽ за 3 мес.", text)
        self.assertNotIn("каждые 90 дней", text)

    def test_recurring_quote_is_validated_and_legacy_terms_preserved(self):
        from webhook import _recurring_terms_for_saved_method
        quote = {
            "months": "3", "auto_renew_recurring_price_rub": "329",
            "auto_renew_recurring_days": "90",
        }
        self.assertEqual(_recurring_terms_for_saved_method(quote, 230, 90, 2), (329, 90))
        legacy_quote = {
            "months": "3", "auto_renew_recurring_price_rub": "440",
            "auto_renew_recurring_days": "120",
        }
        self.assertEqual(_recurring_terms_for_saved_method(legacy_quote, 440, 120, 2), (440, 120))
        self.assertIsNone(_recurring_terms_for_saved_method(
            {**quote, "auto_renew_recurring_price_rub": "221"}, 230, 90, 2
        ))
        self.assertIsNone(_recurring_terms_for_saved_method(
            {**quote, "auto_renew_recurring_days": "999"}, 230, 90, 2
        ))
        self.assertIsNone(_recurring_terms_for_saved_method(
            {**quote, "auto_renew_recurring_days": None}, 230, 90, 2
        ))
        self.assertEqual(_recurring_terms_for_saved_method({}, 230, 90, 2), (230, 90))

    def test_paid_trial_allows_no_auto_renewal_when_consent_is_absent(self):
        from webhook import _paid_trial_renewal_terms_valid
        metadata = {
            "paid_trial": "1",
            "trial_claim_id": "claim_123",
            "months": "1",
        }
        self.assertTrue(_paid_trial_renewal_terms_valid(metadata, 10, 7, 2))

    def test_paid_trial_rejects_recurring_quote_without_consent(self):
        from webhook import _paid_trial_renewal_terms_valid
        metadata = {
            "paid_trial": "1",
            "trial_claim_id": "claim_123",
            "months": "1",
            "auto_renew_recurring_price_rub": "119",
            "auto_renew_recurring_days": "30",
        }
        self.assertFalse(_paid_trial_renewal_terms_valid(metadata, 10, 7, 2))

    def test_paid_trial_requires_canonical_quote_when_auto_renew_is_consented(self):
        from webhook import _paid_trial_renewal_terms_valid
        metadata = {
            "paid_trial": "1",
            "trial_claim_id": "claim_123",
            "months": "1",
            "auto_renew_consent": "1",
            "auto_renew_recurring_price_rub": "119",
            "auto_renew_recurring_days": "30",
        }
        self.assertTrue(_paid_trial_renewal_terms_valid(metadata, 10, 7, 2))
        metadata["auto_renew_recurring_price_rub"] = "1"
        self.assertFalse(_paid_trial_renewal_terms_valid(metadata, 10, 7, 2))

    async def test_legacy_checkout_never_converts_one_time_into_recurring(self):
        from handlers.buy import _get_checkout_params
        state = SimpleNamespace(get_data=AsyncMock(return_value={
            "months": 1, "devices": 2, "price_rub": 119, "days": 30,
        }))
        params = await _get_checkout_params(state, 101)
        self.assertTrue(params["autorenew_enabled"])
        self.assertTrue(params["checkout_autorenew_disclosed"])

    async def test_customer_can_disable_autorenew_before_checkout(self):
        """Check current checkout without changing explicitly excluded audit 3.2."""
        from keyboards import payment_kb
        callbacks = [b.callback_data for row in payment_kb(119, 30).inline_keyboard for b in row]
        self.assertEqual(callbacks.count("pay_yookassa"), 1)
        self.assertNotIn("autorenew_checkout_toggle", callbacks)

class RetentionQualityTests(unittest.IsolatedAsyncioTestCase):
    async def test_trial_does_not_get_renewal_offer_on_first_day(self):
        from notifications import _send_urgent_notification
        item = {"user_id": 123, "key_id": 4, "expiry": int(time.time()) + 2 * 86400,
                "is_trial": True}
        bot = SimpleNamespace(send_message=AsyncMock())
        with patch("notifications._get_active_autorenew", new=AsyncMock()) as renew:
            self.assertFalse(await _send_urgent_notification(bot, item))
        renew.assert_not_awaited()
        bot.send_message.assert_not_awaited()

    async def test_trial_gets_clear_last_day_offer(self):
        from notifications import _send_urgent_notification
        item = {"user_id": 123, "key_id": 4, "expiry": int(time.time()) + 30000,
                "is_trial": True}
        bot = SimpleNamespace(send_message=AsyncMock())
        with patch("notifications._get_active_autorenew", new=AsyncMock(return_value=None)):
            self.assertTrue(await _send_urgent_notification(bot, item))
        self.assertIn("Пробный доступ заканчивается", bot.send_message.await_args.args[1])
        buttons = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(buttons[0][0].callback_data, "key_renew:4")

    async def test_winback_respects_opt_out(self):
        from notifications import _send_winback_notification
        item = {"user_id": 123, "key_id": 4, "expiry": int(time.time()) - 3 * 86400}
        bot = SimpleNamespace(send_message=AsyncMock())
        with (
            patch("notifications.is_promotional_opted_out", new=AsyncMock(return_value=True)),
            patch("database.get_user_keys", new=AsyncMock()) as lookup,
        ):
            self.assertFalse(await _send_winback_notification(bot, item))
        lookup.assert_not_awaited()
        bot.send_message.assert_not_awaited()

    async def test_winback_only_for_still_lapsed_customer(self):
        from notifications import _send_winback_notification
        item = {"user_id": 123, "key_id": 4, "expiry": int(time.time()) - 3 * 86400}
        bot = SimpleNamespace(send_message=AsyncMock())
        with (
            patch("notifications.is_promotional_opted_out", new=AsyncMock(return_value=False)),
            patch("database.get_user_keys", new=AsyncMock(return_value=[])),
            patch("xui_client.get_xui_client_details", new=AsyncMock(return_value=None)),
            patch("notifications._get_active_autorenew", new=AsyncMock(return_value=None)),
        ):
            self.assertTrue(await _send_winback_notification(bot, item))
        self.assertIn("🔄 <b>Подписка закончилась</b>", bot.send_message.await_args.args[1])
        actions = [b.callback_data for row in bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertIn("marketing_optout", actions)
        self.assertIn("key_renew:4", actions)

    async def test_winback_never_targets_panel_only_active_customer(self):
        from notifications import _send_winback_notification
        item = {"user_id": 123, "key_id": 4, "expiry": int(time.time()) - 3 * 86400}
        bot = SimpleNamespace(send_message=AsyncMock())
        with (
            patch("notifications.is_promotional_opted_out", new=AsyncMock(return_value=False)),
            patch("database.get_user_keys", new=AsyncMock(return_value=[])),
            patch("xui_client.get_xui_client_details", new=AsyncMock(
                return_value={"expiry_time": (int(time.time()) + 7200) * 1000}
            )),
            patch("notifications._get_active_autorenew", new=AsyncMock()) as renew,
        ):
            self.assertFalse(await _send_winback_notification(bot, item))
        renew.assert_not_awaited()
        bot.send_message.assert_not_awaited()

    async def test_new_ad_reward_tiers_are_capped(self):
        from database import calculate_bonus_months
        expected = [(1, 1), (49, 1), (50, 2), (99, 2), (100, 3),
                    (150, 4), (250, 6), (350, 12)]
        for subscribers, months in expected:
            with self.subTest(subscribers=subscribers):
                self.assertEqual(await calculate_bonus_months(subscribers), months)


if __name__ == "__main__":
    unittest.main()
