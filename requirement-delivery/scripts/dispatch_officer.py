#!/usr/bin/env python3
"""Unified, quote-safe CLI officer launcher for `requirement-delivery` v1.1.1.

Key v1.1.1 upgrades:
- Dynamic role registry from `config/roles.json` (no hardcoded 3-role enum).
- Pluggable provider adapters (`claude`, `codex`, `agy`, `gemini`, `custom`) under `scripts/adapters/`.
- Baseline + runtime dynamic model/effort routing (`--tier` resolved via `default_routing`,
  overridable via `--model`/`--effort` with `--escalation-reason` logged to dispatch-history.jsonl).
- Pre- and post-dispatch Git dirty audits across BOTH main workspace and `readonly_deps`,
  plus optional `--allowed-paths` fence validation and `--isolate-shard` worktree isolation.
"""

from __future__ import annotations

import argparse
import fcntl
import fnmatch
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4


SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from workspace_audit import AuditError, changed_paths, snapshot, split_changes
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
    os.write(sys.stdout.fileno(), (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8", "backslashreplace"))


def _append_history(path: Path, event: str, fields: Dict[str, Any]) -> None:
    row = {
        "event": event,
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        **fields,
    }
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        os.write(fd, (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8", "backslashreplace"))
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


def _resolve_tier_entry(role_cfg: Dict[str, Any], tier: Optional[str]) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    routing = role_cfg.get("default_routing") if isinstance(role_cfg.get("default_routing"), dict) else {}
    effective_tier = tier or ("standard" if isinstance(routing.get("standard"), dict) else None)
    tier_entry = routing.get(effective_tier) if (effective_tier and isinstance(routing.get(effective_tier), dict)) else None
    return effective_tier, tier_entry


def _resolve_provider(
    role_cfg: Dict[str, Any],
    tier: Optional[str] = None,
    cli_provider: Optional[str] = None,
    cli_model: Optional[str] = None,
) -> str:
    if cli_provider and cli_provider.strip():
        return cli_provider.strip().lower()
    sel_mode = str(role_cfg.get("selection_mode") or "auto_with_baseline")
    if sel_mode != "fixed":
        _, tier_entry = _resolve_tier_entry(role_cfg, tier)
        if tier_entry and tier_entry.get("provider"):
            tier_model = tier_entry.get("model")
            if not cli_model or cli_model == tier_model:
                return str(tier_entry["provider"]).strip().lower()
    return (role_cfg.get("provider") or role_cfg.get("cli_preset") or "").strip().lower()


def _resolve_model_and_effort(
    role_cfg: Dict[str, Any],
    tier: Optional[str],
    cli_model: Optional[str],
    cli_effort: Optional[str],
) -> Tuple[Optional[str], Optional[str], str]:
    """Resolve effective (model, effort, source_note) supporting default_routing + dynamic overrides."""
    _, tier_entry = _resolve_tier_entry(role_cfg, tier)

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
    for row in _finished_rows(history_path):
        if row.get("preset") == "codex" and row.get("thread_id") == args.resume:
            latest = row
    if latest is None or latest.get("role") != args.role:
        raise ValueError("No matching Codex thread for this role and run. Start a new session.")
    if args.scope is not None and args.scope != latest.get("scope"):
        raise ValueError("Codex thread belongs to another scope. Start a new session.")
    args.scope = latest.get("scope")
    if latest.get("cwd") != args.workspace:
        raise ValueError("Cannot match the recorded workspace to this thread. Start a new session.")
    # Codex can retain prior writable roots on resume. Dropping a root requires a fresh thread.
    old_roots = latest.get("extra_writable_roots")
    if old_roots is None or set(old_roots) - set(args.extra_add_dir):
        raise ValueError("Saved Codex roots cannot be reused with this scope. Start a new session.")
    args.saved_roots = old_roots
    if args.profile is None:
        args.profile = latest.get("profile_applied")
    if args.tier is None and latest.get("tier"):
        args.tier = latest.get("tier")
    prev_model = latest.get("model_applied")
    if args.model is None and isinstance(prev_model, str) and prev_model and not prev_model.startswith("default"):
        args.model = prev_model
    if args.effort is None and latest.get("effort"):
        args.effort = latest.get("effort")
    if args.sandbox is not None:
        return
    if latest.get("sandbox") == "danger-full-access":
        raise ValueError("This thread used danger-full-access. Pass --sandbox danger-full-access explicitly if already approved for this scope.")
    args.sandbox = latest.get("sandbox")


def _resolve_readonly_deps(run_dir: Path, workspace: Path) -> List[str]:
    """Read optional `readonly_deps` for the matching repo from `<run_dir>/meta.json`."""
    meta_p = run_dir / "meta.json"
    if not meta_p.is_file():
        return []
    try:
        data = json.loads(meta_p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read workspace metadata: {meta_p}") from exc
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
            deps.append(str(dp.resolve()))
    return deps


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


def _parse_worktree_porcelain(raw: bytes, *, nul_delimited: bool) -> List[Dict[str, str]]:
    """解析 git worktree list --porcelain 输出（兼容 -z 与普通换行格式）。"""
    records: List[Dict[str, str]] = []
    if nul_delimited:
        for record in raw.split(b"\0\0"):
            if not record:
                continue
            fields = dict(
                field.split(" ", 1)
                for field in os.fsdecode(record).split("\0")
                if " " in field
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


def _list_worktree_records(workspace: Path) -> List[Dict[str, str]]:
    """读取仓库已注册 worktree 列表，旧版 Git 不支持 -z 时自动降级解析。"""
    res = subprocess.run(
        ["git", "worktree", "list", "--porcelain", "-z"],
        cwd=workspace,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=15,
    )
    if res.returncode == 0:
        return _parse_worktree_porcelain(res.stdout, nul_delimited=True)
    if res.returncode == 129:
        fallback = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=workspace,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
            check=True,
        )
        return _parse_worktree_porcelain(fallback.stdout, nul_delimited=False)
    res.check_returncode()
    return []


def _create_shard_worktree(workspace: Path, run_dir: Path, tag: str) -> Tuple[Optional[Path], Optional[str]]:
    """Create an isolated git worktree under `<run_dir>/_tmp/shards/<tag>` for concurrent same-repo tasks."""
    shards_root = run_dir / "_tmp" / "shards"
    shards_root.mkdir(parents=True, exist_ok=True)
    shard_dir = shards_root / tag
    if shard_dir.is_symlink() or shards_root.resolve() != shards_root:
        return None, f"Shard path is a symbolic link: {shard_dir}"
    if shard_dir.exists():
        # 校验目标目录确为当前仓库已注册的同 tag 分片 worktree
        for fields in _list_worktree_records(workspace):
            branch = fields.get("branch", "").removeprefix("refs/heads/")
            if (fields.get("worktree") == str(shard_dir)
                    and re.fullmatch(rf"rd-shard-{re.escape(tag)}-[0-9]+", branch)
                    and (shard_dir / ".git").is_file()
                    and subprocess.run(["git", "-C", str(shard_dir), "symbolic-ref", "--short", "HEAD"],
                                       text=True, capture_output=True).stdout.strip() == branch):
                return shard_dir, branch
        return None, f"Existing shard is not this repo's registered worktree: {shard_dir}"
    branch_name = f"rd-shard-{tag}-{int(time.time())}"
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


def _create_ro_worktree(workspace: Path, run_dir: Path, tag: str) -> Optional[Path]:
    """Create an ephemeral detached read-only worktree at HEAD under `<run_dir>/_tmp/ro-views/<tag>`."""
    top = subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", "--show-toplevel"],
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        timeout=5,
    )
    if top.returncode != 0:
        return None
    repo_root = Path(top.stdout.strip())
    head_ok = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", "HEAD"],
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        timeout=5,
    )
    if head_ok.returncode != 0:
        return None
    views_root = run_dir / "_tmp" / "ro-views"
    views_root.mkdir(parents=True, exist_ok=True)
    view_dir = views_root / f"{tag}-{uuid4().hex[:8]}"
    res = subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "add", "--detach", str(view_dir), "HEAD"],
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        timeout=15,
    )
    if res.returncode != 0:
        return None
    # Preserve relative subdirectory if workspace was a subdir of repo_root
    try:
        rel = workspace.resolve().relative_to(repo_root.resolve())
        return (view_dir / rel) if str(rel) != "." else view_dir
    except ValueError:
        return view_dir


def _remove_ro_worktree(workspace: Path, view_dir: Path) -> None:
    """Cleanly remove an ephemeral detached read-only worktree."""
    top = subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", "--show-toplevel"],
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        timeout=5,
    )
    repo_root = Path(top.stdout.strip()) if top.returncode == 0 else workspace
    # Find the worktree root under ro-views/<name>
    wt_root = view_dir
    for parent in [view_dir, *view_dir.parents]:
        if parent.parent.name == "ro-views":
            wt_root = parent
            break
    subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(wt_root)],
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        timeout=10,
    )
    if wt_root.exists():
        shutil.rmtree(wt_root, ignore_errors=True)
        subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "prune"],
            stdin=subprocess.DEVNULL,
            text=True,
            capture_output=True,
            timeout=10,
        )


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
            alive = _pid_alive(st.get("dispatcher_pid") or pid)
            started_ep = st.get("started_epoch")
            last_act_ep = st.get("last_activity_epoch") or started_ep
            if st.get("state") in {"waiting", "running", "auditing"}:
                if isinstance(started_ep, (int, float)):
                    st["elapsed_seconds"] = round(max(0.0, now_epoch - started_ep), 1)
                if isinstance(last_act_ep, (int, float)):
                    st["idle_seconds"] = round(max(0.0, now_epoch - last_act_ep), 1)
                st["alive"] = alive
                if not alive:
                    st["state"] = "exited_unrecorded"
            officers.append(st)
    running = [o for o in officers if o.get("state") in {"waiting", "running", "auditing"}]
    _emit({
        "event": "status_snapshot",
        "running_count": len(running),
        "total_count": len(officers),
        "officers": officers,
    })
    return 0


def _resolve_default_max_steps(
    provider: str,
    sandbox: Optional[str],
    explicit_max_steps: Optional[int],
    *,
    readonly: bool = False,
    role: Optional[str] = None,
) -> int:
    """Use max_steps as an extreme runaway fuse (160 for coding/QA, 60 for readonly review)."""
    if explicit_max_steps is not None:
        return explicit_max_steps
    if readonly or role == "review_officer":
        return 60
    return 160


def _effective_hard_step_cap(preset: str, max_steps: int) -> int:
    """Give Claude `--max-turns` headroom to exit cleanly before SIGTERM fallback kicks in."""
    if max_steps <= 0:
        return 0
    if preset == "claude":
        return max(max_steps + 20, int(max_steps * 1.25))
    return max_steps


def _is_actionable_retry_line(raw: str) -> bool:
    """Ignore transient Claude api_retry attempt 1-2 jitter; escalate from attempt >= 3."""
    if not RETRY_SIGNAL_RE.search(raw):
        return False
    stripped = raw.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict) and obj.get("type") == "system" and obj.get("subtype") == "api_retry":
                attempt = obj.get("attempt")
                if isinstance(attempt, int) and attempt < 3:
                    return False
        except Exception:
            pass
    return True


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
    dispatch_id: Optional[str] = None,
    max_steps: int = 80,
) -> Tuple[int, bool, bool, int, Optional[str]]:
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
    hard_step_cap = _effective_hard_step_cap(preset, max_steps)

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
            "dispatch_id": dispatch_id,
            "dispatcher_pid": os.getpid(),
            "pid": proc.pid,
            "state": state,
            "started_epoch": round(t_start_epoch, 2),
            "last_activity_epoch": round(last_activity_epoch, 2),
            "elapsed_seconds": round(max(0.0, now_ep - t_start_epoch), 1),
            "idle_seconds": round(max(0.0, now_ep - last_activity_epoch), 1),
            "step_count": step_count,
            "max_steps": max_steps,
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
                    if _is_actionable_retry_line(raw):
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
            _flush_status("auditing", exit_code=rc)
            return rc, False, False, step_count, last_action

        if hard_step_cap > 0 and step_count >= hard_step_cap and result_seen_at is None:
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
            _flush_status("auditing", exit_code=125)
            return 125, False, True, step_count, last_action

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
            _flush_status("auditing", exit_code=final_rc)
            return final_rc, True, False, step_count, last_action

        time.sleep(0.5)


def _finished_rows(history_path):
    if history_path.is_file():
        with history_path.open(encoding="utf-8", errors="replace") as history:
            for line in history:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("event") == "finished":
                    yield row


def _prior_session_counts(history_path, resume_id):
    target = _audit_id(resume_id)
    if not target:
        return 0, 0
    finished_rows = list(_finished_rows(history_path))
    chain_ids = {target}
    changed = True
    while changed:
        changed = False
        for ev in finished_rows:
            row_ids = {ev.get("session_id"), ev.get("thread_id"), ev.get("resume")} - {None, ""}
            if row_ids & chain_ids and not row_ids.issubset(chain_ids):
                chain_ids |= row_ids
                changed = True

    chain = [ev for ev in finished_rows if chain_ids.intersection(
        (ev.get("session_id"), ev.get("thread_id"), ev.get("resume")))]
    return len(chain), sum(ev.get("cycle_kind") == "heavy" and ev.get("exit_code") == 0 for ev in chain)


def run_env_check(config_path: Path, extra_tools_args: List[str], check_devices: bool = False) -> int:
    tools_res = probe_baseline_tools(extra_tools_args)
    providers_checked: Dict[str, Any] = {}
    if config_path.is_file():
        try:
            roles = _load_roles_data(config_path)["roles"]
            for role_id, rcfg in roles.items():
                if not isinstance(rcfg, dict) or rcfg.get("binding_type") != "cli_tool":
                    continue
                provs_to_check = [_resolve_provider(rcfg)]
                routing = rcfg.get("default_routing") if isinstance(rcfg.get("default_routing"), dict) else {}
                for t_cfg in routing.values():
                    if isinstance(t_cfg, dict) and t_cfg.get("provider"):
                        provs_to_check.append(str(t_cfg["provider"]).strip().lower())
                for prov in dict.fromkeys(p for p in provs_to_check if p):
                    if prov in providers_checked:
                        continue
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
    provider = _resolve_provider(role_cfg, args.tier, getattr(args, "provider", None), args.model)
    adapter = get_adapter(provider)
    eff_model, eff_effort, routing_source = _resolve_model_and_effort(
        role_cfg, args.tier, args.model, args.effort
    )
    readonly = bool(args.readonly or role_cfg.get("readonly", False))
    # A read-only officer must still be able to READ the dependency repos it audits;
    # `claude --restricted` confines the file tools to the working dirs plus --add-dir.
    view_dirs = list(getattr(args, "readonly_view_dirs", []) or []) if readonly else []
    add_dirs = list(dict.fromkeys([*(args.extra_add_dir or []), *view_dirs]))
    eff_max_steps = _resolve_default_max_steps(
        provider, args.sandbox, args.max_steps, readonly=readonly, role=args.role
    )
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
        extra_add_dirs=add_dirs,
        max_budget_usd=args.max_budget_usd,
        extra_config={
            "output_last_message": args.final_file,
            "max_turns": eff_max_steps if (provider == "claude" and eff_max_steps > 0) else None,
        },
    )
    meta["routing_source"] = routing_source
    meta["tier"] = args.tier
    return cmd, meta, adapter


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Unified v1.1.1 CLI officer launcher for requirement-delivery."
    )
    parser.add_argument("--check-env", action="store_true", help="Check configured CLI providers, git, rg, and --extra-tools.")
    parser.add_argument("--check-devices", action="store_true", help="Probe connected Android/HarmonyOS/iOS devices.")
    parser.add_argument("--status", action="store_true", help="Print live step/action/idle snapshot for all officers in --run-dir.")
    parser.add_argument("--extra-tools", nargs="+", default=[], help="Extra platform CLI tools to probe under --check-env.")
    parser.add_argument("--role", default=None, help="Role ID registered in config/roles.json (e.g. tech_officer, design_officer, review_officer, qa_officer).")
    parser.add_argument("--tag", help="Short label unique among concurrent launches in this run.")
    parser.add_argument("--scope", type=_record_label, help="Stable repo or platform scope across a session.")
    parser.add_argument("--task-id", type=_record_label, help="Optional Task ID from task-graph.json.")
    parser.add_argument("--cycle-kind", choices=["heavy", "light"], help="Classify the work for session handoff accounting.")
    parser.add_argument("--tier", default=None, help="Routing tier key in default_routing (e.g. simple|standard|complex_plan|complex_impl|rework_polish).")
    parser.add_argument("--reason-code", type=_record_label, help="Optional retry reason or defect ID for dispatch-history.jsonl.")
    parser.add_argument("--escalation-reason", default=None, help="Reason when overriding baseline model/effort up or down.")
    parser.add_argument("--workspace", help="Target workspace or repo directory.")
    parser.add_argument("--run-dir", help="Conversation Artifacts run directory.")
    parser.add_argument("--prompt-file", help="Path to UTF-8 prompt file.")
    parser.add_argument("--config", default=None, help="Optional roles.json path.")
    parser.add_argument("--provider", default=None, choices=("claude", "codex", "agy", "gemini", "custom"), help="Optional CLI provider override (e.g. heterogeneous review tier).")
    parser.add_argument("--model", default=None, help="Explicit model override (overrides default_routing).")
    parser.add_argument("--effort", default=None, help="Explicit reasoning effort override; claude accepts low|medium|high|xhigh|max.")
    parser.add_argument("--permission-mode", default=None, help="Claude/AGY permission mode.")
    parser.add_argument("--allowed-tools", default=None, help="Optional extra Claude --allowedTools.")
    parser.add_argument("--disallowed-tools", default=None, help="Extra disallowed tools appended to defaults.")
    parser.add_argument("--autocompact", default="auto", help="Claude --autocompact threshold.")
    parser.add_argument("--max-budget-usd", type=float, default=None, help="Optional Claude --max-budget-usd cap.")
    parser.add_argument("--max-steps", type=int, default=None, help="Extreme runaway tool-step fuse (default: 60 for readonly/review_officer, 160 for coding/design/QA; 0 disables).")
    parser.add_argument("--ephemeral", action="store_true", help="One-shot session without disk persistence where supported.")
    parser.add_argument("--readonly", action="store_true", help="Enforce strict read-only mode (auto-enabled when role_cfg.readonly is true).")
    parser.add_argument("--repo-readonly", action="store_true", help="Keep <run_dir> writable while treating the code repo as read-only via an ephemeral detached worktree (eliminates Stage 3A/3B/4 lock contention).")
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

    tag = _sanitize_tag(args.tag)
    if tag in {".", ".."}:
        parser.error("Invalid dispatch tag")
    tmp_dir = run_dir / "_tmp"
    if args.dry_run:
        return _checked_dispatch(args, config_path, workspace, run_dir, prompt_file, tag)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    with (tmp_dir / f"{tag}.lock").open("a") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _emit({"event": "error", "message": f"Dispatch tag {tag} is already active"})
            return 2
        return _checked_dispatch(args, config_path, workspace, run_dir, prompt_file, tag)


def _wait_for_prompt_file(prompt_file: Path, timeout_seconds: float = 3.0, poll_interval: float = 0.05) -> bool:
    """Wait briefly for a concurrently written prompt file to land before failing with rc=2."""
    if prompt_file.is_file():
        try:
            if prompt_file.stat().st_size > 0:
                return True
        except OSError:
            pass
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    empty_seen_at: Optional[float] = None
    while time.monotonic() < deadline:
        if prompt_file.is_file():
            try:
                if prompt_file.stat().st_size > 0:
                    return True
            except OSError:
                pass
            if empty_seen_at is None:
                empty_seen_at = time.monotonic()
            elif (time.monotonic() - empty_seen_at) >= 0.25:
                return True
        time.sleep(poll_interval)
    return prompt_file.is_file()


def _checked_dispatch(args, config_path, workspace, run_dir, prompt_file, tag):
    args.dispatch_id = uuid4().hex
    try:
        if not workspace.is_dir() or not _wait_for_prompt_file(prompt_file):
            raise ValueError(f"Missing workspace or prompt: {workspace}, {prompt_file}")
        role_cfg = _load_role_config(config_path, args.role)
        return _dispatch(args, role_cfg, workspace, run_dir, prompt_file, tag)
    except (KeyError, ValueError, OSError, subprocess.SubprocessError) as exc:
        result = {"dispatch_id": args.dispatch_id, "tag": tag, "role": args.role, "scope": args.scope,
                  "state": "failed", "exit_code": 2, "audit_status": "unverified", "message": str(exc)}
        if not args.dry_run:
            _append_history(run_dir / "dispatch-history.jsonl", "finished", result)
            _write_status_atomic(run_dir / "_tmp" / f"{tag}.status.json", result)
        _emit({"event": "error", **result})
        return 2


def _dispatch(args, role_cfg, workspace, run_dir, prompt_file, tag):
    readonly_deps = _resolve_readonly_deps(run_dir, workspace)
    # Optional per-role override of the provider's relay threshold.
    raw_threshold = role_cfg.get("cache_read_threshold")
    args.cache_read_threshold = raw_threshold if isinstance(raw_threshold, int) else None
    protected = [Path(dep) for dep in readonly_deps]
    device_skill = role_cfg.get("device_qa_skill")
    if device_skill:
        skill = Path(device_skill).expanduser().resolve()
        protected.append(skill.parent if skill.is_file() else skill)
    args.extra_add_dir = list(dict.fromkeys(str(Path(p).expanduser().resolve()) for p in args.extra_add_dir))
    for writable in map(Path, args.extra_add_dir):
        if any(writable == path or writable in path.parents or path in writable.parents for path in protected):
            raise ValueError(f"Writable directory overlaps a read-only input: {writable}")
    dispatch_id = args.dispatch_id
    tmp_dir = run_dir / "_tmp"
    args.final_file = tmp_dir / f"{tag}.{dispatch_id}.final.md"
    shard_branch: Optional[str] = None
    ro_view_dir: Optional[Path] = None
    effective_workspace = workspace
    repo_readonly = bool(getattr(args, "repo_readonly", False))
    strict_readonly = bool(args.readonly or role_cfg.get("readonly", False))

    if args.isolate_shard and args.dry_run:
        effective_workspace = tmp_dir / "shards" / tag
    elif args.isolate_shard:
        shard_dir, shard_info = _create_shard_worktree(workspace, run_dir, tag)
        if shard_dir is None:
            raise ValueError(f"Failed to isolate shard worktree: {shard_info}")
        effective_workspace = shard_dir
        shard_branch = shard_info
    elif repo_readonly and not strict_readonly and not args.resume and not args.dry_run:
        # Ephemeral detached worktree at HEAD lets Stage 1/3A/3B write artifacts to <run_dir>
        # in full parallel with Stage 4 writers without acquiring any lock on the main checkout.
        ro_view_dir = _create_ro_worktree(workspace, run_dir, tag)
        if ro_view_dir is not None:
            effective_workspace = ro_view_dir

    args.workspace = str(effective_workspace)
    args.run_dir = str(run_dir)
    args.readonly_view_dirs = readonly_deps
    args.prompt_file = str(prompt_file)
    prompt_text = prompt_file.read_text(encoding="utf-8")
    history_path = run_dir / "dispatch-history.jsonl"

    try:
        provider = _resolve_provider(role_cfg, args.tier, getattr(args, "provider", None), args.model)
        if args.resume and provider == "codex":
            _resolve_resume_sandbox(args, history_path)
        argv_cmd, meta, adapter = build_command_for_role(args, role_cfg, prompt_text)
        meta["repo_readonly"] = bool(repo_readonly or strict_readonly)
        meta["allow_non_git_workspace"] = "ui_prototype" in (role_cfg.get("capabilities") or []) and not strict_readonly
        if provider == "codex" and meta.get("profile_warning"):
            raise ValueError(meta["profile_warning"])
        if provider == "codex" and meta.get("sandbox") == "workspace-write":
            for writable in (effective_workspace, run_dir):
                if any(writable == path or writable in path.parents or path in writable.parents for path in protected):
                    raise ValueError(f"Codex work root overlaps a read-only input: {writable}")

        log_path = tmp_dir / f"{tag}.jsonl"
        status_path = tmp_dir / f"{tag}.status.json"

        if args.dry_run:
            marker = f"<PROMPT:{len(prompt_text)} chars from {prompt_file.name}>"
            if meta.get("prompt_via_stdin"):
                redacted = argv_cmd + [f"<STDIN {marker}>"]
            else:
                redacted = argv_cmd[:-1] + [marker]
            _emit({
                "event": "dry_run",
                "role": args.role,
                "tag": tag,
                "task_id": args.task_id,
                "cwd": str(effective_workspace),
                "log_path": str(log_path),
                "pid_file": str(tmp_dir / f"{tag}.pid"),
                "argv": redacted,
                "readonly_deps": readonly_deps,
                **meta,
            })
            return 0

        dispatch = {
            "dispatch_id": dispatch_id,
            "cwd": str(effective_workspace),
            "extra_writable_roots": args.extra_add_dir if meta.get("sandbox") == "workspace-write" else getattr(args, "saved_roots", []),
            "cycle_kind": args.cycle_kind,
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
            "repo_readonly": bool(meta.get("repo_readonly")),
            "ro_view_path": str(ro_view_dir) if ro_view_dir else None,
            "shard_branch": shard_branch,
        }

        t0_epoch = time.time()
        # Cooperating dispatchers serialize writes to this checkout; authorized shards and ro-views have distinct roots.
        top = subprocess.run(["git", "-C", str(effective_workspace), "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True)
        lock_root = top.stdout.rstrip("\n") if top.returncode == 0 else effective_workspace
        repo_fd = os.open(lock_root, os.O_RDONLY)
        try:
            _write_status_atomic(status_path, {**dispatch, "state": "waiting", "dispatcher_pid": os.getpid(),
                                               "started_epoch": t0_epoch})
            lock_mode = fcntl.LOCK_SH if meta.get("repo_readonly") else fcntl.LOCK_EX
            fcntl.flock(repo_fd, lock_mode)
            return _execute(args, dispatch, meta, adapter, argv_cmd, readonly_deps, t0_epoch)
        finally:
            os.close(repo_fd)
    finally:
        if ro_view_dir is not None:
            _remove_ro_worktree(workspace, ro_view_dir)


def _execute(args, dispatch, meta, adapter, argv_cmd, readonly_deps, t0_epoch):
    tag = dispatch["tag"]
    effective_workspace = Path(dispatch["cwd"])
    run_dir = Path(args.run_dir)
    tmp_dir = run_dir / "_tmp"
    history_path = run_dir / "dispatch-history.jsonl"
    log_path = tmp_dir / f"{tag}.jsonl"
    status_path = tmp_dir / f"{tag}.status.json"
    dispatch_id = dispatch["dispatch_id"]
    provider = meta["preset"]
    shard_branch = dispatch["shard_branch"]
    t0 = time.monotonic()
    launch_error = None
    reaped_after_result = False
    stopped_by_step_cap = False
    step_count = 0
    last_action = None
    max_steps = _resolve_default_max_steps(
        provider,
        meta.get("sandbox"),
        args.max_steps,
        readonly=bool(meta.get("readonly")),
        role=args.role,
    )
    _append_history(history_path, "started", dispatch)
    base_status = {**dispatch, "dispatcher_pid": os.getpid(), "started_epoch": t0_epoch}
    _write_status_atomic(status_path, {**base_status, "state": "running"})
    # The stable last-message alias may belong to an earlier attempt with the same tag.
    alias = tmp_dir / f"{tag}.last.md"
    alias.unlink(missing_ok=True)
    before = {}
    violations = []
    audit_available = False
    with log_path.open("wb") as log_fh:
        try:
            for repo in [effective_workspace, *map(Path, readonly_deps)]:
                state = snapshot(repo)
                if state is None:
                    if repo == effective_workspace and meta.get("allow_non_git_workspace"):
                        continue
                    if repo != effective_workspace or args.allowed_paths or meta.get("readonly"):
                        raise AuditError(f"Cannot audit non-Git directory: {repo}")
                if state is not None:
                    before[repo] = state
            audit_available = bool(before)
            # A nested CLI inherits the host agent's provider wiring and fails to
            # authenticate; each adapter scrubs what its own binary must not see.
            child_env = adapter.build_env(os.environ.copy(), readonly=bool(meta.get("readonly")))
            # Long handoffs (full diffs) can exceed ARG_MAX, and an argv prompt is
            # visible in `ps`, so adapters that accept stdin get the prompt that way.
            stdin_src = subprocess.DEVNULL
            prompt_fh = None
            if meta.get("prompt_via_stdin"):
                prompt_fh = open(args.prompt_file, "rb")
                stdin_src = prompt_fh
            try:
                proc = subprocess.Popen(
                    argv_cmd,
                    cwd=str(effective_workspace),
                    stdin=stdin_src,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    close_fds=True,
                    start_new_session=True,
                    env=child_env,
                )
            finally:
                if prompt_fh is not None:
                    prompt_fh.close()
        except AuditError as exc:
            launch_error = str(exc)
            violations.append({"type": "audit_unavailable", "detail": launch_error})
            rc = 2
        except OSError as exc:
            launch_error = str(exc)
            rc = 127 if isinstance(exc, FileNotFoundError) else 126
        else:
            (tmp_dir / f"{tag}.pid").write_text(f"{proc.pid}\n", encoding="utf-8")
            _emit({
                "event": "started",
                "role": args.role,
                "tag": tag,
                "task_id": args.task_id,
                "pid": proc.pid,
                "cwd": str(effective_workspace),
                "shard_branch": shard_branch,
                "log_path": str(log_path),
                "pid_file": str(tmp_dir / f"{tag}.pid"),
                "status_file": str(status_path),
                "dispatch_id": dispatch["dispatch_id"],
                **meta,
            })
            rc, reaped_after_result, stopped_by_step_cap, step_count, last_action = _wait_with_adapter(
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
                dispatch_id=dispatch_id,
                max_steps=max_steps,
            )

    process_exit_code = None if launch_error else proc.returncode
    new_ws_dirty = []
    allowed_globs = [pat.strip() for value in args.allowed_paths for pat in value.split(",") if pat.strip()]
    for repo, baseline in before.items():
        try:
            after = snapshot(repo)
            if after is None:
                raise AuditError(f"Git worktree disappeared: {repo}")
            changes = changed_paths(baseline, after)
        except AuditError as exc:
            violations.append({"type": "audit_unavailable", "repo": str(repo), "detail": str(exc)})
            continue
        # A commit, branch switch or stash leaves the worktree clean, so committed
        # Git state is audited separately from dirty files.
        git_state, changes = split_changes(changes)
        if repo != effective_workspace:
            if changes or git_state:
                violations.append({"type": "readonly_dep_mutated", "repo": str(repo),
                                   "files": changes, "git_state": git_state})
            continue
        new_ws_dirty = changes
        if git_state:
            violations.append({"type": "git_state_mutated", "repo": str(repo), "git_state": git_state,
                               "detail": "Officer committed, switched branch or stashed; commits are the user's call at Gate 4."})
        if (meta.get("readonly") or meta.get("repo_readonly")) and changes:
            violations.append({"type": "readonly_role_mutated", "repo": str(repo), "files": changes})
        if allowed_globs:
            outside = [path for path in changes if not _matches_any_glob(path, allowed_globs)]
            if outside:
                violations.append({"type": "out_of_scope_write", "allowed_paths": allowed_globs, "files": outside})

    prior_turns, prior_heavy = _prior_session_counts(history_path, args.resume)
    turn_status = None
    if provider == "codex":
        session_or_thread, last_milestone, last_message, usage_summary, turn_status = adapter.read_result(
            log_path, args.final_file, model=meta.get("model_applied"))
        if turn_status != "completed" or not last_message:
            rc = rc or 1
        if rc:
            last_message = None
    else:
        session_or_thread, last_milestone, last_message, usage_summary = adapter.summarize_log(log_path)

    last_msg_path = None
    if last_message:
        alias.write_text(last_message + "\n", encoding="utf-8")
        last_msg_path = args.final_file if provider == "codex" else alias
    if violations:
        rc = rc or 1
    heavy_cycles = prior_heavy + int(args.cycle_kind == "heavy" and rc == 0)
    elapsed = round(time.monotonic() - t0, 2)
    cache_read = (usage_summary or {}).get("cache_read_tokens") or 0
    # Per-provider, because codex re-reads an order of magnitude more cache per turn
    # than claude; `roles.json` may still override it per role.
    relay_threshold = getattr(adapter, "cache_read_relay_threshold", 4_000_000)
    cfg_threshold = args.cache_read_threshold
    if isinstance(cfg_threshold, int) and cfg_threshold > 0:
        relay_threshold = cfg_threshold
    # Only a role's explicit final verdict can describe business acceptance.
    verdict = None
    if last_message and rc == 0:
        verdict_line = re.search(r"(?m)^\[VERDICT\] (PASS|FAIL|ESCALATED|CHANGES_REQUESTED)\s*$", last_message)
        if verdict_line:
            verdict = verdict_line.group(1)
    result = {
        **dispatch,
        "exit_code": rc,
        "process_exit_code": process_exit_code,
        "audit_status": "failed" if violations else ("passed" if audit_available else "not_applicable"),
        "turn_status": turn_status,
        "business_verdict": verdict,
        "elapsed_seconds": elapsed,
        "session_id": _audit_id(session_or_thread) if provider in {"claude", "agy"} else None,
        "thread_id": _audit_id(session_or_thread) if provider == "codex" else None,
        "reaped_after_result": reaped_after_result,
        "stopped_by_step_cap": stopped_by_step_cap,
        "max_steps": max_steps,
        "step_count": step_count,
        "turn_index": prior_turns + 1,
        "heavy_cycles": heavy_cycles,
        "recommend_fresh_session": (
            heavy_cycles >= 3
            or cache_read >= relay_threshold
            or (provider == "codex" and (prior_turns + 1) >= 3)
        ),
        "cache_read_threshold": relay_threshold,
        "usage": usage_summary,
        # Blocked tool calls fail silently under `--permission-prompts none`; surfacing
        # them keeps a fenced-off officer from looking like a clean run.
        "permission_denials": (usage_summary or {}).get("permission_denials") or [],
        "result_subtype": (usage_summary or {}).get("result_subtype"),
        "violations": violations,
        "last_message_file": str(last_msg_path) if last_msg_path else None,
    }
    if launch_error:
        result["message"] = launch_error
    _append_history(history_path, "finished", result)
    final_state = "failed" if rc else "finished"
    _write_status_atomic(status_path, {**base_status, **result, "state": final_state, "step_count": step_count,
                                       "last_action": last_action, "last_milestone": last_milestone})
    preview_one_line = None
    if last_message:
        collapsed = re.sub(r"\s+", " ", last_message).strip()
        preview_one_line = collapsed[:200]
    emit_payload: Dict[str, Any] = {
        **result,
        "last_milestone": last_milestone,
        "last_message_preview": preview_one_line,
        "last_action": last_action,
        "new_dirty_files": new_ws_dirty,
        "shard_workspace": str(effective_workspace) if shard_branch else None,
        "log_path": str(log_path),
    }
    # Place concise terminal diagnostics at the tail so UI tail-truncation stays readable.
    tail_keys = (
        ("event", "finished"),
        ("tag", tag),
        ("role", args.role),
        ("state", final_state),
        ("exit_code", rc),
        ("audit_status", result["audit_status"]),
        ("result_subtype", result["result_subtype"]),
        ("stopped_by_step_cap", stopped_by_step_cap),
        ("elapsed_seconds", elapsed),
        ("step_count", step_count),
        ("max_steps", max_steps),
        ("violations", violations),
    )
    for tk, tv in tail_keys:
        emit_payload.pop(tk, None)
        emit_payload[tk] = tv
    _emit(emit_payload)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
