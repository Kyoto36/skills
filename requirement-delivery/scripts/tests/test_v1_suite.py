#!/usr/bin/env python3
"""Unit and local integration test suite for `requirement-delivery` v1.0.0."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SKILL_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = SKILL_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from adapters import get_adapter
from adapters.agy import AgyAdapter
from adapters.claude import ClaudeAdapter
from adapters.codex import CodexAdapter
from adapters.custom import CustomAdapter
import dispatch_officer
import install
import preflight_gate
import probe_env
import task_graph
import watch_milestone


class AdapterCommandTests(unittest.TestCase):
    def test_claude_bare_and_restricted_readonly(self) -> None:
        adapter = ClaudeAdapter()
        with mock.patch("adapters.claude._has_api_token", return_value=(True, "env:ANTHROPIC_AUTH_TOKEN")), \
             mock.patch("adapters.claude._load_claude_settings", return_value=(Path("/tmp/fake-settings.json"), {"env": {"ANTHROPIC_AUTH_TOKEN": "x"}})):
            cmd, meta = adapter.build_command(
                prompt_text="hi",
                workspace="/tmp/ws",
                run_dir="/tmp/run",
                role_cfg={"slim_bare_mode": True},
                model="claude-sonnet-5-5",
                effort="high",
                readonly=False,
            )
            self.assertIn("--bare", cmd)
            self.assertIn("--system-prompt-snapshot", cmd)
            self.assertTrue(meta["bare_mode"])

            ro_cmd, ro_meta = adapter.build_command(
                prompt_text="review diff",
                workspace="/tmp/ws",
                run_dir="/tmp/run",
                role_cfg={"slim_bare_mode": True},
                model="claude-sonnet-5-5",
                effort="medium",
                readonly=True,
            )
            self.assertIn("--restricted", ro_cmd)
            self.assertNotIn("--bare", ro_cmd)
            ro_deny = ro_cmd[ro_cmd.index("--disallowedTools") + 1]
            self.assertTrue(ro_deny.startswith("Edit,Write,NotebookEdit,EnterWorktree,ExitWorktree"))
            self.assertTrue(ro_meta["readonly"])
            # --restricted drops Bash outright, so the reviewer needs it named back
            # with a read-only allow-list or it cannot run `git diff` at all.
            self.assertIn("--tools", ro_cmd)
            self.assertIn("Read,Grep,Glob,Bash", ro_cmd)
            self.assertTrue(any("Bash(git diff *)" in part for part in ro_cmd))

    def test_claude_never_passes_user_settings_file_without_apikeyhelper(self) -> None:
        """A --settings file re-arms every user hook; auth goes through the env instead."""
        adapter = ClaudeAdapter()
        with mock.patch("adapters.claude._has_api_token", return_value=(True, "env:ANTHROPIC_AUTH_TOKEN")), \
             mock.patch("adapters.claude._load_claude_settings",
                        return_value=(Path("/tmp/fake-settings.json"),
                                      {"env": {"ANTHROPIC_AUTH_TOKEN": "x"}, "hooks": {"PreToolUse": [{}]}})):
            cmd, _ = adapter.build_command(
                prompt_text="hi", workspace="/tmp/ws", run_dir="/tmp/run",
                role_cfg={"slim_bare_mode": True}, readonly=False)
            self.assertNotIn("--settings", cmd)
        with mock.patch("adapters.claude._has_api_token", return_value=(True, "settings:apiKeyHelper")), \
             mock.patch("adapters.claude._load_claude_settings",
                        return_value=(Path("/tmp/fake-settings.json"), {"apiKeyHelper": "printf tok"})):
            cmd, _ = adapter.build_command(
                prompt_text="hi", workspace="/tmp/ws", run_dir="/tmp/run",
                role_cfg={"slim_bare_mode": True}, readonly=False)
            self.assertIn("--settings", cmd)

    def test_claude_git_fence_blocks_writes_without_eating_reads(self) -> None:
        """Real runs lost a whole turn to `git branch --show-current` being denied.

        The deny-list must still stop every write form, including the `git -C dir` and
        `git -c k=v` prefixes that bypass a plain `git commit *` rule.
        """
        import fnmatch

        from adapters.claude import DEFAULT_GIT_DISALLOWED

        patterns = DEFAULT_GIT_DISALLOWED.split(",")

        def denied(command: str) -> bool:
            return any(fnmatch.fnmatch(f"Bash({command})", p) for p in patterns)

        for read_cmd in (
            "git branch --show-current", "git branch -v", "git branch --list",
            "git stash list", "git stash show -p", "git worktree list",
            "git tag -l", "git tag --list", "git merge-base main HEAD",
            "git log --grep=commit", "git status --short", "git diff --stat",
            "git rev-parse HEAD",
        ):
            self.assertFalse(denied(read_cmd), f"read-only command denied: {read_cmd}")

        for write_cmd in (
            "git commit -am x", "git -C /tmp/r commit --allow-empty -m t",
            "git -c core.pager=cat commit -m t", "git -c a=b -c c=d commit -m t",
            "git stash", "git stash -u", "git stash --include-untracked", "git stash pop",
            "git branch -D old", "git branch --delete old", "git tag -d v1",
            "git tag -a v1 -m m", "git worktree add /tmp/w", "git worktree remove w",
            "git push origin main", "git reset --hard", "git checkout f.txt",
            "git switch -c probe", "git clean -fd", "git merge feature",
            "git restore f", "git revert HEAD", "git cherry-pick abc",
            "git apply p.patch", "git am p", "git mv a b", "git rm -r x",
        ):
            self.assertTrue(denied(write_cmd), f"write command allowed: {write_cmd}")

    def test_claude_readonly_allowlist_covers_real_inspection_commands(self) -> None:
        """`cmp` and `grep` were denied in a real review, costing the reviewer a turn."""
        import fnmatch

        from adapters.claude import READONLY_ALLOWED_TOOLS

        patterns = READONLY_ALLOWED_TOOLS.split(",")

        def allowed(command: str) -> bool:
            return any(fnmatch.fnmatch(f"Bash({command})", p) for p in patterns)

        for cmd in ("git diff --stat", "git show HEAD:a.txt", "git log --oneline",
                    "git branch --show-current", "git stash list", "rg -n foo",
                    "grep -rn foo lib/", "cmp a.png b.png", "cat lib/a.dart",
                    "head -40 x.log", "tail -n 40 x.log", "jq .status meta.json",
                    "ls -la", "wc -l f", "diff a b", "stat f"):
            self.assertTrue(allowed(cmd), f"reviewer command not allowed: {cmd}")
        # `find` stays out: `-delete` / `-exec` would make it a write tool.
        self.assertFalse(allowed("find . -delete"))

    def test_claude_fences_orchestrator_docs_from_officers(self) -> None:
        """Officers read the orchestrator SKILL.md 20 times in real runs; prose alone did not stop it."""
        import fnmatch

        from adapters.claude import _orchestrator_doc_denials, _skill_root

        patterns = _orchestrator_doc_denials()
        root = _skill_root()

        def denied(call: str) -> bool:
            return any(fnmatch.fnmatch(call, p) for p in patterns)

        self.assertTrue(denied(f"Read({root}/SKILL.md)"))
        self.assertTrue(denied(f"Read({root}/references/cli-runtime.md)"))
        # Symlinked alias, e.g. ~/.codex/skills/<skill>/SKILL.md
        self.assertTrue(denied(f"Read(/Users/x/.codex/skills/{root.name}/SKILL.md)"))
        self.assertTrue(denied(f"Bash(cat /Users/x/.codex/skills/{root.name}/SKILL.md)"))
        # A sibling skill (the QA device skill) must stay readable.
        self.assertFalse(denied("Read(/Users/x/.codex/skills/mobile-device-qa/SKILL.md)"))
        self.assertFalse(denied("Bash(cat /Users/x/.codex/skills/mobile-device-qa/references/ios.md)"))

    def test_claude_normalizes_gateway_base_url(self) -> None:
        """A gateway URL ending in /v1 makes --restricted fail with a bogus model error."""
        adapter = ClaudeAdapter()
        with mock.patch("adapters.claude._load_claude_settings", return_value=(None, {})):
            env = adapter.build_env({"ANTHROPIC_BASE_URL": "https://gw.example/v1"})
            self.assertEqual(env["ANTHROPIC_BASE_URL"], "https://gw.example")
            env = adapter.build_env({"ANTHROPIC_BASE_URL": "https://gw.example"})
            self.assertEqual(env["ANTHROPIC_BASE_URL"], "https://gw.example")

    def test_cache_relay_threshold_is_per_provider(self) -> None:
        """Codex reads ~9M cached tokens on a median dispatch; a shared 4M line is always true."""
        self.assertEqual(ClaudeAdapter().cache_read_relay_threshold, 4_000_000)
        self.assertGreater(CodexAdapter().cache_read_relay_threshold, 10_000_000)

    def test_codex_estimates_cost_from_tokens(self) -> None:
        """Codex reports tokens but no price, leaving half of a run's spend invisible."""
        from adapters.codex import _estimate_cost_usd

        usage = {"input_tokens": 10_478_150, "cache_read_tokens": 10_263_680,
                 "output_tokens": 16_941}
        cost = _estimate_cost_usd("gpt-6.2-sol", usage)
        self.assertIsNotNone(cost)
        # fresh 214,470 @ $2 + cached 10,263,680 @ $0.10 + out 16,941 @ $10 per 1M
        self.assertAlmostEqual(cost, 1.6245, places=3)
        self.assertIsNone(_estimate_cost_usd(None, usage))

    def test_claude_env_scrubs_host_vars_and_exports_auth(self) -> None:
        """A nested claude inherits the host agent's wiring and fails with Not logged in."""
        adapter = ClaudeAdapter()
        with mock.patch("adapters.claude._load_claude_settings",
                        return_value=(Path("/tmp/fake-settings.json"),
                                      {"env": {"ANTHROPIC_AUTH_TOKEN": "tok", "ANTHROPIC_BASE_URL": "https://gw"}})):
            env = adapter.build_env({
                "PATH": "/bin",
                "CLAUDECODE": "1",
                "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
                "CLAUDE_CODE_USE_BEDROCK": "",
                "CLAUDE_EFFORT": "max",
                "ANTHROPIC_BASE_URL": "https://host-injected",
            })
        for scrubbed in ("CLAUDECODE", "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST",
                         "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_EFFORT"):
            self.assertNotIn(scrubbed, env)
        self.assertEqual(env["PATH"], "/bin")
        # bare mode reads auth only from real env vars, never from a --settings env block
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "tok")
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "https://gw")

    def test_claude_injects_repo_instruction_files_and_pipes_prompt(self) -> None:
        """--bare skips CLAUDE.md discovery and no mode reads AGENTS.md."""
        adapter = ClaudeAdapter()
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "repo"
            ws.mkdir()
            (ws / "AGENTS.md").write_text("rules", encoding="utf-8")
            with mock.patch("adapters.claude._has_api_token", return_value=(True, "env:ANTHROPIC_AUTH_TOKEN")), \
                 mock.patch("adapters.claude._load_claude_settings", return_value=(None, {})):
                cmd, meta = adapter.build_command(
                    prompt_text="hi", workspace=str(ws), run_dir=tmp,
                    role_cfg={"slim_bare_mode": True}, readonly=False)
            self.assertIn("--append-system-prompt-file", cmd)
            self.assertIn(str(ws / "AGENTS.md"), cmd)
            self.assertEqual(meta["context_files"], [str(ws / "AGENTS.md")])
        # The prompt rides stdin: a diff-laden handoff can exceed ARG_MAX, and argv shows in `ps`.
        self.assertTrue(meta["prompt_via_stdin"])
        self.assertNotIn("hi", cmd)

    def test_codex_resume_omits_forbidden_flags_and_keeps_readonly(self) -> None:
        adapter = CodexAdapter()
        cmd, meta = adapter.build_command(
            prompt_text="recheck",
            workspace="/tmp/ws",
            run_dir="/tmp/run",
            role_cfg={"default_profile": "qa_cli"},
            model="gpt-6.2-sol",
            effort="xhigh",
            resume_id="thread-123",
            readonly=True,
        )
        parent, child = cmd[:cmd.index("resume")], cmd[cmd.index("resume"):]
        self.assertEqual(child[:2], ["resume", "thread-123"])
        self.assertEqual(parent[parent.index("-C") + 1], "/tmp/ws")
        self.assertEqual(parent[parent.index("-s") + 1], "read-only")
        for flag in ("-C", "--add-dir", "-s", "-p"):
            self.assertNotIn(flag, child)
        self.assertNotIn("--add-dir", parent)
        self.assertEqual(meta["sandbox"], "read-only")

    def test_codex_counts_command_once_and_resume_inherits_model(self) -> None:
        adapter = CodexAdapter()
        started_line = json.dumps({"type": "item.started", "item": {"type": "command_execution", "command": "echo hi"}})
        completed_line = json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "echo hi"}})
        _, act_start, _ = adapter.extract_activity(started_line)
        _, act_done, _ = adapter.extract_activity(completed_line)
        self.assertIsNone(act_start)
        self.assertIsNotNone(act_done)

        with tempfile.TemporaryDirectory() as tmp:
            hist = Path(tmp) / "dispatch-history.jsonl"
            hist.write_text(
                json.dumps({
                    "event": "finished",
                    "preset": "codex",
                    "role": "qa_officer",
                    "scope": "android",
                    "thread_id": "thread-abc",
                    "cwd": "/tmp/ws",
                    "extra_writable_roots": [],
                    "profile_applied": "qa_cli",
                    "sandbox": "workspace-write",
                    "tier": "standard",
                    "model_applied": "gpt-6.2-sol",
                    "effort": "medium",
                }) + "\n",
                encoding="utf-8",
            )
            ns = mock.Mock(
                resume="thread-abc", role="qa_officer", scope=None,
                workspace="/tmp/ws", extra_add_dir=[], profile=None,
                sandbox=None, tier=None, model=None, effort=None,
            )
            dispatch_officer._resolve_resume_sandbox(ns, hist)
            self.assertEqual(ns.model, "gpt-6.2-sol")
            self.assertEqual(ns.effort, "medium")
            self.assertEqual(ns.tier, "standard")

    def test_agy_uses_equals_p_flag_and_parses_stream(self) -> None:
        adapter = AgyAdapter()
        cmd, meta = adapter.build_command(
            prompt_text="design ui",
            workspace="/tmp/ws",
            run_dir="/tmp/run",
            role_cfg={},
            model="gemini-4-neon-high",
            effort="high",
            readonly=True,
        )
        self.assertIn("-p=design ui", cmd)
        self.assertIn("--mode", cmd)
        self.assertEqual(cmd[cmd.index("--mode") + 1], "plan")
        self.assertIn("--sandbox", cmd)
        self.assertEqual(meta["preset"], "agy")

        with tempfile.TemporaryDirectory() as tmp:
            log_p = Path(tmp) / "agy.jsonl"
            log_p.write_text(
                "\n".join([
                    json.dumps({"event": "init", "conversation_id": "conv-abc"}),
                    json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv-abc", "step_type": "agent_response", "text_delta": "[MILESTONE] Stage 1.5: 原型就绪\n"}}),
                    json.dumps({"event": "result", "result": {"conversation_id": "conv-abc", "status": "SUCCESS", "response": "[MILESTONE] Stage 1.5: 原型就绪\nOK", "num_turns": 1, "usage": {"input_tokens": 100, "output_tokens": 10, "cache_read_tokens": 50}}}),
                ]),
                encoding="utf-8",
            )
            cid, ms, msg, usage = adapter.summarize_log(log_p)
            self.assertEqual(cid, "conv-abc")
            self.assertEqual(ms, "[MILESTONE] Stage 1.5: 原型就绪")
            self.assertIn("OK", msg or "")
            self.assertEqual(usage["cache_read_tokens"], 50)


class TaskGraphTests(unittest.TestCase):
    def test_validate_ready_and_cycle_detection(self) -> None:
        graph = {
            "tasks": [
                {"task_id": "T-00", "depends_on": [], "status": "pending"},
                {"task_id": "T-01", "depends_on": ["T-00"], "status": "pending"},
                {"task_id": "T-02", "depends_on": ["T-00"], "status": "pending"},
            ]
        }
        ok, errs = task_graph.validate_graph(graph)
        self.assertTrue(ok, errs)
        self.assertEqual([t["task_id"] for t in task_graph.compute_ready_tasks(graph)], ["T-00"])
        task_graph.update_task_status(graph, "T-00", "passed")
        self.assertEqual([t["task_id"] for t in task_graph.compute_ready_tasks(graph)], ["T-01", "T-02"])

        cyclic = {
            "tasks": [
                {"task_id": "A", "depends_on": ["B"], "status": "pending"},
                {"task_id": "B", "depends_on": ["A"], "status": "pending"},
            ]
        }
        ok_c, errs_c = task_graph.validate_graph(cyclic)
        self.assertFalse(ok_c)
        self.assertTrue(any("cycle" in e for e in errs_c))


class DispatchFenceAndRoutingTests(unittest.TestCase):
    def _init_git_repo(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q"], cwd=str(path), check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(path), check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(path), check=True)
        (path / "src").mkdir(exist_ok=True)
        (path / "src" / "main.py").write_text("print('hello')\n", encoding="utf-8")
        (path / "other.py").write_text("print('other')\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(path), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(path), check=True)

    def test_audit_detects_commit_branch_and_stash(self) -> None:
        """A commit leaves a clean worktree, so dirty-file hashes alone miss it."""
        from workspace_audit import changed_paths, snapshot, split_changes

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "app"
            self._init_git_repo(repo)
            before = snapshot(repo)

            (repo / "src" / "main.py").write_text("print('edited')\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-qam", "sneaky"], cwd=str(repo), check=True)
            state, files = split_changes(changed_paths(before, snapshot(repo)))
            self.assertEqual(files, [], "committing leaves no dirty file to catch")
            self.assertIn("<git:HEAD>", state)

            after_commit = snapshot(repo)
            subprocess.run(["git", "switch", "-qc", "side"], cwd=str(repo), check=True)
            state, _ = split_changes(changed_paths(after_commit, snapshot(repo)))
            self.assertIn("<git:branch>", state)

            after_branch = snapshot(repo)
            (repo / "other.py").write_text("print('wip')\n", encoding="utf-8")
            subprocess.run(["git", "stash", "-q"], cwd=str(repo), check=True)
            state, _ = split_changes(changed_paths(after_branch, snapshot(repo)))
            self.assertIn("<git:stash>", state)

    def test_repo_readonly_bypasses_writer_lock_and_cleans_ro_view(self) -> None:
        """--repo-readonly runs in an ephemeral detached worktree even while LOCK_EX is held on the main checkout."""
        import fcntl

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "app"
            run_dir = root / "run"
            run_dir.mkdir(parents=True, exist_ok=True)
            self._init_git_repo(ws)

            fake_cli = root / "doc-writer"
            fake_cli.write_text(
                f"""#!/usr/bin/env python3
import os, pathlib
# Must be able to write to run_dir while reading from detached ro-view
assert os.path.isfile("src/main.py")
pathlib.Path({str(run_dir)!r}, "03-test-cases.md").write_text("# cases\\n", encoding="utf-8")
print("[MILESTONE] Stage 3B: cases ready")
""",
                encoding="utf-8",
            )
            fake_cli.chmod(0o755)
            cfg_path = root / "roles.json"
            cfg_path.write_text(
                json.dumps({
                    "schema_version": "1.0.0",
                    "roles": {
                        "qa_officer": {
                            "binding_type": "cli_tool",
                            "provider": "custom",
                            "base_command": str(fake_cli),
                            "selection_mode": "auto_with_baseline",
                        }
                    },
                }),
                encoding="utf-8",
            )
            prompt_p = root / "p.txt"
            prompt_p.write_text("write test cases", encoding="utf-8")

            # Hold LOCK_EX on the main checkout to simulate an active Stage 4 writer!
            lock_fd = os.open(ws, os.O_RDONLY)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                res = subprocess.run(
                    [
                        sys.executable, str(SCRIPTS_DIR / "dispatch_officer.py"),
                        "--config", str(cfg_path),
                        "--role", "qa_officer",
                        "--tag", "stage3b-parallel",
                        "--repo-readonly",
                        "--workspace", str(ws),
                        "--run-dir", str(run_dir),
                        "--prompt-file", str(prompt_p),
                    ],
                    text=True, capture_output=True, timeout=15, check=True,
                )
            finally:
                os.close(lock_fd)

            fin = json.loads(res.stdout.strip().splitlines()[-1])
            self.assertEqual(fin["exit_code"], 0)
            self.assertTrue(fin["repo_readonly"])
            self.assertTrue(fin["ro_view_path"])
            self.assertEqual(fin["violations"], [])
            # Artifact written & ephemeral detached worktree cleaned up
            self.assertTrue((run_dir / "03-test-cases.md").is_file())
            self.assertFalse(Path(fin["ro_view_path"]).exists())
            wt_list = subprocess.run(["git", "-C", str(ws), "worktree", "list"], text=True, capture_output=True, check=True).stdout
            self.assertNotIn("ro-views", wt_list)

    def test_dynamic_routing_and_fence_violations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "app"
            dep = root / "shared-lib"
            run_dir = root / "run"
            run_dir.mkdir(parents=True, exist_ok=True)
            self._init_git_repo(ws)
            self._init_git_repo(dep)

            # Create a fake custom CLI binary (python script) that mutates out-of-scope file and readonly_dep
            fake_cli = root / "fake-cli"
            fake_cli.write_text(
                f"""#!/usr/bin/env python3
import pathlib, sys
pathlib.Path({str(ws)!r}, "other.py").write_text("mutated\\n")
pathlib.Path({str(dep)!r}, "src", "main.py").write_text("dep mutated\\n")
print("[MILESTONE] Done")
""",
                encoding="utf-8",
            )
            fake_cli.chmod(0o755)

            cfg_path = root / "roles.json"
            cfg_path.write_text(
                json.dumps({
                    "schema_version": "1.0.0",
                    "roles": {
                        "tech_officer": {
                            "binding_type": "cli_tool",
                            "provider": "custom",
                            "base_command": str(fake_cli),
                            "selection_mode": "auto_with_baseline",
                            "default_routing": {
                                "complex_plan": {"model": "claude-opus-5-5"},
                                "complex_impl": {"model": "claude-sonnet-5-5"},
                            },
                        }
                    },
                }),
                encoding="utf-8",
            )
            (run_dir / "meta.json").write_text(
                json.dumps({
                    "workspace": {
                        "root_path": str(root),
                        "repos": [{
                            "name": "app",
                            "original_path": str(ws),
                            "readonly_deps": ["shared-lib"],
                        }],
                    }
                }),
                encoding="utf-8",
            )
            prompt_p = root / "prompt.txt"
            prompt_p.write_text("do work", encoding="utf-8")

            # 1. Dry-run verifies baseline tier routing + runtime override
            res_dry = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "dispatch_officer.py"),
                    "--config", str(cfg_path),
                    "--role", "tech_officer",
                    "--tag", "t1",
                    "--tier", "complex_plan",
                    "--workspace", str(ws),
                    "--run-dir", str(run_dir),
                    "--prompt-file", str(prompt_p),
                    "--dry-run",
                ],
                text=True, capture_output=True, check=True,
            )
            dry_obj = json.loads(res_dry.stdout.strip().splitlines()[-1])
            self.assertEqual(dry_obj["model_applied"], "claude-opus-5-5")
            self.assertEqual(dry_obj["routing_source"], "baseline_routing(complex_plan)")

            # 2. Live execution catches BOTH out_of_scope_write AND readonly_dep_mutated
            (ws / "other.py").write_text("existing user edit")
            (dep / "src" / "main.py").write_text("existing dependency edit")
            res_run = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "dispatch_officer.py"),
                    "--config", str(cfg_path),
                    "--role", "tech_officer",
                    "--tag", "t2",
                    "--tier", "complex_impl",
                    "--model", "claude-opus-5-5",
                    "--escalation-reason", "rework_2_same_root_cause",
                    "--allowed-paths", "src/**",
                    "--workspace", str(ws),
                    "--run-dir", str(run_dir),
                    "--prompt-file", str(prompt_p),
                ],
                text=True, capture_output=True, check=False,
            )
            fin_obj = json.loads(res_run.stdout.strip().splitlines()[-1])
            self.assertNotEqual(res_run.returncode, 0)
            self.assertEqual(fin_obj["exit_code"], res_run.returncode)
            self.assertEqual(fin_obj["process_exit_code"], 0)
            self.assertEqual(fin_obj["audit_status"], "failed")
            status = json.loads((run_dir / "_tmp/t2.status.json").read_text())
            self.assertEqual(status["state"], "failed")
            self.assertEqual(status["violations"], fin_obj["violations"])
            vtypes = {v["type"] for v in fin_obj["violations"]}
            self.assertEqual(vtypes, {"out_of_scope_write", "readonly_dep_mutated"})
            self.assertTrue(Path(fin_obj["last_message_file"]).is_file())


class WatcherAndInstallTests(unittest.TestCase):
    def test_watcher_handles_agy_and_loop_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            tmp_dir = run_dir / "_tmp"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            (tmp_dir / "w1.status.json").write_text(
                json.dumps({
                    "tag": "w1",
                    "role": "design_officer",
                    "scope": "default",
                    "pid": os.getpid(),
                    "state": "running",
                    "started_epoch": 1000.0,
                    "step_count": 46,
                    "repeat_cmd_streak": 3,
                    "last_action": "Bash: flutter test",
                }),
                encoding="utf-8",
            )
            (tmp_dir / "w1.jsonl").write_text(
                json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "/repo/a.py"}}]}}) + "\n"
                + json.dumps({"event": "step_update", "step_update": {"text_delta": "[MILESTONE] Stage 1.5: Tokens 锁定\n"}}) + "\n",
                encoding="utf-8",
            )
            res = watch_milestone.watch_run_dir(
                run_dir=run_dir,
                timeout_seconds=10,
                prefix="[MILESTONE]",
                poll_interval=0.2,
                coalesce_seconds=0.1,
                startup_grace_seconds=0.5,
            )
            ttypes = {t["type"] for t in res["triggers"]}
            self.assertIn("milestone", ttypes)
            self.assertIn("loop_warning", ttypes)
            self.assertIn("bloat_warning", ttypes)
            # Fine-grained auto_node transitions stay suppressed by default
            self.assertNotIn("auto_node", ttypes)

    def test_install_upgrade_keep_existing_and_presets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "installed-skill"
            (target / "config").mkdir(parents=True, exist_ok=True)
            old_roles = {
                "schema_version": "0.3.0",
                "roles": {
                    "requirement_officer": {
                        "binding_type": "prompt_role",
                        "doc_output_skill": "/Users/hello/.agents/skills/product-requirement-output/SKILL.md",
                    },
                    "tech_officer": {"binding_type": "cli_tool", "cli_preset": "claude"},
                    "qa_officer": {
                        "binding_type": "cli_tool",
                        "cli_preset": "codex",
                        "default_profile": "qa_cli",
                        "device_qa_skill": "/Users/hello/.agents/skills/mobile-device-qa/SKILL.md",
                    },
                },
            }
            (target / "config" / "roles.json").write_text(json.dumps(old_roles), encoding="utf-8")

            # Upgrade keeping existing 3 roles while adding design_officer & review_officer
            rc = install.main([
                "--target", str(target),
                "--non-interactive",
                "--force",
                "--upgrade-keep-existing",
                "--design-type", "cli_tool",
                "--design-cli", "agy",
                "--review-type", "cli_tool",
                "--review-cli", "claude",
            ])
            self.assertEqual(rc, 0)
            migrated = json.loads((target / "config" / "roles.json").read_text(encoding="utf-8"))
            self.assertEqual(migrated["schema_version"], "1.0.0")
            self.assertEqual(
                set(migrated["roles"].keys()),
                {"requirement_officer", "design_officer", "tech_officer", "review_officer", "qa_officer"},
            )
            self.assertEqual(
                migrated["roles"]["requirement_officer"]["doc_output_skill"],
                "/Users/hello/.agents/skills/product-requirement-output/SKILL.md",
            )
            self.assertEqual(migrated["roles"]["qa_officer"]["default_profile"], "qa_cli")
            self.assertTrue(migrated["roles"]["review_officer"]["readonly"])
            self.assertTrue(migrated["roles"]["tech_officer"]["slim_bare_mode"])
            self.assertEqual(migrated["roles"]["design_officer"]["provider"], "agy")
            # Ensure cost-conscious baseline routing avoids expensive flagship models by default
            self.assertNotIn("carbon", migrated["roles"]["design_officer"]["default_routing"]["standard"]["model"])
            self.assertNotIn("astra", migrated["roles"]["qa_officer"]["default_routing"]["standard"]["model"])
            self.assertNotIn("opus", migrated["roles"]["review_officer"]["default_routing"]["complex_plan"]["model"])

    def test_agy_extract_activity_ignores_streaming_active_chunks(self) -> None:
        adapter = AgyAdapter()
        active_chunk = json.dumps({
            "event": "step_update",
            "step_update": {"step_type": "planner_response", "state": "ACTIVE", "text_delta": "hello"},
        })
        done_step = json.dumps({
            "event": "step_update",
            "step_update": {"step_type": "view_file", "state": "DONE"},
        })
        user_step = json.dumps({
            "event": "step_update",
            "step_update": {"step_type": "user_input", "state": "DONE"},
        })
        _, action, _ = adapter.extract_activity(active_chunk)
        self.assertIsNone(action)
        _, action, _ = adapter.extract_activity(done_step)
        self.assertEqual(action, "agy:view_file")
        _, action, _ = adapter.extract_activity(user_step)
        self.assertIsNone(action)

    def test_claude_max_turns_and_partial_usage_recovery(self) -> None:
        adapter = ClaudeAdapter()
        with mock.patch("adapters.claude._has_api_token", return_value=(True, "env:ANTHROPIC_AUTH_TOKEN")), \
             mock.patch("adapters.claude._load_claude_settings", return_value=(Path("/tmp/fake-settings.json"), {"env": {"ANTHROPIC_AUTH_TOKEN": "x"}})):
            cmd, _ = adapter.build_command(
                prompt_text="hi",
                workspace="/tmp/ws",
                run_dir="/tmp/run",
                role_cfg={"slim_bare_mode": True},
                model="claude-sonnet-5-5",
                effort="medium",
                readonly=False,
                extra_config={"max_turns": 60},
            )
            idx = cmd.index("--max-turns")
            self.assertEqual(cmd[idx + 1], "60")

        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "partial.jsonl"
            events = [
                {"type": "system", "subtype": "init", "session_id": "sess-99", "model": "claude-sonnet-5-5"},
                {
                    "type": "assistant",
                    "message": {
                        "id": "msg_1",
                        "content": [{"type": "text", "text": "step 1"}],
                        "usage": {"input_tokens": 100, "cache_creation_input_tokens": 200, "cache_read_input_tokens": 300, "output_tokens": 50},
                    },
                },
                # Duplicate message.id should deduplicate instead of double counting
                {
                    "type": "assistant",
                    "message": {
                        "id": "msg_1",
                        "content": [{"type": "text", "text": "step 1"}],
                        "usage": {"input_tokens": 100, "cache_creation_input_tokens": 200, "cache_read_input_tokens": 300, "output_tokens": 50},
                    },
                },
                {
                    "type": "assistant",
                    "message": {
                        "id": "msg_2",
                        "content": [{"type": "text", "text": "step 2"}],
                        "usage": {"input_tokens": 150, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 500, "output_tokens": 80},
                    },
                },
            ]
            log.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
            sess_id, _, _, usage = adapter.summarize_log(log)
            self.assertEqual(sess_id, "sess-99")
            self.assertIsNotNone(usage)
            assert usage is not None
            self.assertTrue(usage["usage_partial"])
            self.assertEqual(usage["input_tokens"], 250)
            self.assertEqual(usage["cache_creation_tokens"], 200)
            self.assertEqual(usage["cache_read_tokens"], 800)
            self.assertEqual(usage["output_tokens"], 130)

    def test_watch_milestone_log_bloat_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            tmp_dir = run_dir / "_tmp"
            tmp_dir.mkdir(parents=True)
            log_file = tmp_dir / "t1.jsonl"
            # Write > 2 KB to trigger a low 1 KB threshold
            log_file.write_text(("x" * 2048) + "\n", encoding="utf-8")
            (tmp_dir / "t1.status.json").write_text(json.dumps({
                "tag": "t1",
                "dispatch_id": "d-logbloat",
                "role": "tech_officer",
                "scope": "default",
                "provider": "claude",
                "state": "running",
                "pid": os.getpid(),
                "started_epoch": 1000.0,
                "step_count": 5,
                "last_action": "Bash: flutter test",
            }), encoding="utf-8")
            res = watch_milestone.watch_run_dir(
                run_dir=run_dir,
                timeout_seconds=2.0,
                prefix="[MILESTONE]",
                poll_interval=0.2,
                coalesce_seconds=0.1,
                startup_grace_seconds=0.2,
                log_warn_bytes=1024,
            )
            ttypes = {t["type"] for t in res["triggers"]}
            self.assertIn("log_bloat_warning", ttypes)

    def test_preflight_gate_detects_slop_and_new_tooling_scripts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
            (repo / "app.dart").write_text("void main() {}\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

            # Introduce TODO, magic delay, and a 7-line defensive comment block
            (repo / "app.dart").write_text(
                "void main() async {\n"
                "  // line 1\n"
                "  // line 2\n"
                "  // line 3\n"
                "  // line 4\n"
                "  // line 5\n"
                "  // line 6\n"
                "  // TODO: fix later\n"
                "  await Future.delayed(Duration(milliseconds: 500));\n"
                "}\n",
                encoding="utf-8",
            )
            # Add an untracked tooling script that needs Gate 4 approval
            (repo / "mock_server.py").write_text("print('mock')\n", encoding="utf-8")

            report = preflight_gate.run_preflight(repo, max_files_warn=1, run_checks=False)
            self.assertFalse(report["passed"])
            rules = {f["type"] for f in report["slop_findings"]}
            self.assertIn("todo_marker", rules)
            self.assertIn("magic_delay", rules)
            self.assertIn("long_comment_block", rules)
            self.assertIn("mock_server.py", report["new_tooling_files_need_approval"])
            self.assertIsNotNone(report["narrow_task_warning"])

    def test_dispatch_allows_non_git_workspace_for_design_officer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "non-git-design-dir"
            ws.mkdir()
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            prompt_file = run_dir / "p.txt"
            prompt_file.write_text("design preview", encoding="utf-8")

            cfg_file = Path(tmp) / "roles.json"
            cfg_file.write_text(json.dumps({
                "schema_version": "1.0.0",
                "roles": {
                    "design_officer": {
                        "binding_type": "cli_tool",
                        "provider": "custom",
                        "capabilities": ["ui_prototype", "design_qa"],
                        "readonly": False,
                        "invocation_template": ["python3", "-c", "print('ok')"],
                        "default_routing": {"standard": {"model": "mock-model", "effort": "medium"}},
                    }
                },
            }), encoding="utf-8")

            # Should not fail with rc=2 (non-git workspace AuditError)
            rc = dispatch_officer.main([
                "--config", str(cfg_file),
                "--role", "design_officer",
                "--tag", "design-test",
                "--scope", "ui",
                "--tier", "standard",
                "--workspace", str(ws),
                "--run-dir", str(run_dir),
                "--prompt-file", str(prompt_file),
            ])
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
