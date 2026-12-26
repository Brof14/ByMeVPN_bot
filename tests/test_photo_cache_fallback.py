import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.types import FSInputFile


class AnimationCacheFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejected_cached_file_id_retries_bundled_animation(self):
        from utils import _send_animation_with_cache_fallback

        animation = "/app/assets/animations/default_v3.mp4"
        bot = SimpleNamespace(
            token="12345:test-token",
            send_animation=AsyncMock(side_effect=[
                RuntimeError("wrong file identifier"),
                SimpleNamespace(animation=SimpleNamespace(file_id="fresh-id")),
            ]),
        )
        with (
            patch("utils._animation_source", new=AsyncMock(return_value=("stale-file-id", "12345:default_v3.mp4"))),
            patch("utils._remember_animation_file_id", new=AsyncMock()),
        ):
            await _send_animation_with_cache_fallback(bot, 123, animation, "Тарифы")

        self.assertEqual(bot.send_animation.await_count, 2)
        fallback = bot.send_animation.await_args_list[1].kwargs["animation"]
        self.assertIsInstance(fallback, FSInputFile)
        self.assertEqual(fallback.path, animation)


if __name__ == "__main__":
    unittest.main()
