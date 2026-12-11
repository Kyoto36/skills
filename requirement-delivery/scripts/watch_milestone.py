#!/usr/bin/env python3
"""Event-driven CLI officer watcher for `requirement-delivery` v1.1.1.

Zero-token OS waiter across all active officers in `<run_dir>/_tmp/`.
Supports Claude, Codex, AGY (`step_update`), and plain-text `[MILESTONE]` streams.

v1.1.1 upgrades:
- Deterministic `[AUTO-NODE]` detection for coding & build/test verification.
- In-flight `loop_warning` when an officer repeats the exact same command >=3 times
  or crosses high step counts (>=45) without advancing a milestone.
- Process-tree awareness before emitting `stall_check`: if an active heavy build/test
  child process (`gradle`/`xcodebuild`/`flutter`/`hvigor`/`pytest`/`cargo`) is running,
  reports `busy_building` cleanly instead of false stall alarms.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


RETRY_SIGNAL_RE = re.compile(
    r"(?:Reconnecting\s+\d+/\d+|api_retry|overloaded_error|HTTP\s+503|status\s+503|rate_limit_error)",
    re.I,
)
BUILD_TEST_CMD_RE = re.compile(
    r"(?:\bflutter\s+(?:test|analyze|build)\b|\bgradlew\b|\bgradle\b|\bxcodebuild\b|\bhvigorw?\b|"
    r"\bpytest\b|\bcargo\s+(?:test|check|build)\b|\b(?:npm|pnpm|yarn|bun)\s+(?:test|run\s+test|run\s+build)\b|"
    r"\bgo\s+test\b|\badb\s+(?:install|shell)\b|\bhdc\s+(?:install|shell)\b|\bxcrun\s+devicectl\b|"
    r"harmony\.py\b.*?\bflutter\s+test\b)",
    re.I,
)
SHELL_EDIT_CMD_RE = re.compile(
    r"(?:\bsed\s+-i\b|\bperl\s+-pi\b|\bpatch\s+|\bgit\s+apply\b)",
)
HEAVY_CHILD_RE = re.compile(
    r"(?:gradle|java|xcodebuild|swiftc|clang|flutter|dart|hvigor|pytest|cargo|rustc|node)",
    re.I,
)


def is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def find_heavy_child_processes(root_pid: Optional[int]) -> List[str]:
    """Inspect descendant processes of `root_pid` to distinguish heavy builds from hangs."""
    if not isinstance(root_pid, int) or root_pid <= 0:
        return []
    try:
        res = subprocess.run(
            ["ps", "-eo", "pid,ppid,comm"],
            stdin=subprocess.DEVNULL,
            text=True,
            capture_output=True,
            timeout=3,
        )
        if res.returncode != 0:
            return []
    except Exception:
        return []

    children: Dict[int, List[Tuple[int, str]]] = {}
    for ln in res.stdout.splitlines()[1:]:
        parts = ln.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        comm = parts[2]
        children.setdefault(ppid, []).append((pid, comm))

    hits: List[str] = []
    queue = [root_pid]
    seen = {root_pid}
    while queue:
        cur = queue.pop(0)
        for cpid, comm in children.get(cur, []):
            if cpid in seen:
                continue
            seen.add(cpid)
            queue.append(cpid)
            if HEAVY_CHILD_RE.search(comm):
                hits.append(f"{comm}({cpid})")
    return hits[:6]


def parse_line(raw_line: str) -> Tuple[List[str], List[str], bool]:
    """Parse one log line across Claude, Codex, AGY, and plain text."""
    stripped = raw_line.strip()
    if not stripped:
        return [], [], False
    if not stripped.startswith("{"):
        return [stripped], [f"RAW: {stripped[:140]}"], False
    try:
        obj = json.loads(stripped)
    except Exception:
        return [], [], False
    if not isinstance(obj, dict):
        return [], [], False

    texts: List[str] = []
    activity: List[str] = []
    completed = False

    msg_type = obj.get("type")
    ev_type = obj.get("event")

    # 1. Claude stream-json
    if msg_type == "assistant":
        for blk in obj.get("message", {}).get("content", []):
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type")
            if btype == "text":
                raw = str(blk.get("text", "")).strip()
                if raw:
                    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
                    texts.extend(lines)
                    activity.append(f"TEXT: {lines[-1][:140]}")
            elif btype == "tool_use":
                inp = blk.get("input", {})
                target = ""
                if isinstance(inp, dict):
                    target = str(
                        inp.get("file_path") or inp.get("path") or inp.get("pattern") or inp.get("command") or ""
                    )[:120]
                activity.append(f"TOOL {blk.get('name')}: {target}")
    elif msg_type == "result":
        completed = True
        activity.append(f"RESULT is_error={obj.get('is_error')} duration_ms={obj.get('duration_ms')}")
    # 2. Codex --json
    elif msg_type in {"turn.completed", "thread.completed"}:
        completed = True
        activity.append(f"CODEX {msg_type}")
    elif msg_type == "item.completed":
        item = obj.get("item", {})
        if isinstance(item, dict):
            itype = str(item.get("type", ""))
            if itype == "agent_message":
                txt = item.get("text") or item.get("message") or ""
                if isinstance(txt, str) and txt.strip():
                    lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
                    texts.extend(lines)
                    activity.append(f"CODEX agent_message: {lines[-1][:140]}")
            elif itype:
                cmd = item.get("command") or item.get("name") or ""
                activity.append(f"CODEX {itype}: {str(cmd)[:120]}")
    # 3. AGY stream-json
    elif ev_type == "step_update":
        su = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else {}
        td = su.get("text_delta")
        if isinstance(td, str) and td.strip():
            lines = [ln.strip() for ln in td.splitlines() if ln.strip()]
            texts.extend(lines)
            activity.append(f"AGY: {lines[-1][:140]}")
    elif ev_type == "result":
        completed = True
        res = obj.get("result") if isinstance(obj.get("result"), dict) else {}
        activity.append(f"AGY RESULT status={res.get('status')}")

    return texts, activity, completed


def _detect_auto_phase_from_raw(raw_line: str, emitted_phases: List[str]) -> Optional[Tuple[str, str]]:
    s = raw_line.strip()
    if not s.startswith("{"):
        return None
    try:
        obj = json.loads(s)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None

    mtype = obj.get("type")
    if mtype == "assistant":
        for blk in obj.get("message", {}).get("content", []):
            if not isinstance(blk, dict) or blk.get("type") != "tool_use":
                continue
            tname = str(blk.get("name") or "")
            inp = blk.get("input") if isinstance(blk.get("input"), dict) else {}
            if tname in {"Edit", "Write", "MultiEdit", "NotebookEdit"} and "coding" not in emitted_phases:
                fp = str(inp.get("file_path") or inp.get("path") or "")
                if "/_tmp/" not in fp:
                    short_fp = "/".join(Path(fp).parts[-2:]) if fp else tname
                    return "coding", f"[AUTO-NODE] 开始修改代码 ({short_fp})"
            elif tname == "Bash":
                cmd = str(inp.get("command") or "").strip()
                first_ln = cmd.splitlines()[0].strip()[:90] if cmd else ""
                if "verifying" not in emitted_phases and BUILD_TEST_CMD_RE.search(cmd):
                    return "verifying", f"[AUTO-NODE] 进入编译/测试验证 ({first_ln})"
                if "coding" not in emitted_phases and SHELL_EDIT_CMD_RE.search(cmd):
                    return "coding", f"[AUTO-NODE] 开始修改代码 ({first_ln})"
    elif mtype in {"item.started", "item.completed"}:
        item = obj.get("item", {})
        if not isinstance(item, dict):
            return None
        itype = str(item.get("type") or "")
        if itype in {"file_change", "FileChange"} and "coding" not in emitted_phases:
            return "coding", "[AUTO-NODE] 开始修改代码"
        if itype in {"command_execution", "CommandExecution"}:
            raw_cmd = item.get("command")
            cmd = " ".join(str(x) for x in raw_cmd) if isinstance(raw_cmd, list) else str(raw_cmd or "")
            tail_ln = cmd.strip().splitlines()[-1].strip()[:90] if cmd.strip() else ""
            if "verifying" not in emitted_phases and BUILD_TEST_CMD_RE.search(cmd):
                return "verifying", f"[AUTO-NODE] 进入编译/真机测试验证 ({tail_ln})"
    return None


def _is_actionable_retry_line(raw: str) -> bool:
    """Ignore transient Claude api_retry attempt 1-2 jitter; wake host from attempt >= 3."""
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


def _effective_step_warn_threshold(explicit_threshold: Optional[int], officer_max_steps: Any) -> int:
    """Scale bloat_warning to 75% of the officer's max_steps (min 45) unless explicitly set."""
    if explicit_threshold is not None:
        return explicit_threshold
    if isinstance(officer_max_steps, int) and officer_max_steps > 0:
        return max(45, int(officer_max_steps * 0.75))
    return 45


def watch_run_dir(
    run_dir: Path,
    timeout_seconds: int,
    prefix: str,
    poll_interval: float,
    coalesce_seconds: float = 1.8,
    startup_grace_seconds: float = 12.0,
    step_warn_threshold: Optional[int] = None,
    log_warn_bytes: int = int(1.5 * 1024 * 1024),
    emit_auto_nodes: bool = False,
) -> Dict[str, Any]:
    tmp_dir = run_dir / "_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    cursor_path = tmp_dir / "watch-cursor.json"

    cursor: Dict[str, Dict[str, Any]] = {}
    if cursor_path.is_file():
        try:
            loaded = json.loads(cursor_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cursor = loaded
        except Exception:
            cursor = {}

    def _save_cursor() -> None:
        tmp_c = cursor_path.with_suffix(".cursor.tmp")
        try:
            tmp_c.write_text(json.dumps(cursor, ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(tmp_c, cursor_path)
        except OSError:
            pass

    def report_terminal(st, key):
        entry = cursor.setdefault(key, {})
        if entry.get("finished_reported"):
            return
        entry["finished_reported"] = True
        failed = st.get("state") in {"failed", "exited_unrecorded"} or st.get("exit_code") != 0
        triggers.append({
            "type": "officer_failed" if failed else "officer_finished",
            **{field: st.get(field) for field in ("dispatch_id", "tag", "role", "scope", "exit_code",
                                                   "process_exit_code", "audit_status", "turn_status",
                                                   "business_verdict", "violations")},
        })

    def read_completions():
        # A retry can replace the tag's status before a waiter reattaches.
        history = run_dir / "dispatch-history.jsonl"
        if not history.is_file():
            return
        saved = cursor.setdefault("_history", {"offset": 0})
        with history.open("rb") as stream:
            stream.seek(saved["offset"])
            for raw in iter(stream.readline, b""):
                if not raw.endswith(b"\n"):
                    break
                saved["offset"] = stream.tell()
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                if row.get("event") == "finished" and row.get("dispatch_id") and "audit_status" in row:
                    report_terminal(row, "terminal:" + row["dispatch_id"])

    t0 = time.monotonic()
    deadline = t0 + max(5, timeout_seconds)
    max_heartbeat_deadline = t0 + max(10, timeout_seconds * 2)
    triggers: List[Dict[str, Any]] = []
    first_trigger_at: Optional[float] = None
    saw_running_officer = False

    while True:
        now_mono = time.monotonic()
        now_epoch = time.time()
        officers_snap: List[Dict[str, Any]] = []
        completed_officers_count = 0
        running_count = 0
        running_pids: List[Tuple[str, int]] = []
        running_idle_secs: List[float] = []
        triggered_tags_this_cycle: set[str] = set()

        read_completions()
        for sp in sorted(tmp_dir.glob("*.status.json")):
            try:
                st = json.loads(sp.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(st, dict) or not st.get("tag"):
                continue
            tag = str(st["tag"])
            started_ep = st.get("started_epoch") or 0
            key = str(st.get("dispatch_id") or f"{tag}:{started_ep}")
            entry = cursor.setdefault(
                key,
                {
                    "offset": 0,
                    "emitted_phases": [],
                    "last_retry_mono": None,
                    "finished_reported": False,
                    "loop_warned": False,
                    "step_warned": False,
                    "log_bloat_warned": False,
                },
            )

            pid = st.get("pid")
            owner = st.get("dispatcher_pid") or pid
            active_state = st.get("state") in {"waiting", "running", "auditing"}
            is_running = active_state and isinstance(owner, int) and is_pid_alive(owner)
            if is_running:
                running_count += 1
                saw_running_officer = True
                if isinstance(pid, int):
                    running_pids.append((tag, pid))

            log_p = tmp_dir / f"{tag}.jsonl"
            if log_p.is_file():
                try:
                    fsize = log_p.stat().st_size
                    if is_running and log_warn_bytes > 0 and fsize >= log_warn_bytes and not entry.get("log_bloat_warned"):
                        entry["log_bloat_warned"] = True
                        triggers.append({
                            "type": "log_bloat_warning",
                            "tag": tag,
                            "role": st.get("role"),
                            "scope": st.get("scope"),
                            "detail": f"Log size reached {round(fsize / (1024 * 1024), 2)} MB (risk of severe context/token bloat).",
                        })
                    cur_off = int(entry.get("offset") or 0)
                    if fsize < cur_off:
                        cur_off = 0
                    if fsize > cur_off:
                        with log_p.open("rb") as fh:
                            fh.seek(cur_off)
                            while True:
                                pos = fh.tell()
                                raw_b = fh.readline()
                                if not raw_b:
                                    break
                                if not raw_b.endswith(b"\n") and is_running:
                                    fh.seek(pos)
                                    break
                                cur_off = fh.tell()
                                raw = raw_b.decode("utf-8", errors="replace")
                                texts, _, _ = parse_line(raw)
                                hit_explicit = False
                                for ln in texts:
                                    if ln.startswith(prefix):
                                        hit_explicit = True
                                        triggers.append({
                                            "type": "milestone",
                                            "tag": tag,
                                            "role": st.get("role"),
                                            "scope": st.get("scope"),
                                            "detail": ln,
                                        })
                                if emit_auto_nodes and not hit_explicit:
                                    auto_hit = _detect_auto_phase_from_raw(raw, entry["emitted_phases"])
                                    if auto_hit is not None:
                                        phase_name, node_msg = auto_hit
                                        entry["emitted_phases"].append(phase_name)
                                        triggers.append({
                                            "type": "auto_node",
                                            "phase": phase_name,
                                            "tag": tag,
                                            "role": st.get("role"),
                                            "scope": st.get("scope"),
                                            "detail": node_msg,
                                        })
                                if _is_actionable_retry_line(raw):
                                    last_rm = entry.get("last_retry_mono")
                                    if last_rm is None or (now_mono - float(last_rm)) >= 15.0:
                                        entry["last_retry_mono"] = now_mono
                                        triggers.append({
                                            "type": "retry_warning",
                                            "tag": tag,
                                            "role": st.get("role"),
                                            "scope": st.get("scope"),
                                            "detail": raw.strip()[:200],
                                        })
                        entry["offset"] = cur_off
                except OSError:
                    pass

            # In-flight loop / context-bloat guard
            if is_running:
                if (st.get("repeat_cmd_streak") or 0) >= 3 and not entry.get("loop_warned"):
                    entry["loop_warned"] = True
                    triggers.append({
                        "type": "loop_warning",
                        "tag": tag,
                        "role": st.get("role"),
                        "scope": st.get("scope"),
                        "detail": f"Repeated identical command >=3 times: {st.get('last_action')}",
                    })
                eff_step_warn = _effective_step_warn_threshold(step_warn_threshold, st.get("max_steps"))
                if eff_step_warn > 0 and (st.get("step_count") or 0) >= eff_step_warn and not entry.get("step_warned"):
                    entry["step_warned"] = True
                    triggers.append({
                        "type": "bloat_warning",
                        "tag": tag,
                        "role": st.get("role"),
                        "scope": st.get("scope"),
                        "detail": f"Step count reached {st.get('step_count')} (threshold {eff_step_warn}; watch for context bloat / log flooding).",
                    })

            if active_state and not is_running:
                # The owner may have published its final status just before exiting.
                try:
                    st = json.loads(sp.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if str(st.get("dispatch_id") or f"{tag}:{st.get('started_epoch') or 0}") != key:
                    continue
                if st.get("state") in {"waiting", "running", "auditing"}:
                    st["state"] = "exited_unrecorded"
            if st.get("state") in {"finished", "failed", "exited_unrecorded"}:
                report_terminal(st, "terminal:" + key)

            elapsed_s = round(max(0.0, now_epoch - float(started_ep)), 1) if started_ep else st.get("elapsed_seconds")
            last_act_ep = st.get("last_activity_epoch") or started_ep
            idle_s = round(max(0.0, now_epoch - float(last_act_ep)), 1) if (is_running and last_act_ep) else 0.0
            if is_running:
                running_idle_secs.append(idle_s)
            else:
                completed_officers_count += 1
            for trig in triggers:
                if trig.get("tag"):
                    triggered_tags_this_cycle.add(str(trig["tag"]))
            if is_running or tag in triggered_tags_this_cycle:
                officers_snap.append({
                    "tag": tag,
                    "role": st.get("role"),
                    "scope": st.get("scope"),
                    "state": st.get("state"),
                    "elapsed_seconds": elapsed_s if is_running else st.get("elapsed_seconds"),
                    "idle_seconds": idle_s,
                    "step_count": st.get("step_count", 0),
                    "max_steps": st.get("max_steps"),
                    "last_action": st.get("last_action"),
                    "last_milestone": st.get("last_milestone"),
                    "exit_code": st.get("exit_code"),
                })

        if triggers and first_trigger_at is None:
            first_trigger_at = now_mono

        if triggers and first_trigger_at is not None and (now_mono - first_trigger_at) >= coalesce_seconds:
            _save_cursor()
            return {
                "event": "progress_nodes",
                "running_count": running_count,
                "completed_officers_count": completed_officers_count,
                "triggers": triggers,
                "officers": officers_snap,
            }

        if running_count == 0 and (saw_running_officer or (now_mono - t0) >= startup_grace_seconds):
            _save_cursor()
            return {
                "event": "all_finished" if not triggers else "progress_nodes",
                "running_count": 0,
                "completed_officers_count": completed_officers_count,
                "triggers": triggers,
                "officers": officers_snap,
            }

        if now_mono >= deadline:
            # If every running officer is actively stepping (idle < 180s), avoid noisy false
            # stall_check wakeups until either someone goes idle or the 2x heartbeat arrives.
            if (
                running_idle_secs
                and max(running_idle_secs) < 180.0
                and now_mono < max_heartbeat_deadline
            ):
                deadline = min(max_heartbeat_deadline, now_mono + max(5, timeout_seconds))
                time.sleep(poll_interval)
                continue
            active_builds: Dict[str, List[str]] = {}
            for rtag, rpid in running_pids:
                hits = find_heavy_child_processes(rpid)
                if hits:
                    active_builds[rtag] = hits
            _save_cursor()
            return {
                "event": "busy_building" if active_builds else "stall_check",
                "elapsed_seconds": round(now_mono - t0, 1),
                "running_count": running_count,
                "completed_officers_count": completed_officers_count,
                "active_build_children": active_builds or None,
                "triggers": triggers,
                "officers": officers_snap,
            }

        time.sleep(poll_interval)


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Event-driven CLI officer watcher (v1.1.1): blocks at 0 LLM tokens until milestone, loop/bloat warning, or exit."
    )
    parser.add_argument("--run-dir", required=True, help="Watch all active officers in <run_dir>/_tmp/.")
    parser.add_argument("--timeout", type=int, default=300, help="Silence fallback timeout in seconds (default: 300).")
    parser.add_argument("--prefix", default="[MILESTONE]", help="Milestone marker prefix.")
    parser.add_argument("--poll-interval", type=float, default=1.0, help="OS sleep interval inside watcher process.")
    parser.add_argument("--step-warn", type=int, default=None, help="Emit bloat_warning when step_count hits threshold (default: auto max(45, 75%% of officer max_steps); 0 disables).")
    parser.add_argument("--log-warn-mb", type=float, default=1.5, help="Emit log_bloat_warning when officer JSONL exceeds size in MB (default: 1.5).")
    parser.add_argument("--emit-auto-nodes", action="store_true", help="Also wake host on fine-grained coding/verifying auto_node transitions (off by default to reduce host wakeups).")
    args = parser.parse_args(argv)

    result = watch_run_dir(
        run_dir=Path(args.run_dir).expanduser().resolve(),
        timeout_seconds=args.timeout,
        prefix=args.prefix,
        poll_interval=args.poll_interval,
        step_warn_threshold=args.step_warn,
        log_warn_bytes=int(max(0.0, args.log_warn_mb) * 1024 * 1024),
        emit_auto_nodes=args.emit_auto_nodes,
    )
    os.write(sys.stdout.fileno(), (json.dumps(result, ensure_ascii=False) + "\n").encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
