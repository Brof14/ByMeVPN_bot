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
        self.assertIn('id="snow-canvas"', self.page)
        self.assertIn('class="garland garland-drape garland-top"', self.page)
        self.assertIn('const baseCount=lowPower?(coarse?72:80):(coarse?96:108);', self.page)
        self.assertIn('count=Math.min(lowPower?112:190,Math.max(baseCount,Math.round(width*height/(lowPower?9500:7400))));', self.page)
        self.assertIn('const frameInterval=lowPower?1000/24:1000/30;', self.page)
        self.assertIn('now-lastDraw>=frameInterval', self.page)
        self.assertIn('window.requestAnimationFrame(()=>window.requestAnimationFrame(initSnowfall))', self.page)
        self.assertIn('ctx.shadowBlur', self.page)
        self.assertIn('ctx.rotate(', self.page)

    def test_responsive_and_reduced_motion_rules_are_present(self):
        self.assertIn('@media(max-width:360px)', self.page)
        self.assertIn('min-height:44px', self.page)
        self.assertIn('@media(prefers-reduced-motion:reduce)', self.page)
        self.assertIn('.snow-layer{display:none}', self.page)
        self.assertIn('transition:none!important', self.page)

    def test_selecting_an_alternative_app_promotes_it_to_the_main_card(self):
        self.assertIn('const shown=[app,...preferred.filter(item=>item.name.toLowerCase()!==selectedClient&&(platform==="windows"||item.name.toLowerCase()!=="happ"||selectedClient==="happ"||selectedClient==="incy"))].slice(0,2);', self.page)
        self.assertIn("selectedClient=button.dataset.client;", self.page)
        self.assertIn("renderClients();", self.page)
        self.assertIn("appIconMarkup(item)", self.page)
        self.assertIn('download.href=app.download||"#"', self.page)
        self.assertIn("connect.href=app.deep", self.page)
        self.assertIn('$("client-note").textContent=app.note||(', self.page)


if __name__ == "__main__":
    unittest.main()
