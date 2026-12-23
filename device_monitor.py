"""Low-load polling for new Happ HWID registrations on currently online profiles."""
import asyncio
import html
import logging
import time

from aiogram import Bot
from aiogram.types import (
    InlineKeyboardMarkup,
)

from database import get_user_keys, remember_hwid_devices, mark_hwid_device_notified
from xui_client import get_xui_devices, get_xui_online_user_ids, get_xui_user
from bot_style import themed_button as InlineKeyboardButton

logger = logging.getLogger(__name__)
_MONITOR_STARTED_AT = int(time.time())
_POLL_SECONDS = 180
_MAX_CONCURRENT_PROFILES = 8


async def _check_user(bot: Bot, user_id: int, semaphore: asyncio.Semaphore) -> None:
    async with semaphore:
        try:
            keys = await get_user_keys(user_id)
            active_keys = [key for key in keys if int(key.get("expiry") or 0) > int(time.time())]
            if not active_keys:
                return
            state = await get_xui_devices(user_id)
            pending = await remember_hwid_devices(user_id, state["devices"], _MONITOR_STARTED_AT)
            if not pending:
                return
            key_id = active_keys[0]["id"]
            devices_used = len(state["devices"])
            device_limit = int(state.get("limit_hwid") or 0)
            for index, device in enumerate(pending):
                name = html.escape(device.get("model") or device.get("user_agent") or "Устройство")
                system = " ".join(part for part in (device.get("os"), device.get("os_version")) if part)
                system_label = f" · {html.escape(system)}" if system else ""
                message = (
                    "<b>Новое устройство подключено</b>\n\n"
                    f"{name}{system_label}\n\n"
                    "Если вы не узнаёте это устройство, откройте «Настройки подписки» → "
                    "«Безопасность» и перевыпустите ссылку."
                )
                rows = [
                    [InlineKeyboardButton(text="Мои устройства", callback_data=f"key_devices:{key_id}", style="primary")],
                    [InlineKeyboardButton(text="Настройки подписки", callback_data=f"key_settings:{key_id}")],
                ]
                # Zero means unlimited. Show the purchased allowance, never a
                # "used / total" counter that can be mistaken for the plan.
                if device_limit > 0 and devices_used >= device_limit and index == len(pending) - 1:
                    word = "устройство" if device_limit == 1 else "устройства" if 2 <= device_limit <= 4 else "устройств"
                    message += f"\n\nЛимит тарифа: <b>{device_limit} {word}</b>."
                    rows.append([InlineKeyboardButton(text="Увеличить лимит", callback_data=f"device_upgrade:{key_id}")])
                markup = InlineKeyboardMarkup(inline_keyboard=rows)
                try:
                    await bot.send_message(user_id, message, reply_markup=markup)
                    await mark_hwid_device_notified(user_id, device["id"])
                except Exception:
                    logger.info("Could not send new-device notice to user %s", user_id, exc_info=True)
        except Exception:
            logger.debug("Could not inspect devices for online user %s", user_id, exc_info=True)


async def _record_daily_usage_for_online(user_ids) -> int:
    """Sample cumulative traffic once per UTC day for profiles currently online."""
    from vpn_analytics import (
        users_missing_daily_traffic_sample,
        record_daily_vpn_traffic,
    )

    due = sorted(await users_missing_daily_traffic_sample(user_ids))
    if not due:
        return 0
    semaphore = asyncio.Semaphore(_MAX_CONCURRENT_PROFILES)

    async def sample(user_id: int) -> bool:
        async with semaphore:
            try:
                profile = await get_xui_user(user_id)
                if not profile or profile.get("used_traffic") is None:
                    return False
                result = await record_daily_vpn_traffic(
                    user_id, int(profile["used_traffic"]),
                )
                return result is not None
            except Exception as exc:
                logger.debug(
                    "Could not record daily VPN traffic for user %s (%s)",
                    user_id, type(exc).__name__,
                )
                return False

    recorded = 0
    for offset in range(0, len(due), 50):
        results = await asyncio.gather(
            *(sample(user_id) for user_id in due[offset:offset + 50]),
            return_exceptions=True,
        )
        recorded += sum(result is True for result in results)
    return recorded


async def start_device_monitor(bot: Bot) -> None:
    """Poll only online subscriptions, limiting panel calls and parallelism."""
    while True:
        started = time.monotonic()
        try:
            online_ids = await get_xui_online_user_ids()
            try:
                from vpn_analytics import record_daily_vpn_activity
                await record_daily_vpn_activity(online_ids)
            except Exception:
                logger.warning("Could not record aggregate daily VPN activity", exc_info=True)
            try:
                sampled = await _record_daily_usage_for_online(online_ids)
                if sampled:
                    logger.debug("Recorded daily VPN traffic snapshots for %d profiles", sampled)
            except Exception:
                logger.warning("Could not record aggregate daily VPN traffic", exc_info=True)
            semaphore = asyncio.Semaphore(_MAX_CONCURRENT_PROFILES)
            ordered_ids = sorted(online_ids)
            for offset in range(0, len(ordered_ids), 50):
                await asyncio.gather(
                    *(_check_user(bot, user_id, semaphore) for user_id in ordered_ids[offset:offset + 50]),
                    return_exceptions=True,
                )
            if online_ids:
                logger.debug("Device monitor checked %d currently online profiles", len(online_ids))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Device monitor poll failed")
        await asyncio.sleep(max(5, _POLL_SECONDS - (time.monotonic() - started)))
