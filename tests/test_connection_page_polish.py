"""Regressions for the restrained, logo-led connection page."""
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PAGE = (ROOT / "templates" / "connect.html").read_text(encoding="utf-8")
SUB_PAGE = (ROOT / "templates" / "sub.html").read_text(encoding="utf-8")


class ConnectionPagePolishTests(unittest.TestCase):
    def test_brand_uses_the_uploaded_bymevpn_logo(self):
        logo = "/app/assets/photo_2026-12-29_19-38-29.jpg?v=20261229.1"
        self.assertIn(f'src="{logo}"', PAGE)
        self.assertIn(f'<link rel="preload" as="image" href="{logo}" fetchpriority="high">', PAGE)
        self.assertIn('alt="Логотип ByMeVPN"', PAGE)
        self.assertNotIn('class="brand-hat"', PAGE)

    def test_brand_palette_is_navy_blue_and_mint_with_winter_details(self):
        self.assertIn("--bg:#06121e", PAGE)
        self.assertIn("--cyan:#44b9ed", PAGE)
        self.assertIn("--mint:#48d6b1", PAGE)
        self.assertIn(".hero{padding:39px 16px 16px!important", PAGE)
        self.assertIn('<canvas class="snow-layer" id="snow-canvas" aria-hidden="true"></canvas>', PAGE)
        self.assertIn('class="garland garland-drape garland-top"', PAGE)
        self.assertIn("function initSnowfall()", PAGE)
        self.assertIn("scheduleSnowfall();", PAGE)
        self.assertNotIn('id="newyear-countdown"', PAGE)
        self.assertNotIn("function initNewYearCountdown()", PAGE)

    def test_hero_reserves_space_for_garland_on_both_connection_pages(self):
        for page in (PAGE, SUB_PAGE):
            self.assertIn("padding:39px 16px 16px!important", page)
            self.assertIn("@media(min-width:520px){.hero{padding:39px 20px 20px!important}}", page)
            self.assertNotIn(".qr-panel{", page)
            self.assertNotIn(".newyear-countdown{", page)

    def test_desktop_uses_a_centered_single_column_layout(self):
        for page in (PAGE, SUB_PAGE):
            self.assertIn("@media(min-width:700px)", page)
            self.assertIn(".shell{width:min(840px,calc(100% - 64px))", page)
            self.assertIn("#page-connection.page.active{display:block", page)
            self.assertNotIn('grid-template-areas:"hero apps"', page)
            self.assertIn('aria-controls="other-apps-wrap"', page)
            self.assertIn('id="alternatives-toggle"', page)

    def test_alternatives_open_without_layout_track_animation(self):
        for page in (PAGE, SUB_PAGE):
            self.assertIn("transition:opacity 140ms ease-out,transform 140ms ease-out", page)
            self.assertNotIn("grid-template-rows .48s", page)
            self.assertNotIn("grid-template-rows:0fr", page)
            self.assertIn("panel.hidden=false;", page)
            self.assertIn("alternativesCloseTimer=window.setTimeout", page)
            self.assertIn("panel.inert=!next;", page)
    def test_tablet_layout_uses_centered_single_column_and_top_navigation(self):
        for page in (PAGE, SUB_PAGE):
            self.assertIn("@media(min-width:700px)", page)
            self.assertIn(".shell{width:min(840px,calc(100% - 64px))", page)
            self.assertIn(".tabs{position:static", page)
            self.assertIn("#page-connection.page.active{display:block", page)

    def test_narrow_phones_stack_client_cards_without_wrapping_names(self):
        for page in (PAGE, SUB_PAGE):
            self.assertIn("@media(max-width:350px){", page)
            self.assertIn("#page-connection .app-choice{grid-template-columns:minmax(0,1fr)}", page)
            self.assertIn("#page-connection .client-meta strong{white-space:nowrap;overflow-wrap:normal}", page)

    def test_snowfall_uses_a_lower_particle_budget_and_batched_canvas_paths(self):
        for page in (PAGE, SUB_PAGE):
            self.assertIn("baseCount=isMobile?42:84", page)
            self.assertIn("limit=isMobile?56:(lowPower?84:120)", page)
            self.assertIn("frameInterval=mobile?1000/18", page)
            self.assertIn("buckets[Math.min(3,Math.floor(flake.opacity*4))].push(flake)", page)
            self.assertIn("ctx.ellipse(flake.x,flake.y", page)
            self.assertNotIn("ctx.shadowBlur=", page)
            self.assertIn('canvas.dataset.flakeCount=String(flakes.length)', page)
    def test_device_count_is_never_fabricated_and_family_mode_only_shows_capacity(self):
        for page in (PAGE, SUB_PAGE):
            self.assertIn("devicesAvailable", page)
            self.assertIn("if(!devicesAvailable){", page)
            self.assertIn("if(familyMode){", page)
            self.assertIn('label.textContent="Лимит"', page)
            self.assertIn('summary.textContent=limit?"до "+limit:"—"', page)

    def test_subscription_data_failure_remains_visible_with_retry(self):
        self.assertIn("let dataLoadError=false;", SUB_PAGE)
        self.assertIn("let dataLoading=true;", SUB_PAGE)
        self.assertIn("if(dataLoadError){", SUB_PAGE)
        self.assertIn('id="retry-data"', SUB_PAGE)
        self.assertIn("panel.hidden=!platform||dataLoading||dataLoadError;", SUB_PAGE)
        self.assertIn("controller.abort(),10000", SUB_PAGE)

    def test_payment_modal_traps_focus_and_restores_its_opener(self):
        for page in (PAGE, SUB_PAGE):
            self.assertIn("let payModalOpener=null;", page)
            self.assertIn("function modalFocusableElements()", page)
            self.assertIn('if(e.key!=="Tab")return;', page)
            self.assertIn("payModalOpener=null;", page)
            self.assertIn("opener.focus({preventScroll:true})", page)

    def test_mobile_app_choices_remain_readable_and_touchable(self):
        for page in (PAGE, SUB_PAGE):
            self.assertIn("@media(max-width:390px)", page)
            self.assertIn("grid-template-columns:repeat(3,minmax(0,1fr))", page)
            self.assertIn(".platform-label{font-size:12px", page)
            self.assertIn("min-height:44px;padding:8px;font-size:11px", page)

    def test_unused_white_list_work_is_not_prepared_for_connection_pages(self):
        self.assertNotIn("__WHITELIST__", PAGE)
        self.assertNotIn("__WHITELIST_USAGE__", PAGE)
        self.assertNotIn('"whitelistUsage": whitelist_usage', SUB_PAGE)

    def test_visual_system_uses_flat_surfaces_without_sheen_effects(self):
        self.assertIn(".hero{background:#102536!important", PAGE)
        self.assertIn(".hero::after,#connect-primary::after{display:none!important}", PAGE)
        self.assertIn(".brand-name{text-shadow:none}", PAGE)
        self.assertIn(".primary,.open-app{background:#287ccb", PAGE)

    def test_v2raytun_uses_the_bundled_uploaded_icon(self):
        self.assertIn('v2raytun:"/app/assets/unnamed.webp?v=20261229.1"', PAGE)
        self.assertNotIn("play-lh.googleusercontent.com/7DrGwiDN", PAGE)

    def test_recommended_app_order_does_not_change_when_selection_changes(self):
        self.assertIn("const shown=preferred.slice(0,2);", PAGE)
        self.assertNotIn("const shown=[app,...preferred", PAGE)
        self.assertIn('selectedClient=button.dataset.client;', PAGE)

    def test_app_switching_does_not_force_layout_or_rebuild_alternatives(self):
        self.assertNotIn('let renderedClient=""', PAGE)
        self.assertNotIn("void choiceRow.offsetWidth", PAGE)
        self.assertIn('let renderedAlternativesKey=""', PAGE)
        self.assertIn('host.querySelectorAll("button[data-client]").forEach(button=>{', PAGE)
        self.assertIn('const alternativeAppsHost=$("other-apps")', PAGE)
    def test_bymevpn_download_button_has_no_file_extension(self):
        self.assertIn('download.textContent="Скачать";', PAGE)
        self.assertNotIn('download.textContent=platform==="windows"?"Скачать EXE":"Скачать APK";', PAGE)

    def test_family_invitation_explains_shared_subscription(self):
        self.assertIn("Поделиться подпиской", PAGE)
        self.assertIn("без отдельной оплаты", PAGE)
        self.assertIn("общем лимите", PAGE)
        self.assertNotIn("Пригласить близких", PAGE)
        self.assertIn('id="share-subscription"', PAGE)

    def test_copy_button_is_full_width_and_manual_import_hint_is_below(self):
        button_at = PAGE.index('id="copy-subscription"')
        note_at = PAGE.index('class="manual-import-note"')
        self.assertGreater(note_at, button_at)
        self.assertIn(".copy-link-button{display:flex;width:100%", PAGE)

    def test_support_footer_stays_removed(self):
        self.assertNotIn("Поддержка в Telegram", PAGE)
        self.assertNotIn("support-footer", PAGE)
        self.assertNotIn("ByMeVPNSupportBot?start=help_connection", PAGE)

    def test_touch_targets_and_responsive_platform_picker_are_preserved(self):
        self.assertIn("grid-template-columns:repeat(5,minmax(0,1fr))", PAGE)
        self.assertIn(".platform-label{display:block!important", PAGE)
        self.assertIn(".download-row a{min-height:56px", PAGE)
        self.assertIn(".icon-btn{width:44px;min-width:44px;height:44px", PAGE)
        self.assertIn(".danger-btn{min-height:42px", PAGE)
        self.assertIn("@media(max-width:350px)", PAGE)


if __name__ == "__main__":
    unittest.main()
