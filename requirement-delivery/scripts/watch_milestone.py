#!/usr/bin/env python3
"""Tail a streaming CLI officer log until a [MILESTONE], completion, or silence timeout.

Designed for external CLIs (`claude -p --verbose --output-format stream-json`
and `codex exec --json`) so orchestrators can wake up on meaningful officer
milestones and fall back to inspecting activity after a silence window
(default: 600 seconds) without fixed short-interval polling.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple


def _extract_claude_text_and_activity(obj: Dict[str, Any]) -> Tuple[List[str], List[str], bool]:
    """Return (text_lines, activity_items, is_completed) from one stream-json line."""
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
            txt = item.get("text") or item.get("message") or ""
            if isinstance(txt, str) and txt.strip():
                lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
                texts.extend(lines)
                activity.append(f"CODEX {itype}: {lines[-1][:140]}")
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


def watch_log(
    log_path: Path,
    offset: int,
    timeout_seconds: int,
    prefix: str,
    poll_interval: float,
) -> Dict[str, Any]:
    """Tail log starting from `offset` until milestone, completion, or timeout."""
    deadline = time.monotonic() + max(1, timeout_seconds)
    current_offset = max(0, offset)
    total_events = 0

    while True:
        if log_path.is_file():
            file_size = log_path.stat().st_size
            if file_size < current_offset:
                current_offset = 0
            if file_size > current_offset:
                with log_path.open("r", encoding="utf-8", errors="replace") as fh:
                    fh.seek(current_offset)
                    while True:
                        raw = fh.readline()
                        if not raw:
                            break
                        if not raw.endswith("\n") and time.monotonic() < deadline:
                            # Wait briefly for partial JSON line flush unless truncated/EOF settles.
                            fh.seek(current_offset)
                            time.sleep(min(0.2, poll_interval))
                            raw = fh.readline()
                            if not raw:
                                break
                        current_offset = fh.tell()
                        texts, items, completed = parse_line(raw)
                        total_events += len(items)
                        for line in texts:
                            if prefix in line:
                                return {
                                    "event": "milestone",
                                    "milestone": line,
                                    "next_offset": current_offset,
                                    "total_events_since_offset": total_events,
                                }
                        if completed:
                            return {
                                "event": "completed",
                                "next_offset": current_offset,
                                "total_events_since_offset": total_events,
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
        description="Watch CLI officer log for [MILESTONE], completion, or silence timeout."
    )
    parser.add_argument("--log", required=True, help="Path to the background task log file.")
    parser.add_argument("--offset", type=int, default=0, help="Byte offset to resume tailing from.")
    parser.add_argument("--timeout", type=int, default=600, help="Silence fallback timeout in seconds (default: 600).")
    parser.add_argument("--prefix", default="[MILESTONE]", help="Milestone marker prefix in assistant text.")
    parser.add_argument("--poll-interval", type=float, default=1.0, help="Polling interval inside watcher process.")
    args = parser.parse_args()

    result = watch_log(
        log_path=Path(args.log),
        offset=args.offset,
        timeout_seconds=args.timeout,
        prefix=args.prefix,
        poll_interval=args.poll_interval,
    )
    os.write(sys.stdout.fileno(), (json.dumps(result, ensure_ascii=False) + "\n").encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
