"""Customer controls for optional promotional messages."""

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardMarkup

from database import set_promotional_opt_out, is_promotional_opted_out
from utils import safe_answer, send_with_photo
from bot_style import themed_button as InlineKeyboardButton

router = Router()


def _notification_settings_keyboard(opted_out: bool) -> InlineKeyboardMarkup:
    action = (
        InlineKeyboardButton(text="Включить промоуведомления", callback_data="marketing_optin")
        if opted_out else
        InlineKeyboardButton(text="Отключить промоуведомления", callback_data="marketing_optout")
    )
    return InlineKeyboardMarkup(inline_keyboard=[
        [action],
        [InlineKeyboardButton(text="← К управлению подпиской", callback_data="my_keys")],
    ])


async def _render_notification_settings(callback: CallbackQuery, bot=None) -> None:
    opted_out = await is_promotional_opted_out(callback.from_user.id)
    status = "отключены" if opted_out else "включены"
    text = (
        "<b>Настройки уведомлений</b>\n\n"
        "<b>Новости и предложения</b>\n"
        f"Сейчас: <b>{status}</b>. Это сообщения о новых предложениях, акциях и бонусах.\n\n"
        "<blockquote>Сервисные сообщения о платежах, подписке, безопасности и важных изменениях "
        "продолжают приходить независимо от этой настройки.</blockquote>"
    )
    await send_with_photo(
        bot, callback, text, _notification_settings_keyboard(opted_out), photo=None,
    )


@router.callback_query(F.data == "notification_settings")
async def cb_notification_settings(callback: CallbackQuery, bot):
    await safe_answer(callback)
    await _render_notification_settings(callback, bot)


@router.callback_query(F.data == "marketing_optout")
async def cb_marketing_optout(callback: CallbackQuery, bot):
    await safe_answer(callback)
    await set_promotional_opt_out(callback.from_user.id, True)
    await _render_notification_settings(callback, bot)


@router.callback_query(F.data == "marketing_optin")
async def cb_marketing_optin(callback: CallbackQuery, bot):
    await safe_answer(callback)
    await set_promotional_opt_out(callback.from_user.id, False)
    await _render_notification_settings(callback, bot)
