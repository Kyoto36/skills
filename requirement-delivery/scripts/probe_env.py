#!/usr/bin/env python3
"""Zero-token local environment, CLI provider, model catalog, and device probe."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from adapters import get_adapter, list_builtin_providers
from adapters.base import detect_proxy_env
from adapters.custom import probe_custom_binary


def detect_online_devices() -> Dict[str, List[str]]:
    """Best-effort probe for connected physical devices (Android/HarmonyOS/iOS)."""
    devices: Dict[str, List[str]] = {"android": [], "harmony": [], "ios": []}

    if shutil.which("adb"):
        try:
            res = subprocess.run(["adb", "devices"], stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=4)
            for ln in res.stdout.splitlines()[1:]:
                parts = ln.strip().split()
                if len(parts) >= 2 and parts[1] == "device":
                    devices["android"].append(parts[0])
        except Exception:
            pass

    if shutil.which("hdc"):
        try:
            res = subprocess.run(["hdc", "list", "targets"], stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=4)
            for ln in res.stdout.splitlines():
                s = ln.strip()
                if s and "[Empty]" not in s and s != "Empty":
                    devices["harmony"].append(s)
        except Exception:
            pass

    if shutil.which("xcrun"):
        try:
            res = subprocess.run(
                ["xcrun", "devicectl", "list", "devices", "--hide-default-columns", "--columns", "Name", "State"],
                stdin=subprocess.DEVNULL,
                text=True,
                capture_output=True,
                timeout=5,
            )
            for ln in res.stdout.splitlines():
                low = ln.lower()
                if "unavailable" not in low and ("connected" in low or "available" in low):
                    devices["ios"].append(ln.strip())
        except Exception:
            pass

    return devices


def probe_all_providers(providers: List[str] | None = None) -> Dict[str, Dict[str, Any]]:
    targets = providers or list_builtin_providers()
    out: Dict[str, Dict[str, Any]] = {}
    for p in targets:
        try:
            out[p] = get_adapter(p).probe().to_dict()
        except Exception as exc:
            out[p] = {"provider": p, "installed": False, "ready": False, "readiness_reason": str(exc)}
    return out


def probe_baseline_tools(extra_tools: List[str] | None = None) -> Dict[str, Any]:
    candidates = ["git", "rg", "python3"]
    for item in extra_tools or []:
        for raw in item.split(","):
            t = raw.strip()
            if t and t not in candidates:
                candidates.append(t)
    installed: Dict[str, str] = {}
    missing: List[str] = []
    for t in candidates:
        found = shutil.which(t)
        if found:
            installed[t] = found
        else:
            missing.append(t)
    return {"installed": installed, "missing": missing}


def detect_host_environment() -> Dict[str, Any]:
    """Detect whether we are running inside Antigravity host with ConversationService/subagents."""
    ls_addr = bool(os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip())
    csrf = bool(os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip())
    cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip() or None
    return {
        "antigravity_host": ls_addr and csrf,
        "conversation_id": cid,
        "supports_native_subagents": ls_addr and csrf,
    }


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Zero-token probe for AI CLIs, models, tools, and devices.")
    parser.add_argument("--providers", nargs="+", default=None, help="Specific CLI providers to probe (e.g. claude codex agy).")
    parser.add_argument("--custom-bin", default=None, help="Auto-probe a custom CLI binary via --help and a 15s smoke test.")
    parser.add_argument("--extra-tools", nargs="+", default=[], help="Extra platform CLI tools to check (e.g. adb hdc flutter).")
    parser.add_argument("--devices", action="store_true", help="Also probe connected Android/HarmonyOS/iOS devices.")
    args = parser.parse_args(argv)

    if args.custom_bin:
        res = probe_custom_binary(args.custom_bin)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    payload: Dict[str, Any] = {
        "event": "probe_env",
        "proxy_detected": detect_proxy_env(),
        "host": detect_host_environment(),
        "tools": probe_baseline_tools(args.extra_tools),
        "providers": probe_all_providers(args.providers),
    }
    if args.devices:
        payload["devices"] = detect_online_devices()
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
