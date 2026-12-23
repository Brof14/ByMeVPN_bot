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
        await db.execute(
            "UPDATE analytics_events SET timestamp=? WHERE user_id=? AND event_type='checkout_started'",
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

    async def test_default_recovery_delay_is_24_hours_after_real_checkout(self):
        await self.db.ensure_user(503)
        await self.db.save_checkout_draft(503, 1, 2)
        await self.db.log_analytics_event(503, "checkout_started")
        db = await self.db.get_db()
        await db.execute(
            "UPDATE checkout_drafts SET updated_at=? WHERE user_id=?",
            (self.now - 26 * 3600, 503),
        )
        await db.execute(
            "UPDATE analytics_events SET timestamp=? WHERE user_id=? AND event_type='checkout_started'",
            (self.now - 26 * 3600, 503),
        )
        await db.commit()
        candidates = await self.db.get_due_checkout_recovery_candidates(now=self.now)
        self.assertIn(503, [row["user_id"] for row in candidates])

    async def test_claim_rechecks_recent_checkout_before_sending(self):
        candidates = await self.db.get_due_checkout_recovery_candidates(now=self.now)
        self.assertEqual([row["user_id"] for row in candidates], [501])
        await self.db.log_analytics_event(501, "checkout_started")
        self.assertFalse(await self.db.claim_checkout_recovery_delivery(
            501, candidates[0]["updated_at"], now=self.now,
        ))

    async def test_recent_invoice_waits_even_when_saved_tariff_is_old(self):
        await self.db.ensure_user(504)
        await self.db.save_checkout_draft(504, 1, 2)
        db = await self.db.get_db()
        await db.execute(
            "UPDATE checkout_drafts SET updated_at=? WHERE user_id=?",
            (self.now - 2 * 86400, 504),
        )
        await self.db.commit()
        await self.db.log_analytics_event(504, "checkout_started")
        candidates = await self.db.get_due_checkout_recovery_candidates(now=self.now)
        self.assertNotIn(504, [row["user_id"] for row in candidates])

    async def test_tariff_selection_without_prepared_checkout_does_not_trigger_reminder(self):
        await self.db.ensure_user(502)
        await self.db.save_checkout_draft(502, 1, 2)
        db = await self.db.get_db()
        await db.execute(
            "UPDATE checkout_drafts SET updated_at=? WHERE user_id=?",
            (self.now - 2 * 86400, 502),
        )
        await db.commit()
        candidates = await self.db.get_due_checkout_recovery_candidates(now=self.now)
        self.assertNotIn(502, [row["user_id"] for row in candidates])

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
