## [2026-12-23] - Added Happ server-address-resolve headers for proxy-based ping

### Fixed
- Added `server-address-resolve-enable`, `server-address-resolve-dns-domain`, and `server-address-resolve-dns-ip` headers to `_default_subscription_headers()` in `json_subscription.py`
- Added corresponding unit tests to verify headers are present in:
  1. Default subscription headers
  2. Normal `/sub` response headers
  3. HWID fallback path response headers

These headers enable Happ clients to perform proper proxy-based ping measurements instead of silently skipping ping checks due to missing DNS resolution configuration.

### Added
- Three new test methods in `tests/test_json_subscription.py`:
  - `test_default_subscription_headers_include_happ_resolve_headers`
  - `test_subscription_headers_include_happ_resolve_headers_in_response`
  - `test_subscription_headers_include_happ_resolve_headers_in_hwid_fallback`

### Verified
- All 1161 existing tests continue to pass
- New tests verify the presence of required headers in all relevant contexts
- No regression in subscription functionality