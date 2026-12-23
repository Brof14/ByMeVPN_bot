"""Static connection page regressions for holiday branding and copy actions."""
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PAGE = (ROOT / "templates" / "connect.html").read_text(encoding="utf-8")


class ConnectionPagePolishTests(unittest.TestCase):
    def test_details_markup_has_no_stray_text_node(self):
        self.assertNotIn("\ndetails>\n", PAGE)
        self.assertGreater(PAGE.count("<details "), 0)
        self.assertEqual(PAGE.count("<details "), PAGE.count("</details>"))

    def test_santa_hat_is_positioned_over_vpn_wordmark(self):
        self.assertIn('class="brand-vpn">VPN<svg class="brand-hat"', PAGE)
        self.assertIn(".brand-hat{position:absolute", PAGE)
        self.assertIn('aria-hidden="true" focusable="false"', PAGE)

    def test_copy_button_is_full_width_and_manual_import_hint_is_below(self):
        button_at = PAGE.index('id="copy-subscription"')
        note_at = PAGE.index('class="manual-import-note"')
        self.assertGreater(note_at, button_at)
        self.assertIn(".copy-link-button{display:flex;width:100%", PAGE)
        self.assertNotIn("Для ручного импорта в другие приложения</span>", PAGE)

    def test_telegram_support_footer_is_removed(self):
        self.assertNotIn("Поддержка в Telegram", PAGE)
        self.assertNotIn("support-footer", PAGE)
        self.assertNotIn("ByMeVPNSupportBot?start=help_connection", PAGE)

    def test_snowfall_has_more_depth_and_motion_than_static_dots(self):
        self.assertIn("coarse?72:88", PAGE)
        self.assertIn("coarse?118:160", PAGE)
        for token in ("windFactor", "rotationSpeed", "shadowBlur", "Math.PI/3"):
            self.assertIn(token, PAGE)


if __name__ == "__main__":
    unittest.main()
