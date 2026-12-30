"""Weekly financial report delivery to configured ByMeVPN administrators."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup

from bot_style import themed_button as InlineKeyboardButton
from config import ADMIN_IDS
from database import claim_finance_report_delivery, finish_finance_report_delivery
from business_metrics import (
    MOSCOW_TZ,
    format_weekly_finance_report,
    previous_completed_week_bounds,
    weekly_finance_overview,
)

logger = logging.getLogger(__name__)


def _report_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Расходы", callback_data="admin_expenses"),
            InlineKeyboardButton(text="Финансы", callback_data="admin_finance_menu"),
        ],
    ])


async def send_weekly_finance_report(bot: Bot, *, start_ts: int | None = None, end_ts: int | None = None) -> int:
    """Send one completed-week report to each configured admin, idempotently."""
    start, end = (
        previous_completed_week_bounds()
        if start_ts is None and end_ts is None
        else (int(start_ts or 0), int(end_ts or 0))
    )
    if start <= 0 or end <= start:
        raise ValueError("Invalid report period")
    data = await weekly_finance_overview(start, end)
    report = format_weekly_finance_report(data)
    delivered = 0
    failed = 0
    admin_ids = sorted({int(uid) for uid in ADMIN_IDS if int(uid) > 0})
    for admin_id in admin_ids:
        claimed = await claim_finance_report_delivery(start, admin_id)
        if not claimed:
            continue
        try:
            await bot.send_message(
                chat_id=admin_id,
                text=report,
                parse_mode="HTML",
                reply_markup=_report_keyboard(),
            )
        except Exception as exc:
            logger.warning(
                "Weekly finance report delivery failed for admin %s (%s)",
                admin_id,
                type(exc).__name__,
            )
            await finish_finance_report_delivery(start, admin_id, success=False)
            failed += 1
            continue
        await finish_finance_report_delivery(start, admin_id, success=True)
        delivered += 1
    if failed:
        raise RuntimeError(f"Weekly finance report delivery failed for {failed} admin(s)")

    # A previous process may have crashed after claiming a delivery but before
    # recording the Telegram result. Do not mark the whole week complete while
    # any admin still has a sending/pending row; the scheduler will retry.
    from database import get_db
    db = await get_db()
    unfinished = []
    for admin_id in admin_ids:
        row = await (await db.execute(
            "SELECT status FROM finance_report_deliveries WHERE week_start=? AND admin_id=?",
            (start, admin_id),
        )).fetchone()
        if not row or row[0] != "sent":
            unfinished.append(admin_id)
    if unfinished:
        raise RuntimeError(
            "Weekly finance report still has unfinished deliveries: "
            + ", ".join(str(admin_id) for admin_id in unfinished)
        )
    return delivered


async def weekly_finance_report_scheduler(bot: Bot) -> None:
    """Deliver the previous full Moscow calendar week every Monday at 10:00."""
    admin_ids = [int(uid) for uid in ADMIN_IDS if int(uid) > 0]
    if not admin_ids:
        logger.warning("Weekly finance reports disabled: ADMIN_IDS is empty")
        return

    while True:
        now = datetime.now(MOSCOW_TZ)
        week_start, week_end = previous_completed_week_bounds(now)
        due_at = datetime.fromtimestamp(week_end, MOSCOW_TZ) + timedelta(hours=10)
        if now < due_at:
            await asyncio.sleep(max(1, (due_at - now).total_seconds()))

        try:
            delivered = await send_weekly_finance_report(
                bot,
                start_ts=week_start,
                end_ts=week_end,
            )
            logger.info(
                "Weekly finance report processed for %s..%s; delivered to %d admins",
                week_start,
                week_end,
                delivered,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Weekly finance report failed; retrying in five minutes")
            await asyncio.sleep(300)
            continue

        current = datetime.now(MOSCOW_TZ)
        next_due = datetime.fromtimestamp(week_end, MOSCOW_TZ) + timedelta(days=7, hours=10)
        await asyncio.sleep(max(1, (next_due - current).total_seconds()))
