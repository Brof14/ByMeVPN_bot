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
- The home screen loads a compact device preview asynchronously; the full device list and purchase history are loaded on demand.
- Added tests for Telegram initData authentication, connection-link/QR contracts, and isolated static routes/cache behavior.
- Added a persistent Telegram Web App menu button without changing legacy inline keyboards.

## Pricing and payments
- Production bot prices, trial rules and existing payment flows are unchanged by this branch.
- The Mini App displays the current ByMeVPN catalogue from `/api/v1/mobile/v2/plans`; prices, periods and device tiers are supplied by the backend and are not hardcoded in the frontend.
- The payment-provider screen is part of the recreated UI. Payment actions remain disabled unless the existing server-side `MOBILE_V2_WEBHOOK_GUARD_ENABLED=1` flag is enabled.
- When enabled, checkout uses the existing guarded `/api/v1/mobile/v2/payment/create` and `/api/v1/mobile/v2/payment/check` endpoints. No payment-provider configuration, webhook logic or bot checkout code is changed in this branch.
- Existing Telegram Stars and CryptoBot bot flows remain unchanged. The Mini App payment adapter supports only the providers already accepted by the mobile API.

## Deferred by current scope
- Gift checkout and saved-card replacement remain unavailable because the current backend does not expose corresponding safe Mini App APIs. The UI shows these states without simulating a successful operation.
- Permanent device blocking and a 15-minute re-registration cooldown are not exposed because the current backend does not provide a reliable HWID-level block primitive. Device removal uses the existing safe device-delete API.
- Live Telegram WebView validation across physical platforms, payment-provider sandbox verification, staging data verification and performance measurements are still required before merge/deployment.


## Tamaev reference coverage (26/26)
| Screenshot | Mini App state / flow |
|---|---|
| 173708 | Tariff catalogue and period selection |
| 173734 | Payment provider sheet |
| 173750 | External YooKassa checkout (provider-controlled) |
| 173923 | External payment confirmation (provider-controlled) |
| 174001 | Post-payment subscription activation |
| 174017 | Client installation |
| 174036 | Connection handoff and QR |
| 174132 | Manual subscription-link fallback |
| 174159 | Copy confirmation toast |
| 174242 | Backup email / passwordless entry |
| 174254 | Account home |
| 174304 | Account home lower section |
| 174332 | Gift period selection |
| 174349 | Subscription overview |
| 174356 | Subscription management lower section |
| 174405 | Saved payment method; replacement remains disabled without a safe API |
| 174420 | Change tariff |
| 174516 | Device details |
| 174524 | Device removal confirmation sheet |
| 174542 | HAPP / INCY client selection |
| 174557 | Platform selection |
| 174608 | Installed-client confirmation |
| 174616 | HAPP installation guidance |
| 174640 | INCY import / connection flow |
| 174653 | Connection success |
| 174711 | Purchase history |

## Performance and release gates
- No large UI framework; first-party JS/CSS only.
- Initial HTML is immediately renderable; app JS is deferred.
- Device/history/QR calls are lazy and owner-authenticated.
- Static assets are versioned and immutable-cached; HTML is no-store.
- Do not merge or deploy until the latest CI is green and the app has been exercised in a real Telegram WebView.
