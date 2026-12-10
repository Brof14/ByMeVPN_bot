# Mini App production release — 2026-12-10

Release tag: `v2026.12.10` (first tagged release of this repository).

## 1. What is in this release

- Telegram Mini App at `/miniapp`: a faithful recreation of the Tamaev VPN
  Mini App (26 reference screens), rebranded to ByMeVPN, with the real
  ByMeVPN catalogue, subscription, devices, payments and giveaway behind it.
- Three new Mini App products on top of the existing API: paid gifts, saved
  card replacement and a permanent device ban.
- Three new additive SQLite tables (`miniapp_gift_orders`,
  `miniapp_card_links`, `miniapp_blocked_devices`). They are created
  idempotently by the Mini App modules on first use, hold no existing user
  data and are never touched by the startup migration.
- No change to the text bot, to prices, tariffs, discounts, referrals or to
  any existing user record.

## 2. Before the update

```bash
# 0. Note the currently running state (write it down before changing anything)
cd <your bot checkout directory>          # the directory that contains docker-compose.yml
docker compose ps
docker images --format '{{.Repository}} {{.Tag}} {{.ID}} {{.CreatedSince}}' | grep -i vpnbot
git rev-parse HEAD
```

```bash
# 1. Durable backup of the production SQLite database (WAL-safe, never migrates the live DB)
cd <your bot checkout directory>
python3 scripts/predeploy_db_guard.py \
  --db "$(grep -E '^DB_FILE=' .env | cut -d= -f2-)" \
  --backup-dir /secure/bymevpn-backups
```

If `DB_FILE` in `.env` is relative (`data/vpnbot.db`), run the script from
the checkout directory so the path resolves, and check the printed backup file
name. Copy the backup off the VPS before continuing.

## 3. Update

```bash
cd <your bot checkout directory>
git fetch --tags origin
git checkout main
git pull --ff-only origin main
git rev-parse HEAD                 # must match the release commit

# Optional: the verification amount of the card replacement (default 10 ₽, refunded)
grep -q MINIAPP_CARD_VERIFY_AMOUNT_RUB .env \
  || echo 'MINIAPP_CARD_VERIFY_AMOUNT_RUB=10' >> .env

# In-app payments require the existing server-side guard
grep -q '^MOBILE_V2_WEBHOOK_GUARD_ENABLED=1$' .env \
  || echo 'MOBILE_V2_WEBHOOK_GUARD_ENABLED=1' >> .env

# Build and restart exactly the bot service (do NOT use "down --volumes")
docker compose build vpnbot
docker compose up -d vpnbot
docker compose ps
```

The startup migration is unchanged and never rewrites existing rows. The three
new Mini App tables are created idempotently the first time a Mini App feature
is used, so nothing has to be migrated by hand. After the container is healthy
you may still check the database:

```bash
docker compose exec vpnbot python3 -c "import sqlite3;c=sqlite3.connect('data/vpnbot.db');print(c.execute('PRAGMA integrity_check').fetchone());print([r[0] for r in c.execute(\"SELECT name FROM sqlite_master WHERE name LIKE 'miniapp_%'\")])"
```

## 4. Acceptance after the restart

```bash
curl -fsS https://<your public host>/healthz
curl -fsS https://<your public host>/readyz
curl -fsSI https://<your public host>/miniapp | head -5
curl -fsS https://<your public host>/miniapp/assets/app.js | head -3
```

In Telegram:

1. Open the bot menu → the `ByMeVPN` button must open the Mini App.
2. The account screen must show the real subscription and the real device
   count; the tariff screen must show the prices from the catalogue.
3. Buy the cheapest tariff in the YooKassa sandbox, return to the Mini App and
   press "Проверить оплату" — the subscription must become active.
4. Connect a device, copy the subscription link and import it into HAPP.
5. Gift: buy a gift, send the code to a second account, redeem it there.
6. Card: "Изменить карту" → the verification charge must be refunded.

## 4a. Reverse proxy (only if the Mini App is not reachable yet)

The Mini App is served by the same FastAPI process as the bot API
(`/miniapp` and `/miniapp/assets/{app.js,app.css}`). If the
main nginx server block already proxies everything to 127.0.0.1:8080, nothing
has to change. Check it first:

`bash
curl -fsS https://<your public host>/miniapp | head -5
curl -fsSI https://<your public host>/miniapp/assets/app.css | head -3
`

If the request does not return the Mini App HTML, add this location to the
server block that already serves the bot API (same host, same TLS
certificate):

`nginx
location ^~ /miniapp/ {
    proxy_pass http://127.0.0.1:8080;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto https;
    proxy_connect_timeout 5s;
    proxy_read_timeout 75s;
}
`

Then reload nginx (" + T + "nginx -t && systemctl reload nginx" + T + ") and repeat the
two curl commands.

## 5. Rollback

```bash
cd <your bot checkout directory>
docker compose down                 # keep volumes; never add --volumes
git checkout <previous known-good commit>
git pull --ff-only origin main     # only if main itself must move back
docker compose build vpnbot
docker compose up -d vpnbot
docker compose ps
curl -fsS https://<your public host>/readyz
```

The three new tables are additive and self-managing: an older image ignores
them, so no data rollback is needed. If the new tables must be removed, stop the bot first and
only then drop `miniapp_gift_orders`, `miniapp_card_links` and
`miniapp_blocked_devices` — the gift codes and bans in them are lost.

To restore the database from the backup taken in step 2, stop the bot, copy the
backup file over the live database (including the `-wal`/`-shm` files) and
start it again.

## 6. Announcement text

> 🔥 **У ByMeVPN теперь есть Mini App — прямо в Telegram**
>
> Открывайте бота → кнопка **ByMeVPN** в меню. Всё управление подпиской, тарифы,
> оплата, устройства, подключение по QR и подарки — в одном окне.
>
> • Тарифы и цены — те же, что в боте. Скидок и новых условий не появилось.
> • Оплата картой прямо в приложении, без переходов между приложениями.
> • Подключение нового устройства — по QR-коду или по ссылке подписки.
> • Можно подарить подписку другу: код придёт сразу после оплаты.
> • Если карта сгорела — привяжите новую прямо в приложении.
>
> Старый бот работает как раньше: все команды и кнопки на месте.

## 7. What was not verified here

Development happened outside production. The following still require the
production credentials and were not executed: a real Telegram WebView session,
a real YooKassa payment, a real card replacement with refund, a real gift
redemption between two accounts, and a real device ban against the live
panel. Everything else was covered by the automated test suite (962 tests) and
by the 18-screen browser check in `tests/visual/verify_miniapp_screens.py`.

## 8. GitHub Release

The GitHub App that pushed this release is not allowed to create tags or
releases, so the tag is left to the owner. Create it from the merged commit:

`bash
git fetch --tags origin
git tag -a v2026.12.10 3335778dcc5d9607583b0a67c09dbf62583c9008 -m "ByMeVPN Mini App (Tamaev 1:1) production release"
git push origin v2026.12.10
gh release create v2026.12.10 --title "ByMeVPN Mini App 2026-12-10" --notes-file RELEASE_NOTES.md
`

Suggested release notes:

`markdown
ByMeVPN Telegram Mini App — production release 2026-12-10

- Telegram Mini App recreated 1:1 from the Tamaev VPN reference (26 screens),
  rebranded to ByMeVPN.
- Real tariff catalogue, subscription, devices, payments, giveaway and history
  behind the interface. No prices or bot conditions changed.
- New in the Mini App: paid gifts, saved-card replacement, permanent device ban.
- Additive storage only; no existing account data is modified.

Deploy and rollback: docs/MINIAPP_PRODUCTION_RELEASE_2026-12-10.md
`
