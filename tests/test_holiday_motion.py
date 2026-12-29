"""Regression tests for shared menu formatting and connection-page UX."""
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]


class HomeMenuQuoteTests(unittest.IsolatedAsyncioTestCase):
    async def test_account_summary_is_grouped_in_one_quote(self):
        from handlers.start import _main_menu_account_summary

        with (
            patch("xui_client.get_xui_devices", new=AsyncMock(return_value={
                "devices": [{}, {}, {}], "limit_hwid": 10,
            })),
            patch("database.get_referral_stats_enhanced", new=AsyncMock(return_value={
                "balance_rub": 0,
            })),
        ):
            text = await _main_menu_account_summary(
                123, "test", state="active",
                expiry=1_800_000_000, device_limit=10,
            )

        self.assertTrue(text.startswith("<blockquote>"))
        self.assertTrue(text.endswith("</blockquote>"))
        self.assertIn("Устройства: 3 из 10", text)
        self.assertIn("Баланс: 0 ₽", text)


class ConnectionPageOptimizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = (ROOT / "templates" / "connect.html").read_text(encoding="utf-8")

    def test_installation_guide_is_removed_but_import_and_copy_remain(self):
        self.assertNotIn('id="installation-guide"', self.page)
        self.assertNotIn('id="guide-body"', self.page)
        self.assertNotIn("Как подключить VPN", self.page)
        self.assertIn("connect.href=app.deep;", self.page)
        self.assertIn('connect.textContent="Скопировать ссылку";', self.page)
        self.assertIn("copy(subscriptionUrl)", self.page)
        self.assertIn('id="copy-subscription"', self.page)

    def test_brand_assets_are_local_and_match_the_uploaded_images(self):
        self.assertIn("/app/assets/photo_2026-12-29_19-38-29.jpg?v=20261229.1", self.page)
        self.assertIn('v2raytun:"/app/assets/unnamed.webp?v=20261229.1"', self.page)
        self.assertNotIn("bymevpn-mascot.webp", self.page)
        self.assertNotIn("v2raytun.png", self.page)
        self.assertNotIn("play-lh.googleusercontent.com/7DrGwiDN", self.page)

    def test_winter_snow_and_garland_are_present_without_new_year_countdown(self):
        for token in (
            'id="newyear-countdown"',
            "function initNewYearCountdown()",
        ):
            self.assertNotIn(token, self.page)
        for token in (
            '<canvas class="snow-layer" id="snow-canvas" aria-hidden="true"></canvas>',
            'class="garland garland-drape garland-top"',
            "function initSnowfall()",
            "function scheduleSnowfall()",
        ):
            self.assertIn(token, self.page)
        self.assertNotIn('.snow-layer,.garland,.newyear-countdown,.brand-hat{display:none!important}', self.page)
        self.assertNotIn('class="brand-hat"', self.page)
        self.assertIn("--bg:#06121e", self.page)
        self.assertIn("--cyan:#44b9ed", self.page)
        self.assertIn("--mint:#48d6b1", self.page)

    def test_subscription_template_also_keeps_winter_details(self):
        page = (ROOT / "templates" / "sub.html").read_text(encoding="utf-8")
        self.assertIn('<canvas class="snow-layer" id="snow-canvas" aria-hidden="true"></canvas>', page)
        self.assertIn('class="garland garland-drape garland-top"', page)
        self.assertIn("function initSnowfall()", page)
        self.assertIn("scheduleSnowfall();", page)
        self.assertNotIn('.snow-layer,.garland,.newyear-countdown,.brand-hat{display:none!important}', page)

    def test_recommended_cards_keep_their_original_positions(self):
        self.assertIn("const shown=preferred.slice(0,2);", self.page)
        self.assertNotIn("const shown=[app,...preferred", self.page)

    def test_switch_animation_is_short_and_honors_reduced_motion(self):
        self.assertIn("transition:opacity 140ms ease-out,transform 140ms ease-out", self.page)
        self.assertNotIn("grid-template-rows:0fr", self.page)
        self.assertNotIn("grid-template-rows .48s", self.page)
        self.assertNotIn("void choiceRow.offsetWidth", self.page)
        self.assertIn("panel.inert=!next;", self.page)
        self.assertIn("prefers-reduced-motion: reduce", self.page)

    def test_own_app_download_has_a_simple_label(self):
        self.assertIn('download.textContent="Скачать";', self.page)
        self.assertNotIn('download.textContent=platform==="windows"?"Скачать EXE":"Скачать APK";', self.page)

    def test_family_copy_describes_the_shared_subscription(self):
        self.assertIn("Поделиться подпиской", self.page)
        self.assertIn("без отдельной оплаты", self.page)
        self.assertIn("общем лимите", self.page)

    def test_responsive_and_reduced_motion_rules_are_present(self):
        self.assertIn("@media(max-width:360px)", self.page)
        self.assertIn("min-height:44px", self.page)
        self.assertIn("@media(prefers-reduced-motion:reduce)", self.page)
        self.assertIn("transition:none!important", self.page)


if __name__ == "__main__":
    unittest.main()
