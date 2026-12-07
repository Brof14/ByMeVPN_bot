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
from constants import format_timestamp
from bot_style import themed_button as InlineKeyboardButton

router = Router()
logger = logging.getLogger(__name__)


def referral_share_url(link: str) -> str:
    """One consistent, editable friend-to-friend invitation everywhere."""
    text = (
        "Попробуй ByMeVPN — VPN для телефона и компьютера.\n\n"
        "3 дня бесплатно, без оплаты и привязки карты.\n\n"
        "Если запустишь бота по моей ссылке, мне начислят +15 дней за регистрацию. За оплаченные подписки я получу партнёрское вознаграждение."
    )
    return f"https://t.me/share/url?url={quote_plus(link)}&text={quote_plus(text)}"


def partner_main_kb(link: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Пригласить друга", url=referral_share_url(link))],
        [InlineKeyboardButton(text="Скопировать ссылку", copy_text={"text": link})],
        [InlineKeyboardButton(text="Баланс и вывод", callback_data="partner_withdraw")],
        [InlineKeyboardButton(text="Мои приглашения", callback_data="partner_referrals_list")],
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
    bonus_days = int(stats.get("total_bonus_days", 0))
    pending_note = (
        f"\n\nБонус за {pending_rewards} приглашённого пока не начислен. "
        "Начисление сохранено — откройте этот раздел позже, и мы повторим попытку."
        if pending_rewards else ""
    )
    balance_rub = int(stats.get("balance_rub", 0) or 0)
    total_earned_rub = int(stats.get("total_earned_rub", 0) or 0)
    balance_note = (
        "\\nБаланс отрицательный из-за возврата. Новые комиссии сначала погасят эту сумму."
        if balance_rub < 0 else ""
    )
    text = (
        "<b>Партнёрская программа</b>\n\n"
        "<b>50% с каждой оплаты в рублях</b> — подписки, продления и увеличение устройств. Telegram Stars пока не участвуют.\n"
        "<b>+15 дней</b> — за его регистрацию по вашей ссылке.\n\n"
        "<b>Ваша статистика</b>\n"
        f"Приглашено: <b>{registrations}</b>\n"
        f"Оплатили: <b>{paid_referrals}</b>\n"
        f"Денежный баланс: <b>{balance_rub} ₽</b>\n"
        f"Всего заработано: <b>{total_earned_rub} ₽</b>\n"
        f"Бонусами начислено: <b>{bonus_days} дней</b>"
        f"{balance_note}"
        f"{pending_note}"
    )
    await send_with_photo(bot, callback, text, partner_main_kb(link), photo=REFERRALS)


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
    pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(requested_page, pages - 1))

    if not referred_users:
        text = "<b>Мои приглашения</b>\n\nПриглашений пока нет. Отправьте другу свою ссылку."
    else:
        lines = [
            "<b>Мои приглашения</b>",
            f"Всего приглашено: <b>{total}</b>",
            f"Страница {page + 1} из {pages}",
        ]
        for index, user in enumerate(
            referred_users[page * page_size:(page + 1) * page_size],
            page * page_size + 1,
        ):
            days = max(0, int(user.get("bonus_days_awarded") or 0))
            signup_status = (
                "Регистрация: <b>+15 дней начислены</b>"
                if user.get("signup_bonus_awarded")
                else "Регистрация учтена · начисление проверяется"
            )
            payment_count = int(user.get("payment_count") or 0)
            cash_earned = int(user.get("cash_earned_rub") or 0)
            payment_status = (
                f"Оплат: <b>{payment_count}</b> · заработано: <b>{cash_earned} ₽</b>"
                if user.get("has_paid")
                else "Оплат пока нет"
            )
            lines.append(
                f"\\n#{index} · {format_timestamp(user['registration_date'])[:10]}"
                f"\\n{signup_status}"
                f"\\n{payment_status}"
                f"\\nБонусные дни: <b>+{days}</b>"
            )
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


@router.callback_query(F.data == "partner_withdraw")
async def cb_partner_withdraw(callback: CallbackQuery, state: FSMContext):
    await safe_answer(callback)
    from database import get_referral_balance
    balance = await get_referral_balance(callback.from_user.id)
    available = int(balance.get("balance", 0) or 0)
    if available < 200:
        await callback.message.answer(
            f"<b>Баланс: {available} ₽</b>\n\nМинимальная сумма вывода — <b>200 ₽</b>. "
            "Когда накопите нужную сумму, здесь можно будет оставить реквизиты.",
            parse_mode="HTML",
        )
        return
    await state.set_state(ReferralPayoutStates.amount)
    await callback.message.answer(
        f"<b>Вывод средств</b>\n\nДоступно: <b>{available} ₽</b>\n"
        "Введите сумму вывода от 200 ₽. Можно указать весь доступный баланс.",
        parse_mode="HTML",
    )


@router.message(ReferralPayoutStates.amount)
async def partner_payout_amount(message: Message, state: FSMContext):
    from database import get_referral_balance
    raw = (message.text or "").strip().replace(" ", "").replace(",", ".")
    if not raw.isdigit():
        await message.answer("Введите целую сумму в рублях, например 500.")
        return
    amount = int(raw)
    balance = await get_referral_balance(message.from_user.id)
    available = int(balance.get("balance", 0) or 0)
    if amount < 200 or amount > available:
        await message.answer(f"Сумма должна быть от 200 до {available} ₽.")
        return
    await state.update_data(amount=amount)
    await state.set_state(None)
    await message.answer("Выберите способ получения выплаты:", reply_markup=_payout_method_kb())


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
        await callback.message.answer(
            "Отправьте одним сообщением номер телефона и название банка через запятую.\n"
            "Пример: <code>+79991234567, Сбербанк</code>", parse_mode="HTML",
        )
    else:
        await state.set_state(ReferralPayoutStates.card_details)
        await callback.message.answer(
            "Отправьте номер банковской карты (13–19 цифр). Пробелы и дефисы допустимы."
        )


async def _show_payout_confirmation(message: Message, state: FSMContext, *, method: str, requisites: str, bank: str = ""):
    from html import escape
    await state.update_data(method=method, requisites=requisites, bank=bank)
    data = await state.get_data()
    await state.set_state(None)
    details = (
        f"СБП · <code>{escape(requisites)}</code> · {escape(bank)}"
        if method == "sbp" else f"Карта · <code>{escape(requisites)}</code>"
    )
    await message.answer(
        "<b>Проверьте заявку</b>\n\n"
        f"Сумма: <b>{int(data['amount'])} ₽</b>\n"
        f"Реквизиты: {details}\n\n"
        "После отправки заявки сумма будет временно зарезервирована. "
        "Перевод выполняется вручную; бот сообщит, когда администратор подтвердит выплату.",
        parse_mode="HTML", reply_markup=_payout_confirm_kb(),
    )


@router.message(ReferralPayoutStates.sbp_details)
async def partner_payout_sbp_details(message: Message, state: FSMContext):
    import re
    raw = (message.text or "").strip()
    parts = [part.strip() for part in raw.split(",", 1)]
    if len(parts) != 2 or not parts[1]:
        await message.answer("Укажите номер телефона и банк через запятую. Например: +79991234567, Сбербанк.")
        return
    phone = re.sub(r"\D", "", parts[0])
    if not 10 <= len(phone) <= 15:
        await message.answer("Проверьте номер телефона: нужно от 10 до 15 цифр.")
        return
    await _show_payout_confirmation(message, state, method="sbp", requisites=phone, bank=parts[1][:80])


@router.message(ReferralPayoutStates.card_details)
async def partner_payout_card_details(message: Message, state: FSMContext):
    import re
    card = re.sub(r"\D", "", (message.text or ""))
    if not 13 <= len(card) <= 19:
        await message.answer("Номер карты должен содержать от 13 до 19 цифр. Проверьте и отправьте ещё раз.")
        return
    await _show_payout_confirmation(message, state, method="card", requisites=card)


@router.callback_query(F.data == "ref_payout_cancel")
async def partner_payout_cancel(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_answer(callback, "Заявка отменена.")
    await callback.message.answer("Заявка на вывод не создана. Баланс не изменён.")


@router.callback_query(F.data == "ref_payout_confirm")
async def partner_payout_confirm(callback: CallbackQuery, state: FSMContext, bot: Bot):
    from html import escape
    await safe_answer(callback)
    data = await state.get_data()
    if not data.get("amount") or data.get("method") not in {"sbp", "card"} or not data.get("requisites"):
        await state.clear()
        await callback.message.answer("Данные заявки устарели. Начните оформление вывода заново.")
        return
    admins = [int(ADMIN_ID)] if int(ADMIN_ID) > 0 else []
    if not admins:
        await state.clear()
        await callback.message.answer("Вывод временно недоступен: не настроен получатель заявок.")
        return
    from referral_cash import create_payout_request, cancel_payout_request
    try:
        payout_id = await create_payout_request(
            callback.from_user.id, int(data["amount"]), str(data["method"]),
            str(data["requisites"]), str(data.get("bank") or ""),
        )
    except ValueError as exc:
        await state.clear()
        await callback.message.answer(
            "Не удалось создать заявку: " + (
                "уже есть незавершённая заявка." if "Pending" in str(exc)
                else "недостаточно средств или данные устарели."
            )
        )
        return
    await state.clear()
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
    notified_admins = 0
    for admin_id in admins:
        try:
            await bot.send_message(admin_id, admin_text, parse_mode="HTML", reply_markup=admin_kb)
            notified_admins += 1
        except Exception:
            logger.exception("Could not send referral payout request %d to admin %s", payout_id, admin_id)
    if not notified_admins:
        await cancel_payout_request(payout_id)
        await callback.message.answer(
            "Не удалось передать заявку администратору. Она отменена, средства возвращены на баланс. Попробуйте позже."
        )
        return
    await callback.message.answer(
        f"<b>Заявка #{payout_id} принята</b>\n\n"
        f"Сумма: <b>{int(data['amount'])} ₽</b>. Средства зарезервированы. "
        "Перевод будет выполнен вручную. Бот сообщит вам после подтверждения выплаты.",
        parse_mode="HTML",
    )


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
    from referral_cash import mark_payout_paid
    payout = await mark_payout_paid(payout_id)
    if not payout:
        await callback.message.answer("Заявка уже обработана или не найдена.")
        return
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(f"Выплата #{payout_id} отмечена как перечисленная.")
    try:
        await bot.send_message(
            payout["user_id"],
            f"<b>Выплата подтверждена</b>\n\nНа ваш счёт перечислено <b>{payout['amount']} ₽</b>. "
            "Спасибо за участие в партнёрской программе ByMeVPN.",
            parse_mode="HTML",
        )
    except Exception:
        logger.exception("Could not notify user about completed payout %d", payout_id)


@router.callback_query(F.data.startswith("admin_ref_payout_cancel:"))
async def admin_referral_payout_cancel(callback: CallbackQuery, bot: Bot):
    if callback.from_user.id not in ADMIN_IDS:
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    try:
        payout_id = int(callback.data.rsplit(":", 1)[1])
    except (ValueError, IndexError):
        await callback.message.answer("Некорректный номер заявки.")
        return
    from referral_cash import cancel_payout_request
    payout = await cancel_payout_request(payout_id)
    if not payout:
        await callback.message.answer("Заявка уже обработана или не найдена.")
        return
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(f"Заявка #{payout_id} отменена. Баланс пользователя восстановлен.")
    try:
        await bot.send_message(
            payout["user_id"],
            f"Заявка на вывод #{payout_id} отклонена. <b>{payout['amount']} ₽</b> возвращены на ваш баланс.",
            parse_mode="HTML",
        )
    except Exception:
        logger.exception("Could not notify user about cancelled payout %d", payout_id)
