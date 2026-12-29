"""Regression tests for advertising copy and the optimized connection page."""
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

    def test_santa_is_completely_removed(self):
        self.assertNotIn("santa", self.page.lower())
        self.assertNotIn("дед мороз", self.page.lower())

    def test_installation_guide_is_removed_but_import_and_copy_remain(self):
        self.assertNotIn('id="installation-guide"', self.page)
        self.assertNotIn('id="guide-body"', self.page)
        self.assertNotIn("Как подключить VPN", self.page)
        self.assertIn('connect.href=app.deep;', self.page)
        self.assertIn('connect.textContent="Скопировать ссылку";', self.page)
        self.assertIn('copy(subscriptionUrl)', self.page)
        self.assertIn('id="copy-subscription"', self.page)

    def test_seasonal_effects_are_preserved_with_lightweight_snowfall(self):
        self.assertIn('id="newyear-countdown"', self.page)
        self.assertIn('src="/app/assets/bymevpn-mascot.webp?v=20261229.2"', self.page)
        self.assertIn('class="brand-hat"', self.page)
        self.assertIn('id="snow-canvas"', self.page)
        self.assertIn('class="garland garland-drape garland-top"', self.page)
        self.assertIn('const baseCount=coarse?42:52;', self.page)
        self.assertIn('const targetCount=Math.min(lowPower?58:76,Math.max(baseCount,Math.round(width*height/(coarse?11800:14500))));', self.page)
        self.assertIn("if(previousWidth>0)", self.page)
        self.assertNotIn("flakes.length=0;", self.page)
        self.assertIn("opacity:.24+depth*.34", self.page)
        self.assertIn('function stop(){if(frame)window.cancelAnimationFrame(frame);frame=0}', self.page)
        self.assertIn('const frameInterval=lowPower?1000/24:1000/30;', self.page)
        self.assertIn(".snow-layer{z-index:0;opacity:.62;mix-blend-mode:screen;contain:strict}", self.page)
        self.assertIn("grid-template-columns:repeat(5,minmax(0,1fr))", self.page)
        self.assertIn('now-lastDraw>=frameInterval', self.page)
        self.assertIn('window.requestAnimationFrame(()=>window.requestAnimationFrame(initSnowfall))', self.page)
        self.assertIn('ctx.shadowBlur', self.page)
        self.assertIn('ctx.rotate(', self.page)
        self.assertIn('radius:.42+Math.pow(depth,1.35)*1.75', self.page)
        self.assertNotIn('id="detected-platform"', self.page)
        self.assertNotIn('id="plan-device-line"', self.page)
        self.assertIn('device-summary-label', self.page)

    def test_responsive_and_reduced_motion_rules_are_present(self):
        self.assertIn('@media(max-width:360px)', self.page)
        self.assertIn('min-height:44px', self.page)
        self.assertIn('@media(prefers-reduced-motion:reduce)', self.page)
        self.assertIn('.snow-layer{display:none}', self.page)
        self.assertIn('transition:none!important', self.page)

    def test_selecting_an_alternative_app_promotes_it_to_the_main_card(self):
        self.assertIn('const shown=[app,...preferred.filter(item=>item.name.toLowerCase()!==selectedClient)].slice(0,2);', self.page)
        self.assertIn("selectedClient=button.dataset.client;", self.page)
        self.assertIn("renderClients();", self.page)
        self.assertIn("appIconMarkup(item)", self.page)
        self.assertIn('download.href=app.download||"#"', self.page)
        self.assertIn("connect.href=app.deep", self.page)
        self.assertNotIn("client-note", self.page)
        self.assertNotIn("note", self.page[self.page.index("function renderClients()"):self.page.index("/* ---------- Navigation & actions ---------- */")])


if __name__ == "__main__":
    unittest.main()
