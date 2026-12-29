"""Customer-facing copy and checkout polish regressions."""
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot_style import ICON_IDS, PREMIUM_EMOJI_IDS, themed_button
from keyboards import key_detail_kb, payment_provider_kb


def buttons(markup):
    return [button for row in markup.inline_keyboard for button in row]


def callbacks(markup):
    return [button.callback_data for button in buttons(markup) if button.callback_data]


class CheckoutPolishTests(unittest.IsolatedAsyncioTestCase):
    def test_ready_provider_links_open_directly_from_checkout(self):
        kb = payment_provider_kb(
            357, months=3, devices=10,
            provider_urls={
                "yookassa": "https://pay.example/yk",
                "crypto": "https://pay.example/crypto",
                "stars": "https://t.me/$stars",
            },
        )
        by_label = {button.text: button for button in buttons(kb)}
        self.assertEqual(by_label["ЮKassa · 357 ₽"].url, "https://pay.example/yk")
        self.assertIsNone(by_label["ЮKassa · 357 ₽"].callback_data)
        self.assertEqual(by_label["CryptoBot · 357 ₽"].url, "https://pay.example/crypto")
        self.assertIsNone(by_label["CryptoBot · 357 ₽"].callback_data)
        stars = by_label["Stars · 357"]
        self.assertEqual(stars.url, "https://t.me/$stars")
        self.assertIsNone(stars.callback_data)
        self.assertFalse(any("⭐" in button.text for button in buttons(kb)))
        self.assertEqual(
            [button.text for button in buttons(kb) if (button.callback_data or "").startswith("tariff_")],
            ["2 устр.", "5 устр.", "10 устр."],
        )

    def test_device_chooser_has_no_checkmarks_and_stars_has_no_duplicate_star(self):
        for label in ("ЮKassa · 357 ₽", "Stars · 357", "CryptoBot · 357 ₽"):
            self.assertNotIn("⭐", label)
        kb = payment_provider_kb(357, months=3, devices=10)
        self.assertFalse(any("✓" in button.text for button in buttons(kb)))
        by_label = {button.text: button for button in buttons(kb)}
        self.assertEqual([by_label[x].style for x in ("2 устр.", "5 устр.", "10 устр.")], ["primary"] * 3)
        self.assertTrue(all(button.style == "primary" for button in buttons(kb)))

    async def test_checkout_prefetches_provider_urls_into_same_screen(self):
        from handlers.buy import _show_checkout

        callback = SimpleNamespace(from_user=SimpleNamespace(id=123))
        data = {
            "months": 3, "devices": 10, "price_rub": 357, "days": 90,
            "autorenew_enabled": True, "promo_code": "",
        }
        state = SimpleNamespace(
            get_data=AsyncMock(return_value=data), update_data=AsyncMock(),
        )
        with (
            patch("handlers.buy._create_yookassa_checkout_link",
                  new=AsyncMock(return_value=("https://pay.example/yk", True))),
            patch("handlers.buy._create_crypto_checkout_link",
                  new=AsyncMock(return_value=("https://pay.example/crypto", ""))),
            patch("handlers.buy._create_stars_checkout_link",
                  new=AsyncMock(return_value="https://t.me/$stars")),
            patch("database.log_analytics_event_once", new=AsyncMock(return_value=True)) as checkout_event,
            patch("handlers.buy.send_with_photo", new=AsyncMock()) as send,
        ):
            await _show_checkout(object(), callback, state, data)
        text = send.await_args.args[2]
        keyboard = send.await_args.args[3]
        self.assertIn("<b>3 месяца · до 10 устройств</b>", text)
        self.assertIn("<blockquote>", text)
        self.assertIn("Безлимитный VPN", text)
        self.assertNotIn("90 дней · безлимитный трафик", text)
        self.assertIn("🌐 80 ГБ белых списков в подарок", text)
        self.assertIn("Оплачивая подписку, вы соглашаетесь с <a href=", text)
        self.assertNotIn("с 🧾", text)
        self.assertIn(">Оферта</a>", text)
        self.assertIn(">Политика конфиденциальности</a>", text)
        self.assertIn("ЮKassa:</b> автопродление — 717 ₽ за 3 мес.", text)
        self.assertIn("Отключить автопродление можно в любое время в разделе «Подписка».", text)
        self.assertNotIn("Автопродление", text.split("</blockquote>", 1)[0])
        self.assertNotIn("Отмена — в «Подписке».", text)
        self.assertNotIn("Stars и CryptoBot — разово.", text)
        urls = {button.text: button.url for button in buttons(keyboard)}
        self.assertEqual(urls["ЮKassa · 357 ₽"], "https://pay.example/yk")
        self.assertEqual(urls["CryptoBot · 357 ₽"], "https://pay.example/crypto")
        self.assertEqual(urls["Stars · 357"], "https://t.me/$stars")
        state.update_data.assert_awaited_once()
        checkout_event.assert_awaited_once()
        self.assertEqual(checkout_event.await_args.args[:2], (123, "checkout_started"))

    def test_subscription_screen_has_no_payment_history_button(self):
        kb = key_detail_kb(42, is_active=True)
        self.assertNotIn("payment_history", callbacks(kb))
        self.assertNotIn("whitelist_shop", callbacks(kb))
        self.assertFalse(any("Белые списки" in button.text for button in buttons(kb)))
        self.assertFalse(any("История оплат" in button.text for button in buttons(kb)))

    def test_free_days_uses_present_icon_distinct_from_trial_coupon(self):
        self.assertEqual(ICON_IDS["free"], "6023826881160157558")
        self.assertNotEqual(ICON_IDS["free"], ICON_IDS["coupon"])
        with patch.dict(os.environ, {"BOT_PREMIUM_BUTTON_ICONS": "1"}):
            button = themed_button(text="Бонусные дни", callback_data="free_vpn")
        self.assertEqual(button.icon_custom_emoji_id, ICON_IDS["free"])


class CopyStructureTests(unittest.IsolatedAsyncioTestCase):
    async def test_free_days_has_clear_sections_and_bonus_terms(self):
        from handlers.start import _render_free_vpn

        callback = SimpleNamespace(from_user=SimpleNamespace(id=123))
        with (
            patch("database.log_analytics_event", new=AsyncMock()),
            patch("database.get_channel_subscription_bonus_status", new=AsyncMock(return_value=None)),
            patch("database.get_active_automated_giveaway", new=AsyncMock(return_value=None)),
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await _render_free_vpn(callback, object())
        text = send.await_args.args[2]
        self.assertIn("<b>Бонусные дни</b>", text)
        self.assertIn("<blockquote>", text)
        self.assertIn("Получайте бесплатные дни VPN за приглашения друзей, рекламу в ТГК и подписку на канал @ByMeVPN.", text)
        self.assertIn("Подпишитесь на канал ByMeVPN и получите +15 дней.", text)
        self.assertNotIn("Приглашения ·", text)
        self.assertNotIn("Реклама ·", text)
        self.assertNotIn("Размер бонуса зависит", text)
        self.assertNotIn("Пробник", text)
        self.assertLessEqual(len(text), 400)

    async def test_about_uses_largo_structure_and_truthful_product_benefits(self):
        from handlers.start import cb_about

        callback = SimpleNamespace(from_user=SimpleNamespace(id=123))
        with (
            patch("handlers.start.safe_answer", new=AsyncMock()),
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_about(callback, object())
        text = send.await_args.args[2]
        self.assertIn("🔑 Безлимитный VPN-трафик.", text)
        self.assertIn("📱 До 10 устройств в одной подписке.", text)
        self.assertIn("🌐 Белые списки — обход глушилок, иностранный трафик работает везде.", text)
        self.assertIn("🔒 Историю посещёния сайтов не сохраняем.", text)
        self.assertIn("🎁 Белые списки включены во все тарифы.", text)
        self.assertEqual(ICON_IDS["privacy"], "5879895758202735862")
        self.assertEqual(PREMIUM_EMOJI_IDS["🔒"], ICON_IDS["privacy"])
        self.assertNotIn("Пробный доступ", text)
        self.assertNotIn("VPN для телефона и компьютера", text)
        self.assertNotIn("∞", text)
        self.assertNotIn("🛡", text)
        self.assertIn("<blockquote>", text)
        self.assertNotIn("⚡", text)
        self.assertNotIn("Скорость. Анонимность. Честность.", text)
        markup = send.await_args.args[3]
        self.assertNotIn("buy_vpn", callbacks(markup))
        self.assertEqual([b.text for b in markup.inline_keyboard[0]], ["Документы", "Новости"])
        self.assertFalse(any(b.text == "Сайт" for b in markup.inline_keyboard[0]))
        self.assertNotIn("@ByMeVPNSupportBot", text)
        self.assertIn("Основатель: <a href='https://t.me/A7seniy'>@A7seniy</a>", text)
        self.assertNotIn("3 дня бесплатно", text)

    async def test_partner_screen_explains_rewards_and_next_step(self):
        from handlers.partner import cb_partner

        callback = SimpleNamespace(from_user=SimpleNamespace(id=123))
        bot_info = SimpleNamespace(username="ByMeVPNbot")
        with (
            patch("handlers.partner.safe_answer", new=AsyncMock()),
            patch("handlers.partner.get_cached_bot_info", new=AsyncMock(return_value=bot_info)),
            patch("referral_system_new.retry_pending_signup_bonuses", new=AsyncMock(return_value=0)),
            patch("handlers.partner.get_referral_stats_enhanced", new=AsyncMock(return_value={
                "total_registrations": 2, "paid_clients": 1, "balance_rub": 45,
            })),
            patch("handlers.partner.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_partner(callback, object())

        text = send.await_args.args[2]
        self.assertIn("Друг впервые запускает бота по вашей ссылке — вам +5 дней.", text)
        self.assertIn("50% от первой оплаты друга — вам на баланс в рублях и на карту.", text)
        self.assertNotIn("Пробный период не учитывается.", text)
        self.assertNotIn("от 200 ₽ через СБП или на карту", text)
        self.assertIn("<blockquote>📊 Приглашено: <b>2</b> · Оплатили: <b>1</b>\n💰 Баланс: <b>45 ₽</b></blockquote>", text)
        self.assertNotIn("Баланс можно использовать для продления", text)

    async def test_ad_program_button_remains_available_when_analytics_is_down(self):
        from handlers.ad_program import cb_ad_program

        callback = SimpleNamespace(from_user=SimpleNamespace(id=123))
        state = SimpleNamespace(clear=AsyncMock())
        with (
            patch("handlers.ad_program.safe_answer", new=AsyncMock()),
            patch("handlers.ad_program.get_active_ad_campaign", new=AsyncMock(return_value=None)),
            patch("handlers.ad_program.log_ad_notification", new=AsyncMock()),
            patch("handlers.ad_program.log_ad_analytics_event", new=AsyncMock(side_effect=RuntimeError("analytics unavailable"))),
            patch("handlers.ad_program.get_user_ad_applications", new=AsyncMock(return_value=[])),
            patch("handlers.ad_program.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_ad_program(callback, object(), state)

        text = send.await_args.args[2]
        markup = send.await_args.args[3]
        self.assertIn("<b>VPN за рекламу</b>", text)
        self.assertIn("Перешлите официальный пост @ByMeVPN в свой канал без изменений.", text)
        self.assertIn("Оставьте пост в канале на 30 дней.", text)
        self.assertIn("До 12 месяцев VPN в подарок после проверки.", text)
        self.assertIn("<blockquote>", text)
        self.assertNotIn("Каналы до 49 и от 350 подписчиков", text)
        self.assertNotIn("до 24 часов", text)
        self.assertNotIn("подписчиков —", text)
        self.assertIn("ad_check_channel", callbacks(markup))
        state.clear.assert_awaited_once()

    async def test_balance_screen_hides_payout_history_until_first_payout(self):
        from handlers.partner import cb_partner_withdraw

        callback = SimpleNamespace(from_user=SimpleNamespace(id=123))
        with (
            patch("handlers.partner.safe_answer", new=AsyncMock()),
            patch("database.get_referral_balance", new=AsyncMock(return_value={"balance": 0})),
            patch("referral_cash.get_user_payout_history", new=AsyncMock(return_value=[])),
            patch("handlers.partner.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_partner_withdraw(callback, object())
        self.assertNotIn("partner_payout_history", callbacks(send.await_args.args[3]))
        self.assertNotIn("История выплат", send.await_args.args[2])

        with (
            patch("handlers.partner.safe_answer", new=AsyncMock()),
            patch("database.get_referral_balance", new=AsyncMock(return_value={"balance": 200})),
            patch("referral_cash.get_user_payout_history", new=AsyncMock(return_value=[{"id": 1}])),
            patch("handlers.partner.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_partner_withdraw(callback, object())
        self.assertIn("partner_payout_history", callbacks(send.await_args.args[3]))
        self.assertIn("partner_payout_start", callbacks(send.await_args.args[3]))

    async def test_device_detail_does_not_contradict_its_name(self):
        from handlers.keys import cb_key_device

        callback = SimpleNamespace(
            data="key_device:42:1",
            from_user=SimpleNamespace(id=123),
            message=SimpleNamespace(),
        )
        key = {"id": 42, "user_id": 123, "expiry": int(time.time()) + 86400}
        device = {
            "id": 1, "model": "BonnieVPN Windows", "os": "", "os_version": "",
            "user_agent": "v2rayN/7.0", "last_seen": int(time.time()) - 120,
        }
        with (
            patch("handlers.keys.safe_answer", new=AsyncMock()),
            patch("handlers.keys.get_key_by_id", new=AsyncMock(return_value=key)),
            patch("handlers.keys.get_xui_devices", new=AsyncMock(return_value={"devices": [device]})),
            patch("handlers.keys.send_or_edit", new=AsyncMock()) as send,
        ):
            await cb_key_device(callback, object())
        text = send.await_args.args[2]
        self.assertIn("<b>BonnieVPN Windows</b>", text)
        self.assertIn("Система: Windows", text)
        self.assertIn("Последний вход: 2 мин назад", text)
        self.assertNotIn("не определена", text)
        self.assertNotIn("Активность", text)

    async def test_ad_offer_screen_keeps_only_the_two_core_requirements(self):
        from handlers.ad_program import cb_ad_program

        callback = SimpleNamespace(from_user=SimpleNamespace(id=123))
        state = SimpleNamespace(clear=AsyncMock())
        with (
            patch("handlers.ad_program.safe_answer", new=AsyncMock()),
            patch("handlers.ad_program.get_active_ad_campaign", new=AsyncMock(return_value=None)),
            patch("handlers.ad_program.log_ad_notification", new=AsyncMock()),
            patch("handlers.ad_program.log_ad_analytics_event", new=AsyncMock()),
            patch("handlers.ad_program.get_user_ad_applications", new=AsyncMock(return_value=[])),
            patch("handlers.ad_program.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_ad_program(callback, object(), state)

        text = send.await_args.args[2]
        self.assertIn("Перешлите официальный пост @ByMeVPN в свой канал без изменений.", text)
        self.assertIn("Оставьте пост в канале на 30 дней.", text)
        self.assertIn("До 12 месяцев VPN в подарок после проверки.", text)
        self.assertNotIn("казино", text.lower())
        self.assertNotIn("табак", text.lower())
        self.assertNotIn("Маркировка", text)

    async def test_ad_bonus_screen_is_structured_and_keeps_all_tiers(self):
        from handlers.ad_program import cb_ad_bonus_tiers

        callback = SimpleNamespace(from_user=SimpleNamespace(id=123))
        with (
            patch("handlers.ad_program.safe_answer", new=AsyncMock()),
            patch("handlers.ad_program.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_ad_bonus_tiers(callback, object())
        text = send.await_args.args[2]
        self.assertIn("<b>Бонус за публикацию</b>", text)
        self.assertEqual(text.count("<pre>"), 0)
        self.assertIn("<blockquote>", text)
        self.assertIn("1–49 — 1 месяц", text)
        self.assertIn("50–99 — 2 месяца", text)
        self.assertIn("100–149 — 3 месяца", text)
        self.assertIn("150–249 — 4 месяца", text)
        self.assertIn("250–349 — 6 месяцев", text)
        self.assertIn("350+ — 12 месяцев", text)
        rows = text.split("<blockquote>", 1)[1].split("</blockquote>", 1)[0].splitlines()
        self.assertEqual(len(rows), 6)
        self.assertNotIn("Перешлите пост", text)
        self.assertNotIn("30 дней", text)


if __name__ == "__main__":
    unittest.main()
