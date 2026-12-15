# ByMeVPN Telegram UI — Architecture and Change Log

## Scope and design rules (V3 — 2026-11-07)

The bot is a Telegram-based subscription manager, not a standalone mobile UI.
The Telegram client owns font, chat background and most button colors.
Customer messages should emphasize **current state → next action → optional details**.

- Main navigation has exactly one definition in `keyboards._customer_menu`, with stable public wrappers.
- Customer actions use `primary` blue; trial activation uses `success`; destructive actions use `danger`; navigation/back remains neutral. `bot_style.py` owns these rules and premium icon IDs.
- `bot_assets.py` maps major customer sections to curated ByMeVPN artwork; related subflows reuse a parent banner and compact operational screens may remain text-only. The bot owns no CSS or Telegram button geometry.
- Do not quote backend details (UUID, Xray protocols, 3x-ui IDs) on marketing screens.
- Use **Подписка**, **Тарифы**, **Бесплатные дни**, **Устройства** consistently.
- The 2 / 5 / 10 device tiers, tariff prices, durations and bonus months remain controlled by `constants.py`.
- Renewals keep the existing backend rules. Explain potential stored-payment recurring charges in checkout before the first payment action. Existing subscribers can inspect and disable recurring charges in account management.
- Promised bonuses must match the actual one-time 3-day free trial and the referral-grant rules.

## Module boundaries

| Area | Owner |
| --- | --- |
| Bot lifecycle, middleware, routers | `main.py` |
| Entry, account status, promo deep links and free trial | `handlers/start.py` |
| Tariff chooser and checkout | `handlers/buy.py` |
| Subscription status, devices and billing preferences | `handlers/keys.py` |
| Connection help and operating-system selection | `handlers/keys.py`, `handlers/start.py`, `app_links.py` |
| Referral customer screens | `handlers/partner.py` |
| Advertiser and admin review workflows | `handlers/ad_program.py` |
| Admin tools | `handlers/admin.py` |
| Shared keyboards and styles | `keyboards.py`, `bot_style.py` |
| Active image sources | `bot_assets.py` |
| Monetary policy | `constants.py`, `payments.py` |
| Access provisioning and renewal | `subscription.py`, `autorenew.py` |
| Payment reconciliation | `webhook.py`, `payment_monitor.py` |
| Persistence / idempotency | `database.py` |

### Safety rules

Preserve callback data when renaming visible labels: Telegram users can tap buttons in old messages. Keep payment idempotency, authenticated device ownership and protected admin callbacks. Do not delete persisted client data, or change VPN server state, as part of a visual cleanup.

## Implementation log

1. Unified customer home keyboards to remove menu duplication; preserved callback actions.
2. V3: blue primary actions with catalog-sourced custom icons when entitlement is enabled; neutral navigation, green trial and red destructive actions.
3. Simplified subscription, device, referral, advertisement and onboarding copy.
4. Moved advertising bonus tiers behind a separate button to keep the initial screen short.
5. Kept the first-step recurring-payment disclosure in checkout and removed duplicate later explanations.
6. Added an official Android download-page entry, with Happ as a fallback where ByMeVPN is not distributed.
7. Added shared brand artwork; operational tariff/checkout screens are text-first.
8. Removed an unregistered duplicate referral handler and unused media assets.
9. Added a GitHub Actions workflow to compile Python and run the regression suite on each PR/push.
10. Updated behavior tests where button labels, media presentation or navigation changed.\n11. Additional UTC expiry fields and truthful unknown server metrics are additive to API clients.\n12. Device upgrade first selects the device limit, then uses existing provider choices; provider implementations remain untouched.

## Verification

Run:

```sh
python -m pip install -r requirements.txt
python -m compileall -q .
python -m unittest discover -s tests -p 'test_*.py' -q
```

CI is a regression gate, not a guarantee of production readiness. Before deploying,
test navigation in Telegram mobile and desktop and verify payment callbacks, 3x-ui
provisioning, free trials, device removal and subscription continuity against staging
services. Do not deploy simply because a UI-only PR was merged.

## Product analytics and measurement

The existing analytics_events table is the source for funnel events; no separate
analytics database or additional personal profile fields are required.

Events currently emitted by the bot include:
- bot_started — each /start entry (not every message or callback).
- free_trial_activated — trial activation confirmed by the panel.
- key_issued — a new subscription key persisted after successful provisioning.
- subscription_created / subscription_renewed — paid subscription creation and renewal.
- first_connection — the first connection observed through 3x-ui; this is not a
  per-session connection counter.
- source_visit, referral_nudge_attempted, and referral_nudge_sent.

Metric definitions:
- Activation Rate: users with first_connection within 7 days of first bot_started
  divided by new users in that start cohort.
- Trial-to-Paid Conversion: trial users with a subsequent subscription_created
  within 30 days divided by users with free_trial_activated.
- Renewal Rate and Churn Rate must use subscription/payment records as denominators;
  do not infer them from notification delivery.
- Daily bot-return retention is recorded in `user_activity_daily`: one row per
  Telegram user per UTC day, without message text or callback payloads. The
  tracking start timestamp is stored in `app_meta`, so pre-release activity is
  not misreported as zero retention.
- D1/D7/D30 in the admin panel measure a return to the bot on the corresponding
  calendar day after the first Telegram start. They do **not** measure VPN tunnel
  usage, time connected, or per-session activity.
- setup_completed, support_requested, and a recurring vpn_connected event are not
  claimed. A click on an external support link is not observable from this bot;
  first_connection remains a one-time panel observation.

Keep these limitations visible in reports. Do not treat notification sends, menu views,
or an external link click as proof of product activation or retention.
## Premium button icons

Source: [Zulut30/premium-telegram-emoji — emoji-catalog.md @ 294d22c](https://github.com/Zulut30/premium-telegram-emoji/blob/294d22ccde378dbfba4597317453cbd3715659b2/references/emoji-catalog.md), mainly the minimalist `TgAndroidIcons` pack.

- `bot_style.ICON_IDS` maps semantic meanings to documented catalog IDs.
- The actual `icon_custom_emoji_id` property requires Telegram Bot API >= 9.4 and a qualified bot owner: Telegram Premium on the owner account, or an eligible Fragment username purchased for the bot.
- `BOT_PREMIUM_BUTTON_ICONS=0` is the safe default. On a verified eligible bot set `BOT_PREMIUM_BUTTON_ICONS=1` in the server-side environment, then deploy and inspect all important menus.
- If the bot is not eligible, **leave the variable disabled**: custom emoji can otherwise prevent a keyboard from being accepted by Telegram.
- With icon mode enabled the wrapper strips duplicate *leading* legacy Unicode emoji from decorated labels, but not meaningful status text inside messages.
- The design is still functional on older Telegram clients with no button color or custom emoji support.

## Manual UX acceptance criteria

1. New account: trial button green, other actions blue, bottom pair balanced, custom icons visually align with text.
2. Active account: subscription summary accurate, copy link works, device limit and last seen come from the panel; no fake online status.
3. Expired account: no trial re-offer after use; renewal preserves selected device tier.
4. Tariffs: 2/5/10 and all unchanged term and bonus values; complete payable amount before first payment action; auto-renew details only in checkout and existing account management.
5. Payment: test Stars/YooKassa/CryptoBot callbacks in staging, with real service responses. Never run a production payment for cosmetic QA.
6. Referral: share URL appears once; direct copy action copies the complete generated referral link; bonuses remain idempotent.
7. Ads: channel intake, review and bonus state must survive restart and preserve current terms.
8. Telegram Android/iOS/Desktop: inspect long button rows, Unicode fallback, custom emoji availability and navigation between photo and text.
9. Leave VPS, payment records, secrets, inbounds and user subscriptions unchanged during UX-only development.

## V3 change log

- Added semantic blue button theme with catalog-sourced premium icon IDs, feature-flagged for safe rollout.
- Centralized an allowlist for all bundled section artwork and kept arbitrary external paths blocked.
- Shortened onboarding, tariff selection, help, device and referral copy without changing business data.
- Added direct copy for referral links and dedicated help for payments/devices.
- Retained compatibility callbacks and expanded regression testing.

## November 7 UX refinement

- "О ByMeVPN" and "Бесплатные дни" now explain reporting errors and useful suggestions; bonus days remain **manual and conditional**, not promised on every report.
- Referrals and advertising remain distinct channels for bonuses.
- Tariff buttons keep the exact 2 / 5 / 10 tiers, prices, bonus months and real term lengths. The 12+3-month option is labeled **Лучшая цена** because its monthly price is lowest; this is not an unverifiable "most popular" claim.
- Premium gift icons use catalog ID `5301299389245985629` when the bot is entitled and `BOT_PREMIUM_BUTTON_ICONS=1`; payment method buttons have no duplicate Unicode emojis.
- `bot_style.normalize_navigation` moves explicit Back/Cancel controls to separate final keyboard rows on central screen-rendering paths. Their callback payloads are unchanged.

### Advertising: original forwards only

1. A channel owner requests the bonus and, where needed, waits for channel verification.
2. Open the original advertising post in `@ByMeVPN` and **forward** it into the approved target channel, without editing or adding your own advertising copy.
3. Submit the link to the forwarded message from that same channel. The bot rejects a mismatched public-channel link and prevents pending applications from bypassing channel review.
4. A human admin **must verify** the forwarded-from attribution and content before approving a bonus. Telegram Bot API cannot prove the original forwarding source from an arbitrary message URL alone.
5. Keep the repost for 30 days, as required by the existing advertising program.

The optional `AD_SOURCE_POST_URL=https://t.me/ByMeVPN/<message-id>` points directly at the canonical post. If unset, the UI links to the channel without inventing a specific post URL. Configure this exact link after the advertising post is published for a one-tap workflow. Links to other channels are rejected. Do not grant bonuses automatically based on link format alone.

Release checks: all GitHub Actions green; manually verify premium emoji entitlement and the source advertising message in live Telegram before enabling production flags. No live VPS or database changes are part of this UI patch.


## Native Telegram Rich Messages — first rollout

- Existing customer copy, navigation order, callback payloads, price calculations and business rules remain the source of truth.
- Inline keyboard rows are serialized as native `<tg-button-row>` / `<tg-button>` elements in a Rich Message. Existing callback data, URLs, copy actions, button styles and eligible premium emoji are preserved.
- Photo screens are sent as a Rich Message with an embedded Telegram media reference, so the existing banner and buttons remain one compact screen.
- Text and Rich Message screens edit in place. A classic photo message is replaced once during migration because Telegram cannot convert it to a Rich Message with `editMessageText`; later navigation stays in the same message.
- `BOT_RICH_MESSAGES_ENABLED=0` disables the new format and restores classic messages. If Telegram rejects a Rich Message request, the request middleware retries the original classic message automatically.
- Payment/game/unknown button types that cannot be represented safely remain classic inline keyboards; they are not silently dropped.
- The implementation uses the repository-pinned aiogram 3.31.0 API surface (Bot API 10.3 Rich Message buttons). Do not upgrade aiogram or deploy without the regression suite and Telegram-client smoke tests.

Manual acceptance: new user / active / expired home screens; tariff and period selection; photo and text screens; copy-text buttons; support and referral links; pagination; payment buttons; device unlink and subscription-link reset confirmations; old callback messages; Android, iOS and Desktop Telegram clients. Confirm that the bot retains premium emoji eligibility and that fallback mode remains usable.


### Rich Message navigation correction

- A Rich Message screen must be edited in place with `editMessageText(rich_message=...)`; do not send a replacement for every callback.
- When adding artwork to an existing text/Rich Message, use the same edit method and embed the image as a `<figure>` with its caption in `<figcaption>`; place button rows after the figure.
- A classic Telegram photo message is the sole migration exception: Telegram does not allow `editMessageText` to convert that legacy media message into a Rich Message, so replace it once. All subsequent navigation edits that Rich Message in place.
