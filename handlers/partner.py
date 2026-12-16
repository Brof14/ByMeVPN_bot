"""Customer-facing referral program and manual referral payouts."""
from urllib.parse import quote_plus
import logging

from aiogram import Bot, F, Router
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from config import ADMIN_ID

from database import get_referral_stats_enhanced, get_referred_users_list
from utils import send_with_photo, safe_answer, get_cached_bot_info
from bot_assets import REFERRALS, MY_INVITATIONS
from constants import format_timestamp, REFERRAL_SIGNUP_BONUS_DAYS
from bot_style import themed_button as InlineKeyboardButton

router = Router()
logger = logging.getLogger(__name__)


def referral_share_url(link: str) -> str:
    """One consistent, editable friend-to-friend invitation everywhere."""
    text = (
        "Попробуй ByMeVPN — VPN для телефона и компьютера.\n"
        "3 дня бесплатно, без оплаты и привязки карты.\n"
        f"Если впервые запустишь бота по моей ссылке, мне начислят +{REFERRAL_SIGNUP_BONUS_DAYS} дней. "
        "За первую успешную оплату твоей подписки в рублях мне начислят 50% от суммы."
    )
    return f"https://t.me/share/url?url={quote_plus(link)}&text={quote_plus(text)}"


def partner_main_kb(link: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Пригласить друга", url=referral_share_url(link), style="primary"),
            InlineKeyboardButton(text="Скопировать ссылку", copy_text={"text": link}),
        ],
        [InlineKeyboardButton(text="Баланс и выплаты", callback_data="partner_withdraw")],
        [InlineKeyboardButton(text="← Назад", callback_data="free_vpn")],
    ])


@router.callback_query(F.data == "partner")
async def cb_partner(callback: CallbackQuery, bot: Bot):
    await safe_answer(callback)
    user_id = callback.from_user.id
    bot_info = await get_cached_bot_info(bot)
    link = f"https://t.me/{bot_info.username}?start={user_id}"
    from referral_system_new import retry_pending_signup_bonuses
    pending_rewards = await retry_pending_signup_bonuses(bot, user_id)
    stats = await get_referral_stats_enhanced(user_id)

    registrations = int(stats.get("total_registrations", 0))
    paid_referrals = int(stats.get("paid_clients", 0))
    balance_rub = int(stats.get("balance_rub", 0) or 0)

    notes = []
    if balance_rub < 0:
        notes.append("После возврата ранее начисленное вознаграждение было скорректировано. Новые начисления сначала учтут эту сумму.")
    if pending_rewards:
        notes.append(f"Начисление бонуса за {pending_rewards} приглашённого проверяется.")
    notes_block = ("\n\n" + "\n".join(notes)) if notes else ""
    text = (
        "<b>Партнёрская программа</b>\n"
        "Приглашайте друзей и получайте бонусные дни и денежное вознаграждение.\n\n"
        "<b>Что вы получите</b>\n"
        f"+{REFERRAL_SIGNUP_BONUS_DAYS} дней VPN за каждого друга, который впервые запустит бота по вашей ссылке.\n"
        "50% от первой успешной оплаты его подписки в рублях — на ваш баланс.\n\n"
        "<b>Ваша ссылка</b>\n"
        f"<code>{link}</code>\n\n"
        "<b>Статистика</b>\n"
        "<blockquote>"
        f"Приглашено: {registrations}\n"
        f"Оплатили: {paid_referrals}\n"
        f"Баланс: {balance_rub} ₽"
        "</blockquote>"
        f"{notes_block}"
    )
    await send_with_photo(bot, callback, text, partner_main_kb(link), photo=REFERRALS)


@router.callback_query(F.data.startswith("partner_payout_history"))
async def cb_partner_payout_history(callback: CallbackQuery, bot: Bot):
    await safe_answer(callback)
    from referral_cash import get_user_payout_history
    try:
        page = max(0, int((callback.data or "").split(":", 1)[1])) if ":" in (callback.data or "") else 0
    except ValueError:
        page = 0
    history = await get_user_payout_history(callback.from_user.id)
    page_size = 5
    pages = max(1, (len(history) + page_size - 1) // page_size)
    page = min(page, pages - 1)
    current = history[page * page_size:(page + 1) * page_size]
    if not current:
        text = "🕒 <b>История выплат</b>\n\nЗаявок на вывод пока нет.\n\nЗдесь будут отображаться ваши заявки на вывод и их статус."
    else:
        labels = {"pending": "На проверке", "completed": "Выплачено", "cancelled": "Отменено"}
        lines = [f"<b>История выплат</b>\nСтраница {page + 1} из {pages}"]
        for item in current:
            date = format_timestamp(int(item.get("created") or 0)) if item.get("created") else "Дата не указана"
            status = labels.get(str(item.get("status") or "").lower(), "Статус уточняется")
            lines.append(
                f"\n<b>{int(item.get('amount') or 0)} ₽</b> · {status}\n"
                f"{date} · заявка №{int(item.get('id') or 0)}"
            )
        text = "\n".join(lines)
    rows = []
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="← Новее", callback_data=f"partner_payout_history:{page - 1}"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text="Старее →", callback_data=f"partner_payout_history:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.extend([
        [InlineKeyboardButton(text="← К партнёрской программе", callback_data="partner")],
        [InlineKeyboardButton(text="Главное меню", callback_data="back_to_menu")],
    ])
    await send_with_photo(bot, callback, text, InlineKeyboardMarkup(inline_keyboard=rows), photo=REFERRALS)


@router.callback_query(F.data.startswith("partner_referrals_list"))
async def cb_partner_referrals_list(callback: CallbackQuery, bot: Bot):
    await safe_answer(callback)
    referred_users = await get_referred_users_list(callback.from_user.id)
    parts = (callback.data or "").split(":")
    try:
        requested_page = int(parts[1]) if len(parts) > 1 else 0
    except ValueError:
        requested_page = 0
    page_size = 5
    total = len(referred_users)
    total_days = sum(max(0, int(user.get("bonus_days_awarded") or 0)) for user in referred_users)
    pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(requested_page, pages - 1))

    if not referred_users:
        text = "👥 <b>Мои приглашения</b>\n\nВсего регистраций: 0 · Страница 1 из 1\n\nПриглашённых пользователей пока нет.\n\nВсего начислено за приглашения: 0 дней."
    else:
        lines = [
            "👥 <b>Мои приглашения</b>",
            f"Всего регистраций: {total} · Страница {page + 1} из {pages}",
        ]
        for index, user in enumerate(
            referred_users[page * page_size:(page + 1) * page_size],
            page * page_size + 1,
        ):
            days = max(0, int(user.get("bonus_days_awarded") or 0))
            signup_status = (
                f"+{days} дней"
                if user.get("signup_bonus_awarded")
                else "Регистрация учтена · начисление проверяется."
            )
            payment_count = int(user.get("payment_count") or 0)
            cash_earned = int(user.get("cash_earned_rub") or 0)
            payment_status = (
                f"Платежей: <b>{payment_count}</b> · ваше вознаграждение: <b>{cash_earned} ₽</b>"
                if user.get("has_paid")
                else "Оплаченных заказов пока нет."
            )
            lines.append(
                f"\n<b>#{index} · {format_timestamp(user['registration_date'])[:10]}</b> — {signup_status}\n{payment_status}"
            )
        lines.append(f"\nВсего начислено за приглашения: {total_days} дней.")
        text = "\n".join(lines)
    rows = []
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="← Ранее", callback_data=f"partner_referrals_list:{page - 1}"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text="Далее →", callback_data=f"partner_referrals_list:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.extend([
        [InlineKeyboardButton(text="← К приглашениям", callback_data="partner")],
        [InlineKeyboardButton(text="Главное меню", callback_data="back_to_menu")],
    ])
    await send_with_photo(bot, callback, text, InlineKeyboardMarkup(inline_keyboard=rows), photo=MY_INVITATIONS)



class ReferralPayoutStates(StatesGroup):
    amount = State()
    sbp_details = State()
    card_details = State()


def _payout_method_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="СБП", callback_data="ref_payout_method:sbp")],
        [InlineKeyboardButton(text="Банковская карта", callback_data="ref_payout_method:card")],
        [InlineKeyboardButton(text="Отмена", callback_data="ref_payout_cancel")],
    ])


def _payout_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Отправить заявку", callback_data="ref_payout_confirm")],
        [InlineKeyboardButton(text="Отмена", callback_data="ref_payout_cancel")],
    ])


def _payout_cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Отмена", callback_data="ref_payout_cancel")],
    ])


async def _edit_payout_prompt(
    event: CallbackQuery | Message,
    state: FSMContext,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message | None:
    """Edit the single bot-owned message used throughout a payout request."""
    data = await state.get_data()
    message = event.message if isinstance(event, CallbackQuery) else event
    chat_id = int(data.get("payout_prompt_chat_id") or message.chat.id)
    message_id = int(data.get("payout_prompt_message_id") or message.message_id)
    try:
        return await message.bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            parse_mode="HTML",
            reply_markup=reply_markup,
        )
    except Exception as exc:
        if "message is not modified" in str(exc).casefold():
            return None
        logger.warning("Could not edit payout prompt; creating a replacement (%s)", type(exc).__name__)
        sent = await message.answer(text, parse_mode="HTML", reply_markup=reply_markup)
        await state.update_data(
            payout_prompt_chat_id=sent.chat.id,
            payout_prompt_message_id=sent.message_id,
        )
        return sent


async def _edit_payout_status_message(
    bot: Bot,
    refs: dict | None,
    text: str,
    *,
    fallback_chat_id: int | None = None,
) -> None:
    """Edit the stored user message; notify legacy requests without message refs."""
    chat_id = (
        int(refs["user_chat_id"])
        if refs and refs.get("user_chat_id")
        else int(fallback_chat_id) if fallback_chat_id else None
    )
    if not chat_id:
        return
    if refs and refs.get("user_message_id"):
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=int(refs["user_message_id"]),
                text=text,
                parse_mode="HTML",
                reply_markup=None,
            )
            return
        except Exception as exc:
            logger.warning("Could not edit payout status message (%s)", type(exc).__name__)
    await bot.send_message(chat_id, text, parse_mode="HTML")


@router.callback_query(F.data == "partner_withdraw")
async def cb_partner_withdraw(callback: CallbackQuery, bot: Bot):
    await safe_answer(callback)
    from database import get_referral_balance
    from referral_cash import get_user_payout_history
    balance = await get_referral_balance(callback.from_user.id)
    available = int(balance.get("balance", 0) or 0)
    try:
        payout_history = await get_user_payout_history(callback.from_user.id)
    except Exception:
        logger.warning("Could not load payout history for user %s", callback.from_user.id, exc_info=True)
        payout_history = []
    text = (
        "<b>Баланс и выплаты</b>\n\n"
        f"Доступно к выводу: <b>{max(0, available)} ₽</b>\n\n"
        "<blockquote>Минимальная сумма вывода — <b>200 ₽</b>."
    )
    rows = []
    if available >= 200:
        text += "</blockquote>\n\nНажмите «Оформить вывод» и укажите сумму и реквизиты."
        rows.append([InlineKeyboardButton(text="Оформить вывод", callback_data="partner_payout_start", style="primary")])
    else:
        text += "\nКогда на балансе будет 200 ₽, появится кнопка «Оформить вывод».</blockquote>"
    if payout_history:
        rows.append([InlineKeyboardButton(text="История выплат", callback_data="partner_payout_history")])
    rows.append([InlineKeyboardButton(text="← К партнёрской программе", callback_data="partner")])
    await send_with_photo(bot, callback, text, InlineKeyboardMarkup(inline_keyboard=rows), photo=REFERRALS)


@router.callback_query(F.data == "partner_payout_start")
async def cb_partner_payout_start(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await safe_answer(callback)
    from database import get_referral_balance
    balance = await get_referral_balance(callback.from_user.id)
    available = int(balance.get("balance", 0) or 0)
    if available < 200:
        await send_with_photo(
            bot, callback,
            f"<b>Баланс и выплаты</b>\n\nДоступно: <b>{available} ₽</b>. Минимальная сумма вывода — <b>200 ₽</b>.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="← К балансу", callback_data="partner_withdraw")],
            ]),
            photo=REFERRALS,
        )
        return
    await state.clear()
    await state.set_state(ReferralPayoutStates.amount)
    prompt = await send_with_photo(
        bot, callback,
        f"<b>Вывод средств</b>\n\nДоступно: <b>{available} ₽</b>\n"
        "Введите сумму от 200 ₽. Можно указать весь доступный баланс.",
        _payout_cancel_kb(),
        photo=REFERRALS,
    )
    await state.update_data(
        payout_prompt_chat_id=callback.message.chat.id if getattr(callback.message, "chat", None) else callback.from_user.id,
        payout_prompt_message_id=(getattr(prompt, "message_id", None) or callback.message.message_id),
    )


@router.message(ReferralPayoutStates.amount)
async def partner_payout_amount(message: Message, state: FSMContext):
    from database import get_referral_balance
    raw = (message.text or "").strip().replace(" ", "").replace(",", ".")
    if not raw.isdigit():
        await _edit_payout_prompt(
            message, state,
            "<b>Вывод средств</b>\n\nУкажите сумму целым числом в рублях.",
            reply_markup=_payout_cancel_kb(),
        )
        return

    amount = int(raw)
    balance = await get_referral_balance(message.from_user.id)
    available = int(balance.get("balance", 0) or 0)
    if amount < 200 or amount > available:
        await _edit_payout_prompt(
            message, state,
            f"<b>Вывод средств</b>\n\nСумма должна быть от 200 до {available} ₽. Введите сумму ещё раз.",
            reply_markup=_payout_cancel_kb(),
        )
        return

    await state.update_data(amount=amount)
    await state.set_state(None)
    await _edit_payout_prompt(
        message, state,
        f"<b>Вывод средств</b>\n\nСумма: <b>{amount} ₽</b>\nВыберите способ получения выплаты:",
        reply_markup=_payout_method_kb(),
    )


@router.callback_query(F.data.startswith("ref_payout_method:"))
async def partner_payout_method(callback: CallbackQuery, state: FSMContext):
    method = (callback.data or "").split(":", 1)[1]
    if method not in {"sbp", "card"}:
        await safe_answer(callback, "Неизвестный способ выплаты.", alert=True)
        return
    data = await state.get_data()
    if not data.get("amount"):
        await safe_answer(callback, "Начните заявку заново.", alert=True)
        return

    await safe_answer(callback)
    await state.update_data(method=method)
    if method == "sbp":
        await state.set_state(ReferralPayoutStates.sbp_details)
        prompt_text = (
            "<b>Реквизиты для СБП</b>\n\n"
            "Отправьте одним сообщением номер телефона и название банка через запятую.\n"
            "Пример: <code>+79991234567, Сбербанк</code>"
        )
    else:
        await state.set_state(ReferralPayoutStates.card_details)
        prompt_text = (
            "<b>Реквизиты для выплаты</b>\n\n"
            "Отправьте номер банковской карты (13–19 цифр). Пробелы и дефисы допустимы."
        )
    await _edit_payout_prompt(
        callback, state, prompt_text, reply_markup=_payout_cancel_kb(),
    )


async def _show_payout_confirmation(
    message: Message,
    state: FSMContext,
    *,
    method: str,
    requisites: str,
    bank: str = "",
):
    from html import escape
    await state.update_data(method=method, requisites=requisites, bank=bank)
    data = await state.get_data()
    await state.set_state(None)
    details = (
        f"СБП · <code>{escape(requisites)}</code> · {escape(bank)}"
        if method == "sbp" else f"Карта · <code>{escape(requisites)}</code>"
    )
    await _edit_payout_prompt(
        message,
        state,
        "<b>Проверьте заявку</b>\n\n"
        f"Сумма: <b>{int(data['amount'])} ₽</b>\n"
        f"Реквизиты: {details}\n\n"
        "После отправки сумма будет зарезервирована. Заявка проверяется вручную; "
        "статус и результат появятся в этом сообщении.",
        reply_markup=_payout_confirm_kb(),
    )


@router.message(ReferralPayoutStates.sbp_details)
async def partner_payout_sbp_details(message: Message, state: FSMContext):
    import re
    raw = (message.text or "").strip()
    parts = [part.strip() for part in raw.split(",", 1)]
    if len(parts) != 2 or not parts[1]:
        await _edit_payout_prompt(
            message, state,
            "<b>Реквизиты для СБП</b>\n\n"
            "Укажите номер телефона и банк через запятую. Пример: "
            "<code>+79991234567, Сбербанк</code>",
            reply_markup=_payout_cancel_kb(),
        )
        return
    phone = re.sub(r"\D", "", parts[0])
    if not 10 <= len(phone) <= 15:
        await _edit_payout_prompt(
            message, state,
            "<b>Реквизиты для СБП</b>\n\n"
            "Проверьте номер телефона: нужно от 10 до 15 цифр. Отправьте ещё раз.",
            reply_markup=_payout_cancel_kb(),
        )
        return
    await _show_payout_confirmation(
        message, state, method="sbp", requisites=phone, bank=parts[1][:80],
    )


@router.message(ReferralPayoutStates.card_details)
async def partner_payout_card_details(message: Message, state: FSMContext):
    import re
    card = re.sub(r"\D", "", (message.text or ""))
    if not 13 <= len(card) <= 19:
        await _edit_payout_prompt(
            message, state,
            "<b>Реквизиты для выплаты</b>\n\n"
            "Номер карты должен содержать от 13 до 19 цифр. Отправьте ещё раз.",
            reply_markup=_payout_cancel_kb(),
        )
        return
    await _show_payout_confirmation(message, state, method="card", requisites=card)


@router.callback_query(F.data == "ref_payout_cancel")
async def partner_payout_cancel(callback: CallbackQuery, state: FSMContext):
    await safe_answer(callback, "Заявка отменена.")
    await _edit_payout_prompt(
        callback, state, "Заявка на вывод отменена. Баланс не изменён.",
    )
    await state.clear()


@router.callback_query(F.data == "ref_payout_confirm")
async def partner_payout_confirm(callback: CallbackQuery, state: FSMContext, bot: Bot):
    from html import escape
    await safe_answer(callback)
    data = await state.get_data()
    if not data.get("amount") or data.get("method") not in {"sbp", "card"} or not data.get("requisites"):
        await _edit_payout_prompt(
            callback, state,
            "Данные заявки устарели. Начните оформление вывода заново.",
        )
        await state.clear()
        return

    admins = [int(ADMIN_ID)] if int(ADMIN_ID) > 0 else []
    if not admins:
        await _edit_payout_prompt(
            callback, state,
            "Вывод временно недоступен: не настроен получатель заявок.",
        )
        await state.clear()
        return

    from referral_cash import (
        create_payout_request, cancel_payout_request, set_payout_message_refs,
    )
    try:
        payout_id = await create_payout_request(
            callback.from_user.id, int(data["amount"]), str(data["method"]),
            str(data["requisites"]), str(data.get("bank") or ""),
        )
    except ValueError as exc:
        await _edit_payout_prompt(
            callback, state,
            "Не удалось создать заявку: " + (
                "уже есть незавершённая заявка." if "Pending" in str(exc)
                else "недостаточно средств или данные устарели."
            ) + " Начните оформление заново.",
        )
        await state.clear()
        return

    method_text = "СБП" if data["method"] == "sbp" else "Банковская карта"
    bank_text = f"\nБанк: <b>{escape(str(data.get('bank') or ''))}</b>" if data["method"] == "sbp" else ""
    admin_text = (
        f"<b>Заявка на выплату #{payout_id}</b>\n\n"
        f"Пользователь: <code>{callback.from_user.id}</code>\n"
        f"Сумма: <b>{int(data['amount'])} ₽</b>\n"
        f"Способ: {method_text}\n"
        f"Реквизиты: <code>{escape(str(data['requisites']))}</code>{bank_text}"
    )
    admin_kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Подтвердить перевод", callback_data=f"admin_ref_payout_paid:{payout_id}"),
        InlineKeyboardButton(text="Отклонить", callback_data=f"admin_ref_payout_cancel:{payout_id}"),
    ]])

    notified_admin = None
    for admin_id in admins:
        try:
            notified_admin = await bot.send_message(
                admin_id, admin_text, parse_mode="HTML", reply_markup=admin_kb,
            )
            break
        except Exception:
            logger.exception("Could not send referral payout request %d to admin %s", payout_id, admin_id)

    if not notified_admin:
        await cancel_payout_request(payout_id)
        await _edit_payout_prompt(
            callback, state,
            "Не удалось передать заявку администратору. Она отменена, "
            "средства возвращены на баланс. Попробуйте позже.",
        )
        await state.clear()
        return

    prompt_data = await state.get_data()
    try:
        await set_payout_message_refs(
            payout_id,
            int(prompt_data.get("payout_prompt_chat_id") or callback.message.chat.id),
            int(prompt_data.get("payout_prompt_message_id") or callback.message.message_id),
            int(notified_admin.chat.id),
            int(notified_admin.message_id),
        )
    except Exception:
        logger.exception("Could not store editable messages for payout %d", payout_id)

    await _edit_payout_prompt(
        callback, state,
        f"<b>Заявка #{payout_id} принята</b>\n\n"
        f"Сумма: <b>{int(data['amount'])} ₽</b>. Средства зарезервированы. "
        "Заявка проверяется вручную. Статус и результат появятся здесь.",
    )
    await state.clear()


@router.callback_query(F.data.startswith("admin_ref_payout_paid:"))
async def admin_referral_payout_paid(callback: CallbackQuery, bot: Bot):
    if callback.from_user.id != ADMIN_ID:
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    try:
        payout_id = int(callback.data.rsplit(":", 1)[1])
    except (ValueError, IndexError):
        await callback.message.answer("Некорректный номер заявки.")
        return

    from referral_cash import mark_payout_paid, get_payout_message_refs
    payout = await mark_payout_paid(payout_id)
    if not payout:
        await safe_answer(callback, "Заявка уже обработана или не найдена.", alert=True)
        return

    admin_status = (
        f"<b>Заявка #{payout_id} · выплачена</b>\n\n"
        f"Пользователь: <code>{payout['user_id']}</code>\n"
        f"Сумма: <b>{payout['amount']} ₽</b>\n"
        "<b>Статус: перевод подтверждён</b>"
    )
    try:
        await callback.message.edit_text(admin_status, parse_mode="HTML", reply_markup=None)
    except Exception:
        logger.exception("Could not update admin payout message %d", payout_id)

    refs = await get_payout_message_refs(payout_id)
    await _edit_payout_status_message(
        bot, refs,
        "<b>Выплата подтверждена</b>\n\n"
        f"На ваш счёт перечислено <b>{payout['amount']} ₽</b>. "
        "Спасибо за участие в партнёрской программе ByMeVPN.",
        fallback_chat_id=int(payout["user_id"]),
    )


@router.callback_query(F.data.startswith("admin_ref_payout_cancel:"))
async def admin_referral_payout_cancel(callback: CallbackQuery, bot: Bot):
    if callback.from_user.id != ADMIN_ID:
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    try:
        payout_id = int(callback.data.rsplit(":", 1)[1])
    except (ValueError, IndexError):
        await callback.message.answer("Некорректный номер заявки.")
        return

    from referral_cash import cancel_payout_request, get_payout_message_refs
    payout = await cancel_payout_request(payout_id)
    if not payout:
        await safe_answer(callback, "Заявка уже обработана или не найдена.", alert=True)
        return

    admin_status = (
        f"<b>Заявка #{payout_id} · отклонена</b>\n\n"
        f"Пользователь: <code>{payout['user_id']}</code>\n"
        f"Сумма: <b>{payout['amount']} ₽</b>\n"
        "<b>Статус: средства возвращены на баланс</b>"
    )
    try:
        await callback.message.edit_text(admin_status, parse_mode="HTML", reply_markup=None)
    except Exception:
        logger.exception("Could not update admin payout message %d", payout_id)

    refs = await get_payout_message_refs(payout_id)
    await _edit_payout_status_message(
        bot, refs,
        "<b>Заявка отклонена</b>\n\n"
        f"{payout['amount']} ₽ возвращены на ваш доступный баланс. "
        "При необходимости можно подать новую заявку.",
        fallback_chat_id=int(payout["user_id"]),
    )
