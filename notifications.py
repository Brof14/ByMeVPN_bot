"""
Background expiry notification scheduler.

This module handles trial, renewal and win-back service notifications.
Also handles daily database backup at 03:00.
"""
import asyncio
import io
import logging
from contextlib import closing
from html import escape
import sqlite3
import tempfile
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import Bot
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from aiogram.types import BufferedInputFile

from config import ADMIN_ID, DB_FILE
from database import (
    get_keys_nearing_expiry, get_recently_expired_keys,
    update_key_last_notification, is_promotional_opted_out,
    get_due_connection_reminders, update_connection_reminder,
    retry_connection_reminder,
    claim_expiry_notification, finish_expiry_notification,
)
from bot_style import themed_button as InlineKeyboardButton

logger = logging.getLogger(__name__)


class NotificationPreflightError(RuntimeError):
    """A required eligibility check failed before any customer message was sent."""


def get_day_word(days: int) -> str:
    """Return correct form of 'day' word in Russian."""
    if days % 10 == 1 and days % 100 != 11:
        return "день"
    elif 2 <= days % 10 <= 4 and (days % 100 < 10 or days % 100 >= 20):
        return "дня"
    else:
        return "дней"


async def _get_active_autorenew(user_id: int, key_id: int | None) -> dict | None:
    """Find auto-renew for this key, including applicable legacy rows."""
    if not key_id:
        return None
    try:
        from database import get_auto_renew_subscription, get_user_keys
        sub = await get_auto_renew_subscription(user_id, key_id, include_legacy=True)
        if sub and sub.get("key_id") is None and len(await get_user_keys(user_id)) != 1:
            return None
        if sub and sub.get("status") == "active" and (sub.get("payment_method_id") or "").strip():
            return sub
    except Exception as exc:
        # Do not silently fall back to a manual-renewal CTA when the billing
        # state is unknown: that could invite a duplicate purchase.
        logger.warning(
            "Auto-renew eligibility unavailable for user %s/key %s (%s); "
            "suppressing renewal reminder",
            user_id, key_id, type(exc).__name__,
        )
        raise NotificationPreflightError(
            "Auto-renew eligibility could not be verified"
        ) from exc
    return None


async def _send_autorenew_upcoming(bot: Bot, item: dict, sub: dict) -> bool:
    """Send one pre-charge notice with direct subscription and cancellation actions."""
    date_str = datetime.fromtimestamp(
        item["expiry"], timezone(timedelta(hours=3)),
    ).strftime("%d.%m.%Y в %H:%M МСК")
    amount = sub.get("amount_rub")
    charge_label = f"{amount} ₽" if isinstance(amount, (int, float)) and amount > 0 else "уточняется"
    devices = int(sub.get("devices") or 2)
    pm_title = escape(str(sub.get("payment_method_title") or {
        "sbp": "счёт СБП",
        "bank_card": "банковская карта",
    }.get((sub.get("payment_method_type") or "").lower(), "сохранённый способ оплаты")))
    period_days = int(sub.get("days") or 30)
    text = (
        "🔄 <b>Предстоящее списание</b>\n"
        "<blockquote>"
        f"Дата: <b>{date_str}</b>\n"
        f"Сумма: <b>{charge_label}</b>\n"
        f"Период: {period_days} дней · до {devices} устройств\n"
        f"Способ оплаты: {pm_title}"
        "</blockquote>\n"
        "После списания подписка продлится автоматически. "
        "Оплаченный доступ сохранится до конца периода. Автопродление можно отключить в любой момент."
    )
    key_id = int(sub.get("key_id") or item.get("key_id") or 0)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="Отключить автопродление",
            callback_data=f"autorenew_unbind_prompt:{key_id}",
            style="danger",
        )],
        [InlineKeyboardButton(text="Подписка", callback_data="my_keys")],
    ])
    await bot.send_message(item["user_id"], text, parse_mode="HTML", reply_markup=kb)
    return True

def _renewal_callback(item: dict) -> str:
    """Preserve the expiring key and its device tier when renewing from a reminder."""
    try:
        key_id = int(item.get("key_id") or 0)
    except (TypeError, ValueError):
        key_id = 0
    return f"key_renew:{key_id}" if key_id > 0 else "buy_vpn"

async def _send_urgent_notification(bot: Bot, item: dict) -> bool:
    """Last three days for paid subscriptions; last day for free trials."""
    remaining = int(item["expiry"]) - int(time.time())
    if remaining <= 0 or (item.get("is_trial") and remaining > 86400):
        return False
    sub = await _get_active_autorenew(item["user_id"], item.get("key_id"))
    if sub:
        return await _send_autorenew_upcoming(bot, item, sub)
    days_left = max(1, (remaining + 86399) // 86400)
    date_str = datetime.fromtimestamp(
        item["expiry"], timezone(timedelta(hours=3)),
    ).strftime("%d.%m.%Y в %H:%M МСК")
    if item.get("is_trial"):
        text = (
            "⏳ <b>Пробный доступ заканчивается</b>\n"
            f"<blockquote>Доступ до <b>{date_str}</b>.</blockquote>\n"
            "Выберите подписку, чтобы сохранить доступ к VPN."
        )
        action = "Выбрать подписку"
    else:
        text = (
            f"⏳ <b>Подписка закончится через {days_left} {get_day_word(days_left)}</b>\n"
            f"<blockquote>Доступ до <b>{date_str}</b>.</blockquote>\n"
            "Продлите подписку заранее, чтобы не потерять оставшиеся дни."
        )
        action = "Продлить подписку"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=action, callback_data=_renewal_callback(item), style="primary")],
        [InlineKeyboardButton(text="Подписка", callback_data="my_keys"),
         InlineKeyboardButton(text="Бонусные дни", callback_data="free_vpn")],
    ])
    await bot.send_message(item["user_id"], text, parse_mode="HTML", reply_markup=kb)
    return True

async def _send_warning_notification(bot: Bot, item: dict) -> bool:
    """One early paid-subscription reminder, without promotional discounting."""
    if item.get("is_trial"):
        return False
    sub = await _get_active_autorenew(item["user_id"], item.get("key_id"))
    if sub:
        return False
    date_str = datetime.fromtimestamp(
        item["expiry"], timezone(timedelta(hours=3)),
    ).strftime("%d.%m.%Y в %H:%M МСК")
    days_left = max(1, (int(item["expiry"]) - int(time.time()) + 86399) // 86400)
    text = (
        "⏳ <b>Подписка скоро закончится</b>\n"
        f"<blockquote>Доступ до <b>{date_str}</b>. Осталось {days_left} {get_day_word(days_left)}.</blockquote>\n"
        "Продлите заранее, чтобы сохранить доступ без перерыва."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Продлить подписку", callback_data=_renewal_callback(item), style="primary")],
        [InlineKeyboardButton(text="Подписка", callback_data="my_keys"),
         InlineKeyboardButton(text="Бонусные дни", callback_data="free_vpn")],
    ])
    await bot.send_message(item["user_id"], text, parse_mode="HTML", reply_markup=kb)
    return True

async def _send_winback_notification(bot: Bot, item: dict) -> bool:
    """One opt-out-respecting recovery offer after access has actually expired."""
    user_id = item["user_id"]
    if await is_promotional_opted_out(user_id):
        return False
    from database import get_user_keys
    if any(int(key.get("expiry") or 0) > int(time.time()) for key in await get_user_keys(user_id)):
        return False
    from xui_client import get_xui_client_details
    try:
        panel = await get_xui_client_details(user_id, strict=True)
    except Exception:
        logger.warning("Skipping winback: panel state unavailable for user %s", user_id)
        return False
    if panel is not None:
        try:
            if int(panel.get("expiry_time") or 0) > int(time.time() * 1000):
                return False
        except (TypeError, ValueError):
            return False
    sub = await _get_active_autorenew(user_id, item.get("key_id"))
    if sub:
        return False
    text = (
        "🔄 <b>Подписка закончилась</b>\n"
        "<blockquote>Доступ к VPN приостановлен. Ссылка и настройки сохраняются.</blockquote>\n"
        "Продлите подписку, чтобы снова подключиться."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Продлить подписку", callback_data=_renewal_callback(item), style="primary")],
        [InlineKeyboardButton(text="Бонусные дни", callback_data="free_vpn")],
        [InlineKeyboardButton(text="Сообщить причину ухода", callback_data="winback_feedback")],
        [InlineKeyboardButton(text="Отключить промо", callback_data="marketing_optout")],
    ])
    await bot.send_message(user_id, text, parse_mode="HTML", reply_markup=kb)
    return True

async def _send_expiry_notifications(bot: Bot) -> None:
    """Send expiry reminders with bounded concurrency and durable deduplication."""
    import time as _time
    from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
    from async_utils import perf_metrics
    
    current_time = int(_time.time())
    
    # Minimum interval between notifications (in seconds)
    # Urgent (0-3 days): one reminder for an expiring key
    # Warning (7-10 days): one early reminder for non-recurring customers
    # No 21-30 day reminder immediately after a monthly purchase
    URGENT_INTERVAL = 2 * 86400      # 2 days
    WARNING_INTERVAL = 10 * 86400    # 10 days
    WINBACK_INTERVAL = 2 * 86400    # never resend under same expiry

    
    batches = [
        ("urgent", URGENT_INTERVAL, await get_keys_nearing_expiry(days_min=0, days_max=3), _send_urgent_notification),
        ("warning", WARNING_INTERVAL, await get_keys_nearing_expiry(days_min=7, days_max=10), _send_warning_notification),
        ("winback", WINBACK_INTERVAL, await get_recently_expired_keys(), _send_winback_notification),
    ]
    # One reminder per user per daily pass; the nearest expiry / highest urgency wins.
    candidates = {}
    priority = {"urgent": 0, "warning": 1, "winback": 2}
    for bucket, interval, rows, sender in batches:
        for item in rows:
            prior = candidates.get(item["user_id"])
            if prior is None or priority[bucket] < priority[prior[0]]:
                candidates[item["user_id"]] = (bucket, interval, item, sender)

    semaphore = asyncio.Semaphore(8)

    async def deliver(user_id, candidate):
        bucket, interval, item, sender = candidate
        last_notif = item.get("last_notification_at", 0)
        if last_notif and current_time - last_notif < interval:
            return
        if not await claim_expiry_notification(user_id, item["expiry"], bucket):
            return
        started = _time.perf_counter()
        status = "uncertain"
        try:
            async with semaphore:
                perf_metrics.observe("notification_queue_wait", _time.perf_counter() - started)
                try:
                    sent = await sender(bot, item)
                except TelegramRetryAfter as error:
                    await asyncio.sleep(min(float(error.retry_after), 90))
                    sent = await sender(bot, item)
            status = "sent" if sent else "skipped"
            if sent:
                await update_key_last_notification(user_id, item["expiry"])
        except NotificationPreflightError as exc:
            # This is a safe retry: Telegram was never called, so delivery is
            # known not to have happened and must not be marked uncertain.
            status = "failed"
            logger.warning(
                "Expiry reminder deferred before delivery: user=%d bucket=%s (%s)",
                user_id, bucket, type(exc).__name__,
            )
        except TelegramForbiddenError:
            status = "blocked"
            logger.info("Expiry reminder blocked by user %d", user_id)
        except TelegramRetryAfter:
            status = "failed"
            logger.warning("Expiry reminder rate limited twice; will retry later for user %d", user_id)
        except Exception:
            # A timeout can happen after Telegram accepted the message. Never blindly resend.
            logger.exception("Expiry reminder delivery uncertain: user=%d bucket=%s", user_id, bucket)
        finally:
            await finish_expiry_notification(user_id, item["expiry"], bucket, status)
            perf_metrics.observe("expiry_notification_dispatch", _time.perf_counter() - started, status == "uncertain")

    await asyncio.gather(*(deliver(uid, candidate) for uid, candidate in candidates.items()))


def _verified_sqlite_backup_zip(source: Path) -> bytes:
    """Snapshot a live WAL database before compressing it.

    Directly zipping the .db file can omit transactions still in its -wal file.
    SQLite's online backup API includes committed WAL data and yields a
    consistent snapshot without suspending the bot.
    """
    if not source.is_file():
        raise FileNotFoundError(source)
    with tempfile.TemporaryDirectory(prefix="bymevpn-sqlite-backup-") as tmp:
        snapshot = Path(tmp) / source.name
        # sqlite3.Connection's context manager does not close connections.
        # Explicit closing avoids locked temporary files on Windows.
        with closing(sqlite3.connect(
            f"file:{source.resolve()}?mode=ro", uri=True, timeout=30
        )) as original, closing(sqlite3.connect(snapshot, timeout=30)) as target:
            original.backup(target, pages=256, sleep=0.1)
            check = target.execute("PRAGMA integrity_check").fetchone()
            if check != ("ok",):
                raise RuntimeError("SQLite backup integrity check failed")

        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(snapshot, arcname=source.name)
        return out.getvalue()


async def _backup_database(bot: Bot) -> None:
    """Send a verified online SQLite snapshot, never a live database file."""
    try:
        db_path = Path(DB_FILE)
        if not db_path.is_file():
            logger.warning("Database file not found: %s", DB_FILE)
            return
        # SQLite backup is synchronous. Keep database snapshot and ZIP work
        # outside the bot's event loop so Telegram callbacks remain responsive.
        from encrypted_backup import encrypt_backup, require_backup_passphrase
        # Telegram bot chats are NOT end-to-end encrypted. Do not transmit
        # bare SQLite archives containing users, keys and billing records.
        passphrase = require_backup_passphrase()
        archive_bytes = await asyncio.to_thread(_verified_sqlite_backup_zip, db_path)
        ciphertext = await asyncio.to_thread(encrypt_backup, archive_bytes, passphrase)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        await bot.send_document(
            ADMIN_ID,
            BufferedInputFile(ciphertext, filename=f"vpnbot_backup_{stamp}.bmbackup"),
            caption=f"🔐 <b>Encrypted Database Backup</b>\n\n📅 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            parse_mode="HTML",
        )
        logger.info("Verified SQLite backup sent to admin")
    except Exception as exc:
        logger.error("Database backup failed (%s)", type(exc).__name__)
        try:
            await bot.send_message(
                ADMIN_ID,
                "⚠️ <b>Database Backup Failed</b>\n\n"
                "Не удалось создать или отправить проверенную резервную копию. "
                "Проверьте журналы сервера.",
                parse_mode="HTML",
            )
        except Exception as notify_error:
            logger.error("Could not report database backup failure (%s)", type(notify_error).__name__)


async def _wait_until_03_00() -> None:
    """
    Wait until the next 03:00.

    FIX: this used to compute "tomorrow" via target.replace(day=target.day+1),
    which raises ValueError on the last day of a month (e.g. day=32 in
    January). Because backup_scheduler()'s while-loop has no try/except
    around this call, that exception would silently kill the entire backup
    task (asyncio.create_task with nobody awaiting/checking it swallows the
    traceback) — backups would just stop happening with no error logged,
    starting on the first run that landed on a month boundary.
    """
    now = datetime.now()
    target = now.replace(hour=3, minute=0, second=0, microsecond=0)
    if now >= target:
        # Already past 03:00 today — wait until 03:00 tomorrow.
        # timedelta correctly rolls over month/year boundaries, unlike
        # manually incrementing the `day` field.
        from datetime import timedelta
        target = target + timedelta(days=1)
    seconds_until_target = (target - now).total_seconds()
    logger.info("Waiting until 03:00 (%d seconds)", int(seconds_until_target))
    await asyncio.sleep(seconds_until_target)


async def _wait_until_10_00_moscow() -> None:
    """Run expiry reminders at 10:00 Moscow time, not immediately on restart."""
    now = datetime.now(timezone.utc) + timedelta(hours=3)
    target = now.replace(hour=10, minute=0, second=0, microsecond=0)
    if now >= target:
        target += timedelta(days=1)
    seconds_until_target = (target - now).total_seconds()
    logger.info("Waiting until 10:00 Moscow time (%d seconds)", int(seconds_until_target))
    await asyncio.sleep(seconds_until_target)


async def _record_verified_first_connection(bot: Bot, item: dict, signal: str) -> None:
    """Record verified 3x-ui activity once, without an immediate marketing push.

    Connection is proof that a tunnel worked, not proof that the customer
    recommends the product. Referral outreach is handled separately after
    at least 24 hours of actual opportunity to use the service.
    """
    from database import log_analytics_event_once
    await update_connection_reminder(item["key_id"], "connected")
    await log_analytics_event_once(
        item["user_id"], "first_connection", f"3x-ui {signal} observed"
    )


async def _referral_nudge_pass(bot: Bot) -> None:
    """At-most-once, post-connection offer; respects opt-outs and active access."""
    from database import get_due_referral_nudges, log_analytics_event_once, log_analytics_event

    for user_id in await get_due_referral_nudges(limit=10):
        # The preference may have changed after selecting the cohort.
        if await is_promotional_opted_out(user_id):
            continue
        # Mark before contacting Telegram: if the network times out after the
        # message was accepted, retrying would send unwanted duplicate ads.
        if not await log_analytics_event_once(user_id, "referral_nudge_attempted"):
            continue
        try:
            # A direct Telegram share link removes a whole step for real clients.
            # Fall back to the referral page if bot identity is unavailable.
            share_button = InlineKeyboardButton(text="Пригласить друга", callback_data="partner")
            try:
                from utils import get_cached_bot_info
                from handlers.partner import referral_share_url
                info = await get_cached_bot_info(bot)
                username = str(getattr(info, "username", "") or "")
                if username:
                    link = f"https://t.me/{username}?start={user_id}"
                    share_button = InlineKeyboardButton(
                        text="Отправить другу", url=referral_share_url(link),
                    )
            except Exception:
                logger.debug("Direct share unavailable, using referral page")
            from constants import REFERRAL_SIGNUP_BONUS_DAYS
            await bot.send_message(
                user_id,
                "🤝 <b>Партнёрская программа</b>\n\n"
                "<blockquote>"
                f"Друг впервые запускает бота по вашей ссылке — вам +{REFERRAL_SIGNUP_BONUS_DAYS} дней.\n"
                "50% от первой оплаты обычной подписки друга в рублях — на баланс."
                "</blockquote>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [share_button],
                    [InlineKeyboardButton(text="Партнёрская программа", callback_data="partner"),
                     InlineKeyboardButton(text="Бонусные дни", callback_data="free_vpn")],
                    [InlineKeyboardButton(text="Отключить промо", callback_data="marketing_optout")],
                ]),
            )
            await log_analytics_event(user_id, "referral_nudge_sent")
        except Exception as exc:
            logger.info(
                "Referral suggestion unavailable for user %d (%s)",
                user_id, type(exc).__name__,
            )


async def _checkout_recovery_pass(bot: Bot) -> int:
    """Send one low-frequency reminder for a truly unpaid, abandoned checkout."""
    from database import (
        get_due_checkout_recovery_candidates,
        claim_checkout_recovery_delivery,
        finish_checkout_recovery_delivery,
    )

    # Only a provider-confirmed canceled/expired invoice is eligible for
    # the faster 60-minute recovery. Still-open invoices never reach this path.
    early_candidates = await get_due_checkout_recovery_candidates(
        limit=100, delay_seconds=3600, require_provider_cancellation=True,
    )
    standard_candidates = await get_due_checkout_recovery_candidates(limit=100)
    candidates_by_user = {int(item["user_id"]): item for item in standard_candidates}
    candidates_by_user.update({int(item["user_id"]): item for item in early_candidates})
    delivered = 0
    for item in candidates_by_user.values():
        user_id = int(item["user_id"])
        updated_at = int(item["updated_at"])
        provider_cancelled = bool(item.get("provider_cancelled"))
        if await is_promotional_opted_out(user_id):
            continue
        if not await claim_checkout_recovery_delivery(
            user_id, updated_at,
            delay_seconds=3600 if provider_cancelled else 86400,
            require_provider_cancellation=provider_cancelled,
        ):
            continue
        months = int(item.get("months") or 1)
        devices = int(item.get("devices") or 2)
        period = {1: "1 мес.", 3: "3 мес.", 6: "6 мес.", 12: "12 мес."}.get(months, f"{months} мес.")
        try:
            from constants import get_price_for_months
            price_rub = get_price_for_months(months, devices)[0]
        except Exception:
            price_rub = 0
        price_line = f" · {price_rub} ₽" if price_rub else ""
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Вернуться к оплате", callback_data="checkout_resume", style="primary")],
            [InlineKeyboardButton(text="Отключить промо", callback_data="marketing_optout")],
        ])
        try:
            await bot.send_message(
                user_id,
                ("🛒 <b>Счёт отменён или истёк</b>\n" if provider_cancelled
                 else "🛒 <b>Оплата не завершена</b>\n")
                + f"<blockquote>{period} · до {devices} устройств{price_line}</blockquote>\n"
                "Вернитесь к оформлению. Если вы уже оплатили заказ, повторно оформлять его не нужно.",
                parse_mode="HTML",
                reply_markup=keyboard,
            )
            await finish_checkout_recovery_delivery(user_id, updated_at, "sent")
            delivered += 1
            await asyncio.sleep(0.05)
        except Exception as exc:
            # Telegram may accept a message even when the client times out.
            # Mark the attempt uncertain and do not risk sending a duplicate.
            await finish_checkout_recovery_delivery(user_id, updated_at, "uncertain")
            logger.info(
                "Checkout recovery reminder uncertain for user %s (%s)",
                user_id, type(exc).__name__,
            )
    return delivered

async def _connection_reminder_pass(bot: Bot) -> None:
    """Send one helpful setup reminder only when 3x-ui confirms no connection."""
    from xui_client import get_xui_user, get_xui_connection_info

    for item in await get_due_connection_reminders(limit=25):
        key_id = item["key_id"]
        if item["expiry"] <= int(time.time()):
            await update_connection_reminder(key_id, "expired")
            continue
        try:
            panel_user = await get_xui_user(item["user_id"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # An individual 3x-ui lookup failure must not starve later users
            # in this five-minute batch. Retry this key on the next pass.
            logger.warning(
                "Deferring first-connection reminder for key %s (%s)",
                key_id, type(exc).__name__,
            )
            continue
        if panel_user is None or panel_user.get("used_traffic") is None:
            logger.warning("Deferring first-connection reminder: 3x-ui stats unavailable for key %s", key_id)
            continue
        if int(panel_user["used_traffic"]) > int(item["traffic_baseline"]):
            await _record_verified_first_connection(bot, item, "traffic")
            continue
        try:
            connection_info = await get_xui_connection_info(item["user_id"])
        except Exception as exc:
            logger.warning("Deferring first-connection reminder: online status unavailable for key %s: %s", key_id, exc)
            continue
        if connection_info.get("is_online"):
            await _record_verified_first_connection(bot, item, "online status")
            continue

        text = (
            "🔌 <b>Подключите ByMeVPN</b>\n"
            "<blockquote>Подписка уже активна, но подключение с устройства пока не обнаружено.</blockquote>\n"
            "Откройте инструкцию и добавьте персональную ссылку в VPN-приложение."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Подключить VPN", callback_data=f"key_instructions:{key_id}", style="primary")],
            [InlineKeyboardButton(text="Поддержка", url="https://t.me/ByMeVPNSupportBot")],
        ])
        try:
            await bot.send_message(item["user_id"], text, parse_mode="HTML", reply_markup=kb)
            await update_connection_reminder(key_id, "sent")
        except Exception as exc:
            logger.warning("Could not send first-connection reminder for key %s: %s", key_id, exc)
            await retry_connection_reminder(key_id, item["attempts"])

async def _connection_reminder_scheduler(bot: Bot) -> None:
    """Check due keys and 24-hour checkout recovery every five minutes."""
    while True:
        try:
            await _connection_reminder_pass(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("First-connection reminder pass failed")
        try:
            recovered = await _checkout_recovery_pass(bot)
            if recovered:
                logger.info("Checkout recovery reminders delivered: %s", recovered)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Checkout recovery reminder pass failed")
        try:
            # Optional marketing is sent only during daytime in Moscow.
            moscow_hour = (datetime.now(timezone.utc) + timedelta(hours=3)).hour
            if 10 <= moscow_hour < 20:
                await _referral_nudge_pass(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Referral nudge pass failed")
        await asyncio.sleep(300)


async def _whitelist_traffic_pass(bot: Bot) -> int:
    """Send at most the next 30/15/5/0% alert for each profile and disable only it at zero."""
    from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
    from whitelist_packages import (
        get_fulfilled_orders_for_monitor,
        claim_next_traffic_notification,
        finish_traffic_notification,
    )
    from xui_client import get_xui_client_traffic_by_email, update_xui_client_settings

    delivered = 0
    for order in await get_fulfilled_orders_for_monitor(limit=500):
        email = str(order.get("panel_email") or "")
        user_id = int(order.get("user_id") or 0)
        renewal_gb = int(order.get("renewal_gb") or 0)
        if not email or user_id <= 0 or renewal_gb not in {0, 10, 20, 50, 100}:
            continue
        try:
            traffic = await get_xui_client_traffic_by_email(email)
            if not traffic:
                continue
            quota_gb = max(0, int(traffic.get("limit_gb") or 0))
            if quota_gb <= 0:
                continue
            total_bytes = quota_gb * (1024 ** 3)
            used_bytes = max(0, int(traffic.get("used_bytes") or 0))
            remaining_bytes = max(0, total_bytes - used_bytes)
            remaining_percent = (remaining_bytes / total_bytes) * 100
            remaining_gb = remaining_bytes / (1024 ** 3)

            exhausted = remaining_bytes <= 0
            if exhausted and traffic.get("enable") is not False:
                # Disable the dedicated profile independently of the notification
                # lease. A stale/ambiguous Telegram claim must never leave the
                # exhausted white-list profile active. The regular VPN is untouched.
                disabled = await update_xui_client_settings(email, enable=False)
                if not disabled:
                    logger.error("Could not disable exhausted white-list profile %s", email)
                    continue
                verified = await get_xui_client_traffic_by_email(email)
                if not verified or bool(verified.get("enable")):
                    logger.error("White-list profile disable readback failed for %s", email)
                    continue
                traffic = verified

            # A user first seen at 4% gets one 5% warning, not three stale
            # warnings in a burst. The next poll can only send a lower threshold.
            threshold = await claim_next_traffic_notification(
                email, quota_gb, remaining_percent,
            )
            if threshold is None:
                continue

            if threshold == 0:
                message = (
                    "<b>Пакет белых списков исчерпан</b>\n"
                    "<blockquote>Доступ к разрешённым сервисам приостановлен. "
                    "Основной VPN-трафик остаётся безлимитным.</blockquote>"
                )
                actions = [[InlineKeyboardButton(
                    text="Выбрать пакет", callback_data="whitelist_shop", style="primary",
                )]]
            else:
                message = (
                    f"<b>Белые списки · осталось около {round(remaining_percent)}%</b>\n"
                    f"<blockquote>{remaining_gb:.2f} ГБ из {quota_gb} ГБ</blockquote>\n"
                    "Основной VPN-трафик остаётся безлимитным."
                )
                first_action = InlineKeyboardButton(
                    text=f"Купить ещё {renewal_gb} ГБ" if renewal_gb in {10, 20, 50, 100} else "Выбрать пакет",
                    callback_data=f"whitelist_buy:{renewal_gb}" if renewal_gb in {10, 20, 50, 100} else "whitelist_shop",
                    style="primary",
                )
                actions = [
                    [first_action],
                    [InlineKeyboardButton(text="Все пакеты", callback_data="whitelist_shop")],
                ]
            markup = InlineKeyboardMarkup(inline_keyboard=actions)
            try:
                await bot.send_message(user_id, message, parse_mode="HTML", reply_markup=markup)
            except TelegramForbiddenError:
                await finish_traffic_notification(email, quota_gb, threshold, "blocked")
                logger.info("White-list notifications blocked by user for profile %s", email)
                continue
            except TelegramRetryAfter:
                await finish_traffic_notification(email, quota_gb, threshold, "failed")
                logger.info("White-list notification rate-limited for profile %s", email)
                continue
            except Exception:
                # A timeout may happen after Telegram accepted the message.
                # Keep the attempt uncertain rather than risking a duplicate.
                await finish_traffic_notification(email, quota_gb, threshold, "uncertain")
                logger.warning(
                    "White-list notification delivery uncertain for profile %s at %s%%",
                    email, threshold, exc_info=True,
                )
                continue
            await finish_traffic_notification(email, quota_gb, threshold, "sent")
            delivered += 1
        except Exception:
            logger.warning("White-list traffic monitoring failed for profile %s", email, exc_info=True)
    return delivered

async def _whitelist_traffic_scheduler(bot: Bot) -> None:
    """Recheck dedicated white-list profiles every five minutes."""
    while True:
        try:
            delivered = await _whitelist_traffic_pass(bot)
            if delivered:
                logger.info("White-list quota notifications delivered: %s", delivered)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("White-list traffic notification pass failed")
        try:
            from whitelist_packages import retry_pending_bonus_grants
            recovered = await retry_pending_bonus_grants(bot, limit=50)
            if recovered:
                logger.info("Complimentary white-list grants recovered: %s", recovered)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Complimentary white-list grant retry pass failed")
        await asyncio.sleep(300)


async def _expiry_notification_scheduler(bot: Bot) -> None:
    """Anchor every delivery to 10:00 MSK without accumulation of runtime drift.

    Avoid a fixed 86400-second sleep after work: the processing time would
    progressively shift reminder delivery for long-running installations.
    """
    while True:
        try:
            await _wait_until_10_00_moscow()
            await _send_expiry_notifications(bot)
            logger.info("Daily expiry notifications completed")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Daily notification scheduler failed; retrying")
            await asyncio.sleep(300)


async def _database_backup_scheduler(bot: Bot) -> None:
    """Perform a daily backup at the next local 03:00, without 48h gaps.

    _wait_until_03_00 already selects tomorrow after a completed run;
    sleeping another 24 hours after that would skip every other day.
    """
    while True:
        try:
            await _wait_until_03_00()
            await _backup_database(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Daily backup scheduler failed; retrying schedule")
            await asyncio.sleep(300)


async def start_notification_scheduler(bot: Bot) -> None:
    """Run expiry notifications once per day at ~10:00 and backup at 03:00."""
    logger.info("Notification scheduler started")

    async def giveaway_scheduler():
        from giveaway_automation import run_giveaway_automation
        while True:
            try:
                await run_giveaway_automation(bot)
            except Exception as e:
                logger.exception("Giveaway automation pass failed: %s", e)
            await asyncio.sleep(60)

    from background_tasks import spawn_supervised
    spawn_supervised("giveaway_scheduler", giveaway_scheduler, bot)
    from finance_reporting import weekly_finance_report_scheduler
    spawn_supervised(
        "weekly_finance_report_scheduler",
        lambda: weekly_finance_report_scheduler(bot),
        bot,
    )
    spawn_supervised(
        "connection_reminder_scheduler",
        lambda: _connection_reminder_scheduler(bot),
        bot,
    )

    spawn_supervised(
        "whitelist_traffic_scheduler",
        lambda: _whitelist_traffic_scheduler(bot),
        bot,
    )

    spawn_supervised(
        "database_backup_scheduler",
        lambda: _database_backup_scheduler(bot),
        bot,
    )

    # Service reminders run independently on a Moscow calendar schedule.
    await _expiry_notification_scheduler(bot)
