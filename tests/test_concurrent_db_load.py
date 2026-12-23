"""Isolated SQLite concurrency stages; does not claim Telegram/XUI load capacity."""
import asyncio
import math
import tempfile
import time
import unittest
from pathlib import Path


def _percentile(samples, percentile):
    ordered = sorted(samples)
    index = max(0, min(len(ordered) - 1, math.ceil(percentile * len(ordered)) - 1))
    return ordered[index]


class ConcurrentDatabaseLoadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import database
        self.db = database
        self.old_path, self.old_pool = database.DB_FILE, database._db_pool
        self.tmp = tempfile.TemporaryDirectory()
        database.DB_FILE = str(Path(self.tmp.name) / "concurrent-load.sqlite3")
        database._db_pool = None
        await database.init_db()
        now = int(time.time())
        self.first_user = 900_000
        db = await database.get_db()
        await db.executemany(
            "INSERT INTO users(user_id,created) VALUES(?,?)",
            [(self.first_user + index, now) for index in range(5_000)],
        )
        await db.executemany(
            "INSERT INTO analytics_events(user_id,event_type,timestamp) VALUES(?,?,?)",
            [(self.first_user + index, "bot_started", now) for index in range(5_000)],
        )
        await db.commit()

    async def asyncTearDown(self):
        await self.db.close_db()
        self.db.DB_FILE, self.db._db_pool = self.old_path, self.old_pool
        self.tmp.cleanup()

    async def _stage(self, concurrency):
        db = await self.db.get_db()
        started = time.perf_counter()

        async def write_event(index):
            request_started = time.perf_counter()
            user_id = self.first_user + (index % 5_000)
            async with self.db._db_semaphore:
                await db.execute(
                    "INSERT INTO analytics_events(user_id,event_type,timestamp,details) "
                    "VALUES(?,?,strftime('%s','now'),?)",
                    (user_id, "staging_load_probe", f"stage-{concurrency}-{index}"),
                )
                await db.commit()
            return time.perf_counter() - request_started

        outcomes = await asyncio.gather(
            *(write_event(index) for index in range(concurrency)),
            return_exceptions=True,
        )
        elapsed = time.perf_counter() - started
        errors = [value for value in outcomes if isinstance(value, BaseException)]
        latencies = [value for value in outcomes if not isinstance(value, BaseException)]

        query_started = time.perf_counter()
        snapshot = await self.db.get_checkout_conversion_snapshot(days=1)
        query_seconds = time.perf_counter() - query_started
        self.assertEqual(len(errors), 0, f"{concurrency} concurrent SQLite writes failed: {errors[:3]}")
        self.assertEqual(len(latencies), concurrency)
        self.assertEqual(snapshot["registered"], 5_000)
        self.assertLess(_percentile(latencies, 0.99), 15.0)
        self.assertLess(query_seconds, 15.0)

        print(
            "SQLite isolated stage "
            f"concurrency={concurrency} throughput={concurrency / max(elapsed, 1e-9):.1f}/s "
            f"P50={_percentile(latencies, 0.50) * 1000:.1f}ms "
            f"P95={_percentile(latencies, 0.95) * 1000:.1f}ms "
            f"P99={_percentile(latencies, 0.99) * 1000:.1f}ms "
            f"errors={len(errors)} analytics_snapshot={query_seconds * 1000:.1f}ms"
        )

    async def test_100_500_1000_concurrent_sqlite_requests_and_5000_user_profile(self):
        for concurrency in (100, 500, 1_000):
            with self.subTest(concurrency=concurrency):
                await self._stage(concurrency)


if __name__ == "__main__":
    unittest.main()
