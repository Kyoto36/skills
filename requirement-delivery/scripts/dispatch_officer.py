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
import signal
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
        "device_qa_skill": None,
    }
    raw_device_skill = (role_cfg.get("device_qa_skill") or "").strip()
    if raw_device_skill:
        meta["device_qa_skill"] = str(Path(raw_device_skill).expanduser())

    if preset == "claude":
        default_disallowed = (
            "Bash(git commit *),Bash(git push *),Bash(git stash),"
            "Bash(git stash push *),Bash(git stash save *),Bash(git stash pop *),Bash(git stash drop *),"
            "Bash(git reset *),Bash(git checkout -- *),Bash(git restore *),Bash(git clean -f*)"
        )
        perm_mode = args.permission_mode or "bypassPermissions"
        disallowed = default_disallowed if not args.disallowed_tools else f"{default_disallowed},{args.disallowed_tools}"
        meta["permission_mode"] = perm_mode

        cmd: List[str] = [
            "claude",
            "-p",
            "--verbose",
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
            "--no-chrome",
            "--exclude-dynamic-system-prompt-sections",
        ]
        if args.autocompact:
            cmd.extend(["--autocompact", args.autocompact])
        # Note: intentionally omit --no-session-persistence for `claude -p --output-format stream-json`
        # because Claude Code 2.1.x hangs indefinitely after emitting `system/init` when it is set.
        if args.resume:
            cmd.extend(["--resume", args.resume])
        if args.model:
            cmd.extend(["--model", args.model])
            meta["model_applied"] = args.model
        if args.effort:
            cmd.extend(["--effort", args.effort])
        cmd.extend(["--permission-mode", perm_mode])
        cmd.extend(["--disallowedTools", disallowed])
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
            cmd.append("--")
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
        for extra in args.extra_add_dir or []:
            cmd.extend(["--add-dir", extra])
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
        if args.ephemeral:
            cmd.append("--ephemeral")
        cmd.append("--")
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


RETRY_SIGNAL_RE = re.compile(
    r"(?:Reconnecting\s+\d+/\d+|api_retry|overloaded_error|HTTP\s+503|status\s+503|rate_limit_error)",
    re.I,
)


def _extract_activity_from_raw(raw_line: str) -> Tuple[List[str], Optional[str]]:
    """Extract (`[MILESTONE]` list, latest human-readable tool/step action) from a raw JSONL/plain line."""
    milestones: List[str] = []
    action: Optional[str] = None
    line = raw_line.strip()
    if not line:
        return milestones, None
    if line.startswith("{"):
        try:
            obj = json.loads(line)
        except Exception:
            return milestones, None
        if not isinstance(obj, dict):
            return milestones, None
        mtype = obj.get("type")
        if mtype == "assistant":
            for blk in obj.get("message", {}).get("content", []):
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "text":
                    for ln in str(blk.get("text", "")).splitlines():
                        s = ln.strip()
                        if s.startswith("[MILESTONE]"):
                            milestones.append(s)
                elif btype == "tool_use":
                    tname = str(blk.get("name") or "Tool")
                    inp = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                    if tname == "Bash":
                        cmd_1 = str(inp.get("command") or "").strip().splitlines()
                        snippet = cmd_1[0].strip()[:100] if cmd_1 else ""
                        action = f"Bash: {snippet}" if snippet else "Bash"
                    elif "file_path" in inp or "path" in inp:
                        fp = str(inp.get("file_path") or inp.get("path") or "")
                        short_fp = "/".join(Path(fp).parts[-2:]) if fp else ""
                        action = f"{tname}: {short_fp}" if short_fp else tname
                    else:
                        action = tname
        elif mtype in ("item.started", "item.completed"):
            item = obj.get("item", {})
            if isinstance(item, dict):
                itype = item.get("type")
                if itype == "agent_message" and mtype == "item.completed":
                    txt = item.get("text") or item.get("message") or ""
                    if isinstance(txt, str):
                        for ln in txt.splitlines():
                            s = ln.strip()
                            if s.startswith("[MILESTONE]"):
                                milestones.append(s)
                elif itype in ("command_execution", "CommandExecution"):
                    raw_cmd = item.get("command")
                    if isinstance(raw_cmd, list):
                        cmd_str = " ".join(str(x) for x in raw_cmd)
                    else:
                        cmd_str = str(raw_cmd or "")
                    first_ln = cmd_str.strip().splitlines()
                    snippet = first_ln[-1].strip()[:100] if first_ln else ""
                    action = f"Bash: {snippet}" if snippet else "Bash"
                elif itype in ("file_change", "FileChange"):
                    action = "Edit files"
    elif line.startswith("[MILESTONE]"):
        milestones.append(line)
    return milestones, action


def _pid_alive(pid: Optional[int]) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _write_status_atomic(status_path: Path, data: Dict[str, Any]) -> None:
    tmp_p = status_path.with_suffix(".status.tmp")
    try:
        tmp_p.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp_p, status_path)
    except OSError:
        pass


def run_status_report(run_dir: Path) -> int:
    """Read `<run_dir>/_tmp/*.status.json` and emit an instant live snapshot of all officers."""
    tmp_dir = run_dir / "_tmp"
    officers: List[Dict[str, Any]] = []
    now_epoch = time.time()
    if tmp_dir.is_dir():
        for sp in sorted(tmp_dir.glob("*.status.json")):
            try:
                st = json.loads(sp.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(st, dict):
                continue
            pid = st.get("pid")
            alive = _pid_alive(pid) if st.get("state") == "running" else False
            started_epoch = st.get("started_epoch")
            last_act_epoch = st.get("last_activity_epoch") or started_epoch
            if st.get("state") == "running":
                if isinstance(started_epoch, (int, float)):
                    st["elapsed_seconds"] = round(max(0.0, now_epoch - started_epoch), 1)
                if isinstance(last_act_epoch, (int, float)):
                    st["idle_seconds"] = round(max(0.0, now_epoch - last_act_epoch), 1)
                st["alive"] = alive
                if not alive:
                    st["state"] = "exited_unrecorded"
            officers.append(st)
    running = [o for o in officers if o.get("state") == "running"]
    _emit({
        "event": "status_snapshot",
        "running_count": len(running),
        "total_count": len(officers),
        "officers": officers,
    })
    return 0


def _scan_log_summary(
    log_path: Path,
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str], Optional[Dict[str, Any]]]:
    """Extract (session_id, thread_id, last_milestone, last_message, usage) from JSONL officer log."""
    session_id: Optional[str] = None
    thread_id: Optional[str] = None
    last_milestone: Optional[str] = None
    last_assistant_text: Optional[str] = None
    result_text: Optional[str] = None
    usage_summary: Optional[Dict[str, Any]] = None

    if not log_path.is_file():
        return session_id, thread_id, last_milestone, None, None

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
                if not isinstance(obj, dict):
                    continue
                if not session_id and isinstance(obj.get("session_id"), str):
                    session_id = obj["session_id"]
                if not thread_id and isinstance(obj.get("thread_id"), str):
                    thread_id = obj["thread_id"]

                mtype = obj.get("type")
                if mtype == "assistant":
                    chunks: List[str] = []
                    for blk in obj.get("message", {}).get("content", []):
                        if isinstance(blk, dict) and blk.get("type") == "text":
                            t = str(blk.get("text", "")).strip()
                            if t:
                                chunks.append(t)
                                for ln in t.splitlines():
                                    s = ln.strip()
                                    if s.startswith("[MILESTONE]"):
                                        last_milestone = s
                    if chunks:
                        last_assistant_text = "\n".join(chunks)
                elif mtype == "result":
                    rtxt = obj.get("result")
                    if isinstance(rtxt, str) and rtxt.strip():
                        result_text = rtxt.strip()
                    u = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
                    usage_summary = {
                        "num_turns": obj.get("num_turns"),
                        "input_tokens": u.get("input_tokens"),
                        "cache_read_tokens": u.get("cache_read_input_tokens"),
                        "output_tokens": u.get("output_tokens"),
                        "cost_usd": round(float(obj["total_cost_usd"]), 4)
                        if isinstance(obj.get("total_cost_usd"), (int, float))
                        else None,
                    }
                elif mtype == "item.completed":
                    item = obj.get("item", {})
                    if isinstance(item, dict) and item.get("type") == "agent_message":
                        txt = item.get("text") or item.get("message") or ""
                        if isinstance(txt, str) and txt.strip():
                            last_assistant_text = txt.strip()
                            for ln in txt.splitlines():
                                s = ln.strip()
                                if s.startswith("[MILESTONE]"):
                                    last_milestone = s
                elif mtype == "turn.completed" and isinstance(obj.get("usage"), dict):
                    cu = obj["usage"]
                    usage_summary = {
                        "input_tokens": cu.get("input_tokens"),
                        "cache_read_tokens": cu.get("cached_input_tokens"),
                        "output_tokens": cu.get("output_tokens"),
                    }
            elif line.startswith("[MILESTONE]"):
                last_milestone = line

    final_msg = result_text or last_assistant_text
    return session_id, thread_id, last_milestone, final_msg, usage_summary


def _count_prior_resume_turns(history_path: Path, resume_id: Optional[str]) -> int:
    """Count prior completed turns in `dispatch-history.jsonl` across reused or chained session/thread IDs."""
    target = _audit_id(resume_id)
    if not target or not history_path.is_file():
        return 0
    finished_rows: List[Dict[str, Any]] = []
    try:
        with history_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for raw in fh:
                s = raw.strip()
                if not s.startswith("{"):
                    continue
                ev = json.loads(s)
                if isinstance(ev, dict) and ev.get("event") == "finished":
                    finished_rows.append(ev)
    except Exception:
        return 0

    chain_ids = {target}
    changed = True
    while changed:
        changed = False
        for ev in finished_rows:
            row_ids = {
                ev.get("session_id"),
                ev.get("thread_id"),
                ev.get("resume"),
            } - {None, ""}
            if row_ids & chain_ids and not row_ids.issubset(chain_ids):
                chain_ids |= row_ids
                changed = True

    return sum(
        1
        for ev in finished_rows
        if ({ev.get("session_id"), ev.get("thread_id"), ev.get("resume")} - {None, ""}) & chain_ids
    )


def _wait_with_result_grace(
    proc: subprocess.Popen,
    log_path: Path,
    preset: str,
    grace_seconds: float = 15.0,
    role: Optional[str] = None,
    tag: Optional[str] = None,
    scope: Optional[str] = None,
    status_path: Optional[Path] = None,
    started_epoch: Optional[float] = None,
    stream_events: bool = False,
) -> Tuple[int, bool, int, Optional[str]]:
    """Wait for `proc`, track live tool/milestone activity to `.status.json`, and reap hung Claude groups."""
    offset = 0
    result_seen_at: Optional[float] = None
    result_is_error = False
    last_retry_emit: Optional[float] = None
    step_count = 0
    retry_count = 0
    last_action: Optional[str] = "initializing"
    last_milestone: Optional[str] = None
    t_start_epoch = started_epoch or time.time()
    last_activity_epoch = t_start_epoch
    last_status_flush = 0.0

    def _flush_status(state: str = "running", exit_code: Optional[int] = None) -> None:
        nonlocal last_status_flush
        if status_path is None:
            return
        now_ep = time.time()
        last_status_flush = time.monotonic()
        payload: Dict[str, Any] = {
            "tag": tag,
            "role": role,
            "scope": scope,
            "preset": preset,
            "pid": proc.pid,
            "state": state,
            "started_epoch": round(t_start_epoch, 2),
            "last_activity_epoch": round(last_activity_epoch, 2),
            "elapsed_seconds": round(max(0.0, now_ep - t_start_epoch), 1),
            "idle_seconds": round(max(0.0, now_ep - last_activity_epoch), 1),
            "step_count": step_count,
            "retry_count": retry_count,
            "last_action": last_action,
            "last_milestone": last_milestone,
        }
        if exit_code is not None:
            payload["exit_code"] = exit_code
        _write_status_atomic(status_path, payload)

    _flush_status("running")

    def _drain_lines() -> None:
        nonlocal offset, result_seen_at, result_is_error, last_retry_emit
        nonlocal step_count, retry_count, last_action, last_milestone, last_activity_epoch
        if not log_path.is_file():
            return
        dirty = False
        try:
            size = log_path.stat().st_size
            if size <= offset:
                return
            with log_path.open("rb") as fh:
                fh.seek(offset)
                while True:
                    pos = fh.tell()
                    raw_bytes = fh.readline()
                    if not raw_bytes:
                        break
                    if not raw_bytes.endswith(b"\n") and proc.poll() is None:
                        fh.seek(pos)
                        break
                    offset = fh.tell()
                    raw = raw_bytes.decode("utf-8", errors="replace")
                    last_activity_epoch = time.time()
                    ms_list, act = _extract_activity_from_raw(raw)
                    if act:
                        step_count += 1
                        last_action = act
                        dirty = True
                    if ms_list:
                        last_milestone = ms_list[-1]
                        dirty = True
                        if stream_events:
                            for ms in ms_list:
                                _emit({"event": "milestone", "role": role, "tag": tag, "milestone": ms})
                    if RETRY_SIGNAL_RE.search(raw):
                        retry_count += 1
                        dirty = True
                        now = time.monotonic()
                        if stream_events and (last_retry_emit is None or (now - last_retry_emit) >= 10.0):
                            last_retry_emit = now
                            _emit({"event": "retry_warning", "role": role, "tag": tag, "detail": raw.strip()[:240]})
                    if preset == "claude" and result_seen_at is None:
                        s = raw.strip()
                        if s.startswith("{"):
                            try:
                                obj = json.loads(s)
                                if isinstance(obj, dict) and obj.get("type") == "result":
                                    result_seen_at = time.monotonic()
                                    result_is_error = bool(obj.get("is_error"))
                            except Exception:
                                pass
        except OSError:
            pass
        if dirty:
            _flush_status("running")

    while True:
        rc = proc.poll()
        _drain_lines()
        if rc is not None:
            _flush_status("finished", exit_code=rc)
            return rc, False, step_count, last_action

        if (time.monotonic() - last_status_flush) >= 5.0:
            _flush_status("running")

        if preset == "claude" and result_seen_at is not None and (time.monotonic() - result_seen_at) >= grace_seconds:
            try:
                pgid = os.getpgid(proc.pid)
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                try:
                    pgid = os.getpgid(proc.pid)
                    os.killpg(pgid, signal.SIGKILL)
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
            _drain_lines()
            final_rc = 1 if result_is_error else 0
            _flush_status("finished", exit_code=final_rc)
            return final_rc, True, step_count, last_action

        time.sleep(0.5)


def _emit(payload: Dict[str, Any]) -> None:
    os.write(sys.stdout.fileno(), (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))


def _proxy_detected() -> bool:
    for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        if os.environ.get(k, "").strip():
            return True
    return False


def _detect_online_devices() -> Dict[str, List[str]]:
    """Best-effort probe for connected physical devices (Android/HarmonyOS/iOS)."""
    devices: Dict[str, List[str]] = {"android": [], "harmony": [], "ios": []}

    if shutil.which("adb"):
        try:
            res = subprocess.run(["adb", "devices"], text=True, capture_output=True, timeout=4)
            for ln in res.stdout.splitlines()[1:]:
                parts = ln.strip().split()
                if len(parts) >= 2 and parts[1] == "device":
                    devices["android"].append(parts[0])
        except Exception:
            pass

    if shutil.which("hdc"):
        try:
            res = subprocess.run(["hdc", "list", "targets"], text=True, capture_output=True, timeout=4)
            for ln in res.stdout.splitlines():
                s = ln.strip()
                if s and "[Empty]" not in s and "Empty" != s:
                    devices["harmony"].append(s)
        except Exception:
            pass

    if shutil.which("xcrun"):
        try:
            res = subprocess.run(
                ["xcrun", "devicectl", "list", "devices", "--hide-default-columns", "--columns", "Name", "State"],
                text=True, capture_output=True, timeout=5,
            )
            for ln in res.stdout.splitlines():
                low = ln.lower()
                if "unavailable" not in low and ("connected" in low or "available" in low):
                    devices["ios"].append(ln.strip())
        except Exception:
            pass

    return devices


def _resolve_readonly_deps(run_dir: Path, workspace: Path) -> List[str]:
    """Read optional `readonly_deps` for the matching repo from `<run_dir>/meta.json`."""
    meta_p = run_dir / "meta.json"
    if not meta_p.is_file():
        return []
    try:
        data = json.loads(meta_p.read_text(encoding="utf-8"))
    except Exception:
        return []
    ws_obj = data.get("workspace") or {}
    root_path = Path(ws_obj.get("root_path") or workspace.parent).expanduser()
    repos = ws_obj.get("repos") or []
    deps: List[str] = []
    ws_resolved = workspace.resolve()
    for repo in repos:
        if not isinstance(repo, dict):
            continue
        candidates = [repo.get("isolated_path"), repo.get("original_path")]
        matched = False
        for c in candidates:
            if c and Path(c).expanduser().resolve() == ws_resolved:
                matched = True
                break
        if not matched:
            continue
        for dep in repo.get("readonly_deps") or []:
            if not isinstance(dep, str) or not dep.strip():
                continue
            dp = Path(dep).expanduser()
            if not dp.is_absolute():
                dp = (root_path / dp).resolve()
            if dp.is_dir():
                deps.append(str(dp))
    return deps


def run_env_check(config_path: Path, extra_tools_args: List[str], check_devices: bool = False) -> int:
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

    for item in extra_tools_args or []:
        for raw in item.split(","):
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

    payload: Dict[str, Any] = {
        "event": "env_check",
        "installed": installed,
        "missing": missing,
        "proxy_detected": _proxy_detected(),
    }
    if check_devices:
        payload["devices"] = _detect_online_devices()
    _emit(payload)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Launch a configured CLI officer with legal flags, _tmp logging, and JSON lifecycle events."
    )
    parser.add_argument("--check-env", action="store_true", help="Check configured CLI officers, git, rg, and --extra-tools availability.")
    parser.add_argument("--check-devices", action="store_true", help="Probe connected Android/HarmonyOS/iOS devices (usable alone or with --check-env).")
    parser.add_argument("--status", action="store_true", help="Print live step/action/idle snapshot for all officers in --run-dir.")
    parser.add_argument("--extra-tools", nargs="+", default=[], help="Extra platform CLI tools to probe under --check-env (comma- or space-separated).")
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
    parser.add_argument("--permission-mode", default=None, help="Claude --permission-mode (defaults to bypassPermissions paired with hard git --disallowedTools).")
    parser.add_argument("--allowed-tools", default=None, help="Optional extra Claude --allowedTools string.")
    parser.add_argument("--disallowed-tools", default=None, help="Additional Claude --disallowedTools entries appended to built-in git write guards.")
    parser.add_argument("--autocompact", default="auto", help="Claude --autocompact threshold ('auto', token count >=100000, or '' to disable).")
    parser.add_argument("--ephemeral", action="store_true", help="One-shot session without disk persistence (Stage 1 consults).")
    parser.add_argument("--sandbox", choices=SANDBOX_MODES, help="Codex sandbox for a new or resumed session. Always pass approved danger-full-access explicitly.")
    parser.add_argument("--profile", default=None, help="Override Codex -p profile (pass '' to disable).")
    parser.add_argument("--resume", default=None, help="Existing Claude session_id or Codex thread_id to resume.")
    parser.add_argument("--extra-add-dir", action="append", default=[], help="Additional --add-dir paths for Claude/Codex.")
    parser.add_argument("--dry-run", action="store_true", help="Print resolved argv/cwd/paths without spawning subprocess.")
    args = parser.parse_args()

    config_path = Path(args.config).expanduser().resolve() if args.config else DEFAULT_SKILL_ROOT / "config" / "roles.json"

    if args.check_env:
        return run_env_check(config_path, args.extra_tools, check_devices=args.check_devices)
    if args.check_devices:
        _emit({"event": "device_check", "devices": _detect_online_devices()})
        return 0
    if args.status:
        if not args.run_dir:
            parser.error("--run-dir is required with --status")
        return run_status_report(Path(args.run_dir).expanduser().resolve())

    for req_flag, req_val in (("--role", args.role), ("--tag", args.tag), ("--workspace", args.workspace), ("--run-dir", args.run_dir), ("--prompt-file", args.prompt_file)):
        if not req_val:
            parser.error(f"{req_flag} is required unless --check-env/--check-devices is set")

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
    # Merge explicit --extra-add-dir with repo readonly_deps and configured device_qa_skill dir
    merged_extra: List[str] = list(args.extra_add_dir or [])
    for dep_dir in _resolve_readonly_deps(run_dir, workspace):
        if dep_dir not in merged_extra:
            merged_extra.append(dep_dir)
    role_cfg = _load_role_config(config_path, args.role)
    raw_device_skill = (role_cfg.get("device_qa_skill") or "").strip()
    if raw_device_skill:
        dskill_path = Path(raw_device_skill).expanduser().resolve()
        dskill_dir = str(dskill_path.parent if dskill_path.is_file() else dskill_path)
        if Path(dskill_dir).is_dir() and dskill_dir not in merged_extra:
            merged_extra.append(dskill_dir)
    args.extra_add_dir = merged_extra
    prompt_text = prompt_file.read_text(encoding="utf-8")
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
    status_path = tmp_dir / f"{tag}.status.json"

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
    t0_epoch = time.time()
    launch_error = None
    reaped_after_result = False
    step_count = 0
    last_action: Optional[str] = None
    with log_path.open("wb") as log_fh:
        _append_history(history_path, "started", dispatch)
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(workspace),
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                close_fds=True,
                start_new_session=True,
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
                "status_file": str(status_path),
                "dispatch_id": dispatch["dispatch_id"],
                **meta,
            })
            rc, reaped_after_result, step_count, last_action = _wait_with_result_grace(
                proc,
                log_path,
                meta["preset"],
                role=args.role,
                tag=tag,
                scope=args.scope,
                status_path=status_path,
                started_epoch=t0_epoch,
                stream_events=True,
            )

    prior_turns = _count_prior_resume_turns(history_path, args.resume)
    turn_index = prior_turns + 1
    session_id, thread_id, last_milestone, last_message, usage_summary = _scan_log_summary(log_path)
    last_msg_path: Optional[Path] = None
    if last_message:
        last_msg_path = tmp_dir / f"{tag}.last.md"
        try:
            last_msg_path.write_text(last_message + "\n", encoding="utf-8")
        except OSError:
            last_msg_path = None

    elapsed = round(time.monotonic() - t0, 2)
    recommend_fresh = bool(args.resume and turn_index >= 4) or bool(
        usage_summary and (usage_summary.get("cache_read_tokens") or 0) >= 4_000_000
    )
    _append_history(history_path, "finished", {
        **dispatch,
        "exit_code": rc,
        "elapsed_seconds": elapsed,
        "session_id": _audit_id(session_id),
        "thread_id": _audit_id(thread_id),
        "reaped_after_result": reaped_after_result,
        "turn_index": turn_index,
        "usage": usage_summary,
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
        "last_message_file": str(last_msg_path) if last_msg_path else None,
        "last_message_preview": last_message[:400] if last_message else None,
        "usage": usage_summary,
        "step_count": step_count,
        "last_action": last_action,
        "turn_index": turn_index,
        "recommend_fresh_session": recommend_fresh,
        "reaped_after_result": reaped_after_result,
        "log_path": str(log_path),
        "dispatch_id": dispatch["dispatch_id"],
    })
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
