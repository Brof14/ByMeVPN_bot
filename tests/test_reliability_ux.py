"""Safety regressions for customer chat screens and destructive VPN operations.

Tests are intentionally based on externally observable behavior rather than
implementation details: a failed Telegram send must not erase the old screen,
and a partially failed VPN delete must never claim success.
"""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import handlers.fallback as fallback
import handlers.keys as keys
import xui_client
from utils import send_or_edit


class CustomerChatSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_text_opens_main_menu_without_deleting_messages(self):
        message = SimpleNamespace(
            text="не понял",
            from_user=SimpleNamespace(id=123, username=None, first_name="Иван", full_name="Иван"),
            chat=SimpleNamespace(id=123), message_id=8, answer=AsyncMock(),
        )
        bot = SimpleNamespace(delete_message=AsyncMock())
        with patch("database.ensure_user", new=AsyncMock()), patch(
            "handlers.start._send_main_menu", new=AsyncMock()
        ) as menu:
            await fallback.fallback_text(message, bot, object())
        bot.delete_message.assert_not_awaited()
        menu.assert_awaited_once_with(bot, message, 123, "Иван")
        message.answer.assert_not_awaited()

    async def test_unknown_command_opens_main_menu_immediately(self):
        message = SimpleNamespace(
            text="/unknown",
            from_user=SimpleNamespace(id=456, username="u", first_name="Анна", full_name="Анна"),
            chat=SimpleNamespace(id=456), message_id=9, answer=AsyncMock(),
        )
        bot = SimpleNamespace(delete_message=AsyncMock())
        with patch("database.ensure_user", new=AsyncMock()), patch(
            "handlers.start._send_main_menu", new=AsyncMock()
        ) as menu:
            await fallback.fallback_command(message, bot, object())
        bot.delete_message.assert_not_awaited()
        menu.assert_awaited_once_with(bot, message, 456, "Анна")
        message.answer.assert_not_awaited()

    async def test_failed_photo_caption_edit_preserves_original_screen(self):
        old = SimpleNamespace(chat=SimpleNamespace(id=123), message_id=55, photo=[object()])
        bot = SimpleNamespace(
            edit_message_caption=AsyncMock(side_effect=RuntimeError("telegram unavailable")),
            send_photo=AsyncMock(side_effect=RuntimeError("telegram unavailable")),
            send_message=AsyncMock(side_effect=RuntimeError("telegram unavailable")),
            delete_message=AsyncMock(),
        )
        with self.assertRaisesRegex(RuntimeError, "telegram unavailable"):
            await send_or_edit(bot, old, "Новый экран")
        bot.edit_message_caption.assert_awaited_once()
        self.assertGreaterEqual(bot.send_photo.await_count, 1)  # cached or direct upload attempt
        bot.delete_message.assert_not_awaited()

    async def test_successful_photo_navigation_edits_caption_in_place(self):
        events = []
        async def edit(**kwargs):
            events.append("edited")
            return "same-message"
        old = SimpleNamespace(chat=SimpleNamespace(id=123), message_id=55, photo=[object()])
        bot = SimpleNamespace(
            edit_message_caption=AsyncMock(side_effect=edit),
            send_photo=AsyncMock(),
            send_message=AsyncMock(),
            delete_message=AsyncMock(),
        )
        self.assertEqual(await send_or_edit(bot, old, "Новый экран"), "same-message")
        self.assertEqual(events, ["edited"])
        bot.send_photo.assert_not_awaited()
        bot.delete_message.assert_not_awaited()


class VPNDeletionSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def _delete_with_panel(self, initial: dict[int, bool], failures: tuple[int, ...] = (), lookup_uuid: str | None = "uuid"):
        active = dict(initial)
        async def remove(iid, uuid):
            if iid in failures:
                raise RuntimeError("partial panel failure")
            active[iid] = False
        async def get_by_id(iid):
            return SimpleNamespace(client_stats=[SimpleNamespace(email="123", uuid="uuid")] if active[iid] else [])
        api = SimpleNamespace(client=SimpleNamespace(delete=remove),
                              inbound=SimpleNamespace(get_by_id=get_by_id))
        async def direct(method, *args, **kwargs):
            return await method(*args, **kwargs)
        with (
            patch.object(xui_client, "XUI_INBOUND_IDS", [12, 15]),
            patch.object(xui_client, "_get_api", new=AsyncMock(return_value=api)),
            patch.object(xui_client, "_find_client_uuid", new=AsyncMock(return_value=lookup_uuid)),
            patch.object(xui_client, "_api_call_with_retry", new=direct),
        ):
            return await xui_client.delete_xui_user(123)

    async def test_partial_panel_delete_with_remaining_inbound_is_not_success(self):
        self.assertFalse(await self._delete_with_panel({12: True, 15: True}, failures=(15,)))

    async def test_only_reports_success_when_every_inbound_is_clear(self):
        self.assertTrue(await self._delete_with_panel({12: True, 15: True}))

    async def test_no_uuid_does_not_hide_a_remaining_panel_client(self):
        self.assertFalse(await self._delete_with_panel({12: True, 15: False}, lookup_uuid=None))

    async def test_all_inbounds_empty_is_retry_safe(self):
        self.assertTrue(await self._delete_with_panel({12: False, 15: False}, lookup_uuid=None))

    async def _handler_delete(self, *, remote: bool, db_deleted: bool, unsettled: bool = False):
        callback = SimpleNamespace(
            data="key_delete_confirm:7", from_user=SimpleNamespace(id=123),
            message=SimpleNamespace(answer=AsyncMock()),
        )
        with (
            patch.object(keys, "safe_answer", new=AsyncMock()),
            patch.object(keys, "get_key_by_id", new=AsyncMock(return_value={
                "id": 7, "user_id": 123, "remark": "ByMeVPN", "expiry": 1900000000
            })),
            patch.object(keys, "get_user_keys", new=AsyncMock(return_value=[{"id": 7}])),
            patch("database.has_recent_unsettled_checkout", new=AsyncMock(return_value=unsettled)),
            patch("database.get_auto_renew_subscription", new=AsyncMock(return_value={"status": "active"})),
            patch("database.cancel_auto_renew", new=AsyncMock(return_value={"cancelled": True})),
            patch("database.resume_auto_renew", new=AsyncMock()) as resume,
            patch.object(keys, "delete_xui_user", new=AsyncMock(return_value=remote)),
            patch.object(keys, "delete_key_by_id", new=AsyncMock(
                return_value=db_deleted, side_effect=db_deleted if isinstance(db_deleted, Exception) else None
            )) as delete_db,
            patch("database.log_key_error", new=AsyncMock()),
            patch("database.try_acquire_delivery_lease", new=AsyncMock(return_value=True)),
            patch("database.release_delivery_lease", new=AsyncMock()),
        ):
            await keys.cb_key_delete_confirm(callback, object())
        return callback.message.answer, resume, delete_db

    async def test_pending_checkout_prevents_key_deletion_and_billing_changes(self):
        answer, resume, delete_db = await self._handler_delete(
            remote=True, db_deleted=True, unsettled=True,
        )
        delete_db.assert_not_awaited()
        resume.assert_not_awaited()
        self.assertIn("платёж", answer.await_args.args[0])

    async def test_partial_panel_failure_never_reenables_autopay(self):
        answer, resume, delete_db = await self._handler_delete(remote=False, db_deleted=True)
        resume.assert_not_awaited()
        delete_db.assert_not_awaited()
        self.assertTrue(answer.await_args)

    async def test_db_exception_after_panel_delete_is_reported_without_rebilling(self):
        answer, resume, delete_db = await self._handler_delete(
            remote=True, db_deleted=OSError("database temporarily unavailable")
        )
        resume.assert_not_awaited()
        delete_db.assert_awaited_once_with(7)
        self.assertIn("автопродление", answer.await_args.args[0].lower())
        menu = answer.await_args.kwargs["reply_markup"]
        self.assertEqual(menu.inline_keyboard[0][0].url.startswith("https://t.me/ByMeVPNSupportBot"), True)
        self.assertEqual(menu.inline_keyboard[-1][0].callback_data, "my_keys")

    async def test_db_failure_after_panel_delete_never_reenables_autopay(self):
        answer, resume, delete_db = await self._handler_delete(remote=True, db_deleted=False)
        resume.assert_not_awaited()
        delete_db.assert_awaited_once_with(7)
        self.assertIn("автопродление", answer.await_args.args[0].lower())


if __name__ == "__main__":
    unittest.main()
