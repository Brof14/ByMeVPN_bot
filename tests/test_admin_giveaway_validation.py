"""Admin giveaway input limits prevent oversized campaigns and malformed copy."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


class GiveawayAdminValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_title_is_limited_to_eighty_characters(self):
        from handlers.admin import handle_gw_title
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=1), text="x" * 81,
            answer=AsyncMock(),
        )
        state = SimpleNamespace(update_data=AsyncMock(), set_state=AsyncMock())
        with patch("handlers.admin._is_admin", return_value=True):
            await handle_gw_title(message, state)
        state.update_data.assert_not_awaited()
        state.set_state.assert_not_awaited()
        self.assertIn("80 символов", message.answer.await_args.args[0])

    async def test_winner_count_is_limited_to_twenty(self):
        from handlers.admin import handle_gw_winners
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=1), text="21",
            answer=AsyncMock(),
        )
        state = SimpleNamespace(update_data=AsyncMock(), set_state=AsyncMock())
        with patch("handlers.admin._is_admin", return_value=True):
            await handle_gw_winners(message, state)
        state.update_data.assert_not_awaited()
        state.set_state.assert_not_awaited()
        self.assertIn("от 1 до 20", message.answer.await_args.args[0])

    async def test_duration_is_limited_to_one_year(self):
        from handlers.admin import handle_gw_duration
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=1), text="9000",
            answer=AsyncMock(),
        )
        state = SimpleNamespace(
            get_data=AsyncMock(return_value={"gw_title": "Тест", "gw_prize": 30, "gw_winners": 1}),
            clear=AsyncMock(),
        )
        with (
            patch("handlers.admin._is_admin", return_value=True),
            patch("handlers.admin.create_giveaway", new=AsyncMock()) as create,
        ):
            await handle_gw_duration(message, object(), state)
        create.assert_not_awaited()
        state.clear.assert_not_awaited()
        self.assertIn("365 дней", message.answer.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
