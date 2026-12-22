# ByMeVPN Bot

A Python Telegram bot project for VPN subscriptions and account operations. Its documented integrations include a 3x-ui/Xray panel, YooKassa, SQLite, and FastAPI for webhook handling.

> **Status:** Private project. The feature list below reflects repository documentation and has not been independently checked against a current deployment. Do not assume production readiness from this README.

## Documented workflows

- Telegram onboarding and subscription selection
- Trial: 7 days for 10 RUB with auto-renewal for 2 devices
- White lists: 10/20/50/100 GB plans (39/69/139/249 RUB), available with an active subscription
- Regular plans (monthly equivalent; full-period amount is charged upfront):
  - 2 devices: 119 / 109 / 99 / 89 RUB per month for 1 / 3 / 6 / 12 months
  - 5 devices: 149 / 139 / 129 / 119 RUB per month for 1 / 3 / 6 / 12 months
  - 10 devices: 249 / 239 / 219 / 199 RUB per month for 1 / 3 / 6 / 12 months
- Complimentary white-list traffic by device tier and subscription period:
  - 2 devices: 5 / 20 / 45 / 100 GB
  - 5 devices: 10 / 40 / 90 / 200 GB
  - 10 devices: 20 / 80 / 180 / 400 GB
  - Trial (7 days, 2 devices): 3 GB
- VPN access provisioning through 3x-ui
- YooKassa payment processing and webhook handling
- Referral bonuses and renewal reminders
- User self-service and administrator tools
- Background checks for expiring subscriptions

## Stack

Python 3.11 · aiogram 3 · FastAPI · SQLite · py3xui · Docker Compose

## Development setup

```sh
python -m venv .venv
# Activate the virtual environment, then:
pip install -r requirements.txt
cp .env.example .env
```

Configure the values required by the current checkout in `.env`. Use test credentials until the payment and provisioning paths are reviewed. Check the repository's Docker Compose configuration before starting containerized services.

## Security

Never commit Telegram bot tokens, panel credentials, payment secrets, VPN subscription URLs, user exports, or database files. Rotate credentials that have been exposed in Git history or logs. Review payment idempotency, webhook validation, access provisioning, backups, and administrator permissions before deployment.

## Telegram UI

The V3 UI keeps the bot's payment and subscription logic intact. Button styling and optional custom emoji IDs live in `bot_style.py`; brand image visibility is controlled by `bot_assets.py`. Native Telegram Rich Messages preserve the existing screens and callback actions while rendering their buttons inside the message. Set `BOT_RICH_MESSAGES_ENABLED=0` to roll back to classic messages. See [Telegram UX architecture and rollout](docs/TELEGRAM_UX_ARCHITECTURE.md).

Premium button icons require eligibility under Telegram's Bot API rules. Set `BOT_PREMIUM_BUTTON_ICONS=1` **only after** the bot owner has Telegram Premium or the bot has an eligible purchased Fragment username. The default `0` keeps buttons working without icons.

## Advertising repost setup

To make the bonus workflow direct users to one exact original message, publish an advertising post in the official `@ByMeVPN` channel and configure `AD_SOURCE_POST_URL=https://t.me/ByMeVPN/<message-id>` in the bot's server environment. This is a public link, not a secret. Users forward that message to their own channel; copy-pasted advertisements do not meet the program's conditions. Admin review checks forwarding attribution before a reward is granted. Without the variable, the bot links to the channel rather than inventing a post ID.

The one-time +15 days for channel subscription flow verifies membership with Telegram getChatMember in @ByMeVPN. The bot must be an administrator of that channel for reliable checks. After subscribing, users return to the bot and reopen «Бесплатные дни»; membership is checked automatically without a separate check button. Set CHANNEL_BONUS_CHAT_ID if the membership-check ID changes and CHANNEL_BONUS_URL if the public channel link changes. The SQLite grant ledger prevents repeated claims by one Telegram ID; if a user unsubscribes, the unused portion of the channel reward is revoked.
