ByMeVPN Telegram animations

Four silent MP4/H.264 animations used through Telegram's sendAnimation API.
Videos are 640x360, 12 fps, yuv420p, without audio, and optimized for fast start.
The versioned *_v2.mp4 names intentionally invalidate Telegram's previous
filename-based file_id cache so clients receive the refreshed media.

- default_v2.mp4: universal fallback for screens without dedicated animation.
- partner_v2.mp4: partner and referral sections.
- subscription_v2.mp4: plans, checkout, renewals, payment and promo-code screens.
- about_v2.mp4: About service and legal section.
