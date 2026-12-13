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


if __name__ == "__main__":
    unittest.main()
