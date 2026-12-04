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


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Watch CLI officer log for [MILESTONE], completion, process exit, or silence timeout."
    )
    parser.add_argument("--log", required=True, help="Path to the background task log file.")
    parser.add_argument("--offset", type=int, default=0, help="Byte offset to resume tailing from.")
    parser.add_argument("--timeout", type=int, default=300, help="Silence fallback timeout in seconds (default: 300).")
    parser.add_argument("--prefix", default="[MILESTONE]", help="Milestone marker prefix at start of assistant text line.")
    parser.add_argument("--poll-interval", type=float, default=1.0, help="Polling interval inside watcher process.")
    parser.add_argument("--pid", type=int, default=None, help="Optional CLI PID to watch for unexpected early exit.")
    args = parser.parse_args()

    result = watch_log(
        log_path=Path(args.log),
        offset=args.offset,
        timeout_seconds=args.timeout,
        prefix=args.prefix,
        poll_interval=args.poll_interval,
        pid=args.pid,
    )
    os.write(sys.stdout.fileno(), (json.dumps(result, ensure_ascii=False) + "\n").encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
