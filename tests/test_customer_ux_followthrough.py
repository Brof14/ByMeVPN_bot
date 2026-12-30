"""Focused regressions for the follow-through on the November customer UX audit."""
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from handlers.buy import _activate_promo_code, _tariff_intro
from handlers.partner import cb_partner_referrals_list
from handlers.start import _render_free_vpn
from keyboards import main_menu_active, tariff_selection_kb


def button_actions(markup):
    return {
        button.callback_data
        for row in markup.inline_keyboard
        for button in row
        if button.callback_data
    }


class CustomerUxFollowthroughTests(unittest.IsolatedAsyncioTestCase):
    def callback(self, data=""):
        return SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=1001),
            message=SimpleNamespace(),
        )

    def test_renewal_stays_out_of_home_menu(self):
        long_term = main_menu_active(9, "", user_id=1001, remaining_days=24)
        urgent = main_menu_active(9, "", user_id=1001, remaining_days=2)
        self.assertNotIn("key_renew:9", button_actions(long_term))
        self.assertNotIn("key_renew:9", button_actions(urgent))
        self.assertEqual(next(iter(urgent.inline_keyboard[0])).callback_data, "key_instructions:9")

    def test_active_home_uses_direct_signed_https_button(self):
        from unittest.mock import patch
        with patch("app_links.APP_CONNECT_PAGE_URL", "https://connect.example"):
            with patch.dict("os.environ", {"APP_HANDOFF_SECRET": "test-secret"}):
                home = main_menu_active(
                    9, "https://vpn.example/sub/active", user_id=1001,
                    remaining_days=24, link_seed="a" * 64,
                )
        first = home.inline_keyboard[0][0]
        self.assertEqual(first.text, "Подключить VPN")
        self.assertIsNone(first.callback_data)
        self.assertEqual(first.url, "https://vpn.example/sub/active")

    async def test_live_active_home_publishes_direct_url_without_secondary_message(self):
        from handlers.start import _send_main_menu
        expiry = int(time.time()) + 10 * 86400
        key = {
            "id": 71, "expiry": expiry,
            "key": "https://vpn.example/sub/active",
            "limit_ip": 2,
        }
        with (
            patch("handlers.start._user_state", new=AsyncMock(return_value="active")),
            patch("handlers.start.get_user_keys", new=AsyncMock(return_value=[key])),
            patch("database.get_auto_renew_subscription", new=AsyncMock(return_value=None)),
            patch("database.get_or_create_connect_link_seed", new=AsyncMock(return_value="a" * 64)),
            patch("app_links.APP_CONNECT_PAGE_URL", "https://connect.example"),
            patch.dict("os.environ", {"APP_HANDOFF_SECRET": "test-secret"}),
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await _send_main_menu(object(), self.callback().message, 1001, "Customer")
        keyboard = send.await_args.args[3]
        button = keyboard.inline_keyboard[0][0]
        self.assertEqual(button.text, "Подключить VPN")
        self.assertIsNone(button.callback_data)
        self.assertEqual(button.url, "https://vpn.example/sub/active")
        send.assert_awaited_once()

    def test_plan_intro_separates_devices_and_duration(self):
        copy = _tariff_intro(2)
        self.assertIn("<b>Выберите срок</b>", copy)
        self.assertIn("Чем дольше срок, тем ниже цена за месяц.", copy)
        self.assertIn("Безлимитный VPN · до 2 устройств", copy)
        self.assertNotIn("Белые списки —", copy)
        self.assertNotIn("отдельный профиль со своим лимитом ГБ", copy)
        self.assertIn("<blockquote>", copy)
        self.assertNotIn("автопродления", copy.lower())
        self.assertNotIn("Полная сумма", copy)

    async def test_promo_with_selected_term_opens_checkout_without_confirmation(self):
        state = SimpleNamespace(
            get_data=AsyncMock(return_value={"months": 3, "devices": 2}),
            update_data=AsyncMock(), set_state=AsyncMock(),
        )
        promo = {"code": "SALE20", "promo_type": "percent", "discount_value": 20}
        event = self.callback()
        with (
            patch("handlers.buy.validate_promo_code", new=AsyncMock(return_value=promo)),
            patch("handlers.buy.has_user_used_promo", new=AsyncMock(return_value=False)),
            patch("handlers.buy._show_checkout", new=AsyncMock()) as checkout,
            patch("handlers.buy.send_with_photo", new=AsyncMock()) as sent,
        ):
            self.assertTrue(await _activate_promo_code(object(), event, state, "sale20"))

        checkout.assert_awaited_once()
        order = checkout.await_args.args[3]
        self.assertEqual(order["original_price"], 327)
        self.assertEqual(order["price_rub"], 262)
        self.assertEqual(order["days"], 90)
        sent.assert_not_awaited()
        state.update_data.assert_awaited_once()

    async def test_promo_deep_link_goes_straight_to_promo_activation(self):
        from handlers.start import cmd_start

        user = SimpleNamespace(
            id=1001, username="customer", full_name="Customer", first_name="Customer",
        )
        message = SimpleNamespace(
            text="/start promo_NY2027",
            from_user=user,
            answer=AsyncMock(),
        )
        bot = object()
        state = object()
        with (
            patch("database.is_account_tombstoned", new=AsyncMock(return_value=False)),
            patch("handlers.start.ensure_user", new=AsyncMock()),
            patch("handlers.buy._activate_promo_code", new=AsyncMock(return_value=True)) as activate,
            patch("handlers.start._send_main_menu", new=AsyncMock()) as main_menu,
        ):
            await cmd_start(message, bot, state, is_new_user=False)

        activate.assert_awaited_once_with(bot, message, state, "NY2027", force_tariff_selection=True)
        main_menu.assert_not_awaited()
        message.answer.assert_not_awaited()

    def test_promo_tariff_labels_match_fixed_and_free_day_bonuses(self):
        fixed = {
            "code": "SAVE40", "promo_type": "fixed_rub", "discount_value": 40,
        }
        free_days = {
            "code": "DAYS7", "promo_type": "free_days", "discount_value": 7,
            "tariff_binding": 3,
        }
        fixed_labels = {
            button.callback_data: button.text
            for row in tariff_selection_kb(devices=2, promo_info=fixed).inline_keyboard
            for button in row
        }
        free_labels = {
            button.callback_data: button.text
            for row in tariff_selection_kb(devices=2, promo_info=free_days).inline_keyboard
            for button in row
        }
        self.assertIn("79 ₽ вместо 119 ₽", fixed_labels["tariff_1_2"])
        self.assertIn("119 ₽", free_labels["tariff_1_2"])
        self.assertNotIn("+7 дней", free_labels["tariff_1_2"])
        self.assertIn("+7 дней", free_labels["tariff_3_2"])

    async def test_promo_without_selected_term_opens_discounted_tariffs_directly(self):
        state = SimpleNamespace(
            get_data=AsyncMock(return_value={}),
            update_data=AsyncMock(),
            clear=AsyncMock(),
            set_state=AsyncMock(),
        )
        promo = {"code": "NY2027", "promo_type": "percent", "discount_value": 30}
        event = self.callback()
        with (
            patch("handlers.buy.validate_promo_code", new=AsyncMock(return_value=promo)),
            patch("handlers.buy.has_user_used_promo", new=AsyncMock(return_value=False)),
            patch("handlers.buy.send_with_photo", new=AsyncMock()) as sent,
        ):
            self.assertTrue(await _activate_promo_code(object(), event, state, "ny2027"))

        text = sent.await_args.args[2]
        markup = sent.await_args.args[3]
        self.assertIn("Скидка 30% уже учтена", text)
        self.assertIn("итоговая цена уже пересчитана", text)
        self.assertNotIn("Промокод активирован", text)
        self.assertNotIn("Проверить заказ", [button.text for row in markup.inline_keyboard for button in row])
        labels = {
            button.callback_data: button.text
            for row in markup.inline_keyboard for button in row
        }
        self.assertIn("83 ₽ вместо 119 ₽", labels["tariff_1_2"])
        self.assertIn("229 ₽ вместо 327 ₽", labels["tariff_3_2"])
        state.clear.assert_awaited_once()

    async def test_free_bonus_reserved_state_has_no_manual_check_action(self):
        with (
            patch("database.log_analytics_event", new=AsyncMock()),
            patch("database.get_channel_subscription_bonus_status", new=AsyncMock(return_value="reserved")),
            patch("database.get_active_automated_giveaway", new=AsyncMock(return_value=None)),
            patch("handlers.start.send_with_photo", new=AsyncMock()) as sent,
        ):
            await _render_free_vpn(self.callback(), object())
        self.assertIn("Бонус за подписку на канал начисляется", sent.await_args.args[2])
        self.assertNotIn("channel_bonus_check", button_actions(sent.await_args.args[3]))
        self.assertNotIn("Подписаться на канал", [
            button.text for row in sent.await_args.args[3].inline_keyboard for button in row
        ])

    async def test_earned_bonus_shows_expiry_and_removes_subscribe_button(self):
        with (
            patch("database.log_analytics_event", new=AsyncMock()),
            patch("database.get_channel_subscription_bonus_status", new=AsyncMock(return_value="awarded")),
            patch("database.get_active_automated_giveaway", new=AsyncMock(return_value=None)),
            patch("handlers.start.get_user_keys", new=AsyncMock(return_value=[{
                "expiry": int(time.time()) + 15 * 86400,
            }])),
            patch("handlers.start.send_with_photo", new=AsyncMock()) as sent,
        ):
            await _render_free_vpn(self.callback(), object())
        text = sent.await_args.args[2]
        buttons = [button for row in sent.await_args.args[3].inline_keyboard for button in row]
        self.assertIn("За подписку на канал начислено <b>+15 дней</b>.", text)
        self.assertFalse(any(button.text == "Подписаться на канал" for button in buttons))
        self.assertNotIn("channel_bonus_check", button_actions(sent.await_args.args[3]))

    async def test_subscription_diagnostics_use_the_selected_key_not_another_key(self):
        from handlers.keys import cb_key_diagnostics
        expiry = int(time.time()) + 86400
        key = {
            "id": 77, "user_id": 1001,
            "key": "https://vpn.example/sub/selected",
            "expiry": expiry, "limit_ip": 2,
        }
        callback = SimpleNamespace(
            data="key_diagnostics:77",
            from_user=SimpleNamespace(id=1001, first_name="Test"),
        )
        with (
            patch("handlers.keys.get_key_by_id", new=AsyncMock(return_value=key)),
            patch("handlers.keys.safe_answer", new=AsyncMock()),
            patch("xui_client.get_xui_client_details", new=AsyncMock(return_value={
                "enable": True, "expiry_time": expiry * 1000,
            })),
            patch("handlers.keys.get_xui_devices", new=AsyncMock(return_value={
                "limit_hwid": 2, "devices": [],
            })),
            patch(
                "app_links.build_user_connect_page_url",
                new=AsyncMock(return_value="https://example.test/connect?u=1001&k=77&s=valid"),
            ) as build,
            patch("handlers.keys.send_or_edit", new=AsyncMock()) as sent,
        ):
            await cb_key_diagnostics(callback, object())
        build.assert_awaited_once_with(
            "https://vpn.example/sub/selected", "Test",
            user_id=1001, key_id=77,
        )
        self.assertIn("key_info:77", button_actions(sent.await_args.args[3]))

    def test_android_failed_download_reopens_the_real_selected_source(self):
        from app_links import render_connection_choice_page
        page = render_connection_choice_page("https://panel.example/sub/test")
        self.assertNotIn("external.href=download.href", page)
        self.assertNotIn('const apk="/app"', page)
        self.assertNotIn("Приложение не установлено?", page)
        self.assertIn("https://play.google.com/store/apps/details?id=com.happproxy", page)

    async def test_ad_retention_due_shows_final_review_instead_of_stale_date(self):
        from handlers.ad_program import cb_ad_my_applications
        item = {
            "id": 87, "user_id": 1001, "channel_username": "test_channel",
            "status": "approved", "bonus_months": 2,
            "verification_due_at": int(time.time()) - 86400,
        }
        callback = self.callback("ad_my_applications")
        state = SimpleNamespace(clear=AsyncMock())
        with (
            patch("handlers.ad_program.safe_answer", new=AsyncMock()),
            patch(
                "handlers.ad_program.get_user_ad_applications",
                new=AsyncMock(return_value=[item]),
            ),
            patch("handlers.ad_program.send_with_photo", new=AsyncMock()) as sent,
        ):
            await cb_ad_my_applications(callback, object(), state)
        self.assertIn(
            "Ожидается итоговая проверка публикации", sent.await_args.args[2],
        )


    async def test_referral_rewards_have_independent_earned_and_pending_states(self):
        users = [
            {"registration_date": 1_700_000_000, "bonus_days_awarded": 15,
             "signup_bonus_awarded": True, "has_paid": False},
            {"registration_date": 1_700_100_000, "bonus_days_awarded": 0,
             "signup_bonus_awarded": False, "has_paid": False},
        ]
        with (
            patch("handlers.partner.safe_answer", new=AsyncMock()),
            patch("handlers.partner.get_referred_users_list", new=AsyncMock(return_value=users)),
            patch("handlers.partner.send_with_photo", new=AsyncMock()) as sent,
        ):
            await cb_partner_referrals_list(self.callback("partner_referrals_list"), object())
        text = sent.await_args.args[2]
        self.assertIn("+15 дней", text)
        self.assertIn("Оплаченных заказов пока нет.", text)
        self.assertIn("Регистрация учтена · начисление проверяется", text)
