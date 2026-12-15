"""Unit tests for workspace_audit.py CLI (snapshot / verify for Orca visible workers)."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import workspace_audit


class WorkspaceAuditCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "app"
        self.snap = self.root / "snaps" / "baseline.json"
        self.repo.mkdir()
        self._git("init", "-q")
        (self.repo / "lib").mkdir()
        (self.repo / "lib" / "a.txt").write_text("base\n", encoding="utf-8")
        self._git("add", "lib/a.txt")
        self._git(
            "-c", "user.name=tester",
            "-c", "user.email=tester@example.invalid",
            "-c", "commit.gpgsign=false",
            "commit", "-q", "-m", "init",
        )

    def _git(self, *args: str) -> str:
        res = subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
        )
        return res.stdout.strip()

    def _run_cli(self, *args: str):
        res = subprocess.run(
            [sys.executable, "-B", workspace_audit.__file__, *args],
            capture_output=True,
            text=True,
        )
        return res.returncode, json.loads(res.stdout)

    def test_readonly_verify_passes_when_clean_and_blocks_writes_or_commits(self):
        rc, snap_out = self._run_cli("snapshot", "--repo", str(self.repo), "--out", str(self.snap))
        self.assertEqual(rc, 0)
        self.assertTrue(snap_out["is_git"])

        # Clean readonly check passes.
        rc, ok_out = self._run_cli("verify", "--repo", str(self.repo), "--baseline", str(self.snap), "--readonly")
        self.assertEqual(rc, 0)
        self.assertEqual(ok_out["audit_status"], "passed")

        # File write fails readonly check.
        (self.repo / "lib" / "a.txt").write_text("mutated\n", encoding="utf-8")
        rc, fail_out = self._run_cli("verify", "--repo", str(self.repo), "--baseline", str(self.snap), "--readonly")
        self.assertEqual(rc, 2)
        self.assertEqual(fail_out["audit_status"], "failed")
        self.assertEqual(fail_out["changed_files"], ["lib/a.txt"])
        self.assertTrue(any(v.startswith("readonly_violation:") for v in fail_out["violations"]))

        # Sneaky commit leaves clean worktree, still caught via git_state_mutated!
        self._git("add", "lib/a.txt")
        self._git(
            "-c", "user.name=tester",
            "-c", "user.email=tester@example.invalid",
            "-c", "commit.gpgsign=false",
            "commit", "-q", "-m", "sneaky",
        )
        rc, commit_out = self._run_cli("verify", "--repo", str(self.repo), "--baseline", str(self.snap), "--readonly")
        self.assertEqual(rc, 2)
        self.assertIn("<git:HEAD>", commit_out["git_state_changes"])
        self.assertTrue(any(v.startswith("git_state_mutated:") for v in commit_out["violations"]))

    def test_allowed_paths_supports_directory_prefix_and_blocks_out_of_scope(self):
        rc, _ = self._run_cli("snapshot", "--repo", str(self.repo), "--out", str(self.snap))
        self.assertEqual(rc, 0)

        (self.repo / "lib" / "b.txt").write_text("ok\n", encoding="utf-8")
        rc, ok_out = self._run_cli(
            "verify", "--repo", str(self.repo), "--baseline", str(self.snap),
            "--allowed-paths", "lib/",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(ok_out["audit_status"], "passed")

        (self.repo / "other.txt").write_text("oops\n", encoding="utf-8")
        rc, bad_out = self._run_cli(
            "verify", "--repo", str(self.repo), "--baseline", str(self.snap),
            "--allowed-paths", "lib/",
        )
        self.assertEqual(rc, 2)
        self.assertEqual(bad_out["out_of_scope_files"], ["other.txt"])
        self.assertTrue(any(v.startswith("out_of_scope_write:") for v in bad_out["violations"]))

    def test_batch_repos_snapshot_and_scoped_verify(self):
        repo2 = self.root / "backend"
        repo2.mkdir()
        subprocess.run(["git", "-C", str(repo2), "init", "-q"], check=True)
        (repo2 / "api").mkdir()
        (repo2 / "api" / "v1.py").write_text("ok = True\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo2), "add", "api/v1.py"], check=True)
        subprocess.run(
            [
                "git", "-C", str(repo2),
                "-c", "user.name=tester", "-c", "user.email=tester@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init",
            ],
            check=True,
        )

        bundle = self.root / "snaps" / "bundle.json"
        rc, snap_out = self._run_cli(
            "snapshot", "--repos", f"{self.repo},{repo2}", "--out", str(bundle)
        )
        self.assertEqual(rc, 0)
        self.assertEqual(snap_out["event"], "snapshot_saved_batch")
        self.assertEqual(snap_out["repo_count"], 2)

        # Readonly batch check passes when both repos clean.
        rc, ok_ro = self._run_cli("verify", "--baseline", str(bundle), "--readonly")
        self.assertEqual(rc, 0)
        self.assertEqual(ok_ro["event"], "audit_verified_batch")
        self.assertEqual(ok_ro["passed_count"], 2)
        self.assertEqual(ok_ro["failed_count"], 0)

        # Scoped allowed_paths lets backend edit api/ while keeping app strictly readonly.
        (repo2 / "api" / "v1.py").write_text("ok = 2\n", encoding="utf-8")
        rc, ok_scoped = self._run_cli(
            "verify", "--baseline", str(bundle), "--allowed-paths", "backend:api/"
        )
        self.assertEqual(rc, 0)
        self.assertEqual(ok_scoped["audit_status"], "passed")

        # Touching unmentioned repo (app) fails because scoped rules treat other repos as readonly.
        (self.repo / "lib" / "a.txt").write_text("intrusion\n", encoding="utf-8")
        rc, bad_scoped = self._run_cli(
            "verify", "--baseline", str(bundle), "--allowed-paths", "backend:api/"
        )
        self.assertEqual(rc, 2)
        self.assertEqual(bad_scoped["failed_count"], 1)
        app_res = next(r for r in bad_scoped["results"] if r["name"] == "app")
        self.assertTrue(app_res["readonly"])
        self.assertTrue(any(v.startswith("readonly_violation:") for v in app_res["violations"]))

        # Single-repo verify can also read a multi-repo bundle baseline.
        rc, single_ok = self._run_cli(
            "verify", "--repo", str(repo2), "--baseline", str(bundle), "--allowed-paths", "api/"
        )
        self.assertEqual(rc, 0)
        self.assertEqual(single_ok["audit_status"], "passed")


if __name__ == "__main__":
    unittest.main()
