"""Deterministic CTA assignment and measurable experiment outcomes."""
import tempfile
import unittest
from pathlib import Path


class TrialCtaExperimentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import database
        self.db = database
        self.old_path, self.old_pool = database.DB_FILE, database._db_pool
        self.tmp = tempfile.TemporaryDirectory()
        database.DB_FILE = str(Path(self.tmp.name) / "trial-cta.sqlite3")
        database._db_pool = None
        await database.init_db()
        await database.ensure_user(811)

    async def asyncTearDown(self):
        await self.db.close_db()
        self.db.DB_FILE, self.db._db_pool = self.old_path, self.old_pool
        self.tmp.cleanup()

    async def test_outcomes_after_snapshot_end_are_not_counted(self):
        import time
        from growth_experiments import (
            trial_cta_assignment,
            record_trial_cta_exposure,
            record_trial_cta_click,
            trial_cta_experiment_snapshot,
        )
        await self.db.ensure_user(812)
        variant = trial_cta_assignment(812)
        await record_trial_cta_exposure(812)
        await record_trial_cta_click(812)
        await self.db.log_analytics_event_once(812, "paid_trial_activated", details="future-trial")
        await self.db.record_payment_idempotent(
            user_id=812, amount=119, currency="RUB", method="yookassa",
            days=30, payload="future-full", status="success",
            tariff="1 month", devices=2, provider="yookassa",
            provider_payment_id="future-full",
        )
        end = int(time.time()) + 5
        future = end + 3600
        db = await self.db.get_db()
        await db.execute(
            """UPDATE analytics_events SET timestamp=?
               WHERE user_id=? AND event_type IN ('trial_cta_clicked','paid_trial_activated')""",
            (future, 812),
        )
        await db.execute(
            "UPDATE payments SET created=? WHERE provider_payment_id='future-full'",
            (future,),
        )
        await db.commit()
        snapshot = await trial_cta_experiment_snapshot(days=30, now=end)
        row = snapshot["variants"][variant]
        self.assertEqual(row["exposed"], 1)
        self.assertEqual(row["clicked"], 0)
        self.assertEqual(row["paid_trial_activated"], 0)
        self.assertEqual(row["full_payers"], 0)

    async def test_assignment_is_stable_and_tracks_full_payment_separately(self):
        from growth_experiments import (
            trial_cta_assignment,
            record_trial_cta_exposure,
            record_trial_cta_click,
            trial_cta_experiment_snapshot,
        )
        variant = trial_cta_assignment(811)
        self.assertEqual(trial_cta_assignment(811), variant)
        exposure = await record_trial_cta_exposure(811)
        self.assertEqual(exposure["variant"], variant)
        self.assertTrue(exposure["label"])
        self.assertNotIn("БС", exposure["label"])
        self.assertTrue(await record_trial_cta_click(811))
        self.assertFalse(await record_trial_cta_click(811))
        await self.db.log_analytics_event_once(811, "paid_trial_activated", details="trial-811")
        await self.db.record_payment_idempotent(
            user_id=811, amount=119, currency="RUB", method="yookassa",
            days=30, payload="full-811", status="success",
            tariff="1 month", devices=2, provider="yookassa",
            provider_payment_id="full-811",
        )
        snapshot = await trial_cta_experiment_snapshot(days=30)
        row = snapshot["variants"][variant]
        self.assertEqual(row["exposed"], 1)
        self.assertEqual(row["clicked"], 1)
        self.assertEqual(row["paid_trial_activated"], 1)
        self.assertEqual(row["full_payers"], 1)


    async def test_route_experiment_uses_distinct_primary_actions_and_click_events(self):
        import os
        from unittest.mock import patch
        from growth_experiments import (
            record_trial_cta_exposure,
            record_trial_cta_click,
            trial_cta_experiment_snapshot,
        )
        with patch.dict(os.environ, {"BYMEVPN_TRIAL_CTA_EXPERIMENT": "route"}):
            # Find a stable B assignment without assuming a specific Telegram ID.
            user_id = next(uid for uid in range(90_000, 90_200)
                           if __import__("growth_experiments").trial_cta_assignment(uid) == "B")
            await self.db.ensure_user(user_id)
            exposure = await record_trial_cta_exposure(user_id)
            self.assertEqual(exposure["experiment"], "trial_cta_route_v1")
            self.assertEqual(exposure["action"], "buy_vpn")
            self.assertEqual(exposure["label"], "Выбрать подписку")
            from keyboards import main_menu_new_user
            keyboard = main_menu_new_user(
                trial_button_label=exposure["label"],
                trial_button_action=exposure["action"],
            )
            buttons = [
                button for row in keyboard.inline_keyboard for button in row
            ]
            self.assertEqual(buttons[0].text, "Выбрать подписку")
            self.assertEqual(buttons[0].callback_data, "buy_vpn")
            self.assertFalse(any(button.callback_data == "paid_trial" for button in buttons))
            self.assertFalse(await record_trial_cta_click(user_id, target="trial"))
            self.assertTrue(await record_trial_cta_click(user_id, target="tariffs"))
            snapshot = await trial_cta_experiment_snapshot(days=30)
        row = snapshot["variants"]["B"]
        self.assertEqual(snapshot["mode"], "route")
        self.assertEqual(row["exposed"], 1)
        self.assertEqual(row["clicked"], 1)
        self.assertEqual(row["trial_cta_clicked"], 0)
        self.assertEqual(row["tariffs_clicked"], 1)


    async def test_benefit_experiment_changes_only_offer_framing(self):
        import os
        from unittest.mock import patch
        from growth_experiments import record_trial_cta_exposure
        await self.db.ensure_user(813)
        with patch.dict(os.environ, {"BYMEVPN_TRIAL_CTA_EXPERIMENT": "benefit"}):
            exposure = await record_trial_cta_exposure(813)
        self.assertEqual(exposure["experiment"], "trial_cta_benefit_v1")
        self.assertEqual(exposure["mode"], "benefit")
        self.assertEqual(exposure["action"], "paid_trial")
        self.assertIn("3 ГБ", exposure["offer_copy"])
        self.assertTrue(exposure["label"])


    async def test_experiment_versions_have_independent_exposure_and_click_deduplication(self):
        import os
        from unittest.mock import patch
        from growth_experiments import record_trial_cta_exposure, record_trial_cta_click
        user_id = 814
        await self.db.ensure_user(user_id)
        with patch.dict(os.environ, {"BYMEVPN_TRIAL_CTA_EXPERIMENT": "label"}):
            first = await record_trial_cta_exposure(user_id)
            self.assertTrue(await record_trial_cta_click(user_id))
            self.assertFalse(await record_trial_cta_click(user_id))
        with patch.dict(os.environ, {"BYMEVPN_TRIAL_CTA_EXPERIMENT": "benefit"}):
            second = await record_trial_cta_exposure(user_id)
            self.assertTrue(await record_trial_cta_click(user_id))
            self.assertFalse(await record_trial_cta_click(user_id))
        self.assertNotEqual(first["experiment"], second["experiment"])
        db = await self.db.get_db()
        rows = await (await db.execute(
            """SELECT event_type,details FROM analytics_events
               WHERE user_id=? AND event_type IN ('trial_cta_exposed','trial_cta_clicked')
               ORDER BY event_type,details""",
            (user_id,),
        )).fetchall()
        self.assertEqual(len(rows), 4)
        self.assertEqual(
            {details for event, details in rows if event == "trial_cta_exposed"},
            {f"{first['experiment']}:{first['variant']}", f"{second['experiment']}:{second['variant']}"},
        )
        self.assertEqual(
            {details for event, details in rows if event == "trial_cta_clicked"},
            {f"{first['experiment']}:{first['variant']}", f"{second['experiment']}:{second['variant']}"},
        )


if __name__ == "__main__":
    unittest.main()
