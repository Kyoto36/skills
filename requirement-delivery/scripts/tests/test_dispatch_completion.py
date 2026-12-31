"""Regression cases for dispatch recovery, final outcomes and write scope."""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dispatch_officer as dispatch
import watch_milestone
from adapters.codex import CodexAdapter
from workspace_audit import changed_paths, snapshot


class CompletionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        self.run_dir = self.root / "run"
        self.repo.mkdir()
        self.run_dir.mkdir()

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)

    def test_dirty_index_and_worktree_are_both_audited(self):
        self.git("init", "-q")
        name = "已有 文件.txt"
        path = self.repo / name
        path.write_text("initial")
        self.git("add", name)
        path.write_text("working change")
        first = snapshot(self.repo)
        path.write_text("index change")
        self.git("add", name)
        path.write_text("working change")
        self.assertEqual(changed_paths(first, snapshot(self.repo)), [name])
        other = self.repo / "outside"
        other.write_text("new")
        before = snapshot(self.repo)
        other.unlink()
        self.assertEqual(changed_paths(before, snapshot(self.repo)), ["outside"])

    def test_shard_retry_preserves_work_and_refuses_foreign_directory(self):
        self.git("init", "-q")
        self.git("-c", "user.name=fixture", "-c", "user.email=qa@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "fixture")
        shard, branch = dispatch._create_shard_worktree(self.repo, self.run_dir, "android")
        self.assertIsNotNone(shard, branch)
        file = shard / "unfinished"
        file.write_text("keep")
        self.assertEqual(dispatch._create_shard_worktree(self.repo, self.run_dir, "android"), (shard, branch))
        self.assertEqual(file.read_text(), "keep")
        other = shard.parent / "other"
        other.mkdir()
        marker = other / "keep"
        marker.touch()
        self.assertIsNone(dispatch._create_shard_worktree(self.repo, self.run_dir, "other")[0])
        self.assertTrue(marker.exists())

    def test_only_explicit_heavy_cycles_in_this_session_count(self):
        p = self.run_dir / "history"
        rows = [dict(event="finished", thread_id="abc", exit_code=0, cycle_kind=kind)
                for kind in ["light", None, "heavy", "light", "heavy", "heavy"]]
        rows.append(dict(rows[-1], thread_id="sibling"))
        rows.append(dict(rows[0], cycle_kind="heavy", exit_code=1))
        p.write_text("\n".join(map(json.dumps, rows)))
        self.assertEqual(dispatch._prior_session_counts(p, "abc"), (7, 3))
        self.assertEqual(dispatch._prior_session_counts(p, None), (0, 0))

    def test_resume_validates_role_scope_workspace_and_saved_roots(self):
        p = self.run_dir / "history"
        saved = dict(event="finished", preset="codex", role="qa", thread_id="thread", scope="android",
                     cwd=str(self.repo), sandbox="workspace-write", extra_writable_roots=[], profile_applied="qa_cli")
        p.write_text(json.dumps(saved))
        def args(**overrides):
            # Mirror argparse, which always supplies tier/model/effort (default None).
            params = dict(resume="thread", role="qa", scope="android", workspace=str(self.repo),
                          sandbox=None, profile=None, extra_add_dir=[],
                          tier=None, model=None, effort=None)
            return argparse.Namespace(**dict(params, **overrides))
        ok = args()
        dispatch._resolve_resume_sandbox(ok, p)
        self.assertEqual((ok.profile, ok.sandbox), ("qa_cli", "workspace-write"))
        for invalid in [args(role="review"), args(scope="ios", sandbox="read-only"), args(workspace=str(self.root))]:
            with self.assertRaises(ValueError):
                dispatch._resolve_resume_sandbox(invalid, p)

        # A resume that omits --tier/--model must inherit the thread's last routing
        # instead of silently falling back to the CLI's own flagship default.
        p.write_text(json.dumps(dict(saved, tier="complex_impl", model_applied="gpt-6.2-sol", effort="high")))
        inherited = args()
        dispatch._resolve_resume_sandbox(inherited, p)
        self.assertEqual((inherited.tier, inherited.model, inherited.effort),
                         ("complex_impl", "gpt-6.2-sol", "high"))
        # An explicit override on this turn still wins over the recorded value.
        overridden = args(model="gpt-6-luna", effort="low")
        dispatch._resolve_resume_sandbox(overridden, p)
        self.assertEqual((overridden.model, overridden.effort), ("gpt-6-luna", "low"))
        # A recorded `default(config.toml)` is not a real model id and must not be reused.
        p.write_text(json.dumps(dict(saved, model_applied="default(config.toml)")))
        vague = args()
        dispatch._resolve_resume_sandbox(vague, p)
        self.assertIsNone(vague.model)

        p.write_text(json.dumps(dict(saved, extra_writable_roots=[str(self.root / "prior")])))
        with self.assertRaises(ValueError):
            dispatch._resolve_resume_sandbox(args(), p)

    def test_failed_or_truncated_turn_never_promotes_commentary(self):
        adapter = CodexAdapter()
        log = self.root / "codex.jsonl"
        output = self.root / "message"
        output.write_text("stale or partial text")
        events = [{"type": "thread.started", "thread_id": "test"},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": "preparing"}}]
        for tail, expected in [([], "incomplete"), ([{"type":"turn.failed"}], "failed")]:
            log.write_text("\n".join(map(json.dumps, events + tail)))
            _, _, final, _, state = adapter.read_result(log, output)
            self.assertEqual(state, expected)
            self.assertIsNone(final)

    def test_watcher_wakes_once_while_sibling_runs_and_waits_for_audit(self):
        tmp = self.run_dir / "_tmp"
        tmp.mkdir()
        for tag, state in [("qa", "failed"), ("other", "auditing")]:
            (tmp / f"{tag}.status.json").write_text(json.dumps({
                "tag": tag, "state": state, "dispatch_id": tag, "dispatcher_pid": os.getpid(),
                "exit_code": 1 if tag == "qa" else 0}))
        def watch():
            return watch_milestone.watch_run_dir(self.run_dir, 5, "[MILESTONE]", 0.01, 0, 0)
        first = watch()
        self.assertEqual(first["running_count"], 1)
        self.assertEqual([t["type"] for t in first["triggers"]], ["officer_failed"])
        (tmp / "other.status.json").write_text(json.dumps({
            "tag":"other", "dispatch_id":"other", "state":"finished", "exit_code":0}))
        self.assertEqual([t["type"] for t in watch()["triggers"]], ["officer_finished"])
        self.assertEqual(watch()["triggers"], [])
        hist = self.run_dir / "dispatch-history.jsonl"
        hist.write_text(json.dumps(dict(event="finished", tag="qa", dispatch_id="previous", audit_status="passed",
                                        exit_code=0))+"\n")
        self.assertEqual([t["dispatch_id"] for t in watch()["triggers"]], ["previous"])

    def test_codex_writable_roots_exclude_readonly_inputs(self):
        dep = self.root / "dep"
        dep.mkdir()
        skill = self.root / "skill"
        skill.mkdir()
        (skill / "SKILL.md").touch()
        cfg = self.root / "roles.json"
        cfg.write_text(json.dumps({"roles": {"qa": {"binding_type": "cli_tool", "provider": "codex",
                                                    "device_qa_skill": str(skill / "SKILL.md")}}}))
        meta = {"workspace":{"repos":[{"original_path":str(self.repo), "readonly_deps":[str(dep)]}]}}
        (self.run_dir / "meta.json").write_text(json.dumps(meta))
        prompt = self.root / "prompt"
        prompt.touch()
        command = [sys.executable, "-B", dispatch.__file__, "--role", "qa", "--tag", "dry", "--config", str(cfg),
                   "--workspace", str(self.repo), "--run-dir", str(self.run_dir), "--prompt-file", str(prompt),
                   "--dry-run"]
        argv = json.loads(subprocess.check_output(command))["argv"]
        self.assertEqual([argv[i+1] for i, v in enumerate(argv) if v=="--add-dir"], [str(self.run_dir)])
        res = subprocess.run([*command, "--extra-add-dir", str(dep)], capture_output=True)
        self.assertNotEqual(res.returncode, 0)

    def test_list_worktree_records_falls_back_when_git_lacks_z_flag(self):
        from unittest import mock

        porcelain = (
            b"worktree /tmp/repo main\nHEAD 1111111\nbranch refs/heads/main\n\n"
            b"worktree /tmp/shards/android\nHEAD 2222222\nbranch refs/heads/rd-shard-android-123\n"
        )
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "-z" in cmd:
                return subprocess.CompletedProcess(cmd, 129, stdout=b"", stderr=b"error: unknown switch `z'\n")
            return subprocess.CompletedProcess(cmd, 0, stdout=porcelain, stderr=b"")

        with mock.patch.object(dispatch.subprocess, "run", side_effect=fake_run):
            records = dispatch._list_worktree_records(self.repo)

        self.assertEqual(len(calls), 2)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["worktree"], "/tmp/repo main")
        self.assertEqual(records[1]["branch"], "refs/heads/rd-shard-android-123")
