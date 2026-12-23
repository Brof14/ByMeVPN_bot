"""Business metrics keep paid trials visible and include them in RUB balance."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


class BusinessMetricsTrialTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import database
        self.db = database
        self.old_path = database.DB_FILE
        await database.close_db()
        self.old_pool = database._db_pool
        self.tmp = tempfile.TemporaryDirectory()
        database.DB_FILE = str(Path(self.tmp.name) / "business-metrics.sqlite3")
        database._db_pool = None
        await database.init_db()
        await database.ensure_user(90901)
        now = int(time.time())
        await self.db.record_payment_idempotent(
            user_id=90901, amount=10, currency="RUB", method="yookassa",
            days=7, payload="bm-trial", status="success",
            tariff="Пробный доступ · 7 дней", devices=2,
            provider="yookassa", provider_payment_id="bm-trial",
        )
        await self.db.record_payment_idempotent(
            user_id=90901, amount=119, currency="RUB", method="yookassa",
            days=30, payload="bm-full", status="success",
            tariff="1 month", devices=2,
            provider="yookassa", provider_payment_id="bm-full",
        )
        await self.db.record_payment_idempotent(
            user_id=90901, amount=200, currency="XTR", method="stars",
            days=30, payload="bm-stars", status="success",
            tariff="1 month", devices=2,
            provider="stars", provider_payment_id="bm-stars",
        )
        await self.db.add_refund(
            user_id=90901, amount=119, currency="RUB", method="yookassa",
            reason="test refund", original_payload="bm-full", refunded_by=90901,
        )
        await self.db.add_refund(
            user_id=90901, amount=50, currency="XTR", method="stars",
            reason="test refund", original_payload="bm-stars", refunded_by=90901,
        )
        db = await self.db.get_db()
        await db.execute(
            "UPDATE payments SET created=? WHERE provider_payment_id IN ('bm-trial','bm-full')",
            (now,),
        )
        await db.commit()

    async def asyncTearDown(self):
        await self.db.close_db()
        self.db.DB_FILE, self.db._db_pool = self.old_path, self.old_pool
        self.tmp.cleanup()

    async def test_trial_is_separate_but_included_in_ruble_cash_balance(self):
        env = {
            "BYMEVPN_COSTS_30D_VPS_RUB": "0",
            "BYMEVPN_COSTS_30D_MARKETING_RUB": "0",
            "BYMEVPN_COSTS_30D_STAFF_RUB": "0",
            "BYMEVPN_COSTS_30D_PROCESSING_RUB": "0",
            "BYMEVPN_COSTS_30D_OTHER_RUB": "0",
        }
        with patch.dict(os.environ, env):
            from business_metrics import economic_overview
            report = await economic_overview()
        self.assertEqual(report["payments"]["RUB"]["gross"], 119)
        self.assertEqual(report["trial_payments"]["RUB"]["gross"], 10)
        self.assertEqual(report["known_rub_balance"], 10)
        self.assertEqual(
            report["payments_by_method"]["yookassa"]["RUB"],
            {"full_count": 1, "full_gross": 119, "trial_count": 1, "trial_gross": 10},
        )
        self.assertEqual(
            report["payments_by_method"]["stars"]["XTR"]["full_gross"], 200,
        )
        self.assertEqual(
            report["refunds_by_method"]["yookassa"]["RUB"]["recorded_amount"], 119,
        )
        self.assertEqual(
            report["refunds_by_method"]["stars"]["XTR"]["recorded_amount"], 50,
        )
        self.assertIn("chargebacks", report["warnings"])


if __name__ == "__main__":
    unittest.main()
