#!/usr/bin/env python3
"""Base interface and shared helpers for `requirement-delivery` CLI adapters."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


RETRY_SIGNAL_RE = re.compile(
    r"(?:Reconnecting\s+\d+/\d+|api_retry|overloaded_error|HTTP\s+503|status\s+503|rate_limit_error)",
    re.I,
)


def detect_proxy_env() -> bool:
    for key in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        if os.environ.get(key, "").strip():
            return True
    return False


def run_probe_cmd(argv: List[str], timeout: float = 6.0) -> Tuple[int, str, str]:
    """Run a quick read-only introspection command with stdin closed."""
    try:
        res = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        return res.returncode, (res.stdout or ""), (res.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except OSError as exc:
        return 127, "", str(exc)


@dataclass
class ProbeResult:
    provider: str
    installed: bool
    binary_path: Optional[str] = None
    version: Optional[str] = None
    ready: bool = False
    readiness_reason: str = ""
    auth_mode: Optional[str] = None
    default_model: Optional[str] = None
    available_models: List[Dict[str, Any]] = field(default_factory=list)
    supported_efforts: List[str] = field(default_factory=list)
    profiles: List[str] = field(default_factory=list)
    capabilities: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "installed": self.installed,
            "binary_path": self.binary_path,
            "version": self.version,
            "ready": self.ready,
            "readiness_reason": self.readiness_reason,
            "auth_mode": self.auth_mode,
            "default_model": self.default_model,
            "available_models": self.available_models,
            "supported_efforts": self.supported_efforts,
            "profiles": self.profiles,
            "capabilities": self.capabilities,
        }


class BaseCLIAdapter:
    """Common contract for all headless CLI providers."""

    provider: str = "base"
    # Cumulative `cache_read_tokens` at which a fresh session is worth suggesting.
    # Providers differ by an order of magnitude in how they report this, so one shared
    # number would either never fire or fire on every dispatch.
    cache_read_relay_threshold: int = 4_000_000

    def probe(self) -> ProbeResult:
        raise NotImplementedError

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
        raise NotImplementedError

    def build_env(self, base_env: Dict[str, str], *, readonly: bool = False) -> Dict[str, str]:
        """Environment for the child process; by default the dispatcher's own."""
        return dict(base_env)

    def extract_activity(self, raw_line: str) -> Tuple[List[str], Optional[str], Optional[str]]:
        """Return (milestones, human_action, repeated_cmd_key) from a raw log line."""
        line = raw_line.strip()
        if line.startswith("[MILESTONE]"):
            return [line], None, None
        return [], None, None

    def detect_result_seen(self, raw_line: str) -> Optional[bool]:
        """Return None if not terminal result; False if success; True if error."""
        return None

    def summarize_log(self, log_path: Path) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[Dict[str, Any]]]:
        """Return (session_or_thread_id, last_milestone, final_message, usage_summary)."""
        if not log_path.is_file():
            return None, None, None, None
        text = log_path.read_text(encoding="utf-8", errors="replace").strip()
        last_ms: Optional[str] = None
        for ln in text.splitlines():
            s = ln.strip()
            if s.startswith("[MILESTONE]"):
                last_ms = s
        return None, last_ms, (text or None), None

    @staticmethod
    def which_binary(name: str) -> Optional[str]:
        return shutil.which(name)
