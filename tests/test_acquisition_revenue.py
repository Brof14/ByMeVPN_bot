"""Marketing report keeps currencies separate and avoids synthetic profit."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import database
from acquisition_revenue import source_revenue_snapshot
from acquisition_analytics import record_user_attribution, campaign_economics_snapshot


class SourceRevenueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = database.DB_FILE
        await database.close_db()
        database.DB_FILE = os.path.join(self.tmp.name, "source.db")
        await database.init_db()
        await database.ensure_user(10012)
        await database.ensure_user(10013)

    async def asyncTearDown(self):
        await database.close_db()
        database.DB_FILE = self.old
        self.tmp.cleanup()

    async def test_campaign_cac_uses_only_explicit_spend_and_full_payers(self):
        await database.ensure_user(10014)
        now = int(time.time())
        await record_user_attribution(
            10014, "tiktok", "launch01", "video03", acquired_at=now - 60,
        )
        await database.record_payment_idempotent(
            user_id=10014, amount=10, currency="RUB", method="yookassa",
            days=7, payload="campaign-trial", status="success",
            tariff="Пробный доступ · 7 дней", devices=2, provider="yookassa",
            provider_payment_id="campaign-trial",
        )
        await database.record_payment_idempotent(
            user_id=10014, amount=119, currency="RUB", method="yookassa",
            days=30, payload="campaign-full-1", status="success",
            tariff="1 month", devices=2, provider="yookassa",
            provider_payment_id="campaign-full-1",
        )
        await database.record_payment_idempotent(
            user_id=10014, amount=89, currency="RUB", method="yookassa",
            days=90, payload="campaign-full-2", status="success",
            tariff="3 months", devices=2, provider="yookassa",
            provider_payment_id="campaign-full-2",
        )
        await database.log_analytics_event_once(
            10014, "trial_cta_exposed", details="trial_cta_v1:A",
        )
        await database.log_analytics_event_once(
            10014, "trial_cta_clicked", details="trial_cta_v1:A",
        )
        spend = json.dumps([{
            "source": "tiktok", "campaign": "launch01", "creative": "video03",
            "start_ts": now - 3600, "end_ts": now + 3600,
            "spend_rub": 1000,
        }])
        with patch.dict(os.environ, {"BYMEVPN_CAMPAIGN_SPEND_JSON": spend}):
            report = await campaign_economics_snapshot(days=30, now=int(time.time()) + 60)
        row = next(item for item in report["by_campaign"] if item["campaign"] == "launch01")
        self.assertEqual(row["registrations"], 1)
        self.assertEqual(row["full_payers"], 1)
        self.assertEqual(row["gross_full_by_currency"], {"RUB": 208})
        self.assertEqual(row["gross_trial_by_currency"], {"RUB": 10})
        self.assertEqual(row["trial_to_full_users"], 1)
        self.assertEqual(row["trial_to_full_conversion_pct"], 100.0)
        self.assertEqual(row["full_payment_count"], 2)
        self.assertEqual(row["repeat_buyers"], 1)
        self.assertEqual(row["repeat_purchase_count"], 1)
        self.assertEqual(row["average_full_ticket_by_currency"], {"RUB": 104.0})
        self.assertEqual(row["cta_exposed_users"], 1)
        self.assertEqual(row["cta_clicked_users"], 1)
        self.assertEqual(row["cta_variants"]["trial_cta_v1:A"]["click_rate_pct"], 100.0)
        self.assertEqual(row["full_payers_in_spend_window"], 1)
        self.assertEqual(row["cac_rub"], 1000.0)
        self.assertEqual(row["observed_roas_multiple"], 0.208)
        self.assertEqual(row["observed_rub_after_recorded_refunds_per_payer"], 208.0)
        self.assertEqual(row["realized_ltv_rub_to_date_per_full_payer"], 208.0)
        self.assertEqual(row["ltv_status"], "observed_to_date_not_forecast")

    async def test_campaign_cohort_exceeding_sqlite_parameter_limit(self):
        from acquisition_analytics import ensure_attribution_schema

        now = int(time.time())
        await ensure_attribution_schema()
        db = await database.get_db()
        rows = [
            (20_000 + i, "tiktok", "bulk01", "batch01", now - 60)
            for i in range(1_100)
        ]
        await db.executemany(
            """INSERT INTO user_acquisition_attribution
               (user_id,source,campaign,creative,acquired_at) VALUES(?,?,?,?,?)""",
            rows,
        )
        await db.commit()
        snapshot = await campaign_economics_snapshot(days=30, now=now)
        row = next(item for item in snapshot["by_campaign"] if item["campaign"] == "bulk01")
        self.assertEqual(row["registrations"], 1_100)
        self.assertEqual(row["full_payers"], 0)

    async def test_api_account_payment_is_not_attributed_to_telegram_source(self):
        await database.ensure_user(10016)
        await database.set_user_source(10016, "android_api")
        await database.record_payment_idempotent(
            user_id=10016, amount=119, currency="RUB", method="yookassa",
            days=30, payload="api-full", status="success", tariff="basic",
            devices=2, provider="yookassa", provider_payment_id="api-full",
        )
        report = await source_revenue_snapshot()
        self.assertNotIn("android_api", report["by_source"])

    async def test_rub_and_stars_are_never_combined(self):
        await database.set_user_source(10012, "telegram_ad_001")
        await database.set_user_source(10013, "telegram_ad_001")
        await database.log_analytics_event(10012, "bot_started", source="telegram_ad_001")
        await database.log_analytics_event(10013, "bot_started", source="telegram_ad_001")
        await database.record_payment_idempotent(
            user_id=10012, amount=200, currency="RUB", method="test",
            days=30, payload="rub-1", status="success", tariff="basic",
            devices=2, provider="test", provider_payment_id="rub-1",
        )
        await database.record_payment_idempotent(
            user_id=10013, amount=150, currency="XTR", method="stars",
            days=30, payload="xtr-1", status="success", tariff="basic",
            devices=2, provider="stars", provider_payment_id="xtr-1",
        )
        report = await source_revenue_snapshot()
        cohort = report["by_source"]["telegram_ad_001"]
        self.assertEqual(cohort["gross_by_currency"], {"RUB": 200, "XTR": 150})
        self.assertNotIn("profit", cohort)
        self.assertNotIn("net_revenue", cohort)


class AcquisitionAttributionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.old_path = database.DB_FILE
        await database.close_db()
        self.old_pool = database._db_pool
        self.tmp = tempfile.TemporaryDirectory()
        database.DB_FILE = str(Path(self.tmp.name) / "acquisition-attribution.sqlite3")
        database._db_pool = None
        await database.init_db()
        await database.ensure_user(10015)

    async def asyncTearDown(self):
        await database.close_db()
        database.DB_FILE, database._db_pool = self.old_path, self.old_pool
        self.tmp.cleanup()

    async def test_source_campaign_creative_are_validated_and_first_touch_is_immutable(self):
        from acquisition_analytics import parse_start_source_parameter, record_user_attribution

        parsed = parse_start_source_parameter("src_tiktok_launch01_video03")
        self.assertEqual(parsed, {
            "source": "tiktok", "campaign": "launch01", "creative": "video03",
        })
        self.assertEqual(
            parse_start_source_parameter("src_Instagram_launch01_video03")["source"],
            "instagram",
        )
        self.assertTrue(await record_user_attribution(
            10015, "tiktok", "launch01", "video03",
        ))
        self.assertFalse(await record_user_attribution(
            10015, "instagram", "campaign02", "reel02",
        ))
        db = await database.get_db()
        row = await (await db.execute(
            "SELECT source,campaign,creative FROM user_acquisition_attribution WHERE user_id=?",
            (10015,),
        )).fetchone()
        self.assertEqual(tuple(row), ("tiktok", "launch01", "video03"))


if __name__ == "__main__":
    unittest.main()
