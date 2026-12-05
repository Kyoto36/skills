#!/usr/bin/env python3
"""OpenAI Codex CLI adapter (`codex exec` / `codex exec resume`), with models_cache introspection."""

from __future__ import annotations

import json
import os
import re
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


class CodexAdapter(BaseCLIAdapter):
    provider = "codex"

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
        auth_ok = (ch / "auth.json").is_file() or bool(os.environ.get("OPENAI_API_KEY", "").strip())
        reason = f"config_default={default_model or 'unset'}; effort={default_effort or 'unset'}"
        if profiles:
            reason += f"; profiles={','.join(profiles)}"

        return ProbeResult(
            provider=self.provider,
            installed=True,
            binary_path=bin_path,
            version=version,
            ready=auth_ok,
            readiness_reason=reason if auth_ok else "missing ~/.codex/auth.json or OPENAI_API_KEY",
            auth_mode="auth.json" if (ch / "auth.json").is_file() else ("env:OPENAI_API_KEY" if auth_ok else "unconfigured"),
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

        if resume_id:
            # Strict codex exec resume compatibility: never pass -C, --add-dir, -s, --approve-for-me, -p.
            cmd: List[str] = [
                "codex",
                "exec",
                "resume",
                resume_id,
                "--skip-git-repo-check",
                "--json",
                "-c",
                f"model_reasoning_effort={effort_val}",
                "-c",
                f'sandbox_mode="{sandbox_val}"',
            ]
            if sandbox_val == "workspace-write":
                cmd.extend(["-c", f"sandbox_workspace_write.writable_roots={json.dumps([str(run_dir)])}"])
            if not codex_proxy_already_enabled():
                cmd.extend(["-c", "features.respect_system_proxy=true"])
            if use_model:
                cmd.extend(["-m", use_model])
            cmd.append("--")
            cmd.append(prompt_text)
            return cmd, meta

        cmd = [
            "codex",
            "exec",
            "-C",
            str(workspace),
            "--add-dir",
            str(run_dir),
            "--skip-git-repo-check",
            "--json",
            "-s",
            sandbox_val,
            "-c",
            f"model_reasoning_effort={effort_val}",
        ]
        if not readonly:
            for extra in extra_add_dirs or []:
                cmd.extend(["--add-dir", extra])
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
                    f"or config.toml; omitted -p."
                )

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
        if mtype in ("item.started", "item.completed"):
            item = obj.get("item", {})
            if not isinstance(item, dict):
                return [], None, None
            itype = item.get("type")
            if itype == "agent_message" and mtype == "item.completed":
                txt = item.get("text") or item.get("message") or ""
                if isinstance(txt, str):
                    for ln in txt.splitlines():
                        t = ln.strip()
                        if t.startswith("[MILESTONE]"):
                            milestones.append(t)
            elif itype in ("command_execution", "CommandExecution"):
                raw_cmd = item.get("command")
                cmd_str = " ".join(str(x) for x in raw_cmd) if isinstance(raw_cmd, list) else str(raw_cmd or "")
                lines = cmd_str.strip().splitlines()
                snippet = lines[-1].strip()[:100] if lines else ""
                action = f"Bash: {snippet}" if snippet else "Bash"
                cmd_key = snippet[:80] if snippet else None
            elif itype in ("file_change", "FileChange"):
                action = "Edit files"
        return milestones, action, cmd_key

    def summarize_log(self, log_path: Path) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[Dict[str, Any]]]:
        thread_id: Optional[str] = None
        last_milestone: Optional[str] = None
        last_assistant: Optional[str] = None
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
                if not thread_id and isinstance(obj.get("thread_id"), str):
                    thread_id = obj["thread_id"]
                mtype = obj.get("type")
                if mtype == "item.completed":
                    item = obj.get("item", {})
                    if isinstance(item, dict) and item.get("type") == "agent_message":
                        txt = item.get("text") or item.get("message") or ""
                        if isinstance(txt, str) and txt.strip():
                            last_assistant = txt.strip()
                            for ln in txt.splitlines():
                                if ln.strip().startswith("[MILESTONE]"):
                                    last_milestone = ln.strip()
                elif mtype == "turn.completed" and isinstance(obj.get("usage"), dict):
                    cu = obj["usage"]
                    usage_summary = {
                        "input_tokens": cu.get("input_tokens"),
                        "cache_read_tokens": cu.get("cached_input_tokens"),
                        "cache_creation_tokens": cu.get("cache_write_input_tokens"),
                        "output_tokens": cu.get("output_tokens"),
                        "reasoning_output_tokens": cu.get("reasoning_output_tokens"),
                    }
        return thread_id, last_milestone, last_assistant, usage_summary
