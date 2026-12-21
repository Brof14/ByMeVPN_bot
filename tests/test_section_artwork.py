"""Customer-facing screens use the universal or section-specific MP4 animation."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot_assets


class TestSectionArtwork(unittest.IsolatedAsyncioTestCase):
    def test_only_three_dedicated_clips_and_universal_fallback_are_used(self):
        self.assertEqual(bot_assets.MENU, bot_assets.SUPPORT)
        self.assertEqual(bot_assets.MENU, bot_assets.FREE_VPN)
        self.assertEqual(bot_assets.MENU, bot_assets.KEY)
        self.assertEqual(bot_assets.MENU, bot_assets.DEVICES)
        self.assertEqual(bot_assets.MENU, bot_assets.CONNECTION)
        self.assertEqual(bot_assets.MENU, bot_assets.LEGAL)
        self.assertEqual(bot_assets.ABOUT, bot_assets.ABOUT)
        self.assertEqual(bot_assets.REFERRALS, bot_assets.AD_PROGRAM)
        self.assertEqual(bot_assets.REFERRALS, bot_assets.MY_INVITATIONS)
        self.assertEqual(bot_assets.PLANS, bot_assets.PAYMENT)
        self.assertEqual(bot_assets.PLANS, bot_assets.RENEWAL)
        self.assertEqual(bot_assets.PLANS, bot_assets.PROMO_CODE)
        self.assertEqual(bot_assets.PLANS, bot_assets.AUTO_RENEWAL)
        self.assertEqual(bot_assets.display_animation("/tmp/not-a-section.gif"), bot_assets.MENU)

    def test_all_animation_assets_exist_and_are_mp4(self):
        names = {bot_assets.MENU, bot_assets.ABOUT, bot_assets.REFERRALS, bot_assets.PLANS}
        self.assertEqual(len(names), 4)
        for value in names:
            path = Path(value)
            self.assertTrue(path.is_file(), path)
            data = path.read_bytes()
            self.assertEqual(data[4:8], b"ftyp")
            self.assertGreater(len(data), 1_000)

    async def test_free_days_hub_uses_universal_animation(self):
        from handlers.start import cb_free_vpn
        callback = SimpleNamespace(from_user=SimpleNamespace(id=5))
        with (
            patch("handlers.start.safe_answer", new=AsyncMock()),
            patch("database.log_analytics_event", new=AsyncMock()),
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_free_vpn(callback, object())
        self.assertEqual(send.call_args.kwargs["photo"], bot_assets.MENU)

    async def test_tariff_screen_uses_subscription_animation(self):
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
        self.assertEqual(send.call_args.kwargs["photo"], bot_assets.PLANS)
        self.assertIn("Чем дольше срок, тем ниже цена за месяц.", send.call_args.args[2])

    async def test_key_renewal_uses_subscription_animation(self):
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
        self.assertEqual(send.call_args.kwargs["photo"], bot_assets.PLANS)

    async def test_ad_program_uses_partner_animation(self):
        from handlers.ad_program import send_with_photo
        with patch("handlers.ad_program._send_with_photo", new=AsyncMock()) as send:
            await send_with_photo(object(), object(), "screen")
        self.assertEqual(send.call_args.kwargs["photo"], bot_assets.REFERRALS)


if __name__ == "__main__":
    unittest.main()
