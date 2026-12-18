#!/usr/bin/env python3
"""Antigravity CLI adapter (`agy`), supporting `agy models` introspection and `-p=<prompt>` stream-json."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .base import BaseCLIAdapter, ProbeResult, run_probe_cmd


# Known invalid/retired model IDs that return `unknown model ID` at runtime.
INVALID_AGY_MODELS = frozenset({"gemini-pro-orchestrator-argon"})


def _classify_agy_model(mid: str) -> Tuple[str, Optional[Dict[str, float]]]:
    low = mid.lower()
    if "hydrogen" in low:
        return "fast", {"input": 1.5, "output": 7.5, "cache_read": 0.075}
    if "neon" in low:
        return "balanced", {"input": 3.0, "output": 15.0, "cache_read": 0.15}
    if "carbon" in low:
        return "flagship", {"input": 4.0, "output": 20.0, "cache_read": 0.20}
    if "sonnet" in low:
        return "balanced", {"input": 2.0, "output": 10.0, "cache_read": 0.10}
    if "opus" in low:
        return "flagship", {"input": 4.0, "output": 20.0, "cache_read": 0.20}
    if "orchestrator-neon" in low:
        return "flagship", None
    return "balanced", None


def _parse_agy_models(bin_path: str) -> List[Dict[str, Any]]:
    rc, out, err = run_probe_cmd([bin_path, "models"], timeout=8.0)
    if rc != 0:
        return []
    models: List[Dict[str, Any]] = []
    for ln in (out + "\n" + err).splitlines():
        s = ln.strip()
        if not s or s.lower().startswith("fetching"):
            continue
        parts = s.split("\t", 1)
        mid = parts[0].strip()
        label = parts[1].strip() if len(parts) > 1 else mid
        if not mid or " " in mid:
            continue
        if mid.lower() in INVALID_AGY_MODELS:
            continue
        tier, pricing = _classify_agy_model(mid)
        entry: Dict[str, Any] = {
            "id": mid,
            "display_name": label,
            "tier": tier,
            "source": "agy models",
            "efforts": ["low", "medium", "high", "xhigh", "max"],
        }
        if pricing:
            entry["pricing_usd_per_1m"] = pricing
        models.append(entry)
    return models


class AgyAdapter(BaseCLIAdapter):
    provider = "agy"

    def probe(self) -> ProbeResult:
        bin_path = self.which_binary("agy")
        if not bin_path:
            return ProbeResult(provider=self.provider, installed=False, readiness_reason="agy not found on PATH")

        rc_v, out_v, err_v = run_probe_cmd([bin_path, "--version"], timeout=5.0)
        version = (out_v or err_v).strip().splitlines()[0] if (out_v or err_v).strip() else None

        _, out_h, err_h = run_probe_cmd([bin_path, "--help"], timeout=6.0)
        help_text = (out_h or "") + "\n" + (err_h or "")

        models = _parse_agy_models(bin_path)
        cli_dir = Path.home() / ".gemini" / "antigravity-cli"
        ready = cli_dir.is_dir() and bool(models)

        efforts = ["low", "medium", "high", "xhigh", "max"]
        m_eff = re.search(r"--effort\s+.*?\(([^)]+)\)", help_text)
        if m_eff:
            efforts = [x.strip() for x in m_eff.group(1).split("|") if x.strip()] or efforts

        return ProbeResult(
            provider=self.provider,
            installed=True,
            binary_path=bin_path,
            version=version,
            ready=ready,
            readiness_reason=f"models={len(models)}" if models else "agy models returned empty",
            auth_mode="antigravity-cli" if cli_dir.is_dir() else "unconfigured",
            default_model=models[0]["id"] if models else None,
            available_models=models,
            supported_efforts=efforts,
            capabilities={
                "stream_json": "--output-format" in help_text,
                "resume": "--resume" in help_text or "--conversation" in help_text,
                "sandbox": "--sandbox" in help_text,
                "add_dir": "--add-dir" in help_text,
                "json_schema": "--json-schema" in help_text,
                "modes": ["accept-edits", "auto", "plan"],
            },
        )

    def build_command(
        self,
        *,
        prompt_text: str,
        workspace: str,
        run_dir: str,
        role_cfg: Dict[str, Any],
        model: Optional[str] = None,
        effort: Optional[str] = None,
        sandbox: Optional[str] = None,
        permission_mode: Optional[str] = None,
        allowed_tools: Optional[str] = None,
        disallowed_tools: Optional[str] = None,
        autocompact: Optional[str] = None,
        profile: Optional[str] = None,
        resume_id: Optional[str] = None,
        ephemeral: bool = False,
        readonly: bool = False,
        extra_add_dirs: Optional[List[str]] = None,
        max_budget_usd: Optional[float] = None,
        extra_config: Optional[Dict[str, Any]] = None,
    ) -> Tuple[List[str], Dict[str, Any]]:
        # CRITICAL empirical rule (agy 1.5.23): `-p` takes an argument, so pass `-p=<prompt>`.
        cmd: List[str] = [
            "agy",
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
        ]
        if readonly:
            cmd.extend(["--mode", "plan", "--sandbox"])
        else:
            mode = permission_mode if permission_mode in ("accept-edits", "auto", "plan") else "auto"
            cmd.extend(["--mode", mode, "--dangerously-skip-permissions"])

        if resume_id:
            cmd.extend(["--resume", resume_id])
        if model and model != "default":
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])

        cmd.extend(["--add-dir", str(run_dir)])
        for extra in extra_add_dirs or []:
            cmd.extend(["--add-dir", extra])
        cmd.append(f"-p={prompt_text}")

        meta = {
            "preset": "agy",
            "resume": resume_id,
            "profile_applied": None,
            "profile_warning": None,
            "sandbox": "plan+sandbox" if readonly else "auto",
            "model_applied": model or "default",
            "effort": effort,
            "readonly": readonly,
        }
        return cmd, meta

    def extract_activity(self, raw_line: str) -> Tuple[List[str], Optional[str], Optional[str]]:
        milestones: List[str] = []
        action: Optional[str] = None
        s = raw_line.strip()
        if not s.startswith("{"):
            if s.startswith("[MILESTONE]"):
                return [s], None, None
            return [], None, None
        try:
            obj = json.loads(s)
        except Exception:
            return [], None, None
        if not isinstance(obj, dict):
            return [], None, None

        ev = obj.get("event")
        if ev == "step_update":
            su = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else {}
            delta = su.get("text_delta")
            if isinstance(delta, str) and "[MILESTONE]" in delta:
                for ln in delta.splitlines():
                    t = ln.strip()
                    if t.startswith("[MILESTONE]"):
                        milestones.append(t)
            # Only count completed steps (state == "DONE"), never streaming ACTIVE text_delta frames!
            stype = su.get("step_type")
            state = str(su.get("state") or "").upper()
            if state == "DONE" and stype and stype != "user_input":
                action = f"agy:{stype}"
        return milestones, action, None

    def detect_result_seen(self, raw_line: str) -> Optional[bool]:
        s = raw_line.strip()
        if not s.startswith("{"):
            return None
        try:
            obj = json.loads(s)
        except Exception:
            return None
        if isinstance(obj, dict) and obj.get("event") == "result":
            res = obj.get("result") or {}
            status = str(res.get("status") or "").upper()
            return status not in ("", "SUCCESS")
        return None

    def summarize_log(self, log_path: Path) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[Dict[str, Any]]]:
        conv_id: Optional[str] = None
        last_milestone: Optional[str] = None
        chunks: List[str] = []
        result_text: Optional[str] = None
        usage_summary: Optional[Dict[str, Any]] = None
        if not log_path.is_file():
            return None, None, None, None

        with log_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                s = raw.strip()
                if not s.startswith("{"):
                    if s.startswith("[MILESTONE]"):
                        last_milestone = s
                    continue
                try:
                    obj = json.loads(s)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                if not conv_id and isinstance(obj.get("conversation_id"), str):
                    conv_id = obj["conversation_id"]
                ev = obj.get("event")
                if ev == "step_update":
                    su = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else {}
                    if not conv_id and isinstance(su.get("conversation_id"), str):
                        conv_id = su["conversation_id"]
                    td = su.get("text_delta")
                    if isinstance(td, str) and td:
                        chunks.append(td)
                elif ev == "result":
                    res = obj.get("result") if isinstance(obj.get("result"), dict) else {}
                    if isinstance(res.get("conversation_id"), str):
                        conv_id = res["conversation_id"]
                    if isinstance(res.get("response"), str) and res["response"].strip():
                        result_text = res["response"].strip()
                    u = res.get("usage") if isinstance(res.get("usage"), dict) else {}
                    if u:
                        usage_summary = {
                            "num_turns": res.get("num_turns"),
                            "input_tokens": u.get("input_tokens"),
                            "cache_read_tokens": u.get("cache_read_tokens"),
                            "output_tokens": u.get("output_tokens"),
                            "thinking_tokens": u.get("thinking_tokens"),
                            "total_tokens": u.get("total_tokens"),
                        }

        joined = "".join(chunks).strip()
        for ln in (result_text or joined).splitlines():
            if ln.strip().startswith("[MILESTONE]"):
                last_milestone = ln.strip()
        return conv_id, last_milestone, (result_text or joined or None), usage_summary
