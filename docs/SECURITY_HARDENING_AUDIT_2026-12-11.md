# ByMeVPN security hardening — 2026-12-11

## Source-level findings addressed

### Telegram administrator error alerts
- Before: the global aiogram error handler sent the raw exception message and full traceback to Telegram.
- Risk: exception text and stack frames can contain subscription URLs, panel/API endpoints, SQL values, request payloads or credentials.
- Change: the administrator receives only the exception class, update type/ID, optional Telegram user ID and a note that diagnostics are in local server logs.
- Full diagnostics remain in the application log. Restrict VPS log access and retention as part of operations.
- Regression coverage verifies that exception messages and traceback content are not sent to Telegram.

### Email verification and password-reset links
- Before: the one-time token was placed in the URL query string.
- Risk: reverse-proxy access logs commonly include the request query string.
- Change: new email action links place the token in the URL fragment. Browsers do not transmit fragments in HTTP requests, and the existing first-party page reads the fragment only after loading.
- Existing query-based links remain accepted for compatibility until they expire; they should not be generated for new messages.
- Regression coverage verifies that the token is absent from the HTTP query and present only in the fragment.

## Existing controls confirmed in source
- JWT signing refuses to start without a configured secret of at least 32 bytes.
- Auth endpoints use durable SQLite quotas; trusted proxy forwarding is restricted to configured proxy IPs.
- YooKassa webhook requests are source-allowlisted, size-bounded, durably recorded and reconciled.
- Telegram webhook requires its configured secret token.
- Account deletion stops recurring billing, blocks unsettled checkout races, confirms removal from the configured panel and retains financial evidence.
- SQLite backup uses the online backup API, verifies integrity, encrypts the archive and sends it only to the configured administrator.

## Still requires operational evidence
- Verify VPS log permissions, retention and access controls; the application cannot prove host-level log security.
- Verify `BYMEVPN_BACKUP_PASSPHRASE` is set to a random secret of at least 32 characters and stored outside the VPS.
- Perform an encrypted backup restore rehearsal on an isolated staging host, including the matching 3x-ui state and post-backup payment reconciliation.
- Exercise YooKassa, Telegram Stars and CryptoBot sandbox payments, duplicate/delayed events, refunds and interrupted provisioning.
- Verify account deletion and multi-inbound device revocation on staging.
- Run the Telegram visual smoke test on Android, iOS and Desktop for the Rich Message release.
- Review production nginx access-log format and confirm no legacy query-token links are still being generated.

## Scope protection
No prices, tariff amounts, trial duration, payment provider behavior, referral reward amounts, subscription periods or production configuration were changed by this hardening change set. No VPS deployment or production data operation was performed.
