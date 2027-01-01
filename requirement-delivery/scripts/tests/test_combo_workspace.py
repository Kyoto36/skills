"""Unit tests for composite multi-repo Git worktree workspace management."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import combo_workspace


class ComboWorkspaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source_root = self.root / "workspace"
        self.run_dir = self.root / "run"
        self.source_root.mkdir()
        self.run_dir.mkdir()

        self.android = self._init_repo("xtplushpaper")
        self.flutter = self._init_repo("flutter_module")
        self.ios = self._init_repo("xthelper_ios")
        (self.source_root / ".hidden").mkdir()

    def _git(self, repo: Path, *args: str) -> str:
        res = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            text=True,
        )
        return res.stdout.strip()

    def _init_repo(self, name: str) -> Path:
        repo = self.source_root / name
        repo.mkdir()
        self._git(repo, "init", "-q")
        (repo / "README.md").write_text(f"# {name}\n", encoding="utf-8")
        self._git(repo, "add", "README.md")
        self._git(
            repo,
            "-c", "user.name=tester",
            "-c", "user.email=tester@example.invalid",
            "-c", "commit.gpgsign=false",
            "commit", "-q", "-m", "initial",
        )
        return repo

    def test_create_idempotent_and_preserves_relative_siblings(self):
        created = combo_workspace.create_combo_workspace(
            run_dir=self.run_dir,
            name="mod-reader",
            source_root=self.source_root,
            writable_repos=["xtplushpaper,flutter_module"],
        )
        combo_dir = Path(created["combo_dir"])
        self.assertTrue((combo_dir / "xtplushpaper" / ".git").is_file())
        self.assertTrue((combo_dir / "flutter_module" / ".git").is_file())
        # Sibling xthelper_ios is symlinked so ../xthelper_ios relative paths work; hidden dirs skipped.
        self.assertTrue((combo_dir / "xthelper_ios").is_symlink())
        self.assertEqual((combo_dir / "xthelper_ios").resolve(), self.ios)
        self.assertFalse((combo_dir / ".hidden").exists())
        # Relative path from xtplushpaper to sibling flutter_module points to the isolated combo worktree!
        self.assertEqual(
            (combo_dir / "xtplushpaper" / ".." / "flutter_module").resolve(),
            (combo_dir / "flutter_module").resolve(),
        )

        # In-progress work survives an idempotent re-create.
        wip = combo_dir / "xtplushpaper" / "wip.txt"
        wip.write_text("in-progress", encoding="utf-8")
        reused = combo_workspace.create_combo_workspace(
            run_dir=self.run_dir,
            name="mod-reader",
            source_root=self.source_root,
            writable_repos=["xtplushpaper", "flutter_module"],
        )
        self.assertTrue(all(e["reused"] for e in reused["writable_repos"]))
        self.assertEqual(wip.read_text(encoding="utf-8"), "in-progress")

    def test_create_rolls_back_on_validation_or_git_failure(self):
        not_git = self.source_root / "plain_dir"
        not_git.mkdir()
        with self.assertRaises(ValueError):
            combo_workspace.create_combo_workspace(
                run_dir=self.run_dir,
                name="bad-combo",
                source_root=self.source_root,
                writable_repos=["xtplushpaper", "plain_dir"],
            )
        # xtplushpaper must NOT have leaked a stray worktree or rd-combo branch.
        wt_list = self._git(self.android, "worktree", "list", "--porcelain")
        self.assertNotIn("bad-combo", wt_list)
        branches = self._git(self.android, "branch", "--list", "rd-combo-*")
        self.assertEqual(branches, "")

    def test_cleanup_blocks_unintegrated_work_and_cleans_after_merge_without_touching_siblings(self):
        created = combo_workspace.create_combo_workspace(
            run_dir=self.run_dir,
            name="mod-sync",
            source_root=self.source_root,
            writable_repos=["xtplushpaper"],
        )
        combo_dir = Path(created["combo_dir"])
        wt_android = combo_dir / "xtplushpaper"
        branch = created["writable_repos"][0]["branch"]

        # 1) Dirty file blocks non-force cleanup.
        (wt_android / "feature.txt").write_text("v1", encoding="utf-8")
        rc, blocked = combo_workspace.cleanup_combo_workspace(self.run_dir, "mod-sync")
        self.assertEqual(rc, 2)
        self.assertEqual(blocked["event"], "combo_cleanup_blocked")
        self.assertTrue(wt_android.exists())

        # 2) Unmerged commit still blocks non-force cleanup.
        self._git(wt_android, "add", "feature.txt")
        self._git(
            wt_android,
            "-c", "user.name=tester",
            "-c", "user.email=tester@example.invalid",
            "-c", "commit.gpgsign=false",
            "commit", "-q", "-m", "feat: add feature",
        )
        rc, blocked2 = combo_workspace.cleanup_combo_workspace(self.run_dir, "mod-sync")
        self.assertEqual(rc, 2)
        self.assertTrue(blocked2["blocking_repos"][0]["unmerged_into_source_head"])

        # 3) After fast-forward integrating into source repo HEAD, cleanup succeeds safely.
        self._git(self.android, "merge", "--ff-only", branch)
        rc, cleaned = combo_workspace.cleanup_combo_workspace(self.run_dir, "mod-sync")
        self.assertEqual(rc, 0)
        self.assertEqual(cleaned["event"], "combo_cleaned")
        self.assertFalse(combo_dir.exists())
        # Sibling targets must remain completely intact!
        self.assertTrue((self.flutter / "README.md").is_file())
        self.assertTrue((self.ios / "README.md").is_file())
        self.assertEqual(self._git(self.android, "branch", "--list", branch), "")

    def test_cli_json_roundtrip(self):
        out = subprocess.check_output(
            [
                sys.executable, "-B", combo_workspace.__file__, "create",
                "--run-dir", str(self.run_dir),
                "--name", "cli-test",
                "--source-root", str(self.source_root),
                "--writable-repos", "xtplushpaper,flutter_module",
            ],
            text=True,
        )
        payload = json.loads(out)
        self.assertEqual(payload["event"], "combo_created")

        st_out = subprocess.check_output(
            [
                sys.executable, "-B", combo_workspace.__file__, "status",
                "--run-dir", str(self.run_dir),
                "--name", "cli-test",
            ],
            text=True,
        )
        st = json.loads(st_out)
        self.assertFalse(st["has_unintegrated_work"])

        cl_out = subprocess.check_output(
            [
                sys.executable, "-B", combo_workspace.__file__, "cleanup",
                "--run-dir", str(self.run_dir),
                "--name", "cli-test",
            ],
            text=True,
        )
        self.assertEqual(json.loads(cl_out)["event"], "combo_cleaned")

    def test_passthrough_gitignored_configs_and_clean_removal(self):
        # Add .gitignore to xtplushpaper so local.properties & config/secret.env are gitignored.
        (self.android / ".gitignore").write_text("local.properties\nconfig/secret.env\n", encoding="utf-8")
        self._git(self.android, "add", ".gitignore")
        self._git(
            self.android,
            "-c", "user.name=tester", "-c", "user.email=tester@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-q", "-m", "add gitignore",
        )
        (self.android / "local.properties").write_text("sdk.dir=/fake/sdk\n", encoding="utf-8")
        (self.android / "config").mkdir()
        (self.android / "config" / "secret.env").write_text("API=1\n", encoding="utf-8")
        # Non-ignored untracked file must NOT be copied.
        (self.android / "unignored.txt").write_text("do-not-copy\n", encoding="utf-8")

        created = combo_workspace.create_combo_workspace(
            run_dir=self.run_dir,
            name="cfg-test",
            source_root=self.source_root,
            writable_repos=["xtplushpaper"],
            copy_ignored=["xtplushpaper:config/secret.env", "unignored.txt"],
        )
        entry = created["writable_repos"][0]
        wt_android = Path(entry["worktree_path"])
        self.assertEqual(sorted(entry["passthrough_ignored"]), ["config/secret.env", "local.properties"])
        self.assertEqual((wt_android / "local.properties").read_text(encoding="utf-8"), "sdk.dir=/fake/sdk\n")
        self.assertEqual((wt_android / "config" / "secret.env").read_text(encoding="utf-8"), "API=1\n")
        self.assertFalse((wt_android / "unignored.txt").exists())
        # Worktree must still be completely clean according to git status.
        self.assertEqual(self._git(wt_android, "status", "--porcelain"), "")

        # Non-force cleanup succeeds cleanly without leaving untracked leftovers.
        rc, cleaned = combo_workspace.cleanup_combo_workspace(self.run_dir, "cfg-test")
        self.assertEqual(rc, 0)
        self.assertEqual(cleaned["event"], "combo_cleaned")
        # Source repo's ignored files remain intact.
        self.assertTrue((self.android / "local.properties").is_file())

    def test_passthrough_default_flutter_and_ohos_nested_ignored_configs(self):
        ohos_repo = self._init_repo("xthelper_flutter")
        (ohos_repo / ".gitignore").write_text(
            "android/local.properties\nohos/local.properties\nohos/local-debug-signing.json5\n",
            encoding="utf-8",
        )
        self._git(ohos_repo, "add", ".gitignore")
        self._git(
            ohos_repo,
            "-c", "user.name=tester", "-c", "user.email=tester@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-q", "-m", "add ohos gitignore",
        )
        (ohos_repo / "android").mkdir()
        (ohos_repo / "android" / "local.properties").write_text("sdk.dir=/fake/android\n", encoding="utf-8")
        (ohos_repo / "ohos").mkdir()
        (ohos_repo / "ohos" / "local.properties").write_text("flutter.sdk=/fake/flutter\n", encoding="utf-8")
        (ohos_repo / "ohos" / "local-debug-signing.json5").write_text("{}\n", encoding="utf-8")

        created = combo_workspace.create_combo_workspace(
            run_dir=self.run_dir,
            name="ohos-combo",
            source_root=self.source_root,
            writable_repos=["xthelper_flutter", "flutter_module"],
        )
        entry = next(e for e in created["writable_repos"] if e["name"] == "xthelper_flutter")
        wt_ohos = Path(entry["worktree_path"])
        self.assertEqual(
            sorted(entry["passthrough_ignored"]),
            ["android/local.properties", "ohos/local-debug-signing.json5", "ohos/local.properties"],
        )
        self.assertEqual(
            (wt_ohos / "ohos" / "local.properties").read_text(encoding="utf-8"),
            "flutter.sdk=/fake/flutter\n",
        )
        self.assertEqual(self._git(wt_ohos, "status", "--porcelain"), "")
        rc, cleaned = combo_workspace.cleanup_combo_workspace(self.run_dir, "ohos-combo")
        self.assertEqual(rc, 0)
        self.assertEqual(cleaned["event"], "combo_cleaned")

    def test_passthrough_gitignored_flutter_sdk_symlink_for_ios_combo(self):
        ios_repo = self.ios
        (ios_repo / ".gitignore").write_text("/.flutter-sdk\n", encoding="utf-8")
        self._git(ios_repo, "add", ".gitignore")
        self._git(
            ios_repo,
            "-c", "user.name=tester", "-c", "user.email=tester@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-q", "-m", "ignore flutter-sdk symlink",
        )
        fake_sdk = self.source_root.parent / "external-flutter-sdk"
        fake_sdk.mkdir()
        (ios_repo / ".flutter-sdk").symlink_to(fake_sdk)

        created = combo_workspace.create_combo_workspace(
            run_dir=self.run_dir,
            name="ios-sdk-combo",
            source_root=self.source_root,
            writable_repos=["xthelper_ios", "flutter_module"],
        )
        entry = next(e for e in created["writable_repos"] if e["name"] == "xthelper_ios")
        wt_ios = Path(entry["worktree_path"])
        self.assertIn(".flutter-sdk", entry["passthrough_ignored"])
        self.assertTrue((wt_ios / ".flutter-sdk").is_symlink())
        self.assertEqual((wt_ios / ".flutter-sdk").resolve(), fake_sdk.resolve())
        self.assertEqual(self._git(wt_ios, "status", "--porcelain"), "")

        rc, cleaned = combo_workspace.cleanup_combo_workspace(self.run_dir, "ios-sdk-combo")
        self.assertEqual(rc, 0)
        self.assertEqual(cleaned["event"], "combo_cleaned")
        # External SDK directory and source symlink must remain intact
        self.assertTrue(fake_sdk.is_dir())
        self.assertTrue((ios_repo / ".flutter-sdk").is_symlink())

    def test_list_worktree_records_falls_back_when_git_lacks_z_flag(self):
        from unittest import mock

        porcelain = (
            b"worktree /tmp/repo main\nHEAD 1111111\nbranch refs/heads/main\n\n"
            b"worktree /tmp/wt/combo\nHEAD 2222222\nbranch refs/heads/rd-combo-demo-repo-123\n"
        )
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "-z" in cmd:
                return subprocess.CompletedProcess(cmd, 129, stdout=b"", stderr=b"error: unknown switch `z'\n")
            return subprocess.CompletedProcess(cmd, 0, stdout=porcelain, stderr=b"")

        with mock.patch.object(combo_workspace.subprocess, "run", side_effect=fake_run):
            records = combo_workspace._list_worktree_records(self.android)

        self.assertEqual(len(calls), 2)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["worktree"], "/tmp/repo main")
        self.assertEqual(records[1]["branch"], "refs/heads/rd-combo-demo-repo-123")

    def test_passthrough_gitignored_ohos_signing_p7b_glob(self):
        ohos_repo = self.android
        (ohos_repo / ".gitignore").write_text("ohos/*.p7b\n", encoding="utf-8")
        self._git(ohos_repo, "add", ".gitignore")
        self._git(
            ohos_repo,
            "-c", "user.name=tester", "-c", "user.email=tester@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-q", "-m", "ignore ohos p7b",
        )
        (ohos_repo / "ohos").mkdir(exist_ok=True)
        (ohos_repo / "ohos" / "debug-profile.p7b").write_text("fake-p7b-cert", encoding="utf-8")

        created = combo_workspace.create_combo_workspace(
            run_dir=self.run_dir,
            name="ohos-p7b-combo",
            source_root=self.source_root,
            writable_repos=["xtplushpaper"],
        )
        entry = created["writable_repos"][0]
        wt_path = Path(entry["worktree_path"])
        self.assertIn("ohos/debug-profile.p7b", entry["passthrough_ignored"])
        self.assertEqual((wt_path / "ohos" / "debug-profile.p7b").read_text(encoding="utf-8"), "fake-p7b-cert")
        self.assertEqual(self._git(wt_path, "status", "--porcelain"), "")


if __name__ == "__main__":
    unittest.main()
