"""First-touch campaign attribution and measured campaign economics.

Campaign spend is optional operator-supplied data. Missing spend never becomes
zero, and observed revenue per payer is not projected lifetime value.
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import defaultdict

from database import get_db, _db_semaphore

_TOKEN = re.compile(r"^[a-z0-9-]{1,32}$")


def _token(value: object, *, default: str = "", limit: int = 32) -> str:
    raw = str(value or "").strip().lower()[:limit]
    return raw if _TOKEN.fullmatch(raw) else default


def parse_start_source_parameter(parameter: str) -> dict[str, str]:
    """Parse src_<source>[_<campaign>[_<creative>]] without accepting free text."""
    raw = str(parameter or "").strip()
    if not raw.startswith("src_"):
        return {"source": "direct", "campaign": "", "creative": ""}
    parts = raw[4:].split("_")
    source = _token(parts[0] if parts else "", default="direct", limit=24)
    campaign = _token(parts[1] if len(parts) > 1 else "", limit=32)
    creative = _token(parts[2] if len(parts) > 2 else "", limit=32)
    return {"source": source, "campaign": campaign, "creative": creative}


async def ensure_attribution_schema() -> None:
    db = await get_db()
    async with _db_semaphore:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS user_acquisition_attribution (
                user_id INTEGER PRIMARY KEY,
                source TEXT NOT NULL,
                campaign TEXT NOT NULL DEFAULT '',
                creative TEXT NOT NULL DEFAULT '',
                acquired_at INTEGER NOT NULL
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_attribution_campaign "
            "ON user_acquisition_attribution(source,campaign,acquired_at)"
        )
        await db.commit()


async def record_user_attribution(
    user_id: int, source: str, campaign: str = "", creative: str = "",
    *, acquired_at: int | None = None,
) -> bool:
    """Persist immutable first-touch attribution; repeated /start never overwrites it."""
    uid = int(user_id)
    if uid <= 0:
        return False
    parsed_source = _token(source, default="direct", limit=24)
    parsed_campaign = _token(campaign, limit=32)
    parsed_creative = _token(creative, limit=32)
    clock = int(time.time() if acquired_at is None else acquired_at)
    await ensure_attribution_schema()
    db = await get_db()
    async with _db_semaphore:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                """INSERT OR IGNORE INTO user_acquisition_attribution
                   (user_id,source,campaign,creative,acquired_at)
                   VALUES(?,?,?,?,?)""",
                (uid, parsed_source, parsed_campaign, parsed_creative, clock),
            )
            await db.commit()
            return cursor.rowcount == 1
        except Exception:
            await db.rollback()
            raise


def _campaign_spend_config() -> list[dict]:
    raw = os.getenv("BYMEVPN_CAMPAIGN_SPEND_JSON", "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("BYMEVPN_CAMPAIGN_SPEND_JSON must be valid JSON") from exc
    if not isinstance(data, list):
        raise ValueError("BYMEVPN_CAMPAIGN_SPEND_JSON must be a JSON array")
    result = []
    for item in data:
        if not isinstance(item, dict):
            raise ValueError("Each campaign spend entry must be an object")
        source = _token(item.get("source"), default="", limit=24)
        campaign = _token(item.get("campaign"), limit=32)
        creative = _token(item.get("creative"), limit=32)
        start_ts = item.get("start_ts")
        end_ts = item.get("end_ts")
        spend = item.get("spend_rub")
        if (
            not source or not campaign
            or not isinstance(start_ts, int) or not isinstance(end_ts, int)
            or start_ts <= 0 or end_ts <= start_ts
            or not isinstance(spend, int) or isinstance(spend, bool) or spend < 0
        ):
            raise ValueError("Invalid campaign spend entry")
        result.append({
            "source": source, "campaign": campaign, "creative": creative,
            "start_ts": start_ts, "end_ts": end_ts, "spend_rub": spend,
        })
    return result


async def campaign_economics_snapshot(
    *, days: int = 30, now: int | None = None,
) -> dict:
    """Return observed campaign funnel, repeat purchases and CAC where spend is explicit.

    Revenue is reported after locally recorded refunds only. It is not net profit,
    and observed revenue per payer is not a forecast of lifetime value.
    """
    if not 1 <= int(days) <= 365:
        raise ValueError("days must be between 1 and 365")
    end = int(time.time() if now is None else now)
    cutoff = end - int(days) * 86400
    await ensure_attribution_schema()
    db = await get_db()
    cursor = await db.execute(
        """SELECT a.user_id,a.source,a.campaign,a.creative,a.acquired_at
           FROM user_acquisition_attribution a
           WHERE a.acquired_at BETWEEN ? AND ? ORDER BY a.acquired_at,a.user_id""",
        (cutoff, end),
    )
    attribution = await cursor.fetchall()
    if not attribution:
        return {"days": int(days), "by_campaign": []}

    refs = {int(row[0]): row for row in attribution}
    cursor = await db.execute(
        """SELECT p.id,p.user_id,p.amount,p.currency,p.created,p.payload,
                  p.provider_payment_id,p.days
           FROM payments p
           JOIN user_acquisition_attribution a ON a.user_id=p.user_id
           WHERE a.acquired_at BETWEEN ? AND ?
             AND p.status='success' AND p.amount>0 AND p.created<=?
           ORDER BY p.created,p.id""",
        (cutoff, end, end),
    )
    payment_rows = await cursor.fetchall()
    cursor = await db.execute(
        """SELECT original_payload,currency,amount FROM refunds
           WHERE original_payload IS NOT NULL AND created<=?""",
        (end,),
    )
    refund_rows = await cursor.fetchall()
    refunds_by_ref = defaultdict(lambda: defaultdict(int))
    for ref, currency, amount in refund_rows:
        refunds_by_ref[str(ref)][str(currency)] += int(amount or 0)

    groups = {}
    for row in attribution:
        source, campaign, creative = str(row[1]), str(row[2]), str(row[3])
        key = (source, campaign, creative)
        group = groups.setdefault(key, {
            "source": source, "campaign": campaign, "creative": creative,
            "registrations": 0,
            "trial_users": set(), "trial_paid_at": {},
            "trial_to_full_users": set(),
            "full_payers": set(), "full_purchase_counts": defaultdict(int),
            "full_payment_count": 0,
            "gross_full_by_currency": defaultdict(int),
            "full_payment_count_by_currency": defaultdict(int),
            "gross_trial_by_currency": defaultdict(int),
            "refunds_by_currency": defaultdict(int),
            "cta_exposed_users": set(), "cta_clicked_users": set(),
            "cta_trial_clicked_users": set(), "cta_tariffs_clicked_users": set(),
            "cta_variants": defaultdict(lambda: {
                "exposed": set(), "clicked": set(),
                "trial_clicked": set(), "tariffs_clicked": set(),
            }),
        })
        group["registrations"] += 1

    # Rows are ordered chronologically, so a full purchase is a trial conversion
    # only when the user's recorded paid trial preceded that full payment.
    for row in payment_rows:
        _payment_id, user_id, amount, currency, created, payload, provider_payment_id, days_paid = row
        user_id, amount, created, days_paid = int(user_id), int(amount), int(created), int(days_paid)
        if user_id not in refs or created < int(refs[user_id][4]):
            continue
        _, source, campaign, creative, _acquired_at = refs[user_id]
        group = groups[(str(source), str(campaign), str(creative))]
        currency = str(currency)
        payment_ref = str(provider_payment_id or payload or "")
        if days_paid == 7 and amount == 10:
            group["trial_users"].add(user_id)
            group["trial_paid_at"].setdefault(user_id, created)
            group["gross_trial_by_currency"][currency] += amount
        elif days_paid > 7:
            group["full_payers"].add(user_id)
            group["full_payment_count"] += 1
            group["full_purchase_counts"][user_id] += 1
            group["gross_full_by_currency"][currency] += amount
            group["full_payment_count_by_currency"][currency] += 1
            if user_id in group["trial_paid_at"] and created >= group["trial_paid_at"][user_id]:
                group["trial_to_full_users"].add(user_id)
            refunded = refunds_by_ref.get(payment_ref, {}).get(currency, 0)
            group["refunds_by_currency"][currency] += refunded

    # Count experiment exposure/clicks inside the same first-touch cohort.
    cursor = await db.execute(
        """SELECT e.user_id,e.event_type,e.details
           FROM analytics_events e
           JOIN user_acquisition_attribution a ON a.user_id=e.user_id
           WHERE a.acquired_at BETWEEN ? AND ?
             AND e.timestamp>=a.acquired_at AND e.timestamp<=?
             AND e.event_type IN (
               'trial_cta_exposed','trial_cta_clicked','trial_cta_tariffs_clicked'
             )""",
        (cutoff, end, end),
    )
    for user_id, event_type, details in await cursor.fetchall():
        user_id = int(user_id)
        if user_id not in refs:
            continue
        _, source, campaign, creative, _ = refs[user_id]
        group = groups[(str(source), str(campaign), str(creative))]
        details_value = str(details or "")
        experiment_version, separator, variant = details_value.rpartition(":")
        variant_key = (
            f"{experiment_version}:{variant}" if separator and experiment_version
            else details_value or "unknown"
        )
        if event_type == "trial_cta_exposed":
            group["cta_exposed_users"].add(user_id)
            group["cta_variants"][variant_key]["exposed"].add(user_id)
        else:
            group["cta_clicked_users"].add(user_id)
            group["cta_variants"][variant_key]["clicked"].add(user_id)
            if event_type == "trial_cta_tariffs_clicked":
                group["cta_tariffs_clicked_users"].add(user_id)
                group["cta_variants"][variant_key]["tariffs_clicked"].add(user_id)
            else:
                group["cta_trial_clicked_users"].add(user_id)
                group["cta_variants"][variant_key]["trial_clicked"].add(user_id)

    spend_config = _campaign_spend_config()
    output = []
    for key, group in sorted(groups.items()):
        source, campaign, creative = key
        spend_row = next((
            item for item in spend_config
            if item["source"] == source and item["campaign"] == campaign
            and item.get("creative", "") == creative
            and any(
                int(refs[int(row[0])][4]) >= item["start_ts"]
                and int(refs[int(row[0])][4]) <= item["end_ts"]
                for row in attribution
                if (str(row[1]), str(row[2]), str(row[3])) == key
            )
        ), None)
        gross_rub = int(group["gross_full_by_currency"].get("RUB", 0))
        refund_rub = int(group["refunds_by_currency"].get("RUB", 0))
        after_recorded_refunds_rub = gross_rub - refund_rub
        payer_count = len(group["full_payers"])
        spend = int(spend_row["spend_rub"]) if spend_row else None
        spend_payers = (
            sum(
                1 for uid in group["full_payers"]
                if spend_row["start_ts"] <= int(refs[uid][4]) <= spend_row["end_ts"]
            )
            if spend_row else None
        )
        trial_count = len(group["trial_users"])
        trial_to_full_count = len(group["trial_to_full_users"])
        exposed_count = len(group["cta_exposed_users"])
        clicked_count = len(group["cta_clicked_users"])
        repeat_buyers = sum(1 for count in group["full_purchase_counts"].values() if count > 1)
        repeat_purchase_count = sum(max(0, count - 1) for count in group["full_purchase_counts"].values())
        average_ticket = {
            currency: round(
                int(group["gross_full_by_currency"][currency]) / count, 2,
            )
            for currency, count in group["full_payment_count_by_currency"].items()
            if count > 0
        }
        variant_metrics = {}
        for variant, values in group["cta_variants"].items():
            exposed = len(values["exposed"])
            clicked = len(values["clicked"])
            variant_metrics[variant] = {
                "exposed": exposed,
                "clicked": clicked,
                "trial_clicked": len(values["trial_clicked"]),
                "tariffs_clicked": len(values["tariffs_clicked"]),
                "click_rate_pct": round(100 * clicked / exposed, 1) if exposed else None,
            }
        output.append({
            "source": source,
            "campaign": campaign,
            "creative": creative,
            "registrations": int(group["registrations"]),
            "trial_users": trial_count,
            "full_payers": payer_count,
            "trial_to_full_users": trial_to_full_count,
            "trial_to_full_conversion_pct": (
                round(100 * trial_to_full_count / trial_count, 1) if trial_count else None
            ),
            "full_payment_count": int(group["full_payment_count"]),
            "repeat_buyers": repeat_buyers,
            "repeat_purchase_count": repeat_purchase_count,
            "average_full_ticket_by_currency": average_ticket,
            "cta_exposed_users": exposed_count,
            "cta_clicked_users": clicked_count,
            "cta_trial_clicked_users": len(group["cta_trial_clicked_users"]),
            "cta_tariffs_clicked_users": len(group["cta_tariffs_clicked_users"]),
            "cta_click_rate_pct": round(100 * clicked_count / exposed_count, 1) if exposed_count else None,
            "cta_variants": variant_metrics,
            "gross_full_by_currency": dict(group["gross_full_by_currency"]),
            "gross_trial_by_currency": dict(group["gross_trial_by_currency"]),
            "refunds_by_currency": dict(group["refunds_by_currency"]),
            "full_rub_after_recorded_refunds": after_recorded_refunds_rub,
            "spend_rub": spend,
            "full_payers_in_spend_window": spend_payers,
            "cac_rub": round(spend / spend_payers, 2) if spend is not None and spend_payers else None,
            "observed_roas_multiple": (
                round(after_recorded_refunds_rub / spend, 3) if spend else None
            ),
            "observed_rub_after_recorded_refunds_per_payer": (
                round(after_recorded_refunds_rub / payer_count, 2) if payer_count else None
            ),
            "realized_ltv_rub_to_date_per_full_payer": (
                round(after_recorded_refunds_rub / payer_count, 2) if payer_count else None
            ),
            "ltv_status": "observed_to_date_not_forecast",
            "spend_configured": spend_row is not None,
        })
    return {"days": int(days), "by_campaign": output}
