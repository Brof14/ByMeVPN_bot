"""Fallback for unknown commands and text; open the main menu immediately.

Keep this router last and restrict it to idle FSM state. Do not log raw
customer text (it can contain login URLs, subscription links, or credentials).
"""
from aiogram import Bot, Router, F
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from async_utils import monitor_performance

router = Router()


async def _open_main_menu(message: Message, bot: Bot) -> None:
    from database import ensure_user
    from handlers.start import _send_main_menu

    user = message.from_user
    try:
        await ensure_user(user.id, getattr(user, "username", None))
    except Exception:
        pass
    name = (
        getattr(user, "full_name", None)
        or getattr(user, "first_name", None)
        or "Друг"
    )
    await _send_main_menu(bot, message, user.id, name)


@router.message(F.command, StateFilter(None))
@monitor_performance("fallback_command")
async def fallback_command(message: Message, bot: Bot, state: FSMContext) -> None:
    await _open_main_menu(message, bot)


@router.message(F.text & ~F.command, StateFilter(None))
@monitor_performance("fallback_text")
async def fallback_text(message: Message, bot: Bot, state: FSMContext) -> None:
    await _open_main_menu(message, bot)
