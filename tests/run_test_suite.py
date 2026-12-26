"""Run the unittest suite and terminate all SQLite workers reliably."""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import sys
import threading
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))


def _make_sqlite_test_workers_daemon() -> None:
    """Prevent leaked test-only aiosqlite workers from keeping CI alive."""
    try:
        from aiosqlite.core import Connection
    except ImportError:
        return

    if not isinstance(Connection, type) or not issubclass(Connection, threading.Thread):
        # Newer aiosqlite releases may no longer implement connections as Threads.
        return

    original_start = Connection.start
    if getattr(original_start, "_bymevpn_test_daemon", False):
        return

    def start_daemon(self, *args, **kwargs):
        # Thread.daemon must be set before Thread.start().
        self.daemon = True
        return original_start(self, *args, **kwargs)

    start_daemon._bymevpn_test_daemon = True
    Connection.start = start_daemon


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    # Apply before test discovery/imports so every aiosqlite connection created
    # by the test process inherits daemon=True. Production bot processes are
    # not affected by this test-runner-only patch.
    _make_sqlite_test_workers_daemon()

    suite = unittest.defaultTestLoader.discover(
        start_dir=str(PROJECT_ROOT / "tests"),
        pattern="test_*.py",
    )
    result = unittest.TextTestRunner(
        verbosity=0 if args.quiet else 2 if args.verbose else 1,
    ).run(suite)

    # Individual tests may leave connections created outside database.get_db().
    # Close the shared pool normally, but never let test-only cleanup keep a CI
    # job alive indefinitely after all assertions have passed.
    try:
        import database

        asyncio.run(asyncio.wait_for(database.close_db(), timeout=10.0))
    except asyncio.TimeoutError:
        print(
            "Warning: shared SQLite pool cleanup exceeded 10 seconds; "
            "test-only worker threads are daemonized.",
            file=sys.stderr,
            flush=True,
        )
    except Exception as exc:
        print(f"Could not close the test database pool: {exc}", file=sys.stderr)
        return 1

    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
