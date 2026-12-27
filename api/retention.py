"""
api/retention.py

Storage limitation: personal data is kept only as long as it is useful, then deleted on
a schedule, not kept "just in case". The DPDP Act asks for this (erase data once the
purpose is served), and it also limits the damage of any future leak: data that no
longer exists cannot leak.

What goes, and when (both numbers are settings, shown on the /privacy page):
  ANONYMOUS_RETENTION_DAYS (default 30)  sessions of people who were not signed in, and
                                         calculations made straight through the API,
                                         this many days after they were last used
  ACCOUNT_RETENTION_DAYS   (default 365) accounts not used for this many days, with
                                         everything they own
  expired sign-ins                       as soon as they expire
  TELEMETRY_RETENTION_DAYS (default 30)  timings and token counts of model and tool calls

Signed-in users' sessions otherwise stay until they delete their account.

How it runs: each copy of the app checks every RETENTION_EVERY_HOURS (default 6; 0 turns
it off). With two copies both run it, which is harmless: deleting what is already gone
deletes nothing. That avoids a separate scheduler (cron) to set up and monitor.
"""

from __future__ import annotations

import asyncio
import logging
import os

from starlette.concurrency import run_in_threadpool

from . import db

log = logging.getLogger("app.retention")


def _days(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except ValueError:
        return default


def anonymous_days() -> int:
    return _days("ANONYMOUS_RETENTION_DAYS", 30)


def account_days() -> int:
    return _days("ACCOUNT_RETENTION_DAYS", 365)


def telemetry_days() -> int:
    """Operational records (timings and token counts, no content): long enough to see
    trends and investigate an incident, short enough not to become a history of use."""
    return _days("TELEMETRY_RETENTION_DAYS", 30)


def every_hours() -> float:
    try:
        return float(os.environ.get("RETENTION_EVERY_HOURS", 6))
    except ValueError:
        return 6.0


def run_once() -> dict[str, int]:
    removed = db.purge_expired(anonymous_days(), account_days(), telemetry_days())
    if any(removed.values()):
        log.info("retention: deleted %s", removed)   # counts only
    return removed


async def run_forever(first_delay: float = 60.0) -> None:
    """Started by the app at start-up; cancelled at shutdown."""
    await asyncio.sleep(first_delay)          # let start-up finish first
    while True:
        try:
            await run_in_threadpool(run_once)  # database calls block, so off the event loop
        except Exception:                      # a failed run must not stop later ones
            log.exception("retention run failed")
        await asyncio.sleep(every_hours() * 3600)
