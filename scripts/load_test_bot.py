"""Staging-only concurrency smoke test for the Telegram webhook boundary.

Use a dedicated staging bot/server and staging database. This script sends
synthetic channel_post updates (not user messages); it does not create invoices,
change subscriptions, provision VPN access or contact real customers.

Run:
  TELEGRAM_WEBHOOK_SECRET=<staging-secret> python scripts/load_test_bot.py \
    --url https://staging.example/webhook/telegram --requests 1000 \
    --concurrency 100 --confirm-staging

The script exercises HTTP authentication, JSON parsing and Telegram Update
dispatch. It does NOT simulate 5,000 Telegram users or VPN tunnels.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import statistics
import time
from urllib.parse import urlparse

import httpx


def build_synthetic_update(sequence: int, *, timestamp: int | None = None) -> dict:
    """A harmless channel_post update that has no user identity or payment payload."""
    return {
        "update_id": 900_000_000 + int(sequence),
        "channel_post": {
            "message_id": int(sequence) + 1,
            "date": int(time.time() if timestamp is None else timestamp),
            "chat": {
                "id": -1001234500012,
                "type": "channel",
                "title": "ByMeVPN staging load-test",
            },
            "text": "Synthetic staging webhook health check.",
        },
    }


def percentile(values: list[float], percentile_value: float) -> float | None:
    if not values:
        return None
    if not 0 <= percentile_value <= 100:
        raise ValueError("percentile must be between 0 and 100")
    ordered = sorted(values)
    position = (len(ordered) - 1) * percentile_value / 100
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


async def run_load_test(
    url: str, secret: str, *, requests: int = 1000,
    concurrency: int = 100, timeout_seconds: float = 10.0,
) -> dict:
    if requests < 1 or requests > 10_000:
        raise ValueError("requests must be between 1 and 10000")
    if concurrency < 1 or concurrency > 1000:
        raise ValueError("concurrency must be between 1 and 1000")
    latencies: list[float] = []
    statuses: dict[int, int] = {}
    errors = 0
    next_sequence = 0
    lock = asyncio.Lock()
    limits = httpx.Limits(
        max_connections=concurrency,
        max_keepalive_connections=concurrency,
    )
    timeout = httpx.Timeout(timeout_seconds)
    async with httpx.AsyncClient(limits=limits, timeout=timeout) as client:
        async def worker() -> None:
            nonlocal next_sequence, errors
            while True:
                async with lock:
                    if next_sequence >= requests:
                        return
                    sequence = next_sequence
                    next_sequence += 1
                started = time.perf_counter()
                try:
                    response = await client.post(
                        url,
                        json=build_synthetic_update(sequence),
                        headers={"X-Telegram-Bot-Api-Secret-Token": secret},
                    )
                    elapsed = (time.perf_counter() - started) * 1000
                    latencies.append(elapsed)
                    statuses[response.status_code] = statuses.get(response.status_code, 0) + 1
                    if not response.is_success:
                        errors += 1
                except (httpx.HTTPError, asyncio.TimeoutError):
                    errors += 1
                    latencies.append((time.perf_counter() - started) * 1000)

        started_all = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(min(concurrency, requests))))
        elapsed_all = max(0.001, time.perf_counter() - started_all)

    return {
        "requests": requests,
        "concurrency": concurrency,
        "duration_seconds": round(elapsed_all, 3),
        "requests_per_second": round(requests / elapsed_all, 2),
        "p50_ms": round(percentile(latencies, 50) or 0, 2),
        "p95_ms": round(percentile(latencies, 95) or 0, 2),
        "p99_ms": round(percentile(latencies, 99) or 0, 2),
        "statuses": statuses,
        "errors": errors,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Staging Telegram webhook concurrency smoke test")
    parser.add_argument("--url", required=True, help="Full staging /webhook/telegram URL")
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--concurrency", type=int, default=100)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--confirm-staging", action="store_true", help="Required acknowledgement: target is staging")
    args = parser.parse_args()
    parsed = urlparse(args.url)
    if not args.confirm_staging:
        parser.error("Pass --confirm-staging only after verifying this is a dedicated staging server.")
    if parsed.scheme not in {"https", "http"} or not parsed.netloc or not parsed.path.rstrip("/").endswith("/webhook/telegram"):
        parser.error("--url must point to the Telegram /webhook/telegram endpoint.")
    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
    if not secret:
        parser.error("Set TELEGRAM_WEBHOOK_SECRET to the staging webhook secret.")
    try:
        report = asyncio.run(run_load_test(
            args.url, secret, requests=args.requests,
            concurrency=args.concurrency, timeout_seconds=args.timeout,
        ))
    except (ValueError, httpx.HTTPError) as exc:
        parser.error(str(exc))
    print("Staging webhook load-test results")
    for key in ("requests", "concurrency", "duration_seconds", "requests_per_second",
                "p50_ms", "p95_ms", "p99_ms", "statuses", "errors"):
        print(f"{key}: {report[key]}")
    return 0 if report["errors"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
