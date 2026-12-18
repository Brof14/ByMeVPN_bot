"""HTTP contract coverage for the retired free-trial endpoint and paid-trial catalog."""
from __future__ import annotations

import os
import secrets
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))

import api_router


class MobileTrialHttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = FastAPI()

        async def authenticated_user():
            return 987654

        self.app.dependency_overrides[api_router._require_trial_user_id] = authenticated_user
        self.app.include_router(api_router.api_router, prefix="/api/v1")
        self.client = AsyncClient(
            transport=ASGITransport(app=self.app), base_url="https://testserver",
        )

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_legacy_free_trial_endpoint_returns_410_without_provisioning(self):
        with (
            patch.object(api_router.database, "reserve_trial_claim", new=AsyncMock()) as reserve,
            patch.object(api_router.database, "complete_trial_claim", new=AsyncMock()) as complete,
            patch("xui_client.create_xui_user", new=AsyncMock()) as create_client,
            patch.object(api_router.database, "add_key", new=AsyncMock()) as add_key,
        ):
            response = await self.client.post(
                "/api/v1/subscription/trial",
                json={"install_id": "test-install-id", "device_model": "test-device"},
                headers={"X-HWID": "test-install-id"},
            )

        self.assertEqual(response.status_code, 410)
        self.assertIn("10 ₽", response.json()["detail"])
        reserve.assert_not_awaited()
        complete.assert_not_awaited()
        create_client.assert_not_awaited()
        add_key.assert_not_awaited()

    async def test_unauthorized_trial_request_is_rejected_before_retired_endpoint(self):
        authenticated_dependency = self.app.dependency_overrides.pop(
            api_router._require_trial_user_id,
        )
        try:
            response = await self.client.post(
                "/api/v1/subscription/trial", json={},
                headers={"X-Correlation-ID": "trial-auth-correlation-1"},
            )
        finally:
            self.app.dependency_overrides[api_router._require_trial_user_id] = authenticated_dependency
        self.assertEqual(response.status_code, 401)

    async def test_public_catalog_advertises_paid_trial_not_free_trial(self):
        response = await self.client.get("/api/v1/plans?devices=2")
        self.assertEqual(response.status_code, 200)
        trial = response.json()["trial"]
        self.assertFalse(trial["available"])
        self.assertEqual(trial["price_rub"], 10)
        self.assertEqual(trial["days"], 7)
        self.assertEqual(trial["devices"], 2)
        self.assertIn("119 ₽", trial["renewal"])
        self.assertEqual(trial["checkout"], "native")
        self.assertEqual(trial["providers"], ["yookassa", "crypto"])

    async def test_mobile_v2_catalog_advertises_paid_trial(self):
        response = await self.client.get("/api/v1/mobile/v2/plans?devices=2")
        self.assertEqual(response.status_code, 200)
        trial = response.json()["trial"]
        self.assertFalse(trial["available"])
        self.assertEqual(trial["code"], "paid_trial")
        self.assertEqual(trial["price_rub"], 10)
        self.assertEqual(trial["days"], 7)
        self.assertEqual(trial["devices"], 2)
        self.assertIn("119 ₽", trial["renewal"])
        self.assertEqual(trial["checkout"], "native")
        self.assertEqual(trial["providers"], ["yookassa", "crypto"])


if __name__ == "__main__":
    unittest.main()
