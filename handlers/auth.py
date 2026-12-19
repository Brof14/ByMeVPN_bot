"""
Email authentication handler for existing ByMeVPN clients.
"""
import asyncio
import logging
import secrets
import re
import smtplib
import time
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery

from config import SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, SMTP_FROM, SUPPORT_USERNAME
from database import (
    ensure_user, get_user_by_email, save_email_auth_code,
    verify_email_auth_code, link_telegram_to_user, has_active_subscription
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


async def send_auth_email(to_email: str, code: str) -> bool:
    """Send authentication code via SMTP."""
    if not all([SMTP_HOST, SMTP_USER, SMTP_PASSWORD, SMTP_FROM]):
        logger.error("SMTP settings not configured")
        return False

    try:
        msg = MIMEMultipart('alternative')
        msg['Subject'] = 'ByMeVPN - Код для входа'
        msg['From'] = SMTP_FROM
        msg['To'] = to_email

        text_body = f"""Здравствуйте!

Ваш одноразовый код для входа в ByMeVPN: {code}

Код действителен в течение 5 минут.
Если вы не запрашивали этот код, просто проигнорируйте это письмо.

С уважением,
Команда ByMeVPN
"""

        html_body = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <style>
        body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; }}
        .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
        .code {{ font-size: 32px; font-weight: bold; color: #2c5aa0; letter-spacing: 8px; padding: 20px; background: #f5f5f5; border-radius: 8px; text-align: center; margin: 20px 0; }}
        .footer {{ margin-top: 30px; font-size: 12px; color: #666; }}
    </style>
</head>
<body>
    <div class="container">
        <h2>Здравствуйте!</h2>
        <p>Ваш одноразовый код для входа в ByMeVPN:</p>
        <div class="code">{code}</div>
        <p>Код действителен в течение <strong>5 минут</strong>.</p>
        <p>Если вы не запрашивали этот код, просто проигнорируйте это письмо.</p>
        <div class="footer">
            С уважением,<br>
            Команда ByMeVPN
        </div>
    </div>
</body>
</html>"""

        part1 = MIMEText(text_body, 'plain', 'utf-8')
        part2 = MIMEText(html_body, 'html', 'utf-8')

        msg.attach(part1)
        msg.attach(part2)

        # SMTP is blocking; run it in a worker thread so it cannot stall
        # Telegram update processing while DNS/TLS/authentication is in progress.
        await asyncio.to_thread(_send_smtp_message, to_email, msg.as_string())

        logger.info("Auth email sent to %s", to_email)
        return True

    except Exception as e:
        logger.error("Failed to send auth email to %s: %s", to_email, e)
        return False


def _send_smtp_message(to_email: str, message: str) -> None:
    """Blocking SMTP transport, intentionally called via asyncio.to_thread."""
    if SMTP_PORT == 465:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=15) as server:
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.sendmail(SMTP_FROM, to_email, message)
        return
    if SMTP_PORT == 587:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.sendmail(SMTP_FROM, to_email, message)
        return
    raise RuntimeError("Email SMTP port must be 465 or 587")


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

    # Generate and send code
    code = generate_auth_code()
    expires_at = int(time.time()) + 300  # 5 minutes

    # Save code to database
    await save_email_auth_code(existing_user["user_id"], email, code, expires_at)

    # Send email
    email_sent = await send_auth_email(email, code)

    if not email_sent:
        await message.answer(
            "Не удалось отправить письмо. Попробуйте ещё раз позже или напишите в поддержку.",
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
        "Код действует 5 минут. Для отмены отправьте /cancel."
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

    # Verify code
    # Use existing_user_id for verification since that's where we saved the code
    is_valid = await verify_email_auth_code(existing_user_id, code_input)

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
