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
    """Return acquisition cohorts, actual RUB CAC where spend is assigned, and observed payer revenue."""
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
        uid, source, campaign, creative, acquired_at = int(row[0]), str(row[1]), str(row[2]), str(row[3]), int(row[4])
        key = (source, campaign, creative)
        group = groups.setdefault(key, {
            "source": source, "campaign": campaign, "creative": creative,
            "registrations": 0, "trial_users": set(), "full_payers": set(),
            "gross_full_by_currency": defaultdict(int),
            "gross_trial_by_currency": defaultdict(int),
            "refunds_by_currency": defaultdict(int),
            "net_full_rub": 0,
        })
        group["registrations"] += 1

    for row in payment_rows:
        _payment_id, user_id, amount, currency, created, payload, provider_payment_id, days_paid = row
        user_id, amount, created, days_paid = int(user_id), int(amount), int(created), int(days_paid)
        if user_id not in refs or created < int(refs[user_id][4]):
            continue
        _, source, campaign, creative, _acquired_at = refs[user_id]
        group = groups[(str(source), str(campaign), str(creative))]
        currency = str(currency)
        ref = str(provider_payment_id or payload or "")
        if days_paid == 7 and amount == 10:
            group["trial_users"].add(user_id)
            group["gross_trial_by_currency"][currency] += amount
        elif days_paid > 7:
            group["full_payers"].add(user_id)
            group["gross_full_by_currency"][currency] += amount
            refunded = refunds_by_ref.get(ref, {}).get(currency, 0)
            group["refunds_by_currency"][currency] += refunded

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
        net_rub = gross_rub - refund_rub
        payer_count = len(group["full_payers"])
        spend = int(spend_row["spend_rub"]) if spend_row else None
        spend_payers = (
            sum(
                1 for uid in group["full_payers"]
                if spend_row["start_ts"] <= int(refs[uid][4]) <= spend_row["end_ts"]
            )
            if spend_row else None
        )
        output.append({
            "source": source,
            "campaign": campaign,
            "creative": creative,
            "registrations": int(group["registrations"]),
            "trial_users": len(group["trial_users"]),
            "full_payers": payer_count,
            "gross_full_by_currency": dict(group["gross_full_by_currency"]),
            "gross_trial_by_currency": dict(group["gross_trial_by_currency"]),
            "refunds_by_currency": dict(group["refunds_by_currency"]),
            "full_rub_after_recorded_refunds": net_rub,
            "spend_rub": spend,
            "full_payers_in_spend_window": spend_payers,
            "cac_rub": round(spend / spend_payers, 2) if spend is not None and spend_payers else None,
            "observed_rub_after_recorded_refunds_per_payer": round(net_rub / payer_count, 2) if payer_count else None,
            "spend_configured": spend_row is not None,
        })
    return {"days": int(days), "by_campaign": output}
