"""
Referral System Module
Handles referral tracking, bonuses, and statistics.
"""

import logging
import time

from database import log_referral_click

logger = logging.getLogger(__name__)


async def process_referral_click(referrer_id: int, referred_id: int, user_agent: str = None, ip_address: str = None) -> bool:
    """
    Process a referral click when a user clicks on a referral link.
    """
    try:
        # Log the click
        click_id = await log_referral_click(referrer_id, user_agent, ip_address)
        
        logger.info("Referral click processed: referrer=%d, referred=%d", referrer_id, referred_id)
        return True
    except Exception as e:
        logger.error(f"Error processing referral click: {e}")
        return False


async def award_referral_signup_bonus(bot, referrer_id: int, referred_id: int) -> bool:
    """Grant the existing +15-day signup reward with a retry-safe target expiry."""
    from database import get_referrer, has_referral_event, get_user_keys, add_referral_event, complete_signup_bonus_retry
    from subscription import deliver_key
    from constants import DEFAULT_DEVICE_LIMIT
    from constants import REFERRAL_SIGNUP_BONUS_DAYS

    if await get_referrer(referred_id) != referrer_id:
        return False
    if await has_referral_event(referrer_id, referred_id, "registration_bonus"):
        await complete_signup_bonus_retry(referrer_id, referred_id)
        return True

    keys = await get_user_keys(referrer_id)
    latest_key = max(keys, key=lambda item: item.get("expiry", 0)) if keys else None
    devices = latest_key.get("limit_ip", DEFAULT_DEVICE_LIMIT) if latest_key else DEFAULT_DEVICE_LIMIT
    delivered = await deliver_key(
        bot=bot, user_id=referrer_id, chat_id=referrer_id,
        config_name=f"ByMeVPN_{referrer_id}", days=REFERRAL_SIGNUP_BONUS_DAYS, limit_ip=devices,
        # amount=0 prevents a payment record; the deterministic intent makes
        # retries safe if the panel succeeded but the DB/event response timed out.
        is_paid=True, amount=0, method="ref_signup_bonus",
        payload=f"ref_signup_{referrer_id}_{referred_id}", extend_existing=True,
    )
    if not delivered:
        return False
    inserted = await add_referral_event(
        referrer_id=referrer_id, referred_id=referred_id,
        event_type="registration_bonus", days_awarded=REFERRAL_SIGNUP_BONUS_DAYS,
        description="New user registered via referral link",
    )
    if inserted:
        await complete_signup_bonus_retry(referrer_id, referred_id)
        return True
    # Another worker may have recorded the same reward while delivery ran.
    recorded = await has_referral_event(referrer_id, referred_id, "registration_bonus")
    if recorded:
        await complete_signup_bonus_retry(referrer_id, referred_id)
    return recorded


async def retry_pending_signup_bonuses(bot, referrer_id: int) -> int:
    """Retry outstanding signup rewards when the referrer opens their bonus page."""
    from database import get_referrals_missing_signup_bonus
    pending = await get_referrals_missing_signup_bonus(referrer_id)
    completed = 0
    for referred_id in pending:
        try:
            completed += bool(await award_referral_signup_bonus(bot, referrer_id, referred_id))
        except Exception:
            logger.exception("Could not retry referral signup bonus for referrer %d", referrer_id)
    return len(pending) - completed


async def process_pending_referral_signup_rewards(bot, limit: int = 10) -> int:
    """Retry a bounded batch of newly registered signup rewards automatically."""
    from database import get_pending_signup_bonus_retries, mark_signup_bonus_retry_attempt

    completed = 0
    for referrer_id, referred_id in await get_pending_signup_bonus_retries(limit=limit):
        try:
            await mark_signup_bonus_retry_attempt(referrer_id, referred_id)
            completed += bool(await award_referral_signup_bonus(bot, referrer_id, referred_id))
        except Exception:
            logger.exception("Signup bonus retry failed: referrer=%s referred=%s", referrer_id, referred_id)
    return completed


# ---------------------------------------------------------------------------
# Canonical referral reward for the first successful subscription payment
# ---------------------------------------------------------------------------

async def award_referral_for_payment(
    user_id: int,
    payment_ref: str,
    amount: int = 0,
    bot=None,
    provider: str = "yookassa",
    currency: str = "RUB",
) -> bool:
    """Credit 50% of every verified RUB payment made by a referred customer.

    Payment providers call this only after successful provisioning/settlement.
    The provider + payment reference pair is the idempotency key, so retries
    and duplicate webhooks cannot credit the same payment twice.
    Telegram Stars are excluded because they are not RUB and no conversion
    policy is configured.
    """
    if str(currency).upper() != "RUB":
        logger.info(
            "Referral cash commission skipped for non-RUB payment: user=%d provider=%s currency=%s",
            user_id, provider, currency,
        )
        return False
    try:
        from database import get_referrer
        from referral_cash import record_payment_commission

        referrer_id = await get_referrer(int(user_id))
        if not referrer_id:
            return False
        commission = await record_payment_commission(
            referrer_id=int(referrer_id),
            referred_id=int(user_id),
            provider=provider,
            payment_ref=str(payment_ref),
            amount_rub=int(amount),
        )
        if commission <= 0:
            return False
        logger.info(
            "Referral cash commission %d RUB credited: referrer=%d referred=%d provider=%s payment=%s",
            commission, referrer_id, user_id, provider, payment_ref,
        )
        if bot is not None:
            try:
                await bot.send_message(
                    int(referrer_id),
                    "<b>Начислено партнёрское вознаграждение</b>\n\n"
                    f"Ваш баланс увеличен на <b>{commission} ₽</b> — 50% от оплаты приглашённого пользователя.\n"
                    "Вывести средства можно при балансе от 200 ₽ в разделе «Пригласить друга».",
                    parse_mode="HTML",
                )
            except Exception:
                logger.info("Commission credited but notification failed for referrer %s", referrer_id)
        return True
    except Exception:
        logger.exception("Could not credit referral commission for user %d", user_id)
        return False


async def process_pending_referral_payment_rewards(bot=None, limit: int = 100) -> int:
    """Legacy compatibility no-op: paid-referral day bonuses are not approved.

    Historical rows are retained for auditability but are never converted into
    additional VPN days. Approved rewards are the signup bonus and RUB payment
    commission.
    """
    return 0
