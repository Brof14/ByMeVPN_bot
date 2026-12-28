"""SQLite tests for shared, two-phase trial claims."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiosqlite
import database


class TrialClaimReservationTests(unittest.TestCase):
    def test_mobile_and_bot_share_one_atomic_reservation_and_commit_only_after_confirmation(self):
        async def run():
            with tempfile.TemporaryDirectory() as temp:
                db_path = Path(temp) / "trial.sqlite3"
                db = await aiosqlite.connect(db_path)
                db_file_patch = patch.object(database, "DB_FILE", str(db_path))
                db_file_patch.start()
                try:
                    await db.execute(
                        "CREATE TABLE users(user_id INTEGER PRIMARY KEY, trial_used INTEGER NOT NULL DEFAULT 0)"
                    )
                    await db.commit()
                    await database.ensure_trial_claim_reservation_schema(db)
                    await database.ensure_trial_claim_reservation_schema(db)
                    with patch.object(database, "get_db", new=AsyncMock(return_value=db)):
                        claims = await asyncio.gather(
                            database.reserve_trial_claim(42),
                            database.reserve_trial_claim(42),
                        )
                        claim = next((value for value in claims if value), None)
                        self.assertIsNotNone(claim)
                        self.assertEqual(sum(value is not None for value in claims), 1)
                        self.assertFalse(await database.has_trial_used(42))
                        self.assertTrue(await database.has_trial_claim_reservation(42))
                        self.assertFalse(await database.complete_trial_claim(42, "wrong-claim"))
                        self.assertFalse(await database.has_trial_used(42))
                        self.assertTrue(await database.complete_trial_claim(42, claim))
                        self.assertTrue(await database.has_trial_used(42))
                        self.assertFalse(await database.has_trial_claim_reservation(42))
                        self.assertIsNone(await database.reserve_trial_claim(42))
                    integrity = await (await db.execute("PRAGMA integrity_check")).fetchone()
                    self.assertEqual(integrity[0], "ok")
                finally:
                    await db.close()
                    db_file_patch.stop()

        asyncio.run(run())


    def test_trial_claim_supports_multiple_provider_links_and_one_fulfillment(self):
        async def run():
            with tempfile.TemporaryDirectory() as temp:
                db_path = Path(temp) / "trial-checkout.sqlite3"
                db = await aiosqlite.connect(db_path)
                db_file_patch = patch.object(database, "DB_FILE", str(db_path))
                db_file_patch.start()
                try:
                    await db.execute(
                        "CREATE TABLE users(user_id INTEGER PRIMARY KEY, trial_used INTEGER NOT NULL DEFAULT 0)"
                    )
                    await db.commit()
                    await database.ensure_trial_claim_reservation_schema(db)
                    with patch.object(database, "get_db", new=AsyncMock(return_value=db)):
                        claim_id = await database.reserve_trial_claim(88)
                        self.assertIsNotNone(claim_id)

                        created = {}
                        for provider in ("yookassa", "stars", "cryptobot"):
                            created[provider] = await database.begin_trial_claim_checkout(
                                88, claim_id, provider,
                            )
                            self.assertTrue(created[provider]["newly_created"])
                            self.assertEqual(created[provider]["provider"], provider)

                        reused = await database.begin_trial_claim_checkout(88, claim_id, "stars")
                        self.assertFalse(reused["newly_created"])
                        self.assertEqual(reused["provider"], "stars")
                        self.assertEqual(reused["status"], "creating")

                        for provider in ("yookassa", "stars", "cryptobot"):
                            invoice_id = f"{provider}-invoice"
                            self.assertTrue(await database.finish_trial_claim_checkout(
                                88, claim_id, provider,
                                f"https://pay.example/{provider}",
                                provider_payment_id=invoice_id,
                                auto_renew=(provider == "yookassa"),
                            ))

                        checkouts = await database.get_trial_claim_checkouts(88, claim_id)
                        self.assertEqual({row["provider"] for row in checkouts}, {
                            "yookassa", "stars", "cryptobot",
                        })
                        for provider in ("yookassa", "stars", "cryptobot"):
                            checkout = await database.get_trial_claim_checkout(
                                88, claim_id, provider=provider,
                            )
                            self.assertEqual(checkout["provider_payment_id"], f"{provider}-invoice")
                            self.assertEqual(checkout["status"], "ready")

                        self.assertTrue(await database.claim_trial_claim_fulfillment(
                            88, claim_id, "stars", "stars-invoice",
                        ))
                        self.assertTrue(await database.claim_trial_claim_fulfillment(
                            88, claim_id, "stars", "stars-invoice",
                        ))
                        self.assertFalse(await database.claim_trial_claim_fulfillment(
                            88, claim_id, "cryptobot", "cryptobot-invoice",
                        ))
                        self.assertTrue(await database.complete_trial_claim(88, claim_id))
                        self.assertIsNone(await database.get_trial_claim_checkout(88, claim_id))
                        self.assertEqual(await database.get_trial_claim_checkouts(88, claim_id), [])

                    integrity = await (await db.execute("PRAGMA integrity_check")).fetchone()
                    self.assertEqual(integrity[0], "ok")
                finally:
                    await db.close()
                    db_file_patch.stop()

        asyncio.run(run())


    def test_legacy_single_provider_checkout_is_migrated_into_provider_table(self):
        async def run():
            with tempfile.TemporaryDirectory() as temp:
                db_path = Path(temp) / "trial-legacy.sqlite3"
                db = await aiosqlite.connect(db_path)
                db_file_patch = patch.object(database, "DB_FILE", str(db_path))
                db_file_patch.start()
                try:
                    await db.execute(
                        "CREATE TABLE users(user_id INTEGER PRIMARY KEY, trial_used INTEGER NOT NULL DEFAULT 0)"
                    )
                    await db.commit()
                    await database.ensure_trial_claim_reservation_schema(db)
                    await db.execute(
                        "INSERT INTO trial_claim_reservations(user_id,claim_id,created_at) VALUES(88,'legacy-claim',1)"
                    )
                    await db.execute(
                        "INSERT INTO trial_claim_checkouts "
                        "(claim_id,user_id,provider,status,payment_url,provider_payment_id,auto_renew,created_at) "
                        "VALUES('legacy-claim',88,'yookassa','ready','https://pay.example/legacy','legacy-invoice',1,2)"
                    )
                    await db.commit()
                    await database.ensure_trial_claim_reservation_schema(db)
                    with patch.object(database, "get_db", new=AsyncMock(return_value=db)):
                        checkout = await database.get_trial_claim_checkout(
                            88, "legacy-claim", provider="yookassa",
                        )
                    self.assertEqual(checkout["payment_url"], "https://pay.example/legacy")
                    self.assertEqual(checkout["provider_payment_id"], "legacy-invoice")
                finally:
                    await db.close()
                    db_file_patch.stop()

        asyncio.run(run())

    def test_only_explicit_release_makes_an_unspent_reservation_retryable(self):
        async def run():
            with tempfile.TemporaryDirectory() as temp:
                db_path = Path(temp) / "trial.sqlite3"
                db = await aiosqlite.connect(db_path)
                db_file_patch = patch.object(database, "DB_FILE", str(db_path))
                db_file_patch.start()
                try:
                    await db.execute(
                        "CREATE TABLE users(user_id INTEGER PRIMARY KEY, trial_used INTEGER NOT NULL DEFAULT 0)"
                    )
                    await db.commit()
                    await database.ensure_trial_claim_reservation_schema(db)
                    with patch.object(database, "get_db", new=AsyncMock(return_value=db)):
                        first = await database.reserve_trial_claim(77)
                        self.assertIsNotNone(first)
                        self.assertIsNone(await database.reserve_trial_claim(77))
                        self.assertFalse(await database.has_trial_used(77))
                        self.assertTrue(await database.release_trial_claim(77, first))
                        second = await database.reserve_trial_claim(77)
                        self.assertIsNotNone(second)
                        self.assertFalse(await database.has_trial_used(77))
                finally:
                    await db.close()
                    db_file_patch.stop()

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
