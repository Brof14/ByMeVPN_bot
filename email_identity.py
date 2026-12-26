"""Passwordless email OTP authentication.

Codes are generated cryptographically, stored only as HMAC digests, expire after
10 minutes, and are consumed on success. A single shared SMTP configuration is
used by the native clients and the Telegram bot.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import re
import secrets
import smtplib
import ssl
import time
from email.message import EmailMessage

import aiosqlite

from database import DB_FILE


class EmailCodeCooldownError(Exception):
    """Raised when a new one-time code is requested before the 60-second cooldown."""

    def __init__(self, retry_after: int):
        self.retry_after = max(1, int(retry_after))
        super().__init__("Email code resend cooldown is active")


def _code_mail_settings() -> tuple[str, int, str, str, str]:
    host = os.getenv("EMAIL_SMTP_HOST", "").strip()
    sender = os.getenv("EMAIL_SMTP_FROM", "").strip()
    username = os.getenv("EMAIL_SMTP_USERNAME", "").strip()
    password = os.getenv("EMAIL_SMTP_PASSWORD", "")
    if not all((host, sender, username, password)):
        raise RuntimeError("Email delivery is not configured")
    port = int(os.getenv("EMAIL_SMTP_PORT", "587"))
    if port not in (465, 587):
        raise RuntimeError("Email TLS port must be 465 or 587")
    return host, port, sender, username, password


def _verification_code_digest(user_id: int, code: str) -> str:
    pepper = (os.getenv("EMAIL_CODE_PEPPER") or os.getenv("JWT_SECRET") or "").encode("utf-8")
    if len(pepper) < 32:
        raise RuntimeError("Email verification code pepper is not configured")
    payload = f"bymevpn-email-otp:{int(user_id)}:{code}".encode("utf-8")
    return hmac.new(pepper, payload, hashlib.sha256).hexdigest()


def validate_code_delivery() -> None:
    """Fail before creating a user or saving a challenge if SMTP/pepper is missing."""
    _code_mail_settings()
    _verification_code_digest(0, "000000")


def _schema_sql() -> list[str]:
    return [
        """CREATE TABLE IF NOT EXISTS pending_email_verification (
            user_id INTEGER PRIMARY KEY,
            created_at INTEGER NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS email_verification_codes (
            user_id INTEGER PRIMARY KEY,
            code_hash TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0
        )""",
    ]


async def _begin(db):
    await db.execute("PRAGMA busy_timeout=30000")
    await db.execute("BEGIN IMMEDIATE")
    for query in _schema_sql():
        await db.execute(query)


async def issue_verification_code(user_id: int) -> str:
    """Issue a one-time six-digit code with a 10-minute TTL and 60s cooldown."""
    code = f"{secrets.randbelow(1_000_000):06d}"
    digest = _verification_code_digest(user_id, code)
    now = int(time.time())
    async with aiosqlite.connect(DB_FILE, timeout=30) as db:
        await _begin(db)
        try:
            previous = await (await db.execute(
                "SELECT created_at FROM email_verification_codes WHERE user_id=?",
                (int(user_id),),
            )).fetchone()
            if previous:
                retry_after = 60 - (now - int(previous[0]))
                if retry_after > 0:
                    raise EmailCodeCooldownError(retry_after)

            await db.execute(
                """INSERT INTO email_verification_codes
                   (user_id,code_hash,created_at,expires_at,attempts)
                   VALUES(?,?,?,?,0)
                   ON CONFLICT(user_id) DO UPDATE SET
                     code_hash=excluded.code_hash,
                     created_at=excluded.created_at,
                     expires_at=excluded.expires_at,
                     attempts=0""",
                (int(user_id), digest, now, now + 600),
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    return code


async def discard_verification_code(user_id: int, code: str) -> None:
    """Remove only the exact challenge whose delivery failed.

    A newer concurrent request may already have replaced this code. Matching the
    HMAC digest prevents cleanup from deleting that newer, deliverable challenge.
    """
    digest = _verification_code_digest(user_id, code)
    async with aiosqlite.connect(DB_FILE, timeout=5) as db:
        await db.execute("PRAGMA busy_timeout=5000")
        await db.execute(
            "DELETE FROM email_verification_codes WHERE user_id=? AND code_hash=?",
            (int(user_id), digest),
        )
        await db.commit()


async def verify_verification_code(user_id: int, code: str) -> bool:
    """Consume one valid code; wrong attempts are atomically counted and capped at five."""
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
        return False

    expected = _verification_code_digest(user_id, code)
    now = int(time.time())
    async with aiosqlite.connect(DB_FILE, timeout=30) as db:
        await _begin(db)
        try:
            row = await (await db.execute(
                """SELECT code_hash,expires_at,attempts
                   FROM email_verification_codes WHERE user_id=?""",
                (int(user_id),),
            )).fetchone()
            if not row:
                await db.rollback()
                return False

            stored_hash, expires_at, attempts = str(row[0]), int(row[1]), int(row[2])
            if expires_at <= now or attempts >= 5:
                await db.execute(
                    "DELETE FROM email_verification_codes WHERE user_id=?",
                    (int(user_id),),
                )
                await db.commit()
                return False

            if not hmac.compare_digest(stored_hash, expected):
                next_attempt = attempts + 1
                if next_attempt >= 5:
                    await db.execute(
                        "DELETE FROM email_verification_codes WHERE user_id=?",
                        (int(user_id),),
                    )
                else:
                    await db.execute(
                        "UPDATE email_verification_codes SET attempts=? WHERE user_id=?",
                        (next_attempt, int(user_id)),
                    )
                await db.commit()
                return False

            await db.execute(
                "DELETE FROM email_verification_codes WHERE user_id=?",
                (int(user_id),),
            )
            await db.execute(
                "DELETE FROM pending_email_verification WHERE user_id=?",
                (int(user_id),),
            )
            await db.commit()
            return True
        except Exception:
            await db.rollback()
            raise


def _send_verification_code_email(address: str, code: str) -> None:
    host, port, sender, username, password = _code_mail_settings()
    message = EmailMessage()
    message["From"] = sender
    message["To"] = address
    message["Subject"] = "Код входа — ByMeVPN"
    message.set_content(
        f"Ваш одноразовый код для входа в ByMeVPN: {code}\n\n"
        "Код действует 10 минут. Никому не сообщайте его. "
        "Если вы не запрашивали вход, просто проигнорируйте это письмо."
    )
    context = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=15, context=context) as smtp:
            smtp.login(username, password)
            smtp.send_message(message)
        return
    with smtplib.SMTP(host, port, timeout=15) as smtp:
        smtp.ehlo()
        smtp.starttls(context=context)
        smtp.ehlo()
        smtp.login(username, password)
        smtp.send_message(message)


async def send_verification_code(address: str, code: str) -> None:
    await asyncio.to_thread(_send_verification_code_email, address, code)
