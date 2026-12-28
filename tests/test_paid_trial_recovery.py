"""Regression coverage for recovering a claimed paid-trial checkout."""
import os
import secrets
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("DB_FILE", "/tmp/test_paid_trial_recovery_import.db")
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))


def _buttons(markup):
    return [button for row in markup.inline_keyboard for button in row]


def _callbacks(markup):
    return {button.callback_data for button in _buttons(markup) if button.callback_data}


def _urls(markup):
    return {button.url for button in _buttons(markup) if button.url}


def _trial_record(payment_id="trial_pay", created=None):
    return {
        "payment_id": payment_id,
        "days": 7,
        "devices": 2,
        "amount_rub": 10,
        "created": int(created if created is not None else time.time()),
    }


def _trial_payment(status="pending", payment_id="trial_pay", confirmation_url="https://pay.example/trial"):
    metadata = {
        "trial_claim_id": "old_claim",
        "user_id": "777",
        "paid_trial": "1",
    }
    payment = {
        "id": payment_id,
        "status": status,
        "amount": {"value": "10.00", "currency": "RUB"},
        "metadata": metadata,
    }
    if confirmation_url is not None:
        payment["confirmation"] = {"confirmation_url": confirmation_url}
    return payment


class PaidTrialReservationRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = SimpleNamespace(send_message=AsyncMock())
        self.callback = SimpleNamespace(from_user=SimpleNamespace(id=777), data="paid_trial")

    async def _resume(self, pending, records, provider_payment, release_result=True):
        from handlers.buy import _resume_paid_trial_reservation

        with (
            patch("database.get_trial_claim_checkouts", new=AsyncMock(return_value=[])),
            patch("database.get_yookassa_pending_records_by_user", new=AsyncMock(return_value=records)),
            patch("payments.get_yookassa_payment", new=AsyncMock(return_value=provider_payment)) as provider,
            patch("database.delete_yookassa_pending", new=AsyncMock()) as delete_pending,
            patch("database.release_trial_claim", new=AsyncMock(return_value=release_result)) as release,
            patch("handlers.buy.send_with_photo", new=AsyncMock()) as send,
        ):
            outcome = await _resume_paid_trial_reservation(self.bot, self.callback, 777, pending)
        return outcome, provider, delete_pending, release, send

    async def test_pending_invoice_offers_direct_payment_retry_and_support(self):
        pending = {"claim_id": "old_claim", "created_at": int(time.time()) - 120}
        outcome, provider, delete_pending, release, send = await self._resume(
            pending, [_trial_record()], _trial_payment("pending"),
        )
        self.assertEqual(outcome, "handled")
        provider.assert_awaited_once_with("trial_pay")
        delete_pending.assert_not_awaited()
        release.assert_not_awaited()
        text = send.await_args.args[2]
        markup = send.await_args.args[3]
        self.assertIn("Пробный тариф · 7 дней", text)
        self.assertIn("Продолжить оплату 10 ₽", [button.text for button in _buttons(markup)])
        self.assertIn("https://pay.example/trial", _urls(markup))
        self.assertIn("paid_trial", _callbacks(markup))
        self.assertTrue(any("Поддержка" in button.text for button in _buttons(markup)))

    async def test_pending_invoice_without_url_still_has_check_and_support(self):
        pending = {"claim_id": "old_claim", "created_at": int(time.time()) - 120}
        outcome, _, delete_pending, release, send = await self._resume(
            pending, [_trial_record()], _trial_payment("waiting_for_capture", confirmation_url=None),
        )
        self.assertEqual(outcome, "handled")
        delete_pending.assert_not_awaited()
        release.assert_not_awaited()
        markup = send.await_args.args[3]
        self.assertIn("paid_trial", _callbacks(markup))
        self.assertTrue(any(button.url and "t.me" in button.url for button in _buttons(markup)))

    async def test_succeeded_invoice_offers_status_check_and_support(self):
        pending = {"claim_id": "old_claim", "created_at": int(time.time()) - 120}
        outcome, _, delete_pending, release, send = await self._resume(
            pending, [_trial_record()], _trial_payment("succeeded"),
        )
        self.assertEqual(outcome, "handled")
        delete_pending.assert_not_awaited()
        release.assert_not_awaited()
        text = send.await_args.args[2]
        markup = send.await_args.args[3]
        self.assertIn("Оплата пробного тарифа получена", text)
        self.assertIn("Проверить статус", [button.text for button in _buttons(markup)])
        self.assertIn("paid_trial", _callbacks(markup))
        self.assertTrue(any("Поддержка" in button.text for button in _buttons(markup)))

    async def test_provider_unavailable_keeps_claim_and_shows_actions(self):
        pending = {"claim_id": "old_claim", "created_at": int(time.time()) - 120}
        outcome, _, delete_pending, release, send = await self._resume(
            pending, [_trial_record()], None,
        )
        self.assertEqual(outcome, "handled")
        delete_pending.assert_not_awaited()
        release.assert_not_awaited()
        text = send.await_args.args[2]
        markup = send.await_args.args[3]
        self.assertIn("Провайдер пока не ответил", text)
        self.assertIn("paid_trial", _callbacks(markup))
        self.assertTrue(any("Поддержка" in button.text for button in _buttons(markup)))

    async def test_canceled_invoice_is_cleared_and_claim_released(self):
        pending = {"claim_id": "old_claim", "created_at": int(time.time()) - 120}
        outcome, _, delete_pending, release, send = await self._resume(
            pending, [_trial_record()], _trial_payment("canceled"),
        )
        self.assertEqual(outcome, "released")
        delete_pending.assert_awaited_once_with("trial_pay")
        release.assert_awaited_once_with(777, "old_claim")
        send.assert_not_awaited()

    async def test_canceled_invoice_with_failed_release_still_offers_retry(self):
        pending = {"claim_id": "old_claim", "created_at": int(time.time()) - 120}
        outcome, _, delete_pending, release, send = await self._resume(
            pending, [_trial_record()], _trial_payment("canceled"), release_result=False,
        )
        self.assertEqual(outcome, "handled")
        delete_pending.assert_awaited_once_with("trial_pay")
        release.assert_awaited_once_with(777, "old_claim")
        text = send.await_args.args[2]
        markup = send.await_args.args[3]
        self.assertIn("Прошлый счёт отменён", text)
        self.assertIn("Оформить заново", [button.text for button in _buttons(markup)])
        self.assertIn("paid_trial", _callbacks(markup))
        self.assertTrue(any("Поддержка" in button.text for button in _buttons(markup)))

    async def test_fresh_unbound_claim_waits_without_releasing(self):
        pending = {"claim_id": "old_claim", "created_at": int(time.time())}
        outcome, _, delete_pending, release, send = await self._resume(
            pending, [], None,
        )
        self.assertEqual(outcome, "handled")
        delete_pending.assert_not_awaited()
        release.assert_not_awaited()
        text = send.await_args.args[2]
        markup = send.await_args.args[3]
        self.assertIn("Готовим оплату пробного тарифа", text)
        self.assertIn("paid_trial", _callbacks(markup))
        self.assertTrue(any("Поддержка" in button.text for button in _buttons(markup)))

    async def test_aged_unbound_claim_is_released(self):
        pending = {"claim_id": "old_claim", "created_at": int(time.time()) - 120}
        outcome, provider, delete_pending, release, send = await self._resume(
            pending, [], None,
        )
        self.assertEqual(outcome, "released")
        provider.assert_not_awaited()
        delete_pending.assert_not_awaited()
        release.assert_awaited_once_with(777, "old_claim")
        send.assert_not_awaited()

    async def test_tapping_paid_trial_after_canceled_invoice_restores_all_provider_links(self):
        from handlers.buy import cb_paid_trial

        pending = {"claim_id": "old_claim", "created_at": int(time.time()) - 120}
        ready_rows = [
            {"provider": "yookassa", "status": "ready", "payment_url": "https://pay.example/yookassa"},
            {"provider": "stars", "status": "ready", "payment_url": "https://pay.example/stars"},
            {"provider": "cryptobot", "status": "ready", "payment_url": "https://pay.example/crypto"},
        ]
        async def prepared(_bot, _user, _claim, provider):
            return {"provider": provider, "status": "ready"}

        with (
            patch("handlers.buy.safe_answer", new=AsyncMock()),
            patch("handlers.buy._block_unresolved_access_payment", new=AsyncMock(return_value=False)),
            patch("database.has_trial_used", new=AsyncMock(return_value=False)),
            patch("database.has_ever_had_key", new=AsyncMock(return_value=False)),
            patch("database.get_user_keys", new=AsyncMock(return_value=[])),
            patch("database.has_active_subscription", new=AsyncMock(return_value=False)),
            patch("xui_client.get_xui_client_details", new=AsyncMock(return_value=None)),
            patch("database.get_trial_claim_reservation", new=AsyncMock(return_value=pending)),
            patch("database.get_trial_claim_checkouts", new=AsyncMock(side_effect=[[], ready_rows])),
            patch("database.get_yookassa_pending_records_by_user", new=AsyncMock(return_value=[_trial_record()])),
            patch("payments.get_yookassa_payment", new=AsyncMock(return_value=_trial_payment("canceled"))),
            patch("database.delete_yookassa_pending", new=AsyncMock()) as delete_pending,
            patch("database.release_trial_claim", new=AsyncMock(return_value=True)) as release,
            patch("database.reserve_trial_claim", new=AsyncMock(return_value="new_claim")) as reserve,
            patch("handlers.buy._prepare_paid_trial_provider_checkout", new=AsyncMock(side_effect=prepared)),
            patch("handlers.buy.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_paid_trial(self.callback, object())

        delete_pending.assert_awaited_once_with("trial_pay")
        release.assert_awaited_once_with(777, "old_claim")
        reserve.assert_awaited_once_with(777)
        buttons = _buttons(send.await_args.args[3])
        self.assertEqual({button.url for button in buttons if button.url}, {
            "https://pay.example/yookassa",
            "https://pay.example/stars",
            "https://pay.example/crypto",
        })
        self.assertEqual(
            [button.text for button in buttons if button.callback_data],
            ["Назад"],
        )


    async def test_paid_trial_screen_has_three_direct_payment_links(self):
        from handlers.buy import cb_paid_trial

        ready_rows = [
            {"provider": "yookassa", "status": "ready", "payment_url": "https://pay.example/yookassa"},
            {"provider": "stars", "status": "ready", "payment_url": "https://pay.example/stars"},
            {"provider": "cryptobot", "status": "ready", "payment_url": "https://pay.example/crypto"},
        ]
        async def prepared(_bot, _user, _claim, provider):
            return {"provider": provider, "status": "ready"}

        with (
            patch("handlers.buy.safe_answer", new=AsyncMock()),
            patch("handlers.buy._block_unresolved_access_payment", new=AsyncMock(return_value=False)),
            patch("database.has_trial_used", new=AsyncMock(return_value=False)),
            patch("database.has_ever_had_key", new=AsyncMock(return_value=False)),
            patch("database.get_user_keys", new=AsyncMock(return_value=[])),
            patch("database.has_active_subscription", new=AsyncMock(return_value=False)),
            patch("xui_client.get_xui_client_details", new=AsyncMock(return_value=None)),
            patch("database.get_trial_claim_reservation", new=AsyncMock(return_value=None)),
            patch("database.reserve_trial_claim", new=AsyncMock(return_value="new_claim")) as reserve,
            patch("database.release_trial_claim", new=AsyncMock()) as release,
            patch("handlers.buy._prepare_paid_trial_provider_checkout", new=AsyncMock(side_effect=prepared)) as prepare,
            patch("database.get_trial_claim_checkouts", new=AsyncMock(return_value=ready_rows)),
            patch("handlers.buy.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_paid_trial(self.callback, object())

        reserve.assert_awaited_once_with(777)
        release.assert_not_awaited()
        self.assertEqual(prepare.await_count, 3)
        text = send.await_args.args[2]
        self.assertIn("7 дней за 10 ₽", text)
        self.assertIn("Белые списки · +3 ГБ в подарок.", text)
        self.assertIn("119 ₽", text)
        self.assertIn("автопродление можно отключить", text.lower())
        buttons = _buttons(send.await_args.args[3])
        self.assertEqual([button.text for button in buttons], [
            "ЮKassa · 10 ₽", "Telegram Stars · 10", "CryptoBot · 10 ₽", "Назад",
        ])
        self.assertEqual({button.url for button in buttons if button.url}, {
            "https://pay.example/yookassa",
            "https://pay.example/stars",
            "https://pay.example/crypto",
        })
        self.assertEqual(
            [button.callback_data for button in buttons],
            [None, None, None, "back_to_menu"],
        )
        self.assertNotIn("⭐", buttons[1].text)
        from bot_style import ICON_IDS
        self.assertEqual(
            [button.icon_custom_emoji_id for button in buttons],
            [ICON_IDS["card"], ICON_IDS["stars"], ICON_IDS["crypto"], ICON_IDS["back"]],
        )


    async def test_yookassa_trial_checkout_is_finalized_once(self):
        from handlers.buy import _prepare_paid_trial_provider_checkout

        with (
            patch("database.begin_trial_claim_checkout", new=AsyncMock(return_value={
                "newly_created": True, "provider": "yookassa", "status": "creating",
            })),
            patch("handlers.buy._create_yookassa_checkout_link", new=AsyncMock(
                return_value=("https://pay.example/trial", True, "yk-trial-1")
            )),
            patch("database.finish_trial_claim_checkout", new=AsyncMock(return_value=True)) as finish,
        ):
            checkout = await _prepare_paid_trial_provider_checkout(
                object(), 777, "claim-y", "yookassa",
            )

        finish.assert_awaited_once_with(
            777, "claim-y", "yookassa", "https://pay.example/trial",
            provider_payment_id="yk-trial-1", auto_renew=True,
        )
        self.assertEqual(checkout["payment_url"], "https://pay.example/trial")
        self.assertEqual(checkout["provider"], "yookassa")


    async def test_ready_yookassa_checkout_is_reused(self):
        from handlers.buy import _prepare_paid_trial_provider_checkout

        ready = {
            "newly_created": False,
            "provider": "yookassa",
            "status": "ready",
            "payment_url": "https://pay.example/already-created",
            "provider_payment_id": "yk-existing",
            "auto_renew": True,
        }
        with (
            patch("database.begin_trial_claim_checkout", new=AsyncMock(return_value=ready)),
            patch("handlers.buy._create_yookassa_checkout_link", new=AsyncMock()) as create,
            patch("database.finish_trial_claim_checkout", new=AsyncMock()) as finish,
        ):
            checkout = await _prepare_paid_trial_provider_checkout(
                object(), 778, "claim-existing", "yookassa",
            )

        create.assert_not_awaited()
        finish.assert_not_awaited()
        self.assertEqual(checkout, ready)


    async def test_provider_retry_keeps_all_payment_options_visible(self):
        from handlers.buy import cb_paid_trial_provider

        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=777),
            data="paid_trial_provider:yookassa",
        )
        bot = object()
        with (
            patch("handlers.buy.safe_answer", new=AsyncMock()),
            patch("handlers.buy._block_unresolved_access_payment", new=AsyncMock(return_value=False)),
            patch("database.get_trial_claim_reservation", new=AsyncMock(return_value={"claim_id": "claim-y"})),
            patch("handlers.buy._show_paid_trial_methods", new=AsyncMock()) as show,
        ):
            await cb_paid_trial_provider(callback, bot)

        show.assert_awaited_once_with(bot, callback, 777, "claim-y")




if __name__ == "__main__":
    unittest.main()
