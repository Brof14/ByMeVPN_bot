"""Regression tests for subscription delivery failure paths."""
import asyncio
import os
import sys
import time
import unittest
from unittest.mock import ANY, AsyncMock, MagicMock, patch
from types import SimpleNamespace


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# Keep imports isolated from the production database.
os.environ.setdefault("DB_FILE", "/tmp/test_subscription_delivery.db")

import subscription


class TestSubscriptionDelivery(unittest.IsolatedAsyncioTestCase):
    def test_activation_message_uses_the_current_connection_page_flow(self):
        text = subscription._activation_message(
            "<b>Подписка активирована</b>", "", 3, 2, 1_800_000_000,
        )
        self.assertIn("Подписка действует <b>3 дня</b>.", text)
        self.assertIn("К подписке можно подключить до <b>2 устройств</b>.", text)
        self.assertIn("Подписка действует до:", text)
        self.assertNotIn("Нажмите «Подключить VPN»", text)
        self.assertNotIn("откроется страница подключения для вашего устройства", text)
        self.assertNotIn("Установите Happ", text)
        self.assertNotIn("<code>", text)

    async def asyncSetUp(self):
        # Provisioning tests exercise panel/DB state transitions; cross-process
        # lease semantics are covered separately against a real SQLite file.
        for name in (
            "try_acquire_delivery_lease",
            "renew_delivery_lease",
            "release_delivery_lease",
        ):
            mock = AsyncMock(return_value=True if name != "release_delivery_lease" else None)
            patcher = patch(f"subscription.database.{name}", new=mock)
            patcher.start()
            self.addCleanup(patcher.stop)

        bonus_patcher = patch(
            "whitelist_packages.grant_subscription_whitelist_bonus",
            new=AsyncMock(return_value=True),
        )
        bonus_patcher.start()
        self.addCleanup(bonus_patcher.stop)

    async def test_cannot_provision_when_lease_acquisition_fails(self):
        subscription.database.try_acquire_delivery_lease.side_effect = OSError("SQLite unavailable")
        with patch("subscription._deliver_key_unlocked", new=AsyncMock()) as provision:
            result = await subscription.deliver_key(
                MagicMock(), 123, 123, "key", 30,
            )
        self.assertFalse(result)
        provision.assert_not_awaited()

    async def test_lease_lost_during_provisioning_requires_reconciliation(self):
        subscription.database.renew_delivery_lease.return_value = False
        with patch("subscription._deliver_key_unlocked", new=AsyncMock(return_value=True)) as provision:
            result = await subscription.deliver_key(
                MagicMock(), 123, 123, "key", 30,
            )
        self.assertFalse(result)
        provision.assert_awaited_once()
        subscription.database.release_delivery_lease.assert_awaited_once()

    async def test_retried_paid_orders_and_rewards_never_shorten_newer_access(self):
        expiry = int(time.time()) + 90 * 86400
        for method in ("ad_bonus", "giveaway_prize", "yookassa", "cryptobot", "stars"):
            for panel_only in (False, True):
                with self.subTest(method=method, panel_only=panel_only):
                    key = {"id": 7, "key": "https://example.test/sub", "expiry": expiry, "limit_ip": 2}
                    panel = {"expiry_time": expiry * 1000, "subscription_url": "https://example.test/sub", "uuid": "uuid"}
                    with (
                        patch("subscription.get_user_keys", new=AsyncMock(return_value=[] if panel_only else [key])),
                        patch("xui_client.get_xui_client_details", new=AsyncMock(return_value=panel)),
                        patch("subscription.database.get_or_create_provisioning_intent", new=AsyncMock(return_value=expiry - 30 * 86400)),
                        patch("subscription.set_key_expiry", new=AsyncMock(return_value=True)) as set_expiry,
                        patch("xui_client.update_xui_user", new=AsyncMock(return_value=None)) as update_panel,
                        patch("subscription.log_key_error", new=AsyncMock()),
                        patch("subscription.add_key", new=AsyncMock()) as add_key,
                    ):
                        result = await subscription.deliver_key(
                            bot=MagicMock(), user_id=123, chat_id=123, config_name="ByMeVPN_123",
                            days=30, is_paid=True, amount=0, method=method, payload=f"{method}_1",
                        )
                    self.assertFalse(result)
                    set_expiry.assert_not_awaited()
                    update_panel.assert_not_awaited()
                    add_key.assert_not_awaited()

    async def test_confirmed_paid_subscription_triggers_white_list_bonus_after_provisioning(self):
        bonus = AsyncMock(return_value=True)
        with (
            patch("subscription._deliver_key_unlocked", new=AsyncMock(return_value=True)) as provision,
            patch("whitelist_packages.grant_subscription_whitelist_bonus", new=bonus),
        ):
            result = await subscription.deliver_key(
                MagicMock(), 123, 123, "ByMeVPN_123", 90,
                is_paid=True, amount=329, method="yookassa",
                payload="payment-reference-123",
            )

        self.assertTrue(result)
        provision.assert_awaited_once()
        bonus.assert_awaited_once_with(
            ANY, 123, days=90, method="yookassa", amount=329,
            is_paid=True, source_ref="payment-reference-123", devices=2,
            delivery_lease_owned=True,
        )

    async def test_admin_trial_triggers_white_list_bonus_after_provisioning(self):
        bonus = AsyncMock(return_value=True)
        with (
            patch("subscription._deliver_key_unlocked", new=AsyncMock(return_value=True)) as provision,
            patch("whitelist_packages.grant_subscription_whitelist_bonus", new=bonus),
        ):
            result = await subscription.deliver_key(
                MagicMock(), 123, 123, "Trial-123", 7,
                is_paid=False, amount=0, method="admin_trial",
                payload="admin_trial_123_1700000000000",
                extend_existing=False,
            )

        self.assertTrue(result)
        provision.assert_awaited_once()
        bonus.assert_awaited_once_with(
            ANY, 123, days=7, method="admin_trial", amount=0,
            is_paid=False, source_ref="admin_trial_123_1700000000000",
            devices=2, delivery_lease_owned=True,
        )

    async def test_free_admin_grant_does_not_trigger_white_list_bonus(self):
        bonus = AsyncMock(return_value=True)
        with (
            patch("subscription._deliver_key_unlocked", new=AsyncMock(return_value=True)),
            patch("whitelist_packages.grant_subscription_whitelist_bonus", new=bonus),
        ):
            result = await subscription.deliver_key(
                MagicMock(), 123, 123, "Admin-Key-123", 30,
                is_paid=False, amount=0, method="admin_grant",
                payload="admin_grant_123_30", extend_existing=False,
            )

        self.assertTrue(result)
        bonus.assert_not_awaited()

    async def test_selected_renewal_key_is_passed_to_delivery(self):
        bot = MagicMock()
        with patch("subscription._deliver_key_unlocked", new=AsyncMock(return_value=True)) as provision:
            result = await subscription.deliver_key(
                bot, 123, 123, "ByMeVPN_123", 30, target_key_id=42,
            )
        self.assertTrue(result)
        self.assertEqual(provision.await_args.args[-2], 42)

    async def test_selected_renewal_key_must_belong_to_user(self):
        key = {"id": 7, "key": "https://example.test/sub", "expiry": int(time.time()) + 3600, "limit_ip": 2}
        with (
            patch("subscription.get_user_keys", new=AsyncMock(return_value=[key])),
            patch("subscription.set_key_expiry", new=AsyncMock()) as set_expiry,
            patch("xui_client.update_xui_user", new=AsyncMock()) as update_panel,
        ):
            result = await subscription._deliver_key_unlocked(
                MagicMock(), 123, 123, "ByMeVPN_123", 30, target_key_id=999,
            )
        self.assertFalse(result)
        set_expiry.assert_not_awaited()
        update_panel.assert_not_awaited()

    async def test_different_users_can_be_provisioned_concurrently(self):
        entered = []
        both_entered = asyncio.Event()

        async def delivery(*args, **kwargs):
            entered.append(args[1])
            if len(entered) == 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=1)
            return True

        with patch("subscription._deliver_key_unlocked", new=AsyncMock(side_effect=delivery)):
            results = await asyncio.gather(*(
                subscription.deliver_key(MagicMock(), user_id, user_id, "key", 30)
                for user_id in (123, 456)
            ))
        self.assertEqual(results, [True, True])

    async def test_concurrent_rewards_preserve_both_extensions(self):
        initial = int(time.time()) + 90 * 86400
        state = {"expiry": initial}

        async def get_keys(_user_id):
            expiry = state["expiry"]
            await asyncio.sleep(0)
            return [{"id": 7, "key": "https://example.test/sub", "expiry": expiry, "limit_ip": 2}]

        async def set_expiry(_key_id, expiry, **_kwargs):
            state["expiry"] = expiry
            await asyncio.sleep(0)
            return True

        async def intent(_method, _payload, _user_id, expiry):
            await asyncio.sleep(0)
            return expiry

        with (
            patch("subscription.get_user_keys", new=AsyncMock(side_effect=get_keys)),
            patch("subscription.set_key_expiry", new=AsyncMock(side_effect=set_expiry)),
            patch("subscription.database.get_or_create_provisioning_intent", new=AsyncMock(side_effect=intent)),
            patch("xui_client.update_xui_user", new=AsyncMock(return_value={"ok": True})),
            patch("xui_client.get_user_subscription_links", new=AsyncMock(return_value=[])),
            patch("subscription._send_delivery_message", new=AsyncMock(return_value=True)),
        ):
            results = await asyncio.gather(*(
                subscription.deliver_key(
                    bot=MagicMock(), user_id=123, chat_id=123, config_name="ByMeVPN_123",
                    days=15, is_paid=True, amount=0, method="ref_signup_bonus", payload=f"reward_{number}",
                )
                for number in (1, 2)
            ))
        self.assertEqual(results, [True, True])
        self.assertEqual(state["expiry"], initial + 30 * 86400)

    async def test_retried_signup_reward_does_not_shorten_newer_subscription(self):
        expiry = int(time.time()) + 90 * 86400
        key = {"id": 7, "key": "https://example.test/sub", "expiry": expiry, "limit_ip": 2}
        with (
            patch("subscription.get_user_keys", new=AsyncMock(return_value=[key])),
            patch("subscription.database.get_or_create_provisioning_intent", new=AsyncMock(return_value=expiry - 30 * 86400)),
            patch("subscription.set_key_expiry", new=AsyncMock()) as set_expiry,
        ):
            result = await subscription.deliver_key(
                bot=MagicMock(), user_id=123, chat_id=123, config_name="ByMeVPN_123",
                days=15, is_paid=True, amount=0, method="ref_signup_bonus", payload="ref_signup_123_456",
            )
        self.assertFalse(result)
        set_expiry.assert_not_awaited()

    async def test_retried_referral_reward_does_not_shorten_panel_only_subscription(self):
        expiry = int(time.time()) + 90 * 86400
        panel_client = {"expiry_time": expiry * 1000, "subscription_url": "https://example.test/sub", "uuid": "uuid"}
        with (
            patch("subscription.get_user_keys", new=AsyncMock(return_value=[])),
            patch("xui_client.get_xui_client_details", new=AsyncMock(return_value=panel_client)),
            patch("subscription.database.get_or_create_provisioning_intent", new=AsyncMock(return_value=expiry - 30 * 86400)),
            patch("xui_client.update_xui_user", new=AsyncMock()) as update_panel,
            patch("subscription.add_key", new=AsyncMock()) as add_key,
        ):
            result = await subscription.deliver_key(
                bot=MagicMock(), user_id=123, chat_id=123, config_name="ByMeVPN_123",
                days=30, is_paid=True, amount=0, method="ref_bonus", payload="ref_bonus_123_456",
            )
        self.assertFalse(result)
        update_panel.assert_not_awaited()
        add_key.assert_not_awaited()

    async def test_retried_referral_reward_does_not_shorten_newer_subscription(self):
        existing_expiry = int(time.time()) + 90 * 86400
        key = {"id": 7, "key": "https://example.test/sub", "expiry": existing_expiry, "limit_ip": 2}
        with (
            patch("subscription.get_user_keys", new=AsyncMock(return_value=[key])),
            patch("subscription.database.get_or_create_provisioning_intent", new=AsyncMock(return_value=existing_expiry - 30 * 86400)),
            patch("subscription.set_key_expiry", new=AsyncMock()) as set_expiry,
            patch("xui_client.update_xui_user", new=AsyncMock()) as update_panel,
            patch("xui_client.get_user_subscription_links", new=AsyncMock(return_value=[])),
            patch("subscription._send_delivery_message", new=AsyncMock(return_value=True)),
        ):
            result = await subscription.deliver_key(
                bot=MagicMock(), user_id=123, chat_id=123, config_name="ByMeVPN_123",
                days=30, is_paid=True, amount=0, method="ref_bonus", payload="ref_bonus_123_456",
            )
        self.assertFalse(result)
        set_expiry.assert_not_awaited()
        update_panel.assert_not_awaited()

    async def test_existing_panel_client_is_not_imported_when_update_fails(self):
        """Never claim delivery or persist a key from a stale panel snapshot."""
        bot = MagicMock()
        bot.send_animation = AsyncMock()
        bot.send_message = AsyncMock()
        panel_client = {
            "subscription_url": "https://panel.example/sub/existing-sub-id",
            "uuid": "existing-uuid",
        }

        with (
            patch("subscription.get_user_keys", new=AsyncMock(return_value=[])),
            patch("xui_client.get_xui_client_details", new=AsyncMock(return_value=panel_client)),
            patch("xui_client.update_xui_user", new=AsyncMock(return_value=None)),
            patch("subscription.database.get_or_create_provisioning_intent", new=AsyncMock(return_value=int(time.time()) + 30 * 86400)),
            patch("subscription.add_key", new=AsyncMock()) as add_key,
            patch("subscription.log_key_error", new=AsyncMock()) as log_error,
        ):
            result = await subscription.deliver_key(
                bot=bot,
                user_id=5283200584,
                chat_id=5283200584,
                config_name="Recovered-Key",
                days=30,
                limit_ip=5,
                is_paid=True,
                amount=199,
                method="yookassa",
                payload="payment-recovery-test",
            )

        self.assertFalse(result)
        add_key.assert_not_awaited()
        log_error.assert_awaited_once()
        bot.send_animation.assert_not_awaited()

    async def test_imported_key_uses_authoritative_xui_expiry(self):
        """SQLite must mirror the extended expiry returned by 3x-ui."""
        bot = MagicMock()
        bot.send_animation = AsyncMock(return_value=type("SentAnimation", (), {"animation": SimpleNamespace(file_id="cached-animation-id")})())
        bot.send_message = AsyncMock()
        panel_client = {
            "subscription_url": "https://panel.example/sub/existing-sub-id",
            "uuid": "existing-uuid",
        }
        expected_expiry = int(time.time()) + 120 * 86400
        xui_result = {
            "subscription_url": "https://panel.example/sub/existing-sub-id",
            "uuid": "existing-uuid",
            "expiry_time": expected_expiry * 1000,
        }

        with (
            patch("subscription.get_user_keys", new=AsyncMock(return_value=[])),
            patch("xui_client.get_xui_client_details", new=AsyncMock(return_value=panel_client)),
            patch("xui_client.update_xui_user", new=AsyncMock(return_value=xui_result)),
            patch("subscription.add_key", new=AsyncMock(return_value=43)) as add_key,
            patch("subscription.record_payment_idempotent", new=AsyncMock()),
            patch("subscription.log_analytics_event", new=AsyncMock()),
        ):
            result = await subscription.deliver_key(
                bot=bot,
                user_id=5283200584,
                chat_id=5283200584,
                config_name="Recovered-Key",
                days=30,
                limit_ip=5,
                is_paid=False,
                method="admin_grant",
            )

        self.assertTrue(result)
        self.assertEqual(add_key.await_args.kwargs["expiry"], expected_expiry)

    async def test_new_admin_key_is_saved_after_3xui_creation(self):
        """A successful 3x-ui response must reach add_key without a local-import shadow."""
        bot = MagicMock()
        bot.send_animation = AsyncMock()
        bot.send_message = AsyncMock()
        bot.send_animation.return_value = type("SentAnimation", (), {"animation": SimpleNamespace(file_id="cached-animation-id")})()

        xui_result = {
            "subscription_url": "https://panel.example/sub/test-sub-id",
            "vless_links": [],
            "uuid": "00000000-0000-4000-8000-000000000001",
        }

        with (
            patch("subscription.get_user_keys", new=AsyncMock(return_value=[])),
            patch("xui_client.get_xui_client_details", new=AsyncMock(return_value=None)),
            patch("subscription.create_xui_user", new=AsyncMock(return_value=xui_result)) as create_user,
            patch("subscription.add_key", new=AsyncMock(return_value=42)) as add_key,
            patch("subscription.log_analytics_event", new=AsyncMock()) as analytics,
        ):
            result = await subscription.deliver_key(
                bot=bot,
                user_id=5283200584,
                chat_id=5283200584,
                config_name="Admin-Key",
                days=30,
                limit_ip=5,
                method="admin_grant",
            )

        self.assertTrue(result)
        self.assertEqual(create_user.await_args.kwargs["limit_ip"], 0)
        self.assertEqual(create_user.await_args.kwargs["limit_hwid"], 5)
        add_key.assert_awaited_once_with(
            5283200584,
            "https://panel.example/sub/test-sub-id",
            "Admin-Key",
            "00000000-0000-4000-8000-000000000001",
            30,
            5,
            expiry=ANY,
        )
        bot.send_animation.assert_awaited_once()
        bot.send_message.assert_not_awaited()
        caption = bot.send_animation.await_args.kwargs["caption"]
        self.assertIn("Подписка предоставлена администратором.", caption)
        analytics.assert_awaited_once_with(
            user_id=5283200584,
            event_type="key_issued",
            tariff="30 days",
            devices=5,
            amount=0,
            payment_provider="admin_grant",
        )

    async def test_missing_client_uuid_never_saves_subscription_url_as_uuid(self):
        bot = MagicMock()
        bot.send_message = AsyncMock()
        xui_result = {"subscription_url": "https://panel.example/sub/test", "vless_links": []}
        with (
            patch("subscription.get_user_keys", new=AsyncMock(return_value=[])),
            patch("xui_client.get_xui_client_details", new=AsyncMock(return_value=None)),
            patch("subscription.create_xui_user", new=AsyncMock(return_value=xui_result)),
            patch("subscription.add_key", new=AsyncMock()) as add_key,
            patch("subscription.log_key_error", new=AsyncMock()),
        ):
            result = await subscription.deliver_key(bot, 123, 123, "key", 30, method="admin_grant")
        self.assertFalse(result)
        add_key.assert_not_awaited()

    async def test_paid_renewal_reaches_payment_recording(self):
        """Renewal must not fail when another branch imports the same helper locally."""
        bot = MagicMock()
        bot.send_animation = AsyncMock()
        bot.send_message = AsyncMock()
        bot.send_animation.return_value = type("SentAnimation", (), {"animation": SimpleNamespace(file_id="cached-animation-id")})()
        existing_key = {
            "id": 7,
            "key": "https://panel.example/sub/existing-sub-id",
            "uuid": "existing-uuid",
            "expiry": int(time.time()) + 30 * 86400,
            "limit_ip": 2,
        }
        xui_update = {
            "subscription_url": "https://panel.example/sub/existing-sub-id",
            "expiry_time": (existing_key["expiry"] + 30 * 86400) * 1000,
        }

        with (
            patch("subscription.get_user_keys", new=AsyncMock(return_value=[existing_key])),
            patch("subscription.set_key_expiry", new=AsyncMock(return_value=True)) as set_expiry,
            patch("subscription.database.get_or_create_provisioning_intent", new=AsyncMock(return_value=xui_update["expiry_time"] // 1000)),
            patch("xui_client.update_xui_user", new=AsyncMock(return_value=xui_update)),
            patch(
                "xui_client.get_user_subscription_links",
                new=AsyncMock(return_value=["https://panel.example/sub/existing-sub-id"]),
            ),
            patch("subscription.record_payment_idempotent", new=AsyncMock()) as record_payment,
            patch("subscription.update_key_subscription_url", new=AsyncMock(return_value=True)),
            patch("subscription.log_analytics_event", new=AsyncMock()),
        ):
            result = await subscription.deliver_key(
                bot=bot,
                user_id=5283200584,
                chat_id=5283200584,
                config_name="Renewal",
                days=30,
                limit_ip=5,
                is_paid=True,
                amount=199,
                currency="RUB",
                method="yookassa",
                payload="test-payment-id",
            )

        self.assertTrue(result)
        set_expiry.assert_awaited_once_with(7, xui_update["expiry_time"] // 1000, limit_ip=5)
        record_payment.assert_awaited_once()
        bot.send_animation.assert_awaited_once()
        bot.send_message.assert_not_awaited()
        caption = bot.send_animation.await_args.kwargs["caption"]
        self.assertIn("Оплата: через ЮKassa.", caption)
        self.assertIn("Настраивать VPN заново не нужно.", caption)


    async def test_recurring_payment_context_is_forwarded_without_changing_provider(self):
        with patch(
            "subscription._deliver_key_unlocked",
            new=AsyncMock(return_value=True),
        ) as delivery:
            result = await subscription.deliver_key(
                MagicMock(),
                123,
                123,
                "ByMeVPN_123",
                30,
                is_paid=True,
                amount=89,
                method="yookassa",
                payload="autorenew-payment-1",
                is_autorenew=True,
            )

        self.assertTrue(result)
        delivery.assert_awaited_once()
        self.assertEqual(delivery.await_args.args[9], "yookassa")
        self.assertTrue(delivery.await_args.args[-1])

    def test_autorenew_confirmation_contains_charge_in_the_single_delivery_copy(self):
        reason = subscription._activation_reason(
            "autorenew", 30, True, 89, "RUB", extended=True,
        )
        text = (
            "<b>Автопродление выполнено</b>\n\n"
            + reason
            + "\nДоступ продлён на <b>30 дней</b>."
        )

        self.assertIn("Списано: <b>89 ₽</b> через автопродление.", text)
        self.assertIn("Автопродление выполнено", text)

if __name__ == "__main__":
    unittest.main()
