"""Regression contracts for the V3 Telegram button design."""
import os
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from bot_style import themed_button, ICON_IDS
from keyboards import (
    main_menu_with_keys, main_menu_new_user, tariff_selection_kb,
    key_detail_kb, key_device_detail_kb,
)


def buttons(keyboard):
    return [button for row in keyboard.inline_keyboard for button in row]


class PremiumButtonDesignTests(unittest.IsolatedAsyncioTestCase):
    def test_core_menu_has_one_primary_action_and_semantic_icons(self):
        with patch.dict(os.environ, {"BOT_PREMIUM_BUTTON_ICONS": "1"}):
            menu = main_menu_with_keys(trial_used=True)
        by_callback = {button.callback_data: button for button in buttons(menu)}
        self.assertEqual(by_callback["my_keys"].style, "primary")
        self.assertEqual(by_callback["buy_vpn"].style, "primary")
        self.assertEqual(by_callback["my_keys"].icon_custom_emoji_id, "6005570495603282482")
        self.assertEqual(by_callback["buy_vpn"].icon_custom_emoji_id, "5983399041197675256")
        self.assertEqual(by_callback["free_vpn"].icon_custom_emoji_id, ICON_IDS["free"])

    def test_support_and_about_are_neutral_secondary_navigation(self):
        menu = main_menu_with_keys()
        by_callback = {button.callback_data: button for button in buttons(menu) if button.callback_data}
        self.assertIn("about", by_callback)
        self.assertEqual(by_callback["about"].style, "primary")
        self.assertEqual(menu.inline_keyboard[-1][0].text, "О сервисе")
        self.assertEqual(menu.inline_keyboard[-1][1].text, "Поддержка")
        self.assertIsNone(menu.inline_keyboard[-1][1].callback_data)
        self.assertEqual(menu.inline_keyboard[-1][1].url, "https://t.me/ByMeVPNSupportBot")
        self.assertEqual(by_callback["my_keys"].style, "primary")

    def test_trial_and_destructive_actions_are_distinct(self):
        with patch.dict(os.environ, {"BOT_PREMIUM_BUTTON_ICONS": "1"}):
            new_menu = main_menu_new_user()
        trial = buttons(new_menu)[0]
        free_days = next(b for b in buttons(new_menu) if b.callback_data == "free_vpn")
        self.assertEqual(trial.callback_data, "paid_trial")
        self.assertEqual(trial.text, "7 дней + 1 ГБ белых списков · 10 ₽")
        self.assertEqual(trial.style, "success")
        from bot_style import ICON_IDS
        self.assertEqual(trial.icon_custom_emoji_id, ICON_IDS["coupon"])
        self.assertNotEqual(trial.icon_custom_emoji_id, free_days.icon_custom_emoji_id)
        delete = themed_button(text="Удалить", callback_data="key_device_delete:5:10")
        back = themed_button(text="Назад", callback_data="back_to_menu")
        self.assertEqual(delete.style, "danger")
        self.assertEqual(back.style, "primary")

    def test_legacy_back_buttons_use_blue_navigation_style(self):
        with patch.dict(os.environ, {"BOT_PREMIUM_BUTTON_ICONS": "1"}):
            for title in ("🔙 Главное меню", "🏠 Главное меню", "← Назад", "◀️ Назад"):
                button = themed_button(text=title, callback_data="admin_menu")
                self.assertEqual(button.style, "primary")
                self.assertEqual(button.icon_custom_emoji_id, "5875082500023258804")
                self.assertNotIn("Главное менюГлавное меню", button.text)

    def test_custom_icons_can_be_disabled_without_changing_callbacks(self):
        with patch.dict(os.environ, {"BOT_PREMIUM_BUTTON_ICONS": "0"}):
            off = main_menu_with_keys()
        with patch.dict(os.environ, {"BOT_PREMIUM_BUTTON_ICONS": "1"}):
            on = main_menu_with_keys()
        self.assertEqual([b.callback_data for b in buttons(off)], [b.callback_data for b in buttons(on)])
        self.assertTrue(all(b.icon_custom_emoji_id is None for b in buttons(off)))
        self.assertTrue(any(b.icon_custom_emoji_id for b in buttons(on)))

    async def test_help_topics_cover_payments_and_devices(self):
        from keyboards import key_detail_kb, key_settings_kb
        key = [b.callback_data for b in buttons(key_detail_kb(7))]
        settings = [b.callback_data for b in buttons(key_settings_kb(7))]
        self.assertIn("key_devices:7", key)
        self.assertIn("key_renew:7", key)
        self.assertIn("manage_payment_methods:7", key)
        self.assertIn("manage_payment_methods:7", settings)

    def test_existing_tariffs_and_key_actions_remain_intact(self):
        tariffs = [b.callback_data for b in buttons(tariff_selection_kb(devices=5))]
        self.assertEqual([s for s in tariffs if s and s.startswith("devtier_")], [])
        self.assertEqual([s for s in tariffs if s and s.startswith("tariff_")], ["tariff_1_5","tariff_3_5","tariff_6_5","tariff_12_5"])
        with (
            patch("app_links.BOT_TOKEN", "test-bot-token"),
            patch("app_links.APP_CONNECT_PAGE_URL", "https://example.test:8443"),
        ):
            key = buttons(key_detail_kb(42, subscription_url="https://example.com/sub/42"))
        self.assertTrue(any(b.url and "/connect?ticket=" in b.url for b in key))
        self.assertIn("key_renew:42", [b.callback_data for b in key])
        device = [b.callback_data for b in buttons(key_device_detail_kb(42,3))]
        self.assertIn("key_device_delete_prompt:42:3",device)


if __name__ == "__main__":
    unittest.main()
