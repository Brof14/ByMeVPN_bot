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


    async def test_provider_confirmed_cancellation_allows_one_hour_recovery(self):
        uid = 505
        await self.db.ensure_user(uid)
        await self.db.save_checkout_draft(uid, 3, 5)
        db = await self.db.get_db()
        checkout_at = self.now - 2 * 3600
        failed_at = self.now - 90 * 60
        await db.execute(
            "UPDATE checkout_drafts SET updated_at=? WHERE user_id=?",
            (checkout_at, uid),
        )
        await self.db.log_analytics_event(uid, "checkout_started", tariff="3m", devices=5)
        await db.execute(
            "UPDATE analytics_events SET timestamp=? WHERE user_id=? AND event_type='checkout_started'",
            (checkout_at + 60, uid),
        )
        await db.commit()

        self.assertTrue(await self.db.record_checkout_provider_failure(
            uid, "yookassa", "confirmed-cancel-505", "canceled",
            invoice_created_at=checkout_at + 60, now=failed_at,
        ))
        early = await self.db.get_due_checkout_recovery_candidates(
            now=self.now, delay_seconds=3600, require_provider_cancellation=True,
        )
        item = next(row for row in early if row["user_id"] == uid)
        self.assertTrue(item["provider_cancelled"])
        self.assertTrue(await self.db.claim_checkout_recovery_delivery(
            uid, item["updated_at"], now=self.now,
            delay_seconds=3600, require_provider_cancellation=True,
        ))
        self.assertFalse(await self.db.claim_checkout_recovery_delivery(
            uid, item["updated_at"], now=self.now,
            delay_seconds=3600, require_provider_cancellation=True,
        ))

    async def test_unconfirmed_or_still_pending_checkout_never_gets_early_recovery(self):
        self.assertEqual(await self.db.get_due_checkout_recovery_candidates(
            now=self.now, delay_seconds=3600, require_provider_cancellation=True,
        ), [])
        self.assertFalse(await self.db.record_checkout_provider_failure(
            501, "yookassa", "not-canceled", "pending",
            invoice_created_at=self.now - 2 * 86400, now=self.now - 90 * 60,
        ))
        await self.db.add_yookassa_pending("still-open", 501, 90, 5, 307)
        self.assertEqual(await self.db.get_due_checkout_recovery_candidates(
            now=self.now, delay_seconds=3600, require_provider_cancellation=True,
        ), [])

    async def test_new_checkout_invalidates_old_provider_cancellation(self):
        uid = 506
        await self.db.ensure_user(uid)
        await self.db.save_checkout_draft(uid, 1, 2)
        db = await self.db.get_db()
        checkout_at = self.now - 3 * 3600
        failed_at = self.now - 2 * 3600
        await db.execute(
            "UPDATE checkout_drafts SET updated_at=? WHERE user_id=?",
            (checkout_at, uid),
        )
        await self.db.log_analytics_event(uid, "checkout_started")
        await db.execute(
            "UPDATE analytics_events SET timestamp=? WHERE user_id=? AND event_type='checkout_started'",
            (checkout_at + 60, uid),
        )
        await db.commit()
        self.assertTrue(await self.db.record_checkout_provider_failure(
            uid, "cryptobot", "expired-506", "expired",
            invoice_created_at=checkout_at + 60, now=failed_at,
        ))
        candidates = await self.db.get_due_checkout_recovery_candidates(
            now=self.now, delay_seconds=3600, require_provider_cancellation=True,
        )
        item = next(row for row in candidates if row["user_id"] == uid)
        await self.db.save_checkout_draft(uid, 6, 5)
        await self.db.log_analytics_event(uid, "checkout_started")
        self.assertFalse(await self.db.claim_checkout_recovery_delivery(
            uid, item["updated_at"], now=self.now,
            delay_seconds=3600, require_provider_cancellation=True,
        ))


if __name__ == "__main__":
    unittest.main()
