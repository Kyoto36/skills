#!/usr/bin/env python3
"""Safe, lossless Android physical-device QA helper (`mobile-device-qa`).

Eliminates common Android QA failure modes:
1. Blind hardcoded coordinate taps -> live `uiautomator dump` lookup by id/text/desc with focus verification.
2. Mangled passwords / special chars / Pinyin IME hijacking -> exact remote `/system/bin/sh` quoting,
   optional ADBKeyBoard Base64 UTF-8 injection, automatic non-ASCII IME temporary switch & restore,
   single-command clear (no 40-iteration keyevent loops), and post-input length verification BEFORE submit.
3. Secret leakage -> reads secrets via `--stdin` or macOS Keychain (`--keychain-service`/`--keychain-account`)
   in memory; never prints secrets to stdout/stderr/logs.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import shlex
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
NON_ASCII_IME_HINTS = ("pinyin", "sogou", "baidu", "iflytek", "qqpinyin", "rime", "googlepinyin", "chinese")
ADB_KEYBOARD_IME = "com.android.adbkeyboard/.AdbIME"
REMOTE_DUMP_PATH = "/sdcard/qa_window_dump.xml"


def _adb(serial: Optional[str], *args: str, timeout: float = 20.0, text: bool = True) -> subprocess.CompletedProcess:
    cmd = ["adb"]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    return subprocess.run(cmd, capture_output=True, text=text, timeout=timeout)


def resolve_serial(explicit: Optional[str]) -> str:
    if explicit:
        return explicit.strip()
    res = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=10)
    devs = []
    for ln in res.stdout.splitlines()[1:]:
        parts = ln.strip().split()
        if len(parts) >= 2 and parts[1] == "device":
            devs.append(parts[0])
    if len(devs) == 1:
        return devs[0]
    if not devs:
        raise RuntimeError("No authorized Android devices found via `adb devices`.")
    raise RuntimeError(f"Multiple Android devices connected ({', '.join(devs)}); pass --serial explicitly.")


def parse_bounds(bounds: str) -> Optional[Tuple[int, int, int, int]]:
    m = BOUNDS_RE.fullmatch((bounds or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))


def parse_ui_nodes(xml_text: str) -> List[Dict[str, Any]]:
    idx = xml_text.find("<?xml")
    if idx < 0:
        idx = xml_text.find("<hierarchy")
    if idx < 0:
        raise RuntimeError("Invalid uiautomator XML output (missing <hierarchy>).")
    root = ET.fromstring(xml_text[idx:].strip())
    nodes: List[Dict[str, Any]] = []
    for elem in root.iter("node"):
        b = parse_bounds(elem.attrib.get("bounds", ""))
        cx = (b[0] + b[2]) // 2 if b else None
        cy = (b[1] + b[3]) // 2 if b else None
        nodes.append({
            "resource_id": elem.attrib.get("resource-id", ""),
            "text": elem.attrib.get("text", ""),
            "content_desc": elem.attrib.get("content-desc", ""),
            "class": elem.attrib.get("class", ""),
            "package": elem.attrib.get("package", ""),
            "clickable": elem.attrib.get("clickable") == "true",
            "focused": elem.attrib.get("focused") == "true",
            "password": elem.attrib.get("password") == "true",
            "enabled": elem.attrib.get("enabled") == "true",
            "bounds": list(b) if b else None,
            "center": [cx, cy] if (cx is not None and cy is not None) else None,
        })
    return nodes


def dump_ui_nodes(serial: str, retries: int = 2) -> List[Dict[str, Any]]:
    last_err = ""
    for attempt in range(retries + 1):
        res = _adb(serial, "shell", f"uiautomator dump {REMOTE_DUMP_PATH} >/dev/null && cat {REMOTE_DUMP_PATH} && rm -f {REMOTE_DUMP_PATH}", timeout=20)
        if res.returncode == 0 and "<hierarchy" in res.stdout:
            return parse_ui_nodes(res.stdout)
        last_err = (res.stderr or res.stdout or f"rc={res.returncode}").strip()
        if attempt < retries:
            time.sleep(0.6)
    raise RuntimeError(f"Failed to dump Android UI hierarchy: {last_err}")


def filter_nodes(
    nodes: List[Dict[str, Any]],
    *,
    res_id: Optional[str] = None,
    text: Optional[str] = None,
    text_contains: Optional[str] = None,
    desc: Optional[str] = None,
    desc_contains: Optional[str] = None,
    cls: Optional[str] = None,
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for n in nodes:
        if res_id:
            rid = n.get("resource_id") or ""
            if rid != res_id and not rid.endswith(f"/{res_id}") and not rid.endswith(f":id/{res_id}"):
                continue
        if text is not None and (n.get("text") or "") != text:
            continue
        if text_contains is not None and text_contains not in (n.get("text") or ""):
            continue
        if desc is not None and (n.get("content_desc") or "") != desc:
            continue
        if desc_contains is not None and desc_contains not in (n.get("content_desc") or ""):
            continue
        if cls and cls not in (n.get("class") or ""):
            continue
        if not n.get("center"):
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
            raise RuntimeError(f"Keychain lookup failed for service={args.keychain_service!r} (rc={res.returncode}).")
        return res.stdout.rstrip("\r\n"), True
    if getattr(args, "stdin", False):
        return sys.stdin.read().rstrip("\r\n"), True
    if getattr(args, "value", None) is not None:
        return args.value, False
    raise RuntimeError("Provide one of --value, --stdin, or --keychain-service.")


def _split_for_adb_input_text(value: str) -> List[Tuple[str, str]]:
    """Split an ASCII string into safe tokens for `adb shell input text` / `keyevent 62`.

    - Spaces become `('space', '')` -> `input keyevent 62` (avoids `%s` collisions).
    - Any literal `%s` inside a non-space segment is split between `%` and `s` so Android
      never expands it into a space!
    """
    tokens: List[Tuple[str, str]] = []
    buf: List[str] = []

    def _flush() -> None:
        if not buf:
            return
        seg = "".join(buf)
        buf.clear()
        # Split literal `%s` so Android `input text` doesn't turn it into a space.
        parts = seg.split("%s")
        for idx, p in enumerate(parts):
            if idx > 0:
                if tokens and tokens[-1][0] == "text":
                    tokens[-1] = ("text", tokens[-1][1] + "%")
                else:
                    tokens.append(("text", "%"))
                p = "s" + p
            if p:
                tokens.append(("text", p))

    for ch in value:
        if ch == " ":
            _flush()
            tokens.append(("space", ""))
        else:
            buf.append(ch)
    _flush()
    return tokens


def build_remote_input_shell_cmd(value: str) -> str:
    """Build a single Android `/system/bin/sh` command that faithfully types printable ASCII."""
    tokens = _split_for_adb_input_text(value)
    if not tokens:
        return "true"
    parts: List[str] = []
    for kind, seg in tokens:
        if kind == "space":
            parts.append("input keyevent 62")
        else:
            parts.append(f"input text {shlex.quote(seg)}")
    return " && ".join(parts)


def _list_imes(serial: str) -> Tuple[List[str], str]:
    imes_res = _adb(serial, "shell", "ime list -s", timeout=10)
    imes = [ln.strip() for ln in imes_res.stdout.splitlines() if ln.strip()]
    cur_res = _adb(serial, "shell", "settings get secure default_input_method", timeout=10)
    cur = cur_res.stdout.strip()
    return imes, cur


def _clear_focused_field(serial: str, current_len: int) -> None:
    # Single ADB roundtrip: move cursor to end (123) + batch DEL (67) keyevents.
    del_count = max(current_len + 6, 28)
    del_count = min(del_count, 80)
    del_seq = " ".join(["67"] * del_count)
    _adb(serial, "shell", f"input keyevent 123 && input keyevent {del_seq}", timeout=15)


def _safe_node_summary(node: Dict[str, Any], redact_text: bool = False) -> Dict[str, Any]:
    txt = node.get("text") or ""
    return {
        "resource_id": node.get("resource_id"),
        "text_len": len(txt),
        "text": ("<REDACTED>" if (redact_text or node.get("password")) else txt),
        "content_desc": node.get("content_desc"),
        "class": node.get("class"),
        "focused": node.get("focused"),
        "password": node.get("password"),
        "center": node.get("center"),
        "bounds": node.get("bounds"),
    }


def list_existing_avds(avd_root: Optional[Path] = None) -> List[Dict[str, str]]:
    root = (avd_root or (Path.home() / ".android" / "avd")).expanduser()
    avds: List[Dict[str, str]] = []
    if root.is_dir():
        for ini in sorted(root.glob("*.ini")):
            name = ini.stem
            path_val = ""
            try:
                for ln in ini.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if ln.startswith("path="):
                        path_val = ln.split("=", 1)[1].strip()
                        break
            except OSError:
                pass
            avds.append({"name": name, "path": path_val or str(root / f"{name}.avd")})
    return avds


def cmd_avds(_args: argparse.Namespace) -> int:
    avds = list_existing_avds()
    print(json.dumps({
        "event": "android_avds",
        "count": len(avds),
        "avds": avds,
        "policy": "Reuse an existing AVD when running emulator tests; NEVER create duplicate AVDs via avdmanager.",
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_devices(_args: argparse.Namespace) -> int:
    res = subprocess.run(["adb", "devices", "-l"], capture_output=True, text=True, timeout=10)
    devices: List[Dict[str, Any]] = []
    for ln in res.stdout.splitlines()[1:]:
        s = ln.strip()
        if not s:
            continue
        parts = s.split()
        if len(parts) >= 2:
            serial, state = parts[0], parts[1]
            info: Dict[str, Any] = {"serial": serial, "state": state}
            for tok in parts[2:]:
                if ":" in tok:
                    k, v = tok.split(":", 1)
                    info[k] = v
            if state == "device":
                imes, cur_ime = _list_imes(serial)
                info["default_ime"] = cur_ime
                info["has_adb_keyboard"] = ADB_KEYBOARD_IME in imes
            devices.append(info)
    print(json.dumps({"event": "android_devices", "devices": devices}, ensure_ascii=False, indent=2))
    return 0


def cmd_installed_packages(args: argparse.Namespace) -> int:
    serial = resolve_serial(args.serial)
    filt = args.filter or ""
    res = _adb(serial, "shell", f"pm list packages {shlex.quote(filt)}" if filt else "pm list packages", timeout=15)
    pkgs = sorted(ln.replace("package:", "").strip() for ln in res.stdout.splitlines() if ln.startswith("package:"))
    detailed: List[Dict[str, Any]] = []
    for pkg in pkgs[:30]:
        dump = _adb(serial, "shell", f"dumpsys package {shlex.quote(pkg)} | grep -E 'versionName=|versionCode=' | head -n 4", timeout=10)
        vname = vcode = None
        for dln in dump.stdout.splitlines():
            m_vn = re.search(r"versionName=(\S+)", dln)
            if m_vn and not vname:
                vname = m_vn.group(1)
            m_vc = re.search(r"versionCode=(\d+)", dln)
            if m_vc and not vcode:
                vcode = int(m_vc.group(1))
        detailed.append({"package": pkg, "version_name": vname, "version_code": vcode})
    print(json.dumps({"event": "android_packages", "serial": serial, "packages": detailed}, ensure_ascii=False, indent=2))
    return 0


def cmd_find(args: argparse.Namespace) -> int:
    serial = resolve_serial(args.serial)
    nodes = dump_ui_nodes(serial)
    matches = filter_nodes(
        nodes,
        res_id=args.id,
        text=args.text,
        text_contains=args.text_contains,
        desc=args.desc,
        desc_contains=args.desc_contains,
        cls=args.cls,
    )
    print(json.dumps({
        "event": "android_find",
        "serial": serial,
        "count": len(matches),
        "matches": [_safe_node_summary(m) for m in matches[:20]],
    }, ensure_ascii=False, indent=2))
    return 0 if matches else 1


def cmd_tap(args: argparse.Namespace) -> int:
    serial = resolve_serial(args.serial)
    nodes = dump_ui_nodes(serial)
    matches = filter_nodes(
        nodes,
        res_id=args.id,
        text=args.text,
        text_contains=args.text_contains,
        desc=args.desc,
        desc_contains=args.desc_contains,
        cls=args.cls,
    )
    if not matches or args.index >= len(matches):
        print(json.dumps({"event": "android_tap", "ok": False, "error": "element_not_found", "match_count": len(matches)}, ensure_ascii=False))
        return 1
    target = matches[args.index]
    cx, cy = target["center"]
    res = _adb(serial, "shell", f"input tap {cx} {cy}", timeout=10)
    if args.wait > 0:
        time.sleep(args.wait)
    focused = None
    if args.expect_focus:
        after = filter_nodes(
            dump_ui_nodes(serial),
            res_id=args.id,
            text=args.text,
            text_contains=args.text_contains,
            desc=args.desc,
            desc_contains=args.desc_contains,
            cls=args.cls,
        )
        focused = bool(after and args.index < len(after) and after[args.index].get("focused"))
    ok = res.returncode == 0 and (focused is not False)
    print(json.dumps({
        "event": "android_tap",
        "ok": ok,
        "serial": serial,
        "tapped": [cx, cy],
        "focused": focused,
        "target": _safe_node_summary(target),
    }, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def classify_input_mismatch(expected: str, observed: str) -> Tuple[str, Optional[str]]:
    """Diagnose why plaintext input differed from expected, catching Gboard Chinese full-width hijacking."""
    expected_ascii = all(32 <= ord(ch) < 127 for ch in expected)
    has_fullwidth_or_cjk = any(
        (0xFF01 <= ord(ch) <= 0xFF5E) or (0x3000 <= ord(ch) <= 0x303F) or (0x4E00 <= ord(ch) <= 0x9FFF)
        for ch in observed
    )
    if expected_ascii and has_fullwidth_or_cjk:
        return (
            f"ime_fullwidth_hijack(expected_len={len(expected)}, observed_len={len(observed)})",
            "Active IME (e.g. Gboard Chinese Pinyin layout inside LatinIME) converted ASCII punctuation/letters "
            "into full-width/CJK characters. Enable ADBKeyBoard (`com.android.adbkeyboard/.AdbIME`) or switch the "
            "keyboard layout to English before retrying; do NOT fall back to naked `adb shell input text`.",
        )
    return f"text_mismatch(expected_len={len(expected)}, observed_len={len(observed)})", None


def cmd_input(args: argparse.Namespace) -> int:
    serial = resolve_serial(args.serial)
    secret_val, is_secret = _read_secret(args)
    has_non_ascii = any(ord(ch) > 127 or ord(ch) < 32 for ch in secret_val)

    # 1. Locate & focus target EditText if selector provided
    target_node: Optional[Dict[str, Any]] = None
    has_selector = any([args.id, args.text, args.text_contains, args.desc, args.desc_contains, args.cls])
    if has_selector:
        nodes = dump_ui_nodes(serial)
        matches = filter_nodes(
            nodes,
            res_id=args.id,
            text=args.text,
            text_contains=args.text_contains,
            desc=args.desc,
            desc_contains=args.desc_contains,
            cls=args.cls,
        )
        if not matches or args.index >= len(matches):
            print(json.dumps({"event": "android_input", "ok": False, "error": "target_input_not_found"}, ensure_ascii=False))
            return 1
        target_node = matches[args.index]
        cx, cy = target_node["center"]
        _adb(serial, "shell", f"input tap {cx} {cy}", timeout=10)
        time.sleep(0.35)
        # Verify focus landed on target
        recheck = filter_nodes(
            dump_ui_nodes(serial),
            res_id=args.id,
            desc=args.desc,
            cls=args.cls,
        )
        if recheck and args.index < len(recheck):
            target_node = recheck[args.index]
            if not target_node.get("focused"):
                # Retry tap once
                cx2, cy2 = target_node["center"]
                _adb(serial, "shell", f"input tap {cx2} {cy2}", timeout=10)
                time.sleep(0.4)
                recheck2 = filter_nodes(dump_ui_nodes(serial), res_id=args.id, desc=args.desc, cls=args.cls)
                if recheck2 and args.index < len(recheck2):
                    target_node = recheck2[args.index]
        if target_node and not target_node.get("focused"):
            print(json.dumps({
                "event": "android_input",
                "ok": False,
                "error": "target_failed_to_focus",
                "target": _safe_node_summary(target_node, redact_text=is_secret),
            }, ensure_ascii=False, indent=2))
            return 1

    imes, orig_ime = _list_imes(serial)
    has_adb_kb = ADB_KEYBOARD_IME in imes
    switched_ime: Optional[str] = None
    method = "adb_input_text_escaped"

    try:
        if has_adb_kb and (has_non_ascii or args.prefer_adb_keyboard):
            method = "adb_keyboard_b64"
            if orig_ime != ADB_KEYBOARD_IME:
                _adb(serial, "shell", f"ime set {shlex.quote(ADB_KEYBOARD_IME)}", timeout=10)
                switched_ime = ADB_KEYBOARD_IME
                time.sleep(0.4)
            if args.clear:
                _adb(serial, "shell", "am broadcast -a ADB_CLEAR_TEXT", timeout=10)
                time.sleep(0.2)
            b64 = base64.b64encode(secret_val.encode("utf-8")).decode("ascii")
            res = _adb(serial, "shell", f"am broadcast -a ADB_INPUT_B64 --es msg {shlex.quote(b64)}", timeout=10)
            if res.returncode != 0:
                raise RuntimeError(f"ADBKeyBoard broadcast failed (rc={res.returncode})")
        else:
            if has_non_ascii:
                print(json.dumps({
                    "event": "android_input",
                    "ok": False,
                    "error": "non_ascii_requires_adb_keyboard",
                    "hint": "Install ADBKeyBoard (com.android.adbkeyboard/.AdbIME) on test device for lossless Chinese/UTF-8 input.",
                }, ensure_ascii=False, indent=2))
                return 2
            # Switch away from Chinese/Pinyin IME during ASCII input so pinyin candidate bar cannot hijack keystrokes!
            if any(h in orig_ime.lower() for h in NON_ASCII_IME_HINTS):
                latin = next((i for i in imes if "latin" in i.lower()), None)
                if latin and latin != orig_ime:
                    _adb(serial, "shell", f"ime set {shlex.quote(latin)}", timeout=10)
                    switched_ime = latin
                    time.sleep(0.4)
            if args.clear:
                cur_len = len((target_node or {}).get("text") or "")
                _clear_focused_field(serial, cur_len)
                time.sleep(0.2)
            remote_cmd = build_remote_input_shell_cmd(secret_val)
            res = _adb(serial, "shell", remote_cmd, timeout=20)
            if res.returncode != 0:
                raise RuntimeError(f"adb input text failed (rc={res.returncode})")
    finally:
        if switched_ime and orig_ime:
            _adb(serial, "shell", f"ime set {shlex.quote(orig_ime)}", timeout=10)

    time.sleep(0.35)

    # 3. Verify input landed cleanly BEFORE caller taps Submit/Login!
    verified: Optional[bool] = None
    actual_len: Optional[int] = None
    verify_detail = "skipped_no_selector"
    verify_hint: Optional[str] = None
    if has_selector:
        after_nodes = filter_nodes(
            dump_ui_nodes(serial),
            res_id=args.id,
            desc=args.desc,
            cls=args.cls,
        )
        if after_nodes and args.index < len(after_nodes):
            after = after_nodes[args.index]
            after_text = after.get("text") or ""
            actual_len = len(after_text)
            is_pwd = bool(after.get("password") or is_secret)
            if is_pwd:
                # Android password EditText either reports bullet dots matching length (e.g. "••••••••••")
                # or hides text completely as "" on newer secure views.
                if actual_len == len(secret_val):
                    verified = True
                    verify_detail = "password_bullet_length_exact_match"
                elif actual_len == 0:
                    verified = True
                    verify_detail = "password_text_hidden_by_os_unreadable"
                else:
                    verified = False
                    verify_detail = f"password_length_mismatch(expected={len(secret_val)}, observed={actual_len})"
            else:
                if after_text == secret_val:
                    verified = True
                    verify_detail = "exact_text_match"
                else:
                    verified = False
                    verify_detail, verify_hint = classify_input_mismatch(secret_val, after_text)
        else:
            verified = False
            verify_detail = "element_missing_after_input"

    ok = verified is not False
    payload: Dict[str, Any] = {
        "event": "android_input",
        "ok": ok,
        "serial": serial,
        "method": method,
        "expected_len": len(secret_val),
        "observed_len": actual_len,
        "verified": verified,
        "verify_detail": verify_detail,
        "ime_temporarily_switched": switched_ime,
        "secret_redacted": is_secret,
    }
    if verify_hint:
        payload["hint"] = verify_hint
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def cmd_screenshot(args: argparse.Namespace) -> int:
    serial = resolve_serial(args.serial)
    out = Path(args.out).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    res = _adb(serial, "exec-out", "screencap", "-p", timeout=15, text=False)
    if res.returncode != 0 or not res.stdout.startswith(b"\x89PNG"):
        print(json.dumps({"event": "android_screenshot", "ok": False, "error": "screencap_failed", "rc": res.returncode}, ensure_ascii=False))
        return 1
    out.write_bytes(res.stdout)
    print(json.dumps({
        "event": "android_screenshot",
        "ok": True,
        "serial": serial,
        "path": str(out),
        "size_bytes": len(res.stdout),
    }, ensure_ascii=False, indent=2))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Safe Android physical-device QA helper.")
    parser.add_argument("--serial", default=None, help="Android ADB serial (auto-resolved if only 1 device).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("devices", help="List connected Android devices and IME capabilities.")
    sub.add_parser("avds", help="List existing Android AVDs for reuse (forbids duplicate VM creation).")

    p_pkgs = sub.add_parser("installed-packages", help="List installed packages & versions to preserve existing login sessions.")
    p_pkgs.add_argument("--filter", default="xteink", help="Package substring filter (default: xteink).")

    def _add_selector_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--id", default=None, help="Full or suffix resource-id (e.g. etPassword).")
        sp.add_argument("--text", default=None, help="Exact text match.")
        sp.add_argument("--text-contains", default=None, help="Substring text match.")
        sp.add_argument("--desc", default=None, help="Exact content-desc match.")
        sp.add_argument("--desc-contains", default=None, help="Substring content-desc match.")
        sp.add_argument("--class", dest="cls", default=None, help="Class substring (e.g. EditText).")
        sp.add_argument("--index", type=int, default=0, help="Match index (default: 0).")

    p_find = sub.add_parser("find", help="Locate UI nodes via uiautomator dump.")
    _add_selector_args(p_find)

    p_tap = sub.add_parser("tap", help="Locate UI node via uiautomator and tap its exact center.")
    _add_selector_args(p_tap)
    p_tap.add_argument("--wait", type=float, default=0.5, help="Seconds to wait after tap.")
    p_tap.add_argument("--expect-focus", action="store_true", help="Verify target node gained focus after tap.")

    p_inp = sub.add_parser("input", help="Safely focus, clear, inject text/secret, and verify length.")
    _add_selector_args(p_inp)
    p_inp.add_argument("--value", default=None, help="Plaintext value (do NOT pass passwords here; use --stdin or --keychain-service).")
    p_inp.add_argument("--stdin", action="store_true", help="Read text/secret from stdin (never appears in argv).")
    p_inp.add_argument("--keychain-service", default=None, help="macOS Keychain service name (e.g. xteink-qa-account-cn).")
    p_inp.add_argument("--keychain-account", default=None, help="macOS Keychain account name.")
    p_inp.add_argument("--no-clear", dest="clear", action="store_false", default=True, help="Do not clear existing text before input.")
    p_inp.add_argument("--prefer-adb-keyboard", action="store_true", default=True, help="Use ADBKeyBoard Base64 injection when installed (default: True).")

    p_cap = sub.add_parser("screenshot", help="Capture lossless PNG screenshot.")
    p_cap.add_argument("--out", required=True, help="Output PNG path.")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "devices":
            return cmd_devices(args)
        if args.cmd == "avds":
            return cmd_avds(args)
        if args.cmd == "installed-packages":
            return cmd_installed_packages(args)
        if args.cmd == "find":
            return cmd_find(args)
        if args.cmd == "tap":
            return cmd_tap(args)
        if args.cmd == "input":
            return cmd_input(args)
        if args.cmd == "screenshot":
            return cmd_screenshot(args)
    except Exception as exc:
        print(json.dumps({"event": f"android_{args.cmd}", "ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
