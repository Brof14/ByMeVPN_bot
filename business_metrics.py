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


# ---------------------------------------------------------------------------
# Calendar-week financial reporting
# ---------------------------------------------------------------------------

from datetime import datetime, timedelta
from html import escape
from zoneinfo import ZoneInfo

MOSCOW_TZ = ZoneInfo("Europe/Moscow")

_EXPENSE_LABELS = {
    "vps": "VPS",
    "marketing": "Реклама",
    "processing": "Комиссии",
    "staff": "Команда",
    "other": "Прочее",
}
_PROVIDER_LABELS = {
    "yookassa": "ЮKassa",
    "cryptobot": "CryptoBot",
    "stars": "Telegram Stars",
}


def previous_completed_week_bounds(now: datetime | None = None) -> tuple[int, int]:
    """Return the previous complete Monday-to-Monday week in Moscow time."""
    local_now = datetime.now(MOSCOW_TZ) if now is None else now
    if local_now.tzinfo is None:
        local_now = local_now.replace(tzinfo=MOSCOW_TZ)
    local_now = local_now.astimezone(MOSCOW_TZ)
    week_end = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_end -= timedelta(days=local_now.weekday())
    week_start = week_end - timedelta(days=7)
    return int(week_start.timestamp()), int(week_end.timestamp())


def _rub(value: int | float) -> str:
    return f"{int(value):,}".replace(",", " ")


async def weekly_finance_overview(
    start_ts: int | None = None,
    end_ts: int | None = None,
    *,
    now: int | None = None,
) -> dict:
    """Build a full-week finance snapshot; currencies are never mixed."""
    if start_ts is None or end_ts is None:
        if start_ts is not None or end_ts is not None:
            raise ValueError("Both start_ts and end_ts must be supplied")
        start_ts, end_ts = previous_completed_week_bounds()
    start, end = int(start_ts), int(end_ts)
    if start <= 0 or end <= start:
        raise ValueError("Invalid finance report period")
    clock = int(time.time() if now is None else now)
    db = await get_db()

    cur = await db.execute(
        """SELECT currency,COUNT(*),COALESCE(SUM(amount),0)
           FROM payments
           WHERE status='success' AND amount>0 AND created>=? AND created<?
           GROUP BY currency ORDER BY currency""",
        (start, end),
    )
    payments_by_currency = {
        str(currency): {"count": int(count), "gross": int(amount)}
        for currency, count, amount in await cur.fetchall()
    }

    cur = await db.execute(
        """SELECT COALESCE(NULLIF(provider,''),NULLIF(method,''),'unknown'),
                  currency,COUNT(*),COALESCE(SUM(amount),0)
           FROM payments
           WHERE status='success' AND amount>0 AND created>=? AND created<?
           GROUP BY COALESCE(NULLIF(provider,''),NULLIF(method,''),'unknown'),currency
           ORDER BY 1,2""",
        (start, end),
    )
    providers = [
        {
            "provider": str(provider or "unknown"),
            "currency": str(currency),
            "count": int(count),
            "gross": int(amount),
        }
        for provider, currency, count, amount in await cur.fetchall()
    ]

    cur = await db.execute(
        """SELECT COALESCE(NULLIF(tariff,''),'Без названия'),
                  days,COALESCE(devices,1),currency,COUNT(*),COALESCE(SUM(amount),0)
           FROM payments
           WHERE status='success' AND amount>0 AND days>7
             AND created>=? AND created<?
           GROUP BY COALESCE(NULLIF(tariff,''),'Без названия'),days,COALESCE(devices,1),currency
           ORDER BY COUNT(*) DESC,1,2,3,4""",
        (start, end),
    )
    tariffs = [
        {
            "tariff": str(tariff),
            "days": int(days),
            "devices": int(devices or 1),
            "currency": str(currency),
            "count": int(count),
            "gross": int(amount),
        }
        for tariff, days, devices, currency, count, amount in await cur.fetchall()
    ]

    cur = await db.execute(
        """SELECT currency,COUNT(*),COALESCE(SUM(amount),0)
           FROM payments
           WHERE status='success' AND amount>0 AND days=7
             AND created>=? AND created<?
           GROUP BY currency ORDER BY currency""",
        (start, end),
    )
    paid_trials = {
        str(currency): {"count": int(count), "gross": int(amount)}
        for currency, count, amount in await cur.fetchall()
    }

    cur = await db.execute(
        """SELECT currency,COUNT(*),COALESCE(SUM(amount),0)
           FROM refunds WHERE created>=? AND created<?
           GROUP BY currency ORDER BY currency""",
        (start, end),
    )
    refunds_by_currency = {
        str(currency): {"count": int(count), "amount": int(amount)}
        for currency, count, amount in await cur.fetchall()
    }

    from database import get_business_expense_totals
    expenses = await get_business_expense_totals(start, end)

    cur = await db.execute(
        """SELECT COUNT(*),COALESCE(SUM(commission_rub-reversed_rub),0)
           FROM referral_commissions
           WHERE created_at>=? AND created_at<?""",
        (start, end),
    )
    referral_count, referral_commissions_rub = await cur.fetchone()
    referral_count = int(referral_count or 0)
    referral_commissions_rub = int(referral_commissions_rub or 0)

    cur = await db.execute(
        """SELECT COUNT(*),COALESCE(SUM(new_devices-old_devices),0)
           FROM device_upgrade_orders
           WHERE status='fulfilled' AND created_at>=? AND created_at<?""",
        (start, end),
    )
    upgrade_count, upgraded_device_slots = await cur.fetchone()

    cur = await db.execute(
        """SELECT COALESCE(provider,'unknown'),COUNT(*),
                  COALESCE(SUM(new_devices-old_devices),0)
           FROM device_upgrade_orders
           WHERE status='fulfilled' AND created_at>=? AND created_at<?
           GROUP BY provider ORDER BY provider""",
        (start, end),
    )
    upgrades_by_provider = [
        {"provider": str(provider or "unknown"), "count": int(count), "slots": int(slots or 0)}
        for provider, count, slots in await cur.fetchall()
    ]

    cur = await db.execute("SELECT COUNT(*) FROM users")
    total_users_now = int((await cur.fetchone())[0] or 0)
    cur = await db.execute("SELECT COUNT(*) FROM users WHERE created>=? AND created<?", (start, end))
    new_users = int((await cur.fetchone())[0] or 0)
    cur = await db.execute(
        "SELECT COUNT(*) FROM users WHERE created>=? AND created<?",
        (start - 7 * 86400, start),
    )
    previous_new_users = int((await cur.fetchone())[0] or 0)
    cur = await db.execute("SELECT COUNT(*) FROM users WHERE created<?", (start,))
    users_at_start = int((await cur.fetchone())[0] or 0)
    cur = await db.execute("SELECT COUNT(*) FROM users WHERE created<?", (end,))
    users_at_end = int((await cur.fetchone())[0] or 0)
    registration_change_pct = (
        round((new_users - previous_new_users) * 100.0 / previous_new_users, 1)
        if previous_new_users > 0 else None
    )
    user_base_growth_pct = (
        round(new_users * 100.0 / users_at_start, 1)
        if users_at_start > 0 else None
    )

    cur = await db.execute("SELECT COUNT(DISTINCT user_id) FROM keys WHERE expiry>?", (clock,))
    active_users_now = int((await cur.fetchone())[0] or 0)

    cur = await db.execute(
        """SELECT COUNT(DISTINCT p.user_id)
           FROM payments p JOIN users u ON u.user_id=p.user_id
           WHERE u.created>=? AND u.created<? AND p.created>=u.created AND p.created<?
             AND p.status='success' AND p.amount>0 AND p.days>7""",
        (start, end, end),
    )
    new_users_paid = int((await cur.fetchone())[0] or 0)

    cur = await db.execute(
        """SELECT COUNT(DISTINCT e.user_id)
           FROM analytics_events e JOIN users u ON u.user_id=e.user_id
           WHERE u.created>=? AND u.created<? AND e.event_type='checkout_started'
             AND e.timestamp>=u.created AND e.timestamp<?""",
        (start, end, end),
    )
    checkout_users = int((await cur.fetchone())[0] or 0)

    cur = await db.execute(
        """SELECT COUNT(DISTINCT p.user_id)
           FROM payments p JOIN users u ON u.user_id=p.user_id
           WHERE u.created>=? AND u.created<? AND p.created>=u.created AND p.created<?
             AND p.status='success' AND p.amount>0 AND p.days>7
             AND EXISTS (
                 SELECT 1 FROM analytics_events e
                 WHERE e.user_id=p.user_id AND e.event_type='checkout_started'
                   AND e.timestamp>=u.created AND e.timestamp<=p.created
             )""",
        (start, end, end),
    )
    checkout_users_paid = int((await cur.fetchone())[0] or 0)

    cur = await db.execute(
        """SELECT COUNT(DISTINCT user_id) FROM payments
           WHERE status='success' AND amount>0 AND created>=? AND created<?""",
        (start, end),
    )
    paid_users_period = int((await cur.fetchone())[0] or 0)

    gross_rub = int(payments_by_currency.get("RUB", {}).get("gross", 0))
    refunds_rub = int(refunds_by_currency.get("RUB", {}).get("amount", 0))
    manual_expenses_rub = int(expenses.get("total", 0))
    total_expenses_rub = manual_expenses_rub + referral_commissions_rub
    net_profit_rub = gross_rub - refunds_rub - total_expenses_rub

    return {
        "start_ts": start,
        "end_ts": end,
        "generated_at": clock,
        "payments_by_currency": payments_by_currency,
        "providers": providers,
        "tariffs": tariffs,
        "paid_trials": paid_trials,
        "refunds_by_currency": refunds_by_currency,
        "expenses": expenses,
        "manual_expenses_rub": manual_expenses_rub,
        "referral_commission_count": referral_count,
        "referral_commissions_rub": referral_commissions_rub,
        "total_expenses_rub": total_expenses_rub,
        "gross_rub": gross_rub,
        "refunds_rub": refunds_rub,
        "net_profit_rub": net_profit_rub,
        "device_upgrades": {
            "count": int(upgrade_count or 0),
            "added_slots": int(upgraded_device_slots or 0),
            "by_provider": upgrades_by_provider,
        },
        "subscription_device_slots_sold": sum(
            row["devices"] * row["count"] for row in tariffs
        ),
        "users": {
            "total_now": total_users_now,
            "total_at_start": users_at_start,
            "total_at_end": users_at_end,
            "new": new_users,
            "previous_new": previous_new_users,
            "registration_change_pct": registration_change_pct,
            "base_growth_pct": user_base_growth_pct,
            "active_now": active_users_now,
            "new_paid": new_users_paid,
            "registration_to_paid_pct": round(new_users_paid * 100.0 / new_users, 1) if new_users else None,
            "checkout_started": checkout_users,
            "checkout_paid": checkout_users_paid,
            "checkout_to_paid_pct": round(checkout_users_paid * 100.0 / checkout_users, 1) if checkout_users else None,
            "paid_users_period": paid_users_period,
        },
    }


def format_weekly_finance_report(data: dict) -> str:
    """Render a compact, currency-safe HTML report for Telegram."""
    start = datetime.fromtimestamp(int(data["start_ts"]), MOSCOW_TZ)
    end = datetime.fromtimestamp(int(data["end_ts"]) - 1, MOSCOW_TZ)
    lines = [
        f"<b>Финансовый отчёт · {start:%d.%m}–{end:%d.%m.%Y}</b>",
        "",
        f"<b>Выручка:</b> {_rub(data['gross_rub'])} ₽",
        f"Платежей: {sum(item['count'] for item in data['payments_by_currency'].values())}",
    ]
    non_rub = [
        f"{_rub(item['gross'])} {escape(currency)} · {item['count']} оплат"
        for currency, item in sorted(data["payments_by_currency"].items())
        if currency != "RUB"
    ]
    if non_rub:
        lines.append("Другие валюты: " + "; ".join(non_rub))

    lines.extend(["", "<b>По системам оплаты</b>"])
    provider_labels = {
        key: value for key, value in _PROVIDER_LABELS.items()
    }
    for item in data["providers"]:
        provider = provider_labels.get(item["provider"], item["provider"])
        lines.append(
            f"{escape(provider)} · {escape(item['currency'])}: "
            f"{_rub(item['gross'])} · {item['count']} оплат"
        )
    if not data["providers"]:
        lines.append("Подтверждённых оплат нет.")

    lines.extend(["", "<b>Оплаченные тарифы</b>"])
    for item in data["tariffs"][:10]:
        lines.append(
            f"{escape(item['tariff'])} · {item['days']} дн. · {item['devices']} устр. — "
            f"{item['count']} оплат / {_rub(item['gross'])} {escape(item['currency'])}"
        )
    if not data["tariffs"]:
        lines.append("Полных тарифов не покупали.")
    trial_lines = [
        f"{_rub(item['gross'])} {escape(currency)} · {item['count']} оплат"
        for currency, item in sorted(data["paid_trials"].items())
    ]
    if trial_lines:
        lines.append("Пробный доступ: " + "; ".join(trial_lines))

    upgrades = data["device_upgrades"]
    lines.extend([
        "",
        "<b>Устройства</b>",
        f"В тарифах оплачено мест: {data['subscription_device_slots_sold']}",
        f"Повышений лимита: {upgrades['count']} · добавлено мест: {upgrades['added_slots']}",
    ])

    lines.extend(["", "<b>Возвраты</b>"])
    if data["refunds_by_currency"]:
        for currency, item in sorted(data["refunds_by_currency"].items()):
            lines.append(f"{_rub(item['amount'])} {escape(currency)} · {item['count']} операций")
    else:
        lines.append("Возвратов нет.")

    lines.extend(["", "<b>Расходы</b>"])
    for category in ("vps", "marketing", "processing", "staff", "other"):
        lines.append(f"{_EXPENSE_LABELS[category]}: {_rub(data['expenses'].get(category, 0))} ₽")
    lines.append(
        f"Реферальные начисления: {_rub(data['referral_commissions_rub'])} ₽ · "
        f"{data['referral_commission_count']} начислений"
    )
    lines.append(f"Всего учтено: {_rub(data['total_expenses_rub'])} ₽")
    lines.append("")
    lines.append(
        f"<b>Расчётная прибыль по внесённым расходам: "
        f"{_rub(data['net_profit_rub'])} ₽</b>"
    )

    users = data["users"]
    base_growth = (
        f"{users['base_growth_pct']:+.1f}% к началу недели"
        if users["base_growth_pct"] is not None else "нет базы для сравнения"
    )
    registration_growth = (
        f"{users['registration_change_pct']:+.1f}% к прошлой неделе"
        if users["registration_change_pct"] is not None else "нет регистраций на прошлой неделе для сравнения"
    )
    registration_conversion = (
        f"{users['registration_to_paid_pct']:.1f}% ({users['new_paid']}/{users['new']})"
        if users["registration_to_paid_pct"] is not None else "—"
    )
    checkout_conversion = (
        f"{users['checkout_to_paid_pct']:.1f}% ({users['checkout_paid']}/{users['checkout_started']})"
        if users["checkout_to_paid_pct"] is not None else "—"
    )
    lines.extend([
        "",
        "<b>Пользователи</b>",
        f"Всего в базе сейчас: {users['total_now']}",
        f"На конец отчётной недели: {users['total_at_end']} · активных сейчас: {users['active_now']}",
        f"Новых за неделю: {users['new']} · {base_growth}",
        f"Регистрации к прошлой неделе: {registration_growth}",
        "",
        "<b>Конверсия</b>",
        f"Регистрация → полная оплата: {registration_conversion}",
        f"Начало оплаты → полная оплата: {checkout_conversion}",
        f"Платящих пользователей за неделю: {users['paid_users_period']}",
        "",
        "<i>Прибыль учитывает только успешные платежи в RUB, записанные возвраты, расходы из журнала и начисленные реферальные комиссии. XTR и другие валюты показаны отдельно без пересчёта; незаписанные расходы и внешние chargeback в расчёт не входят.</i>",
    ])
    return "\\n".join(lines)
