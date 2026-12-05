#!/usr/bin/env python3
"""Claude Code CLI adapter (`claude -p`), with v1.0.0 `--bare` & `--restricted` support."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .base import BaseCLIAdapter, ProbeResult, run_probe_cmd


DEFAULT_GIT_DISALLOWED = (
    "Bash(git commit *),Bash(git push *),Bash(git stash),"
    "Bash(git stash push *),Bash(git stash save *),Bash(git stash pop *),Bash(git stash drop *),"
    "Bash(git reset *),Bash(git checkout -- *),Bash(git restore *),Bash(git clean -f*)"
)

READONLY_DISALLOWED = "Edit,Write,NotebookEdit,EnterWorktree,ExitWorktree"


def _claude_dir() -> Path:
    return Path.home() / ".claude"


def _load_claude_settings() -> Tuple[Optional[Path], Dict[str, Any]]:
    settings_path = _claude_dir() / "settings.json"
    if not settings_path.is_file():
        return None, {}
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
        return settings_path, (data if isinstance(data, dict) else {})
    except Exception:
        return settings_path, {}


def _has_api_token(settings: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
    env_block = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        if os.environ.get(key, "").strip():
            return True, f"env:{key}"
        if str(env_block.get(key) or "").strip():
            return True, f"settings:{key}"
    if os.environ.get("CLAUDE_CODE_USE_BEDROCK") or os.environ.get("CLAUDE_CODE_USE_VERTEX"):
        return True, "cloud_provider"
    return False, None


def _scan_recent_claude_models(max_files: int = 15) -> List[str]:
    """Zero-token discovery of exact canonical model names actually used on this machine."""
    proj_dir = _claude_dir() / "projects"
    if not proj_dir.is_dir():
        return []
    found: set[str] = set()
    try:
        candidates = sorted(
            proj_dir.rglob("*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:max_files]
    except OSError:
        return []
    for fp in candidates:
        try:
            with fp.open("r", encoding="utf-8", errors="ignore") as fh:
                for idx, ln in enumerate(fh):
                    if idx >= 100:
                        break
                    if '"model"' not in ln:
                        continue
                    obj = json.loads(ln)
                    m = obj.get("model") or (obj.get("message") or {}).get("model")
                    if isinstance(m, str) and m and not m.startswith("<"):
                        found.add(m)
        except Exception:
            continue
    return sorted(found)


class ClaudeAdapter(BaseCLIAdapter):
    provider = "claude"

    def probe(self) -> ProbeResult:
        bin_path = self.which_binary("claude")
        if not bin_path:
            return ProbeResult(provider=self.provider, installed=False, readiness_reason="claude not found on PATH")

        rc_v, out_v, err_v = run_probe_cmd([bin_path, "--version"], timeout=5.0)
        version = (out_v or err_v).strip().splitlines()[0] if (out_v or err_v).strip() else None

        rc_h, out_h, err_h = run_probe_cmd([bin_path, "--help"], timeout=6.0)
        help_text = (out_h or "") + "\n" + (err_h or "")

        supports_bare = "--bare" in help_text
        supports_restricted = "--restricted" in help_text
        supports_snapshot = "--system-prompt-snapshot" in help_text
        supports_max_budget = "--max-budget-usd" in help_text

        efforts = ["low", "medium", "high"]
        m_eff = re.search(r"--effort\s+<level>.*?\(([^)]+)\)", help_text, re.S)
        if m_eff:
            parsed = [x.strip() for x in m_eff.group(1).split(",") if x.strip()]
            if parsed:
                efforts = parsed

        settings_path, settings = _load_claude_settings()
        has_token, token_src = _has_api_token(settings)
        base_url = (settings.get("env") or {}).get("ANTHROPIC_BASE_URL") if isinstance(settings.get("env"), dict) else None
        hook_count = sum(len(v) for v in (settings.get("hooks") or {}).values() if isinstance(v, list)) if isinstance(settings.get("hooks"), dict) else 0

        observed_models = _scan_recent_claude_models()
        # Combine exact observed models + stable aliases if none observed yet
        available_models: List[Dict[str, Any]] = []
        seen_ids = set()
        price_by_tier = {
            "fast": None,
            "balanced": {"input": 2.0, "output": 10.0, "cache_read": 0.10},
            "flagship": {"input": 4.0, "output": 20.0, "cache_read": 0.20},
        }
        for mid in observed_models:
            tier = "flagship" if "opus" in mid else ("fast" if "haiku" in mid else "balanced")
            entry: Dict[str, Any] = {"id": mid, "tier": tier, "source": "local_history", "efforts": efforts}
            if price_by_tier.get(tier):
                entry["pricing_usd_per_1m"] = price_by_tier[tier]
            available_models.append(entry)
            seen_ids.add(mid)
        for alias, tier in (("sonnet", "balanced"), ("opus", "flagship"), ("haiku", "fast")):
            if not any(alias in x for x in seen_ids):
                entry = {"id": alias, "tier": tier, "source": "alias_fallback", "efforts": efforts}
                if price_by_tier.get(tier):
                    entry["pricing_usd_per_1m"] = price_by_tier[tier]
                available_models.append(entry)

        # Determine readiness
        oauth_creds = (_claude_dir() / ".credentials.json").is_file()
        ready = bool(has_token or oauth_creds or settings_path is not None)
        auth_mode = token_src or ("oauth_or_settings" if ready else "unconfigured")
        reason_parts = []
        if base_url:
            reason_parts.append(f"gateway={base_url}")
        if has_token and supports_bare:
            reason_parts.append("bare=ready")
        elif supports_bare and not has_token:
            reason_parts.append("bare=skipped(no_api_token,fallback_safe_mode)")
        if hook_count:
            reason_parts.append(f"hooks={hook_count}(bypassed_in_bare)")

        return ProbeResult(
            provider=self.provider,
            installed=True,
            binary_path=bin_path,
            version=version,
            ready=ready,
            readiness_reason="; ".join(reason_parts) or ("ok" if rc_v == 0 else "check auth"),
            auth_mode=auth_mode,
            default_model=observed_models[0] if observed_models else "sonnet",
            available_models=available_models,
            supported_efforts=efforts,
            capabilities={
                "bare": supports_bare and has_token,
                "safe_mode": "--safe-mode" in help_text,
                "restricted_readonly": supports_restricted,
                "system_prompt_snapshot": supports_snapshot,
                "max_budget_usd": supports_max_budget,
                "stream_json": True,
                "resume": True,
                "worktree_flag": "-w" in help_text or "--worktree" in help_text,
                "settings_path": str(settings_path) if settings_path else None,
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
        settings_path, settings = _load_claude_settings()
        has_token, _ = _has_api_token(settings)
        # v1.0.0 default: slim_bare_mode=True (auto-falls back to --safe-mode when no API token)
        bare_pref = role_cfg.get("slim_bare_mode", True)
        use_bare = bool(bare_pref and has_token)

        cmd: List[str] = [
            "claude",
            "-p",
            "--verbose",
            "--output-format",
            "stream-json",
        ]

        if readonly:
            # Empirically verified on claude 2.1.332: --restricted + --disallowedTools strips Bash/Edit/Write
            cmd.append("--restricted")
            if use_bare and settings_path:
                # Note: --restricted uses settings unless bare; combine with --settings when token is needed
                cmd.extend(["--settings", str(settings_path)])
            elif settings_path and has_token:
                cmd.extend(["--settings", str(settings_path)])
            cmd.extend(["--permission-prompts", "none"])
            disallowed = READONLY_DISALLOWED if not disallowed_tools else f"{READONLY_DISALLOWED},{disallowed_tools}"
            cmd.extend(["--disallowedTools", disallowed])
            perm_mode = "restricted_readonly"
        else:
            if use_bare:
                cmd.append("--bare")
                if settings_path:
                    cmd.extend(["--settings", str(settings_path)])
            else:
                cmd.extend(["--disable-slash-commands", "--no-chrome"])
            cmd.extend(["--exclude-dynamic-system-prompt-sections", "--system-prompt-snapshot", "on"])
            perm_mode = permission_mode or "bypassPermissions"
            disallowed = DEFAULT_GIT_DISALLOWED if not disallowed_tools else f"{DEFAULT_GIT_DISALLOWED},{disallowed_tools}"
            cmd.extend(["--permission-mode", perm_mode, "--disallowedTools", disallowed])

        if autocompact:
            cmd.extend(["--autocompact", autocompact])
        # Intentionally omit --no-session-persistence with stream-json (Claude Code 2.1.x hang bug).
        if resume_id:
            cmd.extend(["--resume", resume_id])
        if model and model != "default":
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])
        if allowed_tools and not readonly:
            cmd.extend(["--allowedTools", allowed_tools])
        if max_budget_usd is not None and max_budget_usd > 0:
            cmd.extend(["--max-budget-usd", str(max_budget_usd)])

        cmd.extend(["--add-dir", str(run_dir)])
        for extra in extra_add_dirs or []:
            cmd.extend(["--add-dir", extra])
        cmd.append("--")
        cmd.append(prompt_text)

        meta = {
            "preset": "claude",
            "resume": resume_id,
            "profile_applied": "bare" if use_bare else "standard",
            "profile_warning": None if (use_bare or not bare_pref) else "No ANTHROPIC API token detected; omitted --bare to preserve OAuth login.",
            "sandbox": "read-only" if readonly else perm_mode,
            "permission_mode": perm_mode,
            "model_applied": model or "default",
            "effort": effort,
            "bare_mode": use_bare,
            "readonly": readonly,
        }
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
        if not isinstance(obj, dict) or obj.get("type") != "assistant":
            return [], None, None

        for blk in obj.get("message", {}).get("content", []):
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type")
            if btype == "text":
                for ln in str(blk.get("text", "")).splitlines():
                    t = ln.strip()
                    if t.startswith("[MILESTONE]"):
                        milestones.append(t)
            elif btype == "tool_use":
                tname = str(blk.get("name") or "Tool")
                inp = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                if tname == "Bash":
                    lines = str(inp.get("command") or "").strip().splitlines()
                    snippet = lines[0].strip()[:100] if lines else ""
                    action = f"Bash: {snippet}" if snippet else "Bash"
                    cmd_key = snippet[:80] if snippet else None
                elif "file_path" in inp or "path" in inp:
                    fp = str(inp.get("file_path") or inp.get("path") or "")
                    short_fp = "/".join(Path(fp).parts[-2:]) if fp else ""
                    action = f"{tname}: {short_fp}" if short_fp else tname
                else:
                    action = tname
        return milestones, action, cmd_key

    def detect_result_seen(self, raw_line: str) -> Optional[bool]:
        s = raw_line.strip()
        if not s.startswith("{"):
            return None
        try:
            obj = json.loads(s)
        except Exception:
            return None
        if isinstance(obj, dict) and obj.get("type") == "result":
            return bool(obj.get("is_error"))
        return None

    def summarize_log(self, log_path: Path) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[Dict[str, Any]]]:
        session_id: Optional[str] = None
        last_milestone: Optional[str] = None
        last_assistant: Optional[str] = None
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
                if not session_id and isinstance(obj.get("session_id"), str):
                    session_id = obj["session_id"]
                mtype = obj.get("type")
                if mtype == "assistant":
                    chunks: List[str] = []
                    for blk in obj.get("message", {}).get("content", []):
                        if isinstance(blk, dict) and blk.get("type") == "text":
                            txt = str(blk.get("text", "")).strip()
                            if txt:
                                chunks.append(txt)
                                for ln in txt.splitlines():
                                    if ln.strip().startswith("[MILESTONE]"):
                                        last_milestone = ln.strip()
                    if chunks:
                        last_assistant = "\n".join(chunks)
                elif mtype == "result":
                    rtxt = obj.get("result")
                    if isinstance(rtxt, str) and rtxt.strip():
                        result_text = rtxt.strip()
                    u = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
                    mu = obj.get("modelUsage") if isinstance(obj.get("modelUsage"), dict) else {}
                    canonical_models: List[str] = []
                    context_window: Optional[int] = None
                    thinking_tokens = 0
                    for m_key, m_val in mu.items():
                        if isinstance(m_val, dict):
                            canonical_models.append(str(m_val.get("canonicalModel") or m_key))
                            if context_window is None and isinstance(m_val.get("contextWindow"), int):
                                context_window = m_val["contextWindow"]
                            if isinstance(m_val.get("thinkingTokens"), int):
                                thinking_tokens += m_val["thinkingTokens"]
                    usage_summary = {
                        "num_turns": obj.get("num_turns"),
                        "input_tokens": u.get("input_tokens"),
                        "cache_creation_tokens": u.get("cache_creation_input_tokens"),
                        "cache_read_tokens": u.get("cache_read_input_tokens"),
                        "output_tokens": u.get("output_tokens"),
                        "thinking_tokens": thinking_tokens or (u.get("output_tokens_details") or {}).get("thinking_tokens"),
                        "canonical_models": canonical_models or None,
                        "context_window": context_window,
                        "cost_usd": round(float(obj["total_cost_usd"]), 4)
                        if isinstance(obj.get("total_cost_usd"), (int, float))
                        else None,
                    }
        return session_id, last_milestone, (result_text or last_assistant), usage_summary
