"""No VPN credentials before explicit, single-use connection-page redemption."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import app_links
import webhook
from connect_ticket_replay import consume_connect_ticket


class ConnectionTicketStorageTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_redemptions_allow_exactly_one(self):
        with tempfile.TemporaryDirectory() as root:
            with patch("connect_ticket_replay.DB_FILE", str(Path(root) / "tickets.sqlite")):
                results = await asyncio.gather(*(
                    consume_connect_ticket("same-encrypted-ticket") for _ in range(6)
                ))
                self.assertEqual(results.count(True), 1)
                self.assertEqual(results.count(False), 5)
                self.assertTrue(await consume_connect_ticket("different-ticket"))

    async def test_invalid_ticket_is_rejected_without_db_access(self):
        with patch("connect_ticket_replay.DB_FILE", "/missing/parent/db.sqlite"):
            self.assertFalse(await consume_connect_ticket(""))
            self.assertFalse(await consume_connect_ticket("x" * 4097))


class ConnectionTicketHttpTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(webhook.app)

    def _ticket(self, url):
        with patch("app_links.BOT_TOKEN", "local-test-secret"):
            return app_links.build_connect_ticket(url)

    def test_get_renders_connection_page_and_preserves_valid_ticket(self):
        secret = "https://panel.example/sub/private-user-token"
        with patch("app_links.BOT_TOKEN", "local-test-secret"):
            ticket = app_links.build_connect_ticket(secret)
            with patch("connect_ticket_replay.consume_connect_ticket", new=AsyncMock(side_effect=[True, False])):
                opened = self.client.get("/connect", params={"ticket": ticket})
                reused = self.client.get("/connect", params={"ticket": ticket})
            self.assertEqual(opened.status_code, 200)
            self.assertIn(secret, opened.text)
            self.assertIn('id="platforms"', opened.text)
            self.assertNotIn("Открываем страницу подключения", opened.text)
            self.assertIn("no-store", opened.headers["cache-control"])
            self.assertEqual(reused.status_code, 200)
            self.assertIn(secret, reused.text)

    def test_owner_can_delete_one_device_from_the_connection_page(self):
        with patch("app_links.BOT_TOKEN", "local-test-secret"):
            ticket = app_links.build_connect_device_delete_ticket(753159, 42)

        delete = AsyncMock(return_value=True)
        with (
            patch("database.is_account_tombstoned", new=AsyncMock(return_value=False)),
            patch("xui_client.delete_xui_hwid_device", new=delete),
        ):
            response = self.client.post("/connect/device/delete", json={"ticket": ticket})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True})
        delete.assert_awaited_once_with(753159, 42)

    def test_invalid_device_ticket_never_calls_panel(self):
        delete = AsyncMock(return_value=True)
        with (
            patch("app_links.BOT_TOKEN", "local-test-secret"),
            patch("xui_client.delete_xui_hwid_device", new=delete),
        ):
            response = self.client.post("/connect/device/delete", json={"ticket": "invalid-ticket"})

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["ok"])
        delete.assert_not_awaited()

    def test_owner_connection_page_includes_signed_delete_ticket_for_each_device(self):
        with patch("app_links.BOT_TOKEN", "local-test-secret"):
            page = app_links.render_connection_choice_page(
                "https://panel.example/sub/private-token",
                user_id=753159,
                device_limit=2,
                devices=[{
                    "id": 42, "model": "Pixel", "os": "Android",
                    "last_seen": 1_800_000_000, "user_agent": "Happ/2.0 Android",
                }],
            )

        self.assertIn("delete_ticket", page)
        self.assertIn("/connect/device/delete", page)
        self.assertIn("Удалить устройство", page)

    def test_tampered_ticket_does_not_consume_anything(self):
        with patch("connect_ticket_replay.consume_connect_ticket", new=AsyncMock()) as consume:
            response = self.client.get("/connect", params={"ticket": "tampered"})
            self.assertEqual(response.status_code, 400)
            consume.assert_not_awaited()
