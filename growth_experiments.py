"""Small, privacy-preserving CTA experiments with deterministic user assignment."""
from __future__ import annotations

import hashlib
import os
import time

from database import get_db, log_analytics_event_version_once


_EXPERIMENTS = {
    "label": ("trial_cta_v1", "label"),
    "benefit": ("trial_cta_benefit_v1", "benefit"),
    "route": ("trial_cta_route_v1", "route"),
}
_LABELS = {
    "label": {
        "A": "Попробовать · 7 дней за 10 ₽",
        "B": "Начать · 7 дней за 10 ₽",
    },
    "benefit": {
        "A": "Попробовать · 7 дней за 10 ₽",
        "B": "Попробовать · 7 дней за 10 ₽",
    },
    "route": {
        "A": "Попробовать · 7 дней за 10 ₽",
        "B": "Выбрать подписку",
    },
}
_OFFER_COPY = {
    "benefit": {
        "A": "<blockquote>3 ГБ трафика для белых списков — в подарок.</blockquote>",
        "B": "<blockquote>7 дней за 10 ₽ + 3 ГБ трафика для белых списков в подарок.</blockquote>",
    },
}


def _active_experiment() -> tuple[str, str]:
    """Only one CTA experiment may run in a bot instance at a time."""
    key = str(os.getenv("BYMEVPN_TRIAL_CTA_EXPERIMENT", "label")).strip().lower()
    return _EXPERIMENTS.get(key, _EXPERIMENTS["label"])


def trial_cta_assignment(user_id: int) -> str:
    """Keep one user in the same 50/50 variant across bot restarts."""
    experiment, _mode = _active_experiment()
    digest = hashlib.sha256(f"{experiment}:{int(user_id)}".encode("ascii")).digest()
    return "A" if digest[0] < 128 else "B"


async def record_trial_cta_exposure(user_id: int) -> dict[str, str]:
    experiment, mode = _active_experiment()
    variant = trial_cta_assignment(user_id)
    await log_analytics_event_version_once(
        int(user_id), "trial_cta_exposed", details=f"{experiment}:{variant}",
    )
    action = "buy_vpn" if mode == "route" and variant == "B" else "paid_trial"
    return {
        "experiment": experiment,
        "mode": mode,
        "variant": variant,
        "label": _LABELS[mode][variant],
        "action": action,
        "offer_copy": _OFFER_COPY.get(mode, {}).get(variant, ""),
    }


async def record_trial_cta_click(user_id: int, *, target: str = "trial") -> bool:
    experiment, mode = _active_experiment()
    variant = trial_cta_assignment(user_id)
    if target == "trial":
        if mode == "route" and variant == "B":
            return False
        event_type = "trial_cta_clicked"
    elif target == "tariffs":
        if mode != "route" or variant != "B":
            return False
        event_type = "trial_cta_tariffs_clicked"
    else:
        return False
    return await log_analytics_event_version_once(
        int(user_id), event_type, details=f"{experiment}:{variant}",
    )


async def trial_cta_experiment_snapshot(*, days: int = 30, now: int | None = None) -> dict:
    if not 1 <= int(days) <= 365:
        raise ValueError("days must be between 1 and 365")
    end = int(time.time() if now is None else now)
    cutoff = end - int(days) * 86400
    experiment, _mode = _active_experiment()
    db = await get_db()
    cur = await db.execute(
        """WITH exposure AS (
             SELECT user_id,details,MIN(timestamp) AS exposed_at
             FROM analytics_events
             WHERE event_type='trial_cta_exposed' AND timestamp BETWEEN ? AND ?
               AND details IN (?,?)
             GROUP BY user_id,details
           )
           SELECT e.details,
                  COUNT(DISTINCT e.user_id),
                  COUNT(DISTINCT click.user_id),
                  COUNT(DISTINCT CASE WHEN click.event_type='trial_cta_clicked'
                                      THEN click.user_id END),
                  COUNT(DISTINCT CASE WHEN click.event_type='trial_cta_tariffs_clicked'
                                      THEN click.user_id END),
                  COUNT(DISTINCT trial.user_id),
                  COUNT(DISTINCT CASE WHEN EXISTS (
                    SELECT 1 FROM payments p
                    WHERE p.user_id=e.user_id AND p.status='success'
                      AND p.amount>0 AND p.days>7
                      AND p.created>=e.exposed_at AND p.created<=?
                  ) THEN e.user_id END)
           FROM exposure e
           LEFT JOIN analytics_events click
             ON click.user_id=e.user_id
             AND click.event_type IN ('trial_cta_clicked','trial_cta_tariffs_clicked')
             AND click.details=e.details
             AND click.timestamp>=e.exposed_at AND click.timestamp<=?
           LEFT JOIN analytics_events trial
             ON trial.user_id=e.user_id AND trial.event_type='paid_trial_activated'
             AND trial.timestamp>=e.exposed_at AND trial.timestamp<=?
           GROUP BY e.details""",
        (
            cutoff, end, f"{experiment}:A", f"{experiment}:B",
            end, end, end,
        ),
    )
    result = {
        "A": {
            "exposed": 0, "clicked": 0, "trial_cta_clicked": 0,
            "tariffs_clicked": 0, "paid_trial_activated": 0, "full_payers": 0,
        },
        "B": {
            "exposed": 0, "clicked": 0, "trial_cta_clicked": 0,
            "tariffs_clicked": 0, "paid_trial_activated": 0, "full_payers": 0,
        },
    }
    for details, exposed, clicked, trial_clicks, tariff_clicks, activated, full_payers in await cur.fetchall():
        variant = str(details).rsplit(":", 1)[-1]
        if variant in result:
            result[variant] = {
                "exposed": int(exposed or 0),
                "clicked": int(clicked or 0),
                "trial_cta_clicked": int(trial_clicks or 0),
                "tariffs_clicked": int(tariff_clicks or 0),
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
    return {"experiment": experiment, "mode": _active_experiment()[1], "days": int(days), "variants": result}
