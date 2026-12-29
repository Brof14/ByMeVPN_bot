"""App chooser must never point to missing bundled app logos."""
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from fastapi.testclient import TestClient

from webhook import app
from app_links import render_connection_choice_page


class ConnectionIconTests(unittest.TestCase):
    def test_official_app_marks_exist_and_are_valid_svg(self):
        root = Path(__file__).resolve().parents[1] / "static" / "app" / "assets"
        for icon in ("hiddify",):
            with self.subTest(icon=icon):
                file = root / f"{icon}.svg"
                self.assertTrue(file.is_file())
                content = file.read_text(encoding="utf-8")
                self.assertTrue(ET.fromstring(content).tag.endswith("svg"))
                self.assertIn("<svg", content)
                self.assertNotIn("<script", content.lower())
                self.assertNotIn("javascript:", content.lower())

    def test_icons_are_served_with_svg_media_type(self):
        client = TestClient(app)
        for icon in ("hiddify",):
            with self.subTest(icon=icon):
                response = client.get(f"/app/assets/{icon}.svg")
                self.assertEqual(response.status_code, 200)
                self.assertIn("image/svg+xml", response.headers["content-type"])

    def test_connection_mascot_is_small_webp_and_served_with_long_cache(self):
        root = Path(__file__).resolve().parents[1] / "static" / "app" / "assets"
        mascot = root / "bymevpn-mascot.webp"
        self.assertTrue(mascot.is_file())
        self.assertLessEqual(mascot.stat().st_size, 8_000)
        self.assertEqual(mascot.read_bytes()[:4], b"RIFF")
        self.assertEqual(mascot.read_bytes()[8:12], b"WEBP")
        response = TestClient(app).get("/app/assets/bymevpn-mascot.webp")
        self.assertEqual(response.status_code, 200)
        self.assertIn("image/webp", response.headers["content-type"])
        self.assertIn("max-age=31536000", response.headers["cache-control"])
        page = render_connection_choice_page("https://example.test/sub/test")
        self.assertIn('src="/app/assets/bymevpn-mascot.webp?v=20261229.2"', page)

    def test_clean_wordmark_logo_is_served_as_png_with_long_cache(self):
        root = Path(__file__).resolve().parents[1] / "static" / "app" / "assets"
        logo = root / "bymevpn-logo.png"
        self.assertTrue(logo.is_file())
        self.assertGreater(logo.stat().st_size, 1024)
        self.assertEqual(logo.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        response = TestClient(app).get("/app/assets/bymevpn-logo.png")
        self.assertEqual(response.status_code, 200)
        self.assertIn("image/png", response.headers["content-type"])
        self.assertIn("max-age=31536000", response.headers["cache-control"])
        page = render_connection_choice_page("https://example.test/sub/test")
        self.assertIn('src="/app/assets/bymevpn-mascot.webp?v=20261229.2"', page)
        self.assertIn('class="brand-hat"', page)

    def test_connection_html_selects_bundled_svg_icons(self):
        page = render_connection_choice_page("https://example.test/sub/test")
        self.assertIn('app.icon==="hiddify"?".svg":".png"', page)
        self.assertIn('v2raytun:"https://play-lh.googleusercontent.com/7DrGwiDNQ0kueI2GvddHD2D74ZUFIm041uVqfjqBlba0G-6-7WsuxgQGruoEWSVLzd0rAh84w32jZ_FTE14SKLIA=w480-h960-rw"', page)
        self.assertIn('v2box:"https://is1-ssl.mzstatic.com/image/thumb/PurpleSource211/v4/55/87/ec/5587ecd7-1dad-919b-d2d9-0ae2679dcb76/Placeholder.mill/400x400Icon.ApSiOS01-75.webp"', page)
        self.assertIn(".app-icon-crop{object-fit:cover!important;object-position:center}", page)
        self.assertIn('bymevpn:"/app/assets/bymevpn-mascot.webp?v=20261229.2"', page)
        self.assertNotIn("singbox", page)
