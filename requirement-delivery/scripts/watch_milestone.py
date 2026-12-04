#!/usr/bin/env python3
"""Tail a streaming CLI officer log until a [MILESTONE], completion, process exit, or silence timeout.

Designed for external CLIs (`claude -p --verbose --output-format stream-json`
and `codex exec --json`) so orchestrators can wake up on meaningful officer
milestones, detect unexpected process crashes immediately via `--pid`, and fall
back to inspecting activity after a silence window (default: 600 seconds)
without fixed short-interval polling.
"""

from __future__ import annotations

import argparse
import json
import os
import re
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


def is_pid_alive(pid: int) -> bool:
    """Return True if process `pid` appears alive."""
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _extract_claude_text_and_activity(obj: Dict[str, Any]) -> Tuple[List[str], List[str], bool]:
    """Return (assistant_text_lines, activity_items, is_completed) from one stream-json line."""
    texts: List[str] = []
    activity: List[str] = []
    completed = False

    msg_type = obj.get("type")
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
                        inp.get("file_path")
                        or inp.get("path")
                        or inp.get("pattern")
                        or inp.get("command")
                        or ""
                    )[:120]
                activity.append(f"TOOL {blk.get('name')}: {target}")
    elif msg_type == "result":
        completed = True
        activity.append(f"RESULT is_error={obj.get('is_error')} duration_ms={obj.get('duration_ms')}")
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
    else:
        msg = obj.get("msg")
        if isinstance(msg, dict) and msg.get("type") == "agent_message":
            raw = str(msg.get("message", "")).strip()
            if raw:
                lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
                texts.extend(lines)
                activity.append(f"CODEX agent_message: {lines[-1][:140]}")

    return texts, activity, completed


def parse_line(raw_line: str) -> Tuple[List[str], List[str], bool]:
    """Parse one log line, supporting stream-json/jsonl as well as plain text."""
    stripped = raw_line.strip()
    if not stripped:
        return [], [], False
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                return _extract_claude_text_and_activity(obj)
        except Exception:
            pass
    # Only treat plain text lines as candidate milestones if they explicitly start with a marker;
    # caller still validates prefix via `startswith`.
    return [stripped], [f"RAW: {stripped[:140]}"], False


def scan_recent_activity(log_path: Path, limit: int = 5) -> Tuple[List[str], int]:
    """Collect the last `limit` parsed activity items across the whole log."""
    activity: List[str] = []
    if not log_path.is_file():
        return activity, 0
    with log_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            _, items, _ = parse_line(line)
            activity.extend(items)
    return activity[-limit:], len(activity)


def _drain_new_bytes(
    log_path: Path,
    current_offset: int,
    deadline: float,
    prefix: str,
    poll_interval: float,
    total_events: int,
) -> Tuple[int, int, Optional[Dict[str, Any]]]:
    """Read newly appended bytes from `log_path`; return (offset, total_events, optional_event)."""
    if not log_path.is_file():
        return current_offset, total_events, None

    file_size = log_path.stat().st_size
    if file_size < current_offset:
        current_offset = 0
    if file_size <= current_offset:
        return current_offset, total_events, None

    with log_path.open("r", encoding="utf-8", errors="replace") as fh:
        fh.seek(current_offset)
        while True:
            raw = fh.readline()
            if not raw:
                break
            if not raw.endswith("\n") and time.monotonic() < deadline:
                fh.seek(current_offset)
                time.sleep(min(0.2, poll_interval))
                raw = fh.readline()
                if not raw:
                    break
            current_offset = fh.tell()
            texts, items, completed = parse_line(raw)
            total_events += len(items)
            for line in texts:
                if line.startswith(prefix):
                    return current_offset, total_events, {
                        "event": "milestone",
                        "milestone": line,
                        "next_offset": current_offset,
                        "total_events_since_offset": total_events,
                    }
            if completed:
                return current_offset, total_events, {
                    "event": "completed",
                    "next_offset": current_offset,
                    "total_events_since_offset": total_events,
                }
            if RETRY_SIGNAL_RE.search(raw):
                return current_offset, total_events, {
                    "event": "retry_warning",
                    "detail": raw.strip()[:240],
                    "next_offset": current_offset,
                    "total_events_since_offset": total_events,
                }
    return current_offset, total_events, None


def watch_log(
    log_path: Path,
    offset: int,
    timeout_seconds: int,
    prefix: str,
    poll_interval: float,
    pid: Optional[int] = None,
) -> Dict[str, Any]:
    """Tail log starting from `offset` until milestone, completion, process exit, or timeout."""
    deadline = time.monotonic() + max(1, timeout_seconds)
    current_offset = max(0, offset)
    total_events = 0

    while True:
        current_offset, total_events, event = _drain_new_bytes(
            log_path=log_path,
            current_offset=current_offset,
            deadline=deadline,
            prefix=prefix,
            poll_interval=poll_interval,
            total_events=total_events,
        )
        if event is not None:
            return event

        if pid is not None and not is_pid_alive(pid):
            # Give stdout/stderr one short flush window, then drain remaining bytes once.
            time.sleep(min(0.2, poll_interval))
            current_offset, total_events, event = _drain_new_bytes(
                log_path=log_path,
                current_offset=current_offset,
                deadline=time.monotonic(),
                prefix=prefix,
                poll_interval=poll_interval,
                total_events=total_events,
            )
            if event is not None:
                return event
            recent, total_all = scan_recent_activity(log_path, limit=5)
            return {
                "event": "process_exited",
                "pid": pid,
                "next_offset": current_offset,
                "total_events": total_all,
                "recent_activity": recent,
            }

        if time.monotonic() >= deadline:
            recent, total_all = scan_recent_activity(log_path, limit=5)
            return {
                "event": "timeout",
                "elapsed_seconds": timeout_seconds,
                "next_offset": current_offset,
                "total_events": total_all,
                "recent_activity": recent,
            }

        time.sleep(poll_interval)


def _detect_auto_phase_from_raw(raw_line: str, emitted_phases: List[str]) -> Optional[Tuple[str, str]]:
    """Detect deterministic phase transitions (`coding` / `verifying`) from JSONL tool events
    even when the officer LLM forgets to emit literal `[MILESTONE]` text. At most once per phase!
    """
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
    # Claude stream-json tool_use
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

    # Codex --json item events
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


def watch_run_dir(
    run_dir: Path,
    timeout_seconds: int,
    prefix: str,
    poll_interval: float,
    coalesce_seconds: float = 1.8,
    startup_grace_seconds: float = 12.0,
) -> Dict[str, Any]:
    """Zero-polling-token OS waiter across ALL active officers in `<run_dir>/_tmp/`.

    Blocks until any officer emits an explicit `[MILESTONE]`, hits a deterministic
    `coding`/`verifying` phase transition, triggers an API `retry_warning`, all officers
    finish (`all_finished`), or `timeout_seconds` elapses without new phase events.
    Persists per-officer byte offsets & emitted phases in `<run_dir>/_tmp/watch-cursor.json`.
    """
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

    t0 = time.monotonic()
    deadline = t0 + max(5, timeout_seconds)
    triggers: List[Dict[str, Any]] = []
    first_trigger_at: Optional[float] = None
    saw_running_officer = False

    while True:
        now_mono = time.monotonic()
        now_epoch = time.time()
        officers_snap: List[Dict[str, Any]] = []
        running_count = 0

        for sp in sorted(tmp_dir.glob("*.status.json")):
            try:
                st = json.loads(sp.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(st, dict) or not st.get("tag"):
                continue
            tag = str(st["tag"])
            started_ep = st.get("started_epoch") or 0
            key = f"{tag}:{started_ep}"
            entry = cursor.setdefault(
                key,
                {"offset": 0, "emitted_phases": [], "last_retry_mono": None, "finished_reported": False},
            )

            pid = st.get("pid")
            is_running = st.get("state") == "running" and (isinstance(pid, int) and is_pid_alive(pid))
            if is_running:
                running_count += 1
                saw_running_officer = True

            log_p = tmp_dir / f"{tag}.jsonl"
            if log_p.is_file():
                try:
                    fsize = log_p.stat().st_size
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
                                if not hit_explicit:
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
                                if RETRY_SIGNAL_RE.search(raw):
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

            if not is_running and not entry.get("finished_reported"):
                entry["finished_reported"] = True
                # Refresh status after exit in case status file just flipped to finished
                try:
                    st = json.loads(sp.read_text(encoding="utf-8"))
                except Exception:
                    pass

            elapsed_s = round(max(0.0, now_epoch - float(started_ep)), 1) if started_ep else st.get("elapsed_seconds")
            last_act_ep = st.get("last_activity_epoch") or started_ep
            idle_s = round(max(0.0, now_epoch - float(last_act_ep)), 1) if (is_running and last_act_ep) else 0.0
            officers_snap.append({
                "tag": tag,
                "role": st.get("role"),
                "scope": st.get("scope"),
                "state": "running" if is_running else st.get("state", "finished"),
                "elapsed_seconds": elapsed_s if is_running else st.get("elapsed_seconds"),
                "idle_seconds": idle_s,
                "step_count": st.get("step_count", 0),
                "last_action": st.get("last_action"),
                "last_milestone": st.get("last_milestone"),
                "exit_code": st.get("exit_code"),
            })

        if triggers and first_trigger_at is None:
            first_trigger_at = now_mono

        # Coalesce simultaneous triggers across parallel officers within `coalesce_seconds`
        if triggers and first_trigger_at is not None and (now_mono - first_trigger_at) >= coalesce_seconds:
            _save_cursor()
            return {
                "event": "progress_nodes",
                "running_count": running_count,
                "triggers": triggers,
                "officers": officers_snap,
            }

        # All officers finished: exit immediately if we saw a running officer finish,
        # or after `startup_grace_seconds` when launched in parallel with dispatch_officer.py.
        if running_count == 0 and (saw_running_officer or (now_mono - t0) >= startup_grace_seconds):
            _save_cursor()
            return {
                "event": "all_finished" if not triggers else "progress_nodes",
                "running_count": 0,
                "triggers": triggers,
                "officers": officers_snap,
            }

        if now_mono >= deadline:
            _save_cursor()
            return {
                "event": "stall_check",
                "elapsed_seconds": timeout_seconds,
                "running_count": running_count,
                "triggers": triggers,
                "officers": officers_snap,
            }

        time.sleep(poll_interval)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Event-driven CLI officer watcher: blocks at 0 LLM tokens until a milestone/phase node, retry, or exit."
    )
    parser.add_argument("--run-dir", default=None, help="Watch ALL active officers in <run_dir>/_tmp/ with auto-persisted cursor (recommended).")
    parser.add_argument("--log", default=None, help="Legacy single-file mode: path to a single officer JSONL log.")
    parser.add_argument("--offset", type=int, default=0, help="Byte offset to resume tailing from (single-file mode).")
    parser.add_argument("--timeout", type=int, default=300, help="Silence fallback timeout in seconds (default: 300).")
    parser.add_argument("--prefix", default="[MILESTONE]", help="Milestone marker prefix at start of assistant text line.")
    parser.add_argument("--poll-interval", type=float, default=1.0, help="OS sleep interval inside watcher process.")
    parser.add_argument("--pid", type=int, default=None, help="Optional CLI PID to watch (single-file mode).")
    args = parser.parse_args()

    if args.run_dir:
        result = watch_run_dir(
            run_dir=Path(args.run_dir).expanduser().resolve(),
            timeout_seconds=args.timeout,
            prefix=args.prefix,
            poll_interval=args.poll_interval,
        )
    elif args.log:
        result = watch_log(
            log_path=Path(args.log),
            offset=args.offset,
            timeout_seconds=args.timeout,
            prefix=args.prefix,
            poll_interval=args.poll_interval,
            pid=args.pid,
        )
    else:
        parser.error("Pass --run-dir <run_dir> (recommended) or --log <log_path>.")
        return 2

    os.write(sys.stdout.fileno(), (json.dumps(result, ensure_ascii=False) + "\n").encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
