#!/usr/bin/env python3
"""Self-contained per-platform physical device mutex lock for mobile-device-qa.

Uses stdlib only (`fcntl.flock` + atomic JSON replacement) so `mobile-device-qa`
works standalone without depending on external scripts outside the skill folder.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

PLATFORMS = ("android", "ios", "ohos", "x4_pro", "ble")
PRIORITY_RANK = {"p0": 0, "short": 1, "normal": 2}
DEFAULT_LOCK_DIR = os.path.expanduser("~/.local/state/mobile-device-qa/locks")


def _now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _iso(ts: dt.datetime) -> str:
    return ts.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _resolve_lock_dir(raw: str | None) -> Path:
    path = Path(raw or os.environ.get("MOBILE_QA_LOCK_DIR") or DEFAULT_LOCK_DIR).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    return path


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _write_json_atomic(path: Path, payload: Any) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _is_pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but belongs to another user.
        return True
    except OSError:
        return False

    # Check zombie state on POSIX hosts so exited children do not block reclaim.
    try:
        proc = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        stat = (proc.stdout or "").strip()
        if proc.returncode == 0 and stat.startswith("Z"):
            return False
    except (OSError, subprocess.SubprocessError):
        pass
    return True


def _lock_paths(lock_dir: Path, platform: str) -> tuple[Path, Path, Path]:
    return (
        lock_dir / f"{platform}.mutex",
        lock_dir / f"{platform}.lock.json",
        lock_dir / f"{platform}.queue.json",
    )


def _with_platform_mutex(lock_dir: Path, platform: str):
    mutex_path, _, _ = _lock_paths(lock_dir, platform)
    handle = open(mutex_path, "a+", encoding="utf-8")
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    return handle


def _lock_remaining_seconds(record: dict[str, Any], now: dt.datetime) -> int | None:
    expires_at = _parse_iso(record.get("expires_at"))
    if expires_at is None:
        return None
    return int((expires_at - now).total_seconds())


def _emit(payload: dict[str, Any], stream=sys.stdout) -> None:
    stream.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def cmd_acquire(args: argparse.Namespace) -> int:
    if args.ttl <= 0:
        _emit({"status": "error", "message": "ttl must be positive"}, stream=sys.stderr)
        return 1
    lock_dir = _resolve_lock_dir(args.lock_dir)
    _, lock_file, _ = _lock_paths(lock_dir, args.platform)
    now = _now_utc()
    new_expires = now + dt.timedelta(minutes=args.ttl)
    pid = args.pid if args.pid is not None else os.getpid()

    with _with_platform_mutex(lock_dir, args.platform):
        existing = _read_json(lock_file, None)
        if isinstance(existing, dict) and existing.get("owner"):
            owner = str(existing["owner"])
            remaining = _lock_remaining_seconds(existing, now)
            expired = remaining is not None and remaining <= 0
            if owner == args.owner:
                record = {
                    "platform": args.platform,
                    "owner": args.owner,
                    "purpose": args.purpose or existing.get("purpose", ""),
                    "pid": pid,
                    "acquired_at": existing.get("acquired_at") or _iso(now),
                    "renewed_at": _iso(now),
                    "expires_at": _iso(new_expires),
                }
                _write_json_atomic(lock_file, record)
                _emit({"status": "renewed", "lock": record})
                return 0

            if expired and args.reclaim_expired:
                if _is_pid_alive(existing.get("pid")):
                    msg = (
                        f"[EXPIRED] {args.platform} lock held by {owner} is expired, "
                        f"but pid {existing.get('pid')} is still alive; refusing reclaim."
                    )
                    _emit(
                        {
                            "status": "busy",
                            "expired": True,
                            "pid_alive": True,
                            "message": msg,
                            "lock": existing,
                            "remaining_seconds": remaining,
                        }
                    )
                    return 2
                record = {
                    "platform": args.platform,
                    "owner": args.owner,
                    "purpose": args.purpose,
                    "pid": pid,
                    "acquired_at": _iso(now),
                    "expires_at": _iso(new_expires),
                    "reclaimed_from": owner,
                }
                _write_json_atomic(lock_file, record)
                _emit({"status": "reclaimed", "lock": record})
                return 0

            tag = "[EXPIRED] " if expired else ""
            msg = (
                f"{tag}{args.platform} lock is held by {owner} "
                f"(remaining_seconds={remaining})."
            )
            _emit(
                {
                    "status": "busy",
                    "expired": expired,
                    "message": msg,
                    "lock": existing,
                    "remaining_seconds": remaining,
                }
            )
            return 2

        record = {
            "platform": args.platform,
            "owner": args.owner,
            "purpose": args.purpose,
            "pid": pid,
            "acquired_at": _iso(now),
            "expires_at": _iso(new_expires),
        }
        _write_json_atomic(lock_file, record)
        _emit({"status": "acquired", "lock": record})
        return 0


def _sort_queue(queue: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        queue,
        key=lambda item: (
            PRIORITY_RANK.get(str(item.get("priority", "normal")), 2),
            str(item.get("enqueued_at", "")),
        ),
    )


def cmd_enqueue(args: argparse.Namespace) -> int:
    lock_dir = _resolve_lock_dir(args.lock_dir)
    _, _, queue_file = _lock_paths(lock_dir, args.platform)
    now = _now_utc()

    with _with_platform_mutex(lock_dir, args.platform):
        raw_queue = _read_json(queue_file, [])
        queue = [item for item in raw_queue if isinstance(item, dict) and item.get("owner") != args.owner]
        entry: dict[str, Any] = {
            "platform": args.platform,
            "owner": args.owner,
            "priority": args.priority,
            "purpose": args.purpose,
            "enqueued_at": _iso(now),
        }
        if args.chat:
            entry["chat"] = args.chat
        queue.append(entry)
        queue = _sort_queue(queue)
        _write_json_atomic(queue_file, queue)
        position = next(i + 1 for i, item in enumerate(queue) if item.get("owner") == args.owner)
        _emit({"status": "enqueued", "position": position, "entry": entry, "queue": queue})
        return 0


def cmd_release(args: argparse.Namespace) -> int:
    lock_dir = _resolve_lock_dir(args.lock_dir)
    _, lock_file, queue_file = _lock_paths(lock_dir, args.platform)

    with _with_platform_mutex(lock_dir, args.platform):
        existing = _read_json(lock_file, None)
        queue_raw = _read_json(queue_file, [])
        queue = _sort_queue([item for item in queue_raw if isinstance(item, dict)])

        if not isinstance(existing, dict) or not existing.get("owner"):
            _emit(
                {
                    "status": "already_free",
                    "platform": args.platform,
                    "next_waiter": queue[0] if queue else None,
                    "queue_length": len(queue),
                }
            )
            return 0

        holder = str(existing["owner"])
        if holder != args.owner:
            _emit(
                {
                    "status": "owner_mismatch",
                    "platform": args.platform,
                    "holder": holder,
                    "owner": args.owner,
                },
                stream=sys.stderr,
            )
            return 2

        try:
            lock_file.unlink()
        except FileNotFoundError:
            pass

        next_waiter = queue.pop(0) if queue else None
        _write_json_atomic(queue_file, queue)
        payload: dict[str, Any] = {
            "status": "released",
            "platform": args.platform,
            "owner": args.owner,
            "next_waiter": next_waiter,
            "queue_length": len(queue),
        }
        if args.restored_note:
            payload["restored_note"] = args.restored_note
        _emit(payload)
        return 0


def cmd_status(args: argparse.Namespace) -> int:
    lock_dir = _resolve_lock_dir(args.lock_dir)
    now = _now_utc()
    targets = (args.platform,) if args.platform else PLATFORMS
    result: dict[str, Any] = {}

    for platform in targets:
        _, lock_file, queue_file = _lock_paths(lock_dir, platform)
        with _with_platform_mutex(lock_dir, platform):
            record = _read_json(lock_file, None)
            queue_raw = _read_json(queue_file, [])
            queue = _sort_queue([item for item in queue_raw if isinstance(item, dict)])
            if isinstance(record, dict) and record.get("owner"):
                remaining = _lock_remaining_seconds(record, now)
                expired = remaining is not None and remaining <= 0
                result[platform] = {
                    "locked": True,
                    "expired": expired,
                    "remaining_seconds": remaining,
                    "pid_alive": _is_pid_alive(record.get("pid")),
                    "lock": record,
                    "queue": queue,
                }
            else:
                result[platform] = {
                    "locked": False,
                    "expired": False,
                    "remaining_seconds": None,
                    "lock": None,
                    "queue": queue,
                }

    _emit({"lock_dir": str(lock_dir), "platforms": result})
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Per-platform physical device mutex lock")
    sub = parser.add_subparsers(dest="command", required=True)

    acq = sub.add_parser("acquire", help="Acquire or renew a device lock")
    acq.add_argument("--platform", choices=PLATFORMS, required=True)
    acq.add_argument("--owner", required=True)
    acq.add_argument("--purpose", default="")
    acq.add_argument("--ttl", type=int, default=15, help="Lease TTL in minutes")
    acq.add_argument("--pid", type=int, default=None, help="Optional owning process PID")
    acq.add_argument("--reclaim-expired", action="store_true")
    acq.add_argument("--lock-dir", default=None)
    acq.set_defaults(func=cmd_acquire)

    enq = sub.add_parser("enqueue", help="Enqueue a waiter for a busy device")
    enq.add_argument("--platform", choices=PLATFORMS, required=True)
    enq.add_argument("--owner", required=True)
    enq.add_argument("--priority", choices=tuple(PRIORITY_RANK.keys()), default="normal")
    enq.add_argument("--purpose", default="")
    enq.add_argument("--chat", default=None)
    enq.add_argument("--lock-dir", default=None)
    enq.set_defaults(func=cmd_enqueue)

    rel = sub.add_parser("release", help="Release a held device lock")
    rel.add_argument("--platform", choices=PLATFORMS, required=True)
    rel.add_argument("--owner", required=True)
    rel.add_argument("--restored-note", default="")
    rel.add_argument("--lock-dir", default=None)
    rel.set_defaults(func=cmd_release)

    st = sub.add_parser("status", help="Inspect device lock and queue state")
    st.add_argument("--platform", choices=PLATFORMS, default=None)
    st.add_argument("--lock-dir", default=None)
    st.set_defaults(func=cmd_status)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
