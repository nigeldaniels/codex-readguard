"""Exercise the checked-in hook command and JSON boundary without an LLM."""

import json
import re
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing

from .support import GuardCase
from .test_boundaries import ENTRYPOINT


class HookCommandTests(GuardCase):
    def setUp(self):
        super().setUp()
        shutil.copytree(ENTRYPOINT.parent, self.root / ".codex",
                        ignore=shutil.ignore_patterns(".read-guard", "__pycache__"))
        subprocess.run(["git", "init", "-q", str(self.root)], check=True,
                       capture_output=True, timeout=5)
        self.config = json.loads((self.root / ".codex/hooks.json").read_text())

    def run_hook(self, event, cwd=None):
        group = self.config["hooks"][event["hook_event_name"]][0]
        if "matcher" in group:
            self.assertRegex(event["tool_name"], group["matcher"])
        command = group["hooks"][0]["command"]
        return subprocess.run(command, shell=True, cwd=cwd or self.root,
                              input=json.dumps(event), text=True, capture_output=True,
                              timeout=5)

    def assert_write_denied(self, result, reason):
        # Codex consumes the structured decision only on a successful hook exit.
        self.assertEqual(result.returncode, 0, result.stderr)
        response = json.loads(result.stdout)
        self.assertEqual(response["systemMessage"], "\x1b[31mRead before writing\x1b[0m")
        decision = response["hookSpecificOutput"]
        self.assertEqual(decision["hookEventName"], "PreToolUse")
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIn(reason, decision["permissionDecisionReason"])
        self.assertNotIn("\x1b", decision["permissionDecisionReason"])

    def read_via_hook(self, name):
        command = f"python3 .codex/guard.py read {name}"
        before = self.run_hook(self.event("PreToolUse", command=command))
        self.assertEqual(before.returncode, 0, before.stderr)
        output = subprocess.run([sys.executable, ".codex/guard.py", "read", name],
                                cwd=self.root, text=True, capture_output=True, timeout=5)
        self.assertEqual(output.returncode, 0, output.stderr)
        after = self.run_hook(self.event("PostToolUse", command=command,
                                         tool_response={"output": output.stdout, "exit_code": 0}))
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertIn(output.stdout, json.loads(after.stdout)["hookSpecificOutput"]["additionalContext"])

    def sample_via_hooks(self):
        for event in self.model_events():
            config = self.config["hooks"][event["hook_event_name"]][0]["hooks"][0]
            self.assertFalse(config.get("async", False))
            result = self.run_hook(event)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {})

    def check_via_hook(self, name):
        command = f"python3 .codex/guard.py check {name}"
        before = self.run_hook(self.event("PreToolUse", command=command))
        self.assertEqual(before.returncode, 0, before.stderr)
        output = subprocess.run([sys.executable, ".codex/guard.py", "check", name],
                                cwd=self.root, text=True, capture_output=True, timeout=5)
        self.assertEqual(output.returncode, 0, output.stderr)
        self.assertIn("Await READ_GUARD_STATUS", output.stdout)
        after = self.run_hook(self.event("PostToolUse", command=command,
                                         tool_response={"output": output.stdout, "exit_code": 0}))
        self.assertEqual(after.returncode, 0, after.stderr)
        content = json.loads(after.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn((self.root / name).read_text(), content)
        return json.loads(content.splitlines()[0].removeprefix("READ_GUARD_STATUS "))

    def test_native_command_check_reuses_reads_until_content_or_context_changes(self):
        self.assertEqual(self.check_via_hook("source.py")["status"], "unread")
        self.read_via_hook("source.py")
        self.assertEqual(self.check_via_hook("source.py")["status"], "pending")
        self.sample_via_hooks()
        result = self.run_hook(self.event("UserPromptSubmit"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.check_via_hook("source.py")["status"], "complete")
        self.write("source.py", "different contents\n")
        self.assertEqual(self.check_via_hook("source.py")["status"], "changed")
        self.read_via_hook("source.py")
        self.sample_via_hooks()
        self.assertEqual(self.check_via_hook("source.py")["status"], "complete")
        result = self.run_hook(self.event("SessionStart", source="compact"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.check_via_hook("source.py")["status"], "unread")

    def test_other_session_runs_while_sqlite_writer_is_held(self):
        self.prepare()
        with closing(sqlite3.connect(self.only_database())) as connection:
            connection.execute("BEGIN IMMEDIATE")
            result = self.run_hook(self.event("UserPromptSubmit", session_id="other-session"))
            self.assertEqual(result.returncode, 0, result.stderr)
        self.patch()

    def test_end_to_end_deny_read_review_allow_then_deny_reuse(self):
        patch = "*** Begin Patch\n*** Delete File: source.py\n*** End Patch"
        event = self.event("PreToolUse", "apply_patch", patch)
        self.assert_write_denied(self.run_hook(event), "Read ALL of source.py")
        self.assertTrue((self.root / "source.py").exists())
        self.read_via_hook("source.py")
        self.read_via_hook("dependency.py")
        command = ("python3 .codex/guard.py context source.py --related dependency.py "
                   "--reason 'Reviewed the imported dependency and its contract.'")
        denied = self.run_hook(self.event("PreToolUse", command=command))
        self.assertEqual(denied.returncode, 2)
        self.assertIn("Read pending", denied.stderr)
        self.assertEqual(denied.stdout, "")
        self.assert_write_denied(self.run_hook(event), "Read pending for source.py")
        self.sample_via_hooks()
        before = self.run_hook(self.event("PreToolUse", command=command))
        self.assertEqual(before.returncode, 0, before.stderr)
        output = subprocess.run(command, shell=True, cwd=self.root, text=True,
                                capture_output=True, timeout=5)
        self.assertEqual(output.returncode, 0, output.stderr)
        after = self.run_hook(self.event("PostToolUse", command=command,
                                         tool_response=output.stdout))
        self.assertEqual(after.returncode, 0, after.stderr)
        allowed = self.run_hook(event)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual(json.loads(allowed.stdout), {})
        self.assert_write_denied(self.run_hook(event), "Declare related-file context for source.py")

    def test_declared_write_warns_when_a_dependency_changes(self):
        self.prepare()
        self.write("dependency.py", "result = 99\n")
        command = "python3 .codex/guard.py run --writes source.py -- black source.py"
        event = self.event("PreToolUse", command=command)
        self.assert_write_denied(self.run_hook(event), "Read ALL of dependency.py")
        self.read_all("dependency.py")
        self.assert_write_denied(self.run_hook(event), "Related file dependency.py changed")

    def test_malformed_patch_keeps_blocking_exit_without_a_read_warning(self):
        result = self.run_hook(self.event("PreToolUse", "apply_patch", "invalid patch"))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("Unrecognized patch", result.stderr)

    def test_configured_command_resolves_from_subdirectory(self):
        nested = self.root / "nested"
        nested.mkdir()
        event = self.event("SessionStart", source="startup")
        event["cwd"] = str(nested)
        result = self.run_hook(event, cwd=nested)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Read-before-edit", result.stdout)

    def test_missing_hook_script_returns_blocking_exit_code(self):
        (self.root / ".codex/guard.py").unlink()
        result = self.run_hook(self.event("PreToolUse", command="pwd"))
        self.assertEqual(result.returncode, 2)

    def test_native_hook_handles_markdown_and_preserves_heredoc_write_checks(self):
        for header, guarded in (
            ("cat > /tmp/readguard-example.md <<'EOF'", False),
            ("cat <<'EOF' > source.py", True),
            ("cat <<'EOF' | tee source.py", True),
        ):
            with self.subTest(header=header):
                command = header + "\n<!-- issue marker -->\nEOF\n"
                result = self.run_hook(self.event("PreToolUse", command=command))
                if guarded:
                    self.assert_write_denied(result, "Read ALL of source.py")
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout), {})

    def test_matchers_cover_native_edits_and_shell_calls(self):
        pattern = self.config["hooks"]["PreToolUse"][0]["matcher"]
        for name in ("apply_patch", "Bash", "Edit", "Write"):
            self.assertIsNotNone(re.fullmatch(pattern, name))
        post = self.config["hooks"]["PostToolUse"][0]["hooks"][0]
        self.assertGreaterEqual(post["additionalContextLimit"], 8192)
        self.assertFalse(post.get("async", False))
