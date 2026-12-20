"""Regression tests for 3x-ui API pool authentication recovery."""
import asyncio
import os
import sys
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

os.environ.setdefault("DB_FILE", "/tmp/test_xui_client_pool.db")

import xui_client
import device_monitor


class _FakeSession:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class _FakeClientApi:
    def __init__(self, csrf_error=None):
        self.csrf_error = csrf_error
        self.refresh_calls = 0
        self.csrf_token = "pre-login-csrf"
        self.session = "pre-login-session"
        self.cookie_name = "3x-ui"

    async def _get_csrf_token(self):
        self.refresh_calls += 1
        if self.csrf_error:
            raise self.csrf_error
        # 3x-ui 3.12 binds a fresh token and cookie to the authenticated session.
        self.session = "authenticated-session"
        self.csrf_token = "authenticated-csrf"
        return self.csrf_token


class _FakeApi:
    def __init__(self, login_error=None, csrf_error=None):
        self.login_error = login_error
        self.login_calls = 0
        self.session = _FakeSession()
        self.client = _FakeClientApi(csrf_error=csrf_error)
        self.csrf_token = None
        self.cookie_name = None

    async def login(self):
        self.login_calls += 1
        if self.login_error:
            raise self.login_error
        # The SDK keeps the token minted before login until it is refreshed.
        self.csrf_token = "pre-login-csrf"
        self.cookie_name = "3x-ui"


class TestXuiClientPool(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        xui_client._api_pool = None

    def tearDown(self):
        xui_client._api_pool = None

    def test_inbound_labels_use_live_remarks_and_verified_fallbacks(self):
        self.assertEqual(xui_client._inbound_name(12), "🇩🇪Germany-1")
        self.assertEqual(
            xui_client._inbound_name(12, SimpleNamespace(remark="🇩🇪Germany-1 live")),
            "🇩🇪Germany-1 live",
        )
        self.assertEqual(xui_client._inbound_name(999), "ByMeVPN · 999")

    def test_manual_fallback_links_are_generated_only_for_vless(self):
        self.assertTrue(xui_client._is_vless_inbound(SimpleNamespace(protocol="vless")))
        self.assertFalse(xui_client._is_vless_inbound(SimpleNamespace(protocol="hysteria")))

    async def test_strict_client_details_treat_explicit_not_found_as_absence(self):
        api = SimpleNamespace(client=SimpleNamespace(get_by_email=AsyncMock()))
        api.client.get_by_email.side_effect = ValueError("Obtain (record not found)")

        async def passthrough(method, *args, **kwargs):
            return await method(*args, **kwargs)

        with (
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._api_call_with_retry", new=passthrough),
        ):
            result = await xui_client.get_xui_client_details(12345, strict=True)

        self.assertIsNone(result)

    async def test_strict_client_details_still_raises_panel_failures(self):
        async def panel_failure(*_args, **_kwargs):
            raise TimeoutError("panel unavailable")

        api = SimpleNamespace(client=SimpleNamespace(get_by_email=AsyncMock()))
        with (
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._api_call_with_retry", new=panel_failure),
        ):
            with self.assertRaises(TimeoutError):
                await xui_client.get_xui_client_details(12345, strict=True)

    async def test_failed_login_is_not_published_and_next_login_recovers(self):
        failed = _FakeApi(RuntimeError("temporary login failure"))
        recovered = _FakeApi()

        with (
            patch("xui_client.AsyncApi", side_effect=[failed, recovered]),
            patch("xui_client.asyncio.sleep", new=AsyncMock()),
        ):
            api = await xui_client._get_api()

        self.assertIs(api, recovered)
        self.assertIs(xui_client._api_pool, recovered)
        self.assertEqual(failed.login_calls, 1)
        self.assertEqual(recovered.login_calls, 1)
        self.assertEqual(recovered.client.refresh_calls, 1)
        self.assertTrue(failed.session.closed)

    async def test_login_refreshes_csrf_token_for_the_authenticated_session(self):
        candidate = _FakeApi()

        with patch("xui_client.AsyncApi", return_value=candidate):
            api = await xui_client._get_api()

        self.assertIs(api, candidate)
        self.assertIs(xui_client._api_pool, candidate)
        self.assertEqual(candidate.client.refresh_calls, 1)
        self.assertEqual(candidate.csrf_token, "authenticated-csrf")
        self.assertEqual(candidate.session, "authenticated-session")
        self.assertEqual(candidate.cookie_name, "3x-ui")
        self.assertNotEqual(candidate.csrf_token, "pre-login-csrf")

    async def test_csrf_refresh_failure_closes_candidate_and_retries_login(self):
        failed = _FakeApi(csrf_error=RuntimeError("csrf endpoint unavailable"))
        recovered = _FakeApi()

        with (
            patch("xui_client.AsyncApi", side_effect=[failed, recovered]),
            patch("xui_client.asyncio.sleep", new=AsyncMock()),
        ):
            api = await xui_client._get_api()

        self.assertIs(api, recovered)
        self.assertEqual(failed.login_calls, 1)
        self.assertEqual(failed.client.refresh_calls, 1)
        self.assertTrue(failed.session.closed)
        self.assertEqual(recovered.client.refresh_calls, 1)
        self.assertEqual(recovered.csrf_token, "authenticated-csrf")

    async def test_authentication_error_invalidates_cached_pool(self):
        cached = _FakeApi()
        xui_client._api_pool = cached

        async def unauthorized():
            raise RuntimeError("HTTP 401 Unauthorized")

        with self.assertRaisesRegex(RuntimeError, "401 Unauthorized"):
            await xui_client._api_call_with_retry(unauthorized)

        self.assertIsNone(xui_client._api_pool)

    async def test_invalidation_reconnects_with_a_fresh_csrf_bound_session(self):
        xui_client._api_pool = _FakeApi()

        async def csrf_rejected():
            raise RuntimeError("HTTP 403 CSRF validation failed")

        with self.assertRaisesRegex(RuntimeError, "CSRF"):
            await xui_client._api_call_with_retry(csrf_rejected)

        self.assertIsNone(xui_client._api_pool)

        recovered = _FakeApi()
        with patch("xui_client.AsyncApi", return_value=recovered):
            api = await xui_client._get_api()

        self.assertIs(api, recovered)
        self.assertEqual(recovered.client.refresh_calls, 1)
        self.assertEqual(recovered.csrf_token, "authenticated-csrf")
        self.assertEqual(recovered.session, "authenticated-session")

    async def test_existing_client_update_failure_never_falls_through_to_add(self):
        """A found UUID must not be re-added when safe update fails."""
        api = object()
        with (
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._find_client_uuid", new=AsyncMock(return_value="stable-uuid")),
            patch("xui_client._find_client_sub_id", new=AsyncMock(return_value="stable-sub-id")),
            patch("xui_client.update_xui_user", new=AsyncMock(return_value=None)),
            patch("xui_client._api_call_with_retry", new=AsyncMock()) as api_call,
        ):
            result = await xui_client.create_xui_user(12345, days=30, limit_ip=5)

        self.assertIsNone(result)
        api_call.assert_not_awaited()

    async def test_device_limit_update_changes_hwid_and_keeps_ip_unlimited(self):
        state = {"client": {"id": 42, "uuid": "ae72d624-2ffe-44d0-8415-21d48d357c61", "email": "123", "limitIp": 2, "limitHwid": 0, "totalGB": 0, "allowedIPs": "10.0.0.2/32, 2001:db8::2/128", "custom": "preserve"}}

        class Response:
            def __init__(self, data):
                self.data = data

            def raise_for_status(self):
                return None

            def json(self):
                return self.data

        class ClientApi:
            def _url(self, path):
                return path

            async def _get(self, url, headers):
                return Response({"success": True, "obj": {"client": dict(state["client"])}})

            async def _post(self, url, headers, payload):
                if not isinstance(payload.get("id"), str):
                    raise ValueError("id must be a string")
                if not isinstance(payload.get("allowedIPs"), list):
                    raise ValueError("allowedIPs must be a list")
                state["client"] = dict(payload)
                return Response({"success": True})

        api = SimpleNamespace(client=ClientApi())
        with patch("xui_client._get_api", new=AsyncMock(return_value=api)):
            result = await xui_client.set_xui_client_limits(123, limit_ip=0, limit_hwid=5)

        self.assertTrue(result)
        self.assertEqual(state["client"]["limitIp"], 0)
        self.assertEqual(state["client"]["limitHwid"], 5)
        self.assertEqual(state["client"]["custom"], "preserve")
        self.assertEqual(state["client"]["id"], "ae72d624-2ffe-44d0-8415-21d48d357c61")
        self.assertEqual(state["client"]["allowedIPs"], ["10.0.0.2/32", "2001:db8::2/128"])

    async def test_client_lookup_fallback_scans_configured_inbounds(self):
        client = SimpleNamespace(get_by_email=AsyncMock(return_value=None))
        inbound = SimpleNamespace(
            get_by_id=AsyncMock(side_effect=[
                SimpleNamespace(client_stats=[]),
                SimpleNamespace(client_stats=[SimpleNamespace(email="123", uuid="stable-uuid")]),
            ])
        )
        api = SimpleNamespace(client=client, inbound=inbound)

        async def passthrough(method, *args, **kwargs):
            return await method(*args, **kwargs)

        with (
            patch("xui_client.XUI_INBOUND_IDS", [12, 15]),
            patch("xui_client._api_call_with_retry", new=passthrough),
        ):
            found = await xui_client._find_client_uuid(api, "123")

        self.assertEqual(found, "stable-uuid")
        self.assertEqual(
            [call.args[0] for call in inbound.get_by_id.await_args_list],
            [12, 15],
        )

    async def test_hwid_delete_is_verified_and_stale_button_is_idempotent(self):
        device = {"id": 42}
        listed = [
            {"devices": [device], "limit_hwid": 2, "limit_ip": 0},
            {"devices": [], "limit_hwid": 2, "limit_ip": 0},
        ]

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"success": True}

        client = SimpleNamespace(
            _url=lambda path: path,
            cookies={"3x-ui": "session-cookie"},
            use_tls_verify=True,
            custom_certificate_path="/tmp/test-ca.pem",
            _generate_headers=lambda headers: {**headers, "X-CSRF-Token": "test-csrf"},
        )
        api = SimpleNamespace(client=client)

        class HttpClient:
            def __init__(self, **kwargs):
                self.options = kwargs

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def delete(self, url, *, headers):
                self.url = url
                self.headers = headers
                return Response()

        async def passthrough(func, *args, **kwargs):
            return await func(*args, **kwargs)

        with (
            patch("xui_client.get_xui_devices", new=AsyncMock(side_effect=listed)) as get_devices,
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._api_call_with_retry", new=passthrough),
            patch("xui_client.httpx.AsyncClient", HttpClient),
        ):
            self.assertTrue(await xui_client.delete_xui_hwid_device(123, 42))

        self.assertEqual(get_devices.await_count, 2)
        self.assertEqual(client.cookies, {"3x-ui": "session-cookie"})

        with (
            patch("xui_client.get_xui_devices", new=AsyncMock(return_value={
                "devices": [], "limit_hwid": 2, "limit_ip": 0,
            })),
            patch("xui_client._get_api", new=AsyncMock()) as get_api,
        ):
            self.assertTrue(await xui_client.delete_xui_hwid_device(123, 42))
        get_api.assert_not_awaited()

    async def test_hwid_delete_returns_false_when_panel_keeps_device(self):
        client = SimpleNamespace(
            _url=lambda path: path,
            cookies={}, use_tls_verify=True, custom_certificate_path=None,
            _generate_headers=lambda headers: headers,
        )
        api = SimpleNamespace(client=client)

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"success": True}

        class HttpClient:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return None
            async def delete(self, url, *, headers): return Response()

        async def passthrough(func, *args, **kwargs):
            return await func(*args, **kwargs)

        with (
            patch("xui_client.get_xui_devices", new=AsyncMock(return_value={
                "devices": [{"id": 42}], "limit_hwid": 2, "limit_ip": 0,
            })),
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._api_call_with_retry", new=passthrough),
            patch("xui_client.asyncio.sleep", new=AsyncMock()),
            patch("xui_client.httpx.AsyncClient", HttpClient),
        ):
            self.assertFalse(await xui_client.delete_xui_hwid_device(123, 42))

    async def test_hwid_delete_sends_authenticated_delete_with_panel_tls_settings(self):
        device = {"id": 42}
        class Response:
            def raise_for_status(self): return None
            def json(self): return {"success": True}
        class HttpClient:
            instances = []
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.__class__.instances.append(self)
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return None
            async def delete(self, url, *, headers):
                self.url, self.headers = url, headers
                return Response()
        client_api = SimpleNamespace(
            _url=lambda path: f"https://panel.invalid/{path}",
            cookies={"session": "cookie"}, use_tls_verify=True,
            custom_certificate_path="/etc/ssl/test-ca.pem",
            _generate_headers=lambda headers: {**headers, "Authorization": "Bearer mock"},
        )
        api = SimpleNamespace(client=client_api)
        async def passthrough(func, *args, **kwargs): return await func(*args, **kwargs)
        with (
            patch("xui_client.get_xui_devices", new=AsyncMock(side_effect=[
                {"devices": [device], "limit_hwid": 2, "limit_ip": 0},
                {"devices": [], "limit_hwid": 2, "limit_ip": 0},
            ])),
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._api_call_with_retry", new=passthrough),
            patch("xui_client.httpx.AsyncClient", HttpClient),
        ):
            self.assertTrue(await xui_client.delete_xui_hwid_device(123, 42))
        options = HttpClient.instances[-1].kwargs
        self.assertEqual(options["cookies"], {"session": "cookie"})
        self.assertEqual(options["verify"], "/etc/ssl/test-ca.pem")
        self.assertEqual(options["timeout"], 15.0)

    async def test_hwid_delete_unblocks_selected_device_before_removing_it(self):
        device = {"id": 42, "blocked": True}

        class Response:
            def raise_for_status(self): return None
            def json(self): return {"success": True}

        class HttpClient:
            calls = []
            def __init__(self, **kwargs): self.kwargs = kwargs
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return None
            async def post(self, url, *, headers, json):
                self.__class__.calls.append(("POST", url, json))
                return Response()
            async def delete(self, url, *, headers):
                self.__class__.calls.append(("DELETE", url, None))
                return Response()

        client_api = SimpleNamespace(
            _url=lambda path: f"https://panel.invalid/{path}",
            cookies={"session": "cookie"}, use_tls_verify=True,
            custom_certificate_path=None,
            _generate_headers=lambda headers: {**headers, "Authorization": "Bearer mock"},
        )
        api = SimpleNamespace(client=client_api)

        async def passthrough(func, *args, **kwargs):
            return await func(*args, **kwargs)

        with (
            patch("xui_client.get_xui_devices", new=AsyncMock(side_effect=[
                {"devices": [device], "limit_hwid": 2, "limit_ip": 0},
                {"devices": [], "limit_hwid": 2, "limit_ip": 0},
            ])),
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._api_call_with_retry", new=passthrough),
            patch("xui_client.httpx.AsyncClient", HttpClient),
        ):
            self.assertTrue(await xui_client.delete_xui_hwid_device(123, 42))

        self.assertEqual(len(HttpClient.calls), 2)
        self.assertEqual(HttpClient.calls[0][0], "POST")
        self.assertTrue(HttpClient.calls[0][1].endswith("/panel/api/clients/hwids/123/42/block"))
        self.assertEqual(HttpClient.calls[0][2], {"blocked": False})
        self.assertEqual(HttpClient.calls[1][0], "DELETE")
        self.assertTrue(HttpClient.calls[1][1].endswith("/panel/api/clients/hwids/123/42"))

    async def test_hwid_delete_uses_legacy_clear_only_for_the_sole_device(self):
        device = {"id": 42, "blocked": False}

        class Response:
            def __init__(self, url, status=200):
                self.request = xui_client.httpx.Request("DELETE", url)
                self.response = xui_client.httpx.Response(status, request=self.request)
            def raise_for_status(self): self.response.raise_for_status()
            def json(self): return {"success": True}

        class HttpClient:
            calls = []
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return None
            async def delete(self, url, *, headers):
                self.__class__.calls.append(url)
                return Response(url, 404 if url.endswith("/42") else 200)

        client_api = SimpleNamespace(
            _url=lambda path: f"https://panel.invalid/{path}",
            cookies={}, use_tls_verify=True, custom_certificate_path=None,
            _generate_headers=lambda headers: headers,
        )
        api = SimpleNamespace(client=client_api)

        async def passthrough(func, *args, **kwargs):
            return await func(*args, **kwargs)

        with (
            patch("xui_client.get_xui_devices", new=AsyncMock(side_effect=[
                {"devices": [device], "limit_hwid": 2, "limit_ip": 0},
                {"devices": [device], "limit_hwid": 2, "limit_ip": 0},
                {"devices": [], "limit_hwid": 2, "limit_ip": 0},
            ])),
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._api_call_with_retry", new=passthrough),
            patch("xui_client.httpx.AsyncClient", HttpClient),
        ):
            self.assertTrue(await xui_client.delete_xui_hwid_device(123, 42))

        self.assertEqual(
            HttpClient.calls,
            [
                "https://panel.invalid/panel/api/clients/hwids/123/42",
                "https://panel.invalid/panel/api/clients/hwids/123",
            ],
        )

    async def test_hwid_delete_can_clear_sole_device_after_unblocking_on_legacy_panel(self):
        blocked_device = {"id": 42, "blocked": True}
        unblocked_device = {"id": 42, "blocked": False}

        class Response:
            def __init__(self, url, status=200):
                self.request = xui_client.httpx.Request("DELETE", url)
                self.response = xui_client.httpx.Response(status, request=self.request)
            def raise_for_status(self): self.response.raise_for_status()
            def json(self): return {"success": True}

        class PostResponse:
            def raise_for_status(self): return None
            def json(self): return {"success": True}

        class HttpClient:
            calls = []
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return None
            async def post(self, url, *, headers, json):
                self.__class__.calls.append(("POST", url, json))
                return PostResponse()
            async def delete(self, url, *, headers):
                self.__class__.calls.append(("DELETE", url, None))
                return Response(url, 404 if url.endswith("/42") else 200)

        client_api = SimpleNamespace(
            _url=lambda path: f"https://panel.invalid/{path}",
            cookies={}, use_tls_verify=True, custom_certificate_path=None,
            _generate_headers=lambda headers: headers,
        )
        api = SimpleNamespace(client=client_api)

        async def passthrough(func, *args, **kwargs):
            return await func(*args, **kwargs)

        with (
            patch("xui_client.get_xui_devices", new=AsyncMock(side_effect=[
                {"devices": [blocked_device], "limit_hwid": 2, "limit_ip": 0},
                {"devices": [unblocked_device], "limit_hwid": 2, "limit_ip": 0},
                {"devices": [], "limit_hwid": 2, "limit_ip": 0},
            ])),
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._api_call_with_retry", new=passthrough),
            patch("xui_client.httpx.AsyncClient", HttpClient),
        ):
            self.assertTrue(await xui_client.delete_xui_hwid_device(123, 42))

        self.assertEqual(HttpClient.calls[0][0], "POST")
        self.assertEqual(HttpClient.calls[0][2], {"blocked": False})
        self.assertEqual(HttpClient.calls[1][0], "DELETE")
        self.assertEqual(
            HttpClient.calls[2],
            ("DELETE", "https://panel.invalid/panel/api/clients/hwids/123", None),
        )

    async def test_hwid_delete_never_clears_multiple_devices_on_an_older_panel(self):
        devices = [
            {"id": 42, "blocked": False},
            {"id": 43, "blocked": False},
        ]

        class Response:
            def __init__(self, url):
                self.request = xui_client.httpx.Request("DELETE", url)
                self.response = xui_client.httpx.Response(404, request=self.request)
            def raise_for_status(self): self.response.raise_for_status()
            def json(self): return {"success": True}

        class HttpClient:
            calls = []
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return None
            async def delete(self, url, *, headers):
                self.__class__.calls.append(url)
                return Response(url)

        client_api = SimpleNamespace(
            _url=lambda path: f"https://panel.invalid/{path}",
            cookies={}, use_tls_verify=True, custom_certificate_path=None,
            _generate_headers=lambda headers: headers,
        )
        api = SimpleNamespace(client=client_api)

        async def passthrough(func, *args, **kwargs):
            return await func(*args, **kwargs)

        with (
            patch("xui_client.get_xui_devices", new=AsyncMock(side_effect=[
                {"devices": devices, "limit_hwid": 5, "limit_ip": 0},
                {"devices": devices, "limit_hwid": 5, "limit_ip": 0},
            ])),
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._api_call_with_retry", new=passthrough),
            patch("xui_client.httpx.AsyncClient", HttpClient),
        ):
            with self.assertRaises(xui_client.XuiHwidDeleteUnsupported):
                await xui_client.delete_xui_hwid_device(123, 42)

        self.assertEqual(len(HttpClient.calls), 1)
        self.assertTrue(HttpClient.calls[0].endswith("/panel/api/clients/hwids/123/42"))

    async def test_new_device_notice_explains_full_limit_but_not_unlimited(self):
        user_id = 123
        key = {"id": 7, "expiry": int(time.time()) + 3600}
        device = {"id": 42, "model": "Test phone", "os": "Android", "os_version": "15"}
        bot = SimpleNamespace(send_message=AsyncMock())

        async def run(limit):
            bot.send_message.reset_mock()
            with (
                patch("device_monitor.get_user_keys", new=AsyncMock(return_value=[key])),
                patch("device_monitor.get_xui_devices", new=AsyncMock(return_value={
                    "devices": [device] if limit else [device],
                    "limit_hwid": limit,
                    "limit_ip": 0,
                })),
                patch("device_monitor.remember_hwid_devices", new=AsyncMock(return_value=[device])),
                patch("device_monitor.mark_hwid_device_notified", new=AsyncMock()),
            ):
                await device_monitor._check_user(bot, user_id, asyncio.Semaphore(1))
            return bot.send_message.await_args.args[1]

        self.assertIn("Лимит тарифа: <b>1 устройство</b>", await run(1))
        self.assertNotIn("Лимит тарифа:", await run(0))


class TestDeleteXuiUser(unittest.IsolatedAsyncioTestCase):
    def _api(self):
        return SimpleNamespace(client=SimpleNamespace(delete=AsyncMock()))

    async def test_delete_stops_after_first_verified_absence(self):
        api = self._api()

        async def passthrough(func, *args, **kwargs):
            return await func(*args, **kwargs)

        with (
            patch.object(xui_client, "XUI_INBOUND_IDS", [81, 82, 83]),
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._find_client_uuid", new=AsyncMock(return_value="uuid-1")),
            patch(
                "xui_client._xui_user_absent_on_all_inbounds",
                new=AsyncMock(return_value=True),
            ) as verify,
            patch("xui_client._api_call_with_retry", new=passthrough),
        ):
            self.assertTrue(await xui_client.delete_xui_user(123))

        self.assertEqual(api.client.delete.await_count, 1)
        self.assertEqual(verify.await_count, 1)

    async def test_delete_tries_next_inbound_when_readback_still_present(self):
        api = self._api()

        async def passthrough(func, *args, **kwargs):
            return await func(*args, **kwargs)

        with (
            patch.object(xui_client, "XUI_INBOUND_IDS", [81, 82, 83]),
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._find_client_uuid", new=AsyncMock(return_value="uuid-1")),
            patch(
                "xui_client._xui_user_absent_on_all_inbounds",
                new=AsyncMock(side_effect=[False, True]),
            ),
            patch("xui_client._api_call_with_retry", new=passthrough),
        ):
            self.assertTrue(await xui_client.delete_xui_user(123))

        self.assertEqual(api.client.delete.await_count, 2)

    async def test_delete_fails_closed_when_panel_never_confirms(self):
        api = self._api()

        async def passthrough(func, *args, **kwargs):
            return await func(*args, **kwargs)

        with (
            patch.object(xui_client, "XUI_INBOUND_IDS", [81, 82, 83]),
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._find_client_uuid", new=AsyncMock(return_value="uuid-1")),
            patch(
                "xui_client._xui_user_absent_on_all_inbounds",
                new=AsyncMock(return_value=False),
            ),
            patch("xui_client._api_call_with_retry", new=passthrough),
        ):
            self.assertFalse(await xui_client.delete_xui_user(123))

        self.assertEqual(api.client.delete.await_count, 3)

    async def test_delete_without_configured_inbounds_never_calls_panel(self):
        with (
            patch.object(xui_client, "XUI_INBOUND_IDS", []),
            patch("xui_client._get_api", new=AsyncMock()) as get_api,
        ):
            self.assertFalse(await xui_client.delete_xui_user(123))

        get_api.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()


class TestXuiTrafficQuotaUnits(unittest.IsolatedAsyncioTestCase):
    async def test_client_update_translates_whole_gb_to_panel_bytes(self):
        import uuid

        email = "wl_123_profile"
        client_uuid = str(uuid.uuid4())
        stored = {
            "email": email,
            "id": 42,
            "uuid": client_uuid,
            "subId": "profile-sub-id",
            "totalGB": 10 * (1024 ** 3),
            "allowedIPs": [],
            "enable": True,
        }
        calls = []

        class Response:
            def raise_for_status(self):
                return None
            def json(self):
                return {"success": True, "obj": {"client": dict(stored)}}

        class ClientApi:
            def _url(self, path):
                return "https://panel.invalid/" + path
            async def _get(self, url, headers):
                calls.append(("GET", url))
                return Response()
            async def _post(self, url, headers, payload):
                calls.append(("POST", url, dict(payload)))
                stored.update(payload)
                return Response()

        api = SimpleNamespace(client=ClientApi())

        async def passthrough(func, *args, **kwargs):
            return await func(*args, **kwargs)

        with (
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._api_call_with_retry", new=passthrough),
        ):
            self.assertTrue(
                await xui_client.update_xui_client_settings(email, total_gb=20, enable=True)
            )

        update = next(item[2] for item in calls if item[0] == "POST")
        self.assertEqual(update["totalGB"], 20 * (1024 ** 3))
        self.assertEqual(stored["totalGB"], 20 * (1024 ** 3))

    async def test_complimentary_one_and_three_gb_quotas_are_accepted(self):
        for quota_gb in (1, 3):
            with self.subTest(quota_gb=quota_gb):
                api_lookup = AsyncMock(side_effect=RuntimeError("test panel offline"))
                with patch("xui_client._get_api", new=api_lookup):
                    result = await xui_client.create_xui_data_package(
                        123, f"free-white-list-{quota_gb}", quota_gb,
                    )
                self.assertIsNone(result)
                api_lookup.assert_awaited_once()

    async def test_missing_existing_white_list_profile_fails_closed_instead_of_creating_a_second(self):
        inbound = SimpleNamespace(client_stats=[])
        client = SimpleNamespace(
            get_by_email=AsyncMock(),
            add=AsyncMock(),
        )
        api = SimpleNamespace(
            inbound=SimpleNamespace(get_by_id=AsyncMock(return_value=inbound)),
            client=client,
        )
        with (
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("whitelist_packages.get_latest_fulfilled_order_for_user", new=AsyncMock(return_value={
                "panel_email": "wl_123_existing",
                "subscription_url": "https://sub.example/sub/existing",
            })),
            patch("xui_client.get_xui_client_traffic_by_email", new=AsyncMock()) as traffic,
        ):
            result = await xui_client.create_xui_data_package(123, "new-bonus", 3)

        self.assertIsNone(result)
        client.get_by_email.assert_not_awaited()
        client.add.assert_not_awaited()
        traffic.assert_not_awaited()

    async def test_new_white_list_profile_is_created_with_byte_quota(self):
        import uuid
        import hashlib

        user_id, payment_id, package_gb = 123, "white-list-payment-123", 10
        email = "wl_123_" + hashlib.sha256(payment_id.encode()).hexdigest()[:16]
        client_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"bymevpn:whitelist:{payment_id}"))
        sub_id = hashlib.sha256(f"bymevpn-sub:{payment_id}".encode()).hexdigest()[:16]
        added = []
        reads = [
            ValueError("record not found"),
            SimpleNamespace(
                uuid=client_uuid, sub_id=sub_id, total_gb=package_gb * (1024 ** 3),
                enable=True,
            ),
        ]

        class ClientModel:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        class ClientApi:
            async def get_by_email(self, requested_email):
                value = reads.pop(0)
                if isinstance(value, Exception):
                    raise value
                return value
            async def add(self, inbound_id, clients):
                added.append((inbound_id, clients))

        inbound = SimpleNamespace(client_stats=[])
        api = SimpleNamespace(
            inbound=SimpleNamespace(get_by_id=AsyncMock(return_value=inbound)),
            client=ClientApi(),
        )

        async def passthrough(func, *args, **kwargs):
            return await func(*args, **kwargs)

        with (
            patch("xui_client._get_api", new=AsyncMock(return_value=api)),
            patch("xui_client._api_call_with_retry", new=passthrough),
            patch("xui_client.Client", ClientModel),
            patch("xui_client.XUI_WHITELIST_INBOUND_ID", 117),
            patch("xui_client.build_public_sub_url", return_value="https://sub.example/sub/profile"),
            patch("whitelist_packages.get_latest_fulfilled_order_for_user", new=AsyncMock(return_value=None)),
        ):
            package = await xui_client.create_xui_data_package(user_id, payment_id, package_gb)

        self.assertIsNotNone(package)
        client = added[0][1][0]
        self.assertEqual(client.total_gb, package_gb * (1024 ** 3))
        self.assertEqual(package["data_limit_gb"], package_gb)
