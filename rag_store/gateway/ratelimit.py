"""Fixed-window rate limiting behind a replaceable interface.

The gateway performs storage operations, whose latency is milliseconds to
seconds; a counter row in the gateway's own database is far below that cost. It
is therefore the default, and this module exists mainly to make the *shape* of
the answer stable: if the deployment ever outgrows one database, a Redis
implementation can be dropped in without touching a single caller.

The counter lives in `usage_windows`, which is part of the same schema as the
users and grants. With `RAG_STORE_DATABASE_URL` set that is PostgreSQL, so
replicas share one counter instead of each counting against its own file.

This is **soft limiting**: a fixed window can let through up to `2 * limit`
across a boundary, and concurrent writers may both read the same counter. That
is stated rather than solved, because solving it needs a lock the deployment
does not have and a precision the use case does not require.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Protocol

from rag_store.gateway.access import AccessStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RateDecision:
    allowed: bool
    limit: int
    used: int
    reset_at: int          # unix seconds when the current window ends
    retry_after: int       # seconds to wait; 0 when allowed


class RateLimiter(Protocol):
    def hit(self, subject: str, *, window_secs: int, max_calls: int) -> RateDecision:
        """Count one call and say whether it may proceed."""


class NullRateLimiter:
    """Counting disabled: every call allowed. Used by tests and by `max_calls=0`."""

    def hit(self, subject: str, *, window_secs: int, max_calls: int) -> RateDecision:
        return RateDecision(allowed=True, limit=0, used=0, reset_at=0, retry_after=0)


class CounterRateLimiter:
    """A counter row per (subject, window).

    The window is aligned to a boundary rather than sliding: one integer per
    subject, no per-call rows to prune, and `reset_at` is something the caller
    can be told precisely. A sliding window would be more even and cost a row
    per call.
    """

    def __init__(self, store: AccessStore) -> None:
        self.store = store

    def hit(self, subject: str, *, window_secs: int, max_calls: int) -> RateDecision:
        if max_calls <= 0:
            return RateDecision(allowed=True, limit=0, used=0, reset_at=0,
                                retry_after=0)
        window = max(1, window_secs)
        now = int(time.time())
        start = now - (now % window)
        reset_at = start + window
        with self.store.connection() as conn:
            # `usage_windows.calls` is qualified because PostgreSQL reads an
            # unqualified right-hand `calls` as ambiguous between the target
            # row and `excluded`; SQLite accepts the qualified form too, so one
            # statement serves both.
            conn.execute(
                "INSERT INTO usage_windows(subject,window_start,calls) VALUES(?,?,1) "
                "ON CONFLICT(subject,window_start) DO UPDATE "
                "SET calls=usage_windows.calls+1",
                (subject, start))
            row = conn.execute("SELECT calls FROM usage_windows "
                               "WHERE subject=? AND window_start=?",
                               (subject, start)).fetchone()
            used = int(row["calls"]) if row else 1
            # Anything older than the previous window cannot be consulted again.
            conn.execute("DELETE FROM usage_windows WHERE window_start < ?",
                         (start - window,))
        allowed = used <= max_calls
        if not allowed:
            logger.warning("rate limited subject=%s used=%d limit=%d",
                           subject, used, max_calls)
        return RateDecision(allowed=allowed, limit=max_calls, used=used,
                            reset_at=reset_at,
                            retry_after=0 if allowed else max(1, reset_at - now))


#: The pre-seam name, kept so no import has to change; the implementation is
#: whatever `AccessStore`'s database is.
SQLiteRateLimiter = CounterRateLimiter


def build_rate_limiter(database: Any, *, enabled: bool = True) -> RateLimiter:
    if not enabled:
        return NullRateLimiter()
    return CounterRateLimiter(AccessStore(database))
