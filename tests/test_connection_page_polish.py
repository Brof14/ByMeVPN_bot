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

    def test_clean_logo_and_new_year_hat_are_used_in_the_wordmark(self):
        self.assertIn('src="/app/assets/bymevpn-mascot.webp?v=20261229.2"', PAGE)
        self.assertIn('alt="Логотип ByMeVPN"', PAGE)
        self.assertIn('width="56" height="56" fetchpriority="high" decoding="async"', PAGE)
        self.assertIn('<link rel="preload" as="image" href="/app/assets/bymevpn-mascot.webp?v=20261229.2" fetchpriority="high">', PAGE)
        self.assertIn('class="brand-hat"', PAGE)
        self.assertIn(".brand img{width:54px;height:54px", PAGE)
        self.assertIn("object-fit:contain", PAGE)

    def test_brand_wordmark_and_logo_are_large_but_responsive(self):
        self.assertIn(".brand img{width:56px;height:56px", PAGE)
        self.assertIn(".brand-name{position:relative;display:inline-block;font-weight:820;letter-spacing:-.045em;font-size:26px", PAGE)
        self.assertIn('width="56" height="56" fetchpriority="high" decoding="async"', PAGE)
        self.assertIn("@media(max-width:350px){.brand img{width:48px;height:48px}", PAGE)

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

    def test_compact_spacing_is_applied_to_every_connection_section(self):
        for rule in (
            ".shell{padding-top:calc(18px + env(safe-area-inset-top));padding-bottom:18px}",
            ".section{margin-top:9px}",
            ".share{margin-top:10px;padding:12px;gap:8px}",
            ".device-list{gap:6px;margin-top:8px}",
            ".pay-option{gap:8px;min-height:50px;padding:9px 10px}",
            "body{padding-bottom:calc(76px + env(safe-area-inset-bottom))}",
        ):
            self.assertIn(rule, PAGE)
        self.assertIn(".brand-hat", PAGE)

    def test_platform_and_primary_actions_have_full_touch_targets(self):
        self.assertIn("grid-template-columns:repeat(5,minmax(0,1fr))", PAGE)
        self.assertIn(".platform-label{display:block!important", PAGE)
        self.assertIn(".download-row a{min-height:56px", PAGE)
        self.assertIn(".icon-btn{width:44px;min-width:44px;height:44px", PAGE)
        self.assertIn(".danger-btn{min-height:42px", PAGE)
        self.assertIn(".alternatives[open] .other-app-grid{animation:otherAppsReveal", PAGE)
        self.assertIn("@keyframes appChoiceReveal", PAGE)

    def test_snowfall_has_more_depth_and_motion_than_static_dots(self):
        self.assertIn("coarse?42:52", PAGE)
        self.assertIn("Math.round(width*height/(coarse?11800:14500))", PAGE)
        self.assertIn("Math.min(lowPower?58:76", PAGE)
        self.assertIn("now-lastDraw>=frameInterval", PAGE)
        self.assertIn("if(previousWidth>0)", PAGE)
        self.assertNotIn("flakes.length=0;", PAGE)
        self.assertIn("opacity:.24+depth*.34", PAGE)
        self.assertIn("window.requestAnimationFrame(()=>window.requestAnimationFrame(initSnowfall))", PAGE)
        self.assertIn("z-index:0;opacity:.62;mix-blend-mode:screen;contain:strict", PAGE)
        self.assertIn("Math.min(window.devicePixelRatio||1,1.5)", PAGE)
        self.assertIn(".other-app-icon{width:44px;height:44px", PAGE)
        self.assertIn(".app-icon-crop{object-fit:cover!important;object-position:center}", PAGE)
        self.assertIn(".other-app-copy strong{font-size:13px", PAGE)
        self.assertNotIn("copy-family-link", PAGE)
        self.assertNotIn("client-note", PAGE)
        for token in ("windFactor", "rotationSpeed", "shadowBlur", "ctx.ellipse"):
            self.assertIn(token, PAGE)


if __name__ == "__main__":
    unittest.main()
