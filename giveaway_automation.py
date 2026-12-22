"""Monthly referral leaderboard with retry-safe prize delivery."""
from __future__ import annotations

import asyncio
from html import escape
import logging
import time
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import (
    InlineKeyboardMarkup,
)

from config import ADMIN_IDS
from database import (
    create_giveaway,
    create_giveaway_notification_snapshot,
    get_active_automated_giveaway,
    get_due_giveaways,
    get_giveaway_by_automation_key,
    get_giveaway_by_id,
    get_giveaways_ready_to_report,
    get_pending_giveaway_notifications,
    get_unrewarded_giveaway_winners,
    mark_giveaway_results_notified,
    mark_giveaway_reward_attempt,
    mark_giveaway_winner_rewarded,
    pick_giveaway_winners,
    claim_giveaway_notification,
    set_giveaway_notification_status,
    get_user_keys,
    update_automated_monthly_giveaway,
)
from bot_style import themed_button as InlineKeyboardButton
from utils import get_cached_bot_info

logger = logging.getLogger(__name__)

MONTHLY_PRIZES = (90, 60, 45, 30, 15)
MONTHLY_WINNERS = len(MONTHLY_PRIZES)
MONTHLY_PRIZE_DAYS = max(MONTHLY_PRIZES)
MONTHLY_ANNOUNCEMENT_VERSION = 5
ANNOUNCEMENT_BATCH = 50
REWARD_RETRY_SECONDS = 15 * 60


def _rank_prize_days(rank, default_days, automation_key: str = "") -> int:
    """Return the monthly prize for a place, or the giveaway's flat prize."""
    if str(automation_key or "").startswith("auto-monthly-"):
        index = int(rank or 0) - 1
        if 0 <= index < len(MONTHLY_PRIZES):
            return MONTHLY_PRIZES[index]
    return int(default_days or 0)


def _monthly_prize_lines() -> str:
    return "\n".join(
        f"{place} место — {days} дней VPN"
        for place, days in enumerate(MONTHLY_PRIZES, 1)
    )


def _prize_lines(giveaway: dict) -> str:
    if str(giveaway.get("automation_key") or "").startswith("auto-monthly-"):
        return _monthly_prize_lines()
    winners_count = int(giveaway.get("winners_count") or MONTHLY_WINNERS)
    prize_days = int(giveaway.get("prize_days") or MONTHLY_PRIZE_DAYS)
    return f"Победителей: {winners_count} — по +{prize_days} дней VPN"


def _month_period(now: datetime | None = None) -> tuple[str, str, int, int]:
    now = now or (datetime.now(timezone.utc) + timedelta(hours=3))
    month_names = (
        "января", "февраля", "марта", "апреля", "мая", "июня",
        "июля", "августа", "сентября", "октября", "ноября", "декабря",
    )
    local_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if local_start.month == 12:
        local_end = local_start.replace(year=local_start.year + 1, month=1)
    else:
        local_end = local_start.replace(month=local_start.month + 1)
    utc_start = local_start - timedelta(hours=3)
    utc_end = local_end - timedelta(hours=3)
    return (
        now.strftime("%Y-%m"),
        f"{month_names[now.month - 1]} {now.year}",
        int(utc_start.replace(tzinfo=timezone.utc).timestamp()),
        int(utc_end.replace(tzinfo=timezone.utc).timestamp()),
    )


def _moscow_date(timestamp: int) -> str:
    return (datetime.fromtimestamp(timestamp, timezone.utc) + timedelta(hours=3)).strftime("%d.%m.%Y в %H:%M МСК")


def format_giveaway_terms(giveaway: dict) -> str:
    """Render compact rules for monthly referral contests and other giveaways."""
    end_date = int(giveaway["end_date"])
    cutoff = _moscow_date(end_date - 1)
    results = _moscow_date(end_date)
    is_monthly_contest = str(giveaway.get("automation_key") or "").startswith("auto-monthly-")
    if is_monthly_contest:
        return (
            "Приглашайте друзей по личной ссылке — участие бесплатное.\n"
            "В зачёт — первый запуск бота по ссылке и первая оплаченная подписка. "
            "Пробник не учитывается.\n"
            "Рейтинг — по числу оплативших друзей.\n\n"
            "<b>Призы</b>\n"
            "1-е — 90 · 2-е — 60 · 3-е — 45 · 4-е — 30 · 5-е — 15 дней VPN\n"
            f"До <b>{cutoff}</b> · итоги <b>{results}</b>.\n"
            "При равном числе приглашений — жребий. Начисление автоматически."
        )

    participation = (
        "Приглашайте друзей по ссылке. Участие бесплатное.\n"
        "Условия и количество призов — ниже."
    )
    return (
        f"{participation}\n\n"
        f"<b>Призы</b>\n{_prize_lines(giveaway)}\n"
        f"До <b>{cutoff}</b> · итоги <b>{results}</b>.\n"
        "При равном числе участников победители выбираются случайно. "
        "Призы начисляются автоматически."
    )

async def _notify_admins(bot: Bot, text: str) -> None:
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, parse_mode="HTML")
        except Exception:
            logger.exception("Could not notify admin %s about giveaway automation", admin_id)


async def ensure_monthly_giveaway(bot: Bot) -> dict:
    """Create/update one calendar-month referral leaderboard."""
    month, month_label, period_start, period_end = _month_period()
    key = f"auto-monthly-{month}"
    existing = await get_giveaway_by_automation_key(key)
    if existing:
        changed = await update_automated_monthly_giveaway(
            existing["id"], f"Конкурс приглашений ByMeVPN · {month_label}", period_end,
            period_start, winners_count=MONTHLY_WINNERS, prize_days=MONTHLY_PRIZE_DAYS,
            announcement_version=MONTHLY_ANNOUNCEMENT_VERSION,
        )
        if changed:
            await _notify_admins(
                bot,
                f"📣 Обновлены условия розыгрыша <b>#{existing['id']}</b>: "
                "новые правила применяются к новым уведомлениям. Уже отправленные объявления повторно не рассылаются.",
            )
        return await get_giveaway_by_id(existing["id"])

    active = await get_active_automated_giveaway()
    if active:
        return active
    giveaway_id = await create_giveaway(
        title=f"Розыгрыш ByMeVPN · {month_label}",
        description="Ежемесячный конкурс по числу приглашённых друзей с первой оплаченной подпиской",
        prize_days=MONTHLY_PRIZE_DAYS,
        winners_count=MONTHLY_WINNERS,
        end_date=period_end,
        created_by=0,
        automation_key=key,
        period_start=period_start,
        announcement_version=MONTHLY_ANNOUNCEMENT_VERSION,
    )
    giveaway = await get_giveaway_by_id(giveaway_id)
    if not giveaway:
        raise RuntimeError(f"Could not load automatically created giveaway {giveaway_id}")

    queued = await create_giveaway_notification_snapshot(giveaway_id)
    await _notify_admins(
        bot,
        f"🎁 Создан ежемесячный конкурс приглашений <b>#{giveaway_id}</b>.\n"
        f"Призовых мест: {MONTHLY_WINNERS} · награды: {', '.join(str(day) for day in MONTHLY_PRIZES)} дней\n"
        f"Период: {_moscow_date(period_start)} — {_moscow_date(period_end - 1)}\n"
        f"Уведомлений в очереди: {queued}.",
    )
    logger.info("Created monthly giveaway %s (id=%s, queued=%s)", month, giveaway_id, queued)
    return giveaway


async def _send_campaign_announcements(bot: Bot, giveaway: dict) -> None:
    users = await get_pending_giveaway_notifications(giveaway["id"], limit=ANNOUNCEMENT_BATCH)
    if not users:
        return
    info = await get_cached_bot_info(bot)
    link = f"https://t.me/{info.username}?start=gw_{giveaway['id']}"
    deadline = _moscow_date(int(giveaway["end_date"]) - 1)
    title = escape(str(giveaway.get("title") or "Конкурс приглашений ByMeVPN"))
    text = (
        f"🏆 <b>{title}</b>\n"
        f"<b>{MONTHLY_WINNERS} призовых мест · участие бесплатное</b>\n\n"
        f"<blockquote>{_monthly_prize_lines()}</blockquote>\n\n"
        "<b>Как попасть в рейтинг</b>\n"
        "Приглашайте новых друзей по своей ссылке. В зачёт идёт тот, кто впервые запустил бота "
        "по вашей ссылке и оплатил первую подписку. Пробный доступ не учитывается.\n\n"
        f"Побеждают {MONTHLY_WINNERS} участников с наибольшим числом оплаченных приглашений. "
        "При равном числе приглашений места распределяются жребием.\n\n"
        f"Приём приглашений — до <b>{deadline}</b>. Итоги подведём автоматически, "
        "дни VPN начислим победителям.\n"
        "Нажмите «Участвовать», чтобы получить личную ссылку и посмотреть свой результат."
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="Участвовать", url=link, style="primary",
        )],
        [InlineKeyboardButton(text="Отключить промоуведомления", callback_data="marketing_optout")],
    ])
    for user_id in users:
        # Claim durably before contacting Telegram. If the request times out
        # after Telegram accepted it, this recipient must not be sent the same
        # campaign again on the next scheduler pass.
        if not await claim_giveaway_notification(giveaway["id"], user_id):
            continue
        try:
            await bot.send_message(user_id, text, parse_mode="HTML", reply_markup=keyboard)
            await set_giveaway_notification_status(giveaway["id"], user_id, "sent")
            await asyncio.sleep(0.1)
        except TelegramForbiddenError:
            await set_giveaway_notification_status(giveaway["id"], user_id, "blocked")
        except TelegramRetryAfter:
            # Telegram explicitly rejected this request before delivery. Restore
            # only this recipient to pending; an uncertain timeout stays terminal.
            from database import is_promotional_opted_out
            opted_out = await is_promotional_opted_out(user_id)
            await set_giveaway_notification_status(
                giveaway["id"], user_id, "opted_out" if opted_out else "pending",
            )
            logger.info("Giveaway announcement rate-limited; recipient %s deferred", user_id)
            break
        except Exception:
            # Delivery may have succeeded even when the response was lost.
            # Keep this record terminal to avoid duplicate campaign messages.
            await set_giveaway_notification_status(giveaway["id"], user_id, "uncertain")
            logger.exception("Giveaway announcement failed for user %s", user_id)
            break


async def process_due_giveaways(bot: Bot) -> None:
    """Draw once, retry prize delivery safely, then report completed results."""
    for giveaway in await get_due_giveaways():
        winners = await pick_giveaway_winners(giveaway["id"])
        logger.info("Giveaway %s draw completed with %s winner(s)", giveaway["id"], len(winners))

    for reward in await get_unrewarded_giveaway_winners(REWARD_RETRY_SECONDS):
        giveaway_id = reward["giveaway_id"]
        user_id = reward["user_id"]
        await mark_giveaway_reward_attempt(giveaway_id, user_id)
        try:
            from subscription import deliver_key
            keys = await get_user_keys(user_id)
            latest = max(keys, key=lambda key: key.get("expiry", 0)) if keys else None
            prize_days = _rank_prize_days(
                reward.get("winner_rank"), reward["prize_days"],
                str(reward.get("automation_key") or ""),
            )
            success = await deliver_key(
                bot=bot,
                user_id=user_id,
                chat_id=user_id,
                config_name=f"ByMeVPN_{user_id}",
                days=int(prize_days),
                limit_ip=latest.get("limit_ip", 2) if latest else 2,
                is_paid=True,
                amount=0,
                method="giveaway_prize",
                payload=f"giveaway_{giveaway_id}_{user_id}",
                extend_existing=True,
            )
            if success:
                await mark_giveaway_winner_rewarded(giveaway_id, user_id)
            else:
                logger.warning("Giveaway prize pending retry: giveaway=%s user=%s", giveaway_id, user_id)
        except Exception:
            logger.exception("Giveaway prize delivery failed: giveaway=%s user=%s", giveaway_id, user_id)

    for result in await get_giveaways_ready_to_report():
        winners = result["winners"]
        if winners:
            if result["is_referral_contest"]:
                winner_lines = "\n".join(
                    f"{winner['rank']}. <code>{winner['user_id']}</code> — "
                    f"{winner['referral_count']} оплат друзей, "
                    f"+{_rank_prize_days(winner['rank'], result['prize_days'], result.get('automation_key', ''))} дней"
                    for winner in winners
                )
                detail = "Топ участников по оплатам приглашённых за месяц:"
            else:
                winner_lines = "\n".join(f"• <code>{winner['user_id']}</code>" for winner in winners)
                detail = f"Победителям начислено +{result['prize_days']} дней:"
            text = (
                f"🏆 {'Конкурс' if result['is_referral_contest'] else 'Розыгрыш'} "
                f"<b>#{result['id']} {escape(result['title'])}</b> завершён.\n"
                f"{detail}\n{winner_lines}\n"
                "Призы начислены автоматически."
            )
        else:
            text = f"ℹ️ Конкурс <b>#{result['id']} {escape(result['title'])}</b> завершён без участников, выполнивших условие; призы не выдавались."
        await _notify_admins(bot, text)
        await mark_giveaway_results_notified(result["id"])


async def remind_due_ad_retention_reviews(bot: Bot, limit: int = 30) -> int:
    """Notify admins that a 30-day posting requires its final manual review."""
    from database import (
        get_ad_applications_due_for_retention,
        claim_ad_retention_review_reminder,
    )
    notices = 0
    for application in await get_ad_applications_due_for_retention(limit=limit):
        try:
            if not await claim_ad_retention_review_reminder(application["id"]):
                continue
            notices += 1
            await _notify_admins(
                bot,
                f"<b>Проверка публикации после 30 дней</b>\n"
                f"Заявка №{int(application['id'])}, "
                f"пользователь <code>{int(application['user_id'])}</code>.\n"
                "Проверьте публикацию в Telegram и отметьте результат "
                "через «Заявки на проверку» в админке. "
                "Без подтверждения бот не завершает проверку автоматически.",
            )
        except Exception:
            logger.exception("Could not notify admins about due ad retention review")
    return notices


async def process_pending_channel_bonuses(bot: Bot, limit: int = 10) -> int:
    """Resume a failed +10-day channel reward without granting it twice.

    A callback first verifies membership and reserves the reward. Here only
    an expired reservation is retried; delivery uses the same immutable
    provisioning intent as the original callback.
    """
    from database import (
        get_pending_channel_bonus_retries, reserve_channel_subscription_bonus,
        complete_channel_subscription_bonus,
    )
    from subscription import deliver_key
    from constants import DEFAULT_DEVICE_LIMIT

    completed = 0
    for user_id in await get_pending_channel_bonus_retries(limit=limit):
        try:
            if not await reserve_channel_subscription_bonus(user_id):
                continue
            keys = await get_user_keys(user_id)
            latest = max(keys, key=lambda item: int(item.get("expiry") or 0)) if keys else None
            devices = int((latest or {}).get("limit_ip") or DEFAULT_DEVICE_LIMIT)
            succeeded = await deliver_key(
                bot=bot, user_id=user_id, chat_id=user_id,
                config_name=f"ByMeVPN_{user_id}", days=10, limit_ip=devices,
                is_paid=False, amount=0, method="channel_bonus",
                payload=f"channel_bonus_{user_id}", extend_existing=True,
            )
            if succeeded:
                if await complete_channel_subscription_bonus(user_id):
                    completed += 1
                else:
                    logger.warning(
                        "Delivered free channel reward but ledger not finalized for %s",
                        user_id,
                    )
        except Exception:
            logger.exception(
                "Automatic channel bonus reconciliation failed for user %s", user_id,
            )
    return completed


async def run_giveaway_automation(bot: Bot) -> None:
    """One idempotent scheduler pass; safe to retry after process restarts."""
    from referral_system_new import process_pending_referral_signup_rewards
    from handlers.ad_program import process_pending_ad_rewards
    await process_pending_referral_signup_rewards(bot)
    await process_pending_ad_rewards(bot)
    await process_pending_channel_bonuses(bot)
    await remind_due_ad_retention_reviews(bot)
    await process_due_giveaways(bot)
    giveaway = await ensure_monthly_giveaway(bot)
    # Snapshot is INSERT OR IGNORE, so restarting won't duplicate messages.
    await create_giveaway_notification_snapshot(giveaway["id"])
    await _send_campaign_announcements(bot, giveaway)
    await process_due_giveaways(bot)
