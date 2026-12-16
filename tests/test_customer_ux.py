"""Regression tests for simplified customer menus and card-management controls."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from keyboards import (
    main_menu_new_user,
    main_menu_existing,
    main_menu_with_keys,
    manage_payment_methods_kb,
    key_settings_kb,
    back_to_menu,
    tariff_selection_kb,
)
from handlers.keys import _get_payment_methods_text, _load_autorenew_context
from handlers.buy import _tariff_intro
from handlers.partner import partner_main_kb
from urllib.parse import parse_qs, urlsplit


def callbacks(markup):
    return [
        button.callback_data
        for row in markup.inline_keyboard
        for button in row
        if button.callback_data
    ]


class TestCustomerMenus(unittest.IsolatedAsyncioTestCase):
    def test_purchase_and_renewal_copy_is_clear_for_all_device_tiers(self):
        for devices in (2, 5, 10):
            for renewal in (False, True):
                with self.subTest(devices=devices, renewal=renewal):
                    text = _tariff_intro(devices, renewal=renewal)
                    self.assertIn("<b>Выберите срок подписки</b>", text)
                    if renewal:
                        self.assertIn("Чем дольше срок", text)
                    else:
                        self.assertIn("Чем дольше срок", text)
                    self.assertNotIn("Полная сумма указана", text)

    def test_tariff_copy_preserves_promo_duration_suffix(self):
        self.assertIn("Промокод: тариф 3 мес.", _tariff_intro(2, promo_binding=3))

    async def test_bot_identity_helper_uses_aiogram_cache_when_available(self):
        from utils import get_cached_bot_info
        cached_info = SimpleNamespace(username="ByMeVPNbot")
        bot = SimpleNamespace(
            me=AsyncMock(return_value=cached_info),
            get_me=AsyncMock(side_effect=AssertionError("uncached API call")),
        )
        self.assertIs(await get_cached_bot_info(bot), cached_info)
        bot.me.assert_awaited_once_with()
        bot.get_me.assert_not_awaited()

    def test_referral_buttons_use_one_copy_icon_and_premium_action_icons(self):
        from bot_style import ICON_IDS
        link = "https://t.me/ByMeVPNbot?start=987654321"
        with patch.dict(os.environ, {"BOT_PREMIUM_BUTTON_ICONS": "1"}):
            markup = partner_main_kb(link)
        buttons = [button for row in markup.inline_keyboard for button in row]
        invite = buttons[0]
        copy = buttons[1]
        withdraw = buttons[2]
        self.assertEqual(invite.icon_custom_emoji_id, ICON_IDS["referrals"])
        self.assertIsNone(copy.icon_custom_emoji_id)
        self.assertEqual(withdraw.icon_custom_emoji_id, ICON_IDS["wallet"])

    def test_referral_share_copy_uses_dynamic_link_and_requested_message(self):
        link = "https://t.me/ByMeVPNbot?start=987654321"
        button = partner_main_kb(link).inline_keyboard[0][0]
        query = parse_qs(urlsplit(button.url).query)
        self.assertEqual(query["url"], [link])
        share_text = query["text"][0]
        self.assertIn("3 дня бесплатно", share_text)
        self.assertIn("без оплаты и привязки карты", share_text)
        self.assertIn("мне начислят +5 дней", share_text)
        self.assertIn("50% от твоей первой оплаты в рублях", share_text)
        self.assertNotIn("тебе начислят +5 дней", share_text)
        self.assertNotIn("5352436388", share_text)
        self.assertIn("partner_withdraw", callbacks(partner_main_kb(link)))
        self.assertNotIn("partner_payout_history", callbacks(partner_main_kb(link)))


    async def test_expired_precreated_panel_client_is_eligible_when_trial_is_unused(self):
        from handlers.start import _user_state
        now = 1_800_000_000
        with (
            patch("handlers.start.has_active_subscription", new=AsyncMock(return_value=False)),
            patch("handlers.start.has_ever_had_key", new=AsyncMock(return_value=False)),
            patch("handlers.start.has_trial_used", new=AsyncMock(return_value=False)),
            patch("handlers.start.time.time", return_value=now),
            patch("xui_client.get_xui_client_details", new=AsyncMock(return_value={
                "enable": True, "expiry_time": (now - 60) * 1000,
            })) as panel,
        ):
            self.assertEqual(await _user_state(123), "new")
        panel.assert_awaited_once_with(123, strict=True)

    async def test_panel_client_without_expiry_fails_closed_for_trial_eligibility(self):
        from handlers.start import _user_state
        with (
            patch("handlers.start.has_active_subscription", new=AsyncMock(return_value=False)),
            patch("handlers.start.has_ever_had_key", new=AsyncMock(return_value=False)),
            patch("handlers.start.has_trial_used", new=AsyncMock(return_value=False)),
            patch("xui_client.get_xui_client_details", new=AsyncMock(return_value={"enable": True})),
        ):
            self.assertEqual(await _user_state(123), "unknown")

    async def test_trial_used_is_not_eligible_even_without_a_panel_client(self):
        from handlers.start import _user_state
        with (
            patch("handlers.start.has_active_subscription", new=AsyncMock(return_value=False)),
            patch("handlers.start.has_ever_had_key", new=AsyncMock(return_value=False)),
            patch("handlers.start.has_trial_used", new=AsyncMock(return_value=True)),
            patch("xui_client.get_xui_client_details", new=AsyncMock(return_value=None)) as panel,
        ):
            self.assertEqual(await _user_state(123), "expired")
        panel.assert_awaited_once_with(123, strict=True)

    async def test_new_account_menu_keeps_trial_button_available(self):
        from handlers.start import _send_main_menu
        with (
            patch("handlers.start._user_state", new=AsyncMock(return_value="new")),
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await _send_main_menu(object(), SimpleNamespace(), 123, "User")
        self.assertIn("trial_free", callbacks(send.await_args.args[3]))
        welcome = send.await_args.args[2]
        self.assertIn("VPN для телефона и компьютера", welcome)
        self.assertIn("Нажмите «Начать бесплатно»", welcome)
        self.assertIn("бот отправит ссылку для подключения", welcome)

    async def test_used_trial_menu_does_not_show_trial_button(self):
        from handlers.start import _send_main_menu
        with (
            patch("handlers.start._user_state", new=AsyncMock(return_value="expired")),
            patch("handlers.start.get_user_keys", new=AsyncMock(return_value=[])),
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await _send_main_menu(object(), SimpleNamespace(), 123, "User")
        self.assertNotIn("trial_free", callbacks(send.await_args.args[3]))

    async def test_panel_unavailable_fails_closed_instead_of_offering_trial(self):
        from handlers.start import _user_state
        with (
            patch("handlers.start.has_active_subscription", new=AsyncMock(return_value=False)),
            patch("handlers.start.has_ever_had_key", new=AsyncMock(return_value=False)),
            patch("handlers.start.has_trial_used", new=AsyncMock(return_value=False)),
            patch("xui_client.get_xui_client_details", new=AsyncMock(side_effect=TimeoutError)),
        ):
            self.assertEqual(await _user_state(123), "unknown")

    async def test_active_panel_subscription_wins_over_missing_or_old_local_key_state(self):
        from handlers.start import _user_state
        now = 1_800_000_000
        with (
            patch("handlers.start.has_active_subscription", new=AsyncMock(return_value=False)),
            patch("handlers.start.has_ever_had_key", new=AsyncMock(return_value=True)),
            patch("handlers.start.has_trial_used", new=AsyncMock(return_value=False)),
            patch("handlers.start.time.time", return_value=now),
            patch("xui_client.get_xui_client_details", new=AsyncMock(return_value={
                "enable": True,
                "expiry_time": (now + 86400) * 1000,
                "limit_hwid": 2,
                "limit_ip": 0,
            })),
        ):
            self.assertEqual(await _user_state(123), "active")

    async def test_stale_trial_button_with_unexpired_panel_client_does_not_reserve_claim(self):
        from handlers.start import _start_free_trial
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=123),
            message=SimpleNamespace(answer=AsyncMock()),
        )
        now = 1_800_000_000
        with (
            patch("handlers.start.safe_answer", new=AsyncMock()),
            patch("handlers.start.has_trial_used", new=AsyncMock(return_value=False)),
            patch("handlers.start.has_ever_had_key", new=AsyncMock(return_value=False)),
            patch("handlers.start.get_user_keys", new=AsyncMock(return_value=[])),
            patch("handlers.start.has_active_subscription", new=AsyncMock(return_value=False)),
            patch("handlers.start.time.time", return_value=now),
            patch("xui_client.get_xui_client_details", new=AsyncMock(return_value={
                "enable": True, "expiry_time": (now + 86400) * 1000,
            })),
            patch("handlers.start.reserve_trial_claim", new=AsyncMock()) as reserve,
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await _start_free_trial(object(), callback)
        reserve.assert_not_awaited()
        self.assertIn("действующего доступа", send.await_args.args[2])

    async def test_repeated_trial_request_is_rejected_by_shared_usage_flag(self):
        from handlers.start import _start_free_trial
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=123),
            message=SimpleNamespace(answer=AsyncMock()),
        )
        with (
            patch("handlers.start.safe_answer", new=AsyncMock()),
            patch("handlers.start.has_trial_used", new=AsyncMock(return_value=True)),
            patch("handlers.start.has_ever_had_key", new=AsyncMock(return_value=False)),
            patch("handlers.start.get_user_keys", new=AsyncMock(return_value=[])),
            patch("handlers.start.has_active_subscription", new=AsyncMock(return_value=False)),
            patch("xui_client.get_xui_client_details", new=AsyncMock()) as panel,
            patch("handlers.start.reserve_trial_claim", new=AsyncMock()) as reserve,
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await _start_free_trial(object(), callback)
        panel.assert_not_awaited()
        reserve.assert_not_awaited()
        self.assertIn("уже использован", send.await_args.args[2])

    async def test_trial_unused_account_can_reuse_expired_precreated_panel_client(self):
        from handlers.start import _start_free_trial
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=123),
            message=SimpleNamespace(answer=AsyncMock()),
        )
        now = 1_800_000_000
        with (
            patch("handlers.start.safe_answer", new=AsyncMock()),
            patch("handlers.start.has_trial_used", new=AsyncMock(return_value=False)),
            patch("handlers.start.has_ever_had_key", new=AsyncMock(return_value=False)),
            patch("handlers.start.get_user_keys", new=AsyncMock(return_value=[])),
            patch("handlers.start.has_active_subscription", new=AsyncMock(return_value=False)),
            patch("handlers.start.time.time", return_value=now),
            patch("xui_client.get_xui_client_details", new=AsyncMock(return_value={
                "enable": False, "expiry_time": (now - 60) * 1000,
            })),
            patch("handlers.start.get_trial_claim_reservation", new=AsyncMock(return_value=None)),
            patch("handlers.start.reserve_trial_claim", new=AsyncMock(return_value="claim-1")) as reserve,
            patch("subscription.deliver_key", new=AsyncMock(return_value=False)) as deliver,
        ):
            await _start_free_trial(object(), callback)
        reserve.assert_awaited_once_with(123)
        self.assertEqual(deliver.await_args.kwargs["days"], 3)
        self.assertEqual(deliver.await_args.kwargs["limit_ip"], 2)
        self.assertFalse(deliver.await_args.kwargs["extend_existing"])

    async def test_existing_panel_account_menu_hides_trial_button(self):
        from handlers.start import _send_main_menu
        target = SimpleNamespace()
        with (
            patch("handlers.start._user_state", new=AsyncMock(return_value="existing")),
            patch("handlers.start.main_menu_existing", wraps=__import__("keyboards").main_menu_existing) as menu,
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await _send_main_menu(object(), target, 123, "User")
        actions = callbacks(send.await_args.args[3])
        self.assertNotIn("trial_free", actions)
        menu.assert_called_once_with(trial_used=True)

    async def test_active_panel_account_without_local_key_shows_expiry_limit_and_subscription_button(self):
        from handlers.start import _send_main_menu
        now = 1_800_000_000
        target = SimpleNamespace()
        panel_client = {
            "enable": True,
            "expiry_time": (now + 86400) * 1000,
            "limit_hwid": 2,
            "limit_ip": 0,
        }
        with (
            patch("handlers.start._user_state", new=AsyncMock(return_value="active")),
            patch("handlers.start.get_user_keys", new=AsyncMock(return_value=[])),
            patch("handlers.start.time.time", return_value=now),
            patch("xui_client.get_xui_client_details", new=AsyncMock(return_value=panel_client)),
            patch("constants.format_timestamp", return_value="09.03.2027"),
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await _send_main_menu(object(), target, 123, "User")

        self.assertEqual(
            send.await_args.args[2],
            "<b>ByMeVPN</b>\nVPN для телефона и компьютера.\n<blockquote>Подписка активна</blockquote>",
        )
        first_button = send.await_args.args[3].inline_keyboard[0][0]
        self.assertEqual(first_button.text, "Подписка")
        self.assertEqual(first_button.callback_data, "my_keys")
        self.assertEqual(first_button.style, "primary")

    async def test_trial_delivery_edits_the_originating_screen(self):
        from subscription import _send_delivery_message
        from bot_assets import KEY

        bot = object()
        target = object()
        with (
            patch("subscription.send_or_edit", new=AsyncMock()) as edit,
        ):
            delivered = await _send_delivery_message(
                bot, 123, "<b>Пробный период активирован</b>", "https://example.test/sub",
                edit_target=target,
            )

        self.assertTrue(delivered)
        edit.assert_awaited_once()
        self.assertIs(edit.await_args.args[0], bot)
        self.assertIs(edit.await_args.args[1], target)
        self.assertNotIn("photo", edit.await_args.kwargs)

    async def test_paid_delivery_keeps_the_approved_artwork(self):
        from subscription import _send_delivery_message
        from bot_assets import MENU

        bot = SimpleNamespace(send_message=AsyncMock())
        with (
            patch("subscription.send_or_edit", new=AsyncMock()) as edit,
            patch("subscription.send_photo_message", new=AsyncMock()) as send_photo,
        ):
            delivered = await _send_delivery_message(bot, 123, "Подписка", "https://example.test/sub")

        self.assertTrue(delivered)
        edit.assert_not_awaited()
        send_photo.assert_awaited_once()
        self.assertEqual(send_photo.await_args.args[2], MENU)
        self.assertEqual(send_photo.await_args.args[3], "Подписка")
        bot.send_message.assert_not_awaited()

    async def test_trial_handler_delivers_into_the_callback_message(self):
        from types import SimpleNamespace
        from handlers.start import _start_free_trial

        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=123),
            message=SimpleNamespace(answer=AsyncMock()),
        )
        bot = object()
        base_time = 1_800_000_000
        with (
            patch("handlers.start.safe_answer", new=AsyncMock()),
            patch("handlers.start.has_trial_used", new=AsyncMock(return_value=False)),
            patch("handlers.start.has_ever_had_key", new=AsyncMock(return_value=False)),
            patch("handlers.start.get_user_keys", new=AsyncMock(return_value=[])),
            patch("handlers.start.has_active_subscription", new=AsyncMock(return_value=False)),
            patch("xui_client.get_xui_client_details", new=AsyncMock(side_effect=[None, {
                "enable": True, "expiry_time": (base_time + 3 * 86400) * 1000,
            }])),
            patch("handlers.start.get_trial_claim_reservation", new=AsyncMock(return_value=None)),
            patch("handlers.start.reserve_trial_claim", new=AsyncMock(return_value="claim-1")),
            patch("subscription.deliver_key", new=AsyncMock(return_value=True)) as deliver,
            patch("xui_client.get_xui_devices", new=AsyncMock(return_value={
                "limit_hwid": 2, "limit_ip": 0, "devices": [],
            })),
            patch("handlers.start.complete_trial_claim", new=AsyncMock(return_value=True)),
            patch("handlers.start.time.time", return_value=base_time),
            patch("database.log_analytics_event", new=AsyncMock()),
        ):
            await _start_free_trial(bot, callback)

        self.assertIs(deliver.await_args.kwargs["delivery_target"], callback)
        callback.message.answer.assert_not_awaited()

    def test_home_labels_for_subscriber(self):
        menu = main_menu_with_keys(trial_used=True)
        self.assertEqual(
            [b.text for row in menu.inline_keyboard for b in row],
            ["Подписка", "Тарифы и цены", "Бесплатные дни", "О сервисе", "Поддержка"],
        )

    def test_tariff_screen_shows_terms_without_device_tier_controls(self):
        actions = callbacks(tariff_selection_kb(devices=5))
        self.assertEqual(
            [a for a in actions if a.startswith("tariff_")],
            ["tariff_1_5", "tariff_3_5", "tariff_6_5", "tariff_12_5"],
        )
        self.assertFalse(any(a.startswith("devtier_") for a in actions))

    def test_users_without_a_subscription_do_not_see_connection_guide_or_account_switch(self):
        for markup in (main_menu_new_user(), main_menu_existing()):
            actions = callbacks(markup)
            self.assertNotIn("connection_guide", actions)
            self.assertNotIn("auth_existing_client", actions)

    def test_main_menu_uses_distinct_primary_and_secondary_actions(self):
        for markup in (main_menu_new_user(), main_menu_existing(), main_menu_with_keys()):
            rows = markup.inline_keyboard
            self.assertEqual(rows[-1][0].text, "О сервисе")
            self.assertEqual(rows[-1][0].callback_data, "about")
            self.assertEqual(rows[-1][1].text, "Поддержка")
            self.assertIsNone(rows[-1][1].callback_data)
            self.assertEqual(rows[-1][1].url, "https://t.me/ByMeVPNSupportBot")
            buttons = [button for row in rows for button in row]
            by_action = {button.callback_data: button for button in buttons}
            self.assertEqual(by_action["about"].style, "primary")
            self.assertEqual(by_action["buy_vpn"].style, "primary")
            self.assertEqual(by_action["free_vpn"].style, "primary")
        menu = main_menu_with_keys()
        self.assertEqual([len(row) for row in menu.inline_keyboard], [1, 1, 1, 2])
        self.assertEqual(menu.inline_keyboard[0][0].style, "primary")
        self.assertEqual(menu.inline_keyboard[0][0].callback_data, "my_keys")
        self.assertEqual(menu.inline_keyboard[0][0].style, "primary")
        used_trial = main_menu_existing(trial_used=True)
        self.assertNotIn("trial_free", callbacks(used_trial))
        self.assertIn("trial_free", callbacks(main_menu_new_user()))

    def test_expired_or_active_key_menu_keeps_guide_inside_key_flow(self):
        actions = callbacks(main_menu_with_keys(trial_used=True))
        self.assertNotIn("connection_guide", actions)
        self.assertNotIn("auth_existing_client", actions)
        self.assertIn("free_vpn", actions)
        self.assertNotIn("ad_program", actions)

    async def test_free_vpn_hub_has_no_gift_section_or_manual_check_button(self):
        from types import SimpleNamespace
        from handlers.start import _render_free_vpn
        callback = SimpleNamespace(from_user=SimpleNamespace(id=123))
        with (
            patch("database.log_analytics_event", new=AsyncMock()),
            patch("database.get_channel_subscription_bonus_status", new=AsyncMock(return_value=None)),
            patch("database.get_active_automated_giveaway", new=AsyncMock(return_value=None)),
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await _render_free_vpn(callback, None)
        text = send.call_args.args[2]
        markup = send.call_args.args[3]
        buttons = [button for row in markup.inline_keyboard for button in row]
        self.assertIn("+5 дней за друга", text)
        self.assertNotIn("+30 за первую оплату", text)
        self.assertIn("50% с первой оплаты друга — на ваш баланс", text)
        self.assertNotIn("друг получает +5 дней", text.casefold())
        self.assertIn("начислим 15 дней VPN", text)
        self.assertIn("до 1 года VPN", text)
        self.assertNotIn("Пробник", text)
        self.assertNotIn("Telegram Stars", text)
        self.assertNotIn("зависит от числа подписчиков", text)
        self.assertEqual(len(buttons), 4)
        self.assertTrue(buttons[0].url.startswith("https://t.me/"))
        self.assertEqual(callbacks(markup), ["partner", "ad_program", "back_to_menu"])
        self.assertNotIn("channel_bonus_check", callbacks(markup))

    async def test_opening_free_days_checks_membership_without_a_check_button(self):
        from types import SimpleNamespace
        from handlers.start import cb_free_vpn
        callback = SimpleNamespace(from_user=SimpleNamespace(id=123))
        bot = object()
        with patch("handlers.start.cb_channel_bonus_check", new=AsyncMock()) as check:
            await cb_free_vpn(callback, bot)
        check.assert_awaited_once_with(callback, bot, silent=True)

    async def test_ad_bonus_retry_uses_same_idempotent_grant_and_keeps_application_open(self):
        from types import SimpleNamespace
        from handlers.ad_program import cb_ad_admin_approve

        app = {
            "id": 71,
            "user_id": 123,
            "status": "post_submitted",
            "bonus_months": 2,
        }
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=1),
            data="ad_admin_approve:71",
            message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()),
        )
        bot = SimpleNamespace()
        with (
            patch("handlers.ad_program._is_admin", return_value=True),
            patch("handlers.ad_program.safe_answer", new=AsyncMock()),
            patch("handlers.ad_program.get_ad_application_by_id", new=AsyncMock(side_effect=[app, {**app, "status": "grant_pending"}])),
            patch("handlers.ad_program.update_ad_application", new=AsyncMock(return_value=True)) as update,
            patch("handlers.ad_program.get_user_keys", new=AsyncMock(return_value=[])),
            patch("subscription.deliver_key", new=AsyncMock(side_effect=[False, True])) as deliver,
            patch("handlers.ad_program.log_ad_audit", new=AsyncMock()),
            patch("handlers.ad_program.log_ad_analytics_event", new=AsyncMock()),
            patch("handlers.ad_program.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_ad_admin_approve(callback, bot)
            self.assertIn("пока не выдан", send.await_args.args[2])
            await cb_ad_admin_approve(callback, bot)

        self.assertEqual(deliver.await_count, 2)
        for call in deliver.await_args_list:
            self.assertEqual(call.kwargs["payload"], "ad_bonus_71")
            self.assertEqual(call.kwargs["method"], "ad_bonus")
            self.assertEqual(call.kwargs["amount"], 0)
            self.assertEqual(call.kwargs["days"], 60)
        self.assertEqual(update.await_args_list[0].kwargs["status"], "grant_pending")
        self.assertEqual(update.await_args_list[-1].kwargs["status"], "approved")

    async def test_ad_admin_is_not_told_application_closed_if_status_update_failed(self):
        from types import SimpleNamespace
        from handlers.ad_program import cb_ad_admin_approve
        app = {"id": 72, "user_id": 123, "status": "post_submitted", "bonus_months": 2}
        callback = SimpleNamespace(from_user=SimpleNamespace(id=1), data="ad_admin_approve:72")
        with (
            patch("handlers.ad_program._is_admin", return_value=True),
            patch("handlers.ad_program.safe_answer", new=AsyncMock()),
            patch("handlers.ad_program.get_ad_application_by_id", new=AsyncMock(side_effect=[app, {**app, "status": "grant_pending"}])),
            patch("handlers.ad_program.update_ad_application", new=AsyncMock(side_effect=[True, False])),
            patch("handlers.ad_program._deliver_verified_ad_reward", new=AsyncMock(return_value=True)),
            patch("handlers.ad_program.send_with_photo", new=AsyncMock()) as send,
            patch("handlers.ad_program.log_ad_audit", new=AsyncMock()),
            patch("handlers.ad_program.log_ad_analytics_event", new=AsyncMock()),
        ):
            await cb_ad_admin_approve(callback, SimpleNamespace())
        self.assertIn("сверк", send.await_args.args[2].lower())

    def test_guide_device_selector_uses_compact_two_column_rows(self):
        from app_links import render_connection_choice_page
        page = render_connection_choice_page("https://panel.example/sub/test")
        for platform in ("android", "ios", "windows", "linux"):
            self.assertIn(platform, page)
        self.assertIn("Рекомендуем", page)

    def test_additional_platforms_keep_mac_and_tv_accessible(self):
        from app_links import render_connection_choice_page
        page = render_connection_choice_page("https://panel.example/sub/test")
        self.assertIn("macos", page)
        self.assertIn("Hiddify", page)
        self.assertIn("v2rayN", page)

    async def test_referral_start_uses_a_welcome_variant(self):
        from types import SimpleNamespace
        from handlers.start import _send_main_menu

        with (
            patch("handlers.start._user_state", new=AsyncMock(return_value="new")),
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await _send_main_menu(SimpleNamespace(), SimpleNamespace(), 123, "Алексей", is_new_referral=True)
        welcome = send.call_args.args[2]
        self.assertIn("<b>ByMeVPN</b>", welcome)
        self.assertIn("Вы пришли по приглашению", welcome)
        self.assertIn("3 дня бесплатно", welcome)
        self.assertIn("Нажмите «Начать бесплатно»", welcome)
        self.assertIn("бот отправит ссылку для подключения", welcome)

    def test_key_settings_hide_destructive_action(self):
        markup = key_settings_kb(9)
        actions = callbacks(markup)
        self.assertNotIn("rf_apps_guide:9", actions)
        self.assertNotIn("key_delete:9", actions)
        self.assertNotIn("key_reissue_confirm:9", actions)
        self.assertNotIn("payment_history", actions)
        self.assertNotIn("key_history", actions)
        self.assertEqual(actions, ["manage_payment_methods:9", "key_info:9"])

    async def test_referral_offer_separates_rewards_link_and_statistics(self):
        from types import SimpleNamespace
        from handlers.partner import cb_partner

        callback = SimpleNamespace(from_user=SimpleNamespace(id=123))
        bot = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="ByMeVPNbot")))
        with (
            patch("handlers.partner.safe_answer", new=AsyncMock()),
            patch("handlers.partner.get_referral_stats_enhanced", new=AsyncMock(return_value={
                "total_registrations": 1, "total_clicks": 1, "total_bonus_days": 15,
                "active_clients": 1, "paid_clients": 1,
            })),
            patch("referral_system_new.retry_pending_signup_bonuses", new=AsyncMock(return_value=0)),
            patch("handlers.partner.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_partner(callback, bot)

        text = send.call_args.args[2]
        self.assertIn("<b>Партнёрская программа</b>", text)
        self.assertIn("+5 дней VPN за каждого друга", text)
        self.assertNotIn("+30 дней за первую оплату", text)
        self.assertIn("50% с первой оплаты друга — на ваш баланс", text)
        self.assertNotIn("Пробник", text)
        self.assertNotIn("Telegram Stars", text)
        self.assertNotIn("Бонусами начислено:", text)
        self.assertIn("Приглашено: 1", text)
        self.assertIn("Оплатили: 1", text)
        self.assertIn("Баланс: 0 ₽", text)
        buttons = [b for row in send.call_args.args[3].inline_keyboard for b in row]
        copied = next(b for b in buttons if b.text == "Скопировать ссылку")
        self.assertEqual(copied.copy_text.text, "https://t.me/ByMeVPNbot?start=123")
        self.assertIn("<b>Ваша ссылка</b>\n<code>https://t.me/ByMeVPNbot?start=123</code>", text)
        self.assertFalse(any(b.callback_data == "partner_referrals_list" for b in buttons))
        self.assertFalse(any(b.text == "Скопировать текст для канала" for b in buttons))

    def test_back_is_full_width_and_support_is_not_mixed_into_navigation(self):
        back = back_to_menu().inline_keyboard
        self.assertEqual(len(back), 1)
        self.assertEqual(len(back[0]), 1)
        self.assertEqual(back[0][0].callback_data, "back_to_menu")

        for markup in (tariff_selection_kb(),):
            for row in markup.inline_keyboard:
                self.assertFalse(any(button.url for button in row))

    def test_tariff_grid_shows_monthly_price_and_semantic_button_colors(self):
        with patch.dict(os.environ, {"BOT_PREMIUM_BUTTON_ICONS": "1"}):
            markup = tariff_selection_kb()
        tariff_buttons = [
            button for row in markup.inline_keyboard for button in row
            if button.callback_data and button.callback_data.startswith("tariff_")
        ]
        three_months = next(button for button in tariff_buttons if button.callback_data == "tariff_3_2")
        self.assertEqual("3 месяца · 79 ₽/мес · 237 ₽", three_months.text)
        self.assertNotIn("%", three_months.text)
        self.assertEqual(three_months.icon_custom_emoji_id, "5983399041197675256")
        self.assertEqual(three_months.style, "primary")
        self.assertEqual([button.style for button in tariff_buttons], ["primary", "primary", "primary", "primary"])

    async def test_saved_sbp_method_without_title_is_still_manageable(self):
        sub = {
            "payment_method_id": "opaque-test-value",
            "payment_method_title": "",
            "payment_method_type": "sbp",
            "status": "active",
            "amount_rub": 89,
            "months": 1,
            "days": 30,
            "devices": 2,
        }
        with (
            patch("database.get_auto_renew_subscription", new=AsyncMock(return_value=sub)),
            patch("database.get_user_keys", new=AsyncMock(return_value=[{"id": 5, "expiry": 1_800_000_000}])),
            patch("handlers.keys.get_key_by_id", new=AsyncMock(return_value={"user_id": 123, "expiry": 1_800_000_000})),
        ):
            loaded, title, _ = await _load_autorenew_context(123, 5)

        self.assertIs(loaded, sub)
        self.assertEqual(title, "Счёт СБП")
        text = _get_payment_methods_text(card_title=title, sub=sub)
        self.assertIn("Статус: <b>Включено</b>", text)
        self.assertIn("Счёт СБП", text)
        actions = callbacks(manage_payment_methods_kb(
            card_title=title,
            key_id=5,
            has_card=bool(sub["payment_method_id"]),
            autorenew_active=True,
        ))
        self.assertIn("autorenew_unbind_prompt:5", actions)

    def test_card_controls_distinguish_resume_from_unlink(self):
        active = callbacks(manage_payment_methods_kb(
            card_title="*1234", key_id=5, has_card=True, autorenew_active=True,
        ))
        self.assertIn("autorenew_unbind_prompt:5", active)
        self.assertNotIn("autorenew_enable:5", active)
        self.assertNotIn("card_toggle_check:5:1", active)

        inactive = callbacks(manage_payment_methods_kb(
            card_title="*1234", key_id=5, has_card=True, autorenew_active=False,
        ))
        self.assertIn("autorenew_enable:5", inactive)
        self.assertIn("autorenew_unbind_prompt:5", inactive)

    async def test_saved_card_removal_prompt_matches_billing_state(self):
        from handlers.keys import cb_autorenew_unbind_prompt

        for sub, expected, button_label in (
            ({"status": "active"}, "Отключить автопродление?", "Отключить автопродление"),
            ({"status": "cancelled"}, "Удалить сохранённый способ оплаты?", "Удалить сохранённый способ оплаты"),
        ):
            callback = SimpleNamespace(
                data="autorenew_unbind_prompt:5",
                from_user=SimpleNamespace(id=123),
            )
            with (
                patch("handlers.keys.safe_answer", new=AsyncMock()),
                patch("handlers.keys._load_autorenew_context",
                      new=AsyncMock(return_value=(sub, "*1234", "31.12.2026"))),
                patch("handlers.keys.send_or_edit", new=AsyncMock()) as send,
            ):
                await cb_autorenew_unbind_prompt(callback, object())
            self.assertIn(expected, send.await_args.args[2])
            markup = send.await_args.args[3]
            self.assertEqual(markup.inline_keyboard[0][0].text, button_label)




class AdApplicationCallbackValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_malformed_customer_application_callbacks_are_rejected(self):
        from handlers.ad_program import cb_ad_get_post, cb_ad_submit_post

        cases = (
            ("ad_get_post:not-a-number", cb_ad_get_post, False),
            ("ad_submit_post:999999999999999999999999999999999999", cb_ad_submit_post, True),
        )
        for callback_data, handler, needs_state in cases:
            callback = SimpleNamespace(data=callback_data, from_user=SimpleNamespace(id=123))
            with (
                patch("handlers.ad_program.safe_answer", new=AsyncMock()) as answer,
                patch("handlers.ad_program.get_ad_application_by_id", new=AsyncMock()) as lookup,
            ):
                if needs_state:
                    await handler(callback, MagicMock(), MagicMock())
                else:
                    await handler(callback, MagicMock())
            answer.assert_awaited_once_with(callback, "Неверный номер заявки.", alert=True)
            lookup.assert_not_awaited()

    def test_application_callback_id_parser_rejects_invalid_values(self):
        from handlers.ad_program import _parse_application_callback_id

        self.assertEqual(_parse_application_callback_id("ad_get_post:42"), 42)
        self.assertEqual(_parse_application_callback_id("ad_submit_post:7"), 7)
        for value in ("ad_get_post:0", "ad_get_post:-1", "ad_get_post:x",
                      "ad_submit_post:999999999999999999999999999999999999",
                      "other:42", "ad_get_post:"):
            self.assertIsNone(_parse_application_callback_id(value))

if __name__ == "__main__":
    unittest.main()
