"""Customer lifecycle and help-path UX: user actions stay one tap away."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from keyboards import main_menu_expired


def actions(markup):
    return [button.callback_data for row in markup.inline_keyboard for button in row]


class CustomerNavigationTests(unittest.IsolatedAsyncioTestCase):
    def test_expired_single_key_renews_directly(self):
        markup = main_menu_expired(key_ids=[7])
        self.assertEqual(actions(markup)[0], "key_renew:7")
        self.assertNotIn("trial_free", actions(markup))
        self.assertIn("free_vpn", actions(markup))
        self.assertIsNone(markup.inline_keyboard[-1][-1].callback_data)
        self.assertEqual(markup.inline_keyboard[-1][-1].url, "https://t.me/ByMeVPNSupportBot")

    def test_expired_multiple_keys_choose_subscription_first(self):
        self.assertEqual(actions(main_menu_expired(key_ids=[7, 8]))[0], "my_keys")
        self.assertNotIn("key_renew:7", actions(main_menu_expired(key_ids=[7, 8])))

    def test_expired_without_key_can_choose_plan_without_renewal(self):
        markup = main_menu_expired(key_ids=[])
        self.assertEqual(actions(markup)[0], "buy_vpn")
        self.assertFalse(any(
            action and action.startswith("key_renew:")
            for action in actions(markup)
        ))

    def test_expired_no_key_can_choose_plan(self):
        self.assertEqual(actions(main_menu_expired(key_ids=[]))[0], "buy_vpn")

    async def test_expired_home_renews_single_subscription_directly(self):
        from handlers.start import _send_main_menu
        user = SimpleNamespace()
        with (
            patch("handlers.start._user_state", new=AsyncMock(return_value="expired")),
            patch("handlers.start.get_user_keys", new=AsyncMock(return_value=[
                {"id": 7, "expiry": 100},
            ])),
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await _send_main_menu(object(), user, 123, "Аня")
        keys = actions(send.await_args.args[3])
        self.assertEqual(keys[0], "key_renew:7")
        self.assertNotIn("trial_free", keys)

    async def test_expired_home_points_to_subscription_details(self):
        from handlers.start import _send_main_menu
        user = SimpleNamespace()
        with (
            patch("handlers.start._user_state", new=AsyncMock(return_value="expired")),
            patch("handlers.start.get_user_keys", new=AsyncMock(return_value=[
                {"id": 3, "expiry": 100}, {"id": 7, "expiry": 700},
            ])),
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await _send_main_menu(object(), user, 123, "Аня")
        keys = actions(send.await_args.args[3])
        self.assertEqual(keys[0], "my_keys")
        self.assertNotIn("trial_free", keys)

    async def test_help_has_direct_connection_and_subscription_paths(self):
        from keyboards import main_menu_with_keys, key_detail_kb
        menu = main_menu_with_keys(trial_used=True)
        self.assertIn("my_keys", actions(menu))
        self.assertFalse(any(action == "support" for action in actions(menu)))
        self.assertEqual(menu.inline_keyboard[-1][-1].url, "https://t.me/ByMeVPNSupportBot")
        detail = key_detail_kb(7)
        self.assertIn("key_instructions:7", actions(detail))
        self.assertIn("key_devices:7", actions(detail))

    def test_tiktok_guide_is_nested_under_connection_instructions(self):
        from keyboards import key_detail_kb, main_menu_with_keys
        active = actions(key_detail_kb(7))
        expired = actions(key_detail_kb(7, is_active=False))
        home = actions(main_menu_with_keys(trial_used=True))

        self.assertNotIn("key_tiktok:7", active)
        self.assertIn("key_renew:7", active)
        self.assertIn("key_devices:7", active)
        self.assertIn("manage_payment_methods:7", active)
        self.assertNotIn("key_tiktok:7", expired)
        self.assertNotIn("key_tiktok:7", home)

    async def test_tiktok_guide_is_available_from_connection_instructions(self):
        from handlers.keys import _open_connect_page
        key = {
            "id": 7, "user_id": 123, "expiry": 1_900_000_000,
            "key": "https://panel.example/sub/7",
        }
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=123, first_name="User"),
            answer=AsyncMock(),
            message=SimpleNamespace(answer=AsyncMock()),
        )
        with (
            patch("handlers.keys.get_key_by_id", new=AsyncMock(return_value=key)),
            patch("app_links.build_user_connect_page_url", new=AsyncMock(return_value="https://connect.example/")),
        ):
            await _open_connect_page(callback, 7)
        markup = callback.message.answer.await_args.kwargs["reply_markup"]
        self.assertIn("key_tiktok:7", [
            button.callback_data for row in markup.inline_keyboard for button in row
        ])

class PromotionalControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_optin_returns_to_notification_preferences(self):
        from handlers.marketing import cb_marketing_optin
        callback = SimpleNamespace(from_user=SimpleNamespace(id=123))
        with (
            patch("handlers.marketing.safe_answer", new=AsyncMock()),
            patch("handlers.marketing.set_promotional_opt_out", new=AsyncMock()) as update,
            patch("handlers.marketing.is_promotional_opted_out", new=AsyncMock(return_value=False)),
            patch("handlers.marketing.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_marketing_optin(callback, object())
        update.assert_awaited_once_with(123, False)
        text = send.await_args.args[2]
        keyboard = send.await_args.args[3]
        self.assertIn("Сервисные сообщения", text)
        self.assertIn("marketing_optout", actions(keyboard))
        self.assertEqual(actions(keyboard)[-1], "my_keys")


if __name__ == "__main__":
    unittest.main()
