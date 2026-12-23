"""Privacy-safe daily VPN activity and first-connection retention.

Only aggregate profile-online presence is stored. No IP addresses, domains,
URLs, DNS queries, packet contents or per-session histories are collected.
"""
from __future__ import annotations

import time

from database import get_db, _db_semaphore


async def _ensure_schema(db) -> None:
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_analytics_vpn_daily_unique "
        "ON analytics_events(user_id,details) WHERE event_type='vpn_activity_daily'"
    )


async def record_daily_vpn_activity(user_ids, *, now: int | None = None) -> int:
    """Record at most one online-presence marker per user per UTC day."""
    clock = int(time.time() if now is None else now)
    utc_day = time.strftime("%Y-%m-%d", time.gmtime(clock))
    normalized = sorted({int(uid) for uid in user_ids if int(uid) > 0})
    if not normalized:
        return 0
    db = await get_db()
    async with _db_semaphore:
        await _ensure_schema(db)
        await db.execute("BEGIN IMMEDIATE")
        try:
            inserted = 0
            for uid in normalized:
                cur = await db.execute(
                    """INSERT OR IGNORE INTO analytics_events
                       (user_id,event_type,source,timestamp,details)
                       VALUES(?,'vpn_activity_daily','xui_online',?,?)""",
                    (uid, clock, utc_day),
                )
                inserted += max(0, int(cur.rowcount or 0))
            await db.commit()
            return inserted
        except Exception:
            await db.rollback()
            raise


async def _ensure_traffic_schema(db) -> None:
    await db.execute(
        """CREATE TABLE IF NOT EXISTS vpn_traffic_daily (
            user_id INTEGER NOT NULL,
            utc_day TEXT NOT NULL,
            total_bytes INTEGER NOT NULL CHECK(total_bytes >= 0),
            delta_bytes INTEGER,
            interval_seconds INTEGER,
            sampled_at INTEGER NOT NULL,
            PRIMARY KEY(user_id, utc_day)
        )"""
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_vpn_traffic_daily_sampled "
        "ON vpn_traffic_daily(sampled_at)"
    )


async def users_missing_daily_traffic_sample(user_ids, *, now: int | None = None) -> set[int]:
    """Return online users without a 3x-ui traffic-counter sample for this UTC day."""
    normalized = sorted({int(uid) for uid in user_ids if int(uid) > 0})
    if not normalized:
        return set()
    clock = int(time.time() if now is None else now)
    utc_day = time.strftime("%Y-%m-%d", time.gmtime(clock))
    db = await get_db()
    sampled: set[int] = set()
    async with _db_semaphore:
        await _ensure_traffic_schema(db)
        for offset in range(0, len(normalized), 900):
            chunk = normalized[offset:offset + 900]
            placeholders = ",".join("?" for _ in chunk)
            cur = await db.execute(
                f"SELECT user_id FROM vpn_traffic_daily WHERE utc_day=? AND user_id IN ({placeholders})",
                (utc_day, *chunk),
            )
            sampled.update(int(row[0]) for row in await cur.fetchall())
    return set(normalized) - sampled


async def record_daily_vpn_traffic(
    user_id: int, total_bytes: int, *, now: int | None = None,
) -> dict | None:
    """Store one daily cumulative-counter sample and its delta from the prior sample.

    The first observation is a baseline, not fabricated daily consumption. If
    3x-ui's counter decreases after a reset, the new value starts a fresh delta.
    """
    uid, total = int(user_id), int(total_bytes)
    if uid <= 0 or total < 0:
        raise ValueError("user_id must be positive and total_bytes non-negative")
    clock = int(time.time() if now is None else now)
    utc_day = time.strftime("%Y-%m-%d", time.gmtime(clock))
    db = await get_db()
    async with _db_semaphore:
        await _ensure_traffic_schema(db)
        await db.execute("BEGIN IMMEDIATE")
        try:
            existing = await db.execute(
                "SELECT 1 FROM vpn_traffic_daily WHERE user_id=? AND utc_day=?",
                (uid, utc_day),
            )
            if await existing.fetchone():
                await db.rollback()
                return None
            previous = await db.execute(
                """SELECT total_bytes,sampled_at FROM vpn_traffic_daily
                   WHERE user_id=? AND utc_day<? ORDER BY sampled_at DESC LIMIT 1""",
                (uid, utc_day),
            )
            previous_row = await previous.fetchone()
            if previous_row is None:
                delta_bytes = None
                interval_seconds = None
            else:
                previous_total, previous_at = int(previous_row[0]), int(previous_row[1])
                delta_bytes = total - previous_total if total >= previous_total else total
                interval_seconds = max(0, clock - previous_at)
            await db.execute(
                """INSERT INTO vpn_traffic_daily
                   (user_id,utc_day,total_bytes,delta_bytes,interval_seconds,sampled_at)
                   VALUES(?,?,?,?,?,?)""",
                (uid, utc_day, total, delta_bytes, interval_seconds, clock),
            )
            await db.commit()
            return {
                "user_id": uid,
                "utc_day": utc_day,
                "total_bytes": total,
                "delta_bytes": delta_bytes,
                "interval_seconds": interval_seconds,
                "sampled_at": clock,
            }
        except Exception:
            await db.rollback()
            raise


async def vpn_traffic_snapshot(*, days: int = 30, now: int | None = None) -> dict:
    """Summarize observed traffic deltas; the first sample per profile is baseline-only."""
    window = max(1, min(int(days), 365))
    clock = int(time.time() if now is None else now)
    cutoff = clock - window * 86400
    db = await get_db()
    async with _db_semaphore:
        await _ensure_traffic_schema(db)
        cur = await db.execute(
            """SELECT COUNT(*),COUNT(delta_bytes),COUNT(DISTINCT user_id),
                      COALESCE(SUM(delta_bytes),0),
                      COALESCE(SUM(CASE WHEN delta_bytes>0 THEN 1 ELSE 0 END),0)
               FROM vpn_traffic_daily WHERE sampled_at BETWEEN ? AND ?""",
            (cutoff, clock),
        )
        samples, intervals, users, observed_bytes, active_intervals = await cur.fetchone()
    return {
        "days": window,
        "samples": int(samples or 0),
        "interval_samples": int(intervals or 0),
        "users": int(users or 0),
        "observed_bytes": int(observed_bytes or 0),
        "active_intervals": int(active_intervals or 0),
        "signal": "3x-ui cumulative up+down counter delta between at-most-daily online snapshots; first sample is baseline only",
    }


async def vpn_retention_snapshot(*, days: int = 60, now: int | None = None) -> dict:
    """D1/D7/D30 online-presence retention measured from first confirmed connection."""
    window = max(31, min(int(days), 365))
    clock = int(time.time() if now is None else now)
    cutoff = clock - window * 86400
    db = await get_db()
    result = {}
    for label, offset in (("d1", 1), ("d7", 7), ("d30", 30)):
        cur = await db.execute(
            """WITH cohort AS (
                 SELECT user_id,MIN(timestamp) AS connected_at
                 FROM analytics_events
                 WHERE event_type='first_connection' AND timestamp BETWEEN ? AND ?
                 GROUP BY user_id
               )
               SELECT COUNT(*),
                      COUNT(CASE WHEN EXISTS (
                        SELECT 1 FROM analytics_events a
                        WHERE a.user_id=c.user_id
                          AND a.event_type='vpn_activity_daily'
                          AND a.timestamp>=c.connected_at + ?
                          AND a.timestamp<c.connected_at + ?
                      ) THEN 1 END)
               FROM cohort c
               WHERE c.connected_at<=?""",
            (
                cutoff, clock,
                offset * 86400, (offset + 1) * 86400,
                clock - (offset + 1) * 86400,
            ),
        )
        eligible, returned = await cur.fetchone()
        eligible, returned = int(eligible or 0), int(returned or 0)
        result[label] = {
            "eligible": eligible,
            "returned": returned,
            "rate": round(100 * returned / eligible, 1) if eligible else None,
        }
    return {
        "days": window,
        "vpn_online_presence": result,
        "signal": "3x-ui profile online snapshot at least once within the 24-hour return window",
    }
