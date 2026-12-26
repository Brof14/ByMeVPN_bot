ByMeVPN Telegram animations

Four silent MP4/H.264 clips are sent with Telegram's sendAnimation API so Telegram
clients autoplay and loop them. The original uploaded media is stored unchanged.

Technical properties shared by all four clips:
- H.264 video, 640x360, 25 fps, yuv420p
- 3 seconds each, no audio stream
- Total payload: 709,456 bytes (about 693 KiB)

Versioned *_v3.mp4 names intentionally use fresh Telegram file_id cache keys.

- default_v3.mp4: universal fallback for screens without dedicated animation.
- partner_v3.mp4: partner and referral sections.
- subscription_v3.mp4: plans, checkout, renewals, payment and promo-code screens.
- about_v3.mp4: About service and legal section.
