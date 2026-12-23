"""Small, privacy-preserving CTA experiment with deterministic user assignment."""
from __future__ import annotations

import hashlib
import time

from database import get_db, log_analytics_event_once

EXPERIMENT = "trial_cta_v1"
_VARIANTS = {
    "A": "Попробовать · 7 дней за 10 ₽",
    "B": "7 дней VPN + 3 ГБ БС · 10 ₽",
}


def trial_cta_assignment(user_id: int) -> str:
    """Keep one user in the same 50/50 variant across bot restarts."""
    digest = hashlib.sha256(f"{EXPERIMENT}:{int(user_id)}".encode("ascii")).digest()
    return "A" if digest[0] < 128 else "B"


async def record_trial_cta_exposure(user_id: int) -> dict[str, str]:
    variant = trial_cta_assignment(user_id)
    await log_analytics_event_once(
        int(user_id), "trial_cta_exposed", details=f"{EXPERIMENT}:{variant}",
    )
    return {"variant": variant, "label": _VARIANTS[variant]}


async def record_trial_cta_click(user_id: int) -> bool:
    variant = trial_cta_assignment(user_id)
    return await log_analytics_event_once(
        int(user_id), "trial_cta_clicked", details=f"{EXPERIMENT}:{variant}",
    )


async def trial_cta_experiment_snapshot(*, days: int = 30, now: int | None = None) -> dict:
    if not 1 <= int(days) <= 365:
        raise ValueError("days must be between 1 and 365")
    end = int(time.time() if now is None else now)
    cutoff = end - int(days) * 86400
    db = await get_db()
    cur = await db.execute(
        """WITH exposure AS (
             SELECT user_id,details,MIN(timestamp) AS exposed_at
             FROM analytics_events
             WHERE event_type='trial_cta_exposed' AND timestamp BETWEEN ? AND ?
               AND details IN ('trial_cta_v1:A','trial_cta_v1:B')
             GROUP BY user_id,details
           )
           SELECT e.details,
                  COUNT(DISTINCT e.user_id),
                  COUNT(DISTINCT click.user_id),
                  COUNT(DISTINCT trial.user_id),
                  COUNT(DISTINCT CASE WHEN EXISTS (
                    SELECT 1 FROM payments p
                    WHERE p.user_id=e.user_id AND p.status='success'
                      AND p.amount>0 AND p.days>7
                      AND p.created>=e.exposed_at AND p.created<=?
                  ) THEN e.user_id END)
           FROM exposure e
           LEFT JOIN analytics_events click
             ON click.user_id=e.user_id AND click.event_type='trial_cta_clicked'
             AND click.details=e.details
             AND click.timestamp>=e.exposed_at AND click.timestamp<=?
           LEFT JOIN analytics_events trial
             ON trial.user_id=e.user_id AND trial.event_type='paid_trial_activated'
             AND trial.timestamp>=e.exposed_at AND trial.timestamp<=?
           GROUP BY e.details""",
        (cutoff, end, end, end, end),
    )
    result = {
        "A": {"exposed": 0, "clicked": 0, "paid_trial_activated": 0, "full_payers": 0},
        "B": {"exposed": 0, "clicked": 0, "paid_trial_activated": 0, "full_payers": 0},
    }
    for details, exposed, clicked, activated, full_payers in await cur.fetchall():
        variant = str(details).rsplit(":", 1)[-1]
        if variant in result:
            result[variant] = {
                "exposed": int(exposed or 0),
                "clicked": int(clicked or 0),
                "paid_trial_activated": int(activated or 0),
                "full_payers": int(full_payers or 0),
            }
    for values in result.values():
        values["click_rate_pct"] = (
            round(100 * values["clicked"] / values["exposed"], 1)
            if values["exposed"] else None
        )
        values["trial_activation_rate_pct"] = (
            round(100 * values["paid_trial_activated"] / values["exposed"], 1)
            if values["exposed"] else None
        )
        values["full_payment_rate_pct"] = (
            round(100 * values["full_payers"] / values["exposed"], 1)
            if values["exposed"] else None
        )
    return {"experiment": EXPERIMENT, "days": int(days), "variants": result}
