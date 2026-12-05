#!/usr/bin/env python3
"""Unified, quote-safe CLI officer launcher for `requirement-delivery` v1.0.0.

Key v1.0.0 upgrades:
- Dynamic role registry from `config/roles.json` (no hardcoded 3-role enum).
- Pluggable provider adapters (`claude`, `codex`, `agy`, `gemini`, `custom`) under `scripts/adapters/`.
- Baseline + runtime dynamic model/effort routing (`--tier` resolved via `default_routing`,
  overridable via `--model`/`--effort` with `--escalation-reason` logged to dispatch-history.jsonl).
- Pre- and post-dispatch Git dirty audits across BOTH main workspace and `readonly_deps`,
  plus optional `--allowed-paths` fence validation and `--isolate-shard` worktree isolation.
"""

from __future__ import annotations

import argparse
import fnmatch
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
from typing import Any, Dict, List, Optional, Set, Tuple
from uuid import uuid4

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from adapters import get_adapter
from adapters.base import RETRY_SIGNAL_RE
from probe_env import detect_online_devices, probe_baseline_tools


DEFAULT_SKILL_ROOT = SCRIPT_DIR.parent
SANDBOX_MODES = ("workspace-write", "read-only", "danger-full-access")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")


def _sanitize_tag(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw.strip()).strip("-")
    return cleaned or f"officer-{int(time.time())}"


def _record_label(raw: str) -> str:
    if not LABEL.fullmatch(raw):
        raise argparse.ArgumentTypeError("Use 1–80 letters, digits, dots, underscores or hyphens, starting a letter or digit.")
    return raw


def _audit_id(value: Optional[str]) -> Optional[str]:
    return value if value and LABEL.fullmatch(value) else None


def _emit(payload: Dict[str, Any]) -> None:
    os.write(sys.stdout.fileno(), (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))


def _append_history(path: Path, event: str, fields: Dict[str, Any]) -> None:
    row = {
        "event": event,
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        **fields,
    }
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        os.write(fd, (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def _load_roles_data(config_path: Path) -> Dict[str, Any]:
    if not config_path.is_file():
        raise FileNotFoundError(f"Role config not found: {config_path}")
    data = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("roles"), dict):
        raise ValueError(f"Invalid roles config schema: {config_path}")
    return data


def _load_role_config(config_path: Path, role: str) -> Dict[str, Any]:
    roles = _load_roles_data(config_path)["roles"]
    if role not in roles:
        raise KeyError(f"Role '{role}' not found in {config_path}. Configured roles: {', '.join(sorted(roles))}")
    return roles[role]


def _resolve_provider(role_cfg: Dict[str, Any]) -> str:
    return (role_cfg.get("provider") or role_cfg.get("cli_preset") or "").strip().lower()


def _resolve_model_and_effort(
    role_cfg: Dict[str, Any],
    tier: Optional[str],
    cli_model: Optional[str],
    cli_effort: Optional[str],
) -> Tuple[Optional[str], Optional[str], str]:
    """Resolve effective (model, effort, source_note) supporting default_routing + dynamic overrides."""
    routing = role_cfg.get("default_routing") if isinstance(role_cfg.get("default_routing"), dict) else {}
    tier_entry = routing.get(tier) if (tier and isinstance(routing.get(tier), dict)) else None

    # Fixed mode locks to fixed_model/default_routing unless absent
    sel_mode = str(role_cfg.get("selection_mode") or "auto_with_baseline")
    base_model = (tier_entry or {}).get("model") or role_cfg.get("fixed_model")
    base_effort = (tier_entry or {}).get("effort")

    if sel_mode == "fixed" and role_cfg.get("fixed_model"):
        eff_model = str(role_cfg["fixed_model"])
        eff_effort = cli_effort or base_effort or "medium"
        return eff_model, eff_effort, "fixed"

    eff_model = cli_model or (str(base_model) if base_model else None)
    eff_effort = cli_effort or (str(base_effort) if base_effort else "medium")
    if cli_model:
        source = f"runtime_override(tier={tier or 'none'})"
    elif tier_entry:
        source = f"baseline_routing({tier})"
    else:
        source = "default"
    return eff_model, eff_effort, source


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
                if (
                    not isinstance(row, dict)
                    or row.get("event") != "finished"
                    or row.get("preset") != "codex"
                    or row.get("role") != args.role
                    or args.resume != row.get("thread_id")
                    or row.get("sandbox") not in SANDBOX_MODES
                ):
                    continue
                matched_thread = True
                if args.scope is None or row.get("scope") == args.scope:
                    latest = row

    if latest is None:
        if matched_thread and args.sandbox is None:
            raise ValueError("No sandbox recorded for this thread in the requested scope. Pass --sandbox explicitly.")
        return

    if args.scope is None and isinstance(latest.get("scope"), str):
        args.scope = _audit_id(latest["scope"])
    if args.sandbox is not None:
        return
    if latest["sandbox"] == "danger-full-access":
        raise ValueError("This thread used danger-full-access. Pass --sandbox danger-full-access explicitly if already approved for this scope.")
    args.sandbox = latest["sandbox"]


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
        if not any(c and Path(c).expanduser().resolve() == ws_resolved for c in candidates):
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


def _git_dirty_paths(repo_dir: Path) -> Optional[Set[str]]:
    """Return set of dirty paths in a Git repo via `git status --porcelain`, or None if not a git repo."""
    if not repo_dir.is_dir():
        return None
    try:
        res = subprocess.run(
            ["git", "status", "--porcelain", "-uall"],
            cwd=str(repo_dir),
            stdin=subprocess.DEVNULL,
            text=True,
            capture_output=True,
            timeout=6,
        )
        if res.returncode != 0:
            return None
        paths: Set[str] = set()
        for ln in res.stdout.splitlines():
            if len(ln) >= 4:
                p = ln[3:].strip()
                if " -> " in p:
                    p = p.split(" -> ", 1)[1].strip()
                paths.add(p.strip('"'))
        return paths
    except Exception:
        return None


def _load_baseline_dirty(run_dir: Path, workspace: Path) -> Set[str]:
    meta_p = run_dir / "meta.json"
    if not meta_p.is_file():
        return set()
    try:
        data = json.loads(meta_p.read_text(encoding="utf-8"))
        ws = data.get("workspace") or {}
        bdf = ws.get("baseline_dirty_files")
        if isinstance(bdf, list):
            return {str(x) for x in bdf}
        if isinstance(bdf, dict):
            res: Set[str] = set()
            for k, v in bdf.items():
                if Path(k).expanduser().resolve() == workspace.resolve() and isinstance(v, list):
                    res.update(str(x) for x in v)
            return res
    except Exception:
        pass
    return set()


def _matches_any_glob(rel_path: str, globs: List[str]) -> bool:
    return any(fnmatch.fnmatch(rel_path, pat.strip()) for pat in globs if pat.strip())


def _create_shard_worktree(workspace: Path, run_dir: Path, tag: str) -> Tuple[Optional[Path], Optional[str]]:
    """Create an isolated git worktree under `<run_dir>/_tmp/shards/<tag>` for concurrent same-repo tasks."""
    shards_root = run_dir / "_tmp" / "shards"
    shards_root.mkdir(parents=True, exist_ok=True)
    shard_dir = shards_root / tag
    if shard_dir.exists():
        shutil.rmtree(shard_dir, ignore_errors=True)
    branch_name = f"rd-shard-{_sanitize_tag(tag)}-{int(time.time())}"
    res = subprocess.run(
        ["git", "worktree", "add", "-b", branch_name, str(shard_dir), "HEAD"],
        cwd=str(workspace),
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        timeout=15,
    )
    if res.returncode != 0:
        return None, (res.stderr or res.stdout or "git worktree add failed").strip()
    return shard_dir, branch_name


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
            started_ep = st.get("started_epoch")
            last_act_ep = st.get("last_activity_epoch") or started_ep
            if st.get("state") == "running":
                if isinstance(started_ep, (int, float)):
                    st["elapsed_seconds"] = round(max(0.0, now_epoch - started_ep), 1)
                if isinstance(last_act_ep, (int, float)):
                    st["idle_seconds"] = round(max(0.0, now_epoch - last_act_ep), 1)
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


def _wait_with_adapter(
    proc: subprocess.Popen,
    log_path: Path,
    adapter: Any,
    preset: str,
    grace_seconds: float = 15.0,
    role: Optional[str] = None,
    tag: Optional[str] = None,
    scope: Optional[str] = None,
    status_path: Optional[Path] = None,
    started_epoch: Optional[float] = None,
    stream_events: bool = True,
) -> Tuple[int, bool, int, Optional[str]]:
    offset = 0
    result_seen_at: Optional[float] = None
    result_is_error = False
    last_retry_emit: Optional[float] = None
    step_count = 0
    retry_count = 0
    repeat_cmd_streak = 0
    last_cmd_key: Optional[str] = None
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
            "repeat_cmd_streak": repeat_cmd_streak,
            "last_action": last_action,
            "last_milestone": last_milestone,
        }
        if exit_code is not None:
            payload["exit_code"] = exit_code
        _write_status_atomic(status_path, payload)

    _flush_status("running")

    def _drain_lines() -> None:
        nonlocal offset, result_seen_at, result_is_error, last_retry_emit
        nonlocal step_count, retry_count, repeat_cmd_streak, last_cmd_key
        nonlocal last_action, last_milestone, last_activity_epoch
        if not log_path.is_file():
            return
        dirty = False
        try:
            if log_path.stat().st_size <= offset:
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
                    ms_list, act, cmd_key = adapter.extract_activity(raw)
                    if act:
                        step_count += 1
                        last_action = act
                        dirty = True
                    if cmd_key:
                        if cmd_key == last_cmd_key:
                            repeat_cmd_streak += 1
                        else:
                            last_cmd_key = cmd_key
                            repeat_cmd_streak = 1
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
                        term = adapter.detect_result_seen(raw)
                        if term is not None:
                            result_seen_at = time.monotonic()
                            result_is_error = term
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
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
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


def _count_prior_resume_turns(history_path: Path, resume_id: Optional[str]) -> int:
    target = _audit_id(resume_id)
    if not target or not history_path.is_file():
        return 0
    finished_rows: List[Dict[str, Any]] = []
    try:
        with history_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for raw in fh:
                s = raw.strip()
                if s.startswith("{"):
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
            row_ids = {ev.get("session_id"), ev.get("thread_id"), ev.get("resume")} - {None, ""}
            if row_ids & chain_ids and not row_ids.issubset(chain_ids):
                chain_ids |= row_ids
                changed = True

    return sum(
        1
        for ev in finished_rows
        if ({ev.get("session_id"), ev.get("thread_id"), ev.get("resume")} - {None, ""}) & chain_ids
    )


def run_env_check(config_path: Path, extra_tools_args: List[str], check_devices: bool = False) -> int:
    tools_res = probe_baseline_tools(extra_tools_args)
    providers_checked: Dict[str, Any] = {}
    if config_path.is_file():
        try:
            roles = _load_roles_data(config_path)["roles"]
            for role_id, rcfg in roles.items():
                if not isinstance(rcfg, dict) or rcfg.get("binding_type") != "cli_tool":
                    continue
                prov = _resolve_provider(rcfg)
                if prov and prov not in providers_checked:
                    try:
                        providers_checked[prov] = get_adapter(prov).probe().to_dict()
                    except Exception as exc:
                        providers_checked[prov] = {"provider": prov, "installed": False, "error": str(exc)}
        except Exception:
            pass

    payload: Dict[str, Any] = {
        "event": "env_check",
        "installed": tools_res["installed"],
        "missing": tools_res["missing"],
        "providers": providers_checked,
    }
    if check_devices:
        payload["devices"] = detect_online_devices()
    _emit(payload)
    return 0


def build_command_for_role(
    args: argparse.Namespace,
    role_cfg: Dict[str, Any],
    prompt_text: str,
) -> Tuple[List[str], Dict[str, Any], Any]:
    if role_cfg.get("binding_type") != "cli_tool":
        raise ValueError(
            f"Role '{args.role}' has binding_type='{role_cfg.get('binding_type')}', expected 'cli_tool'. "
            "For custom_agent/prompt_role, use host native subagents (references/session-runtime.md)."
        )
    provider = _resolve_provider(role_cfg)
    adapter = get_adapter(provider)
    eff_model, eff_effort, routing_source = _resolve_model_and_effort(
        role_cfg, args.tier, args.model, args.effort
    )
    readonly = bool(args.readonly or role_cfg.get("readonly", False))
    cmd, meta = adapter.build_command(
        prompt_text=prompt_text,
        workspace=str(args.workspace),
        run_dir=str(args.run_dir),
        role_cfg=role_cfg,
        model=eff_model,
        effort=eff_effort,
        sandbox=args.sandbox,
        permission_mode=args.permission_mode,
        allowed_tools=args.allowed_tools,
        disallowed_tools=args.disallowed_tools,
        autocompact=args.autocompact,
        profile=args.profile,
        resume_id=args.resume,
        ephemeral=args.ephemeral,
        readonly=readonly,
        extra_add_dirs=args.extra_add_dir,
        max_budget_usd=args.max_budget_usd,
    )
    meta["routing_source"] = routing_source
    meta["tier"] = args.tier
    return cmd, meta, adapter


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Unified v1.0.0 CLI officer launcher for requirement-delivery."
    )
    parser.add_argument("--check-env", action="store_true", help="Check configured CLI providers, git, rg, and --extra-tools.")
    parser.add_argument("--check-devices", action="store_true", help="Probe connected Android/HarmonyOS/iOS devices.")
    parser.add_argument("--status", action="store_true", help="Print live step/action/idle snapshot for all officers in --run-dir.")
    parser.add_argument("--extra-tools", nargs="+", default=[], help="Extra platform CLI tools to probe under --check-env.")
    parser.add_argument("--role", default=None, help="Role ID registered in config/roles.json (e.g. tech_officer, design_officer, review_officer, qa_officer).")
    parser.add_argument("--tag", help="Short label unique among concurrent launches in this run.")
    parser.add_argument("--scope", type=_record_label, help="Stable repo or platform scope across a session.")
    parser.add_argument("--task-id", type=_record_label, help="Optional Task ID from task-graph.json.")
    parser.add_argument("--tier", default=None, help="Routing tier key in default_routing (e.g. simple|standard|complex_plan|complex_impl|rework_polish).")
    parser.add_argument("--reason-code", type=_record_label, help="Optional retry reason or defect ID for dispatch-history.jsonl.")
    parser.add_argument("--escalation-reason", default=None, help="Reason when overriding baseline model/effort up or down.")
    parser.add_argument("--workspace", help="Target workspace or repo directory.")
    parser.add_argument("--run-dir", help="Conversation Artifacts run directory.")
    parser.add_argument("--prompt-file", help="Path to UTF-8 prompt file.")
    parser.add_argument("--config", default=None, help="Optional roles.json path.")
    parser.add_argument("--model", default=None, help="Explicit model override (overrides default_routing).")
    parser.add_argument("--effort", default=None, help="Explicit reasoning effort override (low|medium|high|xhigh|max|ultra).")
    parser.add_argument("--permission-mode", default=None, help="Claude/AGY permission mode.")
    parser.add_argument("--allowed-tools", default=None, help="Optional extra Claude --allowedTools.")
    parser.add_argument("--disallowed-tools", default=None, help="Extra disallowed tools appended to defaults.")
    parser.add_argument("--autocompact", default="auto", help="Claude --autocompact threshold.")
    parser.add_argument("--max-budget-usd", type=float, default=None, help="Optional Claude --max-budget-usd cap.")
    parser.add_argument("--ephemeral", action="store_true", help="One-shot session without disk persistence where supported.")
    parser.add_argument("--readonly", action="store_true", help="Enforce strict read-only mode (auto-enabled when role_cfg.readonly is true).")
    parser.add_argument("--allowed-paths", action="append", default=[], help="Comma-separated or repeatable glob patterns for write fence audit.")
    parser.add_argument("--isolate-shard", action="store_true", help="Create an isolated git worktree under <run_dir>/_tmp/shards/<tag>.")
    parser.add_argument("--sandbox", choices=SANDBOX_MODES, help="Codex sandbox for new or resumed session.")
    parser.add_argument("--profile", default=None, help="Override Codex -p profile.")
    parser.add_argument("--resume", default=None, help="Existing Claude/AGY session/conversation ID or Codex thread_id.")
    parser.add_argument("--extra-add-dir", action="append", default=[], help="Additional --add-dir paths.")
    parser.add_argument("--dry-run", action="store_true", help="Print resolved argv/meta without spawning subprocess.")
    args = parser.parse_args(argv)

    config_path = Path(args.config).expanduser().resolve() if args.config else DEFAULT_SKILL_ROOT / "config" / "roles.json"

    if args.check_env:
        return run_env_check(config_path, args.extra_tools, check_devices=args.check_devices)
    if args.check_devices:
        _emit({"event": "device_check", "devices": detect_online_devices()})
        return 0
    if args.status:
        if not args.run_dir:
            parser.error("--run-dir is required with --status")
        return run_status_report(Path(args.run_dir).expanduser().resolve())

    for req_flag, req_val in (
        ("--role", args.role),
        ("--tag", args.tag),
        ("--workspace", args.workspace),
        ("--run-dir", args.run_dir),
        ("--prompt-file", args.prompt_file),
    ):
        if not req_val:
            parser.error(f"{req_flag} is required unless --check-env/--check-devices/--status is set")

    workspace = Path(args.workspace).expanduser().resolve()
    run_dir = Path(args.run_dir).expanduser().resolve()
    prompt_file = Path(args.prompt_file).expanduser().resolve()

    if not workspace.is_dir():
        _emit({"event": "error", "message": f"Workspace directory does not exist: {workspace}"})
        return 2
    if not prompt_file.is_file():
        _emit({"event": "error", "message": f"Prompt file does not exist: {prompt_file}"})
        return 2

    try:
        role_cfg = _load_role_config(config_path, args.role)
    except (FileNotFoundError, KeyError, ValueError) as exc:
        _emit({"event": "error", "message": str(exc)})
        return 2

    readonly_deps = _resolve_readonly_deps(run_dir, workspace)
    merged_extra: List[str] = list(args.extra_add_dir or [])
    for dep_dir in readonly_deps:
        if dep_dir not in merged_extra:
            merged_extra.append(dep_dir)
    raw_device_skill = (role_cfg.get("device_qa_skill") or "").strip()
    if raw_device_skill:
        dskill_path = Path(raw_device_skill).expanduser().resolve()
        dskill_dir = str(dskill_path.parent if dskill_path.is_file() else dskill_path)
        if Path(dskill_dir).is_dir() and dskill_dir not in merged_extra:
            merged_extra.append(dskill_dir)
    args.extra_add_dir = merged_extra

    tag = _sanitize_tag(args.tag)
    shard_branch: Optional[str] = None
    effective_workspace = workspace
    if args.isolate_shard and not args.dry_run:
        shard_dir, shard_info = _create_shard_worktree(workspace, run_dir, tag)
        if shard_dir is None:
            _emit({"event": "error", "message": f"Failed to isolate shard worktree: {shard_info}"})
            return 2
        effective_workspace = shard_dir
        shard_branch = shard_info

    args.workspace = str(effective_workspace)
    args.run_dir = str(run_dir)
    prompt_text = prompt_file.read_text(encoding="utf-8")
    history_path = run_dir / "dispatch-history.jsonl"

    provider = _resolve_provider(role_cfg)
    if args.resume and provider == "codex":
        try:
            _resolve_resume_sandbox(args, history_path)
        except ValueError as exc:
            _emit({"event": "error", "message": str(exc)})
            return 2

    try:
        argv_cmd, meta, adapter = build_command_for_role(args, role_cfg, prompt_text)
    except ValueError as exc:
        _emit({"event": "error", "message": str(exc)})
        return 2

    tmp_dir = run_dir / "_tmp"
    log_path = tmp_dir / f"{tag}.jsonl"
    pid_path = tmp_dir / f"{tag}.pid"
    status_path = tmp_dir / f"{tag}.status.json"

    if args.dry_run:
        redacted = argv_cmd[:-1] + [f"<PROMPT:{len(prompt_text)} chars from {prompt_file.name}>"]
        _emit({
            "event": "dry_run",
            "role": args.role,
            "tag": tag,
            "task_id": args.task_id,
            "cwd": str(effective_workspace),
            "log_path": str(log_path),
            "pid_file": str(pid_path),
            "argv": redacted,
            "readonly_deps": readonly_deps,
            **meta,
        })
        return 0

    if not shutil.which(argv_cmd[0]):
        _emit({
            "event": "missing_tool",
            "tool": argv_cmd[0],
            "role": args.role,
            "message": f"Required CLI executable '{argv_cmd[0]}' was not found on PATH.",
        })
        return 127

    # Pre-dispatch dirty snapshots (main workspace + readonly_deps)
    pre_ws_dirty = _git_dirty_paths(effective_workspace)
    baseline_dirty = _load_baseline_dirty(run_dir, workspace)
    pre_deps_dirty: Dict[str, Optional[Set[str]]] = {
        dep: _git_dirty_paths(Path(dep)) for dep in readonly_deps
    }

    tmp_dir.mkdir(parents=True, exist_ok=True)
    dispatch = {
        "dispatch_id": uuid4().hex,
        "role": args.role,
        "tag": tag,
        "scope": args.scope,
        "task_id": args.task_id,
        "tier": args.tier,
        "reason_code": args.reason_code,
        "escalation_reason": args.escalation_reason,
        "preset": meta["preset"],
        "model_applied": meta.get("model_applied"),
        "effort": meta.get("effort"),
        "routing_source": meta.get("routing_source"),
        "resume": _audit_id(args.resume),
        "profile_applied": _audit_id(meta.get("profile_applied")),
        "sandbox": meta.get("sandbox"),
        "readonly": bool(meta.get("readonly")),
        "shard_branch": shard_branch,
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
                argv_cmd,
                cwd=str(effective_workspace),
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
                "task_id": args.task_id,
                "pid": proc.pid,
                "cwd": str(effective_workspace),
                "shard_branch": shard_branch,
                "log_path": str(log_path),
                "pid_file": str(pid_path),
                "status_file": str(status_path),
                "dispatch_id": dispatch["dispatch_id"],
                **meta,
            })
            rc, reaped_after_result, step_count, last_action = _wait_with_adapter(
                proc,
                log_path,
                adapter,
                meta["preset"],
                role=args.role,
                tag=tag,
                scope=args.scope,
                status_path=status_path,
                started_epoch=t0_epoch,
                stream_events=True,
            )

    # Post-dispatch safety audits: readonly_deps + allowed_paths + readonly role
    violations: List[Dict[str, Any]] = []
    post_ws_dirty = _git_dirty_paths(effective_workspace)
    new_ws_dirty: List[str] = []
    if post_ws_dirty is not None and pre_ws_dirty is not None:
        new_ws_dirty = sorted(post_ws_dirty - pre_ws_dirty - baseline_dirty)
        if meta.get("readonly") and new_ws_dirty:
            violations.append({"type": "readonly_role_mutated", "repo": str(effective_workspace), "files": new_ws_dirty})
        allowed_globs: List[str] = []
        for raw_pat in args.allowed_paths or []:
            allowed_globs.extend(x.strip() for x in raw_pat.split(",") if x.strip())
        if allowed_globs and new_ws_dirty:
            oob = [f for f in new_ws_dirty if not _matches_any_glob(f, allowed_globs)]
            if oob:
                violations.append({"type": "out_of_scope_write", "allowed_paths": allowed_globs, "files": oob})

    for dep, pre_set in pre_deps_dirty.items():
        if pre_set is None:
            continue
        post_set = _git_dirty_paths(Path(dep))
        if post_set is not None:
            mutated = sorted(post_set - pre_set)
            if mutated:
                violations.append({"type": "readonly_dep_mutated", "repo": dep, "files": mutated})

    prior_turns = _count_prior_resume_turns(history_path, args.resume)
    turn_index = prior_turns + 1
    session_or_thread, last_milestone, last_message, usage_summary = adapter.summarize_log(log_path)
    session_id = session_or_thread if provider in {"claude", "agy"} else None
    thread_id = session_or_thread if provider == "codex" else None

    last_msg_path: Optional[Path] = None
    if last_message:
        last_msg_path = tmp_dir / f"{tag}.last.md"
        try:
            last_msg_path.write_text(last_message + "\n", encoding="utf-8")
        except OSError:
            last_msg_path = None

    elapsed = round(time.monotonic() - t0, 2)
    cache_read = (usage_summary or {}).get("cache_read_tokens") or 0
    recommend_fresh = bool(args.resume and turn_index >= 4) or bool(cache_read >= 4_000_000)

    _append_history(history_path, "finished", {
        **dispatch,
        "exit_code": rc,
        "elapsed_seconds": elapsed,
        "session_id": _audit_id(session_id),
        "thread_id": _audit_id(thread_id),
        "reaped_after_result": reaped_after_result,
        "turn_index": turn_index,
        "usage": usage_summary,
        "violations": violations or None,
    })

    if launch_error is not None:
        _emit({"event": "error", "message": launch_error})
        return rc

    _emit({
        "event": "finished",
        "role": args.role,
        "tag": tag,
        "task_id": args.task_id,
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
        "new_dirty_files": new_ws_dirty,
        "violations": violations,
        "shard_workspace": str(effective_workspace) if shard_branch else None,
        "shard_branch": shard_branch,
        "log_path": str(log_path),
        "dispatch_id": dispatch["dispatch_id"],
    })
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
