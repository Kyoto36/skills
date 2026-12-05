"""Git state used by the dispatcher's before/after write audit."""
from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from pathlib import Path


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
