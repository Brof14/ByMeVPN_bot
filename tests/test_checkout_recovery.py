"""Durable, low-frequency recovery reminders for abandoned checkouts."""
import tempfile
import time
import unittest
from pathlib import Path


class CheckoutRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import database
        self.db = database
        self.old_path, self.old_pool = database.DB_FILE, database._db_pool
        self.tmp = tempfile.TemporaryDirectory()
        database.DB_FILE = str(Path(self.tmp.name) / "checkout-recovery.sqlite3")
        database._db_pool = None
        await database.init_db()
        self.now = int(time.time())
        await database.ensure_user(501)
        await database.save_checkout_draft(501, 3, 5)
        await database.log_analytics_event(501, "checkout_started", tariff="3m", devices=5)
        db = await database.get_db()
        await db.execute(
            "UPDATE checkout_drafts SET updated_at=? WHERE user_id=?",
            (self.now - 2 * 86400, 501),
        )
        await db.commit()

    async def asyncTearDown(self):
        await self.db.close_db()
        self.db.DB_FILE, self.db._db_pool = self.old_path, self.old_pool
        self.tmp.cleanup()

    async def test_one_reminder_and_thirty_day_cooldown(self):
        candidates = await self.db.get_due_checkout_recovery_candidates(now=self.now)
        self.assertEqual([row["user_id"] for row in candidates], [501])
        updated_at = candidates[0]["updated_at"]
        self.assertTrue(await self.db.claim_checkout_recovery_delivery(501, updated_at, now=self.now))
        self.assertFalse(await self.db.claim_checkout_recovery_delivery(501, updated_at, now=self.now))
        await self.db.finish_checkout_recovery_delivery(501, updated_at, "sent", now=self.now)
        self.assertEqual(await self.db.get_due_checkout_recovery_candidates(now=self.now), [])

    async def test_successful_payment_excludes_customer(self):
        await self.db.record_payment_idempotent(
            user_id=501, amount=297, currency="RUB", method="test",
            days=90, payload="recovery-paid", status="success",
            tariff="3 months", devices=5, provider="test",
            provider_payment_id="recovery-paid",
        )
        self.assertEqual(await self.db.get_due_checkout_recovery_candidates(now=self.now), [])

    async def test_active_access_excludes_customer(self):
        await self.db.add_key(501, "subscription", "test", "uuid", 30, 5)
        self.assertEqual(await self.db.get_due_checkout_recovery_candidates(now=self.now), [])

    async def test_open_provider_invoice_excludes_customer(self):
        await self.db.add_yookassa_pending("pending-501", 501, 90, 5, 307)
        self.assertEqual(await self.db.get_due_checkout_recovery_candidates(now=self.now), [])

    async def test_promotional_opt_out_excludes_customer(self):
        await self.db.set_promotional_opt_out(501, True)
        self.assertEqual(await self.db.get_due_checkout_recovery_candidates(now=self.now), [])


if __name__ == "__main__":
    unittest.main()
