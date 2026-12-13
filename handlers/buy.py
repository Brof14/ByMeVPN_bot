"""
VPN purchase flow:
  buy_vpn → select type → select period → payment method → invoice/link
"""
import asyncio
import time
import logging
import hashlib
import json
import weakref

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    LabeledPrice,
    PreCheckoutQuery,
    Message,
    InlineKeyboardMarkup,
)

from constants import (
    PRICE_CONFIG, PERIOD_LABELS, TRIAL_DAYS,
    VALID_DEVICE_LIMITS, DEFAULT_DEVICE_LIMIT, DEVICE_CONFIG,
    get_price_for_months, get_monthly_display, validate_device_limit,
)
from config import PRICE_1_MONTH, DAYS_1M
from states import BuyFlow, PromoFlow
from keyboards import (
    tariff_selection_kb, payment_kb, checkout_device_kb,
    payment_provider_kb, support_url,
)
from payments import create_yookassa_payment, create_crypto_payment, crypto_invoice_payload, record_fulfilled_promo
from subscription import deliver_key
from database import (
    ensure_user,
    record_payment_idempotent, update_payment_status,
    validate_promo_code, has_user_used_promo,
)
from utils import send_with_photo, send_or_edit, safe_answer
from bot_assets import PLANS, RENEWAL, PAYMENT, PROMO_CODE
from bot_style import themed_button as InlineKeyboardButton

logger = logging.getLogger(__name__)
router = Router()

# Serialize duplicate Telegram Stars updates for the same charge within this process.
_stars_payment_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


async def _block_unresolved_access_payment(callback: CallbackQuery) -> bool:
    """Prevent checkout when paid access is unresolved or legacy keys conflict."""
    from database import get_user_keys
    try:
        keys = await get_user_keys(callback.from_user.id)
        if sum(int(key.get("expiry") or 0) > int(time.time()) for key in keys) > 1:
            await callback.message.answer(
                "<b>Подписка требует проверки</b>\n\n"
                "Обнаружены повторяющиеся записи действующего доступа. "
                "Не оплачивайте повторно: поддержка проверит оплаченный срок.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="Поддержка", url=support_url("subscription")),
                ]]),
            )
            return True
    except Exception:
        logger.exception("Cannot verify single-active-subscription safety before checkout")
        await callback.message.answer(
            "Не удалось безопасно проверить подписку. Повторите попытку позже.",
        )
        return True
    from billing_incidents import has_unresolved_access_delivery
    try:
        unresolved = await has_unresolved_access_delivery(callback.from_user.id)
    except Exception as exc:
        logger.warning("Could not verify pending delivery for user %d (%s)", callback.from_user.id, type(exc).__name__)
        unresolved = True
    if not unresolved:
        return False
    await callback.message.answer(
        "<b>Предыдущая оплата проверяется</b>\n\nПовторно платить не нужно. Мы проверим выдачу доступа; по срочным вопросам напишите в поддержку.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Поддержка", url=support_url("payment"))
        ]]),
    )
    return True


def _promo_purchase_keyboard(months: int | None = None, devices: int = DEFAULT_DEVICE_LIMIT) -> InlineKeyboardMarkup:
    """Return to the already chosen plan, or let the customer choose another."""
    rows = []
    if months in (1, 3, 6, 12):
        rows.append([InlineKeyboardButton(
            text="Проверить заказ", callback_data=f"tariff_{months}_{validate_device_limit(devices)}",
        )])
    rows.append([InlineKeyboardButton(text="Другой тариф", callback_data="buy_vpn")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _tariff_intro(devices: int, *, renewal: bool = False, promo_binding: int | None = None) -> str:
    """Show only what a customer needs before choosing a plan."""
    title = "Продление подписки" if renewal else "Тарифы ByMeVPN"
    instruction = (
        f"Выберите срок. Лимит до {devices} устройств сохранится."
        if renewal else
        "Выберите срок подписки. Цена указана для 2 устройств. "
        "Лимит можно изменить перед оплатой."
    )
    text = f"<b>{title}</b>\n\n{instruction}"
    if promo_binding in (1, 3, 6, 12):
        term = str(promo_binding)
        text += f"\n\nПромокод: тариф {term} мес."
    return text


def _checkout_summary_text(data: dict) -> str:
    """A compact order summary; provider details belong on the next screen."""
    months = int(data["months"])
    devices = int(data["devices"])
    price_rub = int(data["price_rub"])
    term = "1 месяц" if months == 1 else f"{months} месяца" if months in (2, 3, 4) else f"{months} месяцев"
    actual_days = int(data.get("days") or get_price_for_months(months, devices)[1])
    standard_days = get_price_for_months(months, devices)[1]
    if actual_days != standard_days:
        term += f" · {actual_days} дней с промокодом"
    lines = [
        "<b>Ваш заказ</b>",
        "",
        f"Срок подписки: <b>{term}</b>",
        f"Трафик: без ограничений",
        f"Устройств: <b>до {devices}</b>",
        f"Итого: <b>{price_rub} ₽</b>",
    ]
    original = int(data.get("original_price") or price_rub)
    if original > price_rub:
        lines.append(f"Без промокода: <s>{original} ₽</s>")
    if data.get("promo_mismatch"):
        lines.append("Промокод для другого срока не применён.")
    lines.extend(["", "Выберите способ оплаты ниже."])
    return "\n".join(lines)


def _payment_method_text(data: dict) -> str:
    """Show the order total and recurring terms in short, separated blocks."""
    months = int(data["months"])
    devices = int(data["devices"])
    price_rub = int(data["price_rub"])
    recurring_price, recurring_days = get_price_for_months(months, devices)
    term = "1 месяц" if months == 1 else f"{months} месяца" if months in (2, 3, 4) else f"{months} месяцев"
    actual_days = int(data.get("days") or recurring_days)
    lines = [
        "<b>Ваш заказ</b>",
        "",
        f"Срок подписки: <b>{actual_days} дней</b>",
        f"Устройств: <b>до {devices}</b>",
        "Трафик: без ограничений",
        f"К оплате: <b>{price_rub} ₽</b>",
        "",
        (
            f"ЮKassa — автоматическое списание {recurring_price} ₽ каждые {recurring_days} дней. "
            "Отключить автопродление можно в настройках подписки."
            if data.get("yookassa_recurring", True)
            else "ЮKassa: разовый платёж, без автопродления."
        ),
        "Telegram Stars и CryptoBot — разовая оплата без автопродления.",
        "",
        "<b>Способы оплаты</b>",
        "",
        "Оплачивая заказ, вы принимаете "
        "Оплачивая заказ, вы принимаете "
        "<a href='https://telegra.ph/Publichnaya-oferta-na-okazanie-uslug-ByMeVPN-10-25'>публичную оферту</a> "
        "и <a href='https://telegra.ph/Politika-v-otnoshenii-obrabotki-personalnyh-dannyh-ByMeVPN-10-25'>политику конфиденциальности</a>. "
        "При оплате через ЮKassa также действуют "
        "<a href='https://telegra.ph/Soglashenie-ob-avtomaticheskom-prodlenii-podpiski-ByMeVPN-10-25'>условия автоматического продления</a>.",
    ]
    original = int(data.get("original_price") or price_rub)
    if original > price_rub:
        lines.insert(6, f"Без промокода: <s>{original} ₽</s>")
    return "\n".join(lines)


def _checkout_confirmation_text(data: dict) -> str:
    """Concise checkout copy with full future billing and legal disclosures."""
    months = int(data["months"])
    devices = int(data["devices"])
    price_rub = int(data["price_rub"])
    term = "1 месяц" if months == 1 else f"{months} месяца" if months in (2, 3, 4) else f"{months} месяцев"
    recurring_price, recurring_days = get_price_for_months(months, devices)
    actual_days = int(data.get("days") or recurring_days)
    if actual_days != recurring_days:
        # A free-days promotion must be visible in the checkout summary.
        term += f" ({actual_days} дней с промокодом)"
    lines = [
        "<b>Ваш заказ</b>",
        "",
        "<blockquote>",
        f"Срок: <b>{term}</b>",
        f"Устройства: <b>{devices}</b>",
        f"К оплате: <b>{price_rub} ₽</b>",
        "</blockquote>",
    ]
    original = int(data.get("original_price") or price_rub)
    if original > price_rub:
        lines.append(f"Без промокода: <s>{original} ₽</s>")
    if data.get("promo_mismatch"):
        lines.append("Промокод для другого срока не применён.")
    lines.extend([
        "",
        "<blockquote>При оплате через ЮKassa включается автопродление: "
        f"<b>{recurring_price} ₽ каждые {recurring_days} дней</b> "
        "после окончания оплаченного срока. Отключить его можно в настройках подписки.</blockquote>",
        "<blockquote>Telegram Stars и CryptoBot — без автопродления.</blockquote>",
        "",
        "Перед оплатой ознакомьтесь с "
        "<a href='https://telegra.ph/Publichnaya-oferta-na-okazanie-uslug-ByMeVPN-10-25'>оферту</a> "
        "и <a href='https://telegra.ph/Soglashenie-ob-avtomaticheskom-prodlenii-podpiski-ByMeVPN-10-25'>условия автопродления</a> "
        "(для ЮKassa). "
        "<a href='https://telegra.ph/Politika-v-otnoshenii-obrabotki-personalnyh-dannyh-ByMeVPN-10-25'>Политика конфиденциальности</a>.",
        "",
        "<b>Выберите способ оплаты:</b>",
    ])
    return "\n".join(lines)


async def _show_checkout(
    bot: Bot, callback: CallbackQuery, state: FSMContext, data: dict | None = None,
) -> None:
    """Render the complete order and direct payment choices on one screen."""
    if data is None:
        data = await state.get_data()
    params = await _get_checkout_params(state, callback.from_user.id)
    if not params:
        await _ask_tariff_again(bot, callback)
        return
    cache_key = _provider_link_cache_key(params)
    now = int(time.time())
    cached = data.get("provider_links") or {}
    if (
        cached
        and data.get("provider_links_cache_key") == cache_key
        and int(data.get("provider_links_expires_at") or 0) > now
    ):
        links = {str(key): str(value) for key, value in cached.items() if value}
        recurring = bool(data.get("provider_yookassa_recurring", True))
        unavailable = []
    else:
        provider_params = {**params}
        links, recurring, unavailable = await _prepare_provider_payment_links(
            bot, callback.from_user.id, provider_params,
        )
        if links:
            await state.update_data(
                provider_links=links,
                provider_links_cache_key=cache_key,
                provider_links_expires_at=now + 50 * 60,
                provider_yookassa_recurring=recurring,
            )
    view = {**data, **params, "yookassa_recurring": recurring}
    notice = ""
    if unavailable:
        notice = "\n\nВременно недоступно: " + ", ".join(unavailable) + "."
    if not links:
        notice = "\n\nНе удалось подготовить оплату. Попробуйте ещё раз позже."
    await send_with_photo(
        bot, callback,
        _payment_method_text(view) + notice,
        payment_provider_kb(
            int(params["price_rub"]), links,
            months=int(params["months"]), devices=int(params["devices"]),
        ),
        photo=PAYMENT,
    )
    from database import log_analytics_event
    for provider in links:
        await log_analytics_event(
            callback.from_user.id, "payment_link_prepared",
            tariff=f"{params['months']}m", devices=params["devices"],
            amount=params["price_rub"], payment_provider=provider,
        )


# ---------------------------------------------------------------------------
# Checkout options
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "promo_enter")
async def cb_enter_promo(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await safe_answer(callback)
    data = await state.get_data()
    months = data.get("months")
    devices = validate_device_limit(data.get("devices", DEFAULT_DEVICE_LIMIT))
    back = f"tariff_{months}_{devices}" if months in (1, 3, 6, 12) else "buy_vpn"
    await state.set_state(PromoFlow.waiting_code)
    await send_with_photo(
        bot, callback,
        "<b>Промокод</b>\n\nОтправьте код следующим сообщением.",
        InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="← К оплате" if months in (1, 3, 6, 12) else "← К тарифам",
                callback_data=back,
            ),
        ]]),
        photo=PROMO_CODE,
    )


# ---------------------------------------------------------------------------
# Step 1: Choose plan type & devices
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "buy_vpn")
async def cb_buy_vpn(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await safe_answer(callback)
    if await _block_unresolved_access_payment(callback):
        return
    await state.set_state(BuyFlow.choosing_period)
    
    # Check if user has active promo code
    data = await state.get_data()
    promo_discount = data.get("promo_discount", 0)
    promo_binding = (data.get("promo_info") or {}).get("tariff_binding")
    renew_key_id = data.get("renew_key_id")
    # New purchases always start with the standard two-device tariff. A renewal
    # keeps the allowance already attached to the subscription being renewed.
    devices = (
        validate_device_limit(data.get("devices", DEFAULT_DEVICE_LIMIT))
        if renew_key_id else DEFAULT_DEVICE_LIMIT
    )
    await state.update_data(devices=devices)
    from database import log_analytics_event
    await log_analytics_event(callback.from_user.id, "tariffs_viewed", devices=devices)
    
    text = _tariff_intro(devices, renewal=bool(renew_key_id), promo_binding=promo_binding)
    await send_with_photo(
        bot, callback,
        text,
        tariff_selection_kb(devices=devices, discount_percent=promo_discount, promo_tariff_months=promo_binding),
        photo=RENEWAL if renew_key_id else PLANS,
    )


@router.callback_query(F.data.startswith("devtier_"))
async def cb_select_devtier(callback: CallbackQuery, bot: Bot, state: FSMContext):
    """Switch device tier (2, 5, 10 devices)."""
    await safe_answer(callback)
    try:
        devices = int(callback.data.split("_")[1])
    except (IndexError, ValueError):
        devices = DEFAULT_DEVICE_LIMIT
    devices = validate_device_limit(devices)

    data = await state.get_data()
    promo_discount = data.get("promo_discount", 0)
    promo_binding = (data.get("promo_info") or {}).get("tariff_binding")
    await state.update_data(devices=devices)

    renew_key_id = data.get("renew_key_id")
    text = _tariff_intro(devices, renewal=bool(renew_key_id), promo_binding=promo_binding)
    await send_with_photo(
        bot, callback,
        text,
        tariff_selection_kb(devices=devices, discount_percent=promo_discount, promo_tariff_months=promo_binding),
        photo=RENEWAL if renew_key_id else PLANS,
    )


# ---------------------------------------------------------------------------
# Step 2: Choose period
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("tariff_"))
async def cb_select_tariff(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await safe_answer(callback)
    if await _block_unresolved_access_payment(callback):
        return
    parts = callback.data.split("_")
    months = int(parts[1])
    
    data = await state.get_data()
    if len(parts) >= 3:
        devices = validate_device_limit(int(parts[2]))
    else:
        devices = validate_device_limit(data.get("devices", DEFAULT_DEVICE_LIMIT))

    price_rub, days = get_price_for_months(months, devices)

    # Check for promo discount
    promo_info = data.get("promo_info") or {}
    promo_code = data.get("promo_code") or promo_info.get("code", "")
    original_price = price_rub

    binding = promo_info.get("tariff_binding")
    promo_mismatch = binding is not None and binding != months
    if promo_mismatch:
        # The selected button already displayed the full price. Keep the code
        # unused so the customer may activate it again for an eligible tariff.
        promo_info = {}
        promo_code = ""
    if promo_info:
        try:
            current_promo = await validate_promo_code(promo_code, tariff_months=months) if promo_code else None
            already_used = await has_user_used_promo(promo_code, callback.from_user.id) if current_promo else False
        except Exception:
            logger.exception("Could not verify promo eligibility for user %d", callback.from_user.id)
            await send_with_photo(bot, callback, "Не удалось проверить промокод. Попробуйте ещё раз.", tariff_selection_kb(devices=devices), photo=PLANS)
            return
        if not current_promo or already_used:
            await state.update_data(promo_info={}, promo_code="", promo_discount=0, price_rub=None, days=None)
            await send_with_photo(
                bot, callback,
                "<b>Промокод больше недоступен</b>\n\nВыберите тариф заново или введите другой промокод.",
                tariff_selection_kb(devices=devices), photo=PLANS,
            )
            return
        promo_info = current_promo

    logger.info(f"Selecting tariff: months={months}, devices={devices}, original_price={original_price}, promo_info={promo_info}")

    if promo_info:
        promo_type = promo_info.get("promo_type", "percent")
        discount_value = promo_info.get("discount_value", 0)

        if promo_type == "percent":
            price_rub = round(price_rub * (100 - discount_value) / 100)
            promo_text = f" (скидка {discount_value}% применена)"
        elif promo_type == "fixed_rub":
            price_rub = max(0, price_rub - discount_value)
            promo_text = f" (скидка {discount_value} ₽ применена)"
        elif promo_type == "free_days":
            days += discount_value
            promo_text = f" (+{discount_value} дней бесплатно)"
        else:
            promo_text = ""
    else:
        promo_text = ""

    if price_rub <= 0:
        # An unpaid order has no payment-provider idempotency key. Reserve the
        # code and exact entitlement before provisioning, across all workers.
        from database import reserve_free_promo_order, complete_free_promo_order
        user_id = callback.from_user.id
        if not await reserve_free_promo_order(user_id, promo_code, months, devices, days):
            await send_with_photo(
                bot, callback,
                "<b>Промокод уже применён или недоступен для этого тарифа.</b>\n\n"
                "Если активация ранее прервалась, выберите исходный тариф "
                "или обратитесь в поддержку.",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Поддержка", url=support_url())],
                    [InlineKeyboardButton(text="← К тарифам", callback_data=f"devtier_{devices}")],
                ]), photo=PLANS,
            )
            return
        payload = f"freepromo_{user_id}_{promo_code.strip().upper()}"
        delivered = await deliver_key(
            bot=bot, user_id=user_id, chat_id=user_id,
            config_name=f"ByMeVPN_{user_id}", days=days, limit_ip=devices,
            is_paid=False, amount=0, method="promo", payload=payload, extend_existing=True,
        )
        if not delivered:
            await send_with_photo(
                bot, callback,
                "<b>Активация не подтверждена</b>\n\n"
                "Платёж не требуется. Попробуйте применить тот же промокод "
                "к исходному тарифу позже или обратитесь в поддержку.",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Поддержка", url=support_url())],
                    [InlineKeyboardButton(text="← К тарифам", callback_data=f"devtier_{devices}")],
                ]), photo=PLANS,
            )
            return
        recorded = await record_fulfilled_promo(bot, promo_code, user_id, "free_promo", payload)
        if not recorded:
            # VPN access might be live. Preserve the reservation for
            # reconciliation and never instruct the user to repeat purchases.
            await send_with_photo(
                bot, callback,
                "<b>Доступ выдан, но учёт промокода проверяется.</b>\n\n"
                "Не применяйте его повторно. При необходимости обратитесь в поддержку.",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Подписка", callback_data="my_keys")],
                    [InlineKeyboardButton(text="Поддержка", url=support_url())],
                ]), photo=PLANS,
            )
            return
        finalized = await complete_free_promo_order(user_id, promo_code)
        if not finalized:
            logger.warning("Free promo order completion unconfirmed for user %d", user_id)
        await state.clear()
        await send_with_photo(
            bot, callback,
            f"<b>Доступ активирован</b>\n\nНачислено {days} дней ByMeVPN по промокоду.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Подключить VPN", callback_data="connection_guide")],
                [InlineKeyboardButton(text="Главное меню", callback_data="back_to_menu")],
            ]), photo=PLANS,
        )
        return

    await state.update_data(
        months=months, devices=devices, price_rub=price_rub, days=days,
        original_price=original_price, promo_info=promo_info, promo_code=promo_code,
        promo_discount=promo_info.get("discount_value", 0) if promo_info.get("promo_type") == "percent" else 0,
        promo_mismatch=promo_mismatch,
        checkout_autorenew_disclosed=True,
        autorenew_enabled=True,
    )
    # A restart can erase MemoryStorage. Save only the choice, never its
    # computed price, so recovering cannot silently charge an old amount.
    try:
        from database import save_checkout_draft
        await save_checkout_draft(
            callback.from_user.id, months, devices, renew_key_id=data.get("renew_key_id"),
        )
    except Exception:
        logger.exception("Checkout preference could not be saved for user %d", callback.from_user.id)
    from database import log_analytics_event
    await log_analytics_event(
        callback.from_user.id, "tariff_selected", tariff=f"{months}m", devices=devices,
        amount=price_rub, promo=promo_info.get("code") if promo_info else None,
    )

    # Render from the authoritative newly calculated order. Tests and adapter
    # FSM backends need not reflect update_data() in get_data() immediately.
    checkout_display = {
        **data,
        "months": months, "devices": devices, "price_rub": price_rub,
        "days": days, "original_price": original_price,
        "promo_mismatch": promo_mismatch,
        "checkout_autorenew_disclosed": True,
        "autorenew_enabled": True,
    }
    await _show_checkout(bot, callback, state, checkout_display)

# ---------------------------------------------------------------------------
# Step 3: Choose payment method
# ---------------------------------------------------------------------------

async def _get_checkout_params(state: FSMContext, user_id: int) -> dict | None:
    """
    Read the tariff selected in the buy flow.

    After a bot restart (MemoryStorage) the FSM is empty. Falling back to a
    1-month price would silently charge the WRONG amount for a tariff the
    user selected — so instead we return None and re-ask the user to pick a
    tariff.
    """
    data = await state.get_data()
    if data.get("price_rub") is None or data.get("days") is None:
        return None
    try:
        price_rub, days = int(data["price_rub"]), int(data["days"])
    except (TypeError, ValueError, OverflowError):
        return None
    if price_rub <= 0 or days <= 0:
        return None
    # Reject stale/corrupt FSM quotes rather than charging a different sum
    # from the current server-side tariff catalogue. This is checked on every
    # payment-provider path, including after a price or promotion change.
    try:
        months = int(data.get("months", 1))
        devices = validate_device_limit(data.get("devices", DEFAULT_DEVICE_LIMIT))
        expected_price, expected_days = get_price_for_months(months, devices)
    except (TypeError, ValueError, OverflowError, KeyError):
        return None
    promo_code = data.get("promo_code", "")
    if promo_code:
        snapshot = data.get("promo_info") or {}
        try:
            current = await validate_promo_code(promo_code, tariff_months=int(data.get("months", 1)))
            used = await has_user_used_promo(promo_code, user_id) if current else False
        except Exception:
            logger.exception("Could not verify checkout promo for user %d", user_id)
            return None
        fields = ("promo_type", "discount_value", "tariff_binding")
        if not current or used or any(current.get(field) != snapshot.get(field) for field in fields):
            await state.update_data(promo_info={}, promo_code="", promo_discount=0, price_rub=None, days=None)
            return None
        promo_type = current.get("promo_type")
        value = int(current.get("discount_value") or 0)
        if promo_type == "percent":
            expected_price = round(expected_price * (100 - value) / 100)
        elif promo_type == "fixed_rub":
            expected_price = max(0, expected_price - value)
        elif promo_type == "free_days":
            expected_days += value
        else:
            return None
    if price_rub != expected_price or days != expected_days:
        logger.warning("Checkout quote invalidated for user %d; requesting new confirmation", user_id)
        await state.update_data(price_rub=None, days=None)
        return None
    return {
        "price_rub": price_rub,
        "days": days,
        "months": int(data.get("months", 1)),
        "devices": validate_device_limit(data.get("devices", DEFAULT_DEVICE_LIMIT)),
        "promo_code": data.get("promo_code", ""),
        "renew_key_id": int(data["renew_key_id"]) if data.get("renew_key_id") else None,
        "autorenew_enabled": bool(data.get("autorenew_enabled", True)),
        "checkout_autorenew_disclosed": True,
    }


def _provider_link_cache_key(params: dict) -> str:
    """Bind cached URLs to the exact confirmed order and recurring-consent choice."""
    values = [
        int(params["price_rub"]), int(params["days"]), int(params["months"]),
        int(params["devices"]), str(params.get("promo_code") or ""),
        int(params.get("renew_key_id") or 0),
        bool(params.get("autorenew_enabled", True)),
    ]
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


async def _prepare_provider_payment_links(
    bot: Bot, user_id: int, params: dict,
) -> tuple[dict[str, str], bool, list[str]]:
    """Create and persist provider invoices before exposing direct URL buttons.

    A URL is returned only after the provider invoice can be reconciled locally.
    Stars carry a self-validating immutable payload; its successful update is
    recorded idempotently by the existing payment handler.
    """
    price_rub = int(params["price_rub"])
    days = int(params["days"])
    months = int(params["months"])
    devices = int(params["devices"])
    promo_code = str(params.get("promo_code") or "")
    renew_key_id = params.get("renew_key_id")
    links: dict[str, str] = {}
    unavailable: list[str] = []
    user_id = int(user_id)

    next_charge_rub, next_charge_days = get_price_for_months(months, devices)
    save_method = bool(params.get("autorenew_enabled", True))
    fingerprint = hashlib.sha256(json.dumps(
        [price_rub, days, months, devices, promo_code, renew_key_id or 0, save_method],
        separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()

    # YooKassa invoice: reuse the existing cross-worker lease and durable pending ledger.
    from database import claim_yookassa_checkout_attempt, release_yookassa_checkout_attempt
    lease = None
    try:
        lease = await claim_yookassa_checkout_attempt(user_id, fingerprint)
        if lease:
            created = await create_yookassa_payment(
                price_rub, f"ByMeVPN {days} дней ({devices} устр.)", user_id,
                days, devices, promo_code=promo_code, months=months,
                extra_metadata={
                    **({"key_id": renew_key_id} if renew_key_id else {}),
                    **({
                        "auto_renew_consent": "1",
                        "auto_renew_recurring_price_rub": str(next_charge_rub),
                        "auto_renew_recurring_days": str(next_charge_days),
                    } if save_method else {}),
                },
                save_payment_method=save_method,
                return_payment_details=True,
                idempotency_key=lease["idempotency_key"],
            )
            if isinstance(created, dict) and created.get("payment_url"):
                links["yookassa"] = str(created["payment_url"])
                params["yookassa_recurring"] = bool(created.get("recurring_requested", save_method))
            elif isinstance(created, str) and created:
                links["yookassa"] = created
                params["yookassa_recurring"] = save_method
            else:
                unavailable.append("ЮKassa")
        else:
            unavailable.append("ЮKassa")
    except Exception as exc:
        logger.warning("Could not prepare YooKassa link for %s (%s)", user_id, type(exc).__name__)
        unavailable.append("ЮKassa")
    finally:
        if lease:
            try:
                await release_yookassa_checkout_attempt(user_id, lease["token"])
            except Exception:
                logger.exception("Could not release YooKassa invoice lease for %s", user_id)

    # Telegram Stars invoice link. Payload is immutable and validated at pre-checkout.
    try:
        issued_at = int(time.time())
        payload = f"stars_{user_id}_{days}_{devices}_{months}_{promo_code}_{issued_at}"
        stars_url = await bot.create_invoice_link(
            title=f"ByMeVPN — {days} дней",
            description=f"Подписка на {days} дней, до {devices} устройств",
            payload=payload,
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=f"VPN на {days} дней", amount=price_rub)],
        )
        if stars_url:
            links["stars"] = str(stars_url)
        else:
            unavailable.append("Telegram Stars")
    except Exception as exc:
        logger.warning("Could not prepare Stars invoice link for %s (%s)", user_id, type(exc).__name__)
        unavailable.append("Telegram Stars")

    # CryptoBot invoice: persist its ID before making the URL visible.
    try:
        result = await create_crypto_payment(
            price_rub, f"ByMeVPN {days} дней ({devices} устр.)", user_id,
            days, devices, promo_code=promo_code,
        )
        if result:
            url, invoice_id = result
            from database import add_crypto_pending
            await add_crypto_pending(
                invoice_id, user_id, days, devices, price_rub,
                payload=crypto_invoice_payload(user_id, days, devices, promo_code),
            )
            links["cryptobot"] = str(url)
        else:
            unavailable.append("CryptoBot")
    except Exception as exc:
        logger.warning("Could not prepare CryptoBot link for %s (%s)", user_id, type(exc).__name__)
        unavailable.append("CryptoBot")

    return links, bool(params.get("yookassa_recurring", save_method)), unavailable


@router.callback_query(F.data == "checkout_payment")
async def cb_checkout_payment(callback: CallbackQuery, bot: Bot, state: FSMContext):
    """Validate the displayed quote again before exposing payment providers."""
    await safe_answer(callback)
    if await _block_unresolved_access_payment(callback):
        return
    params = await _get_checkout_params(state, callback.from_user.id)
    if not params:
        await _ask_tariff_again(bot, callback)
        return
    state_data = await state.get_data()
    data = {**state_data, **params}
    cache_key = _provider_link_cache_key(params)
    cached_links = state_data.get("provider_links") or {}
    cached_until = int(state_data.get("provider_links_expires_at") or 0)
    if (
        cached_links
        and state_data.get("provider_links_cache_key") == cache_key
        and cached_until > int(time.time())
    ):
        links = {str(k): str(v) for k, v in cached_links.items() if v}
        recurring_enabled = bool(state_data.get("provider_yookassa_recurring", True))
        unavailable = []
    else:
        links, recurring_enabled, unavailable = await _prepare_provider_payment_links(
            bot, callback.from_user.id, params,
        )
        if links:
            await state.update_data(
                provider_links=links,
                provider_links_cache_key=cache_key,
                provider_links_expires_at=int(time.time()) + 50 * 60,
                provider_yookassa_recurring=recurring_enabled,
            )
    data["yookassa_recurring"] = recurring_enabled
    if not links:
        await send_with_photo(
            bot, callback,
            "Не удалось подготовить способы оплаты. Попробуйте позже или обратитесь в поддержку.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Повторить", callback_data="checkout_payment", style="primary")],
                [InlineKeyboardButton(text="Поддержка", url=support_url("payment"), style="primary")],
                [InlineKeyboardButton(text="← Изменить параметры", callback_data="checkout_edit", style="primary")],
            ]),
            photo=PAYMENT,
        )
        return
    notice = ""
    if unavailable:
        notice = "\n\nВременно недоступно: " + ", ".join(unavailable) + "."
    await send_with_photo(
        bot, callback, _payment_method_text(data) + notice,
        payment_provider_kb(int(params["price_rub"]), links),
        photo=PAYMENT,
    )
    from database import log_analytics_event
    for provider in links:
        await log_analytics_event(
            callback.from_user.id, "payment_link_prepared",
            tariff=f"{params['months']}m", devices=params["devices"],
            amount=params["price_rub"], payment_provider=provider,
        )


@router.callback_query(F.data == "checkout_edit")
async def cb_checkout_edit(callback: CallbackQuery, bot: Bot, state: FSMContext):
    """Return to the quote without changing the selected term or device allowance."""
    await safe_answer(callback)
    params = await _get_checkout_params(state, callback.from_user.id)
    if not params:
        await _ask_tariff_again(bot, callback)
        return
    data = {**(await state.get_data()), **params}
    await _show_checkout(bot, callback, state, data)


async def _ask_tariff_again(bot: Bot, callback: CallbackQuery) -> None:
    """Restore the customer's plan, never resume charging without confirmation."""
    from keyboards import tariff_selection_kb
    from database import get_checkout_draft, log_analytics_event
    try:
        draft = await get_checkout_draft(callback.from_user.id)
    except Exception:
        logger.exception("Could not read checkout draft for user %d", callback.from_user.id)
        draft = None
    if draft:
        months, devices = draft["months"], draft["devices"]
        label = f"{get_price_for_months(months, devices)[1]} дней"
        renewing = int(draft.get("renew_key_id") or 0)
        text = (
            "<b>Продолжить оформление?</b>\n\n"
            f"Сохранён тариф: <b>{label}</b> · <b>{devices} устр.</b>\n"
            "Оплата пока не создаётся. Промокод можно ввести на экране оплаты."
        )
        if renewing:
            # key_renew validates ownership again and restores the renewal FSM.
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Вернуться к продлению", callback_data=f"key_renew:{renewing}")],
                [InlineKeyboardButton(text="← В меню", callback_data="back_to_menu")],
            ])
        else:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Проверить мой заказ", callback_data=f"tariff_{months}_{devices}")],
                [InlineKeyboardButton(text="Другой тариф", callback_data=f"devtier_{devices}")],
                [InlineKeyboardButton(text="← В меню", callback_data="back_to_menu")],
            ])
        await log_analytics_event(callback.from_user.id, "checkout_recovery_shown",
                                  tariff=f"{months}m", devices=devices)
    else:
        text = "<b>Продолжить оформление?</b>\n\nВыберите тариф. Оплата пока не создаётся."
        keyboard = tariff_selection_kb()
    await send_with_photo(bot, callback, text, keyboard, photo=PLANS)


# Legacy handler for old period_* callbacks
@router.callback_query(F.data == "checkout_resume")
async def cb_checkout_resume(callback: CallbackQuery, bot: Bot):
    """Open the saved selection without silently creating a new payment."""
    await safe_answer(callback)
    await _ask_tariff_again(bot, callback)


@router.callback_query(F.data.startswith("period_"))
async def cb_select_period_legacy(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await safe_answer(callback)
    await send_with_photo(
        bot, callback,
        "<b>Выберите срок подписки</b>\n\nНа кнопке указана стоимость всего срока. Итоговую сумму вы увидите до оплаты.",
        tariff_selection_kb(),
        photo=PLANS,
    )


# ---------------------------------------------------------------------------
# Payment: Telegram Stars  (Stars = rubles, 1:1, intentional)
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "pay_stars")
async def cb_pay_stars(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await safe_answer(callback)
    if await _block_unresolved_access_payment(callback):
        return
    params = await _get_checkout_params(state, callback.from_user.id)
    if not params:
        await _ask_tariff_again(bot, callback)
        return
    price_rub: int = params["price_rub"]
    days: int = params["days"]
    months: int = params["months"]
    devices: int = params["devices"]
    promo_code: str = params["promo_code"]
    user_id = callback.from_user.id

    # Stars amount = rubles (1:1)
    stars = price_rub
    payload = f"stars_{user_id}_{days}_{devices}_{months}_{promo_code}_{int(time.time())}"

    try:
        await bot.send_invoice(
            chat_id=user_id,
            title=f"ByMeVPN — {days} дней",
            description=f"Подписка на {days} дней, до {devices} устройств",
            payload=payload,
            provider_token="",  # Stars
            currency="XTR",
            prices=[LabeledPrice(label=f"VPN на {days} дней", amount=stars)],
        )
        from database import log_analytics_event
        await log_analytics_event(
            user_id, "checkout_started", tariff=f"{months}m", devices=devices,
            amount=price_rub, payment_provider="stars",
        )
    except Exception as e:
        logger.error("Stars invoice error for user %d: %s", user_id, e)
        try:
            await bot.send_message(
                chat_id=user_id,
                text="Не удалось создать платёж. Попробуйте снова.",
                parse_mode="HTML"
            )
        except Exception as msg_error:
            logger.error("Failed to send error message to user %d: %s", user_id, msg_error)


# ---------------------------------------------------------------------------
# Payment: YooKassa
# ---------------------------------------------------------------------------

@router.callback_query(F.data.in_({"pay_yookassa", "pay_yookassa_autorenew"}))
async def cb_pay_yookassa(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await safe_answer(callback)
    if await _block_unresolved_access_payment(callback):
        return
    params = await _get_checkout_params(state, callback.from_user.id)
    if not params:
        await _ask_tariff_again(bot, callback)
        return
    price_rub: int = params["price_rub"]
    days: int = params["days"]
    months: int = params["months"]
    devices: int = params["devices"]
    promo_code: str = params["promo_code"]
    user_id = callback.from_user.id
    save_payment_method = bool(params.get("autorenew_enabled", True))
    next_charge_rub, next_charge_days = get_price_for_months(months, devices)

    # The fingerprint binds retries to the *exact* confirmed order. A
    # per-process set is not enough when multiple bot workers are running.
    from database import claim_yookassa_checkout_attempt, release_yookassa_checkout_attempt
    fingerprint = hashlib.sha256(json.dumps(
        [price_rub, days, months, devices, promo_code,
         params.get("renew_key_id") or 0, bool(save_payment_method)],
        separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()
    try:
        lease = await claim_yookassa_checkout_attempt(user_id, fingerprint)
    except Exception as exc:
        logger.error("Checkout claim unavailable for user %s (%s)", user_id, type(exc).__name__)
        await callback.message.answer("Не удалось сохранить оформление. Попробуйте немного позже.")
        return
    if not lease:
        await callback.message.answer("Запрос на оплату уже выполняется. Повторите через несколько секунд.")
        return
    recurring_checkout = save_payment_method
    try:
        created = await create_yookassa_payment(
            price_rub, f"ByMeVPN {days} дней ({devices} устр.)", user_id, days, devices,
            promo_code=promo_code, months=months,
            extra_metadata={
                **({"key_id": params["renew_key_id"]} if params.get("renew_key_id") else {}),
                **({
                    "auto_renew_consent": "1",
                    "auto_renew_recurring_price_rub": str(next_charge_rub),
                    "auto_renew_recurring_days": str(next_charge_days),
                } if save_payment_method else {}),
            },
            save_payment_method=save_payment_method,
            return_payment_details=True,
            idempotency_key=lease["idempotency_key"],
        )
        if isinstance(created, dict):
            url = created.get("payment_url")
            recurring_checkout = bool(created.get("recurring_requested", save_payment_method))
        else:
            # Backward compatibility for adapters returning the URL string.
            url = created
    except Exception as exc:
        # A provider timeout is ambiguous. Never leak internal error details to customers.
        logger.error("YooKassa checkout failed for user %d (%s)", user_id, type(exc).__name__)
        url = None
    finally:
        await release_yookassa_checkout_attempt(user_id, lease["token"])

    if not url:
        await safe_answer(callback)
        await callback.message.answer(
            "Не удалось открыть оплату через ЮKassa.\n\n"
            "Если деньги уже списались, не платите повторно. Проверьте статус "
            "или вернитесь к оформлению.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text="Проверить платёж", callback_data="checkout_check_payment",
                )],
                [InlineKeyboardButton(text="Поддержка", url=support_url("payment"))],
                [InlineKeyboardButton(text="Повторить оформление", callback_data=f"tariff_{months}_{devices}")],
                [InlineKeyboardButton(text="Оплатить через Telegram Stars", callback_data="pay_stars", )],
            ]),
        )
        return

    from database import log_analytics_event
    await log_analytics_event(
        user_id, "checkout_started", tariff=f"{months}m", devices=devices,
        amount=price_rub, payment_provider="yookassa",
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"💳 Оплатить {price_rub} ₽", url=url, )],
        [InlineKeyboardButton(text="Назад", callback_data=f"devtier_{devices}")]
    ])
    
    await send_with_photo(
        bot, callback,
        f"<b>Оплата через ЮKassa</b>\n\n"
        f"Перейдите к оплате по кнопке ниже.\n\n"
        f"Сумма: <b>{price_rub} ₽</b>\n"
        f"Срок: {days} дней\n"
        f"Устройств: до {devices}\n\n"
        f"Автопродление: <b>{'включено' if recurring_checkout else 'выключено'}</b>. "
        + (f"Следующее списание {next_charge_rub} ₽ за {next_charge_days} дней — по окончании срока. "
           "Отключить можно в настройках.\n\n" if recurring_checkout else
           "Если вы выбирали автопродление, сохранить способ оплаты не удалось: "
           "этот платёж будет разовым.\n\n" if save_payment_method else "\n\n")
        + "Подписка активируется после подтверждения оплаты.",
        kb,
        photo=PAYMENT,
    )


# ---------------------------------------------------------------------------
# Payment: Crypto Bot (@send)
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "checkout_check_payment")
async def cb_checkout_check_payment(callback: CallbackQuery, bot: Bot):
    """Read-only self-service YooKassa status; never confirm access on guesswork."""
    await safe_answer(callback)
    from database import get_yookassa_pending_by_user
    from payments import get_yookassa_payment_status

    try:
        pending = await get_yookassa_pending_by_user(callback.from_user.id)
    except Exception:
        logger.exception("Could not load customer's pending YooKassa invoice")
        pending = None

    status = None
    if pending and str(pending.get("payment_id") or ""):
        status = await get_yookassa_payment_status(str(pending["payment_id"]))

    if status == "succeeded":
        title = "<b>Оплата получена</b>"
        details = "Доступ может ещё обрабатываться. Откройте подписку, чтобы проверить результат. Повторно платить не нужно."
    elif status in {"pending", "waiting_for_capture"}:
        title = "<b>Платёж обрабатывается</b>"
        details = "Подтверждение оплаты пока не получено. Не создавайте повторный платёж, пока проверка не завершится."
    elif status == "canceled":
        title = "<b>Платёж отменён</b>"
        details = "По этому счёту списание не подтверждено. Вы можете вернуться к тарифам."
    elif pending:
        title = "<b>Статус оплаты временно недоступен</b>"
        details = "Не оплачивайте повторно, если банк уже показал списание. Повторите проверку немного позже."
    else:
        # This view must not manufacture a provider transaction after a timeout:
        # an invoice may exist at YooKassa without a local pending row.
        title = "<b>Платёж для проверки не найден</b>"
        details = "Подтверждённого счёта ЮKassa в текущей записи нет. Если банк уже списал деньги, передайте обращение в поддержку."

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Подписка", callback_data="my_keys")],
        [InlineKeyboardButton(text="Повторить проверку", callback_data="checkout_check_payment")],
        [InlineKeyboardButton(text="Поддержка по оплате", url=support_url("payment"))],
        [InlineKeyboardButton(text="← К тарифам", callback_data="buy_vpn")],
    ])
    await send_with_photo(bot, callback, f"{title}\n\n{details}", keyboard, photo=PAYMENT)


@router.callback_query(F.data == "pay_crypto")
async def cb_pay_crypto(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await safe_answer(callback)
    if await _block_unresolved_access_payment(callback):
        return
    params = await _get_checkout_params(state, callback.from_user.id)
    if not params:
        await _ask_tariff_again(bot, callback)
        return
    price_rub: int = params["price_rub"]
    days: int = params["days"]
    months: int = params["months"]
    devices: int = params["devices"]
    promo_code: str = params["promo_code"]
    user_id = callback.from_user.id

    try:
        result = await create_crypto_payment(
            price_rub, f"ByMeVPN {days} дней ({devices} устр.)", user_id, days, devices, promo_code=promo_code,
        )
    except Exception as exc:
        logger.error("Crypto Pay checkout failed for user %d (%s)", user_id, type(exc).__name__)
        result = None

    if not result:
        await safe_answer(
            callback,
            "Crypto Pay временно недоступен. Пожалуйста, выберите другой способ оплаты.",
            alert=True,
        )
        return

    url, invoice_id = result

    # Never expose an invoice unless its durable ledger record exists.
    try:
        from database import add_crypto_pending
        saved = await add_crypto_pending(
            invoice_id, user_id, days, devices, price_rub,
            payload=crypto_invoice_payload(user_id, days, devices, promo_code),
        )
        if saved is False:
            raise RuntimeError("Crypto pending invoice persistence returned false")
    except Exception as exc:
        logger.error("Crypto pending invoice not recorded for user %d (%s)",
                     user_id, type(exc).__name__)
        await callback.message.answer(
            "Не удалось сохранить заказ Crypto Pay. Ссылка на оплату не выдаётся. "
            "Если деньги уже списались, не платите повторно — напишите в поддержку.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Написать в поддержку",
                                      url="https://t.me/ByMeVPNSupportBot")],
                [InlineKeyboardButton(text="← К тарифам", callback_data=f"devtier_{devices}")],
            ]),
        )
        return

    from database import log_analytics_event
    await log_analytics_event(
        user_id, "checkout_started", tariff=f"{months}m", devices=devices,
        amount=price_rub, payment_provider="cryptobot",
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"₿ Оплатить {price_rub} ₽", url=url, )],
        [InlineKeyboardButton(text="Назад", callback_data=f"devtier_{devices}")]
    ])
    
    await send_with_photo(
        bot, callback,
        f"<b>Оплата через CryptoBot</b>\n\n"
        f"Перейдите к оплате по кнопке ниже.\n\n"
        f"Сумма: <b>{price_rub} ₽</b>\n"
        f"Срок: {days} дней\n"
        f"Устройств: до {devices}\n\n"
        f"Подписка активируется после подтверждения оплаты.",
        kb,
        photo=PAYMENT,
    )


# ---------------------------------------------------------------------------
# Pre-checkout confirmation (required by Telegram for Stars)
# ---------------------------------------------------------------------------

def _stars_invoice_error(pre: PreCheckoutQuery) -> str | None:
    """Validate an issued invoice before authorizing a Telegram Stars charge.

    No database access or mutable FSM values: the immutable invoice payload
    and the server's canonical pricing are the only accepted references.
    """
    invalid = "Счёт устарел или некорректен. Выберите тариф ещё раз."
    try:
        if pre.currency != "XTR" or int(pre.total_amount) <= 0:
            return invalid
        parts = pre.invoice_payload.split("_")
        if len(parts) < 7 or parts[0] != "stars":
            return invalid
        user_id, days, devices, months = map(int, parts[1:5])
        if user_id != pre.from_user.id or devices not in VALID_DEVICE_LIMITS:
            return invalid
        if months not in (1, 3, 6, 12) or not parts[-1].isdigit():
            return invalid
        issued_at = int(parts[-1])
        now = int(time.time())
        if issued_at > now + 60 or now - issued_at > 48 * 60 * 60:
            return invalid
        from constants import MAX_GRANT_DAYS
        if not 0 < days <= MAX_GRANT_DAYS:
            return invalid
        expected_amount, expected_days = get_price_for_months(months, devices)
        legacy_amount = get_monthly_display(months, devices) * months
        has_promo = bool("_".join(parts[5:-1]))
        amount = int(pre.total_amount)
        if has_promo:
            # Promo terms may reduce amount or add days; they were applied at
            # invoice creation. Never permit a larger or shorter package.
            if amount > expected_amount or days < expected_days:
                return invalid
        elif amount not in {expected_amount, legacy_amount} or days != expected_days:
            return invalid
    except (ValueError, TypeError, AttributeError, IndexError):
        return invalid
    return None


@router.pre_checkout_query()
async def pre_checkout(pre: PreCheckoutQuery):
    if str(pre.invoice_payload or "").startswith("devup_"):
        from handlers.device_upgrades import device_upgrade_checkout_error
        error = await device_upgrade_checkout_error(pre)
    else:
        error = _stars_invoice_error(pre)
    if not error:
        from database import is_account_tombstoned
        try:
            if await is_account_tombstoned(pre.from_user.id):
                error = "Аккаунт удалён. Новые оплаты заблокированы. Обратитесь в поддержку."
        except Exception:
            logger.exception("Stars pre-checkout account status check failed")
            error = "Не удалось проверить аккаунт. Повторите оплату позже."
    if error:
        await pre.answer(ok=False, error_message=error)
    else:
        await pre.answer(ok=True)


# ---------------------------------------------------------------------------
# Successful Stars payment → idempotent delivery
# ---------------------------------------------------------------------------

@router.message(F.successful_payment)
async def on_successful_payment(message: Message, bot: Bot, state: FSMContext):
    user_id = message.from_user.id
    from database import is_account_tombstoned
    if await is_account_tombstoned(user_id):
        # This update can arrive after account erasure even if the pre-checkout
        # was approved earlier. Record the charge without recreating VPN access.
        payment = message.successful_payment
        charge_id = payment.telegram_payment_charge_id or payment.invoice_payload
        is_new, _ = await record_payment_idempotent(
            user_id=user_id,
            amount=payment.total_amount,
            currency=payment.currency,
            method="stars",
            days=0,
            payload=charge_id,
            status="recovery_required",
            tariff="Deleted account — manual refund review",
            devices=DEFAULT_DEVICE_LIMIT,
            provider="stars",
            provider_payment_id=charge_id,
        )
        if is_new:
            from html import escape
            from config import ADMIN_ID
            try:
                await bot.send_message(
                    ADMIN_ID,
                    "⚠️ Stars оплата после удаления аккаунта. "
                    f"Пользователь <code>{user_id}</code>, "
                    f"платёж <code>{escape(str(charge_id))}</code>. "
                    "Не выдавайте доступ автоматически; проверьте возврат вручную.",
                    parse_mode="HTML",
                )
            except Exception:
                logger.exception("Could not alert admin about late Stars charge after deletion")
        try:
            await message.answer(
                "Оплата получена после удаления аккаунта. "
                "Доступ не активируется автоматически. Не оплачивайте повторно; "
                "обратитесь в @ByMeVPNSupportBot для проверки возврата."
            )
        except Exception:
            logger.warning("Could not notify user %d about late Stars charge", user_id)
        return
    await ensure_user(user_id, message.from_user.username)

    payment = message.successful_payment
    charge_id = payment.telegram_payment_charge_id or payment.invoice_payload
    lock = _stars_payment_locks.setdefault(charge_id, asyncio.Lock())
    async with lock:
        if str(payment.invoice_payload or "").startswith("devup_"):
            from handlers.device_upgrades import process_device_upgrade_charge
            await process_device_upgrade_charge(message, bot, payment, charge_id)
        else:
            await _process_successful_stars_payment(message, bot, state, payment, charge_id)


async def _process_successful_stars_payment(
    message: Message, bot: Bot, state: FSMContext, payment, charge_id: str
) -> None:
    user_id = message.from_user.id
    payload = payment.invoice_payload
    stars = payment.total_amount
    currency = payment.currency  # XTR

    # The invoice payload is the immutable order snapshot. Never use mutable FSM
    # state to decide what was paid for.
    parts = payload.split("_")
    try:
        if len(parts) < 7 or parts[0] != "stars" or int(parts[1]) != user_id:
            raise ValueError("invalid invoice payload shape or owner")
        days = int(parts[2])
        raw_devices = int(parts[3])
        if raw_devices not in VALID_DEVICE_LIMITS:
            raise ValueError("invalid device limit in invoice payload")
        devices = validate_device_limit(raw_devices)
        months = int(parts[4])
        if days <= 0 or months not in (1, 3, 6, 12) or not parts[-1].isdigit():
            raise ValueError("invalid subscription period or invoice timestamp")
        if currency != "XTR" or stars <= 0:
            raise ValueError("invalid Stars currency or amount")
        promo_code = "_".join(parts[5:-1]) or None
    except (ValueError, TypeError, IndexError) as e:
        logger.error("Invalid Stars invoice payload for user %d, charge %s: %s", user_id, charge_id, e)
        await record_payment_idempotent(
            user_id=user_id, amount=stars, currency=currency, method="stars",
            days=0, payload=payload, status="recovery_required",
            tariff="Stars payment — manual review", devices=DEFAULT_DEVICE_LIMIT,
            provider="stars", provider_payment_id=charge_id,
        )
        try:
            from config import ADMIN_ID
            await bot.send_message(
                ADMIN_ID,
                f"⚠️ Оплата Stars требует ручной сверки: user <code>{user_id}</code>, "
                f"charge <code>{charge_id}</code>, payload некорректен.",
                parse_mode="HTML",
            )
            await bot.send_message(
                user_id,
                "⚠️ Telegram подтвердил оплату, но данные заказа не удалось проверить. "
                "Не оплачивайте повторно — поддержка проверит платёж.",
            )
        except Exception:
            pass
        return

    try:
        await message.delete()
    except Exception:
        pass

    tariff_name = f"Stars {days} дней ({devices} устр.)"
    is_new, pay_db_id = await record_payment_idempotent(
        user_id=user_id,
        amount=stars,
        currency=currency,
        method="stars",
        days=days,
        payload=charge_id,
        status="processing",
        tariff=tariff_name,
        devices=devices,
        provider="stars",
        provider_payment_id=charge_id,
    )

    if not is_new:
        from database import get_payment_by_id
        existing_payment = await get_payment_by_id(pay_db_id) if pay_db_id else None
        existing_status = existing_payment.get("status") if existing_payment else None
        if existing_status == "success":
            logger.info("Stars duplicate payment already fulfilled: charge_id=%s user=%d", charge_id, user_id)
            return
        if existing_status == "failed":
            logger.warning("Retrying failed Stars provisioning: charge_id=%s user=%d", charge_id, user_id)
            await update_payment_status(pay_db_id, "processing")
        else:
            await update_payment_status(pay_db_id, "recovery_required")
            logger.error(
                "Stars payment %s has ambiguous status %r; manual reconciliation required",
                charge_id, existing_status,
            )
            try:
                from config import ADMIN_ID
                await bot.send_message(
                    ADMIN_ID,
                    f"⚠️ Платёж Stars <code>{charge_id}</code> пользователя <code>{user_id}</code> "
                    f"имеет неоднозначный статус {existing_status!r}. Нужна ручная сверка.",
                    parse_mode="HTML",
                )
                await bot.send_message(
                    user_id,
                    "⚠️ Оплата найдена, но статус выдачи требует проверки. "
                    "Не оплачивайте повторно — поддержка проверит платёж.",
                )
            except Exception:
                pass
            return

    success = await deliver_key(
        bot=bot,
        user_id=user_id,
        chat_id=message.chat.id,
        config_name=f"ByMeVPN_{user_id}",
        days=days,
        limit_ip=devices,
        is_paid=True,
        amount=stars,
        currency=currency,
        method="stars",
        payload=charge_id,
        extend_existing=True,
    )

    if success:
        await update_payment_status(pay_db_id, "success")
        if promo_code:
            await record_fulfilled_promo(bot, promo_code, user_id, "stars", charge_id)
        await state.clear()

        # Referral reward: single canonical path (idempotent, one per pair).
        from referral_system_new import award_referral_for_payment
        await award_referral_for_payment(
            user_id, charge_id, amount=int(payment.total_amount), bot=bot,
            provider="stars", currency=currency,
        )
    else:
        await update_payment_status(pay_db_id, "recovery_required")
        logger.error("Stars delivery failed for user %d, charge_id %s", user_id, charge_id)
        try:
            from config import ADMIN_ID
            await bot.send_message(
                ADMIN_ID,
                f"⚠️ Не удалось выдать подписку по Stars: user <code>{user_id}</code>, "
                f"charge <code>{charge_id}</code>. Платёж можно безопасно повторить через обработчик failed.",
                parse_mode="HTML",
            )
        except Exception:
            pass
        try:
            await bot.send_message(
                user_id,
                "<b>Оплата получена · доступ проверяется</b>\n\nНе оплачивайте повторно. Мы проверяем выдачу и сообщим, когда ключ будет готов. Если вопрос срочный: @ByMeVPNSupportBot",
                parse_mode="HTML",
            )
        except Exception:
            logger.debug("Could not send Stars recovery status to user %d", user_id)


# ---------------------------------------------------------------------------
# Promo Code Callback Handler (for button activation)
# ---------------------------------------------------------------------------

async def _activate_promo_code(bot: Bot, target, state: FSMContext, code: str) -> bool:
    """Validate and attach a promo to the next checkout without consuming it."""
    code = code.strip().upper()
    user_id = target.from_user.id
    promo = await validate_promo_code(code)
    if not promo:
        await send_with_photo(
            bot, target,
            "<b>Не удалось применить промокод</b>\n\n"
            "Проверьте код: возможно, он истёк или закончились активации.",
            photo=PROMO_CODE,
        )
        return False
    if await has_user_used_promo(code, user_id):
        await send_with_photo(
            bot, target,
            "<b>Промокод уже использован</b>\n\nКаждый код можно применить один раз.",
            photo=PROMO_CODE,
        )
        return False

    promo_type = promo["promo_type"]
    discount_value = promo["discount_value"]
    if promo_type == "percent":
        discount_text, promo_discount = f"{discount_value}%", discount_value
    elif promo_type == "fixed_rub":
        discount_text, promo_discount = f"{discount_value} ₽", 0
    elif promo_type == "free_days":
        discount_text, promo_discount = f"+{discount_value} дней", 0
    else:
        discount_text, promo_discount = str(discount_value), 0

    current = await state.get_data()
    selected_months = current.get("months")
    preview = ""
    if selected_months in (1, 3, 6, 12):
        months = int(selected_months)
        binding = promo.get("tariff_binding")
        if binding is None or int(binding) == months:
            devices = validate_device_limit(current.get("devices", DEFAULT_DEVICE_LIMIT))
            price, period_days = get_price_for_months(months, devices)
            if promo_type == "percent":
                price = round(price * (100 - discount_value) / 100)
            elif promo_type == "fixed_rub":
                price = max(0, price - discount_value)
            elif promo_type == "free_days":
                period_days += int(discount_value)
            preview = (
                f"\nДля выбранного срока: <b>{price} ₽</b>, "
                f"<b>{period_days} дней</b>, до {devices} устройств.\n"
            )
        else:
            preview = "\nПромокод действует для другого срока: выберите подходящий тариф.\n"
    await state.update_data(promo_info=promo, promo_code=code, promo_discount=promo_discount)
    await state.set_state(None)
    logger.info("Promo activated for user %s (type=%s)", user_id, promo_type)
    await send_with_photo(
        bot, target,
        f"<b>Промокод применён</b>\n\n"
        f"Бонус: <b>{discount_text}</b>\n"
        f"{preview}"
        + ("Проверьте обновлённый заказ перед оплатой."
           if preview and "Для выбранного срока:" in preview
           else "Цена и срок пересчитаются при выборе тарифа."),
        _promo_purchase_keyboard(
            int(selected_months) if selected_months in (1, 3, 6, 12)
            and (promo.get("tariff_binding") is None or int(promo["tariff_binding"]) == int(selected_months))
            else None,
            validate_device_limit(current.get("devices", DEFAULT_DEVICE_LIMIT)),
        ),
        photo=PROMO_CODE,
    )
    return True


@router.callback_query(F.data.startswith("activate_promo:"))
async def cb_activate_promo(callback: CallbackQuery, state: FSMContext):
    """Activate promo code via button click."""
    await safe_answer(callback)
    await _activate_promo_code(callback.bot, callback, state, callback.data.split(":", 1)[1])


# ---------------------------------------------------------------------------
# Promo Code Command
# ---------------------------------------------------------------------------

@router.message(Command("promo"))
async def cmd_promo(message: Message, state: FSMContext):
    """Start promo entry; users can type the code in their next message."""
    try:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await state.set_state(PromoFlow.waiting_code)
            await send_with_photo(
                message.bot, message,
                "<b>Промокод</b>\n\nОтправьте код следующим сообщением.",
                InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="← К тарифам", callback_data="buy_vpn"),
                ]]),
                photo=PROMO_CODE,
            )
            return
        await _activate_promo_code(message.bot, message, state, parts[1])
    except Exception:
        logger.exception("Promo activation failed")
        await message.answer("Не удалось применить код. Попробуйте ещё раз позже.")


@router.message(PromoFlow.waiting_code, F.text)
async def receive_promo_code(message: Message, state: FSMContext):
    """Accept a plain promo code after /promo; no command prefix is needed."""
    code = (message.text or "").strip()
    if code.lower() in {"/cancel", "отмена"}:
        await state.set_state(None)
        await message.answer("Ввод промокода отменён.")
        return
    if code.startswith("/"):
        await state.set_state(None)
        await message.answer("Ввод промокода закрыт. Откройте нужный раздел меню и попробуйте снова.")
        return
    if not code or len(code) > 64 or any(ch.isspace() for ch in code):
        await message.answer("Отправьте только код одним сообщением или /cancel для отмены.")
        return
    try:
        await _activate_promo_code(message.bot, message, state, code)
    except Exception:
        logger.exception("Promo activation failed")
        await message.answer("Не удалось проверить код. Попробуйте ещё раз позже.")
