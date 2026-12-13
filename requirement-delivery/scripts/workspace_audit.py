"""Git state used by the dispatcher's before/after write audit.

Can be imported as a module or invoked directly as a 0-Token CLI for Orca /
external visible workers:
  python3 workspace_audit.py snapshot --repo <repo> --out <snap.json>
  python3 workspace_audit.py verify --repo <repo> --baseline <snap.json> [--readonly] [--allowed-paths "a/,b/**"]
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


class AuditError(RuntimeError):
    pass


# Sentinel keys for committed Git state, so a sneaky `git commit` / branch switch /
# stash cannot hide behind a clean worktree (dirty-file fingerprints alone miss them).
GIT_STATE_PREFIX = "<git:"
GIT_STATE_KEYS = ("<git:HEAD>", "<git:branch>", "<git:stash>")


def is_git_state_key(name: str) -> bool:
    return name.startswith(GIT_STATE_PREFIX)


def split_changes(changes):
    """Partition changed_paths() output into (git_state_keys, worktree_files)."""
    state = [c for c in changes if is_git_state_key(c)]
    files = [c for c in changes if not is_git_state_key(c)]
    return state, files


def _git_state(top: Path):
    """Record HEAD, checked-out branch and stash tip; absent values stay stable strings."""
    def _read(*args, default=b""):
        try:
            return _git(top, *args).strip()
        except AuditError:
            return default

    return {
        "<git:HEAD>": _read("rev-parse", "HEAD", default=b"<no-head>"),
        "<git:branch>": _read("symbolic-ref", "--quiet", "HEAD", default=b"<detached>"),
        "<git:stash>": _read("rev-parse", "--quiet", "--verify", "refs/stash", default=b"<no-stash>"),
    }


def _git(repo, *args):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                            stdin=subprocess.DEVNULL, timeout=30)
    if result.returncode:
        raise AuditError(os.fsdecode(result.stderr).strip() or "Git audit failed")
    return result.stdout


def snapshot(repo: Path):
    """Return dirty index/worktree fingerprints, or None for a non-Git workspace."""
    try:
        try:
            top = Path(os.fsdecode(_git(repo, "rev-parse", "--show-toplevel").rstrip(b"\n")))
        except AuditError:
            if repo.is_dir() and not any((p / ".git").exists() for p in (repo, *repo.parents)):
                return None
            raise
        records = _git(top, "status", "--porcelain=v2", "--no-renames", "-z", "-uall").split(b"\0")
        result = {}
        for record in filter(None, records):
            if record.startswith(b"? "):
                info, name = [b"?"], record[2:]
            else:
                # v2 ordinary records have 8 header fields; unmerged records have 10.
                fields = record.split(b" ", 10 if record.startswith(b"u ") else 8)
                info, name = fields[:-1], fields[-1]
            path = top / os.fsdecode(name)
            digest = hashlib.sha256(b" ".join(info))
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                digest.update(b"missing")
            else:
                digest.update(str(mode).encode())
                if stat.S_ISLNK(mode):
                    digest.update(os.fsencode(os.readlink(path)))
                elif stat.S_ISREG(mode):
                    with path.open("rb") as handle:
                        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                            digest.update(chunk)
                elif stat.S_ISDIR(mode) and (path / ".git").exists():
                    digest.update(_git(path, "rev-parse", "HEAD"))
                    digest.update(repr(sorted((snapshot(path) or {}).items())).encode("utf-8", "backslashreplace"))
            result[os.fsdecode(name)] = digest.digest()
        result.update(_git_state(top))
        return result
    except (OSError, subprocess.SubprocessError) as exc:
        raise AuditError(str(exc)) from exc


def changed_paths(before, after):
    return sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))


def _matches_any_glob(rel_path: str, globs: List[str]) -> bool:
    norm_rel = rel_path.lstrip("./") if rel_path.startswith("./") else rel_path
    for raw in globs:
        pat = raw.strip()
        if not pat:
            continue
        if pat.startswith("./"):
            pat = pat[2:]
        if pat.endswith("/"):
            if norm_rel.startswith(pat):
                return True
            continue
        if fnmatch.fnmatch(norm_rel, pat):
            return True
    return False


def _serialize_snapshot(snap: Optional[Dict[str, bytes]]) -> Optional[Dict[str, str]]:
    if snap is None:
        return None
    return {k: v.hex() for k, v in snap.items()}


def _deserialize_snapshot(entries: Optional[Dict[str, str]]) -> Optional[Dict[str, bytes]]:
    if entries is None:
        return None
    return {k: bytes.fromhex(v) for k, v in entries.items()}


def save_snapshot(repo: Path, out_path: Path) -> Dict[str, Any]:
    repo_resolved = repo.expanduser().resolve()
    out_resolved = out_path.expanduser().resolve()
    snap = snapshot(repo_resolved)
    payload = {
        "schema_version": "1.0.0",
        "repo": str(repo_resolved),
        "is_git": snap is not None,
        "entries": _serialize_snapshot(snap),
    }
    out_resolved.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_resolved.with_suffix(out_resolved.suffix + ".tmp")
    tmp_out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_out, out_resolved)
    return {
        "event": "snapshot_saved",
        "repo": str(repo_resolved),
        "out": str(out_resolved),
        "is_git": snap is not None,
        "entry_count": len(snap) if snap is not None else 0,
    }


def verify_snapshot(
    repo: Path,
    baseline_path: Path,
    readonly: bool = False,
    allowed_paths: Optional[List[str]] = None,
    allow_git_state_change: bool = False,
) -> Tuple[int, Dict[str, Any]]:
    repo_resolved = repo.expanduser().resolve()
    baseline_resolved = baseline_path.expanduser().resolve()
    if not baseline_resolved.is_file():
        raise AuditError(f"Baseline snapshot not found: {baseline_resolved}")
    baseline_data = json.loads(baseline_resolved.read_text(encoding="utf-8"))
    before = _deserialize_snapshot(baseline_data.get("entries"))
    after = snapshot(repo_resolved)

    if before is None or after is None:
        return 0, {
            "event": "audit_verified",
            "audit_status": "not_applicable",
            "repo": str(repo_resolved),
            "git_state_changes": [],
            "changed_files": [],
            "out_of_scope_files": [],
            "violations": [],
        }

    all_changes = changed_paths(before, after)
    git_state_changes, file_changes = split_changes(all_changes)

    globs: List[str] = []
    for item in allowed_paths or []:
        for part in item.split(","):
            if part.strip():
                globs.append(part.strip())

    violations: List[str] = []
    out_of_scope: List[str] = []

    if git_state_changes and not allow_git_state_change:
        violations.append(f"git_state_mutated:{','.join(git_state_changes)}")

    if readonly and file_changes:
        violations.append(f"readonly_violation:{','.join(file_changes)}")
    elif globs and file_changes:
        out_of_scope = [p for p in file_changes if not _matches_any_glob(p, globs)]
        if out_of_scope:
            violations.append(f"out_of_scope_write:{','.join(out_of_scope)}")

    passed = not violations
    return (0 if passed else 2), {
        "event": "audit_verified",
        "audit_status": "passed" if passed else "failed",
        "repo": str(repo_resolved),
        "readonly": readonly,
        "git_state_changes": git_state_changes,
        "changed_files": file_changes,
        "out_of_scope_files": out_of_scope,
        "violations": violations,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="0-Token Git workspace snapshot & fence verifier for requirement-delivery."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_snap = sub.add_parser("snapshot", help="Capture a baseline Git state + worktree fingerprint.")
    p_snap.add_argument("--repo", required=True, help="Target repository directory.")
    p_snap.add_argument("--out", required=True, help="Output JSON snapshot path.")

    p_ver = sub.add_parser("verify", help="Verify current repo state against a saved baseline snapshot.")
    p_ver.add_argument("--repo", required=True, help="Target repository directory.")
    p_ver.add_argument("--baseline", required=True, help="Baseline JSON snapshot path from `snapshot`.")
    p_ver.add_argument("--readonly", action="store_true", help="Fail if any file or Git state changed.")
    p_ver.add_argument(
        "--allowed-paths",
        action="append",
        default=[],
        help="Comma-separated or repeatable relative path globs or trailing-/ directory prefixes.",
    )
    p_ver.add_argument(
        "--allow-git-state-change",
        action="store_true",
        help="Allow HEAD/branch/stash changes (disabled by default to catch unauthorized commits).",
    )

    args = parser.parse_args(argv)
    try:
        if args.command == "snapshot":
            result = save_snapshot(Path(args.repo), Path(args.out))
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == "verify":
            rc, result = verify_snapshot(
                repo=Path(args.repo),
                baseline_path=Path(args.baseline),
                readonly=args.readonly,
                allowed_paths=args.allowed_paths,
                allow_git_state_change=args.allow_git_state_change,
            )
            print(json.dumps(result, ensure_ascii=False))
            return rc
    except Exception as exc:
        print(json.dumps({"event": "error", "command": args.command, "message": str(exc)}, ensure_ascii=False))
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
