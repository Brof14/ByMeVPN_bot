"""5k-user database smoke test for funnel and recovery query plans.

This validates query correctness on a representative dataset. It is not a
claim about 5,000 simultaneous Telegram updates or VPN tunnel capacity.
"""
import tempfile
import time
import unittest
from pathlib import Path


class FiveThousandUserSmokeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import database
        self.db = database
        self.old_path, self.old_pool = database.DB_FILE, database._db_pool
        self.tmp = tempfile.TemporaryDirectory()
        database.DB_FILE = str(Path(self.tmp.name) / "scale-5k.sqlite3")
        database._db_pool = None
        await database.init_db()
        self.now = int(time.time())
        joined = self.now - 3 * 86400
        checkout_at = joined + 400
        db = await database.get_db()
        await db.executemany(
            "INSERT INTO users(user_id,created) VALUES(?,?)",
            [(user_id, joined) for user_id in range(1, 5001)],
        )
        events = []
        events.extend((user_id, "bot_started", joined + 100, "") for user_id in range(1, 5001))
        events.extend((user_id, "tariffs_viewed", joined + 200, "") for user_id in range(1, 1001))
        events.extend((user_id, "tariff_selected", joined + 300, "") for user_id in range(1, 501))
        events.extend((user_id, "checkout_started", checkout_at, "") for user_id in range(1, 201))
        await db.executemany(
            "INSERT INTO analytics_events(user_id,event_type,timestamp,details) VALUES(?,?,?,?)",
            events,
        )
        await db.executemany(
            "INSERT INTO checkout_drafts(user_id,months,devices,renew_key_id,updated_at) VALUES(?,?,?,?,?)",
            [(user_id, 3, 5, 0, checkout_at) for user_id in range(1, 201)],
        )
        await db.commit()
        for user_id in range(1, 101):
            await database.record_payment_idempotent(
                user_id=user_id, amount=297, currency="RUB", method="test",
                days=90, payload=f"scale-{user_id}", status="success",
                tariff="3 months", devices=5, provider="test",
                provider_payment_id=f"scale-{user_id}",
            )

    async def asyncTearDown(self):
        await self.db.close_db()
        self.db.DB_FILE, self.db._db_pool = self.old_path, self.old_pool
        self.tmp.cleanup()

    async def test_ordered_funnel_and_recovery_queries_on_5000_users(self):
        started = time.perf_counter()
        report = await self.db.get_checkout_conversion_snapshot(30)
        candidates = await self.db.get_due_checkout_recovery_candidates(now=self.now)
        elapsed = time.perf_counter() - started

        self.assertEqual(report["registered"], 5000)
        self.assertEqual(report["journey"], {
            "registered": 5000, "viewed": 1000, "selected": 500,
            "checkout": 200, "trial_paid": 0, "paid": 100, "paid_including_trial": 100, "full_paid": 100,
        })
        self.assertEqual(len(candidates), 100)
        self.assertLess(elapsed, 10.0, f"5k-user analytics queries took {elapsed:.2f}s")


if __name__ == "__main__":
    unittest.main()
