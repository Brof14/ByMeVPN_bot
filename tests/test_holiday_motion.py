"""Regression tests for the premium advertising copy and New Year connection scene."""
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


class NewYearConnectionSceneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = (ROOT / "templates" / "connect.html").read_text(encoding="utf-8")

    def test_santa_message_changes_only_after_the_sleigh_animation_cycle(self):
        self.assertIn("animation:santa-fly-by 40s linear infinite", self.page)
        self.assertIn("0%,5%{opacity:0;transform:translate3d(-120%,0,0)}", self.page)
        self.assertIn("66%{opacity:1;transform:translate3d(calc(100vw + 140%),0,0)}", self.page)
        self.assertIn('scene.addEventListener("animationiteration",event=>{', self.page)
        self.assertIn('if(event.target!==scene||event.animationName!=="santa-fly-by")return;', self.page)
        self.assertIn('id="santa-message"', self.page)
        self.assertIn('<text id="santa-message"', self.page)
        self.assertIn("M326 72 C347 66 354 39 374 31", self.page)

    def test_sleigh_and_animals_use_articulated_illustration_and_motion(self):
        self.assertIn('viewBox="0 0 640 160"', self.page)
        self.assertEqual(self.page.count('class="reindeer reindeer-'), 4)
        self.assertIn("translate(378 47) scale(.55)", self.page)
        self.assertIn("translate(452 47) scale(.55)", self.page)
        self.assertIn("translate(378 116) scale(.55)", self.page)
        self.assertIn("translate(452 116) scale(.55)", self.page)
        self.assertIn("santa-wave .95s", self.page)
        self.assertIn('id="character-shadow"', self.page)
        self.assertIn('class="reindeer-head"', self.page)
        self.assertIn('class="deer-front-legs"', self.page)
        self.assertIn('class="deer-hind-legs"', self.page)
        self.assertIn('class="santa-wave"', self.page)
        self.assertIn("@keyframes deer-front-stride", self.page)
        self.assertIn("@keyframes deer-hind-stride", self.page)
        self.assertIn("@keyframes sleigh-bob", self.page)
        self.assertIn("@keyframes santa-wave", self.page)

    def test_selecting_an_alternative_app_promotes_it_to_the_main_card(self):
        self.assertIn('const shown=[app,...preferred.filter(item=>item.name.toLowerCase()!==selectedClient&&(item.name.toLowerCase()!=="happ"||selectedClient==="happ"||selectedClient==="incy"))].slice(0,2);', self.page)
        self.assertIn("selectedClient=button.dataset.client;", self.page)
        self.assertIn("renderClients();", self.page)
        self.assertIn("appIconMarkup(item)", self.page)
        self.assertIn('download.href=app.download||"#"', self.page)
        self.assertIn("connect.href=app.deep", self.page)
        self.assertIn('$(\"client-note\").textContent=app.note||(', self.page)
        self.assertIn('guide.innerHTML=', self.page)

    def test_reduced_motion_disables_the_holiday_scene(self):
        self.assertIn(".santa-flight{display:none!important}", self.page)
        self.assertIn(".reindeer .deer-front-legs", self.page)
        self.assertIn(".reindeer .deer-hind-legs", self.page)


if __name__ == "__main__":
    unittest.main()
