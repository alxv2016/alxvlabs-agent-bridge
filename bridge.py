#!/usr/bin/env python3
"""The agent deck's bridge on the Mac: Claude Code's hooks and status line in, the deck's records out.

    bridge.py [--port 8737] [--record FILE] [--context-window 1000000] [--no-usage-cache] [--refresh-usage 3600]
              [--serial /dev/cu.usbmodem101 | --no-serial] [--hold 570]
              [--answer allow|deny SECONDS] [--plugin NAME]

Listens on 127.0.0.1 only for what hook.py forwards — POST /hook, /status, /subagent-status — runs it through
the state machine (state.py), prints each record as a JSON line on stdout and sends it to the agent deck on the
USB cable (serial_link.py), the board's own log lines on stderr. --record appends every input,
with its arrival time, to FILE as JSON lines: what replay.py plays back and scrub.py cleans for a fixture. A
recording holds prompts, commands and paths as Claude Code sent them; keep it out of the repo.

After each hook it reads the session's transcript, and a sub-agent's, from where it last stopped (transcripts.py):
their context size and a sub-agent's description, for a session in the VS Code extension, which runs no status
line. --context-window gives the window those sessions' context share is taken of, until a terminal session's
status line has told it for their model. Once a second it looks at Claude Code's state file for a new fetch of the
plan's usage (usage_cache.py), so the usage rings follow with no terminal session; while the deck is attached it has
Claude Code fetch that usage (usage_refresh.py, `claude -p /usage`): as the deck says hello, every 5 minutes while an
agent works, 2 minutes after a turn ends, as a window resets or a limit is hit, and every --refresh-usage seconds
otherwise (hourly by default, 0 never), as the VS Code extension does not save its own; --no-usage-cache leaves the file unread and refreshes nothing.

With the deck attached, each permission request is held for its answer, up to --hold seconds; Claude Code's own
prompt shows meanwhile, and whichever answers first settles it (DESIGN.md §4). A question (AskUserQuestion) is held
the same way, at its PermissionRequest, the terminal asking it meanwhile. With no
deck, or --no-serial, each goes back at once with no decision. A flasher or a monitor that locks the port as it opens
it (esptool, the ESP-IDF monitor) has it to itself until it lets go; POST /release {"seconds": N} lets go of the port
for a tool that does not lock it. Either way the bridge opens it again afterwards and sends the deck everything.

The deck's Connect, on its Wi-Fi page, sends its scan on the cable (`wifi_join`): the bridge crosses it with the Mac's
saved networks and sends the one left, with its password from the Keychain behind macOS's admin prompt (`wifi`), or
the several to pick from (`wifi_choose`), or why not (`wifi_error`) — on its own thread, so nothing waits on the prompt
(wifi.py, DESIGN.md §9). Only the cable is answered, and the password goes on it alone: never on stdout, in a log or
in --record's file.

Several decks may be paired over Wi-Fi, one active — the one the records go to — and the others on standby: the cable
wins; else the deck that last sent `use`; else, at start, the most recently used paired deck the browse finds
(browse.py, DESIGN.md §10.6, §10.7). A deck reached that is not active is told `standby` and dropped after
STANDBY_KEEP_S.

A wanted deck missed only as an unreachable host or an unresolved name for net_link.BLOCKED_S, while `dns-sd` finds it,
means this process has lost its local network — seen on a bridge hours old while a fresh one reached the deck at once,
its cause unknown: said once, in the log and in GET /health (`network_blocked`), and a bridge the plugin
started restarts itself, once no request is held, at most once each NET_RESTART_COOLDOWN_S (DESIGN.md §10.6).

It takes 127.0.0.1's port before the deck's, and goes quietly when another bridge has it: one bridge at a time.
--plugin NAME is how the Claude Code plugin's hook.py starts it: every PLUGIN_CHECK_S it reads Claude Code's own
files (plugin_state.py) and stops once the plugin, seen installed, is disabled or uninstalled, or its folder is gone
— Claude Code stops nothing it started (DESIGN.md §5). Standard library only. Ctrl-C stops it.
"""

from __future__ import annotations

import argparse
import errno
import functools
import json
import os
import re
import select
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import hook
import net_link
import pairing
import plugin_state
import state
import wifi
from browse import Browse, resolves
from link import USB, WIFI, Link
from net_link import NetLink
from serial_link import SerialLink
from state import UNKNOWN, Deck
from transcripts import Transcripts
from usage_cache import UsageCache
from usage_refresh import AFTER_TURN_S, BUSY_S, UsageRefresh

KINDS = {"/hook": "hook", "/status": "status", "/subagent-status": "subagent-status"}
MAX_INPUT = 1 << 20
DENY_MESSAGE = "Denied on the agent deck."  # What Claude is told; the turn carries on
QUESTIONS_VERSION = 2  # The deck's hello from which it takes "question" records
IDLE_VERSION = 3       # And the state "idle" and `active`
NAMED_VERSION = 4      # And names the deck: `id`, `board` and `link` (DESIGN.md §10.3)
STANDBY_VERSION = 5    # And takes `standby` and sends `use`: one active deck of several (DESIGN.md §10.5)
LISTEN_VERSION = 6     # And may say `listen`: a deck that announces and never answers (DESIGN.md §10.8)
# What a listener may count on, in `listening`'s `version`: raised only when that changes, never with each release, so
# a deck names its floor once (DESIGN.md §10.8). 1 from 0.2.32: questions to a listener alone, names at its own length.
LISTENER_VERSION = 1
VISIT_S = 60.0  # A deck to be told `standby`, or whose TXT `use` counter moved, is looked for so long (DESIGN.md §10.7)
HELLO_FIELD = re.compile(r"[a-z0-9-]{1,16}")  # A hello's names, as the deck sends them (deck_link.h kMaxHelloField)
SILENT_S = 10.0  # A cable that says no hello this long after it opens has no deck that answers on it (DESIGN.md §10.8)
PING_S = 2.0          # Both decks' kPingMs: a deck takes the bridge for gone after three missed (DESIGN.md §10.4)
DEFAULT_HOLD_S = 570  # Under hook.py's 590 s wait on a request
DEFAULT_REFRESH_S = 3600  # How often `/usage` freshens the plan's usage while the deck is attached — the developer's
                         # choice, 2026-10-29: the shares move slowly, and the resets count down from their moments
MAX_RELEASE_S = 600
MAX_SCAN = 10  # The networks a wifi_join carries at most; past them the scan is not read (DESIGN.md §9)
LIMIT_WATCH_S = 5.0  # How long a turn StopFailure ended is read on for its usage limit's line, flushed after the hook
GONE_POLL_S = 0.25  # How often a held hook is looked at, to see whether Claude Code still waits on it
ORPHAN_MARK = ".orphaned_at"  # Claude Code's mark on a version's folder an update has left behind
UPDATED = "a newer version of the plugin is installed"
FOLDER_GONE = "the plugin's folder is gone (updated or uninstalled)"
PLUGIN_CHECK_S = 10  # How often a bridge the plugin started looks whether the plugin is still installed and on
NETWORK_LOST = "the bridge has lost its local network"
NET_RESTART_COOLDOWN_S = 1800  # A bridge restarted for its lost local network does not restart again for it this soon
NET_RESTART_ENV = "DECK_BRIDGE_NET_RESTART"  # When the bridge before restarted for it, in seconds since the epoch
HERE = os.path.dirname(os.path.abspath(__file__))


def for_listener(r: dict, name_chars: int = state.NAME_CHARS) -> dict:
    """A record as a listener gets it: a request or a question without its text, which a listener never shows, and an
    agent without its model, tokens and context and with its name at the listener's own length, so every line stays
    short (DESIGN.md §10.8)."""
    if r.get("type") == "request":
        return {k: r[k] for k in ("type", "id", "agent", "tool") if k in r}
    if r.get("type") == "question":
        return {k: r[k] for k in ("type", "id", "agent", "part", "tool") if k in r}
    if r.get("type") == "agent":
        short = {k: v for k, v in r.items() if k not in ("model", "tokens", "context_pct")}  # Never spoken
        if isinstance(short.get("name"), str):
            short["name"] = state.fit(short["name"], name_chars)  # Not the active deck's length: the listener's own
        return short
    return r


def peer_gone(sock: socket.socket) -> bool:
    """Whether hook.py has gone from this connection: having sent its input it sends nothing more, so anything to read
    is the end of the stream. A hook Claude Code stopped takes the connection with it."""
    try:
        readable, _, _ = select.select([sock], [], [], 0)
        return bool(readable) and sock.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


class PluginWatch:
    """Whether the plugin that started this bridge still wants it. An uninstall only counts once the plugin has been
    seen listed, so a bridge run from a plugin folder Claude Code was pointed at (`claude --plugin-dir`) stays."""

    def __init__(self, name: str, folder: str = HERE, claude_dir: str = plugin_state.CLAUDE_DIR):
        self.name, self.folder, self.claude_dir = name, folder, claude_dir
        self.seen = False
        self.current = False  # This folder has been listed as an install

    def replaced(self) -> bool:
        """Whether an update has put another version in this one's place. Claude Code keeps the old folder, marked
        `.orphaned_at`, so its being there says nothing (DESIGN.md §5). A folder never listed and never marked is
        one Claude Code was pointed at, `claude --plugin-dir`, and is left running."""
        paths = plugin_state.install_paths(self.name, self.claude_dir)
        if not paths:
            return False
        if os.path.realpath(self.folder) in paths:
            self.current = True
            return False
        return self.current or os.path.exists(os.path.join(self.folder, ORPHAN_MARK))

    def gone(self) -> str | None:
        """Why the bridge should stop, or None."""
        if not os.path.isdir(self.folder):
            return FOLDER_GONE
        listed = plugin_state.installs(self.name, self.claude_dir)
        if listed is None:
            return None
        if listed:
            self.seen = True
        if not self.seen:
            return None
        if not listed:
            return "the plugin was uninstalled"
        if not plugin_state.enabled(self.name, self.claude_dir):
            return "the plugin was disabled"
        if self.replaced():
            return UPDATED
        return None


def successor(why: str, name: str, own: str = HERE, claude_dir: str = plugin_state.CLAUDE_DIR) -> str | None:
    """The folder whose bridge takes over from one stopping for `why`, or None: an update hands the deck to the new
    version at once, not at the next hook, which may be long in coming (DESIGN.md §5). A plugin disabled or
    uninstalled hands over to nothing. A bridge that lost its local network hands over to the listed version, its own
    while it is listed."""
    if why not in (UPDATED, FOLDER_GONE, NETWORK_LOST):
        return None
    if not plugin_state.installed(name, claude_dir) or not plugin_state.enabled(name, claude_dir):
        return None
    folder = plugin_state.current_folder(name, own, claude_dir)
    if why == NETWORK_LOST:  # The same version again, a process of its own (DESIGN.md §10.6)
        return folder if os.path.isfile(os.path.join(folder, "bridge.py")) else None
    if os.path.realpath(folder) == os.path.realpath(own) or not os.path.isfile(os.path.join(folder, "bridge.py")):
        return None
    return folder


def stop_reason(bridge, gone: str | None) -> str | None:
    """Why the ticker stops the bridge now, given what the plugin's watch says (`gone`): that, or the local network
    lost and a restart wanted. A stop that starts another bridge waits: never out from under an answer, as the next
    look finds the request settled, and never while the port is lent out, which the new bridge would take from the
    flasher — the watch says it again at its next look (DESIGN.md §5, §10.6)."""
    why = gone
    if why is None and bridge.restart_wanted:
        why = NETWORK_LOST
    if why in (UPDATED, NETWORK_LOST) and (bridge.holding() or bridge.lent()):
        return None
    return why


class Bridge:
    def __init__(self, record_path: str | None, out=sys.stdout, context_window: int | None = None,
                 usage_cache: UsageCache | None = None, hold_s: float = 0, quiet: bool = False):
        self.deck = Deck(context_window)
        self.hold_s = hold_s
        self.stand_in: tuple[str, float] | None = None  # --answer: "allow" or "deny" after so many seconds
        self.waiting: dict[int, list] = {}  # request id -> [threading.Event, "allow" | "deny" | answers | None]
        self.transcripts = Transcripts()
        self.watched: dict[int, dict] = {}  # request id -> the hook that opened it, for its transcript
        self.turns: dict[tuple, dict] = {}  # (session, agent) -> what its last hook says of its transcript
        self.limit_watch: dict[tuple, tuple] = {}  # (session, agent) -> (its StopFailure, read on until), DESIGN.md §3
        self.usage_cache = usage_cache
        # Reentrant: a send that fails under it closes the link, whose on_lost takes it on the same thread.
        self.lock = threading.RLock()
        self.out = out
        self.quiet = quiet  # no record on stdout: a login agent's log stays small
        self.record = open(record_path, "a", encoding="utf-8") if record_path else None
        self.link: Link | None = None   # The link the deck talks on now: the last to open, the cable first
        self.links: list[Link] = []
        self.named: dict | None = None  # The attached deck's `id`, `board` and `link`, from a version 4 hello
        self.refresh: UsageRefresh | None = None  # Keeps the plan's usage fresh: asked as turns end and the deck connects
        self.said = ""  # What the log last said of the deck's names
        self.lost_count = 0  # Each loss and each hello counts one: a grace let go only if nothing came since
        self.mac = wifi.Mac()  # What the deck's Connect asks macOS; a fake in the tests
        self.wifi_lock = threading.Lock()
        self.wifi_thread: threading.Thread | None = None  # The lookup running, or None
        self.wifi_offered: list[str] = []  # The last join's networks the Mac knows: the only ones a pick may name
        self.wifi_secure: dict[str, bool] = {}  # Each scanned network's `secure`, from the last join
        self.pair_key: str | None = None  # The shared key sent with the last network, until the deck says where it is
        self.pairing_run = subprocess.run  # What writes the Keychain's pairing item; a fake in the tests
        # Several decks, one active (DESIGN.md §10.6) ------------------------------------------------------------
        self.paired = pairing.paired  # The paired decks' ids, the one used most recently last
        self.net_factory = None  # Makes the Wi-Fi link to one paired deck (main sets it); None: the links attached only
        self.browse: Browse | None = None  # The paired decks on the network, where dns-sd is
        self.chosen: str | None = None  # The paired deck to be active: the cable's, the last to send `use`, or the pick
        self.cable_id: str | None = None  # The deck the cable's hello named, while the cable is open
        self.cable_known = False  # The cable's hello read: its deck named, or an older one with no Wi-Fi
        self.cable_link = None  # The cable's link, once it has opened
        self.cable_opened_at = 0.0  # When it last opened
        self.cable_heard = False  # A hello read on it since it opened, a listener's included
        self.cable_silent = False  # No hello SILENT_S after it opened: no deck that answers on it (§10.8)
        self.before_cable: str | None = None  # The deck chosen as the cable opened, to be told `standby`
        self.on_standby: set[str] = set()  # The decks told `standby` and not active since
        self.present: set[str] = set()  # The paired decks the browse sees on the network
        self.uses: dict[str, int] = {}  # Each present deck's TXT `use` counter as last seen
        self.visits: dict[str, float] = {}  # Deck id -> time.monotonic() until which it is looked for, to be told
        self.versions: dict[str, int] = {}  # Each deck's version from its last hello, by id
        self.switching: tuple[str, str | None] | None = None  # A `use` taken, before its hello: (its id, chosen before)
        self.used_at: dict[str, float] = {}  # Deck id -> time.monotonic() of its last visit at a TXT `use` change
        # The local network lost (DESIGN.md §10.6) ------------------------------------------------------------------
        self.probe = resolves  # Whether mDNSResponder finds a deck's name: (host) -> its address or None; a fake in tests
        self.network_lost: dict | None = None  # Said once: the deck, since when, why, and whether the bridge restarts
        self.may_restart = False  # main sets it: started by the plugin, and not restarted for this lately
        self.restarted_at: float | None = None  # When the bridge before this one restarted for it, from NET_RESTART_ENV
        self.restart_wanted = False  # The ticker restarts the bridge once no request is held
        # Decks that only listen (DESIGN.md §10.8) ----------------------------------------------------------------------
        self.listeners: set = set()  # The links whose deck said `listen` in its hello: sent every record, held nothing
        self.listener_ids = pairing.listeners  # The paired decks known to listen; a fake in the tests
        self.cable_listener: str | None = None  # The listener on the cable, by id ("" unnamed), while it is there
        self.cable_names: dict | None = None  # The names the cable's last hello gave, listener or not: whom to pair
        self.before_link: Link | None = None  # The bridge's link as the cable opened: given back if a listener is there

    # The deck on the cable --------------------------------------------------------------------------------------

    def attach(self, link: Link) -> None:
        """A link the deck may talk on, the first the bridge's link until another opens. Its records, its opening and
        its loss come back with the link: only the cable's word reads the Keychain, and only the link the deck was on
        says how long to wait for it."""
        self.links.append(link)
        if self.link is None:
            self.link = link
        if hasattr(link, "cable_has_deck"):
            link.cable_has_deck = functools.partial(self.cable_has, link)  # It waits while the cable has its deck
        if hasattr(link, "wanted"):
            link.wanted = functools.partial(self.wanted, link)  # It looks for its deck only while the bridge wants it
        if hasattr(link, "on_blocked"):
            link.on_blocked = functools.partial(self.unreached, link)  # Its deck missed as a local network refused
        link.on_record = functools.partial(self.on_record, source=link)
        link.on_open = functools.partial(self.on_open, source=link)
        link.on_lost = functools.partial(self.on_lost, source=link)

    def cable_open(self) -> bool:
        """Whether a cable link has a deck that answers: a listener on the cable wins nothing, nor a cable that said no
        hello SILENT_S after it opened (DESIGN.md §10.8)."""
        return not self.cable_silent and any(getattr(link, "kind", "") == USB and link.connected
                                             and link not in self.listeners for link in self.links)

    def attached(self) -> bool:
        """Whether any deck hears the bridge — the active one or a listener: the plan's usage is kept fresh for either."""
        return self.device_ready() or any(link.connected for link in list(self.listeners))

    def cable_has(self, link) -> bool:
        """Whether the deck on the cable may be `link`'s: the cable open, and its hello not yet read, or naming that
        deck, or its names unreadable. A link with no `deck_id` is the last deck paired, whichever it is."""
        if not self.cable_open():
            return False
        deck_id = getattr(link, "deck_id", None)
        return deck_id is None or not self.cable_known or self.cable_id == deck_id

    def net_links(self) -> list:
        return [link for link in self.links if getattr(link, "kind", "") == WIFI]

    def link_of(self, deck_id: str | None):
        return next((link for link in self.net_links() if getattr(link, "deck_id", None) == deck_id), None) \
            if deck_id else None

    def ensure_links(self) -> None:
        """A Wi-Fi link for each paired deck, made as it is paired (`net_factory`); the browse told of one new."""
        if self.net_factory is None:
            return
        made = False
        with self.lock:
            have = {getattr(link, "deck_id", None) for link in self.net_links()}
            for deck_id in self.paired():
                if deck_id in have:
                    continue
                link = self.net_factory(deck_id)
                self.attach(link)
                if self.cable_has(link):
                    link.pause(True)  # Let loose with the others as the cable goes, once it has stayed gone
                link.start()
                made = True
        if made and self.browse is not None:
            self.browse.rescan()

    def pick(self) -> str | None:
        """The deck to make active with none chosen: the most recently used paired deck the browse sees, else the most
        recently used paired deck (DESIGN.md §10.6)."""
        listening = set(self.listener_ids())
        ids = [i for i in self.paired() if i not in listening]  # A listener is never the active deck
        seen = [i for i in ids if i in self.present]
        return (seen or ids or [None])[-1]

    def wanted(self, link) -> bool:
        """Whether `link` should look for its deck now: one to be told `standby` or to take its `use`; the chosen
        deck, or with none chosen the pick, while the cable has no deck."""
        deck_id = getattr(link, "deck_id", None)
        if deck_id is None:
            return True
        if deck_id not in self.paired():
            return False  # Its pairing gone from paired.json: its link idles
        if deck_id in self.listener_ids():
            return deck_id != self.cable_listener  # Always looked for, but not while it listens on the cable
        with self.lock:
            if self.visits.get(deck_id, 0.0) > time.monotonic():
                return True
            if self.cable_open():
                return False
            return deck_id == (self.chosen if self.chosen is not None else self.pick())

    def leads(self, link) -> bool:
        """Whether a Wi-Fi link's deck is the one to be active: no cable, and it is chosen, or none is."""
        deck_id = getattr(link, "deck_id", None)
        if deck_id is None:
            return True
        if deck_id in self.listener_ids():
            return False
        return not self.cable_open() and self.chosen in (None, deck_id)

    def visit(self, deck_id: str | None, any_version: bool = False) -> None:
        """`deck_id` looked for, to be told `standby` — or to take the `use` its TXT announced. A deck whose last hello
        was older than version 5 is not looked for to be told: it never takes `standby`."""
        link = self.link_of(deck_id)
        if link is None or link.connected or deck_id in self.listener_ids():
            return  # A listener is never told `standby`: its link looks for it anyway
        with self.lock:
            if not any_version and self.versions.get(deck_id, STANDBY_VERSION) < STANDBY_VERSION:
                return
            self.visits[deck_id] = time.monotonic() + VISIT_S
        if hasattr(link, "poke"):
            link.poke()

    def tell_others(self, active: str | None, also: str | None = None) -> None:
        """Another deck active: those on the network that may not know it — and `also`, the one active before — are
        reached to be told `standby`."""
        with self.lock:
            ids = (set(self.present) | {also}) - {active, None} - self.on_standby
        for deck_id in sorted(ids):
            self.visit(deck_id)

    def tell_standby(self, link) -> None:
        """`link`'s deck is not the active one: `standby`, its session dropped STANDBY_KEEP_S on — or, older than
        version 5, the session dropped at once, as it never takes `standby` (DESIGN.md §10.5)."""
        deck_id = getattr(link, "deck_id", None)
        if link in self.listeners or (deck_id is not None and deck_id in self.listener_ids()):
            return  # A listener is never told `standby` and never dropped for it (DESIGN.md §10.8)
        if not getattr(link, "version", 0):
            # Its hello not yet read this session: it is told at its hello, which finds it not the active deck.
            if hasattr(link, "keep_for"):
                link.keep_for()
            return
        if getattr(link, "version", 0) >= STANDBY_VERSION:
            if hasattr(link, "stand_by"):
                link.stand_by()
            with self.lock:
                if deck_id:
                    self.on_standby.add(deck_id)
        elif hasattr(link, "drop"):
            link.drop()

    def device_ready(self) -> bool:
        return self.link is not None and self.link.connected

    def on_open(self, source: Link | None = None) -> None:
        """A link opened to the deck: it is the bridge's link now, and asks the deck to say hello. The deck may still
        be booting and miss this — then its own hello at start does the asking — so the snapshot waits for the deck's
        hello, sent once it listens. The cable wins: a deck on it stands the Wi-Fi link down — a session up to a deck
        named waits for the cable's hello, which says whether it is that deck's (`cable_said`, DESIGN.md §10.6)."""
        source = source if source is not None else self.link
        if getattr(source, "kind", "") != USB:
            self.network_back()
            if self.cable_has(source):
                if hasattr(source, "pause"):
                    source.pause(True)  # Opened as the cable did: the cable wins, and this one stands down
                return
            deck_id = getattr(source, "deck_id", None)
            if deck_id is not None and deck_id in self.listener_ids():
                source.send({"type": "hello"})  # A listener: its hello brings `listening` and the snapshot
                return
            with self.lock:  # The check and the switch as one: two sessions opening at once make one active
                if not self.leads(source):
                    # Another deck is active: this one is asked its hello, which says whether it takes `standby`; it
                    # is dropped STANDBY_KEEP_S on whatever it says (DESIGN.md §10.6).
                    self.visits.pop(deck_id, None)
                    if hasattr(source, "keep_for"):
                        source.keep_for()
                    source.send({"type": "hello"})
                    return
                old, self.link = self.link, source
                self.before_link = old  # Given back if this deck says it only listens
                picked = self.chosen is None and deck_id is not None
                if deck_id is not None:
                    self.chosen = deck_id
                    self.visits.pop(deck_id, None)
                    self.on_standby.discard(deck_id)
                if hasattr(source, "activate"):
                    source.activate()
                if old is not None and old is not source and getattr(old, "kind", "") == WIFI and old.connected:
                    self.tell_standby(old)
            source.send({"type": "hello"})
            if picked:
                self.tell_others(deck_id)  # The startup pick: the others on the network are told
            return
        with self.lock:
            self.before_cable = self.chosen
            if self.link is not source:
                self.before_link = self.link  # Given back if the cable's deck says it only listens
            self.link = source
            self.cable_id, self.cable_known = None, False
            self.cable_link, self.cable_opened_at = source, time.time()
            self.cable_heard = self.cable_silent = False
        for other in self.links:
            # A Wi-Fi session up to a deck named stays until the cable's hello says whose deck it has: ended only if it
            # is that deck's; another's is switched to `standby` (`cable_said`), not dropped and reached again.
            if other is not source and hasattr(other, "pause") \
                    and not (other.connected and getattr(other, "deck_id", None) is not None):
                other.pause(True)
        source.send({"type": "hello"})

    def send_snapshot(self) -> None:
        with self.lock:
            for r in self.deck.snapshot(time.time()):
                self.link.send(r)

    def on_record(self, r: dict, source: Link | None = None) -> None:
        if r.get("type") == "hello":
            if source is not None and not source.connected:
                return  # A line read before its link closed: the deck is gone, whatever it said then
            version = r["version"] if isinstance(r.get("version"), int) and not isinstance(r["version"], bool) else 0
            kind = getattr(source if source is not None else self.link, "kind", "")
            deck_id = getattr(source, "deck_id", None)
            if source is not None:
                source.version = version
            was_silent = False
            if kind == USB:
                with self.lock:
                    was_silent, self.cable_silent, self.cable_heard = self.cable_silent, False, True
            if source is not None and version >= LISTEN_VERSION and r.get("listen") is True:
                self.listen_hello(r, version, source)
                return
            if was_silent:
                # A deck that answers on the cable after all: the Wi-Fi links stand down as they did at its open
                with self.lock:
                    if self.link is not source:
                        self.before_link = self.link
                for other in self.links:
                    if other is not source and hasattr(other, "pause") \
                            and not (other.connected and getattr(other, "deck_id", None) is not None):
                        other.pause(True)
            if source in self.listeners:  # It listened before and answers now: a deck like any other
                with self.lock:
                    self.listeners.discard(source)
                if deck_id is not None:
                    pairing.mark_listener(deck_id, False)
            if deck_id is not None:
                with self.lock:
                    self.versions[deck_id] = version
            with self.lock:  # The check and the switch as one: two hellos at once leave one deck active
                old, switch = None, kind == USB  # The deck speaks on this link: the cable always
                if source is not None and source is not self.link and kind != USB:
                    if deck_id is not None and not self.leads(source):
                        self.tell_standby(source)  # Not the active deck: `standby` and nothing else (DESIGN.md §10.4)
                        return
                    # The deck chosen by its `use`, or the one active back; the last deck paired while none is open.
                    switch = deck_id is not None or not getattr(self.link, "connected", False)
                    old = self.link if switch else None
                if source is not None and source is not self.link and switch:
                    self.link = source
                if self.switching is not None and self.switching[0] == deck_id:
                    self.switching = None  # The switch made: the hello below cancels a grace running for the one before
                if old is not None and old is not source and getattr(old, "kind", "") == WIFI:
                    if old.connected:
                        self.tell_standby(old)  # Switched away from: told so (DESIGN.md §10.6)
                    else:
                        self.visit(getattr(old, "deck_id", None))
            if self.refresh is not None:
                self.refresh.ask()  # The deck back: its usage as of now, not as of the last hourly run
            with self.lock:
                self.lost_count += 1  # Back within a grace: what is held stays held, and goes out in the snapshot
                self.deck.asks_questions = version >= QUESTIONS_VERSION
                self.deck.shows_idle = version >= IDLE_VERSION
                self.deck.take_body(r.get("body"))  # Before the snapshot: held requests go at the deck's size
                self.deck.take_names(r.get("name"))  # And every agent's name at the deck's length
                self.name_deck(r, version, kind)
            if kind == USB:
                self.cable_said(version)
            self.send_snapshot()  # The deck started, came back, or was asked: everything, after a reset
        elif r.get("type") == "use":
            self.use(source)
        elif r.get("type") == "decision" and isinstance(r.get("id"), int):
            self.decide(r["id"], bool(r.get("allow")))
            to = source if source is not None else self.link
            if to:
                to.send({"type": "ack", "id": r["id"]})  # To the deck that answered, active or not
        elif r.get("type") == "answer" and isinstance(r.get("id"), int):
            part, chosen = r.get("part"), r.get("chosen")
            if isinstance(part, int) and isinstance(chosen, int):
                self.answer(r["id"], part, chosen)
                to = source if source is not None else self.link
                if to:
                    to.send({"type": "ack", "id": r["id"], "part": part})
        # Only the cable's word: nothing on the network may make the bridge read the Keychain (DESIGN.md §9).
        elif r.get("type") in ("wifi_join", "wifi_pick") and getattr(source, "kind", "") == USB:
            (self.wifi_join if r["type"] == "wifi_join" else self.wifi_pick)(r)
        # Where a paired deck is on the network, from the cable alone: it says which certificate to pin.
        elif r.get("type") == "wifi_status" and getattr(source, "kind", "") == USB:
            self.wifi_status(r)

    def name_deck(self, r: dict, version: int, kind: str = USB) -> None:
        """The deck's names from its hello, version 4 on; an older deck has none. Logged as they change. On the cable
        alone: a deck paired is the chosen one and moved last in the paired ids, and a deck the Keychain holds a
        pairing for is remembered as paired, for the link over Wi-Fi to look for it (DESIGN.md §9)."""
        fields = ("id", "board", "link")
        named = None
        if version >= NAMED_VERSION and all(isinstance(r.get(f), str) and HELLO_FIELD.fullmatch(r[f]) for f in fields):
            named = {f: r[f] for f in fields}
        self.named = named
        if named:
            said = f"{named['board']} {named['id']} on {named['link']}"
        else:
            said = "its names unreadable" if version >= NAMED_VERSION else "with no name, an older deck"
        if said != self.said:
            self.said = said  # Once a change: a reconnect, a reset or a /release says the same again
            print(f"bridge: the deck says hello {version}, {said}", file=sys.stderr)
            # Only the cable's word reads the Keychain: never a hello over Wi-Fi (DESIGN.md §9).
            if named and kind == USB and named["id"] not in self.paired() \
                    and pairing.load(named["id"], run=self.pairing_run):
                pairing.remember(named["id"])
        if named and kind == USB and named["id"] in self.paired():
            pairing.remember(named["id"])  # Used last: the pick at the next start (DESIGN.md §10.6)
            self.chosen = named["id"]
            self.visits.pop(named["id"], None)
            self.on_standby.discard(named["id"])

    def listen_hello(self, r: dict, version: int, source) -> None:
        """A deck that only listens said hello (DESIGN.md §10.8): `listening`, then the snapshot, and every record from
        then on — but nothing is held for it, it is never the active deck and never told `standby`. On the cable it
        wins nothing: the link the bridge had before the cable opened is its link again, and the Wi-Fi links let loose."""
        kind = getattr(source, "kind", "")
        fields = ("id", "board", "link")
        named = {f: r[f] for f in fields} if all(isinstance(r.get(f), str) and HELLO_FIELD.fullmatch(r[f])
                                                 for f in fields) else None
        deck_id = named["id"] if named else None
        named_chars = r.get("name")
        source.name_chars = min(named_chars, state.MAX_NAME_CHARS) if isinstance(named_chars, int) \
            and not isinstance(named_chars, bool) and named_chars > 0 else state.NAME_CHARS
        with self.lock:
            self.listeners.add(source)
            if hasattr(source, "activate"):
                source.activate()  # Reached as a deck to be told `standby` before its hello said otherwise: kept
            if kind == USB:
                self.cable_names = named
                self.cable_listener = deck_id or ""
                self.cable_id, self.cable_known = None, False
            if deck_id is not None and self.chosen == deck_id:
                self.chosen = None  # Taken for the active deck as it opened: it never is
            given = self.give_back(source)
        if deck_id is not None:
            pairing.mark_listener(deck_id, True)
            if kind == USB and deck_id not in self.paired() and pairing.load(deck_id, run=self.pairing_run):
                pairing.remember(deck_id)  # Paired before: its Wi-Fi link looks for it once the cable goes
        said = f"{named['board']} {named['id']} on {named['link']}" if named else "its names unreadable"
        print(f"bridge: a deck that only listens says hello {version}, {said}", file=sys.stderr)
        self.after_give_back(source, given)
        if self.refresh is not None:
            self.refresh.ask()
        with self.lock:
            # The confirmation, with what the listener may count on: a bridge before it sends `reset` straight away
            source.send({"type": "listening", "version": LISTENER_VERSION})
            for rec in self.deck.snapshot(time.time()):
                source.send(for_listener(rec, source.name_chars))

    def give_back(self, source) -> tuple:
        """Under the lock: `source`, made the bridge's link as it opened, has no deck that answers — the link before it
        is the link again, or none. What is held goes back to the terminal when no deck is left to answer it."""
        if self.link is not source:
            return False, None, 0, []
        before = self.before_link
        self.link = before if before is not None and before not in self.listeners else None
        back = self.link if self.link is not None and self.link.connected else None
        count, held = 0, []
        if back is None and self.waiting:
            self.lost_count += 1  # Held while it looked like a deck that answers: nothing can answer them now
            count, held = self.lost_count, list(self.waiting)
        return True, back, count, held

    def after_give_back(self, source, given: tuple) -> None:
        """Outside the lock, after give_back: the Wi-Fi decks looked for again when the cable has none that answers, the
        link given back asked its hello, or what was held let go."""
        gave_back, back, count, held = given
        if getattr(source, "kind", "") == USB:
            for other in self.net_links():
                if hasattr(other, "pause"):
                    other.pause(False)  # The cable has no deck that answers: the Wi-Fi decks are looked for again
        if back is not None:
            back.send({"type": "hello"})  # Its hello brings the snapshot: what came while the cable had the link
        elif held:
            self.let_go(count, held)
        if gave_back and back is None:
            for other in self.net_links():
                if other is not source and hasattr(other, "poke"):
                    other.poke()  # The deck that answers, if any, is looked for now

    def check_cable(self, now: float) -> None:
        """A cable open SILENT_S with no hello has no deck that answers — a board whose deck is off, or no deck at all:
        it gives the link back as a listener's hello would, so it holds nothing and stands no Wi-Fi deck down. A hello
        later takes the cable again (DESIGN.md §10.8)."""
        with self.lock:
            cable = self.cable_link
            if cable is None or not cable.connected or self.cable_heard or self.cable_silent \
                    or cable in self.listeners or now - self.cable_opened_at < SILENT_S:
                return
            self.cable_silent = True
            given = self.give_back(cable)
        print(f"bridge: no hello on the cable in {SILENT_S:.0f} s: no deck that answers on it", file=sys.stderr)
        self.after_give_back(cable, given)

    def cable_said(self, version: int) -> None:
        """The cable's hello read: which deck it has. Its deck's Wi-Fi session ends; the Wi-Fi links of the other decks
        are let loose, a session up to one kept and told `standby` — not dropped and reached again — and the decks that
        may not know the cable has it — the one chosen before, those on the network — are told `standby`. With its
        names unreadable, every Wi-Fi link stands down, as any could be its (DESIGN.md §10.6)."""
        with self.lock:
            self.cable_id = self.named["id"] if self.named else None
            self.cable_known = version < NAMED_VERSION or self.named is not None
            known, cable_id, before = self.cable_known, self.cable_id, self.before_cable
        for link in self.net_links():
            deck_id = getattr(link, "deck_id", None)
            if deck_id is None or not hasattr(link, "pause"):
                continue  # Stood down as the cable opened: it may be the cable's deck, whichever that is
            if not known or deck_id == cable_id:
                if link.connected:
                    link.pause(True)  # The cable's deck, or perhaps: its Wi-Fi session ends, the cable wins
                continue
            link.pause(False)
            if link.connected:
                self.tell_standby(link)  # Another deck's session, kept: on standby while the cable has its deck
        if known:
            self.tell_others(cable_id, also=before)

    def use(self, source) -> None:
        """A deck's `use`: make it the active deck. Taken from the cable or an authenticated Wi-Fi session only; it
        never pairs and never reads the Keychain. The cable wins; a switch is not a loss — what is held stays held, the
        deck chosen gets the bridge's hello, and its hello the snapshot (DESIGN.md §10.6)."""
        if source is None or not source.connected or source in self.listeners:
            return  # A deck that only listens is never the active deck, whatever it sends (DESIGN.md §10.8)
        if getattr(source, "kind", "") == USB:
            with self.lock:
                self.link = source
                cable_id = self.cable_id
            if cable_id and cable_id in self.paired():
                pairing.remember(cable_id)
                with self.lock:
                    self.chosen = cable_id
            source.send({"type": "hello"})
            return
        deck_id = getattr(source, "deck_id", None)
        if self.cable_has(source):
            if hasattr(source, "pause"):
                source.pause(True)
            return
        if self.cable_open():
            print(f"bridge: the deck {deck_id} asked to be the active deck: the cable has one", file=sys.stderr)
            if hasattr(source, "stand_by"):
                source.stand_by(again=True)  # The cable wins: its `use` answered (DESIGN.md §10.6)
            with self.lock:
                if deck_id:
                    self.on_standby.add(deck_id)
            return
        with self.lock:
            if hasattr(source, "activate"):
                source.activate()
            if source is self.link:
                source.send({"type": "hello"})  # Already active: its hello brings the snapshot again
                return
            # The switch is made at its hello, which cancels a grace running for the deck before; lost first, the choice
            # goes back (`on_lost`).
            if deck_id is not None:
                before = self.switching[1] if self.switching is not None else self.chosen
                self.switching = (deck_id, before)
                self.chosen = deck_id
                self.visits.pop(deck_id, None)
                self.on_standby.discard(deck_id)
        if deck_id is not None and deck_id in self.paired():
            pairing.remember(deck_id)  # Used last: the pick at the next start
        print(f"bridge: the deck {deck_id} is the active deck now, at its use", file=sys.stderr)
        source.send({"type": "hello"})  # Its hello makes it the bridge's link, and brings the snapshot

    def on_lost(self, source: Link | None = None) -> None:
        """The deck gone — unplugged, reset, or the port lent out. On the cable nothing will answer what is held, so
        it goes back at once; on a link with a grace it is kept that long for the deck to come back (DESIGN.md
        §10.6). The cable going with the chosen deck's Wi-Fi session still up makes that session the link again, what
        is held kept. A link the deck was not on going changes nothing, nor does a listener going (§10.8)."""
        if source is not None and source in self.listeners:
            with self.lock:
                self.listeners.discard(source)
                if getattr(source, "kind", "") == USB:
                    self.cable_listener, self.cable_names = None, None
                    deck_id = None
                else:
                    deck_id = getattr(source, "deck_id", None)
            print("bridge: a deck that only listens went" + (f": {deck_id}" if deck_id else ""), file=sys.stderr)
            if getattr(source, "kind", "") == USB:
                for other in self.net_links():
                    if hasattr(other, "poke"):
                        other.poke()  # Its Wi-Fi link may look for it now
            return
        if source is not None and self.link is not None and source is not self.link:
            deck_id = getattr(source, "deck_id", None)
            with self.lock:
                if self.switching is not None and self.switching[0] == deck_id:
                    # Its `use` taken, it went before its hello: the deck chosen before is so again, its grace running
                    self.chosen, self.switching = self.switching[1], None
                    restored = self.chosen
                else:
                    return
            print(f"bridge: the deck {deck_id} went before its hello: the deck {restored} stays the active one",
                  file=sys.stderr)
            other = self.link_of(restored)
            if other is not None and hasattr(other, "poke"):
                other.poke()
            return
        # Only to the cable: another deck's session is never made active by a loss (DESIGN.md §10.6).
        fallback = next((other for other in self.links if other is not source and other is not self.link
                         and other.connected and getattr(other, "kind", "") == USB), None)
        if fallback is not None:
            # Another link still has the deck — the cable, as the Wi-Fi session stands down for it: the bridge's link
            # now, nothing let go, and the deck asked to say hello on it.
            with self.lock:
                self.link = fallback
            fallback.send({"type": "hello"})
            return
        cable_id = None
        if getattr(source, "kind", "") == USB:
            with self.lock:
                cable_id = self.cable_id if self.cable_known else None
                self.cable_id, self.cable_known = None, False
            for other in self.links:
                if other is not source and hasattr(other, "pause"):
                    other.pause(False)  # Off the cable: the Wi-Fi link looks for the deck
            with self.lock:
                # The chosen deck's Wi-Fi session kept through the cable, still up: the bridge's link again, its hello
                # asked — the deck it was, not a switch.
                back = next((other for other in self.net_links() if other.connected and self.leads(other)
                             and getattr(other, "deck_id", None) is not None), None)
                if back is not None:
                    self.link = back
                    if hasattr(back, "activate"):
                        back.activate()
                    if getattr(back, "deck_id", None):
                        self.on_standby.discard(back.deck_id)
            if back is not None:
                back.send({"type": "hello"})  # Its hello brings the snapshot; what is held stays held
                return
        with self.wifi_lock:
            self.wifi_offered, self.wifi_secure = [], {}  # A deck back asks again with a scan of its own
            self.pair_key = None  # And is paired again with the next network it is sent
        grace = getattr(source, "grace_s", 0) or 0
        if getattr(source, "kind", "") == USB:
            # The cable pulled to leave the desk: a deck paired for Wi-Fi gets that link's grace to come back on it,
            # what is held kept for it (DESIGN.md §10.6).
            for other in self.links:
                if other is not source and hasattr(other, "reachable") and other.reachable() \
                        and (cable_id is None or getattr(other, "deck_id", None) in (None, cable_id)):
                    grace = max(grace, getattr(other, "grace_s", 0) or 0)
        with self.lock:
            self.lost_count += 1
            count, held = self.lost_count, list(self.waiting)
            if grace > 0:
                timer = threading.Timer(grace, self.let_go, (count, held))
                timer.daemon = True
                timer.start()
                return
            self.let_go(count, held)

    def let_go(self, count: int, held: list[int]) -> None:
        """What was held at loss `count` goes back to the terminal, unless the deck said hello again since. A hold
        begun after the loss keeps its own end."""
        with self.lock:
            if count != self.lost_count:
                return
            self.deck.asks_questions = False
            self.deck.take_body(None)  # The next deck says its own
            self.named = None
            for rid in held:
                waiter = self.waiting.get(rid)
                if waiter is not None:
                    waiter[0].set()

    # Joining a network from the deck (DESIGN.md §9) ------------------------------------------------------------

    def wifi_join(self, r: dict) -> None:
        """The deck's scan: the networks the Mac knows too are looked up on a thread of their own. Ignored while a
        lookup runs — the admin prompt may be up."""
        names, rssi, secure = r.get("names"), r.get("rssi"), r.get("secure")
        if not isinstance(names, list):
            return
        rssi = rssi if isinstance(rssi, list) else []
        secure = secure if isinstance(secure, list) else []
        scan: list[tuple[str, int, bool]] = []
        for i, name in enumerate(names[:MAX_SCAN]):
            if not isinstance(name, str) or not name or any(name == s[0] for s in scan):
                continue
            level = rssi[i] if i < len(rssi) and isinstance(rssi[i], int) and not isinstance(rssi[i], bool) else 0
            locked = secure[i] if i < len(secure) and isinstance(secure[i], bool) else True  # Unknown: ask the Keychain
            scan.append((name, level, locked))
        self.wifi_start(self.wifi_joined, scan)

    def wifi_pick(self, r: dict) -> None:
        """The network picked on the deck from a wifi_choose: only one that was offered, else not_in_reach."""
        name = r.get("name")
        with self.wifi_lock:
            offered = isinstance(name, str) and name in self.wifi_offered
        if not offered:
            self.wifi_send({"type": "wifi_error", "reason": wifi.NOT_IN_REACH})
            return
        self.wifi_start(self.wifi_send_network, name)

    def wifi_start(self, work, arg) -> bool:
        """`work(arg)` on a daemon thread, unless a lookup already runs; whether it started."""
        with self.wifi_lock:
            if self.wifi_thread is not None and self.wifi_thread.is_alive():
                return False
            self.wifi_thread = threading.Thread(target=self.wifi_run, args=(work, arg), daemon=True)
            self.wifi_thread.start()
        return True

    def wifi_run(self, work, arg) -> None:
        try:
            work(arg)
        except Exception as e:  # Its kind alone: a traceback or a message here could carry a name or the password
            print(f"bridge: the Wi-Fi lookup failed: {type(e).__name__}", file=sys.stderr)
            self.wifi_send({"type": "wifi_error", "reason": wifi.NO_PASSWORD})

    def wifi_joined(self, scan: list[tuple[str, int, bool]]) -> None:
        """On the lookup's thread: the scan crossed with the Mac's saved networks — none, one, or several to pick."""
        both = wifi.candidates([s[0] for s in scan], self.mac.saved())
        with self.wifi_lock:
            self.wifi_offered = both
            self.wifi_secure = {s[0]: s[2] for s in scan}
        if not both:
            self.wifi_send({"type": "wifi_error", "reason": wifi.NOT_IN_REACH})
        elif len(both) == 1:
            self.wifi_send_network(both[0])
        else:
            level = {s[0]: s[1] for s in scan}
            self.wifi_send({"type": "wifi_choose", "names": both, "rssi": [level[n] for n in both]})

    def wifi_send_network(self, name: str) -> None:
        """On the lookup's thread: the network and its password, or why not. An open network needs no Keychain."""
        with self.wifi_lock:
            locked = self.wifi_secure.get(name, True)
        password, why = self.mac.password(name) if locked else ("", None)
        if password is None:
            self.wifi_send({"type": "wifi_error", "reason": why or wifi.NO_PASSWORD})
            return
        # A new shared key with every network sent, kept here until the deck says where it is (DESIGN.md §9).
        key = pairing.new_key()
        with self.wifi_lock:
            self.pair_key = key
        # Straight to the cable: not through emit(), whose records reach stdout and the bridge's log.
        self.wifi_send({"type": "wifi", "name": name, "password": password, "key": key})

    def wifi_status(self, r: dict) -> None:
        """The deck joined and serving TLS: its pairing kept in the Keychain — the key sent with its network, its host,
        port and certificate fingerprint. Only after a key was sent, and only for the deck that said hello."""
        deck_id, host, port, fingerprint = r.get("id"), r.get("host"), r.get("port"), r.get("fingerprint")
        with self.wifi_lock:
            key = self.pair_key
        named = self.cable_names or self.named or {}
        if key is None or not isinstance(deck_id, str) or deck_id != named.get("id"):
            return  # A deck that rejoined by itself, or not the one on the cable: nothing to pair
        record = {"key": key, "fingerprint": fingerprint, "host": host, "port": port}
        if pairing.address(r.get("address")):
            record["address"] = pairing.address(r["address"])  # Where to reach it when its name does not resolve
        if not pairing.valid(record):
            print(f"bridge: the deck {deck_id}'s wifi_status was not a pairing", file=sys.stderr)
            return
        if pairing.store(deck_id, record, run=self.pairing_run):
            with self.wifi_lock:
                if self.pair_key == key:
                    self.pair_key = None
            self.wifi_send({"type": "wifi_paired"})  # The deck's page leaves its bridge step
            print(f"bridge: paired with the deck {deck_id} at {host}:{port}, certificate {fingerprint[:16]}…",
                  file=sys.stderr)
            if deck_id not in self.listener_ids():  # A listener is never the active deck (DESIGN.md §10.8)
                with self.lock:
                    self.chosen = deck_id  # The deck in hand: the one reached once the cable goes (DESIGN.md §10.6)
                    self.visits.pop(deck_id, None)
                    self.on_standby.discard(deck_id)
            pairing.remember(deck_id)  # `store()` did too; last whatever came between
            self.ensure_links()
            link = self.link_of(deck_id)
            if link is not None and hasattr(link, "forget"):
                link.forget()  # A new pairing: its record read again
        else:
            print(f"bridge: the pairing with the deck {deck_id} was not kept in the Keychain", file=sys.stderr)

    def wifi_send(self, record: dict) -> None:
        """A Wi-Fi record to the deck on the cable alone, while it is attached: never printed, never recorded, and
        never on Wi-Fi — the password and the shared key go on the cable only (DESIGN.md §9). The cable gone, the
        record is dropped, and only its type said."""
        # The cable's deck, whether it answers or only listens: a listener pairs over the cable too (DESIGN.md §10.8)
        link = next((other for other in self.links if getattr(other, "kind", "") == USB and other.connected), None)
        if link is not None:
            link.send(record)
        else:
            print(f"bridge: the deck left the cable: its {record.get('type')} record dropped", file=sys.stderr)

    # The paired decks on the network (browse.py, DESIGN.md §10.7) -------------------------------------------------

    def deck_seen(self, deck_id: str) -> None:
        """A paired deck appeared on the network — booted, or back — so it may not know whether it is active: the
        chosen deck, or with none chosen the pick, is looked for now; another is reached to be told `standby`."""
        self.ensure_links()
        with self.lock:
            self.present.add(deck_id)
            self.on_standby.discard(deck_id)
            chosen = self.chosen
        link = self.link_of(deck_id)
        if link is None:
            return
        if self.cable_open():
            if not self.cable_has(link):
                self.visit(deck_id)
        elif chosen is None or chosen == deck_id:
            for other in self.net_links():
                if hasattr(other, "poke"):
                    other.poke()
        else:
            self.visit(deck_id)

    def deck_gone(self, deck_id: str) -> None:
        with self.lock:
            self.present.discard(deck_id)
            self.uses.pop(deck_id, None)
            self.visits.pop(deck_id, None)

    def deck_used(self, deck_id: str, count: int) -> None:
        """A paired deck's TXT `use` counter: changed, its Connect was pressed with no session up, so it is reached —
        its `use` on the session, not this hint, makes it active."""
        with self.lock:
            before = self.uses.get(deck_id)
            self.uses[deck_id] = count
        if before is None or before == count:
            return
        link = self.link_of(deck_id)
        if link is None or link.connected:
            return  # A session up carries its `use` itself
        now = time.monotonic()
        with self.lock:
            if now - self.used_at.get(deck_id, -1e9) < net_link.STANDBY_KEEP_S:
                return  # At most one a keep: a bump spoofed over and over wakes no deck and reads nothing more
            self.used_at[deck_id] = now
        print(f"bridge: the deck {deck_id} asks to be the active deck: reaching it", file=sys.stderr)
        self.visit(deck_id, any_version=True)

    # The local network lost (DESIGN.md §10.6) ---------------------------------------------------------------------

    def unreached(self, link, deck_id: str, host: str, why: str) -> bool:
        """`link`'s deck, wanted, missed only as a local network refused for net_link.BLOCKED_S: whether the bridge has
        lost its local network — `dns-sd` finds the deck's name all the same. Said once, with the way back; a bridge
        the plugin started restarts itself once no request is held, at most once a NET_RESTART_COOLDOWN_S."""
        if not self.wanted(link):
            return False
        with self.lock:
            if self.network_lost is not None:
                return True
        address = self.probe(host) if self.probe is not None else None
        if address is None:
            return False  # Not found either: the deck is off or away, not the bridge shut out
        with self.lock:
            if self.network_lost is not None:
                return True
            restart = self.may_restart
            self.network_lost = {"deck": deck_id, "since": int(time.time()), "why": why, "restart": restart}
            self.restart_wanted = restart
        if restart:
            then = "; it restarts itself now, or once no request is held"
        elif self.restarted_at is not None:
            then = (f"; it restarted itself for this {max(1, round((time.time() - self.restarted_at) / 60))} min ago, so "
                    "not again: restart it from a Claude Code session (/plugin disable, then enable)")
        else:
            then = "; restart it: /plugin disable, then enable, or stop it and run it again"
        print(f"bridge: {NETWORK_LOST}: the deck {deck_id} answers on it ({host} found by dns-sd) while every connect "
              f"from the bridge has failed for over {net_link.BLOCKED_S:g} s ({why}); restarting the bridge restores "
              f"it{then}", file=sys.stderr)
        return True

    def network_back(self) -> None:
        """A Wi-Fi session opened: the local network is the bridge's again, and no restart is wanted."""
        with self.lock:
            if self.network_lost is None:
                return
            self.network_lost, self.restart_wanted = None, False
        print("bridge: the bridge reaches its local network again", file=sys.stderr)

    def lent(self) -> bool:
        """Whether the cable's port is lent out (/release) or another program has locked it (the link stepped aside):
        a bridge started now would come between the port and the flasher."""
        return any(getattr(link, "released_until", 0.0) > time.time() or getattr(link, "yielded", False)
                   for link in self.links)

    def health(self) -> dict:
        """What GET /health says: the deck the records go to, as before, and which deck is active and which on
        standby (DESIGN.md §10.6)."""
        link = self.link
        ready = self.device_ready()
        named = (self.named or {}) if ready else {}
        with self.lock:
            cable = self.cable_open()
            active = self.cable_id if cable else self.chosen
            told = set(self.on_standby)
        standby = [{"id": getattr(other, "deck_id", None), "connected": other.connected} for other in self.net_links()
                   if getattr(other, "deck_id", None) in told]
        return {"deck": ready, "port": link.path if ready else None, "agents": len(self.deck.agents),
                "id": named.get("id"), "board": named.get("board"), "link": link.kind if ready else None,
                "active": {"id": active, "link": link.kind if ready else None, "connected": ready}
                if active is not None or ready else None,
                "standby": sorted(standby, key=lambda d: d["id"]),
                "listeners": sorted(({"id": getattr(other, "deck_id", None) or (self.cable_listener or None),
                                      "link": getattr(other, "kind", None), "connected": other.connected}
                                     for other in list(self.listeners)),
                                    key=lambda d: (d["link"] or "", d["id"] or "")),
                "network_blocked": dict(self.network_lost) if self.network_lost is not None else None,
                "port_in_use": next((link.path for link in self.links if getattr(link, "yielded", False)), None)}

    def ping(self) -> None:
        if self.link is not None:
            self.link.send({"type": "ping"})
        for other in list(self.listeners):
            if other is not self.link and other.connected:
                other.send({"type": "ping"})

    def keep(self, now: float, kind: str, data: dict) -> None:
        """An input into the recording, so it replays with no transcript on disk."""
        if self.record:
            self.record.write(json.dumps({"t": round(now, 3), "kind": kind, "input": data}) + "\n")
            self.record.flush()

    def take(self, kind: str, data: dict) -> list[dict]:
        """Feeds an input and its transcripts' through the state machine; the records it made."""
        made: list[dict] = []
        with self.lock:
            now = time.time()
            self.deck.listen_questions = any(link.connected for link in self.listeners)
            inputs = [(kind, data)]
            if kind == "hook" and isinstance(data, dict):
                read = [("transcript", t) for t in self.transcripts.observe(data)]
                whose = (data.get("session_id"), data.get("agent_id"))
                self.turns[whose] = {k: data[k] for k in ("session_id", "agent_id", "agent_type", "transcript_path",
                                                          "agent_transcript_path") if k in data}
                if self.refresh is not None and data.get("hook_event_name") in ("Stop", "SubagentStop"):
                    self.refresh.ask(AFTER_TURN_S)  # The turn's usage, counted by then
                if data.get("hook_event_name") == "StopFailure":
                    if self.refresh is not None:
                        self.refresh.ask()  # A limit hit: the windows as they stand
                    # The transcript first: a usage limit's line already there gives the record that first says
                    # `done` its window. Else it is read on a few seconds, as the hook can come before it is flushed.
                    inputs = read + inputs
                    self.limit_watch[whose] = (self.turns[whose], now + LIMIT_WATCH_S)
                else:
                    inputs += read
            for k, d in inputs:
                self.keep(now, k, d)
                records = self.deck.feed(k, d, now)
                made += records
                for r in records:
                    if r["type"] == "question":
                        # Before it goes out: the deck's answer can beat this hook's call to hold(), and a question
                        # it has no room for comes straight back.
                        self.waiting.setdefault(r["id"], [threading.Event(), None])
                    if r["type"] in ("request", "question"):
                        self.watched[r["id"]] = d
                self.emit(records)
        return made

    def watch_transcripts(self) -> None:
        """No hook reports an answer in the terminal, but a refused call's result is in the transcript at once: read
        on, while a request is open, for the ones that ended (DESIGN.md §4). Nor does one report a turn interrupted, so
        read on while an agent works too (§3), and a few seconds after StopFailure ends a turn, for its usage limit's
        line (§3)."""
        with self.lock:
            now = time.time()
            self.watched = {r: h for r, h in self.watched.items() if r in self.deck.requests}
            self.turns = {k: h for k, h in self.turns.items() if self.deck.working(k[0] or "", k[1] or "") is not None}
            self.limit_watch = {k: (h, until) for k, (h, until) in self.limit_watch.items()
                                if now < until and self.deck.limit_of(k[0] or "", k[1] or "") in ("", UNKNOWN)}
            hooks = {k: h for k, h in self.turns.items() if self.deck.working(k[0] or "", k[1] or "")}
            hooks.update({(h.get("session_id"), h.get("agent_id")): h for h in self.watched.values()})
            hooks.update({k: h for k, (h, _) in self.limit_watch.items()})
            for h in hooks.values():
                for t in self.transcripts.observe(h):
                    self.keep(now, "transcript", t)
                    self.emit(self.deck.feed("transcript", t, now))

    def hold(self, rid: int, seconds: float | None = None, gone=None) -> str | dict | None:
        """Waits up to the hold for the device's answer to request `rid`: "allow", "deny", a question's answers, or
        None. `gone` says whether Claude Code has stopped waiting on the hook: then something else answered it."""
        with self.lock:
            waiter = self.waiting.setdefault(rid, [threading.Event(), None])
            if rid not in self.deck.requests and not waiter[0].is_set():
                self.waiting.pop(rid, None)
                return None  # Closed while its hook was on its way
            asking = rid in self.deck.asks
        if self.stand_in and not asking:  # It stands in for allow and deny; a question's answer is the developer's
            behavior, after_s = self.stand_in
            threading.Timer(after_s, self.decide, (rid, behavior == "allow")).start()
        deadline = time.monotonic() + (self.hold_s if seconds is None else seconds)
        while not waiter[0].wait(min(GONE_POLL_S, max(0.0, deadline - time.monotonic()))):
            if time.monotonic() >= deadline:
                break
            if gone is not None and gone():
                with self.lock:
                    self.emit(self.deck.hook_gone(rid, time.time()))
                break
        with self.lock:
            self.waiting.pop(rid, None)
            if waiter[1] is None and rid in self.deck.requests:
                # Past the hold, or the deck gone: the hook goes back with no decision, so only the terminal can
                # answer now. Closed on the deck, and left out of every snapshot from here on.
                self.emit(self.deck.expire(rid, time.time()))
        return waiter[1]

    def decide(self, rid: int, allow: bool) -> None:
        """The device's answer to request `rid` (phase 5's link calls it)."""
        with self.lock:
            waiter = self.waiting.get(rid)
            if waiter is None or waiter[0].is_set() or rid not in self.deck.requests:
                return  # Held past the hold, or answered in the terminal: Claude Code no longer waits
            waiter[1] = "allow" if allow else "deny"
            self.emit(self.deck.answered(rid, time.time()))
            waiter[0].set()

    def holding(self) -> bool:
        """Whether a hook is waiting on the deck's answer."""
        with self.lock:
            return bool(self.waiting)

    def drop(self, rid: int) -> None:
        """A question with no deck left to hold it for: closed, and left out of every snapshot."""
        with self.lock:
            self.waiting.pop(rid, None)
            self.emit(self.deck.expire(rid, time.time()))

    def answer(self, rid: int, part: int, chosen: int) -> None:
        """The device's answer to a part of question `rid`: the next part goes out, or the hook goes back."""
        with self.lock:
            waiter = self.waiting.get(rid)
            if waiter is None or waiter[0].is_set():
                return  # Held past the hold, or answered in the terminal: Claude Code no longer waits
            records, settled, answers = self.deck.answered_question(rid, part, chosen, time.time())
            self.emit(records)
            if settled:
                waiter[1] = answers  # None: left to the terminal
                waiter[0].set()

    def tick(self) -> None:
        self.ensure_links()  # A deck paired since, or paired.json written by another bridge
        cached = self.usage_cache.poll() if self.usage_cache else None
        if cached:
            self.take("usage-cache", cached)
        self.watch_transcripts()
        self.check_cable(time.time())
        with self.lock:
            now = time.time()
            self.emit(self.deck.tick(now))
            if self.refresh is not None and self.deck.reset_passed(now):
                self.refresh.ask()  # A window reset: its new share, where the deck shows none until a fetch

    def busy(self) -> bool:
        with self.lock:
            return self.deck.busy()

    def emit(self, records: list[dict]) -> None:
        for r in records:
            if r["type"] == "close" and r["id"] in self.waiting:
                self.waiting[r["id"]][0].set()  # Answered in the terminal: the hook goes back with no decision
            only = r.pop("listen_only", False)  # A question no deck takes: for the listeners alone (DESIGN.md §10.8)
            if not self.quiet:
                self.out.write(json.dumps(r) + "\n")
            if self.link is not None and not only:
                self.link.send(r)
            for other in list(self.listeners):  # Every record to each listener too, short (DESIGN.md §10.8)
                if other is not self.link and other.connected:
                    other.send(for_listener(r, getattr(other, "name_chars", state.NAME_CHARS)))
        self.out.flush()


def handler(bridge: Bridge):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            """GET /health: whether the deck is attached, on which port, and the names its hello gave — what
            `install.py --status` reads — and the active deck and those on standby."""
            if self.path != "/health":
                self.send_error(404)
                return
            body = json.dumps(bridge.health()).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path == "/release":
                self.release()
                return
            kind = KINDS.get(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            if kind is None or length > MAX_INPUT:
                self.send_error(404 if kind is None else 413)
                return
            try:
                data = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                self.send_error(400)
                return
            records = bridge.take(kind, data)
            answer = b""
            rid = next((r["id"] for r in records if r["type"] == "request"), None)
            asked = next((r["id"] for r in records if r["type"] == "question"), None)
            if asked is not None and not bridge.device_ready():
                bridge.drop(asked)
            elif asked is not None:
                answers = bridge.hold(asked, gone=lambda: peer_gone(self.connection))
                if answers:
                    # The whole input again, its answers added: AskUserQuestion then runs without asking, and the
                    # terminal's prompt goes (DESIGN.md §4).
                    answer = json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {
                        "behavior": "allow",
                        "updatedInput": {**data.get("tool_input", {}), "answers": answers}}}}).encode()
            elif rid is not None and bridge.hold_s > 0 and (bridge.stand_in or bridge.device_ready()):
                behavior = bridge.hold(rid, gone=lambda: peer_gone(self.connection))
                if behavior:
                    decision = {"behavior": behavior}
                    if behavior == "deny":
                        decision["message"] = DENY_MESSAGE
                    answer = json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                                                                "decision": decision}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(answer)))  # Empty: no decision, the terminal asks
            self.end_headers()
            self.wfile.write(answer)

        def release(self):
            """Lets go of the deck's port for a while, so flashing or a bench script can open it."""
            length = int(self.headers.get("Content-Length") or 0)
            try:
                seconds = float(json.loads(self.rfile.read(length) or b"{}").get("seconds", 60))
            except (ValueError, AttributeError):
                self.send_error(400)
                return
            seconds = max(0.0, min(seconds, MAX_RELEASE_S))
            cables = [link for link in bridge.links if getattr(link, "kind", "") == USB]
            for link in cables:
                link.release(seconds)
            body = json.dumps({"released_s": seconds if cables else 0}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    return Handler


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=int(os.environ.get("DECK_BRIDGE_PORT", "8737")))
    ap.add_argument("--record", help="append every input to this JSON lines file")
    ap.add_argument("--context-window", type=int, help="tokens in a VS Code session's context window")
    ap.add_argument("--no-usage-cache", action="store_true", help="leave Claude Code's state file unread")
    ap.add_argument("--refresh-usage", type=float, default=DEFAULT_REFRESH_S, metavar="SECONDS",
                    help=f"run `claude -p /usage` this often while the deck is attached; 0 never ({DEFAULT_REFRESH_S})")
    ap.add_argument("--hold", type=float, default=DEFAULT_HOLD_S, metavar="SECONDS",
                    help=f"hold each permission request and question this long for the deck's answer (under 580; {DEFAULT_HOLD_S})")
    ap.add_argument("--serial", metavar="PORT", help="the deck's port (else the one /dev/cu.usbmodem*, /dev/cu.wchusbserial* or /dev/ttyACM*)")
    ap.add_argument("--no-serial", action="store_true", help="no deck: print the records only")
    ap.add_argument("--quiet", action="store_true", help="print no records, only the bridge's and the board's lines")
    ap.add_argument("--answer", nargs=2, metavar=("allow|deny", "SECONDS"),
                    help="stand in for the device: answer each held request so many seconds after it opens")
    ap.add_argument("--plugin", metavar="NAME", help="started by this Claude Code plugin: stop when it is switched off")
    args = ap.parse_args()

    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), None)
    except OSError as e:
        if e.errno != errno.EADDRINUSE:
            raise
        print(f"bridge: another bridge has 127.0.0.1:{args.port} already; this one goes", file=sys.stderr)
        return 0
    server.daemon_threads = True

    bridge = Bridge(args.record, context_window=args.context_window,
                    usage_cache=None if args.no_usage_cache else UsageCache(), hold_s=min(args.hold, 580),
                    quiet=args.quiet)
    if args.answer:
        if args.answer[0] not in ("allow", "deny") or args.hold <= 0:
            ap.error("--answer allow|deny SECONDS needs --hold")
        bridge.stand_in = (args.answer[0], float(args.answer[1]))
    if not args.no_serial:
        link = SerialLink(None, bridge.on_open, on_log=lambda line: print(f"board: {line}", file=sys.stderr),
                          port=args.serial, on_note=lambda line: print(f"bridge: {line}", file=sys.stderr))
        bridge.attach(link)  # Its records, opening and loss, told with the link
        link.start()
        # A link over Wi-Fi to each deck paired on the cable: standing down while the cable has its deck.
        bridge.net_factory = lambda deck_id: NetLink(pairing.paired, pairing.load, deck_id=deck_id,
                                                     on_log=lambda line: print(f"bridge: {line}", file=sys.stderr))
        bridge.ensure_links()
        browse = Browse(pairing.paired, bridge.deck_seen, bridge.deck_gone, bridge.deck_used,
                        log=lambda line: print(f"bridge: {line}", file=sys.stderr))
        if browse.start():
            bridge.browse = browse
        if not args.no_usage_cache:
            refresh = UsageRefresh(args.refresh_usage, bridge.attached, busy=bridge.busy,
                                   log=lambda line: print(f"bridge: {line}", file=sys.stderr))
            if refresh.start():
                bridge.refresh = refresh
                print(f"bridge: refreshing the plan's usage as the deck connects, every {BUSY_S} s while an agent works, "
                      f"{AFTER_TURN_S} s after a turn, and every {args.refresh_usage:g} s otherwise", file=sys.stderr)
    server.RequestHandlerClass = handler(bridge)
    watch = PluginWatch(args.plugin) if args.plugin else None
    stopped: dict[str, str] = {}
    try:  # Read and dropped: only a restart for the lost local network passes it on, not an update's
        bridge.restarted_at = float(os.environ.pop(NET_RESTART_ENV, ""))
    except ValueError:
        bridge.restarted_at = None
    bridge.may_restart = bool(args.plugin) and not (
        bridge.restarted_at is not None and time.time() - bridge.restarted_at < NET_RESTART_COOLDOWN_S)

    def ticker():
        beat = 0
        while True:
            time.sleep(1)
            try:
                bridge.tick()
            except Exception as e:  # This thread pings the deck: anything the tick reads must not stop it
                print(f"bridge: tick failed: {e!r}", file=sys.stderr)
            beat += 1
            if beat % int(PING_S) == 0:
                bridge.ping()
            why = stop_reason(bridge, watch.gone() if watch and beat % PLUGIN_CHECK_S == 0 else None)
            if why:
                print(f"bridge: {why}; stopping", file=sys.stderr)
                stopped["why"] = why
                server.shutdown()
                return

    threading.Thread(target=ticker, daemon=True).start()
    # launchctl's stop or a kill: the server shut down from a thread of its own, so the dns-sd children end below
    # rather than outlive the bridge.
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    print(f"bridge: listening on 127.0.0.1:{args.port}" + (f", recording to {args.record}" if args.record else "")
          + (f", for the {args.plugin} plugin" if args.plugin else ""), file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    server.server_close()
    if bridge.browse is not None:
        bridge.browse.stop()
    folder = successor(stopped.get("why", ""), args.plugin) if args.plugin else None
    if folder is not None:
        # The port and the cable let go first, so the new bridge takes both at once.
        for link in bridge.links:
            if isinstance(link, SerialLink):
                link.stopping = True
                link.close()
        again = stopped.get("why") == NETWORK_LOST
        if again:
            os.environ[NET_RESTART_ENV] = str(int(time.time()))  # The next bridge does not restart for it again soon
        try:
            hook.start_bridge(folder)
            print(f"bridge: started {'again' if again else 'the new version'} from {folder}; it takes the deck from "
                  "here", file=sys.stderr)
        except OSError as e:
            print(f"bridge: could not start the new version ({e}); the next hook will", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
