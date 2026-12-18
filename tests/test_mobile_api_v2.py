"""Mobile v2 contract tests with isolated storage and mocked payment providers."""
import os
import secrets
import hashlib
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ.setdefault("DB_FILE", "/tmp/test_mobile_api_v2.db")
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))

import api_router


class TestMobileApiV2(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app = FastAPI()
        app.include_router(api_router.api_router, prefix="/api/v1")
        app.dependency_overrides[api_router.get_current_user_id] = lambda: 987654321
        cls.client = TestClient(app)

    def setUp(self):
        incident_check = patch("billing_incidents.has_unresolved_access_delivery", new=AsyncMock(return_value=False))
        incident_check.start()
        self.addCleanup(incident_check.stop)
        self.payment_guard = patch.dict(os.environ, {"MOBILE_V2_WEBHOOK_GUARD_ENABLED": "1"})
        self.payment_guard.start()

    def tearDown(self):
        self.payment_guard.stop()


    def test_renewal_get_is_owner_scoped_and_never_exposes_payment_credentials(self):
        record = {
            "status": "active",
            "payment_method_id": "pm_super_secret_from_provider",
            "payment_method_title": "**** 9999",
            "amount_rub": 119,
            "next_retry_at": 1234,
        }
        with patch.object(api_router.database, "get_auto_renew_subscription", new=AsyncMock(return_value=record)) as fetch:
            response = self.client.get("/api/v1/mobile/v2/renewal")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "auto_renew": True,
            "can_cancel": True,
            "can_enable": False,
            "source": "server",
            "next_charge_at": None,
            "next_amount_rub": None,
        })
        fetch.assert_awaited_once_with(987654321, include_legacy=True)
        self.assertNotIn("pm_super_secret", response.text)
        self.assertNotIn("9999", response.text)

    def test_renewal_enable_requires_explicit_confirmation(self):
        response = self.client.post("/api/v1/mobile/v2/renewal/enable", json={})
        self.assertEqual(response.status_code, 422)

    def test_renewal_enable_resumes_only_existing_saved_payment_method(self):
        with (
            patch.object(api_router.database, "try_acquire_delivery_lease", new=AsyncMock(return_value=True)) as claim,
            patch.object(api_router.database, "resume_auto_renew", new=AsyncMock(return_value=True)) as resume,
            patch.object(api_router.database, "release_delivery_lease", new=AsyncMock()) as release,
        ):
            response = self.client.post("/api/v1/mobile/v2/renewal/enable", json={"confirm": True})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"auto_renew": True, "enabled": True})
        resume.assert_awaited_once_with(987654321)
        self.assertEqual(claim.await_args.args[0], 987654321)
        self.assertEqual(release.await_args.args[0], 987654321)
        self.assertEqual(release.await_args.args[1], claim.await_args.args[1])

    def test_renewal_enable_fails_closed_without_saved_method(self):
        with (
            patch.object(api_router.database, "try_acquire_delivery_lease", new=AsyncMock(return_value=True)),
            patch.object(api_router.database, "resume_auto_renew", new=AsyncMock(return_value=False)) as resume,
            patch.object(api_router.database, "release_delivery_lease", new=AsyncMock()),
        ):
            response = self.client.post("/api/v1/mobile/v2/renewal/enable", json={"confirm": True})
        self.assertEqual(response.status_code, 409)
        resume.assert_awaited_once_with(987654321)

    def test_renewal_enable_fails_when_billing_lease_is_held(self):
        with (
            patch.object(api_router.database, "try_acquire_delivery_lease", new=AsyncMock(return_value=False)),
            patch.object(api_router.database, "resume_auto_renew", new=AsyncMock()) as resume,
        ):
            response = self.client.post("/api/v1/mobile/v2/renewal/enable", json={"confirm": True})
        self.assertEqual(response.status_code, 409)
        resume.assert_not_awaited()

    def test_renewal_cancel_requires_explicit_confirmation(self):
        result = self.client.post("/api/v1/mobile/v2/renewal/cancel", json={})
        self.assertEqual(result.status_code, 422)

    def test_renewal_cancel_is_serialized_and_preserves_paid_access(self):
        with (
            patch.object(api_router.database, "try_acquire_delivery_lease", new=AsyncMock(return_value=True)) as claim,
            patch.object(api_router.database, "suspend_all_user_autorenew", new=AsyncMock(return_value=2)) as cancel,
            patch.object(api_router.database, "release_delivery_lease", new=AsyncMock()) as release,
        ):
            result = self.client.post("/api/v1/mobile/v2/renewal/cancel", json={"confirm": True})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["paid_access_preserved"], True)
        self.assertEqual(result.json()["cancelled_records"], 2)
        self.assertFalse(result.json()["auto_renew"])
        self.assertEqual(claim.await_args.args[0], 987654321)
        cancel.assert_awaited_once_with(987654321)
        self.assertEqual(release.await_args.args[0], 987654321)
        self.assertEqual(release.await_args.args[1], claim.await_args.args[1])

    def test_renewal_cancel_fails_closed_if_delivery_lease_is_held(self):
        with (
            patch.object(api_router.database, "try_acquire_delivery_lease", new=AsyncMock(return_value=False)),
            patch.object(api_router.database, "suspend_all_user_autorenew", new=AsyncMock()) as cancel,
        ):
            result = self.client.post("/api/v1/mobile/v2/renewal/cancel", json={"confirm": True})
        self.assertEqual(result.status_code, 409)
        cancel.assert_not_awaited()

    def test_catalog_uses_tier_bound_plan_codes_and_android_response_fields(self):
        expected_prices = {
            2: (119, 329, 599, 1079),
            5: (149, 419, 769, 1379),
            10: (249, 699, 1299, 2299),
        }
        expected_days = (30, 90, 180, 360)
        for devices in (2, 5, 10):
            with self.subTest(devices=devices):
                response = self.client.get(
                    f"/api/v1/mobile/v2/plans?devices={devices}"
                )
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                self.assertEqual(set(payload), {"trial", "plans", "payment_enabled", "purchase_enabled"})
                self.assertEqual(payload["trial"]["devices"], 2)
                self.assertTrue(payload["payment_enabled"])
                self.assertTrue(payload["purchase_enabled"])
                self.assertEqual(len(payload["plans"]), 4)
                for plan, period, price, days in zip(
                    payload["plans"], ("1m", "3m", "6m", "12m"),
                    expected_prices[devices], expected_days,
                ):
                    self.assertEqual(plan["code"], f"{period}_d{devices}")
                    self.assertEqual(plan["price_rub"], price)
                    self.assertEqual(plan["days"], days)
                    self.assertEqual(plan["devices"], devices)
                    self.assertEqual(
                        {option["devices"] for option in plan["device_options"]},
                        {2, 5, 10},
                    )
                    self.assertTrue(plan["purchase_enabled"])

    def test_catalog_displays_server_prices_but_keeps_purchase_disabled_by_default(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MOBILE_V2_WEBHOOK_GUARD_ENABLED", None)
            response = self.client.get("/api/v1/mobile/v2/plans?devices=5")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["payment_enabled"])
        self.assertFalse(body["purchase_enabled"])
        self.assertEqual(body["plans"][0]["price_rub"], 149)
        self.assertFalse(any(plan["purchase_enabled"] for plan in body["plans"]))

    def test_mobile_checkout_route_is_closed_when_guard_is_not_enabled(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MOBILE_V2_WEBHOOK_GUARD_ENABLED", None)
            response = self.client.post("/api/v1/mobile/v2/payment/create", json={
                "plan_code": "1m_d2", "request_id": "guard_off_12345", "provider": "yookassa",
            })
        self.assertEqual(response.status_code, 503)

    def test_mobile_subscription_status_reflects_updated_bot_entitlement_and_devices(self):
        now = int(time.time())
        hwid = "test-installation-hwid-987654321"
        current_fingerprint = hashlib.sha256(hwid.encode()).hexdigest()[:16]
        signer = ec.generate_private_key(ec.SECP256R1())
        with tempfile.TemporaryDirectory() as directory:
            signing_key_path = Path(directory) / "entitlement.pem"
            signing_key_path.write_bytes(signer.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ))
            signing_key_path.chmod(0o600)
            first = {"id": 1, "key": "https://sub.example.invalid/a", "remark": "Подписка",
                     "uuid": "safe-test-uuid", "short_id": "", "days": 30, "limit_ip": 2,
                     "created": now - 100, "expiry": now + 7200}
            updated = {**first, "days": 120, "limit_ip": 5, "expiry": now + 120 * 86400}
            with patch.object(api_router.database, "get_user_keys", new=AsyncMock(side_effect=[[first], [updated]])), \
                 patch.object(api_router, "fetch_and_parse_real_nodes", new=AsyncMock(return_value=[])), \
                 patch("xui_client.has_xui_client", new=AsyncMock(return_value=True)), \
                 patch("xui_client.get_xui_devices", new=AsyncMock(side_effect=[
                     {"limit_hwid": 2, "devices": [{"id": 1, "fingerprint": current_fingerprint}]},
                     {"limit_hwid": 5, "devices": [
                         {"id": 1, "fingerprint": current_fingerprint},
                         {"id": 2, "fingerprint": "other-device-fingerprint"},
                     ]},
                 ])), patch.dict(os.environ, {
                     "MOBILE_ENTITLEMENT_ES256_PRIVATE_KEY_FILE": str(signing_key_path),
                 }), patch("entitlements.load_private_key", return_value=signer):
                first_response = self.client.get(
                    "/api/v1/subscription/status", headers={
                        "X-HWID": hwid, "X-Entitlement-Version": "es256-v1",
                    },
                )
                second_response = self.client.get(
                    "/api/v1/subscription/status", headers={
                        "X-HWID": hwid, "X-Entitlement-Version": "es256-v1",
                    },
                )
            self.assertEqual(first_response.status_code, 200, first_response.text)
            self.assertEqual(second_response.status_code, 200, second_response.text)
            first_body, second_body = first_response.json(), second_response.json()
            self.assertEqual(first_body["status"], "active")
            self.assertEqual(first_body["max_devices"], 2)
            self.assertEqual(first_body["active_devices"], 1)
            self.assertIn("server_time", first_body)
            self.assertTrue(first_body["entitlement"])
            self.assertGreater(second_body["seconds_remaining"], first_body["seconds_remaining"])
            self.assertEqual(second_body["max_devices"], 5)
            self.assertEqual(second_body["active_devices"], 2)
            self.assertEqual(second_body["plan_code"], "3m_d5")
            self.assertTrue(second_body["entitlement"])

    def test_create_derives_price_term_and_hwid_tier_from_plan_code(self):
        reservation = {
            "plan_code": "1m", "provider": "yookassa", "devices": 5,
            "payment_id": None, "confirmation_url": None, "generation": 0,
            "creation_state": "ready",
        }
        with patch.object(
            api_router.database, "ensure_mobile_payment_request",
            new=AsyncMock(return_value=reservation),
        ), patch.object(
            api_router.database, "claim_mobile_payment_creation", new=AsyncMock(return_value=True),
        ), patch.object(
            api_router.database, "save_mobile_payment_request", new=AsyncMock(return_value=True),
        ), patch(
            "payments.create_yookassa_payment", new=AsyncMock(return_value={
                "payment_url": "https://pay.example.invalid/checkout",
                "payment_id": "test-invoice-001", "status": "pending",
            }),
        ) as create_payment:
            response = self.client.post(
                "/api/v1/mobile/v2/payment/create",
                json={
                    "plan_code": "1m_d5",
                    "request_id": "request_12345678",
                    "provider": "yookassa",
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        args = create_payment.await_args.kwargs
        self.assertEqual(
            (args["amount_rub"], args["days"], args["devices"], args["months"]),
            (149, 30, 5, 1),
        )
        self.assertTrue(args["idempotency_key"])
        self.assertEqual(args["extra_metadata"]["mobile_api_checkout"], "1")
        self.assertEqual(args["extra_metadata"]["mobile_v2"], "1")
        self.assertEqual(args["extra_metadata"]["plan_code"], "1m_d5")
        self.assertEqual(response.json()["invoice_id"], "test-invoice-001")

    def test_repeated_request_id_returns_same_invoice_without_creating_another(self):
        reservation = {
            "plan_code": "1m", "provider": "yookassa", "devices": 5,
            "payment_id": "existing-invoice", "confirmation_url": "https://pay.example.invalid/existing",
            "generation": 0, "creation_state": "created",
        }
        with patch.object(
            api_router.database, "ensure_mobile_payment_request",
            new=AsyncMock(return_value=reservation),
        ), patch(
            "payments.get_yookassa_payment_status", new=AsyncMock(return_value="pending"),
        ), patch(
            "payments.create_yookassa_payment", new=AsyncMock(),
        ) as create_payment:
            response = self.client.post(
                "/api/v1/mobile/v2/payment/create",
                json={"plan_code": "1m_d5", "request_id": "request_12345678", "provider": "yookassa"},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["invoice_id"], "existing-invoice")
        self.assertEqual(response.json()["payment_url"], "https://pay.example.invalid/existing")
        create_payment.assert_not_awaited()

    def test_mobile_plan_checkout_rejects_telegram_based_provider(self):
        with patch.dict(os.environ, {"MOBILE_V2_WEBHOOK_GUARD_ENABLED": "1"}):
            response = self.client.post(
                "/api/v1/mobile/v2/payment/create",
                json={
                    "plan_code": "6m_d10",
                    "request_id": "request_crypto_123456",
                    "provider": "crypto",
                },
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn("ЮKassa", response.text)

    def test_legacy_mobile_checkout_is_also_tagged_for_order_bound_fulfillment(self):
        reservation = {
            "plan_code": "1m", "provider": "yookassa", "devices": 5,
            "payment_id": None, "confirmation_url": None, "generation": 0,
            "creation_state": "ready",
        }
        with patch.object(
            api_router.database, "ensure_mobile_payment_request",
            new=AsyncMock(return_value=reservation),
        ), patch.object(
            api_router.database, "claim_mobile_payment_creation", new=AsyncMock(return_value=True),
        ), patch.object(
            api_router.database, "save_mobile_payment_request", new=AsyncMock(return_value=True),
        ), patch(
            "payments.create_yookassa_payment", new=AsyncMock(return_value={
                "payment_url": "https://pay.example.invalid/checkout",
                "payment_id": "legacy-mobile-invoice", "status": "pending",
            }),
        ) as create_payment:
            response = self.client.post(
                "/api/v1/payment/create",
                json={
                    "plan_code": "1m", "devices": 5,
                    "request_id": "legacy_mobile_123456",
                    "provider": "yookassa",
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        metadata = create_payment.await_args.kwargs["extra_metadata"]
        self.assertEqual(metadata["mobile_api_checkout"], "1")
        self.assertNotIn("mobile_v2", metadata)

    def test_create_rejects_client_supplied_price_or_device_fields(self):
        response = self.client.post(
            "/api/v1/mobile/v2/payment/create",
            json={
                "plan_code": "1m_d5", "request_id": "request_12345678",
                "provider": "yookassa", "devices": 10, "amount_rub": 1,
            },
        )
        self.assertEqual(response.status_code, 422)

    def test_foreign_invoice_is_not_visible_to_current_user(self):
        with patch.object(
            api_router.database, "get_mobile_payment_record", new=AsyncMock(return_value={
                "user_id": 123, "status": "success",
            }),
        ):
            response = self.client.get(
                "/api/v1/mobile/v2/payment/check",
                params={"invoice_id": "test-invoice-foreign", "provider": "yookassa"},
            )
        self.assertEqual(response.status_code, 404)

    def test_provider_success_without_fulfillment_record_does_not_activate(self):
        with patch.object(
            api_router.database, "get_mobile_payment_record", new=AsyncMock(return_value={
                "user_id": 987654321, "status": "pending",
            }),
        ), patch(
            "payments.get_yookassa_payment_status", new=AsyncMock(return_value="succeeded"),
        ):
            response = self.client.get(
                "/api/v1/mobile/v2/payment/check",
                params={"invoice_id": "test-invoice-pending", "provider": "yookassa"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "processing")
        self.assertFalse(response.json()["is_active"])



    def test_mobile_whitelist_catalog_uses_server_package_prices_without_subscription_guard(self):
        with patch.dict(os.environ, {"MOBILE_V2_WEBHOOK_GUARD_ENABLED": "0"}):
            response = self.client.get("/api/v1/mobile/v2/whitelist/packages")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["purchase_enabled"])
        self.assertEqual(
            {item["package_gb"]: item["price_rub"] for item in payload["packages"]},
            {10: 39, 20: 69, 50: 139, 100: 249},
        )

    def test_mobile_whitelist_checkout_reuses_durable_package_order(self):
        order = {
            "payment_url": "https://pay.example.invalid/whitelist",
            "provider_payment_id": "whitelist-provider-invoice",
            "status": "pending",
            "amount_rub": 69,
        }
        with (
            patch.dict(os.environ, {"MOBILE_V2_WEBHOOK_GUARD_ENABLED": "0"}),
            patch.object(api_router.database, "is_account_tombstoned", new=AsyncMock(return_value=False)),
            patch.object(api_router.database, "has_active_subscription", new=AsyncMock(return_value=True)),
            patch(
                "whitelist_packages.create_checkout_invoice",
                new=AsyncMock(return_value=order),
            ) as create_order,
        ):
            response = self.client.post(
                "/api/v1/mobile/v2/whitelist/payment/create",
                json={
                    "package_gb": 20,
                    "request_id": "allowlist_request_123",
                    "provider": "yookassa",
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["payment_url"], order["payment_url"])
        self.assertEqual(response.json()["provider"], "yookassa")
        self.assertEqual(response.json()["price_rub"], 69)
        self.assertEqual(create_order.await_args.args[:4], (None, 987654321, 20, "yookassa"))
        self.assertEqual(
            create_order.await_args.kwargs["return_url"],
            f"bymevpn://whitelist-payment?order_id={response.json()['order_id']}",
        )

    def test_mobile_plan_checkout_returns_to_app_deep_link(self):
        with patch(
            "api_router.api_create_payment",
            new=AsyncMock(return_value={"payment_url": "https://pay.example.invalid/plan"}),
        ) as create_payment:
            response = self.client.post(
                "/api/v1/mobile/v2/payment/create",
                json={"plan_code": "3m_d5", "request_id": "return_plan_req_123", "provider": "yookassa"},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            create_payment.await_args.kwargs["return_url"],
            "bymevpn://payment?plan=3m_d5&days=90",
        )

    def test_mobile_whitelist_checkout_rejects_telegram_based_provider(self):
        with patch.dict(os.environ, {"MOBILE_V2_WEBHOOK_GUARD_ENABLED": "1"}):
            response = self.client.post(
                "/api/v1/mobile/v2/whitelist/payment/create",
                json={
                    "package_gb": 10,
                    "request_id": "allowlist_request_123",
                    "provider": "crypto",
                },
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn("ЮKassa", response.text)

    def test_mobile_whitelist_checkout_requires_active_subscription(self):
        with (
            patch.object(api_router.database, "is_account_tombstoned", new=AsyncMock(return_value=False)),
            patch.object(api_router.database, "has_active_subscription", new=AsyncMock(return_value=False)),
            patch("whitelist_packages.create_checkout_invoice", new=AsyncMock()) as create_order,
        ):
            response = self.client.post(
                "/api/v1/mobile/v2/whitelist/payment/create",
                json={
                    "package_gb": 10,
                    "request_id": "allowlist_request_123",
                    "provider": "yookassa",
                },
            )
        self.assertEqual(response.status_code, 403)
        create_order.assert_not_awaited()

    def test_mobile_whitelist_order_status_is_owner_scoped(self):
        with patch(
            "whitelist_packages.get_order",
            new=AsyncMock(return_value={
                "user_id": 123, "status": "fulfilled",
                "package_gb": 20, "amount_rub": 69,
                "subscription_url": "https://sub.example.invalid/profile",
            }),
        ):
            response = self.client.get(
                "/api/v1/mobile/v2/whitelist/payment/check",
                params={"order_id": "a" * 32},
            )
        self.assertEqual(response.status_code, 404)

    def test_mobile_paid_trial_checkout_uses_existing_claim_and_provider_flow(self):
        with (
            patch.object(api_router.database, "is_account_tombstoned", new=AsyncMock(return_value=False)),
            patch.object(
                api_router.database, "get_trial_claim_reservation",
                new=AsyncMock(return_value={"claim_id": "claim_mobile_trial_123"}),
            ),
            patch.object(
                api_router.database, "begin_trial_claim_checkout",
                new=AsyncMock(return_value={"newly_created": True, "status": "creating"}),
            ),
            patch(
                "handlers.buy._create_yookassa_checkout_link",
                new=AsyncMock(return_value=("https://pay.example.invalid/trial", False, "trial-invoice-123")),
            ) as create_checkout,
            patch.object(
                api_router.database, "finish_trial_claim_checkout",
                new=AsyncMock(return_value=True),
            ) as finish_checkout,
        ):
            response = self.client.post(
                "/api/v1/mobile/v2/trial/payment/create",
                json={"request_id": "paid_trial_request_123", "provider": "yookassa", "auto_renew_consent": True},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["payment_url"], "https://pay.example.invalid/trial")
        self.assertEqual(response.json()["invoice_id"], "trial-invoice-123")
        self.assertEqual(finish_checkout.await_args.kwargs["provider_payment_id"], "trial-invoice-123")
        params = create_checkout.await_args.args[1]
        self.assertEqual(params["return_url"], "bymevpn://payment?plan=paid_trial&days=7")
        self.assertEqual(
            (params["price_rub"], params["days"], params["months"], params["devices"]),
            (10, 7, 1, 2),
        )
        self.assertTrue(params["paid_trial"])
        self.assertTrue(params["autorenew_enabled"])
        self.assertEqual(finish_checkout.await_args.args[2], "yookassa")

    def test_mobile_paid_trial_rejects_telegram_based_provider(self):
        with patch.dict(os.environ, {"MOBILE_V2_WEBHOOK_GUARD_ENABLED": "1"}):
            response = self.client.post(
                "/api/v1/mobile/v2/trial/payment/create",
                json={
                    "request_id": "paid_trial_request_123",
                    "provider": "crypto",
                },
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn("ЮKassa", response.text)

    def test_mobile_paid_trial_can_be_purchased_without_auto_renew_consent(self):
        with (
            patch.dict(os.environ, {"MOBILE_V2_WEBHOOK_GUARD_ENABLED": "1"}),
            patch.object(api_router.database, "is_account_tombstoned", new=AsyncMock(return_value=False)),
            patch.object(
                api_router.database, "get_trial_claim_reservation",
                new=AsyncMock(return_value={"claim_id": "claim_mobile_trial_123"}),
            ),
            patch.object(
                api_router.database, "begin_trial_claim_checkout",
                new=AsyncMock(return_value={"newly_created": True, "status": "creating"}),
            ),
            patch(
                "handlers.buy._create_yookassa_checkout_link",
                new=AsyncMock(return_value=("https://pay.example.invalid/trial", False, "trial-no-renew")),
            ) as create_checkout,
            patch.object(
                api_router.database, "finish_trial_claim_checkout",
                new=AsyncMock(return_value=True),
            ),
        ):
            response = self.client.post(
                "/api/v1/mobile/v2/trial/payment/create",
                json={"request_id": "paid_trial_request_123", "provider": "yookassa"},
            )
        self.assertEqual(response.status_code, 200, response.text)
        params = create_checkout.await_args.args[1]
        self.assertFalse(params["autorenew_enabled"])
        self.assertFalse(response.json()["auto_renew"])

    def test_mobile_paid_trial_checkout_rejects_repeated_claim_without_second_invoice(self):
        with (
            patch.dict(os.environ, {"MOBILE_V2_WEBHOOK_GUARD_ENABLED": "1"}),
            patch.object(api_router.database, "is_account_tombstoned", new=AsyncMock(return_value=False)),
            patch.object(
                api_router.database, "get_trial_claim_reservation",
                new=AsyncMock(return_value={"claim_id": "claim_mobile_trial_123"}),
            ),
            patch.object(
                api_router.database, "begin_trial_claim_checkout",
                new=AsyncMock(return_value={"newly_created": False, "status": "creating"}),
            ),
            patch("handlers.buy._create_yookassa_checkout_link", new=AsyncMock()) as create_checkout,
        ):
            response = self.client.post(
                "/api/v1/mobile/v2/trial/payment/create",
                json={"request_id": "paid_trial_request_123", "provider": "yookassa", "auto_renew_consent": True},
            )
        self.assertEqual(response.status_code, 409)
        create_checkout.assert_not_awaited()


if __name__ == "__main__":
    unittest.main(verbosity=2)
