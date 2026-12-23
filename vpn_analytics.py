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
