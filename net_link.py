"""The bridge's side of the link over Wi-Fi (DESIGN.md §9, §10.6, §10.7; the knob's AGENT_DECK §19.9): one paired
deck found by its name, TLS with its certificate pinned, the deck's challenge answered, then the same `@deck` lines as
on the cable.

    link = NetLink(pairing.paired, pairing.load, deck_id="3f2a")  # one link per paired deck
    bridge.attach(link)                      # its records and its loss come back with the link; the bridge says
    link.start()                             # whether it is wanted and whether the cable has its deck
    link.pause(True)                         # a deck on the cable: the cable wins, and this link stands down
    link.stand_by()                          # not the active deck: `standby`, the session dropped STANDBY_KEEP_S on
    link.on_blocked = bridge.unreached       # missed as a local network refused, BLOCKED_S on: is the deck there?

A session: TLS to `<host>:<port>` from the deck's pairing — its `address` when the name does not resolve — the
certificate's SHA-256 compared with the one pinned (no CA is trusted); the deck's `agentdeck-challenge <nonce>` answered
with `agentdeck-answer <HMAC-SHA256 of the nonce under the shared key>`; its `agentdeck-ok`; then lines both ways,
written and read on one thread, as an SSL socket is no place for two. A deck wanted but not there, or a session lost,
is tried again every RETRY_S. With no `deck_id` the link serves the last deck paired, always wanted. A deck wanted and
missed only as an unreachable host or an unresolved name for BLOCKED_S asks the bridge whether the deck is there all the
same (`on_blocked`): then the bridge has lost its local network (DESIGN.md §10.6). Standard library only.
"""

from __future__ import annotations

import errno
import hashlib
import hmac
import queue
import select
import socket
import ssl
import sys
import threading
import time

from link import WIFI, Link, decode, encode

GRACE_S = 15.0       # what is held outlives a short drop this long (DESIGN.md §10.6)
RETRY_S = 5.0        # a deck not found, or a session lost, tried again this often
SETTLE_S = 2.0       # let loose by the cable going, this link waits this long first: a cable plugged in can open, close
                     # and open again within about 100 ms (the knob's AGENT_DECK §14), which would otherwise make a
                     # session for the moment between, ended at once as the cable opens again
CONNECT_S = 10.0     # the TCP connect and the TLS handshake; a dimmed deck runs slower (AGENT_DECK §14)
AUTH_S = 10.0        # the challenge, from the handshake done
STANDBY_KEEP_S = 30.0  # a deck not active keeps its session this long after its `standby`, or after it opened if it
                       # never says hello, then it is dropped: its battery is the owner's choice (DESIGN.md §10.6)
BLOCKED_S = 150.0    # a wanted deck missed only so — no route, host down, name unresolved — this long asks `on_blocked`,
                     # then again each BLOCKED_S: past the 120 s a deck's mDNS host record is cached, so a deck
                     # switched off is no longer resolved by the time the bridge looks (DESIGN.md §10.6)
LOCAL_ERRNOS = (errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN)  # a miss shaped as a local network refused
POLL_S = 0.05        # how long the thread waits on the socket before it sends what is queued
OUT_LINES = 256      # lines waiting for the deck; past it a line is dropped, as on the cable
MAX_LINE = 41 * 1024  # a line past this is dropped: the deck's longest is 40 KB (its kMaxLine)
CHALLENGE, ANSWER, AUTH_OK = b"agentdeck-challenge ", b"agentdeck-answer ", b"agentdeck-ok"
STANDBY = {"type": "standby"}  # "You are not the active deck" (DESIGN.md §10.2)


def answer(challenge_line: bytes, key_hex: str) -> bytes | None:
    """The answer to the deck's challenge line, or None when it is not one."""
    if not challenge_line.startswith(CHALLENGE):
        return None
    try:
        nonce = bytes.fromhex(challenge_line[len(CHALLENGE):].decode("ascii"))
        key = bytes.fromhex(key_hex)
    except ValueError:
        return None
    if len(nonce) != 32 or len(key) != 32:
        return None
    return ANSWER + hmac.new(key, nonce, hashlib.sha256).hexdigest().encode() + b"\n"


def pinned(der: bytes | None, fingerprint: str) -> bool:
    """Whether the certificate served is the one paired."""
    return der is not None and hmac.compare_digest(hashlib.sha256(der).hexdigest(), fingerprint)


class NetLink(Link):
    kind = WIFI
    grace_s = GRACE_S

    def __init__(self, pairings, load, on_record=None, on_open=None, on_lost=None, on_log=None,
                 deck_id: str | None = None):
        self.pairings, self.load = pairings, load  # the ids paired; one's record from the Keychain
        self.deck_id = deck_id  # The deck this link reaches; None: the last paired
        self.version = 0  # The version of the deck's hello in this session, which the bridge reads
        self.on_record, self.on_open, self.on_lost, self.on_log = on_record, on_open, on_lost, on_log
        self.path: str | None = None
        self.sock: ssl.SSLSocket | None = None
        self.out: queue.Queue[bytes] = queue.Queue(OUT_LINES)
        self.paused = False
        self.stopping = False
        self.cable_has_deck = lambda: False  # Whether the cable may have this deck now: the bridge sets it, attaching
        self.wanted = lambda: True  # Whether to look for the deck now: the bridge sets it as it attaches this
        self.drop_at: float | None = None  # time.monotonic() at which this session, its deck not active, ends
        self.loaded: tuple[str, dict | None] | None = None  # (deck id, its pairing): read once (DESIGN.md §9)
        self.told = False  # This session's deck told `standby`
        self.wake = threading.Event()
        self.settle_until = 0.0  # time.monotonic() before which this link, let loose, does not connect
        self.miss: tuple[str, int | None] | None = None  # Why the last try did not reach the deck: (why, errno)
        self.said: str | None = None  # The miss last logged: a deck not reached is said once a reason, not every try
        self.on_blocked = None  # (deck id, host, why) -> whether the bridge finds the deck there all the same
        self.unreached_since: float | None = None  # time.monotonic() of the first of the misses shaped as a local network
        self.asked_at: float | None = None  # time.monotonic() at which `on_blocked` was last asked
        self.blocked = False  # The bridge said its local network is lost: each miss no longer logged

    @property
    def connected(self) -> bool:
        return self.sock is not None

    def reachable(self) -> bool:
        """Whether its deck is paired, so this link may reach it once the cable goes."""
        ids = self.pairings()
        return self.deck_id in ids if self.deck_id else bool(ids)

    def forget(self) -> None:
        """The pairing read again at the next try: the deck paired anew."""
        self.loaded = None

    def pairing(self, deck_id: str) -> dict | None:
        """The deck's pairing, read from the Keychain once — again only after `forget()`, or after the deck served
        another certificate or refused the answer — so nothing a deck or the network does makes the link read it every
        try (DESIGN.md §9). A read that found nothing is not kept: a Keychain still locked at login, or a refused read,
        is tried again at the next try rather than leaving the deck unreachable until the bridge restarts."""
        if self.loaded is None or self.loaded[0] != deck_id:
            record = self.load(deck_id)
            if record is None:
                return None
            self.loaded = (deck_id, record)
        return self.loaded[1]

    def poke(self) -> None:
        """Look for the deck now, not at the next RETRY_S: the bridge wants it."""
        self.wake.set()

    def keep_for(self, seconds: float | None = None) -> None:
        """This session's deck is not the active one: the session ends `seconds` (STANDBY_KEEP_S) from now."""
        self.drop_at = time.monotonic() + (STANDBY_KEEP_S if seconds is None else seconds)

    def stand_by(self, again: bool = False) -> None:
        """`standby` to this session's deck — once a session, or `again` to answer its refused `use` — and the session
        dropped STANDBY_KEEP_S after it."""
        if self.sock is None or (self.told and not again):
            return
        self.told = True
        self.send(STANDBY)
        self.keep_for()

    def activate(self) -> None:
        """This session's deck is the active one: kept, and told `standby` again only after another switch."""
        self.drop_at, self.told = None, False

    def drop(self) -> None:
        """The session ended at once: a deck not active that cannot be told so (DESIGN.md §10.5)."""
        self.keep_for(0)
        self.wake.set()

    def pause(self, paused: bool) -> None:
        """A deck on the cable: this link stands down, its session closed; False: it looks for the deck again, once the
        cable has stayed gone SETTLE_S."""
        if self.paused and not paused:
            self.settle_until = time.monotonic() + SETTLE_S
        if paused:
            self.said = None  # Let loose again later, a deck still not reached is said again
            self.unreached_since = None
        self.paused = paused
        self.wake.set()

    def release(self, seconds: float) -> None:
        """The cable's port is what /release lends out; this link has none."""

    def send(self, record: dict) -> bool:
        if self.sock is None:
            return False
        try:
            self.out.put_nowait(encode(record))
        except queue.Full:
            return False
        return True

    def start(self) -> None:
        threading.Thread(target=self.run, daemon=True).start()

    def log(self, text: str) -> None:
        if self.on_log:
            self.on_log(text)

    # The session ------------------------------------------------------------------------------------------------

    @staticmethod
    def read_line(tls: ssl.SSLSocket, buf: bytearray, limit: int) -> bytes | None:
        """One line from `tls`, its line end cut; what came after it stays in `buf`. None when it ended first."""
        while b"\n" not in buf:
            if len(buf) > limit:
                return None
            chunk = tls.recv(4096)
            if not chunk:
                return None
            buf += chunk
        line, _, rest = bytes(buf).partition(b"\n")
        buf[:] = rest
        return line.rstrip(b"\r")

    def connect(self, deck_id: str, record: dict) -> tuple[ssl.SSLSocket, bytes] | None:
        """TLS to the deck, pinned, and its challenge answered: the session and what came after the deck's ok; None
        when it is not there or not the deck paired, and `miss` says why."""
        self.path = None
        try:
            raw = socket.create_connection((record["host"], record["port"]), timeout=CONNECT_S)
            self.path = f"{record['host']}:{record['port']}"
        except socket.gaierror as e:
            # The deck's `.local` name not resolved: the address it last said, when the pairing keeps one (DESIGN.md §9)
            if not record.get("address"):
                self.miss = (f"{type(e).__name__}: {e.strerror or e}", e.errno)
                return None
            try:
                raw = socket.create_connection((record["address"], record["port"]), timeout=CONNECT_S)
            except OSError as e:
                self.miss = (f"{type(e).__name__}: {e.strerror or e}", e.errno)
                return None
            self.path = f"{record['address']}:{record['port']}"
        except OSError as e:
            self.miss = (f"{type(e).__name__}: {e.strerror or e}", e.errno)
            return None
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # the pin below is the check: the deck's certificate is self-signed
        try:
            tls = context.wrap_socket(raw)
            if not pinned(tls.getpeercert(binary_form=True), record["fingerprint"]):
                self.log(f"the deck {deck_id} served another certificate: not connected")
                self.loaded = None  # Paired again since, perhaps: its pairing read again at the next try
                tls.close()
                return None
            tls.settimeout(AUTH_S)
            buf = bytearray()
            challenge = self.read_line(tls, buf, 256)
            reply = answer(challenge, record["key"]) if challenge is not None else None
            if reply is None:
                self.miss = ("no challenge from the deck", None)
                tls.close()
                return None
            tls.sendall(reply)
            if self.read_line(tls, buf, 256) != AUTH_OK:
                self.log(f"the deck {deck_id} refused the answer: not connected")
                self.loaded = None
                tls.close()
                return None
            tls.settimeout(0.0)
            return tls, bytes(buf)
        except (OSError, ssl.SSLError, ValueError) as e:
            self.miss = (f"{type(e).__name__}: {e}", getattr(e, "errno", None))
            raw.close()
            return None

    def carry(self, tls: ssl.SSLSocket, buf: bytes = b"") -> str:
        """Lines both ways on this thread until the session ends or the link stands down; `buf` what came already.
        Why it ended, for the log."""
        first = True
        while not self.stopping and not self.paused:
            if self.drop_at is not None and time.monotonic() >= self.drop_at and self.out.empty():
                return "dropped, the deck not active" if self.told else "dropped, the deck not active and not told"
            try:
                ready = first or tls.pending() > 0 or bool(select.select([tls], [], [], POLL_S)[0])
                if ready:
                    if not first:
                        chunk = tls.recv(16384)
                        if not chunk:
                            return "the deck closed it"
                        buf += chunk
                    first = False
                    while b"\n" in buf:
                        raw, buf = buf.split(b"\n", 1)
                        record = decode(raw)
                        if record is not None and self.on_record:
                            self.on_record(record)
                    if len(buf) > MAX_LINE:
                        buf = b""
                while True:
                    try:
                        data = self.out.get_nowait()
                    except queue.Empty:
                        break
                    tls.settimeout(CONNECT_S)
                    tls.sendall(data)
                    tls.settimeout(0.0)
            except ssl.SSLWantReadError:
                continue
            except (OSError, ssl.SSLError) as e:
                return f"{type(e).__name__}: {e}"
        return "stood down for the cable" if self.paused else "the bridge stopping"

    def run(self) -> None:
        while not self.stopping:
            if self.paused or self.cable_has_deck() or not self.wanted():
                self.unreached_since = None  # Not looked for: a run of misses starts again when it is
                self.wake.wait(RETRY_S)
                self.wake.clear()
                continue
            settle = self.settle_until - time.monotonic()
            if settle > 0:
                self.wake.wait(settle)  # a pause() in the wait wakes it: the cable back, this link stands down again
                self.wake.clear()
                continue
            ids = self.pairings()
            deck_id = self.deck_id or (ids[-1] if ids else None)
            record = self.pairing(deck_id) if deck_id else None
            self.miss = ("no pairing for it in the Keychain", None) if deck_id and record is None else None
            session = self.connect(deck_id, record) if record else None
            if session is None:
                self.note_miss(deck_id, record)
                self.tell_miss(deck_id)
                self.wake.wait(RETRY_S)
                self.wake.clear()
                continue
            self.miss = self.said = self.unreached_since = None
            self.blocked = False
            tls, early = session
            if self.paused or self.cable_has_deck():  # the cable opened while this one connected: the cable wins
                tls.close()
                continue
            self.drain()
            self.drop_at, self.told, self.version = None, False, 0
            self.sock = tls
            self.log(f"the deck {deck_id} reached over Wi-Fi at {self.path}")
            if self.on_open:
                self.on_open()
            why = self.carry(tls, early)
            self.sock = None
            self.drop_at, self.told = None, False
            try:
                tls.close()
            except OSError:
                pass
            self.drain()
            self.log(f"the deck {deck_id}'s Wi-Fi session ended: {why}")
            if self.on_lost:
                self.on_lost()

    def local_miss(self) -> bool:
        """Whether the last miss is shaped as a local network refused: no route, the host down, the name unresolved."""
        if self.miss is None:
            return False
        why, err = self.miss
        return err in LOCAL_ERRNOS or why.startswith("gaierror")

    def note_miss(self, deck_id: str | None, record: dict | None) -> None:
        """A run of misses shaped as a local network refused, BLOCKED_S long, asks the bridge whether the deck is there
        all the same — once each BLOCKED_S, as the bridge's check runs `dns-sd`. Any other miss ends the run: a deck
        that refuses, times out or serves another certificate is on the network."""
        if not self.local_miss() or deck_id is None or record is None or self.stopping:
            self.unreached_since = None
            return
        now = time.monotonic()
        if self.unreached_since is None:
            self.unreached_since = now
        if self.on_blocked is None or now - self.unreached_since < BLOCKED_S \
                or (self.asked_at is not None and now - self.asked_at < BLOCKED_S):
            return
        self.asked_at = now
        if self.on_blocked(deck_id, str(record.get("host", "")), self.miss[0]):
            self.blocked = True

    def tell_miss(self, deck_id: str | None) -> None:
        """Why the paired deck was not reached, logged once a reason: a try fails every RETRY_S, and the log would fill.
        `No route to host` to a deck that answers a ping from Terminal is macOS's Local Network privacy: the bridge runs
        detached, and the permission it gets is that of the app it was started from (DESIGN.md §10.6)."""
        if deck_id is None or self.miss is None or self.miss[0] == self.said or self.blocked or self.stopping:
            return  # Blocked: the bridge has said so once, and why
        why, err = self.miss
        hint = ""
        if err in (errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN) and sys.platform == "darwin":
            hint = ("; if the deck answers a ping, macOS is blocking the bridge's local network: allow it in System "
                    "Settings, Privacy & Security, Local Network, or start the bridge again from a session that has it")
        self.log(f"the deck {deck_id} not reached over Wi-Fi: {why}{hint}")
        self.said = why

    def drain(self) -> None:
        try:
            while True:
                self.out.get_nowait()
        except queue.Empty:
            pass
