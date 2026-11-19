"""The paired decks on the network (DESIGN.md §10.7): macOS's `dns-sd` browsing `_agentdeck._tcp`, and resolving each
paired deck it finds for its TXT record, whose `use=<n>` counter the deck bumps as its Connect is pressed with no
session up.

    browse = Browse(pairing.paired, on_seen=bridge.deck_seen, on_gone=bridge.deck_gone, on_use=bridge.deck_used)
    browse.start()      # False with no dns-sd: the bridge then reaches its decks as they are wanted, with no hint
    browse.rescan()     # a deck paired since: resolved now if it is already there
    resolves("agentdeck-3f2a.local")  # its address as mDNSResponder finds it, within RESOLVE_S, or None

The bridge is standard library only, so the browse is `dns-sd -B` and one `dns-sd -L` per paired deck seen, each a
subprocess read line by line on a thread of its own. What it finds is a hint: it makes the bridge connect, and only the
deck's `use` on the authenticated session switches the active deck. An instance is taken only as `agentdeck-<id>`
with a paired id; nothing else it reads is acted on.
"""

from __future__ import annotations

import atexit
import os
import queue
import re
import subprocess
import threading

from pairing import DECK_ID

DNS_SD = "/usr/bin/dns-sd"
SERVICE = "_agentdeck._tcp"
PREFIX = "agentdeck-"  # A deck's mDNS instance and host name: agentdeck-<id> (the knob's AGENT_DECK §19.9)
RESTART_S = 30.0       # dns-sd ended by itself: browsed again this long after
RESOLVE_S = 3.0        # how long `resolves()` waits for an address
# `21:26:04.422  Add        3  11 local.               _agentdeck._tcp.     agentdeck-40c8` [MAC] 2026-11-17; before
# 10:00 the hour is one digit, padded with a space: ` 5:26:25.279  Add        2  11 local. …` [MAC] 2026-11-19
BROWSE_LINE = re.compile(r"^\s*\S+\s+(Add|Rmv)\s+\d+\s+(\d+)\s+\S+\s+_agentdeck\._tcp\.\s+(\S.*?)\s*$")
USE = re.compile(r"(?:^|\s)use=(\d{1,9})(?=\s|$)")
# `dns-sd -G v4`: ` 5:26:16.896  Add  40000002      11  agentdeck-c1a0.local.  192.168.86.48  120` [MAC] 2026-11-19
ADDRESS_LINE = re.compile(r"^\s*\S+\s+Add\s+\S+\s+\d+\s+(\S+)\s+(\d{1,3}(?:\.\d{1,3}){3})(?:\s|$)")


def deck_of(instance: str) -> str | None:
    """The deck id an instance name carries, or None when it is not `agentdeck-<id>`."""
    if not instance.startswith(PREFIX):
        return None
    deck_id = instance[len(PREFIX):]
    return deck_id if DECK_ID.fullmatch(deck_id) else None


def use_count(txt_line: str) -> int | None:
    """The `use=<n>` counter on a TXT line of `dns-sd -L` (a line after the `can be reached at` one, begun with a
    space), or None."""
    if not txt_line.startswith(" "):
        return None
    m = USE.search(txt_line)
    return int(m.group(1)) if m else None


def resolves(host: str, timeout: float = RESOLVE_S, popen=subprocess.Popen, dns_sd: str = DNS_SD) -> str | None:
    """The IPv4 address `dns-sd -G v4 <host>` finds for a deck's `.local` name within `timeout`, or None: no such line,
    a negative answer, no dns-sd, or a host that is not an mDNS name. mDNSResponder answers it, not the bridge's own
    lookup, so a deck found here while every connect from the bridge fails says the network has the deck and the bridge
    is shut out of it (DESIGN.md §10.6). The child is ended either way."""
    name = host.rstrip(".").lower()
    if not name.endswith(".local") or (popen is subprocess.Popen and not os.access(dns_sd, os.X_OK)):
        return None
    try:
        proc = popen([dns_sd, "-G", "v4", name], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                     bufsize=1)
    except OSError:
        return None
    found: queue.Queue = queue.Queue()

    def read():
        try:
            for line in proc.stdout:
                m = ADDRESS_LINE.match(line)
                if m and m.group(1).rstrip(".").lower() == name and m.group(2) != "0.0.0.0" \
                        and "No Such Record" not in line:
                    found.put(m.group(2))
                    return
        except (OSError, ValueError):
            pass
        found.put(None)

    threading.Thread(target=read, daemon=True).start()
    try:
        return found.get(timeout=timeout)
    except queue.Empty:
        return None
    finally:
        Browse.end(proc)


class Browse:
    def __init__(self, paired, on_seen, on_gone, on_use, popen=subprocess.Popen, log=None, dns_sd: str = DNS_SD):
        self.paired = paired
        self.on_seen, self.on_gone, self.on_use = on_seen, on_gone, on_use
        self.popen, self.log, self.dns_sd = popen, log, dns_sd
        self.lock = threading.Lock()
        self.where: dict[str, set[int]] = {}  # deck id -> the interfaces dns-sd sees it on; any deck, paired or not
        self.resolving: dict[str, subprocess.Popen] = {}  # paired deck id -> its `dns-sd -L`
        self.browser: subprocess.Popen | None = None
        self.stopping = threading.Event()

    def start(self) -> bool:
        """The browse on a thread of its own; False where there is no dns-sd."""
        if self.popen is subprocess.Popen and not os.access(self.dns_sd, os.X_OK):
            return False
        atexit.register(self.stop)  # dns-sd children would otherwise outlive the bridge until their next line
        threading.Thread(target=self.run, daemon=True).start()
        return True

    def stop(self) -> None:
        self.stopping.set()
        with self.lock:
            procs = [self.browser, *self.resolving.values()]
            self.resolving.clear()
        for proc in procs:
            if proc is not None:
                self.end(proc)

    @staticmethod
    def end(proc) -> None:
        try:
            proc.terminate()  # the bridge's own child
        except OSError:
            pass

    def spawn(self, *args: str):
        return self.popen([self.dns_sd, *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                          bufsize=1)

    def run(self) -> None:
        while not self.stopping.is_set():
            try:
                proc = self.spawn("-B", SERVICE, "local.")
            except OSError as e:
                if self.log:
                    self.log(f"the browse for the decks did not start: {type(e).__name__}")
                return
            with self.lock:
                self.browser = proc
            if self.stopping.is_set():
                self.end(proc)  # stop() ran as it started: it ends here
                return
            for line in proc.stdout:
                self.browse_line(line)
            proc.wait()
            for deck_id in list(self.where):
                self.left(deck_id)
            if self.stopping.wait(RESTART_S):
                return

    def browse_line(self, line: str) -> None:
        """One line of `dns-sd -B`: an instance added or removed on an interface."""
        m = BROWSE_LINE.match(line.rstrip("\n"))
        deck_id = deck_of(m.group(3)) if m else None
        if deck_id is None:
            return
        with self.lock:
            ifaces = self.where.setdefault(deck_id, set())
            was = bool(ifaces)
            (ifaces.add if m.group(1) == "Add" else ifaces.discard)(int(m.group(2)))
            now = bool(ifaces)
        if now and not was and deck_id in self.paired():
            self.seen(deck_id)
        elif was and not now:
            self.left(deck_id)

    def rescan(self) -> None:
        """A deck paired since it was seen: resolved, and told the bridge, now."""
        with self.lock:
            fresh = [i for i, ifaces in self.where.items() if ifaces and i not in self.resolving]
        ids = self.paired()
        for deck_id in fresh:
            if deck_id in ids:
                self.seen(deck_id)

    def seen(self, deck_id: str) -> None:
        if self.stopping.is_set():
            return
        try:
            proc = self.spawn("-L", PREFIX + deck_id, SERVICE, "local.")
        except OSError:
            proc = None
        with self.lock:
            old = self.resolving.pop(deck_id, None)
            if proc is not None:
                self.resolving[deck_id] = proc
        if old is not None:
            self.end(old)
        if proc is not None and self.stopping.is_set():
            with self.lock:
                self.resolving.pop(deck_id, None)
            self.end(proc)  # stop() ran as it started: no child outlives it
            return
        self.on_seen(deck_id)  # Before its first `use=<n>`, which is then the baseline
        if proc is not None:
            threading.Thread(target=self.resolve, args=(deck_id, proc), daemon=True).start()

    def left(self, deck_id: str) -> None:
        with self.lock:
            self.where.pop(deck_id, None)
            proc = self.resolving.pop(deck_id, None)
        if proc is not None:
            self.end(proc)
        self.on_gone(deck_id)  # Any deck: the bridge forgets what it knew of one not paired, too

    def resolve(self, deck_id: str, proc) -> None:
        """`dns-sd -L` stays on, saying the deck's TXT again as it changes: each `use=<n>` to the bridge."""
        for line in proc.stdout:
            count = use_count(line.rstrip("\n"))
            if count is not None:
                with self.lock:
                    current = self.resolving.get(deck_id) is proc
                if current:
                    self.on_use(deck_id, count)
        with self.lock:
            if self.resolving.get(deck_id) is proc:
                del self.resolving[deck_id]  # Ended by itself: `rescan()` resolves it again while it is there
        try:
            proc.wait()
        except OSError:
            pass
