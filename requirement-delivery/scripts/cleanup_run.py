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
SKIP_STATE_ROOT_DIRS = {"scripts", "device-locks", "repo-gotchas"}
TERMINAL_STAGES = {"completed", "aborted"}
OVERSIZED_THRESHOLD_BYTES = 5 * 1024 * 1024
OVERSIZED_TMP_DIR_BYTES = 50 * 1024 * 1024
OVERSIZED_RUN_BYTES = 50 * 1024 * 1024
WORKTREE_CACHE_BYTES = 100 * 1024 * 1024
META_BLOAT_THRESHOLD_BYTES = 16 * 1024
ACTIVE_SCRATCH_ALERT_BYTES = 500 * 1024 * 1024
ORPHAN_SCRATCH_ALERT_BYTES = 50 * 1024 * 1024
HEAVY_SCRATCH_PRUNE_BYTES = 100 * 1024 * 1024
HEAVY_ARTIFACT_PRUNE_BYTES = 50 * 1024 * 1024
OVERSIZED_EXTENSIONS = {".apk", ".ipa", ".hap", ".bin", ".pftrace", ".zip", ".tar", ".gz", ".dmg", ".xlsx", ".log"}
EVIDENCE_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
SCRATCH_ARTIFACT_EXTENSIONS = {".apk", ".ipa", ".hap", ".aab", ".bin", ".dmg", ".zip"}
SCRATCH_ARTIFACT_BUNDLE_EXTENSIONS = {".app"}
SCRATCH_ARTIFACT_SKIP_DIRS = {".git", "build", ".gradle", ".dart_tool", "DerivedData", "node_modules", "Pods", "oh_modules", "target"}
WORKTREE_BUILD_CACHE_NAMES = {"build", ".gradle", ".dart_tool", "DerivedData", "oh_modules", "node_modules", "Pods", "target"}
# Pure local compiler/build outputs safe to purge on demand via `--clean-build-caches`
# (excludes package caches like node_modules/Pods/oh_modules that may require network re-fetch).
CLEANABLE_WORKTREE_BUILD_CACHE_NAMES = {"build", ".gradle", ".dart_tool", "DerivedData", "target"}
STAGE7_PROCESS_SUFFIXES = (".pftrace", ".pftrace.gz", ".log", ".start", ".receipt")
STAGE7_PRESERVE_EXACT = {
    "01-requirement-spec.md",
    "06-summary.md",
    "07-final-delivery-report.md",
}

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
    re.compile(r"^01[a-z]-.*\.md$"),
    re.compile(r"^01-.*(?:investigation|impact-analysis|root-cause|audit|scan|report|notes|triage|plan)\.md$"),
    re.compile(r"^02-phase\d+-design\.md$"),
    re.compile(r"^0[23][a-z]?-.*-(?:report|audit|diff|log|notes|review|fix|impl|prep|merge|build|plan)\.md$"),
    re.compile(r"^04(?:r)?[a-z]?-.*\.md$"),
    re.compile(r"^05[a-z]?-.*\.md$"),
    re.compile(r"^06[a-z]?-.*\.md$"),
    re.compile(r"^07-(?:prep|device|fix|impl|review|edge)-.*\.md$"),
    re.compile(r"^08(?:r)?-(?:prep|device|fix|impl|review)-.*\.md$"),
    re.compile(r"^(?:0[7-9]|[1-9]\d)[a-z]?(?:r)?-.*-(?:report|audit|diff|log|notes|retest|review|fix|impl|prep)\.md$"),
    re.compile(r"^(?:audit-[^/]+|[^/]+-audit|[^/]+-pre|preflight(?:-[^/]+)?|[^/]+-start|[^/]+[.-]snap|readonly)\.json$"),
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


def _inspect_meta_stage(meta: Optional[Dict[str, Any]]) -> Tuple[str, bool, Optional[str]]:
    """Return (stage, schema_drift, drift_warning). Never promotes non-canonical status to terminal for GC."""
    if meta is None:
        return "missing", False, None
    has_current = "current_stage" in meta
    raw_current = meta.get("current_stage")
    if isinstance(raw_current, str) and raw_current.strip():
        return raw_current.strip(), False, None
    alt_parts: List[str] = []
    if has_current and raw_current is not None and not isinstance(raw_current, str):
        alt_parts.append(f"current_stage={raw_current!r}")
    if meta.get("stage") is not None:
        alt_parts.append(f"stage={meta.get('stage')!r}")
    if meta.get("status") is not None:
        alt_parts.append(f"status={meta.get('status')!r}")
    if has_current and raw_current is not None and not isinstance(raw_current, str):
        hint = ", ".join(alt_parts)
        return (
            "unknown",
            True,
            f"meta.json schema drift: non-string 'current_stage' ({hint}); normalize 'current_stage' to canonical string (e.g. 'completed') so lifecycle GC works reliably.",
        )
    if alt_parts:
        hint = ", ".join(alt_parts)
        return (
            "unknown",
            True,
            f"meta.json schema drift: missing canonical 'current_stage' (found {hint}); normalize to 'current_stage' so lifecycle GC works reliably.",
        )
    return (
        "unknown",
        True,
        "meta.json schema drift: missing canonical 'current_stage' field.",
    )


def _find_meta_top_keys(meta: Optional[Dict[str, Any]], limit: int = 3) -> List[Dict[str, Any]]:
    """Locate the heaviest top-level keys (drilling into dict children > 2 KB) inside a bloated meta.json."""
    if not isinstance(meta, dict):
        return []
    entries: List[Tuple[int, str]] = []
    for k, v in meta.items():
        raw_len = len(json.dumps(v, ensure_ascii=False).encode("utf-8"))
        if isinstance(v, dict) and raw_len >= 2048:
            for sk, sv in v.items():
                sub_len = len(json.dumps(sv, ensure_ascii=False).encode("utf-8"))
                entries.append((sub_len, f"{k}.{sk}"))
        else:
            entries.append((raw_len, str(k)))
    entries.sort(key=lambda x: x[0], reverse=True)
    return [
        {"key": key, "size_kb": round(sz / 1024.0, 2)}
        for sz, key in entries[:limit]
        if sz >= 1024
    ]


def _inspect_run_scratch_entries(
    run_id: str,
    jail_root: Path,
    registered_temp_paths: List[str],
    *,
    now: float,
) -> List[Dict[str, Any]]:
    """List direct children under `/tmp/rd-scratch/<run_id>/` with size, age, and registration state."""
    run_scratch = jail_root / run_id
    if not run_scratch.is_dir() or run_scratch.is_symlink() or not _is_within_jail(run_scratch, jail_root):
        return []
    reg_resolved: List[Path] = []
    for raw in registered_temp_paths:
        if isinstance(raw, str) and raw.strip():
            try:
                reg_resolved.append(Path(raw).expanduser().resolve())
            except OSError:
                pass
    items: List[Dict[str, Any]] = []
    for child in sorted(run_scratch.iterdir()):
        if child.name.startswith(".") or not _is_within_jail(child, jail_root):
            continue
        sz, cnt = _path_size_and_count(child)
        newest = _dir_newest_mtime(child)
        age_hours = round(max(0.0, (now - newest) / 3600.0), 2) if newest else 0.0
        try:
            child_res = child.resolve()
        except OSError:
            child_res = child
        registered = any(
            child_res == rp or str(child_res).startswith(str(rp) + os.sep)
            for rp in reg_resolved
        )
        items.append({
            "name": child.name,
            "path": str(child),
            "size_bytes": sz,
            "size_mb": round(sz / (1024 * 1024), 2),
            "file_count": cnt,
            "newest_mtime": newest,
            "age_hours": age_hours,
            "registered_in_meta": registered,
        })
    return items


DERIVED_DATA_NAME_RE = re.compile(r"(?:^|[-_])(?:dd|derived|deriveddata)(?:$|[-_])", re.IGNORECASE)


def _find_redundant_derived_data_dirs(scratch_entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Detect >=2 DerivedData-like directories inside one `/tmp/rd-scratch/<run_id>/`."""
    dd_dirs: List[Dict[str, Any]] = []
    for entry in scratch_entries:
        p = Path(entry["path"])
        if not p.is_dir() or p.is_symlink():
            continue
        is_dd = (
            (p / "Build" / "Products").is_dir()
            or (p / "ModuleCache.noindex").is_dir()
            or (p / "Index.noindex").is_dir()
            or bool(DERIVED_DATA_NAME_RE.search(entry["name"]))
        )
        if is_dd:
            dd_dirs.append({
                "name": entry["name"],
                "path": entry["path"],
                "size_mb": entry["size_mb"],
            })
    dd_dirs.sort(key=lambda x: x["size_mb"], reverse=True)
    return dd_dirs if len(dd_dirs) >= 2 else []


def _is_protected_by_meta(entry_path: Path, protected_paths: set[Path]) -> bool:
    if not protected_paths:
        return False
    try:
        res = entry_path.resolve()
    except OSError:
        res = entry_path
    res_prefix = str(res) + os.sep
    for prot in protected_paths:
        if prot == res or str(prot).startswith(res_prefix):
            return True
    return False


def _plan_scratch_prune(
    entries: List[Dict[str, Any]],
    *,
    keep_latest: int,
    min_age_hours: float,
    heavy_threshold_bytes: Optional[int] = None,
    protected_paths: Optional[set[Path]] = None,
) -> List[Dict[str, Any]]:
    """Select superseded heavy build-copy entries under `/tmp/rd-scratch/<run_id>/` to prune safely.

    Only considers entries >= `heavy_threshold_bytes` (so lightweight logs/QA evidence stay untouched),
    always preserves at least `max(1, keep_latest)` most recently modified heavy entries, protects any
    entry matching or containing a path referenced by `meta.json`, and skips entries modified within
    `min_age_hours`.
    """
    keep = max(1, keep_latest)
    threshold = HEAVY_SCRATCH_PRUNE_BYTES if heavy_threshold_bytes is None else max(0, heavy_threshold_bytes)
    prot = protected_paths or set()
    heavy = [e for e in entries if e["size_bytes"] >= threshold]
    heavy.sort(key=lambda e: e["newest_mtime"], reverse=True)
    candidates = heavy[keep:]
    return [
        e for e in candidates
        if e["age_hours"] >= max(0.0, min_age_hours)
        and not _is_protected_by_meta(Path(e["path"]), prot)
    ]


def _collect_meta_referenced_files(meta: Optional[Dict[str, Any]]) -> set[Path]:
    """Collect resolved paths of exact existing files referenced anywhere in `meta.json` (e.g. `evidence.apk`)."""
    found: set[Path] = set()
    if not isinstance(meta, dict):
        return found

    def _walk(obj: Any) -> None:
        if isinstance(obj, dict):
            for v in obj.values():
                _walk(v)
        elif isinstance(obj, list):
            for v in obj:
                _walk(v)
        elif isinstance(obj, str) and "/" in obj and len(obj) < 1024:
            raw = obj.strip()
            if not raw or "://" in raw:
                return
            try:
                p = Path(raw).expanduser()
                if p.is_file() or (p.is_dir() and p.suffix.lower() in SCRATCH_ARTIFACT_BUNDLE_EXTENSIONS):
                    found.add(p.resolve())
            except OSError:
                pass

    _walk(meta)
    return found


def _inspect_run_scratch_artifacts(
    run_id: str,
    jail_root: Path,
    *,
    skip_dirs: Optional[set[Path]] = None,
    protected_files: Optional[set[Path]] = None,
    now: float,
    min_bytes: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Find heavy candidate binaries (e.g. stacked APKs inside reused build dirs) under `/tmp/rd-scratch/<run_id>/`.

    Walks up to depth 3 while skipping compiler/package cache dirs (`build`/`.gradle`/`Pods`/etc.) so
    incremental build caches are never scanned or touched.
    """
    run_scratch = jail_root / run_id
    if not run_scratch.is_dir() or run_scratch.is_symlink() or not _is_within_jail(run_scratch, jail_root):
        return []
    threshold = HEAVY_ARTIFACT_PRUNE_BYTES if min_bytes is None else max(0, min_bytes)
    skip_resolved = skip_dirs or set()
    protected_resolved = protected_files or set()
    base_depth = len(run_scratch.parts)
    items: List[Dict[str, Any]] = []

    for root, dirs, files in os.walk(run_scratch, followlinks=False):
        root_path = Path(root)
        rel_depth = len(root_path.parts) - base_depth
        kept: List[str] = []
        for d in sorted(dirs):
            if d.startswith(".") or d in SCRATCH_ARTIFACT_SKIP_DIRS:
                continue
            dp = root_path / d
            if dp.is_symlink():
                continue
            try:
                res_dp = dp.resolve()
                if res_dp in skip_resolved:
                    continue
            except OSError:
                continue
            if dp.suffix.lower() in SCRATCH_ARTIFACT_BUNDLE_EXTENSIONS:
                if _is_within_jail(dp, jail_root):
                    sz, cnt = _path_size_and_count(dp)
                    if sz >= threshold:
                        newest = _dir_newest_mtime(dp)
                        age_hours = round(max(0.0, (now - newest) / 3600.0), 2) if newest else 0.0
                        items.append({
                            "name": d,
                            "rel_path": str(dp.relative_to(run_scratch)),
                            "path": str(res_dp),
                            "size_bytes": sz,
                            "size_mb": round(sz / (1024 * 1024), 2),
                            "mtime": newest,
                            "age_hours": age_hours,
                            "file_count": cnt,
                            "is_bundle": True,
                            "referenced_in_meta": res_dp in protected_resolved,
                        })
                continue
            if rel_depth < 3:
                kept.append(d)
        dirs[:] = kept

        for name in sorted(files):
            fp = root_path / name
            if fp.is_symlink() or fp.suffix.lower() not in SCRATCH_ARTIFACT_EXTENSIONS:
                continue
            if not _is_within_jail(fp, jail_root):
                continue
            try:
                st = fp.lstat()
            except OSError:
                continue
            if st.st_size < threshold:
                continue
            try:
                res_fp = fp.resolve()
            except OSError:
                res_fp = fp
            age_hours = round(max(0.0, (now - st.st_mtime) / 3600.0), 2) if st.st_mtime else 0.0
            items.append({
                "name": name,
                "rel_path": str(fp.relative_to(run_scratch)),
                "path": str(res_fp),
                "size_bytes": st.st_size,
                "size_mb": round(st.st_size / (1024 * 1024), 2),
                "mtime": st.st_mtime,
                "age_hours": age_hours,
                "referenced_in_meta": res_fp in protected_resolved,
            })

    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items


def _plan_scratch_artifact_prune(
    artifacts: List[Dict[str, Any]],
    *,
    keep_latest: int,
    min_age_hours: float,
) -> List[Dict[str, Any]]:
    """Select superseded heavy binary artifacts inside reused scratch dirs while protecting newest + meta-referenced."""
    keep = max(1, keep_latest)
    ordered = sorted(artifacts, key=lambda a: a["mtime"], reverse=True)
    candidates = ordered[keep:]
    return [
        a for a in candidates
        if not a.get("referenced_in_meta") and a["age_hours"] >= max(0.0, min_age_hours)
    ]


def _is_stage7_process_file(name: str) -> bool:
    if name in STAGE7_PRESERVE_EXACT:
        return False
    if name in STAGE7_PROCESS_EXACT:
        return True
    low = name.lower()
    if any(low.endswith(suf) for suf in STAGE7_PROCESS_SUFFIXES):
        return True
    return any(pat.match(name) for pat in STAGE7_PROCESS_PATTERNS)


def _dir_has_extracted_images(parent_dir: Path, *, exclude_name: str) -> bool:
    """Return True if sibling files/dirs (e.g. `attachments/*.png`) hold extracted screenshots."""
    if not parent_dir.is_dir():
        return False
    for child in parent_dir.iterdir():
        if child.name == exclude_name or child.is_symlink():
            continue
        if child.is_file() and child.suffix.lower() in EVIDENCE_IMAGE_EXTENSIONS:
            try:
                if child.stat().st_size > 0:
                    return True
            except OSError:
                continue
        elif child.is_dir() and not child.name.lower().endswith(".xcresult"):
            for root, dirs, files in os.walk(child, followlinks=False):
                dirs[:] = [d for d in dirs if not d.lower().endswith(".xcresult")]
                for fn in files:
                    fp = Path(root) / fn
                    if fp.suffix.lower() in EVIDENCE_IMAGE_EXTENSIONS:
                        try:
                            if fp.stat().st_size > 0:
                                return True
                        except OSError:
                            continue
    return False


XCODE_AUTO_RECORDING_RE = re.compile(r"^screen[_ ]recording_.*\.(mp4|mov|m4v)$", re.I)


def _is_xcode_auto_recording(filename: str) -> bool:
    """Match Xcode XCUITest auto-captured failure recordings (never user-named demo videos)."""
    return bool(XCODE_AUTO_RECORDING_RE.fullmatch(filename))


def _find_evidence_auto_recordings(run_dir: Path, *, limit: Optional[int] = 10) -> List[Dict[str, Any]]:
    """Locate Xcode auto-generated `Screen_Recording_*.mp4/.mov` files under `evidence/`."""
    ev_dir = run_dir / "evidence"
    if not ev_dir.is_dir() or ev_dir.is_symlink():
        return []
    found: List[Dict[str, Any]] = []
    for root, dirs, files in os.walk(ev_dir, followlinks=False):
        root_path = Path(root)
        dirs[:] = [d for d in dirs if not d.lower().endswith(".xcresult")]
        for fn in sorted(files):
            if not _is_xcode_auto_recording(fn):
                continue
            fp = root_path / fn
            if fp.is_symlink():
                continue
            try:
                sz = fp.lstat().st_size
            except OSError:
                continue
            found.append({
                "path": str(fp.relative_to(run_dir)),
                "abs_path": str(fp),
                "size_bytes": sz,
                "size_mb": round(sz / (1024 * 1024), 2),
                "has_sibling_screenshots": _dir_has_extracted_images(root_path, exclude_name=fn),
            })
    found.sort(key=lambda x: x["size_bytes"], reverse=True)
    return found if limit is None else found[:limit]


def _find_evidence_xcresult_bundles(run_dir: Path, *, limit: Optional[int] = 10) -> List[Dict[str, Any]]:
    """Locate raw `.xcresult` bundles mistakenly stored under `evidence/`."""
    ev_dir = run_dir / "evidence"
    if not ev_dir.is_dir() or ev_dir.is_symlink():
        return []
    found: List[Dict[str, Any]] = []
    for root, dirs, _ in os.walk(ev_dir, followlinks=False):
        root_path = Path(root)
        keep_dirs: List[str] = []
        for d in sorted(dirs):
            dp = root_path / d
            if dp.is_symlink():
                continue
            if d.lower().endswith(".xcresult"):
                sz, cnt = _path_size_and_count(dp)
                found.append({
                    "path": str(dp.relative_to(run_dir)),
                    "abs_path": str(dp),
                    "size_bytes": sz,
                    "size_mb": round(sz / (1024 * 1024), 2),
                    "file_count": cnt,
                    "has_sibling_screenshots": _dir_has_extracted_images(root_path, exclude_name=d),
                })
                continue
            keep_dirs.append(d)
        dirs[:] = keep_dirs
    found.sort(key=lambda x: x["size_bytes"], reverse=True)
    return found if limit is None else found[:limit]


def _find_oversized_files(run_dir: Path) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    for root, dirs, files in os.walk(run_dir, followlinks=False):
        # Skip nested worktrees and raw .xcresult bundles (reported separately)
        dirs[:] = [
            d for d in dirs
            if d not in PROTECTED_TMP_SUBDIRS and not d.lower().endswith(".xcresult")
        ]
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
    prune_scratch_keep: Optional[int] = None,
    prune_scratch_min_age_hours: float = 1.0,
    include_run_scratch: bool = True,
    jail_root: Optional[Path] = None,
) -> Dict[str, Any]:
    run_dir = run_dir.expanduser().resolve()
    effective_jail = (jail_root or _scratch_jail_root()).resolve()
    now = time.time()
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
    meta_top_keys = _find_meta_top_keys(meta) if meta_bloated else []
    stage, meta_schema_drift, drift_warning = _inspect_meta_stage(meta)

    warnings: List[str] = []
    if meta_err:
        warnings.append(meta_err)
    elif meta is None:
        warnings.append("meta.json missing; lifecycle stage unknown.")
    elif drift_warning:
        warnings.append(drift_warning)
    if meta_bloated:
        top_hint = ", ".join(f"{x['key']}={x['size_kb']}KB" for x in meta_top_keys)
        warnings.append(
            f"meta.json bloated ({meta_size_kb} KB > {META_BLOAT_THRESHOLD_BYTES // 1024} KB"
            + (f"; heaviest: {top_hint}" if top_hint else "")
            + "); fold completed phase details into phase-history/<phase>.json to prevent orchestrator token burn."
        )

    planned: List[Dict[str, Any]] = []
    preserved_worktrees: List[str] = []
    registered_tps = meta.get("temp_paths", []) if (meta and isinstance(meta.get("temp_paths"), list)) else []
    maintenance_only = only_build_caches or (
        stage not in TERMINAL_STAGES
        and not force
        and (prune_scratch_keep is not None or clean_build_caches)
    )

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
            if maintenance_only:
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
    out_of_jail_temp_paths: List[Dict[str, Any]] = []
    if registered_tps:
        for raw_tp in registered_tps:
            if not isinstance(raw_tp, str) or not raw_tp.strip():
                continue
            tp = Path(raw_tp)
            if not _is_within_jail(tp, effective_jail):
                if tp.exists() or tp.is_symlink():
                    sz, cnt = _path_size_and_count(tp)
                    sz_mb = round(sz / (1024 * 1024), 2)
                    out_of_jail_temp_paths.append({
                        "path": raw_tp,
                        "size_bytes": sz,
                        "size_mb": sz_mb,
                        "file_count": cnt,
                    })
                    warnings.append(
                        f"Skipped temp_path outside {effective_jail} ({sz_mb} MB still on disk; move future scratch under {effective_jail / run_dir.name}): {raw_tp}"
                    )
                elif not maintenance_only:
                    warnings.append(f"Skipped temp_path outside {effective_jail}: {raw_tp}")
                continue
            if not maintenance_only and (tp.exists() or tp.is_symlink()):
                sz, cnt = _path_size_and_count(tp)
                planned.append({
                    "layer": "temp_paths",
                    "path": str(tp.resolve()),
                    "rel_path": raw_tp,
                    "size_bytes": sz,
                    "file_count": cnt,
                })

    # 2b. Inspect `/tmp/rd-scratch/<run_id>/` for unregistered heavy orphans, redundant DerivedData, & opt-in pruning
    scratch_entries = _inspect_run_scratch_entries(run_dir.name, effective_jail, registered_tps, now=now)
    redundant_dd = _find_redundant_derived_data_dirs(scratch_entries)
    if redundant_dd:
        dd_mb = round(sum(d["size_mb"] for d in redundant_dd), 2)
        dd_names = ", ".join(d["name"] for d in redundant_dd[:6])
        warnings.append(
            f"Redundant DerivedData directories under {effective_jail / run_dir.name} "
            f"({len(redundant_dd)} dirs, {dd_mb} MB: {dd_names}); "
            "reuse ONE canonical DerivedData path per platform (e.g. ios-dd) and prune older dirs with --prune-scratch-keep 1 --apply."
        )
    meta_ref_files = _collect_meta_referenced_files(meta)
    unregistered_heavy = [
        e for e in scratch_entries
        if not e["registered_in_meta"] and e["size_bytes"] >= ORPHAN_SCRATCH_ALERT_BYTES
    ]
    if unregistered_heavy:
        orphan_summary = ", ".join(f"{e['name']}({e['size_mb']}MB)" for e in sorted(unregistered_heavy, key=lambda x: x["size_bytes"], reverse=True)[:5])
        warnings.append(
            f"Unregistered heavy scratch entries under {effective_jail / run_dir.name}: {orphan_summary}; "
            "register in meta.json.temp_paths or prune superseded copies with --prune-scratch-keep 1 --apply."
        )
    pruned_dir_paths: set[Path] = set()
    if prune_scratch_keep is not None:
        planned_paths = {item["path"] for item in planned}
        for item in _plan_scratch_prune(
            scratch_entries,
            keep_latest=prune_scratch_keep,
            min_age_hours=prune_scratch_min_age_hours,
            protected_paths=meta_ref_files,
        ):
            resolved_p = Path(item["path"]).resolve()
            pruned_dir_paths.add(resolved_p)
            if str(resolved_p) in planned_paths:
                continue
            planned_paths.add(str(resolved_p))
            planned.append({
                "layer": "pruned_scratch",
                "path": str(resolved_p),
                "rel_path": item["path"],
                "size_bytes": item["size_bytes"],
                "file_count": item["file_count"],
            })

    scratch_artifacts = _inspect_run_scratch_artifacts(
        run_dir.name,
        effective_jail,
        skip_dirs=pruned_dir_paths,
        protected_files=meta_ref_files,
        now=now,
    )
    if len(scratch_artifacts) > 1:
        extra_mb = round(sum(a["size_bytes"] for a in scratch_artifacts[1:]) / (1024 * 1024), 2)
        warnings.append(
            f"Stacked candidate binaries under {effective_jail / run_dir.name} ({len(scratch_artifacts)} files, ~{extra_mb} MB older copies); "
            "run with --prune-scratch-keep 1 --apply to reclaim superseded APKs/IPAs/HAPs while keeping incremental build caches."
        )
    if prune_scratch_keep is not None:
        planned_paths = {item["path"] for item in planned}
        for art in _plan_scratch_artifact_prune(
            scratch_artifacts,
            keep_latest=prune_scratch_keep,
            min_age_hours=prune_scratch_min_age_hours,
        ):
            resolved_p = str(Path(art["path"]).resolve())
            if resolved_p in planned_paths:
                continue
            planned_paths.add(resolved_p)
            planned.append({
                "layer": "pruned_scratch_artifact",
                "path": resolved_p,
                "rel_path": art["path"],
                "size_bytes": art["size_bytes"],
                "file_count": art.get("file_count", 1),
            })

    # 3. Inspect Layer-3 process docs/traces & run's own scratch dir when `--stage7` is requested
    evidence_xcresults = _find_evidence_xcresult_bundles(run_dir, limit=None)
    evidence_auto_recordings = _find_evidence_auto_recordings(run_dir, limit=None)
    if stage7 and not maintenance_only:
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
            for bundle in evidence_xcresults:
                if bundle["has_sibling_screenshots"]:
                    planned.append({
                        "layer": "stage7_evidence_xcresult",
                        "path": bundle["abs_path"],
                        "rel_path": bundle["path"],
                        "size_bytes": bundle["size_bytes"],
                        "file_count": bundle["file_count"],
                    })
                else:
                    warnings.append(
                        f"Preserved raw xcresult bundle under evidence/ without extracted sibling screenshots "
                        f"({bundle['path']}, {bundle['size_mb']} MB); extract PNGs and move raw xcresult to /tmp/rd-scratch/<run_id>/."
                    )
            for rec in evidence_auto_recordings:
                if rec["has_sibling_screenshots"]:
                    planned.append({
                        "layer": "stage7_evidence_auto_recording",
                        "path": rec["abs_path"],
                        "rel_path": rec["path"],
                        "size_bytes": rec["size_bytes"],
                        "file_count": 1,
                    })
                else:
                    warnings.append(
                        f"Preserved Xcode auto-recording under evidence/ without sibling screenshots "
                        f"({rec['path']}, {rec['size_mb']} MB); verify if still needed."
                    )
            run_scratch = effective_jail / run_dir.name
            if include_run_scratch and run_scratch.exists() and not run_scratch.is_symlink() and _is_within_jail(run_scratch, effective_jail):
                resolved_scratch = run_scratch.resolve()
                # Deduplicate any child temp_paths already covered by the full run scratch directory.
                planned = [
                    item for item in planned
                    if not (
                        item["layer"] in {"temp_paths", "pruned_scratch", "pruned_scratch_artifact"}
                        and (
                            Path(item["path"]) == resolved_scratch
                            or str(Path(item["path"])).startswith(str(resolved_scratch) + os.sep)
                        )
                    )
                ]
                sz, cnt = _path_size_and_count(resolved_scratch)
                planned.append({
                    "layer": "run_scratch_dir",
                    "path": str(resolved_scratch),
                    "rel_path": str(resolved_scratch),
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

    all_remaining_xcresults = [
        {k: v for k, v in b.items() if k != "abs_path"}
        for b in (_find_evidence_xcresult_bundles(run_dir, limit=None) if apply else evidence_xcresults)
    ]
    remaining_xcresults = all_remaining_xcresults[:10]
    if all_remaining_xcresults and not (stage7 and not maintenance_only and (stage in TERMINAL_STAGES or force) and not apply):
        total_xc_mb = round(sum(b["size_bytes"] for b in all_remaining_xcresults) / (1024 * 1024), 2)
        warnings.append(
            f"Raw .xcresult bundle(s) inside evidence/ ({total_xc_mb} MB across {len(all_remaining_xcresults)} bundle(s)); "
            "keep raw xcresult in /tmp/rd-scratch/<run_id>/ and retain only extracted screenshots in evidence/."
        )

    all_remaining_recordings = [
        {k: v for k, v in r.items() if k != "abs_path"}
        for r in (_find_evidence_auto_recordings(run_dir, limit=None) if apply else evidence_auto_recordings)
    ]
    remaining_recordings = all_remaining_recordings[:10]
    if all_remaining_recordings and not (stage7 and not maintenance_only and (stage in TERMINAL_STAGES or force) and not apply):
        total_rec_mb = round(sum(r["size_bytes"] for r in all_remaining_recordings) / (1024 * 1024), 2)
        warnings.append(
            f"Xcode auto failure recording(s) inside evidence/ ({total_rec_mb} MB across {len(all_remaining_recordings)} file(s)); "
            "keep screenshots in evidence/ and run --stage7 --apply (or omit --export-videos in ios_qa_helper.py)."
        )

    return {
        "event": "cleanup_run",
        "run_dir": str(run_dir),
        "meta_stage": stage,
        "meta_schema_drift": meta_schema_drift,
        "meta_size_bytes": meta_size_bytes,
        "meta_size_kb": meta_size_kb,
        "meta_bloated": meta_bloated,
        "meta_top_keys": meta_top_keys,
        "apply": apply,
        "stage7": stage7,
        "clean_build_caches": clean_build_caches,
        "prune_scratch_keep": prune_scratch_keep,
        "planned_count": len(planned),
        "reclaimable_bytes": reclaimable_bytes,
        "reclaimable_mb": round(reclaimable_bytes / (1024 * 1024), 2),
        "reclaimable_files": reclaimable_files,
        "deleted_entries": deleted_count,
        "deleted_bytes": deleted_bytes,
        "deleted_mb": round(deleted_bytes / (1024 * 1024), 2),
        "preserved_worktrees": preserved_worktrees,
        "out_of_jail_temp_paths": out_of_jail_temp_paths,
        "oversized_files": _find_oversized_files(run_dir) if not apply else [],
        "oversized_evidence_bundles": remaining_xcresults,
        "oversized_evidence_recordings": remaining_recordings,
        "oversized_tmp_dirs": _find_oversized_tmp_dirs(run_dir) if not apply else [],
        "redundant_derived_data_dirs": redundant_dd,
        "worktree_build_caches": worktree_build_caches,
        "warnings": warnings,
        "planned_items": [item["rel_path"] for item in planned[:40]],
    }


def _audit_scratch_jail(
    jail_root: Path,
    run_stages: Dict[str, str],
    run_temp_paths: Dict[str, List[str]],
    run_ref_files: Optional[Dict[str, set[Path]]] = None,
    *,
    now: float,
    min_age_seconds: float,
    apply: bool,
    prune_scratch_keep: Optional[int] = None,
    prune_scratch_min_age_hours: float = 1.0,
) -> Dict[str, Any]:
    """Audit `/tmp/rd-scratch`; auto-GC terminal runs and optionally prune superseded heavy copies/artifacts in active runs."""
    entries: List[Dict[str, Any]] = []
    oversized_active_runs: List[Dict[str, Any]] = []
    total_bytes = 0
    reclaimable_bytes = 0
    deleted_bytes = 0
    deleted_entries = 0
    pruned_items: List[str] = []
    ref_map = run_ref_files or {}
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
            if linked_stage == "unmatched" and entry.is_file() and not entry.is_symlink():
                # Loose files directly under /tmp/rd-scratch/ violate `<run_id>/` isolation;
                # safely GC once at least 24h old and past `--older-than-days` (never touching unmatched dirs).
                linked_stage = "stray_file"
                eligible = age_s >= max(min_age_seconds, 86400.0)
            else:
                eligible = linked_stage in TERMINAL_STAGES and age_s >= min_age_seconds
            deleted = False
            heavy_subdirs: List[Dict[str, Any]] = []
            prunable_subdirs: List[Dict[str, Any]] = []
            prunable_artifacts: List[Dict[str, Any]] = []
            heavy_artifacts: List[Dict[str, Any]] = []
            if eligible:
                reclaimable_bytes += sz
                if apply:
                    _delete_path(entry)
                    deleted = True
                    deleted_bytes += sz
                    deleted_entries += 1
            elif entry.is_dir() and not entry.is_symlink() and linked_stage != "unmatched":
                children = _inspect_run_scratch_entries(
                    entry.name,
                    jail_root,
                    run_temp_paths.get(entry.name, []),
                    now=now,
                )
                skip_dirs: set[Path] = set()
                if prune_scratch_keep is not None:
                    prunable_subdirs = _plan_scratch_prune(
                        children,
                        keep_latest=prune_scratch_keep,
                        min_age_hours=prune_scratch_min_age_hours,
                        protected_paths=ref_map.get(entry.name, set()),
                    )
                    for cand in prunable_subdirs:
                        skip_dirs.add(Path(cand["path"]).resolve())
                        reclaimable_bytes += cand["size_bytes"]
                        if apply:
                            target = Path(cand["path"])
                            if target.exists() or target.is_symlink():
                                _delete_path(target)
                                deleted_bytes += cand["size_bytes"]
                                deleted_entries += 1
                                pruned_items.append(f"{entry.name}/{cand['name']}")
                heavy_artifacts = _inspect_run_scratch_artifacts(
                    entry.name,
                    jail_root,
                    skip_dirs=skip_dirs,
                    protected_files=ref_map.get(entry.name, set()),
                    now=now,
                )
                if prune_scratch_keep is not None:
                    prunable_artifacts = _plan_scratch_artifact_prune(
                        heavy_artifacts,
                        keep_latest=prune_scratch_keep,
                        min_age_hours=prune_scratch_min_age_hours,
                    )
                    for art in prunable_artifacts:
                        reclaimable_bytes += art["size_bytes"]
                        if apply:
                            target = Path(art["path"])
                            if target.exists() or target.is_symlink():
                                _delete_path(target)
                                deleted_bytes += art["size_bytes"]
                                deleted_entries += 1
                                pruned_items.append(f"{entry.name}/{art['rel_path']}")
                if sz >= ACTIVE_SCRATCH_ALERT_BYTES or len(heavy_artifacts) > 1:
                    heavy_subdirs = [
                        {
                            "name": c["name"],
                            "size_mb": c["size_mb"],
                            "file_count": c["file_count"],
                            "age_hours": c["age_hours"],
                            "registered_in_meta": c["registered_in_meta"],
                        }
                        for c in sorted(children, key=lambda x: x["size_bytes"], reverse=True)[:5]
                    ]
                    prunable_total_bytes = sum(c["size_bytes"] for c in prunable_subdirs) + sum(
                        a["size_bytes"] for a in prunable_artifacts
                    )
                    oversized_active_runs.append({
                        "name": entry.name,
                        "linked_stage": linked_stage,
                        "size_mb": round(sz / (1024 * 1024), 2),
                        "heavy_subdirs": heavy_subdirs,
                        "heavy_artifacts_count": len(heavy_artifacts),
                        "heavy_artifacts_mb": round(sum(a["size_bytes"] for a in heavy_artifacts) / (1024 * 1024), 2),
                        "prunable_count": len(prunable_subdirs) + len(prunable_artifacts),
                        "prunable_mb": round(prunable_total_bytes / (1024 * 1024), 2),
                        "prunable_artifacts_count": len(prunable_artifacts),
                        "prunable_artifacts_mb": round(sum(a["size_bytes"] for a in prunable_artifacts) / (1024 * 1024), 2),
                    })
            rec: Dict[str, Any] = {
                "name": entry.name,
                "path": str(entry),
                "linked_stage": linked_stage,
                "size_mb": round(sz / (1024 * 1024), 2),
                "file_count": cnt,
                "age_days": age_days,
                "eligible_for_gc": eligible,
                "deleted": deleted,
            }
            if heavy_subdirs:
                rec["heavy_subdirs"] = heavy_subdirs
            entries.append(rec)
    entries.sort(key=lambda x: x["size_mb"], reverse=True)
    return {
        "jail_root": str(jail_root),
        "entry_count": len(entries),
        "total_size_mb": round(total_bytes / (1024 * 1024), 2),
        "reclaimable_mb": round(reclaimable_bytes / (1024 * 1024), 2),
        "deleted_entries": deleted_entries,
        "deleted_mb": round(deleted_bytes / (1024 * 1024), 2),
        "prune_scratch_keep": prune_scratch_keep,
        "pruned_items": pruned_items,
        "oversized_active_runs": oversized_active_runs,
        "entries": entries[:20],
    }


def _find_stray_tmp_derived_data(tmp_root: Path, jail_root: Path, *, now: float) -> List[Dict[str, Any]]:
    """Read-only scan for escaped Xcode DerivedData dirs placed directly under `/tmp` outside `/tmp/rd-scratch/`.

    NEVER auto-deletes out-of-jail directories; surfaces them in `audit_state_root()` so operators
    and nightly audits detect GB-scale escaped caches like `/tmp/xthelper-codex-derived-data`.
    """
    if not tmp_root.is_dir():
        return []
    found: List[Dict[str, Any]] = []
    try:
        jail_res = jail_root.resolve()
    except OSError:
        jail_res = jail_root
    for child in sorted(tmp_root.iterdir()):
        if child.name.startswith(".") or child.is_symlink() or not child.is_dir():
            continue
        try:
            child_res = child.resolve()
        except OSError:
            continue
        if child_res == jail_res:
            continue
        if not DERIVED_DATA_NAME_RE.search(child.name):
            continue
        looks_like_dd = (
            (child / "Build" / "Products").is_dir()
            or (child / "ModuleCache.noindex").is_dir()
            or (child / "Index.noindex").is_dir()
            or (child / "SDKStatCaches.noindex").is_dir()
        )
        if not looks_like_dd:
            continue
        sz, cnt = _path_size_and_count(child)
        newest = _dir_newest_mtime(child)
        age_days = round(max(0.0, (now - newest) / 86400.0), 2) if newest else 0.0
        found.append({
            "name": child.name,
            "path": str(child),
            "size_mb": round(sz / (1024 * 1024), 2),
            "file_count": cnt,
            "age_days": age_days,
        })
    found.sort(key=lambda x: x["size_mb"], reverse=True)
    return found


def _find_stray_tmp_ipa_unpacks(tmp_root: Path, jail_root: Path, *, now: float) -> List[Dict[str, Any]]:
    """Read-only scan for escaped IPA unpack directories directly under `/tmp` outside `/tmp/rd-scratch/`.

    Matches either `/tmp/Payload/*.app` or `/tmp/<dir>/Payload/*.app`.
    NEVER auto-deletes out-of-jail directories; surfaces them in `audit_state_root()` so operators
    and nightly audits detect IPA unpack residuals (e.g. `/tmp/r2ipa.*`, `/tmp/Payload`).
    """
    if not tmp_root.is_dir():
        return []
    found: List[Dict[str, Any]] = []
    try:
        jail_res = jail_root.resolve()
    except OSError:
        jail_res = jail_root
    for child in sorted(tmp_root.iterdir()):
        if child.name.startswith(".") or child.is_symlink() or not child.is_dir():
            continue
        try:
            child_res = child.resolve()
        except OSError:
            continue
        if child_res == jail_res:
            continue
        payload_dir: Optional[Path] = None
        try:
            if child.name == "Payload":
                payload_dir = child
            else:
                cand = child / "Payload"
                if cand.is_dir() and not cand.is_symlink():
                    payload_dir = cand
        except OSError:
            continue
        if payload_dir is None:
            continue
        try:
            app_bundles = sorted(
                p.name
                for p in payload_dir.iterdir()
                if p.name.endswith(".app") and p.is_dir() and not p.is_symlink()
            )
        except OSError:
            continue
        if not app_bundles:
            continue
        sz, cnt = _path_size_and_count(child)
        newest = _dir_newest_mtime(child)
        age_days = round(max(0.0, (now - newest) / 86400.0), 2) if newest else 0.0
        found.append({
            "name": child.name,
            "path": str(child),
            "app_bundles": app_bundles[:5],
            "size_mb": round(sz / (1024 * 1024), 2),
            "file_count": cnt,
            "age_days": age_days,
        })
    found.sort(key=lambda x: x["size_mb"], reverse=True)
    return found


def audit_state_root(
    state_root: Path,
    *,
    older_than_days: float = 3.0,
    apply: bool = False,
    stage7: bool = False,
    clean_build_caches: bool = False,
    prune_scratch_keep: Optional[int] = None,
    prune_scratch_min_age_hours: float = 1.0,
    jail_root: Optional[Path] = None,
    tmp_root: Optional[Path] = None,
) -> Dict[str, Any]:
    state_root = state_root.expanduser().resolve()
    effective_jail = (jail_root or _scratch_jail_root()).resolve()
    now = time.time()
    min_age_seconds = max(0.0, older_than_days) * 86400.0

    runs: List[Dict[str, Any]] = []
    run_stages: Dict[str, str] = {}
    run_temp_paths: Dict[str, List[str]] = {}
    run_ref_files: Dict[str, set[Path]] = {}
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
            stage, meta_schema_drift, _ = _inspect_meta_stage(meta)
            run_stages[entry.name] = stage
            run_temp_paths[entry.name] = (
                meta.get("temp_paths", [])
                if (meta and isinstance(meta.get("temp_paths"), list))
                else []
            )
            run_ref_files[entry.name] = _collect_meta_referenced_files(meta)
            eligible = stage in TERMINAL_STAGES and (now - newest) >= min_age_seconds

            only_caches_for_run = bool(clean_build_caches and not eligible)
            res = cleanup_run_dir(
                entry,
                apply=(apply and (eligible or clean_build_caches)),
                stage7=(stage7 and eligible),
                clean_build_caches=clean_build_caches,
                only_build_caches=only_caches_for_run,
                include_run_scratch=False,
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
                or meta_schema_drift
                or bool(res["preserved_worktrees"])
                or bool(res["out_of_jail_temp_paths"])
                or bool(res["meta_bloated"])
                or bool(res["oversized_tmp_dirs"])
                or bool(res["oversized_files"])
                or bool(res["oversized_evidence_bundles"])
                or bool(res["oversized_evidence_recordings"])
                or bool(res["worktree_build_caches"])
                or (not eligible and res["reclaimable_bytes"] >= OVERSIZED_THRESHOLD_BYTES)
                or (stage in TERMINAL_STAGES and run_sz >= OVERSIZED_RUN_BYTES)
            )
            if needs_attention:
                attention_runs.append({
                    "run": entry.name,
                    "meta_stage": stage,
                    "meta_schema_drift": meta_schema_drift,
                    "meta_size_kb": res["meta_size_kb"],
                    "meta_bloated": res["meta_bloated"],
                    "meta_top_keys": res["meta_top_keys"],
                    "run_size_mb": res["run_size_mb"],
                    "tmp_reclaimable_mb": res["reclaimable_mb"],
                    "preserved_worktrees": res["preserved_worktrees"],
                    "out_of_jail_temp_paths": res["out_of_jail_temp_paths"][:5],
                    "oversized_files": res["oversized_files"][:3],
                    "oversized_evidence_bundles": res["oversized_evidence_bundles"][:3],
                    "oversized_evidence_recordings": res["oversized_evidence_recordings"][:3],
                    "oversized_tmp_dirs": res["oversized_tmp_dirs"][:3],
                    "worktree_build_caches": res["worktree_build_caches"][:3],
                })
            runs.append({
                "run": entry.name,
                "meta_stage": stage,
                "meta_schema_drift": meta_schema_drift,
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
        run_temp_paths,
        run_ref_files,
        now=now,
        min_age_seconds=min_age_seconds,
        apply=apply,
        prune_scratch_keep=prune_scratch_keep,
        prune_scratch_min_age_hours=prune_scratch_min_age_hours,
    )
    effective_tmp_root = (tmp_root or effective_jail.parent).expanduser().resolve()
    stray_tmp_derived_data = _find_stray_tmp_derived_data(effective_tmp_root, effective_jail, now=now)
    stray_tmp_ipa_unpacks = _find_stray_tmp_ipa_unpacks(effective_tmp_root, effective_jail, now=now)

    return {
        "event": "cleanup_state_root",
        "state_root": str(state_root),
        "apply": apply,
        "clean_build_caches": clean_build_caches,
        "prune_scratch_keep": prune_scratch_keep,
        "older_than_days": older_than_days,
        "run_count": len(runs),
        "total_size_mb": round(total_bytes / (1024 * 1024), 2),
        "eligible_reclaimable_mb": round(total_reclaimable / (1024 * 1024), 2),
        "deleted_mb": round(total_deleted / (1024 * 1024), 2),
        "scratch_audit": scratch_audit,
        "stray_tmp_derived_data": stray_tmp_derived_data,
        "stray_tmp_ipa_unpacks": stray_tmp_ipa_unpacks,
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
    parser.add_argument("--prune-scratch-keep", type=int, default=None, help="Opt-in: under /tmp/rd-scratch/<run_id>/, keep the N most recently modified heavy build-copy entries (>=100MB, min 1) and prune older superseded copies.")
    parser.add_argument("--prune-scratch-min-age-hours", type=float, default=1.0, help="Minimum age in hours before a superseded heavy scratch copy can be pruned (default: 1.0).")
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
            prune_scratch_keep=args.prune_scratch_keep,
            prune_scratch_min_age_hours=args.prune_scratch_min_age_hours,
        )
    else:
        res = audit_state_root(
            Path(args.state_root),
            older_than_days=args.older_than_days,
            apply=args.apply,
            stage7=args.stage7,
            clean_build_caches=args.clean_build_caches,
            prune_scratch_keep=args.prune_scratch_keep,
            prune_scratch_min_age_hours=args.prune_scratch_min_age_hours,
        )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
