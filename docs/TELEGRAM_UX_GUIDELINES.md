# ByMeVPN Telegram UX system

This document defines the customer-facing visual and interaction rules for the bot.
It is intentionally specific to Telegram Bot API capabilities; do not imitate Mini App
controls that the native chat client cannot render.

## Visual direction

- Minimal, premium, readable, consistent.
- Navy foundation: `#101923`, secondary surface: `#182533`.
- Blue action accent: `#287CCB`, brighter accent: `#55A7F2`.
- Primary text: `#E5EAF0`.
- Use the existing ByMeVPN shield mark and section artwork. Never substitute LargoVPN
  artwork or introduce an unapproved mascot.
- Top-level customer sections use curated files from `assets/sections/`.
  Related operational screens reuse their parent section's banner; do not create
  a separate image for every intermediate step or a title-only duplicate.

## Button hierarchy

- Use Telegram `style="primary"` (blue) as the default for customer actions,
  navigation, tariff choices, and equivalent payment methods. Blue should be the
  dominant button color throughout the customer flow.
- Use `style="success"` (green) sparingly, only for trial activation or a reward
  claim where green communicates a successful benefit.
- Use `style="danger"` (red) only for destructive or security-sensitive actions.
- Keep back navigation blue and place it last. Do not use green as the generic
  fallback for ordinary buttons.

## Message composition

Use Telegram's native HTML `<blockquote>` for one grouped set of decision-relevant
facts, such as a package allowance, payment condition, or concise location list.
Keep the quote short; do not wrap every heading, paragraph, or repeated data row.
Largo's exported messages use one native quote block to group facts rather than
decorative borders or repeated quotes. Telegram controls its quote color by client
theme; the Bot API exposes no custom blue/red color property for ordinary blockquotes.
Use `<blockquote expandable>` only for long secondary details that the reader may
choose to open. Never simulate quote styling with Unicode bars or nested formatting.


1. Section title.
2. One short explanation.
3. The key data (status, period, amount, allowance).
4. Actions.
5. A short note only when it changes the user's decision.

Use Telegram's native HTML `<blockquote>` entity for one material status, security,
or billing condition. Keep the quote short, place it after the explanation and before
the action, and do not imitate it with repeated Unicode bars or nested formatting.
The quote's appearance is controlled by Telegram clients; the Bot API does not expose
a custom color property. Use the same rule across onboarding, tariffs, renewals,
white-list quota notices, and payment confirmations.

## Customer journeys

### Home
- New user: trial claim is the primary action.
- Returning user without access: choose a tariff is primary.
- Active subscription: connect is primary; subscription details are secondary.
- Expired subscription: renew is primary.
- Keep bonuses and support secondary.

### Purchase
1. Select subscription term on the tariff screen.
2. Confirm device allowance (2 / 5 / 10); recalculate the quote.
3. Select YooKassa, Telegram Stars, or CryptoBot.
4. Show the total, term, device allowance, and billing conditions before payment.

Do not change price calculation, tariff periods, bonus months, provider behavior,
promo eligibility, or auto-renew rules as part of a visual change.

### Subscription
- Show status, remaining time, expiry date, and purchased device allowance.
- The ordinary VPN subscription has unlimited traffic; do not render GB counters for it.
- White lists are an independent profile for permitted services during mobile-network
  restrictions. Their quota is separate and must never disable the ordinary VPN.
- Show the white-list profile's used and remaining GB, and attach renew actions to
  the most recently purchased package size.
- In active subscription details, state that ordinary VPN is unlimited and white lists
  are a separate feature with their own quota.
- Never show a misleading `used / total` device counter as the tariff allowance.
- Connect, renew, devices, and settings are separate actions.
- Payment, payment history, security/link rotation, and marketing notifications are
  distinct settings groups.
- Platform-specific setup instructions belong inside the relevant connection flow.

### Rewards and support
- Free days: channel subscription, referrals, and advertising.
- Referral headline metrics: 50% commission on the first successful RUB subscription payment (Telegram Stars excluded) and
  +5 days for each first-time referred user.
- Referral balance and payout history are separate from invitation statistics.
- FAQ starts with categories: connection, subscription, payment, account/other.
- Advertising requirements and bonus tiers are separate screens.

## Business invariants

A UX-only change must not alter:
- tariff prices or available periods;
- trial duration or eligibility;
- bonus days, referral percentage, or referral attribution;
- payout threshold, approval, or payout behavior;
- payment provider integration, idempotency, or auto-renew billing;
- promo validation and discount calculation;
- device limits, device deletion, or subscription reissue semantics.

Do not claim an iOS ByMeVPN app or live server monitoring unless those capabilities
are actually shipped and backed by data.

## Customer copy tone

- Keep customer messages calm, clear and respectful.
- Describe the current status and the next useful action without dramatizing routine errors.
- Prefer positive, factual phrasing over repeated warnings, alarm symbols or artificial urgency.
- Explain payment, renewal, access and security conditions plainly; never hide a material condition to make a message sound friendlier.
- Avoid internal implementation terms when a customer only needs to know what happened and what to do next.

## Validation

- Run the full unit/regression suite and the signer contract workflow.
- Exercise new, returning, active, expired, checkout, promo, payment failure, renewal,
  device, referral, payout, FAQ, and advertising states.
- Before final acceptance, compare real Telegram screenshots in light and dark client
  themes. Code-level checks do not replace client-side visual QA.
