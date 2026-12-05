#!/usr/bin/env python3
"""Gemini CLI adapter (`gemini -p`) and Custom CLI adapter (with --help parsing & 15s headless smoke probe)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .base import BaseCLIAdapter, ProbeResult, run_probe_cmd


class GeminiAdapter(BaseCLIAdapter):
    provider = "gemini"

    def probe(self) -> ProbeResult:
        bin_path = self.which_binary("gemini")
        if not bin_path:
            return ProbeResult(provider=self.provider, installed=False, readiness_reason="gemini CLI not found on PATH")
        rc_v, out_v, err_v = run_probe_cmd([bin_path, "--version"], timeout=5.0)
        version = (out_v or err_v).strip().splitlines()[0] if (out_v or err_v).strip() else None
        gem_settings = Path.home() / ".gemini" / "settings.json"
        ready = gem_settings.is_file() or bool(os.environ.get("GEMINI_API_KEY", "").strip())
        return ProbeResult(
            provider=self.provider,
            installed=True,
            binary_path=bin_path,
            version=version,
            ready=ready,
            readiness_reason="settings.json or GEMINI_API_KEY detected" if ready else "missing gemini settings/API key",
            auth_mode="gemini_settings" if gem_settings.is_file() else "unconfigured",
            default_model="gemini-2.5-pro",
            available_models=[
                {"id": "gemini-2.5-pro", "tier": "flagship", "source": "builtin_baseline"},
                {"id": "gemini-2.5-flash", "tier": "fast", "source": "builtin_baseline"},
            ],
            supported_efforts=[],
            capabilities={"stream_json": False, "resume": False},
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
        cmd = ["gemini", "-p", prompt_text]
        if model and model != "default":
            cmd.extend(["--model", model])
        mode = "plan" if readonly else (permission_mode or "yolo")
        cmd.extend(["--approval-mode", mode])
        return cmd, {
            "preset": "gemini",
            "resume": None,
            "profile_applied": None,
            "profile_warning": None,
            "sandbox": mode,
            "model_applied": model or "default",
            "effort": None,
            "readonly": readonly,
        }


def probe_custom_binary(binary_name: str, smoke_timeout: float = 15.0) -> Dict[str, Any]:
    """Inspect a user-named custom CLI via `--help` and a 15s empty-dir headless smoke test.

    Returns a structured status dictionary containing `invocation_template` when headless works.
    """
    bin_path = BaseCLIAdapter.which_binary(binary_name)
    if not bin_path:
        return {"ok": False, "binary": binary_name, "error": f"Executable '{binary_name}' not found on PATH."}

    rc_h, out_h, err_h = run_probe_cmd([bin_path, "--help"], timeout=6.0)
    help_text = (out_h or "") + "\n" + (err_h or "")

    # Check common non-interactive subcommands
    subcmd: Optional[str] = None
    for cand in ("exec", "run", "ask", "print"):
        if re.search(rf"(?m)^\s*{cand}\b", help_text):
            rc_s, out_s, err_s = run_probe_cmd([bin_path, cand, "--help"], timeout=6.0)
            if rc_s == 0:
                subcmd = cand
                help_text += "\n" + (out_s or "") + "\n" + (err_s or "")
                break

    # Infer candidate prompt passing patterns
    prompt_candidates: List[Tuple[str, List[str]]] = []
    prefix = [binary_name] + ([subcmd] if subcmd else [])
    auto_approve: List[str] = []
    for flag in ("--yes", "-y", "--auto-approve", "--yolo", "--dangerously-skip-permissions"):
        if flag in help_text:
            auto_approve.append(flag)
            break

    if "--prompt" in help_text or re.search(r"(?:^|\s)-p(?:,|\s|=)", help_text):
        prompt_candidates.append(("flag_p_eq", prefix + auto_approve + ["-p={prompt}"]))
        prompt_candidates.append(("flag_p_arg", prefix + auto_approve + ["-p", "{prompt}"]))
    if "--print" in help_text:
        prompt_candidates.append(("flag_print", prefix + auto_approve + ["--print", "{prompt}"]))
    prompt_candidates.append(("positional", prefix + auto_approve + ["{prompt}"]))

    supports_model = bool("--model" in help_text or re.search(r"(?:^|\s)-m(?:,|\s)", help_text))
    model_flag = "--model" if "--model" in help_text else ("-m" if re.search(r"(?:^|\s)-m(?:,|\s)", help_text) else None)
    supports_json = "--json" in help_text or "--output-format" in help_text
    supports_resume = "--resume" in help_text or "--session" in help_text

    smoke_results: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp:
        for mode_name, tmpl in prompt_candidates:
            argv = [bin_path if i == 0 else tok.replace("{prompt}", "Reply ONLY with OK") for i, tok in enumerate(tmpl)]
            t0 = time.monotonic()
            try:
                res = subprocess.run(
                    argv,
                    cwd=tmp,
                    stdin=subprocess.DEVNULL,
                    text=True,
                    capture_output=True,
                    timeout=smoke_timeout,
                )
                dt = round(time.monotonic() - t0, 2)
                out = (res.stdout or "").strip()
                smoke_results.append({"mode": mode_name, "rc": res.returncode, "elapsed": dt, "out_len": len(out)})
                if res.returncode == 0 and out:
                    final_tmpl = list(tmpl)
                    if supports_model and model_flag:
                        # Optional placeholder slot inserted before prompt token
                        final_tmpl = final_tmpl[:-1] + [f"{{optional:{model_flag} {{model}}}}"] + [final_tmpl[-1]]
                    return {
                        "ok": True,
                        "binary": binary_name,
                        "binary_path": bin_path,
                        "invocation_template": final_tmpl,
                        "prompt_transport": mode_name,
                        "supports_model": supports_model,
                        "model_flag": model_flag,
                        "supports_json_stream": supports_json,
                        "supports_resume": supports_resume,
                        "smoke_preview": out[:120],
                    }
            except subprocess.TimeoutExpired:
                smoke_results.append({"mode": mode_name, "rc": 124, "error": "timeout_possible_tui"})
            except OSError as exc:
                smoke_results.append({"mode": mode_name, "rc": 126, "error": str(exc)})

    return {
        "ok": False,
        "binary": binary_name,
        "binary_path": bin_path,
        "error": "No headless invocation succeeded within 15s (tool may require an interactive TUI).",
        "attempts": smoke_results,
    }


class CustomAdapter(BaseCLIAdapter):
    provider = "custom"

    def probe(self) -> ProbeResult:
        return ProbeResult(
            provider=self.provider,
            installed=True,
            ready=True,
            readiness_reason="Provide a binary name to auto-probe --help + 15s smoke test.",
            capabilities={"auto_smoke_probe": True},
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
        tmpl = role_cfg.get("invocation_template")
        if isinstance(tmpl, list) and tmpl:
            cmd: List[str] = []
            for tok in tmpl:
                s = str(tok)
                if s.startswith("{optional:") and s.endswith("}"):
                    inner = s[len("{optional:") : -1]
                    if "{model}" in inner:
                        if model and model != "default":
                            cmd.extend(inner.replace("{model}", model).split())
                    elif "{effort}" in inner:
                        if effort:
                            cmd.extend(inner.replace("{effort}", effort).split())
                    continue
                cmd.append(
                    s.replace("{prompt}", prompt_text)
                    .replace("{workspace}", workspace)
                    .replace("{run_dir}", run_dir)
                    .replace("{model}", model or "")
                )
        else:
            base_cmd = (role_cfg.get("base_command") or "").strip()
            if not base_cmd:
                raise ValueError("Custom CLI requires either 'invocation_template' or 'base_command' in roles.json.")
            cmd = base_cmd.split()
            if model and model != "default" and role_cfg.get("model_flag"):
                cmd.extend([str(role_cfg["model_flag"]), model])
            cmd.append(prompt_text)

        return cmd, {
            "preset": "custom",
            "resume": None,
            "profile_applied": None,
            "profile_warning": "Custom CLI uses process-exit + stdout capture (degraded observability)." if not role_cfg.get("supports_json_stream") else None,
            "sandbox": "custom",
            "model_applied": model or "default",
            "effort": effort,
            "readonly": readonly,
        }
