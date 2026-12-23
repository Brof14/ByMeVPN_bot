"""Read-only acquisition and operating economics; no changes to payment flows.

Do not mix RUB and XTR. Expenses come from operator-supplied *30-day actual*
numbers. Missing cost inputs intentionally prevent a fabricated profit figure.
"""
from __future__ import annotations

import os
import time

from database import get_checkout_conversion_snapshot, get_db
from growth_metrics import referral_growth_snapshot

COST_FIELDS = {
    "vps": "BYMEVPN_COSTS_30D_VPS_RUB",
    "marketing": "BYMEVPN_COSTS_30D_MARKETING_RUB",
    "staff": "BYMEVPN_COSTS_30D_STAFF_RUB",
    "processing": "BYMEVPN_COSTS_30D_PROCESSING_RUB",
    "other": "BYMEVPN_COSTS_30D_OTHER_RUB",
}


def reported_costs() -> dict[str, int | None]:
    """Only parse positive, explicit amounts; never treat unknown as zero."""
    result = {}
    for name, key in COST_FIELDS.items():
        raw = os.getenv(key, "").strip()
        if not raw:
            result[name] = None
            continue
        if not raw.isdecimal() or len(raw) > 12:
            raise ValueError(f"Invalid non-negative RUB amount in {key}")
        result[name] = int(raw)
    return result


async def economic_overview(days: int = 30) -> dict:
    """Historical revenue and refund ledger with independent funnel milestones.

    The 30-day manually supplied expenses are only comparable to a 30-day
    report. Known RUB balance is *partial* whenever a currency is unconverted.
    """
    days = int(days)
    if days != 30:
        raise ValueError("Expense reporting currently supports exactly 30 days")
    now = int(time.time())
    cutoff = now - days * 86400
    db = await get_db()
    referral_cohort = await referral_growth_snapshot(days=days, now=now)

    cur = await db.execute(
        """SELECT currency, COUNT(*), COALESCE(SUM(amount),0)
           FROM payments WHERE status='success' AND amount>0 AND days>7 AND created>=?
           GROUP BY currency ORDER BY currency""",
        (cutoff,),
    )
    payments = {
        str(currency): {"count": int(count), "gross": int(total)}
        for currency, count, total in await cur.fetchall()
    }
    cur = await db.execute(
        """SELECT currency, COUNT(*), COALESCE(SUM(amount),0)
           FROM payments WHERE status='success' AND amount>0 AND days=7 AND created>=?
           GROUP BY currency ORDER BY currency""",
        (cutoff,),
    )
    trial_payments = {
        str(currency): {"count": int(count), "gross": int(total)}
        for currency, count, total in await cur.fetchall()
    }
    cur = await db.execute(
        """SELECT method,currency,
                  SUM(CASE WHEN days>7 THEN 1 ELSE 0 END),
                  SUM(CASE WHEN days>7 THEN amount ELSE 0 END),
                  SUM(CASE WHEN days=7 THEN 1 ELSE 0 END),
                  SUM(CASE WHEN days=7 THEN amount ELSE 0 END)
           FROM payments
           WHERE status='success' AND amount>0 AND created>=? AND days>=7
           GROUP BY method,currency ORDER BY method,currency""",
        (cutoff,),
    )
    payments_by_method: dict[str, dict[str, dict[str, int]]] = {}
    for method, currency, full_count, full_gross, trial_count, trial_gross in await cur.fetchall():
        method_key, currency_key = str(method or "unknown"), str(currency)
        payments_by_method.setdefault(method_key, {})[currency_key] = {
            "full_count": int(full_count or 0),
            "full_gross": int(full_gross or 0),
            "trial_count": int(trial_count or 0),
            "trial_gross": int(trial_gross or 0),
        }
    cur = await db.execute(
        """SELECT method,currency,COUNT(*),COALESCE(SUM(amount),0)
           FROM refunds WHERE created>=?
           GROUP BY method,currency ORDER BY method,currency""",
        (cutoff,),
    )
    refunds_by_method: dict[str, dict[str, dict[str, int]]] = {}
    for method, currency, count, amount in await cur.fetchall():
        method_key, currency_key = str(method or "unknown"), str(currency)
        refunds_by_method.setdefault(method_key, {})[currency_key] = {
            "count": int(count or 0),
            "recorded_amount": int(amount or 0),
        }
    cur = await db.execute(
        """SELECT currency, COUNT(*), COALESCE(SUM(amount),0)
           FROM refunds WHERE created>=?
           GROUP BY currency ORDER BY currency""",
        (cutoff,),
    )
    refunds = {
        str(currency): {"count": int(count), "recorded_amount": int(total)}
        for currency, count, total in await cur.fetchall()
    }
    cur = await db.execute(
        """SELECT COUNT(*), COALESCE(SUM(commission_rub - reversed_rub),0)
           FROM referral_commissions WHERE created_at>=? AND created_at<=?""",
        (cutoff, now),
    )
    referral_commission_count, referral_commissions_rub = await cur.fetchone()
    referral_commission_count = int(referral_commission_count or 0)
    referral_commissions_rub = int(referral_commissions_rub or 0)

    funnel = await get_checkout_conversion_snapshot(days)
    costs = reported_costs()
    known_costs = all(value is not None for value in costs.values())
    # Commissions are accrued when credited, not when withdrawn. Subtracting
    # payouts again would double-count the same referral expense.
    recorded_expense_total = sum(costs.values()) + referral_commissions_rub if known_costs else None
    average_ticket_by_currency = {
        currency: round(summary["gross"] / summary["count"], 2)
        for currency, summary in payments.items() if summary["count"] > 0
    }
    # Paid trials are RUB sales too; keep them separate for reporting but
    # include them in the known RUB cash balance, net of recorded refunds.
    rub_gross_all = (
        payments.get("RUB", {}).get("gross", 0)
        + trial_payments.get("RUB", {}).get("gross", 0)
    )
    rub_balance = (
        rub_gross_all
        - refunds.get("RUB", {}).get("recorded_amount", 0)
        - recorded_expense_total
    ) if known_costs else None

    steps = (
        ("registered", "Регистрации"),
        ("views", "Просмотр тарифов"),
        ("selections", "Выбор тарифа"),
        ("started", "Начатая оплата"),
        ("paid", "Первая оплата"),
    )
    # Counts are *independent* registration-cohort milestones: customers can
    # buy directly without a trial, and some paths skip the Telegram plan view.
    milestones = [
        {"key": key, "label": label, "users": int(funnel.get(key, 0))}
        for key, label in steps
    ]
    return {
        "days": days,
        "payments": payments,
        "trial_payments": trial_payments,
        "payments_by_method": payments_by_method,
        "refunds_by_method": refunds_by_method,
        "average_ticket_by_currency": average_ticket_by_currency,
        "recorded_refunds": refunds,
        "referral_commission_count": referral_commission_count,
        "referral_commissions_rub": referral_commissions_rub,
        "referral_bonus_days": int(referral_cohort.get("bonus_days", 0)),
        "costs_rub": costs,
        "costs_complete": known_costs,
        "known_rub_balance": rub_balance,
        "milestones": milestones,
        "paid_from_views": int(funnel.get("paid_from_views", 0)),
        "paid_from_views_pct": funnel.get("purchase_pct"),
        # Marketing expenses / all new payers are NOT attributable CAC.
        # Keep the ratio under an explicit non-CAC name.
        "marketing_spend_per_new_payer_rub": (
            costs["marketing"] / funnel["paid"]
            if costs["marketing"] is not None and funnel.get("paid") else None
        ),
        "cac_rub": None,  # Requires source-matched marketing spend and payers.
        "ltv_rub": None,  # Requires actual time-based customer cohorts.
        "warnings": (
            "RUB balance is not company net profit: XTR is not converted; "
            "refunds are only those recorded locally; provider disputes/chargebacks "
            "are not independently synchronized; other real-world costs and "
            "unrecorded provider fees may exist."
        ),
    }
