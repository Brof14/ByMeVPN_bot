# ByMeVPN Telegram Mini App

## Scope and compatibility
- Mini App is served separately at `/miniapp`; its frontend lives in `static/miniapp/`.
- The existing native app page and assets under `static/app/` remain untouched.
- Existing bot commands, inline keyboards, handlers, notification flows, tariff constants and payment flows are preserved. Startup only configures Telegram's persistent Web App menu button when `APP_PUBLIC_URL` is HTTPS.
- Deployment requires `APP_PUBLIC_URL` to be set to the public HTTPS origin serving this FastAPI app, followed by a bot restart.
- Apple TV and Android TV are supported. Both use HAPP, with install guidance, HAPP deep-link import, a locally generated QR code and manual subscription-link fallback.

## Implemented
- Telegram Web App authentication validates raw `initData` using Telegram's HMAC algorithm, rejects malformed or stale payloads, and issues existing ByMeVPN access/refresh tokens.
- Separate, allowlisted FastAPI routes serve the Mini App HTML, CSS and JavaScript. Versioned assets use immutable cache headers; the HTML is not cached.
- Reference-recreated responsive frontend based on all 26 Tamaev VPN screenshots: account overview, subscription, tariff selection, payment provider sheet, payment status, gift-period selection, devices and device details, purchase history, giveaway, backup email, support, platform/client selection, installation and QR connection flows. Only the visible brand name is ByMeVPN; tariff values are read from the existing ByMeVPN API catalog and are not hardcoded.
- Platform setup includes Apple/iPhone/iPad/macOS, Android, Windows, Linux, Apple TV and Android TV. HAPP and INCY are offered where supported; TV flows are HAPP-only.
- Connection API returns owner-scoped HAPP/INCY deep links and locally generated SVG QR codes. The raw subscription URL is returned only to an authenticated account owner and is never placed in the general bootstrap response.
- Heavy device and history data load on demand to keep the first screen lean.
- Added tests for Telegram initData authentication, connection-link/QR contracts, and isolated static routes/cache behavior.
- Added a persistent Telegram Web App menu button without changing legacy inline keyboards.

## Pricing and payments
- Do not change production bot prices, trial rules, YooKassa, Stars or CryptoBot as part of this Mini App branch.
- Per the latest product decision, tariff prices and checkout are intentionally not shown in the Mini App yet.
- YooKassa is the planned first Mini App payment provider once the product catalogue and prices are added. Existing Stars and CryptoBot flows remain unchanged in the bot. No payment is initiated by the current Mini App.
- Pavel Durov publicly stated a narrow exception for VPN bots in authoritarian countries. This is the context for the planned YooKassa path; do not generalize it into a blanket exception for every VPN service or jurisdiction.

## Deferred by current scope
- The Mini App reads current prices from `/api/v1/mobile/v2/plans`; it does not define or modify prices. Checkout uses the existing guarded `/api/v1/mobile/v2/payment/create` and `/payment/check` endpoints only when `MOBILE_V2_WEBHOOK_GUARD_ENABLED=1`. Gift checkout and card replacement remain unavailable because there is no corresponding safe gift/card API.
- Permanent device blocking and a 15-minute re-registration cooldown are not exposed because the current backend does not provide a reliable HWID-level block primitive. Device removal uses the existing safe device-delete API.
- Live Telegram WebView validation across physical platforms, payment-provider sandbox verification, staging data verification and performance measurements are still required before merge/deployment.

## Performance and release gates
- No large UI framework; first-party JS/CSS only.
- Initial HTML is immediately renderable; app JS is deferred.
- Device/history/QR calls are lazy and owner-authenticated.
- Static assets are versioned and immutable-cached; HTML is no-store.
- Do not merge or deploy until the latest CI is green and the app has been exercised in a real Telegram WebView.
