"""Regression tests for the subscription expiry and white-list customer copy."""
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from constants import format_expiry_msk


def buttons(markup):
    return [button for row in markup.inline_keyboard for button in row]


class SubscriptionExpiryCopyTests(unittest.IsolatedAsyncioTestCase):
    async def test_key_details_use_subscription_icon_for_expiry(self):
        from handlers.keys import _key_info_content

        key = {
            "id": 15,
            "user_id": 123,
            "expiry": int(time.time()) + 86400,
            "limit_ip": 2,
            "key": "",
        }
        text, _ = await _key_info_content(123, key)

        self.assertIn("🔑 Действует до:", text)
        self.assertNotIn("🔄 Действует до:", text)

    async def test_panel_recovery_fallback_keeps_full_moscow_expiry(self):
        from handlers.keys import cb_my_keys

        expiry = 1_800_000_000
        panel = {
            "enable": True,
            "expiry_time": expiry * 1000,
            "subscription_url": "https://vpn.example/subscription",
        }
        callback = SimpleNamespace(from_user=SimpleNamespace(id=123))
        with (
            patch("handlers.keys.safe_answer", new=AsyncMock()),
            patch("handlers.keys.get_user_keys", new=AsyncMock(return_value=[])),
            patch("xui_client.get_xui_client_details", new=AsyncMock(return_value=panel)),
            patch("panel_recovery.restore_panel_only_subscription", new=AsyncMock(return_value=None)),
            patch("app_links.build_user_connect_page_url", new=AsyncMock(return_value="https://connect.example/c")),
            patch("handlers.keys.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_my_keys(callback, object())

        text = send.await_args.args[2]
        self.assertIn(f"🔑 Действует до: <b>{format_expiry_msk(expiry)}</b>", text)
        self.assertNotIn("Действует до: <b>24.01.2027</b>", text)


class WhiteListCopyTests(unittest.IsolatedAsyncioTestCase):
    def callback(self, data):
        return SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=123),
        )

    async def test_white_list_overview_is_minimal_and_keeps_purchase_gate(self):
        from handlers.buy import cb_whitelist_view

        with (
            patch("handlers.buy.safe_answer", new=AsyncMock()),
            patch("handlers.buy.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_whitelist_view(self.callback("whitelist_shop"), object())

        text = send.await_args.args[2]
        self.assertIn("<b>Белые списки</b>", text)
        self.assertIn("Обход глушилок и белых списков, иностранный трафик работает везде.", text)
        self.assertIn("🔑 Основной VPN-трафик безлимитный.", text)
        self.assertIn("Дополнительные пакеты трафика можно приобрести только при активной подписке ByMeVPN.", text)
        self.assertIn("<blockquote>", text)
        self.assertIn("whitelist_buy:10", [b.callback_data for b in buttons(send.await_args.args[3])])

    async def test_white_list_checkout_copy_keeps_all_three_payment_providers(self):
        from handlers.buy import cb_whitelist_buy

        callback = self.callback("whitelist_buy:10")
        with (
            patch("handlers.buy.safe_answer", new=AsyncMock()),
            patch("database.has_active_subscription", new=AsyncMock(return_value=True)),
            patch("app_links.build_whitelist_checkout_url", side_effect=lambda user_id, gb, provider: f"https://checkout.example/{provider}/{gb}"),
            patch("handlers.buy.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_whitelist_buy(callback, object())

        text = send.await_args.args[2]
        self.assertIn("🌐 <b>Белые списки · 10 ГБ</b>", text)
        self.assertNotIn("Дополнительный трафик для доступа к разрешённым сервисам при ограничениях мобильного интернета.", text)
        self.assertIn("<b>К оплате: 39 ₽</b>", text)
        self.assertIn("💳 Выберите способ оплаты.", text)
        self.assertNotIn("<blockquote>", text)

        provider_buttons = buttons(send.await_args.args[3])
        self.assertEqual(len([b for b in provider_buttons if b.url]), 3)
        self.assertTrue(all(b.url.startswith("https://checkout.example/") for b in provider_buttons if b.url))


if __name__ == "__main__":
    unittest.main()
