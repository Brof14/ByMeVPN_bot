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
    WHITELIST_PACKAGES,
    get_price_for_months, get_monthly_display, validate_device_limit,
)
from config import PRICE_1_MONTH, DAYS_1M
from states import BuyFlow, PromoFlow
from keyboards import (
    tariff_selection_kb, payment_kb, checkout_device_kb,
    payment_provider_kb, support_url, whitelist_plans_kb,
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
from bot_style import ICON_IDS, themed_button as InlineKeyboardButton

logger = logging.getLogger(__name__)
router = Router()

# Serialize duplicate Telegram Stars updates for the same charge within this process.
_stars_payment_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


async def _block_unresolved_access_payment(callback: CallbackQuery, bot: Bot | None = None) -> bool:
    """Prevent checkout when paid access is unresolved or legacy keys conflict."""
    async def show(text: str, markup: InlineKeyboardMarkup) -> None:
        if bot is not None:
            await send_with_photo(bot, callback, text, markup, photo=PAYMENT)
        else:
            await callback.message.answer(text, parse_mode="HTML", reply_markup=markup)

    from database import get_user_keys
    try:
        keys = await get_user_keys(callback.from_user.id)
        if sum(int(key.get("expiry") or 0) > int(time.time()) for key in keys) > 1:
            await show(
                "<b>Подписка требует проверки</b>\n\n"
                "Обнаружены повторяющиеся записи действующего доступа. "
                "Не оплачивайте повторно: поддержка проверит оплаченный срок.",
                InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="Поддержка", url=support_url("subscription")),
                ]]),
            )
            return True
    except Exception:
        logger.exception("Cannot verify single-active-subscription safety before checkout")
        await show(
            "Не удалось безопасно проверить подписку. Повторите попытку позже.",
            None,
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
    await show(
        "<b>Предыдущая оплата проверяется</b>\n\nПовторно платить не нужно. Мы проверим выдачу доступа; по срочным вопросам напишите в поддержку.",
        InlineKeyboardMarkup(inline_keyboard=[[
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
    """Show the selected device tier and its complimentary white-list allowance."""
    from constants import WHITELIST_SUBSCRIPTION_BONUS_GB_BY_DEVICES

    devices = validate_device_limit(devices)
    bonus_by_months = WHITELIST_SUBSCRIPTION_BONUS_GB_BY_DEVICES[devices]
    text = (
        "<b>Выберите срок</b>\n"
        "<blockquote>"
        f"🔑 Безлимитный VPN · до {devices} устройств\n\n"
        "🎁 Трафик для белых списков в подарок:\n"
        f"1 месяц — {bonus_by_months[1]} ГБ\n"
        f"3 месяца — {bonus_by_months[3]} ГБ\n"
        f"6 месяцев — {bonus_by_months[6]} ГБ\n"
        f"12 месяцев — {bonus_by_months[12]} ГБ"
        "</blockquote>\n"
        "💎 Чем дольше срок, тем ниже цена за месяц."
    )
    if promo_binding in (1, 3, 6, 12):
        text += f"\nПромокод: тариф {promo_binding} мес."
    return text


def _promo_tariff_intro(devices: int, promo_info: dict) -> str:
    """Lead with the customer's actual benefit and move directly to plan choice."""
    devices = validate_device_limit(devices)
    promo_type = str(promo_info.get("promo_type") or "percent")
    value = int(promo_info.get("discount_value") or 0)
    if promo_type == "percent":
        benefit = f"Скидка {value}% уже учтена"
    elif promo_type == "fixed_rub":
        benefit = f"Скидка {value:,} ₽ уже учтена".replace(",", " ")
    else:
        benefit = f"Бонус +{value} дней уже учтён"

    binding = promo_info.get("tariff_binding")
    binding_text = (
        f"Действует на тариф {int(binding)} мес.\n\n"
        if binding is not None and str(binding).isdigit() and int(binding) in (1, 3, 6, 12)
        else ""
    )
    return (
        f"🎁 <b>{benefit}</b>\n\n"
        f"Безлимитный VPN · до {devices} устройств.\n\n"
        f"{binding_text}"
        "Выберите срок — итоговая цена уже пересчитана."
    )


async def _show_promo_tariffs(bot: Bot, target, state: FSMContext, promo_info: dict, code: str) -> None:
    """Replace promo confirmation with the actual discounted tariff selection screen."""
    current_data = await state.get_data()
    renew_key_id = current_data.get("renew_key_id")
    devices = (
        validate_device_limit(current_data.get("devices", DEFAULT_DEVICE_LIMIT))
        if renew_key_id else DEFAULT_DEVICE_LIMIT
    )
    normalized_promo = {**promo_info, "code": code}

    # Start a clean purchase flow. Preserve only an explicitly selected
    # renewal context; stale prices and tariff choices must never leak in.
    await state.clear()
    await state.set_state(BuyFlow.choosing_period)
    await _state_update_data(
        state,
        renew_key_id=renew_key_id,
        devices=devices,
        promo_info=normalized_promo,
        promo_code=code,
        promo_discount=(
            int(normalized_promo.get("discount_value") or 0)
            if normalized_promo.get("promo_type") == "percent" else 0
        ),
        months=None,
        price_rub=None,
        days=None,
        original_price=None,
        promo_mismatch=False,
    )
    await send_with_photo(
        bot,
        target,
        _promo_tariff_intro(devices, normalized_promo),
        tariff_selection_kb(devices=devices, promo_info=normalized_promo),
        photo=RENEWAL if renew_key_id else PLANS,
    )

def _checkout_summary_text(data: dict) -> str:
    """Compact order summary shown before any payment invoice is created."""
    months = int(data["months"])
    devices = int(data["devices"])
    price_rub = int(data["price_rub"])
    actual_days = int(data.get("days") or months * 30)
    original = int(data.get("original_price") or price_rub)
    from constants import WHITELIST_BONUS_GB_BY_DAYS, WHITELIST_BONUS_GB_BY_DAYS_AND_DEVICES
    whitelist_bonus_gb = int(
        WHITELIST_BONUS_GB_BY_DAYS_AND_DEVICES.get(actual_days, {}).get(
            devices, WHITELIST_BONUS_GB_BY_DAYS.get(actual_days, 0),
        )
    )
    lines = [
        "<b>Подписка</b>",
        "",
        f"{actual_days} дней · до {devices} устройств · безлимитный VPN",
    ]
    if whitelist_bonus_gb:
        lines.append(f"🌐 {whitelist_bonus_gb} ГБ белых списков в подарок")
    lines.append(f"<b>Итого: {price_rub:,} ₽</b>".replace(",", " "))
    if original > price_rub:
        lines.append(f"Скидка: <s>{original} ₽</s> → {price_rub} ₽")
    if data.get("promo_mismatch"):
        lines.append("Промокод не подходит к этому сроку.")
    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def _payment_method_text(data: dict) -> str:
    """Show the order, free white-list allowance and provider-specific billing terms."""
    from constants import WHITELIST_BONUS_GB_BY_DAYS, WHITELIST_BONUS_GB_BY_DAYS_AND_DEVICES

    months = int(data["months"])
    devices = int(data["devices"])
    price_rub = int(data["price_rub"])
    actual_days = int(data.get("days") or months * 30)
    recurring_price, _ = get_price_for_months(months, devices)
    period = {1: "1 месяц", 3: "3 месяца", 6: "6 месяцев", 12: "12 месяцев"}.get(months, f"{months} месяцев")
    price_label = f"{price_rub:,}".replace(",", " ")
    recurring_interval = {1: "1 мес.", 3: "3 мес.", 6: "6 мес.", 12: "12 мес."}.get(months, period)
    bonus_days = max(0, actual_days - months * 30)
    whitelist_bonus_gb = int(
        WHITELIST_BONUS_GB_BY_DAYS_AND_DEVICES.get(actual_days, {}).get(
            devices, WHITELIST_BONUS_GB_BY_DAYS.get(actual_days, 0),
        )
    )

    order_lines = [
        f"<b>{period} · до {devices} устройств</b>",
        "🔑 Безлимитный VPN-трафик"
    ]
    if whitelist_bonus_gb:
        order_lines.append(f"🌐 {whitelist_bonus_gb} ГБ белых списков в подарок")
    original = int(data.get("original_price") or price_rub)
    if original > price_rub:
        order_lines.append(f"Промокод: −{original - price_rub} ₽")
    if bonus_days:
        order_lines.append(f"🎁 +{bonus_days} бонусных дней")
    order_lines.append(f"<b>К оплате: {price_label} ₽</b>")

    order_text = "<blockquote>" + "\n".join(order_lines) + "</blockquote>"
    if data.get("autorenew_enabled", True):
        recurring_label = f"{recurring_price:,}".replace(",", " ")
        if months == 1:
            renewal_copy = (
                f"🔄 <b>ЮKassa:</b> автопродление — {recurring_label} ₽ каждые 30 дней "
                "при сохранении способа оплаты. Отключить автопродление можно в любое время в разделе «Подписка»."
            )
        else:
            renewal_copy = (
                f"🔄 <b>ЮKassa:</b> автопродление — {recurring_label} ₽ за {recurring_interval} "
                "при сохранении способа оплаты. Отключить автопродление можно в любое время в разделе «Подписка»."
            )
        billing_text = "\n\n" + renewal_copy
    else:
        billing_text = "\n\nРазовая оплата · без автосписаний."

    legal_text = (
        "Оплачивая подписку, вы соглашаетесь с <a href='https://telegra.ph/Publichnaya-oferta-na-okazanie-uslug-ByMeVPN-10-25'>Оферта</a> · "
        "<a href='https://telegra.ph/Politika-v-otnoshenii-obrabotki-personalnyh-dannyh-ByMeVPN-10-25'>Политика конфиденциальности</a>"
    )
    return order_text + billing_text + "\n\n" + legal_text

def _checkout_confirmation_text(data: dict) -> str:
    """Compatibility wrapper for callers using the previous helper name."""
    return _payment_method_text(data)


async def _show_checkout(
    bot: Bot, callback: CallbackQuery, state: FSMContext, data: dict | None = None,
) -> None:
    """Show the selected order and prefetch direct provider links for one-screen checkout."""
    view = data or await state.get_data()
    if not view or any(view.get(field) is None for field in ("months", "devices", "price_rub", "days")):
        params = await _get_checkout_params(state, callback.from_user.id)
        if not params:
            await _ask_tariff_again(bot, callback)
            return
        view = {**view, **params}

    months = int(view["months"])
    devices = validate_device_limit(view["devices"])
    price_rub = int(view["price_rub"])
    display = {**view, "months": months, "devices": devices, "price_rub": price_rub}
    provider_urls = await _checkout_provider_urls(bot, callback.from_user.id, state, display)
    await send_with_photo(
        bot, callback,
        _payment_method_text(display),
        payment_provider_kb(
            price_rub, months=months, devices=devices, provider_urls=provider_urls,
        ),
        photo=PAYMENT,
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
    try:
        from growth_experiments import record_trial_cta_click
        await record_trial_cta_click(int(callback.from_user.id), target="tariffs")
    except Exception as exc:
        logger.debug("Tariff CTA experiment analytics unavailable (%s)", type(exc).__name__)
    if await _block_unresolved_access_payment(callback, bot):
        return
    await state.set_state(BuyFlow.choosing_period)

    # Keep an activated promotion visible when the customer returns to tariffs.
    data = await state.get_data()
    promo_info = data.get("promo_info") or {}
    promo_discount = data.get("promo_discount", 0)
    promo_binding = promo_info.get("tariff_binding")
    renew_key_id = data.get("renew_key_id")
    devices = (
        validate_device_limit(data.get("devices", DEFAULT_DEVICE_LIMIT))
        if renew_key_id else DEFAULT_DEVICE_LIMIT
    )
    await _state_update_data(state, devices=devices)
    from database import log_analytics_event
    await log_analytics_event(callback.from_user.id, "tariffs_viewed", devices=devices)

    text = (
        _promo_tariff_intro(devices, promo_info)
        if promo_info else _tariff_intro(devices, renewal=bool(renew_key_id), promo_binding=promo_binding)
    )
    await send_with_photo(
        bot, callback,
        text,
        tariff_selection_kb(
            devices=devices,
            discount_percent=promo_discount,
            promo_tariff_months=promo_binding,
            promo_info=promo_info or None,
        ),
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
    promo_info = data.get("promo_info") or {}
    promo_discount = data.get("promo_discount", 0)
    promo_binding = promo_info.get("tariff_binding")
    await _state_update_data(state, devices=devices)

    renew_key_id = data.get("renew_key_id")
    text = (
        _promo_tariff_intro(devices, promo_info)
        if promo_info else _tariff_intro(devices, renewal=bool(renew_key_id), promo_binding=promo_binding)
    )
    await send_with_photo(
        bot, callback,
        text,
        tariff_selection_kb(
            devices=devices,
            discount_percent=promo_discount,
            promo_tariff_months=promo_binding,
            promo_info=promo_info or None,
        ),
        photo=RENEWAL if renew_key_id else PLANS,
    )


@router.callback_query(F.data.startswith("tariff_"))
async def cb_select_tariff(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await safe_answer(callback)
    if await _block_unresolved_access_payment(callback, bot):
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
            await _state_update_data(state, promo_info={}, promo_code="", promo_discount=0, price_rub=None, days=None)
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

    await _state_update_data(state, 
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

async def _state_update_data(state, *args, **kwargs):
    """Call FSM update_data when available; tests may pass lightweight state mocks."""
    updater = getattr(state, "update_data", None)
    if updater is None:
        return None
    return await updater(*args, **kwargs)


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
            await _state_update_data(state, promo_info={}, promo_code="", promo_discount=0, price_rub=None, days=None)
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
        await _state_update_data(state, price_rub=None, days=None)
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


async def _create_yookassa_checkout_link(user_id: int, params: dict) -> tuple[str, bool, str]:
    """Create one durable YooKassa checkout link, serialized by an order lease."""
    price_rub = int(params["price_rub"])
    days = int(params["days"])
    months = int(params["months"])
    devices = validate_device_limit(params["devices"])
    promo_code = str(params.get("promo_code") or "")
    save_payment_method = bool(params.get("autorenew_enabled", True))
    next_charge_rub, next_charge_days = get_price_for_months(months, devices)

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
        return "", save_payment_method, ""
    if not lease:
        logger.info("YooKassa checkout already in progress for user %s", user_id)
        return "", save_payment_method, ""

    recurring_checkout = save_payment_method
    invoice_id = ""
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
                **({
                    "paid_trial": "1",
                    "trial_claim_id": str(params["trial_claim_id"]),
                } if params.get("paid_trial") and params.get("trial_claim_id") else {}),
            },
            save_payment_method=save_payment_method,
            return_payment_details=True,
            idempotency_key=lease["idempotency_key"],
            return_url=str(params.get("return_url") or "") or None,
        )
        if isinstance(created, dict):
            url = str(created.get("payment_url") or "")
            invoice_id = str(created.get("payment_id") or "")
            recurring_checkout = bool(created.get("recurring_requested", save_payment_method))
        else:
            url = str(created or "")
    except Exception as exc:
        logger.error("YooKassa checkout failed for user %d (%s)", user_id, type(exc).__name__)
        url = ""
    finally:
        await release_yookassa_checkout_attempt(user_id, lease["token"])
    return url, recurring_checkout, invoice_id


async def _create_crypto_checkout_link(user_id: int, params: dict) -> tuple[str, str]:
    """Create one CryptoBot invoice bound to the exact order. Returns (url, error)."""
    price_rub = int(params["price_rub"])
    days = int(params["days"])
    devices = validate_device_limit(params["devices"])
    promo_code = str(params.get("promo_code") or "")
    try:
        result = await create_crypto_payment(
            price_rub, f"ByMeVPN {days} дней ({devices} устр.)", user_id, days, devices,
            promo_code=promo_code,
        )
    except Exception as exc:
        logger.error("Crypto Pay checkout failed for user %d (%s)", user_id, type(exc).__name__)
        result = None
    if not result:
        return "", "provider"
    url, invoice_id = result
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
        return "", "storage"
    return str(url or ""), ""


async def _create_stars_checkout_link(bot: Bot, user_id: int, params: dict) -> str:
    """Create a direct Telegram Stars invoice link for one-screen checkout."""
    creator = getattr(bot, "create_invoice_link", None)
    if not callable(creator):
        return ""
    price_rub = int(params["price_rub"])
    days = int(params["days"])
    months = int(params["months"])
    devices = validate_device_limit(params["devices"])
    promo_code = str(params.get("promo_code") or "")
    payload = f"stars_{user_id}_{days}_{devices}_{months}_{promo_code}_{int(time.time())}"
    try:
        url = await creator(
            title=f"ByMeVPN — {days} дней",
            description=f"Подписка на {days} дней, до {devices} устройств",
            payload=payload,
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=f"VPN на {days} дней", amount=price_rub)],
        )
    except Exception as exc:
        logger.warning("Telegram Stars invoice link failed for user %d (%s)", user_id, type(exc).__name__)
        return ""
    url = str(url or "")
    if not url.startswith("https://"):
        return ""
    return url


async def _record_checkout_started_once(user_id: int, view: dict, provider_urls: dict[str, str]) -> None:
    """Record checkout when a valid provider invoice link has actually been prepared."""
    providers = sorted(provider for provider, url in provider_urls.items() if url)
    if not providers:
        return
    try:
        from database import log_analytics_event_once
        months = int(view.get("months") or 0)
        devices = int(view.get("devices") or 0)
        await log_analytics_event_once(
            user_id,
            "checkout_started",
            details=f"{months}m/{devices} devices; invoices={','.join(providers)}",
        )
    except Exception as exc:
        logger.warning("Could not record prepared checkout for user %s (%s)", user_id, type(exc).__name__)


async def _checkout_provider_urls(bot: Bot, user_id: int, state: FSMContext, view: dict) -> dict[str, str]:
    """Prefetch direct payment links for this exact order so checkout stays one screen.

    The cache is keyed by the full order and consent choice. If a provider is
    slow or unavailable, its button falls back to creating the invoice on tap.
    """
    cache_key = _provider_link_cache_key(view)
    try:
        state_data = await state.get_data()
    except Exception:
        state_data = {}
    cache = state_data.get("checkout_provider_links") if isinstance(state_data, dict) else None
    cached = cache.get(cache_key) if isinstance(cache, dict) else None
    if isinstance(cached, dict):
        cached_urls = {
            "yookassa": str(cached.get("yookassa") or ""),
            "crypto": str(cached.get("crypto") or ""),
            "stars": str(cached.get("stars") or ""),
        }
        await _record_checkout_started_once(user_id, view, cached_urls)
        return cached_urls

    yookassa_url = ""
    crypto_url = ""
    stars_url = ""
    try:
        results = await asyncio.wait_for(
            asyncio.gather(
                _create_yookassa_checkout_link(user_id, view),
                _create_crypto_checkout_link(user_id, view),
                _create_stars_checkout_link(bot, user_id, view),
                return_exceptions=True,
            ),
            timeout=8.0,
        )
    except asyncio.TimeoutError:
        logger.warning("Checkout link prefetch timed out for user %s; using tap-to-pay fallback", user_id)
        results = [Exception("timeout"), Exception("timeout"), Exception("timeout")]
    if len(results) == 3:
        yk_result, crypto_result, stars_result = results
        if isinstance(yk_result, tuple) and yk_result and str(yk_result[0]).startswith("https://"):
            yookassa_url = str(yk_result[0])
        if isinstance(crypto_result, tuple) and crypto_result and str(crypto_result[0]).startswith("https://"):
            crypto_url = str(crypto_result[0])
        if isinstance(stars_result, str) and stars_result.startswith("https://"):
            stars_url = stars_result

    entry = {"yookassa": yookassa_url, "crypto": crypto_url, "stars": stars_url}
    await _record_checkout_started_once(user_id, view, entry)
    try:
        cache = dict(cache) if isinstance(cache, dict) else {}
        cache[cache_key] = entry
        if len(cache) > 8:
            cache = dict(list(cache.items())[-8:])
        updater = getattr(state, "update_data", None)
        if callable(updater):
            await updater(checkout_provider_links=cache)
    except Exception:
        logger.debug("Could not cache checkout provider links for user %s", user_id, exc_info=True)
    return entry


@router.callback_query(F.data == "checkout_payment")
async def cb_checkout_payment(callback: CallbackQuery, bot: Bot, state: FSMContext):
    """Refresh the one-screen checkout; invoices are created only after provider selection."""
    await safe_answer(callback)
    if await _block_unresolved_access_payment(callback, bot):
        return
    params = await _get_checkout_params(state, callback.from_user.id)
    if not params:
        await _ask_tariff_again(bot, callback)
        return
    await _show_checkout(bot, callback, state, {**(await state.get_data()), **params})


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
async def cb_checkout_resume(callback: CallbackQuery, bot: Bot, state: FSMContext):
    """Restore a saved plan, recalculate today's price and show checkout without charging."""
    await safe_answer(callback)
    from database import get_checkout_draft, get_key_by_id

    try:
        draft = await get_checkout_draft(callback.from_user.id, max_age=7 * 86400)
    except Exception:
        logger.exception("Could not restore checkout draft for user %s", callback.from_user.id)
        draft = None
    if not draft:
        await _ask_tariff_again(bot, callback)
        return

    months = int(draft["months"])
    devices = validate_device_limit(draft["devices"])
    renew_key_id = int(draft.get("renew_key_id") or 0) or None
    if renew_key_id:
        key = await get_key_by_id(renew_key_id)
        if not key or int(key.get("user_id") or 0) != int(callback.from_user.id):
            await _ask_tariff_again(bot, callback)
            return

    # A saved draft stores no amount or promo authorization. Recalculate from
    # the current price catalogue and require a fresh provider choice.
    price_rub, days = get_price_for_months(months, devices)
    data = {
        "months": months,
        "devices": devices,
        "renew_key_id": renew_key_id,
        "price_rub": price_rub,
        "days": days,
        "promo_info": {},
        "promo_code": "",
        "promo_discount": 0,
        "autorenew_enabled": True,
        "checkout_autorenew_disclosed": True,
        "original_price": price_rub,
    }
    await state.set_state(BuyFlow.choosing_period)
    await _state_update_data(state, **data)
    await _show_checkout(bot, callback, state, data)


@router.callback_query(F.data.startswith("period_"))
async def cb_select_period_legacy(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await safe_answer(callback)
    await send_with_photo(
        bot, callback,
        _tariff_intro(DEFAULT_DEVICE_LIMIT),
        tariff_selection_kb(),
        photo=PLANS,
    )


# ---------------------------------------------------------------------------
# Payment: Telegram Stars  (Stars = rubles, 1:1, intentional)
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "pay_stars")
async def cb_pay_stars(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await safe_answer(callback)
    if await _block_unresolved_access_payment(callback, bot):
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
    stars_url = await _create_stars_checkout_link(bot, user_id, params)
    if stars_url:
        from database import log_analytics_event
        await log_analytics_event(
            user_id, "checkout_started", tariff=f"{months}m", devices=devices,
            amount=price_rub, payment_provider="stars",
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text=f"Оплатить через Telegram Stars · {stars}",
                url=stars_url,
                icon_custom_emoji_id=ICON_IDS["stars"],
                style="primary",
            )],
            [InlineKeyboardButton(text="← К заказу", callback_data="checkout_payment")],
        ])
        await _edit_checkout_message(
            bot, callback,
            "<b>Оплата через Telegram Stars</b>\n\n"
            f"К оплате: <b>{stars} Stars</b>\n"
            f"Срок: {days} дней · Устройств: до {devices}\n\n"
            "Нажмите кнопку ниже, чтобы открыть оплату.",
            kb,
        )
        return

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
            await send_with_photo(
                bot, callback,
                "<b>Оплата через Telegram Stars</b>\n\nНе удалось создать счёт. Попробуйте ещё раз.",
                payment_provider_kb(price_rub, months=months, devices=devices),
                photo=PAYMENT,
            )
        except Exception as msg_error:
            logger.error("Failed to send error message to user %d: %s", user_id, msg_error)


async def _edit_checkout_message(bot: Bot, callback: CallbackQuery, text: str, markup) -> None:
    """Edit the current payment screen, replacing it only if Telegram cannot edit it."""
    editor = getattr(callback.message, "edit_text", None)
    if callable(editor):
        try:
            await editor(text, reply_markup=markup, parse_mode="HTML")
            return
        except Exception:
            logger.debug("Could not edit payment screen in place; replacing it", exc_info=True)
    await send_with_photo(bot, callback, text, markup, photo=PAYMENT)


# ---------------------------------------------------------------------------
# Paid introductory subscription
# ---------------------------------------------------------------------------


async def _prepare_paid_trial_provider_checkout(
    bot: Bot, user_id: int, claim_id: str, provider: str,
) -> dict:
    """Create or reuse one durable provider invoice for the reserved trial."""
    from database import (
        begin_trial_claim_checkout,
        finish_trial_claim_checkout,
        abandon_trial_claim_checkout,
        add_crypto_pending,
    )

    checkout = await begin_trial_claim_checkout(user_id, claim_id, provider)
    if not checkout:
        raise RuntimeError("Trial claim reservation is unavailable")
    if not checkout.get("newly_created"):
        return checkout

    payment_url = ""
    invoice_id = ""
    auto_renew = False

    if provider == "yookassa":
        params = {
            "price_rub": 10, "days": 7, "months": 1, "devices": 2,
            "promo_code": "", "renew_key_id": None,
            "autorenew_enabled": True, "paid_trial": True,
            "trial_claim_id": claim_id,
        }
        payment_url, recurring, invoice_id = await _create_yookassa_checkout_link(user_id, params)
        if not payment_url or not invoice_id:
            raise RuntimeError("YooKassa checkout URL or invoice ID unavailable")
        auto_renew = bool(recurring)

    elif provider == "cryptobot":
        from payments import create_crypto_payment, CryptoPayCreateError

        external_payload = f"trial:{user_id}:{claim_id}"
        try:
            result = await create_crypto_payment(
                10,
                "ByMeVPN — пробный тариф на 7 дней",
                user_id,
                7,
                2,
                external_payload=external_payload,
                raise_errors=True,
            )
        except CryptoPayCreateError as exc:
            if not exc.outcome_unknown:
                await abandon_trial_claim_checkout(user_id, claim_id, provider)
            raise
        if not result:
            await abandon_trial_claim_checkout(user_id, claim_id, provider)
            raise RuntimeError("CryptoBot did not return an invoice")

        payment_url, invoice_id = map(str, result)
        if not payment_url.startswith("https://") or not invoice_id:
            raise RuntimeError("CryptoBot returned an invalid invoice")
        saved = await add_crypto_pending(
            invoice_id,
            user_id,
            7,
            2,
            10,
            payload=external_payload,
        )
        if saved is False:
            raise RuntimeError("CryptoBot invoice was not persisted")

    else:  # Telegram Stars
        creator = getattr(bot, "create_invoice_link", None)
        if not callable(creator):
            await abandon_trial_claim_checkout(user_id, claim_id, provider)
            raise RuntimeError("Telegram Stars invoice link is unavailable")

        invoice_payload = f"trialstars:{user_id}:{claim_id}:{int(time.time())}"
        payment_url = str(await creator(
            title="ByMeVPN — 7 дней",
            description="Пробный доступ на 7 дней, до 2 устройств",
            payload=invoice_payload,
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label="Пробный тариф на 7 дней", amount=10)],
        ) or "")
        if not payment_url.startswith("https://"):
            await abandon_trial_claim_checkout(user_id, claim_id, provider)
            raise RuntimeError("Telegram Stars did not return an invoice URL")
        invoice_id = invoice_payload

    if not await finish_trial_claim_checkout(
        user_id,
        claim_id,
        provider,
        payment_url,
        provider_payment_id=invoice_id,
        auto_renew=auto_renew,
    ):
        raise RuntimeError("Trial checkout was not durably saved")

    return {
        "claim_id": claim_id,
        "user_id": user_id,
        "provider": provider,
        "status": "ready",
        "payment_url": payment_url,
        "provider_payment_id": invoice_id,
        "auto_renew": auto_renew,
    }


async def _edit_paid_trial_screen(bot: Bot, callback: CallbackQuery, text: str, markup) -> None:
    """Update the paid-trial screen in place when Telegram permits it."""
    message = getattr(callback, "message", None)
    if message is not None:
        editor = getattr(message, "edit_caption", None) if getattr(message, "photo", None) else getattr(message, "edit_text", None)
        if callable(editor):
            try:
                await editor(text, reply_markup=markup, parse_mode="HTML")
                return
            except Exception as exc:
                if "message is not modified" in str(exc).casefold():
                    return
                logger.debug("Could not edit paid trial screen in place", exc_info=True)
    await send_with_photo(bot, callback, text, markup, photo=PAYMENT)


async def _show_paid_trial_methods(
    bot: Bot, callback: CallbackQuery, user_id: int | None = None, claim_id: str | None = None,
) -> None:
    """Prepare all available trial payment links and show them on one screen."""
    user_id = int(user_id or callback.from_user.id)
    if not claim_id:
        from database import get_trial_claim_reservation
        reservation = await get_trial_claim_reservation(user_id)
        claim_id = str((reservation or {}).get("claim_id") or "")
    else:
        claim_id = str(claim_id)

    if not claim_id:
        await send_with_photo(
            bot, callback,
            "<b>Не удалось открыть пробный тариф</b>\nОбратитесь в поддержку.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Поддержка", url=support_url("payment"))],
                [InlineKeyboardButton(text="Назад", callback_data="back_to_menu", icon_custom_emoji_id=ICON_IDS["back"])],
            ]),
            photo=PAYMENT,
        )
        return

    providers = ("yookassa", "stars", "cryptobot")
    prepared = await asyncio.gather(*(
        _prepare_paid_trial_provider_checkout(bot, user_id, claim_id, provider)
        for provider in providers
    ), return_exceptions=True)
    for provider, result in zip(providers, prepared):
        if isinstance(result, Exception):
            logger.warning(
                "Could not prepare paid trial %s checkout for user %d (%s)",
                provider, user_id, type(result).__name__,
            )

    from database import get_trial_claim_checkouts
    try:
        checkouts = await get_trial_claim_checkouts(user_id, claim_id)
    except Exception:
        logger.exception("Could not load paid trial provider links for user %d", user_id)
        checkouts = []

    checkout_by_provider = {str(item.get("provider")): item for item in checkouts}
    labels = {
        "yookassa": ("ЮKassa · 10 ₽", ICON_IDS["card"]),
        "stars": ("Telegram Stars · 10", ICON_IDS["stars"]),
        "cryptobot": ("CryptoBot · 10 ₽", ICON_IDS["crypto"]),
    }
    rows = []
    for provider in providers:
        label, icon = labels[provider]
        checkout = checkout_by_provider.get(provider) or {}
        url = str(checkout.get("payment_url") or "")
        if checkout.get("status") == "ready" and url.startswith("https://"):
            rows.append([InlineKeyboardButton(
                text=label, url=url, style="primary", icon_custom_emoji_id=icon,
            )])
        elif not checkout or checkout.get("status") != "creating":
            rows.append([InlineKeyboardButton(
                text=label, callback_data=f"paid_trial_provider:{provider}",
                style="primary", icon_custom_emoji_id=icon,
            )])
        else:
            rows.append([InlineKeyboardButton(
                text=f"{label} · готовится", callback_data=f"paid_trial_provider:{provider}",
                icon_custom_emoji_id=icon,
            )])

    rows.append([InlineKeyboardButton(
        text="Назад", callback_data="back_to_menu",
        icon_custom_emoji_id=ICON_IDS["back"],
    )])
    text = (
        "<b>Пробный доступ · 7 дней за 10 ₽</b>\n\n"
        "<blockquote>🔑 До 2 устройств · безлимитный трафик.\n"
        "🎁 Белые списки · +3 ГБ в подарок.</blockquote>\n\n"
        "<blockquote><b>К оплате сейчас — 10 ₽.</b>\n"
        "ЮKassa: затем 119 ₽ за 30 дней при сохранении способа оплаты. Автопродление можно отключить в «Подписке».\n"
        "Stars и CryptoBot — разовая оплата.</blockquote>\n\n"
        "Доступ включится автоматически после оплаты.\n"
        "Выберите один способ оплаты."
    )
    await _edit_paid_trial_screen(
        bot, callback, text, InlineKeyboardMarkup(inline_keyboard=rows),
    )


async def _resume_paid_trial_reservation(
    bot: Bot, callback: CallbackQuery, user_id: int, pending: dict,
) -> str:
    """Recover a claimed trial without leaving an unactionable dead end.

    Returns ``released`` only after proving the previous checkout was canceled
    or was never bound to a provider invoice. Otherwise renders a direct
    payment/check/support action and returns ``handled``.
    """
    from database import (
        delete_yookassa_pending, get_yookassa_pending_records_by_user,
        release_trial_claim,
    )
    from payments import get_yookassa_payment

    claim_id = str((pending or {}).get("claim_id") or "")
    created_at = int((pending or {}).get("created_at") or 0)
    if not claim_id:
        await send_with_photo(
            bot, callback,
            "<b>Проверяем пробный тариф</b>\n\n"
            "Нажмите «Проверить ещё раз». Если оплата уже прошла, доступ откроется автоматически.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Проверить ещё раз", callback_data="paid_trial", style="primary", icon_custom_emoji_id=ICON_IDS["refresh"])],
                [InlineKeyboardButton(text="Поддержка по оплате", url=support_url("payment"))],
            ]),
            photo=PAYMENT,
        )
        return "handled"

    try:
        from database import get_trial_claim_checkouts
        checkouts = await get_trial_claim_checkouts(user_id, claim_id)
    except Exception:
        logger.exception("Could not load persisted trial checkouts for user %d", user_id)
        checkouts = []
    if checkouts:
        await _show_paid_trial_methods(bot, callback, user_id, claim_id)
        return "handled"

    try:
        records = await get_yookassa_pending_records_by_user(user_id)
    except Exception:
        logger.exception("Could not load pending checkouts for trial user %d", user_id)
        records = None

    if records is not None:
        provider_unavailable = False
        for record in records:
            payment_id = str(record.get("payment_id") or "")
            if not payment_id:
                continue
            try:
                payment = await get_yookassa_payment(payment_id)
            except Exception:
                payment = None
            if not isinstance(payment, dict):
                # Trial invoices use days=7 and amount=10. If a matching
                # provider lookup failed, keep the claim instead of risking a
                # second invoice for an already-started payment.
                if int(record.get("days") or 0) == 7 and int(record.get("amount_rub") or 0) == 10:
                    provider_unavailable = True
                continue
            metadata = payment.get("metadata") or {}
            if (
                str(metadata.get("trial_claim_id") or "") != claim_id
                or str(metadata.get("user_id") or "") != str(user_id)
            ):
                continue
            status = str(payment.get("status") or "")
            if status == "succeeded":
                await send_with_photo(
                    bot, callback,
                    "<b>Оплата пробного тарифа получена</b>\n\n"
                    "Подтверждаем платёж и открываем доступ. Статус обновится автоматически; "
                    "можно проверить его кнопкой ниже.",
                    InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="Проверить статус", callback_data="paid_trial", style="primary", icon_custom_emoji_id=ICON_IDS["refresh"])],
                        [InlineKeyboardButton(text="Поддержка по оплате", url=support_url("payment"))],
                    ]),
                    photo=PAYMENT,
                )
                return "handled"
            if status in {"pending", "waiting_for_capture"}:
                confirmation = payment.get("confirmation") or {}
                url = str(confirmation.get("confirmation_url") or "")
                if url.startswith("https://"):
                    rows = [
                        [InlineKeyboardButton(
                            text="Продолжить оплату 10 ₽", url=url,
                            style="primary", icon_custom_emoji_id=ICON_IDS["card"],
                        )],
                        [InlineKeyboardButton(text="Я оплатил · проверить", callback_data="paid_trial", icon_custom_emoji_id=ICON_IDS["refresh"])],
                        [InlineKeyboardButton(text="Поддержка по оплате", url=support_url("payment"))],
                    ]
                    text = (
                        "<b>Пробный тариф · 7 дней</b>\n\n"
                        "Оплата уже подготовлена: <b>10 ₽</b> сейчас, далее <b>119 ₽</b> "
                        "за следующие 30 дней.\n\n"
                        "Продолжите оплату по кнопке ниже — после подтверждения доступ откроется автоматически."
                    )
                else:
                    rows = [
                        [InlineKeyboardButton(text="Проверить оплату", callback_data="paid_trial", style="primary", icon_custom_emoji_id=ICON_IDS["refresh"])],
                        [InlineKeyboardButton(text="Поддержка по оплате", url=support_url("payment"))],
                    ]
                    text = (
                        "<b>Счёт на пробный тариф уже создан</b>\n\n"
                        "Если вы ещё не оплатили, откройте поддержку — поможем получить ссылку на оплату. "
                        "Если оплата прошла, доступ откроется автоматически."
                    )
                await send_with_photo(
                    bot, callback, text,
                    InlineKeyboardMarkup(inline_keyboard=rows), photo=PAYMENT,
                )
                return "handled"
            if status == "canceled":
                try:
                    await delete_yookassa_pending(payment_id)
                except Exception:
                    logger.warning("Could not clear canceled trial checkout for user %d", user_id)
                if await release_trial_claim(user_id, claim_id):
                    return "released"
                await send_with_photo(
                    bot, callback,
                    "<b>Прошлый счёт отменён</b>\n\n"
                    "Можно оформить пробный тариф заново одной кнопкой.",
                    InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="Оформить заново", callback_data="paid_trial", style="primary")],
                        [InlineKeyboardButton(text="Поддержка по оплате", url=support_url("payment"))],
                    ]),
                    photo=PAYMENT,
                )
                return "handled"
            await send_with_photo(
                bot, callback,
                "<b>Оплата пробного тарифа проверяется</b>\n\n"
                "Провайдер ещё не подтвердил статус. Попробуйте проверить ещё раз или напишите в поддержку.",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Проверить ещё раз", callback_data="paid_trial", style="primary", icon_custom_emoji_id=ICON_IDS["refresh"])],
                    [InlineKeyboardButton(text="Поддержка по оплате", url=support_url("payment"))],
                ]),
                photo=PAYMENT,
            )
            return "handled"
        if provider_unavailable:
            await send_with_photo(
                bot, callback,
                "<b>Проверяем оплату пробного тарифа</b>\n\n"
                "Провайдер пока не ответил. Повторите проверку через минуту — "
                "если оплата прошла, доступ откроется автоматически.",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Проверить ещё раз", callback_data="paid_trial", style="primary", icon_custom_emoji_id=ICON_IDS["refresh"])],
                    [InlineKeyboardButton(text="Поддержка по оплате", url=support_url("payment"))],
                ]),
                photo=PAYMENT,
            )
            return "handled"

    # No provider invoice matches this reservation. A fresh reservation may
    # still be creating its checkout; only an aged, unbound claim is released.
    if created_at and int(time.time()) - created_at < 60:
        await send_with_photo(
            bot, callback,
            "<b>Готовим оплату пробного тарифа</b>\n\n"
            "Обычно это занимает несколько секунд. Нажмите «Проверить ещё раз».",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Проверить ещё раз", callback_data="paid_trial", style="primary", icon_custom_emoji_id=ICON_IDS["refresh"])],
                [InlineKeyboardButton(text="Поддержка по оплате", url=support_url("payment"))],
            ]),
            photo=PAYMENT,
        )
        return "handled"
    if await release_trial_claim(user_id, claim_id):
        return "released"
    await send_with_photo(
        bot, callback,
        "<b>Пробный тариф уже оформляется</b>\n\n"
        "Повторный счёт не создаём. Нажмите «Проверить ещё раз» или напишите в поддержку.",
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Проверить ещё раз", callback_data="paid_trial", style="primary", icon_custom_emoji_id=ICON_IDS["refresh"])],
            [InlineKeyboardButton(text="Поддержка по оплате", url=support_url("payment"))],
        ]),
        photo=PAYMENT,
    )
    return "handled"



@router.callback_query(F.data.startswith("paid_trial_provider:"))
async def cb_paid_trial_provider(callback: CallbackQuery, bot: Bot):
    """Retry a provider preparation while keeping all trial payment options visible."""
    await safe_answer(callback)
    if await _block_unresolved_access_payment(callback, bot):
        return

    provider = str((callback.data or "").split(":", 1)[1]).strip().lower()
    if provider not in {"yookassa", "cryptobot", "stars"}:
        await callback.answer("Способ оплаты недоступен.", show_alert=True)
        return

    from database import get_trial_claim_reservation
    reservation = await get_trial_claim_reservation(callback.from_user.id)
    claim_id = str((reservation or {}).get("claim_id") or "")
    if not claim_id:
        await send_with_photo(
            bot, callback, "Сначала оформите пробный тариф.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Пробный тариф", callback_data="paid_trial", style="primary")],
            ]),
            photo=PAYMENT,
        )
        return

    await _show_paid_trial_methods(bot, callback, callback.from_user.id, claim_id)


@router.callback_query(F.data == "paid_trial")
async def cb_paid_trial(callback: CallbackQuery, bot: Bot):
    """Offer one 7-day paid introductory period with three payment methods."""
    await safe_answer(callback)
    user_id = int(callback.from_user.id)
    try:
        from growth_experiments import record_trial_cta_click
        await record_trial_cta_click(user_id)
    except Exception as exc:
        logger.debug("Trial CTA click analytics unavailable (%s)", type(exc).__name__)
    if await _block_unresolved_access_payment(callback, bot):
        return

    from database import (
        has_trial_used,
        has_ever_had_key,
        get_user_keys,
        has_active_subscription,
        get_trial_claim_reservation,
        reserve_trial_claim,
    )
    try:
        trial_used, ever_had_key, keys, active = await asyncio.gather(
            has_trial_used(user_id),
            has_ever_had_key(user_id),
            get_user_keys(user_id),
            has_active_subscription(user_id),
        )
        if trial_used or ever_had_key or keys or active:
            await send_with_photo(
                bot,
                callback,
                "<b>Пробный тариф доступен только новым пользователям</b>\n\n"
                "Выберите обычную подписку, чтобы подключить ByMeVPN.",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(
                        text="Тарифы и цены",
                        callback_data="buy_vpn",
                        style="primary",
                        icon_custom_emoji_id=ICON_IDS["plans"],
                    )],
                    [InlineKeyboardButton(text="Поддержка", url=support_url("subscription"))],
                ]),
                photo=PLANS,
            )
            return

        from xui_client import get_xui_client_details
        panel_client = await get_xui_client_details(user_id, strict=True)
        if panel_client:
            expiry = int(panel_client.get("expiry_time") or 0) // 1000
            if expiry > int(time.time()) or panel_client.get("enable") is not False:
                await send_with_photo(
                    bot,
                    callback,
                    "Для этого аккаунта уже создан VPN-доступ. Откройте раздел «Подписка» или напишите в поддержку.",
                    InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="Подписка", callback_data="my_keys")],
                        [InlineKeyboardButton(text="Поддержка", url=support_url("subscription"))],
                    ]),
                    photo=PLANS,
                )
                return
    except Exception as exc:
        logger.warning(
            "Paid trial eligibility check failed for user %d (%s)",
            user_id, type(exc).__name__,
        )
        await send_with_photo(
            bot,
            callback,
            "Не удалось проверить доступность пробного тарифа. Попробуйте позже.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text="Повторить",
                    callback_data="paid_trial",
                    style="primary",
                    icon_custom_emoji_id=ICON_IDS["refresh"],
                )],
                [InlineKeyboardButton(text="Поддержка", url=support_url("subscription"))],
            ]),
            photo=PLANS,
        )
        return

    pending = await get_trial_claim_reservation(user_id)
    if pending:
        outcome = await _resume_paid_trial_reservation(bot, callback, user_id, pending)
        if outcome != "released":
            return

    claim_id = await reserve_trial_claim(user_id)
    if not claim_id:
        await send_with_photo(
            bot,
            callback,
            "Пробный тариф уже использован или его оформление проверяется. "
            "Проверьте статус или выберите обычную подписку.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text="Проверить статус",
                    callback_data="paid_trial",
                    style="primary",
                    icon_custom_emoji_id=ICON_IDS["refresh"],
                )],
                [InlineKeyboardButton(text="Тарифы и цены", callback_data="buy_vpn")],
                [InlineKeyboardButton(text="Поддержка", url=support_url("payment"))],
            ]),
            photo=PLANS,
        )
        return

    await _show_paid_trial_methods(bot, callback, user_id, str(claim_id))




# Payment: YooKassa
# ---------------------------------------------------------------------------

@router.callback_query(F.data.in_({"pay_yookassa", "pay_yookassa_autorenew"}))
async def cb_pay_yookassa(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await safe_answer(callback)
    if await _block_unresolved_access_payment(callback, bot):
        return
    params = await _get_checkout_params(state, callback.from_user.id)
    if not params:
        await _ask_tariff_again(bot, callback)
        return
    price_rub: int = params["price_rub"]
    charge_rub = price_rub
    days: int = params["days"]
    months: int = params["months"]
    devices: int = params["devices"]
    user_id = callback.from_user.id
    save_payment_method = bool(params.get("autorenew_enabled", True))
    next_charge_rub, next_charge_days = get_price_for_months(months, devices)
    url, recurring_checkout, _invoice_id = await _create_yookassa_checkout_link(user_id, params)

    if not url:
        await send_with_photo(
            bot, callback,
            "<b>Оплата через ЮKassa</b>\n\n"
            "Не удалось открыть страницу оплаты. Если вы уже оплатили заказ, дождитесь обновления статуса. "
            "Повторно оформлять заказ не нужно.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text="Проверить платёж", callback_data="checkout_check_payment",
                )],
                [InlineKeyboardButton(text="Поддержка", url=support_url("payment"))],
                [InlineKeyboardButton(text="Повторить оформление", callback_data=f"tariff_{months}_{devices}")],
                [InlineKeyboardButton(text="Оплатить через Telegram Stars", callback_data="pay_stars", )],
            ]),
            photo=PAYMENT,
        )
        return

    from database import log_analytics_event
    await log_analytics_event(
        user_id, "checkout_started", tariff=f"{months}m", devices=devices,
        amount=charge_rub, payment_provider="yookassa",
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"Оплатить через ЮKassa · {charge_rub} ₽", url=url)],
        [InlineKeyboardButton(text="← К заказу", callback_data="checkout_payment")],
    ])
    
    await _edit_checkout_message(
        bot, callback,
        f"<b>ЮKassa · {charge_rub} ₽</b>\n"
        f"<blockquote>{days} дней · до {devices} устройств</blockquote>\n"
        + (f"Далее — {next_charge_rub} ₽ каждые {next_charge_days} дней. "
           "Автопродление можно отключить в разделе «Подписка»."
           if recurring_checkout else "Разовая оплата. Автопродления нет."),
        kb,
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
        details = "Доступ активируется. Откройте раздел «Подписка», чтобы посмотреть статус. Повторно оформлять заказ не нужно."
    elif status in {"pending", "waiting_for_capture"}:
        title = "<b>Платёж обрабатывается</b>"
        details = "Платёж ещё обрабатывается. Статус обновится после подтверждения; повторно оформлять заказ не нужно."
    elif status == "canceled":
        title = "<b>Платёж отменён</b>"
        details = "По этому счёту списание не подтверждено. Вы можете вернуться к тарифам."
    elif pending:
        title = "<b>Статус оплаты временно недоступен</b>"
        details = "Платёж ещё проверяется. Попробуйте обновить статус позже. Если он уже прошёл, повторная оплата не потребуется."
    else:
        # This view must not manufacture a provider transaction after a timeout:
        # an invoice may exist at YooKassa without a local pending row.
        title = "<b>Платёж для проверки не найден</b>"
        details = "Пока не удалось найти подтверждение платежа. Если сумма уже отображается в банке, напишите в поддержку — мы проверим заказ."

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
    if await _block_unresolved_access_payment(callback, bot):
        return
    params = await _get_checkout_params(state, callback.from_user.id)
    if not params:
        await _ask_tariff_again(bot, callback)
        return
    price_rub: int = params["price_rub"]
    charge_rub = price_rub
    days: int = params["days"]
    months: int = params["months"]
    devices: int = params["devices"]
    user_id = callback.from_user.id

    url, error = await _create_crypto_checkout_link(user_id, params)
    if error == "provider":
        await safe_answer(
            callback,
            "CryptoBot временно недоступен. Выберите другой способ оплаты.",
            alert=True,
        )
        return
    if error == "storage" or not url:
        await send_with_photo(
            bot, callback,
            "<b>Оплата через CryptoBot</b>\n\n"
            "Не удалось сохранить заказ. Если оплата уже прошла, мы проверим её и поможем активировать доступ. "
            "Повторно оплачивать не нужно.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Написать в поддержку",
                                      url="https://t.me/ByMeVPNSupportBot")],
                [InlineKeyboardButton(text="← К тарифам", callback_data=f"devtier_{devices}")],
            ]),
            photo=PAYMENT,
        )
        return

    from database import log_analytics_event
    await log_analytics_event(
        user_id, "checkout_started", tariff=f"{months}m", devices=devices,
        amount=charge_rub, payment_provider="cryptobot",
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"Оплатить через CryptoBot · {charge_rub} ₽", url=url)],
        [InlineKeyboardButton(text="← К заказу", callback_data="checkout_payment")],
    ])
    
    await _edit_checkout_message(
        bot, callback,
        f"<b>CryptoBot · {charge_rub} ₽</b>\n"
        f"<blockquote>{days} дней · до {devices} устройств</blockquote>\n"
        "Разовая оплата. Доступ откроется после подтверждения.",
        kb,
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
        if str(pre.invoice_payload or "").startswith("wlstars:"):
            parts = str(pre.invoice_payload).split(":")
            if len(parts) != 2 or not parts[1].startswith("wl_"):
                return invalid
            return None
        if str(pre.invoice_payload or "").startswith("trialstars:"):
            trial_parts = str(pre.invoice_payload).split(":")
            if (
                len(trial_parts) != 4 or int(trial_parts[1]) != pre.from_user.id
                or int(pre.total_amount) != 10 or not trial_parts[3].isdigit()
            ):
                return invalid
            issued_at = int(trial_parts[3])
            now = int(time.time())
            if issued_at > now + 60 or now - issued_at > 48 * 60 * 60:
                return invalid
            return None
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
            elif str(pre.invoice_payload or "").startswith("wlstars:"):
                from whitelist_packages import validate_whitelist_stars_checkout
                error = await validate_whitelist_stars_checkout(pre)
            elif str(pre.invoice_payload or "").startswith("trialstars:"):
                _, raw_user_id, claim_id, _ = str(pre.invoice_payload).split(":")
                from database import get_trial_claim_reservation, get_trial_claim_checkout
                reservation = await get_trial_claim_reservation(pre.from_user.id)
                checkout = await get_trial_claim_checkout(pre.from_user.id, claim_id, provider="stars")
                if (
                    int(raw_user_id) != pre.from_user.id
                    or not reservation or reservation.get("claim_id") != claim_id
                    or not checkout or checkout.get("provider") != "stars"
                    or checkout.get("status") != "ready"
                    or checkout.get("provider_payment_id") != pre.invoice_payload
                ):
                    error = "Счёт пробного тарифа недействителен. Откройте бота и оформите его заново."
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



async def _process_paid_trial_stars_payment(
    message: Message, bot: Bot, payment, charge_id: str,
) -> None:
    """Fulfil a paid trial with idempotent billing and claim validation."""
    user_id = int(message.from_user.id)
    payload = str(payment.invoice_payload or "")
    try:
        parts = payload.split(":")
        if (
            len(parts) != 4
            or parts[0] != "trialstars"
            or int(parts[1]) != user_id
            or int(payment.total_amount) != 10
            or payment.currency != "XTR"
            or not parts[3].isdigit()
        ):
            raise ValueError("invalid trial invoice")
        claim_id = parts[2]
        issued_at = int(parts[3])
        now = int(time.time())
        if issued_at > now + 60 or now - issued_at > 48 * 60 * 60:
            raise ValueError("expired trial invoice")
    except Exception as exc:
        logger.error(
            "Stars trial payment %s has malformed invoice (%s)",
            charge_id, type(exc).__name__,
        )
        _, pay_db_id = await record_payment_idempotent(
            user_id=user_id,
            amount=int(payment.total_amount),
            currency="XTR",
            method="stars",
            days=0,
            payload=charge_id,
            status="recovery_required",
            tariff="Trial Stars payment — manual review",
            devices=2,
            provider="stars",
            provider_payment_id=charge_id,
        )
        if pay_db_id:
            from database import get_payment_by_id
            existing = await get_payment_by_id(pay_db_id)
            if existing and existing.get("status") == "success":
                return
            await update_payment_status(pay_db_id, "recovery_required")
        from config import ADMIN_ID
        try:
            await bot.send_message(
                ADMIN_ID,
                f"⚠️ Stars оплата пробника требует сверки: user <code>{user_id}</code>, "
                f"charge <code>{charge_id}</code>.",
                parse_mode="HTML",
            )
            await bot.send_message(
                user_id,
                "Оплата получена, но заказ требует проверки. Не оплачивайте повторно — обратитесь в @ByMeVPNSupportBot.",
            )
        except Exception:
            pass
        return

    is_new, pay_db_id = await record_payment_idempotent(
        user_id=user_id,
        amount=int(payment.total_amount),
        currency="XTR",
        method="stars",
        days=7,
        payload=charge_id,
        status="processing",
        tariff="Пробный тариф · 7 дней · 2 устройства",
        devices=2,
        provider="stars",
        provider_payment_id=charge_id,
    )
    if not is_new:
        from database import get_payment_by_id
        existing = await get_payment_by_id(pay_db_id) if pay_db_id else None
        status = existing.get("status") if existing else None
        # A duplicate Telegram update must never convert an already successful
        # payment back to recovery_required, nor race the first delivery.
        if status in {"success", "processing", "recovery_required"}:
            return
        if status != "failed":
            return
        await update_payment_status(pay_db_id, "processing")

    from database import get_trial_claim_reservation, get_trial_claim_checkout
    reservation = await get_trial_claim_reservation(user_id)
    checkout = await get_trial_claim_checkout(user_id, claim_id, provider="stars")
    if (
        not reservation
        or reservation.get("claim_id") != claim_id
        or not checkout
        or checkout.get("provider") != "stars"
        or checkout.get("status") != "ready"
        or checkout.get("provider_payment_id") != payload
    ):
        await update_payment_status(pay_db_id, "recovery_required")
        from config import ADMIN_ID
        try:
            await bot.send_message(
                ADMIN_ID,
                f"⚠️ Stars пробник {charge_id}: платёж есть, но резерв не совпал. Нужна ручная сверка.",
            )
            await bot.send_message(
                user_id,
                "Оплата получена, но требуется проверка заказа. Не оплачивайте повторно — обратитесь в @ByMeVPNSupportBot.",
            )
        except Exception:
            pass
        return

    from database import claim_trial_claim_fulfillment
    if not await claim_trial_claim_fulfillment(user_id, claim_id, "stars", payload):
        await update_payment_status(pay_db_id, "recovery_required")
        from config import ADMIN_ID
        try:
            await bot.send_message(
                ADMIN_ID,
                f"⚠️ Stars пробник {charge_id}: другая платёжная ссылка уже выбрана для выдачи. Нужна проверка/возврат.",
            )
            await bot.send_message(
                user_id,
                "Оплата получена, но пробный доступ уже оформляется по другому счёту. Не оплачивайте повторно; обратитесь в @ByMeVPNSupportBot для проверки платежа.",
            )
        except Exception:
            pass
        return

    success = await deliver_key(
        bot=bot,
        user_id=user_id,
        chat_id=message.chat.id,
        config_name=f"ByMeVPN_{user_id}",
        days=7,
        limit_ip=2,
        is_paid=True,
        amount=int(payment.total_amount),
        currency="XTR",
        method="stars",
        payload=charge_id,
        extend_existing=True,
    )
    if not success:
        await update_payment_status(pay_db_id, "recovery_required")
        return

    from database import complete_trial_claim
    if not await complete_trial_claim(user_id, claim_id):
        await update_payment_status(pay_db_id, "recovery_required")
        from config import ADMIN_ID
        try:
            await bot.send_message(
                ADMIN_ID,
                f"⚠️ Пробник Stars {charge_id} выдан, но claim не подтверждён; требуется сверка.",
            )
        except Exception:
            pass
        return

    await update_payment_status(pay_db_id, "success")
    from database import log_analytics_event_once
    await log_analytics_event_once(
        user_id, "paid_trial_activated", details=str(charge_id),
    )
    try:
        await message.delete()
    except Exception:
        pass


async def _process_successful_stars_payment(
    message: Message, bot: Bot, state: FSMContext, payment, charge_id: str
) -> None:
    user_id = message.from_user.id
    payload = payment.invoice_payload
    stars = payment.total_amount
    currency = payment.currency  # XTR
    if str(payload or "").startswith("wlstars:"):
        from whitelist_packages import process_whitelist_stars_payment
        await process_whitelist_stars_payment(message, bot, payment, charge_id)
        return
    if str(payload or "").startswith("trialstars:"):
        await _process_paid_trial_stars_payment(message, bot, payment, charge_id)
        return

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
                "<b>Оплата получена · доступ проверяется</b>\n\nНе оплачивайте повторно. Мы проверяем выдачу и сообщим, когда доступ будет готов. Если вопрос срочный: @ByMeVPNSupportBot",
                parse_mode="HTML",
            )
        except Exception:
            logger.debug("Could not send Stars recovery status to user %d", user_id)


# ---------------------------------------------------------------------------
# Promo Code Callback Handler (for button activation)
# ---------------------------------------------------------------------------

async def _activate_promo_code(\n    bot: Bot, target, state: FSMContext, code: str, *, force_tariff_selection: bool = False,\n) -> bool:
    """Validate a promotion and immediately continue to tariff choice or checkout."""
    code = code.strip().upper()
    user_id = target.from_user.id
    promo = await validate_promo_code(code)
    if not promo:
        await send_with_photo(
            bot, target,
            "<b>Промокод не найден или больше не действует</b>\n\n"
            "Проверьте ссылку или выберите тариф без скидки.",
            InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Посмотреть тарифы", callback_data="buy_vpn", style="primary"),
            ]]),
            photo=PROMO_CODE,
        )
        return False
    if await has_user_used_promo(code, user_id):
        await send_with_photo(
            bot, target,
            "<b>Этот промокод уже использован</b>\n\n"
            "Для аккаунта доступна обычная покупка подписки.",
            InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Посмотреть тарифы", callback_data="buy_vpn", style="primary"),
            ]]),
            photo=PROMO_CODE,
        )
        return False

    promo_info = {**promo, "code": code}
    promo_type = str(promo_info.get("promo_type") or "percent")
    discount_value = int(promo_info.get("discount_value") or 0)
    if force_tariff_selection:
        previous_data = await state.get_data()
        renew_key_id = previous_data.get("renew_key_id")
        renew_devices = (
            validate_device_limit(previous_data.get("devices", DEFAULT_DEVICE_LIMIT))
            if renew_key_id else None
        )
        await state.clear()
        if renew_key_id:
            await _state_update_data(
                state, renew_key_id=renew_key_id, devices=renew_devices,
            )
    current_data = await state.get_data()
    selected_months = current_data.get("months")
    binding = promo_info.get("tariff_binding")

    binding_matches = False
    if selected_months in (1, 3, 6, 12):
        try:
            binding_matches = binding is None or int(binding) == int(selected_months)
        except (TypeError, ValueError):
            binding_matches = False

    if selected_months in (1, 3, 6, 12) and binding_matches:
        months = int(selected_months)
        devices = validate_device_limit(current_data.get("devices", DEFAULT_DEVICE_LIMIT))
        original_price, days = get_price_for_months(months, devices)
        price_rub = original_price
        if promo_type == "percent":
            price_rub = round(price_rub * (100 - discount_value) / 100)
        elif promo_type == "fixed_rub":
            price_rub = max(0, price_rub - discount_value)
        elif promo_type == "free_days":
            days += discount_value
        else:
            await _show_promo_tariffs(bot, target, state, promo_info, code)
            return True

        display = {
            **current_data,
            "months": months,
            "devices": devices,
            "price_rub": price_rub,
            "days": days,
            "original_price": original_price,
            "promo_info": promo_info,
            "promo_code": code,
            "promo_discount": discount_value if promo_type == "percent" else 0,
            "promo_mismatch": False,
            "checkout_autorenew_disclosed": True,
            "autorenew_enabled": True,
        }
        await state.set_state(BuyFlow.choosing_period)
        await _state_update_data(state, **display)
        logger.info("Promo %s applied directly to checkout for user %s", code, user_id)
        await _show_checkout(bot, target, state, display)
        return True

    logger.info("Promo %s activated for user %s; opening discounted tariff selection", code, user_id)
    await _show_promo_tariffs(bot, target, state, promo_info, code)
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


async def _show_whitelist_gate(bot: Bot, callback: CallbackQuery) -> None:
    await send_with_photo(
        bot, callback,
        "🌐 <b>Белые списки</b>\n"
        "<blockquote>Обход глушилок и белых списков, иностранный трафик работает везде.\n\n"
        "🔑 Основной VPN-трафик безлимитный.</blockquote>\n\n"
        "Дополнительные пакеты трафика можно приобрести только при активной подписке ByMeVPN.",
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text="Тарифы и цены", callback_data="buy_vpn",
                style="primary", icon_custom_emoji_id=ICON_IDS["plans"],
            )],
            [InlineKeyboardButton(text="← В меню", callback_data="back_to_menu")],
        ]),
        photo=PLANS,
    )


def _whitelist_provider_title(provider: str, currency: str) -> str:
    return {
        "yookassa": "ЮKassa",
        "cryptobot": "CryptoBot",
        "stars": "Telegram Stars",
    }.get(provider, "платёжный сервис")


async def _show_whitelist_invoice(
    bot: Bot, callback: CallbackQuery, order: dict,
) -> None:
    provider = str(order.get("provider") or "yookassa")
    url = str(order.get("payment_url") or "")
    if not url.startswith("https://"):
        await send_with_photo(
            bot, callback,
            "<b>Заказ уже обрабатывается</b>\n"
            "<blockquote>После подтверждения оплаты профиль активируется автоматически. Повторно оплачивать не нужно.</blockquote>",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="← К белым спискам", callback_data="whitelist_shop")],
            ]),
            photo=PAYMENT,
        )
        return

    amount = int(order.get("amount_rub") or 0)
    currency = str(order.get("currency") or "RUB")
    amount_label = str(amount) if currency == "XTR" else f"{amount} ₽"
    if provider == "stars":
        button_label = f"Оплатить · {amount}"
        provider_icon = ICON_IDS["stars"]
    elif provider == "cryptobot":
        button_label = f"Оплатить через CryptoBot · {amount} ₽"
        provider_icon = ICON_IDS["crypto"]
    else:
        button_label = f"Оплатить · {amount} ₽"
        provider_icon = ICON_IDS["card"]

    text = (
        f"🌐 <b>Белые списки · {int(order['package_gb'])} ГБ</b>\n"
        f"<b>К оплате: {amount_label}</b>\n"
        "💳 Выберите способ оплаты."
    )
    await send_with_photo(
        bot, callback, text,
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text=button_label,
                url=url,
                style="primary",
                icon_custom_emoji_id=provider_icon,
            )],
            [InlineKeyboardButton(text="← К белым спискам", callback_data="whitelist_shop")],
        ]),
        photo=PAYMENT,
    )


@router.callback_query(F.data.in_({"whitelist_shop", "whitelist_view"}))
async def cb_whitelist_view(callback: CallbackQuery, bot: Bot):
    await safe_answer(callback)
    text = (
        "🌐 <b>Белые списки</b>\n"
        "<blockquote>Обход глушилок и белых списков, иностранный трафик работает везде.\n\n"
        "🔑 Основной VPN-трафик безлимитный.</blockquote>\n\n"
        "Дополнительные пакеты трафика можно приобрести только при активной подписке ByMeVPN."
    )
    await send_with_photo(bot, callback, text, whitelist_plans_kb(), photo=PLANS)

@router.callback_query(F.data.startswith("whitelist_buy:"))
async def cb_whitelist_buy(callback: CallbackQuery, bot: Bot):
    """Show direct provider payment links; one tap opens the provider checkout."""
    await safe_answer(callback)
    try:
        gb = int(str(callback.data).split(":", 1)[1])
    except (IndexError, ValueError):
        gb = 0
    price = WHITELIST_PACKAGES.get(gb)
    if not price:
        await send_with_photo(
            bot, callback,
            "<b>Пакет не найден</b>\nВыберите доступный объём трафика.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="К белым спискам", callback_data="whitelist_shop", style="primary")],
            ]),
            photo=PLANS,
        )
        return

    from database import has_active_subscription
    user_id = int(callback.from_user.id)
    try:
        eligible = await has_active_subscription(user_id)
    except Exception:
        logger.exception("Could not verify active subscription for white-list purchase")
        eligible = False
    if not eligible:
        await _show_whitelist_gate(bot, callback)
        return

    text = (
        f"🌐 <b>Белые списки · {gb} ГБ</b>\n"
        f"<b>К оплате: {price} ₽</b>\n"
        "💳 Выберите способ оплаты."
    )
    from app_links import build_whitelist_checkout_url
    providers = (
        ("yookassa", f"ЮKassa · {price} ₽", ICON_IDS["card"], "primary"),
        ("stars", f"Telegram Stars · {price}", ICON_IDS["stars"], "primary"),
        ("cryptobot", f"CryptoBot · {price} ₽", ICON_IDS["crypto"], "primary"),
    )
    rows = []
    for provider, label, icon_id, style in providers:
        try:
            url = build_whitelist_checkout_url(user_id, gb, provider)
        except (RuntimeError, ValueError):
            # Preserve the legacy callback only for deployments where the
            # public HTTPS checkout origin has not been configured.
            rows.append([InlineKeyboardButton(
                text=label,
                callback_data=f"whitelist_pay:{gb}:{provider}",
                style=style,
                icon_custom_emoji_id=icon_id,
            )])
        else:
            rows.append([InlineKeyboardButton(
                text=label,
                url=url,
                style=style,
                icon_custom_emoji_id=icon_id,
            )])
    rows.append([InlineKeyboardButton(text="← К пакетам", callback_data="whitelist_shop")])
    await send_with_photo(
        bot, callback, text,
        InlineKeyboardMarkup(inline_keyboard=rows),
        photo=PAYMENT,
    )


@router.callback_query(F.data.startswith("whitelist_pay:"))
async def cb_whitelist_pay(callback: CallbackQuery, bot: Bot):
    """Create one durable invoice for the selected provider and package."""
    await safe_answer(callback)
    try:
        _, raw_gb, provider = str(callback.data or "").split(":", 2)
        gb = int(raw_gb)
    except (ValueError, TypeError):
        gb, provider = 0, ""
    price = WHITELIST_PACKAGES.get(gb)
    if not price or provider not in {"yookassa", "cryptobot", "stars"}:
        await send_with_photo(
            bot, callback,
            "<b>Способ оплаты недоступен</b>\nВыберите пакет и способ оплаты ещё раз.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="К белым спискам", callback_data="whitelist_shop", style="primary")],
            ]),
            photo=PLANS,
        )
        return

    user_id = int(callback.from_user.id)
    from database import (
        claim_yookassa_checkout_attempt,
        release_yookassa_checkout_attempt,
        has_active_subscription,
        is_account_tombstoned,
    )
    from whitelist_packages import (
        bind_provider_invoice,
        create_order,
        delete_unissued_order,
        get_latest_pending_order_for_user,
        mark_reconciliation_required,
        _notify_whitelist_admin,
    )

    try:
        if not await has_active_subscription(user_id):
            await _show_whitelist_gate(bot, callback)
            return
        if await is_account_tombstoned(user_id):
            await send_with_photo(
                bot, callback,
                "<b>Аккаунт закрыт</b>\nНовые покупки недоступны.",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="← В меню", callback_data="back_to_menu")],
                ]),
                photo=PLANS,
            )
            return
    except Exception:
        logger.exception("Could not validate white-list checkout eligibility for user %d", user_id)
        await send_with_photo(
            bot, callback,
            "Не удалось проверить доступность покупки. Попробуйте позже.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="← К белым спискам", callback_data="whitelist_shop")],
            ]),
            photo=PLANS,
        )
        return

    if await _block_unresolved_access_payment(callback, bot):
        return

    # Reuse an existing invoice and never create a second unpaid white-list charge.
    try:
        existing = await get_latest_pending_order_for_user(user_id)
    except Exception:
        logger.exception("Could not load open white-list order for user %d", user_id)
        existing = None
    if existing:
        if existing.get("status") == "pending" and existing.get("payment_url", "").startswith("https://"):
            await _show_whitelist_invoice(bot, callback, existing)
        else:
            await send_with_photo(
                bot, callback,
                "<b>Счёт недоступен</b>\n"
                "<blockquote>Обновите список пакетов и выберите способ оплаты ещё раз.</blockquote>",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="← К белым спискам", callback_data="whitelist_shop")],
                ]),
                photo=PAYMENT,
            )
        return

    import hashlib
    import secrets
    from database import add_crypto_pending
    fingerprint = hashlib.sha256(
        f"whitelist_package:{user_id}:{gb}:{price}:{provider}".encode("utf-8")
    ).hexdigest()
    try:
        lease = await claim_yookassa_checkout_attempt(user_id, fingerprint)
    except Exception:
        logger.exception("White-list checkout lease unavailable for user %d", user_id)
        lease = None
    if not lease:
        await send_with_photo(
            bot, callback,
            "<b>Заказ уже оформляется</b>\n"
            "<blockquote>Счёт создаётся. После оплаты профиль активируется автоматически.</blockquote>",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="← К белым спискам", callback_data="whitelist_shop")],
            ]),
            photo=PAYMENT,
        )
        return

    order_ref = ""
    invoice_id = ""
    payment_url = ""
    invoice_created = False
    try:
        if provider == "yookassa":
            created = await create_yookassa_payment(
                price,
                f"ByMeVPN · Белые списки, {gb} ГБ",
                user_id,
                days=0,
                devices=2,
                months=1,
                extra_metadata={
                    "purpose": "whitelist_package",
                    "package_gb": str(gb),
                },
                idempotency_key=lease["idempotency_key"],
                return_payment_details=True,
                save_payment_method=False,
            )
            if isinstance(created, dict):
                invoice_id = str(created.get("payment_id") or "")
                payment_url = str(created.get("payment_url") or "")
            if not invoice_id or not payment_url.startswith("https://"):
                raise RuntimeError("YooKassa did not return a confirmed checkout")
            order_ref = invoice_id
            if not await create_order(
                order_ref, user_id, gb, price,
                provider="yookassa",
                provider_payment_id=invoice_id,
                payment_url=payment_url,
                currency="RUB",
            ):
                from database import delete_yookassa_pending
                await delete_yookassa_pending(invoice_id)
                raise RuntimeError("white-list order ledger did not accept the YooKassa invoice")
            invoice_created = True

        else:
            order_ref = "wl_" + secrets.token_urlsafe(18)
            currency = "XTR" if provider == "stars" else "RUB"
            if not await create_order(
                order_ref, user_id, gb, price,
                provider=provider, currency=currency,
            ):
                raise RuntimeError("could not persist white-list order before payment creation")

            if provider == "cryptobot":
                from payments import create_crypto_payment, CryptoPayCreateError, find_crypto_invoice_by_payload
                external_payload = f"wl1:{order_ref}"
                try:
                    result = await create_crypto_payment(
                        price,
                        f"ByMeVPN — Белые списки, {gb} ГБ",
                        user_id,
                        days=0,
                        devices=2,
                        external_payload=external_payload,
                        raise_errors=True,
                    )
                except CryptoPayCreateError as exc:
                    if not exc.outcome_unknown:
                        await delete_unissued_order(order_ref)
                        raise
                    complete_scan, found = await find_crypto_invoice_by_payload(external_payload, max_pages=5)
                    if found:
                        result = (
                            str(found.get("bot_invoice_url") or found.get("pay_url") or ""),
                            str(found.get("invoice_id") or ""),
                        )
                    elif complete_scan:
                        await delete_unissued_order(order_ref)
                        raise RuntimeError("CryptoBot did not create an invoice after reconciliation")
                    else:
                        await mark_reconciliation_required(order_ref)
                        await _notify_whitelist_admin(
                            bot,
                            f"CryptoBot: результат создания счёта белых списков не удалось определить для пользователя {user_id}, заказ {order_ref}.",
                        )
                        raise RuntimeError("CryptoBot invoice creation outcome is unknown")
                if not result:
                    await delete_unissued_order(order_ref)
                    raise RuntimeError("CryptoBot did not return an invoice")
                payment_url, invoice_id = map(str, result)
                if not payment_url.startswith("https://") or not invoice_id:
                    await mark_reconciliation_required(order_ref)
                    raise RuntimeError("CryptoBot returned an incomplete invoice")
                await add_crypto_pending(
                    invoice_id, user_id, 0, 2, price, payload=external_payload,
                )
                if not await bind_provider_invoice(
                    order_ref, invoice_id, payment_url, currency="RUB",
                ):
                    await mark_reconciliation_required(order_ref)
                    await _notify_whitelist_admin(
                        bot,
                        f"CryptoBot счёт {invoice_id} создан, но не удалось связать его с заказом {order_ref}.",
                    )
                    raise RuntimeError("CryptoBot invoice could not be bound to the order")
                invoice_created = True

            else:
                invoice_payload = f"wlstars:{order_ref}"
                payment_url = str(await bot.create_invoice_link(
                    title="ByMeVPN — Белые списки",
                    description=f"Пакет белых списков · {gb} ГБ",
                    payload=invoice_payload,
                    provider_token="",
                    currency="XTR",
                    prices=[LabeledPrice(label=f"Белые списки · {gb} ГБ", amount=price)],
                ) or "")
                if not payment_url.startswith("https://"):
                    await delete_unissued_order(order_ref)
                    raise RuntimeError("Telegram Stars did not return an invoice URL")
                if not await bind_provider_invoice(
                    order_ref, invoice_payload, payment_url, currency="XTR",
                ):
                    await mark_reconciliation_required(order_ref)
                    await _notify_whitelist_admin(
                        bot,
                        f"Telegram Stars invoice link создан для белых списков, но не связан с заказом {order_ref}, user {user_id}.",
                    )
                    raise RuntimeError("Stars invoice could not be bound to the order")
                invoice_id = invoice_payload
                invoice_created = True

    except Exception as exc:
        logger.error(
            "White-list %s checkout failed for user %d (%s)",
            provider, user_id, type(exc).__name__,
        )
        await send_with_photo(
            bot, callback,
            "<b>Не удалось подготовить оплату</b>\n"
            "<blockquote>Счёт не был передан на оплату. Если платёжная страница уже открывалась, не оплачивайте повторно — дождитесь автоматической сверки.</blockquote>",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="← К белым спискам", callback_data="whitelist_shop")],
            ]),
            photo=PAYMENT,
        )
        return
    finally:
        try:
            await release_yookassa_checkout_attempt(user_id, lease["token"])
        except Exception:
            logger.debug("Could not release white-list checkout lease", exc_info=True)

    order = {
        "payment_id": order_ref,
        "user_id": user_id,
        "package_gb": gb,
        "amount_rub": price,
        "status": "pending",
        "provider": provider,
        "provider_payment_id": invoice_id,
        "payment_url": payment_url,
        "currency": "XTR" if provider == "stars" else "RUB",
    }
    await _show_whitelist_invoice(bot, callback, order)


@router.callback_query(F.data == "whitelist_status")
async def cb_whitelist_status(callback: CallbackQuery, bot: Bot):
    """Compatibility view for old messages; payment completion itself is automatic."""
    await safe_answer(callback)
    from whitelist_packages import get_latest_order_for_user
    try:
        order = await get_latest_order_for_user(callback.from_user.id)
    except Exception:
        logger.exception("Cannot load white-list order status")
        order = None

    if not order:
        text = "<b>Заказ белых списков не найден</b>\nВыберите пакет, чтобы оформить покупку."
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Белые списки", callback_data="whitelist_shop", style="primary")],
        ])
    elif order["status"] == "fulfilled":
        gb = int(order["package_gb"])
        text = (
            f"<b>Белые списки · +{gb} ГБ добавлены</b>\n"
            "<blockquote>Лимит обновлён. Обычный VPN остаётся безлимитным.</blockquote>"
        )
        rows = []
        url = str(order.get("subscription_url") or "")
        if url.startswith("https://"):
            rows.append([InlineKeyboardButton(
                text="Открыть профиль белых списков", url=url,
                style="primary", icon_custom_emoji_id=ICON_IDS["connect"],
            )])
        rows.append([InlineKeyboardButton(text="Моя подписка", callback_data="my_keys")])
        markup = InlineKeyboardMarkup(inline_keyboard=rows)
    else:
        gb = int(order["package_gb"])
        text = (
            f"<b>Белые списки · +{gb} ГБ</b>\n"
            "<blockquote>После подтверждения оплаты лимит добавится к текущему профилю.</blockquote>"
        )
        rows = []
        url = str(order.get("payment_url") or "")
        if order["status"] == "pending" and url.startswith("https://"):
            amount = int(order.get("amount_rub") or 0)
            currency = str(order.get("currency") or "RUB")
            label = f"{amount} ⭐" if currency == "XTR" else f"{amount} ₽"
            rows.append([InlineKeyboardButton(
                text=f"Продолжить оплату · {label}",
                url=url,
                style="primary",
            )])
        rows.append([InlineKeyboardButton(text="← К белым спискам", callback_data="whitelist_shop")])
        markup = InlineKeyboardMarkup(inline_keyboard=rows)

    await send_with_photo(bot, callback, text, markup, photo=PLANS)
