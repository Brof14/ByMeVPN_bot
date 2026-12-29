"""Browser smoke tests and screenshot artifacts for public connection and Android pages.

All URLs are synthetic. No real subscription, user or payment data is used.
Run: python -m playwright install chromium && python tests/visual/verify_public_pages.py
"""
import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright
from app_links import render_connection_choice_page

ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS = ROOT / "artifacts" / "public-ui"
ARTIFACTS.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("APP_HANDOFF_SECRET", "public-ui-visual-test-secret")
CONNECT_HTML = render_connection_choice_page(
    "https://sub.example.invalid/test-account",
    user_id=4242,
    device_limit=2,
    devices=[{
        "id": 7007, "model": "Visual Test Device", "os": "Android",
        "user_agent": "Happ/1.2 (Android)", "last_seen": 1_900_000_000,
    }],
)
LANDING_HTML = (ROOT / "static" / "app" / "index.html").read_text("utf-8")

ANDROID_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
)
IOS_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
WINDOWS_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def dispatch(route):
    path = urlsplit(route.request.url).path
    if path == "/connect":
        return route.fulfill(status=200, content_type="text/html", body=CONNECT_HTML)
    if path == "/app":
        return route.fulfill(status=200, content_type="text/html", body=LANDING_HTML)
    if path == "/app/logo":
        path = "/app/assets/bymevpn-logo.png"
    if path.startswith("/app/assets/"):
        filename = path.removeprefix("/app/assets/")
        if not filename or "/" in filename or ".." in filename:
            return route.abort()
        src = ROOT / "static" / "app" / "assets" / filename
        if src.is_file():
            kind = {".svg": "image/svg+xml", ".webp": "image/webp", ".jpg": "image/jpeg", ".png": "image/png"}.get(src.suffix, "application/octet-stream")
            return route.fulfill(status=200, content_type=kind, body=src.read_bytes())
    return route.abort()


def no_horizontal_overflow(page, label):
    metrics = page.evaluate("""() => ({
      width: window.innerWidth,
      scroll: document.documentElement.scrollWidth,
    })""")
    assert metrics["scroll"] <= metrics["width"] + 1, (label, metrics)


def test_connection(browser, *, name, width, height, ua, selected):
    context = browser.new_context(
        viewport={"width": width, "height": height},
        user_agent=ua, is_mobile=width <= 430, device_scale_factor=1,
    )
    page = context.new_page()
    page_errors = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    page.route("http://bymevpn.local/**", dispatch)
    page.goto("http://bymevpn.local/connect", wait_until="load")
    page.wait_for_selector("#app:not([hidden])")
    assert page.locator("h1").inner_text() == "Подключение VPN"
    assert page.locator("#snow-canvas").count() == 1
    assert page.locator("#santa-flight").count() == 0
    assert page.locator(".santa-hat").count() == 0
    assert page.locator("#newyear-countdown").count() == 0
    assert page.locator("#installation-guide").count() == 0
    assert page.locator("#guide-body").count() == 0
    assert page.get_by_text("Как подключить VPN", exact=False).count() == 0
    assert page.locator("#support-footer").count() == 0
    assert page.get_by_text("Поддержка в Telegram", exact=True).count() == 0
    assert page.locator(".brand-hat").count() == 0
    assert page.locator(".brand img").get_attribute("src") == "/app/assets/photo_2026-12-29_19-38-29.jpg?v=20261229.1"
    assert page.locator("#snow-canvas").count() == 1
    assert page.locator("#newyear-countdown").count() == 0
    assert page.locator(".garland").count() == 1
    expected_flakes = 84 if width > 430 else 42
    page.wait_for_function(f"""() => {{ const canvas = document.querySelector("#snow-canvas"); return canvas && canvas.dataset.ready === "true" && Number(canvas.dataset.flakeCount) >= {expected_flakes}; }}""")
    assert page.locator("#detected-platform").count() == 0
    assert page.locator("#plan-device-line").count() == 0
    assert page.locator("#device-summary").is_visible()
    page.wait_for_function("() => { const img = document.querySelector('.brand img'); return img && img.complete && img.naturalWidth > 0; }")
    assert page.locator("#page-traffic").count() == 0
    assert page.locator('[data-tab="traffic"]').count() == 0
    assert page.locator('[data-tab="connection"]').is_visible()
    if selected:
        platform_button = page.locator(f'[data-platform="{selected}"]')
        assert platform_button.count() == 1, {
            "platform": selected, "page_errors": page_errors,
            "platform_html": page.locator("#platforms").inner_html(),
        }
        assert platform_button.get_attribute("aria-pressed") == "true"
        assert page.locator("#recommendation-panel").is_visible()
        assert page.locator("#copy-subscription").is_visible()
    else:
        assert not page.locator("#recommendation-panel").is_visible()
        assert "Выберите платформу" in page.locator("#platform-hint").inner_text()
        page.screenshot(path=str(ARTIFACTS / f"connect-unknown-initial-{width}.png"), full_page=True)
        page.locator('[data-platform="android"]').click()
        assert page.locator("#recommendation-panel").is_visible()
    assert page.locator("#installation-guide").count() == 0
    assert page.locator("#download-action").is_visible()
    assert page.locator("#connect-action").is_visible()
    android_selected = selected == "android" or (selected is None and name == "unknown")
    if android_selected:
        assert page.locator("#client-choices .client-card").nth(0).locator("strong").inner_text() == "ByMeVPN"
        assert page.locator("#client-choices .client-card").nth(1).locator("strong").inner_text() == "v2rayTun"
        assert page.locator("#client-choices .client-card").nth(1).locator("img").get_attribute("src") == "/app/assets/unnamed.webp?v=20261229.1"
        assert page.locator("#download-action").get_attribute("href") == "https://github.com/Brof14/ByMeVPN-app/releases/latest/download/ByMeVPN.apk"
        assert page.locator("#download-action").get_attribute("target") is None
        assert page.locator("#download-action").inner_text() == "Скачать"
        assert page.locator("#connect-action").get_attribute("href").startswith("bymevpn://login?sub=")
        page.locator("#client-choices .client-card").nth(1).click()
        assert [page.locator("#client-choices .client-card").nth(i).locator("strong").inner_text() for i in range(2)] == ["ByMeVPN", "v2rayTun"]
        assert page.locator("#client-choices .client-card").nth(1).get_attribute("aria-pressed") == "true"
        assert page.locator("#download-action").get_attribute("href") == "https://play.google.com/store/apps/details?id=com.v2raytun.android"
        assert page.locator("#connect-action").get_attribute("href").startswith("v2raytun://import/")
    elif selected == "windows":
        assert page.locator("#download-action").get_attribute("href") == "https://github.com/Brof14/ByMeVPN-app-windows/releases/latest"
        assert page.locator("#download-action").get_attribute("target") is None
        assert page.locator("#download-action").inner_text() == "Скачать"
        assert page.locator("#connect-action").get_attribute("href").startswith("bymevpn://login?sub=")
    else:
        assert page.locator("#connect-action").get_attribute("href").startswith("happ://add/")
    assert page.locator("#copy-subscription").is_visible()
    assert page.locator("#copy-subscription").inner_text() == "Скопировать ссылку"
    copy_box = page.locator("#copy-subscription").bounding_box()
    row_box = page.locator(".link-copy-row").bounding_box()
    assert copy_box and row_box and copy_box["width"] >= row_box["width"] - 1
    assert page.locator(".manual-import-note").count() == 1
    assert page.evaluate("""() => {
      const button = document.querySelector('#copy-subscription');
      const note = document.querySelector('.manual-import-note');
      return Boolean(button && note && (button.compareDocumentPosition(note) & Node.DOCUMENT_POSITION_FOLLOWING));
    }""")
    alternatives = page.locator("#alternatives")
    assert alternatives.is_visible()
    alternatives_toggle = page.locator("#alternatives-toggle")
    reveal = page.locator("#other-apps-wrap")
    alternatives_toggle.click()
    assert alternatives_toggle.get_attribute("aria-expanded") == "true"
    page.wait_for_function("document.querySelector(\"#other-apps-wrap\").getBoundingClientRect().height > 0")
    assert "0.14s" in reveal.evaluate("(el) => getComputedStyle(el).transitionDuration")
    alternatives_toggle.click()
    assert alternatives_toggle.get_attribute("aria-expanded") == "false"
    page.wait_for_function("document.querySelector(\"#other-apps-wrap\").hidden === true")
    alternatives_toggle.click()
    page.wait_for_function("document.querySelector(\"#other-apps-wrap\").getBoundingClientRect().height > 0")
    assert page.locator("#other-apps .other-app").count() >= 2
    assert page.locator("#alternative-count").count() == 0
    if android_selected:
        android_alternatives = [
            page.locator("#other-apps .other-app").nth(i).locator(".other-app-copy strong").inner_text()
            for i in range(page.locator("#other-apps .other-app").count())
        ]
        assert android_alternatives == ["Happ", "INCY", "Hiddify"]
        assert page.locator("#other-apps .other-app").filter(has_text="V2Box").count() == 0
    first_app = page.locator("#other-apps .other-app").first
    assert first_app.locator(".other-app-actions button").is_visible()
    assert first_app.locator(".other-app-actions a").is_visible()
    if width <= 390:
        assert first_app.locator(".other-app-actions").evaluate("(el) => getComputedStyle(el).display") == "grid"
    else:
        assert first_app.locator(".other-app-actions").evaluate("(el) => getComputedStyle(el).display") == "flex"
        assert first_app.locator(".other-app-actions").evaluate("(el) => getComputedStyle(el).flexDirection") == "row"
    if android_selected:
        first_app_name = first_app.locator(".other-app-copy strong").inner_text()
        expected_icon = first_app.locator(".other-app-icon").inner_html()
        expected_download = first_app.locator(".other-app-actions a").get_attribute("href")
        first_app.locator(".other-app-actions button").click()
        assert page.locator("#recommend-tag").inner_text() == "Выбрано: " + first_app_name
        assert [page.locator("#client-choices .client-card").nth(i).locator("strong").inner_text() for i in range(2)] == ["ByMeVPN", "v2rayTun"]
        assert page.locator("#client-choices .client-card").nth(0).get_attribute("aria-pressed") == "false"
        assert page.locator("#client-choices .client-card").nth(1).get_attribute("aria-pressed") == "false"
        selected_other = page.locator("#other-apps .other-app").filter(has_text=first_app_name)
        assert selected_other.count() == 1
        assert selected_other.locator(".other-app-actions button").get_attribute("aria-pressed") == "true"
        assert page.locator("#download-action").get_attribute("href") == expected_download
    if selected == "android" or (selected is None and name == "unknown"):
        assert page.locator("#other-apps .other-app").filter(has_text="v2rayNG").count() == 0
        assert page.locator("#other-apps .other-app").filter(has_text="sing-box").count() == 0
    if selected == "ios":
        assert page.get_by_text("V2Box", exact=True).is_visible()
        assert page.locator("#other-apps .other-app").filter(has_text="Streisand").count() == 0
    if selected == "windows":
        assert page.locator("#client-choices .client-card").nth(0).locator("strong").inner_text() == "ByMeVPN"
        assert page.locator("#client-choices .client-card").nth(1).locator("strong").inner_text() == "v2rayTun"
        assert page.get_by_text("Happ", exact=True).is_visible()
        assert page.get_by_text("INCY", exact=True).is_visible()
    page.locator('[data-tab="devices"]').click()
    assert page.locator("#page-devices").is_visible()
    device_row = page.locator("#device-list .device-row").first
    assert device_row.is_visible()
    page.route("**/connect/device/delete", lambda route: route.fulfill(
        status=200, content_type="application/json", body='{"ok":true}',
    ))
    remove_button = device_row.locator('[data-act="ask"]')
    remove_box = remove_button.bounding_box()
    assert remove_box and remove_box["width"] >= 44 and remove_box["height"] >= 44
    remove_button.click()
    device_row.locator('[data-act="delete"]').click()
    page.wait_for_function(
        "() => document.querySelectorAll('#device-list .device-row').length === 0"
    )
    page.locator('[data-tab="connection"]').click()
    assert page.locator("#page-connection").is_visible()
    page.wait_for_function("""() => {
      const page = document.querySelector("#page-connection");
      const toast = document.querySelector("#toast");
      return page && getComputedStyle(page).opacity === "1" &&
        page.getAnimations().every(animation => animation.playState !== "running") &&
        (!toast || toast.hidden);
    }""")
    assert page.locator("#support-footer").count() == 0
    assert page.locator("#share-panel").is_visible()
    if width <= 350:
        choices = page.locator("#client-choices")
        assert len(choices.evaluate("(el) => getComputedStyle(el).gridTemplateColumns.split(' ').filter(Boolean)")) == 1
        assert choices.locator(".client-meta strong").evaluate_all(
            "(items) => items.every(el => getComputedStyle(el).whiteSpace === 'nowrap' && el.scrollWidth <= el.clientWidth)"
        )

    if width <= 430:
        download_top = page.locator("#download-action").bounding_box()["y"]
        connect_top = page.locator("#connect-action").bounding_box()["y"]
        assert download_top < connect_top, (name, download_top, connect_top)
    if 700 <= width < 900:
        tablet = page.evaluate("""() => ({
          shellWidth: document.querySelector("#app").getBoundingClientRect().width,
          tabsPosition: getComputedStyle(document.querySelector("#main-tabs")).position,
          pageDisplay: getComputedStyle(document.querySelector("#page-connection")).display,
        })""")
        assert tablet["shellWidth"] >= 650, tablet
        assert tablet["tabsPosition"] == "static", tablet
        assert tablet["pageDisplay"] == "block", tablet

    if width >= 900:
        desktop = page.evaluate("""() => {
          const hero = document.querySelector("#page-connection .hero-wrap").getBoundingClientRect();
          const apps = document.querySelector("#page-connection #apps").getBoundingClientRect();
          const shell = document.querySelector("#app").getBoundingClientRect();
          return {
            display: getComputedStyle(document.querySelector("#page-connection")).display,
            tabsPosition: getComputedStyle(document.querySelector("#main-tabs")).position,
            shellWidth: shell.width,
            shellLeft: shell.left,
            shellRight: shell.right,
            heroBottom: hero.bottom,
            appsTop: apps.top,
            appWidth: apps.width,
          };
        }""")
        assert desktop["display"] == "block", desktop
        assert desktop["tabsPosition"] == "static", desktop
        assert 780 <= desktop["shellWidth"] <= 840, desktop
        assert desktop["appWidth"] == desktop["shellWidth"], desktop
        assert desktop["appsTop"] > desktop["heroBottom"], desktop
        assert desktop["shellLeft"] > 150, desktop
        assert desktop["shellRight"] < width - 150, desktop

    min_height = page.locator(".platform").first.bounding_box()["height"]
    assert min_height >= 44, (name, min_height)
    if width <= 390:
        platform_columns = page.locator("#platforms").evaluate("(el) => getComputedStyle(el).gridTemplateColumns.split(' ').filter(Boolean).length")
        assert platform_columns == 3, (name, platform_columns)
        platform_font = page.locator(".platform-label").first.evaluate("(el) => parseFloat(getComputedStyle(el).fontSize)")
        assert platform_font >= 12, (name, platform_font)
        actions = page.locator("#other-apps .other-app-actions").first
        assert actions.evaluate("(el) => getComputedStyle(el).display") == "grid"
        assert actions.locator("button").evaluate("(el) => parseFloat(getComputedStyle(el).fontSize)") >= 11
        assert actions.locator("button").bounding_box()["height"] >= 44
    no_horizontal_overflow(page, name)
    page.screenshot(path=str(ARTIFACTS / f"connect-{name}-{width}.png"), full_page=True)
    if name == "ios":
        manual_app = page.locator("#other-apps .other-app").filter(has_text="V2Box")
        if manual_app.count():
            manual_app.locator('button[data-client]').click()
            assert page.locator("#connect-action").inner_text() == "Скопировать ссылку"
            assert page.locator("#connect-action").get_attribute("href") == "#copy-subscription"
            assert page.locator("#connect-action").is_visible()
        no_horizontal_overflow(page, "ios-manual-client")
    context.close()


def test_landing(browser, *, width, height):
    context = browser.new_context(
        viewport={"width": width, "height": height}, device_scale_factor=1,
    )
    page = context.new_page()
    page.route("http://bymevpn.local/**", dispatch)
    page.goto("http://bymevpn.local/app", wait_until="load")
    assert page.get_by_role("link", name="Скачать ByMeVPN").is_visible()
    assert page.get_by_role("link", name="Скачать Happ вместо ByMeVPN").is_visible()
    no_horizontal_overflow(page, f"landing-{width}")
    page.screenshot(path=str(ARTIFACTS / f"android-landing-{width}.png"), full_page=True)
    context.close()


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            for name, width, height, ua, selected in (
                ("android", 320, 720, ANDROID_UA, "android"),
                ("android", 360, 780, ANDROID_UA, "android"),
                ("android", 390, 844, ANDROID_UA, "android"),
                ("android", 430, 932, ANDROID_UA, "android"),
                ("ios", 390, 844, IOS_UA, "ios"),
                ("windows", 768, 900, WINDOWS_UA, "windows"),
                ("windows", 1366, 768, WINDOWS_UA, "windows"),
                ("unknown", 375, 812, "ByMeVPN-VisualTests/1.0", None),
            ):
                test_connection(
                    browser, name=name, width=width, height=height,
                    ua=ua, selected=selected,
                )
            for width, height in ((320, 720), (390, 844), (1366, 768)):
                test_landing(browser, width=width, height=height)
        finally:
            browser.close()
    print(f"Visual layout checks passed; screenshots: {ARTIFACTS}")


if __name__ == "__main__":
    main()
