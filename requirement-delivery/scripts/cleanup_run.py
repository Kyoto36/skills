#!/usr/bin/env python3
"""Zero-Token safe cleanup & retention audit for `requirement-delivery` run directories.

Enforces the 3-Layer Cleanup safety boundaries without touching business repos or
unintegrated worktrees:
- Dry-run by default; pass `--apply` to delete.
- Never removes non-empty `_tmp/shards/` or `_tmp/combo-workspaces/` (use `combo_workspace.py cleanup` first).
- Only deletes `meta.json.temp_paths` entries strictly jailed under `/tmp/rd-scratch/`.
- Batch mode (`--state-root`) only cleans `completed` / `aborted` runs older than `--older-than-days`;
  active, paused, or `meta.json`-less runs are reported in `warnings` and never touched.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROTECTED_TMP_SUBDIRS = {"shards", "combo-workspaces"}
SKIP_STATE_ROOT_DIRS = {"scripts", "device-locks"}
TERMINAL_STAGES = {"completed", "aborted"}
OVERSIZED_THRESHOLD_BYTES = 5 * 1024 * 1024
OVERSIZED_TMP_DIR_BYTES = 50 * 1024 * 1024
OVERSIZED_RUN_BYTES = 50 * 1024 * 1024
WORKTREE_CACHE_BYTES = 100 * 1024 * 1024
META_BLOAT_THRESHOLD_BYTES = 16 * 1024
OVERSIZED_EXTENSIONS = {".apk", ".ipa", ".hap", ".bin", ".pftrace", ".zip", ".tar", ".gz", ".dmg", ".xlsx"}
WORKTREE_BUILD_CACHE_NAMES = {"build", ".gradle", ".dart_tool", "DerivedData", "oh_modules", "node_modules", "Pods", "target"}
# Pure local compiler/build outputs safe to purge on demand via `--clean-build-caches`
# (excludes package caches like node_modules/Pods/oh_modules that may require network re-fetch).
CLEANABLE_WORKTREE_BUILD_CACHE_NAMES = {"build", ".gradle", ".dart_tool", "DerivedData", "target"}
STAGE7_PROCESS_SUFFIXES = (".pftrace", ".pftrace.gz", ".log")

STAGE7_PROCESS_EXACT = {
    "01-delivery-brief.md",
    "02-tech-design.md",
    "02a-design-spec.md",
    "02d-interface-contract.md",
    "03-test-cases.md",
    "task-graph.json",
    "design-baseline.json",
}
STAGE7_PROCESS_PATTERNS = [
    re.compile(r"^02-phase\d+-design\.md$"),
    re.compile(r"^04(?:r)?-.*\.md$"),
    re.compile(r"^05[a-z]?-.*\.md$"),
    re.compile(r"^06[a-z]?-.*\.md$"),
    re.compile(r"^07-(?:prep|device|fix|impl|review|edge)-.*\.md$"),
    re.compile(r"^08(?:r)?-(?:prep|device|fix|impl|review)-.*\.md$"),
]


def _scratch_jail_root() -> Path:
    return Path("/tmp/rd-scratch").resolve()


def _is_within_jail(target: Path, jail_root: Path) -> bool:
    try:
        resolved = target.expanduser().resolve()
    except OSError:
        return False
    if resolved == jail_root:
        return False
    try:
        resolved.relative_to(jail_root)
        return True
    except ValueError:
        return False


def _path_size_and_count(path: Path) -> Tuple[int, int]:
    if path.is_symlink():
        try:
            return path.lstat().st_size, 1
        except OSError:
            return 0, 0
    if path.is_file():
        try:
            return path.stat().st_size, 1
        except OSError:
            return 0, 0
    total_size = 0
    total_files = 0
    if path.is_dir():
        for root, dirs, files in os.walk(path, followlinks=False):
            for name in files:
                fp = Path(root) / name
                try:
                    total_size += fp.lstat().st_size
                    total_files += 1
                except OSError:
                    pass
            for name in dirs:
                dp = Path(root) / name
                if dp.is_symlink():
                    try:
                        total_size += dp.lstat().st_size
                        total_files += 1
                    except OSError:
                        pass
    return total_size, total_files


def _dir_newest_mtime(path: Path) -> float:
    newest = 0.0
    try:
        newest = path.stat().st_mtime
    except OSError:
        pass
    if path.is_dir():
        for root, _, files in os.walk(path, followlinks=False):
            for name in files:
                try:
                    mt = (Path(root) / name).lstat().st_mtime
                    if mt > newest:
                        newest = mt
                except OSError:
                    pass
    return newest


def _read_meta(run_dir: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    mf = run_dir / "meta.json"
    if not mf.is_file():
        return None, None
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None, "meta_invalid_json_type"
        return data, None
    except Exception as exc:
        return None, f"meta_read_error: {exc}"


def _is_stage7_process_file(name: str) -> bool:
    if name in STAGE7_PROCESS_EXACT:
        return True
    low = name.lower()
    if any(low.endswith(suf) for suf in STAGE7_PROCESS_SUFFIXES):
        return True
    return any(pat.match(name) for pat in STAGE7_PROCESS_PATTERNS)


def _find_oversized_files(run_dir: Path) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    for root, dirs, files in os.walk(run_dir, followlinks=False):
        # Skip nested worktrees to keep scan fast and bounded
        dirs[:] = [d for d in dirs if d not in PROTECTED_TMP_SUBDIRS]
        for name in files:
            fp = Path(root) / name
            try:
                sz = fp.lstat().st_size
            except OSError:
                continue
            if sz >= OVERSIZED_THRESHOLD_BYTES or (
                fp.suffix.lower() in OVERSIZED_EXTENSIONS and sz >= 1024 * 1024
            ):
                found.append({
                    "path": str(fp.relative_to(run_dir)),
                    "size_bytes": sz,
                    "size_mb": round(sz / (1024 * 1024), 2),
                })
    found.sort(key=lambda x: x["size_bytes"], reverse=True)
    return found[:10]


def _has_git_tracked_files(target_dir: Path) -> bool:
    """Return True if target_dir lies inside a git repo and contains any tracked files (safety guard)."""
    try:
        top = subprocess.run(
            ["git", "-C", str(target_dir.parent), "rev-parse", "--show-toplevel"],
            stdin=subprocess.DEVNULL,
            text=True,
            capture_output=True,
            timeout=5,
        )
        if top.returncode != 0 or not top.stdout.strip():
            return False
        repo_root = Path(top.stdout.strip()).resolve()
        rel = target_dir.resolve().relative_to(repo_root)
        listed = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files", "--", str(rel)],
            stdin=subprocess.DEVNULL,
            text=True,
            capture_output=True,
            timeout=10,
        )
        if listed.returncode != 0:
            return True  # Fail safe when git inspection errors
        return bool(listed.stdout.strip())
    except Exception:
        return False


def _find_worktree_build_caches(
    run_dir: Path,
    *,
    min_bytes: Optional[int] = None,
    cleanable_only: bool = False,
) -> List[Dict[str, Any]]:
    """Locate build/cache subdirs inside protected worktree containers (`_tmp/shards` & `_tmp/combo-workspaces`)."""
    tmp_dir = run_dir / "_tmp"
    if not tmp_dir.is_dir():
        return []
    threshold = WORKTREE_CACHE_BYTES if min_bytes is None else max(0, min_bytes)
    allowed_names = CLEANABLE_WORKTREE_BUILD_CACHE_NAMES if cleanable_only else WORKTREE_BUILD_CACHE_NAMES
    found: List[Dict[str, Any]] = []
    for container_name in sorted(PROTECTED_TMP_SUBDIRS):
        container = tmp_dir / container_name
        if not container.is_dir() or container.is_symlink():
            continue
        base_depth = len(container.parts)
        for root, dirs, _ in os.walk(container, followlinks=False):
            root_path = Path(root)
            rel_depth = len(root_path.parts) - base_depth
            if rel_depth >= 4:
                dirs[:] = []
                continue
            keep_dirs: List[str] = []
            for d in sorted(dirs):
                if d == ".git":
                    continue
                dp = root_path / d
                if dp.is_symlink():
                    continue
                if d in WORKTREE_BUILD_CACHE_NAMES:
                    if d in allowed_names:
                        sz, cnt = _path_size_and_count(dp)
                        if sz >= threshold:
                            found.append({
                                "path": str(dp.relative_to(run_dir)),
                                "abs_path": str(dp),
                                "size_bytes": sz,
                                "size_mb": round(sz / (1024 * 1024), 2),
                                "file_count": cnt,
                            })
                    continue
                keep_dirs.append(d)
            dirs[:] = keep_dirs
    found.sort(key=lambda x: x["size_bytes"], reverse=True)
    return found[:20 if cleanable_only else 10]


def _find_oversized_tmp_dirs(run_dir: Path) -> List[Dict[str, Any]]:
    tmp_dir = run_dir / "_tmp"
    if not tmp_dir.is_dir():
        return []
    found: List[Dict[str, Any]] = []
    for entry in sorted(tmp_dir.iterdir()):
        if not entry.is_dir() or entry.is_symlink() or entry.name in PROTECTED_TMP_SUBDIRS:
            continue
        sz, cnt = _path_size_and_count(entry)
        if sz >= OVERSIZED_TMP_DIR_BYTES:
            found.append({
                "path": str(entry.relative_to(run_dir)),
                "size_bytes": sz,
                "size_mb": round(sz / (1024 * 1024), 2),
                "file_count": cnt,
            })
    found.sort(key=lambda x: x["size_bytes"], reverse=True)
    return found[:10]


def _delete_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def cleanup_run_dir(
    run_dir: Path,
    *,
    apply: bool = False,
    stage7: bool = False,
    force: bool = False,
    clean_build_caches: bool = False,
    only_build_caches: bool = False,
    jail_root: Optional[Path] = None,
) -> Dict[str, Any]:
    run_dir = run_dir.expanduser().resolve()
    effective_jail = (jail_root or _scratch_jail_root()).resolve()
    meta, meta_err = _read_meta(run_dir)
    meta_file = run_dir / "meta.json"
    meta_size_bytes = 0
    if meta_file.is_file():
        try:
            meta_size_bytes = meta_file.stat().st_size
        except OSError:
            meta_size_bytes = 0
    meta_size_kb = round(meta_size_bytes / 1024.0, 2)
    meta_bloated = meta_size_bytes > META_BLOAT_THRESHOLD_BYTES
    stage = str(meta.get("current_stage", "unknown")) if meta else "missing"

    warnings: List[str] = []
    if meta_err:
        warnings.append(meta_err)
    elif meta is None:
        warnings.append("meta.json missing; lifecycle stage unknown.")
    if meta_bloated:
        warnings.append(
            f"meta.json bloated ({meta_size_kb} KB > {META_BLOAT_THRESHOLD_BYTES // 1024} KB); "
            "fold completed phase details into phase-history/<phase>.json to prevent orchestrator token burn."
        )

    planned: List[Dict[str, Any]] = []
    preserved_worktrees: List[str] = []

    # 1. Inspect `_tmp/` (never touch non-empty shards/combo-workspaces)
    tmp_dir = run_dir / "_tmp"
    if tmp_dir.is_dir():
        for entry in sorted(tmp_dir.iterdir()):
            if entry.name in PROTECTED_TMP_SUBDIRS and entry.is_dir() and not entry.is_symlink():
                if any(entry.iterdir()):
                    preserved_worktrees.append(str(entry.relative_to(run_dir)))
                    warnings.append(
                        f"Preserved non-empty {entry.relative_to(run_dir)} (run combo_workspace.py cleanup or git worktree remove first)."
                    )
                    continue
            if only_build_caches:
                continue
            sz, cnt = _path_size_and_count(entry)
            planned.append({
                "layer": "tmp",
                "path": str(entry),
                "rel_path": str(entry.relative_to(run_dir)),
                "size_bytes": sz,
                "file_count": cnt,
            })

    # 2. Inspect Layer-2 `meta.json.temp_paths` (strictly jailed to /tmp/rd-scratch/)
    if not only_build_caches and meta and isinstance(meta.get("temp_paths"), list):
        for raw_tp in meta["temp_paths"]:
            if not isinstance(raw_tp, str) or not raw_tp.strip():
                continue
            tp = Path(raw_tp)
            if not _is_within_jail(tp, effective_jail):
                warnings.append(f"Skipped temp_path outside {effective_jail}: {raw_tp}")
                continue
            if tp.exists() or tp.is_symlink():
                sz, cnt = _path_size_and_count(tp)
                planned.append({
                    "layer": "temp_paths",
                    "path": str(tp.resolve()),
                    "rel_path": raw_tp,
                    "size_bytes": sz,
                    "file_count": cnt,
                })

    # 3. Inspect Layer-3 process docs/traces when `--stage7` is requested
    if stage7 and not only_build_caches:
        if stage not in TERMINAL_STAGES and not force:
            warnings.append(
                f"Skipped --stage7 process-doc cleanup because current_stage={stage!r} (expected completed/aborted or --force)."
            )
        else:
            for entry in sorted(run_dir.iterdir()):
                if entry.is_file() and _is_stage7_process_file(entry.name):
                    sz, cnt = _path_size_and_count(entry)
                    planned.append({
                        "layer": "stage7_process_doc",
                        "path": str(entry),
                        "rel_path": entry.name,
                        "size_bytes": sz,
                        "file_count": cnt,
                    })

    # 4. Opt-in regenerable build-cache cleanup inside protected worktrees (`--clean-build-caches`)
    if clean_build_caches:
        for cache in _find_worktree_build_caches(run_dir, min_bytes=0, cleanable_only=True):
            cache_path = Path(cache["abs_path"])
            if _has_git_tracked_files(cache_path):
                warnings.append(f"Skipped build cache containing git-tracked files: {cache['path']}")
                continue
            planned.append({
                "layer": "worktree_build_cache",
                "path": str(cache_path),
                "rel_path": cache["path"],
                "size_bytes": cache["size_bytes"],
                "file_count": cache["file_count"],
            })

    reclaimable_bytes = sum(item["size_bytes"] for item in planned)
    reclaimable_files = sum(item["file_count"] for item in planned)
    deleted_count = 0
    deleted_bytes = 0

    if apply:
        for item in planned:
            target = Path(item["path"])
            if target.exists() or target.is_symlink():
                _delete_path(target)
                deleted_count += 1
                deleted_bytes += item["size_bytes"]
        # Remove `_tmp` itself if now completely empty
        if tmp_dir.is_dir() and not any(tmp_dir.iterdir()):
            try:
                tmp_dir.rmdir()
            except OSError:
                pass

    worktree_build_caches = [
        {k: v for k, v in c.items() if k != "abs_path"}
        for c in _find_worktree_build_caches(run_dir)
    ]
    if worktree_build_caches:
        total_cache_mb = round(sum(c["size_bytes"] for c in worktree_build_caches) / (1024 * 1024), 2)
        warnings.append(
            f"Heavy build caches inside protected worktrees ({total_cache_mb} MB across {len(worktree_build_caches)} dir(s)); "
            "re-run with --clean-build-caches --apply or run combo_workspace.py cleanup when safe."
        )

    return {
        "event": "cleanup_run",
        "run_dir": str(run_dir),
        "meta_stage": stage,
        "meta_size_bytes": meta_size_bytes,
        "meta_size_kb": meta_size_kb,
        "meta_bloated": meta_bloated,
        "apply": apply,
        "stage7": stage7,
        "clean_build_caches": clean_build_caches,
        "planned_count": len(planned),
        "reclaimable_bytes": reclaimable_bytes,
        "reclaimable_mb": round(reclaimable_bytes / (1024 * 1024), 2),
        "reclaimable_files": reclaimable_files,
        "deleted_entries": deleted_count,
        "deleted_bytes": deleted_bytes,
        "deleted_mb": round(deleted_bytes / (1024 * 1024), 2),
        "preserved_worktrees": preserved_worktrees,
        "oversized_files": _find_oversized_files(run_dir) if not apply else [],
        "oversized_tmp_dirs": _find_oversized_tmp_dirs(run_dir) if not apply else [],
        "worktree_build_caches": worktree_build_caches,
        "warnings": warnings,
        "planned_items": [item["rel_path"] for item in planned[:40]],
    }


def _audit_scratch_jail(
    jail_root: Path,
    run_stages: Dict[str, str],
    *,
    now: float,
    min_age_seconds: float,
    apply: bool,
) -> Dict[str, Any]:
    """Audit `/tmp/rd-scratch`; only auto-GC entries matched to terminal runs in this state_root."""
    entries: List[Dict[str, Any]] = []
    total_bytes = 0
    reclaimable_bytes = 0
    deleted_bytes = 0
    deleted_entries = 0
    if jail_root.is_dir():
        for entry in sorted(jail_root.iterdir()):
            if entry.name.startswith(".") or not _is_within_jail(entry, jail_root):
                continue
            sz, cnt = _path_size_and_count(entry)
            total_bytes += sz
            newest = _dir_newest_mtime(entry)
            age_s = max(0.0, now - newest) if newest else 0.0
            age_days = round(age_s / 86400.0, 2)
            linked_stage = run_stages.get(entry.name, "unmatched")
            eligible = linked_stage in TERMINAL_STAGES and age_s >= min_age_seconds
            deleted = False
            if eligible:
                reclaimable_bytes += sz
                if apply:
                    _delete_path(entry)
                    deleted = True
                    deleted_bytes += sz
                    deleted_entries += 1
            entries.append({
                "name": entry.name,
                "path": str(entry),
                "linked_stage": linked_stage,
                "size_mb": round(sz / (1024 * 1024), 2),
                "file_count": cnt,
                "age_days": age_days,
                "eligible_for_gc": eligible,
                "deleted": deleted,
            })
    entries.sort(key=lambda x: x["size_mb"], reverse=True)
    return {
        "jail_root": str(jail_root),
        "entry_count": len(entries),
        "total_size_mb": round(total_bytes / (1024 * 1024), 2),
        "reclaimable_mb": round(reclaimable_bytes / (1024 * 1024), 2),
        "deleted_entries": deleted_entries,
        "deleted_mb": round(deleted_bytes / (1024 * 1024), 2),
        "entries": entries[:20],
    }


def audit_state_root(
    state_root: Path,
    *,
    older_than_days: float = 3.0,
    apply: bool = False,
    stage7: bool = False,
    clean_build_caches: bool = False,
    jail_root: Optional[Path] = None,
) -> Dict[str, Any]:
    state_root = state_root.expanduser().resolve()
    effective_jail = (jail_root or _scratch_jail_root()).resolve()
    now = time.time()
    min_age_seconds = max(0.0, older_than_days) * 86400.0

    runs: List[Dict[str, Any]] = []
    run_stages: Dict[str, str] = {}
    total_bytes = 0
    total_reclaimable = 0
    total_deleted = 0
    attention_runs: List[Dict[str, Any]] = []

    if state_root.is_dir():
        for entry in sorted(state_root.iterdir()):
            if not entry.is_dir() or entry.name.startswith(".") or entry.name in SKIP_STATE_ROOT_DIRS:
                continue
            run_sz, run_cnt = _path_size_and_count(entry)
            total_bytes += run_sz
            newest = _dir_newest_mtime(entry)
            age_days = round(max(0.0, (now - newest) / 86400.0), 2) if newest else 0.0
            meta, _ = _read_meta(entry)
            stage = str(meta.get("current_stage", "unknown")) if meta else "missing"
            run_stages[entry.name] = stage
            eligible = stage in TERMINAL_STAGES and (now - newest) >= min_age_seconds

            only_caches_for_run = bool(clean_build_caches and not eligible)
            res = cleanup_run_dir(
                entry,
                apply=(apply and (eligible or clean_build_caches)),
                stage7=(stage7 and eligible),
                clean_build_caches=clean_build_caches,
                only_build_caches=only_caches_for_run,
                jail_root=effective_jail,
            )
            res["run_size_mb"] = round(run_sz / (1024 * 1024), 2)
            res["run_file_count"] = run_cnt
            res["age_days"] = age_days
            res["eligible_for_batch_gc"] = eligible

            if eligible or clean_build_caches:
                total_reclaimable += res["reclaimable_bytes"]
                total_deleted += res["deleted_bytes"]
            needs_attention = (
                stage == "missing"
                or bool(res["preserved_worktrees"])
                or bool(res["meta_bloated"])
                or bool(res["oversized_tmp_dirs"])
                or bool(res["oversized_files"])
                or bool(res["worktree_build_caches"])
                or (not eligible and res["reclaimable_bytes"] >= OVERSIZED_THRESHOLD_BYTES)
                or (stage in TERMINAL_STAGES and run_sz >= OVERSIZED_RUN_BYTES)
            )
            if needs_attention:
                attention_runs.append({
                    "run": entry.name,
                    "meta_stage": stage,
                    "meta_size_kb": res["meta_size_kb"],
                    "meta_bloated": res["meta_bloated"],
                    "run_size_mb": res["run_size_mb"],
                    "tmp_reclaimable_mb": res["reclaimable_mb"],
                    "preserved_worktrees": res["preserved_worktrees"],
                    "oversized_files": res["oversized_files"][:3],
                    "oversized_tmp_dirs": res["oversized_tmp_dirs"][:3],
                    "worktree_build_caches": res["worktree_build_caches"][:3],
                })
            runs.append({
                "run": entry.name,
                "meta_stage": stage,
                "meta_size_kb": res["meta_size_kb"],
                "meta_bloated": res["meta_bloated"],
                "age_days": age_days,
                "run_size_mb": res["run_size_mb"],
                "reclaimable_mb": res["reclaimable_mb"],
                "deleted_mb": res["deleted_mb"],
                "eligible_for_batch_gc": eligible,
                "warnings": res["warnings"],
            })

    scratch_audit = _audit_scratch_jail(
        effective_jail,
        run_stages,
        now=now,
        min_age_seconds=min_age_seconds,
        apply=apply,
    )

    return {
        "event": "cleanup_state_root",
        "state_root": str(state_root),
        "apply": apply,
        "clean_build_caches": clean_build_caches,
        "older_than_days": older_than_days,
        "run_count": len(runs),
        "total_size_mb": round(total_bytes / (1024 * 1024), 2),
        "eligible_reclaimable_mb": round(total_reclaimable / (1024 * 1024), 2),
        "deleted_mb": round(total_deleted / (1024 * 1024), 2),
        "scratch_audit": scratch_audit,
        "attention_runs": attention_runs,
        "runs": runs,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Safe dry-run-by-default cleanup and retention audit for requirement-delivery run directories."
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--run-dir", help="Single <run_dir> to clean (Layer 2 + _tmp/, optional --stage7).")
    target.add_argument("--state-root", help="Parent state directory containing multiple <run_dir> folders.")
    parser.add_argument("--apply", action="store_true", help="Actually delete planned files (default: dry-run).")
    parser.add_argument("--stage7", action="store_true", help="Also remove Layer-3 process docs/traces/logs for terminal runs.")
    parser.add_argument("--clean-build-caches", action="store_true", help="Opt-in: also remove regenerable untracked compiler caches (build/.gradle/.dart_tool/DerivedData/target) inside protected worktrees.")
    parser.add_argument("--force", action="store_true", help="Allow --stage7 even when meta.json is missing/non-terminal (single --run-dir only).")
    parser.add_argument("--older-than-days", type=float, default=3.0, help="Batch GC age threshold in days (default: 3.0).")
    args = parser.parse_args(argv)

    if args.run_dir:
        res = cleanup_run_dir(
            Path(args.run_dir),
            apply=args.apply,
            stage7=args.stage7,
            force=args.force,
            clean_build_caches=args.clean_build_caches,
        )
    else:
        res = audit_state_root(
            Path(args.state_root),
            older_than_days=args.older_than_days,
            apply=args.apply,
            stage7=args.stage7,
            clean_build_caches=args.clean_build_caches,
        )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
