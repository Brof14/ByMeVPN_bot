"""Daily bot-return analytics are cohort-based and never imply VPN usage."""
import tempfile
import time
import unittest
from pathlib import Path


class RetentionMetricsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import database
        self.db = database
        self.old_path, self.old_pool = database.DB_FILE, database._db_pool
        self.tmp = tempfile.TemporaryDirectory()
        database.DB_FILE = str(Path(self.tmp.name) / "retention.sqlite3")
        database._db_pool = None
        await database.init_db()
        # Anchor to midday UTC so "+1 hour" never crosses a UTC day boundary.
        self.now = int(time.time()) // 86400 * 86400 + 43200
        db = await database.get_db()
        await db.execute(
            "UPDATE app_meta SET value=? WHERE key='user_activity_tracking_started_at'",
            (str(self.now - 60 * 86400),),
        )
        for user_id, age_days in ((1, 40), (2, 10), (3, 3), (4, 1)):
            created = self.now - age_days * 86400
            await database.ensure_user(user_id)
            await db.execute("UPDATE users SET created=? WHERE user_id=?", (created, user_id))
            await db.execute(
                "INSERT INTO analytics_events(user_id,event_type,timestamp,details) VALUES(?,?,?,?)",
                (user_id, "bot_started", created + 100, ""),
            )
        await db.commit()
        dates = []
        for user_id, age_days in ((1, 40), (2, 10), (3, 3)):
            activity_date = time.strftime(
                "%Y-%m-%d", time.gmtime(self.now - age_days * 86400 + 86400)
            )
            dates.append((user_id, activity_date, self.now))
        for offset in (7, 30):
            activity_date = time.strftime(
                "%Y-%m-%d", time.gmtime(self.now - 40 * 86400 + offset * 86400)
            )
            dates.append((1, activity_date, self.now))
        await db.executemany(
            "INSERT INTO user_activity_daily(user_id,activity_date,created_at) VALUES(?,?,?)",
            dates,
        )
        await db.commit()

    async def asyncTearDown(self):
        await self.db.close_db()
        self.db.DB_FILE, self.db._db_pool = self.old_path, self.old_pool
        self.tmp.cleanup()

    async def test_daily_activity_is_deduplicated_per_utc_day(self):
        self.assertTrue(await self.db.record_user_activity(1, now=self.now))
        self.assertFalse(await self.db.record_user_activity(1, now=self.now + 3600))
        self.assertTrue(await self.db.record_user_activity(1, now=self.now + 86400))

    async def test_d1_d7_d30_are_mature_cohort_rates(self):
        report = await self.db.get_retention_snapshot(60, now=self.now)
        self.assertEqual(report["bot_return"]["d1"], {"eligible": 4, "returned": 3, "rate": 75.0})
        self.assertEqual(report["bot_return"]["d7"], {"eligible": 2, "returned": 1, "rate": 50.0})
        self.assertEqual(report["bot_return"]["d30"], {"eligible": 1, "returned": 1, "rate": 100.0})


if __name__ == "__main__":
    unittest.main()
