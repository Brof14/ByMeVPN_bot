"""Admin conversion metrics use a real post-trial paid cohort."""
import tempfile
import unittest
from pathlib import Path


class AdminGrowthMetricTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import database
        self.db = database
        self.old_path, self.old_pool = database.DB_FILE, database._db_pool
        self.tmp = tempfile.TemporaryDirectory()
        database.DB_FILE = str(Path(self.tmp.name) / "admin-growth.sqlite3")
        database._db_pool = None
        await database.init_db()
        await database.ensure_user(801)
        await database.ensure_user(802)
        db = await database.get_db()
        await db.execute("UPDATE users SET trial_used=1 WHERE user_id IN (801,802)")
        await db.commit()
        await database.log_analytics_event(801, "paid_trial_activated")
        await database.log_analytics_event(802, "paid_trial_activated")
        await database.record_payment_idempotent(
            user_id=801, amount=10, currency="RUB", method="yookassa",
            days=7, payload="trial-paid-801", status="success",
            tariff="Пробный доступ · 7 дней", devices=2, provider="yookassa",
            provider_payment_id="trial-paid-801",
        )
        await database.record_payment_idempotent(
            user_id=801, amount=119, currency="RUB", method="yookassa",
            days=30, payload="full-paid-801", status="success",
            tariff="1 month", devices=2, provider="yookassa",
            provider_payment_id="full-paid-801",
        )

    async def asyncTearDown(self):
        await self.db.close_db()
        self.db.DB_FILE, self.db._db_pool = self.old_path, self.old_pool
        self.tmp.cleanup()

    async def test_trial_conversion_counts_only_post_trial_positive_payments(self):
        report = await self.db.get_extended_stats()
        self.assertEqual(report["trial_cohort_30d"], 2)
        self.assertEqual(report["paid_trial_30d"], 1)
        self.assertEqual(report["conversion_trial_pct_30d"], 50.0)
        self.assertEqual(report["paid_users"], 1)
        self.assertNotIn("conversion_overall_pct", report)


if __name__ == "__main__":
    unittest.main()
