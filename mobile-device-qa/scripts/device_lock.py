#!/usr/bin/env python3
"""Atomic per-device lock and wait queue for parallel mobile QA in Orca."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_LOCK_DIR = Path.home() / ".local/state/requirement-delivery/device-locks"
KNOWN_PLATFORMS = {"android", "ios", "ohos", "x4_pro", "ble"}
SINGLE_DEVICE_PLATFORMS = {"ios", "ohos", "x4_pro", "ble"}
PRIORITY_ORDER = {"p0": 0, "short": 1, "normal": 2}
MAX_TTL_MINUTES = 120
DEFAULT_RESERVE_SECONDS = 90
MAX_RESERVE_SECONDS = 600


def validate_single_device_targets(
    targets: list[tuple[str, str | None, str]], *, allow_device_key: bool = False
) -> None:
    """Reject --device suffixes on single-device platforms (ios/ohos/x4_pro/ble) to prevent lock-key drift."""
    if allow_device_key:
        return
    for plat_raw, dev_raw, key in targets:
        plat = platform_of_key(key)
        if plat in SINGLE_DEVICE_PLATFORMS and not is_wildcard_key(key):
            raise ValueError(
                f"Single-device platform '{plat}' must not specify --device '{dev_raw}'; "
                f"omit --device and use --platform {plat} "
                f"(pass --allow-device-key only if multiple {plat} devices are connected)"
            )


def validate_artifacts(
    artifacts: list[str] | None, *, allow_unsigned: bool = False
) -> list[dict[str, Any]]:
    """Pre-check candidate build artifacts before acquiring any device lock."""
    if not artifacts:
        return []
    checked: list[dict[str, Any]] = []
    for raw in artifacts:
        p = Path(raw).expanduser()
        if not p.exists():
            raise ValueError(f"Candidate artifact does not exist before acquire: {p}")
        name_lower = p.name.lower()
        if "unsigned" in name_lower and not allow_unsigned:
            raise ValueError(
                f"Refusing to acquire device lock with unsigned artifact '{p.name}'; "
                f"sign the package offline first (or pass --allow-unsigned if explicitly intended)"
            )
        if p.is_file():
            st = p.stat()
            if st.st_size <= 0:
                raise ValueError(f"Candidate artifact is empty (0 bytes): {p}")
            checked.append(
                {
                    "path": str(p.resolve()),
                    "size_bytes": st.st_size,
                    "mtime": iso_str(datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)),
                }
            )
        elif p.is_dir():
            has_content = any(p.iterdir())
            if not has_content:
                raise ValueError(f"Candidate artifact directory is empty: {p}")
            st = p.stat()
            checked.append(
                {
                    "path": str(p.resolve()),
                    "is_dir": True,
                    "mtime": iso_str(datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)),
                }
            )
        else:
            raise ValueError(f"Unsupported candidate artifact path: {p}")
    return checked


def check_platform_warning(platform: str) -> str | None:
    """Warn (non-blocking) if --platform looks like a device serial instead of a canonical platform name."""
    norm = normalize_key(platform, None)
    if norm in KNOWN_PLATFORMS:
        return None
    if len(norm) >= 8 and any(ch.isdigit() for ch in norm):
        return (
            f"Unknown platform '{norm}' looks like a device serial; "
            f"did you mean '--platform android --device {platform}'? "
            f"(canonical platforms: {', '.join(sorted(KNOWN_PLATFORMS))})"
        )
    return None


def find_owner_specific_locks(lock_dir: Path, platform: str, owner: str) -> list[tuple[str, Path, dict[str, Any]]]:
    """Return specific `<platform>--*.lock.json` locks currently held by `owner`."""
    plat = normalize_key(platform, None)
    matched: list[tuple[str, Path, dict[str, Any]]] = []
    for lp in sorted(lock_dir.glob(f"{plat}--*.lock.json")):
        key = lp.name[: -len(".lock.json")]
        try:
            data = read_json(lp)
        except (FileNotFoundError, ValueError):
            continue
        if data.get("owner") == owner:
            data["key"] = key
            matched.append((key, lp, data))
    return matched


def validate_ttl(ttl: int, allow_long_ttl: bool = False) -> int:
    if ttl <= 0:
        raise ValueError(f"--ttl must be a positive integer in minutes (got {ttl})")
    if ttl > MAX_TTL_MINUTES and not allow_long_ttl:
        raise ValueError(
            f"--ttl is in MINUTES (1..{MAX_TTL_MINUTES}, got {ttl} — did you pass seconds instead of minutes? "
            f"Pass --allow-long-ttl only if a longer lease is genuinely needed)"
        )
    return ttl


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_str(dt: datetime) -> str:
    return dt.astimezone().isoformat(timespec="seconds")


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


def normalize_key(platform: str, device: str | None) -> str:
    p = re.sub(r"[^a-z0-9._-]+", "-", platform.strip().lower()).strip("-")
    if not p:
        raise ValueError("platform cannot be empty")
    if device and device.strip() and device.strip().lower() != "default":
        d = re.sub(r"[^a-z0-9._-]+", "-", device.strip().lower()).strip("-")
        return f"{p}--{d}"
    return p


def normalize_chat_id(raw: str | None) -> str | None:
    """Strip accidental Orca session/chat prefixes (`orca_session_id:`, `chat:`) so handoffs stay routable."""
    if raw is None:
        return None
    val = str(raw).strip()
    if not val:
        return None
    val = re.sub(r"^(?:orca_session_id|chat)\s*:\s*", "", val, flags=re.IGNORECASE).strip()
    return val or None


def normalize_item_id(raw: str | None) -> str | None:
    """Extract canonical numeric Orca item id (e.g. `item:91`, `#91`, `91`, `item:209-ios`, `item33-qa-283-ios` -> numeric id)."""
    if raw is None:
        return None
    val = str(raw).strip()
    if not val:
        return None
    if re.fullmatch(r"\d+", val):
        return val
    m = re.match(r"^(?:item\s*[:_-]?\s*|#)(\d+)(?:$|[^0-9].*)", val, flags=re.IGNORECASE)
    return m.group(1) if m else None


def _build_handoff_cmd(
    *,
    orca_bin: str,
    bot: str,
    route: str,
    target: str,
    platform_key: str,
    released_owner: str,
    waiter: dict[str, Any],
) -> list[str]:
    waiter_owner = str(waiter.get("owner") or "")
    purpose = str(waiter.get("purpose") or "").strip()
    purpose_part = f"（{purpose}）" if purpose else ""
    subject = f"{platform_key} 真机锁已释放，请先 acquire 后上机"
    body = (
        f"原占用 {released_owner} 已释放并恢复设备，队列下一顺位为 {waiter_owner}{purpose_part}。"
        "请先执行 device_lock.py acquire，成功才派发真机 Worker，失败继续 Waiting，禁止抢锁；"
        "收到后请用 orchestration reply --id <msg> 回复接棒状态。"
    )
    route_flag = "--item" if route == "item" else "--chat"
    return [
        orca_bin,
        "orchestration",
        "send",
        "--to",
        f"bot:{bot}",
        route_flag,
        target,
        "--type",
        "handoff",
        "--subject",
        subject,
        "--body",
        body,
    ]


def dispatch_waiter_handoff(
    lock_dir: Path,
    waiter: dict[str, Any],
    *,
    bot: str,
    released_owner: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Wake the next queued waiter via Orca CLI, preferring --item (immune to chat handoffs/typos) with --chat fallback."""
    orca_bin = os.environ.get("ORCA_CLI_COMMAND") or "orca"
    platform_key = str(waiter.get("key") or waiter.get("platform") or "设备")
    item_id = normalize_item_id(waiter.get("item")) or normalize_item_id(waiter.get("owner"))
    chat_id = normalize_chat_id(waiter.get("chat"))

    routes: list[tuple[str, str]] = []
    if item_id:
        routes.append(("item", item_id))
    if chat_id:
        routes.append(("chat", chat_id))

    if not routes:
        return {
            "status": "skipped",
            "reason": "no_item_or_chat",
            "owner": waiter.get("owner"),
            "key": platform_key,
        }

    if dry_run:
        primary_route, primary_target = routes[0]
        cmd = _build_handoff_cmd(
            orca_bin=orca_bin,
            bot=bot,
            route=primary_route,
            target=primary_target,
            platform_key=platform_key,
            released_owner=released_owner,
            waiter=waiter,
        )
        return {
            "status": "dry_run",
            "owner": waiter.get("owner"),
            "key": platform_key,
            "route": primary_route,
            "target": primary_target,
            "command": cmd,
        }

    last_detail = ""
    last_rc = 1
    last_route = routes[0][0]
    last_target = routes[0][1]
    for route, target in routes:
        cmd = _build_handoff_cmd(
            orca_bin=orca_bin,
            bot=bot,
            route=route,
            target=target,
            platform_key=platform_key,
            released_owner=released_owner,
            waiter=waiter,
        )
        try:
            proc = subprocess.run(cmd, text=True, capture_output=True, check=False, timeout=20)
            rc = proc.returncode
            detail = (proc.stdout or "").strip() or (proc.stderr or "").strip()
        except Exception as exc:
            rc = 1
            detail = str(exc)
        last_rc, last_detail, last_route, last_target = rc, detail, route, target
        if rc == 0:
            rec = {
                "status": "sent",
                "owner": waiter.get("owner"),
                "key": platform_key,
                "bot": bot,
                "route": route,
                "target": target,
                "detail": detail[:240],
            }
            append_history(lock_dir, {"event": "handoff_sent", "ts": iso_str(utc_now()), **rec})
            return rec

    fail_rec = {
        "status": "failed",
        "owner": waiter.get("owner"),
        "key": platform_key,
        "bot": bot,
        "route": last_route,
        "target": last_target,
        "rc": last_rc,
        "detail": last_detail[:240],
    }
    append_history(lock_dir, {"event": "handoff_failed", "ts": iso_str(utc_now()), **fail_rec})
    return fail_rec


def parse_targets(
    platform: str | None, device: str | None, targets: list[str] | None
) -> list[tuple[str, str | None, str]]:
    """Parse single (--platform [--device]) or multi (--target plat[:dev]) targets in canonical order."""
    parsed: list[tuple[str, str | None, str]] = []
    if targets:
        for raw in targets:
            spec = raw.strip()
            if not spec:
                continue
            if ":" in spec:
                p_raw, d_raw = spec.split(":", 1)
                d_val = d_raw.strip() or None
            else:
                p_raw, d_val = spec, None
            key = normalize_key(p_raw, d_val)
            parsed.append((p_raw.strip().lower(), d_val, key))
    if platform:
        key = normalize_key(platform, device)
        parsed.append((platform.strip().lower(), device, key))
    if not parsed:
        raise ValueError("must specify --platform or at least one --target")
    dedup: dict[str, tuple[str, str | None, str]] = {}
    for item in parsed:
        dedup[item[2]] = item
    result = sorted(dedup.values(), key=lambda x: (platform_of_key(x[2]), x[2]))
    by_plat: dict[str, list[str]] = {}
    for _, _, k in result:
        by_plat.setdefault(platform_of_key(k), []).append(k)
    for plat, keys in by_plat.items():
        if len(keys) > 1 and any(is_wildcard_key(k) for k in keys):
            raise ValueError(f"conflicting targets on platform {plat}: {', '.join(keys)}")
    return result


def platform_of_key(key: str) -> str:
    return key.split("--", 1)[0]


def is_wildcard_key(key: str) -> bool:
    return "--" not in key


def list_platform_keys(lock_dir: Path, platform: str) -> set[str]:
    p = normalize_key(platform, None)
    found: set[str] = set()
    for suffix in (".lock.json", ".queue.json"):
        exact = lock_dir / f"{p}{suffix}"
        if exact.exists():
            found.add(p)
        for path in lock_dir.glob(f"{p}--*{suffix}"):
            found.add(path.name[: -len(suffix)])
    return found


def find_conflicting_locks(lock_dir: Path, key: str) -> list[dict[str, Any]]:
    """Return active/existing locks on the same platform that mutually exclude `key`.

    - Wildcard `<platform>` conflicts with any `<platform>--<id>`.
    - Specific `<platform>--<id>` conflicts with wildcard `<platform>`.
    - Two distinct specific devices `<platform>--a` and `<platform>--b` do NOT conflict.
    """
    plat = platform_of_key(key)
    candidates: list[Path] = []
    if is_wildcard_key(key):
        candidates.extend(sorted(lock_dir.glob(f"{plat}--*.lock.json")))
    else:
        wild = lock_path(lock_dir, plat)
        if wild.exists():
            candidates.append(wild)
    conflicts: list[dict[str, Any]] = []
    for cp in candidates:
        ckey = cp.name[: -len(".lock.json")]
        try:
            data = read_json(cp)
        except (FileNotFoundError, ValueError):
            continue
        data["key"] = ckey
        data["expired"] = is_expired(data)
        conflicts.append(data)
    return conflicts


class PlatformGuard:
    """Short-lived per-platform spinlock serializing cross-key acquire/release checks."""

    def __init__(self, lock_dir: Path, platform: str, timeout_s: float = 5.0) -> None:
        self.guard_path = lock_dir / f".{platform}.platform.guard"
        self.timeout_s = timeout_s
        self.fd: int | None = None

    def __enter__(self) -> "PlatformGuard":
        deadline = time.monotonic() + self.timeout_s
        while True:
            try:
                self.fd = os.open(
                    str(self.guard_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
                )
                os.write(self.fd, f"{os.getpid()}\n".encode("utf-8"))
                return self
            except FileExistsError:
                try:
                    age = time.time() - self.guard_path.stat().st_mtime
                    if age > 30:
                        self.guard_path.unlink(missing_ok=True)
                        continue
                except FileNotFoundError:
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for platform guard {self.guard_path}")
                time.sleep(0.05)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        self.guard_path.unlink(missing_ok=True)


def get_lock_dir(cli_dir: str | None) -> Path:
    raw = cli_dir or os.environ.get("DEVICE_LOCK_DIR") or os.environ.get("MOBILE_QA_LOCK_DIR")
    path = Path(raw).expanduser() if raw else DEFAULT_LOCK_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def lock_path(lock_dir: Path, key: str) -> Path:
    return lock_dir / f"{key}.lock.json"


def queue_path(lock_dir: Path, key: str) -> Path:
    return lock_dir / f"{key}.queue.json"


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def append_history(lock_dir: Path, event: dict[str, Any]) -> None:
    hist = lock_dir / "history.jsonl"
    with hist.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")


class QueueGuard:
    """Short-lived spinlock for queue JSON updates."""

    def __init__(self, lock_dir: Path, key: str, timeout_s: float = 5.0) -> None:
        self.guard_path = lock_dir / f".{key}.queue.guard"
        self.timeout_s = timeout_s
        self.fd: int | None = None

    def __enter__(self) -> "QueueGuard":
        deadline = time.monotonic() + self.timeout_s
        while True:
            try:
                self.fd = os.open(
                    str(self.guard_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
                )
                os.write(self.fd, f"{os.getpid()}\n".encode("utf-8"))
                return self
            except FileExistsError:
                try:
                    age = time.time() - self.guard_path.stat().st_mtime
                    if age > 30:
                        self.guard_path.unlink(missing_ok=True)
                        continue
                except FileNotFoundError:
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for queue guard {self.guard_path}")
                time.sleep(0.05)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        self.guard_path.unlink(missing_ok=True)


def load_queue(lock_dir: Path, key: str) -> list[dict[str, Any]]:
    qp = queue_path(lock_dir, key)
    if not qp.exists():
        return []
    data = read_json(qp)
    return data if isinstance(data, list) else []


def sort_queue(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        items,
        key=lambda x: (
            PRIORITY_ORDER.get(str(x.get("priority", "normal")).lower(), 2),
            str(x.get("enqueued_at", "")),
        ),
    )


def save_queue(lock_dir: Path, key: str, items: list[dict[str, Any]]) -> None:
    qp = queue_path(lock_dir, key)
    if not items:
        qp.unlink(missing_ok=True)
    else:
        atomic_write_json(qp, sort_queue(items))


def remove_from_queue(lock_dir: Path, key: str, owner: str) -> bool:
    with QueueGuard(lock_dir, key):
        items = load_queue(lock_dir, key)
        kept = [x for x in items if x.get("owner") != owner]
        if len(kept) != len(items):
            save_queue(lock_dir, key, kept)
            return True
        return False


def clamp_reserve_seconds(raw: int | None) -> int:
    if raw is None:
        return DEFAULT_RESERVE_SECONDS
    return max(0, min(int(raw), MAX_RESERVE_SECONDS))


def reserve_next_waiter(
    lock_dir: Path,
    waiter: dict[str, Any],
    *,
    reserve_seconds: int,
    now_dt: datetime,
) -> str | None:
    """Stamp a short-lived anti-line-cutting reservation onto a queued head waiter."""
    if reserve_seconds <= 0:
        return None
    wkey = str(waiter.get("key") or "")
    wowner = str(waiter.get("owner") or "")
    if not wkey or not wowner:
        return None
    reserved_until = iso_str(now_dt + timedelta(seconds=reserve_seconds))
    with QueueGuard(lock_dir, wkey):
        items = load_queue(lock_dir, wkey)
        changed = False
        for entry in items:
            if entry.get("owner") == wowner:
                entry["reserved_until"] = reserved_until
                changed = True
                break
        if changed:
            save_queue(lock_dir, wkey, items)
            return reserved_until
    return None


def find_active_reservation(
    lock_dir: Path,
    key: str,
    caller_owner: str,
    now_dt: datetime,
) -> dict[str, Any] | None:
    """Return the highest-priority unexpired reservation held by a different owner on conflicting queues."""
    plat = platform_of_key(key)
    candidate_keys: list[str] = [key]
    if is_wildcard_key(key):
        for qp in sorted(lock_dir.glob(f"{plat}--*.queue.json")):
            candidate_keys.append(qp.name[: -len(".queue.json")])
    else:
        wild_q = queue_path(lock_dir, plat)
        if wild_q.exists():
            candidate_keys.append(plat)

    active: list[dict[str, Any]] = []
    seen: set[str] = set()
    for ck in candidate_keys:
        if ck in seen:
            continue
        seen.add(ck)
        for entry in load_queue(lock_dir, ck):
            if entry.get("owner") == caller_owner:
                continue
            res_raw = entry.get("reserved_until")
            if not isinstance(res_raw, str) or not res_raw:
                continue
            try:
                res_dt = parse_iso(res_raw).astimezone(timezone.utc)
            except Exception:
                continue
            if res_dt > now_dt:
                rec = dict(entry)
                rec["key"] = ck
                active.append(rec)
    if not active:
        return None
    return sort_queue(active)[0]


def is_expired(lock_data: dict[str, Any]) -> bool:
    exp = lock_data.get("expires_at")
    if not exp:
        return False
    try:
        return utc_now() > parse_iso(exp).astimezone(timezone.utc)
    except Exception:
        return False


def emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    status = payload.get("status", "")
    msg = payload.get("message")
    if msg:
        print(msg)
    if "lock" in payload and payload["lock"]:
        lk = payload["lock"]
        exp_flag = " [EXPIRED]" if lk.get("expired") else ""
        print(
            f"  lock[{lk.get('key')}]: owner={lk.get('owner')} item={lk.get('item')} "
            f"chat={lk.get('chat')} dispatch={lk.get('dispatch')} "
            f"expires_at={lk.get('expires_at')}{exp_flag}"
        )
        if lk.get("purpose"):
            print(f"    purpose: {lk['purpose']}")
    if "locks" in payload:
        locks = payload["locks"]
        if not locks:
            print("No active device locks.")
        for lk in locks:
            exp_flag = " [EXPIRED]" if lk.get("expired") else ""
            print(
                f"- {lk['key']}: owner={lk.get('owner')} item={lk.get('item')} "
                f"chat={lk.get('chat')} dispatch={lk.get('dispatch')} "
                f"expires_at={lk.get('expires_at')}{exp_flag}"
            )
            if lk.get("purpose"):
                print(f"    purpose: {lk['purpose']}")
    if "queues" in payload:
        queues = payload["queues"]
        if queues:
            print("Wait queues:")
            for k, entries in queues.items():
                print(f"  [{k}]:")
                for idx, entry in enumerate(entries, 1):
                    print(
                        f"    {idx}. ({entry.get('priority', 'normal')}) owner={entry.get('owner')} "
                        f"item={entry.get('item')} chat={entry.get('chat')} purpose={entry.get('purpose', '')}"
                    )
    if "reserved_waiter" in payload and payload["reserved_waiter"]:
        rw = payload["reserved_waiter"]
        print(
            f"  reserved_waiter[{rw.get('key', '')}]: ({rw.get('priority', 'normal')}) owner={rw.get('owner')} "
            f"item={rw.get('item')} reserved_until={rw.get('reserved_until')} purpose={rw.get('purpose', '')}"
        )
    if "next_waiters" in payload and payload["next_waiters"]:
        for nw in payload["next_waiters"]:
            print(
                f"  next_waiter[{nw.get('key', '')}]: ({nw.get('priority', 'normal')}) owner={nw.get('owner')} "
                f"item={nw.get('item')} chat={nw.get('chat')} purpose={nw.get('purpose', '')}"
            )
    elif "next_waiter" in payload and payload["next_waiter"]:
        nw = payload["next_waiter"]
        print(
            f"  next_waiter: ({nw.get('priority', 'normal')}) owner={nw.get('owner')} "
            f"item={nw.get('item')} chat={nw.get('chat')} purpose={nw.get('purpose', '')}"
        )
    if "handoffs" in payload and payload["handoffs"]:
        for hf in payload["handoffs"]:
            print(
                f"  handoff[{hf.get('key', '')}]: status={hf.get('status')} "
                f"owner={hf.get('owner')} route={hf.get('route')}={hf.get('target')}"
            )
    if not msg and status and "locks" not in payload:
        print(status)


def cmd_status(args: argparse.Namespace) -> int:
    lock_dir = get_lock_dir(args.lock_dir)
    keys: set[str] = set()
    if args.platform:
        if args.device and args.device.strip() and args.device.strip().lower() != "default":
            keys.add(normalize_key(args.platform, args.device))
        else:
            keys.add(normalize_key(args.platform, None))
            keys.update(list_platform_keys(lock_dir, args.platform))
    else:
        for p in sorted(lock_dir.glob("*.lock.json")):
            keys.add(p.name[: -len(".lock.json")])
        for p in sorted(lock_dir.glob("*.queue.json")):
            keys.add(p.name[: -len(".queue.json")])

    locks: list[dict[str, Any]] = []
    queues: dict[str, list[dict[str, Any]]] = {}
    for k in sorted(keys):
        lp = lock_path(lock_dir, k)
        if lp.exists():
            data = read_json(lp)
            data["key"] = k
            data["expired"] = is_expired(data)
            locks.append(data)
        q = sort_queue(load_queue(lock_dir, k))
        if q:
            queues[k] = q

    emit({"status": "ok", "lock_dir": str(lock_dir), "locks": locks, "queues": queues}, args.json)
    return 0


def cmd_acquire(args: argparse.Namespace) -> int:
    lock_dir = get_lock_dir(args.lock_dir)
    validate_ttl(args.ttl, getattr(args, "allow_long_ttl", False))
    targets = parse_targets(args.platform, args.device, getattr(args, "target", None))
    validate_single_device_targets(targets, allow_device_key=bool(getattr(args, "allow_device_key", False)))
    checked_artifacts = validate_artifacts(
        getattr(args, "artifact", None), allow_unsigned=bool(getattr(args, "allow_unsigned", False))
    )
    is_multi = len(targets) > 1 or bool(getattr(args, "target", None))
    now = utc_now()
    expires = now + timedelta(minutes=args.ttl)

    platforms = sorted({platform_of_key(k) for _, _, k in targets})
    with contextlib.ExitStack() as stack:
        for plat in platforms:
            stack.enter_context(PlatformGuard(lock_dir, plat))

        # Phase 1: Validate every target before mutating any lock (atomic all-or-nothing)
        plan: list[dict[str, Any]] = []
        for plat_raw, dev_raw, key in targets:
            lp = lock_path(lock_dir, key)
            record = {
                "key": key,
                "platform": plat_raw,
                "device": dev_raw or "default",
                "owner": args.owner,
                "item": args.item,
                "chat": normalize_chat_id(args.chat),
                "dispatch": args.dispatch,
                "purpose": args.purpose,
                "saved_state": args.saved_state,
                "acquired_at": iso_str(now),
                "expires_at": iso_str(expires),
                "ttl_minutes": args.ttl,
            }
            if getattr(args, "pid", None) is not None:
                record["pid"] = args.pid
            if checked_artifacts:
                record["artifacts"] = checked_artifacts
            conflicts = find_conflicting_locks(lock_dir, key)
            reclaim_conflicts: list[dict[str, Any]] = []
            if conflicts:
                active_conflicts = [c for c in conflicts if not c.get("expired")]
                if active_conflicts or not args.reclaim_expired:
                    primary = active_conflicts[0] if active_conflicts else conflicts[0]
                    exp_hint = (
                        " (expired; verify live worker before --reclaim-expired)"
                        if primary.get("expired")
                        else ""
                    )
                    reason = (
                        f"Device lock {key} conflicts with active/existing platform lock "
                        f"{primary['key']} held by {primary.get('owner')}{exp_hint}"
                    )
                    emit(
                        {
                            "status": "busy",
                            "message": reason,
                            "busy_target": key,
                            "lock": primary,
                            "conflicting_locks": conflicts,
                        },
                        args.json,
                    )
                    return 2
                reclaim_conflicts = conflicts

            if not lp.exists():
                if not getattr(args, "bypass_reservation", False):
                    resv = find_active_reservation(lock_dir, key, args.owner, now)
                    if resv is not None:
                        reason = (
                            f"Device lock {key} is reserved for queued waiter {resv.get('owner')} "
                            f"until {resv.get('reserved_until')} (run enqueue to wait your turn; "
                            "pass --bypass-reservation only if waiter is confirmed abandoned)"
                        )
                        emit(
                            {
                                "status": "reserved_for_waiter",
                                "message": reason,
                                "busy_target": key,
                                "reserved_waiter": resv,
                            },
                            args.json,
                        )
                        return 2
                plan.append({"action": "create", "key": key, "lp": lp, "record": record, "reclaim_conflicts": reclaim_conflicts})
                continue

            current = read_json(lp)
            current["key"] = key
            expired = is_expired(current)
            current["expired"] = expired

            if current.get("owner") == args.owner and args.renew:
                plan.append({"action": "renew", "key": key, "lp": lp, "record": record, "current": current, "reclaim_conflicts": reclaim_conflicts})
                continue

            if expired and args.reclaim_expired:
                plan.append({"action": "reclaim", "key": key, "lp": lp, "record": record, "current": current, "reclaim_conflicts": reclaim_conflicts})
                continue

            reason = (
                f"Device lock {key} is held by {current.get('owner')} (expired; verify live worker before --reclaim-expired)"
                if expired
                else f"Device lock {key} is busy (held by {current.get('owner')})"
            )
            emit({"status": "busy", "message": reason, "busy_target": key, "lock": current}, args.json)
            return 2

        # Phase 2: Commit all targets under held platform guards (rollback created files on unexpected I/O error)
        created_paths: list[Path] = []
        result_locks: list[dict[str, Any]] = []
        previous_locks: list[dict[str, Any]] = []
        all_renewed = True
        try:
            for step in plan:
                key = step["key"]
                lp = step["lp"]
                record = step["record"]
                for c in step["reclaim_conflicts"]:
                    lock_path(lock_dir, c["key"]).unlink(missing_ok=True)
                    append_history(
                        lock_dir,
                        {
                            "event": "reclaim_expired",
                            "ts": iso_str(now),
                            "reclaimed_key": c["key"],
                            "previous_owner": c.get("owner"),
                            **record,
                        },
                    )
                if step["action"] == "create":
                    all_renewed = False
                    fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        json.dump(record, fh, ensure_ascii=False, indent=2)
                        fh.write("\n")
                    created_paths.append(lp)
                    remove_from_queue(lock_dir, key, args.owner)
                    append_history(lock_dir, {"event": "acquire", "ts": iso_str(now), **record})
                    result_locks.append(record)
                elif step["action"] == "renew":
                    current = step["current"]
                    merged = {**current, **{k: v for k, v in record.items() if v is not None and v != ""}}
                    merged["acquired_at"] = current.get("acquired_at", record["acquired_at"])
                    merged["renewed_at"] = iso_str(now)
                    merged["expires_at"] = iso_str(expires)
                    merged["ttl_minutes"] = args.ttl
                    merged.pop("expired", None)
                    atomic_write_json(lp, merged)
                    append_history(lock_dir, {"event": "renew", "ts": iso_str(now), **merged})
                    result_locks.append(merged)
                elif step["action"] == "reclaim":
                    all_renewed = False
                    current = step["current"]
                    lp.unlink(missing_ok=True)
                    fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        json.dump(record, fh, ensure_ascii=False, indent=2)
                        fh.write("\n")
                    created_paths.append(lp)
                    remove_from_queue(lock_dir, key, args.owner)
                    append_history(
                        lock_dir,
                        {
                            "event": "reclaim_expired",
                            "ts": iso_str(now),
                            "previous_owner": current.get("owner"),
                            **record,
                        },
                    )
                    result_locks.append(record)
                    previous_locks.append(current)
        except Exception:
            for cp in created_paths:
                cp.unlink(missing_ok=True)
            raise

    status_word = "renewed" if all_renewed else "acquired"
    keys_str = ", ".join(lk["key"] for lk in result_locks)
    platform_warnings = [w for w in (check_platform_warning(p) for p, _, _ in targets) if w]
    payload: dict[str, Any] = {
        "status": status_word,
        "message": f"{status_word.capitalize()} device lock{'s' if len(result_locks) > 1 else ''}: {keys_str}",
    }
    if platform_warnings:
        payload["platform_warnings"] = platform_warnings
        payload["message"] += f" [WARNING: {'; '.join(platform_warnings)}]"
    if is_multi:
        payload["locks"] = result_locks
        if len(result_locks) == 1:
            payload["lock"] = result_locks[0]
    else:
        payload["lock"] = result_locks[0]
    if previous_locks:
        payload["previous_lock"] = previous_locks[0]
    emit(payload, args.json)
    return 0


def cmd_renew(args: argparse.Namespace) -> int:
    lock_dir = get_lock_dir(args.lock_dir)
    validate_ttl(args.ttl, getattr(args, "allow_long_ttl", False))
    targets = parse_targets(args.platform, args.device, getattr(args, "target", None))
    is_multi = len(targets) > 1 or bool(getattr(args, "target", None))
    now = utc_now()
    expires = now + timedelta(minutes=args.ttl)

    platforms = sorted({platform_of_key(k) for _, _, k in targets})
    with contextlib.ExitStack() as stack:
        for plat in platforms:
            stack.enter_context(PlatformGuard(lock_dir, plat))

        held: list[tuple[Path, dict[str, Any], dict[str, Any]]] = []
        for plat_raw, dev_raw, key in targets:
            lp = lock_path(lock_dir, key)
            if not lp.exists():
                owner_specific = (
                    find_owner_specific_locks(lock_dir, key, args.owner)
                    if is_wildcard_key(key)
                    else []
                )
                hint_keys = [k for k, _, _ in owner_specific]
                msg = f"Cannot renew {key}: device lock is not held."
                if hint_keys:
                    msg += f" (owner {args.owner} holds specific lock(s): {', '.join(hint_keys)}; pass --device explicitly)"
                out: dict[str, Any] = {
                    "status": "not_locked",
                    "message": msg,
                    "busy_target": key,
                }
                if hint_keys:
                    out["held_by_owner_on_platform"] = hint_keys
                emit(out, args.json)
                return 2
            current = read_json(lp)
            current["key"] = key
            if current.get("owner") != args.owner:
                emit(
                    {
                        "status": "owner_mismatch",
                        "message": f"Cannot renew {key}: held by {current.get('owner')}, not {args.owner}.",
                        "busy_target": key,
                        "lock": current,
                    },
                    args.json,
                )
                return 2
            updates = {
                "item": args.item,
                "chat": normalize_chat_id(args.chat),
                "dispatch": args.dispatch,
                "purpose": args.purpose,
                "saved_state": args.saved_state,
            }
            merged = {**current, **{k: v for k, v in updates.items() if v is not None and v != ""}}
            merged["renewed_at"] = iso_str(now)
            merged["expires_at"] = iso_str(expires)
            merged["ttl_minutes"] = args.ttl
            merged.pop("expired", None)
            held.append((lp, current, merged))

        result_locks: list[dict[str, Any]] = []
        for lp, _, merged in held:
            atomic_write_json(lp, merged)
            append_history(lock_dir, {"event": "renew", "ts": iso_str(now), **merged})
            result_locks.append(merged)

    keys_str = ", ".join(lk["key"] for lk in result_locks)
    payload: dict[str, Any] = {
        "status": "renewed",
        "message": f"Renewed device lock{'s' if len(result_locks) > 1 else ''}: {keys_str}",
    }
    if is_multi:
        payload["locks"] = result_locks
        if len(result_locks) == 1:
            payload["lock"] = result_locks[0]
    else:
        payload["lock"] = result_locks[0]
    emit(payload, args.json)
    return 0


def cmd_enqueue(args: argparse.Namespace) -> int:
    lock_dir = get_lock_dir(args.lock_dir)
    targets = parse_targets(args.platform, args.device, None)
    validate_single_device_targets(targets, allow_device_key=bool(getattr(args, "allow_device_key", False)))
    key = normalize_key(args.platform, args.device)
    now = iso_str(utc_now())
    entry = {
        "owner": args.owner,
        "item": args.item,
        "chat": normalize_chat_id(args.chat),
        "priority": args.priority,
        "purpose": args.purpose,
        "enqueued_at": now,
    }
    with QueueGuard(lock_dir, key):
        items = load_queue(lock_dir, key)
        existing = next((x for x in items if x.get("owner") == args.owner), None)
        if existing:
            entry["enqueued_at"] = existing.get("enqueued_at", now)
        items = [x for x in items if x.get("owner") != args.owner]
        items.append(entry)
        ordered = sort_queue(items)
        save_queue(lock_dir, key, ordered)
    pos = next((i + 1 for i, x in enumerate(ordered) if x.get("owner") == args.owner), len(ordered))
    append_history(lock_dir, {"event": "enqueue", "ts": now, "key": key, **entry})
    pw = check_platform_warning(args.platform)
    msg = f"Enqueued {args.owner} on {key} (position #{pos}, priority={args.priority})"
    if pw:
        msg += f" [WARNING: {pw}]"
    enq_payload: dict[str, Any] = {
        "status": "enqueued",
        "message": msg,
        "position": pos,
        "entry": entry,
        "queues": {key: ordered},
    }
    if pw:
        enq_payload["platform_warnings"] = [pw]
    emit(enq_payload, args.json)
    return 0


def cmd_dequeue(args: argparse.Namespace) -> int:
    lock_dir = get_lock_dir(args.lock_dir)
    key = normalize_key(args.platform, args.device)
    removed = remove_from_queue(lock_dir, key, args.owner)
    emit(
        {
            "status": "dequeued" if removed else "not_found",
            "message": f"Removed {args.owner} from {key} queue"
            if removed
            else f"{args.owner} was not in {key} queue",
        },
        args.json,
    )
    return 0


def _find_next_waiter_after_release(lock_dir: Path, released_key: str) -> dict[str, Any] | None:
    """Pick the highest-priority waiter across released_key and compatible wildcard/device queues."""
    plat = platform_of_key(released_key)
    candidate_keys: list[str] = [released_key]
    if is_wildcard_key(released_key):
        for qp in sorted(lock_dir.glob(f"{plat}--*.queue.json")):
            ckey = qp.name[: -len(".queue.json")]
            if not lock_path(lock_dir, ckey).exists():
                candidate_keys.append(ckey)
    else:
        # Wildcard queue can only wake if no other specific device locks remain active on this platform.
        other_active = any(
            not is_expired(read_json(p))
            for p in lock_dir.glob(f"{plat}--*.lock.json")
            if p.exists()
        )
        if not other_active and not lock_path(lock_dir, plat).exists():
            candidate_keys.append(plat)

    candidates: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for ck in candidate_keys:
        if ck in seen_keys:
            continue
        seen_keys.add(ck)
        for entry in load_queue(lock_dir, ck):
            item = dict(entry)
            item["key"] = ck
            candidates.append(item)
    ordered = sort_queue(candidates)
    return ordered[0] if ordered else None


def cmd_release(args: argparse.Namespace) -> int:
    lock_dir = get_lock_dir(args.lock_dir)
    targets = parse_targets(args.platform, args.device, getattr(args, "target", None))
    is_multi = len(targets) > 1 or bool(getattr(args, "target", None))
    platforms = sorted({platform_of_key(k) for _, _, k in targets})

    released: list[dict[str, Any]] = []
    not_locked: list[str] = []
    next_waiters: list[dict[str, Any]] = []

    with contextlib.ExitStack() as stack:
        for plat in platforms:
            stack.enter_context(PlatformGuard(lock_dir, plat))

        # Validate ownership across all held targets before releasing any
        to_release: list[tuple[str, Path, dict[str, Any], bool]] = []
        resolved_notes: list[str] = []
        effective_keys: list[str] = []
        for _, _, key in targets:
            lp = lock_path(lock_dir, key)
            if not lp.exists():
                # Leak guard: if caller released wildcard `<platform>` without `--device` while holding
                # a specific `<platform>--<device>` lock, auto-resolve sole lock or refuse ambiguous leaks.
                if is_wildcard_key(key) and not args.force:
                    owner_specific = find_owner_specific_locks(lock_dir, key, args.owner)
                    if len(owner_specific) == 1:
                        skey, slp, sdata = owner_specific[0]
                        to_release.append((skey, slp, sdata, True))
                        effective_keys.append(skey)
                        resolved_notes.append(f"{key}->{skey}")
                        continue
                    if len(owner_specific) > 1:
                        held_keys = [k for k, _, _ in owner_specific]
                        emit(
                            {
                                "status": "ambiguous_device_locks",
                                "message": (
                                    f"Cannot release wildcard {key}: owner {args.owner} holds multiple "
                                    f"device locks ({', '.join(held_keys)}); specify --device explicitly to avoid lock leaks."
                                ),
                                "held_by_owner_on_platform": held_keys,
                            },
                            args.json,
                        )
                        return 2
                not_locked.append(key)
                effective_keys.append(key)
                continue
            current = read_json(lp)
            if current.get("owner") != args.owner and not args.force:
                emit(
                    {
                        "status": "owner_mismatch",
                        "message": f"Cannot release {key}: held by {current.get('owner')}, not {args.owner} (use --force to override)",
                        "lock": current,
                    },
                    args.json,
                )
                return 3
            to_release.append((key, lp, current, False))
            effective_keys.append(key)

        now_dt = utc_now()
        now = iso_str(now_dt)
        overdue_releases: list[dict[str, Any]] = []
        for key, lp, current, resolved_from_wildcard in to_release:
            held_seconds: int | None = None
            acq_raw = current.get("acquired_at")
            if isinstance(acq_raw, str) and acq_raw:
                try:
                    held_seconds = max(0, int(round((now_dt - parse_iso(acq_raw).astimezone(timezone.utc)).total_seconds())))
                except Exception:
                    held_seconds = None
            expired_at_release = False
            overdue_seconds = 0
            exp_raw = current.get("expires_at")
            if isinstance(exp_raw, str) and exp_raw:
                try:
                    exp_dt = parse_iso(exp_raw).astimezone(timezone.utc)
                    if now_dt > exp_dt:
                        expired_at_release = True
                        overdue_seconds = max(1, int(round((now_dt - exp_dt).total_seconds())))
                        overdue_releases.append({"key": key, "overdue_seconds": overdue_seconds})
                except Exception:
                    pass
            lp.unlink(missing_ok=True)
            append_history(
                lock_dir,
                {
                    "event": "release",
                    "ts": now,
                    "key": key,
                    "owner": current.get("owner"),
                    "released_by": args.owner,
                    "forced": bool(args.force),
                    "restored_note": args.restored_note,
                    **({"held_seconds": held_seconds} if held_seconds is not None else {}),
                    "expired_at_release": expired_at_release,
                    **({"overdue_seconds": overdue_seconds} if overdue_seconds > 0 else {}),
                    **({"resolved_from_wildcard": True} if resolved_from_wildcard else {}),
                },
            )
            released.append(current)

        seen_waiters: set[tuple[str, str]] = set()
        for key in effective_keys:
            nw = _find_next_waiter_after_release(lock_dir, key)
            if nw:
                sig = (str(nw.get("key", key)), str(nw.get("owner", "")))
                if sig not in seen_waiters:
                    seen_waiters.add(sig)
                    next_waiters.append(nw)

        reserve_seconds = clamp_reserve_seconds(getattr(args, "reserve_seconds", DEFAULT_RESERVE_SECONDS))
        if released and next_waiters and reserve_seconds > 0:
            for waiter in next_waiters:
                res_until = reserve_next_waiter(
                    lock_dir,
                    waiter,
                    reserve_seconds=reserve_seconds,
                    now_dt=now_dt,
                )
                if res_until:
                    waiter["reserved_until"] = res_until

    ordered_waiters = sort_queue(next_waiters)
    top_waiter = ordered_waiters[0] if ordered_waiters else None

    if not released:
        keys_str = ", ".join(not_locked)
        emit(
            {
                "status": "not_locked",
                "message": f"Device lock{'s' if len(not_locked) > 1 else ''} {keys_str} {'are' if len(not_locked) > 1 else 'is'} not held.",
                "next_waiter": top_waiter,
                **({"next_waiters": ordered_waiters} if is_multi else {}),
            },
            args.json,
        )
        return 0

    rel_keys = ", ".join(str(r.get("key", "")) for r in released)
    payload: dict[str, Any] = {
        "status": "released",
        "message": f"Released device lock{'s' if len(released) > 1 else ''}: {rel_keys}",
        "released_lock": released[0],
        "next_waiter": top_waiter,
    }
    if is_multi:
        payload["released_locks"] = released
        payload["not_locked"] = not_locked
        payload["next_waiters"] = ordered_waiters
    if not (args.restored_note or "").strip():
        payload["restored_note_omitted_warning"] = True
        payload["message"] += " [WARNING: --restored-note was omitted; confirm device state/app restoration explicitly]"
    if resolved_notes:
        payload["resolved_from_wildcard"] = resolved_notes
        payload["message"] += f" [NOTE: auto-resolved omitted --device ({', '.join(resolved_notes)}); pass --device explicitly]"
    if overdue_releases:
        payload["overdue_releases"] = overdue_releases
        overdue_str = ", ".join(f"{o['key']}(+{o['overdue_seconds']}s)" for o in overdue_releases)
        payload["message"] += f" [WARNING: released after TTL expiry: {overdue_str}; consider --ttl 25 or earlier renew]"
    handoff_bot = getattr(args, "handoff_bot", None)
    if handoff_bot and ordered_waiters:
        handoff_results = [
            dispatch_waiter_handoff(
                lock_dir,
                waiter,
                bot=handoff_bot,
                released_owner=args.owner,
                dry_run=bool(getattr(args, "handoff_dry_run", False)),
            )
            for waiter in ordered_waiters
        ]
        payload["handoffs"] = handoff_results
        failed_hfs = [h for h in handoff_results if h.get("status") == "failed"]
        if failed_hfs:
            payload["message"] += f" [WARNING: {len(failed_hfs)} waiter handoff(s) failed; wake manually]"
    elif ordered_waiters:
        waiter_owners = ", ".join(str(w.get("owner") or "") for w in ordered_waiters)
        res_secs = clamp_reserve_seconds(getattr(args, "reserve_seconds", DEFAULT_RESERVE_SECONDS))
        res_note = f" (reserved {res_secs}s against line-cutting)" if res_secs > 0 else ""
        payload["handoff_omitted_warning"] = True
        payload["message"] += (
            f" [WARNING: queued waiter(s) {waiter_owners}{res_note} but --handoff-bot was omitted; "
            "pass --handoff-bot '<bot>' on release or wake manually]"
        )
    emit(payload, args.json)
    return 0



def _expired_lock_keys(lock_dir: Path, platform: str | None, device: str | None, targets: list[str] | None) -> list[str]:
    """Return expired lock keys selected by CLI, in deterministic order."""
    if targets:
        parsed = parse_targets(None, None, targets)
        return [key for _, _, key in parsed]
    if platform:
        if device and device.strip() and device.strip().lower() != "default":
            return [normalize_key(platform, device)]
        keys = [normalize_key(platform, None)]
        keys.extend(list_platform_keys(lock_dir, platform))
        return sorted(set(keys))
    return sorted(p.name[: -len(".lock.json")] for p in lock_dir.glob("*.lock.json"))


def _dispatch_is_active(dispatch_id: str) -> tuple[bool, bool]:
    """Return (active, known) for a worker dispatch.

    An unavailable or malformed Orca response is treated as unknown. The expiry
    reaper must defer in that case rather than risk removing a lock still used by
    a worker whose renew call was missed.
    """
    orca_bin = os.environ.get("ORCA_CLI_COMMAND") or "orca"
    try:
        proc = subprocess.run(
            [orca_bin, "bot", "work", "list", "--json"],
            text=True,
            capture_output=True,
            check=False,
            timeout=20,
        )
        if proc.returncode != 0:
            return False, False
        raw = json.loads(proc.stdout)
        result = raw.get("result") if isinstance(raw, dict) else None
        items = result.get("items") if isinstance(result, dict) else None
        if not isinstance(items, list):
            return False, False
        for item in items:
            if not isinstance(item, dict) or str(item.get("dispatchId") or "") != dispatch_id:
                continue
            state = str(item.get("state") or "").strip().lower()
            return state in {"working", "running", "in_progress", "in-progress"}, True
        return False, True
    except Exception:
        return False, False


def cmd_reap_expired(args: argparse.Namespace) -> int:
    """Reclaim TTL-expired locks and wake the next queued waiter.

    This is intentionally separate from ``status`` so read-only status checks never
    mutate a lock. A reaper invocation is safe to run repeatedly. It removes only
    locks whose expires_at is in the past, records the expiry, then routes the
    next waiter by item (with chat fallback) when --handoff-bot is supplied.
    """
    lock_dir = get_lock_dir(args.lock_dir)
    selected = _expired_lock_keys(lock_dir, args.platform, args.device, getattr(args, "target", None))
    platforms = sorted({platform_of_key(k) for k in selected})
    now_dt = utc_now()
    now = iso_str(now_dt)
    reclaimed: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    next_waiters: list[dict[str, Any]] = []
    seen_waiters: set[tuple[str, str]] = set()
    reserve_seconds = clamp_reserve_seconds(getattr(args, "reserve_seconds", DEFAULT_RESERVE_SECONDS))

    with contextlib.ExitStack() as stack:
        for plat in platforms:
            stack.enter_context(PlatformGuard(lock_dir, plat))
        for key in selected:
            lp = lock_path(lock_dir, key)
            if not lp.exists():
                continue
            try:
                current = read_json(lp)
            except (FileNotFoundError, ValueError):
                continue
            current["key"] = key
            if not is_expired(current):
                continue
            dispatch_id = str(current.get("dispatch") or "").strip()
            if dispatch_id:
                active, known = _dispatch_is_active(dispatch_id)
                if active or not known:
                    deferred.append({
                        "key": key,
                        "owner": current.get("owner"),
                        "dispatch": dispatch_id,
                        "reason": "active_dispatch" if active else "dispatch_status_unavailable",
                    })
                    if not getattr(args, "dry_run", False):
                        append_history(lock_dir, {
                            "event": "expire_deferred",
                            "ts": now,
                            "key": key,
                            "owner": current.get("owner"),
                            "dispatch": dispatch_id,
                            "reason": "active_dispatch" if active else "dispatch_status_unavailable",
                        })
                    continue
            if not getattr(args, "dry_run", False):
                lp.unlink(missing_ok=True)
                append_history(lock_dir, {
                    "event": "expire_reclaim",
                    "ts": now,
                    "key": key,
                    "previous_owner": current.get("owner"),
                    "expired_at": current.get("expires_at"),
                    "reclaimed_by": "device_lock.py reap-expired",
                })
            reclaimed.append(current)
            waiter = _find_next_waiter_after_release(lock_dir, key)
            if waiter:
                sig = (str(waiter.get("key", key)), str(waiter.get("owner", "")))
                if sig not in seen_waiters:
                    seen_waiters.add(sig)
                    if not getattr(args, "dry_run", False) and reserve_seconds > 0:
                        res_until = reserve_next_waiter(
                            lock_dir,
                            waiter,
                            reserve_seconds=reserve_seconds,
                            now_dt=now_dt,
                        )
                        if res_until:
                            waiter["reserved_until"] = res_until
                    next_waiters.append(waiter)

    ordered_waiters = sort_queue(next_waiters)
    payload: dict[str, Any] = {
        "status": "dry_run" if getattr(args, "dry_run", False) else "reaped",
        "message": (
            "No expired device locks found."
            if not reclaimed
            else f"Reclaimed expired device lock{'s' if len(reclaimed) != 1 else ''}: "
            + ", ".join(str(x.get("key")) for x in reclaimed)
        ),
        "reclaimed": reclaimed,
        "deferred": deferred,
        "next_waiters": ordered_waiters,
    }
    if len(ordered_waiters) == 1:
        payload["next_waiter"] = ordered_waiters[0]
    handoff_bot = getattr(args, "handoff_bot", None)
    if handoff_bot and ordered_waiters and not getattr(args, "dry_run", False):
        results = [
            dispatch_waiter_handoff(
                lock_dir, waiter, bot=handoff_bot,
                released_owner="expired lock",
                dry_run=bool(getattr(args, "handoff_dry_run", False)),
            )
            for waiter in ordered_waiters
        ]
        payload["handoffs"] = results
        if any(x.get("status") == "failed" for x in results):
            payload["message"] += " [WARNING: waiter handoff failed; wake manually]"
    emit(payload, args.json)
    return 0

def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--lock-dir", default=argparse.SUPPRESS, help="Override lock directory (default: ~/.local/state/requirement-delivery/device-locks)")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON")

    parser = argparse.ArgumentParser(description="Per-device lock and wait queue for parallel mobile QA.")
    parser.add_argument("--lock-dir", default=None, help="Override lock directory (default: ~/.local/state/requirement-delivery/device-locks)")
    parser.add_argument("--json", action="store_true", default=False, help="Output JSON")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", parents=[common], help="Show active locks and wait queues")
    p_status.add_argument("--platform", help="Filter by platform (android/ios/ohos/x4_pro/ble)")
    p_status.add_argument("--device", help="Optional device selector (default: default)")
    p_status.set_defaults(func=cmd_status)

    p_acq = sub.add_parser("acquire", parents=[common], help="Acquire one or more exclusive device locks atomically")
    p_acq.add_argument("--platform", help="Platform key: android, ios, ohos, x4_pro, ble")
    p_acq.add_argument("--device", help="Optional device id when multiple devices exist per platform")
    p_acq.add_argument("--target", action="append", help="Repeatable target spec <platform> or <platform>:<device> for atomic multi-device lock")
    p_acq.add_argument("--owner", required=True, help="Unique owner id, e.g. item:21")
    p_acq.add_argument("--item", help="Orca item number")
    p_acq.add_argument("--chat", help="Owning chat id")
    p_acq.add_argument("--dispatch", help="Worker dispatch id")
    p_acq.add_argument("--pid", type=int, default=None, help="Optional owning process PID recorded in lock metadata")
    p_acq.add_argument("--purpose", default="", help="Short description of physical-device test step")
    p_acq.add_argument("--saved-state", default="", help="Baseline device state to restore on release")
    p_acq.add_argument("--ttl", "--ttl-minutes", dest="ttl", type=int, default=15, help="Lease TTL in minutes (default: 15, max 120 unless --allow-long-ttl)")
    p_acq.add_argument("--allow-long-ttl", action="store_true", help="Allow --ttl above 120 minutes when genuinely needed")
    p_acq.add_argument("--allow-device-key", action="store_true", help="Allow --device on normally single-device platforms (ios/ohos/x4_pro/ble)")
    p_acq.add_argument("--artifact", action="append", help="Repeatable candidate package path (.apk/.ipa/.app/.hap/.bin) verified non-empty and signed before acquiring")
    p_acq.add_argument("--allow-unsigned", action="store_true", help="With --artifact, allow filenames containing 'unsigned'")
    p_acq.add_argument("--renew", action="store_true", help="Renew lock if already held by same owner")
    p_acq.add_argument("--reclaim-expired", action="store_true", help="Reclaim lock if TTL has expired")
    p_acq.add_argument("--bypass-reservation", action="store_true", help="Bypass active handoff reservation window (only if queued waiter is confirmed abandoned)")
    p_acq.set_defaults(func=cmd_acquire)

    p_ren = sub.add_parser("renew", parents=[common], help="Renew one or more existing device locks held by --owner")
    p_ren.add_argument("--platform", help="Platform key: android, ios, ohos, x4_pro, ble")
    p_ren.add_argument("--device", help="Optional device id when multiple devices exist per platform")
    p_ren.add_argument("--target", action="append", help="Repeatable target spec <platform> or <platform>:<device>")
    p_ren.add_argument("--owner", required=True, help="Unique owner id, e.g. item:21")
    p_ren.add_argument("--item", help="Orca item number")
    p_ren.add_argument("--chat", help="Owning chat id")
    p_ren.add_argument("--dispatch", help="Worker dispatch id")
    p_ren.add_argument("--purpose", help="Updated short description of physical-device test step")
    p_ren.add_argument("--saved-state", help="Updated baseline device state")
    p_ren.add_argument("--ttl", "--ttl-minutes", dest="ttl", type=int, default=15, help="Lease TTL in minutes (default: 15, max 120 unless --allow-long-ttl)")
    p_ren.add_argument("--allow-long-ttl", action="store_true", help="Allow --ttl above 120 minutes when genuinely needed")
    p_ren.set_defaults(func=cmd_renew)

    p_enq = sub.add_parser("enqueue", parents=[common], help="Add an owner to the device wait queue")
    p_enq.add_argument("--platform", required=True)
    p_enq.add_argument("--device")
    p_enq.add_argument("--owner", required=True)
    p_enq.add_argument("--item")
    p_enq.add_argument("--chat")
    p_enq.add_argument("--priority", choices=["p0", "short", "normal"], default="normal")
    p_enq.add_argument("--purpose", default="")
    p_enq.add_argument("--allow-device-key", action="store_true", help="Allow --device on normally single-device platforms (ios/ohos/x4_pro/ble)")
    p_enq.set_defaults(func=cmd_enqueue)

    p_deq = sub.add_parser("dequeue", parents=[common], help="Remove an owner from the device wait queue")
    p_deq.add_argument("--platform", required=True)
    p_deq.add_argument("--device")
    p_deq.add_argument("--owner", required=True)
    p_deq.set_defaults(func=cmd_dequeue)

    p_reap = sub.add_parser("reap-expired", parents=[common], help="Reclaim TTL-expired locks and wake the next waiters")
    p_reap.add_argument("--platform", help="Filter by platform")
    p_reap.add_argument("--device")
    p_reap.add_argument("--target", action="append", help="Repeatable target spec <platform> or <platform>:<device>")
    p_reap.add_argument("--handoff-bot", default=None, help="Wake next waiters via Orca handoff")
    p_reap.add_argument("--handoff-dry-run", action="store_true", help="Preview handoff commands without sending")
    p_reap.add_argument("--reserve-seconds", type=int, default=DEFAULT_RESERVE_SECONDS, help=f"Anti-line-cutting reservation window in seconds for woken next waiter (default: {DEFAULT_RESERVE_SECONDS}, 0 disables)")
    p_reap.add_argument("--dry-run", action="store_true", help="Report expired locks without changing files")
    p_reap.set_defaults(func=cmd_reap_expired)

    p_rel = sub.add_parser("release", parents=[common], help="Release one or more device locks and report next waiters")
    p_rel.add_argument("--platform", help="Platform key: android, ios, ohos, x4_pro, ble")
    p_rel.add_argument("--device")
    p_rel.add_argument("--target", action="append", help="Repeatable target spec <platform> or <platform>:<device>")
    p_rel.add_argument("--owner", required=True)
    p_rel.add_argument("--restored-note", default="", help="Confirmation that device settings/app were restored")
    p_rel.add_argument("--force", action="store_true", help="Force release even if owner differs")
    p_rel.add_argument("--handoff-bot", default=None, help="Automatically wake next_waiter(s) via Orca handoff to bot:<name> (prefers --item, falls back to --chat)")
    p_rel.add_argument("--handoff-dry-run", action="store_true", help="With --handoff-bot, release lock and preview handoff command(s) without sending")
    p_rel.add_argument("--reserve-seconds", type=int, default=DEFAULT_RESERVE_SECONDS, help=f"Anti-line-cutting reservation window in seconds for next waiter (default: {DEFAULT_RESERVE_SECONDS}, 0 disables)")
    p_rel.set_defaults(func=cmd_release)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except Exception as exc:
        if getattr(args, "json", False):
            print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
