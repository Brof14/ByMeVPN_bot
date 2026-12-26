"""Regression tests for passwordless email OTP authentication."""
import os
import secrets
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiosqlite
from fastapi import HTTPException

os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))
import api_router
import email_identity


class PasswordlessSchemaMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_password_columns_are_dropped_without_losing_accounts(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = str(Path(temp_dir) / "legacy.sqlite")
            async with aiosqlite.connect(path) as db:
                await db.execute("""
                    CREATE TABLE app_users (
                        user_id INTEGER PRIMARY KEY,
                        email TEXT UNIQUE NOT NULL,
                        password_hash TEXT NOT NULL,
                        salt TEXT NOT NULL,
                        name TEXT,
                        created_at INTEGER NOT NULL
                    )
                """)
                await db.execute("""
                    CREATE TABLE email_action_tokens (
                        token_hash TEXT PRIMARY KEY,
                        user_id INTEGER NOT NULL,
                        purpose TEXT NOT NULL,
                        expires_at INTEGER NOT NULL
                    )
                """)
                await db.execute(
                    "INSERT INTO email_action_tokens VALUES('old-token',42,'reset',9999999999)"
                )
                await db.execute(
                    "INSERT INTO app_users VALUES(42,?,?,?,'Existing',100)",
                    ("legacy@example.test", "old-hash", "old-salt"),
                )
                await db.commit()
                with patch("api_router.database.get_db", new=AsyncMock(return_value=db)):
                    await api_router._ensure_auth_db()
                    await api_router._ensure_auth_db()
                columns = {
                    row[1] for row in await (await db.execute(
                        "PRAGMA table_info(app_users)"
                    )).fetchall()
                }
                account = await (await db.execute(
                    "SELECT user_id,email,name,created_at FROM app_users"
                )).fetchone()
            self.assertEqual(account, (42, "legacy@example.test", "Existing", 100))
            self.assertNotIn("password_hash", columns)
            self.assertNotIn("salt", columns)
            async with aiosqlite.connect(path) as check_db:
                action_table = await (await check_db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='email_action_tokens'"
                )).fetchone()
            self.assertIsNone(action_table)


class EmailOtpStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.file = str(Path(self.temp.name) / "accounts.sqlite")
        self.db_patch = patch("email_identity.DB_FILE", self.file)
        self.db_patch.start()
        async with aiosqlite.connect(self.file) as db:
            await db.execute("""
                CREATE TABLE app_users (
                    user_id INTEGER PRIMARY KEY,
                    email TEXT UNIQUE NOT NULL,
                    name TEXT,
                    created_at INTEGER NOT NULL
                )
            """)
            await db.execute(
                "INSERT INTO app_users(user_id,email,name,created_at) "
                "VALUES(42,'email@example.test','Test',100)"
            )
            await db.commit()

    async def asyncTearDown(self):
        self.db_patch.stop()
        self.temp.cleanup()

    def otp_env(self):
        return patch.dict(os.environ, {"EMAIL_CODE_PEPPER": "p" * 48})

    async def test_code_is_six_digits_hashed_and_single_use(self):
        with self.otp_env():
            code = await email_identity.issue_verification_code(42)
            self.assertRegex(code, r"^[0-9]{6}$")
            async with aiosqlite.connect(self.file) as db:
                row = await (await db.execute(
                    "SELECT code_hash,created_at,expires_at,attempts FROM email_verification_codes WHERE user_id=42"
                )).fetchone()
            self.assertNotEqual(row[0], code)
            self.assertEqual(row[2] - row[1], 600)
            self.assertGreater(row[2], int(time.time()))
            self.assertEqual(row[3], 0)
            self.assertTrue(await email_identity.verify_verification_code(42, code))
            self.assertFalse(await email_identity.verify_verification_code(42, code))

    async def test_existing_email_account_needs_no_pending_signup_flag(self):
        with self.otp_env():
            code = await email_identity.issue_verification_code(42)
            self.assertTrue(await email_identity.verify_verification_code(42, code))

    async def test_five_wrong_attempts_consume_the_code(self):
        with self.otp_env():
            code = await email_identity.issue_verification_code(42)
            wrong = "999999" if code != "999999" else "000001"
            for _ in range(5):
                self.assertFalse(await email_identity.verify_verification_code(42, wrong))
            self.assertFalse(await email_identity.verify_verification_code(42, code))

    async def test_code_expires_after_ten_minutes(self):
        with self.otp_env(), patch("email_identity.time.time", side_effect=[1000, 1600]):
            code = await email_identity.issue_verification_code(42)
            self.assertFalse(await email_identity.verify_verification_code(42, code))

    async def test_failed_delivery_cleanup_allows_immediate_retry(self):
        with self.otp_env(), patch("email_identity.time.time", return_value=1000):
            code = await email_identity.issue_verification_code(42)
            await email_identity.discard_verification_code(42, code)
            retry_code = await email_identity.issue_verification_code(42)
            self.assertRegex(retry_code, r"^[0-9]{6}$")
            self.assertTrue(await email_identity.verify_verification_code(42, retry_code))

    async def test_cleanup_does_not_delete_a_newer_challenge(self):
        with (
            self.otp_env(),
            patch("email_identity.time.time", side_effect=[1000, 1060, 1061]),
            patch("email_identity.secrets.randbelow", side_effect=[12345, 654321]),
        ):
            first_code = await email_identity.issue_verification_code(42)
            newer_code = await email_identity.issue_verification_code(42)
            await email_identity.discard_verification_code(42, first_code)
            self.assertEqual(first_code, "012345")
            self.assertEqual(newer_code, "654321")
            self.assertTrue(await email_identity.verify_verification_code(42, newer_code))

    async def test_resend_is_throttled_for_sixty_seconds(self):
        with self.otp_env(), patch("email_identity.time.time", return_value=1000):
            await email_identity.issue_verification_code(42)
            with self.assertRaises(email_identity.EmailCodeCooldownError) as error:
                await email_identity.issue_verification_code(42)
            self.assertEqual(error.exception.retry_after, 60)


class EmailOtpApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_request_code_uses_email_only_and_sends_one_code(self):
        request_data = api_router.EmailCodeStartRequest(
            email="person@example.test", name="Person", install_id="device-1",
        )
        with (
            patch("api_router.require_auth_quota", new=AsyncMock()),
            patch("api_router.email_identity.validate_code_delivery"),
            patch("api_router._ensure_auth_db", new=AsyncMock()),
            patch("api_router.database.ensure_passwordless_email_account", new=AsyncMock(return_value=(42, "Person"))),
            patch("api_router.email_identity.issue_verification_code", new=AsyncMock(return_value="012345")),
            patch("api_router.email_identity.send_verification_code", new=AsyncMock()) as send,
        ):
            result = await api_router.request_email_login_code(request_data, None)
        self.assertEqual(result, {"status": "accepted", "expires_in": 600})
        send.assert_awaited_once_with("person@example.test", "012345")

    async def test_request_code_clears_challenge_when_smtp_send_fails(self):
        request_data = api_router.EmailCodeStartRequest(email="person@example.test")
        with (
            patch("api_router.require_auth_quota", new=AsyncMock()),
            patch("api_router.email_identity.validate_code_delivery"),
            patch("api_router._ensure_auth_db", new=AsyncMock()),
            patch("api_router.database.ensure_passwordless_email_account", new=AsyncMock(return_value=(42, "Person"))),
            patch("api_router.email_identity.issue_verification_code", new=AsyncMock(return_value="012345")),
            patch("api_router.email_identity.send_verification_code", new=AsyncMock(side_effect=RuntimeError("SMTP unavailable"))),
            patch("api_router.email_identity.discard_verification_code", new=AsyncMock()) as discard,
        ):
            with self.assertRaises(HTTPException) as error:
                await api_router.request_email_login_code(request_data, None)
        self.assertEqual(error.exception.status_code, 503)
        discard.assert_awaited_once_with(42, "012345")

    async def test_resend_code_clears_challenge_when_smtp_send_fails(self):
        cursor = AsyncMock()
        cursor.fetchone = AsyncMock(return_value=(42,))
        db = AsyncMock()
        db.execute = AsyncMock(return_value=cursor)
        request_data = api_router.EmailActionRequest(email="person@example.test")
        with (
            patch("api_router.require_auth_quota", new=AsyncMock()),
            patch("api_router.email_identity.validate_code_delivery"),
            patch("api_router._ensure_auth_db", new=AsyncMock()),
            patch("api_router.database.get_db", new=AsyncMock(return_value=db)),
            patch("api_router.email_identity.issue_verification_code", new=AsyncMock(return_value="987654")),
            patch("api_router.email_identity.send_verification_code", new=AsyncMock(side_effect=RuntimeError("SMTP unavailable"))),
            patch("api_router.email_identity.discard_verification_code", new=AsyncMock()) as discard,
        ):
            with self.assertRaises(HTTPException) as error:
                await api_router.resend_email_verification_code(request_data, None)
        self.assertEqual(error.exception.status_code, 503)
        discard.assert_awaited_once_with(42, "987654")

    async def test_request_code_does_not_create_user_when_smtp_is_unavailable(self):
        request_data = api_router.EmailCodeStartRequest(email="person@example.test")
        with (
            patch("api_router.require_auth_quota", new=AsyncMock()),
            patch("api_router.email_identity.validate_code_delivery", side_effect=RuntimeError("no SMTP")),
            patch("api_router._ensure_auth_db", new=AsyncMock()),
            patch("api_router.database.ensure_passwordless_email_account", new=AsyncMock()) as create,
        ):
            with self.assertRaises(HTTPException) as error:
                await api_router.request_email_login_code(request_data, None)
        self.assertEqual(error.exception.status_code, 503)
        create.assert_not_awaited()

    async def test_verification_returns_real_account_and_subscription(self):
        cursor = AsyncMock()
        cursor.fetchone = AsyncMock(return_value=(42, "Person"))
        db = AsyncMock()
        db.execute = AsyncMock(return_value=cursor)
        request_data = api_router.EmailCodeRequest(email="person@example.test", code="123456")
        with (
            patch("api_router.require_auth_quota", new=AsyncMock()),
            patch("api_router._ensure_auth_db", new=AsyncMock()),
            patch("api_router.database.get_db", new=AsyncMock(return_value=db)),
            patch("api_router.email_identity.verify_verification_code", new=AsyncMock(return_value=True)),
            patch("api_router.issue_session_tokens", new=AsyncMock(return_value={"access": "a", "refresh": "r"})),
            patch("api_router._subscription_headers_from_request", return_value={}),
            patch("api_router._auth_subscription_snapshot", new=AsyncMock(return_value=("sub", [], {"status": "active"}))),
        ):
            result = await api_router.verify_email_login_code(request_data, None)
        self.assertEqual(result["user"]["id"], "42")
        self.assertEqual(result["subscription"], {"status": "active"})
        self.assertEqual(result["access"], "a")

    async def test_legacy_password_endpoints_are_retired(self):
        for endpoint in (api_router.legacy_register_disabled, api_router.legacy_login_disabled):
            with self.assertRaises(HTTPException) as error:
                await endpoint()
            self.assertEqual(error.exception.status_code, 410)

    def test_password_auth_models_and_helpers_are_not_exposed(self):
        self.assertFalse(hasattr(api_router, "LoginRequest"))
        self.assertFalse(hasattr(api_router, "RegisterRequest"))
        self.assertFalse(hasattr(api_router, "hash_password"))
        self.assertFalse(hasattr(api_router, "hash_password_scrypt"))
        self.assertFalse(hasattr(api_router, "verify_stored_password"))
