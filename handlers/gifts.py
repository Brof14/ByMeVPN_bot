"""Telegram bot gift purchase and redemption flow.

Uses the existing gift-order schema and YooKassa webhook contract. Gift
purchases are one-time payments; recipients redeem codes in this bot without
opening the unfinished Mini App.
"""
from __future__ import annotations

import hashlib
import logging
import os
import time
from html import escape

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from bot_style import themed_button as InlineKeyboardButton
from bot_assets import KEY, PAYMENT, REFERRALS
from constants import get_price_for_months
from states import GiftFlow
from subscription import deliver_key
from database import get_user_keys
from utils import safe_answer, send_with_photo

logger = logging.getLogger(__name__)
router = Router()

GIFT_MONTHS = (1, 3, 6, 12)
GIFT_DEVICES = 2


def _period_label(months: int) -> str:
    return {1: "1 месяц", 3: "3 месяца", 6: "6 месяцев", 12: "12 месяцев"}[months]


def _gift_hub_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Подарить VPN", callback_data="gift_buy")],
        [InlineKeyboardButton(text="Активировать код", callback_data="gift_redeem")],
        [InlineKeyboardButton(text="Мои подарки", callback_data="gift_my_orders")],
        [InlineKeyboardButton(text="← Назад", callback_data="free_vpn")],
    ])


@router.callback_query(F.data == "gift_hub")
async def cb_gift_hub(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await safe_answer(callback)
    await state.clear()
    text = (
        "<b>Подарки ByMeVPN</b>\n\n"
        "Подарите близкому VPN на 1, 3, 6 или 12 месяцев. Получатель активирует код "
        "в этом боте — доступ появится на его аккаунте.\n\n"
        "<blockquote>Подарок оплачивается один раз. Автопродление не включается. "
        "Код отправляется покупателю после подтверждения оплаты.</blockquote>"
    )
    await send_with_photo(bot, callback, text, _gift_hub_keyboard(), photo=REFERRALS)


@router.callback_query(F.data == "gift_buy")
async def cb_gift_buy(callback: CallbackQuery, bot: Bot):
    await safe_answer(callback)
    if os.getenv("MOBILE_V2_WEBHOOK_GUARD_ENABLED") != "1":
        text = (
            "<b>Покупка подарков временно недоступна</b>\n\n"
            "Попробуйте позже или обратитесь в поддержку."
        )
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Написать в поддержку", url="https://t.me/ByMeVPNSupportBot")],
            [InlineKeyboardButton(text="← К подаркам", callback_data="gift_hub")],
        ])
        await send_with_photo(bot, callback, text, keyboard, photo=REFERRALS)
        return

    rows = []
    for months in GIFT_MONTHS:
        price, days = get_price_for_months(months, GIFT_DEVICES)
        rows.append([
            InlineKeyboardButton(
                text=f"{_period_label(months)} · {price} ₽",
                callback_data=f"gift_period:{months}",
            )
        ])
    rows.append([InlineKeyboardButton(text="← К подаркам", callback_data="gift_hub")])
    text = (
        "<b>Выберите срок подарка</b>\n\n"
        "Все подарки включают лимит до 2 устройств. Стоимость совпадает с действующим "
        "тарифом на выбранный срок. Оплата — через ЮKassa, без автопродления."
    )
    await send_with_photo(bot, callback, text, InlineKeyboardMarkup(inline_keyboard=rows), photo=PAYMENT)


@router.callback_query(F.data.startswith("gift_period:"))
async def cb_gift_period(callback: CallbackQuery, bot: Bot, state: FSMContext):
    try:
        months = int((callback.data or "").split(":", 1)[1])
    except (TypeError, ValueError):
        months = 0
    if months not in GIFT_MONTHS:
        await safe_answer(callback, "Выберите срок из списка.", alert=True)
        return
    await safe_answer(callback)

    price, days = get_price_for_months(months, GIFT_DEVICES)
    await state.update_data(
        gift_months=months,
        gift_payment_url=None,
        gift_code=None,
        gift_created_at=None,
    )
    text = (
        "<b>Подтверждение подарка</b>\n\n"
        "<blockquote>"
        f"Срок: <b>{_period_label(months)}</b>\n"
        f"Доступ: <b>{days} дней</b>\n"
        f"Устройства: <b>до {GIFT_DEVICES}</b>\n"
        f"К оплате: <b>{price} ₽</b>"
        "</blockquote>\n\n"
        "Это разовая оплата. Подарок не продлевается автоматически. После подтверждения "
        "платежа бот пришлёт вам код для передачи получателю."
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"Оплатить {price} ₽", callback_data=f"gift_pay:{months}", style="primary")],
        [InlineKeyboardButton(text="← Выбрать другой срок", callback_data="gift_buy")],
        [InlineKeyboardButton(text="← К подаркам", callback_data="gift_hub")],
    ])
    await send_with_photo(bot, callback, text, keyboard, photo=PAYMENT)


async def _show_gift_payment(callback: CallbackQuery, bot: Bot, months: int, payment_url: str):
    price, days = get_price_for_months(months, GIFT_DEVICES)
    text = (
        "<b>Оплата подарка</b>\n\n"
        f"Подарок: <b>{_period_label(months)}</b> · {days} дней · до {GIFT_DEVICES} устройств.\n"
        f"К оплате: <b>{price} ₽</b> через ЮKassa. Автопродление не включается.\n\n"
        "<blockquote>После подтверждения оплаты бот отправит код в этот чат. "
        "Перешлите его получателю — активировать код можно в разделе «Подарки».</blockquote>"
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Перейти к оплате", url=payment_url, style="primary")],
        [InlineKeyboardButton(text="Мои подарки", callback_data="gift_my_orders")],
        [InlineKeyboardButton(text="← К подаркам", callback_data="gift_hub")],
    ])
    await send_with_photo(bot, callback, text, keyboard, photo=PAYMENT)


@router.callback_query(F.data.startswith("gift_pay:"))
async def cb_gift_pay(callback: CallbackQuery, bot: Bot, state: FSMContext):
    try:
        months = int((callback.data or "").split(":", 1)[1])
    except (TypeError, ValueError):
        months = 0
    if months not in GIFT_MONTHS:
        await safe_answer(callback, "Неизвестный срок подарка.", alert=True)
        return
    await safe_answer(callback)
    if os.getenv("MOBILE_V2_WEBHOOK_GUARD_ENABLED") != "1":
        await send_with_photo(
            bot, callback,
            "<b>Покупка подарков временно недоступна</b>\n\nПопробуйте позже.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="← К подаркам", callback_data="gift_hub")],
            ]),
            photo=REFERRALS,
        )
        return

    data = await state.get_data()
    created_at = int(data.get("gift_created_at") or 0)
    existing_url = str(data.get("gift_payment_url") or "")
    if (
        int(data.get("gift_months") or 0) == months
        and existing_url.startswith("https://")
        and int(time.time()) - created_at < 24 * 60 * 60
    ):
        await _show_gift_payment(callback, bot, months, existing_url)
        return

    price, days = get_price_for_months(months, GIFT_DEVICES)
    user_id = callback.from_user.id
    from miniapp_gifts import attach_gift_invoice, create_gift_order, new_gift_code
    from payments import create_yookassa_payment

    code = new_gift_code()
    period = f"{months}m"
    try:
        await create_gift_order(
            user_id=user_id,
            plan_code=period,
            months=months,
            days=days,
            devices=GIFT_DEVICES,
            amount_rub=price,
            code=code,
            design="largo",
            message="",
        )
        stable_key = hashlib.sha256(
            f"bymevpn-telegram-gift:{user_id}:{code}".encode()
        ).hexdigest()
        created = await create_yookassa_payment(
            amount_rub=price,
            description=f"ByMeVPN — подарок {days} дней",
            user_id=user_id,
            days=days,
            devices=GIFT_DEVICES,
            months=months,
            extra_metadata={
                "app_payment": "1",
                "purpose": "gift",
                "gift_code": code,
                "gift_days": str(days),
                "gift_devices": str(GIFT_DEVICES),
                "plan_code": f"{period}_d{GIFT_DEVICES}",
            },
            idempotency_key=stable_key,
            return_payment_details=True,
            save_payment_method=False,
        )
        if (
            not isinstance(created, dict)
            or not created.get("payment_url")
            or not created.get("payment_id")
        ):
            raise RuntimeError("YooKassa did not return a gift payment URL and invoice ID")
        await attach_gift_invoice(code, str(created["payment_id"]))
    except Exception:
        logger.exception("Could not create ByMeVPN gift payment for user %s", user_id)
        await send_with_photo(
            bot, callback,
            "<b>Не удалось создать оплату</b>\n\nПлатёж не создан. Попробуйте ещё раз или обратитесь в поддержку.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Повторить", callback_data=f"gift_pay:{months}")],
                [InlineKeyboardButton(text="← К подаркам", callback_data="gift_hub")],
            ]),
            photo=PAYMENT,
        )
        return

    payment_url = str(created["payment_url"])
    await state.update_data(
        gift_months=months,
        gift_payment_url=payment_url,
        gift_code=code,
        gift_created_at=int(time.time()),
    )
    await _show_gift_payment(callback, bot, months, payment_url)


@router.callback_query(F.data == "gift_my_orders")
async def cb_gift_my_orders(callback: CallbackQuery, bot: Bot):
    await safe_answer(callback)
    from miniapp_gifts import list_gift_orders

    orders = await list_gift_orders(callback.from_user.id)
    if not orders:
        text = "<b>Мои подарки</b>\n\nВы ещё не оформляли подарки."
    else:
        status_labels = {
            "pending": "Ожидает оплаты",
            "paid": "Готов к передаче",
            "redeemed": "Уже активирован",
            "cancelled": "Отменён",
            "failed": "Не оплачен",
        }
        lines = ["<b>Мои подарки</b>"]
        for item in orders[:8]:
            status = str(item.get("status") or "").lower()
            label = status_labels.get(status, "Статус уточняется")
            days = int(item.get("days") or 0)
            lines.append(
                f"\n<blockquote><b>{_period_label(int(item.get('months') or 1) if int(item.get('months') or 1) in GIFT_MONTHS else 1)}</b> · {days} дней\n"
                f"{label}"
                + (
                    f"\nКод: <code>{escape(str(item['code']))}</code> — передайте получателю."
                    if status == "paid" and item.get("code") else ""
                )
                + "</blockquote>"
            )
        text = "\n".join(lines)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Подарить VPN", callback_data="gift_buy")],
        [InlineKeyboardButton(text="← К подаркам", callback_data="gift_hub")],
    ])
    await send_with_photo(bot, callback, text, keyboard, photo=REFERRALS)


@router.callback_query(F.data == "gift_redeem")
async def cb_gift_redeem(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await safe_answer(callback)
    await state.set_state(GiftFlow.redeem_code)
    text = (
        "<b>Активировать подарок</b>\n\n"
        "Отправьте код подарка сообщением. Он состоит из 10 символов и может содержать дефис.\n\n"
        "Активировать подарок может только получатель — аккаунт, который его купил, использовать код не сможет."
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Отмена", callback_data="gift_hub")],
    ])
    await send_with_photo(bot, callback, text, keyboard, photo=KEY)


@router.message(GiftFlow.redeem_code)
async def msg_gift_redeem(message: Message, bot: Bot, state: FSMContext):
    from miniapp_gifts import (
        get_gift_by_code, mark_gift_redeemed, normalize_gift_code, release_gift_claim,
    )

    code = normalize_gift_code(message.text)
    if not code:
        await message.answer("Код не распознан. Проверьте его и отправьте ещё раз.")
        return
    user_id = message.from_user.id
    gift = await get_gift_by_code(code)
    if not gift:
        await message.answer("Подарочный код не найден. Проверьте символы и попробуйте ещё раз.")
        return
    status = str(gift.get("status") or "").lower()
    if status == "pending":
        await message.answer("Оплата подарка ещё не подтверждена. Попробуйте позже.")
        return
    if int(gift.get("buyer_user_id") or 0) == user_id:
        await state.clear()
        await message.answer("Нельзя активировать подарок, который вы купили сами.")
        return
    if status == "redeemed" and int(gift.get("redeemed_by") or 0) != user_id:
        await state.clear()
        await message.answer("Этот подарок уже активирован другим пользователем.")
        return
    if status not in {"paid", "redeemed"}:
        await state.clear()
        await message.answer("Этот код нельзя активировать. Если вы считаете, что это ошибка, обратитесь в поддержку.")
        return

    claimed_now = False
    if status == "paid":
        claimed_now = await mark_gift_redeemed(code, user_id)
        if not claimed_now:
            gift = await get_gift_by_code(code)
            if (
                not gift
                or str(gift.get("status") or "").lower() != "redeemed"
                or int(gift.get("redeemed_by") or 0) != user_id
            ):
                await state.clear()
                await message.answer("Подарок уже активирован или недоступен.")
                return

    keys = await get_user_keys(user_id)
    now = int(time.time())
    active_keys = [key for key in keys if int(key.get("expiry") or 0) > now]
    if len(active_keys) > 1:
        if claimed_now:
            await release_gift_claim(code)
        await state.clear()
        await message.answer(
            "Не удалось безопасно определить действующую подписку. Напишите в поддержку — "
            "подарок останется доступен и не будет потерян."
        )
        return

    # deliver_key extends the latest key within its seven-day grace window.
    # Preserve that key's purchased allowance so a 2-device gift cannot
    # downgrade an existing 5/10-device subscription.
    extendable_keys = sorted(
        [key for key in keys if int(key.get("expiry") or 0) > now - 7 * 86400],
        key=lambda key: int(key.get("expiry") or 0),
        reverse=True,
    )
    device_limit = max(
        int(gift.get("devices") or GIFT_DEVICES),
        int(extendable_keys[0].get("limit_ip") or GIFT_DEVICES) if extendable_keys else GIFT_DEVICES,
    )
    if not extendable_keys:
        try:
            from xui_client import get_xui_client_details
            panel_client = await get_xui_client_details(user_id)
            if panel_client:
                panel_limit = int(panel_client.get("limit_hwid") or panel_client.get("limit_ip") or 0)
                device_limit = max(device_limit, panel_limit)
        except Exception:
            logger.exception("Could not verify legacy device allowance before gift redemption for user %s", user_id)
            if claimed_now:
                await release_gift_claim(code)
            await state.clear()
            await message.answer(
                "Не удалось проверить текущий лимит устройств. Подарок не потерян — "
                "попробуйте позже или обратитесь в поддержку."
            )
            return
    try:
        delivered = await deliver_key(
            bot=bot,
            user_id=user_id,
            chat_id=message.chat.id,
            config_name=f"ByMeVPN_{user_id}",
            days=int(gift["days"]),
            limit_ip=device_limit,
            is_paid=True,
            amount=0,
            currency="RUB",
            method="gift",
            payload=f"gift:{code}",
            extend_existing=True,
            skip_referral_bonus=True,
            delivery_target=message,
        )
    except Exception:
        logger.exception("Gift redemption provisioning failed for user %s", user_id)
        delivered = False
    if not delivered:
        if claimed_now:
            await release_gift_claim(code)
        await state.clear()
        await message.answer(
            "Не удалось активировать подарок сейчас. Код сохранён — попробуйте позже или напишите в поддержку."
        )
        return

    await state.clear()
