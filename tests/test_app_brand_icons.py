"""Connection pages serve the exact bundled brand and third-party app logos."""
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

    def test_uploaded_bymevpn_logo_is_served_as_jpeg(self):
        root = Path(__file__).resolve().parents[1] / "static" / "app" / "assets"
        logo = root / "photo_2026-12-29_19-38-29.jpg"
        self.assertTrue(logo.is_file())
        self.assertGreater(logo.stat().st_size, 50_000)
        self.assertEqual(logo.read_bytes()[:3], b"\xff\xd8\xff")
        response = TestClient(app).get("/app/assets/photo_2026-12-29_19-38-29.jpg")
        self.assertEqual(response.status_code, 200)
        self.assertIn("image/jpeg", response.headers["content-type"])
        self.assertIn("max-age=31536000", response.headers["cache-control"])
        page = render_connection_choice_page("https://example.test/sub/test")
        self.assertIn('src="/app/assets/photo_2026-12-29_19-38-29.jpg?v=20261229.1"', page)
        self.assertIn('bymevpn:"/app/assets/photo_2026-12-29_19-38-29.jpg?v=20261229.1"', page)

    def test_uploaded_v2raytun_logo_is_served_as_webp_and_used_locally(self):
        root = Path(__file__).resolve().parents[1] / "static" / "app" / "assets"
        icon = root / "unnamed.webp"
        self.assertTrue(icon.is_file())
        self.assertEqual(icon.read_bytes()[:4], b"RIFF")
        self.assertEqual(icon.read_bytes()[8:12], b"WEBP")
        response = TestClient(app).get("/app/assets/unnamed.webp")
        self.assertEqual(response.status_code, 200)
        self.assertIn("image/webp", response.headers["content-type"])
        self.assertIn("max-age=31536000", response.headers["cache-control"])
        page = render_connection_choice_page("https://example.test/sub/test")
        self.assertIn('v2raytun:"/app/assets/unnamed.webp?v=20261229.1"', page)
        self.assertNotIn("play-lh.googleusercontent.com/7DrGwiDN", page)

    def test_clean_wordmark_logo_is_still_available_for_the_mini_app(self):
        root = Path(__file__).resolve().parents[1] / "static" / "app" / "assets"
        logo = root / "bymevpn-logo.png"
        self.assertTrue(logo.is_file())
        self.assertGreater(logo.stat().st_size, 1024)
        self.assertEqual(logo.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        response = TestClient(app).get("/app/assets/bymevpn-logo.png")
        self.assertEqual(response.status_code, 200)
        self.assertIn("image/png", response.headers["content-type"])

    def test_connection_html_keeps_v2box_as_an_independent_app_icon(self):
        page = render_connection_choice_page("https://example.test/sub/test")
        self.assertIn('v2box:"https://is1-ssl.mzstatic.com/image/thumb/', page)
        self.assertIn('app.icon==="hiddify"?".svg":".png"', page)
        self.assertIn("function appIconMarkup(app)", page)


if __name__ == "__main__":
    unittest.main()
