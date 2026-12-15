"""Utility helpers for ByMeVPN bot."""
import asyncio
import json
import logging
import os
from pathlib import Path

from aiogram import Bot
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    FSInputFile,
    InputMediaPhoto,
    LinkPreviewOptions,
)
from aiogram.exceptions import TelegramBadRequest

from async_utils import monitor_performance, get_preloaded
from constants import LOGO_URL  # Backward compatibility for existing handlers.
from bot_assets import display_artwork
from bot_style import normalize_navigation, _rich_photo_message, _is_payment_rich_screen, _rich_message_enabled

_photo_file_ids: dict[str, str] = {}
_photo_cache_loaded: set[str] = set()
_photo_cache_lock = asyncio.Lock()
_PHOTO_CAPTION_LIMIT = 1024
logger = logging.getLogger(__name__)


def _no_link_preview() -> LinkPreviewOptions:
    """Keep legal and support links clickable without embedding Instant View."""
    return LinkPreviewOptions(is_disabled=True)


async def get_cached_bot_info(bot: Bot):
    """Use aiogram's per-bot getMe cache, with a fallback for lightweight adapters."""
    cached_getter = getattr(bot, "me", None)
    if callable(cached_getter):
        return await cached_getter()
    return await bot.get_me()


def _bot_media_namespace(bot: Bot | None) -> str:
    """Stable, non-secret cache namespace for a Telegram bot account."""
    token = str(getattr(bot, "token", ""))
    bot_id = token.partition(":")[0]
    return bot_id if bot_id.isdecimal() else "default"


def _photo_cache_path(bot: Bot | None = None) -> Path:
    configured = os.getenv("BOT_MEDIA_CACHE_FILE")
    path = Path(configured) if configured else Path("/app/data/telegram-photo-file-ids.json")
    namespace = _bot_media_namespace(bot)
    return path.with_name(f"{path.stem}-{namespace}{path.suffix or '.json'}")


async def _load_photo_cache(bot: Bot | None = None) -> None:
    namespace = _bot_media_namespace(bot)
    if namespace in _photo_cache_loaded:
        return
    async with _photo_cache_lock:
        if namespace in _photo_cache_loaded:
            return
        try:
            loaded = json.loads(_photo_cache_path(bot).read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                _photo_file_ids.update({f"{namespace}:{k}": str(v) for k, v in loaded.items() if isinstance(v, str)})
        except (OSError, ValueError, TypeError):
            pass
        _photo_cache_loaded.add(namespace)


async def _photo_source(photo: str, bot: Bot | None = None):
    """Return a cached Telegram file_id or a local upload source."""
    path = Path(photo)
    if not path.is_file():
        return photo, None
    namespace = _bot_media_namespace(bot)
    await _load_photo_cache(bot)
    key = f"{namespace}:{path.name}"
    return _photo_file_ids.get(key) or FSInputFile(path), key


async def _remember_photo_file_id(key: str | None, message: Message, bot: Bot | None = None) -> None:
    if not key:
        return
    photos = getattr(message, "photo", None) or []
    if not photos:
        return
    namespace = _bot_media_namespace(bot)
    await _load_photo_cache(bot)
    async with _photo_cache_lock:
        _photo_file_ids[key] = photos[-1].file_id
        path = _photo_cache_path(bot)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix(path.suffix + ".tmp")
            cached = {
                cache_key.split(":", 1)[1]: file_id
                for cache_key, file_id in _photo_file_ids.items()
                if cache_key.startswith(f"{namespace}:")
            }
            temp.write_text(json.dumps(cached, separators=(",", ":")), encoding="utf-8")
            temp.replace(path)
        except OSError:
            # The in-memory cache still speeds up this process; persistent
            # caching is a best-effort optimization, not a delivery dependency.
            pass


async def _send_photo_with_cache_fallback(
    bot: Bot, chat_id: int, photo: str, caption: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message:
    """Retry a rejected cached Telegram file_id with the bundled local image."""
    source, cache_key = await _photo_source(photo, bot)
    try:
        sent = await bot.send_photo(
            chat_id=chat_id, photo=source, caption=caption, parse_mode="HTML",
            reply_markup=reply_markup,
        )
    except Exception as cached_error:
        if not cache_key or isinstance(source, FSInputFile):
            raise
        namespace = _bot_media_namespace(bot)
        _photo_file_ids.pop(f"{namespace}:{Path(photo).name}", None)
        logger.info("Cached Telegram artwork was rejected; retrying local file (%s)", type(cached_error).__name__)
        sent = await bot.send_photo(
            chat_id=chat_id, photo=FSInputFile(photo), caption=caption,
            parse_mode="HTML", reply_markup=reply_markup,
        )
    await _remember_photo_file_id(cache_key, sent, bot)
    return sent


async def send_photo_message(
    bot: Bot,
    chat_id: int,
    photo: str,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message:
    """Send a local banner, caching Telegram's file_id for later sends."""
    reply_markup = normalize_navigation(reply_markup)
    try:
        long_text = len(text) > _PHOTO_CAPTION_LIMIT
        sent = await _send_photo_with_cache_fallback(
            bot, chat_id, photo, "ByMeVPN" if long_text else text,
            None if long_text else reply_markup,
        )
        if long_text:
            return await bot.send_message(
                chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=reply_markup,
                link_preview_options=_no_link_preview(),
            )
        return sent
    except Exception:
        return await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            link_preview_options=_no_link_preview(),
        )

# ---------------------------------------------------------------------------
# Message sending helpers
# ---------------------------------------------------------------------------

async def _replace_text_screen(
    bot: Bot, current: Message, text: str,
    reply_markup: InlineKeyboardMarkup | None,
) -> Message:
    """Last-resort fallback: keep the old message; never delete customer history."""
    return await bot.send_message(
        chat_id=current.chat.id,
        text=text,
        parse_mode="HTML",
        reply_markup=reply_markup,
        link_preview_options=_no_link_preview(),
    )


@monitor_performance("send_or_edit")
async def send_or_edit(
    bot: Bot,
    target: "Message | CallbackQuery",
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    *,
    photo: str | None = None,
) -> Message:
    """Keep one customer screen and edit it in place whenever Telegram allows."""
    photo = display_artwork(photo)
    reply_markup = normalize_navigation(reply_markup)
    msg = target.message if isinstance(target, CallbackQuery) else target
    chat_id = msg.chat.id
    message_id = msg.message_id
    is_rich = bool(getattr(msg, "rich_message", None))
    is_photo = bool(getattr(msg, "photo", None)) and not is_rich

    # Payment is the only section rendered as a Rich Message. When returning
    # to it, edit the existing message with the same artwork and Rich HTML.
    payment_probe = type("PaymentScreenProbe", (), {
        "text": text, "caption": None, "reply_markup": reply_markup,
    })()
    if _rich_message_enabled() and _is_payment_rich_screen(payment_probe):
        if is_photo:
            # Telegram cannot turn a media message into a Rich Message with
            # editMessageText. Publish the payment Rich Message, then disable
            # the previous screen's buttons; never delete the old message.
            sent = await send_photo_message(bot, chat_id, photo, text, reply_markup)
            try:
                await bot.edit_message_reply_markup(
                    chat_id=chat_id, message_id=message_id, reply_markup=None,
                )
            except Exception:
                logger.info("Could not clear previous screen keyboard after checkout transition")
            return sent
        try:
            source, _ = await _photo_source(photo, bot)
            rich = _rich_photo_message(text, reply_markup, source)
            if rich is not None:
                return await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    rich_message=rich,
                )
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return msg
            logger.info("Rich checkout edit unavailable; falling back to a standard screen")
        except Exception:
            logger.exception("Could not edit payment Rich Message in place")

    # A standard photo screen can update its caption without changing the image.
    if is_photo:
        try:
            return await bot.edit_message_caption(
                chat_id=chat_id,
                message_id=message_id,
                caption=text,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return msg
            logger.info("Caption edit unavailable; trying an in-place media edit")
        except Exception:
            logger.exception("Caption edit failed; trying an in-place media edit")

    # Telegram supports replacing text and Rich Messages with media. This
    # preserves the message ID and keeps the approved ByMeVPN artwork visible.
    source, cache_key = await _photo_source(photo, bot)
    try:
        media = InputMediaPhoto(media=source, caption=text, parse_mode="HTML")
        edited = await bot.edit_message_media(
            chat_id=chat_id,
            message_id=message_id,
            media=media,
            reply_markup=reply_markup,
        )
        await _remember_photo_file_id(cache_key, edited, bot)
        return edited
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return msg
        logger.info("Media edit unavailable; trying a text edit (%s)", str(exc)[:180])
        if cache_key and not isinstance(source, FSInputFile):
            try:
                local_source = FSInputFile(Path(photo))
                media = InputMediaPhoto(media=local_source, caption=text, parse_mode="HTML")
                edited = await bot.edit_message_media(
                    chat_id=chat_id,
                    message_id=message_id,
                    media=media,
                    reply_markup=reply_markup,
                )
                await _remember_photo_file_id(cache_key, edited, bot)
                return edited
            except TelegramBadRequest as retry_exc:
                if "message is not modified" in str(retry_exc).lower():
                    return msg
                logger.info("Local artwork edit also unavailable (%s)", str(retry_exc)[:180])
            except Exception:
                logger.exception("Local artwork edit failed")
    except Exception:
        logger.exception("In-place media edit failed")

    # If a particular message cannot be edited, prefer changing its text over
    # deleting it. Only send a replacement when Telegram rejects both edits.
    try:
        return await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            link_preview_options=_no_link_preview(),
        )
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return msg
        logger.info("Text edit unavailable; publishing a non-destructive fallback (%s)", str(exc)[:180])
    except Exception:
        logger.exception("Text edit failed; publishing a non-destructive fallback")

    return await send_photo_message(bot, chat_id, photo, text, reply_markup)


async def send_text_screen(
    bot: Bot,
    target: "Message | CallbackQuery",
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message:
    """Show the approved brand artwork while preserving the current screen message."""
    reply_markup = normalize_navigation(reply_markup)
    msg = target.message if isinstance(target, CallbackQuery) else target
    return await send_or_edit(bot, target, text, reply_markup)


@monitor_performance("send_with_photo")
async def send_with_photo(
    bot: Bot,
    target: "Message | CallbackQuery",
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    *,
    photo: str | None = None,
) -> Message:
    """Send or edit a text-first screen; legacy artwork is suppressed centrally."""
    photo = display_artwork(photo)
    reply_markup = normalize_navigation(reply_markup)
    msg = target.message if isinstance(target, CallbackQuery) else target
    if isinstance(target, CallbackQuery):
        return await send_or_edit(bot, target, text, reply_markup, photo=photo)

    if photo:
        return await send_photo_message(bot, msg.chat.id, photo, text, reply_markup)

    return await bot.send_message(
        chat_id=msg.chat.id, text=text, parse_mode="HTML", reply_markup=reply_markup,
        link_preview_options=_no_link_preview(),
    )


async def safe_answer(callback: CallbackQuery, text: str = "", alert: bool = False) -> None:
    try:
        await callback.answer(text, show_alert=alert)
    except Exception:
        pass
