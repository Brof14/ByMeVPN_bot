"""
Email authentication handler for existing ByMeVPN clients.
"""
import logging
import re

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery

import email_identity
from config import SUPPORT_USERNAME
from database import (
    ensure_user, get_user_by_email, link_telegram_to_user, has_active_subscription
)
from keyboards import authorized_user_menu, back_to_menu
from states import EmailAuth
from utils import safe_answer

logger = logging.getLogger(__name__)
router = Router()

# Email validation regex
EMAIL_REGEX = re.compile(r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$')


def generate_auth_code() -> str:
    """Generate 6-digit random code."""
    return f"{secrets.randbelow(1_000_000):06d}"


def is_valid_email(email: str) -> bool:
    """Validate email format."""
    return bool(EMAIL_REGEX.match(email.strip()))


# ---------------------------------------------------------------------------
# Entry point: "Я уже клиент ByMeVPN" button
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "auth_existing_client")
async def cb_existing_client(callback: CallbackQuery, state: FSMContext):
    """Handler for 'Я уже клиент ByMeVPN' button."""
    await safe_answer(callback)
    await state.set_state(EmailAuth.waiting_email)

    text = (
        "<b>Вход для клиентов ByMeVPN</b>\n\n"
        "Отправьте email, указанный при оформлении подписки.\n"
        "Для отмены отправьте /cancel."
    )
    try:
        await callback.message.edit_text(text, reply_markup=back_to_menu())
    except Exception:
        # Message has no text (e.g., photo), send new message
        await callback.message.answer(text, reply_markup=back_to_menu())


# ---------------------------------------------------------------------------
# Step 2: Email input handler
# ---------------------------------------------------------------------------

@router.message(EmailAuth.waiting_email, F.text)
async def process_email(message: Message, state: FSMContext):
    """Process email input from user."""
    email = message.text.strip()

    # Check for cancel command
    if email.lower() == '/cancel':
        await state.clear()
        await message.answer("Вход отменён.")
        # Return to main menu
        from handlers.start import _send_main_menu
        await _send_main_menu(message.bot, message, message.from_user.id, message.from_user.first_name or "друг")
        return

    # Validate email format
    if not is_valid_email(email):
        await message.answer(
            "<b>Проверьте email</b>\n\n"
            "Отправьте адрес в формате name@example.com.\n"
            "Для отмены отправьте /cancel."
        )
        return

    # Ensure user exists in database
    await ensure_user(message.from_user.id, message.from_user.username)

    # Check if email exists in database
    existing_user = await get_user_by_email(email)

    if not existing_user:
        await message.answer(
            "<b>Аккаунт не найден</b>\n\n"
            f"Проверьте email или напишите в поддержку {SUPPORT_USERNAME}.",
            reply_markup=back_to_menu()
        )
        await state.clear()
        return

    # Issue the same one-time, HMAC-stored code used by the native apps.
    try:
        code = await email_identity.issue_verification_code(int(existing_user["user_id"]))
        await email_identity.send_verification_code(email, code)
    except email_identity.EmailCodeCooldownError as exc:
        await message.answer(
            f"Новый код можно запросить через {exc.retry_after} сек.",
            reply_markup=back_to_menu()
        )
        return
    except Exception:
        logger.exception("Could not issue email sign-in code")
        await message.answer(
            "Не удалось отправить письмо. Попробуйте позже или обратитесь в поддержку.",
            reply_markup=back_to_menu()
        )
        await state.clear()
        return

    # Store email and user_id in state for verification
    await state.update_data(
        auth_email=email,
        auth_user_id=existing_user["user_id"]
    )

    # Move to code verification state
    await state.set_state(EmailAuth.waiting_code)

    # Send confirmation message with exact text as specified
    await message.answer(
        "<b>Код отправлен</b>\n\n"
        f"Письмо пришло на {email}. Отправьте код из письма следующим сообщением.\n"
        "Код действует 10 минут. Для отмены отправьте /cancel."
    )


# ---------------------------------------------------------------------------
# Step 4: Code verification handler
# ---------------------------------------------------------------------------

@router.message(EmailAuth.waiting_code, F.text)
async def process_code(message: Message, state: FSMContext):
    """Process verification code input from user."""
    code_input = message.text.strip()

    # Check for cancel command
    if code_input.lower() == '/cancel':
        await state.clear()
        await message.answer("Вход отменён.")
        # Return to main menu
        from handlers.start import _send_main_menu
        await _send_main_menu(message.bot, message, message.from_user.id, message.from_user.first_name or "друг")
        return

    # Get stored data
    data = await state.get_data()
    email = data.get("auth_email")
    existing_user_id = data.get("auth_user_id")

    if not email or not existing_user_id:
        await message.answer(
            "Время ожидания истекло. Начните вход заново.",
            reply_markup=back_to_menu()
        )
        await state.clear()
        return

    # Verify and consume the same HMAC-protected one-time code used by the apps.
    is_valid = await email_identity.verify_verification_code(
        int(existing_user_id), code_input,
    )

    if not is_valid:
        await message.answer(
            "<b>Код не подошёл</b>\n\n"
            "Проверьте код и отправьте его ещё раз. Чтобы начать вход заново, отправьте /cancel."
        )
        return

    # Code is valid - link this Telegram account to the user
    current_telegram_id = message.from_user.id

    # Update the existing user's record with new telegram ID
    # Or if it's the same user, just confirm
    if existing_user_id != current_telegram_id:
        # Link the telegram ID to the existing account
        await link_telegram_to_user(current_telegram_id, email)
        logger.info(
            "User %d linked to account %d via email %s",
            current_telegram_id, existing_user_id, email
        )

    # Clear state
    await state.clear()

    # Show success message and authorized user menu
    await message.answer(
        "<b>Вы вошли в аккаунт</b>\n\n"
        "Добро пожаловать в ByMeVPN!",
        reply_markup=authorized_user_menu()
    )


# ---------------------------------------------------------------------------
# Cancel command handler for any auth state
# ---------------------------------------------------------------------------

@router.message(F.text == "/cancel")
async def cmd_cancel(message: Message, state: FSMContext):
    """Cancel any ongoing authentication flow."""
    current_state = await state.get_state()
    if current_state and current_state.startswith("EmailAuth"):
        await state.clear()
        await message.answer("Вход отменён.")
        # Return to main menu
        from handlers.start import _send_main_menu
        await _send_main_menu(message.bot, message, message.from_user.id, message.from_user.first_name or "друг")
