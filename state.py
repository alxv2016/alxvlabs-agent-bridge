"""The bridge's state machine: Claude Code's hook and status line inputs in, the deck's records out.

    deck = Deck()
    records = deck.feed("hook", hook_input, now)          # now: seconds, any epoch
    records = deck.feed("status", status_line_input, now)
    records = deck.feed("subagent-status", input, now)
    records = deck.feed("transcript", input, now)          # what transcripts.py read for a hook
    records = deck.feed("usage-cache", input, now)         # what usage_cache.py read from Claude Code's state
    records = deck.tick(now)                               # once a second: usage's reset minutes, stale previous chats

Pure and deterministic: the clock is passed in, so a recording replays into the same records
(DESIGN.md §3; the records are DESIGN.md §10.2). A record is a dict, one of:

    {"type": "agent", "id", "parent", "name", "state", "since_s", "detail", "context_pct", "tokens", "model"[, "active"]
     [, "limit"]}
    {"type": "remove", "id"}
    {"type": "usage", "five_hour_pct", "five_hour_resets_min", "seven_day_pct", "seven_day_resets_min"[, "limit"]}
    {"type": "request", "id", "agent", "tool", "body", "cut"}
    {"type": "question", "id", "agent", "part", "tool", "question", "options", "multi"}
    {"type": "close", "id", "reason"}

with the field names and limits of DESIGN.md §10.2; `state` is "working", "needs_you", "done" or "idle",
`active` false for an agent of a previous chat and absent otherwise (DESIGN.md §3), `reason` "answered_elsewhere" or
"timed_out". `limit` — "five_hour", "seven_day", or "unknown" until the transcript says which — is on the agent whose
turn a usage limit ended, from its first `done`, until it works again; and on usage while the limit holds, till its
reset or the next prompt, a known window read as 100 % (DESIGN.md §3); absent otherwise. An agent record is sent only
when something but `since_s` changed: the device counts `since_s` up itself from the record's arrival. "idle" and
`active` go out only while `shows_idle` says the deck takes them; it gets "done" in their place. A question goes out
only while `asks_questions` says the deck takes them, one part of its AskUserQuestion at a time, under one id
(DESIGN.md §4); while none does, a deck that only listens is told of it alone, `listen_only` (DESIGN.md §10.8).
"""

from __future__ import annotations

import math
import os
import re

# The records' limits (DESIGN.md §10.2): the knob's; the Nextion deck cuts a question to 240 and an option to 96.
NAME_CHARS = 40  # An agent's name for a deck whose hello names no `name` (§10.3)
MAX_NAME_CHARS = 120  # The most a hello's `name` is taken at, and the length a name is kept to (§10.3)
DETAIL_CHARS = 64
MODEL_CHARS = 24  # Characters, its • three bytes: inside kModelChars' 32 bytes
KIND_CHARS = 24  # A sub-agent's type, as the deck shows it: inside kKindChars' 32 bytes
TOOL_CHARS = 48
BODY_BYTES = 2048  # A request's body for a deck whose hello names no `body` (§10.3)
MAX_BODY_BYTES = 16 * 1024  # The most a hello's `body` is taken at: escaped, it still fits a 40 KB line (§10.1)
QUESTION_CHARS = 400  # The deck shows a question and its answers whole (its deck.h kQuestionChars, kOptionChars)
OPTION_CHARS = 400
MAX_OPTIONS = 4
MAX_ID = 0xFFFF  # Agent::id is a uint16_t, non-zero

WORKING, NEEDS_YOU, DONE, IDLE = "working", "needs_you", "done", "idle"

# How long a session other than the one last prompted may go with no hook before it is a previous chat, grey on the deck.
# An interrupt sends no `Stop` (§3), and a chat left alone has no next prompt to clear it: it would read `working` for
# good, and the deck could never make room for another.
STALE_S = 600

# How long a previous chat stays on the deck, grey, with no hook — then it and its sub-agents leave: the deck shows the
# sessions in hand, not every chat ever opened (the developer, 2026-11-15). A hook from it brings it back.
GONE_S = 600

# Notification types that mean a session waits on the developer (DESIGN.md §3).
NEEDS_YOU_NOTICES = {"permission_prompt", "elicitation_dialog", "elicitation_url_dialog", "agent_needs_input"}

# Tools whose permission request the deck cannot answer: allowing AskUserQuestion only lets the question be asked,
# and its answer is the option the developer picks (DESIGN.md §3). The deck gets the question at its PreToolUse, where
# an answer can be given (§4); a PermissionRequest after that means the terminal is asking.
TERMINAL_ONLY = {"AskUserQuestion"}

# Prompts Claude Code submits itself, which `UserPromptSubmit` reports as it does the developer's (DESIGN.md §3). A task
# notification may start no turn at all, so no `Stop`; a peer message, a sub-agent's handback, starts one.
NOTICE_PROMPT = "<task-notification>"
PEER_PROMPTS = ("Another Claude session sent a message:", "<agent-message")

# A turn `StopFailure` ended on a usage limit (DESIGN.md §3): its window, as the transcript's line names it, or UNKNOWN
# until that line is read. StopFailure's `error` says `rate_limit` `[CC]`, never which window or when it resets.
LIMIT_WINDOWS = ("five_hour", "seven_day")
UNKNOWN = "unknown"

# A session's page before Claude Code has titled it.
SESSION_NAME = "Claude Code"

# Context windows the bridge cannot learn in the VS Code extension, which runs no status line: claude-opus-5-5's
# 1M is the developer's session at 664k tokens with 31% left before auto-compact `[R]` 2026-10-29. A window a status
# line teaches, or --context-window, comes first (DESIGN.md §3).
KNOWN_WINDOWS = {"claude-opus-5-5": 1_000_000}

# The faces carry ASCII, ° and • (DESIGN_TOKENS §6.4); every other character becomes ?.
EXTRA_CHARS = {"°", "•"}


def to_glass(text: str, multiline: bool = False) -> str:
    """`text` in the characters the faces carry; on one line unless `multiline`."""
    out = []
    for ch in str(text):
        if ch == "\n":
            out.append("\n" if multiline else " ")
        elif ch == "\t":
            out.append("  " if multiline else " ")
        elif ch == "\r":
            continue
        elif " " <= ch <= "~" or ch in EXTRA_CHARS:
            out.append(ch)
        else:
            out.append("?")
    s = "".join(out)
    return s if multiline else " ".join(s.split())


def fit(text: str, chars: int) -> str:
    return text if len(text) <= chars else text[: chars - 3] + "..."


def percent(value) -> int:
    """A share as the device's whole per cent, halves up."""
    return max(0, min(100, math.floor(float(value) + 0.5)))


def cut_body(body: str, limit: int = BODY_BYTES) -> tuple[str, bool]:
    """The body within `limit` bytes of UTF-8, cut on a character, and whether it was cut."""
    data = body.encode()
    if len(data) <= limit:
        return body, False
    return data[:limit].decode(errors="ignore"), True


def tool_summary(tool: str, tool_input: dict) -> str:
    """What a tool call is doing, for an agent's detail line: `Bash: npm test`, `Edit: deck.cpp`."""
    ti = tool_input if isinstance(tool_input, dict) else {}
    what = ""
    questions = ti.get("questions")
    if isinstance(questions, list) and questions and isinstance(questions[0], dict):
        return fit(to_glass(f"Question: {questions[0].get('question', '')}"), DETAIL_CHARS)
    if ti.get("command"):
        what = str(ti["command"]).strip().splitlines()[0] if str(ti["command"]).strip() else ""
    elif ti.get("file_path") or ti.get("notebook_path"):
        what = os.path.basename(str(ti.get("file_path") or ti.get("notebook_path")))
    elif ti.get("pattern"):
        what = str(ti["pattern"])
    elif ti.get("url"):
        what = str(ti["url"]).split("//", 1)[-1].split("/", 1)[0]
    elif ti.get("query"):
        what = str(ti["query"])
    elif ti.get("description"):
        what = str(ti["description"])
    return fit(to_glass(f"{tool}: {what}" if what else tool), DETAIL_CHARS)


def request_body(tool: str, tool_input: dict) -> str:
    """The whole of what a request asks, as the glass shows it (the knob's AGENT_DECK §4.3)."""
    ti = tool_input if isinstance(tool_input, dict) else {}
    if "command" in ti:
        parts = [str(ti["command"])]
        if ti.get("description"):
            parts.append(f"# {ti['description']}")
        text = "\n".join(parts)
    elif tool in ("Edit", "MultiEdit") or "old_string" in ti:
        edits = ti.get("edits") or [ti]
        lines = [str(ti.get("file_path", ""))]
        for e in edits:
            lines += [f"- {line}" for line in str(e.get("old_string", "")).splitlines()]
            lines += [f"+ {line}" for line in str(e.get("new_string", "")).splitlines()]
        text = "\n".join(lines)
    elif "content" in ti and "file_path" in ti:
        text = f"{ti['file_path']}\n{ti['content']}"
    elif "url" in ti:
        text = "\n".join(str(ti[k]) for k in ("url", "prompt") if ti.get(k))
    else:
        text = "\n".join(f"{k}: {v}" for k, v in ti.items())
    return to_glass(text, multiline=True)


def question_parts(tool_input: dict) -> list | None:
    """AskUserQuestion's questions when the deck can ask them all, else None: then the terminal asks."""
    questions = tool_input.get("questions") if isinstance(tool_input, dict) else None
    if not isinstance(questions, list) or not questions:
        return None
    for q in questions:
        options = q.get("options") if isinstance(q, dict) else None
        if not isinstance(options, list) or not 1 <= len(options) <= MAX_OPTIONS:
            return None
        if not all(isinstance(o, dict) and o.get("label") for o in options):
            return None
    return questions


def question_record(rid: int, agent: int, questions: list, part: int) -> dict:
    """Part `part` of a call, on the glass: the header as its tool line, each option a card."""
    q = questions[part]
    tool = to_glass(q.get("header") or "Question")
    if len(questions) > 1:
        tool = f"{tool} {part + 1}/{len(questions)}"

    def card(o: dict) -> str:
        text = f"{o['label']}: {o['description']}" if o.get("description") else str(o["label"])
        return fit(to_glass(text), OPTION_CHARS)

    return {"type": "question", "id": rid, "agent": agent, "part": part, "tool": fit(tool, TOOL_CHARS),
            "question": fit(to_glass(q.get("question", "")), QUESTION_CHARS),
            "options": [card(o) for o in q["options"]], "multi": bool(q.get("multiSelect"))}


class Ask:
    """A call to AskUserQuestion on the deck: its questions as Claude Code sent them, and the answers so far."""

    def __init__(self, questions: list):
        self.questions, self.part, self.answers = questions, 0, {}


def kind_name(agent_type: str) -> str:
    """A sub-agent's type as the deck shows it (DESIGN.md §10.2): a plugin's namespace dropped, hyphens and underscores
    as spaces, the first letter capital — `doc-reviewer` "Doc reviewer", `general-purpose` "General purpose",
    `Explore` as it is."""
    words = agent_type.rsplit(":", 1)[-1].replace("-", " ").replace("_", " ").strip()
    return fit(to_glass(words[:1].upper() + words[1:]), KIND_CHARS)


class Agent:
    def __init__(self, aid: int, parent: int, name: str, now: float):
        self.id, self.parent, self.name = aid, parent, name
        self.kind = ""  # A sub-agent's agent_type, kept when a description names its page
        self.state, self.since = DONE, now
        self.heard = now  # Its last hook
        self.began = now  # Its turn: an interrupt in the transcript from before this ended an older one
        self.detail, self.context_pct, self.tokens = "", -1, 0
        self.model, self.effort = "", ""  # As Claude Code names them: `Opus 5.5`, `high`
        self.has_status = False  # A status line has given its context: the transcript's is not needed
        self.active = True  # A current session's, or one of its sub-agents'; false for a previous chat's, grey
        self.grey_at = 0.0  # When it last went grey: GONE_S runs from the later of this and its last hook
        self.limit = ""  # The usage limit that ended its turn: a window, UNKNOWN, or "" for none
        self.limit_line: tuple | None = None  # (window, resets_at, at): a limit line read before StopFailure came
        self.sent = None  # the last record sent, less since_s

    def set_state(self, state: str, now: float):
        if state != self.state:
            self.state, self.since = state, now
            if state == WORKING:
                self.limit = ""  # At work again: the limit no longer stopped it

    def record(self, now: float) -> dict:
        r = {"type": "agent", "id": self.id, "parent": self.parent, "name": self.name, "state": self.state,
             "since_s": max(0, int(now - self.since)), "detail": self.detail,
             "context_pct": self.context_pct, "tokens": self.tokens,
             "model": fit(to_glass(" • ".join(x for x in (self.model, self.effort) if x)), MODEL_CHARS)}
        if self.kind:
            r["kind"] = kind_name(self.kind)  # A sub-agent's type: what it is, its name being the work (§10.2)
        if not self.active:
            r["active"] = False
        if self.limit:
            r["limit"] = self.limit
        return r


def model_name(model_id: str) -> str:
    """`claude-opus-5-5` as Claude Code names it, `Opus 5.5`; the older `claude-3-5-sonnet-20241022` and a cloud
    provider's `us.anthropic.claude-sonnet-4-5-20250929-v1:0` or `claude-sonnet-4-5@20250929` too. An id it does not
    recognise stays as it came."""
    name = re.sub(r"^(?:[a-z]+\.)*anthropic\.|(?:[-@]\d{8})?(?:-v\d+(?::\d+)?)?$", "", base_model(model_id))
    m = re.fullmatch(r"claude-([a-z]+)-(\d{1,2})(?:-(\d{1,2}))?", name)
    if m is not None:
        family, major, minor = m[1], m[2], m[3]
    else:
        m = re.fullmatch(r"claude-(\d{1,2})(?:-(\d{1,2}))?-([a-z]+)", name)
        if m is None:
            return str(model_id)
        major, minor, family = m[1], m[2], m[3]
    return f"{family.capitalize()} {major}.{minor}" if minor not in (None, "0") else f"{family.capitalize()} {major}"


def base_model(model_id: str) -> str:
    """`claude-opus-4-8[1m]` as the transcript names it, `claude-opus-4-8`."""
    return str(model_id).split("[", 1)[0]


class Deck:
    def __init__(self, context_window: int | None = None):
        # A window's size by model, learned from status lines; else `context_window`, the developer's, for a
        # session in the VS Code extension, which runs none (DESIGN.md §3).
        self.windows: dict[str, int] = {}
        self.context_window = context_window
        self.agents: dict[str, Agent] = {}   # session_id, or session_id/agent_id for a sub-agent
        self.active_sid: str | None = None   # The session last prompted, the closest there is to the chat on view
        self.requests: dict[int, tuple[str, str]] = {}  # request id -> (agent key, tool)
        self.request_records: dict[int, dict] = {}       # request id -> its record, for a snapshot
        self.request_bodies: dict[int, tuple] = {}       # request id -> (its body to MAX_BODY_BYTES, cut there), for a hello
        self.asks: dict[int, Ask] = {}                   # request id -> the question it is
        self.notices: dict[int, str] = {}                # question id -> agent key: a question told to listeners only
        self.listen_questions = False  # A deck that only listens hears questions no deck takes (DESIGN.md §10.8)
        self.tool_uses: dict[tuple[str, str], dict[str, dict]] = {}  # (agent key, tool) -> its calls not ended: id, input
        self.request_uses: dict[int, str] = {}           # request id -> the tool call it holds
        self.asks_questions = False  # The attached deck takes "question" records: its hello's version says (§4)
        self.shows_idle = True  # The attached deck takes "idle" and `active`: its hello's version says, and an old
                                # deck would read "idle" as `Working`, and never make room for another agent (§3)
        self.body_bytes = BODY_BYTES  # The request body the attached deck takes: its hello's `body` says (§10.3)
        self.name_chars = NAME_CHARS  # The agent's name the attached deck takes: its hello's `name` says (§10.3)
        self.next_agent, self.next_request = 1, 1
        self.rate_limits: dict = {}
        self.rate_limits_at = 0.0  # When they were measured: the newer of a status line and the usage cache wins
        self.resets_seen: set = set()  # (window, resets_at) whose reset has asked for a fresh fetch
        self.usage_sent = None
        # The usage limit the account is held at: (window or UNKNOWN, resets_at or None), until it resets or a prompt
        # starts a new turn after it (`limit_cleared`), which a limit line older than does not set again.
        self.limit: tuple[str, float | None] | None = None
        self.limit_cleared = float("-inf")

    # Ids -----------------------------------------------------------------------------------------------------

    def _new_id(self) -> int:
        used = {a.id for a in self.agents.values()}
        while self.next_agent in used or self.next_agent == 0:
            self.next_agent = self.next_agent % MAX_ID + 1
        aid, self.next_agent = self.next_agent, self.next_agent % MAX_ID + 1
        return aid

    def _is_active(self, sid: str) -> bool:
        return self.active_sid is None or self.active_sid == sid

    def _family(self, sid: str) -> list[str]:
        """Session `sid`'s key and its sub-agents'."""
        return [k for k in self.agents if k == sid or k.startswith(sid + "/")]

    def _in_hand(self, sid: str) -> bool:
        """Session `sid` or a sub-agent of it is at work, waits on the developer, or has a request open."""
        held = {k for k, _ in self.requests.values()}
        return any(self.agents[k].state in (WORKING, NEEDS_YOU) or k in held for k in self._family(sid))

    def _grey(self, sid: str, now: float) -> list[dict]:
        """Session `sid` becomes a previous chat: grey and idle, its finished sub-agents gone, the rest grey."""
        out: list[dict] = []
        for k in self._family(sid):
            a = self.agents[k]
            if "/" in k and a.state == DONE:
                out.append({"type": "remove", "id": self.agents.pop(k).id})
                continue
            a.active, a.grey_at = False, now
            if "/" not in k and a.state == DONE:
                a.set_state(IDLE, now)
        return out

    def _wake(self, sid: str) -> None:
        """Session `sid` spoke: it and its sub-agents are current again, orange on the deck."""
        for k in self._family(sid):
            self.agents[k].active = True

    def _session(self, sid: str, cwd: str, now: float) -> Agent:
        if sid not in self.agents:
            # Named as Claude Code titles the session once a hook, the status line or the transcript says.
            a = Agent(self._new_id(), 0, SESSION_NAME, now)
            if not self._is_active(sid):
                a.active, a.state = False, IDLE
            self.agents[sid] = a
        return self.agents[sid]

    def _subagent(self, sid: str, agent_id: str, agent_type: str, cwd: str, now: float) -> Agent:
        session = self._session(sid, cwd, now)
        key = f"{sid}/{agent_id}"
        if key not in self.agents:
            a = Agent(self._new_id(), session.id, fit(to_glass(agent_type or "agent"), MAX_NAME_CHARS), now)
            a.kind = agent_type
            a.active = session.active
            a.set_state(WORKING, now)
            self.agents[key] = a
        return self.agents[key]

    def _take_over(self, sid: str, now: float) -> list[dict]:
        """Session `sid` was prompted: it is the chat last prompted, and every other session with nothing left to do
        becomes a previous chat — grey and idle, its finished sub-agents gone. A session still at work, waiting on the
        developer or holding a request stays current, orange with its sub-agents, however many run at once (the
        developer, 2026-11-15, over 2026-10-30's one active chat; DESIGN.md §3)."""
        out: list[dict] = []
        self._wake(sid)
        self.active_sid = sid
        for k in [k for k, a in self.agents.items() if "/" not in k and k != sid and a.active]:
            if not self._in_hand(k):
                out += self._grey(k, now)
        return out

    def _actor(self, h: dict, now: float) -> tuple[str, Agent | None]:
        """The agent a hook speaks for: the sub-agent it fired in, or its session. None for an agent Claude Code
        runs for itself — an `agent_id` never started, with no `agent_type` (DESIGN.md §3)."""
        sid, cwd = h.get("session_id", ""), h.get("cwd", "")
        if h.get("agent_id"):
            key = f"{sid}/{h['agent_id']}"
            if key not in self.agents and not h.get("agent_type"):
                return key, None
            return key, self._subagent(sid, h["agent_id"], h.get("agent_type", ""), cwd, now)
        return sid, self._session(sid, cwd, now)

    # Records -------------------------------------------------------------------------------------------------

    def _for_deck(self, a: Agent, now: float) -> dict:
        r = a.record(now)
        r["name"] = fit(r["name"], self.name_chars)  # Kept to MAX_NAME_CHARS, sent at the deck's own length
        if not self.shows_idle:
            r.pop("active", None)
            r["state"] = DONE if r["state"] == IDLE else r["state"]
        return r

    def _changed(self, now: float) -> list[dict]:
        out = []
        for a in sorted(self.agents.values(), key=lambda a: a.id):
            r = self._for_deck(a, now)
            key = {k: v for k, v in r.items() if k != "since_s"}
            if key != a.sent:
                a.sent = key
                out.append(r)
        return out

    def _close_for(self, key: str, reason: str = "answered_elsewhere", tool: str | None = None,
                   use: str = "") -> list[dict]:
        """Closes the open requests `key` made — all, or the oldest for `tool`; with the ended call's id, `use`, never
        one known to hold another call."""
        ids = [rid for rid, (k, t) in self.requests.items() if k == key and (tool is None or t == tool)]
        if tool is not None:
            ids = [rid for rid in ids if not use or self.request_uses.get(rid, use) == use][:1]
        for rid in ids:
            self._forget(rid)
        out = [{"type": "close", "id": rid, "reason": reason} for rid in ids]
        if tool is None or tool in TERMINAL_ONLY:
            told = [rid for rid, k in self.notices.items() if k == key]
            for rid in told[:1] if tool is not None else told:
                del self.notices[rid]
                out.append({"type": "close", "id": rid, "reason": reason, "listen_only": True})
        return out

    def take_body(self, named) -> None:
        """The request body the deck takes, from its hello's `body`: a whole number of bytes, at most
        MAX_BODY_BYTES; none, or not a positive whole number, BODY_BYTES (§10.3). Held requests are cut again to it,
        so the snapshot the hello brings carries each body at the deck's size, whenever the request came."""
        size = named if isinstance(named, int) and not isinstance(named, bool) and named > 0 else BODY_BYTES
        self.body_bytes = min(size, MAX_BODY_BYTES)
        for rid, (whole, cut_whole) in self.request_bodies.items():
            record = self.request_records.get(rid)
            if record is not None:
                body, cut = cut_body(whole, self.body_bytes)
                record["body"], record["cut"] = body, cut or cut_whole

    def take_names(self, named) -> None:
        """The agent's name the deck takes, from its hello's `name`: a whole number of characters, at most
        MAX_NAME_CHARS; none, or not a positive whole number, NAME_CHARS (§10.3). The snapshot the hello brings carries
        each name at the deck's length."""
        size = named if isinstance(named, int) and not isinstance(named, bool) and named > 0 else NAME_CHARS
        self.name_chars = min(size, MAX_NAME_CHARS)

    def _forget(self, rid: int) -> tuple | None:
        """Request `rid` gone from every table; what the requests table held, or None."""
        self.request_records.pop(rid, None)
        self.request_bodies.pop(rid, None)
        self.asks.pop(rid, None)
        self.request_uses.pop(rid, None)
        return self.requests.pop(rid, None)

    def _hold_use(self, rid: int, key: str, tool: str, tool_input: dict) -> None:
        """The tool call request `rid` holds. A request does not name it, so it is the call with its input; with none,
        as a hook may change an input, the only call there is."""
        calls = self.tool_uses.get((key, tool), {})
        same = [use for use, given in calls.items() if given == tool_input]
        if same or len(calls) == 1:
            self.request_uses[rid] = (same or list(calls))[-1]

    def _ended_elsewhere(self, rids: list[int], now: float) -> list[dict]:
        """Requests `rids` settled with no hook to say so: closed, and their agents work on."""
        out = []
        for rid in rids:
            key, _ = self._forget(rid) or (None, None)
            if key is None:
                continue
            out.append({"type": "close", "id": rid, "reason": "answered_elsewhere"})
            if key in self.agents and not any(k == key for k, _ in self.requests.values()):
                self.agents[key].set_state(WORKING, now)
                self.agents[key].heard = now
        return out

    def hook_gone(self, rid: int, now: float) -> list[dict]:
        """Claude Code stopped waiting on request `rid`'s hook: something else answered it."""
        return self._ended_elsewhere([rid], now) + self._changed(now)

    def _turn_over(self, key: str, a: Agent, now: float) -> list[dict]:
        """Agent `key`'s turn ended: done, or in a previous chat idle, and a sub-agent there removed."""
        out = self._close_for(key)
        for of in [of for of in self.tool_uses if of[0] == key]:
            del self.tool_uses[of]  # A call refused gets no hook of its own
        if not a.active and "/" in key:
            out.append({"type": "remove", "id": self.agents.pop(key).id})  # A previous chat's: nothing to come back to
            return out
        a.set_state(DONE if a.active else IDLE, now)
        if a.detail == "Thinking":
            a.detail = ""  # A turn with no tool call leaves nothing it did
        return out

    def _limit_hit(self, key: str, a: Agent, now: float) -> None:
        """`StopFailure` with `error` `rate_limit` ended agent `key`'s turn: it and the deck carry the limit, its
        window from a line the transcript already gave this turn, else UNKNOWN until one comes (DESIGN.md §3)."""
        line = a.limit_line if a.limit_line is not None and a.limit_line[2] >= a.began else None
        a.limit_line = None
        if line is not None:
            self._hold_limit(line[0], line[1], now)
        elif self.limit is None:
            self.limit = (UNKNOWN, None)
        if key in self.agents:  # A previous chat's sub-agent goes with its turn
            a.limit = line[0] if line is not None else UNKNOWN

    def _hold_limit(self, window: str, resets_at: float, now: float) -> None:
        if resets_at > now:
            self.limit = (window, resets_at)

    def limit_of(self, sid: str, agent: str = "") -> str | None:
        """The limit on a session or sub-agent: a window, UNKNOWN, or "" for none; None once it has gone."""
        a = self.agents.get(f"{sid}/{agent}" if agent else sid)
        return None if a is None else a.limit

    def working(self, sid: str, agent: str = "") -> bool | None:
        """Whether a session or sub-agent is working; None once it has gone."""
        a = self.agents.get(f"{sid}/{agent}" if agent else sid)
        return None if a is None else a.state == WORKING

    def busy(self) -> bool:
        """Whether any agent is at work: the plan's usage moves then (usage_refresh.py)."""
        return any(a.state == WORKING for a in self.agents.values())

    def reset_passed(self, now: float) -> bool:
        """True once for each window whose `resets_at` has passed since the figures came: a fresh fetch has the new
        window's share, where the deck shows none until one comes (DESIGN.md §3)."""
        passed = False
        for name in ("five_hour", "seven_day"):
            w = self.rate_limits.get(name) if isinstance(self.rate_limits, dict) else None
            at = w.get("resets_at") if isinstance(w, dict) else None
            if at is not None and float(at) <= now and (name, at) not in self.resets_seen:
                self.resets_seen.add((name, at))
                passed = True
        return passed

    def _usage(self, now: float) -> list[dict]:
        if self.limit is not None and self.limit[1] is not None and now >= self.limit[1]:
            self.limit = None  # Reset: the window is the plan's figures again
        held = self.limit[0] if self.limit is not None else ""

        def window(name):
            if held == name:
                # At its limit: full, until its reset (DESIGN.md §3), whatever the last figures said.
                return 100, max(0, math.ceil((float(self.limit[1]) - now) / 60))
            w = self.rate_limits.get(name)
            if not isinstance(w, dict) or w.get("used_percentage") is None:
                return -1, -1
            at = w.get("resets_at")
            if at is not None and float(at) <= now:
                # Past its reset the share is the old window's: unknown until a status line or a new fetch says,
                # as Claude Code drops a window once its resets_at passes (DESIGN.md §3).
                return -1, -1
            mins = math.ceil((float(at) - now) / 60) if at is not None else -1
            return percent(w["used_percentage"]), mins

        fh, sd = window("five_hour"), window("seven_day")
        u = {"type": "usage", "five_hour_pct": fh[0], "five_hour_resets_min": fh[1],
             "seven_day_pct": sd[0], "seven_day_resets_min": sd[1]}
        if held:
            u["limit"] = held
        if u == self.usage_sent or (not self.rate_limits and not held and self.usage_sent is None):
            return []
        self.usage_sent = u
        return [u]

    # Inputs --------------------------------------------------------------------------------------------------

    def feed(self, kind: str, data: dict, now: float) -> list[dict]:
        if not isinstance(data, dict):
            return []
        if kind == "hook":
            out = self._hook(data, now)
        elif kind == "status":
            out = self._status(data, now)
        elif kind == "subagent-status":
            out = self._subagent_status(data, now)
        elif kind == "transcript":
            out = self._transcript(data, now)
        elif kind == "usage-cache":
            out = self._usage_cache(data)
        else:
            return []
        return out + self._changed(now) + self._usage(now)

    def tick(self, now: float) -> list[dict]:
        return self._stale(now) + self._usage(now)

    def _stale(self, now: float) -> list[dict]:
        """Sessions gone quiet. One other than the chat last prompted that has had no hook for STALE_S becomes a
        previous chat: idle and grey, its sub-agents gone, as a `Stop` would leave it. A previous chat that has had no
        hook for GONE_S since it went grey leaves the deck with its sub-agents. A request held keeps either from
        happening (DESIGN.md §3)."""
        out: list[dict] = []
        swept = False
        held = {k for k, _ in self.requests.values()}
        for sid in [k for k in self.agents if "/" not in k]:
            if sid not in self.agents or any(k in held for k in self._family(sid)):
                continue
            a = self.agents[sid]
            if a.active and sid != self.active_sid and now - a.heard >= STALE_S:
                swept = True
                for k in self._family(sid):
                    if "/" in k:
                        out.append({"type": "remove", "id": self.agents.pop(k).id})
                a.active, a.grey_at = False, now
                a.set_state(IDLE, now)
                if a.detail == "Thinking":
                    a.detail = ""
            elif not a.active and now - max(a.heard, a.grey_at) >= GONE_S:
                swept = True
                for k in sorted(self._family(sid), key=lambda k: k == sid):  # sub-agents first, as SessionEnd
                    out.append({"type": "remove", "id": self.agents.pop(k).id})
        return out + self._changed(now) if swept else out

    def snapshot(self, now: float) -> list[dict]:
        """Everything the device should show, after a reset: for a deck that has just started or come back."""
        agents = sorted(self.agents.values(), key=lambda a: (a.parent != 0, a.id))
        out = [{"type": "reset"}] + [self._for_deck(a, now) for a in agents]
        if self.usage_sent is not None:
            out.append(self.usage_sent)
        return out + [self.request_records[rid] for rid in sorted(self.request_records)]

    def answered(self, rid: int, now: float) -> list[dict]:
        """The device answered request `rid` and closed it itself: its agent works on."""
        key, _ = self._forget(rid) or (None, None)
        if key is None:
            return []
        if key in self.agents and not any(k == key for k, _ in self.requests.values()):
            self.agents[key].set_state(WORKING, now)
            self.agents[key].heard = now
        return self._changed(now)

    def answered_question(self, rid: int, part: int, chosen: int, now: float) -> tuple[list[dict], bool, dict | None]:
        """The device's answer to part `part` of question `rid`: bit n for option n, 0 to leave it to the terminal.
        Gives the records it makes, whether the call is settled, and the answers Claude Code gets, keyed by question
        as AskUserQuestion takes them; settled with none, the terminal asks. A resend of an old part changes nothing."""
        ask = self.asks.get(rid)
        if ask is None or part != ask.part:
            return [], False, None
        q = ask.questions[part]
        labels = [str(o["label"]) for i, o in enumerate(q["options"]) if chosen >> i & 1]
        if not labels:
            self._forget(rid)
            return [], True, None
        ask.answers[q.get("question", "")] = ", ".join(labels)
        ask.part += 1
        if ask.part < len(ask.questions):
            key, _ = self.requests[rid]
            record = question_record(rid, self.agents[key].id, ask.questions, ask.part)
            self.request_records[rid] = record
            return [record], False, None
        answers = ask.answers
        return self.answered(rid, now), True, answers

    def expire(self, rid: int, now: float) -> list[dict]:
        """Request `rid` held past the bridge's hold: the device closes it, and Claude Code asks in the terminal."""
        if self._forget(rid) is None:
            return []
        return [{"type": "close", "id": rid, "reason": "timed_out"}]

    def _hook(self, h: dict, now: float) -> list[dict]:
        event = h.get("hook_event_name", "")
        sid = h.get("session_id", "")
        if not sid:
            return []
        out: list[dict] = []

        if event == "SessionEnd":
            gone = [k for k in self.agents if k == sid or k.startswith(sid + "/")]
            for k in gone:
                out += self._close_for(k)
            # Sub-agents first, so the device never holds an orphan it did not need to.
            for k in sorted(gone, key=lambda k: k == sid):
                out.append({"type": "remove", "id": self.agents.pop(k).id})
            if sid == self.active_sid:
                self.active_sid = None  # The next chat prompted, or opened, is orange
            return out

        if event == "SubagentStart":
            a = self._subagent(sid, h.get("agent_id", ""), h.get("agent_type", ""), h.get("cwd", ""), now)
            a.set_state(WORKING, now)
            a.heard = now
            return out

        key, a = self._actor(h, now)
        if a is None:
            return out
        a.heard = self.agents[sid].heard = now  # A sub-agent's hook says its session is alive too
        if event != "SessionStart":
            self._wake(sid)  # A previous chat that speaks is current again; opening a chat is not work
        effort = h.get("effort")
        if isinstance(effort, dict) and effort.get("level"):
            a.effort = str(effort["level"])  # On a hook's input since Claude Code documents it there
        if h.get("session_title") and key == sid:
            a.name = fit(to_glass(h["session_title"]), MAX_NAME_CHARS)  # As Claude Code titles the session

        prompt = str(h.get("prompt", "")).lstrip()
        if event == "SessionStart":
            pass  # A page, idle until the first prompt
        elif event == "UserPromptSubmit" and prompt.startswith(NOTICE_PROMPT):
            pass  # Maybe no turn, so no Stop to end one: a turn it does start shows from its first tool
        elif event == "UserPromptSubmit" and prompt.startswith(PEER_PROMPTS):
            # A turn, not the developer's: nothing they were asked is answered, and it takes no chat over.
            self._new_turn(now)
            if not any(k == key for k, _ in self.requests.values()):
                a.set_state(WORKING, now)
                a.began, a.detail = now, "Thinking"
        elif event == "UserPromptSubmit":
            self._new_turn(now)
            # A deny in the terminal fires no hook; one with feedback arrives as this prompt. A sub-agent's
            # request still open was denied, and the sub-agent carries on until its own SubagentStop.
            for k in [k for k in self.agents if k.startswith(sid + "/")]:
                closed = self._close_for(k)
                if closed:
                    self.agents[k].set_state(WORKING, now)
                out += closed
            out += self._close_for(key)
            a.set_state(WORKING, now)
            a.began, a.detail = now, "Thinking"
            if key == sid:
                out += self._take_over(sid, now)
                # The session's sub-agents that finished go with the turn they worked in — the developer's choice,
                # 2026-10-29; one still running, in the background or after a deny, stays.
                for k in [k for k, x in self.agents.items() if k.startswith(sid + "/") and x.state == DONE]:
                    out.append({"type": "remove", "id": self.agents.pop(k).id})
        elif event == "PreToolUse":
            out += self._close_for(key)
            a.set_state(WORKING, now)
            a.detail = tool_summary(h.get("tool_name", ""), h.get("tool_input", {}))
            if h.get("tool_use_id"):
                calls = self.tool_uses.setdefault((key, h.get("tool_name", "")), {})
                calls[str(h["tool_use_id"])] = h.get("tool_input", {})
        elif event in ("PostToolUse", "PostToolUseFailure", "PermissionDenied"):
            # The tool ran or was refused: a request it made was answered somewhere else. A sub-agent's
            # request is seen to carry agent_id (§15) though not documented to; looking on its session hedges.
            use = str(h.get("tool_use_id") or "")
            self.tool_uses.get((key, h.get("tool_name", "")), {}).pop(use, None)
            closed = self._close_for(key, tool=h.get("tool_name"), use=use)
            if not closed and key != sid:
                closed = self._close_for(sid, tool=h.get("tool_name"), use=use)
                if closed and not any(k == sid for k, _ in self.requests.values()):
                    self.agents[sid].set_state(WORKING, now)
            out += closed
            # A sub-agent's last tool can be heard of after its SubagentStop: a finished one is not at work again for
            # it. One resumed is heard of first by its SubagentStart or its PreToolUse (DESIGN.md §3).
            late = key != sid and a.state == DONE
            if not late and not any(k == key for k, _ in self.requests.values()):
                a.set_state(WORKING, now)
        elif event == "PermissionRequest" and h.get("tool_name", "") in TERMINAL_ONLY:
            # The terminal is asking now, and the deck asks too: whichever is answered first settles it (DESIGN.md §4).
            a.set_state(NEEDS_YOU, now)
            a.detail = tool_summary(h.get("tool_name", ""), h.get("tool_input", {}))
            questions = question_parts(h.get("tool_input", {}))
            if questions and self.asks_questions:
                rid = self.next_request
                self.next_request = self.next_request % 0xFFFFFFFF + 1
                self.requests[rid] = (key, h["tool_name"])
                self._hold_use(rid, key, h["tool_name"], h.get("tool_input", {}))
                self.asks[rid] = Ask(questions)
                out += self._changed(now)  # The page shows Needs you before its question opens
                record = question_record(rid, a.id, questions, 0)
                self.request_records[rid] = record
                out.append(record)
            elif questions and self.listen_questions:
                # No deck takes it, so the terminal alone asks: a deck that only listens is told there is a question,
                # held for nothing, closed as a request would be (DESIGN.md §10.8)
                for gone in [r for r, k in self.notices.items() if k not in self.agents]:
                    del self.notices[gone]
                rid = self.next_request
                self.next_request = self.next_request % 0xFFFFFFFF + 1
                self.notices[rid] = key
                out += self._changed(now)
                whole = question_record(rid, a.id, questions, 0)
                out.append({**{k: whole[k] for k in ("type", "id", "agent", "part", "tool")}, "listen_only": True})
        elif event == "PermissionRequest":
            tool = h.get("tool_name", "")
            whole, cut_whole = cut_body(request_body(tool, h.get("tool_input", {})), MAX_BODY_BYTES)
            body, cut = cut_body(whole, self.body_bytes)
            cut = cut or cut_whole
            rid = self.next_request
            self.next_request = self.next_request % 0xFFFFFFFF + 1
            self.requests[rid] = (key, tool)
            self._hold_use(rid, key, tool, h.get("tool_input", {}))
            a.set_state(NEEDS_YOU, now)
            a.detail = tool_summary(tool, h.get("tool_input", {}))
            out += self._changed(now)  # The page shows Needs you before its request opens
            record = {"type": "request", "id": rid, "agent": a.id, "tool": fit(to_glass(tool), TOOL_CHARS),
                      "body": body, "cut": cut}
            self.request_records[rid] = record
            self.request_bodies[rid] = (whole, cut_whole)
            out.append(record)
        elif event == "Notification":
            # A notice carries no agent_id: the terminal's prompt for a request already shown is the request's
            # own agent waiting, not the session.
            asking = any(k == sid or k.startswith(sid + "/") for k, _ in self.requests.values())
            if h.get("notification_type") in NEEDS_YOU_NOTICES and not asking:
                a.set_state(NEEDS_YOU, now)
        elif event in ("Stop", "SubagentStop"):
            out += self._turn_over(key, a, now)
        elif event == "StopFailure":
            # An API error ended the turn, in place of Stop `[CC]`: over all the same, whatever the error. A usage
            # limit's is `rate_limit`, and the done record carries the limit, as the deck's cue plays on it.
            out += self._turn_over(key, a, now)
            if h.get("error") == "rate_limit":
                self._limit_hit(key, a, now)
        return out

    def _new_turn(self, now: float) -> None:
        """A prompt starts a turn: the limit is let go, and a turn the limit rejects again sets it again."""
        self.limit, self.limit_cleared = None, now

    def _status(self, s: dict, now: float) -> list[dict]:
        sid = s.get("session_id", "")
        if not sid:
            return []
        cw = s.get("context_window") if isinstance(s.get("context_window"), dict) else {}
        model = s.get("model") if isinstance(s.get("model"), dict) else {}
        if cw.get("context_window_size") and model.get("id"):
            self.windows[base_model(model["id"])] = int(cw["context_window_size"])
        if isinstance(s.get("rate_limits"), dict) and s["rate_limits"]:
            self.rate_limits, self.rate_limits_at = s["rate_limits"], now
        # A status line keeps no session on the deck: every open chat draws one, however old. Only a hook puts a
        # session there; a status line names and measures one already shown (the developer, 2026-11-15).
        a = self.agents.get(sid)
        if a is None:
            return []
        if s.get("session_name"):
            a.name = fit(to_glass(s["session_name"]), MAX_NAME_CHARS)
        if cw.get("used_percentage") is not None:
            a.context_pct = percent(cw["used_percentage"])
            a.has_status = True
        return []

    def _subagent_status(self, s: dict, now: float) -> list[dict]:
        """Nothing: the transcript gives a sub-agent's tokens, in every session, the status line or not."""
        return []

    def _transcript(self, t: dict, now: float) -> list[dict]:
        sid, agent = t.get("session_id", ""), t.get("agent_id", "")
        a = self.agents.get(f"{sid}/{agent}" if agent else sid)
        if a is None:
            return []
        if t.get("tool_started") or t.get("tool_results"):
            # Allowed in the terminal, the call running now; or over, one refused among them (DESIGN.md §4)
            settled = {*t.get("tool_started", ()), *t.get("tool_results", ())}
            return self._ended_elsewhere([r for r, use in self.request_uses.items() if use in settled], now)
        if isinstance(t.get("limit"), dict):
            return self._limit_line(f"{sid}/{agent}" if agent else sid, a, t, now)
        if t.get("interrupted") is not None:
            # A refusal in the terminal, or Esc: the turn is over and no Stop or SubagentStop says so (DESIGN.md §3).
            return self._turn_over(f"{sid}/{agent}" if agent else sid, a, now) if t["interrupted"] >= a.began else []
        if t.get("description") and agent:
            a.name = fit(to_glass(t["description"]), MAX_NAME_CHARS)  # As Claude Code's agent map titles it
        if t.get("title") and not agent:
            a.name = fit(to_glass(t["title"]), MAX_NAME_CHARS)  # As Claude Code's session list titles it
        if t.get("model"):
            a.model = model_name(t["model"])
        if t.get("effort"):
            a.effort = str(t["effort"])
        context = t.get("context_tokens")
        if context is not None:
            # As Claude Code's agent map counts them: a session's context, a sub-agent's with its last response.
            a.tokens = max(0, int(context) + (int(t.get("response_tokens") or 0) if agent else 0))
        if context is None or agent or a.has_status:
            return []
        model = base_model(t.get("model", ""))
        window = self.windows.get(model) or self.context_window or KNOWN_WINDOWS.get(model)
        if window:
            a.context_pct = percent(int(context) * 100 / window)
        return []

    def _limit_line(self, key: str, a: Agent, t: dict, now: float) -> list[dict]:
        """The transcript's line for a usage limit: its window and reset, for the deck and the agent whose turn it
        ended. One older than the agent's turn, or than the last prompt, is history (DESIGN.md §3)."""
        window, resets_at, at = t["limit"].get("window"), t["limit"].get("resets_at"), t.get("at")
        if window not in LIMIT_WINDOWS or not isinstance(resets_at, (int, float)) or not isinstance(at, (int, float)):
            return []
        if at < a.began or at < self.limit_cleared:
            return []
        self._hold_limit(window, float(resets_at), now)
        if a.state in (DONE, IDLE):
            a.limit = window  # Its StopFailure came first: the window replaces UNKNOWN
        else:
            a.limit_line = (window, float(resets_at), float(at))  # Its StopFailure is still to come
        return []

    def _usage_cache(self, u: dict) -> list[dict]:
        at = float(u.get("fetched_at") or 0)
        limits = {k: u[k] for k in ("five_hour", "seven_day") if isinstance(u.get(k), dict)}
        if limits and at >= self.rate_limits_at:
            self.rate_limits, self.rate_limits_at = limits, at
        return []
