"""A restrained, semantic Telegram button design for ByMeVPN.

Primary source: Zulut30/premium-telegram-emoji @ 294d22c,
"Minimalist B&W Icons" (TgAndroidIcons). Limited exceptions are platform
marks, Telegram Stars and one consistent present icon for free days and bonuses.
Prices, callback contracts and user data are not affected.

Telegram requires bot eligibility for custom emoji icons. Keep
BOT_PREMIUM_BUTTON_ICONS=0 until entitlement is confirmed; fallback buttons
retain readable text and the same actions.
"""
import html
import logging
import os
import re

from aiogram.types import InlineKeyboardButton as TelegramInlineKeyboardButton, InlineKeyboardMarkup
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText, SendMessage, SendPhoto, SendRichMessage
from aiogram.types import InputMediaPhoto, InputRichMessage, InputRichMessageMedia

logger = logging.getLogger(__name__)

# Use Minimalist B&W IDs for common actions; keep limited platform and gift
# exceptions where the pack has no matching glyph.
class _IconCatalog(dict):
    """Icon IDs with a semantic alias for the shared present glyph."""

    def __missing__(self, key: str) -> str:
        if key == "gift":
            return self["free"]
        raise KeyError(key)


ICON_IDS: dict[str, str] = _IconCatalog({
    "subscription": "6005570495603282482",  # key
    "plans": "5983399041197675256",         # shop
    "free": "6023826881160157558",          # present for free days and bonuses
    "feedback": "5879841310902324730",      # pencil
    "crypto": "5769403330761593044",        # wallet
    "referrals": "5942877472163892475",     # people
    "ads": "5771695636411847302",           # announcement
    "about": "5879785854284599288",         # information
    "support": "5884510167986343350",       # support chat
    "connect": "5877465816030515018",       # link
    "devices": "5967591100532134862",       # phone
    "device_tier": "5877485980901971030",   # data
    "device_option": "6019098624678435283", # device option selector
    "site": "5879585266426973039",          # website/globe
    "settings": "5877260593903177342",
    "security": "5361948635317680832",      # TgAndroidIcons gear
    "privacy": "5879895758202735862",        # TgAndroidIcons lock
    "copy": "5877301185639091664",          # copy
    "renew": "5877410604225924969",         # updates
    "refresh": "5845943483382110702",       # refresh
    "history": "5967456680940671207",       # archive
    "back": "5875082500023258804",          # back
    "delete": "5879896690210639947",        # trash
    "check": "5805532930662996322",         # verified
    "list": "5877597667231534929",          # list
    "share": "5877468380125990242",         # forward/share
    "card": "5927169041595634481",          # card
    "stars": "5958376256788502078",         # Stars
    "wallet": "5944922791424825958",        # cards in wallet
    "coupon": "5985433648810171091",        # tag / promotional trial offer
    "download": "5899757765743615694",      # install/download
    "profile": "5879770735999717115",       # profile
    "search": "5874960879434338403",        # magnifier
    "ios": "6021554972309592266",           # iPhone with Dynamic Island
    "ipad": "6019245310696495518",          # iPad and iPhone
    "android": "5226673499254332561",       # Android brand symbol
    "windows": "5366318141771096216",      # Windows 11
    "linux": "5424696849086820459",         # Tux
    "macos": "5323440478232783499",         # MacBook
    "android_tv": "5355012477883004708",    # TV
    "more": "5875019892284985369",          # dots
    "legal": "6021741567163767583",         # document
    "notifications_on": "5909201569898827582",  # notification
    "notifications_off": "5872829476143894491", # ban/mute
    "tariff_1": "5825794181183836432",      # check
    "warning": "5879813604068298387",       # exclamation
})

# Message text glyphs that occur in customer and admin screens. The premium
# emoji is the authoritative visual; the original glyph remains the fallback.
PREMIUM_EMOJI_IDS = {
    "📱": ICON_IDS["devices"], "🔗": ICON_IDS["connect"],
    "⚙️": ICON_IDS["settings"], "⚙": ICON_IDS["settings"],
    "🕒": ICON_IDS["history"], "📱": ICON_IDS["devices"],
    "⚠️": ICON_IDS["warning"], "⚠": ICON_IDS["warning"],
    "✅": ICON_IDS["check"], "❌": ICON_IDS["delete"],
    "💳": ICON_IDS["card"], "🎁": ICON_IDS["gift"],
    "🚀": ICON_IDS["connect"], "🎉": ICON_IDS["gift"],
    "💰": ICON_IDS["wallet"], "🔑": ICON_IDS["subscription"],
    "➕": ICON_IDS["list"], "✉️": ICON_IDS["support"],
    "📈": ICON_IDS["list"], "✖️": ICON_IDS["delete"],
    "🤝": ICON_IDS["referrals"], "📝": ICON_IDS["feedback"],
    "🔄": ICON_IDS["refresh"], "📞": ICON_IDS["support"],
    "👤": ICON_IDS["profile"], "🌐": ICON_IDS["site"],
    "🎫": ICON_IDS["coupon"], "📣": ICON_IDS["ads"],
    "⭐": ICON_IDS["stars"], "🧾": ICON_IDS["legal"], "✏️": ICON_IDS["feedback"],
    "🗑️": ICON_IDS["delete"], "🔔": ICON_IDS["notifications_on"],
    "📋": ICON_IDS["list"], "🏠": ICON_IDS["back"],
    "🔙": ICON_IDS["back"], "💎": ICON_IDS["plans"],
    "🛒": ICON_IDS["plans"], "🆘": ICON_IDS["support"],
    "🚨": ICON_IDS["warning"], "🔧": ICON_IDS["settings"],
    "📅": ICON_IDS["tariff_1"], "🌍": ICON_IDS["connect"],
    "🤖": ICON_IDS["settings"], "🎯": ICON_IDS["check"],
    "⚡": ICON_IDS["connect"], "⚪": ICON_IDS["warning"],
    "✓": ICON_IDS["check"], "❗": ICON_IDS["warning"],
    "➡": ICON_IDS["connect"], "🆓": ICON_IDS["free"],
    "🆔": ICON_IDS["profile"], "🆕": ICON_IDS["refresh"],
    "🌱": ICON_IDS["free"], "🏆": ICON_IDS["check"],
    "🏷": ICON_IDS["coupon"], "👀": ICON_IDS["profile"],
    "👆": ICON_IDS["profile"], "👑": ICON_IDS["profile"],
    "👥": ICON_IDS["referrals"], "👨": ICON_IDS["profile"],
    "💸": ICON_IDS["wallet"], "💼": ICON_IDS["wallet"],
    "💾": ICON_IDS["copy"], "📆": ICON_IDS["tariff_1"],
    "📊": ICON_IDS["list"], "📍": ICON_IDS["connect"],
    "📛": ICON_IDS["warning"], "📢": ICON_IDS["ads"],
    "📥": ICON_IDS["share"], "📦": ICON_IDS["list"],
    "📬": ICON_IDS["support"], "📭": ICON_IDS["support"],
    "🔌": ICON_IDS["settings"], "🔍": ICON_IDS["search"],
    "🔐": ICON_IDS["security"], "🔒": ICON_IDS["privacy"], "🛡": ICON_IDS["security"],
    "🔛": ICON_IDS["settings"], "🔢": ICON_IDS["list"],
    "🔴": ICON_IDS["warning"], "🔵": ICON_IDS["connect"],
    "🗄": ICON_IDS["history"], "🗝": ICON_IDS["subscription"],
    "🚫": ICON_IDS["delete"], "🛑": ICON_IDS["delete"],
    "🟢": ICON_IDS["check"], "🧭": ICON_IDS["connect"],
    "🧹": ICON_IDS["delete"],
    "✉": ICON_IDS["support"], "✏": ICON_IDS["feedback"],
    "✖": ICON_IDS["delete"], "📤": ICON_IDS["share"],
    "🗑": ICON_IDS["delete"],
}


def premium_emoji_text(text: str) -> str:
    """Wrap known visible emoji in Telegram custom-emoji entities."""
    regional_flag = re.compile("[\\U0001F1E6-\\U0001F1FF]{2}")
    text = regional_flag.sub(
        lambda match: f'<tg-emoji emoji-id="{ICON_IDS["connect"]}">{match.group()}</tg-emoji>',
        text,
    )
    pattern = re.compile("|".join(re.escape(g) for g in sorted(PREMIUM_EMOJI_IDS, key=len, reverse=True)))
    return pattern.sub(
        lambda match: f'<tg-emoji emoji-id="{PREMIUM_EMOJI_IDS[match.group()]}">{match.group()}</tg-emoji>',
        text,
    )


def _compact_message_spacing(value: str) -> str:
    """Remove redundant blank lines and trailing whitespace from bot messages."""
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    normalized = re.sub(r"[ \t]+\n", "\n", normalized)
    normalized = re.sub(r"\n[ \t]*(?:\n[ \t]*)+", "\n\n", normalized)
    return normalized.strip()


class PremiumEmojiRequestMiddleware(BaseRequestMiddleware):
    """Apply compact spacing and premium emoji consistently to bot messages."""

    async def __call__(self, make_request, bot, method):
        spacing_updates = {}
        default_parse_mode = getattr(getattr(bot, "default", None), "parse_mode", None)

        for attr, entities_attr in (("text", "entities"), ("caption", "caption_entities")):
            value = getattr(method, attr, None)
            if not isinstance(value, str) or not value or getattr(method, entities_attr, None):
                continue
            compacted = _compact_message_spacing(value)
            if compacted != value:
                spacing_updates[attr] = compacted

        # EditMessageMedia stores the visible caption inside its InputMedia object.
        media = getattr(method, "media", None)
        media_caption = getattr(media, "caption", None) if media else None
        if (
            isinstance(media_caption, str)
            and media_caption
            and not getattr(media, "caption_entities", None)
        ):
            compacted = _compact_message_spacing(media_caption)
            if compacted != media_caption:
                spacing_updates["media"] = media.model_copy(update={"caption": compacted})

        compact_method = method.model_copy(update=spacing_updates) if spacing_updates else method
        emoji_updates = {}

        for attr, entities_attr in (("text", "entities"), ("caption", "caption_entities")):
            value = getattr(compact_method, attr, None)
            if not isinstance(value, str) or not value or getattr(compact_method, entities_attr, None):
                continue
            parse_mode = getattr(compact_method, "parse_mode", None)
            if parse_mode is None or type(parse_mode).__name__ == "Default":
                parse_mode = default_parse_mode
            if parse_mode and str(parse_mode).lower().endswith("html"):
                converted = premium_emoji_text(value)
                if converted != value:
                    emoji_updates[attr] = converted

        media = getattr(compact_method, "media", None)
        media_caption = getattr(media, "caption", None) if media else None
        if (
            isinstance(media_caption, str)
            and media_caption
            and not getattr(media, "caption_entities", None)
        ):
            media_parse_mode = getattr(media, "parse_mode", None)
            if media_parse_mode is None or type(media_parse_mode).__name__ == "Default":
                media_parse_mode = default_parse_mode
            if media_parse_mode and str(media_parse_mode).lower().endswith("html"):
                converted = premium_emoji_text(media_caption)
                if converted != media_caption:
                    emoji_updates["media"] = media.model_copy(update={"caption": converted})

        markup = getattr(compact_method, "reply_markup", None)
        if isinstance(markup, InlineKeyboardMarkup):
            rows = []
            changed = False
            for row in markup.inline_keyboard:
                new_row = []
                for button in row:
                    # CopyTextButton already has Telegram's native copy glyph.
                    # Adding a custom emoji here would display two icons.
                    if button.icon_custom_emoji_id or button.copy_text is not None:
                        new_row.append(button)
                        continue
                    icon = next((PREMIUM_EMOJI_IDS[g] for g in sorted(PREMIUM_EMOJI_IDS, key=len, reverse=True) if g in button.text), None)
                    if icon:
                        clean = button.text
                        for glyph in sorted(PREMIUM_EMOJI_IDS, key=len, reverse=True):
                            clean = clean.replace(glyph, "").strip()
                        new_row.append(button.model_copy(update={"text": clean or button.text, "icon_custom_emoji_id": icon}))
                        changed = True
                    else:
                        new_row.append(button)
                rows.append(new_row)
            if changed:
                emoji_updates["reply_markup"] = markup.model_copy(update={"inline_keyboard": rows})
        candidate = compact_method.model_copy(update=emoji_updates) if emoji_updates else compact_method

        if _rich_message_enabled() and _is_payment_rich_screen(candidate):
            rich_method = _rich_send_method(candidate, bot)
            if rich_method is not None:
                try:
                    return await make_request(bot, rich_method)
                except TelegramBadRequest as exc:
                    # Rich Messages are additive. If a bot API rollout, client
                    # entitlement or one button type rejects the request, keep
                    # the original working screen and its callback contracts.
                    logger.warning(
                        "Rich Message rejected; falling back to classic Telegram message (%s)",
                        str(exc)[:240],
                    )
                    return await make_request(bot, compact_method)

        if candidate is method:
            return await make_request(bot, method)
        try:
            return await make_request(bot, candidate)
        except TelegramBadRequest as exc:
            error = str(exc).lower()
            if not any(marker in error for marker in ("emoji", "tg-emoji", "button_type_invalid")):
                raise
            return await make_request(bot, compact_method)

def _rich_button_html(button) -> str | None:
    """Serialize one existing inline button into Telegram Rich Message HTML."""
    raw_label = str(getattr(button, "text", "") or "")
    icon_id = getattr(button, "icon_custom_emoji_id", None)
    if not icon_id:
        icon_glyph = next((glyph for glyph in sorted(PREMIUM_EMOJI_IDS, key=len, reverse=True) if glyph in raw_label), None)
        if icon_glyph:
            icon_id = PREMIUM_EMOJI_IDS[icon_glyph]
            raw_label = raw_label.replace(icon_glyph, "").strip()
    label = html.escape(raw_label, quote=False)
    if icon_id:
        label = f'<tg-emoji emoji-id="{html.escape(str(icon_id), quote=True)}">▫️</tg-emoji> {label}'

    attrs: list[str] = []
    button_type = None
    if getattr(button, "url", None):
        button_type = "url"
        attrs.append(f'url="{html.escape(button.url, quote=True)}"')
    elif getattr(button, "callback_data", None) is not None:
        button_type = "callback_data"
        attrs.append(f'data="{html.escape(str(button.callback_data), quote=True)}"')
    elif getattr(button, "copy_text", None) is not None:
        button_type = "copy_text"
        copied = getattr(button.copy_text, "text", None)
        if copied is None and isinstance(button.copy_text, dict):
            copied = button.copy_text.get("text")
        if copied is None:
            return None
        attrs.append(f'text="{html.escape(str(copied), quote=True)}"')
    elif getattr(button, "web_app", None):
        button_type = "web_app"
        attrs.append(f'url="{html.escape(button.web_app.url, quote=True)}"')
    elif getattr(button, "login_url", None):
        button_type = "login_url"
        login = button.login_url
        attrs.append(f'url="{html.escape(login.url, quote=True)}"')
        if getattr(login, "forward_text", None):
            attrs.append(f'forward-text="{html.escape(login.forward_text, quote=True)}"')
        if getattr(login, "request_write_access", False):
            attrs.append("request-write-access")
    elif getattr(button, "switch_inline_query", None) is not None:
        button_type = "switch_inline_query"
        attrs.append(f'query="{html.escape(button.switch_inline_query, quote=True)}"')
    elif getattr(button, "switch_inline_query_current_chat", None) is not None:
        button_type = "switch_inline_query_current_chat"
        attrs.append(f'query="{html.escape(button.switch_inline_query_current_chat, quote=True)}"')
    elif getattr(button, "switch_inline_query_chosen_chat", None):
        button_type = "switch_inline_query_chosen_chat"
        chosen = button.switch_inline_query_chosen_chat
        attrs.append(f'query="{html.escape(chosen.query or "", quote=True)}"')
        for field, attr in (
            ("allow_user_chats", "allow-user-chats"),
            ("allow_bot_chats", "allow-bot-chats"),
            ("allow_group_chats", "allow-group-chats"),
            ("allow_channel_chats", "allow-channel-chats"),
        ):
            if getattr(chosen, field, False):
                attrs.append(attr)
    elif getattr(button, "disabled", None) is not None:
        button_type = "disabled"
    else:
        # Keep payment/game/unknown button types on the proven inline keyboard.
        return None

    attrs.insert(0, f'type="{button_type}"')
    style = getattr(button, "style", None)
    if style in {"primary", "success", "danger"} or (style == "link" and button_type == "callback_data"):
        attrs.append(f'style="{style}"')
    return f'<tg-button {" ".join(attrs)}>{label}</tg-button>'


def _html_with_explicit_line_breaks(value: str) -> str:
    """Convert text newlines to compact Rich Message breaks without blank-line gaps."""
    # Match the spacing used by regular Telegram messages and captions.
    normalized = _compact_message_spacing(value)
    parts = re.split(r"(<[^>]+>)", normalized)
    return "".join(
        part if part.startswith("<") else part.replace("\n", "<br>")
        for part in parts
    )


def rich_message_html(text: str, markup: InlineKeyboardMarkup | None) -> str | None:
    """Keep copy and button layout while preserving paragraphs in Telegram Rich UI."""
    if markup is None:
        return None
    rows = []
    for row in markup.inline_keyboard:
        converted = [_rich_button_html(button) for button in row]
        if any(button is None for button in converted):
            return None
        for offset in range(0, len(converted), 8):
            rows.append(
                '<tg-button-row>' + ''.join(converted[offset:offset + 8]) + '</tg-button-row>'
            )
    if not rows:
        return None
    body = _html_with_explicit_line_breaks(text or "")
    return (body + ("<br>" if body else "") + "".join(rows))

def _rich_message_enabled() -> bool:
    """Read the rollout flag; the middleware still restricts Rich UI to payment."""
    value = os.getenv("BOT_RICH_MESSAGES_ENABLED", "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


def _is_payment_rich_screen(method) -> bool:
    """Only the final payment-method screen may use Telegram Rich Messages."""
    text = getattr(method, "text", None) or getattr(method, "caption", None) or ""
    is_payment_copy = (
        ("<b>Оплата</b>" in text and "К оплате:" in text)
        or ("<b>Подписка на " in text and ("Итого:" in text or "Стоимость тарифа:" in text or "К оплате:" in text))
    )
    if not is_payment_copy:
        return False
    markup = getattr(method, "reply_markup", None)
    if not isinstance(markup, InlineKeyboardMarkup):
        return False
    return any(
        bool(getattr(button, "url", None))
        or str(getattr(button, "callback_data", "") or "").startswith((
            "device_upgrade_provider:", "device_upgrade_buy:",
            "pay_yookassa", "pay_stars", "pay_crypto",
        ))
        for row in markup.inline_keyboard
        for button in row
    )



def _rich_photo_message(
    text: str,
    markup: InlineKeyboardMarkup,
    photo,
    *,
    preprocessed: bool = False,
) -> InputRichMessage | None:
    """Build a single Rich Message with artwork first, caption below, and buttons last."""
    caption_text = text if preprocessed else premium_emoji_text(text)
    body = rich_message_html(caption_text, markup)
    if body is None:
        return None

    button_rows = re.findall(r"<tg-button-row>.*?</tg-button-row>", body, flags=re.DOTALL)
    caption = body
    for row in button_rows:
        caption = caption.replace(row, "")
    caption = re.sub(r"^(?:<br>)+|(?:<br>)+$", "", caption).strip()

    media_id = "bymevpn_artwork"
    # Keep the actual message copy outside <figcaption>: Telegram renders
    # figcaptions as secondary/muted text, which made entire screens hard to read.
    figure = f'<figure><img src="tg://photo?id={media_id}"/></figure>'
    html_body = figure
    if caption:
        html_body += "<br>" + caption
    if button_rows:
        html_body += "<br>" + "".join(button_rows)
    return InputRichMessage(
        html=html_body,
        media=[InputRichMessageMedia(id=media_id, media=InputMediaPhoto(media=photo))],
    )


def _rich_send_method(method, bot):
    """Build the Bot API Rich Message equivalent of a supported outgoing request."""
    markup = getattr(method, "reply_markup", None)
    if not isinstance(markup, InlineKeyboardMarkup):
        return None

    if isinstance(method, SendPhoto):
        if getattr(method, "caption_entities", None):
            return None
        caption = getattr(method, "caption", None) or ""
        parse_mode = getattr(method, "parse_mode", None)
        if parse_mode is None or type(parse_mode).__name__ == "Default":
            parse_mode = getattr(getattr(bot, "default", None), "parse_mode", None)
        if parse_mode and not str(parse_mode).lower().endswith("html"):
            return None
        rich = _rich_photo_message(caption, markup, method.photo, preprocessed=True)
        if rich is None:
            return None
        return SendRichMessage(
            chat_id=method.chat_id,
            rich_message=rich,
            business_connection_id=getattr(method, "business_connection_id", None),
            message_thread_id=getattr(method, "message_thread_id", None),
            direct_messages_topic_id=getattr(method, "direct_messages_topic_id", None),
            disable_notification=getattr(method, "disable_notification", None),
            protect_content=getattr(method, "protect_content", None),
            allow_paid_broadcast=getattr(method, "allow_paid_broadcast", None),
            message_effect_id=getattr(method, "message_effect_id", None),
            reply_parameters=getattr(method, "reply_parameters", None),
        )

    if isinstance(method, SendMessage):
        if getattr(method, "entities", None):
            return None
        parse_mode = getattr(method, "parse_mode", None)
        if parse_mode is None or type(parse_mode).__name__ == "Default":
            parse_mode = getattr(getattr(bot, "default", None), "parse_mode", None)
        if parse_mode and not str(parse_mode).lower().endswith("html"):
            return None
        body = rich_message_html(method.text, markup)
        if body is None:
            return None
        return SendRichMessage(
            chat_id=method.chat_id,
            rich_message=InputRichMessage(html=body),
            business_connection_id=getattr(method, "business_connection_id", None),
            message_thread_id=getattr(method, "message_thread_id", None),
            direct_messages_topic_id=getattr(method, "direct_messages_topic_id", None),
            disable_notification=getattr(method, "disable_notification", None),
            protect_content=getattr(method, "protect_content", None),
            allow_paid_broadcast=getattr(method, "allow_paid_broadcast", None),
            message_effect_id=getattr(method, "message_effect_id", None),
            reply_parameters=getattr(method, "reply_parameters", None),
        )

    if isinstance(method, EditMessageText):
        if getattr(method, "entities", None):
            return None
        parse_mode = getattr(method, "parse_mode", None)
        if parse_mode is None or type(parse_mode).__name__ == "Default":
            parse_mode = getattr(getattr(bot, "default", None), "parse_mode", None)
        if parse_mode and not str(parse_mode).lower().endswith("html"):
            return None
        body = rich_message_html(method.text or "", markup)
        if body is None:
            return None
        return method.model_copy(update={
            "text": None,
            "parse_mode": None,
            "entities": None,
            "link_preview_options": None,
            "reply_markup": None,
            "rich_message": InputRichMessage(html=body),
        })
    return None


MINIMALIST_BW_ICON_IDS = frozenset({
    "6005570495603282482", "5983399041197675256", "5825794181183836432",
    "5879841310902324730", "5769403330761593044", "5942877472163892475",
    "5771695636411847302", "5879785854284599288", "5884510167986343350",
    "5877465816030515018", "5967591100532134862", "5877485980901971030",
    "5877260593903177342", "5877301185639091664", "5877410604225924969",
    "5845943483382110702", "5967456680940671207", "5875082500023258804",
    "5879896690210639947", "5805532930662996322", "5877597667231534929",
    "5877468380125990242", "5927169041595634481", "5958376256788502078",
    "5985433648810171091", "5899757765743615694", "5879770735999717115",
    "5874960879434338403", "5875019892284985369", "5909201569898827582",
    "5872829476143894491", "5879813604068298387", "6023826881160157558",
    "6019098624678435283", "5879585266426973039",
})

_DESTRUCTIVE_PREFIXES = (
    "key_delete:", "key_delete_confirm:", "key_device_delete:",
    "key_device_delete_prompt:", "admin_del_", "admin_ban_user:",
    "admin_promo_delete:", "ad_cancel:", "ad_cancel_confirm:",
    "autorenew_unbind_confirm:", "admin_cleanup_do",
)

# Contextual help and informational navigation are not competing blue CTAs.
_SECONDARY_CALLBACKS = frozenset({
    "about", "trouble", "legal", "partner_referrals_list",
    "partner_payout_history", "payment_history", "notification_settings",
    "ad_my_applications", "key_history",
})

_ACTION_ICONS = {
    "my_keys": "subscription",
    "buy_vpn": "plans",
    "free_vpn": "free",
    "trial_free": "stars",
    "about": "about",
    "faq": "support",
    "support_faq": "support",
    "trouble": "support",
    "partner": "referrals",
    "partner_withdraw": "wallet",
    "partner_referrals_list": "history",
    "partner_payout_history": "history",
    "payment_history": "history",
    "notification_settings": "notifications_on",
    "ad_program": "ads",
    "ad_check_channel": "check",
    "ad_bonus_tiers": "list",
    "ad_my_applications": "list",
    "connection_guide": "connect",
    "pay_yookassa": "card",
    "pay_stars": "stars",
    "pay_crypto": "crypto",
    "key_history": "history",
    "admin_stats": "list",
    "admin_search": "search",
    "legal": "legal",
    "marketing_optin": "notifications_on",
    "marketing_optout": "notifications_off",
    "manage_payment_methods": "card",
}

_PREFIX_ICONS = (
    ("devtier_", "device_tier"),
    ("tariff_", "plans"),
    ("period_", "plans"),
    ("key_devices:", "devices"),
    ("key_device:", "devices"),
    ("key_info:", "subscription"),
    ("key_instructions:", "connect"),
    ("key_tiktok:", "ios"),
    ("key_renew:", "renew"),
    ("key_settings:", "settings"),
    ("manage_payment_methods", "card"),
    ("autorenew_", "settings"),
    ("support_topic:", "support"),
    ("ad_get_post:", "share"),
    ("ad_submit_post:", "share"),
    ("ad_admin_", "ads"),
    ("admin_user", "profile"),
    ("admin_promo", "coupon"),
)

# A fallback for external URLs and copy buttons without callback data.
_LABEL_ICONS = (
    ("пригласить друга", "referrals"),
    ("подарить", "gift"),
    ("поделиться", "share"),
    ("сообщить об ошибке", "feedback"),
    ("предложить улучшение", "feedback"),
    ("передать идею", "feedback"),
    ("написать в поддержку", "support"),
    ("скопировать", "copy"),
    ("установить", "download"),
    ("скачать", "download"),
    ("подключить", "connect"),
    ("продлить", "renew"),
    ("устройства", "devices"),
    ("поддержка", "support"),
    ("оплатить", "card"),
    ("криптовалют", "wallet"),
    ("telegram stars", "stars"),
    ("профиль", "profile"),
    ("история", "history"),
    ("главное меню", "back"),
)

_LEGACY_PREFIXES = (
    "🔑 ", "📱 ", "🛒 ", "💳 ", "⭐ ", "🎁 ", "👥 ",
    "📋 ", "📣 ", "🔙 ", "🏠 ", "🔄 ", "🔗 ",
    "📤 ", "✏️ ", "🗑 ", "🗑️ ", "💎 ", "🆘 ",
    "◀️ ", "◀ ", "← ", "↻ ",
)


def _is_navigation(text: str, callback: str) -> bool:
    label = text.strip().lower()
    if label.startswith(("←", "◀")):
        return True
    for legacy in ("🔙 ", "🏠 "):
        if label.startswith(legacy):
            label = label[len(legacy):]
            break
    return (
        callback == "back_to_menu"
        or label.startswith(("назад", "отмена", "главное меню", "к меню"))
        or label in {"закрыть", "отменить"}
    )


_PRIMARY_CALLBACKS = frozenset({
    "my_keys", "buy_vpn", "partner", "ad_check_channel",
    "connection_guide", "trial_free",
})
_PRIMARY_PREFIXES = ("key_instructions:", "ad_get_post:")
_SECONDARY_PREFIXES = (
    "devtier_", "support_topic:", "key_devices:",
    "key_device:", "key_settings:", "manage_payment_methods",
    "autorenew_", "ad_my_", "admin_", "pay_", "tariff_",
)


def _icon_for(text: str, callback: str, *, copy: bool, destructive: bool, back: bool) -> str | None:
    if destructive:
        return ICON_IDS["delete"]
    if back:
        return ICON_IDS["back"]
    if copy:
        return ICON_IDS["copy"]
    if callback.startswith("tariff_") and "устр." in text.casefold():
        return ICON_IDS["device_tier"]
    if callback.startswith("tariff_1_"):
        return ICON_IDS["tariff_1"]
    if callback.startswith(("tariff_3_", "tariff_6_", "tariff_12_")):
        return ICON_IDS["free"]
    if callback == "autorenew_checkout_toggle":
        return ICON_IDS["notifications_on"] if "включено" in text.casefold() else ICON_IDS["notifications_off"]
    if callback.startswith("autorenew_enable:"):
        return ICON_IDS["notifications_on"]
    if callback.startswith(("autorenew_unbind", "autorenew_cancel")):
        return ICON_IDS["notifications_off"]
    semantic = _ACTION_ICONS.get(callback)
    if semantic:
        return ICON_IDS[semantic]
    for prefix, semantic in _PREFIX_ICONS:
        if callback.startswith(prefix):
            return ICON_IDS[semantic]
    label = text.lstrip(" 🔑📱⭐💳🔗🎁💎📣🛒↻").lower()
    for prefix, semantic in _LABEL_ICONS:
        if label.startswith(prefix):
            return ICON_IDS[semantic]
    return None


def _button_style(label: str, callback: str, *, destructive: bool, navigation: bool) -> str:
    """All ordinary buttons are blue; danger stays red, rewards stay green."""
    if destructive:
        return "danger"
    if callback in {"trial_free", "channel_bonus_check"}:
        return "success"
    return "primary"


def themed_button(*args, **kwargs) -> TelegramInlineKeyboardButton:
    """Apply a coherent style and optional premium icon to any button.

    Callers may override the exact style or icon. Primary, reward and destructive
    actions use distinct Telegram button styles.
    """
    label = str(kwargs.get("text") or (args[0] if args else ""))
    callback = str(kwargs.get("callback_data") or "")
    destructive = callback.startswith(_DESTRUCTIVE_PREFIXES)
    navigation = _is_navigation(label, callback)

    # Omitted style is inferred; an explicit None keeps the button neutral.
    if "style" not in kwargs:
        kwargs["style"] = _button_style(label, callback, destructive=destructive, navigation=navigation)

    if (
        "icon_custom_emoji_id" not in kwargs
        and kwargs.get("copy_text") is None
        and os.getenv("BOT_PREMIUM_BUTTON_ICONS", "0").strip().lower() in {"1", "true", "yes", "on"}
    ):
        icon = _icon_for(
            label, callback, copy=kwargs.get("copy_text") is not None,
            destructive=destructive, back=navigation,
        )
        if icon:
            kwargs["icon_custom_emoji_id"] = icon
            # Avoid displaying the same icon twice in clients supporting
            # button custom emoji. When disabled we preserve old labels.
            clean = label
            for prefix in _LEGACY_PREFIXES:
                if clean.startswith(prefix):
                    clean = clean[len(prefix):]
                    break
            if clean != label:
                if "text" in kwargs:
                    kwargs["text"] = clean
                elif args:
                    args = (clean, *args[1:])
    return TelegramInlineKeyboardButton(*args, **kwargs)


def normalize_navigation(keyboard: InlineKeyboardMarkup | None) -> InlineKeyboardMarkup | None:
    """Keep back/cancel actions on the bottom, without changing their callbacks.

    Pagination arrows and actions such as 'Отменить автопродление' are not back buttons.
    """
    if keyboard is None:
        return None
    rows: list[list[TelegramInlineKeyboardButton]] = []
    navigation: list[TelegramInlineKeyboardButton] = []
    for row in keyboard.inline_keyboard:
        other = []
        for button in row:
            label = button.text.strip().lower()
            is_back = (
                label.startswith(("← ", "◀ ", "◀️ ", "🔙 ", "🏠 "))
                or (label in {"назад", "отмена", "главное меню", "закрыть"} and not button.url)
                or button.callback_data == "back_to_menu"
            )
            (navigation if is_back else other).append(button)
        if other:
            rows.append(other)
    if not navigation:
        return keyboard
    return InlineKeyboardMarkup(inline_keyboard=rows + [[button] for button in navigation])
