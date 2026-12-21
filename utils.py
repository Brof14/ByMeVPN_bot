"""Telegram screen helpers: customer media is delivered as animation, never a photo."""
import asyncio
import json
import logging
import os
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    FSInputFile,
    InputMediaAnimation,
    LinkPreviewOptions,
)

from async_utils import monitor_performance
from bot_assets import animation_metadata, display_animation
from bot_style import normalize_navigation

_animation_file_ids: dict[str, str] = {}
_animation_cache_loaded: set[str] = set()
_animation_cache_lock = asyncio.Lock()
_ANIMATION_CAPTION_LIMIT = 1024
logger = logging.getLogger(__name__)


def _no_link_preview() -> LinkPreviewOptions:
    return LinkPreviewOptions(is_disabled=True)


async def get_cached_bot_info(bot: Bot):
    """Use aiogram's per-bot getMe cache, with a fallback for lightweight adapters."""
    cached_getter = getattr(bot, "me", None)
    if callable(cached_getter):
        return await cached_getter()
    return await bot.get_me()


def _bot_media_namespace(bot: Bot | None) -> str:
    token = str(getattr(bot, "token", ""))
    bot_id = token.partition(":")[0]
    return bot_id if bot_id.isdecimal() else "default"


def _animation_cache_path(bot: Bot | None = None) -> Path:
    configured = os.getenv("BOT_ANIMATION_CACHE_FILE")
    path = Path(configured) if configured else Path("/app/data/telegram-animation-file-ids.json")
    namespace = _bot_media_namespace(bot)
    return path.with_name(f"{path.stem}-{namespace}{path.suffix or '.json'}")


async def _load_animation_cache(bot: Bot | None = None) -> None:
    namespace = _bot_media_namespace(bot)
    if namespace in _animation_cache_loaded:
        return
    async with _animation_cache_lock:
        if namespace in _animation_cache_loaded:
            return
        try:
            loaded = json.loads(_animation_cache_path(bot).read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                _animation_file_ids.update({
                    f"{namespace}:{key}": str(value)
                    for key, value in loaded.items()
                    if isinstance(value, str)
                })
        except (OSError, ValueError, TypeError):
            pass
        _animation_cache_loaded.add(namespace)


async def _animation_source(animation: str, bot: Bot | None = None):
    """Return Telegram's cached file_id, or the bundled MP4 upload source."""
    path = Path(animation)
    if not path.is_file():
        return animation, None
    await _load_animation_cache(bot)
    key = f"{_bot_media_namespace(bot)}:{path.name}"
    return _animation_file_ids.get(key) or FSInputFile(path), key


async def _remember_animation_file_id(
    key: str | None, message: Message, bot: Bot | None = None,
) -> None:
    if not key:
        return
    animation = getattr(message, "animation", None)
    file_id = getattr(animation, "file_id", None)
    if not file_id:
        return

    namespace = _bot_media_namespace(bot)
    await _load_animation_cache(bot)
    async with _animation_cache_lock:
        _animation_file_ids[key] = str(file_id)
        path = _animation_cache_path(bot)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix(path.suffix + ".tmp")
            cached = {
                cache_key.split(":", 1)[1]: value
                for cache_key, value in _animation_file_ids.items()
                if cache_key.startswith(f"{namespace}:")
            }
            temp.write_text(json.dumps(cached, separators=(",", ":")), encoding="utf-8")
            temp.replace(path)
        except OSError:
            # Persistent file_id caching is an optimization, not a delivery dependency.
            pass


async def _send_animation_with_cache_fallback(
    bot: Bot,
    chat_id: int,
    animation: str,
    caption: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message:
    """Retry a rejected cached file_id with the bundled MP4."""
    source, cache_key = await _animation_source(animation, bot)
    metadata = animation_metadata(animation)
    try:
        sent = await bot.send_animation(
            chat_id=chat_id,
            animation=source,
            caption=caption,
            parse_mode="HTML",
            reply_markup=reply_markup,
            **metadata,
        )
    except Exception as cached_error:
        if not cache_key or isinstance(source, FSInputFile):
            raise
        namespace = _bot_media_namespace(bot)
        _animation_file_ids.pop(f"{namespace}:{Path(animation).name}", None)
        logger.info(
            "Cached Telegram animation was rejected; retrying the bundled MP4 (%s)",
            type(cached_error).__name__,
        )
        sent = await bot.send_animation(
            chat_id=chat_id,
            animation=FSInputFile(animation),
            caption=caption,
            parse_mode="HTML",
            reply_markup=reply_markup,
            **metadata,
        )
    await _remember_animation_file_id(cache_key, sent, bot)
    return sent


async def send_animation_message(
    bot: Bot,
    chat_id: int,
    animation: str | None,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message:
    """Send an animated section screen and cache Telegram's animation file_id."""
    animation = display_animation(animation)
    reply_markup = normalize_navigation(reply_markup)
    long_text = len(text) > _ANIMATION_CAPTION_LIMIT
    try:
        sent = await _send_animation_with_cache_fallback(
            bot,
            chat_id,
            animation,
            "ByMeVPN" if long_text else text,
            None if long_text else reply_markup,
        )
        if long_text:
            return await bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="HTML",
                reply_markup=reply_markup,
                link_preview_options=_no_link_preview(),
            )
        return sent
    except Exception:
        logger.exception("Could not send Telegram animation screen")
        # Never fall back to a static image. Keep the requested screen readable.
        return await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            link_preview_options=_no_link_preview(),
        )


# Compatibility wrapper for subscription delivery and legacy handler imports.
# The legacy argument is now interpreted as an animation path, not a photo.
async def send_photo_message(
    bot: Bot,
    chat_id: int,
    photo: str,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message:
    return await send_animation_message(bot, chat_id, photo, text, reply_markup)


def _message_shows_animation(message: Message, selected: str, source) -> bool:
    """Whether the current screen already contains the requested animation."""
    animation = getattr(message, "animation", None)
    if not animation:
        return False
    existing_name = getattr(animation, "file_name", None)
    if isinstance(existing_name, str) and existing_name == Path(selected).name:
        return True
    existing_file_id = getattr(animation, "file_id", None)
    return (
        isinstance(existing_file_id, str)
        and isinstance(source, str)
        and existing_file_id == source
    )


@monitor_performance("send_or_edit")
async def send_or_edit(
    bot: Bot,
    target: "Message | CallbackQuery",
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    *,
    animation: str | None = None,
    photo: str | None = None,
) -> Message:
    """Keep the current customer screen animated, replacing legacy photo screens."""
    selected = display_animation(animation if animation is not None else photo)
    reply_markup = normalize_navigation(reply_markup)
    is_callback = isinstance(target, CallbackQuery)
    msg = target.message if is_callback else target
    chat_id = msg.chat.id
    message_id = msg.message_id

    source, cache_key = await _animation_source(selected, bot)

    # Never replace the media when the screen already shows the same clip.
    # Re-sending media through editMessageMedia resets animation playback on
    # several Telegram clients, so update only caption/buttons in that case.
    if (
        len(text) <= _ANIMATION_CAPTION_LIMIT
        and _message_shows_animation(msg, selected, source)
    ):
        try:
            edited = await bot.edit_message_caption(
                chat_id=chat_id,
                message_id=message_id,
                caption=text,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
            return edited
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return msg
            logger.info(
                "Animation caption edit unavailable; keeping media edit (%s)",
                str(exc)[:180],
            )
        except Exception:
            logger.exception("In-place animation caption edit failed")

    # Convert text, old photo, or previous animation messages to the new clip.
    metadata = animation_metadata(selected)
    try:
        media = InputMediaAnimation(
            media=source, caption=text, parse_mode="HTML", **metadata,
        )
        edited = await bot.edit_message_media(
            chat_id=chat_id,
            message_id=message_id,
            media=media,
            reply_markup=reply_markup,
        )
        await _remember_animation_file_id(cache_key, edited, bot)
        return edited
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return msg
        logger.info("Animation media edit unavailable; replacing screen (%s)", str(exc)[:180])
        if cache_key and not isinstance(source, FSInputFile):
            try:
                media = InputMediaAnimation(
                    media=FSInputFile(Path(selected)),
                    caption=text,
                    parse_mode="HTML",
                    **metadata,
                )
                edited = await bot.edit_message_media(
                    chat_id=chat_id,
                    message_id=message_id,
                    media=media,
                    reply_markup=reply_markup,
                )
                await _remember_animation_file_id(cache_key, edited, bot)
                return edited
            except TelegramBadRequest as retry_exc:
                if "message is not modified" in str(retry_exc).lower():
                    return msg
                logger.info("Local animation edit also unavailable (%s)", str(retry_exc)[:180])
            except Exception:
                logger.exception("Local animation edit failed")
    except Exception:
        logger.exception("In-place animation edit failed")

    # A failed edit must not erase the existing screen. Publish the new animation;
    # if Telegram also rejects media, send_animation_message falls back to text only.
    return await send_animation_message(bot, chat_id, selected, text, reply_markup)


async def send_text_screen(
    bot: Bot,
    target: "Message | CallbackQuery",
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message:
    """Show the universal animation while preserving the active customer screen."""
    return await send_or_edit(bot, target, text, reply_markup)


@monitor_performance("send_with_animation")
async def send_with_animation(
    bot: Bot,
    target: "Message | CallbackQuery",
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    *,
    animation: str | None = None,
) -> Message:
    """Send or edit a section screen with its dedicated or universal animation."""
    selected = display_animation(animation)
    reply_markup = normalize_navigation(reply_markup)
    msg = target.message if isinstance(target, CallbackQuery) else target
    if isinstance(target, CallbackQuery):
        return await send_or_edit(bot, target, text, reply_markup, animation=selected)
    return await send_animation_message(bot, msg.chat.id, selected, text, reply_markup)


# Compatibility wrapper: legacy handlers pass their section asset as photo=.
@monitor_performance("send_with_photo_compat")
async def send_with_photo(
    bot: Bot,
    target: "Message | CallbackQuery",
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    *,
    photo: str | None = None,
) -> Message:
    return await send_with_animation(
        bot, target, text, reply_markup, animation=photo,
    )


async def safe_answer(callback: CallbackQuery, text: str = "", alert: bool = False) -> None:
    try:
        await callback.answer(text, show_alert=alert)
    except Exception:
        pass
