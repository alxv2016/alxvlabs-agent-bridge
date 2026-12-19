"""The bridge's checks, with no board and no Claude Code (DESIGN.md §2).

    python3 -m unittest discover -s .

Every fixtures/<name>.inputs.jsonl replays into its <name>.records.jsonl; then the rules one by one, the
installer on a scratch settings file, joining a network from the deck on a made-up macOS, and hook.py through a
running bridge.
"""

from __future__ import annotations

import contextlib
import errno
import glob
import io
import ssl
import shutil
import hmac
import hashlib
import json
import os
import queue
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import bridge  # noqa: E402
import hook  # noqa: E402
import install  # noqa: E402
import pairing  # noqa: E402
import plugin_state  # noqa: E402
from replay import load, replay  # noqa: E402
import state  # noqa: E402
from state import BODY_BYTES, GONE_S, MAX_BODY_BYTES, STALE_S, Deck, cut_body, kind_name, model_name, to_glass  # noqa: E402
from transcripts import Transcripts  # noqa: E402
from usage_cache import UsageCache  # noqa: E402
from usage_refresh import AFTER_TURN_S, BUSY_S, MIN_GAP_S, UsageRefresh  # noqa: E402
import serial_link  # noqa: E402
import wifi  # noqa: E402
import net_link  # noqa: E402
import browse  # noqa: E402
from link import decode as decode_line, encode as encode_line  # noqa: E402

# The paired decks' ids in a scratch file: a test never writes the developer's own.
pairing.IDS_PATH = os.path.join(tempfile.mkdtemp(prefix="bridge-test-"), "paired.json")
# And the listeners beside them: a test never marks the developer's own decks as listening (DESIGN.md §10.8).
pairing.LISTENERS_PATH = os.path.join(os.path.dirname(pairing.IDS_PATH), "listeners.json")
# And a `security` that is not there: a test never reaches the developer's Keychain, even by a hello on the cable.
pairing.SECURITY = os.path.join(tempfile.mkdtemp(prefix="bridge-test-"), "security")


def h(event, sid="s1", cwd="/Users/dev/web-shop", **kw):
    return {"session_id": sid, "cwd": cwd, "hook_event_name": event, **kw}


class Fixtures(unittest.TestCase):
    def test_every_recording_replays_into_its_records(self):
        inputs = sorted(glob.glob(os.path.join(HERE, "fixtures", "*.inputs.jsonl")))
        self.assertTrue(inputs)
        for path in inputs:
            with self.subTest(os.path.basename(path)):
                self.assertEqual(replay(load(path)), load(path.replace(".inputs.", ".records.")))


class Rules(unittest.TestCase):
    def test_characters_the_faces_lack_become_question_marks(self):
        self.assertEqual(to_glass("café • 25°\tx\ny"), "caf? • 25° x y")
        self.assertEqual(to_glass("a\r\n\tb", multiline=True), "a\n  b")

    def test_a_body_is_cut_on_a_character_at_the_cap(self):
        body, cut = cut_body("a" * (BODY_BYTES - 1) + "•")
        self.assertTrue(cut)
        self.assertEqual(body, "a" * (BODY_BYTES - 1))
        self.assertEqual(cut_body("a" * BODY_BYTES), ("a" * BODY_BYTES, False))

    def test_a_request_answered_in_the_terminal_closes(self):
        d = Deck()
        d.feed("hook", h("PreToolUse", tool_name="Bash", tool_input={"command": "ls"}), 0)
        out = d.feed("hook", h("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}), 1)
        self.assertEqual([r["type"] for r in out], ["agent", "request"])
        self.assertEqual(out[0]["state"], "needs_you")
        out = d.feed("hook", h("PostToolUse", tool_name="Bash"), 2)
        self.assertEqual(out[0], {"type": "close", "id": 1, "reason": "answered_elsewhere"})
        self.assertEqual(out[1]["state"], "working")

    def test_a_sub_agents_record_carries_its_type_as_kind(self):
        d = Deck()
        out = d.feed("hook", h("SubagentStart", agent_id="a1", agent_type="doc-reviewer"), 0)
        sub = [r for r in out if r.get("type") == "agent" and r.get("parent")]
        self.assertEqual(sub[-1]["kind"], "Doc reviewer")
        self.assertNotIn("kind", [r for r in out if r.get("type") == "agent" and not r.get("parent")][-1])
        self.assertEqual(kind_name("general-purpose"), "General purpose")
        self.assertEqual(kind_name("Explore"), "Explore")
        self.assertEqual(kind_name("anthropic-skills:code_reviewer"), "Code reviewer")

    def test_a_sub_agents_tool_closes_a_request_on_its_session(self):
        d = Deck()
        d.feed("hook", h("SubagentStart", agent_id="a1", agent_type="Explore"), 0)
        d.feed("hook", h("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}), 1)
        out = d.feed("hook", h("PostToolUse", agent_id="a1", agent_type="Explore", tool_name="Bash"), 2)
        self.assertIn({"type": "close", "id": 1, "reason": "answered_elsewhere"}, out)

    def test_the_terminals_prompt_for_a_sub_agents_request_leaves_the_session_be(self):
        d = Deck()
        d.feed("hook", h("SubagentStart", agent_id="a1", agent_type="Explore"), 0)
        d.feed("hook", h("Stop"), 1)
        d.feed("hook", h("PermissionRequest", agent_id="a1", tool_name="Bash", tool_input={"command": "ls"}), 2)
        d.feed("hook", h("Notification", notification_type="permission_prompt"), 3)
        self.assertEqual((d.agents["s1"].state, d.agents["s1/a1"].state), ("done", "needs_you"))

    def test_a_request_denied_in_the_terminal_closes_at_the_next_prompt(self):
        d = Deck()
        d.feed("hook", h("SubagentStart", agent_id="a1", agent_type="Explore"), 0)
        d.feed("hook", h("PermissionRequest", agent_id="a1", tool_name="Bash", tool_input={"command": "ls"}), 1)
        out = d.feed("hook", h("UserPromptSubmit"), 2)
        self.assertEqual(out[0], {"type": "close", "id": 1, "reason": "answered_elsewhere"})
        self.assertEqual(d.agents["s1/a1"].state, "working")

    def test_an_agent_claude_code_runs_for_itself_makes_no_page(self):
        d = Deck()
        d.feed("hook", h("Stop"), 0)
        out = d.feed("hook", h("SubagentStop", agent_id="helper", agent_type=""), 1)
        self.assertEqual(out, [])
        self.assertEqual(list(d.agents), ["s1"])

    def test_a_question_waits_on_the_developer_with_no_request(self):
        d = Deck()
        out = d.feed("hook", h("PermissionRequest", tool_name="AskUserQuestion",
                               tool_input={"questions": [{"question": "Approve the test?"}]}), 0)
        self.assertEqual([r["type"] for r in out], ["agent"])
        self.assertEqual((out[0]["state"], out[0]["detail"]), ("needs_you", "Question: Approve the test?"))

    def test_a_session_is_named_by_claude_codes_title_else_claude_code(self):
        d = Deck()
        out = d.feed("hook", h("SessionStart"), 0)
        self.assertEqual(out[0]["name"], "Claude Code")
        self.assertEqual(d.feed("hook", h("UserPromptSubmit", session_title="Fix the build"), 1)[0]["name"],
                         "Fix the build")
        self.assertEqual(d.feed("status", {"session_id": "s1", "session_name": "renamed"}, 2)[0]["name"], "renamed")
        self.assertEqual(d.feed("transcript", {"session_id": "s1", "title": "Next animation work"}, 3)[0]["name"],
                         "Next animation work")

    def test_the_status_lines_tokens_are_context_not_what_was_written(self):
        d = Deck()
        d.feed("hook", h("SessionStart"), 0)
        out = d.feed("status", {"session_id": "s1", "context_window": {"used_percentage": 8,
                                                                       "total_input_tokens": 15500}}, 0)
        self.assertEqual((out[0]["context_pct"], out[0]["tokens"]), (8, 0))
        d.feed("hook", h("SubagentStart", agent_id="a1", agent_type="Explore"), 1)
        self.assertEqual(d.feed("subagent-status", {"session_id": "s1", "tasks": [{"id": "a1", "tokenCount": 900}]},
                                2), [])

    def test_the_next_prompt_clears_the_sub_agents_that_finished(self):
        d = Deck()
        d.feed("hook", h("SubagentStart", agent_id="a1", agent_type="Explore"), 0)
        d.feed("hook", h("SubagentStart", agent_id="a2", agent_type="Explore"), 0)
        d.feed("hook", h("SubagentStop", agent_id="a1", agent_type="Explore"), 1)
        out = d.feed("hook", h("UserPromptSubmit"), 2)
        self.assertIn({"type": "remove", "id": 2}, out)
        self.assertEqual(sorted(d.agents), ["s1", "s1/a2"])  # the one still running stays

    def test_a_deck_too_old_for_idle_gets_done_and_no_active(self):
        d = Deck()
        d.shows_idle = False
        d.feed("hook", h("UserPromptSubmit", sid="a"), 0)
        d.feed("hook", h("Stop", sid="a"), 1)
        out = d.feed("hook", h("UserPromptSubmit", sid="b"), 2)
        previous = [r for r in out if r["type"] == "agent" and r["id"] == d.agents["a"].id]
        self.assertEqual(previous, [])  # nothing it can show has changed
        records = [r for r in d.snapshot(3) if r["type"] == "agent"]
        self.assertEqual({r["state"] for r in records}, {"done", "working"})
        self.assertFalse(any("active" in r for r in records))

    def test_a_previous_chat_interrupted_goes_idle_when_it_stays_quiet(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", sid="a"), 0)
        d.feed("hook", h("SubagentStart", sid="a", agent_id="s", agent_type="Plan"), 0)
        d.feed("hook", h("UserPromptSubmit", sid="b"), 1)
        self.assertEqual(d.tick(STALE_S - 1), [])
        sub = d.agents["a/s"].id
        out = d.tick(STALE_S)
        self.assertIn({"type": "remove", "id": sub}, out)
        self.assertEqual(d.agents["a"].state, "idle")
        self.assertEqual(d.agents["b"].state, "working")  # the active chat is never swept

    def test_a_previous_chats_open_request_keeps_it_from_the_sweep(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", sid="a"), 0)
        d.feed("hook", h("UserPromptSubmit", sid="b"), 1)
        d.feed("hook", h("PermissionRequest", sid="a", tool_name="Bash", tool_input={"command": "ls"}), 2)
        d.agents["a"].state = "working"
        d.tick(STALE_S + 3)
        self.assertEqual(d.agents["a"].state, "working")

    def test_a_sub_agents_hooks_keep_its_session_from_the_sweep(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", sid="a"), 0)
        d.feed("hook", h("SubagentStart", sid="a", agent_id="s", agent_type="Plan"), 0)
        d.feed("hook", h("UserPromptSubmit", sid="b"), 1)
        d.feed("hook", h("PreToolUse", sid="a", agent_id="s", agent_type="Plan", tool_name="Read", tool_input={}), STALE_S)
        d.tick(STALE_S + 1)
        self.assertEqual(d.agents["a"].state, "working")

    def test_an_allow_late_in_its_hold_keeps_the_agent_from_the_sweep(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", sid="a"), 0)
        d.feed("hook", h("UserPromptSubmit", sid="b"), 1)
        d.feed("hook", h("PermissionRequest", sid="a", tool_name="Bash", tool_input={"command": "ls"}), 2)
        d.answered(next(iter(d.requests)), STALE_S + 2)
        d.tick(STALE_S + 3)
        self.assertEqual(d.agents["a"].state, "working")

    def test_a_sweep_clears_thinking_and_a_current_chats_new_sub_agent_is_orange(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", sid="a"), 0)
        d.feed("hook", h("UserPromptSubmit", sid="b"), 1)
        d.feed("hook", h("SessionEnd", sid="b", reason="other"), 2)
        d.feed("hook", h("SubagentStart", sid="a", agent_id="s", agent_type="Plan"), 2)
        self.assertTrue(d.agents["a/s"].active)  # a still at work: current, and so is what it starts
        d.feed("hook", h("SubagentStop", sid="a", agent_id="s", agent_type="Plan"), 3)
        d.tick(STALE_S + 4)
        self.assertEqual((d.agents["a"].state, d.agents["a"].detail, d.agents["a"].active), ("idle", "", False))
    def test_the_active_chat_ending_leaves_the_next_one_orange(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", sid="a"), 0)
        d.feed("hook", h("Stop", sid="a"), 1)
        d.feed("hook", h("UserPromptSubmit", sid="b"), 2)
        d.feed("hook", h("SessionEnd", sid="b", reason="other"), 3)
        d.feed("hook", h("SessionStart", sid="c"), 4)
        self.assertTrue(d.agents["c"].active)
        self.assertFalse(d.agents["a"].active)  # a previous chat stays one until it speaks
    def test_a_prompt_makes_its_chat_the_active_one_and_a_done_one_idle(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", sid="a"), 0)
        d.feed("hook", h("Stop", sid="a"), 1)
        self.assertNotIn("active", d.agents["a"].record(1))  # the chat in use says nothing, as an older record
        out = d.feed("hook", h("UserPromptSubmit", sid="b"), 2)
        previous = [r for r in out if r["type"] == "agent" and r["id"] == d.agents["a"].id]
        self.assertEqual([(r["state"], r["active"]) for r in previous], [("idle", False)])
        self.assertEqual(d.agents["b"].state, "working")
        self.assertNotIn("active", d.agents["b"].record(2))

    def test_a_previous_chat_prompted_takes_over_again(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", sid="a"), 0)
        d.feed("hook", h("Stop", sid="a"), 1)
        d.feed("hook", h("UserPromptSubmit", sid="b"), 2)
        d.feed("hook", h("Stop", sid="b"), 3)
        d.feed("hook", h("UserPromptSubmit", sid="a"), 4)
        self.assertEqual((d.agents["a"].state, d.agents["a"].active), ("working", True))
        self.assertEqual((d.agents["b"].state, d.agents["b"].active), ("idle", False))

    def test_two_chats_at_work_both_stay_current_with_their_sub_agents(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", sid="a"), 0)
        d.feed("hook", h("SubagentStart", sid="a", agent_id="x", agent_type="Explore"), 0)
        d.feed("hook", h("UserPromptSubmit", sid="b"), 1)
        d.feed("hook", h("SubagentStart", sid="b", agent_id="y", agent_type="Plan"), 1)
        for k in ("a", "a/x", "b", "b/y"):
            self.assertTrue(d.agents[k].active, k)
            self.assertNotIn("active", d.agents[k].record(2), k)
        out = d.feed("hook", h("Stop", sid="a"), 2)
        self.assertEqual([r["state"] for r in out if r["type"] == "agent"], ["done"])  # its own done, orange

    def test_a_chat_that_finished_goes_grey_when_another_is_prompted(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", sid="a"), 0)
        d.feed("hook", h("UserPromptSubmit", sid="b"), 1)
        d.feed("hook", h("Stop", sid="a"), 2)
        self.assertTrue(d.agents["a"].active)  # finished, but nothing has come since
        d.feed("hook", h("UserPromptSubmit", sid="b"), 3)
        self.assertEqual((d.agents["a"].state, d.agents["a"].active), ("idle", False))
    def test_a_chat_with_a_sub_agent_at_work_is_not_taken_over(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", sid="a"), 0)
        d.feed("hook", h("SubagentStart", sid="a", agent_id="done", agent_type="Explore"), 0)
        d.feed("hook", h("SubagentStart", sid="a", agent_id="busy", agent_type="Plan"), 0)
        d.feed("hook", h("SubagentStop", sid="a", agent_id="done", agent_type="Explore"), 1)
        d.feed("hook", h("Stop", sid="a"), 1)
        out = d.feed("hook", h("UserPromptSubmit", sid="b"), 2)
        self.assertFalse([r for r in out if r["type"] == "remove"])
        self.assertEqual({k: d.agents[k].active for k in ("a", "a/done", "a/busy")},
                         {"a": True, "a/done": True, "a/busy": True})

    def test_a_chat_taken_over_loses_its_finished_sub_agents(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", sid="a"), 0)
        d.feed("hook", h("SubagentStart", sid="a", agent_id="done", agent_type="Explore"), 0)
        d.feed("hook", h("SubagentStop", sid="a", agent_id="done", agent_type="Explore"), 1)
        d.feed("hook", h("Stop", sid="a"), 1)
        gone = d.agents["a/done"].id
        out = d.feed("hook", h("UserPromptSubmit", sid="b"), 2)
        self.assertIn({"type": "remove", "id": gone}, out)
        self.assertEqual((d.agents["a"].state, d.agents["a"].active), ("idle", False))
    def test_a_current_chats_sub_agent_finishes_done_whichever_chat_was_prompted(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", sid="a"), 0)
        d.feed("hook", h("SubagentStart", sid="a", agent_id="busy", agent_type="Plan"), 0)
        d.feed("hook", h("UserPromptSubmit", sid="b"), 1)
        out = d.feed("hook", h("SubagentStop", sid="a", agent_id="busy", agent_type="Plan"), 2)
        self.assertFalse([r for r in out if r["type"] == "remove"])
        self.assertEqual((d.agents["a/busy"].state, d.agents["a/busy"].active), ("done", True))
    def test_a_chats_request_opens_and_a_new_chat_appears_grey(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", sid="a"), 0)
        d.feed("hook", h("UserPromptSubmit", sid="b"), 1)
        out = d.feed("hook", h("PermissionRequest", sid="a", tool_name="Bash", tool_input={"command": "ls"}), 2)
        self.assertEqual([r["agent"] for r in out if r["type"] == "request"], [d.agents["a"].id])
        self.assertEqual((d.agents["a"].state, d.agents["a"].active), ("needs_you", True))
        d.feed("hook", h("SessionStart", sid="c"), 3)
        self.assertEqual((d.agents["c"].state, d.agents["c"].active), ("idle", False))  # opened, nothing done yet

    def test_a_previous_chat_that_speaks_is_current_again(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", sid="a"), 0)
        d.feed("hook", h("Stop", sid="a"), 1)
        d.feed("hook", h("UserPromptSubmit", sid="b"), 2)
        self.assertFalse(d.agents["a"].active)
        d.feed("hook", h("SessionStart", sid="a"), 3)
        self.assertFalse(d.agents["a"].active)  # opening it again is not work
        d.feed("hook", h("PreToolUse", sid="a", tool_name="Read", tool_input={}), 4)
        self.assertEqual((d.agents["a"].state, d.agents["a"].active), ("working", True))

    def test_a_previous_chat_leaves_the_deck_once_quiet(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", sid="a"), 0)
        d.feed("hook", h("SubagentStart", sid="a", agent_id="x", agent_type="Plan"), 0)
        d.feed("hook", h("SubagentStop", sid="a", agent_id="x", agent_type="Plan"), 0)
        d.feed("hook", h("SubagentStart", sid="a", agent_id="y", agent_type="Plan"), 0)
        d.feed("hook", h("Stop", sid="a"), 1)
        d.agents["a/y"].state = "idle"  # a sub-agent left behind, neither at work nor done
        d.feed("hook", h("UserPromptSubmit", sid="b"), 10)
        ids = (d.agents["a/y"].id, d.agents["a"].id)
        self.assertFalse([r for r in d.tick(10 + GONE_S - 1) if r["type"] == "remove"])
        out = d.tick(10 + GONE_S)
        self.assertEqual([r for r in out if r["type"] == "remove"], [{"type": "remove", "id": i} for i in ids])
        self.assertEqual(sorted(d.agents), ["b"])  # the chat in hand never leaves

    def test_a_quiet_chat_goes_grey_then_leaves(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", sid="a"), 0)
        d.feed("hook", h("UserPromptSubmit", sid="b"), 1)
        d.feed("hook", h("PreToolUse", sid="b", tool_name="Bash", tool_input={"command": "sleep"}), 2)
        d.tick(STALE_S)
        self.assertEqual((d.agents["a"].state, d.agents["a"].active), ("idle", False))
        self.assertTrue(d.agents["b"].active)  # the chat last prompted is never swept
        d.tick(STALE_S + GONE_S)
        self.assertNotIn("a", d.agents)

    def test_a_status_line_puts_no_chat_on_the_deck(self):
        d = Deck()
        self.assertEqual(d.feed("status", {"session_id": "old", "session_name": "Last week"}, 0), [])
        self.assertNotIn("old", d.agents)
        d.feed("hook", h("UserPromptSubmit", sid="a"), 1)
        d.feed("hook", h("Stop", sid="a"), 2)
        d.feed("hook", h("UserPromptSubmit", sid="b"), 3)
        d.tick(3 + GONE_S)
        self.assertNotIn("a", d.agents)
        d.feed("status", {"session_id": "a", "context_window": {"used_percentage": 40}}, 3 + GONE_S + 1)
        self.assertNotIn("a", d.agents)  # a status line does not bring a chat back
    def test_a_session_ending_removes_its_sub_agents_first(self):
        d = Deck()
        d.feed("hook", h("SubagentStart", agent_id="a1", agent_type="Explore"), 0)
        out = d.feed("hook", h("SessionEnd", reason="other"), 1)
        self.assertEqual(out, [{"type": "remove", "id": 2}, {"type": "remove", "id": 1}])

    def test_ids_skip_those_in_use_and_never_zero(self):
        d = Deck()
        d.next_agent = 0xFFFF
        d.feed("hook", h("SessionStart", sid="a"), 0)
        d.feed("hook", h("SessionStart", sid="b"), 0)
        self.assertEqual((d.agents["a"].id, d.agents["b"].id), (0xFFFF, 1))

    def test_a_window_past_its_reset_is_unknown_not_zero_minutes(self):
        d = Deck()
        d.feed("status", {"session_id": "s1", "rate_limits": {
            "five_hour": {"used_percentage": 20, "resets_at": 120},
            "seven_day": {"used_percentage": 61, "resets_at": 99999}}}, 0)
        out = d.tick(121)
        self.assertEqual((out[0]["five_hour_pct"], out[0]["five_hour_resets_min"]), (-1, -1))
        self.assertEqual(out[0]["seven_day_pct"], 61)

    def test_usage_is_sent_again_only_as_its_minutes_change(self):
        d = Deck()
        d.feed("status", {"session_id": "s1", "rate_limits": {"five_hour": {"used_percentage": 50,
                                                                           "resets_at": 600}}}, 0)
        self.assertEqual(d.tick(30), [])
        self.assertEqual(d.tick(61)[0]["five_hour_resets_min"], 9)


class OwnPrompts(unittest.TestCase):
    """Prompts Claude Code submits itself, in the hook orders of real sessions `[R]` 2026-10-31 (DESIGN.md §3)."""

    NOTICE = "<task-notification>\n<task-id>a1</task-id>\n<status>completed</status>\n</task-notification>"
    PEER = 'Another Claude session sent a message:\n<agent-message from="a1">[Subagent report]</agent-message>'

    def test_a_sub_agents_request_allowed_late_ends_with_nothing_at_work(self):
        d = Deck()
        sub = {"agent_id": "a1", "agent_type": "general-purpose"}
        d.feed("hook", h("UserPromptSubmit", prompt="run a test"), 0)
        d.feed("hook", h("SubagentStart", **sub), 2)
        d.feed("hook", h("Stop"), 3)  # Run in the background: the session's turn ends at once
        d.feed("hook", h("PreToolUse", tool_name="Bash", tool_use_id="t1", tool_input={"command": "ssh -V"}, **sub), 4)
        d.feed("hook", h("PermissionRequest", tool_name="Bash", tool_input={"command": "ssh -V"}, **sub), 5)
        d.feed("hook", h("Notification", notification_type="permission_prompt"), 11)  # Dismissed: time for the notice
        d.answered(1, 53)
        d.feed("hook", h("PostToolUse", tool_name="Bash", **sub), 54)
        d.feed("hook", h("UserPromptSubmit", prompt=self.PEER), 57)  # The handback starts a turn…
        self.assertEqual(d.agents["s1"].state, "working")
        d.feed("hook", h("SubagentStop", **sub), 57)
        d.feed("hook", h("Stop"), 60)
        out = d.feed("hook", h("UserPromptSubmit", prompt=self.NOTICE), 60)  # …and this one none: no Stop will come
        self.assertEqual(out, [])
        self.assertEqual(d.agents["s1"].state, "done")
        self.assertEqual(d.agents["s1/a1"].state, "done")

    def test_a_notice_that_starts_a_turn_shows_from_its_first_tool(self):
        d = Deck()
        d.feed("hook", h("Stop"), 0)
        d.feed("hook", h("UserPromptSubmit", prompt=self.NOTICE), 1)
        d.feed("hook", h("PreToolUse", tool_name="Bash", tool_input={"command": "git status"}), 2)
        self.assertEqual(d.agents["s1"].state, "working")
        d.feed("hook", h("Stop"), 3)
        self.assertEqual(d.agents["s1"].state, "done")

    def test_a_sub_agents_handback_leaves_anothers_request_open(self):
        for prompt in (self.NOTICE, self.PEER):
            with self.subTest(prompt[:8]):
                d = Deck()
                d.feed("hook", h("SubagentStart", agent_id="a", agent_type="Plan"), 0)
                d.feed("hook", h("SubagentStart", agent_id="b", agent_type="Plan"), 0)
                d.feed("hook", h("PermissionRequest", agent_id="b", agent_type="Plan", tool_name="Bash",
                                 tool_input={"command": "git rm -n x"}), 1)
                out = d.feed("hook", h("UserPromptSubmit", prompt=prompt), 2)
                self.assertEqual([r for r in out if r["type"] == "close"], [])
                self.assertIn(1, d.requests)
                self.assertEqual(d.agents["s1/b"].state, "needs_you")

    def test_a_handback_keeps_the_session_needing_you_while_it_waits(self):
        d = Deck()
        d.feed("hook", h("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}), 0)
        d.feed("hook", h("UserPromptSubmit", prompt=self.PEER), 1)
        self.assertEqual(d.agents["s1"].state, "needs_you")
        self.assertIn(1, d.requests)

    def test_they_take_no_chat_over_and_keep_finished_sub_agents(self):
        for prompt in (self.NOTICE, self.PEER):
            with self.subTest(prompt[:8]):
                d = Deck()
                d.feed("hook", h("UserPromptSubmit", sid="a", prompt="one"), 0)
                d.feed("hook", h("UserPromptSubmit", sid="b", prompt="two"), 1)
                d.feed("hook", h("UserPromptSubmit", sid="a", prompt=prompt), 2)
                self.assertEqual(d.active_sid, "b")
                d.feed("hook", h("SubagentStop", sid="b", agent_id="y", agent_type="Plan"), 3)
                d.feed("hook", h("UserPromptSubmit", sid="b", prompt=prompt), 4)
                self.assertIn("b/y", d.agents)

    def test_the_developers_own_prompt_still_clears_the_finished(self):
        d = Deck()
        d.feed("hook", h("SubagentStop", agent_id="y", agent_type="Plan"), 1)
        d.feed("hook", h("UserPromptSubmit", prompt="what does a <task-notification> mean?"), 2)
        self.assertNotIn("s1/y", d.agents)


class Interrupted(unittest.TestCase):
    """A refusal in the terminal or Esc ends a turn and no hook says so `[R]` 2026-10-31 (DESIGN.md §3)."""

    def test_a_request_refused_in_the_terminal_leaves_nothing_at_work(self):
        d = Deck()
        sub = {"agent_id": "a1", "agent_type": "Plan"}
        d.feed("hook", h("PreToolUse", tool_name="Bash", tool_use_id="t1", tool_input={"command": "git rm -n x"},
                         **sub), 1)
        d.feed("hook", h("PermissionRequest", tool_name="Bash", tool_input={"command": "git rm -n x"}, **sub), 2)
        d.feed("transcript", {"session_id": "s1", "agent_id": "a1", "tool_results": ["t1"]}, 9)
        self.assertEqual(d.agents["s1/a1"].state, "working")  # As far as the tool's result says
        out = d.feed("transcript", {"session_id": "s1", "agent_id": "a1", "interrupted": 9.0}, 9)
        self.assertEqual(out[-1]["state"], "done")

    def test_esc_in_a_session_closes_what_it_asked(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", prompt="go"), 1)
        d.feed("hook", h("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}), 2)
        out = d.feed("transcript", {"session_id": "s1", "interrupted": 3.0}, 3)
        self.assertIn({"type": "close", "id": 1, "reason": "answered_elsewhere"}, out)
        self.assertEqual(d.agents["s1"].state, "done")

    def test_esc_before_any_tool_clears_thinking(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", prompt="go"), 1)
        out = d.feed("transcript", {"session_id": "s1", "interrupted": 2.0}, 2)
        self.assertEqual((out[-1]["state"], out[-1]["detail"]), ("done", ""))

    def test_an_interrupt_older_than_the_turn_is_history(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", prompt="go"), 5)
        self.assertEqual(d.feed("transcript", {"session_id": "s1", "interrupted": 4.0}, 5), [])
        self.assertEqual(d.agents["s1"].state, "working")

    def test_a_current_chats_interrupted_sub_agent_is_done(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", sid="a", prompt="one"), 0)
        d.feed("hook", h("SubagentStart", sid="a", agent_id="x", agent_type="Plan"), 1)
        d.feed("hook", h("UserPromptSubmit", sid="b", prompt="two"), 2)
        out = d.feed("transcript", {"session_id": "a", "agent_id": "x", "interrupted": 3.0}, 3)
        self.assertEqual(out[-1]["state"], "done")
        self.assertTrue(d.agents["a/x"].active)
    @staticmethod
    def line(text, at="2026-10-31T14:54:41.250Z", **kw):
        return {"type": "user", "timestamp": at, "message": {"role": "user", "content": [{"type": "text", "text": text}]},
                **kw}

    def read(self, *lines):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s1.jsonl")
            with open(path, "w") as f:
                f.writelines(json.dumps(x) + "\n" for x in lines)
            return Transcripts().observe(h("Stop", transcript_path=path))

    def test_the_transcript_says_when(self):
        got = self.read(self.line("[Request interrupted by user for tool use]"))
        self.assertEqual(got, [{"session_id": "s1", "interrupted": 1793458481.25}])

    def test_one_a_response_came_after_is_over(self):
        response = {"type": "assistant", "message": {"id": "m", "model": "claude-opus-5-5", "content": []}}
        self.assertEqual(self.read(self.line("[Request interrupted by user]"), response), [])

    def test_a_sub_agents_line_in_the_sessions_file_and_a_quoted_one_say_nothing(self):
        self.assertEqual(self.read(self.line("[Request interrupted by user]", isSidechain=True)), [])
        self.assertEqual(self.read(self.line("why did [Request interrupted by user] show?")), [])

    def test_the_bridge_reads_on_while_an_agent_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s1.jsonl")
            open(path, "w").close()
            b = bridge.Bridge(None, io.StringIO(), hold_s=5)
            b.take("hook", h("UserPromptSubmit", prompt="go", transcript_path=path))
            with open(path, "a") as f:
                f.write(json.dumps(self.line("[Request interrupted by user]", at="2099-01-01T00:00:00.000Z")) + "\n")
            b.tick()
            self.assertEqual(b.deck.agents["s1"].state, "done")
            b.take("hook", h("SessionEnd"))
            b.tick()
            self.assertEqual(b.turns, {})


class Transcript(unittest.TestCase):
    @staticmethod
    def line(model="claude-opus-5-5", tokens=(4, 500, 9000), sidechain=False):
        usage = {"input_tokens": tokens[0], "cache_creation_input_tokens": tokens[1],
                 "cache_read_input_tokens": tokens[2], "output_tokens": 77}
        return json.dumps({"type": "assistant", "isSidechain": sidechain,
                           "message": {"model": model, "usage": usage}}) + "\n"

class Usage(unittest.TestCase):
    STATE = {"oauthAccount": {"emailAddress": "dev@example.com"}, "cachedUsageUtilization": {
        "fetchedAtMs": 1793314477234, "accountUuid": "x", "utilization": {
            "five_hour": {"utilization": 20, "resets_at": "2026-10-29T23:20:00.168549+00:00"},
            "seven_day": {"utilization": 61, "resets_at": "2026-11-03T01:00:00.168567+00:00"},
            "seven_day_opus": None}}}

    def test_the_cache_gives_its_two_windows_once_per_fetch_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            with open(path, "w") as f:
                json.dump(self.STATE, f)
            cache = UsageCache(path)
            self.assertEqual(cache.poll(), {"fetched_at": 1793314477.234,
                                            "five_hour": {"used_percentage": 20, "resets_at": 1793316000},
                                            "seven_day": {"used_percentage": 61, "resets_at": 1793667600}})
            self.assertIsNone(cache.poll())  # unchanged
            with open(path, "w") as f:
                f.write('{"cachedUsage')  # Claude Code part way through writing it
            os.utime(path, (1, 1))
            self.assertIsNone(cache.poll())
            with open(path, "w") as f:
                json.dump(self.STATE, f)
            self.assertIsNone(cache.poll())  # the same fetch again
            self.assertIsNone(UsageCache(os.path.join(tmp, "missing.json")).poll())

    def test_the_newer_of_the_status_line_and_the_cache_wins(self):
        d = Deck()
        d.feed("hook", h("SessionStart"), 0)
        out = d.feed("usage-cache", {"fetched_at": 100, "five_hour": {"used_percentage": 20, "resets_at": 3700}}, 101)
        self.assertEqual(out[-1]["five_hour_pct"], 20)
        out = d.feed("status", {"session_id": "s1", "rate_limits": {
            "five_hour": {"used_percentage": 22, "resets_at": 3700}}}, 200)
        self.assertEqual(out[-1]["five_hour_pct"], 22)
        self.assertEqual(d.feed("usage-cache", {"fetched_at": 150, "five_hour": {"used_percentage": 21}}, 201), [])
        out = d.feed("usage-cache", {"fetched_at": 300, "five_hour": {"used_percentage": 25, "resets_at": 3700}}, 301)
        self.assertEqual(out[-1]["five_hour_pct"], 25)


class UsageLimit(unittest.TestCase):
    """A turn a usage limit ends fires StopFailure, not Stop `[CC]`; the transcript says which window and when it
    resets `[R]` 2026-11-01, Claude Code 2.1.314 (DESIGN.md §3)."""

    LIMITS = {"five_hour": {"used_percentage": 97, "resets_at": 7200},
              "seven_day": {"used_percentage": 61, "resets_at": 99999}}

    @staticmethod
    def line(window="seven_day", resets_at=1793667600, at="2026-11-01T23:00:31.891Z", **kw):
        """Claude Code's own line for a usage limit, as recorded."""
        return {"type": "assistant", "isApiErrorMessage": True, "error": "rate_limit",
                "apiError": "usage_limit_reached", "apiErrorStatus": 429, "timestamp": at, "isSidechain": False,
                "message": {"id": "x", "model": "<synthetic>", "role": "assistant",
                            "content": [{"type": "text", "text": "You've hit your limit"}],
                            "usage": {"input_tokens": 0, "output_tokens": 0}},
                "apiErrorParams": {"rate_limit_info": {"status": "rejected", "resetsAt": resets_at,
                                                       "rateLimitType": window, "overageStatus": "rejected"}},
                **kw}

    @staticmethod
    def limit(window="five_hour", resets_at=7200, at=10.0, **kw):
        return {"session_id": "s1", "limit": {"window": window, "resets_at": resets_at}, "at": at, **kw}

    def deck(self):
        d = Deck()
        d.feed("status", {"session_id": "s1", "rate_limits": self.LIMITS}, 0)
        d.feed("hook", h("UserPromptSubmit", prompt="go"), 5)
        return d

    def read(self, *lines):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s1.jsonl")
            with open(path, "w") as f:
                f.writelines(json.dumps(x) + "\n" for x in lines)
            return Transcripts().observe(h("StopFailure", transcript_path=path, error="rate_limit"))

    def test_the_transcript_says_which_window_and_when_it_resets(self):
        for window in ("five_hour", "seven_day"):
            with self.subTest(window):
                self.assertEqual(self.read(self.line(window)), [
                    {"session_id": "s1", "limit": {"window": window, "resets_at": 1793667600},
                     "at": 1793574031.891}])

    def test_other_api_errors_and_unknown_windows_say_nothing(self):
        overloaded = dict(self.line(), error="overloaded", apiError="overloaded_error", isApiErrorMessage=True)
        del overloaded["apiErrorParams"]
        self.assertEqual(self.read(overloaded), [])
        self.assertEqual(self.read(self.line("seven_day_opus")), [])
        self.assertEqual(self.read(self.line(isSidechain=True)), [])  # A sub-agent's, in the session's file

    def test_stop_failure_ends_a_working_turn_whatever_the_error(self):
        d = self.deck()
        d.feed("hook", h("PreToolUse", tool_name="Bash", tool_input={"command": "ls"}), 6)
        d.feed("hook", h("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}), 7)
        out = d.feed("hook", h("StopFailure", error="overloaded"), 8)
        self.assertIn({"type": "close", "id": 1, "reason": "answered_elsewhere"}, out)
        self.assertEqual(d.agents["s1"].state, "done")
        self.assertNotIn("limit", out[-1])  # Not a limit: nothing held
        self.assertIsNone(d.limit)

    def test_the_done_record_carries_the_limit_unknown_until_the_line_names_it(self):
        d = self.deck()
        out = d.feed("hook", h("StopFailure", error="rate_limit", last_assistant_message="API Error"), 8)
        agent = [r for r in out if r["type"] == "agent"]
        self.assertEqual((agent[0]["state"], agent[0]["limit"]), ("done", "unknown"))
        usage = [r for r in out if r["type"] == "usage"]
        self.assertEqual(usage, [{"type": "usage", "five_hour_pct": 97, "five_hour_resets_min": 120,
                                  "seven_day_pct": 61, "seven_day_resets_min": 1667, "limit": "unknown"}])
        out = d.feed("transcript", self.limit(at=7.5), 9)
        self.assertEqual([(r["type"], r.get("limit")) for r in out], [("agent", "five_hour"), ("usage", "five_hour")])
        self.assertEqual((out[1]["five_hour_pct"], out[1]["five_hour_resets_min"]), (100, 120))
        self.assertEqual(out[1]["seven_day_pct"], 61)

    def test_a_line_read_before_stop_failure_names_the_window_on_the_first_done(self):
        d = self.deck()
        out = d.feed("transcript", self.limit("seven_day", resets_at=90000, at=7.0), 8)
        self.assertEqual(out, [{"type": "usage", "five_hour_pct": 97, "five_hour_resets_min": 120,
                                "seven_day_pct": 100, "seven_day_resets_min": 1500, "limit": "seven_day"}])
        self.assertEqual(d.agents["s1"].state, "working")  # Its StopFailure is still to come
        out = d.feed("hook", h("StopFailure", error="rate_limit"), 8)
        self.assertEqual((out[0]["state"], out[0]["limit"]), ("done", "seven_day"))

    def test_a_line_older_than_the_turn_is_history(self):
        d = self.deck()
        self.assertEqual(d.feed("transcript", self.limit(at=4.0), 6), [])
        self.assertIsNone(d.limit)
        out = d.feed("hook", h("StopFailure", error="rate_limit"), 8)
        self.assertEqual(out[0]["limit"], "unknown")

    def test_the_limit_goes_at_its_reset(self):
        d = self.deck()
        d.feed("hook", h("StopFailure", error="rate_limit"), 8)
        d.feed("transcript", self.limit(resets_at=600), 9)
        self.assertEqual(d.tick(599)[0]["five_hour_resets_min"], 1)
        out = d.tick(600)
        self.assertEqual(out, [{"type": "usage", "five_hour_pct": 97, "five_hour_resets_min": 110,
                                "seven_day_pct": 61, "seven_day_resets_min": 1657}])
        self.assertIsNone(d.limit)

    def test_a_new_prompt_lets_the_limit_go_and_the_agent_works_again(self):
        d = self.deck()
        d.feed("hook", h("StopFailure", error="rate_limit"), 8)
        d.feed("transcript", self.limit(), 9)
        out = d.feed("hook", h("UserPromptSubmit", prompt="again"), 20)
        self.assertEqual((out[0]["state"], "limit" in out[0]), ("working", False))
        self.assertNotIn("limit", out[-1])
        self.assertEqual(out[-1]["five_hour_pct"], 97)
        self.assertEqual(d.feed("transcript", self.limit(at=9.5), 21), [])  # The old turn's, read late
        out = d.feed("hook", h("StopFailure", error="rate_limit"), 22)  # Rejected again
        self.assertEqual(out[0]["limit"], "unknown")

    def test_a_limit_with_no_status_line_still_reaches_the_deck(self):
        d = Deck()
        d.feed("hook", h("UserPromptSubmit", prompt="go"), 5)
        out = d.feed("hook", h("StopFailure", error="rate_limit"), 8)
        self.assertEqual(out[-1], {"type": "usage", "five_hour_pct": -1, "five_hour_resets_min": -1,
                                   "seven_day_pct": -1, "seven_day_resets_min": -1, "limit": "unknown"})
        out = d.feed("hook", h("UserPromptSubmit", prompt="again"), 9)
        self.assertEqual(out[-1], {"type": "usage", "five_hour_pct": -1, "five_hour_resets_min": -1,
                                   "seven_day_pct": -1, "seven_day_resets_min": -1})

    def test_a_sub_agents_limit_is_its_own(self):
        d = self.deck()
        sub = {"agent_id": "a1", "agent_type": "Plan"}
        d.feed("hook", h("SubagentStart", **sub), 6)
        out = d.feed("hook", h("StopFailure", error="rate_limit", **sub), 8)
        self.assertEqual([(r["id"], r["state"], r.get("limit")) for r in out if r["type"] == "agent"],
                         [(2, "done", "unknown")])
        self.assertEqual(d.agents["s1"].state, "working")

    def test_the_bridge_reads_on_after_stop_failure_for_a_line_flushed_late(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s1.jsonl")
            open(path, "w").close()
            out = io.StringIO()
            b = bridge.Bridge(None, out, hold_s=5)
            b.take("hook", h("UserPromptSubmit", prompt="go", transcript_path=path))
            made = b.take("hook", h("StopFailure", error="rate_limit", transcript_path=path))
            self.assertEqual((made[0]["state"], made[0]["limit"]), ("done", "unknown"))
            self.assertIn(("s1", None), b.limit_watch)
            b.tick()
            self.assertEqual(b.deck.agents["s1"].limit, "unknown")
            Written.write(path, self.line("five_hour", resets_at=4102444800, at="2099-01-01T00:00:00.000Z"))
            b.tick()
            self.assertEqual(b.deck.agents["s1"].limit, "five_hour")
            records = [json.loads(x) for x in out.getvalue().splitlines()]
            self.assertEqual(records[-1]["limit"], "five_hour")
            self.assertEqual(records[-1]["five_hour_pct"], 100)
            b.tick()
            self.assertEqual(b.limit_watch, {})  # Found: read on no more

    def test_the_bridge_gives_up_on_the_line_after_a_few_seconds(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s1.jsonl")
            open(path, "w").close()
            b = bridge.Bridge(None, io.StringIO(), hold_s=5)
            b.take("hook", h("UserPromptSubmit", prompt="go", transcript_path=path))
            b.take("hook", h("StopFailure", error="rate_limit", transcript_path=path))
            key = ("s1", None)
            b.limit_watch[key] = (b.limit_watch[key][0], time.time() - 1)
            b.tick()
            self.assertEqual(b.limit_watch, {})

    def test_the_bridge_reads_a_line_already_there_before_the_turn_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s1.jsonl")
            open(path, "w").close()
            b = bridge.Bridge(None, io.StringIO(), hold_s=5)
            b.take("hook", h("UserPromptSubmit", prompt="go", transcript_path=path))
            Written.write(path, self.line("seven_day", resets_at=4102444800, at="2099-01-01T00:00:00.000Z"))
            made = b.take("hook", h("StopFailure", error="rate_limit", transcript_path=path))
            first_done = next(r for r in made if r["type"] == "agent" and r["state"] == "done")
            self.assertEqual(first_done["limit"], "seven_day")
            self.assertEqual(made[0]["type"], "usage")  # The deck's limit, then the turn over
            self.assertEqual((made[0]["limit"], made[0]["seven_day_pct"]), ("seven_day", 100))


class Written(unittest.TestCase):
    @staticmethod
    def write(path, *lines):
        with open(path, "a") as f:
            for d in lines:
                f.write(json.dumps(d) + "\n")

    @staticmethod
    def said(mid, out, context=(4, 500, 9000), sidechain=False):
        return {"type": "assistant", "isSidechain": sidechain, "message": {
            "id": mid, "model": "claude-opus-5-5", "usage": {"input_tokens": context[0],
                                                         "cache_creation_input_tokens": context[1],
                                                         "cache_read_input_tokens": context[2], "output_tokens": out}}}

    PROMPT = {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "go"}]}}
    RESULT = {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]}}

    def test_the_count_is_what_the_latest_response_has_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s1.jsonl")
            self.write(path, self.said("m0", 999), self.PROMPT, self.said("m1", 40), self.said("m1", 120),
                       self.RESULT, self.said("m2", 300), self.said("x", 7777, sidechain=True))
            r = Transcripts()
            hook = h("PostToolUse", transcript_path=path)
            self.assertEqual(r.observe(hook), [{"session_id": "s1", "model": "claude-opus-5-5",
                                                "context_tokens": 9504, "response_tokens": 300}])
            self.assertEqual(r.observe(hook), [])  # nothing new
            with open(path, "a") as f:
                f.write(json.dumps(self.PROMPT)[:20])  # a line still being written
            self.assertEqual(r.observe(hook), [])
            with open(path, "a") as f:
                f.write(json.dumps(self.PROMPT)[20:] + "\n")
            self.write(path, self.said("m3", 55), {"type": "ai-title", "aiTitle": "Fix the build"})
            out = r.observe(hook)
            self.assertIn({"session_id": "s1", "title": "Fix the build"}, out)
            self.assertEqual(out[-1]["response_tokens"], 55)  # a new response: from zero, as VS Code's count

    def test_a_sub_agents_response_and_description_are_read_beside_the_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s1.jsonl")
            open(path, "w").close()
            sub = os.path.join(tmp, "s1", "subagents")
            os.makedirs(sub)
            self.write(os.path.join(sub, "agent-a1.jsonl"), dict(self.PROMPT, isSidechain=True),
                       self.said("m1", 210, sidechain=True))
            with open(os.path.join(sub, "agent-a1.meta.json"), "w") as f:
                json.dump({"agentType": "Explore", "description": "Test bash approval prompt"}, f)
            r = Transcripts()
            out = r.observe(h("PreToolUse", transcript_path=path, agent_id="a1", agent_type="Explore"))
            self.assertIn({"session_id": "s1", "model": "claude-opus-5-5", "context_tokens": 9504,
                           "response_tokens": 210, "agent_id": "a1"}, out)
            self.assertIn({"session_id": "s1", "agent_id": "a1", "description": "Test bash approval prompt"}, out)

    def test_a_model_reads_as_claude_code_names_it(self):
        self.assertEqual(model_name("claude-opus-5-5"), "Opus 5.5")
        self.assertEqual(model_name("claude-haiku-5-5"), "Haiku 5.5")
        self.assertEqual(model_name("claude-opus-4-8[1m]"), "Opus 4.8")
        self.assertEqual(model_name("claude-fable-5"), "Fable 5")
        self.assertEqual(model_name("claude-opus-4-0"), "Opus 4")
        self.assertEqual(model_name("claude-sonnet-4-5-20250929"), "Sonnet 4.5")
        self.assertEqual(model_name("claude-3-5-sonnet-20241022"), "Sonnet 3.5")  # The older spelling
        self.assertEqual(model_name("claude-3-opus-20240229"), "Opus 3")
        self.assertEqual(model_name("us.anthropic.claude-sonnet-4-5-20250929-v1:0"), "Sonnet 4.5")  # Cloud providers'
        self.assertEqual(model_name("anthropic.claude-3-5-sonnet-20241022-v2:0"), "Sonnet 3.5")
        self.assertEqual(model_name("claude-sonnet-4-5@20250929"), "Sonnet 4.5")
        self.assertEqual(model_name("gpt-x"), "gpt-x")  # Not one it knows: as it came

    def test_an_agents_model_and_effort_reach_the_deck(self):
        d = Deck()
        d.feed("hook", h("SessionStart"), 0)
        out = d.feed("transcript", {"session_id": "s1", "model": "claude-haiku-5-5", "context_tokens": 100,
                                    "response_tokens": 1}, 1)
        self.assertEqual(out[0]["model"], "Haiku 5.5")
        out = d.feed("transcript", {"session_id": "s1", "model": "claude-opus-5-5", "context_tokens": 100,
                                    "response_tokens": 1, "effort": "high"}, 2)
        self.assertEqual(out[0]["model"], "Opus 5.5 • high")
        out = d.feed("hook", h("PreToolUse", tool_name="Bash", tool_input={"command": "ls"},
                               effort={"level": "xhigh"}), 3)
        self.assertEqual(out[0]["model"], "Opus 5.5 • xhigh")

    def test_a_synthetic_line_is_no_response(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.jsonl")
            with open(path, "w") as f:
                f.write(json.dumps({"type": "assistant", "message": {"model": "<synthetic>", "usage": {}}}) + "\n")
            self.assertEqual(Transcripts().observe(h("Stop", transcript_path=path)), [])

    def test_the_deck_shows_the_responses_tokens_and_the_context_share(self):
        d = Deck()
        d.feed("hook", h("SessionStart", sid="vs"), 0)
        out = d.feed("transcript", {"session_id": "vs", "model": "claude-opus-5-5", "context_tokens": 664000,
                                    "response_tokens": 1200}, 1)
        self.assertEqual((out[0]["tokens"], out[0]["context_pct"]), (664000, 66))  # opus-5-5's 1M window, known
        out = d.feed("hook", h("UserPromptSubmit", sid="vs"), 2)
        self.assertEqual(out[0]["tokens"], 664000)  # a new turn leaves the context where it was
        d.feed("status", {"session_id": "cli", "model": {"id": "claude-x[1m]"},
                          "context_window": {"context_window_size": 1000000, "used_percentage": 5}}, 3)
        d.feed("hook", h("SessionStart", sid="vs2"), 4)
        out = d.feed("transcript", {"session_id": "vs2", "model": "claude-x", "context_tokens": 250000}, 5)
        self.assertEqual(out[0]["context_pct"], 25)  # the window a status line taught for that model
        d2 = Deck(context_window=200000)
        d2.feed("hook", h("SubagentStart", agent_id="a1", agent_type="Explore"), 0)
        d2.feed("transcript", {"session_id": "s1", "model": "m", "context_tokens": 50000}, 1)
        out = d2.feed("transcript", {"session_id": "s1", "agent_id": "a1", "description": "Find the bug",
                                     "context_tokens": 85457, "response_tokens": 3287}, 2)
        self.assertEqual(d2.agents["s1"].context_pct, 25)
        # As the agent map counts it: a real sub-agent's 88.7k.
        self.assertEqual((out[0]["name"], out[0]["tokens"]), ("Find the bug", 88744))


class Refresh(unittest.TestCase):
    def test_the_refresh_asks_claude_code_for_usage_with_no_hooks_and_no_session(self):
        r = UsageRefresh(300, lambda: True, claude="/usr/local/bin/claude")
        cmd = r.command()
        self.assertEqual(cmd[:3], ["/usr/local/bin/claude", "-p", "/usage"])
        self.assertIn('{"disableAllHooks": true}', cmd)
        self.assertIn("--no-session-persistence", cmd)
        self.assertNotIn("--bare", cmd)  # it would skip the login /usage needs

    def test_the_refresh_runs_claude_and_stays_off_when_asked(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake, mark = os.path.join(tmp, "claude"), os.path.join(tmp, "ran")
            with open(fake, "w") as f:
                f.write(f"#!/bin/sh\necho \"$@\" > {mark}\n")
            os.chmod(fake, 0o755)
            self.assertTrue(UsageRefresh(300, lambda: True, claude=fake).run_once())
            with open(mark) as f:
                self.assertIn("-p /usage", f.read())
        self.assertFalse(UsageRefresh(0, lambda: True, claude="/bin/true").start())

    def test_a_run_is_due_hourly_idle_every_five_minutes_at_work_and_soon_after_a_turn(self):
        busy = [False]
        r = UsageRefresh(3600, lambda: True, busy=lambda: busy[0], claude="/bin/true")
        self.assertTrue(r.due(time.time()))  # the first as soon as the deck is there
        r.last = 1000.0
        self.assertFalse(r.due(1000 + BUSY_S))
        self.assertTrue(r.due(1000 + 3600))
        busy[0] = True
        self.assertFalse(r.due(1000 + BUSY_S - 1))
        self.assertTrue(r.due(1000 + BUSY_S))
        busy[0] = False
        r.ask(AFTER_TURN_S, now=1010)
        self.assertFalse(r.due(1010 + AFTER_TURN_S - 1))
        self.assertTrue(r.due(1010 + AFTER_TURN_S))

    def test_an_ask_never_runs_sooner_than_the_gap(self):
        r = UsageRefresh(3600, lambda: True, claude="/bin/true")
        r.last = 1000.0
        r.ask(now=1001)  # the deck said hello just after a run
        self.assertFalse(r.due(1000 + MIN_GAP_S - 1))
        self.assertTrue(r.due(1000 + MIN_GAP_S))

    def test_a_window_reset_asks_once(self):
        d = Deck()
        d.feed("status", {"session_id": "s", "rate_limits": {"five_hour": {"used_percentage": 40,
                                                                           "resets_at": 100}}}, 0)
        self.assertFalse(d.reset_passed(99))
        self.assertTrue(d.reset_passed(100))
        self.assertFalse(d.reset_passed(101))  # the same reset asks once

    def test_busy_is_any_agent_at_work(self):
        d = Deck()
        self.assertFalse(d.busy())
        d.feed("hook", h("UserPromptSubmit"), 0)
        self.assertTrue(d.busy())
        d.feed("hook", h("Stop"), 1)
        self.assertFalse(d.busy())


class StatusLine(unittest.TestCase):
    def test_the_status_line_says_whether_the_bridge_listens(self):
        data = {"model": {"display_name": "Opus"}, "context_window": {"used_percentage": 8},
                "rate_limits": {"five_hour": {"used_percentage": 23.4}}}
        self.assertEqual(hook.status_line(data, True), "deck | Opus | ctx 8% | 5h 23%")
        self.assertEqual(hook.status_line({}, False), "deck off")


class Install(unittest.TestCase):
    def run_install(self, path, *args):
        return subprocess.run([sys.executable, os.path.join(HERE, "install.py"), "--settings", path, "--no-login", *args],
                              capture_output=True, text=True)

    def test_install_keeps_other_settings_and_uninstall_restores_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.json")
            mine = {"effortLevel": "high", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "say"}]}]}}
            with open(path, "w") as f:
                json.dump(mine, f)
            self.assertEqual(self.run_install(path).returncode, 0)
            with open(path) as f:
                got = json.load(f)
            self.assertEqual(set(got["hooks"]), set(install.EVENTS))
            self.assertEqual(len(got["hooks"]["Stop"]), 2)
            self.assertIn("hook.py status", got["statusLine"]["command"])
            self.assertEqual(self.run_install(path).returncode, 0)  # twice adds nothing twice
            with open(path) as f:
                self.assertEqual(len(json.load(f)["hooks"]["Stop"]), 2)
            self.assertEqual(self.run_install(path, "--uninstall").returncode, 0)
            with open(path) as f:
                self.assertEqual(json.load(f), mine)
            self.assertTrue(glob.glob(path + ".deck-backup-*"))

    def test_install_knows_its_own_entries_wherever_its_folder_lives(self):
        moved = {"hooks": [{"type": "command", "command": "'/Users/x/Agent Deck/hook.py' hook", "timeout": 5}]}
        self.assertTrue(install.ours(moved))
        self.assertFalse(install.ours({"hooks": [{"type": "command", "command": "~/bin/hook.py --other"}]}))

    def test_the_login_agent_runs_the_bridge_quietly_and_finds_claude(self):
        import plistlib
        agent = plistlib.loads(install.agent_plist())
        self.assertEqual(agent["ProgramArguments"][1:], [install.BRIDGE_PY, "--quiet"])
        self.assertTrue(agent["KeepAlive"] and agent["RunAtLoad"])
        self.assertIn("/usr/bin", agent["EnvironmentVariables"]["PATH"])

    def test_login_is_asked_and_only_yes_means_yes(self):
        asked = []

        def answer(text):
            def ask(question):
                asked.append(question)
                return text
            return ask

        self.assertTrue(install.choose_login(False, False, answer("y"), tty=True))
        self.assertIn("yes  The bridge starts now and every time you log in", asked[0])
        self.assertIn("no   Nothing starts by itself", asked[0])
        for text in ("", "n", "maybe"):
            self.assertFalse(install.choose_login(False, False, answer(text), tty=True))
        self.assertFalse(install.choose_login(False, False, answer("y"), tty=False))  # no terminal: no, unasked
        self.assertTrue(install.choose_login(True, False, answer("n"), tty=True))     # the flag answers
        self.assertFalse(install.choose_login(False, True, answer("y"), tty=True))
        self.assertEqual(len(asked), 4)

    def test_install_stops_at_someone_elses_status_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.json")
            with open(path, "w") as f:
                json.dump({"statusLine": {"type": "command", "command": "mine.sh"}}, f)
            r = self.run_install(path)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("statusLine is already set", r.stderr)


class Plugin(unittest.TestCase):
    KEY = f"{hook.PLUGIN}@alxvlabs"

    def claude_dir(self, tmp, installs=None, user=None, project=None):
        """A scratch ~/.claude: installed_plugins.json listing `installs`, the user settings `user`, and a project
        folder whose .claude/settings.json is `project`."""
        os.makedirs(os.path.join(tmp, "plugins"), exist_ok=True)
        if installs is not None:
            with open(os.path.join(tmp, "plugins", "installed_plugins.json"), "w") as f:
                json.dump({"version": 2, "plugins": installs}, f)
        if user is not None:
            with open(os.path.join(tmp, "settings.json"), "w") as f:
                json.dump(user, f)
        if project is not None:
            os.makedirs(os.path.join(tmp, "proj", ".claude"), exist_ok=True)
            with open(os.path.join(tmp, "proj", ".claude", "settings.json"), "w") as f:
                json.dump(project, f)
        return tmp

    def test_the_plugin_is_off_only_when_its_settings_say_false(self):
        user_install = {self.KEY: [{"scope": "user"}]}
        with tempfile.TemporaryDirectory() as tmp:
            d = self.claude_dir(tmp, user_install, {"enabledPlugins": {self.KEY: True}})
            self.assertTrue(plugin_state.installed(hook.PLUGIN, d) and plugin_state.enabled(hook.PLUGIN, d))
            self.claude_dir(tmp, user=({"enabledPlugins": {self.KEY: False}}))
            self.assertFalse(plugin_state.enabled(hook.PLUGIN, d))
            self.claude_dir(tmp, user={})
            self.assertTrue(plugin_state.enabled(hook.PLUGIN, d))  # no switch written: on
            with open(os.path.join(tmp, "settings.json"), "w") as f:
                f.write("{half a write")
            self.assertTrue(plugin_state.enabled(hook.PLUGIN, d))  # unreadable: on
            self.claude_dir(tmp, {"other@m": [{"scope": "user"}]})
            self.assertFalse(plugin_state.installed(hook.PLUGIN, d))

    def test_a_project_install_reads_the_projects_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            installs = {self.KEY: [{"scope": "project", "projectPath": os.path.join(tmp, "proj")}]}
            d = self.claude_dir(tmp, installs, {"enabledPlugins": {self.KEY: False}},
                                {"enabledPlugins": {self.KEY: True}})
            self.assertTrue(plugin_state.enabled(hook.PLUGIN, d))
            self.claude_dir(tmp, project={"enabledPlugins": {self.KEY: False}})
            self.assertFalse(plugin_state.enabled(hook.PLUGIN, d))

    def test_the_bridge_stops_once_the_plugin_it_saw_goes(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as folder:
            d = self.claude_dir(tmp, {}, {})
            watch = bridge.PluginWatch(hook.PLUGIN, folder, d)
            self.assertIsNone(watch.gone())  # never listed: `claude --plugin-dir`, left running
            self.claude_dir(tmp, {self.KEY: [{"scope": "user"}]}, {"enabledPlugins": {self.KEY: True}})
            self.assertIsNone(watch.gone())
            self.claude_dir(tmp, user={"enabledPlugins": {self.KEY: False}})
            self.assertIn("disabled", watch.gone())
            self.claude_dir(tmp, {}, {})
            self.assertIn("uninstalled", watch.gone())
        self.assertIn("folder is gone", watch.gone())

    def install(self, tmp, *folders):
        """The plugin listed at `folders`, the first the newest, and switched on."""
        entries = [{"scope": "user", "installPath": f, "lastUpdated": f"2026-10-{30 - i}T00:00:00Z"}
                   for i, f in enumerate(folders)]
        return self.claude_dir(tmp, {self.KEY: entries}, {"enabledPlugins": {self.KEY: True}})

    def test_an_update_replaces_the_bridge_though_the_old_folder_stays(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as old, \
                tempfile.TemporaryDirectory() as new:
            d = self.install(tmp, old)
            watch = bridge.PluginWatch(hook.PLUGIN, old, d)
            self.assertIsNone(watch.gone())
            self.install(tmp, new)
            self.assertTrue(os.path.isdir(old))
            self.assertEqual(watch.gone(), bridge.UPDATED)

    def test_a_bridge_started_from_a_left_behind_folder_goes_too(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as old, \
                tempfile.TemporaryDirectory() as new:
            d = self.install(tmp, new)
            with open(os.path.join(old, bridge.ORPHAN_MARK), "w") as f:
                f.write("1")
            self.assertEqual(bridge.PluginWatch(hook.PLUGIN, old, d).gone(), bridge.UPDATED)

    def test_a_plugin_dir_bridge_is_left_running_beside_an_install(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as mine, \
                tempfile.TemporaryDirectory() as installed:
            d = self.install(tmp, installed)
            self.assertIsNone(bridge.PluginWatch(hook.PLUGIN, mine, d).gone())

    def test_a_list_it_cannot_read_stops_nothing(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as old:
            d = self.install(tmp, old)
            watch = bridge.PluginWatch(hook.PLUGIN, old, d)
            self.assertIsNone(watch.gone())
            with open(os.path.join(d, "plugins", "installed_plugins.json"), "w") as f:
                f.write("{ half written")
            self.assertIsNone(watch.gone())

    def test_an_updated_bridge_hands_the_deck_to_the_new_version(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as old, \
                tempfile.TemporaryDirectory() as new:
            open(os.path.join(new, "bridge.py"), "w").close()
            d = self.install(tmp, new)
            self.assertEqual(bridge.successor(bridge.UPDATED, hook.PLUGIN, old, d), os.path.realpath(new))
            self.assertEqual(bridge.successor(bridge.FOLDER_GONE, hook.PLUGIN, old, d), os.path.realpath(new))
            self.assertIsNone(bridge.successor(bridge.UPDATED, hook.PLUGIN, new, d))  # it is the new one
            self.claude_dir(tmp, user={"enabledPlugins": {self.KEY: False}})
            self.assertIsNone(bridge.successor(bridge.UPDATED, hook.PLUGIN, old, d))  # switched off: nothing
            self.claude_dir(tmp, user={"enabledPlugins": {self.KEY: True}})
            self.assertIsNone(bridge.successor("the plugin was disabled", hook.PLUGIN, old, d))
            os.remove(os.path.join(new, "bridge.py"))
            self.assertIsNone(bridge.successor(bridge.UPDATED, hook.PLUGIN, old, d))  # nothing there to start

    def test_a_bridge_that_lost_its_network_starts_its_own_version_again(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as own:
            open(os.path.join(own, "bridge.py"), "w").close()
            d = self.install(tmp, own)
            self.assertEqual(bridge.successor(bridge.NETWORK_LOST, hook.PLUGIN, own, d), os.path.realpath(own))
            self.claude_dir(tmp, user={"enabledPlugins": {self.KEY: False}})
            self.assertIsNone(bridge.successor(bridge.NETWORK_LOST, hook.PLUGIN, own, d))  # switched off: nothing

    def test_a_held_request_keeps_an_updated_bridge_until_it_settles(self):
        b = bridge.Bridge(None, io.StringIO(), hold_s=5)
        self.assertFalse(b.holding())
        b.take("hook", h("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}))
        b.waiting[1] = [threading.Event(), None]
        self.assertTrue(b.holding())
        self.assertIsNone(bridge.stop_reason(b, bridge.UPDATED))
        b.waiting.clear()
        self.assertEqual(bridge.stop_reason(b, bridge.UPDATED), bridge.UPDATED)

    def test_a_lent_port_keeps_an_updated_bridge_until_it_comes_back(self):
        b = bridge.Bridge(None, io.StringIO())
        cable = CableFake()
        b.attach(cable)
        cable.released_until = time.time() + 600  # the port lent out for a flash: the new bridge would take it
        self.assertIsNone(bridge.stop_reason(b, bridge.UPDATED))
        self.assertEqual(bridge.stop_reason(b, "the plugin was disabled"), "the plugin was disabled")  # starts none
        cable.released_until = 0.0
        self.assertEqual(bridge.stop_reason(b, bridge.UPDATED), bridge.UPDATED)

    def test_a_hook_starts_the_installed_version(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as old, \
                tempfile.TemporaryDirectory() as new, tempfile.TemporaryDirectory() as mine:
            open(os.path.join(new, "bridge.py"), "w").close()
            d = self.install(tmp, new, old)
            self.assertEqual(plugin_state.current_folder(hook.PLUGIN, mine, d), os.path.realpath(new))
            self.assertEqual(plugin_state.current_folder(hook.PLUGIN, old, d), os.path.realpath(old))  # still listed
            self.install(tmp, os.path.join(tmp, "not-there"))
            self.assertEqual(plugin_state.current_folder(hook.PLUGIN, old, d), os.path.realpath(old))

    def test_the_plugin_never_starts_a_bridge_on_windows(self):
        self.assertTrue(hook.can_start("darwin") and hook.can_start("linux"))
        self.assertFalse(hook.can_start("win32"))

    def test_the_plugins_hooks_stand_aside_for_install_pys(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.json")
            self.assertFalse(hook.installed_by_hand(path))
            with open(path, "w") as f:
                json.dump(install.add({}), f)
            self.assertTrue(hook.installed_by_hand(path))
            with open(path, "w") as f:
                json.dump(install.strip(install.add({"hooks": {"Stop": [{"hooks": [{"command": "say"}]}]}})), f)
            self.assertFalse(hook.installed_by_hand(path))

    def test_the_plugin_carries_every_hook_install_py_writes(self):
        with open(os.path.join(HERE, "hooks", "hooks.json")) as f:
            hooks = json.load(f)["hooks"]
        self.assertEqual(set(hooks), set(install.EVENTS))
        for event, matchers in hooks.items():
            (entry,) = matchers[0]["hooks"]
            self.assertEqual(entry["command"], 'python3 "${CLAUDE_PLUGIN_ROOT}/hook.py" hook --plugin')
            want = install.REQUEST_TIMEOUT_S if event in install.HELD_EVENTS else install.HOOK_TIMEOUT_S
            self.assertEqual(entry["timeout"], want, event)
        with open(os.path.join(HERE, ".claude-plugin", "plugin.json")) as f:
            self.assertEqual(json.load(f)["name"], hook.PLUGIN)
        with open(os.path.join(HERE, ".claude-plugin", "marketplace.json")) as f:
            market = json.load(f)
        self.assertEqual([p["name"] for p in market["plugins"]], [hook.PLUGIN])
        self.assertNotIn("claude", market["name"])


class Hold(unittest.TestCase):
    def held(self, b, hook=None):
        """A request taken and held on its own thread, as a hook's HTTP request is; its answer when it returns."""
        b.take("hook", hook or h("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}))
        result = {}
        t = threading.Thread(target=lambda: result.setdefault("answer", b.hold(1)))
        t.start()
        for _ in range(100):
            if 1 in b.waiting:
                break
            threading.Event().wait(0.01)
        return t, result

    def test_the_devices_answer_goes_back_to_the_hook(self):
        out = io.StringIO()
        b = bridge.Bridge(None, out, hold_s=5)
        t, result = self.held(b)
        b.decide(1, True)
        t.join(2)
        self.assertEqual(result["answer"], "allow")
        self.assertEqual(json.loads(out.getvalue().splitlines()[-1])["state"], "working")

    def test_an_answer_in_the_terminal_lets_the_hook_go_with_none(self):
        b = bridge.Bridge(None, io.StringIO(), hold_s=5)
        t, result = self.held(b)
        b.take("hook", h("PostToolUse", tool_name="Bash"))
        t.join(2)
        self.assertIsNone(result["answer"])
        b.decide(1, False)  # too late: nothing waits for it
        self.assertNotIn(1, b.waiting)

    def test_a_request_held_past_the_hold_closes_as_timed_out(self):
        out = io.StringIO()
        b = bridge.Bridge(None, out, hold_s=0.05)
        t, result = self.held(b)
        t.join(2)
        self.assertIsNone(result["answer"])
        self.assertEqual(json.loads(out.getvalue().splitlines()[-1]),
                         {"type": "close", "id": 1, "reason": "timed_out"})


TWO_QUESTIONS = {"questions": [
    {"question": "Which base branch?", "header": "Branch", "multiSelect": False,
     "options": [{"label": "main", "description": "The release branch"}, {"label": "develop", "description": ""}]},
    {"question": "What else?", "header": "Plan", "multiSelect": True,
     "options": [{"label": "Tests"}, {"label": "Docs"}, {"label": "Pull request"}]}]}


class Questions(unittest.TestCase):
    def ask(self, tool_input=None):
        d = Deck()
        d.asks_questions = True
        return d, d.feed("hook", h("PermissionRequest", tool_name="AskUserQuestion",
                                   tool_input=tool_input or TWO_QUESTIONS), 0)

    def test_a_question_reaches_a_deck_that_takes_them(self):
        _, out = self.ask()
        self.assertEqual(out[-2]["state"], "needs_you")
        self.assertEqual(out[-1], {"type": "question", "id": 1, "agent": 1, "part": 0, "tool": "Branch 1/2",
                                   "question": "Which base branch?", "multi": False,
                                   "options": ["main: The release branch", "develop"]})

    def test_a_deck_on_older_firmware_keeps_the_terminal(self):
        out = Deck().feed("hook", h("PermissionRequest", tool_name="AskUserQuestion", tool_input=TWO_QUESTIONS), 0)
        self.assertNotIn("question", [r["type"] for r in out])

    def test_a_question_waits_for_the_terminals_prompt_to_open_on_the_deck(self):
        d = Deck()
        d.asks_questions = True
        out = d.feed("hook", h("PreToolUse", tool_name="AskUserQuestion", tool_input=TWO_QUESTIONS), 0)
        self.assertNotIn("question", [r["type"] for r in out])
        self.assertEqual(d.requests, {})

    def test_a_question_the_deck_cannot_hold_stays_in_the_terminal(self):
        many = {"questions": [{"question": "Which?", "options": [{"label": str(i)} for i in range(5)]}]}
        d = Deck()
        d.asks_questions = True
        out = d.feed("hook", h("PermissionRequest", tool_name="AskUserQuestion", tool_input=many), 0)
        self.assertNotIn("question", [r["type"] for r in out])

    def test_each_part_follows_the_last_and_the_answers_are_keyed_by_question(self):
        d, _ = self.ask()
        out, settled, answers = d.answered_question(1, 0, 0b01, 1)
        self.assertEqual((out[0]["part"], out[0]["tool"], out[0]["multi"], settled), (1, "Plan 2/2", True, False))
        self.assertEqual(d.snapshot(1)[-1]["part"], 1)  # A deck that comes back gets the part in hand
        out, settled, answers = d.answered_question(1, 1, 0b101, 2)
        self.assertTrue(settled)
        self.assertEqual(answers, {"Which base branch?": "main", "What else?": "Tests, Pull request"})
        self.assertEqual(d.agents["s1"].state, "working")
        self.assertEqual(d.requests, {})

    def test_a_resent_answer_changes_nothing(self):
        d, _ = self.ask()
        d.answered_question(1, 0, 0b10, 1)
        self.assertEqual(d.answered_question(1, 0, 0b01, 2), ([], False, None))
        self.assertEqual(d.asks[1].answers, {"Which base branch?": "develop"})

    def test_nothing_chosen_leaves_the_call_to_the_terminal(self):
        d, _ = self.ask()
        self.assertEqual(d.answered_question(1, 0, 0, 1), ([], True, None))
        self.assertEqual(d.requests, {})
        self.assertEqual(d.agents["s1"].state, "needs_you")

    def test_an_answer_in_the_terminal_closes_it(self):
        d, _ = self.ask()
        out = d.feed("hook", h("PostToolUse", tool_name="AskUserQuestion"), 1)
        self.assertEqual(out[0], {"type": "close", "id": 1, "reason": "answered_elsewhere"})
        self.assertEqual(d.asks, {})

    def bridge_holding(self, seconds=5):
        out = io.StringIO()
        b = bridge.Bridge(None, out, hold_s=seconds)
        b.deck.asks_questions = True
        b.take("hook", h("PermissionRequest", tool_name="AskUserQuestion", tool_input=TWO_QUESTIONS))
        result = {}
        t = threading.Thread(target=lambda: result.setdefault("answer", b.hold(1, seconds)))
        t.start()
        for _ in range(100):
            if 1 in b.waiting:
                break
            threading.Event().wait(0.01)
        return b, t, result, out

    def test_the_hook_goes_back_with_every_answer(self):
        b, t, result, out = self.bridge_holding()
        b.answer(1, 0, 0b01)
        self.assertEqual(json.loads(out.getvalue().splitlines()[-1])["part"], 1)
        self.assertFalse(result)
        b.answer(1, 1, 0b10)
        t.join(2)
        self.assertEqual(result["answer"], {"Which base branch?": "main", "What else?": "Docs"})

    def test_a_question_left_to_the_terminal_lets_the_hook_go_with_none(self):
        b, t, result, _ = self.bridge_holding()
        b.answer(1, 0, 0)
        t.join(2)
        self.assertIsNone(result["answer"])

    def test_a_question_held_past_its_hold_closes_as_timed_out(self):
        b, t, result, out = self.bridge_holding(0.05)
        t.join(2)
        self.assertIsNone(result["answer"])
        self.assertEqual(json.loads(out.getvalue().splitlines()[-1]),
                         {"type": "close", "id": 1, "reason": "timed_out"})

    def test_a_refusal_in_the_terminal_closes_the_request_from_the_transcript(self):
        d = Deck()
        d.feed("hook", h("PreToolUse", tool_name="Bash", tool_use_id="toolu_1", tool_input={"command": "ls"}), 0)
        d.feed("hook", h("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}), 1)
        self.assertEqual(d.feed("transcript", {"session_id": "s1", "tool_results": ["toolu_0"]}, 2), [])
        out = d.feed("transcript", {"session_id": "s1", "tool_results": ["toolu_1"]}, 3)
        self.assertEqual(out[0], {"type": "close", "id": 1, "reason": "answered_elsewhere"})
        self.assertEqual(d.agents["s1"].state, "working")
        self.assertEqual(d.request_uses, {})

    def test_an_allow_in_the_terminal_closes_the_request_as_its_tool_starts(self):
        d = Deck()
        d.feed("hook", h("PreToolUse", tool_name="Bash", tool_use_id="toolu_1", tool_input={"command": "make"}), 0)
        d.feed("hook", h("PermissionRequest", tool_name="Bash", tool_input={"command": "make"}), 1)
        self.assertEqual(d.agents["s1"].state, "needs_you")
        self.assertEqual(d.feed("transcript", {"session_id": "s1", "tool_started": ["toolu_0"]}, 2), [])
        out = d.feed("transcript", {"session_id": "s1", "tool_started": ["toolu_1"]}, 3)
        self.assertEqual(out[0], {"type": "close", "id": 1, "reason": "answered_elsewhere"})
        self.assertEqual(out[1]["state"], "working")
        out = d.feed("hook", h("PostToolUse", tool_name="Bash", tool_use_id="toolu_1"), 180)
        self.assertNotIn("close", [r["type"] for r in out])

    def test_another_call_of_the_tool_leaves_a_request_waiting(self):
        d = Deck()
        for use, command in (("toolu_1", "make"), ("toolu_2", "ls")):  # Two calls at once, the second needing no answer
            d.feed("hook", h("PreToolUse", tool_name="Bash", tool_use_id=use, tool_input={"command": command}), 0)
        d.feed("hook", h("PermissionRequest", tool_name="Bash", tool_input={"command": "make"}), 1)
        d.feed("transcript", {"session_id": "s1", "tool_started": ["toolu_2"]}, 2)
        d.feed("hook", h("PostToolUse", tool_name="Bash", tool_use_id="toolu_2"), 3)
        self.assertEqual(d.agents["s1"].state, "needs_you")
        d.feed("hook", h("PostToolUse", tool_name="Bash", tool_use_id="toolu_9", agent_id="a1", agent_type="Plan"), 4)
        self.assertEqual(list(d.requests), [1])  # Nor a sub-agent's call
        d.feed("transcript", {"session_id": "s1", "tool_started": ["toolu_1"]}, 5)
        self.assertEqual(d.agents["s1"].state, "working")

    def test_a_request_with_an_input_no_call_had_holds_none_of_several(self):
        d = Deck()
        for use in ("toolu_1", "toolu_2"):
            d.feed("hook", h("PreToolUse", tool_name="Bash", tool_use_id=use, tool_input={"command": use}), 0)
        d.feed("hook", h("PermissionRequest", tool_name="Bash", tool_input={"command": "changed by a hook"}), 1)
        self.assertEqual(d.request_uses, {})
        d.feed("hook", h("PostToolUse", tool_name="Bash", tool_use_id="toolu_1"), 2)
        self.assertEqual(d.requests, {})

    def test_the_transcript_says_which_tool_calls_started(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.jsonl")
            with open(path, "w") as f:
                f.write(json.dumps({"type": "call-started", "toolUseId": "toolu_1", "name": "Bash"}) + "\n")
            out = Transcripts().observe(h("PermissionRequest", transcript_path=path))
            self.assertEqual(out, [{"session_id": "s1", "tool_started": ["toolu_1"]}])

    def test_an_allow_reaches_the_decks_while_its_tool_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, out = os.path.join(tmp, "s.jsonl"), io.StringIO()
            b = bridge.Bridge(None, out)
            call = {"tool_name": "Bash", "tool_input": {"command": "make"}, "transcript_path": path}
            b.take("hook", h("PreToolUse", tool_use_id="toolu_1", **call))
            b.take("hook", h("PermissionRequest", **call))
            b.watch_transcripts()
            self.assertEqual(b.deck.agents["s1"].state, "needs_you")
            with open(path, "w") as f:
                f.write(json.dumps({"type": "call-started", "toolUseId": "toolu_1", "name": "Bash"}) + "\n")
            b.watch_transcripts()
            self.assertIn({"type": "close", "id": 1, "reason": "answered_elsewhere"},
                          [json.loads(line) for line in out.getvalue().splitlines()])
            self.assertEqual(b.deck.agents["s1"].state, "working")

    def test_a_finished_sub_agents_last_tool_heard_late_leaves_it_done(self):
        d = Deck()
        sub = {"agent_id": "a1", "agent_type": "Explore"}
        d.feed("hook", h("SubagentStart", **sub), 0)
        d.feed("hook", h("PreToolUse", tool_name="Bash", tool_use_id="toolu_1", tool_input={}, **sub), 1)
        d.feed("hook", h("SubagentStop", **sub), 2)
        self.assertEqual(d.feed("hook", h("PostToolUse", tool_name="Bash", tool_use_id="toolu_1", **sub), 2.05), [])
        self.assertEqual(d.agents["s1/a1"].state, "done")
        d.feed("hook", h("PreToolUse", tool_name="Read", tool_use_id="toolu_2", tool_input={}, **sub), 60)
        self.assertEqual(d.agents["s1/a1"].state, "working")  # Resumed

    def test_the_transcript_says_which_tool_calls_ended(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.jsonl")
            line = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_1"}]}}
            with open(path, "w") as f:
                f.write(json.dumps(line) + "\n")
            out = Transcripts().observe(h("PermissionRequest", transcript_path=path))
            self.assertEqual(out, [{"session_id": "s1", "tool_results": ["toolu_1"]}])

    def test_a_tool_that_fails_closes_its_request(self):
        d = Deck()
        d.feed("hook", h("PermissionRequest", tool_name="Bash", tool_input={"command": "false"}), 0)
        out = d.feed("hook", h("PostToolUseFailure", tool_name="Bash"), 1)
        self.assertEqual(out[0], {"type": "close", "id": 1, "reason": "answered_elsewhere"})

    def test_a_hook_claude_code_stopped_closes_its_request(self):
        out = io.StringIO()
        b = bridge.Bridge(None, out, hold_s=5)
        b.take("hook", h("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}))
        self.assertIsNone(b.hold(1, gone=lambda: True))
        self.assertEqual(json.loads(out.getvalue().splitlines()[-2]),
                         {"type": "close", "id": 1, "reason": "answered_elsewhere"})

    def test_a_hook_that_left_is_seen_on_its_connection(self):
        here, there = socket.socketpair()
        self.assertFalse(bridge.peer_gone(here))
        there.close()
        self.assertTrue(bridge.peer_gone(here))
        here.close()

    def test_an_answer_that_beats_the_hooks_hold_is_kept(self):
        b = bridge.Bridge(None, io.StringIO(), hold_s=5)
        b.deck.asks_questions = True
        b.take("hook", h("PermissionRequest", tool_name="AskUserQuestion", tool_input=TWO_QUESTIONS))
        b.answer(1, 0, 0)  # The deck's queue was full: back before the hook reached hold()
        self.assertIsNone(b.hold(1, 5))
        self.assertEqual(b.waiting, {})

    def test_a_write_failing_under_the_lock_does_not_wedge_the_bridge(self):
        class Failing:
            def __init__(self, bridge_):
                self.bridge = bridge_

            def send(self, record):
                self.bridge.on_lost()  # What SerialLink.close() does on a failed write
                return False

        b = bridge.Bridge(None, io.StringIO(), hold_s=5)
        b.link = Failing(b)
        done = threading.Event()
        threading.Thread(target=lambda: (b.take("hook", h("SessionStart")), done.set()), daemon=True).start()
        self.assertTrue(done.wait(2))

    def test_the_decks_hello_says_how_much_body_it_takes(self):
        sent = []
        b = bridge.Bridge(None, io.StringIO())
        b.link = type("L", (), {"send": lambda self, r: sent.append(r)})()
        long = "x" * 20000
        b.deck.feed("hook", h("PermissionRequest", tool_name="Bash", tool_input={"command": long}), 1)
        rid = max(b.deck.request_records)
        self.assertEqual(len(b.deck.request_records[rid]["body"]), BODY_BYTES)  # no hello yet: the old size
        b.on_record({"type": "hello", "version": 4, "body": 16384})
        request = [r for r in sent if r.get("type") == "request"][-1]
        self.assertEqual((len(request["body"]), request["cut"]), (16384, True))  # held, and cut again at its size
        self.assertLess(len(serial_link.encode(request)), 40 * 1024)  # inside the deck's kMaxLine
        b.on_record({"type": "hello", "version": 4, "body": 10 ** 6})
        self.assertEqual(b.deck.body_bytes, MAX_BODY_BYTES)
        for bad in (None, 0, -5, "16384", True, 1.5):
            b.on_record({"type": "hello", "version": 3, "body": bad})
            self.assertEqual(b.deck.body_bytes, BODY_BYTES)
        b.on_record({"type": "hello", "version": 4, "body": 16384})
        b.deck.feed("hook", h("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}), 2)
        short = b.deck.request_records[max(b.deck.request_records)]
        self.assertEqual((short["body"], short["cut"]), ("ls", False))

    def test_the_decks_hello_says_how_long_a_name_it_takes(self):
        sent = []
        b = bridge.Bridge(None, io.StringIO())
        b.link = type("L", (), {"send": lambda self, r: sent.append(r)})()
        title = "Porting UI layer from claude-agent-deck to the reTerminal Sticky's e-paper glass"  # 81 characters
        b.deck.feed("hook", h("SessionStart"), 1)
        a = next(iter(b.deck.agents.values()))
        a.name = state.fit(state.to_glass(title), state.MAX_NAME_CHARS)
        b.on_record({"type": "hello", "version": 4})
        name = [r for r in sent if r.get("type") == "agent"][-1]["name"]
        self.assertEqual(name, title[:37] + "...")  # no `name`: the old 40, cut with dots
        b.on_record({"type": "hello", "version": 5, "name": 120})
        self.assertEqual([r for r in sent if r.get("type") == "agent"][-1]["name"], title)  # whole, at the deck's length
        b.on_record({"type": "hello", "version": 5, "name": 10 ** 6})
        self.assertEqual(b.deck.name_chars, state.MAX_NAME_CHARS)
        for bad in (None, 0, -5, "120", True, 1.5):
            b.on_record({"type": "hello", "version": 5, "name": bad})
            self.assertEqual(b.deck.name_chars, state.NAME_CHARS)

    def test_the_worst_body_still_fits_the_decks_line(self):
        # Every byte escaped: a quote or backslash doubles, • (three bytes) goes as \u2022 (six); the line stays
        # under the deck's 40 KB kMaxLine (DESIGN.md §10.1).
        for ch in ('"', "\\", "\n", "\u2022"):
            body, _ = cut_body(ch * MAX_BODY_BYTES, MAX_BODY_BYTES)
            line = serial_link.encode({"type": "request", "id": 0xFFFFFFFF, "agent": 0xFFFF, "tool": "x" * 48,
                                       "body": body, "cut": True})
            self.assertLess(len(line), 40 * 1024)

    def test_the_decks_hello_says_whether_it_takes_questions(self):
        b = bridge.Bridge(None, io.StringIO())
        b.link = type("L", (), {"send": lambda self, r: None})()
        b.on_record({"type": "hello", "version": 1})
        self.assertFalse(b.deck.asks_questions)
        b.on_record({"type": "hello", "version": 2})
        self.assertTrue(b.deck.asks_questions)
        b.on_lost()
        self.assertFalse(b.deck.asks_questions)


class Link(unittest.TestCase):
    def test_a_frame_survives_the_trip_and_a_log_line_before_it(self):
        line = serial_link.encode({"type": "agent", "name": "25\u00b0 \u2022 web-shop"})
        self.assertTrue(line.startswith(b"@deck ") and line.endswith(b"\n"))
        self.assertEqual(serial_link.decode(line)["name"], "25\u00b0 \u2022 web-shop")
        self.assertEqual(serial_link.decode(b"I (812) usb_line: half a log li" + line)["type"], "agent")
        self.assertIsNone(serial_link.decode(b"I (812) app_shell: running"))
        self.assertIsNone(serial_link.decode(line.replace(b"web", b"wab")))  # its CRC no longer holds

    def test_the_crc_is_the_one_the_deck_computes(self):
        # onx::deck_link::crc32 is IEEE 802.3, as zlib's — its loop compiled on the host gives 497c309c for this
        # JSON too; the line carries it as eight hex digits.
        self.assertEqual(serial_link.encode({"type": "ping"}), b'@deck 497c309c {"type":"ping"}\n')

    def test_the_cable_finds_the_one_deck_port_a_ch340_included(self):
        # A deck on a WCH CH340 USB-serial chip shows as /dev/cu.wchusbserial* on macOS: found as one on the
        # ESP32-S3's own USB (/dev/cu.usbmodem*) is, and like it only when it is the one port.
        def ports(present):
            def fake_glob(pattern):
                return [p for p in present if p.startswith(pattern.rstrip("*"))]
            return fake_glob

        link = serial_link.SerialLink(lambda record: None, lambda: None)
        real_glob = serial_link.glob.glob
        try:
            for present, found in [
                (["/dev/cu.wchusbserial10"], "/dev/cu.wchusbserial10"),
                (["/dev/cu.usbmodem101"], "/dev/cu.usbmodem101"),
                (["/dev/cu.usbmodem101", "/dev/cu.wchusbserial10"], None),  # two: --serial picks
                ([], None),
            ]:
                serial_link.glob.glob = ports(present)
                self.assertEqual(link.find(), found, present)
        finally:
            serial_link.glob.glob = real_glob

    def test_the_bridge_sends_everything_on_open_and_answers_a_decision(self):
        sent = []

        class FakeLink:
            connected = True

            def send(self, r):
                sent.append(r)
                return True

        b = bridge.Bridge(None, io.StringIO(), hold_s=5)
        b.attach(FakeLink())
        b.take("hook", h("SessionStart"))
        t, result = Hold().held(b)
        sent.clear()
        b.on_record({"type": "hello", "version": 1})
        self.assertEqual([r["type"] for r in sent], ["reset", "agent", "request"])
        sent.clear()
        b.on_record({"type": "decision", "id": 1, "allow": False})
        t.join(2)
        self.assertEqual(result["answer"], "deny")
        self.assertEqual(sent[-1], {"type": "ack", "id": 1})

    def test_a_request_let_go_without_the_decks_answer_is_never_offered_again(self):
        sent = []

        class FakeLink:
            connected = True

            def send(self, r):
                sent.append(r)
                return True

        b = bridge.Bridge(None, io.StringIO(), hold_s=5)
        b.attach(FakeLink())
        t, result = Hold().held(b)
        b.on_lost()  # the cable pulled: the hook goes back, the terminal asks
        t.join(2)
        self.assertIsNone(result["answer"])
        self.assertIn({"type": "close", "id": 1, "reason": "timed_out"}, sent)
        sent.clear()
        b.on_record({"type": "hello", "version": 1})  # the deck back
        self.assertNotIn("request", [r["type"] for r in sent])

    def test_opening_the_port_asks_for_a_hello_and_the_hello_gets_everything_once(self):
        sent = []

        class FakeLink:
            connected = True

            def send(self, r):
                sent.append(r)
                return True

        b = bridge.Bridge(None, io.StringIO())
        b.attach(FakeLink())
        b.take("hook", h("SessionStart"))
        sent.clear()
        b.on_open()
        self.assertEqual(sent, [{"type": "hello"}])  # the deck may be booting: nothing it could miss
        b.on_record({"type": "hello", "version": 1})
        self.assertEqual([r["type"] for r in sent], ["hello", "reset", "agent"])

    def test_losing_the_deck_lets_a_held_request_go(self):
        b = bridge.Bridge(None, io.StringIO(), hold_s=5)
        t, result = Hold().held(b)
        b.on_lost()
        t.join(2)
        self.assertIsNone(result["answer"])

    @staticmethod
    def linked(kind="usb", grace_s=0.0, **kw):
        sent = []

        class FakeLink:
            connected = True

            def send(self, r):
                sent.append(r)
                return True

        link = FakeLink()
        link.kind, link.grace_s = kind, grace_s
        b = bridge.Bridge(None, io.StringIO(), **kw)
        b.attach(link)
        return b, sent

    def test_a_version_4_hello_names_the_deck_and_keeps_what_it_takes(self):
        b, _ = self.linked()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            b.on_record({"type": "hello", "version": 4, "id": "3f2a", "board": "jc3636k718", "link": "usb"})
        self.assertEqual(b.named, {"id": "3f2a", "board": "jc3636k718", "link": "usb"})
        self.assertIn("jc3636k718 3f2a on usb", err.getvalue())
        self.assertTrue(b.deck.asks_questions and b.deck.shows_idle)
        with contextlib.redirect_stderr(io.StringIO()):
            b.on_record({"type": "hello", "version": 3})  # the Nextion deck on the cable: as today, with no name
        self.assertIsNone(b.named)
        self.assertTrue(b.deck.asks_questions and b.deck.shows_idle)

    def test_a_hello_whose_names_break_the_rule_names_nothing(self):
        b, _ = self.linked()
        for bad in ({"id": "3F2A"}, {"id": ""}, {"board": "a" * 17}, {"link": 'usb"'}, {"id": 7}, {"link": None}):
            with self.subTest(bad), contextlib.redirect_stderr(io.StringIO()):
                b.on_record({"type": "hello", "version": 4, "id": "3f2a", "board": "jc3636k718", "link": "usb", **bad})
                self.assertIsNone(b.named)
                self.assertTrue(b.deck.asks_questions)  # its version still says what it takes

    def test_only_the_cable_passes_a_wifi_record_on(self):
        b, _ = self.linked(kind="wifi")
        b.wifi_join = b.wifi_pick = lambda r: self.fail("a Wi-Fi record taken off the network")
        b.link.on_record({"type": "wifi_join", "names": ["Studio"], "rssi": [-50], "secure": [True]})
        b.link.on_record({"type": "wifi_pick", "name": "Studio"})

    def test_a_deck_back_within_the_grace_keeps_a_held_request(self):
        b, sent = self.linked(kind="wifi", grace_s=0.3, hold_s=5)
        t, result = Hold().held(b)
        b.link.on_lost()
        t.join(0.1)
        self.assertTrue(t.is_alive())  # within the grace: still held
        sent.clear()
        with contextlib.redirect_stderr(io.StringIO()):
            b.on_record({"type": "hello", "version": 4, "id": "3f2a", "board": "jc3636k718", "link": "wifi"})
        self.assertIn("request", [r["type"] for r in sent])  # in the snapshot again
        t.join(0.4)
        self.assertTrue(t.is_alive())  # past the grace, still held: the deck came back in it
        b.decide(1, True)
        t.join(2)
        self.assertEqual(result["answer"], "allow")

    def test_a_deck_not_back_within_the_grace_lets_a_held_request_go(self):
        b, _ = self.linked(kind="wifi", grace_s=0.1, hold_s=5)
        t, result = Hold().held(b)
        b.link.on_lost()
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertIsNone(result["answer"])

    def test_a_hello_read_after_its_link_closed_brings_nothing_back(self):
        b, sent = self.linked(kind="wifi", grace_s=0.1, hold_s=5)
        t, result = Hold().held(b)
        b.link.on_lost()
        b.link.connected = False  # the reader still had a hello buffered as the writer closed the port
        sent.clear()
        b.link.on_record({"type": "hello", "version": 4, "id": "3f2a", "board": "jc3636k718", "link": "wifi"})
        self.assertEqual(sent, [])
        t.join(2)
        self.assertFalse(t.is_alive())  # the grace still ran out
        self.assertIsNone(result["answer"])

    def test_the_grace_lets_go_only_what_was_held_as_the_deck_went(self):
        b, _ = self.linked(kind="wifi", grace_s=0.2, hold_s=5)
        b.link.on_lost()
        t, result = Hold().held(b)  # begun in the grace, as --answer holds with no deck
        threading.Event().wait(0.4)
        self.assertTrue(t.is_alive())
        b.decide(1, False)
        t.join(2)
        self.assertEqual(result["answer"], "deny")

    def test_the_log_names_the_deck_once_a_change(self):
        b, _ = self.linked()
        hello = {"type": "hello", "version": 4, "id": "3f2a", "board": "jc3636k718", "link": "usb"}
        with contextlib.redirect_stderr(io.StringIO()) as err:
            b.on_record(hello)
            b.link.on_lost()  # a /release for flashing, then the deck back
            b.on_record(hello)
            b.on_record({**hello, "id": "3F2A"})
        lines = err.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("its names unreadable", lines[1])

    def test_the_link_over_a_pseudo_terminal(self):
        import pty
        try:
            master, slave = pty.openpty()
        except OSError as e:
            self.skipTest(f"no pseudo-terminal here: {e}")
        got, opened = [], threading.Event()
        link = serial_link.SerialLink(got.append, opened.set, port=os.ttyname(slave))
        link.start()
        try:
            self.assertTrue(opened.wait(5))
            os.write(master, b"I (1) boot: a log line\n" + serial_link.encode({"type": "hello", "version": 1}))
            for _ in range(100):
                if got:
                    break
                threading.Event().wait(0.02)
            self.assertEqual(got, [{"type": "hello", "version": 1}])
            self.assertTrue(link.send({"type": "ping"}))
            self.assertIn(b'{"type":"ping"}', os.read(master, 4096))
        finally:
            link.stopping = True
            link.close()
            os.close(master)
            os.close(slave)

    def pty_link(self, resume_s=0.3):
        """A SerialLink on a pseudo-terminal, its openings and losses counted, RESUME_S made short."""
        import pty
        try:
            master, slave = pty.openpty()
        except OSError as e:
            self.skipTest(f"no pseudo-terminal here: {e}")
        real_resume = serial_link.RESUME_S
        serial_link.RESUME_S = resume_s
        events = {"open": 0, "lost": 0}
        notes = []

        def count(kind):
            events[kind] += 1

        link = serial_link.SerialLink(lambda record: None, lambda: count("open"), on_lost=lambda: count("lost"),
                                      port=os.ttyname(slave), on_note=notes.append)

        def done():
            serial_link.RESUME_S = real_resume
            link.stopping = True
            link.close()
            os.close(master)
            os.close(slave)

        self.addCleanup(done)
        return link, master, slave, events, notes

    @staticmethod
    def flasher(slave):
        """What esptool and the ESP-IDF monitor do as they open the port: pyserial's `exclusive=True`."""
        import fcntl
        fd = os.open(os.ttyname(slave), os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd

    def test_a_flasher_that_locks_the_port_has_it_to_itself(self):
        import select
        link, master, slave, events, notes = self.pty_link()
        link.start()
        self.assertTrue(until(lambda: events["open"] == 1))
        flasher = self.flasher(slave)
        try:
            os.write(master, b"the bootloader's answer\n")  # what the chip says once the flasher has the port
            self.assertTrue(until(lambda: events["lost"] == 1, 2))  # the deck lost to the bridge, as a pulled cable
            self.assertTrue(until(lambda: select.select([flasher], [], [], 0)[0], 2))
            self.assertEqual(os.read(flasher, 4096), b"the bootloader's answer\n")  # all the flasher's, none read away
            self.assertFalse(link.connected)
            self.assertFalse(link.send({"type": "ping"}))  # nothing of the bridge's goes to the chip
            time.sleep(0.5)  # past RESUME_S: the lock still held, so the port stays the flasher's
            self.assertEqual(select.select([master], [], [], 0)[0], [])
            self.assertEqual(events, {"open": 1, "lost": 1})
            self.assertIn("in use by another program", notes[0])
        finally:
            os.close(flasher)  # the flash done: the lock goes with the port
        self.assertTrue(until(lambda: events["open"] == 2, 3))
        self.assertTrue(link.connected)
        self.assertTrue(link.send({"type": "ping"}))
        self.assertTrue(until(lambda: select.select([master], [], [], 0)[0], 2))
        self.assertIn(b'{"type":"ping"}', os.read(master, 4096))
        self.assertIn("free again", notes[-1])

    def test_a_write_finds_the_flasher_first(self):
        """A line queued as the flasher locks the port goes nowhere: the writer looks at the lock before it writes."""
        import select
        link, master, slave, events, _ = self.pty_link()
        link.fd = os.open(os.ttyname(slave), os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)  # open, no reader running
        link.path = os.ttyname(slave)
        flasher = self.flasher(slave)
        try:
            link.write(serial_link.encode({"type": "ping"}))
            self.assertEqual(select.select([master], [], [], 0.1)[0], [])
            self.assertTrue(link.yielded)
            self.assertEqual(events["lost"], 1)
        finally:
            os.close(flasher)

    def test_a_port_locked_as_the_link_opens_it_is_left_untouched(self):
        """The port found again after the chip's reset, the monitor already on it: its mode is the monitor's until it
        lets go, and the deck is never told the port opened."""
        import termios
        link, master, slave, events, notes = self.pty_link()
        flasher = self.flasher(slave)
        attrs = termios.tcgetattr(flasher)
        attrs[4] = attrs[5] = termios.B9600
        termios.tcsetattr(flasher, termios.TCSANOW, attrs)
        try:
            link.start()
            self.assertTrue(until(lambda: link.fd is not None, 3))
            time.sleep(0.5)  # past RESUME_S
            self.assertEqual(termios.tcgetattr(flasher)[4], termios.B9600)
            self.assertEqual(events, {"open": 0, "lost": 0})
            self.assertFalse(link.connected)
            self.assertIn("in use by another program", notes[0])
        finally:
            os.close(flasher)
        self.assertTrue(until(lambda: events["open"] == 1, 3))
        self.assertEqual(termios.tcgetattr(slave)[4], termios.B115200)  # the bridge's own mode once it is free
        self.assertEqual(events["lost"], 0)

    def test_a_release_while_stepped_aside_says_no_second_loss(self):
        link, master, slave, events, _ = self.pty_link()
        link.start()
        self.assertTrue(until(lambda: events["open"] == 1))
        flasher = self.flasher(slave)
        try:
            self.assertTrue(until(lambda: link.yielded, 2))
            link.release(60)
            self.assertFalse(link.yielded)
            self.assertIsNone(link.fd)
            self.assertEqual(events["lost"], 1)
        finally:
            os.close(flasher)

    def test_a_stepped_aside_cable_keeps_the_bridge_from_restarting(self):
        b = bridge.Bridge(None, io.StringIO())
        cable = CableFake()
        b.attach(cable)
        cable.yielded = True  # a flasher has the port's lock
        cable.path = "/dev/cu.usbmodem101"
        self.assertTrue(b.lent())
        self.assertIsNone(bridge.stop_reason(b, bridge.UPDATED))
        self.assertEqual(b.health()["port_in_use"], "/dev/cu.usbmodem101")
        cable.yielded = False
        self.assertFalse(b.lent())
        self.assertIsNone(b.health()["port_in_use"])

    def test_a_deck_that_stops_reading_does_not_hold_up_the_hooks(self):
        """A firmware that never reads the line fills the port's buffer; a hook must still go through at once, its
        records dropped as a deck not reading drops them, not waited on under the bridge's lock."""
        import pty
        try:
            master, slave = pty.openpty()
        except OSError as e:
            self.skipTest(f"no pseudo-terminal here: {e}")
        b = bridge.Bridge(None, io.StringIO())
        opened = threading.Event()
        link = serial_link.SerialLink(b.on_record, None, port=os.ttyname(slave))
        b.attach(link)
        bridge_open = link.on_open  # attach() binds the link's opening to the bridge: told here as well
        link.on_open = lambda: (bridge_open(), opened.set())
        link.start()
        filler = os.open(os.ttyname(slave), os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            self.assertTrue(opened.wait(5))
            try:
                while True:
                    os.write(filler, b"x" * 1024)  # Nobody reads the master side: the buffer fills
            except BlockingIOError:
                pass
            started = time.monotonic()
            for n in range(5):
                b.take("hook", h("SessionStart", sid=f"s{n}"))
            self.assertLess(time.monotonic() - started, 0.5)
        finally:
            link.stopping = True
            link.close()
            for fd in (filler, master, slave):
                os.close(fd)


# Made-up networks and passwords only: a real one never goes in this file (DESIGN.md §9).
HARDWARE_PORTS = """
Hardware Port: Ethernet Adapter (en3)
Device: en3
Ethernet Address: 02:00:00:00:00:03

Hardware Port: Wi-Fi
Device: en0
Ethernet Address: 02:00:00:00:00:00

VLAN Configurations
===================
"""


class FakeMacOS:
    """networksetup and security as the bridge runs them, the saved networks and passwords made up. `gate`, while
    clear, keeps `security` waiting, as the admin prompt does."""

    def __init__(self, saved=("Studio",), passwords=None, keychain_exit=0, gate=None, ports=HARDWARE_PORTS):
        self.saved, self.ports = saved, ports
        self.passwords = {"Studio": "test-pass", "Loft": "loft-pass"} if passwords is None else passwords
        self.keychain_exit, self.gate = keychain_exit, gate
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        assert isinstance(argv, list) and not kw.get("shell")
        code, out = 0, ""
        if argv[1:] == ["-listallhardwareports"]:
            out = self.ports
        elif argv[1:] == ["-listpreferredwirelessnetworks", "en0"]:
            out = "Preferred networks on en0:\n" + "".join(f"\t{n}\n" for n in self.saved)
        elif argv[1] == "find-generic-password":
            if self.gate is not None:
                self.gate.wait(5)
            name = argv[argv.index("-a") + 1]
            if self.keychain_exit:
                code = self.keychain_exit
            elif name in self.passwords:
                out = self.passwords[name] + "\n"
            else:
                code = wifi.ITEM_NOT_FOUND
        else:
            code = 1
        return subprocess.CompletedProcess(argv, code, out.encode(), b"")

    def keychain_asked(self) -> list[str]:
        return [c[c.index("-a") + 1] for c in self.calls if c[1] == "find-generic-password"]


def scan(*networks):
    """A wifi_join of (name, rssi, secure) networks, strongest first."""
    return {"type": "wifi_join", "names": [n[0] for n in networks], "rssi": [n[1] for n in networks],
            "secure": [n[2] for n in networks]}


class Wifi(unittest.TestCase):
    def test_the_wifi_port_is_read_from_networksetup(self):
        self.assertEqual(wifi.parse_hardware_ports(HARDWARE_PORTS), "en0")
        self.assertIsNone(wifi.parse_hardware_ports(HARDWARE_PORTS.replace("Wi-Fi", "Bluetooth PAN")))
        self.assertIsNone(wifi.parse_hardware_ports(""))
        self.assertEqual(wifi.wifi_device(FakeMacOS()), "en0")
        self.assertIsNone(wifi.wifi_device(lambda argv, **kw: subprocess.CompletedProcess(argv, 1, b"", b"")))

    def test_the_saved_networks_are_read_from_networksetup(self):
        text = "Preferred networks on en0:\n\tStudio\n\tHome Office \n\tLoft\n"
        self.assertEqual(wifi.parse_preferred(text), ["Studio", "Home Office ", "Loft"])  # a name's spaces kept
        self.assertEqual(wifi.parse_preferred("Preferred networks on en0:\n"), [])
        self.assertEqual(wifi.parse_preferred("en3 is not a Wi-Fi interface.\n** Error: Error obtaining wireless "
                                              "information.\n"), [])
        self.assertEqual(wifi.saved_networks("en0", FakeMacOS(saved=("Studio", "Loft"))), ["Studio", "Loft"])
        self.assertEqual(wifi.saved_networks("en3", FakeMacOS()), [])
        self.assertEqual(wifi.Mac(FakeMacOS(saved=("Loft",))).saved(), ["Loft"])

    def test_no_wifi_port_means_no_saved_networks(self):
        fake = FakeMacOS(ports=HARDWARE_PORTS.replace("Wi-Fi", "Bluetooth PAN"))
        self.assertEqual(wifi.Mac(fake).saved(), [])
        self.assertNotIn("-listpreferredwirelessnetworks", [c[1] for c in fake.calls])

    def test_the_candidates_are_the_scanned_networks_the_mac_knows_in_the_decks_order(self):
        self.assertEqual(wifi.candidates(["Cafe", "Loft", "Studio", "Loft"], {"Studio", "Loft"}), ["Loft", "Studio"])
        self.assertEqual(wifi.candidates(["Cafe"], ["Studio"]), [])

    def test_the_keychain_is_asked_with_the_name_as_an_argument(self):
        fake = FakeMacOS(passwords={"Studio; rm -rf ~": "test pass \n"})
        self.assertEqual(wifi.keychain_password("Studio; rm -rf ~", fake), ("test pass \n", None))  # one newline off
        self.assertEqual(fake.calls[0], ["/usr/bin/security", "find-generic-password", "-D", "AirPort network password",
                                         "-a", "Studio; rm -rf ~", "-w"])

    def test_the_keychains_refusals_have_their_reasons(self):
        for code, why in ((44, "no_password"), (128, "cancelled"), (51, "cancelled"), (36, "cancelled"),
                          (1, "no_password")):
            self.assertEqual(wifi.keychain_password("Studio", FakeMacOS(keychain_exit=code)), (None, why), code)

        def late(argv, **kw):
            raise subprocess.TimeoutExpired(argv, kw["timeout"])

        def missing(argv, **kw):
            raise FileNotFoundError(argv[0])

        self.assertEqual(wifi.keychain_password("Studio", late), (None, "cancelled"))  # the prompt left unanswered
        self.assertEqual(wifi.keychain_password("Studio", missing), (None, "no_password"))

    def test_the_prompt_is_given_minutes_not_seconds(self):
        seen = {}

        def run(argv, **kw):
            seen.update(kw)
            return subprocess.CompletedProcess(argv, 0, b"test-pass\n", b"")

        wifi.keychain_password("Studio", run)
        self.assertGreaterEqual(seen["timeout"], 120)
        self.assertNotIn("shell", seen)


class JoinFromTheDeck(unittest.TestCase):
    def bridge(self, fake, record_path=None, out=None):
        sent = []

        keys = self.keys = []

        class FakeLink:
            connected = True
            kind = "usb"

            def send(self, r):
                if r.get("type") == "wifi":  # Each network goes with a new key, 64 hex digits: set aside here
                    r = dict(r)
                    keys.append(r.pop("key"))
                    assert re.fullmatch(r"[0-9a-f]{64}", keys[-1])
                sent.append(r)
                return True

        b = bridge.Bridge(record_path, out or io.StringIO())
        b.attach(FakeLink())
        b.mac = wifi.Mac(fake)
        return b, sent

    @staticmethod
    def settle(b):
        t = b.wifi_thread
        if t is not None:
            t.join(5)

    def test_one_network_both_know_is_sent_with_its_password(self):
        b, sent = self.bridge(FakeMacOS(saved=("Studio", "Elsewhere")))
        b.link.on_record(scan(("Cafe", -40, True), ("Studio", -48, True)))
        self.settle(b)
        self.assertEqual(sent, [{"type": "wifi", "name": "Studio", "password": "test-pass"}])

    def test_several_are_offered_in_the_decks_order_with_its_signals(self):
        b, sent = self.bridge(FakeMacOS(saved=("Studio", "Loft")))
        b.link.on_record(scan(("Loft", -48, True), ("Cafe", -55, False), ("Studio", -63, True)))
        self.settle(b)
        self.assertEqual(sent, [{"type": "wifi_choose", "names": ["Loft", "Studio"], "rssi": [-48, -63]}])

    def test_a_pick_of_one_offered_gets_its_password(self):
        fake = FakeMacOS(saved=("Studio", "Loft"))
        b, sent = self.bridge(fake)
        b.link.on_record(scan(("Loft", -48, True), ("Studio", -63, True)))
        self.settle(b)
        self.assertEqual(fake.keychain_asked(), [])  # nothing read before the person picks
        sent.clear()
        b.link.on_record({"type": "wifi_pick", "name": "Studio"})
        self.settle(b)
        self.assertEqual(sent, [{"type": "wifi", "name": "Studio", "password": "test-pass"}])
        self.assertEqual(fake.keychain_asked(), ["Studio"])

    def test_a_pick_never_offered_is_out_of_reach_and_reads_nothing(self):
        fake = FakeMacOS(saved=("Studio", "Loft"))
        b, sent = self.bridge(fake)
        b.link.on_record({"type": "wifi_pick", "name": "Studio"})  # no join before it
        b.link.on_record(scan(("Loft", -48, True), ("Studio", -63, True)))
        self.settle(b)
        b.link.on_record({"type": "wifi_pick", "name": "Cafe"})
        b.link.on_record({"type": "wifi_pick", "name": 3})
        self.settle(b)
        self.assertEqual([r for r in sent if r["type"] == "wifi_error"],
                         [{"type": "wifi_error", "reason": "not_in_reach"}] * 3)
        self.assertEqual(fake.keychain_asked(), [])

    def test_no_network_both_know_is_out_of_reach(self):
        fake = FakeMacOS(saved=("Studio",))
        b, sent = self.bridge(fake)
        b.link.on_record(scan(("Cafe", -40, True), ("Neighbour", -70, True)))
        self.settle(b)
        self.assertEqual(sent, [{"type": "wifi_error", "reason": "not_in_reach"}])
        self.assertEqual(fake.keychain_asked(), [])

    def test_no_keychain_item_is_no_password(self):
        b, sent = self.bridge(FakeMacOS(saved=("Studio",), passwords={}))
        b.link.on_record(scan(("Studio", -48, True)))
        self.settle(b)
        self.assertEqual(sent, [{"type": "wifi_error", "reason": "no_password"}])

    def test_a_cancelled_prompt_is_cancelled(self):
        b, sent = self.bridge(FakeMacOS(saved=("Studio",), keychain_exit=128))
        b.link.on_record(scan(("Studio", -48, True)))
        self.settle(b)
        self.assertEqual(sent, [{"type": "wifi_error", "reason": "cancelled"}])

    def test_an_open_network_gets_no_password_and_no_keychain(self):
        fake = FakeMacOS(saved=("Cafe",))
        b, sent = self.bridge(fake)
        b.link.on_record(scan(("Cafe", -40, False)))
        self.settle(b)
        self.assertEqual(sent, [{"type": "wifi", "name": "Cafe", "password": ""}])
        self.assertEqual(fake.keychain_asked(), [])

    def test_a_second_join_while_the_prompt_is_up_is_ignored(self):
        gate = threading.Event()
        fake = FakeMacOS(saved=("Studio", "Loft"), gate=gate)
        b, sent = self.bridge(fake)
        b.link.on_record(scan(("Studio", -48, True)))
        for _ in range(100):
            if fake.keychain_asked():
                break
            time.sleep(0.01)
        started = time.monotonic()
        b.link.on_record(scan(("Loft", -40, True)))  # the serial reader is not held up by the prompt either
        b.on_record({"type": "hello", "version": 3})
        self.assertLess(time.monotonic() - started, 0.5)
        gate.set()
        self.settle(b)
        self.assertEqual([r for r in sent if r["type"].startswith("wifi")],
                         [{"type": "wifi", "name": "Studio", "password": "test-pass"}])
        self.assertEqual(fake.keychain_asked(), ["Studio"])

    def test_nothing_is_sent_with_no_deck_attached(self):
        b, sent = self.bridge(FakeMacOS())
        b.link.connected = False
        b.link.on_record(scan(("Studio", -48, True)))
        self.settle(b)
        self.assertEqual(sent, [])

    def test_the_password_and_the_scan_reach_the_cable_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, out, err = os.path.join(tmp, "inputs.jsonl"), io.StringIO(), io.StringIO()
            b, sent = self.bridge(FakeMacOS(saved=("Studio",)), record_path=path, out=out)
            with contextlib.redirect_stderr(err):
                b.take("hook", h("SessionStart"))  # the recording and stdout at work
                b.link.on_record(scan(("Neighbour", -40, True), ("Studio", -48, True)))
                self.settle(b)
                b.link.on_record({"type": "wifi_pick", "name": "Studio"})
                self.settle(b)
                b.take("hook", h("Stop"))
            b.record.close()
            with open(path, encoding="utf-8") as f:
                recorded = f.read()
            self.assertIn("SessionStart", recorded)
            self.assertIn({"type": "wifi", "name": "Studio", "password": "test-pass"}, sent)
            for where in (recorded, out.getvalue(), err.getvalue()):
                self.assertNotIn("test-pass", where)
                self.assertNotIn("Neighbour", where)
                self.assertNotIn("wifi", where)

    def test_a_damaged_wifi_frame_keeps_its_body_out_of_the_boards_log(self):
        frame = serial_link.encode(scan(("Neighbour", -40, True)))
        damaged = b"I (812) usb_line: half a log li" + frame.replace(b"Neighbour", b"Neighbur").rstrip(b"\n")
        self.assertIsNone(serial_link.decode(damaged))
        text = serial_link.log_text(damaged)
        self.assertNotIn("Neighb", text)
        self.assertTrue(text.startswith("I (812) usb_line: half a log li@deck "))
        self.assertEqual(serial_link.log_text(b"I (1) boot: a log line\r"), "I (1) boot: a log line")


    def paired(self, keychain_ok=True):
        """A deck that said hello, sent one network and its key; and what the Keychain's `security` was given."""
        b, sent = self.bridge(FakeMacOS())
        calls = []

        def run(argv, **kw):
            calls.append((argv, kw.get("input")))
            return subprocess.CompletedProcess(argv, 0, "", "" if keychain_ok else "security: refused\n")

        b.pairing_run = run
        with contextlib.redirect_stderr(io.StringIO()):
            b.link.on_record({"type": "hello", "version": 4, "id": "3f2a", "board": "jc3636k718", "link": "usb"})
        b.link.on_record(scan(("Studio", -48, True)))
        self.settle(b)
        return b, sent, calls

    STATUS = {"type": "wifi_status", "id": "3f2a", "host": "agentdeck-3f2a.local", "address": "192.168.1.42",
              "port": 8443, "fingerprint": "ab" * 32}

    def test_the_deck_says_where_it_is_and_the_pairing_is_kept(self):
        b, sent, calls = self.paired()
        key = self.keys[-1]
        with contextlib.redirect_stderr(io.StringIO()) as err:
            b.link.on_record(dict(self.STATUS))
        self.assertIn("paired with the deck 3f2a at agentdeck-3f2a.local:8443, certificate abababababababab…",
                      err.getvalue())
        argv, stdin = calls[-1]
        self.assertEqual(argv, [pairing.SECURITY, "-i"])
        self.assertNotIn(key, " ".join(argv))  # never in a process's arguments
        data = bytes.fromhex(stdin.split(" -X ")[1].split()[0])
        self.assertEqual(json.loads(data), {"key": key, "fingerprint": "ab" * 32, "host": "agentdeck-3f2a.local",
                                            "address": "192.168.1.42", "port": 8443})
        self.assertIn("-s alxvlabs-agent-deck -a 3f2a", stdin)
        self.assertEqual(sent[-1], {"type": "wifi_paired"})  # the deck's page leaves its bridge step
        self.assertNotIn(key, err.getvalue())
        self.assertIsNone(b.pair_key)

    def test_no_pairing_without_a_key_sent_or_from_another_deck_or_off_the_cable(self):
        b, _, calls = self.paired()
        n = len(calls)
        with contextlib.redirect_stderr(io.StringIO()):
            b.link.on_record({**self.STATUS, "id": "beef"})                 # not the deck that said hello
            b.on_record(dict(self.STATUS), source=type("W", (), {"kind": "wifi", "connected": True})())
            b.link.on_record({**self.STATUS, "fingerprint": "AB" * 32})     # not a fingerprint
        self.assertEqual(len(calls), n)
        b.pair_key = None
        b.link.on_record(dict(self.STATUS))                                 # a rejoin with no key sent
        self.assertEqual(len(calls), n)

    def test_a_pairing_the_keychain_refuses_is_said_and_the_key_kept_for_another_try(self):
        b, sent, _ = self.paired(keychain_ok=False)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            b.link.on_record(dict(self.STATUS))
        self.assertIn("was not kept in the Keychain", err.getvalue())
        self.assertIsNotNone(b.pair_key)
        self.assertNotIn({"type": "wifi_paired"}, sent)

    def test_losing_the_deck_drops_the_key_sent(self):
        b, _, _ = self.paired()
        b.link.on_lost()
        self.assertIsNone(b.pair_key)

    def test_a_pairing_reads_back_from_the_keychain(self):
        record = {"key": "cd" * 32, "fingerprint": "ab" * 32, "host": "agentdeck-3f2a.local", "port": 8443}

        def run(argv, **kw):
            self.assertEqual(argv, [pairing.SECURITY, "find-generic-password", "-s", pairing.SERVICE, "-a", "3f2a", "-w"])
            return subprocess.CompletedProcess(argv, 0, json.dumps(record) + "\n", "")

        self.assertEqual(pairing.load("3f2a", run=run), record)
        self.assertIsNone(pairing.load("3F2A", run=run))
        self.assertIsNone(pairing.load("3f2a", run=lambda a, **k: subprocess.CompletedProcess(a, 44, "", "")))

class EndToEnd(unittest.TestCase):
    def forward(self, port, kind, data):
        env = {**os.environ, "DECK_BRIDGE_PORT": str(port)}
        return subprocess.run([sys.executable, os.path.join(HERE, "hook.py"), kind], input=json.dumps(data),
                              capture_output=True, text=True, env=env, timeout=10)

    def test_hook_py_through_a_running_bridge_and_a_stopped_one(self):
        out = io.StringIO()
        b = bridge.Bridge(None, out)
        try:
            server = ThreadingHTTPServer(("127.0.0.1", 0), bridge.handler(b))
        except OSError as e:
            self.skipTest(f"cannot listen on 127.0.0.1 here: {e}")
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            r = self.forward(port, "hook", h("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}))
            self.assertEqual((r.returncode, r.stdout), (0, ""))  # No decision: the terminal asks
            r = self.forward(port, "status", {"session_id": "s1", "model": {"display_name": "Opus"}})
            self.assertEqual(r.stdout.strip(), "deck | Opus")
        finally:
            server.shutdown()
            server.server_close()
        types = [json.loads(line)["type"] for line in out.getvalue().splitlines()]
        self.assertEqual(types, ["agent", "request"])
        r = self.forward(port, "hook", h("Stop"))
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        r = self.forward(port, "status", {})
        self.assertEqual(r.stdout.strip(), "deck off")



class OverWifi(unittest.TestCase):
    """The link over Wi-Fi (net_link.py): the challenge's answer, the pin, the bridge's two links, and a session against
    a stand-in deck — a local TLS server with a throwaway certificate."""

    KEY = "cd" * 32

    def test_the_answer_is_the_hmac_of_the_nonce_under_the_key(self):
        nonce = bytes(range(32))
        reply = net_link.answer(b"agentdeck-challenge " + nonce.hex().encode(), self.KEY)
        want = hmac.new(bytes.fromhex(self.KEY), nonce, hashlib.sha256).hexdigest()
        self.assertEqual(reply, b"agentdeck-answer " + want.encode() + b"\n")
        for bad in (b"agentdeck-challenge 00", b"agentdeck-challenge " + b"zz" * 32, b"hello"):
            self.assertIsNone(net_link.answer(bad, self.KEY))
        self.assertIsNone(net_link.answer(b"agentdeck-challenge " + nonce.hex().encode(), "00"))

    def test_only_the_certificate_paired_is_taken(self):
        der = b"certificate"
        self.assertTrue(net_link.pinned(der, hashlib.sha256(der).hexdigest()))
        self.assertFalse(net_link.pinned(der, "00" * 32))
        self.assertFalse(net_link.pinned(None, hashlib.sha256(der).hexdigest()))

    @staticmethod
    def links():
        class Cable:  # a SerialLink: it stands down for nothing
            kind = "usb"

            def __init__(self):
                self.sent, self.connected = [], False

            def send(self, r):
                self.sent.append(r)
                return True

            def open(self):  # as a real link does: connected, then told
                self.connected = True
                self.on_open()

            def lose(self):
                self.connected = False
                self.on_lost()

        class Net(Cable):
            kind, grace_s = "wifi", 0.3

            def __init__(self):
                super().__init__()
                self.paused, self.paired = [], True

            def pause(self, p):
                self.paused.append(p)

            def reachable(self):
                return self.paired

            cable_has_deck = None  # set by the bridge as it attaches

        b = bridge.Bridge(None, io.StringIO(), hold_s=5)
        cable, net = Cable(), Net()
        b.attach(cable)
        b.attach(net)
        return b, cable, net

    def test_the_cable_wins_and_the_wifi_link_stands_down_while_it_is_there(self):
        b, cable, net = self.links()
        self.assertIs(b.link, cable)
        net.open()
        self.assertIs(b.link, net)
        self.assertEqual(net.sent, [{"type": "hello"}])
        cable.open()
        self.assertIs(b.link, cable)
        self.assertEqual(net.paused, [True])
        net.lose()  # the Wi-Fi session ending as it stands down: nothing held is let go
        self.assertIs(b.link, cable)
        cable.lose()
        self.assertEqual(net.paused, [True, False])

    def test_a_wifi_link_opening_while_the_cable_is_open_stands_down(self):
        """The race the board showed: the Wi-Fi link's connect finishing after the cable opened."""
        b, cable, net = self.links()
        self.assertTrue(net.cable_has_deck is not None)
        cable.open()
        net.open()
        self.assertIs(b.link, cable)
        self.assertEqual(net.paused[-1], True)
        self.assertEqual(net.sent, [])  # never asked for a hello: it is not the bridge's link

    def test_the_link_in_use_lost_with_the_cable_still_open_falls_back_to_it(self):
        b, cable, net = self.links()
        net.open()
        cable.connected = True  # the cable open behind it, its own opening missed
        t, result = Hold().held(b)
        net.lose()
        self.assertIs(b.link, cable)
        self.assertEqual(cable.sent[-1], {"type": "hello"})
        t.join(0.2)
        self.assertTrue(t.is_alive())  # nothing let go
        b.decide(1, True)
        t.join(2)
        self.assertEqual(result["answer"], "allow")

    def test_a_hello_on_the_cable_makes_it_the_link(self):
        b, cable, net = self.links()
        net.open()
        cable.connected = True
        with contextlib.redirect_stderr(io.StringIO()):
            cable.on_record({"type": "hello", "version": 4, "id": "3f2a", "board": "jc3636k718", "link": "usb"})
        self.assertIs(b.link, cable)
        self.assertIn("reset", [r["type"] for r in cable.sent])  # the snapshot on the cable

    def test_a_loss_off_the_link_in_use_lets_nothing_go(self):
        b, cable, net = self.links()
        cable.open()
        t, result = Hold().held(b)
        net.lose()
        t.join(0.3)
        self.assertTrue(t.is_alive())
        b.decide(1, True)
        t.join(2)
        self.assertEqual(result["answer"], "allow")

    def test_the_cable_pulled_keeps_what_is_held_for_the_deck_back_on_wifi(self):
        b, cable, net = self.links()
        cable.open()
        t, result = Hold().held(b)
        cable.lose()  # unplugged to leave the desk: the Wi-Fi link's grace, not the cable's none
        t.join(0.1)
        self.assertTrue(t.is_alive())
        net.open()
        with contextlib.redirect_stderr(io.StringIO()):
            net.on_record({"type": "hello", "version": 4, "id": "3f2a", "board": "jc3636k718", "link": "wifi"})
        self.assertIn("request", [r["type"] for r in net.sent])  # back on the glass over Wi-Fi
        t.join(0.4)
        self.assertTrue(t.is_alive())  # past the grace: the deck came back in it
        net.on_record({"type": "decision", "id": 1, "allow": True})
        t.join(2)
        self.assertEqual(result["answer"], "allow")

    def test_the_cable_pulled_with_no_deck_paired_lets_what_is_held_go(self):
        b, cable, net = self.links()
        net.paired = False
        cable.open()
        t, result = Hold().held(b)
        cable.lose()
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertIsNone(result["answer"])

    def test_a_session_against_a_stand_in_deck(self):
        if shutil.which("openssl") is None:
            self.skipTest("no openssl to make a throwaway certificate")
        folder = tempfile.mkdtemp(prefix="bridge-tls-")
        cert, key = os.path.join(folder, "c.pem"), os.path.join(folder, "k.pem")
        made = subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                               "-nodes", "-keyout", key, "-out", cert, "-days", "1", "-subj", "/CN=agentdeck"],
                              capture_output=True)
        if made.returncode != 0:
            self.skipTest("openssl could not make a certificate here")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        der = ssl.PEM_cert_to_DER_cert(open(cert).read())
        heard = []

        def deck(answer_key):
            conn, _ = listener.accept()
            with context.wrap_socket(conn, server_side=True) as tls:
                nonce = os.urandom(32)
                tls.sendall(b"agentdeck-challenge " + nonce.hex().encode() + b"\n")
                line = tls.recv(256).strip()
                want = hmac.new(bytes.fromhex(answer_key), nonce, hashlib.sha256).hexdigest().encode()
                if line != b"agentdeck-answer " + want:
                    return
                tls.sendall(b"agentdeck-ok\n" + serial_link.encode({"type": "hello", "version": 4}))
                heard.append(tls.recv(4096))

        record = {"key": self.KEY, "fingerprint": hashlib.sha256(der).hexdigest(), "host": "127.0.0.1", "port": port}
        got, opened, logged = [], threading.Event(), []
        link = net_link.NetLink(lambda: ["3f2a"], lambda i: record, on_record=got.append, on_open=opened.set,
                                on_log=logged.append)
        server = threading.Thread(target=deck, args=(self.KEY,), daemon=True)
        server.start()
        link.start()
        try:
            self.assertTrue(opened.wait(10))
            for _ in range(100):
                if got:
                    break
                time.sleep(0.02)
            self.assertEqual(got, [{"type": "hello", "version": 4}])  # the line right after the ok, not lost
            link.send({"type": "ping"})
            server.join(5)
            self.assertEqual(heard, [serial_link.encode({"type": "ping"})])
            for _ in range(250):
                if any("session ended" in line for line in logged):
                    break
                time.sleep(0.02)
            ended = [line for line in logged if "session ended" in line]
            self.assertEqual(len(ended), 1)
            self.assertRegex(ended[0], r"session ended: (the deck closed it|SSL\w*Error: .+|OSError: .+)$")  # says why
        finally:
            link.stopping = True
            link.pause(True)
            listener.close()

    def test_the_wifi_link_waits_for_the_cable_to_stay_gone(self):
        # A cable plugged in can open, close and open again in about 100 ms: let loose by the close, the link waits
        # SETTLE_S before it connects, and the cable back in that time stands it down with no session made.
        tries = []
        link = net_link.NetLink(lambda: ["3f2a"], lambda i: None)
        link.connect = lambda deck_id, record: tries.append(time.monotonic())
        link.load = lambda i: {"host": "x"}
        saved = net_link.SETTLE_S
        net_link.SETTLE_S = 0.3
        try:
            link.paused = True
            link.start()
            link.pause(False)  # the cable closed
            time.sleep(0.1)
            link.pause(True)   # and opened again within the wait
            time.sleep(0.5)
            self.assertEqual(tries, [])  # no session for the flap
            let_loose = time.monotonic()
            link.pause(False)  # the cable gone for good
            for _ in range(100):
                if tries:
                    break
                time.sleep(0.02)
            self.assertTrue(tries and tries[0] - let_loose >= 0.25)  # looked for the deck only once settled
        finally:
            net_link.SETTLE_S = saved
            link.stopping = True
            link.pause(True)

    def test_a_deck_not_reached_is_said_once_a_reason_and_again_after_the_cable(self):
        # Every try fails the same way every RETRY_S: the log says it once, with the hint for macOS's Local Network
        # privacy on a route refused, and once more each time the link is let loose after standing down.
        logged = []
        link = net_link.NetLink(lambda: ["3f2a"], lambda i: {"host": "x"}, on_log=logged.append)

        def refused(deck_id, record):
            link.miss = ("OSError: No route to host", errno.EHOSTUNREACH)
            return None

        link.connect = refused
        saved, saved_platform = (net_link.RETRY_S, net_link.SETTLE_S), net_link.sys.platform
        net_link.RETRY_S, net_link.SETTLE_S = 0.02, 0.0
        net_link.sys.platform = "darwin"
        try:
            link.start()
            time.sleep(0.3)  # about fifteen tries
            self.assertEqual(len(logged), 1)
            self.assertIn("the deck 3f2a not reached over Wi-Fi: OSError: No route to host", logged[0])
            self.assertIn("Local Network", logged[0])
            link.pause(True)   # the cable in
            link.pause(False)  # and out again
            time.sleep(0.3)
            self.assertEqual(len(logged), 2)
        finally:
            net_link.RETRY_S, net_link.SETTLE_S = saved
            net_link.sys.platform = saved_platform
            link.stopping = True
            link.pause(True)

    def test_a_paired_deck_with_no_keychain_record_is_said(self):
        logged = []
        link = net_link.NetLink(lambda: ["3f2a"], lambda i: None, on_log=logged.append)
        saved = net_link.RETRY_S
        net_link.RETRY_S = 0.02
        try:
            link.start()
            time.sleep(0.2)
            self.assertEqual(logged, ["the deck 3f2a not reached over Wi-Fi: no pairing for it in the Keychain"])
        finally:
            net_link.RETRY_S = saved
            link.stopping = True
            link.pause(True)

    def test_a_refused_connect_says_why(self):
        link = net_link.NetLink(lambda: [], lambda i: None)
        with socket.socket() as s:  # a port bound and closed again: nothing listens there
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        record = {"key": self.KEY, "fingerprint": "00" * 32, "host": "127.0.0.1", "port": port}
        self.assertIsNone(link.connect("3f2a", record))
        self.assertEqual(link.miss[1], errno.ECONNREFUSED)

    def test_a_deck_serving_another_certificate_is_not_connected(self):
        link = net_link.NetLink(lambda: [], lambda i: None)
        record = {"key": self.KEY, "fingerprint": "00" * 32, "host": "127.0.0.1", "port": 9}
        self.assertIsNone(link.connect("3f2a", record))  # nothing there: not connected, and nothing raised


def until(test, seconds=5.0) -> bool:
    """Whether `test()` came true within `seconds`, looked at every 20 ms."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if test():
            return True
        time.sleep(0.02)
    return bool(test())


class StandInDeck:
    """A deck serving TLS on 127.0.0.1 as the knob does: its challenge, its ok and its hello, then `@deck` lines both
    ways, the bridge's hello answered with its own. Every record each session gets is kept, with when it came."""

    def __init__(self, context, deck_id, key, version=5):
        self.context, self.deck_id, self.key, self.version = context, deck_id, key, version
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(4)
        self.port = self.listener.getsockname()[1]
        self.sessions: list[dict] = []
        self.closing = False
        threading.Thread(target=self.accept, daemon=True).start()

    def hello(self):
        return {"type": "hello", "version": self.version, "id": self.deck_id, "board": "jc3636k718", "link": "wifi"}

    def accept(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

    def serve(self, conn):
        try:
            tls = self.context.wrap_socket(conn, server_side=True)
        except (OSError, ssl.SSLError):
            conn.close()
            return
        session = {"got": [], "at": [], "out": queue.Queue(), "ended": threading.Event()}
        try:
            nonce = os.urandom(32)
            tls.sendall(b"agentdeck-challenge " + nonce.hex().encode() + b"\n")
            buf = b""
            while b"\n" not in buf:
                chunk = tls.recv(256)
                if not chunk:
                    return
                buf += chunk
            line, buf = buf.split(b"\n", 1)
            want = hmac.new(bytes.fromhex(self.key), nonce, hashlib.sha256).hexdigest().encode()
            if line.strip() != b"agentdeck-answer " + want:
                return
            self.sessions.append(session)
            tls.sendall(b"agentdeck-ok\n" + encode_line(self.hello()))
            tls.settimeout(0.02)
            while not self.closing:
                try:
                    chunk = tls.recv(16384)
                    if not chunk:
                        break
                    buf += chunk
                except (socket.timeout, ssl.SSLWantReadError):
                    pass
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    r = decode_line(raw)
                    if r is not None:
                        session["got"].append(r)
                        session["at"].append(time.monotonic())
                        if r.get("type") == "hello":
                            session["out"].put(self.hello())  # as a deck answers the bridge's hello
                while not session["out"].empty():
                    tls.sendall(encode_line(session["out"].get()))
        except (OSError, ssl.SSLError):
            pass
        finally:
            session["ended"].set()
            try:
                tls.close()
            except OSError:
                pass

    def send(self, record):
        self.sessions[-1]["out"].put(record)

    def types(self, i=-1):
        return [r["type"] for r in self.sessions[i]["got"]] if self.sessions else []

    def close(self):
        self.closing = True
        self.listener.close()


class NetFake:
    """A Wi-Fi link to one paired deck, as the bridge sees it: what it is sent and what the bridge asks of it."""
    kind, grace_s = "wifi", 0.3
    cable_has_deck = wanted = None  # set by the bridge as it attaches
    path = "127.0.0.1:8443"

    def __init__(self, deck_id, version=5):
        self.deck_id, self.says = deck_id, version
        self.sent, self.paused, self.calls = [], [], []
        self.connected, self.version, self.told = False, 0, False

    def send(self, r):
        self.sent.append(r)
        return True

    def pause(self, p):
        self.paused.append(p)

    def reachable(self):
        return True

    def poke(self):
        self.calls.append("poke")

    def keep_for(self, seconds=None):
        self.calls.append("keep")

    def stand_by(self, again=False):
        self.calls.append("stand_by")
        if again or not self.told:  # once until it is active again, as NetLink does
            self.told = True
            self.sent.append({"type": "standby"})

    def activate(self):
        self.calls.append("activate")
        self.told = False

    def drop(self):
        self.calls.append("drop")

    def open(self):
        self.connected = True
        self.on_open()

    def hello(self):
        self.on_record({"type": "hello", "version": self.says, "id": self.deck_id, "board": "jc3636k718",
                        "link": "wifi"})

    def lose(self):
        self.connected = False
        self.on_lost()


class CableFake(NetFake):
    kind, grace_s = "usb", 0.0
    path = "/dev/cu.wchusbserial10"

    def __init__(self):
        super().__init__(None)

    def hello(self, deck_id="aaaa", version=5):
        self.on_record({"type": "hello", "version": version, "id": deck_id, "board": "onx3248g035", "link": "usb"})


class SeveralDecks(unittest.TestCase):
    """Several paired decks, one active and the others on standby (DESIGN.md §10.6, §10.7): protocol version 5's
    `standby` and `use`, the cable winning, the browse's TXT hint, and the pairing's address."""

    KEY = "cd" * 32

    @classmethod
    def setUpClass(cls):
        cls.context = cls.fingerprint = None
        if shutil.which("openssl") is None:
            return
        folder = tempfile.mkdtemp(prefix="bridge-tls-")
        cert, key = os.path.join(folder, "c.pem"), os.path.join(folder, "k.pem")
        made = subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                               "-nodes", "-keyout", key, "-out", cert, "-days", "1", "-subj", "/CN=agentdeck"],
                              capture_output=True)
        if made.returncode != 0:
            return
        cls.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.context.load_cert_chain(cert, key)
        with open(cert) as f:
            cls.fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(f.read())).hexdigest()

    def setUp(self):
        try:
            with open(pairing.IDS_PATH) as f:
                saved = f.read()
        except OSError:
            saved = None
        consts = (net_link.STANDBY_KEEP_S, net_link.RETRY_S, net_link.SETTLE_S)

        def restore():
            net_link.STANDBY_KEEP_S, net_link.RETRY_S, net_link.SETTLE_S = consts
            if saved is None:
                with contextlib.suppress(OSError):
                    os.remove(pairing.IDS_PATH)
            else:
                with open(pairing.IDS_PATH, "w") as f:
                    f.write(saved)

        self.addCleanup(restore)
        net_link.RETRY_S, net_link.SETTLE_S = 0.05, 0.0
        err = contextlib.redirect_stderr(io.StringIO())
        self.err = err.__enter__()
        self.addCleanup(err.__exit__, None, None, None)

    @staticmethod
    def set_paired(*ids):
        os.makedirs(os.path.dirname(pairing.IDS_PATH), exist_ok=True)
        with open(pairing.IDS_PATH, "w") as f:
            json.dump(list(ids), f)

    def decks(self, *ids, version=5):
        if self.context is None:
            self.skipTest("no openssl to make a throwaway certificate")
        decks = {i: StandInDeck(self.context, i, self.KEY, version) for i in ids}
        for d in decks.values():
            self.addCleanup(d.close)
        return decks

    def wifi_bridge(self, decks):
        """A bridge with a real link over Wi-Fi to each stand-in deck, as `main` makes them."""
        b = bridge.Bridge(None, io.StringIO(), hold_s=5)
        records = {i: {"key": self.KEY, "fingerprint": self.fingerprint, "host": "127.0.0.1", "port": d.port}
                   for i, d in decks.items()}
        made = {}

        def factory(deck_id):
            made[deck_id] = net_link.NetLink(pairing.paired, records.get, deck_id=deck_id)
            return made[deck_id]

        def stop():
            for link in made.values():
                link.stopping = True
                link.pause(True)

        self.addCleanup(stop)
        b.net_factory = factory
        b.ensure_links()
        return b, made

    def fakes(self, *ids, versions=None):
        b = bridge.Bridge(None, io.StringIO(), hold_s=5)
        b.pairing_run = lambda *a, **k: self.fail("the Keychain reached")
        cable = CableFake()
        nets = {i: NetFake(i, (versions or {}).get(i, 5)) for i in ids}
        b.attach(cable)
        for n in nets.values():
            b.attach(n)
        return b, cable, nets

    # Over real sessions ---------------------------------------------------------------------------------------------

    def test_two_decks_one_active_the_other_told_standby_and_dropped(self):
        net_link.STANDBY_KEEP_S = 0.5
        self.set_paired("bbbb", "aaaa")
        decks = self.decks("aaaa", "bbbb")
        b, links = self.wifi_bridge(decks)
        self.assertTrue(until(lambda: "reset" in decks["aaaa"].types()))  # the most recently used: the startup pick
        self.assertEqual(b.chosen, "aaaa")
        self.assertEqual(decks["bbbb"].sessions, [])  # nothing yet asks for the other
        b.take("hook", h("SessionStart"))
        t, result = Hold().held(b)
        self.assertTrue(until(lambda: "request" in decks["aaaa"].types()))
        b.deck_seen("bbbb")  # the browse finds the other deck: booted while this one is active
        self.assertTrue(until(lambda: decks["bbbb"].sessions and decks["bbbb"].sessions[0]["ended"].is_set()))
        first = decks["bbbb"].sessions[0]
        # The bridge's hello, the deck's hello, then `standby` and nothing else: no reset, agent, usage or request.
        self.assertEqual([r["type"] for r in first["got"]], ["hello", "standby"])
        kept = time.monotonic() - first["at"][1]
        self.assertGreaterEqual(kept, 0.4)  # kept STANDBY_KEEP_S after its standby, then dropped
        self.assertNotIn("standby", decks["aaaa"].types())
        self.assertIs(b.link, links["aaaa"])
        health = b.health()
        self.assertEqual((health["deck"], health["id"], health["link"]), (True, "aaaa", "wifi"))
        self.assertEqual(health["active"]["id"], "aaaa")
        self.assertEqual(health["standby"], [{"id": "bbbb", "connected": False}])
        self.assertTrue(t.is_alive())
        b.decide(1, True)
        t.join(2)
        self.assertEqual(result["answer"], "allow")

    def test_use_from_the_standby_deck_switches_and_lets_nothing_held_go(self):
        net_link.STANDBY_KEEP_S = 5.0
        self.set_paired("bbbb", "aaaa")
        decks = self.decks("aaaa", "bbbb")
        b, links = self.wifi_bridge(decks)
        self.assertTrue(until(lambda: "reset" in decks["aaaa"].types()))
        t, result = Hold().held(b)
        self.assertTrue(until(lambda: "request" in decks["aaaa"].types()))
        b.deck_seen("bbbb")
        self.assertTrue(until(lambda: "standby" in decks["bbbb"].types()))
        decks["bbbb"].send({"type": "use"})  # its Connect, the session up
        self.assertTrue(until(lambda: "request" in decks["bbbb"].types()))
        got = decks["bbbb"].types()
        self.assertEqual(got[:4], ["hello", "standby", "hello", "reset"])  # hello, then the snapshot with what is held
        self.assertTrue(until(lambda: "standby" in decks["aaaa"].types()))  # the deck switched away from is told
        self.assertIs(b.link, links["bbbb"])
        self.assertEqual(b.chosen, "bbbb")
        self.assertEqual(pairing.paired(), ["aaaa", "bbbb"])  # used last
        self.assertTrue(t.is_alive())  # a switch is not a loss
        decks["bbbb"].send({"type": "decision", "id": 1, "allow": True})
        t.join(2)
        self.assertEqual(result["answer"], "allow")
        self.assertTrue(until(lambda: {"type": "ack", "id": 1} in decks["bbbb"].sessions[-1]["got"]))
        for d in decks.values():
            self.assertNotIn({"type": "close", "id": 1, "reason": "timed_out"}, d.sessions[-1]["got"])

    def test_the_address_when_the_name_does_not_resolve(self):
        decks = self.decks("beef")
        record = {"key": self.KEY, "fingerprint": self.fingerprint, "host": "agentdeck-beef.local",
                  "address": "127.0.0.1", "port": decks["beef"].port}
        self.assertTrue(pairing.valid(record))
        self.assertFalse(pairing.valid({**record, "address": "agentdeck-beef.local"}))
        real = net_link.socket.create_connection

        def resolving(address, *a, **k):
            if address[0] != "127.0.0.1":
                raise socket.gaierror(8, "nodename nor servname provided, or not known")
            return real(address, *a, **k)

        net_link.socket.create_connection = resolving
        try:
            link = net_link.NetLink(lambda: ["beef"], lambda i: record, deck_id="beef")
            session = link.connect("beef", record)
            self.assertIsNotNone(session)
            session[0].close()
            self.assertEqual(link.path, f"127.0.0.1:{decks['beef'].port}")
            no_address = {k: v for k, v in record.items() if k != "address"}
            self.assertIsNone(link.connect("beef", no_address))
            self.assertIn("gaierror", link.miss[0])
        finally:
            net_link.socket.create_connection = real

    # The rules, on fake links ---------------------------------------------------------------------------------------

    def test_a_non_active_decks_first_record_after_its_hello_is_standby(self):
        self.set_paired("bbbb", "aaaa")
        b, _, nets = self.fakes("aaaa", "bbbb")
        nets["aaaa"].open()
        nets["aaaa"].hello()
        b.take("hook", h("SessionStart"))
        Hold().held(b)
        nets["bbbb"].open()
        self.assertEqual(nets["bbbb"].sent, [{"type": "hello"}])
        b.take("hook", h("PreToolUse", tool_name="Bash"))  # records made meanwhile go to the active deck alone
        b.tick()
        b.ping()
        nets["bbbb"].hello()
        nets["bbbb"].hello()  # answering the bridge's hello too: told once
        b.take("hook", h("PostToolUse", tool_name="Bash"))
        self.assertEqual(nets["bbbb"].sent, [{"type": "hello"}, {"type": "standby"}])
        self.assertIn("request", [r["type"] for r in nets["aaaa"].sent])
        b.decide(1, False)

    def test_the_cable_wins_over_use(self):
        self.set_paired("aaaa", "bbbb")
        b, cable, nets = self.fakes("aaaa", "bbbb")
        cable.open()
        cable.hello("aaaa")
        self.assertEqual(b.chosen, "aaaa")
        self.assertEqual(nets["aaaa"].paused, [True])         # the cable has it: its Wi-Fi link stays down
        self.assertEqual(nets["bbbb"].paused, [True, False])  # the other is let loose, to be told standby
        nets["bbbb"].open()
        nets["bbbb"].hello()
        self.assertEqual(nets["bbbb"].sent, [{"type": "hello"}, {"type": "standby"}])
        nets["bbbb"].on_record({"type": "use"})
        self.assertIs(b.link, cable)
        self.assertEqual(b.chosen, "aaaa")
        self.assertEqual(nets["bbbb"].calls.count("stand_by"), 2)  # refused: told standby again
        self.assertNotIn("reset", [r["type"] for r in nets["bbbb"].sent])
        self.assertEqual(pairing.paired(), ["bbbb", "aaaa"])
        self.assertIn("the cable has one", self.err.getvalue())

    def test_a_cable_hello_moves_its_deck_last(self):
        self.set_paired("aaaa", "bbbb")
        b, cable, _ = self.fakes("aaaa", "bbbb")
        cable.open()
        cable.hello("aaaa")  # paired already: moved last, the Keychain not read
        self.assertEqual(pairing.paired(), ["bbbb", "aaaa"])
        cable.hello("bbbb")
        self.assertEqual(pairing.paired(), ["aaaa", "bbbb"])
        self.assertEqual(b.chosen, "bbbb")

    def test_a_version_4_deck_is_never_sent_standby(self):
        self.set_paired("cccc", "bbbb", "aaaa")
        b, _, nets = self.fakes("aaaa", "bbbb", "cccc", versions={"aaaa": 4, "bbbb": 4})
        nets["aaaa"].open()
        nets["aaaa"].hello()  # the startup pick: a version-4 deck may be active, as before
        self.assertIs(b.link, nets["aaaa"])
        nets["bbbb"].open()
        nets["bbbb"].hello()  # another version-4 deck reached while one is active: dropped, never told
        self.assertIn("drop", nets["bbbb"].calls)
        nets["cccc"].open()
        nets["cccc"].hello()
        nets["cccc"].on_record({"type": "use"})
        nets["cccc"].hello()  # its answer to the bridge's hello: the switch
        self.assertIs(b.link, nets["cccc"])
        self.assertIn("drop", nets["aaaa"].calls)  # switched away from, and dropped
        for i in ("aaaa", "bbbb"):
            self.assertNotIn("stand_by", nets[i].calls)
            self.assertNotIn({"type": "standby"}, nets[i].sent)
        b.deck_seen("bbbb")  # back on the network: not looked for to be told what it cannot take
        self.assertNotIn("bbbb", b.visits)

    def test_a_switch_in_a_grace_lets_nothing_go(self):
        self.set_paired("bbbb", "aaaa")
        b, _, nets = self.fakes("aaaa", "bbbb")
        nets["aaaa"].open()
        nets["aaaa"].hello()
        t, result = Hold().held(b)
        nets["aaaa"].lose()  # its grace runs: 0.3 s
        nets["bbbb"].open()
        nets["bbbb"].hello()
        self.assertEqual(nets["bbbb"].sent[-1], {"type": "standby"})  # the lost deck stays chosen until a use
        nets["bbbb"].on_record({"type": "use"})
        nets["bbbb"].hello()
        self.assertIn("request", [r["type"] for r in nets["bbbb"].sent])
        t.join(0.5)
        self.assertTrue(t.is_alive())  # past the grace: the switch let nothing go
        nets["bbbb"].on_record({"type": "decision", "id": 1, "allow": True})
        t.join(2)
        self.assertEqual(result["answer"], "allow")
        self.assertEqual(nets["bbbb"].sent[-1], {"type": "ack", "id": 1})

    def test_use_cannot_pair_or_reach_the_keychain(self):
        self.set_paired("aaaa")
        b, cable, nets = self.fakes("aaaa", "cccc")
        load = pairing.load
        pairing.load = lambda *a, **k: self.fail("the Keychain read")
        try:
            nets["cccc"].on_record({"type": "use"})  # no session: nothing
            self.assertIsNone(b.chosen)
            nets["cccc"].connected = True
            nets["cccc"].on_record({"type": "use"})
            nets["cccc"].hello()  # over Wi-Fi: its names never send the bridge to the Keychain
            b.pair_key = "ef" * 32
            nets["cccc"].on_record({"type": "wifi_status", "id": "cccc", "host": "agentdeck-cccc.local",
                                    "address": "192.168.1.43", "port": 8443, "fingerprint": "ab" * 32})
        finally:
            pairing.load = load
        self.assertEqual(pairing.paired(), ["aaaa"])  # not paired, not added
        self.assertNotIn({"type": "wifi_paired"}, nets["cccc"].sent)

    # The browse's hint ----------------------------------------------------------------------------------------------

    def test_the_browse_reads_paired_decks_and_their_use_counter(self):
        release = threading.Event()
        started = []

        class Proc:
            def __init__(self, argv, **kw):
                started.append(argv)
                self.ended = threading.Event()
                if "-B" in argv:
                    self.stdout = self.lines([
                        "Browsing for _agentdeck._tcp.local.\n", "DATE: ---Tue 17 Nov 2026---\n",
                        "21:26:04.422  ...STARTING...\n",
                        "Timestamp     A/R    Flags  if Domain               Service Type         Instance Name\n",
                        "21:26:04.422  Add        3  11 local.               _agentdeck._tcp.     agentdeck-beef\n",
                        "21:26:04.422  Add        3   4 local.               _agentdeck._tcp.     agentdeck-beef\n",
                        "21:26:04.422  Add        2  11 local.               _agentdeck._tcp.     agentdeck-dead\n",
                        "21:26:04.422  Add        2  11 local.               _agentdeck._tcp.     Office printer\n"],
                        wait=release)
                else:
                    reached = ("21:26:21.552  agentdeck-beef._agentdeck._tcp.local. can be reached at "
                               "agentdeck-beef.local.:8443 (interface 11)\n")
                    self.stdout = self.lines(["Lookup agentdeck-beef._agentdeck._tcp.local.\n", reached, " use=1\n",
                                              reached, " use=2 id=beef\n"], wait=self.ended)

            def lines(self, lines, wait):
                yield from lines
                wait.wait(5)

            def terminate(self):
                self.ended.set()

            def wait(self):
                return 0

        heard = []
        seen = browse.Browse(lambda: ["beef"], on_seen=lambda i: heard.append(("seen", i)),
                             on_gone=lambda i: heard.append(("gone", i)),
                             on_use=lambda i, n: heard.append(("use", i, n)), popen=Proc)
        self.assertTrue(seen.start())
        try:
            self.assertTrue(until(lambda: len(heard) >= 3))
            self.assertEqual(heard, [("seen", "beef"), ("use", "beef", 1), ("use", "beef", 2)])
            self.assertEqual(started[1], [browse.DNS_SD, "-L", "agentdeck-beef", "_agentdeck._tcp", "local."])
            self.assertEqual(len(started), 2)  # the unpaired deck and the printer are never resolved
            release.set()  # dns-sd ends: every deck it saw is gone
            self.assertTrue(until(lambda: ("gone", "beef") in heard))
        finally:
            seen.stop()

    def test_a_use_counter_that_moves_reaches_the_deck(self):
        self.set_paired("bbbb", "aaaa")
        b, _, nets = self.fakes("aaaa", "bbbb")
        nets["aaaa"].open()
        nets["aaaa"].hello()
        b.deck_used("bbbb", 3)  # first seen: a baseline, not a press
        b.deck_used("bbbb", 3)
        self.assertNotIn("poke", nets["bbbb"].calls)
        self.assertFalse(b.wanted(nets["bbbb"]))
        b.deck_used("bbbb", 4)  # its Connect, with no session up
        self.assertIn("poke", nets["bbbb"].calls)
        self.assertTrue(b.wanted(nets["bbbb"]))
        self.assertIs(b.link, nets["aaaa"])  # a hint only: the use on its session switches
        self.assertIn("asks to be the active deck", self.err.getvalue())

    def test_a_deck_appearing_with_none_active_is_the_pick(self):
        self.set_paired("aaaa", "bbbb")
        b, _, nets = self.fakes("aaaa", "bbbb")
        self.assertTrue(b.wanted(nets["bbbb"]))  # nothing seen: the most recently used
        b.deck_seen("aaaa")  # only the older one is there
        self.assertIn("poke", nets["aaaa"].calls)
        self.assertTrue(b.wanted(nets["aaaa"]))
        self.assertFalse(b.wanted(nets["bbbb"]))
        nets["aaaa"].open()
        self.assertEqual(b.chosen, "aaaa")
        b.deck_seen("bbbb")  # one active now: the other is reached to be told
        self.assertTrue(b.wanted(nets["bbbb"]))
        nets["bbbb"].open()
        self.assertEqual(nets["bbbb"].calls[-1], "keep")
        self.assertIs(b.link, nets["aaaa"])

    # The review's cases --------------------------------------------------------------------------------------------

    def test_a_use_whose_deck_goes_before_its_hello_keeps_the_deck_before(self):
        self.set_paired("bbbb", "aaaa")
        b, _, nets = self.fakes("aaaa", "bbbb")
        nets["aaaa"].open()
        nets["aaaa"].hello()
        t, result = Hold().held(b)
        nets["aaaa"].lose()  # its grace runs: 0.3 s
        nets["bbbb"].open()
        nets["bbbb"].hello()
        nets["bbbb"].on_record({"type": "use"})
        self.assertEqual(b.chosen, "bbbb")
        nets["bbbb"].lose()  # gone before its hello: no switch was made
        self.assertEqual(b.chosen, "aaaa")
        self.assertTrue(b.wanted(nets["aaaa"]))
        self.assertFalse(b.wanted(nets["bbbb"]))
        self.assertIn("poke", nets["aaaa"].calls)
        t.join(2)
        self.assertFalse(t.is_alive())  # let go at the grace, not held to the hold's end
        self.assertIsNone(result["answer"])

    def test_the_wifi_record_never_reaches_a_wifi_link(self):
        self.set_paired("aaaa")
        b, cable, nets = self.fakes("aaaa")
        b.pairing_run = lambda argv, **k: subprocess.CompletedProcess(argv, 44, "", "")
        gate = threading.Event()
        b.mac = wifi.Mac(FakeMacOS(gate=gate))
        cable.open()
        cable.hello("cccc")  # a deck not paired, on the cable
        cable.on_record(scan(("Studio", -48, True)))  # the admin prompt up
        cable.lose()  # unplugged meanwhile
        nets["aaaa"].open()
        nets["aaaa"].hello()  # the paired deck back over Wi-Fi: the bridge's link
        self.assertIs(b.link, nets["aaaa"])
        gate.set()
        b.wifi_thread.join(5)
        self.assertNotIn("wifi", [r["type"] for r in nets["aaaa"].sent])
        self.assertNotIn("wifi", [r["type"] for r in cable.sent])
        self.assertIn("left the cable: its wifi record dropped", self.err.getvalue())
        self.assertNotIn("test-pass", self.err.getvalue())

    def test_a_deck_paired_on_the_cable_is_the_one_reached_after(self):
        self.set_paired("aaaa")
        b, cable, nets = self.fakes("aaaa", "cccc")
        b.pairing_run = lambda argv, **k: subprocess.CompletedProcess(argv, 0 if argv[1:] == ["-i"] else 44, "", "")
        cable.open()
        cable.hello("cccc")
        b.pair_key = "ef" * 32  # sent with its network
        cable.on_record({"type": "wifi_status", "id": "cccc", "host": "agentdeck-cccc.local",
                         "address": "192.168.1.43", "port": 8443, "fingerprint": "ab" * 32})
        self.assertEqual(pairing.paired(), ["aaaa", "cccc"])
        self.assertEqual(b.chosen, "cccc")
        cable.lose()  # unplugged to leave the desk
        self.assertTrue(b.wanted(nets["cccc"]))
        self.assertFalse(b.wanted(nets["aaaa"]))

    def test_two_switches_at_once_leave_one_deck_active(self):
        self.set_paired("cccc", "bbbb", "aaaa")
        for _ in range(30):
            b, _, nets = self.fakes("aaaa", "bbbb", "cccc")
            nets["aaaa"].open()
            nets["aaaa"].hello()
            for i in ("bbbb", "cccc"):
                nets[i].open()
                nets[i].hello()
            go = threading.Barrier(2)

            def switch(net):
                go.wait()
                net.on_record({"type": "use"})
                net.hello()

            threads = [threading.Thread(target=switch, args=(nets[i],)) for i in ("bbbb", "cccc")]
            for th in threads:
                th.start()
            for th in threads:
                th.join(5)
            self.assertIn(b.link, (nets["bbbb"], nets["cccc"]))
            self.assertEqual(b.chosen, b.link.deck_id)
            for i in ("aaaa", "bbbb", "cccc"):
                last = [r["type"] for r in nets[i].sent if r["type"] in ("reset", "standby")][-1]
                self.assertEqual(last, "reset" if nets[i] is b.link else "standby", i)

    def test_the_paired_ids_are_replaced_whole(self):
        self.set_paired("aaaa", "bbbb")
        empty, done = [], threading.Event()

        def write():
            for n in range(300):
                pairing.remember("aaaa" if n % 2 else "bbbb")
            done.set()

        threading.Thread(target=write).start()
        while not done.is_set():
            if not pairing.paired():
                empty.append(True)
        self.assertEqual(empty, [])  # never a half-written file read as none
        folder = os.path.dirname(pairing.IDS_PATH)
        self.assertEqual([f for f in os.listdir(folder) if f.startswith(".paired-")], [])

    def test_two_remembers_at_once_lose_neither_id(self):
        self.set_paired("aaaa")
        start = threading.Barrier(2)

        def move(deck_id):
            start.wait()
            for _ in range(200):
                pairing.remember(deck_id)

        threads = [threading.Thread(target=move, args=(d,)) for d in ("bbbb", "cccc")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(pairing.paired()), ["aaaa", "bbbb", "cccc"])

    def test_a_keychain_read_that_found_nothing_is_tried_again(self):
        record = {"key": "00" * 32, "fingerprint": "ab" * 32, "host": "agentdeck-aaaa.local", "port": 8443}
        reads = []

        def load(deck_id):
            reads.append(deck_id)
            return None if len(reads) == 1 else record  # the Keychain still locked at the first try

        link = net_link.NetLink(lambda: ["aaaa"], load, deck_id="aaaa")
        self.assertIsNone(link.pairing("aaaa"))
        self.assertEqual(link.pairing("aaaa"), record)
        self.assertEqual(link.pairing("aaaa"), record)
        self.assertEqual(reads, ["aaaa", "aaaa"])  # read again after nothing, then kept

    def test_use_bumps_read_the_keychain_once_and_reach_the_deck_once_a_keep(self):
        net_link.RETRY_S, net_link.STANDBY_KEEP_S = 0.02, 30.0
        visit_s = bridge.VISIT_S
        bridge.VISIT_S = 0.5
        self.addCleanup(setattr, bridge, "VISIT_S", visit_s)
        self.set_paired("aaaa", "bbbb")
        with socket.socket() as sock:  # a port bound and closed again: the deck not there
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        loads = []

        def load(deck_id):
            loads.append(deck_id)
            return {"key": self.KEY, "fingerprint": "00" * 32, "host": "127.0.0.1", "port": port}

        b = bridge.Bridge(None, io.StringIO(), hold_s=5)
        active = NetFake("aaaa")
        b.attach(active)
        made = []
        b.net_factory = lambda deck_id: made.append(net_link.NetLink(pairing.paired, load, deck_id=deck_id)) or made[-1]
        b.ensure_links()
        self.addCleanup(lambda: [setattr(m, "stopping", True) or m.pause(True) for m in made])
        active.open()
        active.hello()
        b.deck_used("bbbb", 1)
        for n in range(2, 7):  # a bump spoofed over and over
            b.deck_used("bbbb", n)
            time.sleep(0.05)
        time.sleep(0.3)
        self.assertEqual(loads, ["bbbb"])  # many tries, one read
        self.assertEqual(self.err.getvalue().count("asks to be the active deck"), 1)

    def test_stopping_the_browse_ends_every_child(self):
        procs = []

        class Proc:
            def __init__(self, argv, **kw):
                self.argv, self.ended = argv, threading.Event()
                procs.append(self)
                lines = ["21:26:04.422  Add        3  11 local.               _agentdeck._tcp.     agentdeck-beef\n",
                         "21:26:04.422  Add        3  11 local.               _agentdeck._tcp.     agentdeck-cafe\n"]
                self.stdout = self.lines(lines if "-B" in argv else [])

            def lines(self, lines):
                yield from lines
                self.ended.wait(5)

            def terminate(self):
                self.ended.set()

            def wait(self):
                return 0

        seen = browse.Browse(lambda: ["beef", "cafe"], lambda i: None, lambda i: None, lambda i, n: None, popen=Proc)
        seen.start()
        self.assertTrue(until(lambda: len(procs) == 3))  # the browse, and a resolve for each paired deck
        seen.stop()
        self.assertTrue(all(p.ended.is_set() for p in procs))
        seen.seen("beef")  # a late Add: no child after stop
        self.assertEqual(len(procs), 3)

    # A cable deck beside a Wi-Fi deck (DESIGN.md §10.6) ---------------------------------------------------------------

    def test_another_deck_on_the_cable_keeps_the_wifi_session_on_standby(self):
        self.set_paired("c1a0")
        b, cable, nets = self.fakes("c1a0")
        b.pairing_run = lambda argv, **k: subprocess.CompletedProcess(argv, 44, "", "")  # 3778 has no pairing
        nets["c1a0"].open()
        nets["c1a0"].hello()
        self.assertIs(b.link, nets["c1a0"])
        t, result = Hold().held(b)
        cable.open()
        self.assertEqual(nets["c1a0"].paused, [])  # its session waits for the cable's hello
        cable.hello("3778")  # the round deck, not paired
        self.assertNotIn(True, nets["c1a0"].paused)  # never stood down: no drop, no reconnect
        self.assertEqual(nets["c1a0"].sent[-1], {"type": "standby"})
        self.assertIs(b.link, cable)
        self.assertIn("request", [r["type"] for r in cable.sent])
        self.assertEqual(b.health()["standby"], [{"id": "c1a0", "connected": True}])
        cable.lose()  # unplugged: the Wi-Fi deck kept is the bridge's link again, what is held kept
        self.assertIs(b.link, nets["c1a0"])
        self.assertEqual(nets["c1a0"].sent[-1], {"type": "hello"})
        nets["c1a0"].hello()
        self.assertIn("request", [r["type"] for r in nets["c1a0"].sent[-6:]])
        self.assertTrue(t.is_alive())
        nets["c1a0"].on_record({"type": "decision", "id": 1, "allow": True})
        t.join(2)
        self.assertEqual(result["answer"], "allow")

    def test_the_same_deck_on_the_cable_ends_its_wifi_session(self):
        self.set_paired("c1a0")
        b, cable, nets = self.fakes("c1a0")
        nets["c1a0"].open()
        nets["c1a0"].hello()
        cable.open()
        cable.hello("c1a0")
        self.assertEqual(nets["c1a0"].paused, [True])  # the cable wins: its Wi-Fi session ends
        self.assertNotIn({"type": "standby"}, nets["c1a0"].sent)

    def test_a_cable_deck_with_unreadable_names_stands_every_wifi_session_down(self):
        self.set_paired("c1a0")
        b, cable, nets = self.fakes("c1a0")
        nets["c1a0"].open()
        nets["c1a0"].hello()
        cable.open()
        cable.on_record({"type": "hello", "version": 5, "id": "NOT OK", "board": "x", "link": "usb"})
        self.assertEqual(nets["c1a0"].paused, [True])  # any could be the cable's

    def test_a_wifi_session_through_a_cable_handoff_over_real_sessions(self):
        net_link.STANDBY_KEEP_S = 5.0
        self.set_paired("c1a0")
        decks = self.decks("c1a0")
        b, links = self.wifi_bridge(decks)
        b.pairing_run = lambda argv, **k: subprocess.CompletedProcess(argv, 44, "", "")
        self.assertTrue(until(lambda: "reset" in decks["c1a0"].types()))
        cable = CableFake()
        b.attach(cable)
        cable.open()
        cable.hello("3778")  # another deck plugged in
        self.assertTrue(until(lambda: "standby" in decks["c1a0"].types()))
        time.sleep(0.3)  # many RETRY_S: a session dropped would have been made again by now
        self.assertEqual(len(decks["c1a0"].sessions), 1)  # kept, not dropped and reached again
        self.assertFalse(decks["c1a0"].sessions[0]["ended"].is_set())
        self.assertNotIn("stood down for the cable", self.err.getvalue())

    def test_the_link_of_a_deck_no_longer_paired_idles(self):
        self.set_paired("aaaa")
        b, _, nets = self.fakes("aaaa", "zzzz")
        b.visits["zzzz"] = time.monotonic() + 60
        self.assertFalse(b.wanted(nets["zzzz"]))
        self.assertTrue(b.wanted(nets["aaaa"]))


class LostNetwork(unittest.TestCase):
    """A bridge shut out of its local network (DESIGN.md §10.6): a deck missed as an unreachable host while `dns-sd`
    finds it is said once, in the log and /health, and a plugin's bridge restarts itself — with stand-ins only."""

    G_LINES = ["DATE: ---Thu 19 Nov 2026---\n", " 5:26:16.895  ...STARTING...\n",
               "Timestamp     A/R  Flags         IF  Hostname                               Address      TTL\n",
               " 5:26:16.896  Add  40000002      11  agentdeck-c1a0.local.                  192.168.1.48  120\n"]

    def setUp(self):
        saved = (net_link.RETRY_S, net_link.SETTLE_S, net_link.BLOCKED_S)

        def restore():
            net_link.RETRY_S, net_link.SETTLE_S, net_link.BLOCKED_S = saved

        self.addCleanup(restore)
        net_link.RETRY_S, net_link.SETTLE_S, net_link.BLOCKED_S = 0.02, 0.0, 0.2
        err = contextlib.redirect_stderr(io.StringIO())
        self.err = err.__enter__()
        self.addCleanup(err.__exit__, None, None, None)

    def dns_sd(self, lines):
        """A stand-in `dns-sd -G`: its lines, then nothing until it is ended."""
        started = []

        class Proc:
            def __init__(self, argv, **kw):
                started.append(argv)
                self.ended = threading.Event()
                self.stdout = self.out()

            def out(self):
                yield from lines
                self.ended.wait(5)

            def terminate(self):
                self.ended.set()

        return Proc, started

    def unreachable_bridge(self, found=True, may_restart=True, miss=("OSError: No route to host", errno.EHOSTUNREACH)):
        """A bridge whose real NetLink to c1a0 fails every try with `miss`, and whose dns-sd finds c1a0 or not."""
        popen, started = self.dns_sd(self.G_LINES if found else [])
        b = bridge.Bridge(None, io.StringIO(), hold_s=5)
        b.probe = lambda host: browse.resolves(host, timeout=0.3, popen=popen)
        b.may_restart = may_restart
        b.paired = lambda: ["c1a0"]
        record = {"host": "agentdeck-c1a0.local", "address": "192.168.1.48", "port": 8443}
        link = net_link.NetLink(lambda: ["c1a0"], lambda i: record, deck_id="c1a0",
                                on_log=lambda line: print(f"bridge: {line}", file=sys.stderr))

        def refused(deck_id, rec):
            link.miss = miss
            return None

        link.connect = refused
        b.attach(link)
        self.addCleanup(lambda: (setattr(link, "stopping", True), link.pause(True)))
        return b, link, started

    def test_a_deck_found_by_dns_sd_but_never_reached_is_a_lost_network(self):
        b, link, started = self.unreachable_bridge()
        link.start()
        self.assertTrue(until(lambda: b.network_lost is not None, 3))
        time.sleep(0.5)  # BLOCKED_S more: said once, the probe not run again
        said = [line for line in self.err.getvalue().splitlines() if bridge.NETWORK_LOST in line]
        self.assertEqual(len(said), 1)
        self.assertIn("the deck c1a0 answers on it", said[0])
        self.assertIn("restarting the bridge restores it", said[0])
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0], [browse.DNS_SD, "-G", "v4", "agentdeck-c1a0.local"])
        blocked = b.health()["network_blocked"]
        self.assertEqual((blocked["deck"], blocked["why"], blocked["restart"]),
                         ("c1a0", "OSError: No route to host", True))
        self.assertTrue(b.restart_wanted)
        self.assertEqual(bridge.stop_reason(b, None), bridge.NETWORK_LOST)
        self.assertEqual(sum("not reached over Wi-Fi" in line for line in self.err.getvalue().splitlines()), 1, self.err.getvalue())

    def test_the_restart_waits_for_a_held_request_and_a_lent_port(self):
        b, link, _ = self.unreachable_bridge()
        link.start()
        self.assertTrue(until(lambda: b.restart_wanted, 3))
        b.waiting[7] = [threading.Event(), None]  # a request held
        self.assertIsNone(bridge.stop_reason(b, None))
        b.waiting.clear()
        cable = CableFake()
        cable.released_until = time.time() + 60  # the port lent out for a flash
        b.attach(cable)
        self.assertIsNone(bridge.stop_reason(b, None))
        cable.released_until = 0.0
        self.assertEqual(bridge.stop_reason(b, None), bridge.NETWORK_LOST)

    def test_a_deck_dns_sd_does_not_find_is_away_not_a_lost_network(self):
        b, link, started = self.unreachable_bridge(found=False)
        link.start()
        self.assertTrue(until(lambda: len(started) >= 2, 3))  # asked again each BLOCKED_S
        self.assertIsNone(b.network_lost)
        self.assertIsNone(b.health()["network_blocked"])
        self.assertFalse(b.restart_wanted)

    def test_another_miss_ends_the_run(self):
        b, link, started = self.unreachable_bridge(miss=("TimeoutError: timed out", None))
        link.start()
        time.sleep(0.6)
        self.assertEqual(started, [])  # a deck that times out is on the network: never asked
        self.assertIsNone(b.network_lost)

    def test_restarted_for_it_lately_it_only_says_so(self):
        b, link, _ = self.unreachable_bridge(may_restart=False)
        b.restarted_at = time.time() - 600
        link.start()
        self.assertTrue(until(lambda: b.network_lost is not None, 3))
        self.assertFalse(b.restart_wanted)
        self.assertIsNone(bridge.stop_reason(b, None))
        self.assertIn("restarted itself for this 10 min ago, so not again", self.err.getvalue())

    def test_a_session_opened_clears_it(self):
        b, link, _ = self.unreachable_bridge()
        link.start()
        self.assertTrue(until(lambda: b.restart_wanted, 3))
        link.stopping = True
        b.on_open(source=NetFake("c1a0"))  # a session after all
        self.assertIsNone(b.network_lost)
        self.assertFalse(b.restart_wanted)
        self.assertIn("reaches its local network again", self.err.getvalue())

    def test_resolves_reads_dns_sd_and_ends_it(self):
        popen, started = self.dns_sd(self.G_LINES)
        self.assertEqual(browse.resolves("agentdeck-c1a0.local.", popen=popen), "192.168.1.48")
        negative = [" 5:26:16.896  Add  40000000       0  agentdeck-c1a0.local.  0.0.0.0  120   No Such Record\n"]
        popen, _ = self.dns_sd(negative)
        self.assertIsNone(browse.resolves("agentdeck-c1a0.local", timeout=0.2, popen=popen))
        popen, never = self.dns_sd(self.G_LINES)
        self.assertIsNone(browse.resolves("192.168.1.48", popen=popen))  # not an mDNS name: not asked
        self.assertEqual(never, [])

    def test_the_browse_reads_a_line_before_ten(self):
        m = browse.BROWSE_LINE.match(" 5:26:25.279  Add        2  11 local.               _agentdeck._tcp.     agentdeck-c1a0")
        self.assertEqual(m.groups(), ("Add", "11", "agentdeck-c1a0"))


class ListenOnly(unittest.TestCase):
    """A deck that only listens (DESIGN.md §10.8): every record, short; nothing held for it; never the active deck,
    never told `standby`; on the cable it wins nothing; a pairing over the cable makes it no chosen deck."""

    def setUp(self):
        folder = tempfile.mkdtemp(prefix="bridge-listen-")
        paths = (pairing.IDS_PATH, pairing.LISTENERS_PATH)
        pairing.IDS_PATH = os.path.join(folder, "paired.json")
        pairing.LISTENERS_PATH = os.path.join(folder, "listeners.json")

        def restore():
            pairing.IDS_PATH, pairing.LISTENERS_PATH = paths

        self.addCleanup(restore)
        err = contextlib.redirect_stderr(io.StringIO())
        self.err = err.__enter__()
        self.addCleanup(err.__exit__, None, None, None)

    @staticmethod
    def listen(link, deck_id="s2aa", kind="wifi", version=6, listen=True):
        r = {"type": "hello", "version": version, "id": deck_id, "board": "byte90-s2", "link": kind, "name": 40}
        if listen:
            r["listen"] = True
        link.on_record(r)

    def fakes(self, *ids):
        b = bridge.Bridge(None, io.StringIO(), hold_s=5)
        b.pairing_run = lambda *a, **k: self.fail("the Keychain reached")
        cable = CableFake()
        nets = {i: NetFake(i) for i in ids}
        b.attach(cable)
        for n in nets.values():
            b.attach(n)
        return b, cable, nets

    @staticmethod
    def types(link):
        return [r["type"] for r in link.sent]

    def test_a_listener_gets_listening_then_the_snapshot_and_every_record_short(self):
        SeveralDecks.set_paired("s2aa", "s3aa")
        b, _, nets = self.fakes("s3aa", "s2aa")
        nets["s3aa"].open()
        nets["s3aa"].hello()
        b.take("hook", h("SessionStart"))
        nets["s2aa"].open()
        self.listen(nets["s2aa"])
        self.assertEqual(self.types(nets["s2aa"])[:3], ["hello", "listening", "reset"])
        t, result = Hold().held(b)  # a request held for the deck that answers
        short = next(r for r in nets["s2aa"].sent if r["type"] == "request")
        self.assertEqual(set(short), {"type", "id", "agent", "tool"})  # no body: a listener never shows it
        self.assertIn("body", next(r for r in nets["s3aa"].sent if r["type"] == "request"))
        b.ping()
        self.assertIn("ping", self.types(nets["s2aa"]))
        self.assertIs(b.link, nets["s3aa"])
        self.assertNotIn("standby", self.types(nets["s2aa"]))
        self.assertEqual(nets["s2aa"].calls[-1], "activate")  # kept as it opened, the drop is undone at its hello
        self.assertEqual(pairing.listeners(), ["s2aa"])
        self.assertEqual(b.health()["listeners"], [{"id": "s2aa", "link": "wifi", "connected": True}])
        nets["s2aa"].lose()  # a listener going lets nothing go
        self.assertTrue(t.is_alive())
        b.decide(1, True)
        t.join(2)
        self.assertEqual(result["answer"], "allow")

    def test_listening_carries_the_listener_version_a_deck_counts_on(self):
        SeveralDecks.set_paired("s2aa", "s2bb")  # paired: the cable's hello reads no Keychain
        b, cable, nets = self.fakes("s2aa")
        nets["s2aa"].open()
        self.listen(nets["s2aa"])
        cable.open()
        self.listen(cable, "s2bb", kind="usb")
        for link in (nets["s2aa"], cable):
            listening = next(r for r in link.sent if r["type"] == "listening")
            # A whole number, never a bool, the record nothing else: a deck below its floor says to update the bridge
            self.assertEqual(listening, {"type": "listening", "version": bridge.LISTENER_VERSION})
            self.assertIs(type(listening["version"]), int)
        self.assertEqual(bridge.LISTENER_VERSION, 1)  # 0.2.32: the first to say it; 0.2.29 to 0.2.31 send none
        line = encode_line({"type": "listening", "version": bridge.LISTENER_VERSION})
        self.assertEqual(decode_line(line), {"type": "listening", "version": 1})  # one plain field: depth and line safe

    def test_a_listener_alone_holds_nothing(self):
        SeveralDecks.set_paired("s2aa")
        b, _, nets = self.fakes("s2aa")
        nets["s2aa"].open()
        self.listen(nets["s2aa"])
        self.assertFalse(b.device_ready())  # so the handler holds no request: it goes back to the terminal at once
        self.assertTrue(b.attached())       # while the plan's usage is kept fresh for it
        b.take("hook", h("SessionStart"))
        b.take("hook", h("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"}))
        self.assertIn("request", self.types(nets["s2aa"]))  # still announced: open until the terminal answers

    def test_a_listener_is_never_picked_chosen_or_told_standby(self):
        SeveralDecks.set_paired("s3aa", "s2aa")
        pairing.mark_listener("s2aa", True)
        b, _, nets = self.fakes("s3aa", "s2aa")
        self.assertEqual(b.pick(), "s3aa")  # the most recently used is a listener: passed over
        self.assertTrue(nets["s2aa"].wanted())  # always looked for
        self.assertFalse(b.leads(nets["s2aa"]))
        nets["s2aa"].open()  # reached first: asked its hello, not made the bridge's link
        self.assertIsNot(b.link, nets["s2aa"])
        self.listen(nets["s2aa"])
        nets["s3aa"].open()
        nets["s3aa"].hello()
        self.assertIs(b.link, nets["s3aa"])
        b.tell_others("s3aa")
        b.tell_standby(nets["s2aa"])
        self.assertNotIn("standby", self.types(nets["s2aa"]))

    def test_a_listener_on_the_cable_gives_the_active_wifi_deck_back_its_link(self):
        SeveralDecks.set_paired("s2aa", "s3aa")
        b, cable, nets = self.fakes("s3aa")
        nets["s3aa"].open()
        nets["s3aa"].hello()
        b.take("hook", h("SessionStart"))
        cable.open()  # unknown until its hello: the cable is the link for that moment
        self.assertIs(b.link, cable)
        self.listen(cable, "s2aa", kind="usb")
        self.assertIs(b.link, nets["s3aa"])
        self.assertFalse(b.cable_open())
        self.assertFalse(b.cable_has(nets["s3aa"]))
        self.assertEqual(self.types(nets["s3aa"])[-1], "hello")  # asked again: its hello brings what came meanwhile
        self.assertEqual(self.types(cable)[:3], ["hello", "listening", "reset"])
        self.assertNotIn("standby", self.types(nets["s3aa"]))
        self.assertEqual(b.chosen, "s3aa")
        b.take("hook", h("PreToolUse", tool_name="Bash", tool_input={"command": "ls"}))
        self.assertEqual(self.types(cable)[-1], "agent")  # every record to the listener too
        cable.lose()
        self.assertIs(b.link, nets["s3aa"])
        self.assertIsNone(b.cable_listener)

    def test_a_request_held_while_a_listener_opened_the_cable_goes_back_with_no_deck(self):
        SeveralDecks.set_paired("s2aa")
        b, cable, _ = self.fakes()
        cable.open()
        t, result = Hold().held(b)
        self.listen(cable, "s2aa", kind="usb")
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertIsNone(result["answer"])  # nothing could answer it: the terminal asks
        self.assertFalse(b.device_ready())

    def test_a_listener_pairs_over_the_cable_and_is_not_chosen(self):
        b, cable, _ = self.fakes()
        b.pairing_run = lambda *a, **k: subprocess.CompletedProcess(a, 44, "", "")  # no pairing kept before
        cable.open()
        self.listen(cable, "s2aa", kind="usb")
        b.pair_key = "ab" * 32
        stored, store = [], pairing.store
        pairing.store = lambda i, r, run=None: stored.append(i) or True
        self.addCleanup(setattr, pairing, "store", store)
        b.wifi_status({"type": "wifi_status", "id": "s2aa", "host": "agentdeck-s2aa.local",
                       "address": "192.168.1.9", "port": 8443, "fingerprint": "cd" * 32})
        self.assertEqual(stored, ["s2aa"])
        self.assertEqual(self.types(cable)[-1], "wifi_paired")  # on the cable, though the cable is not the link
        self.assertIsNone(b.chosen)

    def test_a_listeners_wifi_link_rests_while_it_listens_on_the_cable(self):
        # The Series 2 deck ends its Wi-Fi session when its cable speaks (its DECK_LINK §7.1): the bridge must not
        # dial it again while it listens there, or the session would come and go every RETRY_S. The cable gone,
        # the link is poked and looks for it at once.
        SeveralDecks.set_paired("s2aa")
        pairing.mark_listener("s2aa", True)
        b, cable, nets = self.fakes("s2aa")
        self.assertTrue(nets["s2aa"].wanted())  # paired, the cable empty: looked for
        cable.open()
        self.listen(cable, "s2aa", kind="usb")
        self.assertFalse(nets["s2aa"].wanted())  # listening on the cable: its Wi-Fi link rests
        nets["s2aa"].calls.clear()
        cable.lose()
        self.assertIn("poke", nets["s2aa"].calls)
        self.assertTrue(nets["s2aa"].wanted())

    def test_a_silent_cable_gives_the_active_wifi_deck_back_its_link(self):
        SeveralDecks.set_paired("s3aa")
        b, cable, nets = self.fakes("s3aa")
        nets["s3aa"].open()
        nets["s3aa"].hello()
        cable.open()  # a board on the cable whose deck is off: it never says hello
        self.assertIs(b.link, cable)
        self.assertTrue(b.cable_has(nets["s3aa"]))  # its session kept until the cable's hello, which never comes
        b.check_cable(time.time() + bridge.SILENT_S - 1)
        self.assertIs(b.link, cable)  # not yet
        b.check_cable(time.time() + bridge.SILENT_S)
        self.assertIs(b.link, nets["s3aa"])
        self.assertFalse(b.cable_open())
        self.assertFalse(b.cable_has(nets["s3aa"]))
        self.assertEqual(nets["s3aa"].paused[-1], False)
        self.assertEqual(self.types(nets["s3aa"])[-1], "hello")
        self.assertNotIn("standby", self.types(nets["s3aa"]))

    def test_a_request_held_for_a_silent_cable_goes_back_to_the_terminal(self):
        b, cable, _ = self.fakes()
        cable.open()
        t, result = Hold().held(b)
        b.check_cable(time.time() + bridge.SILENT_S)
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertIsNone(result["answer"])
        self.assertFalse(b.device_ready())

    def test_a_deck_that_answers_late_on_a_silent_cable_takes_it(self):
        SeveralDecks.set_paired("s3aa")
        b, cable, nets = self.fakes("s3aa")
        b.pairing_run = lambda *a, **k: subprocess.CompletedProcess(a, 44, "", "")
        nets["s3aa"].open()
        nets["s3aa"].hello()
        cable.open()
        b.check_cable(time.time() + bridge.SILENT_S)
        self.assertIs(b.link, nets["s3aa"])
        cable.hello("bbbb")  # another deck, booted late on the cable: the cable wins as ever
        self.assertIs(b.link, cable)
        self.assertTrue(b.cable_open())
        self.assertIn("reset", self.types(cable))

    def test_a_listener_on_a_silent_cable_is_heard(self):
        SeveralDecks.set_paired("s2aa", "s3aa")
        b, cable, nets = self.fakes("s3aa")
        nets["s3aa"].open()
        nets["s3aa"].hello()
        cable.open()
        b.check_cable(time.time() + bridge.SILENT_S)
        self.listen(cable, "s2aa", kind="usb")  # the person turns the deck on after the cable opened
        self.assertIs(b.link, nets["s3aa"])
        sent = self.types(cable)
        self.assertEqual(sent[sent.index("listening") + 1], "reset")
        self.assertFalse(b.cable_open())

    def test_a_listeners_use_is_passed_over(self):
        SeveralDecks.set_paired("s2aa", "s3aa")
        b, cable, nets = self.fakes("s3aa")
        nets["s3aa"].open()
        nets["s3aa"].hello()
        cable.open()
        self.listen(cable, "s2aa", kind="usb")
        cable.on_record({"type": "use"})
        self.assertIs(b.link, nets["s3aa"])

    def test_a_listener_alone_hears_a_question_and_nothing_holds_it(self):
        SeveralDecks.set_paired("s2aa")
        b, _, nets = self.fakes("s2aa")
        nets["s2aa"].open()
        self.listen(nets["s2aa"])
        b.take("hook", h("SessionStart"))
        made = b.take("hook", h("PermissionRequest", tool_name="AskUserQuestion", tool_input=TWO_QUESTIONS))
        asked = next(r for r in nets["s2aa"].sent if r["type"] == "question")
        self.assertEqual(set(asked), {"type", "id", "agent", "part", "tool"})
        self.assertEqual(asked["part"], 0)
        self.assertNotIn(asked["id"], b.deck.requests)  # held for nothing: the terminal asks alone
        self.assertNotIn("listen_only", json.dumps(made))
        self.assertEqual(b.hold(asked["id"], 0.05), None)
        b.take("hook", h("PostToolUse", tool_name="AskUserQuestion"))
        self.assertIn({"type": "close", "id": asked["id"], "reason": "answered_elsewhere"}, nets["s2aa"].sent)
        self.assertEqual(b.deck.notices, {})

    def test_a_question_no_deck_takes_goes_to_the_listener_alone(self):
        SeveralDecks.set_paired("s2aa", "s3aa")
        b, _, nets = self.fakes("s3aa", "s2aa")
        nets["s3aa"].says = 1  # an answering deck that takes no questions
        nets["s3aa"].open()
        nets["s3aa"].hello()
        nets["s2aa"].open()
        self.listen(nets["s2aa"])
        b.take("hook", h("SessionStart"))
        b.take("hook", h("PermissionRequest", tool_name="AskUserQuestion", tool_input=TWO_QUESTIONS))
        self.assertIn("question", self.types(nets["s2aa"]))
        self.assertNotIn("question", self.types(nets["s3aa"]))
        b.take("hook", h("Stop"))
        self.assertNotIn("close", self.types(nets["s3aa"]))

    def test_a_deck_that_takes_questions_gets_them_whole_and_the_listener_short(self):
        SeveralDecks.set_paired("s2aa", "s3aa")
        b, _, nets = self.fakes("s3aa", "s2aa")
        nets["s3aa"].open()
        nets["s3aa"].hello()
        nets["s2aa"].open()
        self.listen(nets["s2aa"])
        b.take("hook", h("SessionStart"))
        b.take("hook", h("PermissionRequest", tool_name="AskUserQuestion", tool_input=TWO_QUESTIONS))
        whole = next(r for r in nets["s3aa"].sent if r["type"] == "question")
        short = next(r for r in nets["s2aa"].sent if r["type"] == "question")
        self.assertIn("options", whole)
        self.assertEqual(short["id"], whole["id"])
        self.assertEqual(b.deck.notices, {})  # one question, the one the deck answers

    def test_with_no_listener_a_question_no_deck_takes_makes_nothing(self):
        out = Deck().feed("hook", h("PermissionRequest", tool_name="AskUserQuestion", tool_input=TWO_QUESTIONS), 0)
        self.assertNotIn("question", [r["type"] for r in out])

    def test_a_listener_gets_names_at_its_own_length_not_the_active_decks(self):
        SeveralDecks.set_paired("s2aa", "s3aa")
        b, _, nets = self.fakes("s3aa", "s2aa")
        nets["s3aa"].open()
        nets["s3aa"].on_record({"type": "hello", "version": 5, "id": "s3aa", "board": "jc3636k718", "link": "wifi",
                                "name": 120})
        nets["s2aa"].open()
        self.listen(nets["s2aa"])  # its hello names 40
        b.take("hook", h("SessionStart"))
        b.take("status", {"session_id": "s1", "session_name": "n" * 100})
        b.take("hook", h("PreToolUse", tool_name="Bash", tool_input={"command": "ls"}))
        whole = [r for r in nets["s3aa"].sent if r["type"] == "agent"][-1]
        short = [r for r in nets["s2aa"].sent if r["type"] == "agent"][-1]
        self.assertEqual(len(whole["name"]), 100)
        self.assertEqual(short["name"], "n" * 37 + "...")

    def test_a_listeners_agent_records_carry_nothing_unspoken(self):
        self.assertEqual(bridge.for_listener({"type": "agent", "id": "a", "name": "n", "state": "working",
                                              "detail": "Question: x", "model": "Opus 5.5", "tokens": 9,
                                              "context_pct": 3}),
                         {"type": "agent", "id": "a", "name": "n", "state": "working", "detail": "Question: x"})

    def test_listen_before_version_6_is_not_read(self):
        SeveralDecks.set_paired("s2aa")
        b, _, nets = self.fakes("s2aa")
        nets["s2aa"].open()
        self.listen(nets["s2aa"], version=5)
        self.assertNotIn("listening", self.types(nets["s2aa"]))
        self.assertIs(b.link, nets["s2aa"])  # a deck like any other, as a bridge before 6 would take it
        self.assertEqual(pairing.listeners(), [])

    def test_a_deck_that_stops_listening_is_a_deck_again(self):
        SeveralDecks.set_paired("s2aa")
        b, _, nets = self.fakes("s2aa")
        nets["s2aa"].open()
        self.listen(nets["s2aa"])
        self.listen(nets["s2aa"], listen=False)
        self.assertNotIn(nets["s2aa"], b.listeners)
        self.assertEqual(pairing.listeners(), [])

    def test_a_listeners_records_are_cut_to_what_it_announces(self):
        self.assertEqual(bridge.for_listener({"type": "request", "id": 1, "agent": 2, "tool": "Bash", "body": "rm",
                                              "cut": False}), {"type": "request", "id": 1, "agent": 2, "tool": "Bash"})
        self.assertEqual(bridge.for_listener({"type": "question", "id": 3, "agent": 2, "part": 0, "tool": "Ask",
                                              "question": "q", "options": ["a"], "multi": False}),
                         {"type": "question", "id": 3, "agent": 2, "part": 0, "tool": "Ask"})
        usage = {"type": "usage", "five_hour_pct": 1}
        self.assertIs(bridge.for_listener(usage), usage)

    def test_the_listener_ids_file_round_trips(self):
        pairing.mark_listener("s2aa", True)
        pairing.mark_listener("s2bb", True)
        pairing.mark_listener("s2aa", False)
        self.assertEqual(pairing.listeners(), ["s2bb"])
        with open(pairing.LISTENERS_PATH, "w") as f:
            f.write("not json")
        self.assertEqual(pairing.listeners(), [])


if __name__ == "__main__":
    unittest.main()