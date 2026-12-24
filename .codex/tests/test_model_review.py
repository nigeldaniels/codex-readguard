"""Read credit requires a successful sampling request after the last new chunk."""

import json
import sqlite3

from read_guard.protocol import Request
from .support import GuardCase


class ModelReviewTests(GuardCase):
    def status(self, name="source.py", **extra):
        result = self.call(Request("check", name), **extra)
        text = result["hookSpecificOutput"]["additionalContext"]
        return json.loads(text.splitlines()[0].removeprefix("READ_GUARD_STATUS "))["status"]

    def test_independent_tool_ids_and_checks_cannot_release_a_read_batch(self):
        self.call(Request("read", "source.py"), tool_use_id="read-1")
        self.call(Request("read", "dependency.py"), tool_use_id="read-2")
        self.assertEqual(self.status(tool_use_id="check-3"), "pending")
        with self.assertRaisesRegex(ValueError, "Read pending.*source.py"):
            self.context()
        with self.assertRaisesRegex(ValueError, "Read pending.*dependency.py"):
            self.context("new.py")
        for command in ("sed -i s/a/b/ source.py",
                        "python3 .codex/guard.py run --writes source.py -- black source.py"):
            with self.assertRaisesRegex(ValueError, "Read pending"):
                self.guard.handle(self.event("PreToolUse", command=command))
        self.sample()
        self.context()
        self.patch()

    def test_completion_of_an_earlier_request_cannot_cover_a_new_version(self):
        self.prepare()
        start, end = self.model_events()
        self.guard.handle(start)
        self.write("source.py", "value = 123\n")
        self.call(Request("read", "source.py"))
        self.guard.handle(end)
        with self.assertRaisesRegex(ValueError, "Read pending.*source.py"):
            self.patch()
        self.sample()
        self.context()
        self.patch()

    def test_changed_dependency_checked_again_at_edit_time(self):
        self.prepare()
        self.write("dependency.py", "result = 24\n")
        self.call(Request("read", "dependency.py"))
        with self.assertRaisesRegex(ValueError, "Read pending.*dependency.py"):
            self.patch()
        self.sample()
        with self.assertRaisesRegex(ValueError, "Related file.*changed"):
            self.patch()
        self.context()
        self.patch()

    def test_attempts_must_match_and_cannot_be_replayed_after_failure(self):
        self.call(Request("read", "source.py"))
        for status in ("failed", "cancelled", "unknown", None):
            with self.subTest(status=status):
                start, end = self.model_events()
                self.guard.handle(end)
                self.guard.handle(start)
                self.assertEqual(self.status(), "pending")
                self.guard.handle(dict(end, status=status))
                self.guard.handle(end)
                self.assertEqual(self.status(), "pending")

    def test_retry_keeps_original_input_even_if_final_chunk_arrives_late(self):
        self.write("source.py", "x" * 4000)
        self.call(Request("read", "source.py"))
        self.call(Request("read", "dependency.py"))
        start, end = self.model_events()
        self.guard.handle(start)
        self.call(Request("read", "source.py", 3000))
        self.guard.handle(dict(end, status="failed"))
        self.guard.handle(dict(start, attempt_number=2))
        self.guard.handle(end)
        self.assertEqual(self.status("dependency.py"), "pending")
        self.guard.handle(dict(end, attempt_number=2))
        self.assertEqual(self.status("dependency.py"), "complete")
        self.assertEqual(self.status(), "pending")
        self.sample()
        self.context()

    def test_unrelated_model_events_cannot_release_reads(self):
        self.call(Request("read", "source.py"))
        for fields in ({"kind": "background_compaction"}, {"kind": "foreground_compaction"},
                       {"agent_id": "child"}, {"session_id": "other"},
                       {"transcript_path": "elsewhere"}, {"attempt_number": 2}):
            with self.subTest(fields=fields):
                self.sample(**fields)
                self.assertEqual(self.status(), "pending")
        start, end = self.model_events()
        self.guard.handle(start)
        for field in ("request_id", "thread_id", "turn_id", "agent_id", "transcript_path"):
            with self.subTest(field=field):
                self.guard.handle({**end, field: "other"})
                self.assertEqual(self.status(), "pending")
        self.guard.handle(end)
        self.assertEqual(self.status(), "complete")

    def test_malformed_request_does_not_grant_credit(self):
        self.call(Request("read", "source.py"))
        start, end = self.model_events()
        for override in ({"request_id": ""}, {"turn_id": None}, {"attempt_number": True},
                         {"attempt_number": 0}, {"attempt_number": "1"}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.guard.handle({**start, **override})
        self.guard.handle(end)
        self.assertEqual(self.status(), "pending")

    def test_prompt_invalidates_in_flight_attempt_and_reset_removes_pending_reads(self):
        self.call(Request("read", "source.py"))
        start, end = self.model_events()
        self.guard.handle(start)
        self.guard.handle(self.event("UserPromptSubmit"))
        self.guard.handle(end)
        self.assertEqual(self.status(), "pending")
        self.guard.handle(start)
        self.guard.handle(self.event("SessionStart", source="compact"))
        self.call(Request("read", "source.py"))
        self.guard.handle(end)
        self.assertEqual(self.status(), "pending")
        self.sample()
        self.assertEqual(self.status(), "complete")

    def test_yielded_cell_cannot_use_its_own_read_even_after_sampling(self):
        self.call(Request("read", "source.py"), parent_tool_use_id="first", tool_use_id="a")
        self.call(Request("read", "dependency.py"), parent_tool_use_id="first", tool_use_id="b")
        self.sample()
        self.assertEqual(self.status(parent_tool_use_id="first", tool_use_id="c"), "pending")
        self.assertEqual(self.status(parent_tool_use_id="next"), "complete")
        self.context()
        with self.assertRaisesRegex(ValueError, "Read pending"):
            self.guard.handle(self.event("PreToolUse", command="rm source.py",
                                         parent_tool_use_id="first", tool_use_id="d"))
        self.patch()

    def test_repeated_chunk_does_not_revoke_confirmed_coverage(self):
        self.prepare()
        self.call(Request("read", "source.py"))
        self.assertEqual(self.status(), "complete")
        self.patch()

    def test_older_cache_cannot_supply_unreviewed_ranges(self):
        # Simulate upgrading the previous schema with a complete legacy read.
        self.write("source.py", "x" * 4000)
        self.read_all("source.py")
        with sqlite3.connect(self.guard.state_path) as db:
            db.execute("ALTER TABLE reads RENAME TO original")
            db.execute("CREATE TABLE reads (session TEXT, path TEXT, digest TEXT, total INTEGER, "
                       "ranges TEXT, updated REAL, PRIMARY KEY(session, path))")
            db.execute("INSERT INTO reads SELECT session, path, digest, total, ranges, updated "
                       "FROM original")
            db.execute("DROP TABLE original")
            db.execute("DROP TABLE sampling")
        db.close()
        self.assertEqual(self.status(), "unread")
        self.call(Request("read", "source.py", 3000))
        self.sample()
        self.assertEqual(self.status(), "partial")
