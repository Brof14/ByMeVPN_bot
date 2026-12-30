"""
Extended admin panel.
Features: stats, extended stats, broadcast, user list, user search,
          delete user, edit key days, reset trial, personal message,
          payment history, export CSV.
"""
import asyncio
from html import escape
import io
import logging
import math
import time
from datetime import datetime
from urllib.parse import urlsplit

from aiogram import Bot, F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    BufferedInputFile,
)

from config import ADMIN_IDS, XUI_URL, XUI_USERNAME
from database import (
    get_admin_stats, get_extended_stats,
    get_all_users, get_users_count, get_all_users_paginated,
    find_user_by_id, delete_user_and_keys,
    get_user_keys, set_key_days, update_key_remark,
    set_trial_used, reset_trial_for_user, get_user_payments, get_payment_by_id,
    get_all_users_csv, extend_key,
    add_refund, get_user_refunds, get_all_refunds, get_refund_stats,
    get_payment_stats,
    get_all_keys_paginated, get_keys_count,
    create_promo_code, get_all_promo_codes, delete_promo_code, validate_promo_code,
    has_trial_used, get_db,
    get_key_errors, get_key_errors_count, delete_key_error, get_user_key_errors,
    log_admin_action, get_admin_logs,
    ban_user, unban_user, add_manual_days,
    create_giveaway, get_active_giveaways, get_giveaway_by_id,
    set_giveaway_status,
    create_broadcast_campaign,
    get_conversion_funnel,
    get_performance_summary,
)
from states import AdminFlow
from utils import safe_answer
from constants import (
    format_timestamp as fmt_date,
    format_days_left as fmt_days_left,
    MAX_GRANT_DAYS,
    VALID_DEVICE_LIMITS,
)
from xui_client import delete_xui_user
from bot_style import themed_button as InlineKeyboardButton

logger = logging.getLogger(__name__)
router = Router()


def _is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS


async def _fill_missing_usernames(bot: Bot, users: list[dict]) -> None:
    """Backfill usernames for older rows when Telegram still exposes the chat."""
    from database import ensure_user

    async def refresh(user: dict) -> None:
        if user.get("username"):
            return
        try:
            chat = await bot.get_chat(user["user_id"])
            username = getattr(chat, "username", None)
            if username:
                user["username"] = username
                await ensure_user(user["user_id"], username)
        except Exception:
            # Some users have no public username or Telegram no longer exposes
            # the private chat; the numeric ID remains the reliable identifier.
            return

    await asyncio.gather(*(refresh(user) for user in users))


# ── keyboards ─────────────────────────────────────────────────────────────

_ADMIN_HOME_TEXT = "<b>ByMeVPN · Админ-панель</b>\n\nОсновные показатели и управление."


def _main_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Обзор", callback_data="admin_stats"),
         InlineKeyboardButton(text="Клиенты", callback_data="admin_clients_menu")],
        [InlineKeyboardButton(text="Финансы", callback_data="admin_finance_menu"),
         InlineKeyboardButton(text="Рост", callback_data="admin_growth")],
        [InlineKeyboardButton(text="Найти клиента", callback_data="admin_search"),
         InlineKeyboardButton(text="Система", callback_data="admin_ops_menu")],
    ])


def _clients_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Пользователи", callback_data="admin_users:0"),
         InlineKeyboardButton(text="Подписки", callback_data="admin_all_keys:0")],
        [InlineKeyboardButton(text="Найти клиента", callback_data="admin_search")],
        [InlineKeyboardButton(text="Экспорт пользователей", callback_data="admin_export_users_csv")],
        [InlineKeyboardButton(text="← Главное меню", callback_data="admin_menu")],
    ])


def _finances_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Недельный отчёт", callback_data="admin_finance"),
         InlineKeyboardButton(text="Расходы", callback_data="admin_expenses")],
        [InlineKeyboardButton(text="Платежи", callback_data="admin_payments"),
         InlineKeyboardButton(text="Возвраты", callback_data="admin_refunds")],
        [InlineKeyboardButton(text="Проблемные платежи", callback_data="admin_payment_incidents")],
        [InlineKeyboardButton(text="← Главное меню", callback_data="admin_menu")],
    ])


@router.callback_query(F.data == "admin_churn_feedback")
async def cb_admin_churn_feedback(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    from database import get_churn_feedback_summary
    try:
        summary = await get_churn_feedback_summary(90)
    except Exception as exc:
        logger.warning("Churn feedback report unavailable (%s)", type(exc).__name__)
        await callback.message.answer("Отчёт пока недоступен.")
        return
    labels = {
        "connection": "Не подключается",
        "price": "Цена",
        "not_needed": "Нет потребности",
        "payment": "Проблемы оплаты",
        "other": "Другое",
    }
    lines = ["<b>Причины ухода · 90 дней</b>", "",
             "Добровольные ответы, не репрезентативны для всех клиентов."]
    for key, count in sorted(summary.items(), key=lambda item: -item[1]):
        lines.append(f"{labels.get(key, 'Другое')}: {count}")
    if not summary:
        lines.append("Нет ответов.")
    await callback.message.edit_text(
        "\n".join(lines), parse_mode="HTML", reply_markup=_growth_kb(),
    )


@router.callback_query(F.data == "admin_source_revenue")
async def cb_admin_source_revenue(callback: CallbackQuery):
    """Show measured revenue without pretending it is profit or ROAS."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    from acquisition_revenue import source_revenue_snapshot
    try:
        cohorts = await source_revenue_snapshot(days=30)
    except Exception as exc:
        logger.warning("Source revenue report unavailable (%s)", type(exc).__name__)
        await callback.message.answer("Не удалось получить статистику источников.")
        return
    lines = ["<b>Источники привлечения · 30 дней</b>", "",
             "Полноценные подписки показаны отдельно от платных пробников.",
             "Stars не пересчитываются в рубли. CAC рассчитывается только при наличии фактического бюджета кампании.",
             "LTV не прогнозируется: показана только наблюдаемая выручка после локально записанных возвратов."]
    for name, row in list(cohorts["by_source"].items())[:15]:
        gross = row["gross_by_currency"]
        trial_gross = row.get("gross_trial_by_currency", {})
        money = ", ".join(
            f"{amount} {escape(currency)}" for currency, amount in sorted(gross.items())
        ) or "0"
        trial_money = ", ".join(
            f"{amount} {escape(currency)}" for currency, amount in sorted(trial_gross.items())
        ) or "0"
        lines.append(
            f"\n<b>{escape(name)}</b>: пользователей {row['started']}; "
            f"подключились {row['connected']}; начали пробник {row.get('trial', 0)}; "
            f"оплатили пробник {row.get('trial_paid', 0)}; полноценных оплат {row['paid']}; "
            f"выручка подписок {money}; пробники {trial_money}"
        )
    if not cohorts["by_source"]:
        lines.append("\nНет событий за выбранный период.")
    lines.extend(["", "<b>Кампании и креативы</b>"])
    campaign_rows = cohorts.get("by_campaign") or []
    for row in campaign_rows[:8]:
        full = ", ".join(
            f"{value} {escape(currency)}"
            for currency, value in sorted(row["gross_full_by_currency"].items())
        ) or "0"
        trial = ", ".join(
            f"{value} {escape(currency)}"
            for currency, value in sorted(row["gross_trial_by_currency"].items())
        ) or "0"
        cac = f"{row['cac_rub']:.2f} ₽" if row["cac_rub"] is not None else "нет подтверждённого бюджета"
        observed_value = row.get("realized_ltv_rub_to_date_per_full_payer")
        observed = (
            f"{observed_value:.2f} ₽/полного плательщика"
            if observed_value is not None else "нет полноценных оплат"
        )
        roas_value = row.get("observed_roas_multiple")
        observed_roas = f"{roas_value:.3f}×" if roas_value is not None else "—"
        trial_to_full = row.get("trial_to_full_conversion_pct")
        trial_conversion = f"{trial_to_full:.1f}%" if trial_to_full is not None else "—"
        cta_rate = row.get("cta_click_rate_pct")
        cta_conversion = f"{cta_rate:.1f}%" if cta_rate is not None else "—"
        ticket = ", ".join(
            f"{value:.2f} {escape(currency)}"
            for currency, value in sorted(row.get("average_full_ticket_by_currency", {}).items())
        ) or "—"
        label = " / ".join(part for part in (row["source"], row["campaign"], row["creative"]) if part)
        lines.append(
            f"\n<b>{escape(label or row['source'])}</b>: "
            f"{row['registrations']} регистраций · {row['trial_users']} пробников · "
            f"{row['full_payers']} полноценных плательщиков"
            f"\nПробник → подписка: {trial_conversion} · повторных покупателей: "
            f"{row.get('repeat_buyers', 0)} ({row.get('repeat_purchase_count', 0)} оплат)"
            f"\nСредний чек: {ticket} · CTA: {row.get('cta_clicked_users', 0)}/"
            f"{row.get('cta_exposed_users', 0)} кликов ({cta_conversion}; "
            f"пробник {row.get('cta_trial_clicked_users', 0)}, тарифы {row.get('cta_tariffs_clicked_users', 0)})"
            f"\nВыручка подписок: {full} · пробники: {trial}"
            f"\nCAC: {cac} · фактическая LTV на сегодня: {observed} · "
            f"выручка после возвратов / расходы на рекламу: {observed_roas}"
        )
    if not campaign_rows:
        lines.append("Нет first-touch записей по кампаниям за период.")
    await callback.message.edit_text(
        "\n".join(lines), parse_mode="HTML",
        reply_markup=_growth_kb(),
    )


@router.callback_query(F.data == "admin_economics")
async def cb_admin_economics(callback: CallbackQuery):
    """Read-only, per-currency commerce summary; never fabricate net profit."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    from business_metrics import economic_overview
    try:
        data = await economic_overview()
    except Exception as exc:
        logger.warning("Economics report unavailable (%s)", type(exc).__name__)
        await callback.message.answer("Отчёт временно недоступен.", reply_markup=_growth_kb())
        return
    lines = ["<b>Экономика и воронка · 30 дней</b>", "", "<b>Воронка</b>"]
    for step in data["milestones"]:
        lines.append(f"{step['label']}: <b>{step['users']}</b>")
    conversion = data["paid_from_views_pct"]
    lines.append(
        "Оплатили после просмотра: <b>"
        + (f"{conversion:.1f}%" if conversion is not None else "нет данных")
        + "</b>"
    )
    lines += ["", "<b>Успешные платежи</b>"]
    for currency, summary in data["payments"].items():
        average = data["average_ticket_by_currency"].get(currency)
        average_label = f" · средний платёж {average:.2f} {escape(currency)}" if average is not None else ""
        lines.append(
            f"{escape(currency)}: <b>{summary['gross']}</b> · {summary['count']} платежей{average_label}"
        )
    if not data["payments"]:
        lines.append("Нет подтверждённых полноценных подписок за период.")
    lines += ["", "<b>По способу оплаты</b>"]
    for method, currencies in data.get("payments_by_method", {}).items():
        parts = []
        for currency, values in sorted(currencies.items()):
            parts.append(
                f"{values['full_gross']} {escape(currency)} подписки · "
                f"{values['full_count']} оплат; "
                f"{values['trial_gross']} {escape(currency)} пробники · "
                f"{values['trial_count']} оплат"
            )
        lines.append(f"{escape(method)}: " + "; ".join(parts))
    if not data.get("payments_by_method"):
        lines.append("Нет данных по способам оплаты.")
    lines += ["", "<b>Платные пробники отдельно</b>"]
    for currency, summary in data.get("trial_payments", {}).items():
        lines.append(
            f"{escape(currency)}: <b>{summary['gross']}</b> · {summary['count']} пробников"
        )
    if not data.get("trial_payments"):
        lines.append("Нет подтверждённых оплат пробника за период.")
    lines += ["", "<b>Возвраты в учёте</b>"]
    for currency, summary in data["recorded_refunds"].items():
        lines.append(f"{escape(currency)}: <b>{summary['recorded_amount']}</b> · {summary['count']} операций")
    if not data["recorded_refunds"]:
        lines.append("Записанных возвратов нет.")
    lines.append("<b>Возвраты по способу оплаты</b>")
    for method, currencies in data.get("refunds_by_method", {}).items():
        parts = [
            f"{values['recorded_amount']} {escape(currency)} · {values['count']} операций"
            for currency, values in sorted(currencies.items())
        ]
        lines.append(f"{escape(method)}: " + "; ".join(parts))
    if not data.get("refunds_by_method"):
        lines.append("Нет записанных возвратов по способам оплаты.")
    lines += ["", "<b>Учтённые расходы (₽)</b>"]
    labels = {"vps": "Серверы", "marketing": "Реклама", "staff": "Сотрудники",
              "processing": "Комиссии", "other": "Прочее"}
    for code, amount in data["costs_rub"].items():
        lines.append(f"{labels[code]}: {amount if amount is not None else 'не указаны'}")
    lines += [
        "",
        "<b>Реферальные вознаграждения</b>",
        f"Денежные комиссии начислены: <b>{data['referral_commissions_rub']} ₽</b> · {data['referral_commission_count']} начислений",
        f"Бонусные дни в когорте приглашений: <b>{data['referral_bonus_days']}</b> · не денежный расход",
    ]
    if data["known_rub_balance"] is not None:
        lines.append(f"Частичный результат по RUB: <b>{data['known_rub_balance']} ₽</b>")
    else:
        lines.append("Прибыль не рассчитана: не указаны все реальные расходы.")
    if data["marketing_spend_per_new_payer_rub"] is not None:
        lines.append(
            "Реклама / новый платящий: "
            f"<b>{data['marketing_spend_per_new_payer_rub']:.2f} ₽</b> "
            "(не CAC; без разбивки по источникам)"
        )
    lines.extend([
        "CAC по источникам: не рассчитан — нет расходов, распределённых по каждому source.",
        "LTV: не рассчитан — нужны созревшие когорты и накопленная выручка по сроку жизни клиентов.",
    ])
    lines += [
        "",
        "Этапы воронки — независимые события, не обязательная последовательность.",
        "Звёзды не переводятся в рубли. Возвраты — только записанные в базе; chargeback/споры провайдера отдельно не синхронизируются.",
        "Частичный RUB-результат не является полной чистой прибылью.",
    ]
    await callback.message.edit_text(
        "\n".join(lines), parse_mode="HTML", reply_markup=_growth_kb(),
    )


@router.callback_query(F.data == "admin_payment_incidents")
async def cb_admin_payment_incidents(callback: CallbackQuery):
    """Read-only reconciliation queue; never silently grant/refund twice."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    from billing_incidents import read_billing_incidents
    try:
        incidents = await read_billing_incidents()
    except Exception as exc:
        logger.error("Billing incident query failed (%s)", type(exc).__name__)
        await callback.message.answer("Не удалось получить список платежей для сверки.")
        return
    lines = ["<b>Проблемные платежи</b>", "",
             "Данные для сверки; повторная выдача и возврат не выполняются автоматически."]
    buttons = []
    for entry in incidents:
        reason = escape(str(entry["status"]))
        provider = escape(str(entry["provider"]))
        invoice_id = escape(str(entry["invoice_id"]))
        lines.append(f"\n{provider} · <code>{invoice_id}</code> · {reason}")
        uid = entry.get("user_id")
        if uid:
            buttons.append([InlineKeyboardButton(
                text=f"Клиент {int(uid)}", callback_data=f"admin_user:{int(uid)}"
            )])
    if not incidents:
        lines.append("\nВ журнале не найдено операций, ожидающих сверки.")
    buttons.append([InlineKeyboardButton(text="← К финансам", callback_data="admin_finance_menu")])
    await callback.message.edit_text(
        "\n".join(lines), parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


def _growth_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Воронка", callback_data="admin_funnel"),
         InlineKeyboardButton(text="Промокоды", callback_data="admin_promo_codes")],
        [InlineKeyboardButton(text="Рефералы", callback_data="admin_referrals"),
         InlineKeyboardButton(text="Реклама", callback_data="ad_admin_list")],
        [InlineKeyboardButton(text="Розыгрыши", callback_data="admin_giveaways"),
         InlineKeyboardButton(text="Рассылки", callback_data="admin_broadcast")],
        [InlineKeyboardButton(text="Другие отчёты", callback_data="admin_growth_tools")],
        [InlineKeyboardButton(text="← Главное меню", callback_data="admin_menu")],
    ])


def _growth_tools_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Оплаты и конверсия", callback_data="admin_checkout_funnel"),
         InlineKeyboardButton(text="Выручка по источникам", callback_data="admin_source_revenue")],
        [InlineKeyboardButton(text="Органический рост", callback_data="admin_referral_funnel"),
         InlineKeyboardButton(text="Причины ухода", callback_data="admin_churn_feedback")],
        [InlineKeyboardButton(text="Проверка рефералов", callback_data="admin_referral_risk"),
         InlineKeyboardButton(text="Экономика · 30 дней", callback_data="admin_economics")],
        [InlineKeyboardButton(text="← К росту", callback_data="admin_growth")],
    ])


def _operations_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Статус системы", callback_data="admin_system"),
         InlineKeyboardButton(text="Сверить подписки", callback_data="admin_subscription_reconcile")],
        [InlineKeyboardButton(text="Ошибки", callback_data="admin_key_errors:0"),
         InlineKeyboardButton(text="Логи", callback_data="admin_logs:0")],
        [InlineKeyboardButton(text="Обслуживание", callback_data="admin_ops_tools")],
        [InlineKeyboardButton(text="Настройки", callback_data="admin_settings")],
        [InlineKeyboardButton(text="← Главное меню", callback_data="admin_menu")],
    ])


def _operations_tools_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Очистка ключей", callback_data="admin_cleanup")],
        [InlineKeyboardButton(text="Пробник всем", callback_data="admin_mass_trial"),
         InlineKeyboardButton(text="Дни всем", callback_data="admin_mass_days")],
        [InlineKeyboardButton(text="Экспорт данных", callback_data="admin_export_csv")],
        [InlineKeyboardButton(text="← К системе", callback_data="admin_ops_menu")],
    ])


def _subscription_recovery_keyboard(item: dict) -> InlineKeyboardMarkup:
    rows = []
    if item.get("eligible"):
        rows.append([InlineKeyboardButton(
            text="Подтвердить точное восстановление",
            callback_data=f"admin_recovery_confirm:{int(item['key_id'])}",
        )])
    elif item.get("key_id"):
        rows.append([InlineKeyboardButton(
            text="Открыть карточку ключа",
            callback_data=f"admin_key_detail:{int(item['key_id'])}:{int(item['user_id'])}",
        )])
    rows.append([InlineKeyboardButton(text="← Система", callback_data="admin_ops_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("admin_recovery_preview:"))
async def cb_subscription_recovery_preview(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    try:
        key_id = int(callback.data.split(":", 1)[1])
        from subscription_recovery import assess_key_recovery, format_recovery_preview
        item = await assess_key_recovery(key_id)
        await callback.message.answer(
            format_recovery_preview(item), parse_mode="HTML",
            reply_markup=_subscription_recovery_keyboard(item),
        )
    except (ValueError, IndexError):
        await callback.message.answer("Некорректный номер ключа. Сверьте подписки заново.")
    except Exception as exc:
        logger.warning("Subscription recovery preview failed (%s)", type(exc).__name__)
        await callback.message.answer("Не удалось подготовить восстановление. Панель не изменялась.")


@router.callback_query(F.data.startswith("admin_recovery_confirm:"))
async def cb_subscription_recovery_confirm(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback, "Повторно проверяю оплату, срок и 3x-ui…")
    try:
        key_id = int(callback.data.split(":", 1)[1])
        from subscription_recovery import execute_key_recovery
        result = await execute_key_recovery(key_id, callback.from_user.id)
        if result.get("ok") and result.get("user_id"):
            try:
                await callback.bot.send_message(
                    int(result["user_id"]),
                    "<b>Доступ восстановлен</b>\\n\\nОткройте «Мои ключи» и подключитесь к VPN. Повторная оплата не нужна.",
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="Мои ключи", callback_data="my_keys")
                    ]]),
                )
            except Exception as exc:
                logger.info("Could not send verified recovery notice (%s)", type(exc).__name__)
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="Открыть ключ" if result.get("ok") else "Проверить ещё раз",
                callback_data=(
                    f"admin_key_detail:{key_id}:{result.get('user_id')}"
                    if result.get("ok")
                    else f"admin_recovery_preview:{key_id}"
                ),
            )
        ]])
        await callback.message.answer(
            f"{'✅' if result.get('ok') else '⚠️'} {result.get('message', 'Операция завершена.')}",
            reply_markup=markup,
        )
    except (ValueError, IndexError):
        await callback.message.answer("Некорректный номер ключа. Сверьте подписки заново.")
    except Exception as exc:
        logger.warning("Subscription recovery action failed (%s)", type(exc).__name__)
        await callback.message.answer("Восстановление не подтверждено. Проверьте состояние в 3x-ui и журнал администратора.")


def _back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔙 Главное меню", callback_data="admin_menu")]
    ])


def _grant_device_limit_kb(action: str, user_id: int) -> InlineKeyboardMarkup:
    """Device-limit choices for admin-issued keys; values match supported plans."""
    def device_label(devices: int) -> str:
        return f"{devices} устройства" if devices == 2 else f"{devices} устройств"

    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=device_label(devices),
            callback_data=f"admin_{action}_devices:{user_id}:{devices}",
        ) for devices in VALID_DEVICE_LIMITS],
        [InlineKeyboardButton(text="Отмена", callback_data=f"admin_grant_cancel:{user_id}")],
    ])


def _grant_cancel_kb(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Отмена", callback_data=f"admin_grant_cancel:{user_id}")]
    ])


@router.callback_query(F.data == "admin_clients_menu")
async def cb_admin_clients_menu(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    await callback.message.edit_text(
        "<b>Пользователи и подписки</b>\n\nВыберите действие.",
        parse_mode="HTML", reply_markup=_clients_kb(),
    )


@router.callback_query(F.data == "admin_finance_menu")
async def cb_admin_finance_menu(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    await callback.message.edit_text(
        "<b>Платежи и финансы</b>\n\nВыберите действие.",
        parse_mode="HTML", reply_markup=_finances_kb(),
    )


@router.callback_query(F.data == "admin_growth_tools")
async def cb_admin_growth_tools(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    await callback.message.edit_text(
        "<b>Дополнительная аналитика</b>\n\nИсточники, удержание и специальные проверки.",
        parse_mode="HTML", reply_markup=_growth_tools_kb(),
    )


@router.callback_query(F.data == "admin_ops_tools")
async def cb_admin_ops_tools(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    await callback.message.edit_text(
        "<b>Обслуживание</b>\n\nРедкие и массовые операции.",
        parse_mode="HTML", reply_markup=_operations_tools_kb(),
    )


@router.callback_query(F.data == "admin_subscription_reconcile")
async def cb_subscription_reconcile(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback, "Проверяю базу и 3x-ui…")
    from subscription_reconciliation import reconcile_subscriptions, format_report, report_keyboard
    try:
        report = await reconcile_subscriptions()
        await callback.message.answer(
            format_report(report), parse_mode="HTML",
            reply_markup=report_keyboard(report),
        )
    except Exception as exc:
        logger.warning("Admin subscription reconciliation failed (%s)", type(exc).__name__)
        await callback.message.answer("Сверку завершить не удалось. Данные не изменены.")


@router.callback_query(F.data == "admin_ops_menu")
async def cb_admin_ops_menu(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    await callback.message.edit_text(
        "<b>Система</b>\n\nСостояние инфраструктуры и массовые операции.",
        parse_mode="HTML", reply_markup=_operations_kb(),
    )


def _growth_focus(journey: dict) -> tuple[str, str]:
    """Choose one measurable funnel bottleneck; avoid advice on tiny samples."""
    stages = [
        ("Просмотр тарифов", "Выбор тарифа", "viewed", "selected",
         "Упростить экран тарифов: яснее показать срок, полную цену и лимит устройств."),
        ("Выбор тарифа", "Начало оплаты", "selected", "checkout",
         "Проверить экран заказа: итоговую сумму, комиссии и способы оплаты."),
        ("Начало оплаты", "Успешная оплата", "checkout", "paid",
         "Проверить статусы счетов, ошибки провайдеров и возврат пользователя после оплаты."),
        ("Регистрация", "Просмотр тарифов", "registered", "viewed",
         "Проверить первый экран и заметность действия «Выбрать подписку»."),
    ]
    if int(journey.get("registered", 0)) < 20:
        return "Пока мало данных для надёжного вывода. Наберите хотя бы 20 новых регистраций.", "Недостаточно данных"
    candidates = []
    for left, right, source, target, recommendation in stages:
        denominator = int(journey.get(source, 0))
        numerator = int(journey.get(target, 0))
        if denominator >= 10:
            rate = max(0.0, min(100.0, 100.0 * numerator / denominator))
            candidates.append((rate, left, right, recommendation))
    if not candidates:
        return "Пока мало данных по отдельным этапам. Не меняйте цены по малой выборке.", "Недостаточно данных"
    rate, left, right, recommendation = min(candidates, key=lambda row: row[0])
    return f"{left} → {right}: {rate:.1f}%. {recommendation}", f"{left} → {right}"


@router.callback_query(F.data == "admin_growth")
async def cb_admin_growth(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    try:
        from database import get_checkout_conversion_snapshot, get_retention_snapshot
        from vpn_analytics import vpn_retention_snapshot, vpn_traffic_snapshot
        from growth_experiments import trial_cta_experiment_snapshot
        report = await get_checkout_conversion_snapshot(30)
        retention = (await get_retention_snapshot(60)).get("bot_return") or {}
        vpn_retention = (await vpn_retention_snapshot(days=60)).get("vpn_online_presence") or {}
        vpn_usage = await vpn_traffic_snapshot(days=30)
        cta_snapshot = await trial_cta_experiment_snapshot(days=30)
        cta_experiment = cta_snapshot.get("variants") or {}
        cta_mode = cta_snapshot.get("mode") or "label"
        journey = report.get("journey") or {}
        def _rate(key: str) -> str:
            metric = retention.get(key) or {}
            rate = metric.get("rate")
            return (
                f"{rate:.1f}% ({metric.get('returned', 0)}/{metric.get('eligible', 0)})"
                if rate is not None else "—"
            )
        retention_line = f"D1 {_rate('d1')} · D7 {_rate('d7')} · D30 {_rate('d30')}"
        def _vpn_rate(key: str) -> str:
            metric = vpn_retention.get(key) or {}
            rate = metric.get("rate")
            return (
                f"{rate:.1f}% ({metric.get('returned', 0)}/{metric.get('eligible', 0)})"
                if rate is not None else "—"
            )
        vpn_retention_line = (
            f"D1 {_vpn_rate('d1')} · D7 {_vpn_rate('d7')} · D30 {_vpn_rate('d30')}"
        )
        usage_gb = int(vpn_usage.get("observed_bytes") or 0) / (1024 ** 3)
        vpn_usage_line = (
            f"{usage_gb:.2f} ГБ · профилей {vpn_usage.get('users', 0)} · "
            f"интервалов с приростом {vpn_usage.get('active_intervals', 0)}"
        )
        def _cta_line(key: str) -> str:
            metric = cta_experiment.get(key) or {}
            return (
                f"показов {metric.get('exposed', 0)}, кликов {metric.get('clicked', 0)}, "
                f"на пробник {metric.get('trial_cta_clicked', 0)}, "
                f"на тарифы {metric.get('tariffs_clicked', 0)}, "
                f"оплатили пробник {metric.get('paid_trial_activated', 0)}, "
                f"полных оплат {metric.get('full_payers', 0)}"
            )
        focus, _ = _growth_focus(journey)
        registered = int(journey.get("registered", 0))
        viewed = int(journey.get("viewed", 0))
        selected = int(journey.get("selected", 0))
        checkout = int(journey.get("checkout", 0))
        paid = int(journey.get("paid", 0))
        text = (
            "<b>Рост · последние 30 дней</b>\n\n"
            f"Регистрации: <b>{registered}</b>\n"
            f"Открыли тарифы: <b>{viewed}</b>\n"
            f"Выбрали тариф: <b>{selected}</b>\n"
            f"Создали счёт: <b>{checkout}</b>\n"
            f"Полноценных оплат после счёта: <b>{paid}</b>\n"
            f"Пробник после счёта: <b>{int(journey.get('trial_paid', 0))}</b> · "
            f"полноценная подписка: <b>{int(journey.get('full_paid', 0))}</b>\n"
            f"Возврат в бот: <b>{retention_line}</b>\n"
            f"Повторное online-присутствие VPN: <b>{vpn_retention_line}</b>\n"
            f"Прирост трафика между снимками 3x-ui: <b>{vpn_usage_line}</b>\n\n"
            f"<b>CTA-эксперимент · {escape(cta_mode)} · 30 дней</b>\n"
            f"A · {_cta_line('A')}\n"
            f"B · {_cta_line('B')}\n\n"
            f"<b>Главный фокус</b>\n{escape(focus)}\n\n"
            "Возврат в бот и повторное online-присутствие VPN — разные показатели. "
            "Рекомендация — ориентир для проверки, не доказательство причины."
        )
    except Exception as exc:
        logger.warning("Growth overview unavailable (%s)", type(exc).__name__)
        text = "<b>Маркетинг и рост</b>\n\nНе удалось загрузить воронку. Остальные отчёты доступны ниже."
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=_growth_kb())


@router.callback_query(F.data == "admin_funnel")
async def cb_admin_funnel(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    funnel = await get_conversion_funnel(30)
    totals = funnel["totals"]
    lines = [
        "📈 <b>Воронка за последние 30 дней</b>",
        "Число пользователей, впервые пришедших за период, и достигнутые ими этапы:",
        "",
    ]
    for name, label in (("started", "Пришли"), ("trial", "Начали оформление пробника"),
                        ("trial_paid", "Оплатили пробник"), ("paid", "Купили полноценную подписку"),
                        ("connected", "Подключились"), ("renewed", "Продлили")):
        lines.append(f"{label}: <b>{totals.get(name, 0)}</b>")
    sources = funnel.get("by_source", {})
    if sources:
        lines.extend(["", "<b>По источникам:</b>"])
        for source, values in sorted(sources.items(), key=lambda item: item[1].get("started", 0), reverse=True)[:8]:
            lines.append(
                f"• {escape(str(source))}: {values.get('started', 0)} → {values.get('trial', 0)} → "
                f"{values.get('trial_paid', 0)} → {values.get('paid', 0)} → "
                f"{values.get('connected', 0)} → {values.get('renewed', 0)}"
            )
    lines.extend(["", "Этапы подключения считаются по первому подтверждённому признаку активности в 3x-ui."])
    await callback.message.edit_text("\n".join(lines), parse_mode="HTML", reply_markup=_growth_kb())


@router.callback_query(F.data == "admin_checkout_funnel")
async def cb_admin_checkout_funnel(callback: CallbackQuery):
    """Verified provider payments only; never blend currencies or infer profit."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    from database import get_checkout_conversion_snapshot
    report = await get_checkout_conversion_snapshot(30)
    journey = report.get("journey") or {}
    text = [
        "<b>Путь к первой оплате · 30 дней</b>",
        "",
        f"Регистрации: <b>{journey.get('registered', 0)}</b>",
        f"Открыли тарифы: <b>{journey.get('viewed', 0)}</b>",
        f"Выбрали тариф: <b>{journey.get('selected', 0)}</b>",
        f"Создали счёт: <b>{journey.get('checkout', 0)}</b>",
        f"Любая успешная оплата, включая пробник: <b>{journey.get('paid_including_trial', 0)}</b>",
        f"Оплатили пробник: <b>{journey.get('trial_paid', 0)}</b>",
        f"Купили полноценную подписку: <b>{journey.get('full_paid', journey.get('paid', 0))}</b>",
    ]
    for label, source, target in (
        ("Тарифы → выбор", "viewed", "selected"),
        ("Выбор → счёт", "selected", "checkout"),
        ("Счёт → полноценная подписка", "checkout", "full_paid"),
    ):
        denominator = int(journey.get(source, 0))
        numerator = int(journey.get(target, 0))
        rate = f"{100 * numerator / denominator:.1f}%" if denominator else "—"
        text.append(f"{label}: <b>{rate}</b>")
    if report["by_currency"]:
        text.extend(["", "<b>Подтверждённые суммы по валютам:</b>"])
        for currency, values in report["by_currency"].items():
            text.append(
                f"{values['gross_amount']} {escape(currency)} · {values['payments']} операций"
            )
    focus, _ = _growth_focus(journey)
    text.extend([
        "", f"<b>Что проверить первым</b>\n{escape(focus)}",
        "", "Этапы считаются последовательно по событиям одного пользователя. "
        "Малая выборка не даёт надёжных выводов.",
        "Суммы по валютам — валовые подтверждённые платежи, не прибыль. "
        "Комиссии, возвраты, расходы на VPS и стоимость бонусов не вычтены.",
    ])
    await callback.message.edit_text(
        "\n".join(text), parse_mode="HTML", reply_markup=_growth_kb(),
    )


@router.callback_query(F.data == "admin_referral_funnel")
async def cb_admin_referral_funnel(callback: CallbackQuery):
    """Cohort-specific invitation conversions, not inflated revenue estimates."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    from growth_metrics import referral_growth_snapshot
    stats = await referral_growth_snapshot(days=30)
    text = (
        "<b>Органический рост · 30 дней</b>\n\n"
        f"Приглашено: <b>{stats['invited']}</b>\n"
        f"Приглашали: <b>{stats['advocates']}</b> пользователей\n"
        f"С первой успешной оплатой: <b>{stats['paying']}</b>\n"
        f"Без подтверждённой оплаты: <b>{stats['unconverted']}</b>\n"
        f"Конверсия: <b>{stats['conversion_pct']:.1f}%</b>\n"
        f"Начислено или ожидает начисления: <b>{stats['bonus_days']} бонусных дней</b>\n"
        f"Денежные комиссии партнёрам: <b>{stats['cash_commission_rub']} ₽</b>\n\n"
        "Когорта — пользователи, приглашённые за 30 дней. "
        "Оплаты и бонусы учитываются на момент отчёта.\n"
        "Бонусные дни — не денежная прибыль и не стоимость привлечения. Комиссии указаны отдельно, без учёта возвратов и налогов."
    )
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=_growth_kb())


@router.callback_query(F.data == "admin_referral_risk")
async def cb_admin_referral_risk(callback: CallbackQuery):
    """Show signals for manual review, not accusations or automatic sanctions."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    from growth_metrics import referral_risk_snapshot
    report = await referral_risk_snapshot(days=1, min_invites=5)
    text = [
        "<b>Рефералы: сигналы для проверки · 24 часа</b>",
        "",
        "<b>Пригласили от 5 аккаунтов за сутки:</b>",
    ]
    if report["suspicious_accounts"]:
        for row in report["suspicious_accounts"]:
            text.append(
                f"ID <code>{row['referrer_id']}</code> · "
                f"{row['invitations']} приглашений"
            )
    else:
        text.append("Нет таких пользователей за выбранные сутки.")
    low_value = report.get("low_value_first_payments_rub") or []
    text.extend(["", "<b>Первая оплата до 30 ₽ (только RUB):</b>"])
    if low_value:
        for row in low_value:
            text.append(
                f"ID <code>{row['referrer_id']}</code> · "
                f"{row['first_payments']} первых оплат"
            )
    else:
        text.append("Не обнаружено.")
    text.extend([
        "", "Это только индикаторы необычной активности, не доказательство нарушений. "
        "Начисления не блокируются автоматически.",
        "Бонусные дни не равны себестоимости и не позволяют вычислить прибыль без затрат VPS, "
        "эквайринга, поддержки и трафика.",
    ])
    await callback.message.edit_text(
        "\n".join(text), parse_mode="HTML", reply_markup=_growth_kb(),
    )


def _broadcast_controls() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Отправить", callback_data="admin_broadcast_send"),
         InlineKeyboardButton(text="✖️ Отмена", callback_data="admin_broadcast_cancel")],
    ])


async def _broadcast_recipients(audience: str) -> list[int]:
    now = int(datetime.now().timestamp())
    db = await get_db()
    if audience == "all":
        query = "SELECT user_id FROM users WHERE COALESCE(is_banned,0)=0 ORDER BY user_id"
        params = ()
    elif audience == "active":
        query = (
            "SELECT DISTINCT u.user_id FROM users u JOIN keys k ON k.user_id=u.user_id "
            "WHERE k.expiry>? AND COALESCE(u.is_banned,0)=0 ORDER BY u.user_id"
        )
        params = (now,)
    else:
        query = (
            "SELECT u.user_id FROM users u WHERE COALESCE(u.is_banned,0)=0 "
            "AND NOT EXISTS (SELECT 1 FROM keys k WHERE k.user_id=u.user_id AND k.expiry>?) "
            "ORDER BY u.user_id"
        )
        params = (now,)
    cur = await db.execute(query, params)
    return [int(row[0]) for row in await cur.fetchall()]


def _parse_broadcast_buttons(raw: str) -> list[list[InlineKeyboardButton]]:
    if raw.strip() in {"", "-", "нет", "без кнопок"}:
        return []

    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if len(lines) > 8:
        raise ValueError("Можно добавить не больше 8 кнопок — по одной на строку.")

    rows = []
    for line in lines:
        if "|" not in line:
            raise ValueError("Формат строки: название кнопки | https://ссылка")
        label, url = (part.strip() for part in line.split("|", 1))
        parsed = urlsplit(url)
        if not label or len(label) > 64 or parsed.scheme not in {"https", "http", "tg"} or not parsed.netloc:
            raise ValueError("Проверьте название (до 64 знаков) и ссылку HTTPS/TG в каждой строке.")
        rows.append([InlineKeyboardButton(text=label, url=url)])
    return rows


def _format_refund_breakdown(stats: dict, key: str) -> str:
    """Format recorded refunds without combining incompatible currencies."""
    values = stats.get(key, {}) or {}
    if not values:
        return "нет записей"
    return "; ".join(
        f"{escape(str(currency))}: {item.get('sum', 0)} ({item.get('count', 0)} шт.)"
        for currency, item in sorted(values.items())
    )


def _format_currency_totals(values: dict) -> str:
    values = values or {}
    if not values:
        return "нет данных"
    return "; ".join(
        f"{amount} {'₽' if currency == 'RUB' else 'звёзд' if currency == 'XTR' else escape(str(currency))}"
        for currency, amount in sorted(values.items())
    )


def _user_kb(user_id: int, is_banned: bool = False) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        # Row 1: View info
        [InlineKeyboardButton(text="🔑 Ключи", callback_data=f"admin_user_keys:{user_id}"),
         InlineKeyboardButton(text="💳 Платежи", callback_data=f"admin_user_pay:{user_id}")],
        # Row 2: Subscription changes
        [InlineKeyboardButton(text="⏰ Продлить", callback_data=f"admin_extend_sub:{user_id}"),
         InlineKeyboardButton(text="➕ Дни", callback_data=f"admin_add_days:{user_id}")],
        # Row 3: Access and support
        [InlineKeyboardButton(text="🎁 Пробник", callback_data=f"admin_grant_trial:{user_id}"),
         InlineKeyboardButton(text="🆕 Выдать ключ", callback_data=f"admin_grant_key:{user_id}")],
        [InlineKeyboardButton(text="Диагностика", callback_data=f"admin_client_diagnostics:{user_id}")],
        [InlineKeyboardButton(text="✉️ Написать", callback_data=f"admin_pm:{user_id}"),
         InlineKeyboardButton(text="🔄 Сброс пробника", callback_data=f"admin_reset_trial:{user_id}")],
        # Finance and moderation
        [InlineKeyboardButton(text="💰 Возврат", callback_data=f"admin_refund_user:{user_id}"),
         InlineKeyboardButton(
             text="✅ Разбанить" if is_banned else "🚫 Забанить",
             callback_data=f"admin_unban_user:{user_id}" if is_banned else f"admin_ban_user:{user_id}",
         )],
        # Destructive action and navigation
        [InlineKeyboardButton(text="🗑 Удалить", callback_data=f"admin_del_user:{user_id}"),
         InlineKeyboardButton(text="🔙 К клиентам", callback_data="admin_users:0")],
        [InlineKeyboardButton(
            text="🏠 Главное меню", callback_data="admin_menu",
        )],
    ])


def _keys_kb(keys: list, user_id: int) -> InlineKeyboardMarkup:
    rows = []
    for k in keys:
        kid = k["id"]
        remark = (k.get("remark") or f"#{kid}")[:20]
        status = "🟢" if k.get("expiry", 0) > int(__import__('time').time()) else "🔴"
        rows.append([
            InlineKeyboardButton(text=f"{status} {remark}", callback_data=f"admin_key_detail:{kid}:{user_id}"),
            InlineKeyboardButton(text="✏️", callback_data=f"admin_edit_key:{kid}"),
            InlineKeyboardButton(text="🗑️", callback_data=f"admin_del_key_confirm:{kid}:{user_id}"),
        ])
    rows.append([InlineKeyboardButton(text="🔙 Назад", callback_data=f"admin_user:{user_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _key_detail_kb(key_id: int, user_id: int, is_active: bool) -> InlineKeyboardMarkup:
    """Keyboard for key detail view with quick actions."""
    rows = [
        # Quick extend actions
        [
            InlineKeyboardButton(text="➕ +7 дней", callback_data=f"admin_key_add_days:{key_id}:{user_id}:7"),
            InlineKeyboardButton(text="➕ +30 дней", callback_data=f"admin_key_add_days:{key_id}:{user_id}:30"),
            InlineKeyboardButton(text="➕ +90 дней", callback_data=f"admin_key_add_days:{key_id}:{user_id}:90"),
        ],
        # Edit the term and key name
        [
            InlineKeyboardButton(text="✏️ Указать срок", callback_data=f"admin_edit_key:{key_id}"),
            InlineKeyboardButton(text="🏷 Переименовать", callback_data=f"admin_rename_key:{key_id}"),
        ],
        [InlineKeyboardButton(text="📱 Изменить лимит устройств", callback_data=f"admin_key_devices:{key_id}:{user_id}")],
        [InlineKeyboardButton(text="🗑️ Удалить ключ", callback_data=f"admin_del_key_confirm:{key_id}:{user_id}")],
        # Navigation
        [
            InlineKeyboardButton(text="🔙 К списку ключей", callback_data=f"admin_user_keys:{user_id}"),
            InlineKeyboardButton(text="🏠 Главное меню", callback_data="admin_menu"),
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)




# ── Operating expenses ─────────────────────────────────────────────────────

_EXPENSE_CATEGORY_LABELS = {
    "vps": "VPS",
    "marketing": "Реклама",
    "processing": "Комиссии",
    "staff": "Команда",
    "other": "Прочее",
}


def _expense_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Добавить расход", callback_data="admin_expense_add"),
         InlineKeyboardButton(text="История", callback_data="admin_expense_history:all")],
        [InlineKeyboardButton(text="Расходы на VPS", callback_data="admin_expense_vps")],
        [InlineKeyboardButton(text="← К финансам", callback_data="admin_finance_menu")],
    ])


def _expense_category_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="VPS", callback_data="admin_expense_category:vps"),
         InlineKeyboardButton(text="Реклама", callback_data="admin_expense_category:marketing")],
        [InlineKeyboardButton(text="Комиссии", callback_data="admin_expense_category:processing"),
         InlineKeyboardButton(text="Команда", callback_data="admin_expense_category:staff")],
        [InlineKeyboardButton(text="Прочее", callback_data="admin_expense_category:other")],
        [InlineKeyboardButton(text="Отмена", callback_data="admin_expenses")],
    ])


def _expense_history_kb(items: list[dict], category: str = "all") -> InlineKeyboardMarkup:
    rows = []
    for item in items[:10]:
        rows.append([InlineKeyboardButton(
            text=f"Удалить #{int(item['id'])} · {int(item['amount_rub'])} ₽",
            callback_data=f"admin_expense_delete_confirm:{int(item['id'])}",
        )])
    rows.append([
        InlineKeyboardButton(text="Все расходы", callback_data="admin_expense_history:all"),
        InlineKeyboardButton(text="Только VPS", callback_data="admin_expense_history:vps"),
    ])
    rows.append([InlineKeyboardButton(text="← К расходам", callback_data="admin_expenses")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "admin_expenses")
async def cb_admin_expenses(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    try:
        from business_metrics import previous_completed_week_bounds
        from database import get_business_expense_totals
        start, end = previous_completed_week_bounds()
        weekly = await get_business_expense_totals(start, end)
        now = int(time.time())
        month = await get_business_expense_totals(now - 30 * 86400, now + 1)
        text = (
            "<b>Расходы</b>\n\n"
            f"Прошлая неделя: <b>{weekly['total']:,} ₽</b>\n"
            f"Последние 30 дней: <b>{month['total']:,} ₽</b>\n\n"
            "<b>За 30 дней</b>\n"
            f"VPS: {month['vps']:,} ₽\n"
            f"Реклама: {month['marketing']:,} ₽\n"
            f"Комиссии: {month['processing']:,} ₽\n"
            f"Команда: {month['staff']:,} ₽\n"
            f"Прочее: {month['other']:,} ₽"
        ).replace(",", " ")
    except Exception as exc:
        logger.warning("Admin expense overview unavailable (%s)", type(exc).__name__)
        text = "<b>Расходы</b>\n\nНе удалось загрузить журнал."
    await callback.message.edit_text(
        text, parse_mode="HTML", reply_markup=_expense_menu_kb(),
    )


@router.callback_query(F.data == "admin_expense_vps")
async def cb_admin_expense_vps(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    try:
        now = int(time.time())
        from database import get_business_expense_totals, get_business_expenses
        totals = await get_business_expense_totals(now - 30 * 86400, now + 1)
        items = await get_business_expenses(0, now + 1, category="vps", limit=8)
        lines = [
            "<b>Расходы на VPS</b>",
            "",
            f"Последние 30 дней: <b>{totals['vps']:,} ₽</b>".replace(",", " "),
            "",
        ]
        for item in items:
            date = datetime.fromtimestamp(int(item["occurred_at"])).strftime("%d.%m.%Y")
            lines.append(
                f"#{item['id']} · {date} · <b>{int(item['amount_rub']):,} ₽</b>".replace(",", " ")
                + f"\n{escape(str(item['description']))}"
            )
        if not items:
            lines.append("Записей пока нет.")
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Добавить платёж VPS", callback_data="admin_expense_category:vps")],
            [InlineKeyboardButton(text="История VPS", callback_data="admin_expense_history:vps")],
            [InlineKeyboardButton(text="← Все расходы", callback_data="admin_expenses")],
        ])
        await callback.message.edit_text(
            "\n".join(lines), parse_mode="HTML", reply_markup=keyboard,
        )
    except Exception as exc:
        logger.warning("VPS expense view unavailable (%s)", type(exc).__name__)
        await callback.message.edit_text(
            "Не удалось загрузить расходы VPS.", reply_markup=_expense_menu_kb(),
        )


@router.callback_query(F.data == "admin_expense_add")
async def cb_admin_expense_add(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    await state.clear()
    await callback.message.edit_text(
        "<b>Новый расход</b>\n\nВыберите категорию.",
        parse_mode="HTML", reply_markup=_expense_category_kb(),
    )


@router.callback_query(F.data.startswith("admin_expense_category:"))
async def cb_admin_expense_category(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    category = callback.data.split(":", 1)[1]
    if category not in _EXPENSE_CATEGORY_LABELS:
        await safe_answer(callback, "Неизвестная категория.", alert=True)
        return
    await safe_answer(callback)
    await state.clear()
    await state.update_data(expense_category=category)
    await state.set_state(AdminFlow.expense_amount)
    await callback.message.edit_text(
        f"<b>Новый расход · {_EXPENSE_CATEGORY_LABELS[category]}</b>\n\n"
        "Введите сумму в рублях целым числом.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Отмена", callback_data="admin_expense_cancel")],
        ]),
    )


@router.message(StateFilter(AdminFlow.expense_amount))
async def receive_expense_amount(message: Message, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return
    raw = str(message.text or "").strip().replace(" ", "")
    if not raw.isdecimal() or len(raw) > 10 or int(raw) <= 0 or int(raw) > 1_000_000_000:
        await message.answer("Введите целую сумму от 1 до 1 000 000 000 ₽.")
        return
    await state.update_data(expense_amount=int(raw))
    await state.set_state(AdminFlow.expense_description)
    await message.answer(
        "За что именно расход?\n"
        "Напишите короткое описание, например: «VPS · декабрь».",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Отмена", callback_data="admin_expense_cancel")],
        ]),
    )


@router.message(StateFilter(AdminFlow.expense_description))
async def receive_expense_description(message: Message, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return
    description = str(message.text or "").strip()
    if not description or len(description) > 240:
        await message.answer("Описание должно содержать от 1 до 240 символов.")
        return
    data = await state.get_data()
    try:
        from database import add_business_expense
        expense_id = await add_business_expense(
            amount_rub=int(data["expense_amount"]),
            category=str(data["expense_category"]),
            description=description,
            created_by=int(message.from_user.id),
        )
    except Exception as exc:
        logger.warning("Could not save admin expense (%s)", type(exc).__name__)
        await state.clear()
        await message.answer("Не удалось сохранить расход. Откройте /admin и повторите.")
        return
    await state.clear()
    await message.answer(
        f"<b>Расход записан</b>\n#{expense_id} · "
        f"{_EXPENSE_CATEGORY_LABELS[str(data['expense_category'])]} · "
        f"<b>{int(data['expense_amount']):,} ₽</b>\n"
        f"{escape(description)}".replace(",", " "),
        parse_mode="HTML",
        reply_markup=_expense_menu_kb(),
    )


@router.callback_query(F.data == "admin_expense_cancel")
async def cb_admin_expense_cancel(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    await state.clear()
    await callback.message.edit_text(
        "<b>Расходы</b>", parse_mode="HTML", reply_markup=_expense_menu_kb(),
    )


@router.callback_query(F.data.startswith("admin_expense_history:"))
async def cb_admin_expense_history(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    category = callback.data.split(":", 1)[1]
    if category not in {"all", "vps"}:
        await callback.answer("Неизвестный фильтр.", show_alert=True)
        return
    try:
        from database import get_business_expenses
        items = await get_business_expenses(
            0, int(time.time()) + 1,
            category=None if category == "all" else "vps",
            limit=10,
        )
        lines = ["<b>История расходов</b>" + (" · VPS" if category == "vps" else ""), ""]
        for item in items:
            date = datetime.fromtimestamp(int(item["occurred_at"])).strftime("%d.%m.%Y")
            label = _EXPENSE_CATEGORY_LABELS.get(str(item["category"]), "Прочее")
            lines.append(
                f"#{item['id']} · {date} · {label} · "
                f"<b>{int(item['amount_rub']):,} ₽</b>".replace(",", " ")
                + f"\n{escape(str(item['description']))}"
            )
        if not items:
            lines.append("Расходов пока нет.")
        await callback.message.edit_text(
            "\n".join(lines), parse_mode="HTML",
            reply_markup=_expense_history_kb(items, category),
        )
    except Exception as exc:
        logger.warning("Admin expense history unavailable (%s)", type(exc).__name__)
        await callback.message.edit_text(
            "Не удалось загрузить историю расходов.",
            reply_markup=_expense_menu_kb(),
        )


@router.callback_query(F.data.startswith("admin_expense_delete_confirm:"))
async def cb_admin_expense_delete_confirm(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    try:
        expense_id = int(callback.data.split(":", 1)[1])
        from database import get_business_expenses
        records = await get_business_expenses(0, int(time.time()) + 1, limit=100)
        item = next((entry for entry in records if int(entry["id"]) == expense_id), None)
        if not item:
            raise ValueError("not found")
        text = (
            "<b>Удалить запись расхода?</b>\n\n"
            f"{_EXPENSE_CATEGORY_LABELS.get(item['category'], 'Прочее')} · "
            f"<b>{int(item['amount_rub']):,} ₽</b>\n"
            f"{escape(str(item['description']))}"
        ).replace(",", " ")
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Удалить", callback_data=f"admin_expense_delete:{expense_id}")],
            [InlineKeyboardButton(text="Отмена", callback_data="admin_expense_history:all")],
        ])
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)
    except Exception:
        await callback.message.edit_text(
            "Запись не найдена.", reply_markup=_expense_menu_kb(),
        )


@router.callback_query(F.data.startswith("admin_expense_delete:"))
async def cb_admin_expense_delete(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    try:
        expense_id = int(callback.data.split(":", 1)[1])
        from database import delete_business_expense
        deleted = await delete_business_expense(expense_id)
    except Exception as exc:
        logger.warning("Admin expense deletion failed (%s)", type(exc).__name__)
        deleted = False
    await callback.message.edit_text(
        "Запись расхода удалена." if deleted else "Запись не найдена.",
        reply_markup=_expense_menu_kb(),
    )


# ── /admin ─────────────────────────────────────────────────────────────────

@router.message(F.text.startswith("/admin"))
async def cmd_admin(message: Message, state: FSMContext):
    logger.info(f"Admin command received from user {message.from_user.id}")
    if not _is_admin(message.from_user.id):
        logger.warning(f"Unauthorized admin attempt from user {message.from_user.id}")
        return
    await state.clear()
    try:
        await message.delete()
    except Exception:
        pass
    await message.answer(_ADMIN_HOME_TEXT, parse_mode="HTML", reply_markup=_main_kb())


@router.message(F.text.startswith("/give_trial_all"))
async def cmd_give_trial_all(message: Message):
    """Retire the old unconfirmed bulk-grant command in favor of the guarded flow."""
    if not _is_admin(message.from_user.id):
        return
    await message.answer(
        "Эта команда отключена, чтобы случайно не раздать доступ всей базе. "
        "Откройте /admin → «Пробник всем»: там можно проверить условия и подтвердить выдачу пользователям без активного ключа."
    )


@router.callback_query(F.data == "admin_menu")
async def cb_admin_menu(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    await state.clear()
    await callback.message.edit_text(_ADMIN_HOME_TEXT, parse_mode="HTML", reply_markup=_main_kb())


# ── Stats ──────────────────────────────────────────────────────────────────

@router.callback_query(F.data == "admin_stats")
async def cb_stats(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    try:
        s = await get_admin_stats()
        details = await get_extended_stats()
        text = (
            "<b>Обзор ByMeVPN</b>\n\n"
            "<b>Пользователи</b>\n"
            f"Всего: <b>{s['total_users']}</b> · активных: <b>{s['active_users']}</b>\n"
            f"Новых за неделю: <b>{details['new_week']}</b>\n\n"
            "<b>Выручка</b>\n"
            f"За неделю: <b>{s['week_revenue']:,} ₽</b>\n"
            f"За месяц: <b>{s['month_revenue']:,} ₽</b>"
        ).replace(",", " ")
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Обновить", callback_data="admin_stats"),
             InlineKeyboardButton(text="Подробнее", callback_data="admin_stats_ext")],
            [InlineKeyboardButton(text="Клиенты", callback_data="admin_clients_menu"),
             InlineKeyboardButton(text="Финансы", callback_data="admin_finance_menu")],
            [InlineKeyboardButton(text="Главное меню", callback_data="admin_menu")],
        ])
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        logger.error("Error updating admin stats: %s", e)
        try:
            await callback.answer("❌ Ошибка обновления", show_alert=True)
        except:
            pass


@router.callback_query(F.data == "admin_stats_ext")
async def cb_stats_ext(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    try:
        s = await get_extended_stats()
        refund_stats = await get_refund_stats()
        from database import get_conversion_funnel
        funnel = await get_conversion_funnel(30)
        f = funnel["totals"]
        source_rows = sorted(funnel["by_source"].items(), key=lambda item: item[1]["started"], reverse=True)[:5]
        source_text = "\n".join(
            f"  {escape(source)}: {counts['started']} / {counts['trial']} / {counts['paid']} / {counts['connected']} / {counts['renewed']}"
            for source, counts in source_rows
        ) or "  Пока нет данных"

        top_text = ""
        if s["top_refs"]:
            top_text = "\n👑 <b>Топ рефераторов:</b>\n"
            for i, r in enumerate(s["top_refs"], 1):
                top_text += f"  {i}. ID {r['user_id']} — {r['count']} платных рефералов\n"

        device_dist = s.get("device_dist", {2: 0, 5: 0, 10: 0})
        trial_conversion = (
            f"{s['conversion_trial_pct_30d']:.1f}%"
            if s.get("conversion_trial_pct_30d") is not None else "—"
        )

        text = (
            "📈 <b>Детальная статистика ByMeVPN</b>\n\n"
            "👤 <b>Пользователи:</b>\n"
            f"  📅 За 24ч: {s['new_day']}\n"
            f"  📆 За неделю: {s['new_week']}\n"
            f"  📅 За месяц: {s['new_month']}\n"
            f"  Trial → первая оплата за 30 дней: <b>{trial_conversion}</b> "
            f"({s.get('paid_trial_30d', 0)} / {s.get('trial_cohort_30d', 0)})\n"
            f"  Платили всего: <b>{s.get('paid_users', 0)}</b>\n\n"
            f"🧭 <b>События за {funnel['days']} дней</b> <i>(не последовательная воронка)</i>\n"
            f"Новые аккаунты: <b>{f['started']}</b> · активировали пробник: <b>{f['trial']}</b>\n"
            f"Платили: <b>{f['paid']}</b> · подключались: <b>{f['connected']}</b> · продлевали: <b>{f['renewed']}</b>\n"
            "По источникам (аккаунты / пробник / оплата / подключение / продление):\n"
            f"{source_text}\n"
            "События считаются отдельно и могут происходить в разном порядке.\n\n"
            "📱 <b>Устройства (активные ключи):</b>\n"
            f"  📱 2 устройства: <b>{device_dist.get(2, 0)}</b>\n"
            f"  📱 5 устройств: <b>{device_dist.get(5, 0)}</b>\n"
            f"  📱 10 устройств: <b>{device_dist.get(10, 0)}</b>\n\n"
            "💳 <b>Шлюзы и стабильность:</b>\n"
            f"  ⏳ YooKassa Pending: {s.get('pending_yk', 0)}\n"
            f"  ⏳ CryptoBot Pending: {s.get('pending_crypto', 0)}\n"
            f"  ⚠️ Ошибки provisioning: {s.get('key_errors_count', 0)}\n\n"
            "💰 <b>Возвраты:</b>\n"
            f"  📅 30 дней: {refund_stats['count_30d']} — {_format_refund_breakdown(refund_stats, 'by_currency_30d')}\n"
            f"  🔢 Всего: {refund_stats['count_total']} — {_format_refund_breakdown(refund_stats, 'by_currency_total')}\n"
            f"{top_text}"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Обновить", callback_data="admin_stats_ext")],
            [InlineKeyboardButton(text="🔙 Главное меню", callback_data="admin_menu")],
        ])
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        logger.error("Error updating admin extended stats: %s", e)
        try:
            await callback.answer("❌ Ошибка обновления", show_alert=True)
        except:
            pass


# ── Broadcast ──────────────────────────────────────────────────────────────

@router.callback_query(F.data == "admin_broadcast")
async def cb_broadcast(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    await state.clear()
    await callback.message.edit_text(
        "📢 <b>Новая рассылка</b>\n\nВыберите аудиторию:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="👥 Все пользователи", callback_data="admin_broadcast_audience:all")],
            [InlineKeyboardButton(text="✅ С активной подпиской", callback_data="admin_broadcast_audience:active")],
            [InlineKeyboardButton(text="🌱 Без активной подписки", callback_data="admin_broadcast_audience:inactive")],
            [InlineKeyboardButton(text="🔙 Отмена", callback_data="admin_menu")],
        ]),
    )


@router.callback_query(F.data.startswith("admin_broadcast_audience:"))
async def cb_broadcast_audience(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    audience = callback.data.split(":", 1)[1]
    if audience not in {"all", "active", "inactive"}:
        await safe_answer(callback, "Неизвестная аудитория.", alert=True); return
    await safe_answer(callback)
    recipients = await _broadcast_recipients(audience)
    audience_names = {"all": "все пользователи", "active": "активные подписчики", "inactive": "пользователи без активной подписки"}
    await state.clear()
    await state.update_data(broadcast_audience=audience)
    await state.set_state(AdminFlow.broadcast_content)
    await callback.message.edit_text(
        f"📢 <b>Аудитория:</b> {audience_names[audience]} — <b>{len(recipients)}</b> получателей.\n\n"
        "Отправьте сообщение для рассылки: текст, фото, видео, GIF, файл, аудио или голосовое.\n"
        "Подпись, форматирование и premium-эмодзи сохранятся. Для отмены отправьте /cancel.",
        parse_mode="HTML", reply_markup=_back_kb(),
    )


@router.message(StateFilter(AdminFlow.broadcast_content))
async def receive_broadcast_content(message: Message, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return
    if (message.text or "").strip().lower() in {"/cancel", "отмена"}:
        await state.clear()
        await message.answer("Рассылка отменена.", reply_markup=_main_kb())
        return
    has_content = bool(
        message.text or message.photo or message.video or message.animation or message.document
        or message.audio or message.voice or message.video_note or message.sticker
        or message.poll or message.contact or message.location
    )
    if not has_content:
        await message.answer("Не удалось распознать сообщение. Отправьте текст или поддерживаемое медиа.")
        return
    await state.update_data(
        broadcast_source_chat_id=message.chat.id,
        broadcast_source_message_id=message.message_id,
    )
    await state.set_state(AdminFlow.broadcast_buttons)
    await message.answer(
        "🔗 <b>Кнопки под сообщением</b>\n\n"
        "Добавьте ссылочную кнопку: задайте её текст, ссылку и цвет. Можно добавить до 8 кнопок.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="➕ Добавить кнопку", callback_data="admin_broadcast_add_button")],
            [InlineKeyboardButton(text="Без кнопок", callback_data="admin_broadcast_no_buttons")],
            [InlineKeyboardButton(text="Отмена", callback_data="admin_broadcast_cancel")],
        ]),
    )


@router.message(StateFilter(AdminFlow.broadcast_buttons))
async def receive_broadcast_buttons(message: Message, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return
    if (message.text or "").strip().lower() in {"/cancel", "отмена"}:
        await state.clear()
        await message.answer("Рассылка отменена.", reply_markup=_main_kb())
        return
    await message.answer("Используйте кнопки под предыдущим сообщением, чтобы добавить ссылку и выбрать цвет.")


async def _broadcast_show_preview(bot: Bot, chat_id: int, state: FSMContext) -> None:
    data = await state.get_data()
    button_rows = data.get("broadcast_button_rows", [])
    audience = data.get("broadcast_audience", "all")
    recipients = await _broadcast_recipients(audience)
    markup = InlineKeyboardMarkup(inline_keyboard=button_rows) if button_rows else None
    try:
        await bot.copy_message(
            chat_id=chat_id,
            from_chat_id=data["broadcast_source_chat_id"],
            message_id=data["broadcast_source_message_id"],
            reply_markup=markup,
        )
    except Exception:
        logger.exception("Broadcast preview copy failed for admin %d", chat_id)
        await bot.send_message(chat_id, "❌ Не получилось показать предпросмотр. Попробуйте отправить исходное сообщение ещё раз.")
        await state.set_state(AdminFlow.broadcast_content)
        return

    audience_names = {"all": "все пользователи", "active": "активные подписчики", "inactive": "пользователи без активной подписки"}
    await state.set_state(AdminFlow.broadcast_confirm)
    await bot.send_message(
        chat_id,
        f"👆 Предпросмотр рассылки выше.\n\n"
        f"Получатели: <b>{len(recipients)}</b> — {audience_names.get(audience, 'все пользователи')}.\n"
        f"Кнопок: <b>{len(button_rows)}</b>.\n\nОтправить сейчас?",
        parse_mode="HTML", reply_markup=_broadcast_controls(),
    )


@router.callback_query(F.data == "admin_broadcast_add_button")
async def cb_broadcast_add_button(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    if await state.get_state() != AdminFlow.broadcast_buttons.state:
        await safe_answer(callback, "Сначала подготовьте сообщение.", alert=True); return
    data = await state.get_data()
    if len(data.get("broadcast_button_rows", [])) >= 8:
        await safe_answer(callback, "Можно добавить не больше 8 кнопок.", alert=True); return
    await safe_answer(callback)
    await state.set_state(AdminFlow.broadcast_button_label)
    await callback.message.answer("Введите текст кнопки (до 64 символов). Для отмены рассылки — /cancel.")


@router.message(StateFilter(AdminFlow.broadcast_button_label))
async def receive_broadcast_button_label(message: Message, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return
    if (message.text or "").strip().lower() in {"/cancel", "отмена"}:
        await state.clear()
        await message.answer("Рассылка отменена.", reply_markup=_main_kb())
        return
    label = (message.text or "").strip()
    if not label or len(label) > 64:
        await message.answer("Текст кнопки должен содержать от 1 до 64 символов. Попробуйте ещё раз.")
        return
    await state.update_data(broadcast_new_button_label=label)
    await state.set_state(AdminFlow.broadcast_button_url)
    await message.answer("Отправьте ссылку, которая откроется при нажатии. Используйте полный адрес, начинающийся с https://")


@router.message(StateFilter(AdminFlow.broadcast_button_url))
async def receive_broadcast_button_url(message: Message, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return
    if (message.text or "").strip().lower() in {"/cancel", "отмена"}:
        await state.clear()
        await message.answer("Рассылка отменена.", reply_markup=_main_kb())
        return
    url = (message.text or "").strip()
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        await message.answer("Ссылка должна быть корректным HTTPS-адресом, например https://example.com")
        return
    await state.update_data(broadcast_new_button_url=url)
    await state.set_state(AdminFlow.broadcast_button_color)
    await message.answer(
        "Выберите цвет кнопки:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔵 Синий", callback_data="admin_broadcast_color:primary", style="primary")],
            [InlineKeyboardButton(text="🟢 Зелёный", callback_data="admin_broadcast_color:success", style="success")],
            [InlineKeyboardButton(text="🔴 Красный", callback_data="admin_broadcast_color:danger", style="danger")],
            [InlineKeyboardButton(text="Отмена", callback_data="admin_broadcast_cancel")],
        ]),
    )


@router.callback_query(F.data.startswith("admin_broadcast_color:"))
async def cb_broadcast_color(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    if await state.get_state() != AdminFlow.broadcast_button_color.state:
        await safe_answer(callback, "Выбор цвета устарел.", alert=True); return
    style = callback.data.split(":", 1)[1]
    if style not in {"primary", "success", "danger"}:
        await safe_answer(callback, "Неизвестный цвет.", alert=True); return
    data = await state.get_data()
    button = InlineKeyboardButton(
        text=data["broadcast_new_button_label"],
        url=data["broadcast_new_button_url"],
        style=style,
    )
    rows = list(data.get("broadcast_button_rows", []))
    rows.append([button.model_dump(exclude_none=True)])
    await state.update_data(broadcast_button_rows=rows)
    await state.set_state(AdminFlow.broadcast_buttons)
    await safe_answer(callback, "Цвет кнопки сохранён")
    await callback.message.answer(
        f"Кнопка добавлена. Всего: {len(rows)} из 8.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            *([[InlineKeyboardButton(text="➕ Добавить ещё", callback_data="admin_broadcast_add_button")]] if len(rows) < 8 else []),
            [InlineKeyboardButton(text="👀 Предпросмотр", callback_data="admin_broadcast_buttons_done")],
            [InlineKeyboardButton(text="Отмена", callback_data="admin_broadcast_cancel")],
        ]),
    )


@router.callback_query(F.data == "admin_broadcast_no_buttons")
async def cb_broadcast_no_buttons(callback: CallbackQuery, bot: Bot, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    if await state.get_state() != AdminFlow.broadcast_buttons.state:
        await safe_answer(callback, "Создание рассылки устарело.", alert=True); return
    await state.update_data(broadcast_button_rows=[])
    await safe_answer(callback)
    await _broadcast_show_preview(bot, callback.message.chat.id, state)


@router.callback_query(F.data == "admin_broadcast_buttons_done")
async def cb_broadcast_buttons_done(callback: CallbackQuery, bot: Bot, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    if await state.get_state() != AdminFlow.broadcast_buttons.state:
        await safe_answer(callback, "Создание рассылки устарело.", alert=True); return
    await safe_answer(callback)
    await _broadcast_show_preview(bot, callback.message.chat.id, state)


@router.callback_query(F.data == "admin_broadcast_cancel")
async def cb_broadcast_cancel(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback, "Рассылка отменена.")
    await state.clear()
    await callback.message.edit_text("Рассылка отменена.", reply_markup=_main_kb())


@router.callback_query(F.data == "admin_broadcast_send")
async def cb_broadcast_send(callback: CallbackQuery, bot: Bot, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    data = await state.get_data()
    if await state.get_state() != AdminFlow.broadcast_confirm.state or not data.get("broadcast_source_message_id"):
        await safe_answer(callback, "Черновик рассылки устарел. Создайте её заново.", alert=True)
        await state.clear()
        return
    await safe_answer(callback)
    recipients = await _broadcast_recipients(data.get("broadcast_audience", "all"))
    button_rows = data.get("broadcast_button_rows", [])
    campaign_id = await create_broadcast_campaign(
        source_chat_id=data["broadcast_source_chat_id"],
        source_message_id=data["broadcast_source_message_id"],
        buttons=button_rows,
        audience=data.get("broadcast_audience", "all"),
        recipients=recipients,
    )
    await state.clear()
    await callback.message.edit_text(
        f"📬 <b>Рассылка #{campaign_id} поставлена в очередь</b>\n\n"
        f"Получателей: {len(recipients)}. Сообщение будет отправлено в фоне; бот продолжит рассылку, даже если перезапустится.\n"
        "Итог придёт сюда отдельным сообщением.",
        parse_mode="HTML", reply_markup=_back_kb(),
    )
    await log_admin_action(
        admin_id=callback.from_user.id,
        action_type="broadcast_started",
        action_details=f"campaign={campaign_id}; audience={data.get('broadcast_audience', 'all')}; recipients={len(recipients)}; buttons={len(button_rows)}",
    )


# ── User list ──────────────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("admin_users:"))
async def cb_user_list(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)

    try:
        page = int(callback.data.split(":")[1])
        per_page = 10
        offset = page * per_page
        total = await get_users_count()
        users = await get_all_users_paginated(limit=per_page, offset=offset)
        await _fill_missing_usernames(callback.bot, users)

        if not users:
            await callback.message.edit_text(
                "Пользователей нет.", reply_markup=_back_kb()
            ); return

        lines = [f"👥 <b>Пользователи</b> (стр. {page+1}):\n"]
        for u in users:
            reg = fmt_date(u["created"]) if u["created"] else "?"
            lines.append(
                f"• <code>{u['user_id']}</code> — "
                f"@{escape(u['username']) if u.get('username') else 'нет username'} — "
                f"{'✅' if u.get('active_keys', 0) > 0 else '❌'} "
                f"ключей: {u.get('total_keys', 0)}, рег: {reg}"
            )

        # Pagination + user buttons
        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton(text="◀", callback_data=f"admin_users:{page-1}"))
        if offset + per_page < total:
            nav_row.append(InlineKeyboardButton(text="▶", callback_data=f"admin_users:{page+1}"))

        user_rows = [
            [InlineKeyboardButton(
                text=f"👤 @{u['username']}" if u.get('username') else f"👤 {u['user_id']}",
                callback_data=f"admin_user:{u['user_id']}"
            )]
            for u in users
        ]

        kb_rows = user_rows
        if nav_row:
            kb_rows = kb_rows + [nav_row]
        kb_rows.append([InlineKeyboardButton(text="🔍 Найти по ID или username", callback_data="admin_search")])
        kb_rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="admin_menu")])

        await callback.message.edit_text(
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows)
        )
    except Exception as e:
        logger.error("Error in admin user list: %s", e)
        try:
            await callback.answer("❌ Ошибка загрузки", show_alert=True)
        except:
            pass


# ── Extended User list with Keys ───────────────────────────────────────────

@router.callback_query(F.data.startswith("admin_users_ext:"))
async def cb_user_list_ext(callback: CallbackQuery):
    """Extended user list showing keys info inline."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)

    page = int(callback.data.split(":")[1])
    per_page = 5  # Fewer users per page since we show keys
    offset = page * per_page
    total = await get_users_count()
    users = await get_all_users_paginated(limit=per_page, offset=offset)
    await _fill_missing_usernames(callback.bot, users)

    if not users:
        await callback.message.edit_text(
            "Пользователей нет.", reply_markup=_back_kb()
        ); return

    import time
    now = int(time.time())
    lines = [f"📋 <b>Пользователи + Ключи</b> (стр. {page+1}):\n"]

    for u in users:
        uid = u['user_id']
        keys = await get_user_keys(uid)

        # User header
        reg = fmt_date(u["created"]) if u["created"] else "?"
        lines.append(
            f"\n👤 <code>{uid}</code> | @{escape(u['username']) if u.get('username') else 'нет username'} | "
            f"{'✅' if u.get('active_keys', 0) > 0 else '❌'} "
            f"Ключей: {len(keys)} | Рег: {reg}"
        )

        # Show keys inline
        if keys:
            for k in keys:
                status = "✅" if k["expiry"] > now else "❌"
                days_left = (k["expiry"] - now) // 86400
                key_name = k.get('remark', f"#{k['id']}")[:15]
                lines.append(
                    f"   {status} <b>{key_name}</b> — {days_left}дн. "
                    f"(до {fmt_date(k['expiry'])[:10]})"
                )
        else:
            lines.append("   🚫 Нет ключей")

    # Pagination
    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton(text="◀", callback_data=f"admin_users_ext:{page-1}"))
    if offset + per_page < total:
        nav_row.append(InlineKeyboardButton(text="▶", callback_data=f"admin_users_ext:{page+1}"))

    kb_rows = [
        [InlineKeyboardButton(text="🔍 Поиск по ID или username", callback_data="admin_search")],
    ]
    if nav_row:
        kb_rows.append(nav_row)
    kb_rows.append([
        InlineKeyboardButton(text="🔙 Главное меню", callback_data="admin_menu"),
        InlineKeyboardButton(text="👥 Обычный список", callback_data="admin_users:0")
    ])

    text = "\n".join(lines)
    if len(text) > 4000:  # Telegram limit
        text = text[:3990] + "\n... (обрезано)"

    await callback.message.edit_text(
        text,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows)
    )


# ── All Keys View ─────────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("admin_all_keys:"))
async def cb_all_keys(callback: CallbackQuery):
    """Show all keys from all users with pagination."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)

    try:
        page = int(callback.data.split(":")[1])
        per_page = 10
        offset = page * per_page
        total = await get_keys_count()
        keys = await get_all_keys_paginated(limit=per_page, offset=offset)

        if not keys:
            await callback.message.edit_text(
                "🗝 <b>Все ключи</b>\n\n"
                "📭 Ключей пока нет.\n\n"
                "🔙 Вернуться в меню для создания ключей или просмотра пользователей.",
                parse_mode="HTML", reply_markup=_back_kb()
            ); return

        import time
        now = int(time.time())
        lines = [f"🗝 <b>Все ключи</b> (стр. {page+1} из {(total//per_page)+1}):\n"]
        lines.append(f"📊 Всего ключей: {total}\n")

        for k in keys:
            status = "✅" if k["is_active"] else "❌"
            days_left = (k["expiry"] - now) // 86400 if k["expiry"] > now else 0
            total_paid = k.get("total_paid") or 0
            paid = "💰" if total_paid > 0 else "🆓"
            key_name = k.get('remark', f"#{k['id']}")[:12]

            lines.append(
                f"{status} <b>{key_name}</b> | 👤 {k['user_id']} | "
                f"{paid} | {days_left}дн. | 📅 {fmt_date(k['expiry'])[:10]}"
            )

        # Pagination
        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton(text="◀", callback_data=f"admin_all_keys:{page-1}"))
        if offset + per_page < total:
            nav_row.append(InlineKeyboardButton(text="▶", callback_data=f"admin_all_keys:{page+1}"))

        kb_rows = []
        if nav_row:
            kb_rows.append(nav_row)
        kb_rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="admin_menu")])

        await callback.message.edit_text(
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows)
        )
    except Exception as e:
        logger.error("Error in admin all keys view: %s", e)
        try:
            await callback.answer("❌ Ошибка загрузки", show_alert=True)
        except:
            pass


# ── User search ────────────────────────────────────────────────────────────

@router.callback_query(F.data == "admin_search")
async def cb_search(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    await state.clear()
    await state.set_state(AdminFlow.search_user)
    await callback.message.edit_text(
        "🔍 Отправьте Telegram ID или username.\nНапример: <code>123456789</code> или <code>@username</code>.",
        parse_mode="HTML",
        reply_markup=_back_kb()
    )


@router.message(StateFilter(AdminFlow.search_user))
async def receive_search(message: Message, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return
    flow_data = await state.get_data()
    await state.clear()
    query = (message.text or "").strip()
    if not query:
        await message.answer("Отправьте Telegram ID или username.", reply_markup=_back_kb())
        return
    if query.isdecimal():
        uid = int(query)
    else:
        username = query.removeprefix("@").strip()
        if not username or len(username) > 64 or any(ch.isspace() for ch in username):
            await message.answer(
                "Не удалось распознать запрос. Отправьте ID или username, например @username.",
                reply_markup=_back_kb(),
            )
            return
        db = await get_db()
        cursor = await db.execute(
            "SELECT user_id FROM users WHERE lower(username)=lower(?) "
            "ORDER BY created DESC, user_id DESC LIMIT 2",
            (username,),
        )
        rows = await cursor.fetchall()
        if not rows:
            await message.answer(
                f"Пользователь с username @{escape(username)} не найден.",
                reply_markup=_back_kb(),
            )
            return
        if len(rows) > 1:
            matches = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text=f"Открыть пользователя {int(row[0])}",
                    callback_data=f"admin_user:{int(row[0])}",
                )]
                for row in rows
            ] + [[InlineKeyboardButton(text="К списку пользователей", callback_data="admin_users:0")]])
            await message.answer(
                f"Найдено несколько записей с username @{escape(username)}. Выберите нужную:",
                reply_markup=matches,
            )
            return
        uid = int(rows[0][0])
    if flow_data.get("refund_mode"):
        text, keyboard = await _build_refund_user_view(uid)
        await message.answer(text, parse_mode="HTML", reply_markup=keyboard)
        return
    await _show_user(message, uid)


async def _show_user(target, user_id: int):
    """Show user info card."""
    user = await find_user_by_id(user_id)
    if not user:
        text = f"❌ Пользователь <code>{user_id}</code> не найден."
        if isinstance(target, Message):
            await target.answer(text, parse_mode="HTML", reply_markup=_back_kb())
        else:
            await target.message.edit_text(text, parse_mode="HTML", reply_markup=_back_kb())
        return

    if not user.get("username"):
        await _fill_missing_usernames(target.bot if isinstance(target, CallbackQuery) else target.bot, [user])

    reg = fmt_date(user["created"]) if user["created"] else "?"
    
    # Get refund info
    refunds = await get_user_refunds(user_id)
    refund_totals = {}
    for refund in refunds:
        currency = str(refund.get("currency") or "unknown")
        refund_totals[currency] = refund_totals.get(currency, 0) + int(refund.get("amount") or 0)
    refund_total_text = ", ".join(
        f"{amount} {escape(currency)}" for currency, amount in sorted(refund_totals.items())
    ) or "0"
    
    text = (
        f"👤 <b>Пользователь</b>\n"
        f"🆔 <code>{user_id}</code>\n"
        f"🔗 <b>Username:</b> @{escape(user['username']) if user.get('username') else 'не указан'}\n\n"
        f"📅 <b>Регистрация:</b> {reg}\n"
        f"🔑 <b>Ключи:</b> {user.get('total_keys', 0)} (активных: {user.get('active_keys', 0)})\n"
        f"🆓 <b>Пробник:</b> {'✅ Использован' if user['trial_used'] else '❌ Не использован'}\n"
        f"👥 <b>Реферер:</b> {user['referrer_id'] or '—'}\n"
        f"💰 <b>Всего оплачено:</b> {user['total_paid']} ₽\n"
        f"💸 <b>Возвраты в журнале:</b> {refund_total_text}\n"
        f"🔄 <b>Записей возврата:</b> {len(refunds)}"
    )
    if user.get("is_banned"):
        text += f"\n🚫 <b>Статус:</b> заблокирован — {escape(user.get('ban_reason') or 'без причины')}"
    kb = _user_kb(user_id, bool(user.get("is_banned")))
    if isinstance(target, Message):
        await target.answer(text, parse_mode="HTML", reply_markup=kb)
    else:
        await target.message.edit_text(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data.startswith("admin_user:"))
async def cb_user_card(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    uid = int(callback.data.split(":")[1])
    logger.info("Admin %d viewed user %d card", callback.from_user.id, uid)
    await _show_user(callback, uid)


@router.callback_query(F.data.startswith("admin_client_diagnostics:"))
async def cb_admin_client_diagnostics(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    try:
        uid = int(callback.data.split(":", 1)[1])
        from database import get_recent_client_diagnostics
        events = await get_recent_client_diagnostics(uid)
    except Exception as exc:
        logger.warning("Client diagnostics lookup failed (%s)", type(exc).__name__)
        await callback.message.answer("Не удалось загрузить диагностику.")
        return
    lines = [f"<b>Диагностика приложения · {uid}</b>", "",
             "Коды сообщены приложением, без логов, VPN-ключей и IP-адресов.",
             "Это не проверка действительного VPN-туннеля."]
    for entry in events:
        lines.append(
            f"\n{escape(entry['platform'])} · {escape(entry['stage'])} · "
            f"<code>{escape(entry['error_code'])}</code> · "
            f"{escape(entry['app_version'] or 'версия неизвестна')}"
        )
    if not events:
        lines.append("\nОтчётов нет.")
    await callback.message.edit_text(
        "\n".join(lines), parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="← К пользователю", callback_data=f"admin_user:{uid}")
        ]]),
    )


# ── User keys (admin view) ─────────────────────────────────────────────────

@router.callback_query(F.data.startswith("admin_extend_sub:"))
async def cb_admin_extend_subscription(callback: CallbackQuery):
    """Route an admin to the exact key before any subscription extension."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    raw_user_id = callback.data.partition(":")[2]
    if not raw_user_id.isdecimal() or int(raw_user_id) <= 0:
        await safe_answer(callback, "Некорректный ID пользователя.", alert=True)
        return
    user_id = int(raw_user_id)
    keys = await get_user_keys(user_id)
    await safe_answer(callback)
    if not keys:
        await callback.message.edit_text(
            "У пользователя нет подписок для продления.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="← К клиенту", callback_data=f"admin_user:{user_id}"),
            ]]),
        )
        return
    # Never guess which of several keys should receive the extra paid days.
    rows = [
        [InlineKeyboardButton(
            text=f"Ключ #{key['id']} · до {fmt_date(key['expiry'])[:10]}",
            callback_data=f"admin_key_detail:{key['id']}:{user_id}",
        )] for key in sorted(keys, key=lambda item: int(item["expiry"]), reverse=True)[:20]
    ]
    rows.append([InlineKeyboardButton(text="← К клиенту", callback_data=f"admin_user:{user_id}")])
    await callback.message.edit_text(
        "<b>Продление подписки</b>\n\n"
        "Выберите ключ. На следующем экране доступны продление на 7/30/90 дней "
        "и установка точного срока.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data.startswith("admin_user_keys:"))
async def cb_user_keys(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    uid = int(callback.data.split(":")[1])
    keys = await get_user_keys(uid)
    if not keys:
        await callback.message.edit_text(
            f"У пользователя {uid} нет ключей.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="◀️ Назад", callback_data=f"admin_user:{uid}")
            ]])
        ); return
    lines = [f"🗝 <b>Ключи пользователя {uid}:</b>\n"]
    import time
    now = int(time.time())
    for k in keys:
        status = "✅" if k["expiry"] > now else "❌"
        created_str = fmt_date(k.get('created', 0))
        lines.append(
            f"{status} <b>#{k['id']}</b> {k.get('remark','')}\n"
            f"   👤 User ID: {uid}\n"
            f"   📅 Создан: {created_str}\n"
            f"   ⏳ До: {fmt_date(k['expiry'])} ({fmt_days_left(int(k['expiry']))})"
        )
    await callback.message.edit_text(
        "\n".join(lines), parse_mode="HTML",
        reply_markup=_keys_kb(keys, uid)
    )


# ── Edit key days ──────────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("admin_edit_key:"))
async def cb_edit_key(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    key_id = int(callback.data.split(":")[1])
    await state.set_state(AdminFlow.edit_key_days)
    await state.update_data(edit_key_id=key_id)
    await callback.message.edit_text(
        f"✏️ Ключ <b>#{key_id}</b>\n\n"
        "Введите количество дней от сегодня (например: <code>30</code> — продлить на 30 дней):",
        parse_mode="HTML",
        reply_markup=_back_kb()
    )


@router.message(StateFilter(AdminFlow.edit_key_days))
async def receive_edit_days(message: Message, state: FSMContext):
    """Set key to specific number of days from today."""
    if not _is_admin(message.from_user.id):
        return
    data = await state.get_data()
    await state.clear()
    try:
        days = int(message.text.strip())
        if days < 1 or days > MAX_GRANT_DAYS:
            raise ValueError
    except ValueError:
        await message.answer(f"❌ Введите число дней от 1 до {MAX_GRANT_DAYS}."); return
    key_id = data.get("edit_key_id")
    
    # set_key_days now automatically syncs with 3x-ui panel
    await set_key_days(key_id, days)
    
    await message.answer(
        f"✅ Ключ <b>#{key_id}</b> обновлён — {days} дней от сегодня.\n\n"
        f"Срок синхронизирован с панелью 3x-ui — ключ продолжает работать!",
        parse_mode="HTML", reply_markup=_back_kb()
    )


# ── Delete key (admin) ─────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("admin_del_key_confirm:"))
async def cb_admin_del_key_confirm(callback: CallbackQuery, bot: Bot):
    """Show confirmation before deleting key."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    
    parts = callback.data.split(":")
    key_id = int(parts[1])
    user_id = int(parts[2])
    
    from database import get_key_by_id
    k = await get_key_by_id(key_id)
    
    if not k or int(k.get("user_id") or 0) != user_id:
        await safe_answer(callback, "Ключ не найден у этого пользователя.", alert=True)
        return
    await safe_answer(callback)
    
    # Show confirmation
    text = (
        f"⚠️ <b>Подтвердите удаление ключа</b>\n\n"
        f"🔑 Ключ #{key_id}\n"
        f"👤 Пользователь: {user_id}\n"
        f"🏷️ Название: {k.get('remark', 'N/A')}\n"
        f"🔐 UUID: <code>{k.get('uuid', 'N/A')[:20]}...</code>\n\n"
        f"❗️ <b>Внимание:</b> Ключ будет удалён из БД и панели 3x-ui.\n"
        f"Это действие нельзя отменить!"
    )
    
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Да, удалить", callback_data=f"admin_del_key:{key_id}:{user_id}"),
            InlineKeyboardButton(text="❌ Отмена", callback_data=f"admin_user_keys:{user_id}")
        ]
    ])
    
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data.startswith("admin_del_key:"))
async def cb_admin_del_key(callback: CallbackQuery, bot: Bot):
    """Remove a key only after billing and remote revocation are reconciled."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)

    parts = callback.data.split(":")
    if len(parts) != 3 or not all(part.isdecimal() for part in parts[1:]):
        await callback.message.answer("Некорректная ссылка на ключ.")
        return
    key_id, user_id = map(int, parts[1:])
    from database import (
        get_key_by_id, delete_key_by_id, suspend_key_autorenew,
        has_recent_unsettled_checkout,
    )
    from handlers.keys import _run_billing_change_under_lease

    async def remove_under_account_lease():
        # Stale admin panels and simultaneous purchases must never authorize
        # the deletion of a different user's subscription.
        key = await get_key_by_id(key_id)
        if not key or int(key.get("user_id", 0)) != user_id:
            await callback.message.answer("Ключ уже удалён или принадлежит другому пользователю.")
            return

        if await has_recent_unsettled_checkout(user_id):
            await callback.message.answer(
                "Удаление отложено: недавний платёж ещё может завершиться. "
                "Сначала проверьте его в журнале платежей."
            )
            return

        existing = await get_user_keys(user_id)
        other_keys = [item for item in existing if item.get("id") != key_id]

        # Billing must be disabled before remote deletion. Removing only one
        # key-bound method would leave unbound legacy cards chargeable when
        # multiple saved keys become a single remaining key.
        await suspend_key_autorenew(user_id, key_id)

        if not other_keys:
            # Never infer panel absence from a missing SQLite UUID. A shared
            # 3x-ui client can exist even if local credentials are incomplete.
            try:
                panel_deleted = await delete_xui_user(user_id)
            except Exception:
                logger.exception("Admin key deletion could not verify panel for user %d", user_id)
                panel_deleted = False
            if not panel_deleted:
                await callback.message.answer(
                    "Удаление клиента на всех серверах 3x-ui не подтверждено. "
                    "Запись ключа сохранена; автосписания отключены. "
                    "Проверьте панель вручную перед повторной попыткой."
                )
                return

        try:
            deleted = await delete_key_by_id(key_id)
        except Exception:
            logger.exception("Admin key deletion failed in SQLite after panel step for %d", key_id)
            deleted = False
        if not deleted:
            await callback.message.answer(
                "Не удалось удалить ключ из БД. Автосписания отключены. "
                "Если VPN уже удалён, требуется ручная сверка — не создавайте дубликат."
            )
            return

        keys = await get_user_keys(user_id)
        if not keys:
            await callback.message.edit_text(
                f"Ключ #{key_id} удалён, сохранённые автосписания отключены. "
                "Других ключей нет.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="← К пользователю", callback_data=f"admin_user:{user_id}")],
                ]),
            )
            return

        lines = [f"<b>Ключ #{key_id} удалён</b>\n",
                 "Остальные подписки и общий VPN-клиент сохранены.\n"]
        now = int(time.time())
        for item in keys:
            status = "Активен" if int(item.get("expiry") or 0) > now else "Истёк"
            lines.append(
                f"#{item['id']} — {status}, до {fmt_date(item['expiry'])}"
            )
        await callback.message.edit_text(
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=_keys_kb(keys, user_id),
        )

    try:
        await _run_billing_change_under_lease(user_id, remove_under_account_lease)
    except Exception:
        logger.exception("Admin key deletion unavailable for user %d, key %d", user_id, key_id)
        await callback.message.answer(
            "Не удалось безопасно завершить удаление. "
            "Проверьте статус ключа и оплаты; при необходимости выполните ручную сверку."
        )


# ── Delete user ────────────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("admin_del_user:"))
async def cb_del_user_prompt(callback: CallbackQuery):
    """Require a second explicit tap before irreversible administrator deletion."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    uid = int(callback.data.split(":")[1])
    if uid in ADMIN_IDS:
        await callback.message.edit_text("Удаление учётной записи администратора через бота запрещено.", reply_markup=_back_kb())
        return
    await callback.message.edit_text(
        f"<b>Удалить пользователя {uid}?</b>\n\n"
        "Все сохранённые способы автосписания будут отключены. Затем бот "
        "попытается удалить VPN-клиента со всех серверов. Только после "
        "подтверждения удаления в 3x-ui будут удалены локальные ключи.\n\n"
        "Уже оплаченный доступ может быть потерян. Финансовые записи сохраняются для сверки.\n\n"
        "Это не бан: после удаления пользователь сможет заново открыть бота через /start "
        "и будет зарегистрирован как новый клиент.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Да, удалить доступ", callback_data=f"admin_del_user_confirm:{uid}", style="danger")],
            [InlineKeyboardButton(text="Отмена", callback_data=f"admin_user:{uid}")],
        ]),
    )


@router.callback_query(F.data.startswith("admin_del_user_confirm:"))
async def cb_del_user(callback: CallbackQuery, bot: Bot):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    uid = int(callback.data.split(":")[1])
    if uid in ADMIN_IDS:
        await callback.message.edit_text("Удаление администратора через бота запрещено.", reply_markup=_back_kb())
        return

    from database import (
        try_acquire_delivery_lease, renew_delivery_lease,
        release_delivery_lease, suspend_all_user_autorenew,
    )
    from secrets import token_urlsafe

    token = token_urlsafe(24)
    try:
        acquired = await try_acquire_delivery_lease(uid, token)
    except Exception:
        logger.exception("Admin deletion could not acquire lease for user %d", uid)
        acquired = False
    if not acquired:
        await callback.message.edit_text(
            "У пользователя выполняется другая операция или недоступна база данных. "
            "Удаление не началось. Повторите позже.",
            reply_markup=_back_kb(),
        )
        return

    try:
        try:
            await suspend_all_user_autorenew(uid)
        except Exception:
            logger.exception("Admin deletion cannot disable recurring billing for user %d", uid)
            await callback.message.edit_text(
                "Не удалось отключить автосписания. Удаление VPN и данных отменено.",
                reply_markup=_back_kb(),
            )
            return

        # An invoice created just before removal may still be paid by the
        # provider. Do not revoke this account while fulfillment is uncertain.
        from database import has_recent_unsettled_checkout
        try:
            pending_payment = await has_recent_unsettled_checkout(uid)
        except Exception:
            logger.exception("Admin deletion cannot check pending charges for user %d", uid)
            await callback.message.edit_text(
                "Не удалось проверить незавершённые оплаты. Автосписания "
                "отключены; VPN и данные сохранены. Повторите позже.",
                reply_markup=_back_kb(),
            )
            return
        if pending_payment:
            await callback.message.edit_text(
                "Недавно созданная оплата ещё может завершиться. "
                "Автосписания отключены; удаление отложено до сверки платежа.",
                reply_markup=_back_kb(),
            )
            return

        try:
            panel_deleted = await delete_xui_user(uid)
        except Exception:
            logger.exception("Admin deletion panel check failed for user %d", uid)
            panel_deleted = False
        if not panel_deleted:
            logger.error("Admin deletion requires panel reconciliation for user %d", uid)
            await callback.message.edit_text(
                f"Удаление пользователя <code>{uid}</code> в 3x-ui не подтверждено. "
                "Локальные данные сохранены, автосписания отключены. "
                "Проверьте все VPN-серверы вручную.",
                parse_mode="HTML",
                reply_markup=_back_kb(),
            )
            return

        # Prevent a reclaimed lease from silently deleting local state while
        # a concurrent writer is changing the user's subscription.
        try:
            owned = await renew_delivery_lease(uid, token)
        except Exception:
            owned = False
        if not owned:
            logger.error("Admin deletion lost delivery lease for user %d", uid)
            await callback.message.edit_text(
                "Удаление VPN на серверах подтверждено, но блокировка БД потеряна. "
                "Автосписания отключены. Требуется ручная сверка данных.",
                reply_markup=_back_kb(),
            )
            return

        try:
            await delete_user_and_keys(uid)
        except Exception:
            logger.exception("Admin deletion DB cleanup failed after panel removal for user %d", uid)
            await callback.message.edit_text(
                f"VPN-клиент <code>{uid}</code> удалён из 3x-ui, но очистка БД не завершена. "
                "Автосписания отключены. Требуется ручная сверка; не начисляйте дни вслепую.",
                parse_mode="HTML",
                reply_markup=_back_kb(),
            )
            return

        await callback.message.edit_text(
            f"VPN-клиент <code>{uid}</code> удалён из 3x-ui, локальные ключи и учётная запись удалены. "
            "Автосписания отключены; финансовые записи сохранены для сверки. "
            "Это не бан: пользователь сможет начать заново через /start.",
            parse_mode="HTML",
            reply_markup=_back_kb(),
        )
    finally:
        try:
            await release_delivery_lease(uid, token)
        except Exception:
            logger.exception("Admin deletion could not release delivery lease for user %d", uid)


# ── Reset trial ────────────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("admin_reset_trial:"))
async def cb_reset_trial(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    uid = int(callback.data.split(":")[1])
    await reset_trial_for_user(uid)
    await callback.answer(f"✅ Пробник пользователя {uid} сброшен. Теперь он может взять пробный период заново.", show_alert=True)


@router.callback_query(F.data.startswith("admin_grant_trial:"))
async def cb_grant_trial(callback: CallbackQuery, bot: Bot, state: FSMContext):
    """Choose a device limit before granting an admin trial key."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)

    uid = int(callback.data.split(":")[1])
    await state.clear()
    await state.set_state(AdminFlow.grant_trial_devices)
    await state.update_data(grant_trial_user_id=uid)
    await callback.message.edit_text(
        f"🎁 <b>Выдача пробного ключа · {uid}</b>\n\n"
        "Выберите, на сколько устройств выдать доступ:",
        parse_mode="HTML",
        reply_markup=_grant_device_limit_kb("grant_trial", uid),
    )


@router.callback_query(F.data.startswith("admin_grant_trial_devices:"))
async def cb_grant_trial_devices(callback: CallbackQuery, bot: Bot, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    try:
        _, raw_uid, raw_devices = callback.data.split(":", 2)
        uid, devices = int(raw_uid), int(raw_devices)
    except (ValueError, TypeError):
        await safe_answer(callback, "Некорректный выбор.", alert=True); return
    data = await state.get_data()
    if (
        await state.get_state() != AdminFlow.grant_trial_devices.state
        or int(data.get("grant_trial_user_id") or 0) != uid
        or devices not in VALID_DEVICE_LIMITS
    ):
        await safe_answer(callback, "Сессия выдачи истекла. Откройте карточку пользователя заново.", alert=True)
        return
    # Clear before external calls so a repeated button tap cannot create a duplicate key.
    await state.clear()
    await safe_answer(callback)
    await callback.message.edit_text("⏳ Выдаю пробный ключ…")

    await reset_trial_for_user(uid)
    from config import TRIAL_DAYS
    from subscription import deliver_key
    config_name = f"Trial-{uid}"
    success = await deliver_key(
        bot=bot,
        user_id=uid,
        chat_id=uid,
        config_name=config_name,
        days=TRIAL_DAYS,
        limit_ip=devices,
        is_paid=False,
        amount=0,
        currency="RUB",
        method="admin_trial",
        # Each repeated admin trial is a separate grant, while retries of the
        # same delivery keep the exact payload for idempotent reconciliation.
        payload=f"admin_trial_{uid}_{int(time.time() * 1000)}",
        extend_existing=False,  # Always create new key for admin trials
    )

    if success:
        await callback.message.answer(
            f"✅ Пробный ключ выдан пользователю <code>{uid}</code> "
            f"на {TRIAL_DAYS} дней (до {devices} устройств).",
            parse_mode="HTML",
            reply_markup=_back_kb(),
        )
    else:
        await callback.message.answer(
            f"❌ Не удалось выдать ключ пользователю <code>{uid}</code>.\n"
            "Проверьте подключение к 3x-ui в логах.",
            parse_mode="HTML",
            reply_markup=_back_kb(),
        )


@router.callback_query(F.data.startswith("admin_grant_cancel:"))
async def cb_admin_grant_cancel(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    uid = int(callback.data.split(":", 1)[1])
    data = await state.get_data()
    expected_uid = data.get("grant_key_user_id") or data.get("grant_trial_user_id")
    if int(expected_uid or 0) != uid:
        await safe_answer(callback, "Сессия выдачи уже завершена.", alert=True)
        return
    await state.clear()
    await safe_answer(callback, "Выдача отменена.")
    await callback.message.edit_text(
        f"Выдача ключа пользователю <code>{uid}</code> отменена.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="← К пользователю", callback_data=f"admin_user:{uid}")],
            [InlineKeyboardButton(text="🏠 Главное меню", callback_data="admin_menu")],
        ]),
    )


# ── Personal message ───────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("admin_pm:"))
async def cb_pm_start(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    uid = int(callback.data.split(":")[1])
    await state.set_state(AdminFlow.send_personal_msg)
    await state.update_data(pm_target=uid)
    await callback.message.edit_text(
        f"✉️ Введите сообщение для пользователя <code>{uid}</code>:",
        parse_mode="HTML", reply_markup=_back_kb()
    )


@router.message(StateFilter(AdminFlow.send_personal_msg))
async def receive_personal_msg(message: Message, bot: Bot, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return
    data = await state.get_data()
    await state.clear()
    uid = data.get("pm_target")
    text = message.html_text or message.text or ""
    if not text or not uid:
        await message.answer("Отменено."); return
    try:
        await bot.send_message(uid, text, parse_mode="HTML")
        await message.answer(f"✅ Сообщение отправлено пользователю {uid}.", reply_markup=_back_kb())
    except Exception as e:
        await message.answer(f"❌ Не удалось отправить: {e}", reply_markup=_back_kb())


# ── Payment history ────────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("admin_user_pay:"))
async def cb_user_payments(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    uid = int(callback.data.split(":")[1])
    payments = await get_user_payments(uid)
    if not payments:
        await callback.message.edit_text(
            f"Платежей у пользователя {uid} нет.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="◀️ Назад", callback_data=f"admin_user:{uid}")
            ]])
        ); return
    lines = [f"💳 <b>Платежи пользователя {uid}:</b>\n"]
    for p in payments:
        dt = fmt_date(p["created"])
        lines.append(
            f"• {dt} — {p['amount']} {p['currency']} "
            f"({p['method']}, {p['days']} дн.)"
        )
    total = sum(p["amount"] for p in payments)
    lines.append(f"\n💰 Итого: {total} ₽")
    await callback.message.edit_text(
        "\n".join(lines), parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="◀️ Назад", callback_data=f"admin_user:{uid}")
        ]])
    )


# ── Export CSV ─────────────────────────────────────────────────────────────

@router.callback_query(F.data == "admin_export_csv")
async def cb_export_csv(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👥 Пользователи", callback_data="admin_export_users_csv")],
        [InlineKeyboardButton(text="🗝 Ключи", callback_data="admin_export_keys_csv")],
        [InlineKeyboardButton(text="🔙 Назад", callback_data="admin_menu")],
    ])
    
    await callback.message.edit_text(
        "📥 <b>Выберите что экспортировать:</b>",
        parse_mode="HTML",
        reply_markup=kb
    )


@router.callback_query(F.data == "admin_export_users_csv")
async def cb_export_users_csv(callback: CallbackQuery, bot: Bot):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    await callback.message.edit_text("⏳ Генерирую CSV пользователей...", reply_markup=_back_kb())
    csv_text = await get_all_users_csv()
    date_str = datetime.now().strftime("%Y%m%d_%H%M")
    filename = f"bymevpn_users_{date_str}.csv"
    file_bytes = csv_text.encode("utf-8")
    await bot.send_document(
        chat_id=callback.from_user.id,
        document=BufferedInputFile(file_bytes, filename=filename),
        caption=f"📥 Экспорт пользователей ByMeVPN\n{datetime.now().strftime('%d.%m.%Y %H:%M')}",
    )
    await callback.message.edit_text(
        "✅ CSV пользователей отправлен выше.", reply_markup=_back_kb()
    )


# ── Refunds management ─────────────────────────────────────────────────────

@router.callback_query(F.data == "admin_refunds")
async def cb_refunds_main(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    
    stats = await get_refund_stats()
    refunds = await get_all_refunds()
    
    text = (
        "� <b>Управление возвратами</b>\n\n"
        f"📊 <b>Статистика:</b>\n"
        f"  📅 30 дней: {stats['count_30d']} — {_format_refund_breakdown(stats, 'by_currency_30d')}\n"
        f"  🔢 Всего: {stats['count_total']} — {_format_refund_breakdown(stats, 'by_currency_total')}\n\n"        "ℹ️ Старые записи до подтверждения вручную могли не означать фактический перевод; при необходимости сверьте их у провайдера.\n\n"
    )
    
    if refunds:
        text += "<b>📋 Последние возвраты:</b>\n"
        for r in refunds:
            dt = fmt_date(r["created"])
            text += f"• {dt} — {r['amount']} {r['currency']} (юзер {r['user_id']})\n"
    else:
        text += "📋 Возвратов пока нет."
    
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💳 Возврат юзеру", callback_data="admin_refund_search")],
        [InlineKeyboardButton(text="📋 Все возвраты", callback_data="admin_refunds_list")],
        [InlineKeyboardButton(text="🔙 Главное меню", callback_data="admin_menu")],
    ])
    
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data == "admin_refund_search")
async def cb_refund_search(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    await state.clear()
    await state.set_state(AdminFlow.search_user)
    await state.update_data(refund_mode=True)
    await callback.message.edit_text(
        "💰 <b>Возврат средств</b>\n\n"
        "Введите Telegram ID пользователя для возврата:",
        reply_markup=_back_kb()
    )


async def _build_refund_user_view(uid: int):
    user = await find_user_by_id(uid)
    if not user:
        return (
            f"❌ Пользователь <code>{uid}</code> не найден.",
            _back_kb(),
        )

    payments = await get_user_payments(uid)
    refundable = [p for p in payments if p.get("status") == "success" and int(p.get("amount") or 0) > 0]
    if not refundable:
        return (
            f"У пользователя <code>{uid}</code> нет подтверждённых платежей для оформления возврата.\n\n"
            "Платежи в статусах processing/failed/recovery_required сначала нужно сверить.",
            _back_kb(),
        )

    text = (
        f"💰 <b>Возврат пользователю {uid}</b>\n\n"
        f"💳 Всего оплачено: {user['total_paid']} ₽\n\n"
        "<b>Последние подтверждённые платежи:</b>\n"
    )
    rows = []
    for payment in refundable[:5]:
        text += (
            f"• {fmt_date(payment['created'])} — {payment['amount']} "
            f"{escape(str(payment['currency']))} ({escape(str(payment['method']))})\n"
        )
    for payment in refundable[:3]:
        rows.append([InlineKeyboardButton(
            text=f"Оформить возврат {payment['amount']} {payment['currency']}",
            callback_data=f"admin_refund_do:{payment['id']}",
        )])
    if any(str(p.get("currency", "")).upper() == "XTR" or p.get("method") == "stars" for p in refundable):
        rows.append([InlineKeyboardButton(text="📝 Другая сумма (Stars)", callback_data=f"admin_refund_custom:{uid}")])
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="admin_refunds")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("admin_refund_user:"))
async def cb_refund_user(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    try:
        uid = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await safe_answer(callback, "Некорректный ID пользователя.", alert=True)
        return
    text, keyboard = await _build_refund_user_view(uid)
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)


@router.callback_query(F.data.startswith("admin_refund_custom:"))
async def cb_refund_custom(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    
    uid = int(callback.data.split(":")[1])
    await state.set_state(AdminFlow.refund_amount)
    await state.update_data(refund_user_id=uid)
    
    await callback.message.edit_text(
        f"💰 <b>Ручной возврат Stars пользователю {uid}</b>\n\n"
        "Введите сумму в Telegram Stars (XTR).\n"
        "Важно: бот не переводит деньги автоматически. После ручного возврата в Telegram нужно подтвердить операцию.",
        reply_markup=_back_kb()
    )


@router.message(StateFilter(AdminFlow.refund_amount))
async def receive_refund_amount(message: Message, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return
    
    try:
        amount = int(message.text.strip())
        if amount <= 0:
            raise ValueError("Amount must be positive")
    except ValueError:
        await message.answer("❌ Введите положительное число."); return
    
    data = await state.get_data()
    uid = data.get("refund_user_id")
    if not uid:
        await message.answer("❌ Ошибка сессии. Начните заново."); return
    
    await state.set_state(AdminFlow.refund_reason)
    await state.update_data(refund_amount=amount)
    
    await message.answer(
        f"💰 <b>Возврат {amount} звёзд пользователю {uid}</b>\n\n"
        "Введите причину возврата:",
        reply_markup=_back_kb()
    )


@router.message(StateFilter(AdminFlow.refund_reason))
async def receive_refund_reason(message: Message, bot: Bot, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return

    reason = (message.text or "").strip() or "Возврат по запросу"
    data = await state.get_data()
    uid = data.get("refund_user_id")
    amount = data.get("refund_amount")
    if not uid or not amount:
        await state.clear()
        await message.answer("❌ Ошибка сессии. Начните заново.")
        return

    await state.update_data(refund_reason=reason)
    await state.set_state(AdminFlow.refund_confirm)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Я уже вернул Stars в Telegram", callback_data="admin_refund_custom_confirm")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="admin_refund_custom_cancel")],
    ])
    await message.answer(
        f"⚠️ <b>Подтверждение ручного возврата</b>\n\n"
        f"Пользователь: <code>{uid}</code>\n"
        f"Сумма: <b>{amount} Stars</b>\n"
        f"Причина: {escape(reason)}\n\n"
        "Этот бот не выполняет перевод. Сначала верните Stars через инструменты Telegram, "
        "затем нажмите подтверждение. До подтверждения запись о выполненном возврате не создаётся.",
        parse_mode="HTML",
        reply_markup=keyboard,
    )


@router.callback_query(F.data == "admin_refund_custom_confirm")
async def cb_refund_custom_confirm(callback: CallbackQuery, bot: Bot, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    data = await state.get_data()
    uid = data.get("refund_user_id")
    amount = data.get("refund_amount")
    reason = data.get("refund_reason")
    if not uid or not amount or not reason or await state.get_state() != AdminFlow.refund_confirm.state:
        await safe_answer(callback, "Сессия возврата истекла. Начните заново.", alert=True)
        await state.clear()
        return

    await add_refund(
        user_id=uid, amount=int(amount), currency="XTR", method="stars",
        reason=reason, refunded_by=callback.from_user.id,
    )
    await state.clear()
    try:
        await bot.send_message(
            uid,
            f"💰 <b>Возврат Stars подтверждён</b>\n\n"
            f"Администратор подтвердил возврат <b>{int(amount)} Stars</b>.\n"
            f"Причина: {escape(str(reason))}",
            parse_mode="HTML",
        )
    except Exception as e:
        logger.warning("Refund recorded, but user %s could not be notified: %s", uid, e)
    await safe_answer(callback, "Возврат зафиксирован.")
    await callback.message.edit_text(
        f"✅ <b>Возврат подтверждён администратором</b>\n\n"
        f"Пользователь: <code>{uid}</code>\nСумма: <b>{int(amount)} Stars</b>\n"
        "Запись создана после подтверждения ручной операции.",
        parse_mode="HTML",
        reply_markup=_back_kb(),
    )


@router.callback_query(F.data == "admin_refund_custom_cancel")
async def cb_refund_custom_cancel(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await state.clear()
    await safe_answer(callback, "Операция отменена.")
    await callback.message.edit_text("Возврат отменён. Денежная операция не зафиксирована.", reply_markup=_back_kb())


@router.callback_query(F.data.startswith("admin_refund_do:"))
async def cb_refund_do(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    try:
        payment_id = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await safe_answer(callback, "Некорректный ID платежа.", alert=True)
        return

    payment = await get_payment_by_id(payment_id)
    if not payment or payment.get("status") != "success":
        await callback.message.edit_text(
            "⚠️ Платёж не найден или не имеет подтверждённого статуса success. "
            "Возврат не оформлен; сначала выполните сверку.",
            reply_markup=_back_kb(),
        )
        return

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Я уже вернул средства у провайдера", callback_data=f"admin_refund_confirm:{payment_id}")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="admin_refund_cancel")],
    ])
    await callback.message.edit_text(
        f"⚠️ <b>Ручной возврат — подтверждение</b>\n\n"
        f"Пользователь: <code>{payment['user_id']}</code>\n"
        f"Платёж: <code>{payment_id}</code>\n"
        f"Сумма: <b>{payment['amount']} {escape(str(payment['currency']))}</b>\n"
        f"Провайдер: <b>{escape(str(payment['method']))}</b>\n\n"
        "Бот не отправляет деньги автоматически. Сначала выполните возврат в кабинете провайдера, "
        "затем подтвердите его здесь.",
        parse_mode="HTML",
        reply_markup=keyboard,
    )


@router.callback_query(F.data.startswith("admin_refund_confirm:"))
async def cb_refund_confirm(callback: CallbackQuery, bot: Bot):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    try:
        payment_id = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await safe_answer(callback, "Некорректный ID платежа.", alert=True)
        return

    payment = await get_payment_by_id(payment_id)
    if not payment or payment.get("status") != "success":
        await callback.message.edit_text(
            "⚠️ Платёж не найден или уже требует сверки. Возврат не зафиксирован.",
            reply_markup=_back_kb(),
        )
        return

    refund_reference = payment.get("provider_payment_id") or payment.get("payload")
    previous_refunds = await get_user_refunds(payment["user_id"])
    if any(r.get("original_payload") == refund_reference for r in previous_refunds):
        await callback.message.edit_text(
            "⚠️ Возврат для этого платёжного идентификатора уже записан. Повторная запись заблокирована.",
            reply_markup=_back_kb(),
        )
        return

    refund_id = await add_refund(
        user_id=payment["user_id"],
        amount=payment["amount"],
        currency=payment["currency"],
        method=payment["method"],
        reason=f"Возврат платежа #{payment_id}, подтверждён администратором",
        original_payload=refund_reference,
        refunded_by=callback.from_user.id,
    )
    if str(payment.get("currency", "")).upper() == "RUB" and refund_reference:
        try:
            from referral_cash import reverse_payment_commission
            provider = str(payment.get("provider") or payment.get("method") or "")
            reversal = await reverse_payment_commission(provider, str(refund_reference))
            if reversal:
                try:
                    await bot.send_message(
                        reversal["referrer_id"],
                        "<b>Комиссия скорректирована из-за возврата</b>\\n\\n"
                        f"С баланса списано: <b>{reversal['reversed_rub']} ₽</b>.\\n"
                        f"Текущий баланс: <b>{reversal['balance_rub']} ₽</b>.\\n"
                        "Если баланс отрицательный, новые комиссии сначала погасят эту сумму.",
                        parse_mode="HTML",
                    )
                except Exception:
                    logger.exception("Could not notify referrer about refunded commission")
        except Exception:
            logger.exception("Could not reverse referral commission for refund %s", refund_id)
    try:
        await bot.send_message(
            payment["user_id"],
            f"💰 <b>Возврат подтверждён администратором</b>\n\n"
            f"Сумма: <b>{payment['amount']} {escape(str(payment['currency']))}</b>\n"
            "Администратор подтвердил, что возврат выполнен через платёжный сервис.",
            parse_mode="HTML",
        )
    except Exception as e:
        logger.warning("Refund recorded, but user %s could not be notified: %s", payment["user_id"], e)

    await callback.message.edit_text(
        f"✅ <b>Возврат зафиксирован</b>\n\nПользователь: <code>{payment['user_id']}</code>\n"
        f"Сумма: <b>{payment['amount']} {escape(str(payment['currency']))}</b>\n"
        "Зафиксировано только после подтверждения администратора.",
        parse_mode="HTML",
        reply_markup=_back_kb(),
    )


@router.callback_query(F.data == "admin_refund_cancel")
async def cb_refund_cancel(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback, "Операция отменена.")
    await callback.message.edit_text("Возврат отменён. Денежная операция не зафиксирована.", reply_markup=_back_kb())


@router.callback_query(F.data == "admin_refunds_list")
async def cb_refunds_list(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    
    refunds = await get_all_refunds(limit=30)
    
    if not refunds:
        await callback.message.edit_text(
            "Пока нет возвратов.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="◀️ Назад", callback_data="admin_refunds")
            ]])
        )
        return
    
    text = "📋 <b>Все возвраты:</b>\n\n"
    for r in refunds:
        dt = fmt_date(r["created"])
        text += (
            f"• {dt} — {r['amount']} {r['currency']}\n"
            f"  Юзер: {r['user_id']} (всего оплачено: {r['user_total_paid']} ₽)\n"
            f"  Метод: {r['method']}, причина: {r['reason']}\n\n"
        )
    
    await callback.message.edit_text(
        text,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="◀️ Назад", callback_data="admin_refunds")
        ]])
    )


# ── Payments management ─────────────────────────────────────────────────────

@router.callback_query(F.data == "admin_payments")
async def cb_payments_main(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    
    # Get payment statistics
    stats = await get_payment_stats()
    
    text = (
        "💳 <b>Управление платежами</b>\n\n"
        "📊 <b>Статистика:</b>\n"
    )
    
    # Overall stats by method
    method_stats = stats.get("by_method", {})
    if method_stats:
        for method, data in method_stats.items():
            text += (
                f"• {escape(str(method))}: {data.get('count', 0)} платежей, "
                f"{_format_currency_totals(data.get('by_currency'))}\n"
            )
    else:
        text += "• Пока нет данных\n"
    
    text += "\n📈 <b>Общая статистика:</b>\n"
    total_stats = stats.get('total', {})
    today_stats = stats.get('today', {})
    month_stats = stats.get('month', {})
    
    text += f"• Всего: {total_stats.get('count', 0)} платежей, {_format_currency_totals(total_stats.get('by_currency'))}\n"
    text += f"• Сегодня: {today_stats.get('count', 0)} платежей, {_format_currency_totals(today_stats.get('by_currency'))}\n"
    text += f"• 30 дней: {month_stats.get('count', 0)} платежей, {_format_currency_totals(month_stats.get('by_currency'))}\n"
    
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📋 Все платежи", callback_data="admin_payments_list"),
            InlineKeyboardButton(text="⭐ Stars", callback_data="admin_payments_list:stars")
        ],
        [
            InlineKeyboardButton(text="💳 YooKassa", callback_data="admin_payments_list:yookassa"),
            InlineKeyboardButton(text="🔍 Поиск", callback_data="admin_payments_search")
        ],
        [InlineKeyboardButton(text="⚠️ Проблемные платежи", callback_data="admin_payment_recovery")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="admin_menu")]
    ])
    
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data == "admin_payment_recovery")
async def cb_payment_recovery(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)

    db = await get_db()
    cur = await db.execute(
        "SELECT id, user_id, amount, currency, method, days, created, status, provider_payment_id, provider "
        "FROM payments WHERE status IN ('processing', 'failed', 'recovery_required') "
        "ORDER BY created ASC LIMIT 12"
    )
    rows = await cur.fetchall()
    if not rows:
        await callback.message.edit_text(
            "✅ <b>Проблемных платежей нет</b>\n\n"
            "В этой очереди показываются только processing, failed и recovery_required.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Обновить", callback_data="admin_payment_recovery")],
                [InlineKeyboardButton(text="◀️ Назад", callback_data="admin_payments")],
            ]),
        )
        return

    labels = {
        "processing": "⏳ обрабатывается",
        "failed": "❌ выдача не удалась",
        "recovery_required": "🛑 нужна сверка",
    }
    lines = ["⚠️ <b>Проблемные платежи</b>\n"]
    buttons = []
    for row in rows:
        payment_id, user_id, amount, currency, method, days, created, status, provider_id, provider = row
        lines.append(
            f"#{payment_id} · <code>{user_id}</code> · {amount} {escape(str(currency))}\n"
            f"  {escape(str(method))}, {days} дн. · {fmt_date(created)}\n"
            f"  Статус: <b>{labels.get(status, escape(str(status)))}</b>\n"
            f"  ID провайдера: <code>{escape(str(provider_id or '—'))[:70]}</code>\n"
        )
        buttons.append([InlineKeyboardButton(
            text=f"👤 Клиент {user_id}",
            callback_data=f"admin_user:{user_id}",
        )])
        if status == "failed" and (provider or method) in {"yookassa", "stars"} and provider_id:
            buttons.append([InlineKeyboardButton(
                text=f"🔄 Повторить выдачу #{payment_id}",
                callback_data=f"admin_payment_retry:{payment_id}",
            )])
    if len(rows) == 12:
        lines.append("\nПоказаны первые 12 записей. Очередь отсортирована от старых к новым.")
    buttons.extend([
        [InlineKeyboardButton(text="🔄 Обновить", callback_data="admin_payment_recovery")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="admin_payments")],
    ])
    await callback.message.edit_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@router.callback_query(F.data.startswith("admin_payment_retry:"))
async def cb_admin_retry_payment(callback: CallbackQuery):
    """Retry a failed fulfillment with provider checks appropriate to its payment type."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback, "Проверяю платёж и выдачу…")
    try:
        payment_id = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await safe_answer(callback, "Неверный ID платежа.", alert=True)
        return

    payment = await get_payment_by_id(payment_id)
    if not payment or payment.get("status") != "failed":
        await safe_answer(callback, "Повтор доступен только для платежа со статусом failed.", alert=True)
        return
    provider = payment.get("provider") or payment.get("method")
    provider_payment_id = payment.get("provider_payment_id")
    if provider not in {"yookassa", "stars"} or not provider_payment_id:
        await safe_answer(callback, "Для этого провайдера повтор из админки пока недоступен.", alert=True)
        return

    await log_admin_action(
        admin_id=callback.from_user.id,
        action_type="payment_fulfillment_retry",
        action_details=f"payment_id={payment_id}; provider={provider}; provider_payment_id={provider_payment_id}",
    )
    if provider == "yookassa":
        # Re-fetch and validate the payment with the provider before delivery.
        from webhook import _process_payment
        await _process_payment(callback.bot, str(provider_payment_id))
        result_text = "Проверка завершена у YooKassa. Сверьте статус в очереди и профиль клиента."
    else:
        # Telegram's successful_payment update was already verified and
        # persisted. Retry only fulfillment; never initiate a new charge.
        from database import update_payment_status
        from subscription import deliver_key
        await update_payment_status(payment_id, "processing")
        success = await deliver_key(
            bot=callback.bot,
            user_id=payment["user_id"],
            chat_id=payment["user_id"],
            config_name=f"ByMeVPN_{payment['user_id']}",
            days=payment["days"],
            limit_ip=payment.get("devices") or 2,
            is_paid=True,
            amount=payment["amount"],
            currency=payment["currency"],
            method="stars",
            payload=str(provider_payment_id),
            extend_existing=True,
        )
        await update_payment_status(payment_id, "success" if success else "failed")
        if success:
            from referral_system_new import award_referral_for_payment
            await award_referral_for_payment(
                payment["user_id"], str(provider_payment_id), amount=int(payment["amount"]),
                bot=callback.bot, provider="stars", currency=str(payment["currency"]),
            )
        result_text = "Повторная выдача завершена. Проверьте статус платежа и ключ пользователя."
    await callback.message.answer(
        result_text
    )


@router.callback_query(F.data.startswith("admin_payments_list"))
async def cb_payments_list(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    
    try:
        from database import get_all_payments
        
        # Parse method filter
        parts = callback.data.split(":")
        method = parts[1] if len(parts) > 1 else None
        
        payments = await get_all_payments(limit=30, method=method)
        
        if not payments:
            method_text = f" ({method})" if method else ""
            await callback.message.edit_text(
                f"💳 <b>Платежи{method_text}</b>\n\n"
                "📭 Платежи не найдены.\n\n"
                "🔍 Попробуйте изменить фильтр или вернуться в меню.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="◀️ Назад", callback_data="admin_payments")
                ]])
            )
            return
        
        title = f"💳 <b>Платежи{f' - {method}' if method else ''}</b>\n\n"
        text = title
        
        for p in payments[:15]:  # Show last 15 to avoid message length issues
            dt = fmt_date(p["created"])
            status_labels = {
                "success": "✅ успешно",
                "processing": "⏳ обрабатывается",
                "failed": "❌ выдача не удалась",
                "recovery_required": "🛑 нужна сверка",
            }
            status_label = status_labels.get(p["status"], f"⚪ {p['status']}")
            text += (
                f"{status_label} · {dt} — {p['amount']} {p['currency']}\n"
                f"  Юзер: {p['user_id']}\n"
                f"  Метод: {p['method']}, тариф: {p['tariff'] or 'Не указан'}\n"
                f"  Устройств: {p['devices']}, дней: {p['days']}\n\n"
            )
        
        if len(payments) > 15:
            text += f"... и еще {len(payments) - 15} платежей\n\n"
        
        # Navigation buttons
        nav_buttons = []
        if method:
            nav_buttons.append(InlineKeyboardButton(text="◀️ Все платежи", callback_data="admin_payments_list"))
        nav_buttons.append(InlineKeyboardButton(text="🔄 Обновить", callback_data=callback.data))
        
        kb_rows = [nav_buttons] if nav_buttons else []
        kb_rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="admin_payments")])
        
        # Truncate text if too long
        if len(text) > 4000:
            text = text[:3990] + "\n... (обрезано)"
        
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))
    except Exception as e:
        logger.error("Error in admin payments list: %s", e)
        try:
            await callback.answer("❌ Ошибка загрузки", show_alert=True)
        except:
            pass


@router.callback_query(F.data == "admin_payments_search")
async def cb_payments_search(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    
    await state.set_state(AdminFlow.payment_search)
    await callback.message.edit_text(
        "💳 <b>Поиск платежей</b>\n\n"
        "Введите ID пользователя для поиска его платежей:",
        reply_markup=_back_kb()
    )


@router.message(StateFilter(AdminFlow.payment_search))
async def receive_payment_search(message: Message, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return
    
    try:
        user_id = int(message.text.strip())
    except ValueError:
        await message.answer("❌ Введите корректный ID пользователя (число)."); return
    
    from database import get_user_payments
    
    await state.clear()
    
    payments = await get_user_payments(user_id, limit=20)
    
    if not payments:
        await message.answer(
            f"💳 <b>Платежи пользователя {user_id}</b>\n\n"
            "Платежи не найдены.",
            reply_markup=_back_kb()
        )
        return
    
    text = f"💳 <b>Платежи пользователя {user_id}</b>\n\n"
    for p in payments:
        dt = fmt_date(p["created"])
        status_emoji = "✅" if p["status"] == "success" else "❌"
        text += (
            f"{status_emoji} {dt} — {p['amount']} {p['currency']}\n"
            f"  Метод: {p['method']}, тариф: {p['tariff'] or 'Не указан'}\n"
            f"  Устройств: {p['devices']}, дней: {p['days']}\n\n"
        )
    
    await message.answer(text, parse_mode="HTML", reply_markup=_back_kb())


# ── Referrals management ─────────────────────────────────────────────────────

@router.callback_query(F.data == "admin_referrals")
async def cb_referrals_main(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    
    from database import get_referral_stats_detailed
    
    # Get detailed referral stats
    referral_stats = await get_referral_stats_detailed()
    
    if not referral_stats:
        await callback.message.edit_text(
            "<b>📊 Учёт рефералов</b>\n\n"
            "Пока нет реферальных данных.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Назад", callback_data="admin_menu")
            ]])
        )
        return
    
    # Group by referrer
    referrers_data = {}
    for stat in referral_stats:
        ref_id = stat["referrer_id"]
        if ref_id not in referrers_data:
            referrers_data[ref_id] = {
                "total_referrals": 0,
                "total_bonus": 0,
                "paid_bonus": 0,
                "pending_bonus": 0,
                "sources": set(),
                "referrals": []
            }
        referrers_data[ref_id]["total_referrals"] += 1
        referrers_data[ref_id]["sources"].add(stat["source"])
        referrers_data[ref_id]["referrals"].append(stat)
        
        if stat["bonus_amount"]:
            referrers_data[ref_id]["total_bonus"] += stat["bonus_amount"]
            if stat["payment_status"] == "paid":
                referrers_data[ref_id]["paid_bonus"] += stat["bonus_amount"]
            else:
                referrers_data[ref_id]["pending_bonus"] += stat["bonus_amount"]
    
    # Convert to list and sort by total referrals
    referrers_list = sorted(
        [{"user_id": uid, **data} for uid, data in referrers_data.items()],
        key=lambda x: x["total_referrals"],
        reverse=True
    )[:20]
    
    text = "<b>📊 Учёт рефералов</b>\n\n"
    for i, ref in enumerate(referrers_list[:10], 1):
        sources = ", ".join(ref["sources"])
        text += (
            f"<b>{i}. Реферал {ref['user_id']}</b>\n"
            f"   👥 Привлечено: {ref['total_referrals']}\n"
            f"   💰 Всего бонусов: {ref['total_bonus']}₽\n"
            f"   ✅ Выплачено: {ref['paid_bonus']}₽\n"
            f"   ⏳ Ожидает: {ref['pending_bonus']}₽\n"
            f"   📍 Источники: {sources}\n\n"
        )
    
    text += f"Всего рефералов: {len(referrers_list)}\n"
    text += "Нажмите на ID реферала для деталей"
    
    # Build keyboard
    keyboard = []
    for ref in referrers_list[:10]:
        keyboard.append([
            InlineKeyboardButton(text=f"👤 {ref['user_id']} ({ref['total_referrals']} рефер.)", callback_data=f"admin_referral_details:{ref['user_id']}")
        ])
    keyboard.append([InlineKeyboardButton(text="Назад", callback_data="admin_menu")])
    
    await callback.message.edit_text(
        text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard),
        parse_mode="HTML"
    )


@router.callback_query(F.data.startswith("admin_referral_details:"))
async def cb_referral_details(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    
    from datetime import datetime
    from database import get_referral_stats_detailed
    
    referrer_id = int(callback.data.split(":")[1])
    
    # Get detailed stats for this referrer
    referral_stats = await get_referral_stats_detailed(referrer_id)
    
    if not referral_stats:
        await callback.message.edit_text(
            f"<b>Реферал {referrer_id}</b>\n\n"
            "Нет данных о рефералах.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Назад", callback_data="admin_referrals")
            ]]),
            parse_mode="HTML"
        )
        return
    
    text = f"<b>👤 Реферал {referrer_id}</b>\n\n"
    text += f"<b>Привлечено: {len(referral_stats)}</b>\n\n"
    
    for i, stat in enumerate(referral_stats, 1):
        date_str = datetime.fromtimestamp(stat["referral_date"]).strftime("%d.%m.%Y %H:%M")
        source = stat["source"] or "telegram"
        
        if stat["bonus_amount"]:
            bonus_date = datetime.fromtimestamp(stat["bonus_date"]).strftime("%d.%m.%Y") if stat["bonus_date"] else "-"
            payment_date = datetime.fromtimestamp(stat["payment_date"]).strftime("%d.%m.%Y") if stat["payment_date"] else "-"
            status_emoji = "✅" if stat["payment_status"] == "paid" else "⏳"
            status_text = "Выплачено" if stat["payment_status"] == "paid" else "Ожидает"
            
            text += (
                f"<b>{i}. Пользователь {stat['referred_id']}</b>\n"
                f"   📅 Дата: {date_str}\n"
                f"   📍 Источник: {source}\n"
                f"   💰 Бонус: {stat['bonus_amount']}₽ ({bonus_date})\n"
                f"   {status_emoji} Статус: {status_text}\n"
                f"   💳 Оплата: {stat['payment_amount']}₽ ({payment_date})\n\n"
            )
        else:
            text += (
                f"<b>{i}. Пользователь {stat['referred_id']}</b>\n"
                f"   📅 Дата: {date_str}\n"
                f"   📍 Источник: {source}\n"
                f"   ❌ Бонус не начислен (нет оплаты)\n\n"
            )
    
    await callback.message.edit_text(
        text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Назад", callback_data="admin_referrals")
        ]]),
        parse_mode="HTML"
    )


# ── Expired keys cleanup ─────────────────────────────────────────────────────

@router.callback_query(F.data == "admin_cleanup")
async def cb_cleanup(callback: CallbackQuery, bot: Bot):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    
    from database import cleanup_expired_keys_report
    import time
    
    # Get cleanup statistics
    stats = await cleanup_expired_keys_report()
    
    text = (
        f"🧹 <b>Очистка истёкших ключей</b>\n\n"
        f"📊 <b>Статистика:</b>\n"
        f"• Удалено ключей: {stats.get('removed_count', 0)}\n\n"
        f"⚠️ Очистка удалит истёкшие клиенты из панели 3x-ui.\n"
        f"Ключи в базе данных останутся для истории.\n\n"
        f"Выполнить очистку?"
    )
    
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🧹 Очистить", callback_data="admin_cleanup_do"),
            InlineKeyboardButton(text="🔄 Обновить", callback_data="admin_cleanup")
        ],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="admin_menu")]
    ])
    
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data == "admin_cleanup_do")
async def cb_cleanup_do(callback: CallbackQuery, bot: Bot):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    
    from database import get_expired_keys, mark_keys_cleaned
    from xui_client import delete_xui_user
    import time
    
    # Get expired keys that can be cleaned
    expired_keys = await get_expired_keys()
    
    if not expired_keys:
        await callback.message.edit_text(
            "✅ <b>Очистка завершена</b>\n\n"
            "Нет истёкших ключей для очистки.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="◀️ Назад", callback_data="admin_menu")
            ]])
        )
        return
    
    # A user may have several DB key records backed by one shared 3x-ui
    # client. Never remove that client while any other key for this user is active.
    cleaned_count = 0
    preserved_count = 0
    failed_count = 0
    cleaned_key_ids = []
    now = int(time.time())
    from database import get_user_keys

    server_result_by_user = {}
    for key in expired_keys:
        user_id = key["user_id"]
        try:
            all_user_keys = await get_user_keys(user_id)
            has_active_other_key = any(
                item.get("id") != key["id"] and int(item.get("expiry") or 0) > now
                for item in all_user_keys
            )
            if has_active_other_key:
                cleaned_key_ids.append(key["id"])
                preserved_count += 1
                continue

            if user_id not in server_result_by_user:
                server_result_by_user[user_id] = await delete_xui_user(user_id)
                if server_result_by_user[user_id]:
                    cleaned_count += 1
            success = server_result_by_user[user_id]
            if success:
                cleaned_key_ids.append(key["id"])
            else:
                failed_count += 1
                logger.warning("Failed to delete expired user %d from 3x-ui", user_id)
        except Exception as e:
            failed_count += 1
            logger.error("Error cleaning expired key %s for user %d: %s", key.get("id"), user_id, e)

    # Mark only records that were safely handled.
    if cleaned_key_ids:
        db_marked = await mark_keys_cleaned(cleaned_key_ids)
        logger.info("Marked %d expired key records as cleaned", db_marked)
    
    # Send results
    text = (
        f"🧹 <b>Очистка завершена</b>\n\n"
        f"📊 <b>Результаты:</b>\n"
        f"• Найдено истёкших ключей: {len(expired_keys)}\n"
        f"• Удалено из 3x-ui: {cleaned_count}\n"
        f"• Сохранено из-за активных ключей: {preserved_count}\n"
        f"• Ошибок при удалении: {failed_count}\n"
        f"• Помечено в БД: {len(cleaned_key_ids)}\n\n"
    )
    
    if failed_count > 0:
        text += "⚠️ Некоторые ключи не удалось удалить. Проверьте логи.\n\n"
    
    text += "Истёкшие записи обработаны; клиенты с активными ключами сохранены в 3x-ui.\n"
    text += "История ключей сохранена в базе данных."
    
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🔄 Обновить", callback_data="admin_cleanup"),
            InlineKeyboardButton(text="📊 Статистика", callback_data="admin_stats")
        ],
        [InlineKeyboardButton(text="◀️ Главное меню", callback_data="admin_menu")]
    ])


# ── System status ────────────────────────────────────────────────────────────

@router.callback_query(F.data == "admin_system")
async def cb_system_status(callback: CallbackQuery, bot: Bot):
    """Show system status and health check."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    
    import os
    import time
    import sqlite3
    from config import DB_FILE, XUI_URL, XUI_USERNAME
    from release_info import release_identity
    from cache import get_cache_stats
    
    # Database stats
    db_size = 0
    try:
        db_size = os.path.getsize(DB_FILE) / (1024 * 1024)  # MB
    except:
        pass
    
    # Connection test to 3x-ui
    xui_status = "❌ Не подключен"
    try:
        from xui_client import test_xui_connection
        connected, _ = await test_xui_connection()
        xui_status = "✅ Подключен" if connected else "❌ Не подключен"
    except:
        pass
    
    # Get cache stats
    cache_stats = get_cache_stats()
    
    # Get user counts
    total_users = await get_users_count()
    from async_utils import perf_metrics
    perf = perf_metrics.snapshot()
    perf_lines = []
    for name in ("telegram_update", "xui_api_call", "yookassa_create_payment", "yookassa_recurrent_charge", "yookassa_payment_poll", "cryptobot_create_payment", "notification_queue_wait", "expiry_notification_dispatch"):
        metric = perf.get(name)
        if metric:
            perf_lines.append(
                f"  {escape(name)}: ср. {metric['avg_ms']} мс / p95 {metric['p95_ms']} мс; ошибок {metric['errors']} из {metric['calls']}"
            )
    perf_text = "\n".join(perf_lines) or "  Пока нет измерений"
    history = await get_performance_summary(24)
    history_lines = [
        f"  {escape(item['metric'])}: {item['calls']} выз.; ошибок {item['errors']}; p95 до {item['p95_ms']} мс"
        for item in history
    ]
    history_text = "\n".join(history_lines) or "  История появится после первой минуты работы"
    
    release = release_identity()
    text = (
        f"⚙️ <b>Состояние системы ByMeVPN</b>\n\n"
        f"📦 <b>Релиз:</b> <code>{escape(release['sha'])}</code>\n"
        f"  Сборка: {escape(release['built_at'])}\n"
        f"  Образ: <code>{escape(release['image_digest'])}</code>\n\n"
        f"📊 <b>База данных:</b>\n"
        f"  Размер: {db_size:.2f} MB\n"
        f"  Пользователей: {total_users}\n\n"
        f"🔌 <b>3x-ui панель:</b>\n"
        f"  Статус: {xui_status}\n"
        f"  Хост: <code>{XUI_URL}</code>\n"
        f"  Логин: <code>{XUI_USERNAME}</code>\n\n"
        f"💾 <b>Кэш:</b>\n"
        f"  Размер: {cache_stats.get('size', 0)} записей\n"
        f"  Попаданий: {cache_stats.get('hits', 0)}\n"
        f"  Промахов: {cache_stats.get('misses', 0)}\n\n"
        f"⏱ <b>Сейчас, с момента запуска</b>\n{perf_text}\n\n"
        f"🕒 <b>Сводка за 24 часа</b>\n{history_text}\n\n"
        f"🤖 <b>Бот:</b>\n"
        f"  ID: <code>{callback.bot.id}</code>\n"
        f"  Username: @{callback.bot._me.username if callback.bot._me else 'N/A'}\n"
    )
    
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Проверить 3x-ui", callback_data="admin_check_xui")],
        [InlineKeyboardButton(text="💳 Проверить YooKassa", callback_data="admin_check_yookassa")],
        [InlineKeyboardButton(text="🗑 Очистить кэш", callback_data="admin_clear_cache")],
        [InlineKeyboardButton(text="⚙️ Тарифы и параметры", callback_data="admin_settings")],
        [InlineKeyboardButton(text="◀️ Главное меню", callback_data="admin_menu")]
    ])
    
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data == "admin_check_yookassa")
async def cb_check_yookassa(callback: CallbackQuery):
    """Run a read-only authenticated connectivity check; never creates a charge."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    from config import YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY
    if not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY:
        await callback.message.answer("❌ Реквизиты YooKassa не настроены.")
        return
    import base64
    import httpx
    from yookassa_http import yookassa_client
    auth = base64.b64encode(f"{YOOKASSA_SHOP_ID}:{YOOKASSA_SECRET_KEY}".encode()).decode()
    try:
        async with yookassa_client(timeout=10) as client:
            response = await client.get(
                "https://api.yookassa.ru/v3/payments?limit=1",
                headers={"Authorization": f"Basic {auth}"},
            )
            response.raise_for_status()
        await callback.message.answer("✅ YooKassa API отвечает; проверка прошла без создания платежа.")
    except httpx.HTTPStatusError as error:
        await callback.message.answer(
            f"⚠️ YooKassa доступна по сети, но вернула HTTP {error.response.status_code}. Платёж не создавался."
        )
    except Exception as error:
        logger.warning("YooKassa read-only admin check failed (%s)", type(error).__name__)
        await callback.message.answer(
            f"❌ Проверить YooKassa не удалось ({type(error).__name__}). Платёж не создавался."
        )


@router.callback_query(F.data == "admin_check_xui")
async def cb_check_xui(callback: CallbackQuery):
    """Test connection to 3x-ui panel."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)

    try:
        from xui_client import test_xui_connection
        connected, _ = await test_xui_connection()
        if connected:
            await callback.answer("✅ Подключение к 3x-ui успешно!", show_alert=True)
        else:
            await callback.answer("❌ Ошибка подключения к 3x-ui", show_alert=True)
    except Exception as e:
        await callback.answer(f"❌ Ошибка подключения: {str(e)[:100]}", show_alert=True)


@router.callback_query(F.data == "admin_clear_cache")
async def cb_clear_cache(callback: CallbackQuery):
    """Clear application cache."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    
    from cache import clear_cache
    clear_cache()
    
    await callback.answer("✅ Кэш очищен!", show_alert=True)
    await cb_system_status(callback, callback.bot)


# ── Key Detail View ─────────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("admin_key_detail:"))
async def cb_key_detail(callback: CallbackQuery):
    """Show detailed key information with quick actions."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    
    try:
        parts = callback.data.split(":")
        if len(parts) != 3 or not all(part.isdecimal() for part in parts[1:]):
            raise ValueError("invalid key detail callback")
        key_id = int(parts[1])
        user_id = int(parts[2])
    except (TypeError, ValueError):
        await safe_answer(callback, "Некорректная ссылка на ключ.", alert=True)
        return
    
    from database import get_key_by_id
    key = await get_key_by_id(key_id)
    
    if not key or int(key.get("user_id") or 0) != user_id:
        await safe_answer(callback, "Ключ не найден у этого пользователя.", alert=True)
        return
    await safe_answer(callback)
    
    import time
    now = int(time.time())
    expiry = key.get("expiry", 0)
    days_left = max(0, (expiry - now) // 86400) if expiry > now else 0
    is_active = expiry > now
    status = "🟢 Активен" if is_active else "🔴 Истёк"

    traffic_text = "недоступен"
    try:
        from xui_client import format_traffic, get_xui_user
        panel_usage = await asyncio.wait_for(get_xui_user(int(key.get("user_id") or user_id)), timeout=1.5)
        if panel_usage is not None:
            traffic_text = format_traffic(int(panel_usage.get("used_traffic") or 0))
    except Exception as exc:
        logger.info("Admin traffic lookup unavailable for key %s (%s)", key_id, type(exc).__name__)

    # Get subscription URL from existing key
    subscription_url = key.get("key", "")

    text = (
        f"🔑 <b>Ключ #{key_id}</b>\n"
        f"━━━━━━━━━━━━━━━\n\n"
        f"📛 <b>Название:</b> <code>{key.get('remark', 'N/A')}</code>\n"
        f"📊 <b>Статус:</b> {status}\n"
        f"⏱ <b>Осталось:</b> {days_left} дней\n"
        f"📅 <b>Истекает:</b> {fmt_date(expiry)[:16]}\n"
        f"👤 <b>Пользователь:</b> <code>{key.get('user_id')}</code>\n"
        f"🌐 <b>Устройств:</b> {key.get('limit_ip', 1)}\n"
        f"📊 <b>Использовано трафика:</b> {traffic_text}\n\n"
        f"🔑 <b>Подписка:</b>\n<code>{subscription_url}</code>\n\n"
    )
    
    await callback.message.edit_text(
        text, parse_mode="HTML",
        reply_markup=_key_detail_kb(key_id, user_id, is_active)
    )


@router.callback_query(F.data.startswith("admin_key_devices:"))
async def cb_admin_key_devices(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    try:
        _, raw_key_id, raw_user_id = callback.data.split(":", 2)
        key_id, user_id = int(raw_key_id), int(raw_user_id)
    except (ValueError, TypeError):
        await safe_answer(callback, "Некорректный ключ.", alert=True); return
    from database import get_key_by_id
    key = await get_key_by_id(key_id)
    if not key or int(key.get("user_id") or 0) != user_id:
        await safe_answer(callback, "Ключ не найден у этого пользователя.", alert=True); return
    await safe_answer(callback)
    current = int(key.get("limit_ip") or 2)
    buttons = [InlineKeyboardButton(
        text=("✓ " if devices == current else "") + f"До {devices} устройств",
        callback_data=f"admin_key_device_set:{key_id}:{user_id}:{devices}",
    ) for devices in VALID_DEVICE_LIMITS]
    await callback.message.edit_text(
        f"<b>Лимит устройств · ключ #{key_id}</b>\n\nТекущий лимит: до {current}. Выберите новый:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            buttons,
            [InlineKeyboardButton(text="← К ключу", callback_data=f"admin_key_detail:{key_id}:{user_id}")],
        ]),
    )


@router.callback_query(F.data.startswith("admin_key_device_set:"))
async def cb_admin_key_device_set(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    try:
        _, raw_key_id, raw_user_id, raw_limit = callback.data.split(":", 3)
        key_id, user_id, limit_ip = int(raw_key_id), int(raw_user_id), int(raw_limit)
    except (ValueError, TypeError):
        await safe_answer(callback, "Некорректный выбор.", alert=True); return
    if limit_ip not in VALID_DEVICE_LIMITS:
        await safe_answer(callback, "Такой лимит не поддерживается.", alert=True); return
    from database import get_key_by_id, set_key_device_limit
    key = await get_key_by_id(key_id)
    if not key or int(key.get("user_id") or 0) != user_id:
        await safe_answer(callback, "Ключ не найден у этого пользователя.", alert=True); return
    from xui_client import set_xui_client_limits
    try:
        panel_ok = await asyncio.wait_for(set_xui_client_limits(user_id, limit_ip=limit_ip), timeout=6)
    except Exception as exc:
        logger.warning("Admin device limit update failed for key %s (%s)", key_id, type(exc).__name__)
        panel_ok = False
    if not panel_ok:
        await safe_answer(callback, "Панель не подтвердила итог. Сверьте лимит перед повторной попыткой.", alert=True)
        return
    if not await set_key_device_limit(key_id, user_id, limit_ip):
        await safe_answer(callback, "Панель изменила лимит, но запись не обновилась. Нужна сверка ключа.", alert=True)
        return
    await safe_answer(callback, f"Лимит изменён: до {limit_ip} устройств.")
    await callback.message.edit_text(
        f"✅ Для ключа #{key_id} установлен лимит до {limit_ip} устройств.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Открыть ключ", callback_data=f"admin_key_detail:{key_id}:{user_id}")
        ]]),
    )


# ── Quick Add Days ────────────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("admin_key_add_days:"))
async def cb_key_add_days(callback: CallbackQuery):
    """Quickly add days to existing key expiry."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    
    try:
        parts = callback.data.split(":")
        if len(parts) != 4 or not all(part.isdecimal() for part in parts[1:]):
            raise ValueError("invalid key extension callback")
        key_id, user_id, days_to_add = map(int, parts[1:])
    except (TypeError, ValueError):
        await safe_answer(callback, "Некорректная ссылка на продление.", alert=True)
        return
    if days_to_add not in {7, 30, 90}:
        await safe_answer(callback, "Недопустимый срок продления.", alert=True)
        return
    
    from database import get_key_by_id, extend_key
    key = await get_key_by_id(key_id)
    
    if not key or int(key.get("user_id") or 0) != user_id:
        await safe_answer(callback, "Ключ не найден у этого пользователя.", alert=True)
        return
    await safe_answer(callback)
    
    # Extend the key
    success = await extend_key(key_id, days_to_add)
    
    if success:
        # Calculate new expiry for display
        import time
        new_expiry = key["expiry"] + days_to_add * 86400
        new_days_left = max(0, (new_expiry - int(time.time())) // 86400)
        
        await callback.message.edit_text(
            f"✅ <b>Ключ #{key_id} продлён!</b>\n\n"
            f"📛 <b>Название:</b> <code>{key.get('remark', 'N/A')}</code>\n"
            f"➕ <b>Добавлено:</b> +{days_to_add} дней\n"
            f"📅 <b>Новый срок:</b> до {fmt_date(new_expiry)[:10]}\n"
            f"⏱ <b>Осталось:</b> {new_days_left} дней\n\n"
            f"Ключ работает, название сервера не изменилось!",
            parse_mode="HTML",
            reply_markup=_key_detail_kb(key_id, user_id, new_expiry > int(time.time()))
        )
    else:
        await callback.answer("❌ Ошибка при продлении ключа!", show_alert=True)


# ── Rename Key ─────────────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("admin_rename_key:"))
async def cb_rename_key(callback: CallbackQuery, state: FSMContext):
    """Start renaming a key - ask for new name."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    
    key_id = int(callback.data.split(":")[1])
    await state.set_state(AdminFlow.edit_key_name)
    await state.update_data(edit_key_id=key_id)
    
    await callback.message.edit_text(
        f"🏷️ <b>Переименование ключа #{key_id}</b>\n\n"
        "Введите новое название для ключа:\n"
        "• Будет добавлено 🇺🇸 автоматически\n"
        "• Например: <code>Мой VPN</code> станет <code>🇺🇸 Мой VPN</code>\n\n"
        "Или отправьте <code>-</code> для автоматического имени",
        parse_mode="HTML", reply_markup=_back_kb()
    )


@router.message(StateFilter(AdminFlow.edit_key_name))
async def receive_key_name(message: Message, state: FSMContext):
    """Receive new key name and update in database and 3x-UI."""
    if not _is_admin(message.from_user.id):
        return
    
    data = await state.get_data()
    key_id = data.get("edit_key_id")
    
    if not key_id:
        await message.answer("❌ Ошибка сессии. Начните заново.")
        await state.clear()
        return
    
    # Get new name and ensure USA emoji
    new_name = message.text.strip()
    if new_name == "-":
        new_name = f"USA Ключ #{key_id}"
    elif not new_name.startswith("🇺🇸"):
        new_name = f"🇺🇸 {new_name}"
    
    # Update in database
    success_db = await update_key_remark(key_id, new_name)
    
    # Update in 3x-UI panel
    from database import get_key_by_id
    key = await get_key_by_id(key_id)
    # 3x-ui: skip panel update of client name

    await state.clear()

    if success_db:
        await message.answer(
            f"✅ <b>Ключ переименован!</b>\n\n"
            f"📛 Новое название: <code>{new_name}</code>\n"
            f"🗄️ База данных: обновлена\n\n"
            f"Ключ работает с новым названием!",
            parse_mode="HTML", reply_markup=_back_kb()
        )
    else:
        await message.answer(
            "❌ Не удалось переименовать ключ. Попробуйте позже.",
            reply_markup=_back_kb()
        )


# ── Grant Key to User ─────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("admin_grant_key:"))
async def cb_grant_key(callback: CallbackQuery, state: FSMContext):
    """Start granting a key to specific user."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    
    user_id = int(callback.data.split(":")[1])
    await state.clear()
    await state.set_state(AdminFlow.grant_key_days)
    await state.update_data(grant_key_user_id=user_id)
    
    await callback.message.edit_text(
        f"🆕 <b>Выдача ключа пользователю {user_id}</b>\n\n"
        "Введите количество дней для ключа:\n"
        "• Например: <code>30</code> — ключ на 30 дней\n"
        "• Например: <code>365</code> — ключ на год\n\n"
        f"Ключ будет создан автоматически с названием 🇺🇸 Admin-Key-{user_id}",
        parse_mode="HTML", reply_markup=_grant_cancel_kb(user_id)
    )


@router.message(StateFilter(AdminFlow.grant_key_days))
async def receive_grant_key_days(message: Message, bot: Bot, state: FSMContext):
    """Receive duration, then let the admin choose the device limit."""
    if not _is_admin(message.from_user.id):
        return
    
    try:
        days = int(message.text.strip())
        if days < 1 or days > MAX_GRANT_DAYS:
            raise ValueError
    except ValueError:
        await message.answer(f"❌ Введите число дней от 1 до {MAX_GRANT_DAYS}."); return

    data = await state.get_data()
    uid = data.get("grant_key_user_id")
    
    if not uid:
        await message.answer("❌ Ошибка сессии. Начните заново."); return

    await state.update_data(grant_key_days_value=days)
    await state.set_state(AdminFlow.grant_key_devices)
    await message.answer(
        f"Выберите лимит устройств для ключа пользователя <code>{uid}</code> "
        f"на {days} дней:",
        parse_mode="HTML",
        reply_markup=_grant_device_limit_kb("grant_key", uid),
    )


@router.callback_query(F.data.startswith("admin_grant_key_devices:"))
async def cb_grant_key_devices(callback: CallbackQuery, bot: Bot, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    try:
        _, raw_uid, raw_devices = callback.data.split(":", 2)
        uid, devices = int(raw_uid), int(raw_devices)
    except (ValueError, TypeError):
        await safe_answer(callback, "Некорректный выбор.", alert=True); return

    data = await state.get_data()
    days = int(data.get("grant_key_days_value") or 0)
    if (
        await state.get_state() != AdminFlow.grant_key_devices.state
        or int(data.get("grant_key_user_id") or 0) != uid
        or devices not in VALID_DEVICE_LIMITS
        or not 1 <= days <= MAX_GRANT_DAYS
    ):
        await safe_answer(callback, "Сессия выдачи истекла. Начните выдачу заново.", alert=True)
        return

    # Clear before external calls so a repeated button tap cannot create duplicate keys.
    await state.clear()
    await safe_answer(callback)
    await callback.message.edit_text("⏳ Выдаю ключ…")

    from subscription import deliver_key
    config_name = f"🇺🇸 Admin-Key-{uid}"
    success = await deliver_key(
        bot=bot,
        user_id=uid,
        chat_id=uid,
        config_name=config_name,
        days=days,
        limit_ip=devices,
        is_paid=False,
        amount=0,
        currency="RUB",
        method="admin_grant",
        payload=f"admin_grant_{uid}_{days}",
        extend_existing=False,  # Always create new key for admin grants
    )
    
    if success:
        await callback.message.answer(
            f"✅ <b>Ключ выдан!</b>\n\n"
            f"👤 Пользователь: <code>{uid}</code>\n"
            f"📅 Срок: {days} дней\n"
            f"📱 Устройств: до {devices}\n"
            f"🏷️ Название: <b>{config_name}</b>\n\n"
            f"Ключ отправлен пользователю в личные сообщения!",
            parse_mode="HTML", reply_markup=_back_kb()
        )
    else:
        await callback.message.answer(
            f"❌ Не удалось выдать ключ пользователю <code>{uid}</code>.\n"
            "Проверьте подключение к 3x-ui в логах.",
            parse_mode="HTML", reply_markup=_back_kb()
        )


# ── Export Keys CSV ─────────────────────────────────────────────────────────

@router.callback_query(F.data == "admin_export_keys_csv")
async def cb_export_keys_csv(callback: CallbackQuery, bot: Bot):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)
    await callback.message.edit_text("⏳ Генерирую CSV со всеми ключами...", reply_markup=_back_kb())
    
    from database import get_all_keys_csv
    csv_text = await get_all_keys_csv()
    date_str = datetime.now().strftime("%Y%m%d_%H%M")
    filename = f"bymevpn_keys_{date_str}.csv"
    file_bytes = csv_text.encode("utf-8")
    await bot.send_document(
        chat_id=callback.from_user.id,
        document=BufferedInputFile(file_bytes, filename=filename),
        caption=f"🗝 Экспорт ключей ByMeVPN\n{datetime.now().strftime('%d.%m.%Y %H:%M')}",
    )
    await callback.message.edit_text(
        "✅ CSV с ключами отправлен выше.", reply_markup=_back_kb()
    )


# ── Promo Codes ─────────────────────────────────────────────────────────────

@router.callback_query(F.data == "admin_promo_codes")
async def cb_promo_codes(callback: CallbackQuery):
    """Show promo codes management."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)

    promo_codes = await get_all_promo_codes()

    text = "🎁 <b>Управление промокодами</b>\n\n"

    kb_rows = []

    if promo_codes:
        text += "<b>Промокоды:</b>\n"
        for p in promo_codes[:10]:
            status = "✅" if p["is_active"] else "❌"
            expiry_str = fmt_date(p["expires_at"])[:10]
            uses = f"{p['uses_count']}/{p['max_uses']}" if p['max_uses'] < 999999 else f"{p['uses_count']}/∞"

            if p["promo_type"] == "percent":
                value_text = f"{p['discount_value']}%"
            elif p["promo_type"] == "fixed_rub":
                value_text = f"{p['discount_value']} ₽"
            elif p["promo_type"] == "free_days":
                value_text = f"+{p['discount_value']} дней"
            else:
                value_text = str(p['discount_value'])

            tariff_text = f" (Тариф: {p['tariff_binding']} мес.)" if p['tariff_binding'] else ""

            text += f"{status} <code>{p['code']}</code> — {value_text}{tariff_text} (исп. {uses}) до {expiry_str}\n"
            kb_rows.append([InlineKeyboardButton(text=f"{p['code']}", callback_data=f"admin_promo_manage:{p['code']}")])
    else:
        text += "📭 Промокодов пока нет.\n\n"
        text += "➕ Создайте первый промокод для привлечения новых пользователей!"

    kb_rows.append([InlineKeyboardButton(text="➕ Создать промокод", callback_data="admin_promo_create")])
    kb_rows.append([InlineKeyboardButton(text="🔄 Обновить", callback_data="admin_promo_codes")])
    kb_rows.append([InlineKeyboardButton(text="◀️ Главное меню", callback_data="admin_menu")])

    kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)

    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)


# ── Promo Code Management (Individual) ─────────────────────────────────────

@router.callback_query(F.data.startswith("admin_promo_manage:"))
async def cb_promo_manage(callback: CallbackQuery):
    """Show individual promo code management options."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)

    code = callback.data.split(":")[1]
    promo = await validate_promo_code(code)

    if not promo:
        await callback.message.edit_text("❌ Промокод не найден.", reply_markup=_back_kb())
        return

    status = "✅ Активен" if promo["is_active"] else "❌ Неактивен"
    expiry_str = fmt_date(promo["expires_at"])[:10]
    uses = f"{promo['uses_count']}/{promo['max_uses']}" if promo['max_uses'] < 999999 else f"{promo['uses_count']}/∞"

    if promo["promo_type"] == "percent":
        value_text = f"{promo['discount_value']}%"
    elif promo["promo_type"] == "fixed_rub":
        value_text = f"{promo['discount_value']} ₽"
    elif promo["promo_type"] == "free_days":
        value_text = f"+{promo['discount_value']} дней"
    else:
        value_text = str(promo['discount_value'])

    tariff_text = f" (Тариф: {promo['tariff_binding']} мес.)" if promo['tariff_binding'] else ""

    text = (
        f"🎁 <b>Промокод: {code}</b>\n\n"
        f"Статус: {status}\n"
        f"Тип: {value_text}{tariff_text}\n"
        f"Использований: {uses}\n"
        f"Истекает: {expiry_str}\n\n"
        f"<b>Действия:</b>"
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🗑 Удалить", callback_data=f"admin_promo_delete:{code}")],
        [InlineKeyboardButton(text="⏳ Продлить на 30 дней", callback_data=f"admin_promo_extend:{code}:30")],
        [InlineKeyboardButton(text="⏳ Продлить на 90 дней", callback_data=f"admin_promo_extend:{code}:90")],
        [InlineKeyboardButton(text="🔄 Изменить лимит", callback_data=f"admin_promo_edit_uses:{code}")],
        [InlineKeyboardButton(text="🔛 Активировать" if not promo["is_active"] else "🔴 Деактивировать",
                             callback_data=f"admin_promo_toggle:{code}")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="admin_promo_codes")]
    ])

    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data.startswith("admin_promo_delete:"))
async def cb_promo_delete_prompt(callback: CallbackQuery):
    """Ask for confirmation before deleting a promo code."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)

    code = callback.data.split(":", 1)[1]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Да, удалить промокод", callback_data=f"admin_promo_delete_confirm:{code}")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data=f"admin_promo_manage:{code}")],
    ])
    await callback.message.edit_text(
        f"Удалить промокод <code>{code}</code>?\n\nДействие необратимо. Уже выданные скидки сохранятся у пользователей.",
        parse_mode="HTML", reply_markup=kb,
    )


@router.callback_query(F.data.startswith("admin_promo_delete_confirm:"))
async def cb_promo_delete(callback: CallbackQuery):
    """Delete promo code after explicit confirmation."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)

    code = callback.data.split(":", 1)[1]
    success = await delete_promo_code(code)

    if success:
        await log_admin_action(
            admin_id=callback.from_user.id,
            action_type="delete_promo_code",
            action_details=f"Deleted promo code {code}"
        )
        await callback.message.edit_text(f"✅ Промокод <code>{code}</code> удалён.", reply_markup=_back_kb())
    else:
        await callback.message.edit_text("❌ Ошибка удаления промокода.", reply_markup=_back_kb())


@router.callback_query(F.data.startswith("admin_promo_extend:"))
async def cb_promo_extend(callback: CallbackQuery):
    """Extend promo code validity."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)

    parts = callback.data.split(":")
    code = parts[1]
    days = int(parts[2])

    success = await extend_promo_code(code, days)

    if success:
        await log_admin_action(
            admin_id=callback.from_user.id,
            action_type="extend_promo_code",
            action_details=f"Extended promo code {code} by {days} days"
        )
        await callback.message.edit_text(f"✅ Промокод <code>{code}</code> продлён на {days} дней.", reply_markup=_back_kb())
    else:
        await callback.message.edit_text("❌ Ошибка продления промокода.", reply_markup=_back_kb())


@router.callback_query(F.data.startswith("admin_promo_edit_uses:"))
async def cb_promo_edit_uses(callback: CallbackQuery, state: FSMContext):
    """Start editing promo code max uses."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)

    code = callback.data.split(":")[1]
    await state.update_data(promo_edit_code=code)
    await state.set_state(AdminFlow.promo_edit_uses)
    await callback.message.edit_text(
        f"🎁 <b>Изменение лимита для {code}</b>\n\nВведите новый лимит использований (или 999999 для безлимита):",
        reply_markup=_back_kb()
    )


@router.message(AdminFlow.promo_edit_uses)
async def msg_promo_edit_uses(message: Message, state: FSMContext):
    """Handle promo code max uses edit."""
    if not _is_admin(message.from_user.id):
        return

    try:
        new_max = int(message.text.strip())
        if new_max < 1:
            await message.answer("❌ Минимальное значение: 1.")
            return

        data = await state.get_data()
        code = data["promo_edit_code"]

        success = await update_promo_max_uses(code, new_max)

        if success:
            await log_admin_action(
                admin_id=message.from_user.id,
                action_type="update_promo_uses",
                action_details=f"Updated promo code {code} max uses to {new_max}"
            )
            await message.answer(f"✅ Лимит промокода <code>{code}</code> изменён на {new_max}.", reply_markup=_main_kb())
        else:
            await message.answer("❌ Ошибка изменения лимита.", reply_markup=_back_kb())

        await state.clear()
    except ValueError:
        await message.answer("❌ Введите число.")


@router.callback_query(F.data.startswith("admin_promo_toggle:"))
async def cb_promo_toggle(callback: CallbackQuery):
    """Toggle promo code active status."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True); return
    await safe_answer(callback)

    code = callback.data.split(":")[1]
    promo = await validate_promo_code(code)

    if not promo:
        await callback.message.edit_text("❌ Промокод не найден.", reply_markup=_back_kb())
        return

    new_status = not promo["is_active"]
    success = await toggle_promo_active(code, new_status)

    if success:
        await log_admin_action(
            admin_id=callback.from_user.id,
            action_type="toggle_promo_active",
            action_details=f"{'Activated' if new_status else 'Deactivated'} promo code {code}"
        )
        status_text = "активирован" if new_status else "деактивирован"
        await callback.message.edit_text(f"✅ Промокод <code>{code}</code> {status_text}.", reply_markup=_back_kb())
    else:
        await callback.message.edit_text("❌ Ошибка изменения статуса.", reply_markup=_back_kb())


# ── Create Promo Code ────────────────────────────────────────────────────────

@router.callback_query(F.data == "admin_promo_create")
async def cb_promo_create(callback: CallbackQuery, state: FSMContext):
    """Start promo code creation flow."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return

    await safe_answer(callback)
    await state.set_state(AdminFlow.promo_code)
    await callback.message.edit_text(
        "🎁 <b>Создание промокода</b>\n\nВведите код промокода (минимум 4 символа, только буквы и цифры):",
        reply_markup=_back_kb()
    )


@router.message(AdminFlow.promo_code)
async def receive_promo_code(message: Message, state: FSMContext):
    """Receive promo code string."""
    if not _is_admin(message.from_user.id):
        return

    code = message.text.strip().upper() if message.text else ""
    if len(code) < 4:
        await message.answer("❌ Код должен быть минимум 4 символа.")
        return
    if not code.isalnum():
        await message.answer("❌ Код должен содержать только буквы и цифры.")
        return

    existing = await validate_promo_code(code)
    if existing:
        await message.answer("❌ Такой промокод уже существует.")
        await state.clear()
        return

    await state.update_data(promo_code=code)
    await state.set_state(AdminFlow.promo_type)
    await message.answer(
        f"Код: <code>{code}</code>\n\nВыберите тип промокода:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Процент (%)", callback_data="promo_type_percent")],
            [InlineKeyboardButton(text="Фиксированная сумма (₽)", callback_data="promo_type_fixed")],
            [InlineKeyboardButton(text="Бонусные дни", callback_data="promo_type_days")],
            [InlineKeyboardButton(text="🔙 Отмена", callback_data="admin_menu")]
        ])
    )


@router.callback_query(F.data.startswith("promo_type_"))
async def cb_promo_type(callback: CallbackQuery, state: FSMContext):
    """Handle promo type selection."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return

    promo_type = callback.data.split("_")[2]
    await state.update_data(promo_type=promo_type)
    await state.set_state(AdminFlow.promo_value)

    if promo_type == "percent":
        prompt = "Введите процент скидки (например: 10 для 10%):"
    elif promo_type == "fixed":
        prompt = "Введите сумму скидки в рублях (например: 50):"
    else:  # days
        prompt = "Введите количество бонусных дней (например: 7):"

    await callback.message.edit_text(prompt, reply_markup=_back_kb())


@router.message(AdminFlow.promo_value)
async def receive_promo_value(message: Message, state: FSMContext):
    """Receive discount value."""
    if not _is_admin(message.from_user.id):
        return

    try:
        value = float(message.text.strip())
        data = await state.get_data()
        promo_type = data["promo_type"]

        if not math.isfinite(value):
            await message.answer("❌ Введите конечное число.")
            return
        if promo_type in ("fixed", "days") and not value.is_integer():
            await message.answer("❌ Введите целое число рублей или дней.")
            return

        if promo_type == "percent" and (value < 1 or value > 100):
            await message.answer("❌ Процент должен быть от 1 до 100.")
            return
        if promo_type == "fixed" and (value < 1 or value > 10000):
            await message.answer("❌ Сумма должна быть от 1 до 10000 ₽.")
            return
        if promo_type == "days" and (value < 1 or value > 365):
            await message.answer("❌ Количество дней должно быть от 1 до 365.")
            return

        await state.update_data(discount_value=int(value) if promo_type in ("fixed", "days") else value)
        await state.set_state(AdminFlow.promo_uses)
        await message.answer(
            "Введите максимальное количество использований (например: 100 или 999999 для безлимита):",
            reply_markup=_back_kb()
        )
    except ValueError:
        await message.answer("❌ Введите число.")


@router.message(AdminFlow.promo_uses)
async def receive_promo_uses(message: Message, state: FSMContext):
    """Receive max uses count."""
    if not _is_admin(message.from_user.id):
        return

    try:
        max_uses = int(message.text.strip())
        if max_uses < 1:
            await message.answer("❌ Минимальное значение: 1.")
            return

        await state.update_data(max_uses=max_uses)
        await state.set_state(AdminFlow.promo_days)
        await message.answer(
            "Введите срок действия в днях (например: 30):",
            reply_markup=_back_kb()
        )
    except ValueError:
        await message.answer("❌ Введите число.")


@router.message(AdminFlow.promo_days)
async def receive_promo_days(message: Message, state: FSMContext):
    """Receive validity period and create promo code."""
    if not _is_admin(message.from_user.id):
        return

    try:
        days = int(message.text.strip())
        if days < 1 or days > 3650:
            await message.answer("❌ Количество дней должно быть от 1 до 3650.")
            return

        data = await state.get_data()
        code = data["promo_code"]
        promo_type = data["promo_type"]
        discount_value = data["discount_value"]
        max_uses = data["max_uses"]

        success = await create_promo_code(
            code=code,
            promo_type=promo_type,
            discount_value=discount_value,
            max_uses=max_uses,
            valid_days=days
        )

        if success:
            await log_admin_action(
                admin_id=message.from_user.id,
                action_type="create_promo_code",
                action_details=f"Created promo code {code}, type={promo_type}, value={discount_value}, max_uses={max_uses}, days={days}"
            )
            await message.answer(
                f"✅ Промокод <code>{code}</code> успешно создан!",
                reply_markup=_main_kb()
            )
        else:
            await message.answer("❌ Ошибка создания промокода.", reply_markup=_back_kb())

        await state.clear()
    except ValueError:
        await message.answer("❌ Введите число.")


# ── Mass trial distribution ───────────────────────────────────────────────────

@router.callback_query(F.data == "admin_mass_trial")
async def cb_mass_trial(callback: CallbackQuery, bot: Bot):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    
    await safe_answer(callback)
    
    # Show confirmation dialog
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Да, выдать всем", callback_data="admin_mass_trial_confirm"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="admin_menu")
        ]
    ])
    
    await callback.message.edit_text(
        "🎁 <b>Массовая выдача пробников</b>\n\n"
        "Выдать 3-дневный пробный период ВСЕМ пользователям без активных ключей?\n\n"
        "⚠️ Это может занять некоторое время.",
        parse_mode="HTML",
        reply_markup=kb
    )


@router.callback_query(F.data == "admin_mass_trial_confirm")
async def cb_mass_trial_confirm(callback: CallbackQuery, bot: Bot):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    
    await safe_answer(callback)
    
    # Get all users without active keys
    from database import get_db
    db = await get_db()
    cur = await db.execute(
        "SELECT DISTINCT u.user_id "
        "FROM users u "
        "WHERE COALESCE(u.is_banned, 0)=0 "
        "AND NOT EXISTS (SELECT 1 FROM keys k WHERE k.user_id=u.user_id AND k.expiry>?)",
        (int(datetime.now().timestamp()),),
    )
    rows = await cur.fetchall()
    
    if not rows:
        await callback.message.edit_text(
            "✅ Нет пользователей без активных ключей.",
            reply_markup=_back_kb()
        )
        return
    
    # Process trials
    success_count = 0
    failed_count = 0
    
    status_msg = await callback.message.edit_text(
        f"⏳ Выдаю пробники {len(rows)} пользователям...\n"
        f"✅ Успешно: 0\n"
        f"❌ Ошибок: 0",
        reply_markup=_back_kb()
    )
    
    for i, (user_id,) in enumerate(rows):
        try:
            # Check if already used trial
            from database import has_trial_used
            if await has_trial_used(user_id):
                continue
            
            # Deliver trial key
            from subscription import deliver_key
            success = await deliver_key(
                bot=bot,
                user_id=user_id,
                chat_id=user_id,
                config_name="🇷🇺 Россия",
                days=3,
                limit_ip=1,
                is_paid=False,
                method="trial",
                extend_existing=False,  # Always create new key for trials
            )
            
            if success:
                success_count += 1
            else:
                failed_count += 1
                
        except Exception as e:
            logger.error(f"Failed to deliver trial to {user_id}: {e}")
            failed_count += 1
        
        # Update status every 5 users
        if (i + 1) % 5 == 0 or i == len(rows) - 1:
            try:
                await status_msg.edit_text(
                    f"⏳ Выдаю пробники... ({i+1}/{len(rows)})\n"
                    f"✅ Успешно: {success_count}\n"
                    f"❌ Ошибок: {failed_count}",
                    reply_markup=_back_kb()
                )
            except:
                pass
        
        # Small delay to avoid rate limits
        await asyncio.sleep(0.5)
    
    # Final report
    await status_msg.edit_text(
        f"✅ <b>Массовая выдача завершена</b>\n\n"
        f"📊 Всего пользователей: {len(rows)}\n"
        f"✅ Успешно выдано: {success_count}\n"
        f"❌ Ошибок: {failed_count}\n"
        f"⏭️ Пропущено (уже пробовали): {len(rows) - success_count - failed_count}",
        parse_mode="HTML",
        reply_markup=_back_kb()
    )


@router.callback_query(F.data == "admin_mass_trial_5d")
async def cb_mass_trial_5d(callback: CallbackQuery, bot: Bot):
    """Give 5-day trial to ALL users (not just those without keys)."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    
    await safe_answer(callback)
    
    # Show confirmation dialog
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Да, выдать всем 5 дней", callback_data="admin_mass_trial_5d_confirm"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="admin_menu")
        ]
    ])
    
    await callback.message.edit_text(
        "🎁 <b>Массовая выдача пробников — 5 дней</b>\n\n"
        "Выдать 5-дневный пробный период ВСЕМ пользователям?\n\n"
        "⚠️ Это может занять некоторое время.",
        parse_mode="HTML",
        reply_markup=kb
    )


@router.callback_query(F.data == "admin_mass_trial_5d_confirm")
async def cb_mass_trial_5d_confirm(callback: CallbackQuery, bot: Bot):
    """Confirm and execute 5-day mass trial distribution to ALL users."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    
    await safe_answer(callback)
    
    # Get ALL users
    db = await get_db()
    cur = await db.execute("SELECT user_id FROM users")
    rows = await cur.fetchall()
    
    if not rows:
        await callback.message.edit_text(
            "ℹ️ В базе нет пользователей.",
            reply_markup=_back_kb()
        )
        return
    
    # Process trials
    success_count = 0
    failed_count = 0
    skipped_count = 0
    
    status_msg = await callback.message.edit_text(
        f"⏳ Выдаю пробники 5 дней {len(rows)} пользователям...\n"
        f"✅ Успешно: 0\n"
        f"❌ Ошибок: 0",
        reply_markup=_back_kb()
    )
    
    from subscription import deliver_key
    
    for i, (user_id,) in enumerate(rows):
        try:
            # Reset trial flag so user can receive
            await reset_trial_for_user(user_id)
            
            # Deliver 5-day trial key
            success = await deliver_key(
                bot=bot,
                user_id=user_id,
                chat_id=user_id,
                config_name=f"Trial5d-{user_id}",
                days=5,
                limit_ip=2,
                is_paid=False,
                amount=0,
                currency="RUB",
                method="admin_mass_trial_5d",
                payload=f"mass_trial_5d_{user_id}",
                extend_existing=False,  # Always create new key for mass trials
            )
            
            if success:
                success_count += 1
                logger.info(f"Mass trial 5d: delivered to user {user_id}")
            else:
                failed_count += 1
                logger.warning(f"Mass trial 5d: failed to deliver to user {user_id}")
                
        except Exception as e:
            failed_count += 1
            logger.error(f"Mass trial 5d: error delivering to {user_id}: {e}")
        
        # Update status every 5 users
        if (i + 1) % 5 == 0 or i == len(rows) - 1:
            try:
                await status_msg.edit_text(
                    f"⏳ Выдаю пробники 5 дней... ({i+1}/{len(rows)})\n"
                    f"✅ Успешно: {success_count}\n"
                    f"❌ Ошибок: {failed_count}",
                    reply_markup=_back_kb()
                )
            except:
                pass
        
        # Small delay to avoid rate limits
        await asyncio.sleep(0.3)
    
    # Final report
    await status_msg.edit_text(
        f"✅ <b>Массовая выдача завершена</b>\n\n"
        f"📊 <b>Параметры:</b> 5 дней каждому\n"
        f"👥 <b>Всего пользователей:</b> {len(rows)}\n"
        f"✅ <b>Успешно выдано:</b> {success_count}\n"
        f"❌ <b>Ошибок:</b> {failed_count}",
        parse_mode="HTML",
        reply_markup=_back_kb()
    )
    
    logger.info(f"Mass trial 5d completed: {success_count} success, {failed_count} failed out of {len(rows)} users")


# ---------------------------------------------------------------------------
# Key Errors
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("admin_key_errors:"))
async def cb_admin_key_errors(callback: CallbackQuery, bot: Bot):
    """Show key issuance errors with pagination."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return

    await safe_answer(callback)
    offset = int(callback.data.split(":")[1])

    errors = await get_key_errors(limit=20, offset=offset)
    total_count = await get_key_errors_count()

    if not errors:
        await callback.message.edit_text(
            "✅ Ошибок выдачи ключей нет.",
            reply_markup=_back_kb()
        )
        return

    import json
    text = f"❌ <b>Ошибки выдачи ключей</b>\n\nВсего: {total_count}\n\n"

    for err in errors:
        error_date = datetime.fromtimestamp(err["created"]).strftime("%d.%m.%Y %H:%M")
        context = json.loads(err["context"]) if err["context"] else {}
        text += (
            f"🆔 ID: {err['id']}\n"
            f"👤 User: {err['user_id']}\n"
            f"📅 Дата: {error_date}\n"
            f"🔧 Тип: {err['error_type']}\n"
            f"📝 Ошибка: {err['error_message'][:100] if err['error_message'] else 'N/A'}...\n"
            f"📋 Контекст: {json.dumps(context, ensure_ascii=False)[:100] if context else 'N/A'}...\n"
            f"─────────────\n"
        )

    # Pagination buttons
    kb_rows = []
    nav_row = []
    if offset > 0:
        nav_row.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"admin_key_errors:{max(0, offset - 20)}"))
    if len(errors) == 20:  # Assume there might be more
        nav_row.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"admin_key_errors:{offset + 20}"))
    if nav_row:
        kb_rows.append(nav_row)
    kb_rows.append([InlineKeyboardButton(text="🔙 Главное меню", callback_data="admin_menu")])

    await callback.message.edit_text(
        text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows)
    )


# ---------------------------------------------------------------------------
# Admin Logs
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("admin_logs:"))
async def cb_admin_logs(callback: CallbackQuery, bot: Bot):
    """Show admin action logs."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return

    await safe_answer(callback)
    offset = int(callback.data.split(":")[1])

    logs = await get_admin_logs(limit=20, offset=offset)

    if not logs:
        await callback.message.edit_text(
            "📋 <b>Логи админа</b>\n\nЗаписей нет.",
            reply_markup=_back_kb()
        )
        return

    text = "📋 <b>Логи действий админа</b>\n\n"
    for log in logs:
        log_date = datetime.fromtimestamp(log["created"]).strftime("%d.%m.%Y %H:%M")
        target = f"User: {log['target_user_id']}" if log['target_user_id'] else ""
        text += (
            f"🆔 Admin: {log['admin_id']}\n"
            f"📅 {log_date}\n"
            f"🔧 {log['action_type']}\n"
            f"📝 {log['action_details'][:80]}...\n"
            f"{target}\n"
            f"─────────────\n"
        )

    # Pagination buttons
    kb_rows = []
    nav_row = []
    if offset > 0:
        nav_row.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"admin_logs:{max(0, offset - 20)}"))
    if len(logs) == 20:  # Assume there might be more
        nav_row.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"admin_logs:{offset + 20}"))
    if nav_row:
        kb_rows.append(nav_row)
    kb_rows.append([InlineKeyboardButton(text="🔙 Главное меню", callback_data="admin_menu")])

    await callback.message.edit_text(
        text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows)
    )


# ---------------------------------------------------------------------------
# User Ban/Unban
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("admin_ban_user:"))
async def cb_admin_ban_user(callback: CallbackQuery, state: FSMContext):
    """Start user ban flow."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return

    await safe_answer(callback)
    user_id = int(callback.data.split(":")[1])
    await state.update_data(ban_target_user_id=user_id)
    await state.set_state(AdminFlow.ban_reason)

    await callback.message.edit_text(
        f"🚫 <b>Бан пользователя {user_id}</b>\n\n"
        "Введите причину бана (или отправьте /skip для бана без причины):",
        reply_markup=_back_kb()
    )


@router.message(AdminFlow.ban_reason)
async def msg_ban_reason(message: Message, state: FSMContext):
    """Handle ban reason input."""
    if not _is_admin(message.from_user.id):
        return

    reason = message.text.strip() if not message.text.startswith("/skip") else None
    data = await state.get_data()
    user_id = data["ban_target_user_id"]

    success = await ban_user(user_id, reason)

    if success:
        await log_admin_action(
            admin_id=message.from_user.id,
            action_type="ban_user",
            action_details=f"Banned user {user_id}, reason: {reason}",
            target_user_id=user_id
        )
        await message.answer(
            f"✅ Пользователь {user_id} забанен.",
            reply_markup=_main_kb()
        )
    else:
        await message.answer("❌ Ошибка бана пользователя.")

    await state.clear()


@router.callback_query(F.data.startswith("admin_unban_user:"))
async def cb_admin_unban_user(callback: CallbackQuery):
    """Unban user."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return

    await safe_answer(callback)
    user_id = int(callback.data.split(":")[1])

    success = await unban_user(user_id)

    if success:
        await log_admin_action(
            admin_id=callback.from_user.id,
            action_type="unban_user",
            action_details=f"Unbanned user {user_id}",
            target_user_id=user_id
        )
        await callback.message.edit_text(
            f"✅ Пользователь {user_id} разбанен.",
            reply_markup=_back_kb()
        )
    else:
        await callback.message.edit_text("❌ Ошибка разбана пользователя.")


# ---------------------------------------------------------------------------
# Manual Days Addition
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("admin_add_days:"))
async def cb_admin_add_days(callback: CallbackQuery, state: FSMContext):
    """Start manual days addition flow."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return

    await safe_answer(callback)
    user_id = int(callback.data.split(":")[1])
    await state.update_data(add_days_target_user_id=user_id)
    await state.set_state(AdminFlow.add_days_value)

    await callback.message.edit_text(
        f"➕ <b>Добавление дней пользователю {user_id}</b>\n\n"
        "Введите количество дней для добавления:",
        reply_markup=_back_kb()
    )


@router.message(AdminFlow.add_days_value)
async def msg_add_days_value(message: Message, state: FSMContext):
    """Handle days value input."""
    if not _is_admin(message.from_user.id):
        return

    try:
        days = int(message.text.strip())
        if days < 1 or days > 3650:
            await message.answer("❌ Количество дней должно быть от 1 до 3650.")
            return

        data = await state.get_data()
        user_id = data["add_days_target_user_id"]

        success = await add_manual_days(user_id, days, message.from_user.id)

        if success:
            await log_admin_action(
                admin_id=message.from_user.id,
                action_type="add_manual_days",
                action_details=f"Added {days} days to user {user_id}",
                target_user_id=user_id
            )
            await message.answer(
                f"✅ Добавлено {days} дней пользователю {user_id}.",
                reply_markup=_main_kb()
            )
        else:
            await message.answer(
                "❌ У пользователя нет ключей. Сначала выдайте ключ.",
                reply_markup=_back_kb()
            )

        await state.clear()
    except ValueError:
        await message.answer("❌ Введите число.")


# ---------------------------------------------------------------------------
# Finance Statistics
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "admin_finance")
async def cb_admin_finance(callback: CallbackQuery, bot: Bot):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    try:
        from business_metrics import weekly_finance_overview, format_weekly_finance_report
        data = await weekly_finance_overview()
        text = format_weekly_finance_report(data)
        await callback.message.edit_text(
            text, parse_mode="HTML", reply_markup=_finances_kb(),
        )
    except Exception as exc:
        logger.exception("Weekly finance overview unavailable (%s)", type(exc).__name__)
        await callback.message.edit_text(
            "Не удалось сформировать недельный отчёт.",
            reply_markup=_finances_kb(),
        )


# ---------------------------------------------------------------------------
# System Settings
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "admin_settings")
async def cb_admin_settings(callback: CallbackQuery, bot: Bot):
    """Show system settings."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return

    await safe_answer(callback)

    from constants import (
        PRICE_CONFIG, TRIAL_DAYS, REFERRAL_SIGNUP_BONUS_DAYS,
    )
    from config import SUPPORT_USERNAME, ADMIN_IDS

    text = (
        "⚙️ <b>Системные настройки</b>\n\n"
        f"📊 <b>Тарифы:</b>\n"
        f"   1 месяц: {PRICE_CONFIG[1][0]} ₽ ({PRICE_CONFIG[1][1]} дней)\n"
        f"   3 месяца: {PRICE_CONFIG[3][0]} ₽ ({PRICE_CONFIG[3][1]} дней)\n"
        f"   6 месяцев: {PRICE_CONFIG[6][0]} ₽ ({PRICE_CONFIG[6][1]} дней)\n"
        f"   12 месяцев: {PRICE_CONFIG[12][0]} ₽ ({PRICE_CONFIG[12][1]} дней)\n\n"
        f"🎁 <b>Бонусы:</b>\n"
        f"   Пробный период: {TRIAL_DAYS} дней\n"
        f"   За нового пользователя: +{REFERRAL_SIGNUP_BONUS_DAYS} дней при первом запуске по ссылке\n"
        f"   Денежное вознаграждение: 50% с первой полной оплаты в рублях; пробник и Stars не учитываются\n\n"
        f"👨‍💼 <b>Админы:</b> {', '.join(map(str, ADMIN_IDS))}\n"
        f"📞 <b>Поддержка:</b> {SUPPORT_USERNAME}\n\n"
        f"<i>Для изменения настроек отредактируйте файлы constants.py и config.py на сервере.</i>"
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔙 Главное меню", callback_data="admin_menu")]
    ])

    await callback.message.edit_text(text, reply_markup=kb)


# ---------------------------------------------------------------------------
# Mass Actions
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "admin_mass_days")
async def cb_admin_mass_days(callback: CallbackQuery, state: FSMContext):
    """Start mass days extension flow."""
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return

    await safe_answer(callback)
    await state.set_state(AdminFlow.mass_extend_days)
    
    await callback.message.edit_text(
        "➕ <b>Выдать дни всем пользователям</b>\n\n"
        "Введите количество дней для добавления (1-365):",
        reply_markup=_back_kb()
    )


@router.message(AdminFlow.mass_extend_days)
async def msg_mass_extend_days(message: Message, state: FSMContext):
    """Handle mass extend days input."""
    if not _is_admin(message.from_user.id):
        return

    try:
        days = int(message.text.strip())
        if days < 1 or days > 365:
            await message.answer("❌ Количество дней должно быть от 1 до 365.")
            return
    except ValueError:
        await message.answer("❌ Укажите число от 1 до 365.")
        return
    
    db = await get_db()
    cur = await db.execute("SELECT COUNT(DISTINCT user_id) FROM keys")
    eligible_count = int((await cur.fetchone())[0] or 0)
    await state.update_data(mass_extend_days=days)
    await state.set_state(AdminFlow.mass_extend_days_confirm)
    await message.answer(
        f"⚠️ Добавить <b>{days} дней</b> пользователям с ключами?\n\n"
        f"Под действие попадут до <b>{eligible_count}</b> пользователей.\n"
        "Подтвердите массовое начисление:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Подтвердить", callback_data="admin_mass_days_confirm"),
             InlineKeyboardButton(text="✖️ Отмена", callback_data="admin_mass_days_cancel")],
        ]),
    )


@router.callback_query(F.data == "admin_mass_days_cancel")
async def cb_admin_mass_days_cancel(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback, "Отменено.")
    await state.clear()
    await callback.message.edit_text("Массовое начисление отменено.", reply_markup=_main_kb())


@router.callback_query(F.data == "admin_mass_days_confirm")
async def cb_admin_mass_days_confirm(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    data = await state.get_data()
    days = data.get("mass_extend_days")
    if await state.get_state() != AdminFlow.mass_extend_days_confirm.state or not days:
        await safe_answer(callback, "Подтверждение устарело. Начните заново.", alert=True)
        await state.clear()
        return
    await safe_answer(callback)
    await state.clear()

    db = await get_db()
    cur = await db.execute("SELECT user_id FROM users")
    rows = await cur.fetchall()
    if not rows:
        await callback.message.edit_text("ℹ️ В базе нет пользователей.", reply_markup=_main_kb())
        return

    status_msg = await callback.message.edit_text(
        f"⏳ Добавляю {days} дней пользователям с ключами...\n"
        "✅ Успешно: 0 · ⏭️ Пропущено: 0 · ⚠️ Ошибки: 0"
    )
    success_count = failed_count = skipped_count = 0
    for i, (user_id,) in enumerate(rows):
        try:
            success = await add_manual_days(user_id, days, callback.from_user.id)
            if success:
                success_count += 1
            else:
                skipped_count += 1
        except Exception:
            failed_count += 1
            logger.exception("Mass extend failed for user %s", user_id)

        if (i + 1) % 100 == 0 or i == len(rows) - 1:
            try:
                await status_msg.edit_text(
                    f"⏳ Обработано: {i + 1} из {len(rows)}\n"
                    f"✅ Начислено: {success_count} · ⏭️ Без ключа: {skipped_count} · ⚠️ Ошибки: {failed_count}"
                )
            except Exception:
                pass
        await asyncio.sleep(0.05)

    await status_msg.edit_text(
        f"✅ <b>Массовое начисление завершено</b>\n\n"
        f"Дней каждому: <b>{days}</b>\n"
        f"✅ Начислено: {success_count}\n⏭️ Без ключа: {skipped_count}\n⚠️ Ошибки: {failed_count}",
        parse_mode="HTML", reply_markup=_back_kb(),
    )
    
    await log_admin_action(
        admin_id=callback.from_user.id,
        action_type="mass_extend",
        action_details=f"Mass extend: {success_count} success, {failed_count} failed, {skipped_count} skipped",
    )


# ---------------------------------------------------------------------------
# Giveaways Management
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "admin_giveaways")
async def cb_admin_giveaways(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)

    giveaways = await get_active_giveaways()
    
    rows = [
        [InlineKeyboardButton(text="➕ Создать розыгрыш", callback_data="admin_new_giveaway")]
    ]

    text = "🎉 <b>Управление розыгрышами</b>\n\n"
    if not giveaways:
        text += "В данный момент активных розыгрышей нет."
    else:
        text += f"Активных розыгрышей: <b>{len(giveaways)}</b>\n\n"
        for gw in giveaways:
            gw_id = gw["id"]
            title = gw["title"]
            prize = gw["prize_days"]
            winners = gw["winner_count"]
            end_t = fmt_date(gw["end_time"])
            text += (
                f"🎁 <b>#{gw_id} {title}</b>\n"
                f"   Приз: +{prize} дней | Победителей: {winners}\n"
                f"   Завершение: {end_t}\n"
                f"   Команда для участников: <code>/start gw_{gw_id}</code>\n\n"
            )
            rows.append([
                InlineKeyboardButton(text=f"❌ Отменить #{gw_id}", callback_data=f"admin_cancel_gw:{gw_id}"),
            ])

    rows.append([InlineKeyboardButton(text="🔙 Главное меню", callback_data="admin_menu")])
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data == "admin_new_giveaway")
async def cb_admin_new_giveaway(callback: CallbackQuery, state: FSMContext):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    await state.set_state(AdminFlow.giveaway_title)
    await callback.message.edit_text(
        "🎉 <b>Создание розыгрыша</b>\n\n"
        "Введите <b>название розыгрыша</b>:\n"
        "<i>(например: Весенний розыгрыш 30 дней ByMeVPN)</i>",
        parse_mode="HTML",
        reply_markup=_back_kb()
    )


@router.message(StateFilter(AdminFlow.giveaway_title))
async def handle_gw_title(message: Message, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return
    title = (message.text or "").strip()
    if not title:
        await message.answer("Название не может быть пустым. Попробуйте ещё раз.")
        return
    if len(title) > 80:
        await message.answer("Название должно быть не длиннее 80 символов.")
        return
    await state.update_data(gw_title=title)
    await state.set_state(AdminFlow.giveaway_prize)
    await message.answer(
        f"🎁 Название: <b>{escape(title)}</b>\n\n"
        "Теперь введите <b>количество призовых дней VPN</b> (например: 30):",
        parse_mode="HTML",
        reply_markup=_back_kb()
    )


@router.message(StateFilter(AdminFlow.giveaway_prize))
async def handle_gw_prize(message: Message, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return
    try:
        prize_days = int((message.text or "").strip())
        if prize_days <= 0 or prize_days > MAX_GRANT_DAYS:
            raise ValueError
    except ValueError:
        await message.answer(f"❌ Введите положительное целое число дней от 1 до {MAX_GRANT_DAYS} (например: 30):")
        return
    await state.update_data(gw_prize=prize_days)
    await state.set_state(AdminFlow.giveaway_winners)
    await message.answer(
        f"📅 Приз: <b>+{prize_days} дней</b>\n\n"
        "Введите <b>количество победителей</b> (например: 3):",
        parse_mode="HTML",
        reply_markup=_back_kb()
    )


@router.message(StateFilter(AdminFlow.giveaway_winners))
async def handle_gw_winners(message: Message, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return
    try:
        winners = int((message.text or "").strip())
        if not 1 <= winners <= 20:
            raise ValueError
    except ValueError:
        await message.answer("Введите число победителей от 1 до 20.")
        return
    await state.update_data(gw_winners=winners)
    await state.set_state(AdminFlow.giveaway_duration)
    await message.answer(
        f"👥 Победителей: <b>{winners}</b>\n\n"
        "Введите <b>длительность розыгрыша в часах</b> (например: 24 или 72):",
        parse_mode="HTML",
        reply_markup=_back_kb()
    )


@router.message(StateFilter(AdminFlow.giveaway_duration))
async def handle_gw_duration(message: Message, bot: Bot, state: FSMContext):
    if not _is_admin(message.from_user.id):
        return
    try:
        duration_h = int((message.text or "").strip())
        if not 1 <= duration_h <= 24 * 365:
            raise ValueError
    except ValueError:
        await message.answer("Введите длительность от 1 часа до 365 дней.")
        return

    data = await state.get_data()
    title = data.get("gw_title", "Розыгрыш ByMeVPN")
    prize_days = data.get("gw_prize", 30)
    winners = data.get("gw_winners", 1)
    await state.clear()

    import time
    end_time = int(time.time()) + duration_h * 3600
    gw_id = await create_giveaway(
        title=title,
        description="Розыгрыш VPN-дней ByMeVPN",
        prize_days=prize_days,
        winners_count=winners,
        end_date=end_time,
        created_by=message.from_user.id,
    )

    try:
        bot_info = await bot.get_me()
        bot_username = bot_info.username or "ByMeVPNbot"
    except Exception:
        bot_username = "ByMeVPNbot"

    deep_link = f"https://t.me/{bot_username}?start=gw_{gw_id}"

    text = (
        "✅ <b>Розыгрыш успешно создан!</b>\n\n"
        f"🎁 <b>#{gw_id} {title}</b>\n"
        f"📅 Приз: <b>+{prize_days} дней</b>\n"
        f"👥 Победителей: <b>{winners}</b>\n"
        f"⏳ Завершится: <b>{fmt_date(end_time)}</b>\n\n"
        f"🔗 <b>Ссылка для участия:</b>\n"
        f"<code>{deep_link}</code>\n\n"
        "Опубликуйте эту ссылку в канале или разошлите пользователям."
    )
    await message.answer(text, parse_mode="HTML", reply_markup=_main_kb())


@router.callback_query(F.data.startswith("admin_draw_gw:"))
async def cb_admin_draw_gw(callback: CallbackQuery, bot: Bot):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    import time
    gw_id = int(callback.data.split(":")[1])
    
    gw = await get_giveaway_by_id(gw_id)
    if not gw:
        await callback.message.edit_text("❌ Розыгрыш не найден.", reply_markup=_back_kb())
        return
    if gw["end_date"] > int(time.time()):
        await callback.message.edit_text(
            f"🎉 Итоги розыгрыша #{gw_id} бот подведёт автоматически после {fmt_date(gw['end_date'])}.",
            reply_markup=_back_kb(),
        )
        return
    from giveaway_automation import process_due_giveaways
    await process_due_giveaways(bot)
    await callback.message.edit_text(
        f"🏆 Итоги розыгрыша #{gw_id} подведены автоматически. Проверьте отчёт от бота.",
        reply_markup=_main_kb(),
    )


@router.callback_query(F.data.startswith("admin_cancel_gw:"))
async def cb_admin_cancel_gw(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await safe_answer(callback, "Нет доступа.", alert=True)
        return
    await safe_answer(callback)
    gw_id = int(callback.data.split(":")[1])
    await set_giveaway_status(gw_id, "cancelled")
    await callback.message.edit_text(f"❌ Розыгрыш #{gw_id} отменен.", reply_markup=_main_kb())

