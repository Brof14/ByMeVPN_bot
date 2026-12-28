"""Regression tests for the native Telegram Rich Message adapter."""
import unittest
from types import SimpleNamespace

from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText, SendMessage, SendPhoto, SendRichMessage
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot_style import PremiumEmojiRequestMiddleware, rich_message_html


def markup():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Подписка", callback_data="my_keys", style="primary"),
            InlineKeyboardButton(text="Поддержка", url="https://t.me/ByMeVPNSupportBot"),
        ],
        [InlineKeyboardButton(text="Назад", callback_data="back_to_menu", style="primary")],
    ])


class RichMessageAdapterTests(unittest.IsolatedAsyncioTestCase):
    def test_existing_rows_become_rich_button_rows(self):
        rendered = rich_message_html("<b>ByMeVPN</b>", markup())
        self.assertIn("<b>ByMeVPN</b>", rendered)
        self.assertIn('type="callback_data"', rendered)
        self.assertIn('data="my_keys"', rendered)
        self.assertIn('type="url"', rendered)
        self.assertIn('url="https://t.me/ByMeVPNSupportBot"', rendered)
        self.assertEqual(rendered.count("<tg-button-row>"), 2)

    def test_unsupported_button_keeps_classic_keyboard(self):
        unsupported = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Оплатить", pay=True),
        ]])
        self.assertIsNone(rich_message_html("Оплата", unsupported))

    async def test_photo_rich_message_places_artwork_before_caption_and_buttons(self):
        from bot_style import _rich_photo_message

        rendered = _rich_photo_message(
            "<b>Подписка</b>\nСрок действия: 30 дней",
            markup(),
            "cached-photo-file-id",
        )
        self.assertIsNotNone(rendered)
        html = rendered.html
        self.assertLess(html.index("<figure>"), html.index("</figure>"))
        self.assertLess(html.index("</figure>"), html.index("<b>Подписка</b>"))
        self.assertLess(html.index("<b>Подписка</b>"), html.index("<tg-button-row>"))
        self.assertNotIn("<figcaption>", html)
        self.assertIn("<br>Срок действия", html)
        self.assertIn('src="tg://photo?id=bymevpn_artwork"', html)
        self.assertEqual(rendered.media[0].media.media, "cached-photo-file-id")

    async def test_photo_builder_preserves_premium_emoji_in_caption_and_buttons(self):
        from bot_style import _rich_photo_message, ICON_IDS

        rendered = _rich_photo_message(
            "🎁 Бонус",
            InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🎁 Подарить", callback_data="gift"),
            ]]),
            "cached-photo-file-id",
        )
        self.assertIn(f'emoji-id="{ICON_IDS["gift"]}"', rendered.html)
        self.assertIn("Бонус", rendered.html)
        self.assertIn("Подарить", rendered.html)

    async def test_tariff_keyboard_does_not_open_miniapp_while_it_is_in_development(self):
        from keyboards import tariff_selection_kb

        keyboard = tariff_selection_kb(2)
        buttons = [button for row in keyboard.inline_keyboard for button in row]
        self.assertFalse(any(button.web_app is not None for button in buttons))
        self.assertFalse(any(button.text == "Подарить VPN" for button in buttons))

    async def test_rich_message_preserves_blank_lines_and_paragraph_breaks(self):
        rendered = rich_message_html(
            "<b>Заголовок</b>\n\nПервый абзац.\nВторая строка.",
            markup(),
        )
        self.assertIn("<b>Заголовок</b><br><br>Первый абзац.<br>Вторая строка.", rendered)

    def test_rich_spacing_keeps_one_blank_line_and_collapses_extra_blank_lines(self):
        from bot_style import _html_with_explicit_line_breaks
        self.assertEqual(
            _html_with_explicit_line_breaks("Первая строка.\n\n\n\nВторая строка."),
            "Первая строка.<br><br>Вторая строка.",
        )

    async def test_non_payment_message_stays_classic(self):
        method = SendMessage(chat_id=123, text="<b>Меню</b>", reply_markup=markup())
        bot = SimpleNamespace(default=SimpleNamespace(parse_mode=ParseMode.HTML))
        captured = []

        async def downstream(_bot, outgoing):
            captured.append(outgoing)
            return "ok"

        result = await PremiumEmojiRequestMiddleware()(downstream, bot, method)
        self.assertEqual(result, "ok")
        self.assertIsInstance(captured[0], SendMessage)
        self.assertIsNotNone(captured[0].reply_markup)
        self.assertNotIsInstance(captured[0], SendRichMessage)
        self.assertTrue(__import__("bot_style")._rich_message_enabled())

    async def test_classic_message_spacing_is_compacted_in_text_and_caption(self):
        bot = SimpleNamespace(default=SimpleNamespace(parse_mode=ParseMode.HTML))
        middleware = PremiumEmojiRequestMiddleware()
        cases = [
            (
                SendMessage(
                    chat_id=123,
                    text=" \n\n<b>Меню</b>\n\nПервый абзац.\n   \n\nПоследняя строка.\n\n ",
                ),
                "text",
            ),
            (
                SendPhoto(
                    chat_id=123,
                    photo="cached-photo-file-id",
                    caption=" \n\n<b>Раздел</b>\n\nПервый абзац.\n   \n\nПоследняя строка.\n\n ",
                ),
                "caption",
            ),
        ]
        for method, field in cases:
            captured = []

            async def downstream(_bot, outgoing):
                captured.append(outgoing)
                return "ok"

            await middleware(downstream, bot, method)
            actual = getattr(captured[0], field)
            expected_title = "Меню" if field == "text" else "Раздел"
            self.assertEqual(
                actual,
                f"<b>{expected_title}</b>\n\nПервый абзац.\n\nПоследняя строка.",
            )

    async def test_only_final_payment_screen_is_converted_to_rich_message(self):
        method = EditMessageText(
            chat_id=123,
            message_id=9,
            text="<b>Оплата</b>\n<blockquote>Срок: 90 дней</blockquote>\n<b>К оплате: 297 ₽</b>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="ЮKassa", url="https://pay.example/checkout"),
            ]]),
        )
        bot = SimpleNamespace(default=SimpleNamespace(parse_mode=ParseMode.HTML))
        captured = []

        async def downstream(_bot, outgoing):
            captured.append(outgoing)
            return "ok"

        await PremiumEmojiRequestMiddleware()(downstream, bot, method)
        self.assertIsInstance(captured[0], EditMessageText)
        self.assertIsNotNone(captured[0].rich_message)
        self.assertIsNone(captured[0].text)

    async def test_new_single_screen_checkout_with_lazy_provider_callbacks_is_rich(self):
        method = SendPhoto(
            chat_id=123,
            photo="cached-photo-file-id",
            caption=(
                "<b>Подписка на 3 месяца</b>\n"
                "<blockquote>Срок: 90 дней\nУстройств: до 5</blockquote>"
                "<b>Итого: 297 ₽</b>"
            ),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="2", callback_data="tariff_3_2"),
                 InlineKeyboardButton(text="✓ 5", callback_data="tariff_3_5"),
                 InlineKeyboardButton(text="10", callback_data="tariff_3_10")],
                [InlineKeyboardButton(text="ЮKassa · 297 ₽", callback_data="pay_yookassa")],
                [InlineKeyboardButton(text="Stars · 297 ⭐", callback_data="pay_stars")],
                [InlineKeyboardButton(text="CryptoBot · 297 ₽", callback_data="pay_crypto")],
            ]),
        )
        bot = SimpleNamespace(default=SimpleNamespace(parse_mode=ParseMode.HTML))
        captured = []

        async def downstream(_bot, outgoing):
            captured.append(outgoing)
            return "ok"

        await PremiumEmojiRequestMiddleware()(downstream, bot, method)
        self.assertIsInstance(captured[0], SendRichMessage)
        self.assertIn("Подписка на 3 месяца", captured[0].rich_message.html)
        self.assertIn("<tg-button-row>", captured[0].rich_message.html)
        self.assertEqual(len(captured[0].rich_message.media), 1)

    async def test_updated_checkout_copy_is_detected_as_rich(self):
        method = SendPhoto(
            chat_id=123,
            photo="cached-photo-id",
            caption=(
                "<b>Подписка на 3 месяца</b>\\n"
                "<blockquote>Срок: 90 дней\\nУстройств: до 5</blockquote>"
                "<b>К оплате: 297 ₽</b>"
            ),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="ЮKassa · 297 ₽", callback_data="pay_yookassa"),
            ]]),
        )
        bot = SimpleNamespace(default=SimpleNamespace(parse_mode=ParseMode.HTML))
        captured = []

        async def downstream(_bot, outgoing):
            captured.append(outgoing)
            return "ok"

        await PremiumEmojiRequestMiddleware()(downstream, bot, method)
        self.assertIsInstance(captured[0], SendRichMessage)
        self.assertIn("К оплате:", captured[0].rich_message.html)
        self.assertIn("tg://photo?id=bymevpn_artwork", captured[0].rich_message.html)

    async def test_device_upgrade_payment_actions_can_use_rich_message(self):
        method = EditMessageText(
            chat_id=123,
            message_id=10,
            text="<b>Оплата</b>\n<blockquote>К оплате: 150 ₽</blockquote>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="ЮKassa · 150 ₽",
                    callback_data="device_upgrade_provider:yookassa:9:5",
                ),
            ]]),
        )
        bot = SimpleNamespace(default=SimpleNamespace(parse_mode=ParseMode.HTML))
        captured = []

        async def downstream(_bot, outgoing):
            captured.append(outgoing)
            return "ok"

        await PremiumEmojiRequestMiddleware()(downstream, bot, method)
        self.assertIsNotNone(captured[0].rich_message)
        self.assertIsNone(captured[0].text)

    async def test_photo_is_embedded_in_rich_message_with_existing_caption(self):
        method = SendPhoto(
            chat_id=123, photo="cached-file-id", caption="<b>ByMeVPN</b>",
            reply_markup=markup(),
        )
        bot = SimpleNamespace(default=SimpleNamespace(parse_mode=ParseMode.HTML))
        captured = []

        async def downstream(_bot, outgoing):
            captured.append(outgoing)
            return "ok"

        await PremiumEmojiRequestMiddleware()(downstream, bot, method)
        self.assertIsInstance(captured[0], SendPhoto)
        self.assertIsNotNone(captured[0].reply_markup)

    async def test_edit_text_uses_rich_message_field(self):
        method = EditMessageText(
            chat_id=123, message_id=9, text="<b>Подписка</b>", reply_markup=markup(),
        )
        bot = SimpleNamespace(default=SimpleNamespace(parse_mode=ParseMode.HTML))
        captured = []

        async def downstream(_bot, outgoing):
            captured.append(outgoing)
            return "ok"

        await PremiumEmojiRequestMiddleware()(downstream, bot, method)
        self.assertIsInstance(captured[0], EditMessageText)
        self.assertEqual(captured[0].text, "<b>Подписка</b>")
        self.assertIsNotNone(captured[0].reply_markup)

    async def test_api_rejection_falls_back_to_original_classic_keyboard(self):
        method = SendMessage(chat_id=123, text="Меню", reply_markup=markup())
        bot = SimpleNamespace(default=SimpleNamespace(parse_mode=ParseMode.HTML))
        captured = []

        async def downstream(_bot, outgoing):
            captured.append(outgoing)
            return "classic"

        result = await PremiumEmojiRequestMiddleware()(downstream, bot, method)
        self.assertEqual(result, "classic")
        self.assertEqual(len(captured), 1)
        self.assertIsInstance(captured[0], SendMessage)
        self.assertIsNotNone(captured[0].reply_markup)


if __name__ == "__main__":
    unittest.main()
