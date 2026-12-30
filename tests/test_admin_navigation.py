"""Admin navigation regression tests; no production database required."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from handlers.admin import (
    _main_kb, _clients_kb, _finances_kb, _growth_kb,
    _growth_tools_kb, _operations_kb, _operations_tools_kb,
    cb_admin_clients_menu, _growth_focus,
)


def actions(keyboard):
    return [
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
        if button.callback_data
    ]


class AdminNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_promo_value_rejects_nonfinite_and_fractional_days(self):
        from handlers.admin import receive_promo_value
        for value, promo_type in (("nan", "percent"), ("2.5", "days"), ("3.5", "fixed")):
            message = SimpleNamespace(from_user=SimpleNamespace(id=1), text=value, answer=AsyncMock())
            state = SimpleNamespace(get_data=AsyncMock(return_value={"promo_type": promo_type}), update_data=AsyncMock(), set_state=AsyncMock())
            with patch("handlers.admin._is_admin", return_value=True):
                await receive_promo_value(message, state)
            state.update_data.assert_not_awaited()
            state.set_state.assert_not_awaited()
            message.answer.assert_awaited_once()
    def test_growth_focus_uses_the_largest_observed_conversion_gap(self):
        focus, stage = _growth_focus({
            "registered": 100, "viewed": 80, "selected": 60,
            "checkout": 50, "paid": 10,
        })
        self.assertEqual(stage, "Начало оплаты → Успешная оплата")
        self.assertIn("20.0%", focus)
        self.assertIn("ошибки провайдеров", focus)

    def test_growth_focus_does_not_make_claims_on_small_samples(self):
        focus, stage = _growth_focus({
            "registered": 12, "viewed": 9, "selected": 3,
            "checkout": 2, "paid": 1,
        })
        self.assertEqual(stage, "Недостаточно данных")
        self.assertIn("мало данных", focus.lower())

    def test_home_is_task_focused(self):
        home = _main_kb()
        self.assertEqual(len(home.inline_keyboard), 3)
        self.assertEqual(
            actions(home),
            ["admin_stats", "admin_clients_menu", "admin_finance_menu", "admin_growth", "admin_search", "admin_ops_menu"],
        )

    def test_admin_home_places_six_actions_in_three_two_column_rows(self):
        self.assertEqual([len(row) for row in _main_kb().inline_keyboard], [2, 2, 2])

    async def test_search_accepts_case_insensitive_username(self):
        from handlers.admin import receive_search
        query = AsyncMock()
        query.fetchall = AsyncMock(return_value=[(123456789,)])
        db = SimpleNamespace(execute=AsyncMock(return_value=query))
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=1), text="@ExampleUser", answer=AsyncMock(), bot=object(),
        )
        state = SimpleNamespace(get_data=AsyncMock(return_value={}), clear=AsyncMock())
        with (
            patch("handlers.admin._is_admin", return_value=True),
            patch("handlers.admin.get_db", new=AsyncMock(return_value=db)),
            patch("handlers.admin._show_user", new=AsyncMock()) as show_user,
        ):
            await receive_search(message, state)
        self.assertEqual(db.execute.await_args.args[0].split("WHERE")[1].split("ORDER BY")[0].strip(), "lower(username)=lower(?)")
        self.assertEqual(db.execute.await_args.args[1], ("ExampleUser",))
        show_user.assert_awaited_once_with(message, 123456789)

    def test_all_previous_admin_actions_stay_reachable(self):
        available = set()
        for menu in (_main_kb(), _clients_kb(), _finances_kb(), _growth_kb(), _growth_tools_kb(), _operations_kb(), _operations_tools_kb()):
            available.update(actions(menu))
        required = {
            "admin_stats", "admin_users:0", "admin_all_keys:0", "admin_payments",
            "admin_broadcast", "admin_finance", "admin_refunds", "admin_growth",
            "admin_system", "admin_key_errors:0", "admin_export_csv",
            "admin_logs:0", "admin_mass_trial", "admin_mass_days",
            "admin_cleanup", "admin_settings", "admin_search",
        }
        self.assertFalse(required - available, required - available)

    def test_expense_and_advanced_tools_are_reachable_without_cluttering_home(self):
        finance_actions = set(actions(_finances_kb()))
        self.assertIn("admin_expenses", finance_actions)
        self.assertIn("admin_finance", finance_actions)
        self.assertNotIn("admin_cleanup", finance_actions)
        growth_actions = set(actions(_growth_kb()))
        self.assertIn("admin_growth_tools", growth_actions)
        self.assertNotIn("admin_source_revenue", growth_actions)
        self.assertIn("admin_source_revenue", set(actions(_growth_tools_kb())))
        self.assertIn("admin_ops_tools", set(actions(_operations_kb())))
        self.assertIn("admin_cleanup", set(actions(_operations_tools_kb())))

    async def test_unauthorized_user_cannot_open_admin_sections(self):
        message = SimpleNamespace(edit_text=AsyncMock())
        callback = SimpleNamespace(from_user=SimpleNamespace(id=999), message=message)
        with (
            patch("handlers.admin._is_admin", return_value=False),
            patch("handlers.admin.safe_answer", new=AsyncMock()) as answer,
        ):
            await cb_admin_clients_menu(callback)
        message.edit_text.assert_not_awaited()
        answer.assert_awaited_once_with(callback, "Нет доступа.", alert=True)


    async def test_admin_key_detail_rejects_a_stale_or_mismatched_owner_id(self):
        from handlers.admin import cb_key_detail
        callback = SimpleNamespace(
            data="admin_key_detail:42:123",
            from_user=SimpleNamespace(id=1),
            message=SimpleNamespace(edit_text=AsyncMock()),
        )
        with (
            patch("handlers.admin._is_admin", return_value=True),
            patch("handlers.admin.safe_answer", new=AsyncMock()) as answer,
            patch("database.get_key_by_id", new=AsyncMock(return_value={"id": 42, "user_id": 456})),
        ):
            await cb_key_detail(callback)
        answer.assert_awaited_once_with(callback, "Ключ не найден у этого пользователя.", alert=True)
        callback.message.edit_text.assert_not_awaited()

    async def test_admin_quick_extension_rejects_mismatched_owner_and_unapproved_days(self):
        from handlers.admin import cb_key_add_days
        callback = SimpleNamespace(
            data="admin_key_add_days:42:123:30",
            from_user=SimpleNamespace(id=1),
            message=SimpleNamespace(edit_text=AsyncMock()),
        )
        with (
            patch("handlers.admin._is_admin", return_value=True),
            patch("handlers.admin.safe_answer", new=AsyncMock()) as answer,
            patch("database.get_key_by_id", new=AsyncMock(return_value={"id": 42, "user_id": 456})),
            patch("database.extend_key", new=AsyncMock()) as extend,
        ):
            await cb_key_add_days(callback)
        answer.assert_awaited_once_with(callback, "Ключ не найден у этого пользователя.", alert=True)
        extend.assert_not_awaited()

        callback.data = "admin_key_add_days:42:456:365"
        with (
            patch("handlers.admin._is_admin", return_value=True),
            patch("handlers.admin.safe_answer", new=AsyncMock()) as answer,
            patch("database.get_key_by_id", new=AsyncMock()) as lookup,
            patch("database.extend_key", new=AsyncMock()) as extend,
        ):
            await cb_key_add_days(callback)
        answer.assert_awaited_once_with(callback, "Недопустимый срок продления.", alert=True)
        lookup.assert_not_awaited()
        extend.assert_not_awaited()

if __name__ == "__main__":
    unittest.main()
