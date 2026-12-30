"""Customer-facing screens use the welcome, payment, or New Year MP4 animation."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot_assets


class TestSectionArtwork(unittest.IsolatedAsyncioTestCase):
    def test_only_three_approved_clips_are_routed(self):
        self.assertEqual(bot_assets.MENU, bot_assets.NEW_YEAR)
        self.assertEqual(bot_assets.ABOUT, bot_assets.NEW_YEAR)
        self.assertEqual(bot_assets.SUPPORT, bot_assets.NEW_YEAR)
        self.assertEqual(bot_assets.FREE_VPN, bot_assets.NEW_YEAR)
        self.assertEqual(bot_assets.REFERRALS, bot_assets.NEW_YEAR)
        self.assertEqual(bot_assets.AD_PROGRAM, bot_assets.NEW_YEAR)
        self.assertEqual(bot_assets.MY_INVITATIONS, bot_assets.NEW_YEAR)
        self.assertEqual(bot_assets.PLANS, bot_assets.NEW_YEAR)
        self.assertEqual(bot_assets.KEY, bot_assets.NEW_YEAR)
        self.assertEqual(bot_assets.DEVICES, bot_assets.NEW_YEAR)
        self.assertEqual(bot_assets.CONNECTION, bot_assets.NEW_YEAR)
        self.assertEqual(bot_assets.LEGAL, bot_assets.NEW_YEAR)
        self.assertNotEqual(bot_assets.WELCOME, bot_assets.NEW_YEAR)
        self.assertNotEqual(bot_assets.PAYMENT, bot_assets.NEW_YEAR)
        self.assertEqual(bot_assets.RENEWAL, bot_assets.PAYMENT)
        self.assertEqual(bot_assets.PROMO_CODE, bot_assets.PAYMENT)
        self.assertEqual(bot_assets.AUTO_RENEWAL, bot_assets.PAYMENT)
        self.assertEqual(bot_assets.display_animation(bot_assets.WELCOME), bot_assets.WELCOME)
        self.assertEqual(bot_assets.display_animation(bot_assets.PAYMENT), bot_assets.PAYMENT)
        self.assertEqual(bot_assets.display_animation("/tmp/not-a-section.gif"), bot_assets.NEW_YEAR)
        self.assertEqual(bot_assets.display_animation(None), bot_assets.NEW_YEAR)

    def test_only_the_three_approved_animation_assets_exist(self):
        names = {bot_assets.WELCOME, bot_assets.NEW_YEAR, bot_assets.PAYMENT}
        self.assertEqual(len(names), 3)
        for value in names:
            path = Path(value)
            self.assertTrue(path.is_file(), path)
            data = path.read_bytes()
            self.assertEqual(data[4:8], b"ftyp")
            self.assertGreater(len(data), 1_000)

    async def test_new_user_main_menu_uses_welcome_animation(self):
        from handlers.start import _send_main_menu
        with (
            patch("handlers.start._user_state", new=AsyncMock(return_value="new")),
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await _send_main_menu(object(), SimpleNamespace(), 5, "New user")
        self.assertEqual(send.call_args.kwargs["photo"], bot_assets.WELCOME)

    async def test_existing_user_main_menu_uses_new_year_animation(self):
        from handlers.start import _send_main_menu
        with (
            patch("handlers.start._user_state", new=AsyncMock(return_value="existing")),
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await _send_main_menu(object(), SimpleNamespace(), 5, "Existing user")
        self.assertEqual(send.call_args.kwargs["photo"], bot_assets.NEW_YEAR)

    async def test_free_days_hub_uses_new_year_animation(self):
        from handlers.start import cb_free_vpn
        callback = SimpleNamespace(from_user=SimpleNamespace(id=5))
        with (
            patch("handlers.start.safe_answer", new=AsyncMock()),
            patch("database.log_analytics_event", new=AsyncMock()),
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_free_vpn(callback, object())
        self.assertEqual(send.call_args.kwargs["photo"], bot_assets.NEW_YEAR)

    async def test_tariff_screen_uses_new_year_animation(self):
        from handlers.buy import cb_buy_vpn
        callback = SimpleNamespace(from_user=SimpleNamespace(id=5))
        state = SimpleNamespace(
            set_state=AsyncMock(), get_data=AsyncMock(return_value={}), update_data=AsyncMock(),
        )
        with (
            patch("handlers.buy.safe_answer", new=AsyncMock()),
            patch("billing_incidents.has_unresolved_access_delivery", new=AsyncMock(return_value=False)),
            patch("database.get_user_keys", new=AsyncMock(return_value=[])),
            patch("database.log_analytics_event", new=AsyncMock()),
            patch("handlers.buy.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_buy_vpn(callback, object(), state)
        self.assertEqual(send.call_args.kwargs["photo"], bot_assets.NEW_YEAR)
        self.assertIn("Чем дольше срок, тем ниже цена за месяц.", send.call_args.args[2])

    async def test_key_renewal_uses_payment_animation(self):
        from handlers.keys import cb_key_renew
        import time
        key = {"id": 7, "user_id": 5, "expiry": int(time.time()) + 3600, "limit_ip": 5}
        callback = SimpleNamespace(from_user=SimpleNamespace(id=5), data="key_renew:7")
        state = SimpleNamespace(update_data=AsyncMock(), set_state=AsyncMock())
        with (
            patch("handlers.keys.safe_answer", new=AsyncMock()),
            patch("handlers.keys.get_key_by_id", new=AsyncMock(return_value=key)),
            patch("handlers.keys.get_user_keys", new=AsyncMock(return_value=[key])),
            patch("handlers.keys.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_key_renew(callback, object(), state)
        self.assertEqual(send.call_args.kwargs["photo"], bot_assets.PAYMENT)

    async def test_ad_program_uses_new_year_animation(self):
        from handlers.ad_program import send_with_photo
        with patch("handlers.ad_program._send_with_photo", new=AsyncMock()) as send:
            await send_with_photo(object(), object(), "screen")
        self.assertEqual(send.call_args.kwargs["photo"], bot_assets.NEW_YEAR)


if __name__ == "__main__":
    unittest.main()
