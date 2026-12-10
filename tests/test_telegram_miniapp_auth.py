"""Security tests for Telegram Mini App initData authentication."""
import hashlib
import hmac
import json
import os
import secrets
import sys
import time
import unittest
from urllib.parse import urlencode
from unittest.mock import AsyncMock, patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

os.environ.setdefault("DB_FILE", "/tmp/test_telegram_miniapp_auth_import.db")
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))

import api_router


BOT_TOKEN = "123456:test-miniapp-token"


def _signed_init_data(user, auth_date):
    fields = {
        "auth_date": str(auth_date),
        "query_id": "AAEAAExample",
        "user": json.dumps(user, separators=(",", ":")),
    }
    check_string = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def _request():
    from starlette.requests import Request
    return Request({
        "type": "http", "http_version": "1.1", "method": "POST",
        "scheme": "https", "path": "/api/v1/auth/telegram/webapp",
        "raw_path": b"/api/v1/auth/telegram/webapp", "query_string": b"",
        "headers": [], "client": ("127.0.0.1", 1234), "server": ("test.invalid", 443),
    })


class TestTelegramMiniAppAuth(unittest.IsolatedAsyncioTestCase):
    async def test_valid_init_data_issues_standard_session_tokens(self):
        now = int(time.time())
        user = {"id": 123456789, "first_name": "Arseniy", "last_name": "Test", "username": "ars"}
        payload = api_router.TelegramWebAppAuthRequest(
            init_data=_signed_init_data(user, now)
        )
        with (
            patch.object(api_router, "BOT_TOKEN", BOT_TOKEN),
            patch.object(api_router.time, "time", return_value=now),
            patch.object(api_router, "require_auth_quota", new=AsyncMock()),
            patch.object(api_router, "issue_session_tokens", new=AsyncMock(
                return_value={"access": "access-token", "refresh": "refresh-token"}
            )) as issue,
        ):
            result = await api_router.authenticate_telegram_webapp(payload, _request())

        issue.assert_awaited_once_with(123456789, "123456789@telegram.bymevpn")
        self.assertEqual(result["access_token"], "access-token")
        self.assertEqual(result["refresh_token"], "refresh-token")
        self.assertEqual(result["user"]["name"], "Arseniy Test")
        self.assertTrue(result["user"]["is_telegram"])

    async def test_tampered_init_data_is_rejected(self):
        from fastapi import HTTPException
        now = int(time.time())
        signed = _signed_init_data({"id": 123456789, "first_name": "Test"}, now)
        tampered = signed.replace("first_name", "last_name")
        payload = api_router.TelegramWebAppAuthRequest(init_data=tampered)
        with (
            patch.object(api_router, "BOT_TOKEN", BOT_TOKEN),
            patch.object(api_router.time, "time", return_value=now),
            patch.object(api_router, "require_auth_quota", new=AsyncMock()),
        ):
            with self.assertRaises(HTTPException) as error:
                await api_router.authenticate_telegram_webapp(payload, _request())
        self.assertEqual(error.exception.status_code, 401)

    async def test_stale_init_data_is_rejected(self):
        from fastapi import HTTPException
        now = int(time.time())
        payload = api_router.TelegramWebAppAuthRequest(
            init_data=_signed_init_data({"id": 123456789}, now - 301)
        )
        with (
            patch.object(api_router, "BOT_TOKEN", BOT_TOKEN),
            patch.object(api_router.time, "time", return_value=now),
            patch.object(api_router, "require_auth_quota", new=AsyncMock()),
        ):
            with self.assertRaises(HTTPException) as error:
                await api_router.authenticate_telegram_webapp(payload, _request())
        self.assertEqual(error.exception.status_code, 401)
