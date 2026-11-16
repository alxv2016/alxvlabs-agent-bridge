"""Keeps Claude Code's saved plan usage fresh while the deck is attached, by asking Claude Code for it.

    refresh = UsageRefresh(every_s=3600, wanted=bridge.device_ready, busy=bridge.busy)
    refresh.start()        # a thread: `claude -p /usage` as soon as wanted() says so, then as the work asks
    refresh.ask(delay_s)   # one wanted soon: a turn ended, the deck said hello, a window reset, a limit was hit

A run is due at the earliest of: every_s after the last, BUSY_S while busy() says an agent works, and a time ask()
named — never sooner than MIN_GAP_S after the last, so a burst of turns makes one run (DESIGN.md §3). Each run's
outcome goes to the log.

The VS Code extension fetches the plan's usage for its panel without saving it; `/usage` saves it to
`~/.claude.json`, which usage_cache.py reads (DESIGN.md §3). The run reads the account's usage and asks
the model nothing. It fires no hooks — so it never shows on the deck as a session of its own — and keeps no session.
`--bare` would skip the login it needs, so it is not used.
"""

from __future__ import annotations

import shutil
import subprocess
import threading
import time

COMMAND = ["-p", "/usage", "--settings", '{"disableAllHooks": true}', "--no-session-persistence"]
TIMEOUT_S = 60
# How often while an agent works: the 5-hour window moves a point in minutes then, and hourly left the deck behind
# (the developer, 2026-11-15). One run reads the account's usage; it asks the model nothing.
BUSY_S = 300
# How soon after a turn ends: long enough for the turn's usage to be counted, short enough to read as current.
AFTER_TURN_S = 120
# The least time between two runs, whatever asked.
MIN_GAP_S = 60


class UsageRefresh:
    def __init__(self, every_s: float, wanted, busy=lambda: False, claude: str | None = None, log=None):
        self.every_s, self.wanted, self.busy = every_s, wanted, busy
        self.claude = claude or shutil.which("claude")
        self.log = log or (lambda line: None)
        self.stopping = False
        self.last = 0.0  # When the last run began; 0 for none, so the first is due as soon as the deck is there
        self.asked: float | None = None  # The earliest time ask() wants a run by
        self.lock = threading.Lock()

    def ask(self, delay_s: float = 0.0, now: float | None = None) -> None:
        """A run wanted within delay_s: the earliest of what is asked holds."""
        t = (time.time() if now is None else now) + delay_s
        with self.lock:
            self.asked = t if self.asked is None else min(self.asked, t)

    def due(self, now: float) -> bool:
        """Whether a run is due now (module docstring)."""
        busy = self.busy()  # Outside the lock: busy() takes the bridge's, which holds it while it asks
        with self.lock:
            at = self.last + (min(BUSY_S, self.every_s) if busy else self.every_s)
            if self.asked is not None:
                at = min(at, max(self.asked, self.last + MIN_GAP_S))
            return now >= at

    def command(self) -> list[str] | None:
        return [self.claude] + COMMAND if self.claude else None

    def run_once(self) -> bool:
        """One `/usage`; whether it ran to the end. Its output is not needed: the cache it writes is."""
        cmd = self.command()
        if cmd is None:
            return False
        try:
            return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=TIMEOUT_S).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def run(self) -> None:
        while not self.stopping:
            time.sleep(1)
            now = time.time()
            if not self.wanted() or not self.due(now):
                continue
            with self.lock:
                self.last, self.asked = now, None
            ok = self.run_once()
            self.log(f"/usage {'ran' if ok else 'failed'} in {time.time() - now:.0f} s")

    def start(self) -> bool:
        if self.every_s <= 0 or self.claude is None:
            return False
        threading.Thread(target=self.run, daemon=True).start()
        return True
