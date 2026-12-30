ByMeVPN Telegram animations

Three silent MP4/H.264 clips are sent with Telegram's sendAnimation API so
Telegram clients autoplay and loop them. The animation set is intentionally
limited to the three customer-facing states below.

- welcome_v3.mp4: shown only on the main menu for users who are new to ByMeVPN.
- payment_v3.mp4: checkout, payment confirmation, renewals and payment settings.
- new_year_v3.mp4: every other customer-facing screen, including the regular
  main menu and all informational, support, referral and subscription screens.

The asset names are versioned so Telegram uses fresh file_id cache keys.
