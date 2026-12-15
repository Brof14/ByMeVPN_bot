"""All customer-facing bot sections share the single approved brand image."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot_assets


class TestSectionArtwork(unittest.IsolatedAsyncioTestCase):
    def test_all_sections_resolve_to_the_same_brand_artwork(self):
        names = [
            "MENU", "SUPPORT", "ABOUT", "FREE_VPN", "REFERRALS",
            "MY_INVITATIONS", "AD_PROGRAM", "PLANS", "KEY", "DEVICES",
            "CONNECTION", "ANDROID", "IPHONE", "WINDOWS", "LINUX",
            "RENEWAL", "PAYMENT", "PROMO_CODE", "LEGAL", "AUTO_RENEWAL",
        ]
        for name in names:
            with self.subTest(section=name):
                self.assertEqual(getattr(bot_assets, name), bot_assets.MENU)
                self.assertEqual(bot_assets.display_artwork(getattr(bot_assets, name)), bot_assets.MENU)
        self.assertIsNone(bot_assets.display_artwork(None))
        self.assertIsNone(bot_assets.display_artwork("/tmp/unapproved-image.png"))

    def test_every_section_uses_the_uploaded_webp_file(self):
        paths = {
            Path(getattr(bot_assets, name))
            for name in (
                "MENU", "SUPPORT", "ABOUT", "FREE_VPN", "REFERRALS",
                "AD_PROGRAM", "PLANS", "KEY", "DEVICES", "CONNECTION",
                "RENEWAL", "PAYMENT",
            )
        }
        self.assertEqual(paths, {Path(bot_assets.MENU)})
        self.assertTrue(Path(bot_assets.MENU).is_file())
        data = Path(bot_assets.MENU).read_bytes()
        self.assertTrue(data.startswith(b"RIFF") and data[8:12] == b"WEBP")
        self.assertEqual(len(list(Path(bot_assets.MENU).parent.glob("*"))), 1)

    async def test_free_days_hub_uses_the_shared_brand_artwork(self):
        from handlers.start import cb_free_vpn

        callback = SimpleNamespace(from_user=SimpleNamespace(id=5))
        with (
            patch("handlers.start.safe_answer", new=AsyncMock()),
            patch("database.log_analytics_event", new=AsyncMock()),
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_free_vpn(callback, object())
        self.assertEqual(send.call_args.kwargs["photo"], bot_assets.MENU)

    async def test_tariff_screen_uses_the_shared_brand_artwork(self):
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
        self.assertEqual(send.call_args.kwargs["photo"], bot_assets.MENU)
        self.assertIn("Чем дольше срок", send.call_args.args[2])

    async def test_key_renewal_screen_uses_the_shared_brand_artwork(self):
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
        self.assertEqual(send.call_args.kwargs["photo"], bot_assets.MENU)

    async def test_platform_guides_keep_their_app_icons(self):
        from app_links import render_connection_choice_page
        page = render_connection_choice_page("https://panel.example/sub/test")
        for platform in ("ios", "android", "windows", "linux", "macos"):
            self.assertIn(platform, page)
        self.assertIn("/app/assets/", page)

    async def test_ad_program_uses_the_shared_brand_artwork(self):
        from handlers.ad_program import send_with_photo

        target_bot, target = object(), object()
        with patch("handlers.ad_program._send_with_photo", new=AsyncMock()) as send:
            await send_with_photo(target_bot, target, "screen")
        self.assertEqual(send.call_args.kwargs["photo"], bot_assets.MENU)
