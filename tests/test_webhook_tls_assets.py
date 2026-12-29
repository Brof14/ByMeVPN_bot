import unittest
from unittest.mock import patch

import webhook
from fastapi.testclient import TestClient


class _FakeConfig:
    app = None

    def __init__(self, app, **kwargs):
        type(self).app = app


class _FakeServer:
    def __init__(self, config):
        self.config = config

    async def serve(self):
        return None


class ConnectionTlsAssetTests(unittest.IsolatedAsyncioTestCase):
    async def test_connection_metrics_accept_only_bounded_anonymous_timings(self):
        client = TestClient(webhook.app)
        ok = client.post("/connect/metrics", json={"type": "connect_page", "ttfb": 120, "dom": 450, "load": 700})
        self.assertEqual(ok.status_code, 204)
        self.assertEqual(client.post("/connect/metrics", json={"type": "other", "ttfb": 1, "dom": 2, "load": 3}).status_code, 400)
        self.assertEqual(client.post("/connect/metrics", json={"type": "connect_page", "ttfb": -1, "dom": 2, "load": 3}).status_code, 400)

    async def test_tls_app_serves_logo_and_allowlisted_icons(self):
        with (
            patch.object(webhook, "APP_CONNECT_TLS_CERT_FILE", "/unused/cert.pem"),
            patch.object(webhook, "APP_CONNECT_TLS_KEY_FILE", "/unused/key.pem"),
            patch.object(webhook.uvicorn, "Config", _FakeConfig),
            patch.object(webhook, "_BackgroundUvicornServer", _FakeServer),
        ):
            await webhook.start_connection_tls_server()

        client = TestClient(_FakeConfig.app)
        logo = client.get("/app/logo")
        self.assertEqual(logo.status_code, 200)
        self.assertEqual(logo.headers["content-type"], "image/png")
        self.assertEqual(logo.headers["x-content-type-options"], "nosniff")

        for name in (
            "bymevpn-logo.png", "photo_2026-12-29_19-38-29.jpg", "unnamed.webp",
            "happ.png", "incy.png", "koala.png", "v2rayn.png",
        ):
            with self.subTest(name=name):
                response = client.get(f"/app/assets/{name}")
                self.assertEqual(response.status_code, 200)
                expected_type = ("image/jpeg" if name.endswith(".jpg") else
                                 "image/webp" if name.endswith(".webp") else "image/png")
                self.assertEqual(response.headers["content-type"], expected_type)
                expected_cache = ("public, max-age=31536000, immutable"
                                  if name in {"bymevpn-logo.png", "photo_2026-12-29_19-38-29.jpg", "unnamed.webp"}
                                  else "public, max-age=86400")
                self.assertEqual(response.headers["cache-control"], expected_cache)

        for removed in ("android.png", "apple.png", "linux.png", "windows.png", "v2raytun.png", "bymevpn-mascot.webp"):
            with self.subTest(removed=removed):
                self.assertEqual(client.get(f"/app/assets/{removed}").status_code, 404)
        self.assertEqual(client.get("/app/assets/unknown.png").status_code, 404)
        self.assertEqual(client.get("/app/assets/../update.json").status_code, 404)

    async def test_embedded_uvicorn_server_does_not_capture_process_signals(self):
        server = webhook._BackgroundUvicornServer(webhook.uvicorn.Config(webhook.app))

        with patch("uvicorn.server.signal.signal") as install_handler:
            with server.capture_signals():
                pass

        install_handler.assert_not_called()


if __name__ == "__main__":
    unittest.main()
