import time
from aiogram.types import InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder
from bot_style import ICON_IDS, themed_button as InlineKeyboardButton

from constants import (
    VALID_DEVICE_LIMITS, DEFAULT_DEVICE_LIMIT, WHITELIST_PACKAGES,
    get_price_for_months, validate_device_limit,
)
from config import APP_PUBLIC_URL

_SUPPORT_URL = "https://t.me/ByMeVPNSupportBot"

# Compact labels fit the three device choices on one Telegram row.
_DEVICE_BUTTON_LABELS = {2: "2 устр.", 5: "5 устр.", 10: "10 устр."}


def _device_option_button(months: int, count: int) -> InlineKeyboardButton:
    """Device allowance choices share one clear device emoji."""
    return InlineKeyboardButton(
        text=_DEVICE_BUTTON_LABELS[count],
        callback_data=f"tariff_{int(months)}_{count}",
        style="primary",
        icon_custom_emoji_id=ICON_IDS["device_option"],
    )


def _customer_menu(
    *, has_subscription: bool, trial_used: bool,
    trial_button_label: str = "Попробовать · 7 дней за 10 ₽",
    trial_button_action: str = "paid_trial",
) -> InlineKeyboardMarkup:
    """One dominant action per home state; secondary navigation stays neutral."""
    kb = InlineKeyboardBuilder()
    if has_subscription:
        kb.row(InlineKeyboardButton(text="Подписка", callback_data="my_keys", style="primary"))
        kb.row(InlineKeyboardButton(text="Тарифы и цены", callback_data="buy_vpn"))
    elif not trial_used:
        action = trial_button_action if trial_button_action in {"paid_trial", "buy_vpn"} else "paid_trial"
        kb.row(InlineKeyboardButton(
            text=trial_button_label, callback_data=action, style="primary",
            icon_custom_emoji_id=ICON_IDS["coupon"] if action == "paid_trial" else ICON_IDS["device_option"],
        ))
        if action != "buy_vpn":
            kb.row(InlineKeyboardButton(text="Тарифы и цены", callback_data="buy_vpn"))
    else:
        kb.row(InlineKeyboardButton(text="Выбрать подписку", callback_data="buy_vpn", style="primary"))
    kb.row(InlineKeyboardButton(text="Бонусные дни", callback_data="free_vpn", style="primary"))
    kb.row(
        InlineKeyboardButton(text="О сервисе", callback_data="about"),
        InlineKeyboardButton(text="Поддержка", url=support_url()),
    )
    return kb.as_markup()


def main_menu_new_user(
    trial_button_label: str = "Попробовать · 7 дней за 10 ₽",
    trial_button_action: str = "paid_trial",
) -> InlineKeyboardMarkup:
    return _customer_menu(
        has_subscription=False, trial_used=False,
        trial_button_label=trial_button_label,
        trial_button_action=trial_button_action,
    )


def main_menu_existing(trial_used: bool = False) -> InlineKeyboardMarkup:
    return _customer_menu(has_subscription=False, trial_used=trial_used)


def main_menu_with_keys(trial_used: bool = False) -> InlineKeyboardMarkup:
    return _customer_menu(has_subscription=True, trial_used=trial_used)


def main_menu_active(
    key_id: int, subscription_url: str = "", user_id: int | None = None,
    *, remaining_days: int | None = None, link_seed: str = "",
) -> InlineKeyboardMarkup:
    """Put the active subscriber's connection action first in the home menu."""
    kb = InlineKeyboardBuilder()
    connect_url = None
    if subscription_url:
        try:
            from app_links import build_subscription_page_url
            connect_url = build_subscription_page_url(subscription_url)
        except (RuntimeError, ValueError):
            connect_url = None
    if connect_url:
        connect_button = InlineKeyboardButton(text="Подключить VPN", url=connect_url, style="primary")
    else:
        connect_button = InlineKeyboardButton(
            text="Подключить VPN", callback_data=f"key_instructions:{key_id}", style="primary",
        )
    kb.row(connect_button)
    kb.row(InlineKeyboardButton(text="Подписка", callback_data="my_keys", style="primary"))
    kb.row(InlineKeyboardButton(text="Бонусные дни", callback_data="free_vpn", style="primary", icon_custom_emoji_id=ICON_IDS["free"]))
    kb.row(
        InlineKeyboardButton(text="О сервисе", callback_data="about"),
        InlineKeyboardButton(text="Поддержка", url=support_url()),
    )
    return kb.as_markup()


def main_menu_panel_active(
    subscription_url: str = "", user_id: int | None = None, *, link_seed: str = "",
) -> InlineKeyboardMarkup:
    """Server-only entitlement: do not pretend a missing local key exists."""
    kb = InlineKeyboardBuilder()
    url = ""
    if subscription_url:
        try:
            from app_links import build_subscription_page_url
            url = build_subscription_page_url(subscription_url)
        except (RuntimeError, ValueError):
            url = ""
        if url:
            kb.row(InlineKeyboardButton(text="Подключить VPN", url=url, style="primary"))
    if subscription_url and url:
        kb.row(InlineKeyboardButton(text="Подписка", callback_data="my_keys"))
    else:
        kb.row(InlineKeyboardButton(text="Подписка", callback_data="my_keys", style="primary"))
    kb.row(InlineKeyboardButton(text="Бонусные дни", callback_data="free_vpn", style="primary", icon_custom_emoji_id=ICON_IDS["free"]))
    kb.row(
        InlineKeyboardButton(text="О сервисе", callback_data="about"),
        InlineKeyboardButton(text="Поддержка", url=support_url()),
    )
    return kb.as_markup()


def main_menu_expired(*, key_ids: list[int]) -> InlineKeyboardMarkup:
    """Make renewal one tap away when exactly one expired key is unambiguous."""
    kb = InlineKeyboardBuilder()
    if len(key_ids) == 1:
        kb.row(InlineKeyboardButton(
            text="Продлить подписку", callback_data=f"key_renew:{key_ids[0]}", style="primary",
        ))
    elif key_ids:
        kb.row(InlineKeyboardButton(text="Продлить подписку", callback_data="my_keys", style="primary"))
    else:
        kb.row(InlineKeyboardButton(text="Выбрать подписку", callback_data="buy_vpn", style="primary"))
    kb.row(
        InlineKeyboardButton(text="Бонусные дни", callback_data="free_vpn", style="primary", icon_custom_emoji_id=ICON_IDS["free"]),
        InlineKeyboardButton(text="Поддержка", url=support_url()),
    )
    return kb.as_markup()


def back_to_menu() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="← В меню", callback_data="back_to_menu"))
    return kb.as_markup()


_SUPPORT_ISSUES = frozenset({"connection", "subscription", "payment", "devices", "trial", "account"})


def support_url(issue: str = "") -> str:
    """Carry an allowlisted issue type to the support bot, never a VPN secret."""
    return (
        f"{_SUPPORT_URL}?start=help_{issue}"
        if issue in _SUPPORT_ISSUES else _SUPPORT_URL
    )


def feedback_url() -> str:
    """Open the support bot using a standard Telegram deep link."""
    return "https://t.me/ByMeVPNSupportBot"


def authorized_user_menu() -> InlineKeyboardMarkup:
    """Compact navigation for signed-in app users."""
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="Подписка", callback_data="my_keys", style="primary"))
    kb.row(InlineKeyboardButton(text="Тарифы и цены", callback_data="buy_vpn"))
    kb.row(InlineKeyboardButton(text="Бонусные дни", callback_data="free_vpn", style="primary", icon_custom_emoji_id=ICON_IDS["free"]))
    kb.row(
        InlineKeyboardButton(text="О сервисе", callback_data="about"),
        InlineKeyboardButton(text="Поддержка", url=support_url()),
    )
    return kb.as_markup()


def tariff_selection_kb(
    devices: int = DEFAULT_DEVICE_LIMIT, discount_percent: int = 0,
    promo_tariff_months: int | None = None,
    promo_info: dict | None = None,
) -> InlineKeyboardMarkup:
    """Show final tariff prices, including the exact promotion applied at checkout."""
    devices = validate_device_limit(devices)

    kb = InlineKeyboardBuilder()
    for months in (1, 3, 6, 12):
        base_price, _ = get_price_for_months(months, devices)
        total_price = base_price
        suffix = ""

        if promo_info:
            binding = promo_info.get("tariff_binding")
            try:
                applies = binding is None or int(binding) == months
                promo_value = int(promo_info.get("discount_value") or 0)
            except (TypeError, ValueError):
                applies = False
                promo_value = 0

            promo_type = str(promo_info.get("promo_type") or "percent")
            if applies and promo_value > 0 and promo_type == "percent":
                total_price = round(base_price * (100 - promo_value) / 100)
            elif applies and promo_value > 0 and promo_type == "fixed_rub":
                total_price = max(0, base_price - promo_value)
            elif applies and promo_value > 0 and promo_type == "free_days":
                suffix = f" · +{promo_value} дней"
            else:
                applies = False

            if applies and total_price < base_price:
                base_label = f"{base_price:,}".replace(",", " ")
                suffix = f" вместо {base_label} ₽"
        else:
            applies = discount_percent > 0 and (
                promo_tariff_months is None or promo_tariff_months == months
            )
            if applies:
                total_price = round(base_price * (100 - discount_percent) / 100)
                suffix = " по промокоду"

        total_label = f"{total_price:,}".replace(",", " ")
        monthly_price = total_price // months
        monthly_label = f"{monthly_price:,}".replace(",", " ")
        period_label = {1: "1 месяц", 3: "3 месяца", 6: "6 месяцев", 12: "12 месяцев"}[months]
        if months == 1:
            label = f"{period_label} · {total_label} ₽{suffix}"
        else:
            label = f"{period_label} · {monthly_label} ₽/мес. · {total_label} ₽{suffix}"
        kb.row(InlineKeyboardButton(
            text=label, callback_data=f"tariff_{months}_{devices}",
            icon_custom_emoji_id="5983399041197675256",
        ))
    kb.row(InlineKeyboardButton(
        text="Белые списки",
        callback_data="whitelist_shop",
        icon_custom_emoji_id=ICON_IDS["site"],
    ))
    kb.row(InlineKeyboardButton(text="← Назад", callback_data="back_to_menu"))
    return kb.as_markup()



def whitelist_plans_kb() -> InlineKeyboardMarkup:
    """Show white-list traffic plans. Purchase is gated by active subscription."""
    kb = InlineKeyboardBuilder()
    for gb, price in WHITELIST_PACKAGES.items():
        kb.row(InlineKeyboardButton(
            text=f"{gb} ГБ · {price} ₽",
            callback_data=f"whitelist_buy:{gb}",
            icon_custom_emoji_id=ICON_IDS["device_tier"],
        ))
    kb.row(InlineKeyboardButton(text="← К тарифам", callback_data="buy_vpn", style="primary"))
    return kb.as_markup()


def checkout_device_kb(
    months: int, devices: int = DEFAULT_DEVICE_LIMIT, price_rub: int | None = None,
) -> InlineKeyboardMarkup:
    """Confirm the full order before any payment invoice is created."""
    devices = validate_device_limit(devices)
    kb = InlineKeyboardBuilder()
    device_buttons = {
        count: _device_option_button(months, count)
        for count in (2, 5, 10)
    }
    kb.row(device_buttons[2], device_buttons[5])
    kb.row(device_buttons[10])
    kb.row(InlineKeyboardButton(
        text="Промокод", callback_data="promo_enter",
        style="primary", icon_custom_emoji_id=ICON_IDS["coupon"],
    ))
    if price_rub is not None:
        amount = f"{int(price_rub):,}".replace(",", " ")
        kb.row(InlineKeyboardButton(
            text=f"К оплате · {amount} ₽",
            callback_data="checkout_payment",
            style="primary",
        ))
    kb.row(InlineKeyboardButton(text="← К тарифам", callback_data="buy_vpn", style="primary"))
    return kb.as_markup()


def _payment_button(
    *, label: str, callback: str, url: str, style: str | None, icon_id: str,
) -> InlineKeyboardButton:
    """Open the ready payment link directly, or retry invoice creation on tap."""
    if url:
        return InlineKeyboardButton(
            text=label, url=url, style=style, icon_custom_emoji_id=icon_id,
        )
    return InlineKeyboardButton(
        text=label, callback_data=callback, style=style, icon_custom_emoji_id=icon_id,
    )


def payment_provider_kb(
    price_rub: int, months: int = 1, devices: int = DEFAULT_DEVICE_LIMIT,
    *, provider_urls: dict[str, str] | None = None,
) -> InlineKeyboardMarkup:
    """One-screen checkout. Ready provider links open without another bot screen."""
    urls = provider_urls or {}
    kb = InlineKeyboardBuilder()
    kb.row(*[_device_option_button(months, count) for count in (2, 5, 10)])
    kb.row(_payment_button(
        label=f"ЮKassa · {price_rub} ₽", callback="pay_yookassa",
        url=str(urls.get("yookassa") or ""), style="primary",
        icon_id=ICON_IDS["card"],
    ))
    kb.row(_payment_button(
        label=f"Stars · {price_rub}", callback="pay_stars",
        url=str(urls.get("stars") or ""), style="primary",
        icon_id=ICON_IDS["stars"],
    ))
    kb.row(_payment_button(
        label=f"CryptoBot · {price_rub} ₽", callback="pay_crypto",
        url=str(urls.get("crypto") or ""), style="primary",
        icon_id=ICON_IDS["crypto"],
    ))
    kb.row(
        InlineKeyboardButton(
        text="Промокод", callback_data="promo_enter",
        style="primary", icon_custom_emoji_id=ICON_IDS["coupon"],
    ),
        InlineKeyboardButton(text="← Назад", callback_data="buy_vpn", style="primary"),
    )
    return kb.as_markup()


def payment_kb(
    price_rub: int, days: int, devices: int = DEFAULT_DEVICE_LIMIT,
    yookassa_url: str = "", months: int = 1,
) -> InlineKeyboardMarkup:
    """Choose device allowance, then select a payment provider."""
    kb = InlineKeyboardBuilder()
    kb.row(*[_device_option_button(months, count) for count in (2, 5, 10)])
    kb.row(InlineKeyboardButton(
        text=f"Stars · {price_rub}",
        callback_data="pay_stars", style="primary",
        icon_custom_emoji_id=ICON_IDS["stars"],
    ))
    kb.row(InlineKeyboardButton(
        text=f"ЮKassa · {price_rub} ₽",
        callback_data="pay_yookassa", style="primary",
        icon_custom_emoji_id=ICON_IDS["card"],
    ))
    kb.row(InlineKeyboardButton(
        text=f"CryptoBot · {price_rub} ₽",
        callback_data="pay_crypto", style="primary",
        icon_custom_emoji_id=ICON_IDS["crypto"],
    ))
    kb.row(InlineKeyboardButton(text="Ввести промокод", callback_data="promo_enter"))
    kb.row(InlineKeyboardButton(text="← Назад", callback_data="buy_vpn"))
    return kb.as_markup()


# ---------------------------------------------------------------------------
# Config name prompt
# ---------------------------------------------------------------------------

def cancel_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="Отмена", callback_data="back_to_menu"))
    return kb.as_markup()


# ---------------------------------------------------------------------------
# My keys
# ---------------------------------------------------------------------------

def my_keys_kb(keys: list) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    now = int(time.time())
    for k in keys:
        kid = k["id"]
        remark = k.get("remark") or f"Подписка #{kid}"
        status = "✅" if k.get("expiry", 0) > now else "⌛"
        kb.row(InlineKeyboardButton(
            text=f"{status} {remark}"[:64],
            callback_data=f"key_info:{kid}",
        ))
    kb.row(InlineKeyboardButton(text="В меню", callback_data="back_to_menu"))
    return kb.as_markup()



# One button per key keeps the list easy to scan.
def my_keys_list_kb(keys: list, has_history: bool = False) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    now = int(time.time())
    for k in keys:
        kid = k["id"]
        remark = k.get("remark") or f"#{kid}"
        status = "✅" if k.get("expiry", 0) > now else "⌛"
        kb.row(InlineKeyboardButton(
            text=f"{status} {remark}"[:64],
            callback_data=f"key_info:{kid}",
        ))
    if has_history:
        kb.row(InlineKeyboardButton(text="История подписок", callback_data="key_history"))
    kb.row(InlineKeyboardButton(text="В меню", callback_data="back_to_menu"))
    return kb.as_markup()


def key_history_kb(keys: list) -> InlineKeyboardMarkup:
    """List completed subscriptions separately from the current VPN key."""
    kb = InlineKeyboardBuilder()
    for key in sorted(keys, key=lambda item: (item.get("expiry", 0), item.get("id", 0)), reverse=True):
        remark = key.get("remark") or f"#{key['id']}"
        kb.row(InlineKeyboardButton(
            text=f"⌛ {remark} · до {time.strftime('%d.%m.%Y', time.localtime(key.get('expiry', 0)))}"[:64],
            callback_data=f"key_info:{key['id']}",
        ))
    kb.row(InlineKeyboardButton(text="← К подписке", callback_data="my_keys"))
    kb.row(InlineKeyboardButton(text="В меню", callback_data="back_to_menu"))
    return kb.as_markup()


# Key detail: keep the two most common actions visible, group secondary ones.
def key_detail_kb(
    key_id: int,
    has_autorenew: bool = False,
    autorenew_active: bool = False,
    subscription_url: str = "",
    has_history: bool = False,
    is_active: bool = True,
    user_id: int | None = None,
    link_seed: str = "",
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    connect_url = None
    if subscription_url:
        try:
            from app_links import build_subscription_page_url
            connect_url = build_subscription_page_url(subscription_url)
        except (RuntimeError, ValueError):
            connect_url = None
    connect_button = (
        InlineKeyboardButton(text="Подключить VPN", url=connect_url, style="primary")
        if connect_url else
        InlineKeyboardButton(text="Подключить VPN", callback_data=f"key_instructions:{key_id}", style="primary")
    )
    if is_active:
        kb.row(connect_button)
        kb.row(
            InlineKeyboardButton(text="Продлить", callback_data=f"key_renew:{key_id}"),
            InlineKeyboardButton(text="Мои устройства", callback_data=f"key_devices:{key_id}"),
        )
        kb.row(InlineKeyboardButton(
            text="TikTok на iPhone",
            callback_data=f"key_tiktok:{key_id}",
        ))
    else:
        # An expired entitlement must not suggest that the tunnel is usable.
        kb.row(InlineKeyboardButton(text="Продлить VPN", callback_data=f"key_renew:{key_id}", style="primary"))
        kb.row(InlineKeyboardButton(text="Мои устройства", callback_data=f"key_devices:{key_id}"))
    kb.row(InlineKeyboardButton(text="Автопродление", callback_data=f"manage_payment_methods:{key_id}"))
    kb.row(InlineKeyboardButton(text="← В меню", callback_data="back_to_menu"))
    return kb.as_markup()


def key_devices_kb(
    key_id: int, devices: list[dict] | None = None, page: int = 0,
    *, current_limit: int | None = None, active: bool = True,
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    devices = devices or []
    page_size = 10
    page = max(0, min(int(page), max(0, (len(devices) - 1) // page_size)))
    start = page * page_size
    for device in devices[start:start + page_size]:
        label = device.get("model") or device.get("os") or "Устройство"
        label = label[:34]
        kb.row(InlineKeyboardButton(
            text=f"{label} · {device.get('last_seen_label', '—')}"[:64],
            callback_data=f"key_device:{key_id}:{device['id']}",
        ))
    pages = max(1, (len(devices) + page_size - 1) // page_size)
    if pages > 1:
        row = []
        if page > 0:
            row.append(InlineKeyboardButton(text="←", callback_data=f"key_devices:{key_id}:{page - 1}"))
        row.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data=f"key_devices:{key_id}:{page}"))
        if page + 1 < pages:
            row.append(InlineKeyboardButton(text="→", callback_data=f"key_devices:{key_id}:{page + 1}"))
        kb.row(*row)
    # Each visit to this screen loads fresh device data; no refresh button needed.
    if active and (current_limit is None or 0 < current_limit < 10):
        kb.row(InlineKeyboardButton(text="Увеличить лимит устройств", callback_data=f"device_upgrade:{key_id}", style="primary"))
    if active:
        kb.row(InlineKeyboardButton(
            text="Сбросить ссылку подписки",
            callback_data=f"key_reissue_confirm:{key_id}",
            style="danger",
        ))
    kb.row(InlineKeyboardButton(text="← К подписке", callback_data=f"key_info:{key_id}"))
    return kb.as_markup()


def key_device_detail_kb(key_id: int, device_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(
        text="Удалить устройство", callback_data=f"key_device_delete_prompt:{key_id}:{device_id}", style="danger",
    ))
    kb.row(InlineKeyboardButton(text="← К устройствам", callback_data=f"key_devices:{key_id}"))
    return kb.as_markup()


def confirm_delete_device_kb(key_id: int, device_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(
        text="Да, удалить устройство", callback_data=f"key_device_delete:{key_id}:{device_id}", style="danger",
    ))
    kb.row(InlineKeyboardButton(text="Отмена", callback_data=f"key_device:{key_id}:{device_id}"))
    return kb.as_markup()


def key_settings_kb(key_id: int) -> InlineKeyboardMarkup:
    """Compatibility screen for older subscription-settings callbacks."""
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(
        text="Автопродление",
        callback_data=f"manage_payment_methods:{key_id}",
        style="primary",
    ))
    kb.row(InlineKeyboardButton(text="← К подписке", callback_data=f"key_info:{key_id}"))
    return kb.as_markup()


def confirm_reissue_kb(key_id: int, challenge: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(
        text="Да, сбросить ссылку",
        callback_data=f"key_reissue:{key_id}:{challenge}",
        style="danger",
    ))
    kb.row(InlineKeyboardButton(text="Отмена", callback_data=f"key_devices:{key_id}"))
    return kb.as_markup()


def autorenew_cancel_confirm_kb(
    key_id: int, *, remove_saved_method: bool = False,
) -> InlineKeyboardMarkup:
    """Confirm disabling auto-renew or removing an inactive saved payment method."""
    kb = InlineKeyboardBuilder()
    action = "Удалить сохранённый способ оплаты" if remove_saved_method else "Отключить автопродление"
    kb.row(InlineKeyboardButton(text=action, callback_data=f"autorenew_unbind_confirm:{key_id}", style="danger"))
    kb.row(InlineKeyboardButton(text="← Назад", callback_data=f"manage_payment_methods:{key_id}"))
    return kb.as_markup()


def manage_payment_methods_kb(
    card_title: str = "",
    is_checked: bool = True,
    key_id: int = 0,
    has_card: bool = False,
    autorenew_active: bool = False,
) -> InlineKeyboardMarkup:
    """Payment-methods screen. Only shows a card when one is really saved."""
    kb = InlineKeyboardBuilder()
    if has_card:
        if autorenew_active:
            kb.row(InlineKeyboardButton(
                text="Отключить автопродление",
                callback_data=f"autorenew_unbind_prompt:{key_id}",
                style="danger",
            ))
        else:
            kb.row(InlineKeyboardButton(
                text="Включить автопродление",
                callback_data=f"autorenew_enable:{key_id}",
                style="primary",
            ))
            kb.row(InlineKeyboardButton(
                text="Удалить сохранённый способ оплаты",
                callback_data=f"autorenew_unbind_prompt:{key_id}",
                style="danger",
            ))
    else:
        renew_callback = f"key_renew:{key_id}" if key_id else "buy_vpn"
        kb.row(InlineKeyboardButton(text="Продлить вручную", callback_data=renew_callback))
    kb.row(InlineKeyboardButton(text="← К подписке" if key_id else "🏠 В меню", callback_data=f"key_info:{key_id}" if key_id else "back_to_menu"))
    return kb.as_markup()


def confirm_delete_kb(key_id: int) -> InlineKeyboardMarkup:
    """Make cancelling billing plainly distinct from deleting VPN access."""
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(
        text="Удалить доступ сейчас",
        callback_data=f"key_delete_confirm:{key_id}",
        style="danger",
    ))
    kb.row(InlineKeyboardButton(
        text="Только отключить автопродление",
        callback_data=f"manage_payment_methods:{key_id}",
    ))
    kb.row(InlineKeyboardButton(text="← Назад", callback_data=f"key_info:{key_id}"))
    return kb.as_markup()


# ---------------------------------------------------------------------------
# After key delivery
# ---------------------------------------------------------------------------

def after_key_kb(
    subscription_url: str = "", user_id: int | None = None,
    key_id: int | None = None, *, link_seed: str = "",
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    connect_url = None
    if subscription_url:
        try:
            from app_links import build_subscription_page_url
            connect_url = build_subscription_page_url(subscription_url)
        except (RuntimeError, ValueError):
            connect_url = None
    kb.row(InlineKeyboardButton(
        text="Подключить VPN", url=connect_url, style="primary",
        icon_custom_emoji_id=ICON_IDS["connect"],
    ) if connect_url else InlineKeyboardButton(
        text="Подключить VPN", callback_data="connection_guide", style="primary",
        icon_custom_emoji_id=ICON_IDS["connect"],
    ))
    kb.row(
        InlineKeyboardButton(text="В меню", callback_data="back_to_menu"),
        InlineKeyboardButton(text="Подписка", callback_data="my_keys"),
    )
    return kb.as_markup()


def app_open_kb(redirect_url: str, deep_link: str = "") -> InlineKeyboardMarkup:
    """One-tap handover to the mobile app, with copy as a manual fallback."""
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(
        text="Открыть приложение",
        url=redirect_url,
    ))
    if deep_link:
        if len(deep_link) <= 256:
            kb.row(InlineKeyboardButton(
                text="Скопировать ссылку входа",
                copy_text={"text": deep_link},
            ))
        else:
            # Telegram CopyTextButton is limited to 256 characters.
            # A long credential must not make the entire login message fail.
            kb.row(InlineKeyboardButton(
                text="Подписка", callback_data="my_keys",
            ))
    return kb.as_markup()


# ---------------------------------------------------------------------------
# Legal
# ---------------------------------------------------------------------------

def legal_kb() -> InlineKeyboardMarkup:
    """Legal information keyboard - matches screenshot exactly."""
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(
        text="Договор публичной оферты",
        url="https://telegra.ph/Publichnaya-oferta-na-okazanie-uslug-ByMeVPN-10-25",
        icon_custom_emoji_id=ICON_IDS["legal"],
    ))
    kb.row(InlineKeyboardButton(
        text="Политика конфиденциальности",
        url="https://telegra.ph/Politika-v-otnoshenii-obrabotki-personalnyh-dannyh-ByMeVPN-10-25",
        icon_custom_emoji_id=ICON_IDS["privacy"],
    ))
    kb.row(InlineKeyboardButton(
        text="Соглашение об автопродлении",
        url="https://telegra.ph/Soglashenie-ob-avtomaticheskom-prodlenii-podpiski-ByMeVPN-10-25",
        icon_custom_emoji_id=ICON_IDS["renew"],
    ))
    kb.row(InlineKeyboardButton(text="← В меню", callback_data="back_to_menu"))
    return kb.as_markup()
