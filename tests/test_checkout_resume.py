"""Checkout recovery restores only a saved plan and recalculates its current quote."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


class CheckoutResumeTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_recalculates_price_and_does_not_restore_promo(self):
        from handlers.buy import cb_checkout_resume
        callback = SimpleNamespace(from_user=SimpleNamespace(id=700), data="checkout_resume")
        state = SimpleNamespace(set_state=AsyncMock(), update_data=AsyncMock())
        draft = {"months": 3, "devices": 5, "renew_key_id": 0}
        with (
            patch("handlers.buy.safe_answer", new=AsyncMock()),
            patch("database.get_checkout_draft", new=AsyncMock(return_value=draft)),
            patch("handlers.buy._show_checkout", new=AsyncMock()) as show,
        ):
            await cb_checkout_resume(callback, object(), state)
        state.set_state.assert_awaited_once()
        data = state.update_data.await_args.kwargs
        self.assertEqual(data["months"], 3)
        self.assertEqual(data["devices"], 5)
        self.assertEqual(data["price_rub"], 419)
        self.assertEqual(data["days"], 90)
        self.assertEqual(data["promo_code"], "")
        self.assertEqual(data["promo_info"], {})
        self.assertTrue(data["checkout_autorenew_disclosed"])
        show.assert_awaited_once()
        self.assertEqual(show.await_args.args[3]["price_rub"], 419)

    async def test_renewal_resume_checks_key_ownership(self):
        from handlers.buy import cb_checkout_resume
        callback = SimpleNamespace(from_user=SimpleNamespace(id=700), data="checkout_resume")
        state = SimpleNamespace(set_state=AsyncMock(), update_data=AsyncMock())
        with (
            patch("handlers.buy.safe_answer", new=AsyncMock()),
            patch("database.get_checkout_draft", new=AsyncMock(return_value={
                "months": 1, "devices": 2, "renew_key_id": 42,
            })),
            patch("database.get_key_by_id", new=AsyncMock(return_value={"id": 42, "user_id": 701})),
            patch("handlers.buy._ask_tariff_again", new=AsyncMock()) as ask,
            patch("handlers.buy._show_checkout", new=AsyncMock()) as show,
        ):
            await cb_checkout_resume(callback, object(), state)
        ask.assert_awaited_once()
        show.assert_not_awaited()
        state.update_data.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
