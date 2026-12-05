#!/usr/bin/env python3
"""Claude Code CLI adapter (`claude -p`), with v1.0.0 `--bare` & `--restricted` support."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .base import BaseCLIAdapter, ProbeResult, run_probe_cmd


# Verified on claude 2.1.332: a plain `Bash(git commit *)` list is bypassed by
# `git -C <dir> commit` and `git -c k=v commit`, so every write verb also gets
# wildcard forms covering global options placed before it.
_GIT_WRITE_VERBS = (
    "commit", "push", "stash", "reset", "checkout", "restore", "switch", "clean",
    "rebase", "merge", "cherry-pick", "revert", "branch", "worktree", "tag", "am", "apply",
)
DEFAULT_GIT_DISALLOWED = ",".join(
    f"Bash(git {infix}{verb}*)" for verb in _GIT_WRITE_VERBS for infix in ("", "* ", "* * ", "*")
)

READONLY_DISALLOWED = "Edit,Write,NotebookEdit,EnterWorktree,ExitWorktree"
# `--restricted` removes Bash outright, which leaves a reviewer unable to run `git diff`.
# Naming the tools brings Bash back; the allow-list keeps it to read-only inspection.
READONLY_TOOLS = "Read,Grep,Glob,Bash"
READONLY_ALLOWED_TOOLS = (
    "Bash(git diff *),Bash(git diff),Bash(git show *),Bash(git status *),Bash(git status),"
    "Bash(git log *),Bash(git ls-files *),Bash(rg *),Bash(sed -n *),Bash(wc *)"
)
# Standard (non-bare) mode otherwise exposes Task/Cron*/Workflow/DesignSync and friends.
STANDARD_TOOLS = "Bash,Edit,Read,Write,Grep,Glob"
# `--bare` pins the tool set to exactly these; `--tools` can narrow it but never widen it.
BARE_TOOLSET = ("Bash", "Edit", "Read")
# Host-injected variables that make a nested `claude` pick the wrong provider or auth.
HOST_ENV_PREFIXES = ("CLAUDE_CODE_",)
HOST_ENV_EXACT = ("CLAUDECODE", "CLAUDE_EFFORT", "CLAUDE_PID", "CLAUDE_AGENT_SDK_VERSION",
                  "CLAUDE_AGENT_SDK_MCP_NO_PREFIX", "CLAUDE_CHROME_CLASSIFIER_FLOOR")
# Genuine provider switches survive the scrub when the user really set them.
HOST_ENV_KEEP = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
# `--bare` reads auth only from real environment variables (or apiKeyHelper), never
# from a `--settings` env block, so the dispatcher must export these itself.
AUTH_ENV_KEYS = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
                 "ANTHROPIC_CUSTOM_HEADERS")
# `--bare` skips CLAUDE.md auto-discovery and never reads AGENTS.md in any mode.
AGENTS_FILES = ("AGENTS.md", "CLAUDE.md")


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
    """True when `--bare` can authenticate.

    A `--settings` env block does NOT authenticate bare mode on its own, but
    `build_env()` promotes those values to real environment variables, so a token
    recorded there still counts.
    """
    env_block = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        if os.environ.get(key, "").strip():
            return True, f"env:{key}"
        if str(env_block.get(key) or "").strip():
            return True, f"settings:{key}"
    if str(settings.get("apiKeyHelper") or "").strip():
        return True, "settings:apiKeyHelper"
    if os.environ.get("CLAUDE_CODE_USE_BEDROCK") or os.environ.get("CLAUDE_CODE_USE_VERTEX"):
        return True, "cloud_provider"
    return False, None


def _model_tier(model_id: str) -> str:
    """Rough cost/capability tier. Pricing is deliberately not asserted here: the
    local history exposes names, not rates, and a gateway can bill its own."""
    mid = model_id.lower()
    if "haiku" in mid:
        return "fast"
    if "opus" in mid or "mythos" in mid:
        return "flagship"
    return "balanced"


def _summarize_denials(raw: Any, limit: int = 12) -> List[Dict[str, str]]:
    """Compact `result.permission_denials` into tool + first command/path."""
    out: List[Dict[str, str]] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        inp = item.get("tool_input") if isinstance(item.get("tool_input"), dict) else {}
        target = str(inp.get("command") or inp.get("file_path") or inp.get("path") or "")
        out.append({"tool": str(item.get("tool_name") or "?"), "target": target[:160]})
        if len(out) >= limit:
            break
    return out


def _agents_context_files(workspace: str, extra_dirs: Optional[List[str]] = None) -> List[str]:
    """Repo instruction files to inject; `--bare` reads neither AGENTS.md nor CLAUDE.md."""
    found: List[str] = []
    for root in [workspace, *(extra_dirs or [])]:
        if not root:
            continue
        base = Path(root).expanduser()
        for name in AGENTS_FILES:
            candidate = base / name
            if candidate.is_file() and str(candidate) not in found:
                found.append(str(candidate))
    return found


def _scan_recent_claude_models(max_files: int = 15) -> List[str]:
    """Zero-token discovery of exact model names used on this machine, most recent first."""
    proj_dir = _claude_dir() / "projects"
    if not proj_dir.is_dir():
        return []
    found: Dict[str, None] = {}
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
                        found.setdefault(m, None)
        except Exception:
            continue
    # Insertion order follows file mtime, so the first entry is the most recently used
    # model rather than whichever name happens to sort first.
    return list(found)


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

        efforts = ["low", "medium", "high", "xhigh", "max"]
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
        for mid in observed_models:
            entry: Dict[str, Any] = {"id": mid, "tier": _model_tier(mid), "source": "local_history", "efforts": efforts}
            available_models.append(entry)
            seen_ids.add(mid)
        for alias in ("sonnet", "opus", "haiku", "fable"):
            if not any(alias in x for x in seen_ids):
                available_models.append(
                    {"id": alias, "tier": _model_tier(alias), "source": "alias_fallback", "efforts": efforts}
                )

        # Readiness. On macOS an OAuth login lives in the keychain, not in a file, so
        # absence of ~/.claude/.credentials.json proves nothing either way.
        oauth_creds = (_claude_dir() / ".credentials.json").is_file()
        ready = bool(has_token or oauth_creds or settings_path is not None)
        auth_mode = token_src or ("oauth_or_settings" if ready else "unconfigured")
        reason_parts = []
        if base_url:
            reason_parts.append(f"gateway={base_url}")
        if has_token and supports_bare:
            reason_parts.append("bare=ready(auth_exported_to_child_env)")
        elif supports_bare and not has_token:
            reason_parts.append("bare=skipped(no_api_token,fallback_standard)")
        if hook_count:
            reason_parts.append(f"hooks={hook_count}(not_loaded:no_user_settings_passed)")
        host_vars = sorted(k for k in os.environ if k == "CLAUDECODE" or k.startswith("CLAUDE_CODE_"))
        if host_vars:
            reason_parts.append(f"host_env_scrubbed={len(host_vars)}")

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
                "bare_toolset": list(BARE_TOOLSET),
                "safe_mode": "--safe-mode" in help_text,
                "restricted_readonly": supports_restricted,
                "readonly_toolset": READONLY_TOOLS.split(","),
                "system_prompt_snapshot": supports_snapshot,
                "max_budget_usd": supports_max_budget,
                "append_system_prompt_file": run_probe_cmd([bin_path, "--append-system-prompt-file"], timeout=5.0)[2]
                .find("argument missing") >= 0,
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

        # `build_env()` exports auth, so a `--settings` file is only ever needed for
        # apiKeyHelper; passing the user's full settings.json would also re-arm every
        # hook (verified: --restricted and --bare otherwise run none of them).
        needs_settings_file = bool(settings_path and str(settings.get("apiKeyHelper") or "").strip())
        toolset = None

        if readonly:
            # --restricted removes Bash (and so `git diff`); --tools names it back and
            # --allowedTools keeps it to read-only inspection commands.
            cmd.append("--restricted")
            if needs_settings_file:
                cmd.extend(["--settings", str(settings_path)])
            cmd.extend(["--permission-prompts", "none"])
            toolset = READONLY_TOOLS
            cmd.extend(["--tools", toolset])
            allow = READONLY_ALLOWED_TOOLS if not allowed_tools else f"{READONLY_ALLOWED_TOOLS},{allowed_tools}"
            cmd.extend(["--allowedTools", allow])
            disallowed = READONLY_DISALLOWED if not disallowed_tools else f"{READONLY_DISALLOWED},{disallowed_tools}"
            cmd.extend(["--disallowedTools", disallowed])
            perm_mode = "restricted_readonly"
        else:
            if use_bare:
                cmd.append("--bare")
                if needs_settings_file:
                    cmd.extend(["--settings", str(settings_path)])
                # --bare pins the tool set to Bash/Edit/Read and --tools cannot widen it.
                toolset = ",".join(BARE_TOOLSET)
            else:
                cmd.extend(["--disable-slash-commands", "--no-chrome"])
                toolset = STANDARD_TOOLS
                cmd.extend(["--tools", toolset])
            cmd.extend(["--exclude-dynamic-system-prompt-sections", "--system-prompt-snapshot", "on"])
            perm_mode = permission_mode or "bypassPermissions"
            disallowed = DEFAULT_GIT_DISALLOWED if not disallowed_tools else f"{DEFAULT_GIT_DISALLOWED},{disallowed_tools}"
            cmd.extend(["--permission-mode", perm_mode, "--disallowedTools", disallowed])

        # Neither mode discovers AGENTS.md, and --bare also skips CLAUDE.md, so the
        # repo's own rules have to be injected explicitly.
        # Only the repo being worked in: a dependency repo's rules would bloat the
        # fixed prefix without governing what this officer may change.
        agents_files = _agents_context_files(workspace)
        for ctx in agents_files:
            cmd.extend(["--append-system-prompt-file", ctx])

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
        # The prompt goes in on stdin: a handoff carrying a full diff can exceed ARG_MAX,
        # and an argv prompt is world-readable in `ps`.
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
            "toolset": toolset,
            "context_files": agents_files,
            "prompt_via_stdin": True,
        }
        return cmd, meta

    def build_env(self, base_env: Dict[str, str], *, readonly: bool = False) -> Dict[str, str]:
        """Scrub host-injected CLAUDE_CODE_* vars and export auth for `--bare`.

        A nested `claude` started from inside Claude Code inherits the host's provider
        wiring and fails with "Not logged in"; `--bare` also reads auth only from real
        environment variables, never from a `--settings` env block.
        """
        env = {
            key: value
            for key, value in base_env.items()
            if (key in HOST_ENV_KEEP and str(value).strip())
            or not (key in HOST_ENV_EXACT or any(key.startswith(p) for p in HOST_ENV_PREFIXES))
        }
        _, settings = _load_claude_settings()
        settings_env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
        for key in AUTH_ENV_KEYS:
            value = str(settings_env.get(key) or "").strip()
            if value:
                env[key] = value
        return env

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
                        # Under `--permission-prompts none` a blocked tool call fails
                        # silently; without these the orchestrator cannot tell that an
                        # officer was fenced off mid-task.
                        "result_subtype": obj.get("subtype"),
                        "is_error": bool(obj.get("is_error")),
                        "permission_denials": _summarize_denials(obj.get("permission_denials")),
                    }
        return session_id, last_milestone, (result_text or last_assistant), usage_summary
