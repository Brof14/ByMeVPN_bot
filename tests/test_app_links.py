"""Tests for the Telegram → ByMeVPN app handover links."""
import time
import unittest
import os
import json
import re
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from app_links import (
    APP_LOGIN_CONTENT_SECURITY_POLICY,
    build_app_login_url,
    build_app_telegram_auth_url,
    build_app_redirect_url,
    build_connect_page_url,
    build_family_connect_page_url,
    verify_family_connect_token,
    build_connect_ticket,
    read_connect_ticket,
    CONNECT_TICKET_TTL_SECONDS,
    build_connect_device_delete_ticket,
    read_connect_device_delete_ticket,
    CONNECT_DEVICE_DELETE_TTL_SECONDS,
    build_whitelist_checkout_url,
    read_whitelist_checkout_ticket,
    WHITELIST_CHECKOUT_TTL_SECONDS,
    render_app_open_page,
    render_connection_choice_page,
)
from keyboards import app_open_kb


class TestAppLinkBuilders(unittest.TestCase):
    def test_connection_button_requires_an_explicit_https_page_origin(self):
        with patch("app_links.APP_CONNECT_PAGE_URL", ""):
            with self.assertRaises(RuntimeError):
                build_connect_page_url("https://sub.example/private-token")

        with (
            patch("app_links.APP_CONNECT_PAGE_URL", "https://connect.example:8443"),
            patch.dict(os.environ, {"APP_HANDOFF_SECRET": "isolated-test-secret"}),
        ):
            url = build_connect_page_url("https://sub.example/private-token", "tester")
        self.assertEqual(urlsplit(url).netloc, "connect.example:8443")
        self.assertIn("/connect?ticket=", url)
        self.assertNotIn("private-token", url)

    def test_signed_one_tap_checkout_tickets_bind_owner_terms_and_expiry(self):
        with (
            patch("app_links.APP_CONNECT_PAGE_URL", "https://connect.example"),
            patch.dict(os.environ, {"APP_HANDOFF_SECRET": "isolated-test-secret"}),
        ):
            white_url = build_whitelist_checkout_url(
                123, 50, "cryptobot", order_ref="order_ref_0123456789",
                now=1_000_000,
            )
            white_ticket = parse_qs(urlsplit(white_url).query)["ticket"][0]
            white = read_whitelist_checkout_ticket(white_ticket, now=1_000_001)
            self.assertEqual(white, {
                "user_id": 123,
                "package_gb": 50,
                "provider": "cryptobot",
                "order_ref": "order_ref_0123456789",
                "return_path": "",
            })
            self.assertNotIn("order_ref_0123456789", white_url)
            with self.assertRaisesRegex(ValueError, "expired"):
                read_whitelist_checkout_ticket(
                    white_ticket, now=1_000_000 + WHITELIST_CHECKOUT_TTL_SECONDS,
                )



        with (
            patch("app_links.APP_CONNECT_PAGE_URL", "https://connect.example"),
            patch.dict(os.environ, {"APP_HANDOFF_SECRET": "different-secret"}),
        ):
            with self.assertRaisesRegex(ValueError, "invalid or expired"):
                read_whitelist_checkout_ticket(white_ticket, now=1_000_001)

    def test_device_delete_ticket_is_owner_bound_and_valid_for_one_week(self):
        with patch.dict(os.environ, {"APP_HANDOFF_SECRET": "isolated-test-secret"}):
            ticket = build_connect_device_delete_ticket(123, 456, now=1_000_000)
            self.assertEqual(
                read_connect_device_delete_ticket(
                    ticket, now=1_000_000 + CONNECT_DEVICE_DELETE_TTL_SECONDS - 1,
                ),
                {"user_id": 123, "device_id": 456},
            )
            with self.assertRaisesRegex(ValueError, "expired"):
                read_connect_device_delete_ticket(
                    ticket, now=1_000_000 + CONNECT_DEVICE_DELETE_TTL_SECONDS,
                )

    def test_login_url_keeps_subscription_and_user_name(self):
        url = build_app_login_url("https://sub.example/abc?token=1&x=2", "@user name")

        self.assertTrue(url.startswith("bymevpn://login?"))
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query["sub"], ["https://sub.example/abc?token=1&x=2"])
        self.assertEqual(query["name"], ["@user name"])

    def test_redirect_url_targets_the_public_handover_page(self):
        with patch.dict(os.environ, {"APP_HANDOFF_SECRET": "isolated-test-secret"}):
            url = build_app_redirect_url("https://sub.example/abc", "user")

        self.assertIn("/app/login?", url)
        self.assertEqual(urlsplit(url).scheme, "https")
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(set(query), {"ticket"})
        with patch.dict(os.environ, {"APP_HANDOFF_SECRET": "isolated-test-secret"}):
            self.assertEqual(read_connect_ticket(query["ticket"][0])["subscription_url"], "https://sub.example/abc")
        self.assertNotIn("https://sub.example/abc", url)

    def test_unsafe_public_url_cannot_carry_subscription_credentials(self):
        with patch("app_links.APP_PUBLIC_URL", "http://public.example:8080"):
            with self.assertRaises(ValueError):
                build_app_redirect_url("https://sub.example/private-token", "user")
            self.assertNotIn("sub=", build_app_redirect_url())

    def test_empty_login_url_opens_the_app_without_parameters(self):
        self.assertEqual(build_app_login_url(), "bymevpn://login")
        self.assertTrue(build_app_redirect_url().endswith("/app/login"))

    def test_telegram_auth_handoff_contains_no_subscription_bearer_link(self):
        self.assertEqual(build_app_telegram_auth_url(), "bymevpn://login?auth=telegram")


class TestFamilyConnectionLinks(unittest.TestCase):
    def test_family_link_hides_subscription_url_and_is_bound_to_owner_key_name_and_epoch(self):
        seed = "ab" * 32
        subscription = "https://sub.example/private-profile"
        with (
            patch("app_links.APP_CONNECT_PAGE_URL", "https://connect.example"),
            patch.dict(os.environ, {"APP_HANDOFF_SECRET": "isolated-family-secret"}),
        ):
            url = build_family_connect_page_url(
                subscription, "Иван Петров", user_id=123, key_id=7, link_seed=seed,
            )
            query = parse_qs(urlsplit(url).query)
            signature = query["s"][0]
            self.assertEqual(query["u"], ["123"])
            self.assertEqual(query["k"], ["7"])
            self.assertEqual(query["n"], ["Иван Петров"])
            self.assertEqual(query["f"], ["1"])
            self.assertNotIn("private-profile", url)
            self.assertTrue(verify_family_connect_token(
                123, 7, subscription, "Иван Петров", signature, link_seed=seed,
            ))
            self.assertFalse(verify_family_connect_token(
                123, 8, subscription, "Иван Петров", signature, link_seed=seed,
            ))
            self.assertFalse(verify_family_connect_token(
                123, 7, subscription, "Другой человек", signature, link_seed=seed,
            ))
            self.assertFalse(verify_family_connect_token(
                123, 7, subscription, "Иван Петров", signature, link_seed="cd" * 32,
            ))
            self.assertFalse(verify_family_connect_token(
                124, 7, subscription, "Иван Петров", signature, link_seed=seed,
            ))

    def test_family_page_has_inviter_and_restricted_navigation_mode(self):
        page = render_connection_choice_page(
            "https://sub.example/private-profile",
            devices=[{"id": 777, "model": "Private Owner Device", "os": "Android"}],
            whitelist_links=[{"gb": 10, "urls": [{"provider": "yookassa", "label": "ЮKassa", "url": "https://pay.example/private-owner"}]}],
            family_mode=True, inviter_name="Иван Петров",
        )
        self.assertIn("const familyMode=true", page)
        self.assertIn('id="family-note"', page)
        self.assertIn('body.family-mode #page-traffic', page)
        self.assertIn('body.family-mode #page-devices', page)
        self.assertIn('body.family-mode #main-tabs', page)
        self.assertIn('note.textContent="Вас пригласил "+inviterName', page)
        self.assertNotIn("__FAMILY_MODE__", page)
        self.assertNotIn("__INVITER_NAME__", page)
        self.assertNotIn("__FAMILY_URL__", page)
        self.assertIn('const devices=JSON.parse("[]")', page)
        self.assertNotIn("Private Owner Device", page)
        # The deliberately empty family devices payload protects owner-only IDs.
        self.assertIn('const tariffs=JSON.parse("[]")', page)
        self.assertIn('const whitelist=JSON.parse("[]")', page)
        self.assertIn("const userId=0", page)
        self.assertNotIn("/connect/checkout?ticket=", page)


class TestAppOpenPage(unittest.TestCase):
    def test_page_contains_automatic_redirect_and_manual_button(self):
        page = render_app_open_page("bymevpn://login?sub=https%3A%2F%2Fsub.example%2Fabc")

        self.assertIn("window.location.href = target", page)
        self.assertIn('id="open-app"', page)
        self.assertIn("Открыть ByMeVPN", page)
        self.assertIn("intent://login", page)

    def test_page_uses_same_origin_brand_mark(self):
        page = render_app_open_page("bymevpn://login")

        self.assertIn('src="/app/logo"', page)
        self.assertIn('alt="Логотип ByMeVPN"', page)

    def test_content_security_policy_allows_same_origin_logo(self):
        self.assertIn("default-src 'none'", APP_LOGIN_CONTENT_SECURITY_POLICY)
        self.assertIn("img-src 'self'", APP_LOGIN_CONTENT_SECURITY_POLICY)
        self.assertIn("connect-src 'self'", APP_LOGIN_CONTENT_SECURITY_POLICY)

    def test_brand_mark_asset_is_committed(self):
        from pathlib import Path

        logo = Path(__file__).resolve().parents[1] / "static" / "bymevpn-mark.png"
        self.assertTrue(logo.is_file())
        self.assertGreater(logo.stat().st_size, 1024)
        self.assertEqual(logo.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        optimized = logo.parent / "app" / "assets" / "bymevpn-logo.png"
        self.assertTrue(optimized.is_file())
        self.assertLess(optimized.stat().st_size, logo.stat().st_size)
        self.assertEqual(struct.unpack(">II", optimized.read_bytes()[16:24]), (128, 128))

    def test_untrusted_values_cannot_break_out_of_script(self):
        page = render_app_open_page(
            'bymevpn://login?name=</script><script>alert(1)</script>'
        )

        self.assertNotIn("</script><script>alert(1)</script>", page)
        self.assertEqual(page.count("</script>"), 1)

    def test_connection_page_uses_import_links_not_encoded_open_only_urls(self):
        page = render_connection_choice_page("https://sub.example/abc")

        self.assertIn("happ://add/https://sub.example/abc", page)
        self.assertIn("incy://import/https://sub.example/abc", page)
        self.assertNotIn("happ://add/https%3A%2F%2F", page)
        self.assertIn("Koala Clash", page)
        self.assertIn("v2rayN", page)
        self.assertIn("koala-clash/releases/latest", page)
        self.assertIn("play.google.com/store/apps/details?id=llc.itdev.incy", page)
        self.assertIn("play.google.com/store/apps/details?id=com.happproxy", page)

    def test_connection_page_shows_subscription_expiry_and_second_device_qr(self):
        page = render_connection_choice_page(
            "https://sub.example/private-profile",
            expires_at=1_900_000_000,
        )
        self.assertIn("Другое устройство", page)
        self.assertIn("Как подключить второй телефон?", page)
        self.assertIn('class="qr-image"', page)
        self.assertIn("<svg", page)
        self.assertIn('class="qr-logo"', page)
        self.assertNotIn("<?xml", page)
        self.assertIn("const expiresAt=1900000000", page)
        self.assertIn('id="expiry-remaining"', page)
        self.assertIn('id="expiry-date"', page)
        self.assertIn("happ://add/https://sub.example/private-profile", page)

    def test_legacy_connection_ticket_keeps_unknown_expiry_without_broken_template_tokens(self):
        page = render_connection_choice_page("https://sub.example/abc")
        self.assertIn("const expiresAt=0", page)
        self.assertNotIn("__QR_SVG__", page)
        self.assertNotIn("__EXPIRES_AT__", page)

    def test_download_and_platform_mapping_preserves_existing_clients(self):
        page = render_connection_choice_page("https://sub.example/abc")
        encoded = re.search(r'const apps=JSON.parse\(("(?:\\.|[^"\\])*")\)', page)
        self.assertIsNotNone(encoded)
        apps = json.loads(json.loads(encoded.group(1)))
        self.assertEqual([a["name"] for a in apps["android"]], ["Happ", "INCY", "v2rayTun", "Hiddify", "sing-box"])
        self.assertNotIn("ByMeVPN", [app["name"] for app in apps["android"]])
        self.assertTrue(all(urlsplit(app["download"]).hostname == "play.google.com" for app in apps["android"]))
        self.assertTrue(apps["android"][0]["deep"].startswith("happ://add/"))
        self.assertIn("sub.example", apps["android"][0]["deep"])
        self.assertEqual(urlsplit(apps["android"][0]["download"]).scheme, "https")
        self.assertEqual(
            [a["name"] for a in apps["ios"]],
            ["INCY", "Happ", "Hiddify", "V2Box", "OneXray", "4net"],
        )
        self.assertTrue(all(urlsplit(app["download"]).hostname == "apps.apple.com" for app in apps["ios"]))
        ios = {a["name"]: a for a in apps["ios"]}
        self.assertIn("v2box://install-sub?url=", ios["V2Box"]["deep"])
        self.assertIn("url=", ios["V2Box"]["deep"])
        for platform in ("windows", "macos", "linux"):
            self.assertIn("v2rayN", [a["name"] for a in apps[platform]])
            self.assertIn("Koala Clash", [a["name"] for a in apps[platform]])
            self.assertTrue(all("ByMeVPN-v1.0.14.apk" not in a["download"] for a in apps[platform]))

    def test_connection_page_is_compact_branded_and_uses_working_sections(self):
        page = render_connection_choice_page(
            "https://sub.example/abc",
            user_id=123,
            device_limit=5,
            devices=[{"id": 7, "model":"Pixel 9","os":"Android","last_seen":1_900_000_000,
                     "user_agent":"Happ/1.2 (Android)"}],
            whitelist_links=[{
                "gb":10,"price":39,
                "urls":[{"label":"ЮKassa","url":"https://connect.example/y"},
                        {"label":"Stars","url":"https://connect.example/s"},
                        {"label":"CryptoBot","url":"https://connect.example/c"}],
            }],
        )
        for label in ("Android", "iPhone / iPad", "Windows", "macOS", "Linux"):
            self.assertIn(label, page)
        self.assertIn('id="platforms"', page)
        self.assertIn('id="page-subscription"', page)
        self.assertIn('id="page-traffic"', page)
        self.assertIn('id="page-devices"', page)
        self.assertNotIn('id="page-profile"', page)
        self.assertIn('class="tabs"', page)
        self.assertNotIn('class="garland garland-side left"', page)
        self.assertNotIn('class="garland garland-side right"', page)
        self.assertIn('class="garland garland-drape garland-top"', page)
        self.assertIn("santa-hat", page)
        self.assertIn('class="holiday-garland"', page)
        self.assertIn('class="santa-flight"', page)
        self.assertIn("santaFlight 12s", page)
        self.assertIn(".client-card:only-child{grid-column:1/-1;justify-self:stretch;width:100%;max-width:none}", page)
        self.assertIn("android:'<svg", page)
        self.assertIn("M7.1 7.7", page)
        self.assertIn("Итоги 2026 года", page)
        self.assertIn("Подписка", page)
        self.assertNotIn("Трафик</button>", page)
        self.assertIn("Подключение</button>", page)
        self.assertIn("Подписка</button>", page)
        self.assertNotIn("₽/мес", page)
        self.assertIn("Белые списки", page)
        self.assertNotIn("requestAnimationFrame(tick)", page)
        self.assertNotIn("requestAnimationFrame(draw)", page)
        self.assertIn("Другое устройство", page)
        self.assertNotIn("ЗИМА", page)
        self.assertNotIn("snowbank", page)
        self.assertNotIn("Подключить вручную", page)
        self.assertIn('src="/app/assets/bymevpn-logo.png?v=20261217"', page)
        self.assertIn("QR-код", page)
        self.assertIn("Подключить VPN", page)
        self.assertIn("Белые списки", page)
        self.assertIn("CryptoBot", page)
        self.assertIn("Поделиться с близкими", page)
        self.assertIn("Pixel 9", page)
        self.assertIn("Happ", page)
        self.assertIn("Удалить устройство", page)
        self.assertNotIn("Добавьте подписку", page)
        self.assertNotIn("t.me/ByMeVPNbot", page)
        self.assertNotIn("Управлять устройствами", page)
        self.assertIn("navigator.share", page)
        self.assertIn('id="copy-subscription"', page)
        self.assertIn('id="share-subscription"', page)
        self.assertIn('id="add-device"', page)
        self.assertIn('window.addEventListener("load",()=>window.setTimeout(()=>{const n=', page)
        self.assertIn('navigator.sendBeacon("/connect/metrics"', page)
        self.assertIn("prefers-reduced-motion", page)
        self.assertIn("Скопировать страницу", page)
        self.assertIn("pay-option--yookassa", page)
        self.assertIn("pay-option--stars", page)
        self.assertIn("pay-option--crypto", page)
        self.assertNotIn("/app/assets/android.png", page)
        self.assertIn('android:\'<svg viewBox="0 0 24 24"', page)
        self.assertIn(".client-card:only-child{grid-column:1/-1;justify-self:stretch;width:100%;max-width:none}", page)
        self.assertLess(page.index('id="download-action"'), page.index('id="connect-action"'))

    def test_connection_page_lists_all_tariffs_and_white_list_packages(self):
        page = render_connection_choice_page("https://sub.example/abc", user_id=123, device_limit=2)
        encoded = re.search(r'const tariffs=JSON\.parse\(("(?:\\.|[^"\\])*")\)', page)
        self.assertIsNotNone(encoded)
        tariffs = json.loads(json.loads(encoded.group(1)))
        self.assertEqual(len(tariffs), 12)
        prices = {(t["devices"], t["months"]): t["price"] for t in tariffs}
        self.assertEqual(prices[(2, 1)], 119)
        self.assertEqual(prices[(2, 12)], 1079)
        self.assertEqual(prices[(5, 1)], 149)
        self.assertEqual(prices[(5, 6)], 769)
        self.assertEqual(prices[(10, 1)], 249)
        self.assertEqual(prices[(10, 12)], 2299)
        self.assertTrue(all(t["url"].startswith("/connect/checkout?ticket=") for t in tariffs))
        encoded = re.search(r'const whitelist=JSON\.parse\(("(?:\\.|[^"\\])*")\)', page)
        packages = json.loads(json.loads(encoded.group(1)))
        self.assertEqual([(p["gb"], p["price"]) for p in packages], [(10, 39), (20, 69), (50, 139), (100, 249)])
        self.assertTrue(all(str(t["price"]).endswith("9") for t in tariffs))
        self.assertTrue(all(p["urls"] == [] for p in packages))
        encoded = re.search(r'const devices=JSON\.parse\(("(?:\\.|[^"\\])*")\)', page)
        devices = json.loads(json.loads(encoded.group(1)))
        self.assertEqual(devices, [])

    def test_connection_page_renders_separate_white_list_usage_and_renewal(self):
        page = render_connection_choice_page(
            "https://sub.example/abc",
            user_id=123,
            whitelist_links=[{
                "gb": 10, "price": 39,
                "urls": [{"provider": "yookassa", "label": "ЮKassa", "url": "https://connect.example/pay"}],
            }],
            whitelist_usage=[{
                "gb": 20, "renew_gb": 10, "used_gb": 7.5,
                "remaining_gb": 12.5, "remaining_percent": 62,
                "enabled": True,
            }],
        )
        encoded = re.search(r'const whitelistUsage=JSON\.parse\(("(?:\\.|[^"\\])*")\)', page)
        self.assertIsNotNone(encoded)
        usage = json.loads(json.loads(encoded.group(1)))
        self.assertEqual(usage[0]["gb"], 20)
        self.assertEqual(usage[0]["renew_gb"], 10)
        self.assertEqual(usage[0]["remaining_gb"], 12.5)
        self.assertIn("whitelist-usage", page)
        self.assertIn("Продлить текущий пакет", page)
        self.assertIn("обычный VPN остаётся безлимитным", page)

    def test_connection_page_device_rows_carry_client_and_delete_ticket(self):
        page = render_connection_choice_page(
            "https://sub.example/abc", user_id=123, device_limit=5,
            devices=[{"id": 7, "model": "Pixel 9", "os": "Android", "last_seen": 1_900_000_000,
                     "user_agent": "Happ/1.2 (Android)"},
                    {"id": 8, "model": "iPhone 15", "os": "iOS", "last_seen": 1_899_999_000,
                     "user_agent": "INCY/2.0 iOS"}],
        )
        encoded = re.search(r'const devices=JSON\.parse\(("(?:\\.|[^"\\])*")\)', page)
        devices = json.loads(json.loads(encoded.group(1)))
        self.assertEqual([d["client"] for d in devices], ["Happ", "INCY"])
        self.assertEqual([d["client_icon"] for d in devices], ["happ", "incy"])
        self.assertTrue(all(d["delete_ticket"] for d in devices))
        self.assertIn("/connect/device/delete", page)

    def test_connection_page_without_owner_has_no_checkout_or_delete_actions(self):
        page = render_connection_choice_page("https://sub.example/abc")
        encoded = re.search(r'const tariffs=JSON\.parse\(("(?:\\.|[^"\\])*")\)', page)
        tariffs = json.loads(json.loads(encoded.group(1)))
        self.assertTrue(all(t["url"] == "" for t in tariffs))
        self.assertNotIn("/connect/checkout?ticket=", page)

    def test_connection_page_escapes_script_endings_and_template_markers(self):
        page = render_connection_choice_page("https://sub.example/__APPS__?x=</script>")
        self.assertNotIn("</script>\u003cscript>", page)
        self.assertEqual(page.count("</script>"), 1)
        self.assertIn("__APPS__", page)  # appears only inside the safely encoded URL
        self.assertIn("\\u003c/script\\u003e", page)


class TestConnectionPageHttp(unittest.TestCase):
    def test_current_and_legacy_tickets_expire(self):
        import base64
        from app_links import _connect_aead
        with patch.dict(os.environ, {"APP_HANDOFF_SECRET": "isolated-test-secret"}):
            ticket = build_connect_ticket("https://sub.example/demo", now=1_000_000)
            self.assertEqual(read_connect_ticket(ticket, now=1_000_000 + 3599)["subscription_url"], "https://sub.example/demo")
            with self.assertRaisesRegex(ValueError, "expired"):
                read_connect_ticket(ticket, now=1_000_000 + 3600)
            with self.assertRaisesRegex(ValueError, "expired"):
                read_connect_ticket(ticket, now=1_000_001 + CONNECT_TICKET_TTL_SECONDS)
            payload = json.dumps({"sub": "https://sub.example/demo", "exp": 1_000_000 + 900}).encode()
            nonce = os.urandom(12)
            legacy = base64.urlsafe_b64encode(nonce + _connect_aead().encrypt(nonce, payload, b"bymevpn-connect-ticket-v1")).decode().rstrip("=")
            self.assertEqual(read_connect_ticket(legacy, now=1_000_000 + 1800)["subscription_url"], "https://sub.example/demo")
            with self.assertRaisesRegex(ValueError, "expired"):
                read_connect_ticket(legacy, now=1_000_001 + CONNECT_TICKET_TTL_SECONDS)

    def test_verified_import_links_escape_query_and_warning(self):
        page = render_connection_choice_page("https://sub.example/abc?x=1&y=2")
        encoded = re.search(r'const apps=JSON.parse\(("(?:\\.|[^"\\])*")\)', page)
        apps = json.loads(json.loads(encoded.group(1)))
        android = {a["name"]: a for a in apps["android"]}
        self.assertEqual(parse_qs(urlsplit(android["Hiddify"]["deep"]).query)["url"], ["https://sub.example/abc?x=1&y=2"])
        self.assertIn("v2raytun://import/https://sub.example/abc?x=1&y=2", android["v2rayTun"]["deep"])
        self.assertTrue(android["sing-box"]["manual"])
        self.assertIn("JSON", android["sing-box"]["note"])

    def test_valid_and_expired_tickets_keep_existing_security_contract(self):
        from fastapi.testclient import TestClient
        from webhook import app

        with patch.dict(os.environ, {"APP_HANDOFF_SECRET": "isolated-test-secret"}):
            client = TestClient(app)
            ticket = build_connect_ticket("https://sub.example/preview")
            response = client.get("/connect", params={"ticket": ticket})
            self.assertEqual(response.status_code, 200)
            self.assertIn("Подключение VPN", response.text)
            self.assertIn("no-store", response.headers["cache-control"])
            self.assertIn("default-src 'none'", response.headers["content-security-policy"])
            long_lived = build_connect_ticket("https://sub.example/preview", now=int(time.time()) - CONNECT_TICKET_TTL_SECONDS - 1)
            self.assertEqual(client.get("/connect", params={"ticket": long_lived}).status_code, 400)
            self.assertEqual(client.get("/connect", params={"ticket": "invalid"}).status_code, 400)


class TestAppOpenKeyboard(unittest.TestCase):
    def test_long_deep_link_does_not_exceed_telegram_copy_limit(self):
        markup = app_open_kb("https://public.example/app/login", "bymevpn://login?sub=" + "x" * 400)
        self.assertEqual(markup.inline_keyboard[0][0].url, "https://public.example/app/login")
        self.assertEqual(markup.inline_keyboard[1][0].callback_data, "my_keys")

    def test_first_button_opens_app_and_copy_stays_as_fallback(self):
        markup = app_open_kb("http://example.test/app/login?sub=1", "bymevpn://login?sub=1")

        self.assertEqual(markup.inline_keyboard[0][0].url, "http://example.test/app/login?sub=1")
        self.assertEqual(
            markup.inline_keyboard[1][0].copy_text.text,
            "bymevpn://login?sub=1",
        )


class TestAppLoginHandler(unittest.IsolatedAsyncioTestCase):
    async def test_active_customer_gets_one_tap_open_button(self):
        from handlers.start import _handle_app_login

        message = SimpleNamespace(
            from_user=SimpleNamespace(username="customer"),
            answer=AsyncMock(),
        )
        key = {
            "expiry": int(time.time()) + 86400,
            "key": "https://sub.example/abc",
        }
        with (
            patch("handlers.start._user_state", new=AsyncMock(return_value="active")),
            patch("handlers.start.get_user_keys", new=AsyncMock(return_value=[key])),
        ):
            await _handle_app_login(message, 123, "Customer")

        text = message.answer.await_args.args[0]
        markup = message.answer.await_args.kwargs["reply_markup"]
        open_button = markup.inline_keyboard[0][0]
        self.assertIn("Открыть приложение", text)
        self.assertIn("/app/login?", open_button.url)
        self.assertTrue(open_button.url.startswith("http"))
        self.assertEqual(
            markup.inline_keyboard[1][0].copy_text.text.startswith("bymevpn://login?"),
            True,
        )

    async def test_insecure_public_handover_uses_copy_only(self):
        from handlers.start import _handle_app_login
        message = SimpleNamespace(from_user=SimpleNamespace(username="test"), answer=AsyncMock())
        key = {"expiry": int(time.time()) + 86400, "key": "https://sub.example/secret"}
        with (
            patch("handlers.start._user_state", new=AsyncMock(return_value="active")),
            patch("handlers.start.get_user_keys", new=AsyncMock(return_value=[key])),
            patch("app_links.APP_PUBLIC_URL", "http://public.example:8080"),
        ):
            await _handle_app_login(message, 123, "Test")
        text = message.answer.await_args.args[0]
        kb = message.answer.await_args.kwargs["reply_markup"]
        self.assertIn("Автоматический переход временно недоступен", text)
        self.assertFalse(any(b.url for row in kb.inline_keyboard for b in row))
        self.assertTrue(any(b.copy_text for row in kb.inline_keyboard for b in row))


if __name__ == "__main__":
    unittest.main()
