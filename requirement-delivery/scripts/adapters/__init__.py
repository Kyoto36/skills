#!/usr/bin/env python3
"""Adapter registry for `requirement-delivery` v1.0.0."""

from __future__ import annotations

from typing import Dict, List

from .agy import AgyAdapter
from .base import BaseCLIAdapter
from .claude import ClaudeAdapter
from .codex import CodexAdapter
from .custom import CustomAdapter, GeminiAdapter


ADAPTER_REGISTRY: Dict[str, BaseCLIAdapter] = {
    "claude": ClaudeAdapter(),
    "codex": CodexAdapter(),
    "agy": AgyAdapter(),
    "gemini": GeminiAdapter(),
    "custom": CustomAdapter(),
}


def get_adapter(provider: str) -> BaseCLIAdapter:
    key = (provider or "").strip().lower()
    if key not in ADAPTER_REGISTRY:
        raise ValueError(f"Unsupported cli_provider '{provider}'. Available: {', '.join(sorted(ADAPTER_REGISTRY))}")
    return ADAPTER_REGISTRY[key]


def list_builtin_providers() -> List[str]:
    return ["claude", "codex", "agy", "gemini"]
