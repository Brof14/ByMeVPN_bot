"""Weekly financial reporting and expense-ledger regression tests."""
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


class BusinessFinanceReportingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import database

        self.db = database
        self.original_path = database.DB_FILE
        await database.close_db()
        self.original_pool = database._db_pool
        self.temp = tempfile.TemporaryDirectory()
        database.DB_FILE = str(Path(self.temp.name) / "finance.sqlite3")
        database._db_pool = None
        await database.init_db()

    async def asyncTearDown(self):
        await self.db.close_db()
        self.db.DB_FILE = self.original_path
        self.db._db_pool = self.original_pool
        self.temp.cleanup()

    async def test_expense_ledger_crud_and_category_totals(self):
        now = 1_798_000_000
        vps_id = await self.db.add_business_expense(
            500, "vps", "VPS · December", 7001, occurred_at=now,
        )
        marketing_id = await self.db.add_business_expense(
            120, "marketing", "Telegram placement", 7001, occurred_at=now + 10,
        )
        old_id = await self.db.add_business_expense(
            900, "vps", "Outside selected period", 7001, occurred_at=now - 100,
        )

        totals = await self.db.get_business_expense_totals(now, now + 60)
        self.assertEqual(totals["vps"], 500)
        self.assertEqual(totals["marketing"], 120)
        self.assertEqual(totals["total"], 620)

        vps = await self.db.get_business_expenses(
            now - 1, now + 60, category="vps", limit=10,
        )
        self.assertEqual([item["id"] for item in vps], [vps_id])
        self.assertEqual(vps[0]["description"], "VPS · December")

        self.assertTrue(await self.db.delete_business_expense(marketing_id))
        self.assertFalse(await self.db.delete_business_expense(marketing_id))
        self.assertTrue(await self.db.delete_business_expense(old_id))

        after_delete = await self.db.get_business_expense_totals(now, now + 60)
        self.assertEqual(after_delete["total"], 500)

    async def test_expense_ledger_rejects_invalid_entries(self):
        for amount, category, description, admin in (
            (0, "vps", "Server", 7001),
            (-1, "vps", "Server", 7001),
            (100, "unknown", "Server", 7001),
            (100, "vps", "   ", 7001),
            (100, "vps", "Server", 0),
        ):
            with self.subTest(amount=amount, category=category):
                with self.assertRaises(ValueError):
                    await self.db.add_business_expense(
                        amount, category, description, admin,
                    )

    async def test_weekly_report_separates_currency_providers_tariffs_and_devices(self):
        from business_metrics import (
            MOSCOW_TZ,
            format_weekly_finance_report,
            previous_completed_week_bounds,
            weekly_finance_overview,
        )

        report_now = datetime(2026, 12, 30, 12, 0, tzinfo=MOSCOW_TZ)
        start, end = previous_completed_week_bounds(report_now)
        self.assertEqual(end - start, 7 * 86400)
        self.assertEqual(datetime.fromtimestamp(start, MOSCOW_TZ).weekday(), 0)
        self.assertEqual(datetime.fromtimestamp(end, MOSCOW_TZ).weekday(), 0)

        await self.db.ensure_user(71001)
        await self.db.ensure_user(71002)
        db = await self.db.get_db()
        await db.execute(
            "UPDATE users SET created=? WHERE user_id=?",
            (start - 86400, 71001),
        )
        await db.execute(
            "UPDATE users SET created=? WHERE user_id=?",
            (start + 86400, 71002),
        )
        await db.commit()

        payments = (
            (71001, 119, "RUB", "yookassa", 30, "1 месяц", 2, "finance-yookassa"),
            (71002, 100, "XTR", "stars", 30, "1 месяц", 5, "finance-stars"),
            (71002, 10, "RUB", "yookassa", 7, "Пробный доступ", 2, "finance-trial"),
        )
        for user_id, amount, currency, method, days, tariff, devices, payment_id in payments:
            await self.db.record_payment_idempotent(
                user_id=user_id,
                amount=amount,
                currency=currency,
                method=method,
                days=days,
                payload=payment_id,
                status="success",
                tariff=tariff,
                devices=devices,
                provider=method,
                provider_payment_id=payment_id,
            )
        await db.execute(
            "UPDATE payments SET created=? WHERE provider_payment_id IN "
            "('finance-yookassa','finance-stars','finance-trial')",
            (start + 2 * 86400,),
        )
        await self.db.add_refund(
            user_id=71001, amount=20, currency="RUB", method="yookassa",
            reason="partial refund", original_payload="finance-yookassa",
            refunded_by=7001,
        )
        await db.execute(
            "UPDATE refunds SET created=? WHERE original_payload='finance-yookassa'",
            (start + 3 * 86400,),
        )
        await db.execute(
            """INSERT INTO device_upgrade_orders(
                id,user_id,key_id,old_devices,new_devices,key_expiry,amount_stars,
                provider,provider_payment_id,status,charge_id,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "finance-upgrade-1", 71001, 1, 2, 5, end + 30 * 86400,
                50, "yookassa", "finance-device-upgrade", "fulfilled",
                "finance-upgrade-charge", start + 4 * 86400,
            ),
        )
        await db.commit()

        await self.db.add_business_expense(
            500, "vps", "December VPS invoice", 7001,
            occurred_at=start + 2 * 86400,
        )
        await self.db.add_business_expense(
            100, "marketing", "Channel placement", 7001,
            occurred_at=start + 2 * 86400,
        )

        data = await weekly_finance_overview(start, end)
        self.assertEqual(data["payments_by_currency"]["RUB"], {"count": 2, "gross": 129})
        self.assertEqual(data["payments_by_currency"]["XTR"], {"count": 1, "gross": 100})
        self.assertEqual(data["paid_trials"]["RUB"], {"count": 1, "gross": 10})
        self.assertEqual(data["expenses"]["vps"], 500)
        self.assertEqual(data["expenses"]["marketing"], 100)
        self.assertEqual(data["refunds_rub"], 20)
        self.assertEqual(data["net_profit_rub"], -491)
        self.assertEqual(data["device_upgrades"]["count"], 1)
        self.assertEqual(data["device_upgrades"]["added_slots"], 3)
        self.assertEqual(data["subscription_device_slots_sold"], 7)
        self.assertEqual(data["users"]["new"], 1)
        self.assertEqual(data["users"]["previous_new"], 0)
        self.assertEqual(data["users"]["registration_to_paid_pct"], 100.0)
        self.assertEqual(
            {item["provider"] for item in data["providers"]},
            {"yookassa", "stars"},
        )

        text = format_weekly_finance_report(data)
        self.assertIn("ЮKassa", text)
        self.assertIn("Telegram Stars", text)
        self.assertIn("December VPS invoice", text) is False
        self.assertIn("Расчётная прибыль", text)
        self.assertIn("XTR", text)
        self.assertNotIn("\\\\n", text)

    async def test_weekly_report_delivery_claim_is_idempotent_and_retryable(self):
        week_start = 1_798_000_000
        admin_id = 7001
        self.assertTrue(await self.db.claim_finance_report_delivery(
            week_start, admin_id, now=2_000,
        ))
        self.assertFalse(await self.db.claim_finance_report_delivery(
            week_start, admin_id, now=2_010,
        ))
        await self.db.finish_finance_report_delivery(
            week_start, admin_id, success=False, now=2_020,
        )
        self.assertTrue(await self.db.claim_finance_report_delivery(
            week_start, admin_id, now=2_030,
        ))
        await self.db.finish_finance_report_delivery(
            week_start, admin_id, success=True, now=2_040,
        )
        self.assertFalse(await self.db.claim_finance_report_delivery(
            week_start, admin_id, now=2_050,
        ))


if __name__ == "__main__":
    unittest.main()
