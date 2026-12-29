"""Customer copy contracts: clarity without weakening payment disclosures."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.types import CallbackQuery

from constants import get_price_for_months
from handlers.buy import (
    _checkout_confirmation_text, _show_checkout, _tariff_intro, cb_enter_promo,
    _checkout_summary_text, _payment_method_text,
)
from keyboards import (
    payment_kb, tariff_selection_kb, checkout_device_kb, payment_provider_kb,
)
from subscription import _activation_message
from bot_assets import PAYMENT, ABOUT
from utils import send_or_edit, send_text_screen


def actions(markup):
    return [button.callback_data for row in markup.inline_keyboard for button in row if button.callback_data is not None]


class MinimalCopyTests(unittest.IsolatedAsyncioTestCase):
    def test_tariff_screen_shows_periods_and_checkout_owns_device_selection(self):
        for devices in (2, 5, 10):
            kb = tariff_selection_kb(devices)
            self.assertEqual(
                [callback for callback in actions(kb) if callback.startswith("tariff_")],
                [f"tariff_{months}_{devices}" for months in (1, 3, 6, 12)],
            )
            self.assertFalse(any(callback.startswith("devtier_") for callback in actions(kb)))
            self.assertNotIn("promo_enter", actions(kb))
            self.assertEqual(len(kb.inline_keyboard), 6)
            self.assertIn("whitelist_shop", actions(kb))
            self.assertFalse(any(
                button.web_app is not None
                for row in kb.inline_keyboard for button in row
            ))
        ten_device_labels = [button.text for row in tariff_selection_kb(10).inline_keyboard for button in row]
        self.assertEqual(
            ten_device_labels[:4],
            [
                "1 месяц · 249 ₽",
                "3 месяца · 239 ₽/мес. · 717 ₽",
                "6 месяцев · 219 ₽/мес. · 1 314 ₽",
                "12 месяцев · 199 ₽/мес. · 2 388 ₽",
            ],
        )
        checkout = checkout_device_kb(3, devices=5, price_rub=417)
        self.assertEqual(
            [callback for callback in actions(checkout) if callback.startswith("tariff_")],
            ["tariff_3_2", "tariff_3_5", "tariff_3_10"],
        )
        self.assertEqual("5 устр.", next(button.text for row in checkout.inline_keyboard for button in row if button.callback_data == "tariff_3_5"))
        self.assertFalse(any("✓" in button.text for row in checkout.inline_keyboard for button in row))
        self.assertTrue(all(
            button.icon_custom_emoji_id == "6019098624678435283"
            for row in checkout.inline_keyboard for button in row
            if (button.callback_data or "").startswith("tariff_")
        ))
        self.assertIn("promo_enter", actions(checkout))
        self.assertIn("checkout_payment", actions(checkout))

    def test_payment_screen_uses_lazy_provider_callbacks_and_device_selector(self):
        kb = payment_provider_kb(417, months=3, devices=5)
        buttons = [button for row in kb.inline_keyboard for button in row]
        self.assertEqual(
            [button.callback_data for button in buttons if button.callback_data and button.callback_data.startswith("tariff_")],
            ["tariff_3_2", "tariff_3_5", "tariff_3_10"],
        )
        self.assertEqual(
            [button.callback_data for button in buttons if button.callback_data in {"pay_yookassa", "pay_stars", "pay_crypto"}],
            ["pay_yookassa", "pay_stars", "pay_crypto"],
        )
        self.assertIn("ЮKassa · 417 ₽", [button.text for button in buttons])
        self.assertIn("CryptoBot · 417 ₽", [button.text for button in buttons])
        self.assertIn("Stars · 417", [button.text for button in buttons])
        self.assertFalse(any("⭐" in button.text for button in buttons))
        self.assertEqual(
            [button.text for button in buttons if button.callback_data and button.callback_data.startswith("tariff_")],
            ["2 устр.", "5 устр.", "10 устр."],
        )
        self.assertFalse(any("✓" in button.text for button in buttons))
        self.assertIn("promo_enter", actions(kb))

    def test_promo_is_available_before_provider_selection(self):
        self.assertIn("promo_enter", actions(checkout_device_kb(3, devices=10)))

    def test_renewal_intro_is_one_instruction(self):
        intro = _tariff_intro(10, renewal=True)
        self.assertIn("<b>Выберите срок</b>", intro)
        self.assertIn("Чем дольше срок, тем ниже цена за месяц.", intro)
        self.assertIn("</blockquote>\n💎 Чем дольше срок, тем ниже цена за месяц.", intro)
        self.assertNotIn("</blockquote>\n\n💎 Чем дольше срок, тем ниже цена за месяц.", intro)
        self.assertIn("Безлимитный VPN · до 10 устройств", intro)
        self.assertNotIn("Белые списки —", intro)
        self.assertIn("Трафик для белых списков в подарок", intro)
        self.assertNotIn("Оплачивая заказ", intro)
        self.assertNotIn(">Оферта</a>", intro)
        self.assertNotIn(">Политика конфиденциальности</a>", intro)
        self.assertNotIn("условия автопродления", intro)
    def test_full_checkout_discloses_recurring_charge_and_documents(self):
        for months in (1, 3, 6, 12):
            for devices in (2, 5, 10):
                price, days = get_price_for_months(months, devices)
                message = _checkout_confirmation_text({
                    "months": months, "devices": devices, "price_rub": price, "days": days,
                })
                formatted = f"{price:,}".replace(",", " ")
                self.assertIn(f"<b>К оплате: {formatted} ₽</b>", message)
                self.assertNotIn("комиссия", message.lower())
                self.assertNotIn("К оплате через", message)
                self.assertIn("ЮKassa:</b> автопродление —", message)
                if months == 1:
                    self.assertIn(f"{price:,}".replace(",", " ") + " ₽ каждые 30 дней", message)
                else:
                    self.assertIn(f"{price:,}".replace(",", " ") + " ₽ за ", message)
                self.assertNotRegex(message, r"/\d")
                self.assertNotIn("Отмена — в «Подписке».", message)
                if months != 1:
                    self.assertNotIn("каждые", message)
                self.assertNotIn("Stars и CryptoBot — разово.", message)

    def test_tariff_intro_and_checkout_show_free_white_list_allowance(self):
        expected = {
            2: (5, 20, 45, 100),
            5: (10, 40, 90, 200),
            10: (20, 80, 180, 400),
        }
        for devices, values in expected.items():
            intro = _tariff_intro(devices)
            self.assertIn(f"до {devices} устройств", intro)
            self.assertIn(f"1 месяц — {values[0]} ГБ", intro)
            self.assertIn(f"3 месяца — {values[1]} ГБ", intro)
            self.assertIn(f"6 месяцев — {values[2]} ГБ", intro)
            self.assertIn(f"12 месяцев — {values[3]} ГБ", intro)
            self.assertIn("🎁 Трафик для белых списков в подарок:", intro)
            self.assertIn("<blockquote>", intro)
            self.assertNotIn("обход глушилок", intro)
            self.assertNotIn("Оплачивая заказ", intro)
        summary = _checkout_summary_text({
            "months": 3, "devices": 5, "price_rub": 417, "days": 90,
        })
        self.assertIn("🌐 40 ГБ белых списков в подарок", summary)

    def test_payment_provider_screen_shows_compact_order_and_exact_fees(self):
        message = _payment_method_text({
            "months": 3, "devices": 5, "price_rub": 417, "days": 90,
        })
        self.assertNotIn("90 дней", message)
        self.assertIn("<b>3 месяца · до 5 устройств</b>", message)
        self.assertIn("🔑 Безлимитный VPN", message)
        self.assertIn("🌐 40 ГБ белых списков в подарок", message)
        self.assertIn("Оплачивая подписку, вы соглашаетесь с <a href=", message)
        self.assertNotIn("с 🧾", message)
        self.assertIn("<b>К оплате: 417 ₽</b>", message)
        self.assertNotIn("комиссия", message.lower())
        self.assertIn("<blockquote>", message)
        self.assertLess(message.index("</b>"), message.index("🔑 Безлимитный VPN"))
        self.assertIn("ЮKassa:</b> автопродление — 417 ₽ за 3 мес.", message)
        self.assertNotIn("Автопродление", message.split("</blockquote>", 1)[0])
        self.assertNotIn("Отмена — в «Подписке».", message)
        self.assertNotIn("🧾", message)
        self.assertIn(">Оферта</a>", message)
        self.assertIn(">Политика конфиденциальности</a>", message)
        self.assertNotIn("Белые списки — обход глушилок", message)
        self.assertNotIn("Stars и CryptoBot — разово.", message)

    def test_promo_discount_does_not_change_future_billing_disclosure(self):
        message = _checkout_confirmation_text({
            "months": 3, "devices": 2, "price_rub": 230, "days": 90,
            "original_price": 327,
        })
        self.assertIn("<b>К оплате: 230 ₽</b>", message)
        self.assertIn("Промокод: −97 ₽", message)
        self.assertIn("327 ₽ за 3 мес.", message)

    def test_provider_link_cache_key_changes_with_order(self):
        from handlers.buy import _provider_link_cache_key
        base = {
            "price_rub": 419, "days": 90, "months": 3, "devices": 5,
            "promo_code": "", "renew_key_id": None, "autorenew_enabled": True,
        }
        changed = {**base, "months": 6, "days": 180, "price_rub": 769}
        self.assertNotEqual(_provider_link_cache_key(base), _provider_link_cache_key(changed))
        self.assertNotEqual(
            _provider_link_cache_key(base),
            _provider_link_cache_key({**base, "promo_code": "WELCOME"}),
        )

    def test_activation_uses_correct_day_word(self):
        for days, word in ((1, "день"), (2, "дня"), (3, "дня"), (11, "дней"), (21, "день"), (124, "дня")):
            self.assertIn(
                f"Подписка действует <b>{days} {word}</b>.",
                _activation_message("<b>Подписка активирована</b>", "", days, 2),
            )

    async def test_enter_promo_preserves_selected_tariff_for_return(self):
        callback = SimpleNamespace(from_user=SimpleNamespace(id=1))
        state = SimpleNamespace(
            get_data=AsyncMock(return_value={"months": 6, "devices": 5}),
            set_state=AsyncMock(),
        )
        with (
            patch("handlers.buy.safe_answer", new=AsyncMock()),
            patch("handlers.buy.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_enter_promo(callback, object(), state)
        keyboard = send.await_args.args[3]
        self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, "tariff_6_5")
        self.assertIn("Промокод", send.await_args.args[2])
        from bot_assets import PROMO_CODE
        self.assertEqual(send.await_args.kwargs["photo"], PROMO_CODE)

    async def test_order_summary_does_not_create_payment_invoices(self):
        from bot_assets import PAYMENT

        callback = SimpleNamespace(from_user=SimpleNamespace(id=123))
        data = {"months": 1, "devices": 2, "price_rub": 119, "days": 30}
        state = SimpleNamespace(
            get_data=AsyncMock(return_value=data),
            update_data=AsyncMock(),
        )
        with (
            patch("handlers.buy.send_with_photo", new=AsyncMock()) as send,
            patch(
                "handlers.buy._checkout_provider_urls",
                new=AsyncMock(return_value={
                    "yookassa": "https://pay.example/yk",
                    "crypto": "https://pay.example/crypto",
                    "stars": "https://t.me/$stars",
                }),
            ) as provider_links,
        ):
            await _show_checkout(object(), callback, state, data)
        provider_links.assert_awaited_once()
        self.assertIs(send.await_args.args[1], callback)
        self.assertEqual(send.await_args.kwargs["photo"], PAYMENT)
        self.assertIn("<b>1 месяц · до 2 устройств</b>", send.await_args.args[2])
        self.assertIn("Безлимитный VPN", send.await_args.args[2])
        self.assertIn("каждые 30 дней", send.await_args.args[2])
        self.assertNotIn("ограничений по объёму", send.await_args.args[2])
        self.assertIn("К оплате: 119 ₽", send.await_args.args[2])
        provider_buttons = [button for row in send.await_args.args[3].inline_keyboard for button in row]
        provider_urls = {button.text: button.url for button in provider_buttons}
        self.assertEqual(provider_urls["ЮKassa · 119 ₽"], "https://pay.example/yk")
        self.assertEqual(provider_urls["CryptoBot · 119 ₽"], "https://pay.example/crypto")
        self.assertEqual(provider_urls["Stars · 119"], "https://t.me/$stars")
        self.assertIn("promo_enter", actions(send.await_args.args[3]))

    async def test_text_callback_is_edited_in_place_without_deleting_history(self):
        callback = SimpleNamespace(chat=SimpleNamespace(id=12), message_id=34, photo=None)
        edited = SimpleNamespace(message_id=34, photo=[SimpleNamespace(file_id="approved-artwork-id")])
        bot = SimpleNamespace(
            edit_message_media=AsyncMock(return_value=edited),
            edit_message_text=AsyncMock(), send_animation=AsyncMock(), delete_message=AsyncMock(),
        )
        with patch("utils._animation_source", new=AsyncMock(return_value=("cached-photo-id", None))):
            result = await send_or_edit(bot, callback, "Условия <a href='https://telegra.ph/test'>оферты</a>")
        self.assertIs(result, edited)
        bot.edit_message_media.assert_awaited_once()
        bot.send_animation.assert_not_awaited()
        bot.delete_message.assert_not_awaited()

    async def test_legacy_artwork_argument_uses_the_approved_artwork(self):
        from utils import send_or_edit

        message = SimpleNamespace(
            chat=SimpleNamespace(id=12), message_id=34, text="Old screen",
        )
        sent = SimpleNamespace(message_id=35, photo=[object()])
        bot = SimpleNamespace(
            edit_message_media=AsyncMock(return_value=sent),
            edit_message_text=AsyncMock(), send_animation=AsyncMock(), delete_message=AsyncMock(),
        )
        with patch("utils._animation_source", new=AsyncMock(return_value=("cached-photo", None))):
            result = await send_or_edit(bot, message, "New screen", tariff_selection_kb(2), photo=PAYMENT)
        self.assertIs(result, sent)
        bot.edit_message_media.assert_awaited_once()
        bot.edit_message_text.assert_not_awaited()
        bot.send_animation.assert_not_awaited()
        bot.delete_message.assert_not_awaited()

    async def test_rich_message_transition_uses_the_approved_artwork(self):
        message = SimpleNamespace(
            chat=SimpleNamespace(id=12), message_id=34, photo=None, rich_message=object(),
        )
        sent = SimpleNamespace(message_id=34, photo=[object()])
        bot = SimpleNamespace(
            edit_message_caption=AsyncMock(), edit_message_media=AsyncMock(return_value=sent),
            edit_message_text=AsyncMock(), send_message=AsyncMock(), send_animation=AsyncMock(),
            delete_message=AsyncMock(),
        )
        with patch("utils._animation_source", new=AsyncMock(return_value=("cached-photo", None))):
            result = await send_or_edit(bot, message, "Updated screen", tariff_selection_kb(2), photo=PAYMENT)
        self.assertIs(result, sent)
        bot.edit_message_caption.assert_not_awaited()
        bot.edit_message_media.assert_awaited_once()
        bot.send_message.assert_not_awaited()
        bot.send_animation.assert_not_awaited()
        bot.delete_message.assert_not_awaited()

    async def test_payment_checkout_uses_animation_media_when_edited(self):
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaAnimation
        callback = SimpleNamespace(chat=SimpleNamespace(id=12), message_id=34, photo=None)
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="ЮKassa", callback_data="pay_yookassa"),
        ]])
        edited = SimpleNamespace(message_id=34, animation=object())
        bot = SimpleNamespace(
            edit_message_media=AsyncMock(return_value=edited),
            send_animation=AsyncMock(), delete_message=AsyncMock(),
        )
        with patch("utils._animation_source", new=AsyncMock(return_value=("cached-animation", None))):
            result = await send_or_edit(
                bot, callback,
                "<b>Подписка на 3 месяца</b>\\n<blockquote>Срок: 90 дней</blockquote>\\n"
                "<b>Стоимость тарифа: 297 ₽</b>",
                markup,
            )
        self.assertIs(result, edited)
        bot.edit_message_media.assert_awaited_once()
        self.assertIsInstance(bot.edit_message_media.await_args.kwargs["media"], InputMediaAnimation)
        bot.send_animation.assert_not_awaited()
        bot.delete_message.assert_not_awaited()

    async def test_payment_from_legacy_photo_edits_to_animation(self):
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaAnimation
        callback = SimpleNamespace(chat=SimpleNamespace(id=12), message_id=35, photo=[object()])
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="ЮKassa", callback_data="pay_yookassa"),
        ]])
        edited = SimpleNamespace(message_id=35, animation=object())
        bot = SimpleNamespace(
            edit_message_media=AsyncMock(return_value=edited),
            send_animation=AsyncMock(), delete_message=AsyncMock(),
        )
        with patch("utils._animation_source", new=AsyncMock(return_value=("cached-animation", None))):
            result = await send_or_edit(
                bot, callback,
                "<b>Подписка на 3 месяца</b>\\n<blockquote>Срок: 90 дней</blockquote>\\n"
                "<b>К оплате: 417 ₽</b>", markup,
            )
        self.assertIs(result, edited)
        bot.edit_message_media.assert_awaited_once()
        self.assertIsInstance(bot.edit_message_media.await_args.kwargs["media"], InputMediaAnimation)
        bot.send_animation.assert_not_awaited()
        bot.delete_message.assert_not_awaited()

    async def test_faq_is_not_exposed_and_legacy_entry_redirects_to_support(self):
        from handlers.start import cb_legacy_faq

        callback = SimpleNamespace(message=SimpleNamespace(answer=AsyncMock()))
        with patch("handlers.start.safe_answer", new=AsyncMock()):
            await cb_legacy_faq(callback)
        callback.message.answer.assert_awaited_once()
        button = callback.message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.text, "Открыть поддержку")
        self.assertEqual(button.url, "https://t.me/ByMeVPNSupportBot")

    async def test_payment_history_shows_only_the_current_users_ledger(self):
        from handlers.keys import cb_payment_history

        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=123),
            data="payment_history",
        )
        with (
            patch("handlers.keys.safe_answer", new=AsyncMock()),
            patch("handlers.keys.get_user_payments", new=AsyncMock(return_value=[{
                "id": 7, "amount": 89, "currency": "RUB", "method": "yookassa",
                "days": 30, "created": 1797000000, "payload": "private-provider-ref",
                "status": "success", "devices": 2,
            }])),
            patch("handlers.keys.get_user_refunds", new=AsyncMock(return_value=[{
                "id": 2, "amount": 89, "currency": "RUB", "method": "yookassa",
                "reason": "Возврат по заявке", "original_payload": "private-provider-ref",
                "refunded_by": 1, "created": 1797000100,
            }])),
            patch("handlers.keys.send_with_photo", new=AsyncMock()) as send,
        ):
            await cb_payment_history(callback, object())

        text = send.await_args.args[2]
        keyboard = send.await_args.args[3]
        self.assertIn("История оплат", text)
        self.assertIn("Оплачено", text)
        self.assertIn("ЮKassa", text)
        self.assertIn("Возврат", text)
        self.assertNotIn("private-provider-ref", text)
        self.assertEqual(actions(keyboard), ["my_keys"])

    async def test_device_screen_shows_plan_limit_without_used_of_total_counter(self):
        from handlers.keys import _key_devices_view

        key = {"id": 42, "expiry": 1_900_000_000}
        with (
            patch("handlers.keys.get_xui_devices", new=AsyncMock(return_value={
                "limit_hwid": 5,
                "devices": [
                    {"id": 1, "model": "Android", "last_seen": 1797000000},
                    {"id": 2, "model": "Windows", "last_seen": 1797000000},
                ],
            })),
        ):
            text, keyboard = await _key_devices_view(123, key)

        self.assertIn("Устройств в списке: 2\nЛимит подписки: до 5 устройств", text)
        self.assertIn("Сбросить ссылку подписки", [button.text for row in keyboard.inline_keyboard for button in row])
        self.assertNotIn("Занято мест", text)
        self.assertIn("key_reissue_confirm:42", actions(keyboard))

    async def test_expired_subscription_does_not_offer_link_reset(self):
        from keyboards import key_devices_kb

        keyboard = key_devices_kb(42, [], current_limit=5, active=False)
        self.assertNotIn("key_reissue_confirm:42", actions(keyboard))

    async def test_subscription_screen_shows_only_status_date_and_device_limit(self):
        from handlers.keys import _key_info_content

        key = {
            "id": 42, "user_id": 123, "expiry": 1_900_000_000,
            "limit_ip": 5, "key": "private-subscription-url",
        }
        with (
            patch("handlers.keys.get_user_keys", new=AsyncMock(return_value=[key])),
            patch("database.get_or_create_connect_link_seed", new=AsyncMock(return_value="")),
            patch("handlers.keys.fmt_expiry_msk", return_value="15 января"),
        ):
            text, keyboard = await _key_info_content(123, key)

        self.assertIn("<b>Подписка активна</b>", text)
        self.assertIn("<blockquote>", text)
        self.assertIn("</blockquote>", text)
        self.assertIn("Осталось:", text)
        self.assertIn("До 5 устройств", text)
        self.assertNotIn("Безлимитный трафик.</blockquote>", text)
        self.assertNotIn("Подключённые устройства", text)

    async def test_legacy_photo_callback_migrates_to_animation(self):
        from bot_assets import PAYMENT

        message = SimpleNamespace(
            chat=SimpleNamespace(id=12), message_id=34, photo=[object()],
        )
        edited = SimpleNamespace(message_id=34, photo=[object()])
        bot = SimpleNamespace(
            edit_message_media=AsyncMock(return_value=edited),
            send_message=AsyncMock(),
            send_animation=AsyncMock(),
            delete_message=AsyncMock(),
        )
        with patch("utils._animation_source", new=AsyncMock(return_value=("cached-photo", "cache-key"))), \
             patch("utils._remember_animation_file_id", new=AsyncMock()):
            result = await send_or_edit(bot, message, "Подтверждение", photo=PAYMENT)
        self.assertIs(result, edited)
        bot.edit_message_media.assert_awaited_once()
        bot.send_message.assert_not_awaited()
        bot.send_animation.assert_not_awaited()
        bot.delete_message.assert_not_awaited()

    async def test_default_screen_uses_universal_animation(self):
        callback = MagicMock(spec=CallbackQuery)
        callback.message = SimpleNamespace(
            chat=SimpleNamespace(id=12), message_id=34, photo=[object()],
        )
        bot = SimpleNamespace(
            edit_message_media=AsyncMock(return_value="edited"),
            send_animation=AsyncMock(),
            delete_message=AsyncMock(),
        )
        result = await send_text_screen(bot, callback, "<b>Тарифы</b>")
        self.assertEqual(result, "edited")
        bot.edit_message_media.assert_awaited_once()
        bot.send_animation.assert_not_awaited()
        bot.delete_message.assert_not_awaited()
