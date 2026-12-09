"""Foreign invoices on a shared YooKassa shop must not alert the owner."""
import os
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import webhook


class TestForeignYooKassaPayment(unittest.IsolatedAsyncioTestCase):
    def test_metadata_classification(self):
        # Our new invoices carry the explicit service marker.
        self.assertTrue(webhook._is_bymevpn_payment_metadata(
            {"service": "bymevpn", "user_id": "1", "days": "30"}
        ))
        # Legacy invoices created before the marker always carry `days`.
        self.assertTrue(webhook._is_bymevpn_payment_metadata({"days": "30"}))
        # Another CMS sharing the merchant account is never ours, even if it
        # happens to include a `days` key.
        self.assertFalse(webhook._is_bymevpn_payment_metadata(
            {"cms_name": "yookassa_sdk_python", "tariff_key": "buy_7d", "days": "7"}
        ))
        self.assertFalse(webhook._is_bymevpn_payment_metadata({}))
        self.assertFalse(webhook._is_bymevpn_payment_metadata(None))

    async def test_foreign_payment_is_skipped_without_alert_or_delivery(self):
        payment = {
            "id": "foreign-payment-1",
            "status": "succeeded",
            "amount": {"value": "10.00", "currency": "RUB"},
            "metadata": {
                "user_id": "8857647259",
                "cms_name": "yookassa_sdk_python",
                "tariff_key": "buy_7d",
            },
        }
        with patch.object(webhook, "is_yookassa_processed", new=AsyncMock(return_value=False)), \
             patch.object(webhook, "deliver_key", new=AsyncMock()) as deliver, \
             patch.object(webhook, "_notify_admin", new=AsyncMock()) as notify:
            await webhook._process_payment(object(), "foreign-payment-1", verified_payment=payment)

        notify.assert_not_awaited()
        deliver.assert_not_awaited()

    async def test_our_payment_with_missing_days_still_alerts(self):
        payment = {
            "id": "our-broken-payment",
            "status": "succeeded",
            "amount": {"value": "89.00", "currency": "RUB"},
            "metadata": {"service": "bymevpn", "user_id": "123", "amount_rub": "89"},
        }
        with patch.object(webhook, "is_yookassa_processed", new=AsyncMock(return_value=False)), \
             patch.object(webhook, "deliver_key", new=AsyncMock()) as deliver, \
             patch.object(webhook, "_notify_admin", new=AsyncMock()) as notify:
            await webhook._process_payment(object(), "our-broken-payment", verified_payment=payment)

        notify.assert_awaited_once()
        deliver.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
