"""Privacy-safe daily VPN activity and D1/D7/D30 retention tests."""
import os
import tempfile
import unittest
from pathlib import Path


class VpnAnalyticsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import database
        self.db = database
        self.old_path, self.old_pool = database.DB_FILE, database._db_pool
        self.tmp = tempfile.TemporaryDirectory()
        database.DB_FILE = str(Path(self.tmp.name) / "vpn-analytics.sqlite3")
        database._db_pool = None
        await database.init_db()
        await database.ensure_user(700)

    async def asyncTearDown(self):
        await self.db.close_db()
        self.db.DB_FILE, self.db._db_pool = self.old_path, self.old_pool
        self.tmp.cleanup()

    async def test_daily_online_marker_is_deduplicated_and_retention_is_cohort_based(self):
        from vpn_analytics import record_daily_vpn_activity, vpn_retention_snapshot

        now = 1_800_000_000
        anchor = now - 10 * 86400
        await self.db.log_analytics_event(700, "first_connection")
        db = await self.db.get_db()
        await db.execute(
            "UPDATE analytics_events SET timestamp=? WHERE user_id=? AND event_type='first_connection'",
            (anchor, 700),
        )
        await db.commit()

        self.assertEqual(await record_daily_vpn_activity([700, 700, 0], now=anchor + 86400 + 60), 1)
        self.assertEqual(await record_daily_vpn_activity([700], now=anchor + 86400 + 120), 0)
        self.assertEqual(await record_daily_vpn_activity([700], now=anchor + 7 * 86400 + 60), 1)

        report = await vpn_retention_snapshot(days=60, now=now)
        self.assertEqual(report["vpn_online_presence"]["d1"]["eligible"], 1)
        self.assertEqual(report["vpn_online_presence"]["d1"]["returned"], 1)
        self.assertEqual(report["vpn_online_presence"]["d7"]["eligible"], 1)
        self.assertEqual(report["vpn_online_presence"]["d7"]["returned"], 1)
        self.assertEqual(report["vpn_online_presence"]["d30"]["eligible"], 0)

        cur = await db.execute(
            "SELECT source,details FROM analytics_events WHERE user_id=? AND event_type='vpn_activity_daily'",
            (700,),
        )
        rows = await cur.fetchall()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(source == "xui_online" for source, _ in rows))
        self.assertTrue(all(len(details) == 10 for _, details in rows))


if __name__ == "__main__":
    unittest.main()
