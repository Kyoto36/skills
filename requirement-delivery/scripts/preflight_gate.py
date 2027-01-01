#!/usr/bin/env python3
"""Zero-Token deterministic preflight gate for `requirement-delivery` v1.2.0.

Inspired by Trust Engineering (Poteto / `@poteto`):
1. Runs deterministic checks BEFORE waking the LLM review officer (`review_officer`).
2. Scans uncommitted `git diff` + untracked files for "slop" signals:
   - Newly introduced `TODO` / `FIXME` / `HACK` / `XXX` markers
   - Magic sleep / arbitrary delay workarounds (`setTimeout`, `Future.delayed`, `time.sleep`, `Thread.sleep`)
   - Long consecutive comment blocks (>=5 lines) that often indicate defensive slop comments
3. Enforces the 3-Bucket Script Governance rule:
   - Highlights any newly added `.py`, `.sh`, or lint/CI config files so Gate 4 explicitly
     decides whether they belong in the project repo (Bucket 1) or should be moved to `_tmp/` (Bucket 3).
4. Optionally runs auto-detected stack static checks (`--run-checks`) with output capped.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


TODO_RE = re.compile(r"\b(?:TODO|FIXME|HACK|XXX)\b")
DELAY_RE = re.compile(r"(?:\bsetTimeout\s*\(|\bFuture\.delayed\s*\(|\btime\.sleep\s*\(|\bThread\.sleep\s*\(|\bTask\.sleep\s*\()")
DOC_BLOCK_START_RE = re.compile(r"^\s*/\*\*(?!/)")
PLAIN_BLOCK_START_RE = re.compile(r"^\s*/\*(?!\*)")
DOC_LINE_RE = re.compile(r"^\s*///")
SLASH_INLINE_COMMENT_RE = re.compile(r"^\s*//(?!/?/)")
HASH_INLINE_COMMENT_RE = re.compile(r"^\s*#(?!\!)")
BLOCK_CONT_RE = re.compile(r"^\s*\*")

HASH_COMMENT_EXTENSIONS = {
    ".py", ".pyi", ".sh", ".bash", ".zsh", ".rb", ".pl", ".r",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".properties",
    ".mk", ".cmake", ".tf", ".tfvars", ".env",
}
HASH_COMMENT_FILENAMES = {
    "Makefile", "Dockerfile", "CMakeLists.txt", "Gemfile", "Podfile",
    "Rakefile", "Brewfile", ".gitignore", ".dockerignore",
}
NON_CODE_COMMENT_SKIP_EXTENSIONS = {
    ".md", ".markdown", ".rst", ".txt", ".json", ".jsonl", ".csv", ".tsv", ".svg", ".lock",
}

TOOLING_EXTENSIONS = {".py", ".sh", ".bash", ".zsh"}
TOOLING_FILENAMES = {
    "analysis_options.yaml",
    "ruff.toml",
    ".eslintrc",
    ".eslintrc.json",
    ".eslintrc.js",
    "eslint.config.js",
    "eslint.config.mjs",
    "pyproject.toml",
    ".flake8",
    ".pre-commit-config.yaml",
    "Makefile",
}


def _run_git(repo: Path, args: List[str], timeout: float = 10.0) -> Tuple[int, str]:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    return res.returncode, res.stdout or ""


def _is_tooling_file(rel_path: str) -> bool:
    p = Path(rel_path)
    if p.name in TOOLING_FILENAMES:
        return True
    if p.suffix.lower() in TOOLING_EXTENSIONS and (
        "scripts/" in rel_path or "tools/" in rel_path or "/" not in rel_path or "mock" in p.name.lower()
    ):
        return True
    if rel_path.startswith(".github/workflows/"):
        return True
    return False


def _comment_style_for_file(file_path: str) -> str:
    """Return 'hash', 'slash', 'both', or 'none' so `#expect`/`#if`/`#[test]` are never misclassified as comments."""
    p = Path(file_path)
    ext = p.suffix.lower()
    if ext in NON_CODE_COMMENT_SKIP_EXTENSIONS:
        return "none"
    if p.name in HASH_COMMENT_FILENAMES or ext in HASH_COMMENT_EXTENSIONS:
        return "hash"
    if ext == ".php":
        return "both"
    return "slash"


def _scan_added_lines(file_path: str, added_lines: List[Tuple[int, str]]) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    comment_streak = 0
    comment_start = 0
    in_doc_block = False
    in_plain_block = False
    is_test_file = any(tok in file_path.lower() for tok in ("test/", "tests/", "_test.", ".test.", ".spec."))
    comment_style = _comment_style_for_file(file_path)

    def _flush_streak() -> None:
        nonlocal comment_streak
        if comment_streak >= 6:
            findings.append({
                "type": "long_comment_block",
                "file": file_path,
                "line": comment_start,
                "snippet": f"{comment_streak} consecutive comment lines (check for defensive slop comments)",
            })
        comment_streak = 0

    for lineno, text in added_lines:
        if TODO_RE.search(text):
            findings.append({"type": "todo_marker", "file": file_path, "line": lineno, "snippet": text.strip()[:120]})
        if not is_test_file and DELAY_RE.search(text):
            findings.append({"type": "magic_delay", "file": file_path, "line": lineno, "snippet": text.strip()[:120]})

        if comment_style == "none":
            continue

        if comment_style in ("slash", "both"):
            if in_doc_block:
                _flush_streak()
                if "*/" in text:
                    in_doc_block = False
                continue

            if DOC_BLOCK_START_RE.match(text):
                _flush_streak()
                if "*/" not in text[text.find("/**") + 3 :]:
                    in_doc_block = True
                continue

            if DOC_LINE_RE.match(text):
                _flush_streak()
                continue

            if PLAIN_BLOCK_START_RE.match(text):
                if comment_streak == 0:
                    comment_start = lineno
                comment_streak += 1
                if "*/" not in text[text.find("/*") + 2 :]:
                    in_plain_block = True
                continue

            if in_plain_block:
                if comment_streak == 0:
                    comment_start = lineno
                comment_streak += 1
                if "*/" in text:
                    in_plain_block = False
                continue

        is_inline_comment = (
            (comment_style in ("slash", "both") and bool(SLASH_INLINE_COMMENT_RE.match(text)))
            or (comment_style in ("hash", "both") and bool(HASH_INLINE_COMMENT_RE.match(text)))
        )
        if is_inline_comment:
            if comment_streak == 0:
                comment_start = lineno
            comment_streak += 1
        elif comment_style in ("slash", "both") and BLOCK_CONT_RE.match(text):
            # Continuation lines of an existing doc comment hunk in unified=0 diff
            _flush_streak()
        else:
            _flush_streak()

    _flush_streak()
    return findings


def _parse_unified_diff(diff_text: str) -> Dict[str, List[Tuple[int, str]]]:
    by_file: Dict[str, List[Tuple[int, str]]] = {}
    cur_file: Optional[str] = None
    cur_line = 0
    for raw in diff_text.splitlines():
        if raw.startswith("+++ b/"):
            cur_file = raw[6:].strip()
            by_file.setdefault(cur_file, [])
        elif raw.startswith("@@ "):
            m = re.search(r"\+(\d+)", raw)
            cur_line = int(m.group(1)) if m else 0
        elif cur_file and raw.startswith("+") and not raw.startswith("+++"):
            by_file[cur_file].append((cur_line, raw[1:]))
            cur_line += 1
        elif cur_file and not raw.startswith("-"):
            cur_line += 1
    return by_file


def _run_stack_checks(repo: Path) -> List[Dict[str, Any]]:
    checks: List[Dict[str, Any]] = []
    if (repo / "pubspec.yaml").is_file() and shutil.which("flutter"):
        res = subprocess.run(
            ["flutter", "analyze", "--no-pub"],
            cwd=str(repo),
            stdin=subprocess.DEVNULL,
            text=True,
            capture_output=True,
            timeout=120,
        )
        tail = "\n".join(((res.stdout or "") + "\n" + (res.stderr or "")).strip().splitlines()[-20:])
        checks.append({"tool": "flutter analyze --no-pub", "exit_code": res.returncode, "passed": res.returncode == 0, "tail": tail})
    if ((repo / "pyproject.toml").is_file() or (repo / "ruff.toml").is_file()) and shutil.which("ruff"):
        res = subprocess.run(
            ["ruff", "check", "."],
            cwd=str(repo),
            stdin=subprocess.DEVNULL,
            text=True,
            capture_output=True,
            timeout=60,
        )
        tail = "\n".join(((res.stdout or "") + "\n" + (res.stderr or "")).strip().splitlines()[-20:])
        checks.append({"tool": "ruff check .", "exit_code": res.returncode, "passed": res.returncode == 0, "tail": tail})
    return checks


SERVER_PATH_SEGMENTS = {
    "goserver",
    "server",
    "backend",
    "api",
    "cmd",
    "services",
    "deploy",
}
MOBILE_PATH_SEGMENTS = {
    "android",
    "androidapp",
    "composeapp",
    "ios",
    "ohos",
    "harmony",
    "flutter",
    "mobile",
}
MOBILE_CODE_EXTS = {".kt", ".java", ".dart", ".swift", ".ets"}


def _is_doc_or_test_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lower()
    parts = [p for p in norm.split("/") if p]
    name = parts[-1] if parts else ""
    if name.endswith(".md") or "docs" in parts:
        return True
    if any(p in {"test", "tests", "__tests__", "androidtest", "unittest"} for p in parts):
        return True
    if name.endswith("_test.go") or name.startswith("test_") or name.endswith("test.kt") or name.endswith("test.java"):
        return True
    return False


def _detect_verification_gates(changed_files: List[str]) -> List[str]:
    """根据改动路径确定性识别需触发的部署/真机验证门禁。"""
    gates: set[str] = set()
    for fp in changed_files:
        if _is_doc_or_test_path(fp):
            continue
        norm = fp.replace("\\", "/").lower()
        parts = [p for p in norm.split("/") if p]
        name = parts[-1] if parts else ""
        suffix = Path(name).suffix

        # 服务端 / 部署配置改动 -> 需用户抉择是否先部署再测
        if (
            any(p in SERVER_PATH_SEGMENTS for p in parts[:-1])
            or name == "dockerfile"
            or name.startswith("docker-compose")
            or name.startswith("compose.")
            or suffix in {".go", ".sql"}
        ):
            gates.add("server_deploy_decision_required")

        # 移动端代码或清单/资源改动 -> 需真机验收
        if (
            any(
                p in MOBILE_PATH_SEGMENTS or p.endswith("android") or p.endswith("ios")
                for p in parts[:-1]
            )
            or suffix in MOBILE_CODE_EXTS
            or name == "androidmanifest.xml"
        ):
            gates.add("device_qa_required")
    return sorted(gates)


def run_preflight(repo: Path, run_checks: bool = False, max_files_warn: int = 5) -> Dict[str, Any]:
    rc_top, top_out = _run_git(repo, ["rev-parse", "--show-toplevel"])
    if rc_top != 0:
        return {"event": "preflight_gate", "repo": str(repo), "is_git": False, "passed": True, "warnings": ["Non-Git directory skipped."]}

    repo_root = Path(top_out.strip())
    _, status_out = _run_git(repo_root, ["status", "--porcelain", "-uall"])
    changed_files: List[str] = []
    added_files: List[str] = []
    for ln in status_out.splitlines():
        if len(ln) < 4:
            continue
        code = ln[:2]
        fp = ln[3:].strip().strip('"')
        if " -> " in fp:
            fp = fp.split(" -> ", 1)[1].strip()
        changed_files.append(fp)
        if "?" in code or "A" in code:
            added_files.append(fp)

    _, diff_out = _run_git(repo_root, ["diff", "--unified=0", "HEAD"])
    added_by_file = _parse_unified_diff(diff_out)

    # Also inspect untracked text files for slop signals
    for fp in added_files:
        if fp not in added_by_file:
            full = repo_root / fp
            if full.is_file() and full.stat().st_size <= 256_000:
                try:
                    lines = full.read_text(encoding="utf-8").splitlines()
                    added_by_file[fp] = [(i + 1, l) for i, l in enumerate(lines)]
                except Exception:
                    pass

    slop_findings: List[Dict[str, Any]] = []
    for fp, lines in sorted(added_by_file.items()):
        slop_findings.extend(_scan_added_lines(fp, lines))

    new_tooling_files = sorted(fp for fp in added_files if _is_tooling_file(fp))
    scope_warning = (
        f"Changed {len(changed_files)} files (exceeds narrow-task target of <= {max_files_warn} files)."
        if len(changed_files) > max_files_warn
        else None
    )

    stack_checks = _run_stack_checks(repo_root) if run_checks else []
    checks_ok = all(c["passed"] for c in stack_checks)
    passed = checks_ok and len(slop_findings) == 0
    verification_gates = _detect_verification_gates(changed_files)

    return {
        "event": "preflight_gate",
        "repo": str(repo_root),
        "is_git": True,
        "changed_file_count": len(changed_files),
        "changed_files": changed_files,
        "narrow_task_warning": scope_warning,
        "new_tooling_files_need_approval": new_tooling_files,
        "verification_gates": verification_gates,
        "slop_findings_count": len(slop_findings),
        "slop_findings": slop_findings[:30],
        "stack_checks": stack_checks,
        "passed": passed,
    }


def run_preflight_batch(repos: List[Path], run_checks: bool = False, max_files_warn: int = 5) -> Dict[str, Any]:
    results: List[Dict[str, Any]] = []
    failed_repos: List[str] = []
    new_tooling: List[str] = []
    all_gates: set[str] = set()
    total_changed = 0
    total_slop = 0
    for repo in repos:
        res = run_preflight(repo, run_checks=run_checks, max_files_warn=max_files_warn)
        results.append(res)
        total_changed += int(res.get("changed_file_count", 0))
        total_slop += int(res.get("slop_findings_count", 0))
        all_gates.update(res.get("verification_gates", []))
        repo_name = Path(res.get("repo", str(repo))).name
        for tf in res.get("new_tooling_files_need_approval", []):
            new_tooling.append(f"{repo_name}:{tf}")
        if not res.get("passed", False):
            failed_repos.append(str(res.get("repo", repo)))
    return {
        "event": "preflight_gate_batch",
        "repo_count": len(results),
        "passed": len(failed_repos) == 0,
        "failed_repos": failed_repos,
        "total_changed_files": total_changed,
        "total_slop_findings": total_slop,
        "new_tooling_files_need_approval": sorted(new_tooling),
        "verification_gates": sorted(all_gates),
        "results": results,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="0-Token deterministic preflight gate (No-Slop + 3-Bucket script audit + stack checks).")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--repo", help="Target Git repository directory.")
    group.add_argument("--repos", help="Comma-separated target Git repository directories for single-command batch preflight.")
    parser.add_argument("--run-checks", action="store_true", help="Also run auto-detected stack static checks (e.g. flutter analyze, ruff).")
    parser.add_argument("--max-files-warn", type=int, default=5, help="Warn if changed files exceed narrow-task target (default: 5).")
    args = parser.parse_args(argv)

    if args.repos:
        repo_list = [Path(p.strip()).expanduser().resolve() for p in args.repos.split(",") if p.strip()]
        if not repo_list:
            parser.error("--repos must include at least one repository path.")
        res = run_preflight_batch(repo_list, run_checks=args.run_checks, max_files_warn=args.max_files_warn)
    else:
        res = run_preflight(Path(args.repo).expanduser().resolve(), run_checks=args.run_checks, max_files_warn=args.max_files_warn)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
