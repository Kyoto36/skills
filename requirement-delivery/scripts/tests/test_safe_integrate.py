#!/usr/bin/env python3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import safe_integrate


class SafeIntegrateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.remote = self.root / "origin.git"
        self.main_ws = self.root / "main-ws"
        self.wt = self.root / "shard-wt"

        self._git(self.root, "init", "--bare", "-q", str(self.remote))
        self._git(self.root, "clone", "-q", str(self.remote), str(self.main_ws))
        self._git(self.main_ws, "checkout", "-q", "-b", "main")
        (self.main_ws / "README.md").write_text("init\n", encoding="utf-8")
        self._commit(self.main_ws, "initial")
        self._git(self.main_ws, "push", "-q", "-u", "origin", "main")
        self._git(self.main_ws, "worktree", "add", "-q", "-b", "rd-shard-demo", str(self.wt), "main")

    def tearDown(self):
        self.tmp.cleanup()

    def _git(self, cwd: Path, *args: str) -> str:
        res = subprocess.run(
            ["git", "-C", str(cwd), *args],
            text=True,
            capture_output=True,
            check=True,
        )
        return res.stdout.strip()

    def _commit(self, repo: Path, msg: str) -> None:
        self._git(repo, "add", "-A")
        self._git(
            repo,
            "-c", "user.name=tester",
            "-c", "user.email=tester@example.invalid",
            "-c", "commit.gpgsign=false",
            "commit", "-q", "-m", msg,
        )

    def test_pushes_clean_worktree_and_ff_syncs_clean_main(self):
        (self.wt / "feature.txt").write_text("v1\n", encoding="utf-8")
        self._commit(self.wt, "feat")

        rc, res = safe_integrate.safe_integrate(
            worktree=self.wt,
            target_branch="main",
            main_workspace=self.main_ws,
        )
        self.assertEqual(rc, 0, res)
        self.assertTrue(res["pushed"])
        self.assertEqual(res["main_sync_status"], "synced_ff_only")
        self.assertEqual((self.main_ws / "feature.txt").read_text(encoding="utf-8"), "v1\n")

    def test_refuses_dirty_worktree_without_pushing(self):
        (self.wt / "wip.txt").write_text("dirty\n", encoding="utf-8")
        rc, res = safe_integrate.safe_integrate(worktree=self.wt, target_branch="main")
        self.assertEqual(rc, 2)
        self.assertEqual(res["reason"], "dirty_worktree")

    def test_skips_dirty_main_workspace_without_touching_it(self):
        (self.wt / "feature.txt").write_text("v2\n", encoding="utf-8")
        self._commit(self.wt, "feat v2")
        (self.main_ws / "local-wip.txt").write_text("keep-me\n", encoding="utf-8")

        rc, res = safe_integrate.safe_integrate(
            worktree=self.wt,
            target_branch="main",
            main_workspace=self.main_ws,
        )
        self.assertEqual(rc, 0, res)
        self.assertTrue(res["pushed"])
        self.assertEqual(res["main_sync_status"], "skipped_dirty")
        self.assertEqual((self.main_ws / "local-wip.txt").read_text(encoding="utf-8"), "keep-me\n")
        self.assertFalse((self.main_ws / "feature.txt").exists())

    def test_skips_main_when_on_different_branch(self):
        (self.wt / "feature.txt").write_text("v3\n", encoding="utf-8")
        self._commit(self.wt, "feat v3")
        self._git(self.main_ws, "checkout", "-q", "-b", "other-work")

        rc, res = safe_integrate.safe_integrate(
            worktree=self.wt,
            target_branch="main",
            main_workspace=self.main_ws,
        )
        self.assertEqual(rc, 0, res)
        self.assertTrue(res["pushed"])
        self.assertEqual(res["main_sync_status"], "skipped_branch_mismatch")
        self.assertEqual(self._git(self.main_ws, "symbolic-ref", "--short", "HEAD"), "other-work")

    def test_refuses_non_fast_forward_push(self):
        # 主仓先推一个新提交制造分叉
        (self.main_ws / "main-only.txt").write_text("remote-ahead\n", encoding="utf-8")
        self._commit(self.main_ws, "remote ahead")
        self._git(self.main_ws, "push", "-q", "origin", "main")

        (self.wt / "wt-only.txt").write_text("diverged\n", encoding="utf-8")
        self._commit(self.wt, "wt diverged")

        rc, res = safe_integrate.safe_integrate(worktree=self.wt, target_branch="main")
        self.assertEqual(rc, 2)
        self.assertEqual(res["reason"], "non_fast_forward")

    def test_dry_run_does_not_mutate_remote_or_main(self):
        (self.wt / "dry.txt").write_text("dry\n", encoding="utf-8")
        self._commit(self.wt, "dry commit")

        rc, res = safe_integrate.safe_integrate(
            worktree=self.wt,
            target_branch="main",
            main_workspace=self.main_ws,
            dry_run=True,
        )
        self.assertEqual(rc, 0, res)
        self.assertFalse(res["pushed"])
        self.assertEqual(res["main_sync_status"], "would_ff_pull")
        self.assertFalse((self.main_ws / "dry.txt").exists())


if __name__ == "__main__":
    unittest.main()
