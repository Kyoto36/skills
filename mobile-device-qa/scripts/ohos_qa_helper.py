#!/usr/bin/env python3
"""Safe HarmonyOS physical-device QA helper (`mobile-device-qa`).

Replaces brittle hardcoded `uitest uiInput click x y` coordinates with live `dumpLayout`
JSON lookup by text/id/description, safe Keychain/stdin text input, foreground window
inspection, and atomic screenshot capture with remote temp cleanup.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4

BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def _hdc(target: Optional[str], *args: str, timeout: float = 20.0) -> subprocess.CompletedProcess:
    cmd = ["hdc"]
    if target:
        cmd.extend(["-t", target])
    cmd.extend(args)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def resolve_target(explicit: Optional[str]) -> str:
    if explicit:
        return explicit.strip()
    res = subprocess.run(["hdc", "list", "targets"], capture_output=True, text=True, timeout=10)
    targets = [ln.strip() for ln in res.stdout.splitlines() if ln.strip() and "[Empty]" not in ln]
    if len(targets) == 1:
        return targets[0]
    if not targets:
        raise RuntimeError("No HarmonyOS devices found via `hdc list targets`.")
    raise RuntimeError(f"Multiple HarmonyOS devices connected ({', '.join(targets)}); pass --target explicitly.")


def parse_bounds(bounds: str) -> Optional[Tuple[int, int, int, int]]:
    m = BOUNDS_RE.fullmatch((bounds or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))


def flatten_layout(tree: Any) -> List[Dict[str, Any]]:
    nodes: List[Dict[str, Any]] = []

    def _walk(obj: Any) -> None:
        if not isinstance(obj, dict):
            return
        attrs = obj.get("attributes") if isinstance(obj.get("attributes"), dict) else {}
        b = parse_bounds(str(attrs.get("bounds") or ""))
        if b:
            cx, cy = (b[0] + b[2]) // 2, (b[1] + b[3]) // 2
            nodes.append({
                "id": str(attrs.get("id") or ""),
                "key": str(attrs.get("key") or ""),
                "text": str(attrs.get("text") or ""),
                "description": str(attrs.get("description") or ""),
                "type": str(attrs.get("type") or ""),
                "clickable": str(attrs.get("clickable") or "").lower() == "true",
                "focused": str(attrs.get("focused") or "").lower() == "true",
                "enabled": str(attrs.get("enabled") or "true").lower() == "true",
                "bounds": list(b),
                "center": [cx, cy],
            })
        for child in obj.get("children") or []:
            _walk(child)

    _walk(tree)
    return nodes


def dump_layout_nodes(target: str) -> List[Dict[str, Any]]:
    tag = uuid4().hex[:8]
    remote = f"/data/local/tmp/qa_layout_{tag}.json"
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / "layout.json"
        try:
            r1 = _hdc(target, "shell", f"uitest dumpLayout -p {remote}", timeout=20)
            if r1.returncode != 0:
                raise RuntimeError(f"uitest dumpLayout failed: {(r1.stderr or r1.stdout).strip()}")
            r2 = _hdc(target, "file", "recv", remote, str(local), timeout=20)
            if r2.returncode != 0 or not local.is_file():
                raise RuntimeError(f"hdc file recv failed: {(r2.stderr or r2.stdout).strip()}")
            data = json.loads(local.read_text(encoding="utf-8", errors="replace"))
            return flatten_layout(data)
        finally:
            _hdc(target, "shell", f"rm -f {remote}", timeout=10)


def filter_nodes(
    nodes: List[Dict[str, Any]],
    *,
    node_id: Optional[str] = None,
    text: Optional[str] = None,
    text_contains: Optional[str] = None,
    desc: Optional[str] = None,
    desc_contains: Optional[str] = None,
    ntype: Optional[str] = None,
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for n in nodes:
        if node_id and n["id"] != node_id and n["key"] != node_id:
            continue
        if text is not None and n["text"] != text:
            continue
        if text_contains is not None and text_contains not in n["text"]:
            continue
        if desc is not None and n["description"] != desc:
            continue
        if desc_contains is not None and desc_contains not in n["description"]:
            continue
        if ntype and ntype not in n["type"]:
            continue
        out.append(n)
    return out


def _read_secret(args: argparse.Namespace) -> Tuple[str, bool]:
    if getattr(args, "keychain_service", None):
        cmd = ["security", "find-generic-password", "-s", args.keychain_service, "-w"]
        if getattr(args, "keychain_account", None):
            cmd.extend(["-a", args.keychain_account])
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if res.returncode != 0:
            raise RuntimeError(f"Keychain lookup failed for service={args.keychain_service!r}.")
        return res.stdout.rstrip("\r\n"), True
    if getattr(args, "stdin", False):
        return sys.stdin.read().rstrip("\r\n"), True
    if getattr(args, "value", None) is not None:
        return args.value, False
    raise RuntimeError("Provide one of --value, --stdin, or --keychain-service.")


def cmd_find(args: argparse.Namespace) -> int:
    target = resolve_target(args.target)
    matches = filter_nodes(
        dump_layout_nodes(target),
        node_id=args.id,
        text=args.text,
        text_contains=args.text_contains,
        desc=args.desc,
        desc_contains=args.desc_contains,
        ntype=args.type,
    )
    print(json.dumps({"event": "ohos_find", "target": target, "count": len(matches), "matches": matches[:20]}, ensure_ascii=False, indent=2))
    return 0 if matches else 1


def cmd_tap(args: argparse.Namespace) -> int:
    target = resolve_target(args.target)
    matches = filter_nodes(
        dump_layout_nodes(target),
        node_id=args.id,
        text=args.text,
        text_contains=args.text_contains,
        desc=args.desc,
        desc_contains=args.desc_contains,
        ntype=args.type,
    )
    if not matches or args.index >= len(matches):
        print(json.dumps({"event": "ohos_tap", "ok": False, "error": "element_not_found", "match_count": len(matches)}, ensure_ascii=False))
        return 1
    chosen = matches[args.index]
    cx, cy = chosen["center"]
    res = _hdc(target, "shell", f"uitest uiInput click {cx} {cy}", timeout=15)
    if args.wait > 0:
        time.sleep(args.wait)
    print(json.dumps({
        "event": "ohos_tap",
        "ok": res.returncode == 0,
        "target": target,
        "tapped": [cx, cy],
        "element": chosen,
    }, ensure_ascii=False, indent=2))
    return 0 if res.returncode == 0 else 1


def cmd_input(args: argparse.Namespace) -> int:
    target = resolve_target(args.target)
    val, is_secret = _read_secret(args)
    matches = filter_nodes(
        dump_layout_nodes(target),
        node_id=args.id,
        text=args.text,
        text_contains=args.text_contains,
        desc=args.desc,
        desc_contains=args.desc_contains,
        ntype=args.type,
    )
    if not matches or args.index >= len(matches):
        print(json.dumps({"event": "ohos_input", "ok": False, "error": "target_input_not_found"}, ensure_ascii=False))
        return 1
    chosen = matches[args.index]
    cx, cy = chosen["center"]
    res = _hdc(target, "shell", f"uitest uiInput inputText {cx} {cy} {shlex.quote(val)}", timeout=15)
    time.sleep(0.35)
    print(json.dumps({
        "event": "ohos_input",
        "ok": res.returncode == 0,
        "target": target,
        "point": [cx, cy],
        "expected_len": len(val),
        "secret_redacted": is_secret,
    }, ensure_ascii=False, indent=2))
    return 0 if res.returncode == 0 else 1


def cmd_screenshot(args: argparse.Namespace) -> int:
    target = resolve_target(args.target)
    out = Path(args.out).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    tag = uuid4().hex[:8]
    remote = f"/data/local/tmp/qa_cap_{tag}.png"
    try:
        r1 = _hdc(target, "shell", f"uitest screenCap -p {remote}", timeout=20)
        if r1.returncode != 0:
            raise RuntimeError(f"uitest screenCap failed: {(r1.stderr or r1.stdout).strip()}")
        r2 = _hdc(target, "file", "recv", remote, str(out), timeout=20)
        if r2.returncode != 0 or not out.is_file():
            raise RuntimeError(f"hdc file recv failed: {(r2.stderr or r2.stdout).strip()}")
    finally:
        _hdc(target, "shell", f"rm -f {remote}", timeout=10)
    print(json.dumps({
        "event": "ohos_screenshot",
        "ok": True,
        "target": target,
        "path": str(out),
        "size_bytes": out.stat().st_size,
    }, ensure_ascii=False, indent=2))
    return 0


def parse_window_dump(stdout: str) -> Tuple[Optional[str], Optional[str], List[str]]:
    """Parse `hidumper -s WindowManagerService -a '-a'` without letting `All Focus window:` clobber the real focus line."""
    focus: Optional[str] = None
    focus_window_id: Optional[str] = None
    windows: List[str] = []
    in_all_focus_section = False

    for raw in stdout.splitlines():
        s = raw.strip()
        if not s:
            in_all_focus_section = False
            continue
        if re.match(r"^All Focus window\s*:\s*$", s, re.I):
            in_all_focus_section = True
            continue
        m_focus = re.match(r"^Focus window:\s*(\S.*)$", s)
        if m_focus:
            focus = s
            val = m_focus.group(1).strip()
            m_id = re.search(r"\b(\d+)\b", val)
            focus_window_id = m_id.group(1) if m_id else val.split()[0]
            in_all_focus_section = False
            continue
        if in_all_focus_section and not focus:
            m_sub = re.search(r"(?:focusWindow|windowId|Focus window)\s*[:=]\s*(\d+)", s, re.I)
            if m_sub:
                focus = s
                focus_window_id = m_sub.group(1)
            elif re.match(r"^\d+\b", s):
                focus = f"Focus window: {s}"
                focus_window_id = s.split()[0]
        if re.match(r"^\S+\s+\d+\s+\d+\s+\d+", s) and len(windows) < 12:
            windows.append(s)

    return focus, focus_window_id, windows


def cmd_window(args: argparse.Namespace) -> int:
    target = resolve_target(args.target)
    res = _hdc(target, "shell", "hidumper -s WindowManagerService -a '-a'", timeout=15)
    focus, focus_window_id, windows = parse_window_dump(res.stdout)
    print(json.dumps({
        "event": "ohos_window",
        "ok": res.returncode == 0,
        "target": target,
        "focus": focus,
        "focus_window_id": focus_window_id,
        "top_windows": windows,
    }, ensure_ascii=False, indent=2))
    return 0 if res.returncode == 0 else 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Safe HarmonyOS physical-device QA helper.")
    parser.add_argument("--target", default=None, help="HDC device target ID (auto-resolved if only 1 device).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def _add_sel(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--id", default=None, help="Exact node id or key.")
        sp.add_argument("--text", default=None, help="Exact text match.")
        sp.add_argument("--text-contains", default=None, help="Substring text match.")
        sp.add_argument("--desc", default=None, help="Exact description match.")
        sp.add_argument("--desc-contains", default=None, help="Substring description match.")
        sp.add_argument("--type", default=None, help="Component type substring.")
        sp.add_argument("--index", type=int, default=0, help="Match index (default: 0).")

    _add_sel(sub.add_parser("find", help="Find UI nodes from live dumpLayout JSON."))
    p_tap = sub.add_parser("tap", help="Find UI node and click its center.")
    _add_sel(p_tap)
    p_tap.add_argument("--wait", type=float, default=0.5)

    p_inp = sub.add_parser("input", help="Find UI node and input text/secret safely.")
    _add_sel(p_inp)
    p_inp.add_argument("--value", default=None)
    p_inp.add_argument("--stdin", action="store_true")
    p_inp.add_argument("--keychain-service", default=None)
    p_inp.add_argument("--keychain-account", default=None)

    p_cap = sub.add_parser("screenshot", help="Capture screenshot and clean remote temp file.")
    p_cap.add_argument("--out", required=True)

    sub.add_parser("window", help="Inspect current Focus window.")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "find":
            return cmd_find(args)
        if args.cmd == "tap":
            return cmd_tap(args)
        if args.cmd == "input":
            return cmd_input(args)
        if args.cmd == "screenshot":
            return cmd_screenshot(args)
        if args.cmd == "window":
            return cmd_window(args)
    except Exception as exc:
        print(json.dumps({"event": f"ohos_{args.cmd}", "ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
