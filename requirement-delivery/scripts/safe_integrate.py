#!/usr/bin/env python3
"""工作树安全推送与主仓快进同步脚本（safe_integrate.py）。

用于在多 Agent / Worktree 交付收尾阶段替代手工 git 切分支操作：
1. 拒绝脏 worktree、游离 HEAD 或强制推送（严禁 --force）；
2. 仅从子 worktree 执行 `git push <remote> HEAD:refs/heads/<target>`；
3. 若传入 `--main-workspace`，仅在主仓工作区干净且位于目标分支时执行 `git pull --ff-only`，
   绝不从子 worktree 硬拨主仓分支指针或污染脏主仓。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional


def _git(repo: Path, *args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def _emit(payload: Dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def _resolve_git_root(path: Path) -> Optional[Path]:
    if not path.is_dir():
        return None
    res = _git(path, "rev-parse", "--show-toplevel", timeout=5)
    if res.returncode != 0:
        return None
    return Path(res.stdout.strip()).resolve()


def safe_integrate(
    worktree: Path,
    target_branch: str,
    remote: str = "origin",
    main_workspace: Optional[Path] = None,
    ignore_untracked_in_main: bool = False,
    dry_run: bool = False,
) -> tuple[int, Dict[str, Any]]:
    wt_root = _resolve_git_root(worktree.expanduser().resolve())
    if not wt_root:
        return 2, {
            "event": "safe_integrate",
            "ok": False,
            "reason": "not_a_git_repo",
            "worktree": str(worktree),
        }

    # 1. 校验 worktree 当前不是游离 HEAD 且工作区干净
    branch_res = _git(wt_root, "symbolic-ref", "--short", "HEAD", timeout=5)
    if branch_res.returncode != 0 or not branch_res.stdout.strip():
        return 2, {
            "event": "safe_integrate",
            "ok": False,
            "reason": "detached_head",
            "worktree": str(wt_root),
        }
    wt_branch = branch_res.stdout.strip()

    st_res = _git(wt_root, "status", "--porcelain", timeout=10)
    if st_res.returncode != 0:
        return 2, {
            "event": "safe_integrate",
            "ok": False,
            "reason": "git_status_failed",
            "detail": (st_res.stderr or st_res.stdout).strip(),
        }
    if st_res.stdout.strip():
        dirty_files = [line[3:] for line in st_res.stdout.splitlines() if len(line) >= 4]
        return 2, {
            "event": "safe_integrate",
            "ok": False,
            "reason": "dirty_worktree",
            "worktree": str(wt_root),
            "dirty_files": dirty_files[:20],
        }

    head_res = _git(wt_root, "rev-parse", "HEAD", timeout=5)
    if head_res.returncode != 0:
        return 2, {
            "event": "safe_integrate",
            "ok": False,
            "reason": "missing_head",
            "worktree": str(wt_root),
        }
    head_sha = head_res.stdout.strip()

    # 2. 校验远端存在且可检查目标分支
    remote_check = _git(wt_root, "remote", "get-url", remote, timeout=5)
    if remote_check.returncode != 0:
        return 2, {
            "event": "safe_integrate",
            "ok": False,
            "reason": "remote_not_found",
            "remote": remote,
        }

    fetch_res = _git(wt_root, "fetch", remote, target_branch, timeout=30)
    remote_ref_sha: Optional[str] = None
    if fetch_res.returncode == 0:
        ref_res = _git(wt_root, "rev-parse", "FETCH_HEAD", timeout=5)
        if ref_res.returncode == 0:
            remote_ref_sha = ref_res.stdout.strip()

    if remote_ref_sha and remote_ref_sha == head_sha:
        result: Dict[str, Any] = {
            "event": "safe_integrate",
            "ok": True,
            "pushed": False,
            "reason": "already_up_to_date",
            "worktree": str(wt_root),
            "worktree_branch": wt_branch,
            "head_sha": head_sha,
            "remote": remote,
            "target_branch": target_branch,
            "dry_run": dry_run,
            "main_sync_status": "not_requested",
        }
        if main_workspace is not None:
            result["main_sync_status"] = _sync_main_workspace(
                main_workspace, remote, target_branch, ignore_untracked_in_main, dry_run
            )
        return 0, result

    # 若远端目标分支已存在，提前校验是否为严格快进（绝不强推）
    if remote_ref_sha:
        anc = _git(wt_root, "merge-base", "--is-ancestor", remote_ref_sha, head_sha, timeout=10)
        if anc.returncode != 0:
            return 2, {
                "event": "safe_integrate",
                "ok": False,
                "reason": "non_fast_forward",
                "worktree": str(wt_root),
                "head_sha": head_sha,
                "remote_sha": remote_ref_sha,
                "remote": remote,
                "target_branch": target_branch,
            }

    # 3. 从子 worktree 安全推送到目标分支（绝不使用 --force）
    pushed = False
    if not dry_run:
        push_res = _git(
            wt_root,
            "push",
            remote,
            f"HEAD:refs/heads/{target_branch}",
            timeout=60,
        )
        if push_res.returncode != 0:
            return 2, {
                "event": "safe_integrate",
                "ok": False,
                "reason": "push_failed",
                "worktree": str(wt_root),
                "remote": remote,
                "target_branch": target_branch,
                "detail": (push_res.stderr or push_res.stdout).strip(),
            }
        pushed = True

    # 4. 可选：仅在主仓干净且处于目标分支时快进拉取
    main_sync_status = "not_requested"
    if main_workspace is not None:
        main_sync_status = _sync_main_workspace(
            main_workspace, remote, target_branch, ignore_untracked_in_main, dry_run
        )

    return 0, {
        "event": "safe_integrate",
        "ok": True,
        "pushed": pushed,
        "worktree": str(wt_root),
        "worktree_branch": wt_branch,
        "head_sha": head_sha,
        "remote": remote,
        "target_branch": target_branch,
        "dry_run": dry_run,
        "main_sync_status": main_sync_status,
    }


def _sync_main_workspace(
    main_workspace: Path,
    remote: str,
    target_branch: str,
    ignore_untracked: bool,
    dry_run: bool,
) -> str:
    main_root = _resolve_git_root(main_workspace.expanduser().resolve())
    if not main_root:
        return "skipped_not_git"
    cur_branch = _git(main_root, "symbolic-ref", "--short", "HEAD", timeout=5)
    if cur_branch.returncode != 0 or cur_branch.stdout.strip() != target_branch:
        return "skipped_branch_mismatch"
    st_args: List[str] = ["status", "--porcelain"]
    if ignore_untracked:
        st_args.append("-uno")
    st_res = _git(main_root, *st_args, timeout=10)
    if st_res.returncode != 0 or st_res.stdout.strip():
        return "skipped_dirty"
    if dry_run:
        return "would_ff_pull"
    pull_res = _git(main_root, "pull", "--ff-only", remote, target_branch, timeout=60)
    if pull_res.returncode != 0:
        return "failed_ff_pull"
    return "synced_ff_only"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="从子 worktree 安全推送到目标分支，并在主仓干净时快进同步。"
    )
    parser.add_argument("--worktree", required=True, help="子 worktree 仓库路径")
    parser.add_argument("--target-branch", required=True, help="远端目标分支名（如 main / master）")
    parser.add_argument("--remote", default="origin", help="Git 远端名（默认 origin）")
    parser.add_argument("--main-workspace", default=None, help="可选：主工作区路径，仅在干净且位于目标分支时执行 pull --ff-only")
    parser.add_argument(
        "--ignore-untracked-in-main",
        action="store_true",
        help="检查主仓干净时忽略未跟踪文件（仅拦截已跟踪改动）",
    )
    parser.add_argument("--dry-run", action="store_true", help="仅预检不执行 push 与 pull")
    args = parser.parse_args(argv)

    rc, payload = safe_integrate(
        worktree=Path(args.worktree),
        target_branch=args.target_branch,
        remote=args.remote,
        main_workspace=Path(args.main_workspace) if args.main_workspace else None,
        ignore_untracked_in_main=args.ignore_untracked_in_main,
        dry_run=args.dry_run,
    )
    _emit(payload)
    return rc


if __name__ == "__main__":
    sys.exit(main())
