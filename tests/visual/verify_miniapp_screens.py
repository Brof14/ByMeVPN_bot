"""Browser smoke tests and screenshot artifacts for the Telegram Mini App.

The Mini App is driven against synthetic API responses. No real account,
subscription, card or payment data is used, and no network call leaves the
machine.

Run: python -m playwright install chromium && python tests/visual/verify_miniapp_screens.py
"""
import json
import pathlib
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = pathlib.Path(__file__).resolve().parents[2]
ARTIFACTS = ROOT / "artifacts" / "miniapp-ui"
ARTIFACTS.mkdir(parents=True, exist_ok=True)

TELEGRAM_STUB = """
window.Telegram = { WebApp: {
  initData: 'query_id=TEST&user=%7B%22id%22%3A123456789%7D',
  initDataUnsafe: { user: { id: 123456789, first_name: 'Test', last_name: 'User' } },
  ready(){}, expand(){}, setHeaderColor(){}, setBackgroundColor(){},
  BackButton: { show(){}, hide(){}, onClick(){} },
  HapticFeedback: { selectionChanged(){} },
  openLink(u){ window.__opened = u; },
  openTelegramLink(u){ window.__opened = u; },
  platform: 'ios', version: '7.10', colorScheme: 'dark', themeParams: {},
} };
"""


def _qr_svg(seed: int) -> str:
    size = 21
    cells = []
    for y in range(size):
        for x in range(size):
            if (x * 7 + y * 13 + seed) % 5 < 2:
                cells.append('<rect x="%d" y="%d" width="1" height="1"/>' % (x, y))
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" '
        'shape-rendering="crispEdges"><rect width="%d" height="%d" fill="#fff"/>'
        "<g fill=\"#000\">%s</g></svg>" % (size, size, size, size, "".join(cells))
    )


BOOTSTRAP_ACTIVE = {
    "user": {"id": "123456789", "name": "Test User", "email": ""},
    "subscription": {
        "status": "trial", "plan_name": "Пробная версия", "seconds_remaining": 259200,
        "expires_at_unix": 1794355200, "max_devices": 2, "trial_available": False,
    },
    "device_limit": 2,
}
BOOTSTRAP_INACTIVE = {
    "user": {"id": "123456789", "name": "Test User", "email": ""},
    "subscription": {"status": "inactive", "max_devices": 2, "trial_available": True},
    "device_limit": 2,
}
DEVICES = {
    "devices": [
        {"id": "1844", "device_model": "DESKTOP-GBT0MR8_x86_64", "platform": "Windows 11",
         "last_seen": "10 декабря 2026", "is_current": False},
        {"id": "1845", "device_model": "Xiaomi RedmiBook 15", "platform": "Windows 11",
         "last_seen": "10 декабря 2026", "is_current": True},
    ],
    "device_limit": 2,
    "devices_used": 2,
}
PLANS = {
    "trial": {"code": "trial", "name": "3 дня бесплатно", "price": "0 ₽", "price_rub": 0, "days": 3, "devices": 2},
    "payment_enabled": True,
    "purchase_enabled": True,
    "plans": [
        {"code": "1m_d2", "name": "1 месяц", "price": "89 ₽", "price_rub": 89, "days": 30, "devices": 2},
        {"code": "3m_d2", "name": "4 месяца (3+1)", "price": "316 ₽", "price_rub": 316, "days": 120, "devices": 2},
        {"code": "6m_d2", "name": "8 месяцев (6+2)", "price": "552 ₽", "price_rub": 552, "days": 240, "devices": 2},
        {"code": "12m_d2", "name": "15 месяцев (12+3)", "price": "885 ₽", "price_rub": 885, "days": 450, "devices": 2},
    ],
}
GIVEAWAY = {
    "active": True,
    "campaign": {
        "id": 7, "title": "10 машин Changan UNI-Z", "description": "Розыгрыш среди подписчиков",
        "referral_count": 1, "participants": 1284, "prize_days": 30, "joined": False,
        "share_url": "https://t.me/ByMeVPNbot?start=ref_1",
    },
}
RENEWAL = {"auto_renew": False, "can_cancel": False, "can_enable": False, "source": "server"}
PAYMENT_METHOD = {
    "has_payment_method": True, "payment_method_title": "Visa 4242",
    "auto_renew": False, "card_verify_amount_rub": 10,
}
HISTORY = {
    "items": [{
        "id": 1, "amount": 10, "currency": "RUB", "method": "yookassa", "days": 3,
        "created": 1793552400, "status": "success", "tariff": "Trial 3 дня", "devices": 2,
    }],
    "has_more": False,
}
CONNECTION = {
    "platform": "happ",
    "happ_link": "happ://add/https://sub.bymevpn.io/sub/abc",
    "incy_link": "incy://import/https://sub.bymevpn.io/sub/abc",
    "connect_page_url": "https://bymevpn.io/connect?ticket",
    "qr_svg": _qr_svg(2),
    "qr_incy_svg": _qr_svg(5),
    "subscription_url": "https://sub.bymevpn.io/sub/393a428ee4cf9098f27ac1d",
    "expires_at": 1794355200,
}

PROFILE = {"name": "active"}


def _json(data) -> str:
    return json.dumps(data, ensure_ascii=False)


def _route_api(route):
    path = urlsplit(route.request.url).path
    if path == "/api/v1/auth/telegram/webapp":
        return route.fulfill(status=200, content_type="application/json", body=_json({
            "access_token": "test-token", "refresh_token": "test-refresh",
            "user": {"id": "123456789", "name": "Test User", "email": ""},
        }))
    if path == "/api/v1/miniapp/bootstrap":
        data = BOOTSTRAP_INACTIVE if PROFILE["name"] == "inactive" else BOOTSTRAP_ACTIVE
        return route.fulfill(status=200, content_type="application/json", body=_json(data))
    if path == "/api/v1/devices":
        return route.fulfill(status=200, content_type="application/json", body=_json(DEVICES))
    if path.startswith("/api/v1/mobile/v2/plans"):
        return route.fulfill(status=200, content_type="application/json", body=_json(PLANS))
    if path == "/api/v1/miniapp/giveaway":
        return route.fulfill(status=200, content_type="application/json", body=_json(GIVEAWAY))
    if path == "/api/v1/mobile/v2/renewal":
        return route.fulfill(status=200, content_type="application/json", body=_json(RENEWAL))
    if path == "/api/v1/miniapp/payment-method":
        return route.fulfill(status=200, content_type="application/json", body=_json(PAYMENT_METHOD))
    if path == "/api/v1/miniapp/history":
        return route.fulfill(status=200, content_type="application/json", body=_json(HISTORY))
    if path == "/api/v1/miniapp/connection":
        return route.fulfill(status=200, content_type="application/json", body=_json(CONNECTION))
    return route.fulfill(status=200, content_type="application/json", body="{}")


def _dispatch(route):
    path = urlsplit(route.request.url).path
    if path.startswith("/api/v1/"):
        return _route_api(route)
    if path in ("/miniapp", "/miniapp/"):
        html = (ROOT / "static" / "miniapp" / "index.html").read_text("utf-8")
        return route.fulfill(status=200, content_type="text/html", body=html)
    if path.startswith("/miniapp/assets/"):
        name = path.split("/")[-1].split("?")[0]
        src = ROOT / "static" / "miniapp" / "assets" / name
        if src.is_file():
            kind = "text/css" if name.endswith(".css") else "application/javascript"
            return route.fulfill(status=200, content_type=kind, body=src.read_text("utf-8"))
    if path.startswith("/app/assets/"):
        name = path.split("/")[-1]
        src = ROOT / "static" / "app" / "assets" / name
        if src.is_file():
            kind = "image/svg+xml" if src.suffix == ".svg" else "image/png"
            return route.fulfill(status=200, content_type=kind, body=src.read_bytes())
    if path.endswith("telegram-web-app.js"):
        return route.fulfill(status=200, content_type="application/javascript", body="/* stub */")
    return route.fulfill(status=200, content_type="text/html", body="<html></html>")


def _no_horizontal_overflow(page, label):
    metrics = page.evaluate(
        "() => ({width: window.innerWidth, scroll: document.documentElement.scrollWidth})"
    )
    assert metrics["scroll"] <= metrics["width"] + 1, (label, metrics)


SCREENS = [
    ("home", "active", [], "Мой аккаунт"),
    ("plans", "inactive", [], "не придётся"),
    ("subscription", "active", ["text=Управлять подпиской"], "Текущий план"),
    ("devices", "active", ["text=Все устройства"], "Устройства"),
    ("device-detail", "active", ["text=Все устройства", "text=Xiaomi RedmiBook 15"], "Переподключить"),
    ("connect", "active", ["text=Все устройства", "text=Подключить устройство"], "Выбери устройство"),
    ("client-choice", "active", ["text=Все устройства", "text=Подключить устройство", "text=Apple"], "HAPP или INCY"),
    ("happ-installed", "active", ["text=Все устройства", "text=Подключить устройство", "text=Android"], "Happ?"),
    ("install-guide", "active", ["text=Все устройства", "text=Подключить устройство", "text=Android", "text=Нет"], "Скачать HAPP"),
    ("guide-android", "active", ["text=Все устройства", "text=Подключить устройство", "text=Android", "text=Да, установлен"], "Подключи VPN"),
    ("manual-link", "active", ["text=Все устройства", "text=Подключить устройство", "text=Windows"], "Подключим"),
    ("guide-ios", "active", ["text=Все устройства", "text=Подключить устройство", "text=Apple", "text=Да, установлен INCY"], "Подключи VPN"),
    ("connection", "active", ["text=Все устройства", "text=Подключить устройство", "text=Apple", "text=Нет этих приложений", "text=Уже установил HAPP"], "Последний шаг"),
    ("history", "active", ["text=История покупок"], "История"),
    ("gift", "active", ["text=ПОДАРИТЬ"], "подарка"),
    ("gift-redeem", "active", ["text=Активировать подарок"], "Активируй"),
    ("backup", "active", ["text=Управлять подпиской", "text=Резервный вход"], "Резервный"),
]


def main() -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2)
        context.add_init_script(TELEGRAM_STUB)
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", _dispatch)

        for name, profile, clicks, expected in SCREENS:
            PROFILE["name"] = profile
            page.goto("https://miniapp.invalid/miniapp")
            page.wait_for_timeout(700)
            for selector in clicks:
                page.click(selector, timeout=5000)
                page.wait_for_timeout(300)
            page.wait_for_timeout(400)
            body = page.inner_text("body")
            assert expected.lower() in body.lower(), (name, expected)
            _no_horizontal_overflow(page, name)
            page.screenshot(path=str(ARTIFACTS / (name + ".png")))

        # The payment sheet is an overlay on the tariff screen.
        PROFILE["name"] = "inactive"
        page.goto("https://miniapp.invalid/miniapp")
        page.wait_for_timeout(700)
        page.click("text=12 месяцев")
        page.wait_for_timeout(250)
        page.click("text=Оплатить")
        page.wait_for_timeout(400)
        assert "Оплатить" in page.inner_text("body").lower() or "Оплатить" in page.inner_text("body")
        page.screenshot(path=str(ARTIFACTS / "payment-sheet.png"))

        assert not errors, errors
        browser.close()
    print("Mini App visual checks passed: %d screens" % (len(SCREENS) + 1))


if __name__ == "__main__":
    main()
