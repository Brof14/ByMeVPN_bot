"""Screen art policy: retain bundled images but render only landmark banners."""
import hashlib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot_assets


class TestSectionArtwork(unittest.IsolatedAsyncioTestCase):
    def test_each_section_uses_its_requested_artwork(self):
        names = (
            "MENU", "SUPPORT", "ABOUT", "FREE_VPN", "REFERRALS", "MY_INVITATIONS",
            "AD_PROGRAM", "PLANS", "KEY", "DEVICES", "CONNECTION", "ANDROID",
            "IPHONE", "WINDOWS", "LINUX", "RENEWAL", "PAYMENT", "PROMO_CODE",
            "LEGAL", "AUTO_RENEWAL",
        )
        landmarks = set(names)
        for name in names:
            photo = getattr(bot_assets, name)
            self.assertEqual(
                bot_assets.display_artwork(photo),
                photo if name in landmarks else None,
                name,
            )
        self.assertIsNone(bot_assets.display_artwork("/tmp/not-a-section-image.png"))


    def test_each_section_has_its_own_bundled_artwork(self):
        names = (
            "MENU", "SUPPORT", "ABOUT", "FREE_VPN", "REFERRALS", "MY_INVITATIONS",
            "AD_PROGRAM", "PLANS", "KEY", "DEVICES", "CONNECTION", "ANDROID",
            "IPHONE", "WINDOWS", "LINUX", "RENEWAL", "PAYMENT", "PROMO_CODE",
            "LEGAL", "AUTO_RENEWAL",
        )
        self.assertEqual(len(names), 20)
        paths = [Path(getattr(bot_assets, name)) for name in names]
        self.assertEqual(len({path.name for path in paths}), 20)
        image_bytes = []
        for name, path in zip(names, paths):
            self.assertTrue(path.is_file(), name)
            self.assertEqual(bot_assets.display_artwork(str(path)), str(path), name)
            data = path.read_bytes()
            self.assertTrue(data.startswith(b"\\x89PNG\\r\\n\\x1a\\n"), name)
            self.assertGreaterEqual(len(data), 100_000, name)
            width = int.from_bytes(data[16:20], "big")
            height = int.from_bytes(data[20:24], "big")
            self.assertGreaterEqual(width, 1200, name)
            self.assertGreaterEqual(height, 400, name)
            image_bytes.append(data)

        digests = {hashlib.sha256(data).digest() for data in image_bytes}
        self.assertEqual(
            len(digests), len(image_bytes),
            "Different section names must not hide byte-identical artwork",
        )

    async def test_free_days_hub_uses_its_banner(self):
        from handlers.start import cb_free_vpn

        callback = SimpleNamespace(from_user=SimpleNamespace(id=5))
        with (
            patch("handlers.start.safe_answer", new=AsyncMock()),
            patch("database.log_analytics_event", new=AsyncMock()),
            patch("handlers.start.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_free_vpn(callback, object())
        self.assertEqual(send.call_args.kwargs["photo"], bot_assets.FREE_VPN)

    async def test_tariff_screen_uses_tariff_artwork(self):
        from handlers.buy import cb_buy_vpn

        callback = SimpleNamespace(from_user=SimpleNamespace(id=5))
        state = SimpleNamespace(
            set_state=AsyncMock(), get_data=AsyncMock(return_value={}), update_data=AsyncMock(),
        )
        with (
            patch("handlers.buy.safe_answer", new=AsyncMock()),
            patch("billing_incidents.has_unresolved_access_delivery", new=AsyncMock(return_value=False)),
            patch("database.get_user_keys", new=AsyncMock(return_value=[])),
            # This is a visual contract test, not a real analytics writer.
            # Don't leak an aiosqlite thread from a mocked Telegram callback.
            patch("database.log_analytics_event", new=AsyncMock()),
            patch("handlers.buy.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_buy_vpn(callback, object(), state)
        self.assertEqual(send.call_args.kwargs["photo"], bot_assets.PLANS)
        self.assertIn("Цена указана для 2 устройств", send.call_args.args[2])

    async def test_key_renewal_screen_uses_renewal_artwork(self):
        from handlers.keys import cb_key_renew
        import time

        key = {"id": 7, "user_id": 5, "expiry": int(time.time()) + 3600, "limit_ip": 5}
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=5), data="key_renew:7",
        )
        state = SimpleNamespace(update_data=AsyncMock(), set_state=AsyncMock())
        with (
            patch("handlers.keys.safe_answer", new=AsyncMock()),
            patch("handlers.keys.get_key_by_id", new=AsyncMock(return_value=key)),
            patch("handlers.keys.get_user_keys", new=AsyncMock(return_value=[key])),
            patch("handlers.keys.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_key_renew(callback, object(), state)
        self.assertEqual(send.call_args.kwargs["photo"], bot_assets.RENEWAL)

    async def test_platform_guides_use_matching_artwork(self):
        from app_links import render_connection_choice_page
        page = render_connection_choice_page("https://panel.example/sub/test")
        for platform in ("ios", "android", "windows", "linux", "macos"):
            self.assertIn(platform, page)
        self.assertIn("/app/assets/", page)

    async def test_ad_program_applies_its_artwork_to_all_screens(self):
        from handlers.ad_program import send_with_photo

        target_bot, target = object(), object()
        with patch("handlers.ad_program._send_with_photo", new=AsyncMock()) as send:
            await send_with_photo(target_bot, target, "screen")
        self.assertEqual(send.call_args.kwargs["photo"], bot_assets.AD_PROGRAM)
