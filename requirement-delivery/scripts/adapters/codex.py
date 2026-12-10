#!/usr/bin/env python3
"""OpenAI Codex CLI adapter (`codex exec` / `codex exec resume`), with models_cache introspection."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .base import BaseCLIAdapter, ProbeResult, run_probe_cmd


def codex_home() -> Path:
    env = os.environ.get("CODEX_HOME", "").strip()
    return Path(env).expanduser() if env else Path.home() / ".codex"


def codex_profile_exists(profile: str) -> bool:
    if not profile:
        return False
    ch = codex_home()
    if (ch / f"{profile}.config.toml").is_file():
        return True
    cfg = ch / "config.toml"
    if cfg.is_file():
        try:
            text = cfg.read_text(encoding="utf-8", errors="ignore")
            if re.search(rf"(?m)^\[profiles\.{re.escape(profile)}\]\s*$", text):
                return True
        except OSError:
            pass
    return False


def codex_proxy_already_enabled() -> bool:
    cfg = codex_home() / "config.toml"
    if not cfg.is_file():
        return False
    try:
        text = cfg.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return bool(re.search(r"(?m)^\s*respect_system_proxy\s*=\s*true\b", text))


def _read_codex_config_defaults() -> Tuple[Optional[str], Optional[str], List[str]]:
    ch = codex_home()
    cfg = ch / "config.toml"
    default_model: Optional[str] = None
    default_effort: Optional[str] = None
    profiles: List[str] = []

    if cfg.is_file():
        text = cfg.read_text(encoding="utf-8", errors="ignore")
        m_mod = re.search(r'(?m)^\s*model\s*=\s*"([^"]+)"', text)
        if m_mod:
            default_model = m_mod.group(1)
        m_eff = re.search(r'(?m)^\s*model_reasoning_effort\s*=\s*"([^"]+)"', text)
        if m_eff:
            default_effort = m_eff.group(1)
        for pm in re.finditer(r"(?m)^\[profiles\.([^\]]+)\]\s*$", text):
            profiles.append(pm.group(1).strip())

    if ch.is_dir():
        for pf in sorted(ch.glob("*.config.toml")):
            name = pf.name[: -len(".config.toml")]
            if name and name not in profiles:
                profiles.append(name)

    return default_model, default_effort, profiles


def _classify_codex_model(slug: str, desc: str) -> Tuple[str, Optional[Dict[str, float]]]:
    low = slug.lower()
    dlow = desc.lower()
    if "luna" in low or "easier" in dlow or "simpler" in dlow:
        return "fast", None
    if "astra" in low or "most capable" in dlow:
        return "flagship", {"input": 8.0, "output": 40.0, "cache_read": 0.40}
    if "sol" in low or "everyday" in dlow or "terra" in low:
        return "balanced", {"input": 2.0, "output": 10.0, "cache_read": 0.10}
    return "balanced", None


def _estimate_cost_usd(model: Optional[str], usage: Optional[Dict[str, Any]]) -> Optional[float]:
    """Codex reports tokens but no price, leaving half the run's cost invisible.

    Derived from the same published rates as the model catalog, so it is an estimate:
    a gateway or plan discount is not reflected. `input_tokens` already includes the
    cached portion, so the fresh share is the difference.
    """
    if not model or not usage:
        return None
    _, price = _classify_codex_model(model, "")
    if not price:
        return None
    cached = usage.get("cache_read_tokens") or 0
    total_in = usage.get("input_tokens") or 0
    fresh_in = max(0, total_in - cached)
    out = usage.get("output_tokens") or 0
    cost = (fresh_in * price["input"] + cached * price["cache_read"] + out * price["output"]) / 1_000_000
    return round(cost, 4)


def _read_codex_models_cache() -> List[Dict[str, Any]]:
    cache_path = codex_home() / "models_cache.json"
    if not cache_path.is_file():
        return []
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    models = data.get("models") if isinstance(data, dict) else []
    results: List[Dict[str, Any]] = []
    for item in models or []:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or "").strip()
        if not slug:
            continue
        efforts = []
        for lv in item.get("supported_reasoning_levels") or []:
            if isinstance(lv, dict) and lv.get("effort"):
                efforts.append(str(lv["effort"]))
            elif isinstance(lv, str):
                efforts.append(lv)
        vis = str(item.get("visibility") or "list")
        desc = str(item.get("description") or "")
        tier, pricing = _classify_codex_model(slug, desc)
        entry: Dict[str, Any] = {
            "id": slug,
            "tier": tier,
            "visibility": vis,
            "efforts": efforts or ["low", "medium", "high", "xhigh"],
            "source": "models_cache.json",
        }
        if pricing:
            entry["pricing_usd_per_1m"] = pricing
        results.append(entry)
    return results


def _decode_jwt_exp(token: str) -> Optional[float]:
    """Decode JWT `exp` claim locally without verifying signatures or logging token contents."""
    parts = token.split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        exp = payload.get("exp") if isinstance(payload, dict) else None
        return float(exp) if isinstance(exp, (int, float)) else None
    except Exception:
        return None


def _inspect_codex_auth_file(auth_path: Path, now_epoch: Optional[float] = None) -> Tuple[bool, Optional[str]]:
    """Zero-token local expiry check on `~/.codex/auth.json` (never logs secrets)."""
    if not auth_path.is_file():
        return False, "missing ~/.codex/auth.json"
    try:
        data = json.loads(auth_path.read_text(encoding="utf-8"))
    except Exception:
        return True, None
    if not isinstance(data, dict):
        return True, None
    if str(data.get("OPENAI_API_KEY") or "").strip() or data.get("auth_mode") == "api_key":
        return True, None
    tokens = data.get("tokens")
    if not isinstance(tokens, dict):
        return True, None
    access_token = tokens.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        return True, None
    exp = _decode_jwt_exp(access_token.strip())
    if exp is None:
        return True, None
    now = time.time() if now_epoch is None else now_epoch
    remaining = exp - now
    if remaining <= 0:
        return False, "codex OAuth access_token expired; run `codex login`"
    if remaining < 1800:
        return True, "access_token_expiring_soon"
    return True, None


class CodexAdapter(BaseCLIAdapter):
    provider = "codex"
    # Codex counts the whole re-sent prefix each turn: across real runs the median
    # dispatch read ~9M cached tokens and the largest 35M, so the shared 4M line was
    # true on 8 of 10 dispatches and told the orchestrator nothing.
    cache_read_relay_threshold: int = 20_000_000

    def probe(self) -> ProbeResult:
        bin_path = self.which_binary("codex")
        if not bin_path:
            return ProbeResult(provider=self.provider, installed=False, readiness_reason="codex not found on PATH")

        rc_v, out_v, err_v = run_probe_cmd([bin_path, "--version"], timeout=5.0)
        version = (out_v or err_v).strip().splitlines()[0] if (out_v or err_v).strip() else None

        _, out_h, err_h = run_probe_cmd([bin_path, "exec", "--help"], timeout=6.0)
        help_text = (out_h or "") + "\n" + (err_h or "")

        default_model, default_effort, profiles = _read_codex_config_defaults()
        cached_models = _read_codex_models_cache()
        visible_models = [m for m in cached_models if m.get("visibility") != "hide"]
        if not visible_models and cached_models:
            visible_models = cached_models
        if not visible_models:
            visible_models = [{"id": default_model or "default", "efforts": ["low", "medium", "high", "xhigh"], "source": "config_fallback"}]

        all_efforts: List[str] = []
        for m in visible_models:
            for e in m.get("efforts") or []:
                if e not in all_efforts:
                    all_efforts.append(e)

        ch = codex_home()
        auth_file = ch / "auth.json"
        has_env_key = bool(os.environ.get("OPENAI_API_KEY", "").strip())
        auth_warning: Optional[str] = None
        if has_env_key:
            auth_ok = True
            auth_mode = "env:OPENAI_API_KEY"
            auth_fail_reason = None
        elif auth_file.is_file():
            auth_ok, auth_note = _inspect_codex_auth_file(auth_file)
            auth_mode = "auth.json"
            auth_fail_reason = auth_note if not auth_ok else None
            auth_warning = auth_note if auth_ok and auth_note else None
        else:
            auth_ok = False
            auth_mode = "unconfigured"
            auth_fail_reason = "missing ~/.codex/auth.json or OPENAI_API_KEY"
        reason = f"config_default={default_model or 'unset'}; effort={default_effort or 'unset'}"
        if profiles:
            reason += f"; profiles={','.join(profiles)}"
        if auth_warning:
            reason += f"; auth_warning={auth_warning}"

        return ProbeResult(
            provider=self.provider,
            installed=True,
            binary_path=bin_path,
            version=version,
            ready=auth_ok,
            readiness_reason=reason if auth_ok else (auth_fail_reason or "missing ~/.codex/auth.json or OPENAI_API_KEY"),
            auth_mode=auth_mode,
            default_model=default_model or "default",
            available_models=visible_models,
            supported_efforts=all_efforts or ["low", "medium", "high", "xhigh"],
            profiles=profiles,
            capabilities={
                "sandbox_modes": ["read-only", "workspace-write", "danger-full-access"],
                "worktree_flag": "--worktree" in help_text,
                "output_schema": "--output-schema" in help_text,
                "output_last_message": "--output-last-message" in help_text,
                "review_subcommand": True,
                "json_stream": True,
                "resume": True,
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
        effort_val = effort or "medium"
        sandbox_val = "read-only" if readonly else (sandbox or "workspace-write")
        model_val = (model or "").strip()
        use_model: Optional[str] = None
        if model_val and model_val != "default":
            use_model = model_val

        meta: Dict[str, Any] = {
            "preset": "codex",
            "resume": resume_id,
            "profile_applied": None,
            "profile_warning": None,
            "sandbox": sandbox_val,
            "model_applied": use_model or "default(config.toml)",
            "effort": effort_val,
            "readonly": readonly,
        }

        # exec owns the workspace and permission flags, including for resumed turns.
        cmd = ["codex", "exec", "-C", str(workspace), "-s", sandbox_val]
        if sandbox_val == "workspace-write":
            for root in dict.fromkeys([str(run_dir), *(extra_add_dirs or [])]):
                cmd.extend(["--add-dir", root])
        if not codex_proxy_already_enabled():
            cmd.extend(["-c", "features.respect_system_proxy=true"])

        chosen_profile = (profile if profile is not None else role_cfg.get("default_profile") or "").strip()
        if chosen_profile:
            if codex_profile_exists(chosen_profile):
                cmd.extend(["-p", chosen_profile])
                meta["profile_applied"] = chosen_profile
            else:
                meta["profile_warning"] = (
                    f"Codex profile '{chosen_profile}' not found under {codex_home()}/{chosen_profile}.config.toml "
                    f"or config.toml."
                )

        if resume_id:
            cmd.extend(["resume", resume_id])
        cmd.extend(["--skip-git-repo-check", "--json", "-c", f"model_reasoning_effort={effort_val}"])
        final_output = (extra_config or {}).get("output_last_message")
        if final_output:
            cmd.extend(["-o", str(final_output)])
        if use_model:
            cmd.extend(["-m", use_model])
        if ephemeral:
            cmd.append("--ephemeral")
        cmd.append("--")
        cmd.append(prompt_text)
        return cmd, meta

    def extract_activity(self, raw_line: str) -> Tuple[List[str], Optional[str], Optional[str]]:
        milestones: List[str] = []
        action: Optional[str] = None
        cmd_key: Optional[str] = None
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

        mtype = obj.get("type")
        # Count each Codex command/file_change once on `item.completed` (never double-count `item.started`).
        if mtype == "item.completed":
            item = obj.get("item", {})
            if not isinstance(item, dict):
                return [], None, None
            itype = item.get("type")
            if itype == "agent_message":
                txt = item.get("text") or item.get("message") or ""
                if isinstance(txt, str):
                    for ln in txt.splitlines():
                        t = ln.strip()
                        if t.startswith("[MILESTONE]"):
                            milestones.append(t)
            elif itype in ("command_execution", "CommandExecution"):
                raw_cmd = item.get("command")
                cmd_str = (" ".join(str(x) for x in raw_cmd) if isinstance(raw_cmd, list) else str(raw_cmd or "")).strip()
                lines = cmd_str.splitlines()
                snippet = lines[-1].strip()[:100] if lines else ""
                action = f"Bash: {snippet}" if snippet else "Bash"
                if cmd_str:
                    norm_cmd = re.sub(r"\s+", " ", cmd_str)
                    cmd_key = "bash:" + hashlib.sha1(norm_cmd.encode("utf-8", errors="replace")).hexdigest()[:16]
                else:
                    cmd_key = None
            elif itype in ("file_change", "FileChange"):
                action = "Edit files"
        return milestones, action, cmd_key

    def read_result(self, log_path: Path, final_path: Optional[Path], model: Optional[str] = None):
        thread_id = last_milestone = usage = None
        turn_status = "incomplete"
        if log_path.is_file():
            with log_path.open(encoding="utf-8", errors="replace") as log:
                for line in log:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    kind = event.get("type")
                    if kind == "thread.started":
                        thread_id = event.get("thread_id")
                    elif kind == "turn.started":
                        turn_status, usage = "incomplete", None
                    elif kind == "turn.failed":
                        turn_status = "failed"
                    elif kind == "turn.completed":
                        turn_status = "completed"
                        raw = event.get("usage") or {}
                        usage = {
                            "input_tokens": raw.get("input_tokens"),
                            "cache_read_tokens": raw.get("cached_input_tokens"),
                            "cache_creation_tokens": raw.get("cache_write_input_tokens"),
                            "output_tokens": raw.get("output_tokens"),
                            "reasoning_output_tokens": raw.get("reasoning_output_tokens"),
                        }
                    elif kind == "item.completed":
                        item = event.get("item") or {}
                        if item.get("type") == "agent_message":
                            for msg in (item.get("text") or "").splitlines():
                                if msg.strip().startswith("[MILESTONE]"):
                                    last_milestone = msg.strip()
        final = None
        if turn_status == "completed" and final_path and final_path.is_file():
            final = final_path.read_text(encoding="utf-8", errors="replace").strip() or None
        if usage is not None:
            usage["cost_usd_estimated"] = _estimate_cost_usd(model, usage)
        return thread_id, last_milestone, final, usage, turn_status

    def summarize_log(self, log_path: Path):
        return self.read_result(log_path, log_path.with_suffix(".last.md"))[:4]
