"""Regression coverage for paid white-list data packages and their ledger flow."""
import os
import secrets
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("DB_FILE", "/tmp/test_whitelist_packages_import.db")
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))

import database
import keyboards
import whitelist_packages
from constants import WHITELIST_PACKAGES, WHITELIST_BONUS_GB_BY_DAYS


def _button_callbacks(markup):
    return {
        button.callback_data
        for row in markup.inline_keyboard
        for button in row
        if button.callback_data
    }


def _button_urls(markup):
    return {
        button.url
        for row in markup.inline_keyboard
        for button in row
        if button.url
    }


def _whitelist_payment(payment_id="wl_pay_1", user_id=777, gb=10, amount=39, **overrides):
    metadata = {
        "purpose": "whitelist_package",
        "user_id": str(user_id),
        "package_gb": str(gb),
        "amount_rub": str(amount),
        "days": "0",
        "devices": "2",
        "months": "1",
    }
    metadata.update(overrides)
    return {
        "id": payment_id,
        "status": "succeeded",
        "amount": {"value": f"{amount}.00", "currency": "RUB"},
        "metadata": metadata,
    }


class WhitelistCatalogAndGatingTests(unittest.TestCase):
    def test_prices_and_keyboards_are_consistent(self):
        self.assertEqual(
            WHITELIST_PACKAGES,
            {10: 39, 20: 69, 50: 139, 100: 249},
        )
        self.assertEqual(whitelist_packages.PACKAGE_PRICES_RUB, WHITELIST_PACKAGES)
        markup = keyboards.whitelist_plans_kb()
        labels = [button.text for row in markup.inline_keyboard for button in row]
        self.assertEqual(
            labels[:4],
            ["10 ГБ · 39 ₽", "20 ГБ · 69 ₽", "50 ГБ · 139 ₽", "100 ГБ · 249 ₽"],
        )
        self.assertEqual(
            [button.callback_data for row in markup.inline_keyboard[:4] for button in row],
            ["whitelist_buy:10", "whitelist_buy:20", "whitelist_buy:50", "whitelist_buy:100"],
        )

    def test_whitelist_is_only_exposed_from_tariffs_not_main_menus(self):
        main_menus = [
            keyboards.main_menu_new_user(),
            keyboards.main_menu_with_keys(),
            keyboards.main_menu_expired(key_ids=[]),
            keyboards.authorized_user_menu(),
        ]
        for markup in main_menus:
            self.assertNotIn("whitelist_shop", _button_callbacks(markup))
        self.assertIn("whitelist_shop", _button_callbacks(keyboards.tariff_selection_kb()))


class WhitelistHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        await database.close_db()
        self.old_db_file = database.DB_FILE
        database.DB_FILE = str(Path(self.tmp.name) / "whitelist_handlers.db")
        database._db_pool = None
        await database.init_db()

    async def asyncTearDown(self):
        await database.close_db()
        database.DB_FILE = self.old_db_file

    async def test_current_profile_quota_accumulates_paid_topups(self):
        email = "wl_777_current_profile"
        subscription = "https://sub.example/sub/current-profile"
        self.assertTrue(await whitelist_packages.create_order("wl_topup_1", 777, 10, 39))
        self.assertTrue(await whitelist_packages.mark_fulfilled("wl_topup_1", email, subscription))
        self.assertTrue(await whitelist_packages.create_order("wl_topup_2", 777, 20, 69))
        self.assertTrue(await whitelist_packages.mark_fulfilled("wl_topup_2", email, subscription))

        self.assertEqual(await whitelist_packages.get_fulfilled_package_quota_for_profile(email), 30)
        latest = await whitelist_packages.get_latest_fulfilled_order_for_user(777)
        self.assertEqual(latest["payment_id"], "wl_topup_2")
        monitored = await whitelist_packages.get_fulfilled_orders_for_monitor()
        self.assertEqual(len(monitored), 1)
        self.assertEqual(monitored[0]["panel_email"], email)
        self.assertEqual(monitored[0]["package_gb"], 20)

    async def test_traffic_notification_threshold_is_persisted_once_per_quota(self):
        email = "wl_777_current_profile"
        self.assertTrue(await whitelist_packages.claim_traffic_notification(email, 20, 30))
        await whitelist_packages.finish_traffic_notification(email, 20, 30, "sent")
        self.assertFalse(await whitelist_packages.claim_traffic_notification(email, 20, 30))
        self.assertTrue(await whitelist_packages.claim_traffic_notification(email, 30, 30))

    async def test_quota_monitor_sends_a_renewal_action_once_for_the_current_package(self):
        import notifications

        email = "wl_777_monitor_profile"
        subscription = "https://sub.example/sub/monitor-profile"
        await whitelist_packages.create_order("wl_monitor_order", 777, 10, 39)
        await whitelist_packages.mark_fulfilled("wl_monitor_order", email, subscription)
        bot = SimpleNamespace(send_message=AsyncMock())
        traffic = {
            "limit_gb": 10,
            "used_bytes": 8 * (1024 ** 3),
            "enable": True,
        }
        with patch("xui_client.get_xui_client_traffic_by_email", new=AsyncMock(return_value=traffic)):
            self.assertEqual(await notifications._whitelist_traffic_pass(bot), 1)
            self.assertEqual(await notifications._whitelist_traffic_pass(bot), 0)

        self.assertEqual(bot.send_message.await_count, 1)
        self.assertIn("около 20%", bot.send_message.await_args.args[1])
        markup = bot.send_message.await_args.kwargs["reply_markup"]
        self.assertIn("whitelist_buy:10", _button_callbacks(markup))

    async def test_thresholds_progress_one_at_a_time_and_only_allowlist_is_disabled_at_zero(self):
        import notifications

        email = "wl_777_exhausted_profile"
        subscription = "https://sub.example/sub/exhausted-profile"
        await whitelist_packages.create_order("wl_exhausted_order", 777, 10, 39)
        await whitelist_packages.mark_fulfilled("wl_exhausted_order", email, subscription)
        bot = SimpleNamespace(send_message=AsyncMock())
        traffic = {
            "limit_gb": 10,
            "used_bytes": 7 * (1024 ** 3),
            "enable": True,
        }

        async def panel_read(_email):
            return {**traffic}

        async def panel_update(_email, *, enable=None):
            traffic["enable"] = bool(enable)
            return True

        with (
            patch("xui_client.get_xui_client_traffic_by_email", new=AsyncMock(side_effect=panel_read)),
            patch("xui_client.update_xui_client_settings", new=AsyncMock(side_effect=panel_update)) as disable,
        ):
            self.assertEqual(await notifications._whitelist_traffic_pass(bot), 1)
            traffic["used_bytes"] = int(8.5 * (1024 ** 3))
            self.assertEqual(await notifications._whitelist_traffic_pass(bot), 1)
            traffic["used_bytes"] = int(9.6 * (1024 ** 3))
            self.assertEqual(await notifications._whitelist_traffic_pass(bot), 1)
            traffic["used_bytes"] = 10 * (1024 ** 3)
            self.assertEqual(await notifications._whitelist_traffic_pass(bot), 1)
            self.assertEqual(await notifications._whitelist_traffic_pass(bot), 0)

        self.assertEqual(bot.send_message.await_count, 4)
        self.assertEqual(disable.await_count, 1)
        disable.assert_awaited_once_with(email, enable=False)
        self.assertFalse(traffic["enable"])
        self.assertEqual(
            [call.args[1].splitlines()[0] for call in bot.send_message.await_args_list],
            [
                "<b>Белые списки · осталось около 30%</b>",
                "<b>Белые списки · осталось около 15%</b>",
                "<b>Белые списки · осталось около 4%</b>",
                "<b>Пакет белых списков исчерпан</b>",
            ],
        )

    async def test_free_only_profile_is_monitored_without_an_existing_paid_renewal_size(self):
        import notifications

        bot = SimpleNamespace(send_message=AsyncMock())
        await whitelist_packages.create_free_bonus_grant(
            "wlbonus_trial_only", 777, 1, "trial", "trial-payment-777",
        )
        self.assertTrue(await whitelist_packages.claim_bonus_grant("wlbonus_trial_only"))
        await whitelist_packages.finish_bonus_grant(
            "wlbonus_trial_only", status="fulfilled",
            panel_email="wl_777_trial_only",
            subscription_url="https://sub.example/sub/trial-only",
        )
        monitored = await whitelist_packages.get_fulfilled_orders_for_monitor()
        self.assertEqual(len(monitored), 1)
        self.assertEqual(monitored[0]["panel_email"], "wl_777_trial_only")
        self.assertEqual(monitored[0]["renewal_gb"], 0)
        self.assertEqual(monitored[0]["package_gb"], 1)

        traffic = {"limit_gb": 1, "used_bytes": 0.8 * (1024 ** 3), "enable": True}
        with patch("xui_client.get_xui_client_traffic_by_email", new=AsyncMock(return_value=traffic)):
            self.assertEqual(await notifications._whitelist_traffic_pass(bot), 1)

        self.assertIn("около 20%", bot.send_message.await_args.args[1])
        button = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.callback_data, "whitelist_shop")
        self.assertEqual(button.text, "Выбрать пакет")

    async def test_first_seen_at_zero_sends_only_exhaustion_and_no_stale_warnings(self):
        import notifications

        email = "wl_777_zero_first_seen"
        await whitelist_packages.create_free_bonus_grant(
            "wlbonus_zero_first_seen", 777, 1, "trial", "trial-payment-zero",
        )
        self.assertTrue(await whitelist_packages.claim_bonus_grant("wlbonus_zero_first_seen"))
        await whitelist_packages.finish_bonus_grant(
            "wlbonus_zero_first_seen", status="fulfilled",
            panel_email=email, subscription_url="https://sub.example/sub/zero-first-seen",
        )
        bot = SimpleNamespace(send_message=AsyncMock())
        traffic = {"limit_gb": 1, "used_bytes": 1024 ** 3, "enable": True}

        async def panel_update(_email, *, enable=None):
            traffic["enable"] = bool(enable)
            return True

        with (
            patch("xui_client.get_xui_client_traffic_by_email", new=AsyncMock(return_value=traffic)),
            patch("xui_client.update_xui_client_settings", new=AsyncMock(side_effect=panel_update)) as disable,
        ):
            self.assertEqual(await notifications._whitelist_traffic_pass(bot), 1)
            self.assertEqual(await notifications._whitelist_traffic_pass(bot), 0)

        self.assertEqual(bot.send_message.await_count, 1)
        self.assertIn("Пакет белых списков исчерпан", bot.send_message.await_args.args[1])
        self.assertEqual(disable.await_count, 1)
        self.assertFalse(traffic["enable"])

    async def test_subscription_bonus_grants_are_idempotent_and_accumulate_on_one_profile(self):
        from constants import WHITELIST_BONUS_GB_BY_DAYS_AND_DEVICES

        self.assertEqual(
            WHITELIST_BONUS_GB_BY_DAYS_AND_DEVICES,
            {
                7: {2: 3},
                30: {2: 5, 5: 10, 10: 20},
                90: {2: 20, 5: 40, 10: 80},
                180: {2: 45, 5: 90, 10: 180},
                360: {2: 100, 5: 200, 10: 400},
            },
        )
        bot = SimpleNamespace(send_message=AsyncMock())
        profile = {
            "email": "wl_777_shared_profile",
            "inbound_id": 117,
            "subscription_url": "https://sub.example/sub/shared-profile",
        }
        panel_results = [
            {**profile, "data_limit_gb": 3},
            {**profile, "data_limit_gb": 23},
        ]
        with patch(
            "xui_client.create_xui_data_package",
            new=AsyncMock(side_effect=panel_results),
        ) as create:
            self.assertTrue(await whitelist_packages.grant_subscription_whitelist_bonus(
                bot, 777, days=7, method="yookassa", amount=10,
                is_paid=True, source_ref="trial-invoice-777",
            ))
            self.assertTrue(await whitelist_packages.grant_subscription_whitelist_bonus(
                bot, 777, days=30, method="cryptobot", amount=119,
                is_paid=True, source_ref="monthly-invoice-777", devices=10,
            ))
            # A duplicate payment webhook must not add another gigabyte.
            self.assertTrue(await whitelist_packages.grant_subscription_whitelist_bonus(
                bot, 777, days=7, method="yookassa", amount=10,
                is_paid=True, source_ref="trial-invoice-777",
            ))

        self.assertEqual(create.await_count, 2)
        calls = create.await_args_list
        self.assertEqual(calls[0].args[0], 777)
        self.assertEqual(calls[0].args[2], 3)
        self.assertEqual(calls[1].args[0], 777)
        self.assertEqual(calls[1].args[2], 20)
        self.assertEqual(
            await whitelist_packages.get_fulfilled_package_quota_for_profile(profile["email"]),
            23,
        )
        self.assertEqual(bot.send_message.await_count, 2)
        self.assertIn("+3 ГБ в подарок", bot.send_message.await_args_list[0].args[1])
        self.assertIn("+20 ГБ в подарок", bot.send_message.await_args_list[1].args[1])

    async def test_existing_payment_grant_keeps_its_original_amount_after_policy_change(self):
        grant_id = "wlbonus_legacy_policy_retry"
        source_ref = "yookassa:legacy-policy-retry"
        self.assertTrue(await whitelist_packages.create_free_bonus_grant(
            grant_id, 777, 25, "subscription", source_ref,
        ))
        # A retry after the allowance policy changed must preserve the amount
        # attached to the original payment, rather than strand the grant.
        self.assertTrue(await whitelist_packages.create_free_bonus_grant(
            grant_id, 777, 20, "subscription", source_ref,
        ))
        stored = await whitelist_packages.get_bonus_grant(grant_id)
        self.assertEqual(stored["bonus_gb"], 25)

    async def test_bonus_ledger_migrates_to_accept_new_device_tier_quotas(self):
        db = await database.get_db()
        await db.execute("""
            CREATE TABLE whitelist_bonus_grants (
                grant_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                bonus_gb INTEGER NOT NULL CHECK(bonus_gb IN (1,3,10,20,50)),
                source TEXT NOT NULL CHECK(source IN ('trial','subscription')),
                source_ref TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending','processing','fulfilled','reconciliation_required')),
                panel_email TEXT,
                subscription_url TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                fulfilled_at INTEGER,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_retry_at INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                notification_status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(notification_status IN ('pending','sending','sent','failed','blocked','uncertain')),
                notification_updated_at INTEGER NOT NULL DEFAULT 0,
                UNIQUE(source, source_ref)
            )
        """)
        await db.execute(
            "INSERT INTO whitelist_bonus_grants "
            "(grant_id,user_id,bonus_gb,source,source_ref,created_at,updated_at) "
            "VALUES('legacy-grant',777,3,'subscription','legacy-payment',1,1)"
        )
        await db.commit()
        self.assertTrue(await whitelist_packages.create_free_bonus_grant(
            "new-tier-grant", 777, 400, "subscription", "new-tier-payment",
        ))
        row = await (await db.execute(
            "SELECT bonus_gb FROM whitelist_bonus_grants WHERE grant_id='legacy-grant'"
        )).fetchone()
        self.assertEqual(int(row[0]), 3)
        new_row = await (await db.execute(
            "SELECT bonus_gb FROM whitelist_bonus_grants WHERE grant_id='new-tier-grant'"
        )).fetchone()
        self.assertEqual(int(new_row[0]), 400)

    async def test_scheduler_recovers_pending_bonus_notification_after_restart(self):
        grant_id = "wlbonus_notification_recovery"
        self.assertTrue(await whitelist_packages.create_free_bonus_grant(
            grant_id, 777, 3, "subscription", "yookassa:monthly-recovery",
        ))
        self.assertTrue(await whitelist_packages.claim_bonus_grant(grant_id))
        await whitelist_packages.finish_bonus_grant(
            grant_id, status="fulfilled",
            panel_email="wl_777_notification_recovery",
            subscription_url="https://sub.example/sub/notification-recovery",
        )
        due = await whitelist_packages.get_due_bonus_grants()
        self.assertEqual([item["grant_id"] for item in due], [grant_id])

        bot = SimpleNamespace(send_message=AsyncMock())
        with patch("xui_client.create_xui_data_package", new=AsyncMock()) as create:
            self.assertEqual(await whitelist_packages.retry_pending_bonus_grants(bot), 1)
        create.assert_not_awaited()
        bot.send_message.assert_awaited_once()
        self.assertIn("+3 ГБ в подарок", bot.send_message.await_args.args[1])
        self.assertEqual(
            (await whitelist_packages.get_bonus_grant(grant_id))["notification_status"],
            "sent",
        )
        self.assertEqual(await whitelist_packages.get_due_bonus_grants(), [])

    async def test_stale_sending_bonus_notification_becomes_uncertain_without_duplicate(self):
        grant_id = "wlbonus_stale_notification"
        self.assertTrue(await whitelist_packages.create_free_bonus_grant(
            grant_id, 777, 1, "trial", "yookassa:stale-trial",
        ))
        self.assertTrue(await whitelist_packages.claim_bonus_grant(grant_id))
        await whitelist_packages.finish_bonus_grant(
            grant_id, status="fulfilled",
            panel_email="wl_777_stale_notification",
            subscription_url="https://sub.example/sub/stale-notification",
        )
        self.assertTrue(await whitelist_packages.claim_bonus_notification(grant_id, now=1_000))
        self.assertFalse(await whitelist_packages.claim_bonus_notification(grant_id, now=2_000))
        current = await whitelist_packages.get_bonus_grant(grant_id)
        self.assertEqual(current["notification_status"], "uncertain")

    async def test_stale_traffic_notification_claim_is_not_replayed(self):
        email = "wl_777_stale_traffic"
        self.assertEqual(
            await whitelist_packages.claim_next_traffic_notification(
                email, 10, 20, now=1_000,
            ),
            30,
        )
        # The ambiguous 30% attempt is never replayed, but later warnings
        # must still progress instead of remaining blocked behind that row.
        self.assertEqual(await whitelist_packages.claim_next_traffic_notification(
            email, 10, 10, now=2_000,
        ), 15)
        db = await database.get_db()
        row = await (await db.execute(
            "SELECT status FROM whitelist_traffic_notifications "
            "WHERE panel_email=? AND quota_gb=10 AND threshold=30",
            (email,),
        )).fetchone()
        self.assertEqual(row[0], "uncertain")

    async def test_bonus_notification_opens_main_subscription_with_whitelist_profile(self):
        grant_id = "wlbonus_main_link"
        self.assertTrue(await whitelist_packages.create_free_bonus_grant(
            grant_id, 777, 3, "trial", "admin_trial:main-link",
        ))
        self.assertTrue(await whitelist_packages.claim_bonus_grant(grant_id))
        await whitelist_packages.finish_bonus_grant(
            grant_id, status="fulfilled",
            panel_email="wl_777_main_link",
            subscription_url="https://sub.example/yay/white-only",
        )
        bot = SimpleNamespace(send_message=AsyncMock())
        with patch(
            "database.get_user_keys",
            new=AsyncMock(return_value=[{
                "id": 1,
                "key": "https://sub.example/yay/main-token",
                "expiry": int(time.time()) + 86400,
            }]),
        ):
            self.assertEqual(await whitelist_packages.retry_pending_bonus_grants(bot), 1)
        bot.send_message.assert_awaited_once()
        self.assertEqual(
            _button_urls(bot.send_message.await_args.kwargs["reply_markup"]),
            {"https://sub.example/yay/main-token"},
        )

    async def test_admin_trial_gets_trial_white_list_allowance(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        profile = {
            "email": "wl_777_admin_trial",
            "inbound_id": 117,
            "subscription_url": "https://sub.example/sub/admin-trial",
        }
        panel_results = [
            {**profile, "data_limit_gb": 3},
            {**profile, "data_limit_gb": 6},
        ]
        with patch(
            "xui_client.create_xui_data_package",
            new=AsyncMock(side_effect=panel_results),
        ) as create:
            self.assertTrue(await whitelist_packages.grant_subscription_whitelist_bonus(
                bot, 777, days=7, method="admin_trial", amount=0,
                is_paid=False, source_ref="admin_trial_777_1700000000000",
                devices=2,
            ))
            # Replaying the same trial delivery stays idempotent.
            self.assertTrue(await whitelist_packages.grant_subscription_whitelist_bonus(
                bot, 777, days=7, method="admin_trial", amount=0,
                is_paid=False, source_ref="admin_trial_777_1700000000000",
                devices=2,
            ))
            # A later admin-issued trial has a new source_ref and gets its own allowance.
            self.assertTrue(await whitelist_packages.grant_subscription_whitelist_bonus(
                bot, 777, days=7, method="admin_trial", amount=0,
                is_paid=False, source_ref="admin_trial_777_1700000001000",
                devices=2,
            ))
        self.assertEqual(create.await_count, 2)
        self.assertEqual(create.await_args_list[0].args[0], 777)
        self.assertEqual(create.await_args_list[0].args[2], 3)
        self.assertEqual(create.await_args_list[1].args[2], 3)
        db = await database.get_db()
        rows = await (await db.execute(
            "SELECT status, bonus_gb, source FROM whitelist_bonus_grants "
            "WHERE user_id=777 ORDER BY created_at, source_ref"
        )).fetchall()
        self.assertEqual(
            [tuple(row) for row in rows],
            [("fulfilled", 3, "trial"), ("fulfilled", 3, "trial")],
        )
        self.assertEqual(bot.send_message.await_count, 2)
        self.assertIn("+3 ГБ в подарок", bot.send_message.await_args_list[0].args[1])

    async def test_free_bonus_is_not_granted_for_unpaid_or_unsupported_access(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        with patch("xui_client.create_xui_data_package", new=AsyncMock()) as create:
            self.assertFalse(await whitelist_packages.grant_subscription_whitelist_bonus(
                bot, 777, days=7, method="trial", amount=0,
                is_paid=False, source_ref="admin-trial",
            ))
            self.assertFalse(await whitelist_packages.grant_subscription_whitelist_bonus(
                bot, 777, days=30, method="promo", amount=119,
                is_paid=True, source_ref="promo-credit",
            ))
            self.assertFalse(await whitelist_packages.grant_subscription_whitelist_bonus(
                bot, 777, days=5, method="admin_trial", amount=0,
                is_paid=False, source_ref="admin-trial-short",
            ))
        create.assert_not_awaited()
        self.assertEqual(await whitelist_packages.get_due_bonus_grants(), [])

    async def test_view_is_available_to_everyone_and_purchase_is_gated_by_active_subscription(self):
        from handlers.buy import cb_whitelist_view

        callback = SimpleNamespace(from_user=SimpleNamespace(id=777), data="whitelist_shop")
        with (
            patch("handlers.buy.safe_answer", new=AsyncMock()),
            patch("database.has_active_subscription", new=AsyncMock(return_value=False)),
            patch("handlers.buy.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_whitelist_view(callback, object())
        text = send.await_args.args[2]
        self.assertIn("Доступ к разрешённым сервисам при ограничениях мобильного интернета.", text)
        self.assertIn("🔑 Основной VPN-трафик безлимитный.", text)
        self.assertIn("<blockquote>", text)
        self.assertNotIn("10 ГБ", text)
        self.assertNotIn("39 ₽", text)
        self.assertNotIn("100 ГБ", text)
        self.assertNotIn("249 ₽", text)
        self.assertIn("Дополнительные пакеты трафика можно приобрести при активной подписке.", text)
        self.assertIn("whitelist_buy:100", _button_callbacks(send.await_args.args[3]))

    async def test_buy_requires_active_subscription_and_never_starts_invoice(self):
        from handlers.buy import cb_whitelist_buy

        callback = SimpleNamespace(from_user=SimpleNamespace(id=777), data="whitelist_buy:10")
        with (
            patch("handlers.buy.safe_answer", new=AsyncMock()),
            patch("database.has_active_subscription", new=AsyncMock(return_value=False)),
            patch("database.has_regular_paid_subscription", new=AsyncMock(return_value=False)),
            patch("handlers.buy.create_yookassa_payment", new=AsyncMock()) as create,
            patch("handlers.buy.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_whitelist_buy(callback, object())
        create.assert_not_awaited()
        self.assertIn("Дополнительные пакеты трафика можно приобрести при активной подписке.", send.await_args.args[2])

    async def test_package_selection_offers_three_payment_providers_without_creating_invoice(self):
        from handlers.buy import cb_whitelist_buy

        callback = SimpleNamespace(from_user=SimpleNamespace(id=777), data="whitelist_buy:10")
        with (
            patch("handlers.buy.safe_answer", new=AsyncMock()),
            patch("database.has_active_subscription", new=AsyncMock(return_value=True)),
            patch("database.has_regular_paid_subscription", new=AsyncMock(return_value=True)),
            patch("handlers.buy.send_with_photo", new=AsyncMock()) as send,
            patch("handlers.buy.create_yookassa_payment", new=AsyncMock()) as yookassa,
            patch("payments.create_crypto_payment", new=AsyncMock()) as crypto,
            patch("app_links.APP_CONNECT_PAGE_URL", "https://connect.example"),
            patch.dict("os.environ", {"APP_HANDOFF_SECRET": "checkout-test-secret"}),
        ):
            await cb_whitelist_buy(callback, object())

        yookassa.assert_not_awaited()
        crypto.assert_not_awaited()
        text = send.await_args.args[2]
        self.assertIn("Белые списки · 10 ГБ", text)
        self.assertIn("Выберите способ оплаты.", text)
        markup = send.await_args.args[3]
        buttons = [button for row in markup.inline_keyboard for button in row]
        self.assertEqual(
            [button.text for button in buttons],
            ["ЮKassa · 39 ₽", "Telegram Stars · 39", "CryptoBot · 39 ₽", "← К пакетам"],
        )
        self.assertTrue(all(button.url.startswith("https://connect.example/whitelist/checkout?ticket=") for button in buttons[:3]))
        self.assertTrue(all(button.callback_data is None for button in buttons[:3]))
        self.assertTrue(buttons[0].icon_custom_emoji_id)
        self.assertTrue(buttons[1].icon_custom_emoji_id)
        self.assertTrue(buttons[2].icon_custom_emoji_id)

    async def test_yookassa_whitelist_checkout_exposes_only_payment_and_back(self):
        from handlers.buy import cb_whitelist_pay

        callback = SimpleNamespace(from_user=SimpleNamespace(id=777), data="whitelist_pay:10:yookassa")
        events = []

        async def create_provider(*args, **kwargs):
            events.append("provider")
            return {"payment_id": "wl_yk_order", "payment_url": "https://pay.example/whitelist"}

        async def save_order(*args, **kwargs):
            events.append("order")
            return True

        async def send(*args, **kwargs):
            events.append("send")

        with (
            patch("handlers.buy.safe_answer", new=AsyncMock()),
            patch("handlers.buy._block_unresolved_access_payment", new=AsyncMock(return_value=False)),
            patch("database.has_active_subscription", new=AsyncMock(return_value=True)),
            patch("database.has_regular_paid_subscription", new=AsyncMock(return_value=True)),
            patch("database.is_account_tombstoned", new=AsyncMock(return_value=False)),
            patch("whitelist_packages.get_latest_pending_order_for_user", new=AsyncMock(return_value=None)),
            patch("database.claim_yookassa_checkout_attempt", new=AsyncMock(return_value={"token": "lease", "idempotency_key": "idem"})),
            patch("database.release_yookassa_checkout_attempt", new=AsyncMock()) as release,
            patch("handlers.buy.create_yookassa_payment", new=AsyncMock(side_effect=create_provider)) as provider,
            patch("whitelist_packages.create_order", new=AsyncMock(side_effect=save_order)) as order,
            patch("handlers.buy.send_with_photo", new=AsyncMock(side_effect=send)) as sender,
        ):
            await cb_whitelist_pay(callback, object())

        self.assertEqual(events, ["provider", "order", "send"])
        self.assertEqual(order.await_args.args[:4], ("wl_yk_order", 777, 10, 39))
        self.assertEqual(order.await_args.kwargs["provider"], "yookassa")
        self.assertEqual(provider.await_args.kwargs["extra_metadata"]["purpose"], "whitelist_package")
        release.assert_awaited_once_with(777, "lease")
        markup = sender.await_args.args[3]
        self.assertEqual(_button_urls(markup), {"https://pay.example/whitelist"})
        self.assertNotIn("whitelist_status", _button_callbacks(markup))
        self.assertFalse(any("Поддержка" in button.text or "Проверить" in button.text
                             for row in markup.inline_keyboard for button in row))

    async def test_stars_whitelist_checkout_persists_order_before_invoice_link(self):
        from handlers.buy import cb_whitelist_pay

        callback = SimpleNamespace(from_user=SimpleNamespace(id=777), data="whitelist_pay:20:stars")
        bot = SimpleNamespace(create_invoice_link=AsyncMock(return_value="https://t.me/$stars_invoice"))
        events = []

        async def save_order(*args, **kwargs):
            events.append("order")
            return True

        async def bind(*args, **kwargs):
            events.append("bind")
            return True

        async def send(*args, **kwargs):
            events.append("send")

        with (
            patch("handlers.buy.safe_answer", new=AsyncMock()),
            patch("handlers.buy._block_unresolved_access_payment", new=AsyncMock(return_value=False)),
            patch("database.has_active_subscription", new=AsyncMock(return_value=True)),
            patch("database.has_regular_paid_subscription", new=AsyncMock(return_value=True)),
            patch("database.is_account_tombstoned", new=AsyncMock(return_value=False)),
            patch("whitelist_packages.get_latest_pending_order_for_user", new=AsyncMock(return_value=None)),
            patch("database.claim_yookassa_checkout_attempt", new=AsyncMock(return_value={"token": "lease", "idempotency_key": "idem"})),
            patch("database.release_yookassa_checkout_attempt", new=AsyncMock()),
            patch("whitelist_packages.create_order", new=AsyncMock(side_effect=save_order)) as order,
            patch("whitelist_packages.bind_provider_invoice", new=AsyncMock(side_effect=bind)) as bind_invoice,
            patch("handlers.buy.send_with_photo", new=AsyncMock(side_effect=send)) as sender,
        ):
            await cb_whitelist_pay(callback, bot)

        self.assertEqual(events, ["order", "bind", "send"])
        self.assertEqual(order.await_args.args[:4][1:], (777, 20, 69))
        self.assertEqual(order.await_args.kwargs["provider"], "stars")
        self.assertEqual(order.await_args.kwargs["currency"], "XTR")
        self.assertEqual(bind_invoice.await_args.kwargs["currency"], "XTR")
        invoice_payload = bot.create_invoice_link.await_args.kwargs["payload"]
        self.assertTrue(invoice_payload.startswith("wlstars:wl_"))
        self.assertEqual(bot.create_invoice_link.await_args.kwargs["currency"], "XTR")
        self.assertEqual(bot.create_invoice_link.await_args.kwargs["prices"][0].amount, 69)
        markup = sender.await_args.args[3]
        self.assertEqual(_button_urls(markup), {"https://t.me/$stars_invoice"})
        self.assertFalse(any("Проверить" in button.text or "Поддержка" in button.text
                             for row in markup.inline_keyboard for button in row))

    async def test_cryptobot_whitelist_checkout_persists_pending_before_exposing_url(self):
        from handlers.buy import cb_whitelist_pay

        callback = SimpleNamespace(from_user=SimpleNamespace(id=777), data="whitelist_pay:50:cryptobot")
        events = []

        async def save_order(*args, **kwargs):
            events.append("order")
            return True

        async def create_provider(*args, **kwargs):
            events.append("provider")
            return ("https://t.me/$crypto_invoice", "crypto-invoice-77")

        async def add_pending(*args, **kwargs):
            events.append("pending")

        async def bind(*args, **kwargs):
            events.append("bind")
            return True

        async def send(*args, **kwargs):
            events.append("send")

        with (
            patch("handlers.buy.safe_answer", new=AsyncMock()),
            patch("handlers.buy._block_unresolved_access_payment", new=AsyncMock(return_value=False)),
            patch("database.has_active_subscription", new=AsyncMock(return_value=True)),
            patch("database.has_regular_paid_subscription", new=AsyncMock(return_value=True)),
            patch("database.is_account_tombstoned", new=AsyncMock(return_value=False)),
            patch("whitelist_packages.get_latest_pending_order_for_user", new=AsyncMock(return_value=None)),
            patch("database.claim_yookassa_checkout_attempt", new=AsyncMock(return_value={"token": "lease", "idempotency_key": "idem"})),
            patch("database.release_yookassa_checkout_attempt", new=AsyncMock()),
            patch("whitelist_packages.create_order", new=AsyncMock(side_effect=save_order)) as order,
            patch("payments.create_crypto_payment", new=AsyncMock(side_effect=create_provider)) as provider,
            patch("database.add_crypto_pending", new=AsyncMock(side_effect=add_pending)) as pending,
            patch("whitelist_packages.bind_provider_invoice", new=AsyncMock(side_effect=bind)) as bind_invoice,
            patch("handlers.buy.send_with_photo", new=AsyncMock(side_effect=send)) as sender,
        ):
            await cb_whitelist_pay(callback, object())

        self.assertEqual(events, ["order", "provider", "pending", "bind", "send"])
        self.assertEqual(order.await_args.args[:4][1:], (777, 50, 139))
        self.assertEqual(order.await_args.kwargs["provider"], "cryptobot")
        self.assertEqual(order.await_args.kwargs["currency"], "RUB")
        self.assertEqual(provider.await_args.kwargs["external_payload"], "wl1:" + order.await_args.args[0])
        pending.assert_awaited_once_with(
            "crypto-invoice-77", 777, 0, 2, 139,
            payload=provider.await_args.kwargs["external_payload"],
        )
        self.assertEqual(bind_invoice.await_args.kwargs["currency"], "RUB")
        markup = sender.await_args.args[3]
        self.assertEqual(_button_urls(markup), {"https://t.me/$crypto_invoice"})
        self.assertFalse(any("Проверить" in button.text or "Поддержка" in button.text
                             for row in markup.inline_keyboard for button in row))

    async def test_status_screen_offers_profile_and_no_duplicate_purchase(self):
        from handlers.buy import cb_whitelist_status

        callback = SimpleNamespace(from_user=SimpleNamespace(id=777), data="whitelist_status")
        order = {
            "payment_id": "wl_pay_1", "user_id": 777, "package_gb": 50,
            "amount_rub": 139, "status": "fulfilled",
            "panel_email": "wl_777_abc",
            "subscription_url": "https://sub.example/sub/wl_777_abc",
            "created_at": int(time.time()), "fulfilled_at": int(time.time()),
        }
        with (
            patch("handlers.buy.safe_answer", new=AsyncMock()),
            patch("whitelist_packages.get_latest_order_for_user", new=AsyncMock(return_value=order)),
            patch("handlers.buy.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_whitelist_status(callback, object())
        self.assertIn("+50 ГБ добавлены", send.await_args.args[2])
        markup = send.await_args.args[3]
        self.assertIn("https://sub.example/sub/wl_777_abc", _button_urls(markup))
        self.assertNotIn("whitelist_buy:50", _button_callbacks(markup))


class WhitelistLedgerAndFulfillmentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        await database.close_db()
        self.old_db_file = database.DB_FILE
        database.DB_FILE = str(Path(self.tmp.name) / "whitelist_ledger.db")
        database._db_pool = None
        await database.init_db()
        self.bot = SimpleNamespace(send_message=AsyncMock())

    async def asyncTearDown(self):
        await database.close_db()
        database.DB_FILE = self.old_db_file

    async def test_order_validation_and_idempotent_identity(self):
        self.assertFalse(await whitelist_packages.create_order("", 777, 10, 39))
        self.assertFalse(await whitelist_packages.create_order("pay1", 777, 15, 39))
        self.assertFalse(await whitelist_packages.create_order("pay1", 777, 10, 40))
        self.assertTrue(await whitelist_packages.create_order("pay1", 777, 10, 39))
        self.assertTrue(await whitelist_packages.create_order("pay1", 777, 10, 39))
        self.assertFalse(await whitelist_packages.create_order("pay1", 778, 10, 39))
        order = await whitelist_packages.get_order("pay1")
        self.assertEqual((order["user_id"], order["package_gb"], order["amount_rub"]), (777, 10, 39))
        self.assertEqual(order["status"], "pending")

    async def test_successful_payment_fulfills_once_and_never_leaks_vless_key(self):
        payment_id = "wl_pay_success"
        await whitelist_packages.create_order(payment_id, 777, 10, 39)
        await database.add_yookassa_pending(payment_id, 777, 0, 2, 39)
        package = {
            "email": "wl_777_abc",
            "inbound_id": 117,
            "data_limit_gb": 10,
            "subscription_url": "https://sub.example/sub/wl_777_abc",
        }
        payment = _whitelist_payment(payment_id=payment_id)

        with (
            patch("config.ADMIN_IDS", [4242]),
            patch("xui_client.create_xui_data_package", new=AsyncMock(return_value=package)) as create_package,
        ):
            ok = await whitelist_packages.process_whitelist_payment(self.bot, payment_id, payment)
            self.assertTrue(ok)
            self.assertTrue(await whitelist_packages.process_whitelist_payment(self.bot, payment_id, payment))

        create_package.assert_awaited_once_with(777, payment_id, 10)
        order = await whitelist_packages.get_order(payment_id)
        self.assertEqual(order["status"], "fulfilled")
        self.assertEqual(order["panel_email"], "wl_777_abc")
        self.assertEqual(order["subscription_url"], "https://sub.example/sub/wl_777_abc")
        payments = await database.get_user_payments(777)
        self.assertEqual(len(payments), 1)
        self.assertEqual(payments[0]["status"], "success")
        self.assertEqual(payments[0]["method"], "whitelist_package")
        self.assertEqual(payments[0]["days"], 0)
        self.assertIsNone(await database.get_yookassa_pending(payment_id))
        self.assertTrue(await database.is_yookassa_processed(payment_id))

        self.bot.send_message.assert_awaited_once()
        args, kwargs = self.bot.send_message.await_args
        self.assertEqual(args[0], 777)
        self.assertIn("+10 ГБ добавлены", args[1])
        self.assertEqual(args[1].count("Белые списки · +10 ГБ добавлены"), 1)
        self.assertNotIn("vless://", args[1])
        self.assertIn("https://sub.example/sub/wl_777_abc", _button_urls(kwargs["reply_markup"]))

    async def test_stars_payment_fulfills_data_package_and_replay_is_idempotent(self):
        order_ref = "wl_stars_order_1"
        invoice_payload = f"wlstars:{order_ref}"
        await whitelist_packages.create_order(
            order_ref, 777, 10, 39,
            provider="stars", provider_payment_id=invoice_payload, currency="XTR",
        )
        await whitelist_packages.bind_provider_invoice(
            order_ref, invoice_payload, "https://t.me/$stars_invoice", currency="XTR",
        )
        pre_checkout = SimpleNamespace(
            invoice_payload=invoice_payload, currency="XTR", total_amount=39,
            from_user=SimpleNamespace(id=777),
        )
        self.assertIsNone(await whitelist_packages.validate_whitelist_stars_checkout(pre_checkout))
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=777),
            answer=AsyncMock(),
        )
        payment = SimpleNamespace(invoice_payload=invoice_payload, currency="XTR", total_amount=39)
        package = {
            "email": "wl_777_stars",
            "inbound_id": 117,
            "data_limit_gb": 10,
            "subscription_url": "https://sub.example/sub/wl_777_stars",
        }
        with patch("xui_client.create_xui_data_package", new=AsyncMock(return_value=package)) as create_package:
            self.assertTrue(await whitelist_packages.process_whitelist_stars_payment(
                message, self.bot, payment, "stars-charge-1",
            ))
            self.assertTrue(await whitelist_packages.process_whitelist_stars_payment(
                message, self.bot, payment, "stars-charge-1",
            ))
        create_package.assert_awaited_once_with(777, order_ref, 10)
        order = await whitelist_packages.get_order(order_ref)
        self.assertEqual(order["status"], "fulfilled")
        payments = await database.get_user_payments(777)
        self.assertEqual(len(payments), 1)
        self.assertEqual((payments[0]["currency"], payments[0]["status"], payments[0]["days"]),
                         ("XTR", "success", 0))

    async def test_cryptobot_payment_fulfills_data_package_and_replay_is_idempotent(self):
        order_ref = "wl_crypto_order_1"
        invoice_id = "crypto-invoice-88"
        payload = f"wl1:{order_ref}"
        await whitelist_packages.create_order(
            order_ref, 777, 20, 69,
            provider="cryptobot", currency="RUB",
        )
        await whitelist_packages.bind_provider_invoice(
            order_ref, invoice_id, "https://t.me/$crypto_invoice", currency="RUB",
        )
        pending = {
            "user_id": 777, "days": 0, "devices": 2,
            "amount_rub": 69, "payload": payload,
        }
        invoice = {
            "invoice_id": invoice_id, "status": "paid",
            "payload": payload, "currency_type": "fiat",
            "fiat": "RUB", "amount": "69",
        }
        package = {
            "email": "wl_777_crypto",
            "inbound_id": 117,
            "data_limit_gb": 20,
            "subscription_url": "https://sub.example/sub/wl_777_crypto",
        }
        with patch("xui_client.create_xui_data_package", new=AsyncMock(return_value=package)) as create_package:
            self.assertTrue(await whitelist_packages.process_whitelist_crypto_payment(
                self.bot, invoice_id, invoice, pending,
            ))
            self.assertTrue(await whitelist_packages.process_whitelist_crypto_payment(
                self.bot, invoice_id, invoice, pending,
            ))
        create_package.assert_awaited_once_with(777, order_ref, 20)
        order = await whitelist_packages.get_order(order_ref)
        self.assertEqual(order["status"], "fulfilled")
        payments = await database.get_user_payments(777)
        self.assertEqual(len(payments), 1)
        self.assertEqual((payments[0]["currency"], payments[0]["status"], payments[0]["days"]),
                         ("RUB", "success", 0))

    async def test_provider_mismatch_is_quarantined_without_panel_call(self):
        payment_id = "wl_pay_mismatch"
        await whitelist_packages.create_order(payment_id, 777, 10, 39)
        await database.add_yookassa_pending(payment_id, 777, 0, 2, 39)
        payment = _whitelist_payment(payment_id=payment_id, package_gb="20", amount=69)

        with (
            patch("config.ADMIN_IDS", [4242]),
            patch("xui_client.create_xui_data_package", new=AsyncMock()) as create_package,
        ):
            ok = await whitelist_packages.process_whitelist_payment(self.bot, payment_id, payment)

        self.assertFalse(ok)
        create_package.assert_not_awaited()
        order = await whitelist_packages.get_order(payment_id)
        self.assertEqual(order["status"], "reconciliation_required")
        self.assertIsNone(order["subscription_url"])
        self.assertEqual(await database.get_user_payments(777), [])
        admin_call = self.bot.send_message.await_args_list[0]
        self.assertEqual(admin_call.args[0], 4242)
        self.assertIn("не совпал с заказом", admin_call.args[1])

    async def test_panel_failure_requires_manual_reconciliation_and_releases_lease(self):
        payment_id = "wl_pay_failure"
        await whitelist_packages.create_order(payment_id, 777, 20, 69)
        await database.add_yookassa_pending(payment_id, 777, 0, 2, 69)
        payment = _whitelist_payment(payment_id=payment_id, gb=20, amount=69)

        with (
            patch("config.ADMIN_IDS", [4242]),
            patch("xui_client.create_xui_data_package", new=AsyncMock(return_value=None)),
        ):
            ok = await whitelist_packages.process_whitelist_payment(self.bot, payment_id, payment)

        self.assertFalse(ok)
        order = await whitelist_packages.get_order(payment_id)
        self.assertEqual(order["status"], "reconciliation_required")
        self.assertIsNone(order["subscription_url"])
        payments = await database.get_user_payments(777)
        self.assertEqual(len(payments), 1)
        self.assertEqual(payments[0]["status"], "recovery_required")
        self.assertIsNotNone(await database.get_yookassa_pending(payment_id))
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertIn("сверить панель", self.bot.send_message.await_args_list[0].args[1])
        self.assertIn("Активацию пакета завершаем автоматически", self.bot.send_message.await_args_list[1].args[1])
        db = await database.get_db()
        row = await (await db.execute("SELECT COUNT(*) FROM delivery_leases WHERE user_id=777")).fetchone()
        self.assertEqual(row[0], 0)

    async def test_webhook_routes_whitelist_purpose_before_subscription_flow(self):
        import webhook

        payment_id = "wl_pay_routed"
        payment = _whitelist_payment(payment_id=payment_id)
        with (
            patch("whitelist_packages.process_whitelist_payment", new=AsyncMock(return_value=True)) as process,
            patch.object(webhook, "deliver_key", new=AsyncMock()) as deliver,
        ):
            await webhook._process_payment(self.bot, payment_id, verified_payment=payment)
        process.assert_awaited_once_with(self.bot, payment_id, payment)
        deliver.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
