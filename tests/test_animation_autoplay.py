"""Autoplay hardening for customer section animations.

Telegram clients can reset animation playback when ``editMessageMedia``
replaces media. Navigating between screens that share the same clip should
therefore update only the caption and inline keyboard.
"""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.types import InputMediaAnimation

import bot_assets
from utils import send_or_edit


class AnimationAutoplayTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_animation_clip_edits_caption_without_replacing_media(self):
        message = SimpleNamespace(
            chat=SimpleNamespace(id=12),
            message_id=34,
            animation=SimpleNamespace(file_name="new_year_v3.mp4", file_id="old-id"),
        )
        edited = SimpleNamespace(message_id=34, animation=message.animation)
        bot = SimpleNamespace(
            edit_message_caption=AsyncMock(return_value=edited),
            edit_message_media=AsyncMock(),
            send_animation=AsyncMock(),
            delete_message=AsyncMock(),
        )
        with patch("utils._animation_source", new=AsyncMock(return_value=("cached-id", "key"))):
            result = await send_or_edit(bot, message, "Обновлённый экран")

        self.assertIs(result, edited)
        bot.edit_message_caption.assert_awaited_once_with(
            chat_id=12,
            message_id=34,
            caption="Обновлённый экран",
            parse_mode="HTML",
            reply_markup=None,
        )
        bot.edit_message_media.assert_not_awaited()
        bot.send_animation.assert_not_awaited()
        bot.delete_message.assert_not_awaited()

    async def test_same_animation_detected_by_cached_file_id(self):
        message = SimpleNamespace(
            chat=SimpleNamespace(id=12),
            message_id=34,
            animation=SimpleNamespace(file_name=None, file_id="cached-id"),
        )
        edited = SimpleNamespace(message_id=34, animation=message.animation)
        bot = SimpleNamespace(
            edit_message_caption=AsyncMock(return_value=edited),
            edit_message_media=AsyncMock(),
            send_animation=AsyncMock(),
        )
        with patch("utils._animation_source", new=AsyncMock(return_value=("cached-id", "key"))):
            result = await send_or_edit(bot, message, "Экран")

        self.assertIs(result, edited)
        bot.edit_message_caption.assert_awaited_once()
        bot.edit_message_media.assert_not_awaited()

    async def test_different_animation_still_replaces_media_with_metadata(self):
        message = SimpleNamespace(
            chat=SimpleNamespace(id=12),
            message_id=34,
            animation=SimpleNamespace(file_name="welcome_v3.mp4", file_id="old-id"),
        )
        edited = SimpleNamespace(message_id=34, animation=object())
        bot = SimpleNamespace(
            edit_message_caption=AsyncMock(),
            edit_message_media=AsyncMock(return_value=edited),
            send_animation=AsyncMock(),
            delete_message=AsyncMock(),
        )
        with (
            patch("utils._animation_source", new=AsyncMock(return_value=("cached-plan-id", "key"))),
            patch("utils._remember_animation_file_id", new=AsyncMock()),
        ):
            result = await send_or_edit(
                bot, message, "Тарифы", animation=bot_assets.PLANS,
            )

        self.assertIs(result, edited)
        bot.edit_message_caption.assert_not_awaited()
        bot.edit_message_media.assert_awaited_once()
        media = bot.edit_message_media.await_args.kwargs["media"]
        self.assertIsInstance(media, InputMediaAnimation)
        self.assertEqual(media.width, 640)
        self.assertEqual(media.height, 360)
        self.assertEqual(media.duration, 3)
        self.assertEqual(media.caption, "Тарифы")

    async def test_caption_edit_failure_falls_back_to_media_edit(self):
        message = SimpleNamespace(
            chat=SimpleNamespace(id=12),
            message_id=34,
            animation=SimpleNamespace(file_name="new_year_v3.mp4", file_id="old-id"),
        )
        edited = SimpleNamespace(message_id=34, animation=object())
        bot = SimpleNamespace(
            edit_message_caption=AsyncMock(side_effect=RuntimeError("caption unsupported")),
            edit_message_media=AsyncMock(return_value=edited),
            send_animation=AsyncMock(),
            delete_message=AsyncMock(),
        )
        with (
            patch("utils._animation_source", new=AsyncMock(return_value=("cached-about-id", "key"))),
            patch("utils._remember_animation_file_id", new=AsyncMock()),
        ):
            result = await send_or_edit(
                bot, message, "О сервисе", animation=bot_assets.ABOUT,
            )

        self.assertIs(result, edited)
        bot.edit_message_caption.assert_awaited_once()
        bot.edit_message_media.assert_awaited_once()

    async def test_send_animation_passes_dimensions_and_duration(self):
        from utils import _send_animation_with_cache_fallback

        bot = SimpleNamespace(
            token="12345:test-token",
            send_animation=AsyncMock(return_value=SimpleNamespace(
                animation=SimpleNamespace(file_id="fresh-id"),
            )),
        )
        with (
            patch("utils._animation_source", new=AsyncMock(return_value=("cached-id", None))),
            patch("utils._remember_animation_file_id", new=AsyncMock()),
        ):
            await _send_animation_with_cache_fallback(
                bot, 123, bot_assets.MENU, "Меню",
            )

        kwargs = bot.send_animation.await_args.kwargs
        self.assertEqual(kwargs["width"], 640)
        self.assertEqual(kwargs["height"], 360)
        self.assertEqual(kwargs["duration"], 3)

    def test_animation_metadata_is_empty_for_unknown_asset(self):
        self.assertEqual(bot_assets.animation_metadata("/tmp/custom.mp4"), {})
        self.assertEqual(bot_assets.animation_metadata(None), {})


if __name__ == "__main__":
    unittest.main()
