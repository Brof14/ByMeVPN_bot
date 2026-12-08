"""Provisioning and link fallbacks when a configured inbound was removed."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import xui_client


UUID = "11111111-1111-1111-1111-111111111111"


class TestProvisioningWithRemovedInbound(unittest.IsolatedAsyncioTestCase):
    async def test_removed_inbound_is_skipped_and_existing_inbounds_still_provision(self):
        api = SimpleNamespace(client=SimpleNamespace(add=AsyncMock(), get_by_email=AsyncMock()))
        added = []

        async def call(func, *args, **kwargs):
            if func is api.client.add:
                inbound_id = args[0]
                if inbound_id == 81:
                    raise ValueError(
                        "Response status is not successful, message: "
                        "Something went wrong (inbound 81: record not found)"
                    )
                added.append(inbound_id)
                return True
            if func is api.client.get_by_email:
                return SimpleNamespace(uuid=UUID)
            raise AssertionError(f"unexpected panel call: {func!r}")

        with (
            patch.object(xui_client, "XUI_INBOUND_IDS", [81, 85]),
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._find_client_uuid", new=AsyncMock(return_value=None)),
            patch("xui_client._api_call_with_retry", new=call),
            patch("xui_client.set_xui_client_limits", new=AsyncMock(return_value=True)),
            patch("xui_client.uuid_lib.uuid4", return_value=UUID),
        ):
            result = await xui_client.create_xui_user(
                12345, days=30, limit_ip=0, limit_hwid=2,
            )

        self.assertIsNotNone(result)
        self.assertTrue(result["created_new_client"])
        self.assertEqual(result["uuid"], UUID)
        self.assertEqual(added, [85])

    async def test_failure_on_an_existing_inbound_fails_closed(self):
        api = SimpleNamespace(client=SimpleNamespace(add=AsyncMock(), get_by_email=AsyncMock()))

        async def call(func, *args, **kwargs):
            if func is api.client.add:
                if args[0] == 81:
                    raise ValueError("inbound 81: record not found")
                raise RuntimeError("panel write failed")
            raise AssertionError(f"unexpected panel call: {func!r}")

        with (
            patch.object(xui_client, "XUI_INBOUND_IDS", [81, 85]),
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._find_client_uuid", new=AsyncMock(return_value=None)),
            patch("xui_client._api_call_with_retry", new=call),
            patch("xui_client.set_xui_client_limits", new=AsyncMock(return_value=True)),
            patch("xui_client.uuid_lib.uuid4", return_value=UUID),
        ):
            result = await xui_client.create_xui_user(12345, days=30, limit_ip=0)

        self.assertIsNone(result)

    async def test_absence_check_treats_removed_inbound_as_empty(self):
        async def get_by_id(inbound_id):
            if inbound_id == 81:
                raise ValueError("inbound 81: record not found")
            return SimpleNamespace(client_stats=[])

        api = SimpleNamespace(inbound=SimpleNamespace(get_by_id=get_by_id))

        async def call(func, *args, **kwargs):
            return await func(*args, **kwargs)

        with (
            patch.object(xui_client, "XUI_INBOUND_IDS", [81, 85]),
            patch("xui_client._api_call_with_retry", new=call),
        ):
            self.assertTrue(await xui_client._xui_user_absent_on_all_inbounds(api, "12345"))


class TestPanelShareLinks(unittest.IsolatedAsyncioTestCase):
    async def test_sub_links_api_returns_only_enabled_share_urls(self):
        requested = []
        api = SimpleNamespace(client=SimpleNamespace(_url=lambda path: path))

        async def get_by_email(email):
            return SimpleNamespace(sub_id="abc123")

        class Response:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "success": True,
                    "obj": [
                        "vless://example@host:443?type=grpc#Germany",
                        "",
                        "not-a-link",
                    ],
                }

        async def get(url, headers):
            requested.append(url)
            return Response()

        api.client.get_by_email = get_by_email
        api.client._get = get

        async def call(func, *args, **kwargs):
            return await func(*args, **kwargs)

        with (
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._api_call_with_retry", new=call),
        ):
            links = await xui_client.get_user_server_links(12345)

        self.assertEqual(links, ["vless://example@host:443?type=grpc#Germany"])
        self.assertEqual(requested, ["panel/api/clients/subLinks/abc123"])

    async def test_sub_links_by_sub_id_skips_client_lookup(self):
        requested = []
        api = SimpleNamespace(client=SimpleNamespace(_url=lambda path: path))

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "success": True,
                    "obj": ["vless://example@host:443?type=grpc#Germany"],
                }

        async def get(url, headers):
            requested.append(url)
            return Response()

        api.client._get = get

        async def call(func, *args, **kwargs):
            return await func(*args, **kwargs)

        with (
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._api_call_with_retry", new=call),
        ):
            links = await xui_client.get_sub_server_links("abc123")

        self.assertEqual(links, ["vless://example@host:443?type=grpc#Germany"])
        self.assertEqual(requested, ["panel/api/clients/subLinks/abc123"])

    async def test_sub_links_by_sub_id_reports_api_failure(self):
        with (
            patch("xui_client._get_api", new=AsyncMock(side_effect=RuntimeError("down"))),
        ):
            self.assertIsNone(await xui_client.get_sub_server_links("abc123"))
        self.assertEqual(await xui_client.get_sub_server_links(""), [])


class TestRecoveryInboundScan(unittest.IsolatedAsyncioTestCase):
    async def test_missing_inbounds_are_excluded_from_recovery_scan(self):
        import config
        import subscription_recovery

        def inbound(client_stats):
            return SimpleNamespace(client_stats=client_stats)

        async def get_by_id(inbound_id):
            if inbound_id == 96:
                raise ValueError("inbound 96: record not found")
            if inbound_id == 85:
                return inbound([SimpleNamespace(
                    email="12345",
                    uuid=UUID,
                    sub_id="abc123",
                    expiry_time=1800000000000,
                    enable=True,
                )])
            return inbound([])

        api = SimpleNamespace(inbound=SimpleNamespace(get_by_id=get_by_id))

        async def call(func, *args, **kwargs):
            return await func(*args, **kwargs)

        with (
            patch.object(config, "XUI_INBOUND_IDS", [85, 96, 97]),
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._api_call_with_retry", new=call),
        ):
            inbound_ids, by_inbound = await subscription_recovery._read_inbounds(12345)

        self.assertEqual(inbound_ids, [85, 97])
        self.assertEqual(len(by_inbound[85]), 1)
        self.assertEqual(by_inbound[97], [])


if __name__ == "__main__":
    unittest.main()
