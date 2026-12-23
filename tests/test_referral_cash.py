"""Regression tests for the cash referral ledger and manual payout requests."""
import os
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

TEST_DB_PATH = "/tmp/test_referral_cash_vpnbot.db"
os.environ["DB_FILE"] = TEST_DB_PATH

import database  # noqa: E402
from referral_cash import (  # noqa: E402
    record_payment_commission,
    create_payout_request,
    get_payout_request,
    get_user_payout_history,
    set_payout_message_refs,
    get_payout_message_refs,
    mark_payout_paid,
    cancel_payout_request,
    reverse_payment_commission,
)


class TestReferralCash(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(TEST_DB_PATH + suffix):
                os.remove(TEST_DB_PATH + suffix)
        database.DB_FILE = TEST_DB_PATH
        database._db_pool = None
        await database.init_db()
        await database.ensure_user(101)
        await database.ensure_user(202)
        await database.set_referrer(202, 101)

    async def asyncTearDown(self):
        await database.close_db()
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(TEST_DB_PATH + suffix):
                os.remove(TEST_DB_PATH + suffix)

    async def test_first_commission_is_50_percent_and_duplicate_webhook_is_idempotent(self):
        self.assertEqual(await record_payment_commission(101, 202, "yookassa", "p-1", 199), 99)
        self.assertEqual(await record_payment_commission(101, 202, "yookassa", "p-1", 199), 0)
        balance = await database.get_referral_balance(101)
        self.assertEqual(balance["balance"], 99)
        self.assertEqual(balance["total_earned"], 99)

    async def test_paid_trial_from_each_rub_provider_does_not_block_first_full_commission(self):
        for referred_id, provider in ((202, "yookassa"), (203, "cryptobot")):
            if referred_id != 202:
                await database.ensure_user(referred_id)
                await database.set_referrer(referred_id, 101)
            await database.record_payment_idempotent(
                user_id=referred_id, amount=10, currency="RUB", method=provider,
                days=7, payload=f"paid-trial-{provider}", status="success",
                tariff="Пробный доступ · 7 дней", devices=2,
                provider=provider, provider_payment_id=f"paid-trial-{provider}",
            )
            full_payment_id = f"full-subscription-{provider}"
            await database.record_payment_idempotent(
                user_id=referred_id, amount=119, currency="RUB", method=provider,
                days=30, payload=full_payment_id, status="success",
                tariff="1 месяц", devices=2, provider=provider,
                provider_payment_id=full_payment_id,
            )
            self.assertEqual(
                await record_payment_commission(101, referred_id, provider, full_payment_id, 119),
                59,
            )
            self.assertEqual(
                await record_payment_commission(101, referred_id, provider, full_payment_id, 119),
                0,
            )
        balance = await database.get_referral_balance(101)
        self.assertEqual(balance["balance"], 118)

    async def test_confirmed_refund_reverses_commission_once(self):
        await record_payment_commission(101, 202, "yookassa", "refund-me", 400)
        payout_id = await create_payout_request(101, 200, "card", "4111111111111111")
        await mark_payout_paid(payout_id)
        reversal = await reverse_payment_commission("yookassa", "refund-me")
        self.assertEqual(reversal["referrer_id"], 101)
        self.assertEqual(reversal["reversed_rub"], 200)
        self.assertEqual(reversal["balance_rub"], -200)
        self.assertIsNone(await reverse_payment_commission("yookassa", "refund-me"))
        balance = await database.get_referral_balance(101)
        self.assertEqual(balance["balance"], -200)
        self.assertEqual(balance["total_earned"], 0)

    async def test_already_refunded_payment_never_earns_commission(self):
        await database.add_refund(
            user_id=202, amount=199, currency="RUB", method="yookassa",
            reason="test refund", original_payload="already-refunded",
            refunded_by=101,
        )
        self.assertEqual(
            await record_payment_commission(101, 202, "yookassa", "already-refunded", 199),
            0,
        )
        self.assertEqual((await database.get_referral_balance(101))["balance"], 0)

    async def test_second_provider_payment_for_same_referred_user_does_not_earn_again(self):
        self.assertEqual(await record_payment_commission(101, 202, "yookassa", "first-id", 200), 100)
        self.assertEqual(await record_payment_commission(101, 202, "cryptobot", "renewal-id", 200), 0)
        balance = await database.get_referral_balance(101)
        self.assertEqual(balance["balance"], 100)

    async def test_withdrawal_minimum_and_pending_request_guard(self):
        await database.ensure_referral_balance(101)
        db = await database.get_db()
        await db.execute("UPDATE referral_balance SET balance=500 WHERE user_id=101")
        await db.commit()
        with self.assertRaises(ValueError):
            await create_payout_request(101, 199, "card", "4111111111111111")
        payout_id = await create_payout_request(101, 200, "sbp", "79991234567", "Сбербанк")
        payout = await get_payout_request(payout_id)
        self.assertEqual(payout["status"], "pending")
        self.assertEqual(payout["method"], "sbp")
        self.assertEqual(payout["bank_name"], "Сбербанк")
        self.assertEqual((await database.get_referral_balance(101))["balance"], 300)
        with self.assertRaises(ValueError):
            await create_payout_request(101, 200, "card", "4111111111111111")

    async def test_user_payout_history_is_read_only_and_hides_requisites(self):
        await database.ensure_referral_balance(101)
        db = await database.get_db()
        await db.execute("UPDATE referral_balance SET balance=500 WHERE user_id=101")
        await db.commit()
        first = await create_payout_request(101, 200, "card", "4111111111111111")
        history = await get_user_payout_history(101)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["id"], first)
        self.assertEqual(history[0]["status"], "pending")
        self.assertNotIn("requisites", history[0])
        self.assertEqual((await database.get_referral_balance(101))["balance"], 300)
        self.assertEqual(await get_user_payout_history(202), [])


    async def test_cancelled_payout_restores_reserved_balance(self):
        await database.ensure_referral_balance(101)
        db = await database.get_db()
        await db.execute("UPDATE referral_balance SET balance=350 WHERE user_id=101")
        await db.commit()
        payout_id = await create_payout_request(101, 200, "card", "4111111111111111")
        cancelled = await cancel_payout_request(payout_id)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual((await database.get_referral_balance(101))["balance"], 350)
        self.assertIsNone(await cancel_payout_request(payout_id))

    async def test_paid_payout_is_final_and_does_not_restore_balance(self):
        await database.ensure_referral_balance(101)
        db = await database.get_db()
        await db.execute("UPDATE referral_balance SET balance=350 WHERE user_id=101")
        await db.commit()
        payout_id = await create_payout_request(101, 200, "card", "4111111111111111")
        await set_payout_message_refs(
            payout_id, user_chat_id=101, user_message_id=501,
            admin_chat_id=999, admin_message_id=601,
        )
        self.assertEqual(await get_payout_message_refs(payout_id), {
            "user_chat_id": 101, "user_message_id": 501,
            "admin_chat_id": 999, "admin_message_id": 601,
        })
        paid = await mark_payout_paid(payout_id)
        self.assertEqual(paid["status"], "completed")
        # Message references survive deletion of private payout requisites.
        self.assertEqual(
            (await get_payout_message_refs(payout_id))["user_message_id"], 501,
        )
        self.assertEqual((await database.get_referral_balance(101))["balance"], 150)
        self.assertIsNone(await cancel_payout_request(payout_id))


if __name__ == "__main__":
    unittest.main(verbosity=2)
