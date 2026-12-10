# Telegram Mini App — ByMeVPN

Mini App is served separately at `/miniapp`; its frontend lives in
`static/miniapp/` (`index.html`, `assets/app.css`, `assets/app.js`).
The native app page and assets under `static/app/` remain untouched.

The interface is a faithful recreation of the Tamaev VPN Mini App (the owner
of ByMeVPN granted written permission to copy it). Every screen, transition,
sheet and state of the original was reproduced from the 26 reference
screenshots. Only the brand name changed: Tamaev VPN → ByMeVPN, and the
HAPP / INCY client names stayed as they are third-party applications.

Existing bot commands, inline keyboards, handlers, notification flows, tariff
constants and payment flows are preserved. The text bot was not modified.

## Screens

| Reference | Mini App state |
|---|---|
| 173708 | Tariff landing: `plans` |
| 173734 | Payment sheet (`payment` overlay) |
| 173750 | YooKassa checkout — provider-controlled page |
| 173923 | YooKassa confirmation — provider-controlled page |
| 174001 | Subscription activated (`activated`) |
| 174017 | Client installation (`install-guide`) |
| 174036 | Connection handoff (`connection`) |
| 174132 | Manual subscription import (`manual-link`) |
| 174159 | Copy confirmation sheet |
| 174242 | Backup email entry (`backup`) |
| 174254 | Account home (`home`) |
| 174304 | Account home, lower section |
| 174332 | Gift period selection (`gift`) |
| 174349 | Subscription overview (`subscription`) |
| 174356 | Subscription overview, lower section |
| 174405 | Saved-card sheet (`payment-method` overlay) |
| 174420 | Change tariff (`change-plan`) |
| 174516 | Device details (`device-detail`) |
| 174524 | Device removal sheet |
| 174542 | HAPP / INCY client choice (`client-choice`) |
| 174557 | Platform choice (`connect`) |
| 174608 | Installed-client question (`happ-installed`) |
| 174616 | Android installation guide (`guide-android`) |
| 174640 | iOS/INCY guide (`guide-ios`) |
| 174653 | Connection success (`connected`) |
| 174711 | Purchase history (`history`) |

## Data sources

Nothing is hardcoded and nothing is faked. The frontend only reads:

- `GET /api/v1/miniapp/bootstrap` — account, subscription state, device limit
- `GET /api/v1/devices` — real panel devices for the signed-in owner
- `GET /api/v1/mobile/v2/plans?devices=N` — server-owned tariff catalogue
- `POST /api/v1/mobile/v2/payment/create` and `GET /api/v1/mobile/v2/payment/check` — the existing guarded checkout
- `GET /api/v1/mobile/v2/renewal`, `/renewal/enable`, `/renewal/cancel` — recurring billing state
- `GET /api/v1/miniapp/payment-method` — masked saved-card label only
- `POST /api/v1/miniapp/payment-method/link` and `/link/check` — card replacement
- `GET /api/v1/miniapp/connection` — owner-scoped HAPP/INCY deep links and QR codes
- `GET /api/v1/miniapp/history` — own payment history
- `GET /api/v1/miniapp/giveaway`, `POST /api/v1/miniapp/giveaway/join` — tickets
- `POST /api/v1/miniapp/email/request|verify` and `/email/login/request|verify` — backup access
- `POST /api/v1/miniapp/gift/checkout|check|redeem` — paid gifts
- `POST /api/v1/miniapp/devices/block` — permanent device ban

Prices, periods, device tiers and trial rules always come from the existing
ByMeVPN catalogue. The Mini App never changes a price, a tariff, a discount,
the referral system or the bot's conditions.

## Products added for the Mini App

- **Gifts.** `POST /miniapp/gift/checkout` creates a real YooKassa invoice
  with `purpose=gift`; the code is issued only after the provider confirms
  the invoice. The webhook branch `_process_miniapp_gift_payment` marks the
  order paid and messages the buyer. `POST /miniapp/gift/redeem` grants the
  paid days exactly once through the same `deliver_key` path the bot uses for
  paid deliveries, and a failed provisioning releases the claim.
- **Saved-card replacement.** `POST /miniapp/payment-method/link` creates a
  real verification payment with `save_payment_method`; after the provider
  confirms it, the new card replaces the stored one and the verification
  amount is refunded. The auto-renew status is preserved exactly as the
  customer left it.
- **Permanent device ban.** `POST /miniapp/devices/block` bans the panel
  fingerprint of one device of the owner, removes the device from the panel and
  rotates the subscription UUID so the device cannot keep the old
  configuration. The subscription feed refuses a banned fingerprint with
  `X-Hwid-Blocked: true`.

## Storage

The Mini App products use three additive SQLite tables: `miniapp_gift_orders`, `miniapp_card_links` and `miniapp_blocked_devices`. They are created
idempotently on first use, contain no existing user data and are never touched
by the startup migration.

## Security notes

- Telegram `initData` is validated server-side; the Mini App never receives a
  bot token or a provider secret.
- The subscription URL is returned only to the authenticated owner and only by
  `/miniapp/connection`; it is never part of the bootstrap payload.
- Gift codes are stored hashed-free but owner-scoped, single use, and cannot
  be redeemed by the buyer.
- The device ban is stored per account and enforced on the subscription feed.

## Known limitations

- A real Telegram WebView, a real YooKassa payment and a real card
  replacement were not executed during development; they require the
  production credentials on the VPS.
- The verification amount of the card check is configurable with
  `MINIAPP_CARD_VERIFY_AMOUNT_RUB` (default 10 ₽) and is refunded by the
  provider after the card is stored.
- In-app payments stay behind the existing server-side guard
  `MOBILE_V2_WEBHOOK_GUARD_ENABLED=1`. With the guard disabled the payment
  controls are disabled instead of pretending to work.
