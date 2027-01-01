from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cleanup_run


class CleanupRunTests(unittest.TestCase):
    def test_single_run_preserves_worktrees_evidence_and_enforces_scratch_jail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jail = root / "rd-scratch"
            jailed_dir = jail / "run-1"
            jailed_dir.mkdir(parents=True)
            (jailed_dir / "candidate.apk").write_bytes(b"a" * 2048)

            outside_file = root / "do-not-delete.txt"
            outside_file.write_text("precious", encoding="utf-8")

            run_dir = root / "20261215-demo"
            (run_dir / "_tmp" / "combo-workspaces" / "mod1").mkdir(parents=True)
            (run_dir / "_tmp" / "combo-workspaces" / "mod1" / "keep.txt").write_text("wt", encoding="utf-8")
            (run_dir / "_tmp" / "stage4.snap.json").write_text("{}", encoding="utf-8")
            (run_dir / "_tmp" / "candidate.apk").write_bytes(b"x" * 4096)
            (run_dir / "evidence").mkdir(parents=True)
            (run_dir / "evidence" / "shot.png").write_bytes(b"png")
            (run_dir / "01-requirement-spec.md").write_text("# spec\n", encoding="utf-8")
            (run_dir / "01-delivery-brief.md").write_text("# brief\n", encoding="utf-8")
            (run_dir / "04-implementation-report.md").write_text("# impl\n", encoding="utf-8")
            (run_dir / "04r-code-review.md").write_text("# review\n", encoding="utf-8")
            (run_dir / "07-final-delivery-report.md").write_text("# final\n", encoding="utf-8")
            (run_dir / "meta.json").write_text(
                json.dumps({
                    "current_stage": "completed",
                    "temp_paths": [str(jailed_dir), str(outside_file)],
                }),
                encoding="utf-8",
            )

            # Dry-run leaves everything intact
            dry = cleanup_run.cleanup_run_dir(run_dir, apply=False, stage7=True, jail_root=jail)
            self.assertGreater(dry["reclaimable_bytes"], 0)
            self.assertEqual(dry["deleted_entries"], 0)
            self.assertEqual(dry["preserved_worktrees"], ["_tmp/combo-workspaces"])
            self.assertTrue((run_dir / "_tmp" / "candidate.apk").exists())
            self.assertTrue(jailed_dir.exists())

            # Apply deletes transient _tmp, jailed scratch, and stage7 process docs only
            applied = cleanup_run.cleanup_run_dir(run_dir, apply=True, stage7=True, jail_root=jail)
            self.assertGreater(applied["deleted_entries"], 0)
            self.assertFalse((run_dir / "_tmp" / "candidate.apk").exists())
            self.assertFalse((run_dir / "_tmp" / "stage4.snap.json").exists())
            self.assertFalse(jailed_dir.exists())
            self.assertFalse((run_dir / "01-delivery-brief.md").exists())
            self.assertFalse((run_dir / "04-implementation-report.md").exists())
            self.assertFalse((run_dir / "04r-code-review.md").exists())

            # Protected assets remain untouched
            self.assertTrue(outside_file.exists())
            self.assertTrue((run_dir / "_tmp" / "combo-workspaces" / "mod1" / "keep.txt").exists())
            self.assertTrue((run_dir / "evidence" / "shot.png").exists())
            self.assertTrue((run_dir / "01-requirement-spec.md").exists())
            self.assertTrue((run_dir / "07-final-delivery-report.md").exists())
            self.assertTrue((run_dir / "meta.json").exists())

    def test_state_root_gc_only_cleans_terminal_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / "state"
            (state_root / "scripts").mkdir(parents=True)
            (state_root / "device-locks").mkdir(parents=True)
            (state_root / "repo-gotchas").mkdir(parents=True)
            (state_root / "repo-gotchas" / "xthelper_ios.md").write_text("# gotchas\n", encoding="utf-8")

            done_run = state_root / "20261214-done"
            (done_run / "_tmp").mkdir(parents=True)
            (done_run / "_tmp" / "log.txt").write_text("junk", encoding="utf-8")
            (done_run / "meta.json").write_text(json.dumps({"current_stage": "completed"}), encoding="utf-8")

            paused_run = state_root / "20261214-paused"
            (paused_run / "_tmp").mkdir(parents=True)
            (paused_run / "_tmp" / "keep.log").write_text("in-use", encoding="utf-8")
            (paused_run / "meta.json").write_text(json.dumps({"current_stage": "paused"}), encoding="utf-8")

            missing_meta_run = state_root / "20261215-no-meta"
            (missing_meta_run / "_tmp").mkdir(parents=True)
            (missing_meta_run / "_tmp" / "spec.txt").write_text("spec", encoding="utf-8")

            res = cleanup_run.audit_state_root(state_root, older_than_days=0.0, apply=True)
            self.assertEqual(res["run_count"], 3)
            self.assertFalse((done_run / "_tmp").exists())
            self.assertTrue((paused_run / "_tmp" / "keep.log").exists())
            self.assertTrue((missing_meta_run / "_tmp" / "spec.txt").exists())
            flagged = {r["run"] for r in res["attention_runs"]}
            self.assertIn("20261215-no-meta", flagged)
            self.assertNotIn("repo-gotchas", flagged)
            self.assertTrue((state_root / "repo-gotchas" / "xthelper_ios.md").exists())

    def test_detects_bloated_meta_and_oversized_tmp_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / "state"
            active_run = state_root / "20261217-bloated"
            heavy_dir = active_run / "_tmp" / "stage-d-scratch"
            heavy_dir.mkdir(parents=True)
            (heavy_dir / "blob.dat").write_bytes(b"z" * 2048)
            # Protected worktree subdir must not be flagged as oversized_tmp_dirs
            wt_dir = active_run / "_tmp" / "combo-workspaces" / "mod1"
            wt_dir.mkdir(parents=True)
            (wt_dir / "keep.dat").write_bytes(b"w" * 2048)

            bloated_meta = {
                "current_stage": "stage_4_implementation",
                "stage_summary": {"history": "x" * 20000},
            }
            (active_run / "meta.json").write_text(json.dumps(bloated_meta), encoding="utf-8")

            orig_dir_limit = cleanup_run.OVERSIZED_TMP_DIR_BYTES
            try:
                cleanup_run.OVERSIZED_TMP_DIR_BYTES = 1024
                single = cleanup_run.cleanup_run_dir(active_run, apply=False)
                self.assertTrue(single["meta_bloated"])
                self.assertGreater(single["meta_size_kb"], 16.0)
                self.assertTrue(any("meta.json bloated" in w for w in single["warnings"]))
                self.assertEqual([d["path"] for d in single["oversized_tmp_dirs"]], ["_tmp/stage-d-scratch"])

                batch = cleanup_run.audit_state_root(state_root, older_than_days=3.0, apply=False)
                self.assertEqual(len(batch["attention_runs"]), 1)
                attn = batch["attention_runs"][0]
                self.assertEqual(attn["run"], "20261217-bloated")
                self.assertTrue(attn["meta_bloated"])
                self.assertEqual(attn["oversized_tmp_dirs"][0]["path"], "_tmp/stage-d-scratch")
            finally:
                cleanup_run.OVERSIZED_TMP_DIR_BYTES = orig_dir_limit

    def test_worktree_caches_scratch_audit_and_stage7_multi_round_docs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / "state"
            jail = root / "rd-scratch"

            # Completed run with multi-round 07/08 process docs + oversized trace + matched scratch
            done_run = state_root / "20261217-multi"
            done_run.mkdir(parents=True)
            (done_run / "meta.json").write_text(json.dumps({"current_stage": "completed"}), encoding="utf-8")
            (done_run / "07-final-delivery-report.md").write_text("# final\n", encoding="utf-8")
            (done_run / "07-prep-ios.md").write_text("# prep\n", encoding="utf-8")
            (done_run / "08-fix-android.md").write_text("# fix\n", encoding="utf-8")
            (done_run / "08r-review-ios.md").write_text("# rev\n", encoding="utf-8")
            (done_run / "dump.pftrace.gz").write_bytes(b"p" * (2 * 1024 * 1024))

            # Active run with heavy build cache inside protected combo-workspace + active scratch
            active_run = state_root / "20261217-active"
            cache_dir = active_run / "_tmp" / "combo-workspaces" / "mod1" / "app" / "build"
            cache_dir.mkdir(parents=True)
            (cache_dir / "classes.dex").write_bytes(b"b" * 4096)
            (active_run / "meta.json").write_text(json.dumps({"current_stage": "stage_4_implementation"}), encoding="utf-8")

            # Scratch dirs: matched-completed, matched-active, unmatched (foreign state root)
            (jail / "20261217-multi").mkdir(parents=True)
            (jail / "20261217-multi" / "apk.bin").write_bytes(b"a" * 2048)
            (jail / "20261217-active").mkdir(parents=True)
            (jail / "20261217-active" / "wip.bin").write_bytes(b"w" * 2048)
            (jail / "foreign-other-root").mkdir(parents=True)
            (jail / "foreign-other-root" / "keep.bin").write_bytes(b"f" * 2048)

            orig_cache_limit = cleanup_run.WORKTREE_CACHE_BYTES
            orig_run_limit = cleanup_run.OVERSIZED_RUN_BYTES
            try:
                cleanup_run.WORKTREE_CACHE_BYTES = 1024
                cleanup_run.OVERSIZED_RUN_BYTES = 1024 * 1024

                dry = cleanup_run.audit_state_root(state_root, older_than_days=0.0, apply=False, stage7=True, jail_root=jail)
                attn_by_name = {a["run"]: a for a in dry["attention_runs"]}
                self.assertIn("20261217-multi", attn_by_name)
                self.assertIn("20261217-active", attn_by_name)
                self.assertEqual(
                    [c["path"] for c in attn_by_name["20261217-active"]["worktree_build_caches"]],
                    ["_tmp/combo-workspaces/mod1/app/build"],
                )
                scratch_by_name = {e["name"]: e for e in dry["scratch_audit"]["entries"]}
                self.assertEqual(scratch_by_name["20261217-multi"]["linked_stage"], "completed")
                self.assertTrue(scratch_by_name["20261217-multi"]["eligible_for_gc"])
                self.assertEqual(scratch_by_name["20261217-active"]["linked_stage"], "stage_4_implementation")
                self.assertFalse(scratch_by_name["20261217-active"]["eligible_for_gc"])
                self.assertEqual(scratch_by_name["foreign-other-root"]["linked_stage"], "unmatched")
                self.assertFalse(scratch_by_name["foreign-other-root"]["eligible_for_gc"])

                applied = cleanup_run.audit_state_root(state_root, older_than_days=0.0, apply=True, stage7=True, jail_root=jail)
                # Multi-round process docs & root trace/log removed, final delivery report preserved
                self.assertFalse((done_run / "07-prep-ios.md").exists())
                self.assertFalse((done_run / "08-fix-android.md").exists())
                self.assertFalse((done_run / "08r-review-ios.md").exists())
                self.assertFalse((done_run / "dump.pftrace.gz").exists())
                self.assertTrue((done_run / "07-final-delivery-report.md").exists())
                # Worktree build cache reported only, never auto-deleted without --clean-build-caches
                self.assertTrue((cache_dir / "classes.dex").exists())
                # Scratch GC deletes only matched completed entry; active & unmatched preserved
                self.assertFalse((jail / "20261217-multi").exists())
                self.assertTrue((jail / "20261217-active").exists())
                self.assertTrue((jail / "foreign-other-root").exists())
                self.assertEqual(applied["scratch_audit"]["deleted_entries"], 1)
            finally:
                cleanup_run.WORKTREE_CACHE_BYTES = orig_cache_limit
                cleanup_run.OVERSIZED_RUN_BYTES = orig_run_limit

    def test_clean_build_caches_purges_untracked_outputs_and_protects_tracked_or_active_tmp(self) -> None:
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / "state"
            active_run = state_root / "20261218-active-wt"

            # Create a real git repo inside protected combo-workspaces
            wt_repo = active_run / "_tmp" / "combo-workspaces" / "mod1" / "app"
            wt_repo.mkdir(parents=True)
            subprocess.run(["git", "init", "-q"], cwd=wt_repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=wt_repo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=wt_repo, check=True)

            # Tracked source file + tracked build/script.sh (MUST NOT be deleted)
            (wt_repo / "src.kt").write_text("fun main() {}\n", encoding="utf-8")
            (wt_repo / "build").mkdir()
            (wt_repo / "build" / "tracked.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            subprocess.run(["git", "add", "src.kt", "build/tracked.sh"], cwd=wt_repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=wt_repo, check=True)

            # Untracked regenerable caches (SHOULD be deleted with --clean-build-caches)
            gradle_dir = wt_repo / ".gradle"
            gradle_dir.mkdir()
            (gradle_dir / "cache.bin").write_bytes(b"g" * 4096)
            dart_tool = wt_repo / ".dart_tool"
            dart_tool.mkdir()
            (dart_tool / "pkg.json").write_bytes(b"d" * 2048)

            # Package cache node_modules (excluded from --clean-build-caches)
            node_mods = wt_repo / "node_modules"
            node_mods.mkdir()
            (node_mods / "lib.js").write_bytes(b"n" * 2048)

            # Active run _tmp spec & root trace MUST stay untouched for non-terminal run
            (active_run / "_tmp" / "active.spec.txt").write_text("keep", encoding="utf-8")
            (active_run / "live.pftrace").write_bytes(b"t" * 1024)
            (active_run / "meta.json").write_text(
                json.dumps({"current_stage": "stage_d_waiting"}), encoding="utf-8"
            )

            # Completed run with root .pftrace/.log vs evidence/.pftrace
            done_run = state_root / "20261213-traces"
            (done_run / "evidence").mkdir(parents=True)
            (done_run / "evidence" / "kept.pftrace").write_bytes(b"e" * 1024)
            (done_run / "08-release.pftrace").write_bytes(b"p" * 4096)
            (done_run / "07-debug.log").write_text("log", encoding="utf-8")
            (done_run / "01-requirement-spec.md").write_text("# spec", encoding="utf-8")
            (done_run / "meta.json").write_text(
                json.dumps({"current_stage": "completed"}), encoding="utf-8"
            )

            dry = cleanup_run.audit_state_root(
                state_root, older_than_days=0.0, apply=False, stage7=True, clean_build_caches=True
            )
            self.assertTrue(dry["clean_build_caches"])
            self.assertGreater(dry["eligible_reclaimable_mb"], 0.0)
            self.assertTrue((gradle_dir / "cache.bin").exists())

            applied = cleanup_run.audit_state_root(
                state_root, older_than_days=0.0, apply=True, stage7=True, clean_build_caches=True
            )
            self.assertGreater(applied["deleted_mb"], 0.0)
            # Untracked regenerable caches purged
            self.assertFalse(gradle_dir.exists())
            self.assertFalse(dart_tool.exists())
            # Tracked build/, source, node_modules, and active run _tmp/root files preserved
            self.assertTrue((wt_repo / "build" / "tracked.sh").exists())
            self.assertTrue((wt_repo / "src.kt").exists())
            self.assertTrue((node_mods / "lib.js").exists())
            self.assertTrue((active_run / "_tmp" / "active.spec.txt").exists())
            self.assertTrue((active_run / "live.pftrace").exists())
            # Completed run root .pftrace & .log cleaned; evidence/ & final spec preserved
            self.assertFalse((done_run / "08-release.pftrace").exists())
            self.assertFalse((done_run / "07-debug.log").exists())
            self.assertTrue((done_run / "evidence" / "kept.pftrace").exists())
            self.assertTrue((done_run / "01-requirement-spec.md").exists())

    def test_schema_drift_top_keys_root_audit_json_and_active_scratch_prune(self) -> None:
        import os
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / "state"
            jail = root / "rd-scratch"

            # 1. Run with meta schema drift (uses stage/status instead of current_stage)
            drift_run = state_root / "20261218-drift"
            (drift_run / "_tmp").mkdir(parents=True)
            (drift_run / "_tmp" / "keep.snap.json").write_text("{}", encoding="utf-8")
            (drift_run / "meta.json").write_text(
                json.dumps({"stage": 1, "status": "completed"}),
                encoding="utf-8",
            )

            # 2. Completed run with leaked root audit/snap json files
            done_run = state_root / "20261218-root-json"
            done_run.mkdir(parents=True)
            (done_run / "meta.json").write_text(json.dumps({"current_stage": "completed"}), encoding="utf-8")
            (done_run / "api-audit.json").write_text("{}", encoding="utf-8")
            (done_run / "audit-a.json").write_text("{}", encoding="utf-8")
            (done_run / "backend-pre.json").write_text("{}", encoding="utf-8")
            (done_run / "readonly.json").write_text("{}", encoding="utf-8")
            (done_run / "stage1.snap.json").write_text("{}", encoding="utf-8")
            (done_run / "07-zentao.json").write_text("{\"id\": 1}", encoding="utf-8")

            # 3. Active bloated run with 3 heavy scratch copies (1 unregistered) + 1 lightweight QA dir
            active_run = state_root / "20261214-epic"
            (active_run / "_tmp").mkdir(parents=True)
            (active_run / "_tmp" / "active.spec.txt").write_text("live", encoding="utf-8")
            scratch_root = jail / "20261214-epic"
            old_unreg = scratch_root / "build-e1"
            old_reg = scratch_root / "build-e2"
            latest_reg = scratch_root / "build-e3"
            qa_light = scratch_root / "qa-logs"
            for d in (old_unreg, old_reg, latest_reg, qa_light):
                d.mkdir(parents=True)
            (old_unreg / "blob.bin").write_bytes(b"1" * 4096)
            (old_reg / "blob.bin").write_bytes(b"2" * 4096)
            (latest_reg / "blob.bin").write_bytes(b"3" * 4096)
            (qa_light / "note.txt").write_text("small", encoding="utf-8")

            now = time.time()
            os.utime(old_unreg / "blob.bin", (now - 10 * 3600, now - 10 * 3600))
            os.utime(old_unreg, (now - 10 * 3600, now - 10 * 3600))
            os.utime(old_reg / "blob.bin", (now - 5 * 3600, now - 5 * 3600))
            os.utime(old_reg, (now - 5 * 3600, now - 5 * 3600))
            os.utime(latest_reg / "blob.bin", (now - 1200, now - 1200))
            os.utime(latest_reg, (now - 1200, now - 1200))
            os.utime(qa_light / "note.txt", (now - 24 * 3600, now - 24 * 3600))
            os.utime(qa_light, (now - 24 * 3600, now - 24 * 3600))

            (active_run / "meta.json").write_text(
                json.dumps({
                    "current_stage": "stage_d_in_progress",
                    "temp_paths": [str(old_reg), str(latest_reg)],
                    "stage_summary": {
                        "stage_d": {"detail": "x" * 18000},
                        "backend": {"ok": True},
                    },
                }),
                encoding="utf-8",
            )

            orig_active_alert = cleanup_run.ACTIVE_SCRATCH_ALERT_BYTES
            orig_orphan_alert = cleanup_run.ORPHAN_SCRATCH_ALERT_BYTES
            orig_heavy_prune = cleanup_run.HEAVY_SCRATCH_PRUNE_BYTES
            try:
                cleanup_run.ACTIVE_SCRATCH_ALERT_BYTES = 2048
                cleanup_run.ORPHAN_SCRATCH_ALERT_BYTES = 2048
                cleanup_run.HEAVY_SCRATCH_PRUNE_BYTES = 2048

                # Batch dry-run: flags schema drift (without GC), bloated top key, and oversized active scratch
                batch_dry = cleanup_run.audit_state_root(
                    state_root,
                    older_than_days=0.0,
                    apply=False,
                    stage7=True,
                    prune_scratch_keep=1,
                    prune_scratch_min_age_hours=1.0,
                    jail_root=jail,
                )
                attn = {a["run"]: a for a in batch_dry["attention_runs"]}
                self.assertIn("20261218-drift", attn)
                self.assertTrue(attn["20261218-drift"]["meta_schema_drift"])
                self.assertEqual(attn["20261218-drift"]["meta_stage"], "unknown")
                self.assertIn("20261214-epic", attn)
                self.assertEqual(attn["20261214-epic"]["meta_top_keys"][0]["key"], "stage_summary.stage_d")

                oversized_active = batch_dry["scratch_audit"]["oversized_active_runs"]
                self.assertEqual(len(oversized_active), 1)
                self.assertEqual(oversized_active[0]["prunable_count"], 2)
                by_sub = {s["name"]: s for s in oversized_active[0]["heavy_subdirs"]}
                self.assertFalse(by_sub["build-e1"]["registered_in_meta"])
                self.assertTrue(by_sub["build-e2"]["registered_in_meta"])

                # Single active run --prune-scratch-keep 1 --apply: maintenance-only must preserve _tmp/ & latest copy & light QA
                single_applied = cleanup_run.cleanup_run_dir(
                    active_run,
                    apply=True,
                    prune_scratch_keep=1,
                    prune_scratch_min_age_hours=1.0,
                    jail_root=jail,
                )
                self.assertTrue(any("Unregistered heavy scratch" in w for w in single_applied["warnings"]))
                self.assertEqual(single_applied["deleted_entries"], 2)
                self.assertFalse(old_unreg.exists())
                self.assertFalse(old_reg.exists())
                self.assertTrue(latest_reg.exists())
                self.assertTrue(qa_light.exists())
                self.assertTrue((active_run / "_tmp" / "active.spec.txt").exists())

                # Batch apply cleans root audit/snap json on completed run, preserves 07-zentao.json & drift run
                cleanup_run.audit_state_root(
                    state_root,
                    older_than_days=0.0,
                    apply=True,
                    stage7=True,
                    jail_root=jail,
                )
                self.assertFalse((done_run / "api-audit.json").exists())
                self.assertFalse((done_run / "audit-a.json").exists())
                self.assertFalse((done_run / "backend-pre.json").exists())
                self.assertFalse((done_run / "readonly.json").exists())
                self.assertFalse((done_run / "stage1.snap.json").exists())
                self.assertTrue((done_run / "07-zentao.json").exists())
                self.assertTrue((drift_run / "_tmp" / "keep.snap.json").exists())
            finally:
                cleanup_run.ACTIVE_SCRATCH_ALERT_BYTES = orig_active_alert
                cleanup_run.ORPHAN_SCRATCH_ALERT_BYTES = orig_orphan_alert
                cleanup_run.HEAVY_SCRATCH_PRUNE_BYTES = orig_heavy_prune

    def test_non_string_stage_out_of_jail_temp_paths_and_06_summary_preserve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / "state"
            jail = root / "rd-scratch"

            # 1. Run with integer current_stage=6 + status=completed + existing out-of-jail temp_path
            outside_build = root / "trial73-ios-build"
            outside_build.mkdir(parents=True)
            (outside_build / "App.bin").write_bytes(b"b" * 4096)

            drift_int_run = state_root / "20261218-int-stage"
            (drift_int_run / "_tmp").mkdir(parents=True)
            (drift_int_run / "_tmp" / "raw.log").write_text("log", encoding="utf-8")
            (drift_int_run / "meta.json").write_text(
                json.dumps({
                    "current_stage": 6,
                    "status": "completed",
                    "temp_paths": [str(outside_build)],
                }),
                encoding="utf-8",
            )

            # 2. Investigation-only completed run whose final deliverable is 06-summary.md
            inv_run = state_root / "20261219-inv-only"
            (inv_run / "_tmp").mkdir(parents=True)
            (inv_run / "_tmp" / "dump.apk").write_bytes(b"a" * 2048)
            (inv_run / "05-android.md").write_text("# android\n", encoding="utf-8")
            (inv_run / "06-summary.md").write_text("# final investigation summary\n", encoding="utf-8")
            (inv_run / "06-requirement-acceptance.md").write_text("# req acc\n", encoding="utf-8")
            (inv_run / "meta.json").write_text(
                json.dumps({"current_stage": "completed"}),
                encoding="utf-8",
            )

            dry = cleanup_run.audit_state_root(
                state_root, older_than_days=0.0, apply=False, stage7=True, jail_root=jail
            )
            attn = {a["run"]: a for a in dry["attention_runs"]}
            self.assertIn("20261218-int-stage", attn)
            self.assertTrue(attn["20261218-int-stage"]["meta_schema_drift"])
            self.assertEqual(attn["20261218-int-stage"]["meta_stage"], "unknown")
            self.assertEqual(len(attn["20261218-int-stage"]["out_of_jail_temp_paths"]), 1)
            self.assertEqual(
                attn["20261218-int-stage"]["out_of_jail_temp_paths"][0]["path"],
                str(outside_build),
            )
            self.assertEqual(
                attn["20261218-int-stage"]["out_of_jail_temp_paths"][0]["size_bytes"],
                4096,
            )

            run_by_name = {r["run"]: r for r in dry["runs"]}
            self.assertTrue(
                any("non-string 'current_stage'" in w for w in run_by_name["20261218-int-stage"]["warnings"])
            )
            self.assertTrue(
                any("still on disk" in w for w in run_by_name["20261218-int-stage"]["warnings"])
            )

            # Apply: out-of-jail temp_path & int-stage run remain untouched; inv_run cleans _tmp/05/06-req-acc but preserves 06-summary.md
            cleanup_run.audit_state_root(
                state_root, older_than_days=0.0, apply=True, stage7=True, jail_root=jail
            )
            self.assertTrue((outside_build / "App.bin").exists())
            self.assertTrue((drift_int_run / "_tmp" / "raw.log").exists())
            self.assertFalse((inv_run / "_tmp").exists())
            self.assertFalse((inv_run / "05-android.md").exists())
            self.assertFalse((inv_run / "06-requirement-acceptance.md").exists())
            self.assertTrue((inv_run / "06-summary.md").exists())

    def test_prunes_stacked_artifacts_in_reused_scratch_and_cleans_stage1_subreports(self) -> None:
        import os
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / "state"
            jail = root / "rd-scratch"

            # 1. Active run reusing ONE scratch build dir across 4 rounds (stacked APKs + Gradle build cache)
            active_run = state_root / "20261224-reused-build"
            (active_run / "_tmp").mkdir(parents=True)
            (active_run / "_tmp" / "live.snap.json").write_text("{}", encoding="utf-8")

            reused_dir = jail / "20261224-reused-build" / "android-reused"
            art_dir = reused_dir / "artifacts"
            gradle_build = reused_dir / "app" / "build" / "outputs"
            art_dir.mkdir(parents=True)
            gradle_build.mkdir(parents=True)

            apk_old1 = art_dir / "app-r1.apk"
            apk_old2 = art_dir / "app-r2.apk"
            apk_pinned = art_dir / "app-r3-pinned.apk"
            apk_latest = art_dir / "app-r4-latest.apk"
            gradle_apk = gradle_build / "app-debug.apk"
            for p in (apk_old1, apk_old2, apk_pinned, apk_latest, gradle_apk):
                p.write_bytes(b"a" * 4096)

            now = time.time()
            os.utime(apk_old1, (now - 8 * 3600, now - 8 * 3600))
            os.utime(apk_old2, (now - 5 * 3600, now - 5 * 3600))
            os.utime(apk_pinned, (now - 3 * 3600, now - 3 * 3600))
            os.utime(apk_latest, (now - 1200, now - 1200))
            os.utime(gradle_apk, (now - 8 * 3600, now - 8 * 3600))

            (active_run / "meta.json").write_text(
                json.dumps({
                    "current_stage": "stage_d_verified",
                    "temp_paths": [str(reused_dir)],
                    "evidence": {"apk": str(apk_pinned)},
                }),
                encoding="utf-8",
            )

            # 2. Completed run with Stage 1 parallel sub-reports + preflight/start receipts
            done_run = state_root / "20261224-parallel-stage1"
            done_run.mkdir(parents=True)
            (done_run / "meta.json").write_text(json.dumps({"current_stage": "completed"}), encoding="utf-8")
            (done_run / "01-requirement-spec.md").write_text("# final spec\n", encoding="utf-8")
            (done_run / "01-jd-read-complete-solution.md").write_text("# solution\n", encoding="utf-8")
            (done_run / "01a-backend.md").write_text("# sub a\n", encoding="utf-8")
            (done_run / "01b-android.md").write_text("# sub b\n", encoding="utf-8")
            (done_run / "preflight.json").write_text("{}", encoding="utf-8")
            (done_run / "preflight-fix.json").write_text("{}", encoding="utf-8")
            (done_run / "impl-start.json").write_text("{}", encoding="utf-8")
            (done_run / "worker.start").write_text("pid", encoding="utf-8")
            (done_run / "worker.receipt").write_text("ok", encoding="utf-8")
            (done_run / "06-summary.md").write_text("# keep\n", encoding="utf-8")

            orig_art_limit = cleanup_run.HEAVY_ARTIFACT_PRUNE_BYTES
            orig_active_alert = cleanup_run.ACTIVE_SCRATCH_ALERT_BYTES
            try:
                cleanup_run.HEAVY_ARTIFACT_PRUNE_BYTES = 2048
                cleanup_run.ACTIVE_SCRATCH_ALERT_BYTES = 1024 * 1024  # verify >1 heavy artifact triggers alert alone

                # Batch dry-run detects 4 heavy artifacts inside reused dir, 2 prunable (r1 & r2), protecting r4-latest + r3-pinned + gradle build/
                batch_dry = cleanup_run.audit_state_root(
                    state_root,
                    older_than_days=0.0,
                    apply=False,
                    stage7=True,
                    prune_scratch_keep=1,
                    prune_scratch_min_age_hours=1.0,
                    jail_root=jail,
                )
                oversized = {o["name"]: o for o in batch_dry["scratch_audit"]["oversized_active_runs"]}
                self.assertIn("20261224-reused-build", oversized)
                self.assertEqual(oversized["20261224-reused-build"]["heavy_artifacts_count"], 4)
                self.assertEqual(oversized["20261224-reused-build"]["prunable_artifacts_count"], 2)

                # Apply single-run maintenance prune: deletes only r1 & r2; keeps r4-latest, r3-pinned, gradle build/ cache, and _tmp/
                single = cleanup_run.cleanup_run_dir(
                    active_run,
                    apply=True,
                    prune_scratch_keep=1,
                    prune_scratch_min_age_hours=1.0,
                    jail_root=jail,
                )
                self.assertEqual(single["deleted_entries"], 2)
                self.assertFalse(apk_old1.exists())
                self.assertFalse(apk_old2.exists())
                self.assertTrue(apk_pinned.exists())
                self.assertTrue(apk_latest.exists())
                self.assertTrue(gradle_apk.exists())
                self.assertTrue((active_run / "_tmp" / "live.snap.json").exists())

                # Stage 7 batch apply cleans 01a/01b/preflight/start/receipt while preserving 01-requirement-spec, 01-jd-read-complete-solution & 06-summary
                cleanup_run.audit_state_root(
                    state_root,
                    older_than_days=0.0,
                    apply=True,
                    stage7=True,
                    jail_root=jail,
                )
                self.assertFalse((done_run / "01a-backend.md").exists())
                self.assertFalse((done_run / "01b-android.md").exists())
                self.assertFalse((done_run / "preflight.json").exists())
                self.assertFalse((done_run / "preflight-fix.json").exists())
                self.assertFalse((done_run / "impl-start.json").exists())
                self.assertFalse((done_run / "worker.start").exists())
                self.assertFalse((done_run / "worker.receipt").exists())
                self.assertTrue((done_run / "01-requirement-spec.md").exists())
                self.assertTrue((done_run / "01-jd-read-complete-solution.md").exists())
                self.assertTrue((done_run / "06-summary.md").exists())
            finally:
                cleanup_run.HEAVY_ARTIFACT_PRUNE_BYTES = orig_art_limit
                cleanup_run.ACTIVE_SCRATCH_ALERT_BYTES = orig_active_alert

    def test_stage7_cleans_unregistered_run_scratch_and_extended_multi_round_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jail = root / "rd-scratch"

            done_run = root / "20261225-long-ohos-run"
            (done_run / "evidence").mkdir(parents=True)
            (done_run / "evidence" / "shot.png").write_bytes(b"png")

            # Unregistered leftovers inside /tmp/rd-scratch/<run_id>/ plus one registered child
            run_scratch = jail / done_run.name
            (run_scratch / "logs").mkdir(parents=True)
            (run_scratch / "logs" / "build.log").write_text("build output", encoding="utf-8")
            reg_apk = run_scratch / "candidate.hap"
            reg_apk.write_bytes(b"h" * 2048)

            # Sibling run scratch dir must never be touched
            sibling_scratch = jail / "20261225-other-active-run"
            sibling_scratch.mkdir(parents=True)
            (sibling_scratch / "keep.hap").write_bytes(b"k" * 1024)

            # Extended multi-round process reports + preserved final docs
            (done_run / "01-requirement-spec.md").write_text("# spec\n", encoding="utf-8")
            (done_run / "02-design-spec.md").write_text("# design\n", encoding="utf-8")
            (done_run / "02-code-fix-report.md").write_text("# fix\n", encoding="utf-8")
            (done_run / "03-tech-report.md").write_text("# tech\n", encoding="utf-8")
            (done_run / "06-summary.md").write_text("# summary\n", encoding="utf-8")
            (done_run / "07-final-delivery-report.md").write_text("# final\n", encoding="utf-8")
            (done_run / "07-formal-package-retest-report.md").write_text("# retest\n", encoding="utf-8")
            (done_run / "08-backend-signature-audit.md").write_text("# audit\n", encoding="utf-8")
            (done_run / "13r-bookmark-backend-review.md").write_text("# review\n", encoding="utf-8")
            (done_run / "19-qq-fg-device-retest-report.md").write_text("# final retest\n", encoding="utf-8")
            (done_run / "meta.json").write_text(
                json.dumps({
                    "current_stage": "completed",
                    "temp_paths": [str(reg_apk)],
                }),
                encoding="utf-8",
            )

            applied = cleanup_run.cleanup_run_dir(done_run, apply=True, stage7=True, jail_root=jail)
            self.assertGreater(applied["deleted_entries"], 0)
            # Full run scratch dir cleaned (including unregistered logs/), sibling intact
            self.assertFalse(run_scratch.exists())
            self.assertTrue((sibling_scratch / "keep.hap").exists())
            # Multi-round process reports cleaned
            self.assertFalse((done_run / "02-code-fix-report.md").exists())
            self.assertFalse((done_run / "03-tech-report.md").exists())
            self.assertFalse((done_run / "07-formal-package-retest-report.md").exists())
            self.assertFalse((done_run / "08-backend-signature-audit.md").exists())
            self.assertFalse((done_run / "13r-bookmark-backend-review.md").exists())
            self.assertFalse((done_run / "19-qq-fg-device-retest-report.md").exists())
            # Preserved specs, summary, final delivery report, evidence, meta
            self.assertTrue((done_run / "01-requirement-spec.md").exists())
            self.assertTrue((done_run / "02-design-spec.md").exists())
            self.assertTrue((done_run / "06-summary.md").exists())
            self.assertTrue((done_run / "07-final-delivery-report.md").exists())
            self.assertTrue((done_run / "evidence" / "shot.png").exists())
            self.assertTrue((done_run / "meta.json").exists())

    def test_stage7_cleans_unlettered_01_docs_redundant_xcresult_and_stale_stray_scratch_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "state"
            jail = Path(tmp) / "rd-scratch"
            jail.mkdir(parents=True)
            done_run = root / "20261226-xcresult-and-stage1"
            # Case A: redundant .xcresult with extracted sibling screenshots + large build log
            runner_dir = done_run / "evidence" / "ui-runner-1316"
            (runner_dir / "attachments").mkdir(parents=True)
            (runner_dir / "attachments" / "shot1.png").write_bytes(b"png-data")
            dup_xc = runner_dir / "uitests.xcresult" / "Data"
            dup_xc.mkdir(parents=True)
            (dup_xc / "blob0").write_bytes(b"x" * 2048)
            (runner_dir / "build-for-testing.log").write_bytes(b"L" * (1024 * 1024 + 16))
            # Case B: standalone .xcresult WITHOUT sibling screenshots must be preserved with warning
            solo_dir = done_run / "evidence" / "solo-runner"
            solo_xc = solo_dir / "only.xcresult" / "Data"
            solo_xc.mkdir(parents=True)
            (solo_xc / "blob0").write_bytes(b"y" * 1024)
            # Stage 1 unlettered process reports + preserved requirement spec / final solution doc
            (done_run / "01-stage1-investigation.md").write_text("# inv\n", encoding="utf-8")
            (done_run / "01-impact-analysis.md").write_text("# impact\n", encoding="utf-8")
            (done_run / "01-requirement-spec.md").write_text("# spec\n", encoding="utf-8")
            (done_run / "01-jd-read-complete-solution.md").write_text("# solution\n", encoding="utf-8")
            (done_run / "06-summary.md").write_text("# summary\n", encoding="utf-8")
            (done_run / "meta.json").write_text(json.dumps({"current_stage": "completed"}), encoding="utf-8")

            # Stray loose files directly under /tmp/rd-scratch/ (stale vs fresh) + unmatched dir
            stale_stray = jail / "zentao-6024-migration.patch"
            stale_stray.write_text("diff\n", encoding="utf-8")
            old_ts = time.time() - 30 * 3600
            os.utime(stale_stray, (old_ts, old_ts))
            fresh_stray = jail / "active.log"
            fresh_stray.write_text("fresh\n", encoding="utf-8")
            unmatched_dir = jail / "20261226-other-runtime-dir"
            unmatched_dir.mkdir(parents=True)
            (unmatched_dir / "keep.txt").write_text("keep", encoding="utf-8")
            os.utime(unmatched_dir / "keep.txt", (old_ts, old_ts))
            os.utime(unmatched_dir, (old_ts, old_ts))

            # Dry-run audit surfaces oversized log + both xcresult bundles + stray file eligibility
            dry = cleanup_run.audit_state_root(root, older_than_days=0.0, apply=False, stage7=True, jail_root=jail)
            self.assertEqual(len(dry["attention_runs"]), 1)
            att = dry["attention_runs"][0]
            self.assertEqual(len(att["oversized_evidence_bundles"]), 2)
            self.assertTrue(any(f["path"].endswith("build-for-testing.log") for f in att["oversized_files"]))
            scratch_by_name = {e["name"]: e for e in dry["scratch_audit"]["entries"]}
            self.assertEqual(scratch_by_name["zentao-6024-migration.patch"]["linked_stage"], "stray_file")
            self.assertTrue(scratch_by_name["zentao-6024-migration.patch"]["eligible_for_gc"])
            self.assertEqual(scratch_by_name["active.log"]["linked_stage"], "stray_file")
            self.assertFalse(scratch_by_name["active.log"]["eligible_for_gc"])
            self.assertEqual(scratch_by_name["20261226-other-runtime-dir"]["linked_stage"], "unmatched")
            self.assertFalse(scratch_by_name["20261226-other-runtime-dir"]["eligible_for_gc"])

            # Apply batch stage7 cleanup
            applied = cleanup_run.audit_state_root(root, older_than_days=0.0, apply=True, stage7=True, jail_root=jail)
            self.assertFalse((done_run / "01-stage1-investigation.md").exists())
            self.assertFalse((done_run / "01-impact-analysis.md").exists())
            self.assertTrue((done_run / "01-requirement-spec.md").exists())
            self.assertTrue((done_run / "01-jd-read-complete-solution.md").exists())
            self.assertTrue((done_run / "06-summary.md").exists())
            # Redundant xcresult removed while extracted PNG and build log remain intact
            self.assertFalse((runner_dir / "uitests.xcresult").exists())
            self.assertTrue((runner_dir / "attachments" / "shot1.png").exists())
            self.assertTrue((runner_dir / "build-for-testing.log").exists())
            # Standalone xcresult without sibling screenshots preserved with warning
            self.assertTrue((solo_dir / "only.xcresult").exists())
            self.assertTrue(any("only.xcresult" in w for w in applied["runs"][0]["warnings"]))
            # Stale stray file deleted; fresh stray file and unmatched directory untouched
            self.assertFalse(stale_stray.exists())
            self.assertTrue(fresh_stray.exists())
            self.assertTrue((unmatched_dir / "keep.txt").exists())

    def test_stage7_reclaims_all_xcresults_beyond_10_and_multi_module_docs_and_prunes_app_bundles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "state"
            jail = Path(tmp) / "rd-scratch"
            jail.mkdir(parents=True)
            run_dir = root / "20261228-multi-module-ios"
            ev_ios = run_dir / "evidence" / "ios" / "v7"
            ev_ios.mkdir(parents=True)
            (ev_ios / "01-home.png").write_bytes(b"png")

            # Create 14 redundant .xcresult bundles (exceeds previous [:10] truncation cap)
            for idx in range(14):
                xc = ev_ios / f"ios-qa-{idx:02d}.xcresult" / "Data"
                xc.mkdir(parents=True)
                (xc / "blob").write_bytes(b"x" * 1024)

            # Multi-module process docs that previously leaked past Stage 7 patterns
            for doc in (
                "01-ohos-port-plan.md",
                "03a-flutter-merge.md",
                "03d-ohos-port-build.md",
                "04a-flutter-merge.md",
                "04ra-review-flutter-ohos.md",
                "04rb-review-android-ios.md",
            ):
                (run_dir / doc).write_text("# process\n", encoding="utf-8")
            (run_dir / "01-requirement-spec.md").write_text("# spec\n", encoding="utf-8")
            (run_dir / "06-summary.md").write_text("# summary\n", encoding="utf-8")

            # Stacked macOS .app bundles inside /tmp/rd-scratch/<run_id>/
            run_scratch = jail / run_dir.name
            run_scratch.mkdir(parents=True)
            old_ts = time.time() - 3 * 3600
            mid_ts = time.time() - 2 * 3600
            new_ts = time.time() - 10

            def _make_app(name: str, mtime: float, size_mb: int = 52) -> Path:
                app = run_scratch / name
                app.mkdir(parents=True)
                bin_f = app / "AppBin"
                bin_f.write_bytes(b"A" * (size_mb * 1024 * 1024))
                os.utime(bin_f, (mtime, mtime))
                os.utime(app, (mtime, mtime))
                return app

            old_app = _make_app("candidate-ios-qa-v5.app", old_ts, size_mb=52)
            # >100MB meta-referenced .app (must be protected from BOTH dir-prune and artifact-prune!)
            ref_app = _make_app("candidate-ios-prod-v5.app", mid_ts, size_mb=105)
            new_app = _make_app("candidate-ios-qa-v7.app", new_ts, size_mb=52)

            (run_dir / "meta.json").write_text(
                json.dumps({
                    "current_stage": "gate4_pending",
                    "temp_paths": [str(run_scratch)],
                    "artifacts": {"ios_prod": {"path": str(ref_app)}},
                }),
                encoding="utf-8",
            )

            # Active run prune must delete superseded old_app while preserving newest new_app and meta-referenced ref_app
            pruned = cleanup_run.cleanup_run_dir(
                run_dir,
                apply=True,
                prune_scratch_keep=1,
                prune_scratch_min_age_hours=1.0,
                jail_root=jail,
            )
            self.assertFalse(old_app.exists(), pruned)
            self.assertTrue(ref_app.exists(), "meta-referenced .app bundle must be protected")
            self.assertTrue(new_app.exists(), "newest .app bundle must be protected")

            # Now close run and run Stage 7 cleanup: ALL 14 .xcresult + all multi-module process docs must be removed
            meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
            meta["current_stage"] = "completed"
            (run_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
            done = cleanup_run.cleanup_run_dir(run_dir, apply=True, stage7=True, jail_root=jail)
            self.assertEqual(list(ev_ios.glob("*.xcresult")), [], done)
            self.assertTrue((ev_ios / "01-home.png").exists())
            for doc in (
                "01-ohos-port-plan.md",
                "03a-flutter-merge.md",
                "03d-ohos-port-build.md",
                "04a-flutter-merge.md",
                "04ra-review-flutter-ohos.md",
                "04rb-review-android-ios.md",
            ):
                self.assertFalse((run_dir / doc).exists(), f"{doc} should be cleaned at Stage 7")
            self.assertTrue((run_dir / "01-requirement-spec.md").exists())
            self.assertTrue((run_dir / "06-summary.md").exists())


    def test_detects_redundant_derived_data_dirs_in_scratch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jail = root / "rd-scratch"
            run_dir = root / "20261229-dd-bloat"
            run_dir.mkdir(parents=True)
            (run_dir / "meta.json").write_text(json.dumps({"current_stage": "paused"}), encoding="utf-8")

            dd1 = jail / run_dir.name / "ios-dd-v5" / "Build" / "Products"
            dd2 = jail / run_dir.name / "ios-dd-v6" / "Build" / "Products"
            dd1.mkdir(parents=True)
            dd2.mkdir(parents=True)
            (dd1 / "a.bin").write_bytes(b"x" * 2048)
            (dd2 / "b.bin").write_bytes(b"y" * 2048)

            res = cleanup_run.cleanup_run_dir(run_dir, apply=False, jail_root=jail)
            self.assertEqual(len(res["redundant_derived_data_dirs"]), 2)
            self.assertTrue(any("Redundant DerivedData directories" in w for w in res["warnings"]))

    def test_stage7_cleans_xcode_auto_recordings_only_when_sibling_screenshots_exist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jail = root / "rd-scratch"
            run_dir = root / "20261230-auto-rec"
            ev_with_shots = run_dir / "evidence" / "ios" / "r1"
            ev_no_shots = run_dir / "evidence" / "ios" / "r2"
            ev_with_shots.mkdir(parents=True)
            ev_no_shots.mkdir(parents=True)
            (run_dir / "meta.json").write_text(json.dumps({"current_stage": "completed"}), encoding="utf-8")

            auto_rec_cleanable = ev_with_shots / "Screen_Recording_2026-12-30_at_01.17.42.mp4"
            auto_rec_cleanable.write_bytes(b"0" * (2 * 1024 * 1024))
            user_demo_video = ev_with_shots / "demo-flow.mp4"
            user_demo_video.write_bytes(b"1" * (2 * 1024 * 1024))
            (ev_with_shots / "01-home.png").write_bytes(b"\x89PNG\r\n\x1a\n")

            auto_rec_sole = ev_no_shots / "Screen_Recording_2026-12-30_at_02.00.00.mp4"
            auto_rec_sole.write_bytes(b"2" * (2 * 1024 * 1024))

            audit = cleanup_run.cleanup_run_dir(run_dir, apply=False, jail_root=jail)
            self.assertEqual(len(audit["oversized_evidence_recordings"]), 2)
            self.assertTrue(any("auto failure recording" in w for w in audit["warnings"]))

            done = cleanup_run.cleanup_run_dir(run_dir, apply=True, stage7=True, jail_root=jail)
            self.assertFalse(auto_rec_cleanable.exists(), done)
            self.assertTrue(user_demo_video.exists(), "user-named demo video must be preserved")
            self.assertTrue(auto_rec_sole.exists(), "recording without sibling screenshots must be preserved")
            self.assertTrue((ev_with_shots / "01-home.png").exists())

    def test_state_root_audit_flags_escaped_tmp_derived_data_without_deleting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / "state"
            state_root.mkdir()
            fake_tmp = root / "fake-tmp"
            jail = fake_tmp / "rd-scratch"
            jail.mkdir(parents=True)

            # Escaped DerivedData directly under /tmp (like /tmp/xthelper-codex-derived-data)
            escaped_dd = fake_tmp / "xthelper-codex-derived-data"
            (escaped_dd / "Build" / "Products").mkdir(parents=True)
            (escaped_dd / "Build" / "Products" / "app.bin").write_bytes(b"a" * 4096)

            # Unrelated directory under /tmp must not be reported
            unrelated = fake_tmp / "random-dir"
            unrelated.mkdir()

            res = cleanup_run.audit_state_root(
                state_root,
                apply=True,
                jail_root=jail,
                tmp_root=fake_tmp,
            )
            stray = res["stray_tmp_derived_data"]
            self.assertEqual(len(stray), 1)
            self.assertEqual(stray[0]["name"], "xthelper-codex-derived-data")
            # Must NEVER auto-delete out-of-jail directories even when apply=True
            self.assertTrue(escaped_dd.exists())

    def test_state_root_audit_flags_escaped_tmp_ipa_unpacks_without_deleting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / "state"
            state_root.mkdir()
            fake_tmp = root / "fake-tmp"
            jail = fake_tmp / "rd-scratch"
            jail.mkdir(parents=True)

            # In-jail IPA unpack must NOT be flagged as stray
            in_jail = jail / "run-1" / "Payload" / "InJail.app"
            in_jail.mkdir(parents=True)
            (in_jail / "Info.plist").write_bytes(b"ok")

            # Direct /tmp/Payload/*.app unpack residual
            root_payload = fake_tmp / "Payload" / "RootApp.app"
            root_payload.mkdir(parents=True)
            (root_payload / "bin").write_bytes(b"x" * 2048)

            # Nested /tmp/<dir>/Payload/*.app unpack residual (e.g. /tmp/r2ipa.07lRWQ)
            nested_ipa = fake_tmp / "r2ipa.07lRWQ"
            nested_app = nested_ipa / "Payload" / "xthelper.app"
            nested_app.mkdir(parents=True)
            (nested_app / "bin").write_bytes(b"y" * 8192)

            # Empty Payload without .app must NOT be flagged
            empty_payload = fake_tmp / "not-an-ipa" / "Payload"
            empty_payload.mkdir(parents=True)
            (empty_payload / "readme.txt").write_text("hi", encoding="utf-8")

            res = cleanup_run.audit_state_root(
                state_root,
                apply=True,
                jail_root=jail,
                tmp_root=fake_tmp,
            )
            stray = res["stray_tmp_ipa_unpacks"]
            self.assertEqual([item["name"] for item in stray], ["r2ipa.07lRWQ", "Payload"])
            self.assertEqual(stray[0]["app_bundles"], ["xthelper.app"])
            self.assertEqual(stray[1]["app_bundles"], ["RootApp.app"])
            # Must NEVER auto-delete out-of-jail directories even when apply=True
            self.assertTrue(root_payload.exists())
            self.assertTrue(nested_ipa.exists())


if __name__ == "__main__":
    unittest.main()
