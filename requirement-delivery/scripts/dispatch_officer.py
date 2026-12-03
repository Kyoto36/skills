#!/usr/bin/env python3
"""Unified, quote-safe CLI officer launcher for `requirement-delivery`.

Builds legal `claude -p`, `codex exec`, `codex exec resume`, `gemini -p`, or
custom commands directly from `config/roles.json`, stores prompt/log/PID files
under `<run_dir>/_tmp/`, emits immediate JSON metadata (`started`) so
`watch_milestone.py` can attach via `--pid`, and extracts `session_id` /
`thread_id` + last `[MILESTONE]` upon completion (`finished`). A small
dispatch history survives cleanup of the raw logs.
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
from uuid import uuid4


DEFAULT_SKILL_ROOT = Path(__file__).resolve().parent.parent
SANDBOX_MODES = ("workspace-write", "read-only", "danger-full-access")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")


def _sanitize_tag(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw.strip()).strip("-")
    return cleaned or f"officer-{int(time.time())}"


def _record_label(raw: str) -> str:
    if not LABEL.fullmatch(raw):
        raise argparse.ArgumentTypeError("Use 1–80 letters, digits, dots, underscores or hyphens, starting with a letter or digit.")
    return raw


def _audit_id(value: Optional[str]) -> Optional[str]:
    return value if value and LABEL.fullmatch(value) else None


def _append_history(path: Path, event: str, fields: Dict[str, Any]) -> None:
    row = {
        "event": event,
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        **fields,
    }
    # Both parallel roles append a complete record in one write.
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        os.write(fd, (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def _resolve_resume_sandbox(args: argparse.Namespace, history_path: Path) -> None:
    """Reuse a recorded sandbox for a Codex thread without granting full access."""
    latest = None
    matched_thread = False
    if history_path.is_file():
        with history_path.open(encoding="utf-8", errors="replace") as history:
            for line in history:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if (not isinstance(row, dict)
                        or row.get("event") != "finished"
                        or row.get("preset") != "codex"
                        or row.get("role") != args.role
                        or args.resume != row.get("thread_id")
                        or row.get("sandbox") not in SANDBOX_MODES):
                    continue
                matched_thread = True
                if args.scope is None or row.get("scope") == args.scope:
                    latest = row

    if latest is None:
        if matched_thread and args.sandbox is None:
            raise ValueError("No sandbox recorded for this thread in the requested scope. Pass the sandbox approved for that scope explicitly.")
        return

    if args.scope is None and isinstance(latest.get("scope"), str):
        args.scope = _audit_id(latest["scope"])
    if args.sandbox is not None:
        return
    if latest["sandbox"] == "danger-full-access":
        raise ValueError("This thread used danger-full-access. Pass --sandbox danger-full-access explicitly if already approved for this scope.")
    args.sandbox = latest["sandbox"]


def _codex_home() -> Path:
    env = os.environ.get("CODEX_HOME", "").strip()
    return Path(env).expanduser() if env else Path.home() / ".codex"


def _codex_profile_exists(profile: str) -> bool:
    if not profile:
        return False
    ch = _codex_home()
    # Codex Profile v2: $CODEX_HOME/<name>.config.toml
    if (ch / f"{profile}.config.toml").is_file():
        return True
    # Legacy profile section inside config.toml
    cfg = ch / "config.toml"
    if cfg.is_file():
        try:
            text = cfg.read_text(encoding="utf-8", errors="ignore")
            if re.search(rf"(?m)^\[profiles\.{re.escape(profile)}\]\s*$", text):
                return True
        except OSError:
            pass
    return False


def _codex_proxy_already_enabled() -> bool:
    cfg = _codex_home() / "config.toml"
    if not cfg.is_file():
        return False
    try:
        text = cfg.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return bool(re.search(r"(?m)^\s*respect_system_proxy\s*=\s*true\b", text))


def _load_role_config(config_path: Path, role: str) -> Dict[str, Any]:
    if not config_path.is_file():
        raise FileNotFoundError(f"Role config not found: {config_path}")
    data = json.loads(config_path.read_text(encoding="utf-8"))
    roles = data.get("roles", {})
    if role not in roles:
        raise KeyError(f"Role '{role}' not found in {config_path}")
    return roles[role]


def build_command(
    args: argparse.Namespace,
    role_cfg: Dict[str, Any],
    prompt_text: str,
) -> Tuple[List[str], Dict[str, Any]]:
    """Construct argv list (no shell quoting hazards) and metadata."""
    preset = (role_cfg.get("cli_preset") or "").strip().lower()
    if role_cfg.get("binding_type") != "cli_tool":
        raise ValueError(
            f"Role '{args.role}' has binding_type='{role_cfg.get('binding_type')}', expected 'cli_tool'."
        )

    catalog = role_cfg.get("parameter_catalog", {}) or {}
    meta: Dict[str, Any] = {
        "preset": preset,
        "resume": args.resume,
        "profile_applied": None,
        "profile_warning": None,
        "sandbox": None,
        "model_applied": None,
        "effort": args.effort,
    }

    if preset == "claude":
        cmd: List[str] = ["claude", "-p", "--verbose", "--output-format", "stream-json"]
        if args.resume:
            cmd.extend(["--resume", args.resume])
        if args.model:
            cmd.extend(["--model", args.model])
            meta["model_applied"] = args.model
        if args.effort:
            cmd.extend(["--effort", args.effort])
        if args.permission_mode:
            cmd.extend(["--permission-mode", args.permission_mode])
        if args.allowed_tools:
            cmd.extend(["--allowedTools", args.allowed_tools])
        cmd.extend(["--add-dir", str(args.run_dir)])
        for extra in args.extra_add_dir or []:
            cmd.extend(["--add-dir", extra])
        cmd.append("--")
        cmd.append(prompt_text)
        return cmd, meta

    if preset == "codex":
        effort = args.effort or "medium"
        meta["effort"] = effort
        # Omit -m if catalog models is ["default"] or requested model is "default"/empty.
        model_val = (args.model or "").strip()
        catalog_models = catalog.get("models") or []
        use_model: Optional[str] = None
        if model_val and model_val != "default" and catalog_models != ["default"]:
            use_model = model_val
        meta["model_applied"] = use_model or "default(config.toml)"

        if args.resume:
            # Strict codex exec resume compatibility: never pass -C, --add-dir, -s, --approve-for-me, -p.
            # Pass -c sandbox_mode=... so resumed turns never silently drop back to read-only.
            sandbox = args.sandbox or "workspace-write"
            meta["sandbox"] = sandbox
            cmd = [
                "codex",
                "exec",
                "resume",
                args.resume,
                "--skip-git-repo-check",
                "--json",
                "-c",
                f"model_reasoning_effort={effort}",
                "-c",
                f'sandbox_mode="{sandbox}"',
            ]
            if sandbox == "workspace-write":
                cmd.extend(["-c", f"sandbox_workspace_write.writable_roots={json.dumps([str(args.run_dir)])}"])
            if not _codex_proxy_already_enabled():
                cmd.extend(["-c", "features.respect_system_proxy=true"])
            if use_model:
                cmd.extend(["-m", use_model])
            cmd.append(prompt_text)
            return cmd, meta

        sandbox = args.sandbox or "workspace-write"
        meta["sandbox"] = sandbox
        cmd = [
            "codex",
            "exec",
            "-C",
            str(args.workspace),
            "--add-dir",
            str(args.run_dir),
            "--skip-git-repo-check",
            "--json",
            "-s",
            sandbox,
            "-c",
            f"model_reasoning_effort={effort}",
        ]
        if not _codex_proxy_already_enabled():
            cmd.extend(["-c", "features.respect_system_proxy=true"])

        profile = (args.profile if args.profile is not None else role_cfg.get("default_profile") or "").strip()
        if profile:
            if _codex_profile_exists(profile):
                cmd.extend(["-p", profile])
                meta["profile_applied"] = profile
            else:
                meta["profile_warning"] = (
                    f"Codex profile '{profile}' not found under {_codex_home()}/{profile}.config.toml "
                    f"or config.toml; omitted -p."
                )

        if use_model:
            cmd.extend(["-m", use_model])
        cmd.append(prompt_text)
        return cmd, meta

    if preset == "gemini":
        cmd = ["gemini", "-p", prompt_text]
        if args.model:
            cmd.extend(["--model", args.model])
            meta["model_applied"] = args.model
        if args.permission_mode:
            cmd.extend(["--approval-mode", args.permission_mode])
        return cmd, meta

    base_cmd = (role_cfg.get("base_command") or "").strip()
    if not base_cmd:
        raise ValueError(f"Unsupported cli_preset '{preset}' and empty base_command.")
    return base_cmd.split() + [prompt_text], meta


def _scan_log_summary(log_path: Path) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Extract (session_id, thread_id, last_milestone) from JSONL officer log."""
    session_id: Optional[str] = None
    thread_id: Optional[str] = None
    last_milestone: Optional[str] = None
    if not log_path.is_file():
        return session_id, thread_id, last_milestone

    with log_path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            line = raw.strip()
            if not line:
                continue
            if line.startswith("{"):
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict):
                    if not session_id and isinstance(obj.get("session_id"), str):
                        session_id = obj["session_id"]
                    if not thread_id and isinstance(obj.get("thread_id"), str):
                        thread_id = obj["thread_id"]
                    # Check assistant text / codex agent_message for [MILESTONE]
                    if obj.get("type") == "assistant":
                        for blk in obj.get("message", {}).get("content", []):
                            if isinstance(blk, dict) and blk.get("type") == "text":
                                for ln in str(blk.get("text", "")).splitlines():
                                    s = ln.strip()
                                    if s.startswith("[MILESTONE]"):
                                        last_milestone = s
                    elif obj.get("type") == "item.completed":
                        item = obj.get("item", {})
                        if isinstance(item, dict) and item.get("type") == "agent_message":
                            txt = item.get("text") or item.get("message") or ""
                            if isinstance(txt, str):
                                for ln in txt.splitlines():
                                    s = ln.strip()
                                    if s.startswith("[MILESTONE]"):
                                        last_milestone = s
            elif line.startswith("[MILESTONE]"):
                last_milestone = line
    return session_id, thread_id, last_milestone


def _emit(payload: Dict[str, Any]) -> None:
    os.write(sys.stdout.fileno(), (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))


def _proxy_detected() -> bool:
    for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        if os.environ.get(k, "").strip():
            return True
    return False


def run_env_check(config_path: Path, extra_tools_raw: str) -> int:
    """Check local availability of configured CLI officer executables, baseline tools, and extra tools."""
    candidates: List[str] = ["git", "rg"]
    if config_path.is_file():
        try:
            data = json.loads(config_path.read_text(encoding="utf-8"))
            for rcfg in (data.get("roles") or {}).values():
                if not isinstance(rcfg, dict) or rcfg.get("binding_type") != "cli_tool":
                    continue
                preset = (rcfg.get("cli_preset") or "").strip().lower()
                if preset in {"claude", "codex", "gemini"}:
                    candidates.append(preset)
                else:
                    base_cmd = (rcfg.get("base_command") or "").strip()
                    if base_cmd:
                        candidates.append(base_cmd.split()[0])
        except Exception:
            pass

    for raw in (extra_tools_raw or "").split(","):
        tool = raw.strip()
        if tool:
            candidates.append(tool)

    seen = set()
    uniq_tools: List[str] = []
    for t in candidates:
        if t not in seen:
            seen.add(t)
            uniq_tools.append(t)

    installed: Dict[str, str] = {}
    missing: List[str] = []
    for t in uniq_tools:
        found = shutil.which(t)
        if found:
            installed[t] = found
        else:
            missing.append(t)

    _emit({
        "event": "env_check",
        "installed": installed,
        "missing": missing,
        "proxy_detected": _proxy_detected(),
    })
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Launch a configured CLI officer with legal flags, _tmp logging, and JSON lifecycle events."
    )
    parser.add_argument("--check-env", action="store_true", help="Check configured CLI officers, git, rg, and --extra-tools availability.")
    parser.add_argument("--extra-tools", default="", help="Comma-separated extra platform CLI tools to probe under --check-env.")
    parser.add_argument("--role", choices=["requirement_officer", "tech_officer", "qa_officer"])
    parser.add_argument("--tag", help="Short label unique among concurrent launches in this run, used for log and PID filenames.")
    parser.add_argument("--scope", type=_record_label, help="Stable name for the repo or platform used across a session.")
    parser.add_argument("--reason-code", type=_record_label, help="Optional short retry reason or defect ID for the dispatch history.")
    parser.add_argument("--workspace", help="Target workspace or repo directory.")
    parser.add_argument("--run-dir", help="Conversation Artifacts run directory.")
    parser.add_argument("--prompt-file", help="Path to UTF-8 prompt file.")
    parser.add_argument("--config", default=None, help="Optional roles.json path (defaults to <skill_root>/config/roles.json).")
    parser.add_argument("--model", default=None, help="Selected model or alias.")
    parser.add_argument("--effort", default="medium", help="Reasoning effort (low|medium|high|xhigh|max).")
    parser.add_argument("--permission-mode", default=None, help="Claude --permission-mode (acceptEdits|auto|bypassPermissions|plan).")
    parser.add_argument("--allowed-tools", default=None, help="Claude --allowedTools string.")
    parser.add_argument("--sandbox", choices=SANDBOX_MODES, help="Codex sandbox for a new or resumed session. Always pass approved danger-full-access explicitly.")
    parser.add_argument("--profile", default=None, help="Override Codex -p profile (pass '' to disable).")
    parser.add_argument("--resume", default=None, help="Existing Claude session_id or Codex thread_id to resume.")
    parser.add_argument("--extra-add-dir", action="append", default=[], help="Additional --add-dir paths for Claude.")
    parser.add_argument("--dry-run", action="store_true", help="Print resolved argv/cwd/paths without spawning subprocess.")
    args = parser.parse_args()

    config_path = Path(args.config).expanduser().resolve() if args.config else DEFAULT_SKILL_ROOT / "config" / "roles.json"

    if args.check_env:
        return run_env_check(config_path, args.extra_tools)

    for req_flag, req_val in (("--role", args.role), ("--tag", args.tag), ("--workspace", args.workspace), ("--run-dir", args.run_dir), ("--prompt-file", args.prompt_file)):
        if not req_val:
            parser.error(f"{req_flag} is required unless --check-env is set")

    workspace = Path(args.workspace).expanduser().resolve()
    run_dir = Path(args.run_dir).expanduser().resolve()
    prompt_file = Path(args.prompt_file).expanduser().resolve()

    if not workspace.is_dir():
        _emit({"event": "error", "message": f"Workspace directory does not exist: {workspace}"})
        return 2
    if not prompt_file.is_file():
        _emit({"event": "error", "message": f"Prompt file does not exist: {prompt_file}"})
        return 2

    args.workspace = str(workspace)
    args.run_dir = str(run_dir)
    prompt_text = prompt_file.read_text(encoding="utf-8")
    role_cfg = _load_role_config(config_path, args.role)
    history_path = run_dir / "dispatch-history.jsonl"
    if args.resume and (role_cfg.get("cli_preset") or "").strip().lower() == "codex":
        try:
            _resolve_resume_sandbox(args, history_path)
        except ValueError as exc:
            _emit({"event": "error", "message": str(exc)})
            return 2
    argv, meta = build_command(args, role_cfg, prompt_text)

    tmp_dir = run_dir / "_tmp"
    tag = _sanitize_tag(args.tag)
    log_path = tmp_dir / f"{tag}.jsonl"
    pid_path = tmp_dir / f"{tag}.pid"

    if args.dry_run:
        redacted_argv = argv[:-1] + [f"<PROMPT:{len(prompt_text)} chars from {prompt_file.name}>"]
        _emit({
            "event": "dry_run",
            "role": args.role,
            "tag": tag,
            "cwd": str(workspace),
            "log_path": str(log_path),
            "pid_file": str(pid_path),
            "argv": redacted_argv,
            **meta,
        })
        return 0

    if not shutil.which(argv[0]):
        _emit({
            "event": "missing_tool",
            "tool": argv[0],
            "role": args.role,
            "message": f"Required CLI executable '{argv[0]}' was not found on PATH. Ask the user whether to install it now.",
        })
        return 127

    tmp_dir.mkdir(parents=True, exist_ok=True)
    dispatch = {
        "dispatch_id": uuid4().hex,
        "role": args.role,
        "tag": tag,
        "scope": args.scope,
        "reason_code": args.reason_code,
        "preset": meta["preset"],
        "resume": _audit_id(args.resume),
        "profile_applied": _audit_id(meta["profile_applied"]),
        "sandbox": meta["sandbox"],
    }
    t0 = time.monotonic()
    launch_error = None
    with log_path.open("wb") as log_fh:
        _append_history(history_path, "started", dispatch)
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(workspace),
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
            )
        except OSError as exc:
            launch_error = str(exc)
            rc = 126
        else:
            pid_path.write_text(f"{proc.pid}\n", encoding="utf-8")
            _emit({
                "event": "started",
                "role": args.role,
                "tag": tag,
                "pid": proc.pid,
                "cwd": str(workspace),
                "log_path": str(log_path),
                "pid_file": str(pid_path),
                "dispatch_id": dispatch["dispatch_id"],
                **meta,
            })
            rc = proc.wait()

    session_id, thread_id, last_milestone = _scan_log_summary(log_path)
    elapsed = round(time.monotonic() - t0, 2)
    _append_history(history_path, "finished", {
        **dispatch,
        "exit_code": rc,
        "elapsed_seconds": elapsed,
        "session_id": _audit_id(session_id),
        "thread_id": _audit_id(thread_id),
    })
    if launch_error is not None:
        _emit({"event": "error", "message": launch_error})
        return rc
    _emit({
        "event": "finished",
        "role": args.role,
        "tag": tag,
        "exit_code": rc,
        "elapsed_seconds": elapsed,
        "session_id": session_id,
        "thread_id": thread_id,
        "last_milestone": last_milestone,
        "log_path": str(log_path),
        "dispatch_id": dispatch["dispatch_id"],
    })
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
