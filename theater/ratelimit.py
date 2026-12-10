"""A tiny fail2ban: ban a client address after repeated wrong passwords."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field

log = logging.getLogger("theater.ratelimit")


@dataclass
class _Entry:
    failures: list[float] = field(default_factory=list)
    banned_until: float = 0.0
    strikes: int = 0  # bans so far; each repeat lasts twice as long
    last: float = 0.0


class FailureLimiter:
    """Ban an address for ``ban`` seconds after ``max_failures`` failures within ``window``.

    Repeat offenders are banned for twice as long each time, up to ``max_ban``.
    State lives in memory, so a restart forgives everyone.
    """

    def __init__(
        self,
        max_failures: int = 5,
        window: float = 600.0,
        ban: float = 900.0,
        max_ban: float = 86400.0,
        max_entries: int = 10000,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.max_failures, self.window = max_failures, window
        self.ban, self.max_ban, self.max_entries = ban, max_ban, max_entries
        self._clock = clock
        self._entries: dict[str, _Entry] = {}

    def blocked(self, who: str) -> float:
        """Seconds left on the ban, or 0."""
        entry = self._entries.get(who)
        if entry is None:
            return 0.0
        return max(entry.banned_until - self._clock(), 0.0)

    def fail(self, who: str) -> None:
        now = self._clock()
        entry = self._entries.setdefault(who, _Entry())
        if entry.strikes and now - entry.last > self.max_ban * 2:
            entry.strikes = 0  # long quiet: forgive
        entry.last = now
        entry.failures = [t for t in entry.failures if now - t < self.window]
        entry.failures.append(now)
        log.warning("Failed login from %s (%d recent)", who, len(entry.failures))
        if len(entry.failures) >= self.max_failures:
            length = min(self.ban * 2**entry.strikes, self.max_ban)
            entry.banned_until = now + length
            entry.strikes += 1
            entry.failures.clear()
            log.warning("Banned %s for %d s", who, length)
        if len(self._entries) > self.max_entries:
            self._forget_old(now)

    def success(self, who: str) -> None:
        entry = self._entries.get(who)
        if entry is not None:
            entry.failures.clear()

    def _forget_old(self, now: float) -> None:
        stale = [
            k
            for k, e in self._entries.items()
            if e.banned_until < now and now - e.last > self.window
        ]
        for key in stale:
            del self._entries[key]
        while len(self._entries) > self.max_entries:  # still too many: drop the oldest
            del self._entries[min(self._entries, key=lambda k: self._entries[k].last)]
