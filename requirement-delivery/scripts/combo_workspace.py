#!/usr/bin/env python3
"""Composite multi-repo Git worktree manager for requirement-delivery.

Creates an isolated workspace under `<run_dir>/_tmp/combo-workspaces/<name>/`
where every writable sub-repo is checked out via `git worktree add` on its own
`rd-combo-<name>-<repo>-<ts>` branch, and unmodified sibling directories from
`--source-root` are symlinked so relative sibling paths (e.g. `../flutter_module`)
remain intact during builds.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


MANIFEST_FILENAME = ".combo-manifest.json"
DEFAULT_IGNORED_CONFIG_FILES: Tuple[str, ...] = (
    "local.properties",
    "keystore.properties",
    "key.properties",
    "android/local.properties",
    "ohos/local.properties",
    "ohos/local-debug-signing.json5",
    "ohos/*.p7b",
    "ohos/*.p12",
    "ohos/*.cer",
    "ohos/signing/*",
    ".flutter-sdk",
)


def _normalize_rel_path(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned or cleaned.startswith("/") or ".." in Path(cleaned).parts:
        raise ValueError(f"Invalid relative ignored-file path: {raw!r}")
    return cleaned


def _parse_copy_ignored_specs(
    extra_specs: Optional[List[str]],
    repo_names: set[str],
) -> Tuple[List[str], Dict[str, List[str]]]:
    global_paths: List[str] = []
    per_repo: Dict[str, List[str]] = {}
    for item in extra_specs or []:
        for part in item.split(","):
            raw = part.strip()
            if not raw:
                continue
            if ":" in raw:
                prefix, rest = raw.split(":", 1)
                prefix = prefix.strip()
                if prefix in repo_names:
                    rel = _normalize_rel_path(rest)
                    per_repo.setdefault(prefix, []).append(rel)
                    continue
            global_paths.append(_normalize_rel_path(raw))
    return global_paths, per_repo


def _is_git_ignored(repo_root: Path, rel_path: str) -> bool:
    res = _git(repo_root, "check-ignore", "-q", "--", rel_path, timeout=5)
    return res.returncode == 0


def _expand_ignored_candidates(src_root: Path, rel_candidates: List[str]) -> List[str]:
    """展开含通配符的相对路径（如 ohos/*.p7b），同时保留普通相对路径。"""
    expanded: List[str] = []
    for raw in rel_candidates:
        if any(ch in raw for ch in ("*", "?", "[")):
            for matched in sorted(src_root.glob(raw)):
                try:
                    rel = matched.relative_to(src_root).as_posix()
                except ValueError:
                    continue
                expanded.append(rel)
        else:
            expanded.append(raw)
    return expanded


def _passthrough_ignored_configs(
    source_repo: Path,
    wt_path: Path,
    rel_candidates: List[str],
) -> List[str]:
    """Copy existing gitignored local build configs (and recreate gitignored symlinks like `.flutter-sdk`) into wt_path without dirtying git status."""
    copied: List[str] = []
    seen: set[str] = set()
    src_root = source_repo.resolve()
    dst_root = wt_path.resolve()
    for rel in _expand_ignored_candidates(src_root, rel_candidates):
        if rel in seen:
            continue
        seen.add(rel)
        src_file = src_root / rel
        if src_file.is_symlink():
            if not _is_git_ignored(src_root, rel):
                continue
            try:
                target_resolved = src_file.resolve()
            except OSError:
                continue
            if not target_resolved.exists():
                continue
            dst_file = dst_root / rel
            if dst_file.exists() or dst_file.is_symlink():
                copied.append(rel)
                continue
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            dst_file.symlink_to(target_resolved)
            copied.append(rel)
            continue
        try:
            src_resolved = src_file.resolve()
            src_resolved.relative_to(src_root)
        except (OSError, ValueError):
            continue
        if not src_resolved.is_file():
            continue
        if not _is_git_ignored(src_root, rel):
            continue
        dst_file = dst_root / rel
        if dst_file.exists() or dst_file.is_symlink():
            copied.append(rel)
            continue
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_resolved, dst_file)
        copied.append(rel)
    return copied


def _emit(payload: Dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def _sanitize_name(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (raw or "").strip()).strip(".-")
    if not cleaned or cleaned in {".", ".."}:
        raise ValueError(f"Invalid combo workspace name: {raw!r}")
    return cleaned


def _git(repo: Path, *args: str, timeout: int = 20) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def _parse_worktree_porcelain(raw: bytes, *, nul_delimited: bool) -> List[Dict[str, str]]:
    """解析 git worktree list --porcelain 输出（兼容 -z 与普通换行格式）。"""
    records: List[Dict[str, str]] = []
    if nul_delimited:
        for record in raw.split(b"\0\0"):
            if not record:
                continue
            fields = dict(
                line.split(" ", 1)
                for line in os.fsdecode(record).split("\0")
                if " " in line
            )
            if fields:
                records.append(fields)
        return records
    current: Dict[str, str] = {}
    for line in os.fsdecode(raw).splitlines():
        if not line.strip():
            if current:
                records.append(current)
                current = {}
            continue
        if " " in line:
            key, val = line.split(" ", 1)
            current[key] = val
    if current:
        records.append(current)
    return records


def _list_worktree_records(source_repo: Path) -> Optional[List[Dict[str, str]]]:
    """读取仓库已注册 worktree 列表，旧版 Git 不支持 -z 时自动降级解析。"""
    res = subprocess.run(
        ["git", "-C", str(source_repo), "worktree", "list", "--porcelain", "-z"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=15,
    )
    if res.returncode == 0:
        return _parse_worktree_porcelain(res.stdout, nul_delimited=True)
    if res.returncode == 129:
        fallback = subprocess.run(
            ["git", "-C", str(source_repo), "worktree", "list", "--porcelain"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
        )
        if fallback.returncode == 0:
            return _parse_worktree_porcelain(fallback.stdout, nul_delimited=False)
    return None


def _find_registered_worktree(source_repo: Path, target_dir: Path, name: str, repo_name: str) -> Optional[str]:
    """Return existing branch name if `target_dir` is already a registered rd-combo worktree of `source_repo`."""
    records = _list_worktree_records(source_repo)
    if not records:
        return None
    target_resolved = str(target_dir.resolve())
    branch_pat = re.compile(rf"^rd-combo-{re.escape(name)}-{re.escape(repo_name)}-[0-9]+$")
    for fields in records:
        wt_path = fields.get("worktree")
        branch = fields.get("branch", "").removeprefix("refs/heads/")
        if not wt_path or not branch_pat.fullmatch(branch):
            continue
        try:
            if str(Path(wt_path).resolve()) != target_resolved:
                continue
        except OSError:
            continue
        if (target_dir / ".git").is_file():
            head_res = _git(target_dir, "symbolic-ref", "--short", "HEAD", timeout=5)
            if head_res.returncode == 0 and head_res.stdout.strip() == branch:
                return branch
    return None


def _resolve_repo_head(source_repo: Path) -> Tuple[Path, str]:
    if not source_repo.is_dir():
        raise ValueError(f"Writable repo does not exist: {source_repo}")
    top = _git(source_repo, "rev-parse", "--show-toplevel", timeout=5)
    if top.returncode != 0:
        raise ValueError(f"Not a git repository: {source_repo}")
    repo_root = Path(top.stdout.strip()).resolve()
    if repo_root != source_repo.resolve():
        raise ValueError(f"Writable repo path must be a git repository root: {source_repo}")
    head = _git(repo_root, "rev-parse", "--verify", "HEAD", timeout=5)
    if head.returncode != 0:
        raise ValueError(f"Repository has no valid HEAD commit: {source_repo}")
    return repo_root, head.stdout.strip()


def _rollback_created(created: List[Tuple[Path, Path, str]]) -> None:
    for source_repo, wt_path, branch in reversed(created):
        _git(source_repo, "worktree", "remove", "--force", str(wt_path), timeout=20)
        _git(source_repo, "branch", "-D", branch, timeout=10)


def create_combo_workspace(
    run_dir: Path,
    name: str,
    source_root: Path,
    writable_repos: List[str],
    link_siblings: bool = True,
    passthrough_ignored: bool = True,
    copy_ignored: Optional[List[str]] = None,
) -> Dict[str, Any]:
    clean_name = _sanitize_name(name)
    run_dir = run_dir.expanduser().resolve()
    source_root = source_root.expanduser().resolve()
    if not source_root.is_dir():
        raise ValueError(f"Source root directory does not exist: {source_root}")

    repo_names: List[str] = []
    for item in writable_repos:
        for part in item.split(","):
            p = part.strip()
            if p and p not in repo_names:
                if "/" in p or "\\" in p or p in {".", ".."}:
                    raise ValueError(f"Invalid repo name (must be direct child of source-root): {p!r}")
                repo_names.append(p)
    if not repo_names:
        raise ValueError("At least one repo must be passed via --writable-repos")

    combos_root = run_dir / "_tmp" / "combo-workspaces"
    combos_root.mkdir(parents=True, exist_ok=True)
    if combos_root.is_symlink() or combos_root.resolve() != combos_root:
        raise ValueError(f"Combo workspaces root cannot traverse a symlink: {combos_root}")

    combo_dir = combos_root / clean_name
    if combo_dir.is_symlink():
        raise ValueError(f"Combo workspace path is a symlink: {combo_dir}")
    combo_dir.mkdir(parents=True, exist_ok=True)

    # Pre-validate all writable repos before mutating git worktree registrations.
    validated: List[Tuple[str, Path, str]] = []
    for repo_name in repo_names:
        src_repo = source_root / repo_name
        repo_root, base_head = _resolve_repo_head(src_repo)
        validated.append((repo_name, repo_root, base_head))

    ts = int(time.time())
    newly_created: List[Tuple[Path, Path, str]] = []
    writable_entries: List[Dict[str, Any]] = []
    global_ignored, scoped_ignored = _parse_copy_ignored_specs(copy_ignored, set(repo_names))

    def _ignored_candidates_for(repo_name: str) -> List[str]:
        items: List[str] = []
        if passthrough_ignored:
            items.extend(DEFAULT_IGNORED_CONFIG_FILES)
        items.extend(global_ignored)
        items.extend(scoped_ignored.get(repo_name, []))
        return items

    try:
        for repo_name, repo_root, base_head in validated:
            wt_path = combo_dir / repo_name
            if wt_path.is_symlink():
                wt_path.unlink()
            if wt_path.exists():
                existing_branch = _find_registered_worktree(repo_root, wt_path, clean_name, repo_name)
                if not existing_branch:
                    raise ValueError(f"Existing directory is not a registered combo worktree: {wt_path}")
                # Keep original base_head from existing manifest if present.
                existing_base = base_head
                manifest_file = combo_dir / MANIFEST_FILENAME
                if manifest_file.is_file():
                    try:
                        prev = json.loads(manifest_file.read_text(encoding="utf-8"))
                        for prev_entry in prev.get("writable_repos", []):
                            if prev_entry.get("name") == repo_name and prev_entry.get("base_head"):
                                existing_base = prev_entry["base_head"]
                    except (OSError, ValueError):
                        pass
                passed_files = _passthrough_ignored_configs(
                    repo_root, wt_path, _ignored_candidates_for(repo_name)
                )
                writable_entries.append({
                    "name": repo_name,
                    "source_repo": str(repo_root),
                    "worktree_path": str(wt_path),
                    "branch": existing_branch,
                    "base_head": existing_base,
                    "reused": True,
                    "passthrough_ignored": passed_files,
                })
                continue

            branch_name = f"rd-combo-{clean_name}-{repo_name}-{ts}"
            res = _git(repo_root, "worktree", "add", "-b", branch_name, str(wt_path), "HEAD", timeout=30)
            if res.returncode != 0:
                raise RuntimeError(
                    f"git worktree add failed for {repo_name}: {(res.stderr or res.stdout).strip()}"
                )
            newly_created.append((repo_root, wt_path, branch_name))
            passed_files = _passthrough_ignored_configs(
                repo_root, wt_path, _ignored_candidates_for(repo_name)
            )
            writable_entries.append({
                "name": repo_name,
                "source_repo": str(repo_root),
                "worktree_path": str(wt_path),
                "branch": branch_name,
                "base_head": base_head,
                "reused": False,
                "passthrough_ignored": passed_files,
            })
    except Exception:
        _rollback_created(newly_created)
        raise

    writable_set = set(repo_names)
    linked_siblings: List[Dict[str, Any]] = []
    if link_siblings:
        for child in sorted(source_root.iterdir()):
            if child.name.startswith(".") or child.name in writable_set or not child.is_dir():
                continue
            link_path = combo_dir / child.name
            target_resolved = child.resolve()
            if link_path.is_symlink():
                if link_path.resolve() != target_resolved:
                    link_path.unlink()
                    link_path.symlink_to(target_resolved)
            elif not link_path.exists():
                link_path.symlink_to(target_resolved)
            else:
                continue
            linked_siblings.append({
                "name": child.name,
                "target_path": str(target_resolved),
                "link_path": str(link_path),
            })

    manifest = {
        "schema_version": "1.0.0",
        "name": clean_name,
        "source_root": str(source_root),
        "combo_dir": str(combo_dir),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "writable_repos": writable_entries,
        "linked_siblings": linked_siblings,
    }
    manifest_path = combo_dir / MANIFEST_FILENAME
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "event": "combo_created",
        "manifest_path": str(manifest_path),
        **manifest,
    }


def _load_manifest(run_dir: Path, name: str) -> Tuple[Path, Path, Dict[str, Any]]:
    clean_name = _sanitize_name(name)
    combo_dir = run_dir.expanduser().resolve() / "_tmp" / "combo-workspaces" / clean_name
    manifest_path = combo_dir / MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Combo workspace manifest not found: {manifest_path}")
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    return combo_dir, manifest_path, data


def inspect_combo_workspace(run_dir: Path, name: str) -> Dict[str, Any]:
    combo_dir, manifest_path, manifest = _load_manifest(run_dir, name)
    repos_status: List[Dict[str, Any]] = []
    has_unintegrated = False

    for entry in manifest.get("writable_repos", []):
        wt_path = Path(entry["worktree_path"])
        source_repo = Path(entry["source_repo"])
        branch = entry["branch"]
        base_head = entry.get("base_head")

        if not wt_path.is_dir():
            repos_status.append({
                "name": entry["name"],
                "worktree_path": str(wt_path),
                "branch": branch,
                "exists": False,
                "dirty_files": [],
                "commits_ahead": 0,
                "unmerged_into_source_head": False,
            })
            continue

        st = _git(wt_path, "status", "--porcelain", timeout=10)
        dirty_files = [line for line in st.stdout.splitlines() if line.strip()]

        commits_ahead = 0
        if base_head:
            cnt = _git(wt_path, "rev-list", "--count", f"{base_head}..HEAD", timeout=10)
            if cnt.returncode == 0:
                try:
                    commits_ahead = int(cnt.stdout.strip())
                except ValueError:
                    commits_ahead = 0

        # Check whether the branch tip is already reachable from source_repo's current HEAD.
        unmerged = False
        if commits_ahead > 0 and source_repo.is_dir():
            anc = _git(source_repo, "merge-base", "--is-ancestor", branch, "HEAD", timeout=10)
            unmerged = anc.returncode != 0

        if dirty_files or unmerged:
            has_unintegrated = True

        repos_status.append({
            "name": entry["name"],
            "worktree_path": str(wt_path),
            "branch": branch,
            "exists": True,
            "dirty_files": dirty_files,
            "commits_ahead": commits_ahead,
            "unmerged_into_source_head": unmerged,
        })

    return {
        "event": "combo_status",
        "name": manifest.get("name"),
        "combo_dir": str(combo_dir),
        "manifest_path": str(manifest_path),
        "has_unintegrated_work": has_unintegrated,
        "repos": repos_status,
    }


def cleanup_combo_workspace(
    run_dir: Path,
    name: str,
    force: bool = False,
    delete_branches: bool = True,
) -> Tuple[int, Dict[str, Any]]:
    status = inspect_combo_workspace(run_dir, name)
    if status["has_unintegrated_work"] and not force:
        blocking = [
            {
                "name": r["name"],
                "branch": r["branch"],
                "dirty_count": len(r["dirty_files"]),
                "commits_ahead": r["commits_ahead"],
                "unmerged_into_source_head": r["unmerged_into_source_head"],
            }
            for r in status["repos"]
            if r["dirty_files"] or r["unmerged_into_source_head"]
        ]
        return 2, {
            "event": "combo_cleanup_blocked",
            "name": status["name"],
            "combo_dir": status["combo_dir"],
            "message": "Unintegrated changes or unmerged commits remain; integrate first or pass --force.",
            "blocking_repos": blocking,
        }

    combo_dir, manifest_path, manifest = _load_manifest(run_dir, name)

    # 1. Remove sibling symlinks ONLY (never touch target directories).
    removed_symlinks: List[str] = []
    for sib in manifest.get("linked_siblings", []):
        link_path = Path(sib["link_path"])
        if link_path.is_symlink():
            link_path.unlink()
            removed_symlinks.append(str(link_path))

    # 2. Remove registered git worktrees and optionally delete temporary rd-combo branches.
    removed_worktrees: List[str] = []
    deleted_branches: List[str] = []
    errors: List[str] = []

    for entry in manifest.get("writable_repos", []):
        source_repo = Path(entry["source_repo"])
        wt_path = Path(entry["worktree_path"])
        branch = entry["branch"]
        if wt_path.exists():
            # Remove passthrough gitignored configs copied during create so non-force worktree remove stays clean.
            wt_resolved = wt_path.resolve()
            for rel in entry.get("passthrough_ignored") or []:
                try:
                    p = (wt_resolved / rel)
                    p.resolve().relative_to(wt_resolved)
                    if p.is_file() or p.is_symlink():
                        p.unlink(missing_ok=True)
                except (OSError, ValueError):
                    pass
            rm_args = ["worktree", "remove"]
            if force:
                rm_args.append("--force")
            rm_args.append(str(wt_path))
            res = _git(source_repo, *rm_args, timeout=20)
            if res.returncode != 0:
                errors.append(f"worktree remove {entry['name']}: {(res.stderr or res.stdout).strip()}")
                continue
            removed_worktrees.append(str(wt_path))
        if delete_branches and branch.startswith("rd-combo-"):
            del_flag = "-D" if force else "-d"
            bres = _git(source_repo, "branch", del_flag, branch, timeout=10)
            if bres.returncode == 0:
                deleted_branches.append(branch)

    if errors:
        return 1, {
            "event": "combo_cleanup_partial",
            "name": status["name"],
            "removed_symlinks": removed_symlinks,
            "removed_worktrees": removed_worktrees,
            "deleted_branches": deleted_branches,
            "errors": errors,
        }

    if manifest_path.is_file():
        manifest_path.unlink()
    if combo_dir.is_dir():
        shutil.rmtree(combo_dir, ignore_errors=False)
    combos_root = combo_dir.parent
    if combos_root.is_dir() and not any(combos_root.iterdir()):
        combos_root.rmdir()

    return 0, {
        "event": "combo_cleaned",
        "name": status["name"],
        "combo_dir": str(combo_dir),
        "removed_symlinks": removed_symlinks,
        "removed_worktrees": removed_worktrees,
        "deleted_branches": deleted_branches,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Manage composite multi-repo Git worktree workspaces for requirement-delivery."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("create", help="Create or reuse a composite multi-repo worktree workspace.")
    p_create.add_argument("--run-dir", required=True, help="Delivery run directory.")
    p_create.add_argument("--name", required=True, help="Short unique combo workspace name (e.g. mod-reader).")
    p_create.add_argument("--source-root", required=True, help="Parent directory containing the sibling git sub-repos.")
    p_create.add_argument(
        "--writable-repos",
        action="append",
        required=True,
        help="Comma-separated or repeatable sub-repo names to check out as writable git worktrees.",
    )
    p_create.add_argument(
        "--no-link-siblings",
        action="store_true",
        help="Do not symlink unmodified sibling directories into the combo workspace.",
    )
    p_create.add_argument(
        "--no-passthrough-ignored",
        action="store_true",
        help="Disable default passthrough of gitignored local build configs (local.properties/keystore.properties/key.properties).",
    )
    p_create.add_argument(
        "--copy-ignored",
        action="append",
        default=[],
        help="Additional comma-separated or repeatable gitignored relative file paths (or `<repo>:<relpath>`) to copy from source repos.",
    )

    p_status = sub.add_parser("status", help="Inspect dirty files and unmerged commits in a combo workspace.")
    p_status.add_argument("--run-dir", required=True, help="Delivery run directory.")
    p_status.add_argument("--name", required=True, help="Combo workspace name.")

    p_clean = sub.add_parser("cleanup", help="Safely remove a combo workspace after verifying integration.")
    p_clean.add_argument("--run-dir", required=True, help="Delivery run directory.")
    p_clean.add_argument("--name", required=True, help="Combo workspace name.")
    p_clean.add_argument("--force", action="store_true", help="Force removal even with unintegrated changes.")
    p_clean.add_argument(
        "--keep-branches",
        action="store_true",
        help="Keep temporary rd-combo-* branches after removing worktrees.",
    )

    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            result = create_combo_workspace(
                run_dir=Path(args.run_dir),
                name=args.name,
                source_root=Path(args.source_root),
                writable_repos=args.writable_repos,
                link_siblings=not args.no_link_siblings,
                passthrough_ignored=not args.no_passthrough_ignored,
                copy_ignored=args.copy_ignored,
            )
            _emit(result)
            return 0
        if args.command == "status":
            result = inspect_combo_workspace(run_dir=Path(args.run_dir), name=args.name)
            _emit(result)
            return 0
        if args.command == "cleanup":
            rc, result = cleanup_combo_workspace(
                run_dir=Path(args.run_dir),
                name=args.name,
                force=args.force,
                delete_branches=not args.keep_branches,
            )
            _emit(result)
            return rc
    except Exception as exc:
        _emit({"event": "error", "command": args.command, "message": str(exc)})
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
