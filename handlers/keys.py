"""My VPN: subscription, device, renewal, and key management screens."""
import asyncio
import time
import logging
import secrets
from html import escape

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.filters import StateFilter
from aiogram.types import CallbackQuery, Message, InlineKeyboardMarkup

from database import (
    get_user_keys, get_key_by_id, delete_key_by_id,
    get_user_payments, get_user_refunds,
)
from xui_client import (
    delete_xui_user, get_xui_devices, delete_xui_hwid_device,
)
from keyboards import (
    my_keys_kb, my_keys_list_kb, key_detail_kb, confirm_delete_kb,
    payment_kb, back_to_menu, tariff_selection_kb,
    autorenew_cancel_confirm_kb, manage_payment_methods_kb, key_settings_kb,
    key_devices_kb, key_device_detail_kb, confirm_delete_device_kb, key_history_kb,
    confirm_reissue_kb, support_url,
)
from utils import send_with_photo, send_or_edit, send_text_screen, safe_answer
from constants import format_timestamp as fmt_date, format_days_left as fmt_days_left, format_expiry_msk as fmt_expiry_msk
from states import BuyFlow
from bot_assets import KEY, DEVICES, RENEWAL, AUTO_RENEWAL, PAYMENT, IPHONE
from bot_style import themed_button as InlineKeyboardButton

logger = logging.getLogger(__name__)
router = Router()
_reissue_callback_locks: dict[int, asyncio.Lock] = {}


# ---------------------------------------------------------------------------
# /keys command - direct access to my keys
# ---------------------------------------------------------------------------

@router.message(F.text.startswith("/keys"))
async def cmd_keys(message: Message, bot: Bot):
    """Direct command to show user's keys."""
    user_id = message.from_user.id
    keys = await get_user_keys(user_id)

    if not keys:
        await send_with_photo(bot, message,
            "<b>У вас пока нет подписки</b>\n\n"
            "Оформите подписку или получите дополнительные дни за приглашение друга и публикацию в канале.",
            back_to_menu(),
            photo=KEY,
        )
        return

    now = int(time.time())
    active_keys = sorted((k for k in keys if int(k.get("expiry") or 0) > now),
                         key=lambda k: (k.get("expiry", 0), k.get("id", 0)), reverse=True)
    if len(active_keys) == 1:
        text, keyboard = await _key_info_content(user_id, active_keys[0])
        await send_with_photo(bot, message, text, keyboard, photo=KEY)
        return
    if not active_keys and len(keys) == 1:
        text, keyboard = await _key_info_content(user_id, keys[0])
        await send_with_photo(bot, message, text, keyboard, photo=KEY)
        return
    if not active_keys:
        await send_with_photo(bot, message,
            "<b>История подписок</b>\n\nАктивной подписки сейчас нет. Выберите прошлую подписку, чтобы посмотреть её данные.",
            key_history_kb(keys),
            photo=KEY,
        )
        return
    # Legacy duplicates require paid-access reconciliation, not a customer
    # choice between multiple supposedly independent active subscriptions.
    await send_with_photo(
        bot, message,
        "<b>Подписка требует проверки</b>\n\n"
        "Обнаружены несколько записей действующего доступа. "
        "Не оформляйте новый платёж: поддержка проверит оплаченный срок.",
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Поддержка", url=support_url("subscription"))],
            [InlineKeyboardButton(text="← Главное меню", callback_data="back_to_menu")],
        ]), photo=KEY,
    )


# ---------------------------------------------------------------------------
# Show the current subscription and key list.
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "my_keys")
async def cb_my_keys(callback: CallbackQuery, bot: Bot):
    await safe_answer(callback)
    user_id = callback.from_user.id
    keys = await get_user_keys(user_id)

    if not keys:
        # 3x-ui may retain a valid entitlement while the local SQLite key
        # needs reconciliation. Do not contradict the active home screen or
        # silently create/charge a second subscription.
        from xui_client import get_xui_client_details
        panel_error = False
        try:
            panel = await get_xui_client_details(user_id, strict=True)
        except Exception:
            logger.exception("Panel entitlement unavailable for user %d", user_id)
            panel, panel_error = None, True
        if isinstance(panel, dict):
            enabled = str(panel.get("enable")).strip().lower() in {"true", "1", "yes", "on"}
            expires = int(panel.get("expiry_time") or 0) // 1000
            if enabled and expires > int(time.time()):
                # Automatic, read-only panel import: no new VPN user, no
                # expiry extension, no billing, and no device-limit changes.
                try:
                    from panel_recovery import restore_panel_only_subscription
                    restored_key_id = await restore_panel_only_subscription(user_id, panel)
                except Exception:
                    logger.exception("Panel-only subscription import failed for user %d", user_id)
                    restored_key_id = None
                if restored_key_id is not None:
                    restored = await get_key_by_id(restored_key_id)
                    if restored and restored.get("user_id") == user_id:
                        content, keyboard = await _key_info_content(user_id, restored)
                        await send_or_edit(bot, callback, content, keyboard, photo=KEY)
                        return
                from app_links import build_user_connect_page_url
                from constants import format_timestamp
                buttons = []
                sub_url = str(panel.get("subscription_url") or "")
                if sub_url:
                    try:
                        connect_url = await build_user_connect_page_url(sub_url, user_id=user_id)
                    except Exception:
                        logger.warning("Could not build connection URL for user %d", user_id)
                        connect_url = None
                    if connect_url:
                        buttons.append([InlineKeyboardButton(text="Подключить VPN", url=connect_url)])
                buttons.extend([
                    [InlineKeyboardButton(text="Восстановить данные · поддержка", url=support_url())],
                    [InlineKeyboardButton(text="Бесплатные дни", callback_data="free_vpn")],
                    [InlineKeyboardButton(text="← Главное меню", callback_data="back_to_menu")],
                ])
                await send_with_photo(
                    bot, callback,
                    "<b>Подписка действует</b>\n\n"
                    f"Доступен до: <b>{format_timestamp(expires)[:10]}</b>\n"
                    "Данные подписки обновляются. Повторно оплачивать заказ не нужно.",
                    InlineKeyboardMarkup(inline_keyboard=buttons), photo=KEY,
                )
                return
        if panel_error:
            text = (
                "Не удалось проверить состояние подписки на сервере.\n\n"
                "Повторная оплата не требуется. Попробуйте позже или откройте поддержку."
            )
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Поддержка", url=support_url())],
                [InlineKeyboardButton(text="← Главное меню", callback_data="back_to_menu")],
            ])
        else:
            text = (
                "Сейчас у вас нет активной подписки.\n\n"
                "Выберите тариф или получите дополнительные дни в разделе «Бесплатные дни»."
            )
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Тарифы", callback_data="buy_vpn")],
                [InlineKeyboardButton(text="Бесплатные дни", callback_data="free_vpn")],
                [InlineKeyboardButton(text="← Главное меню", callback_data="back_to_menu")],
            ])
        await send_with_photo(bot, callback, text, keyboard, photo=KEY)
        return

    now = int(time.time())
    active_keys = sorted((k for k in keys if int(k.get("expiry") or 0) > now),
                         key=lambda k: (k.get("expiry", 0), k.get("id", 0)), reverse=True)
    if len(active_keys) == 1:
        text, keyboard = await _key_info_content(user_id, active_keys[0])
        await send_or_edit(bot, callback, text, keyboard, photo=KEY)
        return
    if not active_keys and len(keys) == 1:
        text, keyboard = await _key_info_content(user_id, keys[0])
        await send_or_edit(bot, callback, text, keyboard, photo=KEY)
        return
    if not active_keys:
        text = "<b>История подписок</b>\n\nАктивной подписки сейчас нет. Выберите завершённую, чтобы открыть её данные."
        await send_with_photo(bot, callback, text, key_history_kb(keys), photo=KEY)
        return
    text = (
        "<b>Подписка требует проверки</b>\n\n"
        "В учёте обнаружено несколько записей действующего VPN. "
        "Не оплачивайте повторно: поддержка проверит срок и объединение доступа."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Поддержка", url=support_url("subscription"))],
        [InlineKeyboardButton(text="← Главное меню", callback_data="back_to_menu")],
    ])
    await send_with_photo(bot, callback, text, kb, photo=KEY)


@router.callback_query(F.data.startswith("payment_history"))
async def cb_payment_history(callback: CallbackQuery, bot: Bot):
    """Show the signed-in user's payment and refund ledger without exposing provider secrets."""
    await safe_answer(callback)
    parts = (callback.data or "").split(":")
    try:
        page = max(0, int(parts[1])) if len(parts) > 1 else 0
    except ValueError:
        page = 0

    payments = await get_user_payments(callback.from_user.id)
    refunds = await get_user_refunds(callback.from_user.id)
    events = []
    for payment in payments:
        events.append({"kind": "payment", **payment})
    for refund in refunds:
        events.append({"kind": "refund", **refund})
    events.sort(key=lambda item: int(item.get("created") or 0), reverse=True)

    page_size = 5
    total = len(events)
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, pages - 1)
    current = events[page * page_size:(page + 1) * page_size]

    if not current:
        text = (
            "<b>История оплат</b>\n\n"
            "Платежей и возвратов пока нет. Здесь будут отображаться операции по подписке."
        )
    else:
        lines = [f"<b>История оплат</b>\nСтраница {page + 1} из {pages}"]
        method_labels = {
            "yookassa": "ЮKassa",
            "yoo": "ЮKassa",
            "stars": "Telegram Stars",
            "telegram_stars": "Telegram Stars",
            "xtr": "Telegram Stars",
            "crypto": "CryptoBot",
            "cryptobot": "CryptoBot",
        }
        status_labels = {
            "success": "Оплачено",
            "processing": "Обрабатывается",
            "recovery_required": "Проверяется",
            "pending": "Ожидает оплаты",
            "failed": "Не завершено",
            "cancelled": "Отменено",
            "refunded": "Возвращено",
        }
        for item in current:
            created = int(item.get("created") or 0)
            date_label = fmt_date(created) if created else "Дата не указана"
            currency = str(item.get("currency") or "RUB").upper()
            amount = int(item.get("amount") or 0)
            amount_label = f"{amount} {'₽' if currency in {'RUB', 'RUR'} else '⭐' if currency in {'XTR', 'STARS'} else escape(currency)}"
            if item["kind"] == "refund":
                label = method_labels.get(str(item.get("method") or "").lower(), "Возврат")
                reason = str(item.get("reason") or "").strip()
                lines.extend([
                    "",
                    f"<b>Возврат · {amount_label}</b>",
                    f"{escape(date_label)} · {escape(label)}",
                    escape(reason[:140]) if reason else "Возврат средств",
                ])
                continue

            method = method_labels.get(str(item.get("method") or "").lower(), str(item.get("method") or "Способ не указан"))
            status = status_labels.get(str(item.get("status") or "").lower(), "Статус уточняется")
            details = []
            if item.get("days"):
                details.append(f"{int(item['days'])} дн.")
            if item.get("devices"):
                details.append(f"до {int(item['devices'])} устройств")
            lines.extend([
                "",
                f"<b>{amount_label} · {escape(status)}</b>",
                f"{escape(date_label)} · {escape(method)}",
                " · ".join(details) if details else "Подписка ByMeVPN",
            ])
        text = "\n".join(lines)

    rows = []
    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton(text="← Новее", callback_data=f"payment_history:{page - 1}"))
    if page + 1 < pages:
        navigation.append(InlineKeyboardButton(text="Старее →", callback_data=f"payment_history:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.append([InlineKeyboardButton(text="← К подписке", callback_data="my_keys")])
    await send_with_photo(bot, callback, text, InlineKeyboardMarkup(inline_keyboard=rows), photo=PAYMENT)


@router.callback_query(F.data == "key_history")
async def cb_key_history(callback: CallbackQuery, bot: Bot):
    await safe_answer(callback)
    keys = await get_user_keys(callback.from_user.id)
    expired = [key for key in keys if int(key.get("expiry") or 0) <= int(time.time())]
    text = (
        "<b>История подписок</b>\n\nВыберите завершённую подписку, чтобы посмотреть её данные."
        if expired else "<b>История подписок</b>\n\nЗавершённых подписок пока нет."
    )
    await send_with_photo(bot, callback, text, key_history_kb(expired), photo=KEY)


# ---------------------------------------------------------------------------
# Key info (tap on remark label — show the key string)
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("key_info:"))
async def cb_key_info(callback: CallbackQuery, bot: Bot):
    await safe_answer(callback)
    key_id = int(callback.data.split(":")[1])
    k = await get_key_by_id(key_id)

    if not k or k["user_id"] != callback.from_user.id:
        await safe_answer(callback, "Подписка не найдена.", alert=True)
        return

    text, keyboard = await _key_info_content(callback.from_user.id, k)
    await send_or_edit(bot, callback, text, keyboard, photo=KEY)


async def _key_info_content(user_id: int, k: dict) -> tuple[str, object]:
    key_id = int(k["id"])
    now = int(time.time())
    active = int(k["expiry"]) > now
    subscription_url = k.get("key", "")
    device_limit = int(k.get("limit_ip") or 0)
    # Show the purchased allowance only. Never expose a "used of total" counter.
    device_lines = [f"Устройств по тарифу: <b>{device_limit}</b>"] if device_limit else []

    all_keys = await get_user_keys(user_id)
    has_history = any(
        int(item.get("expiry") or 0) <= now and item.get("id") != key_id
        for item in all_keys
    )
    status = "Подписка действует" if active else "Подписка завершена"
    status_lines = [f"<b>{'Подписка активна' if active else 'Подписка завершена'}</b>"]
    if active:
        days = max(1, (int(k["expiry"]) - now + 86399) // 86400)
        word = "день" if days % 10 == 1 and days % 100 != 11 else (
            "дня" if days % 10 in (2, 3, 4) and days % 100 not in (12, 13, 14)
            else "дней"
        )
        status_lines.append(f"Осталось: <b>{days} {word}</b>")
    status_lines.append(f"Действует до: <b>{fmt_expiry_msk(k['expiry'])}</b>")
    device_text = "\n".join(device_lines)
    text = "\n".join(status_lines)
    if device_text:
        text += f"\n\n{device_text}"
    link_seed = ""
    if subscription_url and active:
        try:
            from database import get_or_create_connect_link_seed
            link_seed = await get_or_create_connect_link_seed(user_id)
        except Exception:
            logger.warning("Connection link state unavailable for user %s", user_id, exc_info=True)
    return text, key_detail_kb(
        key_id, subscription_url=subscription_url if link_seed else "",
        has_history=has_history, is_active=active, user_id=user_id,
        link_seed=link_seed,
    )


def _time_ago(timestamp: int) -> str:
    seconds = max(0, int(time.time()) - int(timestamp))
    if seconds < 60:
        return "только что"
    if seconds < 3600:
        return f"{seconds // 60} мин назад"
    if seconds < 86400:
        return f"{seconds // 3600} ч назад"
    days = seconds // 86400
    last_two = days % 100
    last = days % 10
    word = "день" if last == 1 and last_two != 11 else (
        "дня" if last in (2, 3, 4) and last_two not in (12, 13, 14) else "дней"
    )
    return f"{days} {word} назад"


async def _key_devices_view(user_id: int, key: dict, page: int = 0) -> tuple[str, object]:
    info = await get_xui_devices(user_id)
    devices = info["devices"]
    for device in devices:
        device["last_seen_label"] = _time_ago(device["last_seen"]) if device["last_seen"] else "давно"
        if not device.get("model"):
            device["model"] = str(device.get("os") or "Устройство")
    if info.get("limit_hwid"):
        allowance_line = f"По вашему тарифу: <b>до {int(info['limit_hwid'])} устройств</b>"
    else:
        allowance_line = "Лимит тарифа определяется выбранной подпиской."
    lines = [
        "<b>Подключённые устройства</b>",
        allowance_line.replace("По вашему тарифу:", "Лимит по тарифу:"),
        "Каждое подключённое устройство занимает одно место. Отключите устройство, которым больше не пользуетесь, чтобы освободить место.",
        "Выберите устройство, чтобы посмотреть его данные или отключить.",
    ]
    if devices:
        lines.extend(["", "Выберите устройство, чтобы посмотреть его данные или отключить."])
        pages = max(1, (len(devices) + 9) // 10)
        if pages > 1:
            lines.append(f"Страница {min(page + 1, pages)} из {pages}")
        lines.append("")
    else:
        lines.extend(["", "Подключённые устройства появятся здесь."])
    return "\n".join(lines), key_devices_kb(
        key["id"], devices, page,
        current_limit=int(info.get("limit_hwid") or 0),
        active=int(key.get("expiry") or 0) > int(time.time()),
    )


@router.callback_query(F.data.startswith("key_devices:"))
async def cb_key_devices(callback: CallbackQuery, bot: Bot):
    try:
        parts = callback.data.split(":")
        key_id = int(parts[1])
        page = max(0, int(parts[2])) if len(parts) > 2 else 0
    except (IndexError, ValueError):
        await safe_answer(callback, "Не удалось открыть устройства.", alert=True)
        return
    key = await get_key_by_id(key_id)
    if not key or key["user_id"] != callback.from_user.id:
        await safe_answer(callback, "Подписка не найдена.", alert=True)
        return
    await safe_answer(callback)
    try:
        text, keyboard = await _key_devices_view(callback.from_user.id, key, page)
    except Exception:
        logger.exception("Could not load connection details for user %s", callback.from_user.id)
        retry = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Повторить загрузку", callback_data=f"key_devices:{key_id}")],
            [InlineKeyboardButton(text="Поддержка", url=support_url("devices"))],
            [InlineKeyboardButton(text="← К подписке", callback_data=f"key_info:{key_id}")],
        ])
        await send_or_edit(
            bot, callback,
            "<b>Не удалось загрузить устройства</b>\n\n"
            "Попробуйте обновить список. Подписка и лимит устройств не изменены.",
            retry, photo=DEVICES,
        )
        return
    await send_or_edit(bot, callback, text, keyboard, photo=DEVICES)


@router.callback_query(F.data.startswith("key_device:"))
async def cb_key_device(callback: CallbackQuery, bot: Bot):
    try:
        _, raw_key_id, raw_device_id = callback.data.split(":", 2)
        key_id, device_id = int(raw_key_id), int(raw_device_id)
    except (IndexError, ValueError):
        await safe_answer(callback, "Устройство не найдено.", alert=True)
        return
    key = await get_key_by_id(key_id)
    if not key or key["user_id"] != callback.from_user.id:
        await safe_answer(callback, "Подписка не найдена.", alert=True)
        return
    await safe_answer(callback)
    try:
        info = await get_xui_devices(callback.from_user.id)
        device = next((item for item in info["devices"] if item["id"] == device_id), None)
        if not device:
            await send_or_edit(bot, callback, "Это устройство уже удалено.", key_devices_kb(key_id, info["devices"]), photo=DEVICES)
            return
        name = escape(device["model"] or device["user_agent"] or "Устройство")
        system = " ".join(part for part in (device["os"], device["os_version"]) if part)
        last_seen = _time_ago(device["last_seen"]) if device["last_seen"] else "неизвестно"
        text = (
            "<b>Информация об устройстве</b>\n"
            f"Устройство: {escape(name)}\n"
            f"Система: {escape(system or 'не определена')}\n"
            f"Последняя активность: {last_seen}\n\n"
            "Если вы не узнаёте устройство или больше им не пользуетесь, отключите его. "
            "Доступ к VPN на нём будет закрыт, а место в тарифе освободится.\n\n"
            "Если возникнут вопросы, обратитесь в поддержку."
        )
        await send_or_edit(bot, callback, text, key_device_detail_kb(key_id, device_id), photo=DEVICES)
    except Exception:
        logger.exception("Could not load device %s for user %s", device_id, callback.from_user.id)
        await send_or_edit(bot, callback, "Не удалось загрузить устройство. Обновите список чуть позже.", key_devices_kb(key_id), photo=DEVICES)


@router.callback_query(F.data.startswith("key_device_delete_prompt:"))
async def cb_key_device_delete_prompt(callback: CallbackQuery, bot: Bot):
    try:
        _, raw_key_id, raw_device_id = callback.data.split(":", 2)
        key_id, device_id = int(raw_key_id), int(raw_device_id)
    except (IndexError, ValueError):
        await safe_answer(callback, "Не удалось выполнить действие.", alert=True)
        return
    key = await get_key_by_id(key_id)
    if not key or key["user_id"] != callback.from_user.id:
        await safe_answer(callback, "Подписка не найдена.", alert=True)
        return
    await safe_answer(callback)
    text = (
        "<b>Удалить устройство?</b>\n\n"
        "Устройство исчезнет из списка. Если VPN останется настроенным, "
        "оно может зарегистрироваться снова."
    )
    await send_or_edit(bot, callback, text, confirm_delete_device_kb(key_id, device_id), photo=DEVICES)


@router.callback_query(F.data.startswith("key_device_delete:"))
async def cb_key_device_delete(callback: CallbackQuery, bot: Bot):
    try:
        _, raw_key_id, raw_device_id = callback.data.split(":", 2)
        key_id, device_id = int(raw_key_id), int(raw_device_id)
    except (IndexError, ValueError):
        await safe_answer(callback, "Не удалось выполнить действие.", alert=True)
        return
    key = await get_key_by_id(key_id)
    if not key or key["user_id"] != callback.from_user.id:
        await safe_answer(callback, "Подписка не найдена.", alert=True)
        return
    try:
        removed = await delete_xui_hwid_device(callback.from_user.id, device_id)
    except Exception as exc:
        logger.warning("Device deletion failed (%s)", type(exc).__name__)
        await safe_answer(callback, "Не удалось подтвердить удаление устройства. Попробуйте ещё раз.", alert=True)
        return
    if not removed:
        await safe_answer(
            callback,
            "Панель не подтвердила удаление. Обновите список устройств и попробуйте ещё раз.",
            alert=True,
        )
        return
    await safe_answer(callback, "Устройство удалено")
    # A successful deletion should lead straight to the next useful action.
    # The connection URL is a normal HTTPS button, not a callback redirect.
    connect_url = None
    try:
        from app_links import build_user_connect_page_url
        if key.get("key") and int(key.get("expiry") or 0) > int(time.time()):
            connect_url = await build_user_connect_page_url(
                str(key["key"]),
                user_id=callback.from_user.id, key_id=key_id,
            )
    except Exception:
        logger.warning("Could not prepare next device's connect URL for %s", callback.from_user.id)
    try:
        text, keyboard = await _key_devices_view(callback.from_user.id, key)
        if connect_url:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Подключить другое устройство", url=connect_url)],
                *keyboard.inline_keyboard,
            ])
        await send_or_edit(
            bot, callback,
            "<b>Устройство удалено</b>\n\n"
            "Место освобождено. Теперь можно подключить другое устройство.\n\n" + text,
            keyboard, photo=DEVICES,
        )
    except Exception as exc:
        logger.warning("Device list refresh failed after deletion (%s)", type(exc).__name__)
        await send_or_edit(
            bot, callback,
            "<b>Устройство удалено</b>\n\nМесто освобождено. "
            "Теперь можно подключить другое устройство. "
            "Если старый клиент всё ещё импортирует подписку, удалите её с прежнего устройства.",
            InlineKeyboardMarkup(inline_keyboard=[
                *([[InlineKeyboardButton(text="Подключить другое устройство", url=connect_url)]] if connect_url else []),
                [InlineKeyboardButton(text="Обновить список", callback_data=f"key_devices:{key_id}")],
                [InlineKeyboardButton(text="← К подписке", callback_data=f"key_info:{key_id}")],
            ]), photo=DEVICES,
        )


@router.callback_query(F.data.startswith("key_settings:"))
async def cb_key_settings(callback: CallbackQuery, bot: Bot):
    await safe_answer(callback)
    try:
        key_id = int(callback.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await safe_answer(callback, "Не удалось открыть управление подпиской.", alert=True)
        return

    key = await get_key_by_id(key_id)
    if not key or key["user_id"] != callback.from_user.id:
        await safe_answer(callback, "Подписка не найдена.", alert=True)
        return

    text = "<b>Настройки подписки</b>"
    await send_or_edit(bot, callback, text, key_settings_kb(key_id), photo=KEY)


@router.callback_query(F.data.startswith("key_diagnostics:"))
async def cb_key_diagnostics(callback: CallbackQuery, bot: Bot):
    try:
        key_id = int(callback.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await safe_answer(callback, "Не удалось запустить проверку.", alert=True)
        return
    key = await get_key_by_id(key_id)
    if not key or key["user_id"] != callback.from_user.id:
        await safe_answer(callback, "Подписка не найдена.", alert=True)
        return

    await safe_answer(callback)
    now = int(time.time())
    local_active = int(key.get("expiry") or 0) > now
    panel_checked = False
    panel_ok = False
    device_line = "Состояние устройств проверить не удалось."
    try:
        from xui_client import get_xui_client_details
        panel = await get_xui_client_details(callback.from_user.id, strict=True)
        panel_checked = True
        panel_ok = bool(
            panel and panel.get("enable")
            and int(panel.get("expiry_time") or 0) > now * 1000
        )
        devices = await get_xui_devices(callback.from_user.id)
        if isinstance(devices, dict):
            registered = len(devices.get("devices") or [])
            limit = int(devices.get("limit_hwid") or 0)
            device_line = f"Устройства: <b>{registered} из {limit}</b>." if limit else f"Сохранено устройств: <b>{registered}</b>."
    except Exception as exc:
        logger.warning("Connection diagnostics failed (%s)", type(exc).__name__)

    local_text = "активна" if local_active else "завершена"
    panel_text = (
        "активен" if panel_ok else
        "не подтверждён" if panel_checked else
        "проверка временно недоступна"
    )
    text = (
        "<b>Проверка подключения</b>\n\n"
        f"Подписка в ByMeVPN: <b>{local_text}</b>.\n"
        f"Доступ на сервере: <b>{panel_text}</b>.\n"
        f"{device_line}\n\n"
        "Проверка не запускает VPN-туннель и не отправляет ключи. "
        "Если VPN не подключается, откройте страницу подключения или поддержку."
    )
    from aiogram.types import InlineKeyboardMarkup
    try:
        from app_links import build_user_connect_page_url
        connect_url = await build_user_connect_page_url(
            str(key.get("key") or ""), callback.from_user.first_name or "",
            user_id=callback.from_user.id, key_id=key_id,
        )
    except Exception:
        connect_url = ""
    kb = InlineKeyboardMarkup(inline_keyboard=[
        *([[InlineKeyboardButton(text="Подключить VPN", url=connect_url)]] if connect_url else []),
        [InlineKeyboardButton(text="Поддержка", url=support_url("connection"))],
        [InlineKeyboardButton(text="← К подписке", callback_data=f"key_info:{key_id}")],
    ])
    await send_or_edit(bot, callback, text, kb, photo=KEY)


@router.callback_query(F.data.startswith("key_reissue_confirm:"))
async def cb_key_reissue_confirm(callback: CallbackQuery, bot: Bot, state: FSMContext):
    try:
        key_id = int(callback.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await safe_answer(callback, "Не удалось открыть перевыпуск.", alert=True)
        return
    key = await get_key_by_id(key_id)
    if not key or key["user_id"] != callback.from_user.id:
        await safe_answer(callback, "Подписка не найдена.", alert=True)
        return
    if int(key.get("expiry") or 0) <= int(time.time()):
        await safe_answer(callback, "Срок подписки завершён. Выберите тариф для продления.", alert=True)
        return
    try:
        from xui_client import get_xui_client_details
        panel_client = await get_xui_client_details(callback.from_user.id, strict=True)
        if (
            not panel_client or not panel_client.get("enable")
            or int(panel_client.get("expiry_time") or 0) <= int(time.time() * 1000)
            or not panel_client.get("uuid")
        ):
            raise RuntimeError("active panel profile could not be confirmed")
    except Exception as exc:
        logger.warning("Cannot open subscription reissue confirmation (%s)", type(exc).__name__)
        await safe_answer(callback, "Не удалось проверить активную подписку. Попробуйте позже.", alert=True)
        return
    await safe_answer(callback)
    challenge = secrets.token_urlsafe(8)
    await state.update_data(reissue_challenge={
        "key_id": key_id,
        "token": challenge,
        "uuid": str(panel_client["uuid"]),
        "expires_at": int(time.time()) + 300,
    })
    text = (
        "<b>Перевыпустить подписку?</b>\n\n"
        "Старая ссылка подключения перестанет работать. "
        "После перевыпуска потребуется подключить VPN заново.\n\n"
        "Оплаченный срок и лимит устройств сохранятся."
    )
    await send_or_edit(bot, callback, text, confirm_reissue_kb(key_id, challenge), photo=KEY)


@router.callback_query(F.data.startswith("key_reissue:"))
async def cb_key_reissue(callback: CallbackQuery, bot: Bot, state: FSMContext):
    try:
        _, raw_key_id, challenge = callback.data.split(":", 2)
        key_id = int(raw_key_id)
    except (IndexError, ValueError):
        await safe_answer(callback, "Не удалось выполнить перевыпуск.", alert=True)
        return
    key = await get_key_by_id(key_id)
    if not key or key["user_id"] != callback.from_user.id:
        await safe_answer(callback, "Подписка не найдена.", alert=True)
        return
    confirmation_lock = _reissue_callback_locks.setdefault(callback.from_user.id, asyncio.Lock())
    async with confirmation_lock:
        pending = (await state.get_data()).get("reissue_challenge") or {}
        if (
            pending.get("key_id") != key_id
            or not secrets.compare_digest(str(pending.get("token") or ""), challenge)
            or int(pending.get("expires_at") or 0) < int(time.time())
        ):
            await safe_answer(callback, "Подтверждение истекло. Откройте перевыпуск ещё раз.", alert=True)
            return
        # Consume before touching the panel so the same tap cannot be replayed.
        await state.update_data(reissue_challenge=None)
    if int(key.get("expiry") or 0) <= int(time.time()):
        await safe_answer(callback, "Срок подписки завершён. Выберите тариф для продления.", alert=True)
        return
    await safe_answer(callback, "Проверяем подписку…")
    try:
        from subscription_reissue import reissue_user_subscription
        result = await reissue_user_subscription(
            callback.from_user.id,
            expected_uuid=str(pending.get("uuid") or ""),
        )
    except Exception as exc:
        logger.warning("Subscription reissue failed (%s)", type(exc).__name__)
        result = None
    if result and result.get("state_unknown"):
        await send_or_edit(
            bot, callback,
            "<b>Результат перевыпуска пока не подтверждён</b>\n\n"
            "Не нажимайте кнопку повторно и не удаляйте приложение. "
            "Нужна ручная сверка состояния, чтобы сохранить доступ.",
            key_settings_kb(key_id), photo=KEY,
        )
        return
    if not result or not result.get("updated"):
        await send_or_edit(
            bot, callback,
            "<b>Не удалось подтвердить перевыпуск</b>\n\n"
            "Старая ссылка сохранена, если панель не подтвердила замену. "
            "Обновите экран подписки и попробуйте позже.",
            key_settings_kb(key_id), photo=KEY,
        )
        return
    updated = await get_key_by_id(key_id)
    if not updated or updated["user_id"] != callback.from_user.id:
        await send_or_edit(bot, callback, "Подписка обновлена. Откройте раздел «Подписка», чтобы получить новую ссылку.", key_settings_kb(key_id), photo=KEY)
        return
    text, keyboard = await _key_info_content(callback.from_user.id, updated)
    await send_or_edit(
        bot, callback,
        "<b>Ссылка обновлена</b>\nСтарая ссылка отключена. Откройте «Подключить VPN» и добавьте новую подписку в приложение.\n\n" + text,
        keyboard, photo=KEY,
    )


def _pm_tariff_line(sub: dict | None) -> str:
    """Real tariff line from the auto-renew subscription row (no hardcoded data)."""
    if not sub:
        return ""
    months = (sub.get("days") or (sub.get("months") or 1) * 30) // 30
    devices = sub.get("devices") or 2
    amount = sub.get("amount_rub") or 0
    return f"└ Тариф: {devices} устр., {months} мес. ({amount} ₽ за период)\n"


def _payment_method_label(method_type: str | None) -> str:
    """Human-readable label for a saved payment method, even without a title."""
    return {
        "bank_card": "Банковская карта",
        "sbp": "Счёт СБП",
        "yoo_money": "ЮMoney",
    }.get((method_type or "").lower(), "Сохранённый способ оплаты")


def _get_payment_methods_text(
    card_title: str = "",
    is_checked: bool = True,
    sub: dict | None = None,
    expiry_str: str = "",
) -> str:
    """Show billing state without repeating obvious button instructions."""
    if not card_title:
        return (
            "<b>Автопродление</b>\n\n"
            "Не подключено. При оплате через ЮKassa оно включается автоматически. "
            "Telegram Stars и CryptoBot — разовые платежи."
        )

    active = bool(sub and sub.get("status") == "active")
    amount = int(sub.get("amount_rub") or 0) if sub else 0
    days = int(sub.get("days") or 30) if sub else 30
    if active and sub.get("ambiguous_key"):
        return (
            "<b>Автопродление</b>\n\n"
            f"Способ оплаты: <b>{escape(card_title)}</b>\n"
            "Нельзя однозначно выбрать подписку: возможно, их несколько. До уточнения новых списаний не будет."
        )

    status = "включено" if active else "выключено"
    lines = [
        f"Статус: <b>{status.capitalize()}</b>",
        f"Способ оплаты: <b>{escape(card_title)}</b>",
    ]
    if active:
        lines.append(f"Следующее продление: <b>{amount} ₽</b> за {days} дней.")
        if expiry_str:
            lines.append(f"Дата: <b>{expiry_str}</b>")
    else:
        lines.append("Новых списаний не будет.")
        if expiry_str:
            lines.append(f"Доступ действует до <b>{expiry_str}</b>.")
    return "<b>Автопродление</b>\n\n" + "\n".join(lines)


async def _load_autorenew_context(user_id: int, key_id: int) -> tuple[dict | None, str, str]:
    """Load (sub, card_title, expiry_str) for payment-method screens."""
    from database import get_auto_renew_subscription, get_user_keys

    sub = await get_auto_renew_subscription(user_id, key_id if key_id > 0 else None, include_legacy=True)
    if sub and sub.get("key_id") is None:
        sub["ambiguous_key"] = len(await get_user_keys(user_id)) != 1
    card_title = ""
    if sub and sub.get("payment_method_id"):
        card_title = (sub.get("payment_method_title") or "").strip()
        if card_title.lower() == "отвязана":
            card_title = ""
        if not card_title:
            card_title = _payment_method_label(sub.get("payment_method_type"))
    expiry_str = ""
    if key_id > 0:
        key = await get_key_by_id(key_id)
        expiry_ts = key.get("expiry", 0) if key and key.get("user_id") == user_id else 0
    else:
        keys = await get_user_keys(user_id)
        expiry_ts = max((key.get("expiry", 0) for key in keys), default=0)
    if expiry_ts:
        expiry_str = fmt_expiry_msk(expiry_ts)
    return sub, card_title, expiry_str


@router.callback_query(F.data.startswith("card_toggle_check:"))
async def cb_card_toggle_check(callback: CallbackQuery, bot: Bot):
    """Toggle checkbox selection for saved card."""
    await safe_answer(callback)
    parts = callback.data.split(":")
    key_id = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    was_checked = int(parts[2]) == 1 if len(parts) > 2 and parts[2].isdigit() else True
    new_checked = not was_checked

    user_id = callback.from_user.id
    sub, card_title, expiry_str = await _load_autorenew_context(user_id, key_id)

    text = _get_payment_methods_text(card_title=card_title, is_checked=new_checked, sub=sub, expiry_str=expiry_str)
    await send_or_edit(
        bot, callback, text,
        manage_payment_methods_kb(
            card_title=card_title, is_checked=new_checked, key_id=key_id,
            has_card=bool(sub and sub.get("payment_method_id")), autorenew_active=bool(sub and sub.get("status") == "active"),
        ),
        photo=AUTO_RENEWAL,
    )


@router.callback_query(F.data.startswith("autorenew_unbind_prompt:"))
async def cb_autorenew_unbind_prompt(callback: CallbackQuery, bot: Bot):
    """Confirm disabling auto-renew or removing an inactive saved payment method."""
    await safe_answer(callback)
    parts = callback.data.split(":")
    key_id = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    user_id = callback.from_user.id

    sub, card_title, expiry_str = await _load_autorenew_context(user_id, key_id)
    if not card_title:
        text = _get_payment_methods_text(sub=sub, expiry_str=expiry_str)
        kb = manage_payment_methods_kb(key_id=key_id, has_card=False)
        await send_or_edit(bot, callback, text, kb, photo=AUTO_RENEWAL)
        return

    autorenew_active = bool(sub and sub.get("status") == "active")
    if autorenew_active:
        title = "Отключить автопродление?"
        warning = "Новых списаний не будет. Сохранённый способ оплаты будет отвязан."
    else:
        title = "Удалить сохранённый способ оплаты?"
        warning = (
            "Автопродление уже выключено. После удаления этот способ нельзя будет "
            "использовать для будущих автоматических списаний."
        )
    if expiry_str:
        warning += f" VPN продолжит работать до <b>{expiry_str}</b>."
    text = f"<b>{title}</b>\n\n{warning}"
    await send_or_edit(
        bot, callback, text,
        autorenew_cancel_confirm_kb(key_id, remove_saved_method=not autorenew_active),
        photo=AUTO_RENEWAL,
    )


async def _run_billing_change_under_lease(user_id: int, operation):
    """Serialize card cancellation/resumption with recurring invoice creation."""
    import asyncio
    import secrets
    from database import try_acquire_delivery_lease, release_delivery_lease

    token = secrets.token_urlsafe(24)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 15
    while True:
        if await try_acquire_delivery_lease(user_id, token):
            break
        if loop.time() >= deadline:
            raise TimeoutError("another account operation is in progress")
        await asyncio.sleep(0.25)
    try:
        return await operation()
    finally:
        await release_delivery_lease(user_id, token)


@router.callback_query(F.data.startswith("autorenew_unbind_confirm:"))
async def cb_autorenew_unbind_confirm(callback: CallbackQuery, bot: Bot):
    """Unlink the saved payment method while preserving any paid access."""
    await safe_answer(callback)
    parts = callback.data.split(":")
    key_id = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    user_id = callback.from_user.id

    from database import unlink_auto_renew_payment_method
    from aiogram.types import InlineKeyboardMarkup

    async def unlink_saved_method():
        sub, _, _ = await _load_autorenew_context(user_id, key_id)
        result = await unlink_auto_renew_payment_method(
            user_id, key_id if key_id > 0 else None,
        )
        return {**result, "was_active_before": bool(sub and sub.get("status") == "active")}

    try:
        res = await _run_billing_change_under_lease(user_id, unlink_saved_method)
    except Exception:
        logger.exception("Cannot safely unlink recurring payment method for user %d", user_id)
        await send_or_edit(
            bot, callback,
            "Не удалось подтвердить изменение способа оплаты. "
            "Проверьте статус подписки и повторите попытку.",
            key_settings_kb(key_id) if key_id > 0 else back_to_menu(),
            photo=AUTO_RENEWAL,
        )
        return

    was_active = bool(res.pop("was_active_before", False))
    expiry_str = ""
    if res.get("expires_at"):
        expiry_str = fmt_date(res["expires_at"])

    keep_line = (
        f"Доступ сохранится до <b>{expiry_str}</b> — всё оплаченное работает."
        if expiry_str
        else "Активных оплаченных периодов не осталось."
    )

    if not res.get("unlinked"):
        text = "Для этой подписки сохранённый способ оплаты не найден. Проверьте настройки других подписок."
    else:
        title = "Автопродление отключено" if was_active else "Сохранённый способ оплаты удалён"
        text = (
            f"<b>{title}</b>\n\n"
            "Новых автоматических списаний не будет. Проверьте настройки других подписок.\n"
            f"{keep_line}\n\n"
            "Автопродление можно подключить снова при следующей оплате через ЮKassa."
        )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="← К ключу", callback_data=f"key_info:{key_id}")],
    ])
    await send_or_edit(bot, callback, text, kb, photo=AUTO_RENEWAL)


@router.callback_query(F.data.startswith("autorenew_enable:"))
async def cb_autorenew_enable(callback: CallbackQuery, bot: Bot):
    """Re-enable auto-renew using the previously saved payment method."""
    await safe_answer(callback)
    parts = callback.data.split(":")
    key_id = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    user_id = callback.from_user.id

    from database import resume_auto_renew
    from aiogram.types import InlineKeyboardMarkup

    try:
        reenabled = await _run_billing_change_under_lease(
            user_id,
            lambda: resume_auto_renew(user_id, key_id if key_id > 0 else None),
        )
    except Exception:
        logger.exception("Cannot safely resume recurring payment method for user %d", user_id)
        await send_or_edit(
            bot, callback,
            "Не удалось подтвердить включение автопродления. "
            "Возможна другая операция с подпиской. Повторите позже.",
            key_settings_kb(key_id) if key_id > 0 else back_to_menu(),
            photo=AUTO_RENEWAL,
        )
        return
    if reenabled:
        text = (
            "🔔 <b>Автопродление включено</b>\n\n"
            "Подписка продлится автоматически в конце оплаченного срока.\n"
            "Отключить автопродление можно в любой момент."
        )
    else:
        text = (
            "⚠️ <b>Не удалось включить автопродление</b>\n\n"
            "Способ оплаты недоступен. Выберите тариф: автопродление включится, если ЮKassa сохранит способ оплаты."
        )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="← К ключу", callback_data=f"key_info:{key_id}")],
    ])
    await send_or_edit(bot, callback, text, kb, photo=AUTO_RENEWAL)


@router.callback_query(F.data.startswith("autorenew_toggle:"))
async def cb_autorenew_toggle(callback: CallbackQuery, bot: Bot):
    """Backward compatibility for toggle callback."""
    await cb_autorenew_unbind_prompt(callback, bot)


@router.callback_query(F.data.startswith("manage_payment_methods"))
async def cb_manage_payment_methods(callback: CallbackQuery, bot: Bot):
    """Manage saved payment methods (only real data, no fake cards)."""
    await safe_answer(callback)
    user_id = callback.from_user.id
    parts = callback.data.split(":")
    key_id = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0

    sub, card_title, expiry_str = await _load_autorenew_context(user_id, key_id)

    text = _get_payment_methods_text(card_title=card_title, is_checked=True, sub=sub, expiry_str=expiry_str)
    await send_or_edit(
        bot, callback, text,
        manage_payment_methods_kb(
            card_title=card_title, is_checked=True, key_id=key_id,
            has_card=bool(sub and sub.get("payment_method_id")), autorenew_active=bool(sub and sub.get("status") == "active"),
        ),
        photo=AUTO_RENEWAL,
    )


@router.message(F.text.in_({"/cards", "/unsubscribe", "/cancel_subscription", "/payment_methods"}))
async def cmd_unsubscribe(message: Message, bot: Bot):
    """Direct command to manage auto-renew / saved card."""
    user_id = message.from_user.id

    sub, card_title, expiry_str = await _load_autorenew_context(user_id, 0)
    key_id = (sub.get("key_id") if sub else 0) or 0

    text = _get_payment_methods_text(card_title=card_title, is_checked=True, sub=sub, expiry_str=expiry_str)
    await send_with_photo(
        bot, message, text,
        manage_payment_methods_kb(
            card_title=card_title, is_checked=True, key_id=key_id,
            has_card=bool(card_title), autorenew_active=bool(sub and sub.get("status") == "active"),
        ),
        photo=AUTO_RENEWAL,
    )


# ---------------------------------------------------------------------------
# Legacy connection buttons now open the website connection page.
# ---------------------------------------------------------------------------

async def _open_connect_page(callback: CallbackQuery, key_id: int | None = None) -> None:
    user_id = callback.from_user.id
    if key_id is not None:
        key = await get_key_by_id(key_id)
        if not key or key.get("user_id") != user_id:
            await callback.answer("Подписка не найдена.", show_alert=True)
            return
    else:
        keys = await get_user_keys(user_id)
        active = [
            item for item in keys
            if int(item.get("expiry") or 0) > int(time.time()) and item.get("key")
        ]
        if len(active) > 1:
            await callback.answer("Выберите нужную подписку в разделе «Подписка».", show_alert=True)
            return
        key = active[0] if active else None
    subscription_url = str((key or {}).get("key") or "")
    if not subscription_url:
        await callback.answer("Подписка не найдена. Откройте раздел «Подписка».", show_alert=True)
        return
    try:
        from app_links import build_user_connect_page_url
        url = await build_user_connect_page_url(
            subscription_url, callback.from_user.first_name or "",
            user_id=user_id, key_id=int(key["id"]),
        )
    except Exception:
        logger.exception("Connection page could not be built for user %d", user_id)
        await callback.answer("Страница подключения временно недоступна. Напишите в поддержку.", show_alert=True)
        return
    # answerCallbackQuery.url is restricted by Telegram and rejects ordinary
    # external URLs with URL_INVALID. Open the HTTPS page through a normal URL
    # button in a follow-up message instead.
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            "Откройте страницу подключения:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Подключить VPN", url=url, style="primary")],
                *(
                    [[InlineKeyboardButton(text="TikTok на iPhone", callback_data=f"key_tiktok:{int(key['id'])}")]]
                    if key and int(key.get("expiry") or 0) > int(time.time()) else []
                ),
            ]),
        )


@router.callback_query(F.data == "connection_guide")
async def cb_open_connect_page(callback: CallbackQuery):
    await _open_connect_page(callback)


@router.callback_query(F.data.startswith("key_instructions:"))
async def cb_legacy_connect_button(callback: CallbackQuery):
    try:
        key_id = int(callback.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await callback.answer("Подписка не найдена.", show_alert=True)
        return
    await _open_connect_page(callback, key_id)


@router.callback_query(F.data.startswith("key_tiktok:"))
async def cb_tiktok_iphone_guide(callback: CallbackQuery, bot: Bot):
    """Show the optional iPhone TikTok setup guide for the owner's active key."""
    try:
        key_id = int(callback.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await callback.answer("Подписка не найдена.", show_alert=True)
        return

    key = await get_key_by_id(key_id)
    if not key or key["user_id"] != callback.from_user.id:
        await callback.answer("Подписка не найдена.", show_alert=True)
        return
    if int(key.get("expiry") or 0) <= int(time.time()):
        await callback.answer("Для этой инструкции нужна активная подписка.", show_alert=True)
        return

    await safe_answer(callback)
    text = (
        "📱 <b>TikTok на iPhone</b>\n\n"
        "Если TikTok недоступен или работает некорректно, выполните следующие шаги:\n\n"
        "<b>1.</b> ⚙️ Смените регион iPhone на США: откройте «Настройки» → «Основные» → «Язык и регион» → «Регион» и выберите США.\n\n"
        "<b>2.</b> 🗑️ Удалите TikTok с iPhone.\n\n"
        "<b>3.</b> 🔗 Включите ByMeVPN перед повторной установкой TikTok.\n\n"
        "<b>4.</b> 📥 Заново скачайте TikTok и войдите в свой аккаунт.\n\n"
        "⚠️ <i>Перед удалением приложения сохраните нужные черновики: они могут быть удалены вместе с TikTok.</i>"
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="← К подписке", callback_data=f"key_info:{key_id}")
    ]])
    await send_or_edit(bot, callback, text, keyboard, photo=IPHONE)


# ---------------------------------------------------------------------------
# Renew key → go to buy flow
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("key_renew:"))
async def cb_key_renew(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await safe_answer(callback)
    key_id = int(callback.data.split(":")[1])
    k = await get_key_by_id(key_id)

    if not k or k["user_id"] != callback.from_user.id:
        await safe_answer(callback, "Подписка не найдена.", alert=True)
        return

    # An expired historical key must not be renewed while a different active
    # subscription exists: the invoice would otherwise be paid before the
    # single-active-key provisioning guard rejects delivery.
    try:
        existing = await get_user_keys(callback.from_user.id)
    except Exception:
        await safe_answer(callback, "Не удалось проверить подписки. Повторите позже.", alert=True)
        return
    another_active = [
        key for key in existing
        if int(key.get("expiry") or 0) > int(time.time())
        and int(key.get("id") or 0) != key_id
    ]
    if another_active:
        await safe_answer(
            callback,
            "Другая подписка уже активна. Продлите действующую подписку, а не архивную.",
            alert=True,
        )
        return

    key_devices = k.get("limit_ip", 2)
    await state.update_data(renew_key_id=key_id, devices=key_devices)
    await state.set_state(BuyFlow.choosing_type)

    from handlers.buy import _tariff_intro
    renewal_text = _tariff_intro(key_devices, renewal=True)

    await send_with_photo(
        bot, callback,
        renewal_text,
        tariff_selection_kb(devices=key_devices),
        photo=RENEWAL,
    )


# ---------------------------------------------------------------------------
# Delete key — ask confirmation
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("key_delete:"))
async def cb_key_delete(callback: CallbackQuery, bot: Bot):
    await safe_answer(callback)
    key_id = int(callback.data.split(":")[1])
    k = await get_key_by_id(key_id)

    if not k or k["user_id"] != callback.from_user.id:
        await safe_answer(callback, "Подписка не найдена.", alert=True)
        return

    remark = escape(k.get("remark") or f"Ключ #{key_id}")
    active = int(k.get("expiry") or 0) > int(time.time())
    until = f" до <b>{fmt_date(k['expiry'])}</b>" if active else ""
    text = (
        f"<b>Удалить доступ «{remark}»?</b>\n\n"
        + (f"Подписка ещё активна{until}. " if active else "")
        + "Удаление сразу отключит VPN по этому ключу и не сохранит оставшийся срок.\n\n"
        "Если хотите только отменить будущие списания, отключите автопродление. "
        "Существующий доступ при этом сохранится."
    )
    await send_or_edit(bot, callback, text, confirm_delete_kb(key_id), photo=KEY)


# ---------------------------------------------------------------------------
# Delete key — confirmed
# ---------------------------------------------------------------------------

async def _report_unconfirmed_deletion(
    callback: CallbackQuery, user_id: int, key_id: int,
    stage: str, customer_text: str,
) -> None:
    """Persist a reconciliation incident without hiding the customer error."""
    from database import log_key_error
    logger.error("Unconfirmed deletion for user=%d key=%d stage=%s", user_id, key_id, stage)
    try:
        await log_key_error(
            user_id, "key_delete_reconciliation", "Manual verification required",
            {"key_id": key_id, "stage": stage},
        )
    except Exception:
        logger.exception("Could not record key %d reconciliation incident", key_id)
    from aiogram.types import InlineKeyboardMarkup
    from keyboards import support_url
    await callback.message.answer(
        customer_text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Написать в поддержку", url=support_url())],
            [InlineKeyboardButton(text="Подписка", callback_data="my_keys")],
        ]),
    )


@router.callback_query(F.data.startswith("key_delete_confirm:"))
async def cb_key_delete_confirm(callback: CallbackQuery, bot: Bot):
    await safe_answer(callback)
    key_id = int(callback.data.split(":")[1])
    k = await get_key_by_id(key_id)

    if not k or k["user_id"] != callback.from_user.id:
        await safe_answer(callback, "Подписка не найдена.", alert=True)
        return

    remark = escape(k.get("remark") or f"Ключ #{key_id}")
    user_id = callback.from_user.id

    async def _delete_under_account_lease():
        # Re-check ownership inside the same lease used by renewals and key
        # provisioning. Do not use a key loaded before the lease was taken.
        current = await get_key_by_id(key_id)
        if not current or current["user_id"] != user_id:
            await callback.message.answer("Ключ уже удалён или недоступен.")
            return

        # A partially completed three-day trial may have a persisted key while
        # trial_used is not yet committed. Never let deleting that key restore
        # eligibility for another free trial. This also covers old callback
        # buttons that remain in existing Telegram messages.
        if int(current.get("days") or 0) == 3:
            from database import has_trial_used, set_trial_used
            if not await has_trial_used(user_id):
                await set_trial_used(user_id)

        from database import has_recent_unsettled_checkout
        if await has_recent_unsettled_checkout(user_id):
            await callback.message.answer(
                "Удаление подписки пока недоступно: недавний платёж "
                "ещё может завершиться. Проверьте его статус и повторите позже."
            )
            return

        # The bot currently uses one 3x-ui client per Telegram user. Removing
        # one saved key must not delete that shared server client while other key
        # records remain.
        existing_keys = await get_user_keys(user_id)
        other_keys = [item for item in existing_keys if item.get("id") != key_id]

        # Stop billing first. A remote timeout may happen after a partial deletion;
        # restarting charges without verifying remaining access is unsafe.
        from database import get_auto_renew_subscription, cancel_auto_renew, resume_auto_renew
        auto_renew = await get_auto_renew_subscription(user_id, key_id)
        renew_was_active = bool(auto_renew and auto_renew.get("status") == "active")
        if renew_was_active:
            cancelled = await cancel_auto_renew(user_id, key_id)
            if not cancelled.get("cancelled"):
                await callback.message.answer(
                    "⚠️ Не удалось отключить автопродление. Ключ не удалён; попробуйте ещё раз или напишите в поддержку."
                )
                return

        if not other_keys:
            ok = await delete_xui_user(user_id)
            if not ok:
                await _report_unconfirmed_deletion(
                    callback, user_id, key_id, "panel_unverified",
                    "Удаление на всех VPN-серверах пока не подтверждено. "
                    "Автопродление не будет включено автоматически. "
                    "Напишите в поддержку для проверки. Повторно оплачивать не нужно.",
                )
                return

        try:
            deleted = await delete_key_by_id(key_id)
        except Exception:
            # The remote user may already be gone. Never reactivate billing or
            # let a database outage hide this partially completed deletion.
            logger.exception("Key %d removal failed after remote reconciliation", key_id)
            deleted = False
        if not deleted:
            if other_keys and renew_was_active:
                # No remote client was touched; restoring billing is safe only here.
                await resume_auto_renew(user_id, key_id)
            if not other_keys:
                await _report_unconfirmed_deletion(
                    callback, user_id, key_id, "database_after_panel",
                    "VPN-доступ на серверах удалён, но запись в боте осталась. "
                    "Автопродление не возобновлено. Не оплачивайте повторно. "
                    "Напишите в поддержку, чтобы завершить операцию.",
                )
            else:
                logger.error("Could not delete key row %d for user %d", key_id, user_id)
                await callback.message.answer(
                    "Не удалось обновить подписку. Попробуйте ещё раз или напишите в поддержку."
                )
            return

        logger.info("Key %d deleted by user %d (other_keys=%d)", key_id, user_id, len(other_keys))

        keys = await get_user_keys(user_id)
        if not keys:
            await send_with_photo(
                bot, callback,
                f"Ключ «{remark}» удалён. Подключение по нему отключено.",
                back_to_menu(),
                photo=KEY,
            )
        elif len(keys) == 1:
            text, keyboard = await _key_info_content(user_id, keys[0])
            await send_or_edit(bot, callback, f"Ключ «{remark}» удалён.\n\n{text}", keyboard, photo=KEY)
        else:
            text = (
                f"Ключ «{remark}» удалён.\n\n"
                "Остальные подписки и подключения работают как прежде. Выберите нужную подписку ниже."
            )
            now = int(time.time())
            active = [key for key in keys if int(key.get("expiry") or 0) > now]
            expired = [key for key in keys if int(key.get("expiry") or 0) <= now]
            if not active and expired:
                await send_with_photo(bot, callback, "<b>История подписок</b>", key_history_kb(expired), photo=KEY)
            else:
                await send_with_photo(bot, callback, text, my_keys_list_kb(active, has_history=bool(expired)), photo=KEY)

    try:
        await _run_billing_change_under_lease(user_id, _delete_under_account_lease)
    except Exception:
        logger.exception("Could not safely serialize key deletion for user %d", user_id)
        await callback.message.answer(
            "Подписка занята другой операцией или временно недоступна. "
            "Удаление не подтверждено — проверьте состояние подписки и повторите позже."
        )

# ---------------------------------------------------------------------------
# Referral bonus activation
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("ref_bonus_activate:"))
async def cb_ref_bonus_activate(callback: CallbackQuery, bot: Bot, state: FSMContext):
    referrer_id = callback.from_user.id
    from constants import REFERRAL_FIRST_PAYMENT_BONUS_DAYS

    # Parse the referred_id this bonus is tied to
    try:
        referred_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        await safe_answer(callback, "Неверный формат бонуса.", alert=True)
        return

    from database import (
        get_referrer, has_referral_payment_reward, try_claim_ref_bonus,
        release_ref_bonus_claim,
    )
    if await get_referrer(referred_id) != referrer_id or not await has_referral_payment_reward(referrer_id, referred_id):
        await safe_answer(callback, "Бонус не найден.", alert=True)
        return

    # Reserve the claim so a duplicate tap cannot extend twice. If delivery
    # fails, release it so the customer can retry after the issue is fixed.
    claimed = await try_claim_ref_bonus(referrer_id, referred_id)
    if not claimed:
        await safe_answer(callback, "Этот бонус уже был активирован.", alert=True)
        return
    await state.clear()
    try:
        from subscription import deliver_key
        from constants import DEFAULT_DEVICE_LIMIT
        user_keys = await get_user_keys(referrer_id)
        active_key = max(user_keys, key=lambda item: item.get("expiry", 0)) if user_keys else None
        devices = active_key.get("limit_ip", DEFAULT_DEVICE_LIMIT) if active_key else DEFAULT_DEVICE_LIMIT

        success = await deliver_key(
            bot=bot,
            user_id=referrer_id,
            chat_id=referrer_id,
            config_name=f"ByMeVPN_{referrer_id}",
            days=REFERRAL_FIRST_PAYMENT_BONUS_DAYS,
            limit_ip=devices,
            is_paid=False,
            amount=0,
            method="ref_bonus",
            payload=f"ref_bonus_{referrer_id}_{referred_id}",
            extend_existing=True,
        )
    except Exception:
        logger.exception("Failed to deliver referral bonus for referrer %d", referrer_id)
        success = False

    if not success:
        await release_ref_bonus_claim(referrer_id, referred_id)
        await safe_answer(callback, "Не получилось начислить бонус. Попробуйте позже или напишите в поддержку.", alert=True)
        return
    await safe_answer(callback, f"Готово: начислено +{REFERRAL_FIRST_PAYMENT_BONUS_DAYS} дней.", alert=True)
