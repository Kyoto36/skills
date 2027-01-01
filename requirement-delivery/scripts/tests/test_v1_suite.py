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

    def test_agy_filters_invalid_retired_models(self) -> None:
        from adapters.agy import _parse_agy_models

        fake_out = "\n".join([
            "Fetching available models...",
            "gemini-4-neon-medium\tGemini 4 Neon (Medium)",
            "gemini-pro-orchestrator-neon\tOrchestrator (Neon)",
            "gemini-pro-orchestrator-argon\tOrchestrator (Argon)",
        ])
        with mock.patch("adapters.agy.run_probe_cmd", return_value=(0, fake_out, "")):
            models = _parse_agy_models("/usr/local/bin/agy")
        ids = [m["id"] for m in models]
        self.assertIn("gemini-4-neon-medium", ids)
        self.assertIn("gemini-pro-orchestrator-neon", ids)
        self.assertNotIn("gemini-pro-orchestrator-argon", ids)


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

    def test_preflight_gate_allows_doc_comments_and_supports_batch_repos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_ok = Path(tmp) / "repo_ok"
            repo_bad = Path(tmp) / "repo_bad"
            for r in (repo_ok, repo_bad):
                r.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=r, check=True)
                subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=r, check=True)
                subprocess.run(["git", "config", "user.name", "T"], cwd=r, check=True)
                (r / "init.txt").write_text("base\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=r, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=r, check=True)

            # 9-line KDoc + 7-line Dartdoc must NOT false-positive as defensive slop
            (repo_ok / "Normalizer.kt").write_text(
                "/**\n"
                " * Line 1\n"
                " * Line 2\n"
                " * Line 3\n"
                " * Line 4\n"
                " * Line 5\n"
                " * Line 6\n"
                " * Line 7\n"
                " */\n"
                "fun normalize() {}\n",
                encoding="utf-8",
            )
            (repo_ok / "widget.dart").write_text(
                "/// Doc 1\n"
                "/// Doc 2\n"
                "/// Doc 3\n"
                "/// Doc 4\n"
                "/// Doc 5\n"
                "/// Doc 6\n"
                "/// Doc 7\n"
                "class Demo {}\n",
                encoding="utf-8",
            )
            ok_report = preflight_gate.run_preflight(repo_ok, run_checks=False)
            self.assertTrue(ok_report["passed"], ok_report)
            self.assertEqual(ok_report["slop_findings_count"], 0)

            # Plain /* ... */ block >= 6 lines and TODO inside KDoc must still be flagged
            (repo_bad / "Slop.kt").write_text(
                "/*\n"
                " * defensive 1\n"
                " * defensive 2\n"
                " * defensive 3\n"
                " * defensive 4\n"
                " * defensive 5\n"
                " */\n"
                "/**\n"
                " * TODO: remove hack\n"
                " */\n"
                "fun bad() {}\n",
                encoding="utf-8",
            )
            batch = preflight_gate.run_preflight_batch([repo_ok, repo_bad], run_checks=False)
            self.assertEqual(batch["event"], "preflight_gate_batch")
            self.assertEqual(batch["repo_count"], 2)
            self.assertFalse(batch["passed"])
            self.assertEqual(len(batch["failed_repos"]), 1)
            bad_types = {f["type"] for f in batch["results"][1]["slop_findings"]}
            self.assertIn("long_comment_block", bad_types)
            self.assertIn("todo_marker", bad_types)

            # CLI exit code checks
            rc_ok = preflight_gate.main(["--repos", str(repo_ok)])
            self.assertEqual(rc_ok, 0)
            rc_fail = preflight_gate.main(["--repos", f"{repo_ok},{repo_bad}"])
            self.assertEqual(rc_fail, 1)

    def test_preflight_gate_language_aware_hash_comments(self) -> None:
        """Swift `#expect`/directives, Rust attributes, and Markdown headings must not trigger hash-comment false positives."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
            (repo / "init.txt").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

            (repo / "AnalyticsTests.swift").write_text(
                "import Testing\n"
                "@Test func verifyEvents() {\n"
                "    #expect(a == 1)\n"
                "    #expect(b == 2)\n"
                "    #expect(c == 3)\n"
                "    #expect(d == 4)\n"
                "    #expect(e == 5)\n"
                "    #expect(f == 6)\n"
                "    #expect(g == 7)\n"
                "}\n",
                encoding="utf-8",
            )
            (repo / "lib.rs").write_text(
                "#[cfg(test)]\n"
                "#[allow(dead_code)]\n"
                "#[allow(unused_imports)]\n"
                "#[allow(clippy::all)]\n"
                "#[derive(Debug)]\n"
                "#[derive(Clone)]\n"
                "struct S;\n",
                encoding="utf-8",
            )
            (repo / "NOTES.md").write_text(
                "# H1\n## H2\n### H3\n## H4\n### H5\n## H6\n",
                encoding="utf-8",
            )
            ok_res = preflight_gate.run_preflight(repo, run_checks=False)
            self.assertTrue(ok_res["passed"], ok_res)
            self.assertEqual(ok_res["slop_findings_count"], 0)

            # Python `#` slop comment block and Swift `//` slop comment block must still be caught
            (repo / "slop.py").write_text(
                "# slop 1\n# slop 2\n# slop 3\n# slop 4\n# slop 5\n# slop 6\nx = 1\n",
                encoding="utf-8",
            )
            (repo / "Slop.swift").write_text(
                "// slop 1\n// slop 2\n// slop 3\n// slop 4\n// slop 5\n// slop 6\nlet x = 1\n",
                encoding="utf-8",
            )
            bad_res = preflight_gate.run_preflight(repo, run_checks=False)
            self.assertFalse(bad_res["passed"])
            flagged_files = {f["file"] for f in bad_res["slop_findings"] if f["type"] == "long_comment_block"}
            self.assertEqual(flagged_files, {"slop.py", "Slop.swift"})

    def test_preflight_gate_detects_server_and_device_verification_gates(self) -> None:
        # 纯文档与纯单测不触发运行期部署/真机门禁
        self.assertEqual(
            preflight_gate._detect_verification_gates(["README.md", "goServer/handler_test.go", "docs/spec.md"]),
            [],
        )
        # 服务端源码或部署配置触发 server_deploy_decision_required
        self.assertEqual(
            preflight_gate._detect_verification_gates(["goServer/service/receipt.go", "docker-compose.yml"]),
            ["server_deploy_decision_required"],
        )
        # 移动端源码触发 device_qa_required，混合改动同时触发双门禁
        self.assertEqual(
            preflight_gate._detect_verification_gates([
                "goServer/api/ledger.go",
                "lifeFlowAndroid/src/main/MainScreen.kt",
            ]),
            ["device_qa_required", "server_deploy_decision_required"],
        )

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

    def test_bash_cmd_key_hashes_full_command_to_prevent_prefix_false_loops(self) -> None:
        """Different commands sharing an 80+ char prefix must not trigger loop_warning."""
        claude = ClaudeAdapter()
        long_dir = "/Users/hello/Library/Application Support/orca/agy-sessions/201c2ff5ef293772c9f2684ce520ee1f/run"
        c1 = json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": f'cd "{long_dir}" && ls -la'}}]}})
        c2 = json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": f'cd "{long_dir}" && cat meta.json'}}]}})
        c1_dup = json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": f'cd "{long_dir}"   &&   ls -la'}}]}})
        _, _, k1 = claude.extract_activity(c1)
        _, _, k2 = claude.extract_activity(c2)
        _, _, k1_dup = claude.extract_activity(c1_dup)
        self.assertIsNotNone(k1)
        self.assertNotEqual(k1, k2)
        self.assertEqual(k1, k1_dup)

        # Multi-line heredoc scripts sharing the exact same first line must also stay distinct
        h1 = json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": ".venv/bin/python - <<'EOF'\nprint(1)\nEOF"}}]}})
        h2 = json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": ".venv/bin/python - <<'EOF'\nprint(2)\nEOF"}}]}})
        _, _, kh1 = claude.extract_activity(h1)
        _, _, kh2 = claude.extract_activity(h2)
        self.assertNotEqual(kh1, kh2)

        # Same guarantee for Codex command_execution
        codex = CodexAdapter()
        x1 = json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "python3 - <<'EOF'\nprint(1)\nEOF"}})
        x2 = json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "python3 - <<'EOF'\nprint(2)\nEOF"}})
        _, _, kx1 = codex.extract_activity(x1)
        _, _, kx2 = codex.extract_activity(x2)
        self.assertIsNotNone(kx1)
        self.assertNotEqual(kx1, kx2)

    def test_watcher_filters_transient_api_retry_and_scales_bloat_threshold(self) -> None:
        # 1. Transient Claude api_retry attempt 1-2 ignored; attempt >= 3 escalates
        r1 = json.dumps({"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 9, "retry_delay_ms": 500})
        r2 = json.dumps({"type": "system", "subtype": "api_retry", "attempt": 2, "max_retries": 9, "retry_delay_ms": 1000})
        r3 = json.dumps({"type": "system", "subtype": "api_retry", "attempt": 3, "max_retries": 9, "retry_delay_ms": 2000})
        self.assertFalse(watch_milestone._is_actionable_retry_line(r1))
        self.assertFalse(watch_milestone._is_actionable_retry_line(r2))
        self.assertTrue(watch_milestone._is_actionable_retry_line(r3))
        self.assertTrue(watch_milestone._is_actionable_retry_line("HTTP 503 overloaded_error"))
        self.assertFalse(dispatch_officer._is_actionable_retry_line(r1))
        self.assertTrue(dispatch_officer._is_actionable_retry_line(r3))

        # 2. Dynamic step_warn scales with officer max_steps (75%, min 45)
        self.assertEqual(watch_milestone._effective_step_warn_threshold(None, 100), 75)
        self.assertEqual(watch_milestone._effective_step_warn_threshold(None, 80), 60)
        self.assertEqual(watch_milestone._effective_step_warn_threshold(None, 20), 45)
        self.assertEqual(watch_milestone._effective_step_warn_threshold(None, None), 45)
        self.assertEqual(watch_milestone._effective_step_warn_threshold(50, 100), 50)

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            tmp_dir = run_dir / "_tmp"
            tmp_dir.mkdir(parents=True)
            (tmp_dir / "t1.jsonl").write_text(r1 + "\n" + r2 + "\n", encoding="utf-8")
            (tmp_dir / "t1.status.json").write_text(json.dumps({
                "tag": "t1", "dispatch_id": "d-scale", "role": "tech_officer",
                "scope": "backend", "state": "running", "pid": os.getpid(),
                "started_epoch": 1000.0, "step_count": 50, "max_steps": 100,
                "last_action": "Edit: a.py",
            }), encoding="utf-8")
            # At step 50/100 with only attempt 1-2 retries, neither bloat_warning nor retry_warning should fire
            res = watch_milestone.watch_run_dir(
                run_dir=run_dir, timeout_seconds=1, prefix="[MILESTONE]",
                poll_interval=0.1, coalesce_seconds=0.05, startup_grace_seconds=0.1,
            )
            self.assertEqual(res["event"], "stall_check")
            self.assertEqual(res["triggers"], [])

            # Advance to step 75 + attempt 3 retry -> both should fire
            with (tmp_dir / "t1.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(r3 + "\n")
            (tmp_dir / "t1.status.json").write_text(json.dumps({
                "tag": "t1", "dispatch_id": "d-scale", "role": "tech_officer",
                "scope": "backend", "state": "running", "pid": os.getpid(),
                "started_epoch": 1000.0, "step_count": 75, "max_steps": 100,
                "last_action": "Edit: b.py",
            }), encoding="utf-8")
            res2 = watch_milestone.watch_run_dir(
                run_dir=run_dir, timeout_seconds=2, prefix="[MILESTONE]",
                poll_interval=0.1, coalesce_seconds=0.05, startup_grace_seconds=0.1,
            )
            ttypes = {t["type"] for t in res2["triggers"]}
            self.assertIn("bloat_warning", ttypes)
            self.assertIn("retry_warning", ttypes)

    def test_claude_buffered_hard_step_cap_and_resume_friendly_fresh_flag(self) -> None:
        self.assertEqual(dispatch_officer._effective_hard_step_cap("claude", 80), 100)
        self.assertEqual(dispatch_officer._effective_hard_step_cap("claude", 100), 125)
        self.assertEqual(dispatch_officer._effective_hard_step_cap("codex", 80), 80)
        self.assertEqual(dispatch_officer._effective_hard_step_cap("claude", 0), 0)

        # Verify stopped_by_step_cap alone (with low cache) does not force recommend_fresh_session
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "app"
            ws.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=ws, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=ws, check=True)
            (ws / "a.txt").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=ws, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=ws, check=True)

            run_dir = root / "run"
            (run_dir / "_tmp").mkdir(parents=True, exist_ok=True)
            prompt_p = root / "p.txt"
            prompt_p.write_text("work", encoding="utf-8")

            class _StepAdapter(CustomAdapter):
                provider = "custom"

                def extract_activity(self, raw_line: str):
                    if raw_line.strip().startswith("STEP"):
                        return [], raw_line.strip(), None
                    return [], None, None

                def summarize_log(self, log_path: Path):
                    return "sess-cap", None, "partial", {"cache_read_tokens": 500_000}

            ns = mock.Mock(
                role="tech_officer", tag="cap-test", scope="backend", task_id=None,
                cycle_kind="heavy", tier="standard", reason_code=None, escalation_reason=None,
                workspace=ws, run_dir=run_dir, prompt_file=prompt_p, resume=None,
                allowed_paths=[], cache_read_threshold=None, max_steps=2, final_file=None,
            )
            dispatch_rec = {
                "dispatch_id": "d-cap-test", "cwd": str(ws), "extra_writable_roots": [],
                "cycle_kind": "heavy", "role": "tech_officer", "tag": "cap-test",
                "scope": "backend", "task_id": None, "tier": "standard",
                "reason_code": None, "escalation_reason": None, "preset": "custom",
                "model_applied": "mock-m", "effort": "medium", "routing_source": "test",
                "resume": None, "profile_applied": None, "sandbox": "custom",
                "readonly": False, "repo_readonly": False, "ro_view_path": None,
                "shard_branch": None,
            }
            meta = {"preset": "custom", "readonly": False, "repo_readonly": False, "model_applied": "mock-m"}
            argv_cmd = [
                sys.executable, "-u", "-c",
                "import time\nfor i in range(6):\n print(f'STEP {i}', flush=True)\n time.sleep(0.3)\n",
            ]
            rc = dispatch_officer._execute(ns, dispatch_rec, meta, _StepAdapter(), argv_cmd, [], 1000.0)
            self.assertEqual(rc, 125)
            status = json.loads((run_dir / "_tmp" / "cap-test.status.json").read_text(encoding="utf-8"))
            self.assertTrue(status["stopped_by_step_cap"])
            self.assertEqual(status["max_steps"], 2)
            self.assertFalse(status["recommend_fresh_session"])

    def test_codex_auth_jwt_expiry_detection(self) -> None:
        import base64
        from adapters.codex import _inspect_codex_auth_file

        def _fake_jwt(exp: int) -> str:
            hdr = base64.urlsafe_b64encode(b'{"alg":"RS256"}').decode().rstrip("=")
            body = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
            return f"{hdr}.{body}.sig"

        with tempfile.TemporaryDirectory() as tmp:
            auth_p = Path(tmp) / "auth.json"
            # Expired access_token -> not ready
            auth_p.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {"access_token": _fake_jwt(1000)}}), encoding="utf-8")
            ok, msg = _inspect_codex_auth_file(auth_p, now_epoch=2000)
            self.assertFalse(ok)
            self.assertIn("expired", msg or "")

            # Valid access_token even if id_token is expired -> ready
            auth_p.write_text(json.dumps({
                "auth_mode": "chatgpt",
                "tokens": {"access_token": _fake_jwt(10000), "id_token": _fake_jwt(1000)},
            }), encoding="utf-8")
            ok, msg = _inspect_codex_auth_file(auth_p, now_epoch=2000)
            self.assertTrue(ok)
            self.assertIsNone(msg)

            # Expiring soon (<30m) -> ready with warning
            auth_p.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {"access_token": _fake_jwt(2600)}}), encoding="utf-8")
            ok, msg = _inspect_codex_auth_file(auth_p, now_epoch=2000)
            self.assertTrue(ok)
            self.assertEqual(msg, "access_token_expiring_soon")

    def test_install_tech_officer_routine_coding_uses_medium_effort(self) -> None:
        probe_info = {
            "default_model": "claude-sonnet-5-5",
            "supported_efforts": ["low", "medium", "high"],
            "available_models": [
                {"id": "claude-opus-5-5", "tier": "flagship", "efforts": ["low", "medium", "high"]},
                {"id": "claude-sonnet-5-5", "tier": "balanced", "efforts": ["low", "medium", "high"]},
                {"id": "claude-haiku-5-5", "tier": "fast", "efforts": ["low", "medium", "high"]},
            ],
        }
        _, routing = install._recommend_routing_from_probe("claude", probe_info, role_key="tech_officer", readonly=False)
        self.assertEqual(routing["standard"]["effort"], "medium")
        self.assertEqual(routing["complex_impl"]["effort"], "medium")
        self.assertEqual(routing["complex_plan"]["model"], "claude-opus-5-5")
        self.assertEqual(routing["complex_plan"]["effort"], "high")

    def test_heterogeneous_review_routing_and_per_tier_provider_dispatch(self) -> None:
        codex_probe = {
            "installed": True,
            "ready": True,
            "default_model": "gpt-6.2-sol",
            "supported_efforts": ["low", "medium", "high"],
            "available_models": [
                {"id": "gpt-6.2-sol", "tier": "balanced", "efforts": ["low", "medium", "high"]},
                {"id": "gpt-6.2-astra", "tier": "flagship", "efforts": ["low", "medium", "high"]},
                {"id": "gpt-6-luna", "tier": "fast", "efforts": ["low", "medium", "high"]},
            ],
        }
        claude_probe = {
            "installed": True,
            "ready": True,
            "default_model": "claude-sonnet-5-5",
            "supported_efforts": ["low", "medium", "high"],
            "available_models": [
                {"id": "claude-haiku-5-5", "tier": "fast", "efforts": ["low", "medium", "high"]},
                {"id": "claude-sonnet-5-5", "tier": "balanced", "efforts": ["low", "medium", "high"]},
                {"id": "claude-opus-5-5", "tier": "flagship", "efforts": ["low", "medium", "high"]},
            ],
        }
        # With both codex and claude ready: simple -> claude haiku (low), standard & complex_plan -> codex sol (medium)
        _, routing = install._recommend_routing_from_probe(
            "codex", codex_probe, role_key="review_officer", readonly=True,
            all_providers={"codex": codex_probe, "claude": claude_probe},
        )
        self.assertEqual(routing["simple"], {"provider": "claude", "model": "claude-haiku-5-5", "effort": "low"})
        self.assertEqual(routing["standard"], {"model": "gpt-6.2-sol", "effort": "medium"})
        self.assertEqual(routing["complex_plan"], {"model": "gpt-6.2-sol", "effort": "medium"})

        # Without claude ready: simple falls back to codex fast model (gpt-6-luna low)
        _, routing_codex_only = install._recommend_routing_from_probe(
            "codex", codex_probe, role_key="review_officer", readonly=True,
            all_providers={"codex": codex_probe, "claude": {"installed": False, "ready": False}},
        )
        self.assertEqual(routing_codex_only["simple"], {"model": "gpt-6-luna", "effort": "low"})

        # dispatch_officer resolves per-tier provider cleanly for review_officer
        role_cfg = {
            "binding_type": "cli_tool",
            "provider": "codex",
            "readonly": True,
            "slim_bare_mode": True,
            "selection_mode": "auto_with_baseline",
            "default_routing": routing,
        }
        self.assertEqual(dispatch_officer._resolve_provider(role_cfg, "simple"), "claude")
        self.assertEqual(dispatch_officer._resolve_provider(role_cfg, "standard"), "codex")
        self.assertEqual(dispatch_officer._resolve_provider(role_cfg, "complex_plan"), "codex")
        self.assertEqual(dispatch_officer._resolve_provider(role_cfg, "simple", cli_model="gpt-6.2-sol"), "codex")
        self.assertEqual(dispatch_officer._resolve_provider(role_cfg, "standard", cli_provider="claude"), "claude")

        ns_simple = mock.Mock(
            role="review_officer", tier="simple", provider=None, model=None, effort=None,
            readonly=False, readonly_view_dirs=[], extra_add_dir=[], sandbox=None,
            permission_mode=None, allowed_tools=None, disallowed_tools=None, autocompact="auto",
            profile=None, resume=None, ephemeral=False, max_budget_usd=None, max_steps=None,
            workspace="/tmp/ws", run_dir="/tmp/run", final_file=Path("/tmp/run/final.md"),
        )
        with mock.patch("adapters.claude._has_api_token", return_value=(True, "env:ANTHROPIC_AUTH_TOKEN")), \
             mock.patch("adapters.claude._load_claude_settings", return_value=(None, {})):
            cmd_s, meta_s, _ = dispatch_officer.build_command_for_role(ns_simple, role_cfg, "review")
        self.assertEqual(meta_s["preset"], "claude")
        self.assertEqual(meta_s["model_applied"], "claude-haiku-5-5")
        self.assertIn("--restricted", cmd_s)

        ns_std = mock.Mock(**{**ns_simple.__dict__, "tier": "standard"})
        cmd_std, meta_std, _ = dispatch_officer.build_command_for_role(ns_std, role_cfg, "review")
        self.assertEqual(meta_std["preset"], "codex")
        self.assertEqual(meta_std["model_applied"], "gpt-6.2-sol")
        self.assertEqual(meta_std["effort"], "medium")
        self.assertEqual(meta_std["sandbox"], "read-only")
        self.assertIn("-s", cmd_std)
        self.assertEqual(cmd_std[cmd_std.index("-s") + 1], "read-only")

    def test_dispatch_waits_for_concurrent_prompt_file_and_tail_orders_summary(self) -> None:
        import threading
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            delayed = root / "delayed_prompt.txt"
            missing = root / "never_created.txt"

            def _writer() -> None:
                time.sleep(0.2)
                delayed.write_text("concurrent prompt ready", encoding="utf-8")

            th = threading.Thread(target=_writer, daemon=True)
            th.start()
            self.assertTrue(dispatch_officer._wait_for_prompt_file(delayed, timeout_seconds=2.0))
            th.join(timeout=2.0)
            self.assertFalse(dispatch_officer._wait_for_prompt_file(missing, timeout_seconds=0.15))

            # Verify finished stdout JSON puts concise diagnostics at the tail and collapses newlines in preview
            ws = root / "non-git-dir"
            ws.mkdir()
            run_dir = root / "run"
            run_dir.mkdir()
            cfg = root / "roles.json"
            cfg.write_text(json.dumps({
                "schema_version": "1.0.0",
                "roles": {
                    "design_officer": {
                        "binding_type": "cli_tool",
                        "provider": "custom",
                        "capabilities": ["ui_prototype"],
                        "readonly": False,
                        "invocation_template": ["python3", "-c", "print('line1\\nline2\\nline3')"],
                        "default_routing": {"standard": {"model": "mock-m", "effort": "medium"}},
                    }
                },
            }), encoding="utf-8")
            res = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "dispatch_officer.py"),
                    "--config", str(cfg), "--role", "design_officer", "--tag", "tail-order",
                    "--scope", "ui", "--tier", "standard",
                    "--workspace", str(ws), "--run-dir", str(run_dir),
                    "--prompt-file", str(delayed),
                ],
                text=True, capture_output=True, timeout=15, check=True,
            )
            last_line = res.stdout.strip().splitlines()[-1]
            parsed = json.loads(last_line)
            self.assertEqual(parsed["last_message_preview"], "line1 line2 line3")
            # Tail 260 chars must include tag, state, exit_code, audit_status, violations
            tail = last_line[-260:]
            for token in ('"tag": "tail-order"', '"state": "finished"', '"exit_code": 0', '"audit_status":', '"violations": []'):
                self.assertIn(token, tail)

    def test_allowed_paths_glob_supports_trailing_slash_directories(self) -> None:
        globs = ["lib/features/profile/", "./assets/main/", "docs/00-governance/module_doc_registry.json"]
        self.assertTrue(dispatch_officer._matches_any_glob("lib/features/profile/presentation/home.dart", globs))
        self.assertTrue(dispatch_officer._matches_any_glob("assets/main/logo.png", globs))
        self.assertTrue(dispatch_officer._matches_any_glob("docs/00-governance/module_doc_registry.json", globs))
        self.assertFalse(dispatch_officer._matches_any_glob("lib/features/profile_extra/foo.dart", globs))
        self.assertFalse(dispatch_officer._matches_any_glob("pubspec.lock", globs))

    def test_codex_device_qa_default_max_steps_and_turn_cap_relay(self) -> None:
        self.assertEqual(dispatch_officer._resolve_default_max_steps("codex", "danger-full-access", None, role="qa_officer"), 160)
        self.assertEqual(dispatch_officer._resolve_default_max_steps("codex", "workspace-write", None, role="qa_officer"), 160)
        self.assertEqual(dispatch_officer._resolve_default_max_steps("claude", "bypassPermissions", None, role="tech_officer"), 160)
        self.assertEqual(dispatch_officer._resolve_default_max_steps("claude", "read-only", None, readonly=True, role="review_officer"), 60)
        self.assertEqual(dispatch_officer._resolve_default_max_steps("claude", "bypassPermissions", None, role="review_officer"), 60)
        self.assertEqual(dispatch_officer._resolve_default_max_steps("codex", "danger-full-access", 60, role="qa_officer"), 60)
        self.assertEqual(dispatch_officer._resolve_default_max_steps("claude", "read-only", 0, readonly=True, role="review_officer"), 0)

        # Verify Codex turn_index >= 3 sets recommend_fresh_session=True even below 20M cache
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "app"
            ws.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=ws, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=ws, check=True)
            (ws / "a.txt").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=ws, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=ws, check=True)

            run_dir = root / "run"
            (run_dir / "_tmp").mkdir(parents=True, exist_ok=True)
            prompt_p = root / "p.txt"
            prompt_p.write_text("verify", encoding="utf-8")
            # Seed 2 prior finished turns on thread-codex-1
            hist = run_dir / "dispatch-history.jsonl"
            hist.write_text(
                "\n".join([
                    json.dumps({"event": "finished", "thread_id": "thread-codex-1", "exit_code": 0, "cycle_kind": "light"}),
                    json.dumps({"event": "finished", "thread_id": "thread-codex-1", "exit_code": 0, "cycle_kind": "light"}),
                ]) + "\n",
                encoding="utf-8",
            )

            class _FakeCodex(CodexAdapter):
                def read_result(self, log_path: Path, final_path: Path | None, model: str | None = None):
                    return "thread-codex-1", None, "[VERDICT] PASS", {"cache_read_tokens": 5_000_000}, "completed"

            final_p = run_dir / "_tmp" / "c3.final.md"
            ns = mock.Mock(
                role="qa_officer", tag="qa-r3", scope="harmony", task_id=None,
                cycle_kind="light", tier="complex_plan", reason_code=None, escalation_reason=None,
                workspace=ws, run_dir=run_dir, prompt_file=prompt_p, resume="thread-codex-1",
                allowed_paths=[], cache_read_threshold=None, max_steps=None, final_file=final_p,
            )
            dispatch_rec = {
                "dispatch_id": "d-codex-3", "cwd": str(ws), "extra_writable_roots": [],
                "cycle_kind": "light", "role": "qa_officer", "tag": "qa-r3",
                "scope": "harmony", "task_id": None, "tier": "complex_plan",
                "reason_code": None, "escalation_reason": None, "preset": "codex",
                "model_applied": "gpt-6.2-sol", "effort": "high", "routing_source": "test",
                "resume": "thread-codex-1", "profile_applied": "qa_cli", "sandbox": "danger-full-access",
                "readonly": False, "repo_readonly": False, "ro_view_path": None, "shard_branch": None,
            }
            meta = {"preset": "codex", "sandbox": "danger-full-access", "readonly": False, "repo_readonly": False, "model_applied": "gpt-6.2-sol"}
            rc = dispatch_officer._execute(ns, dispatch_rec, meta, _FakeCodex(), [sys.executable, "-c", "print('ok')"], [], 1000.0)
            self.assertEqual(rc, 0)
            st = json.loads((run_dir / "_tmp" / "qa-r3.status.json").read_text(encoding="utf-8"))
            self.assertEqual(st["max_steps"], 160)
            self.assertEqual(st["turn_index"], 3)
            self.assertTrue(st["recommend_fresh_session"])

    def test_watcher_compacts_completed_officers_and_skips_false_stall_when_active(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            tmp_dir = run_dir / "_tmp"
            tmp_dir.mkdir(parents=True)
            # Pre-seed 3 already-reported historical finished officers in cursor + status files
            cursor = {}
            for idx in range(3):
                did = f"old-done-{idx}"
                (tmp_dir / f"old_{idx}.status.json").write_text(json.dumps({
                    "tag": f"old_{idx}", "dispatch_id": did, "role": "tech_officer",
                    "scope": "harmony", "state": "finished", "exit_code": 0,
                }), encoding="utf-8")
                cursor[f"terminal:{did}"] = {"finished_reported": True}
            (tmp_dir / "watch-cursor.json").write_text(json.dumps(cursor), encoding="utf-8")

            # One active officer with fresh activity (not idle!) + milestone
            now_ep = time.time()
            (tmp_dir / "active_1.status.json").write_text(json.dumps({
                "tag": "active_1", "dispatch_id": "d-active-1", "role": "tech_officer",
                "scope": "harmony", "state": "running", "pid": os.getpid(),
                "started_epoch": now_ep - 20, "last_activity_epoch": now_ep,
                "step_count": 10, "max_steps": 80, "last_action": "Edit: foo.dart",
            }), encoding="utf-8")
            (tmp_dir / "active_1.jsonl").write_text(
                json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "[MILESTONE] Stage 4: coding"}]}}) + "\n",
                encoding="utf-8",
            )

            res = watch_milestone.watch_run_dir(
                run_dir=run_dir, timeout_seconds=5, prefix="[MILESTONE]",
                poll_interval=0.1, coalesce_seconds=0.05, startup_grace_seconds=0.1,
            )
            self.assertEqual(res["completed_officers_count"], 3)
            self.assertEqual([o["tag"] for o in res["officers"]], ["active_1"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
