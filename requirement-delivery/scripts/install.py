#!/usr/bin/env python3
"""Installer for the requirement-delivery skill.

Supports designating each of the three roles:
  - 筹谋司 (requirement_officer)
  - 工造司 (tech_officer)
  - 督察司 (qa_officer)
using any of three binding modes:
  1. custom_agent : existing Antigravity custom agent name
  2. cli_tool     : external CLI tool (claude / codex / gemini / custom)
  3. prompt_role  : standalone prompt file + parameter catalog
"""

from __future__ import annotations

import argparse
import copy
import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict

SKILL_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_CONFIG_PATH = SKILL_ROOT / "config" / "roles.example.json"
DEFAULT_TARGET = Path.home() / ".agents" / "skills" / "requirement-delivery"

BINDING_TYPES = ("custom_agent", "cli_tool", "prompt_role")

SUBAGENT_DEFAULT_MODELS = ["flash_lite", "flash", "inherit", "pro"]

CLI_PRESETS: Dict[str, Dict[str, Any]] = {
    "claude": {
        "base_command": "claude -p",
        "default_catalog": {
            "models": ["sonnet", "opus", "fable", "haiku"],
            "effort_levels": ["low", "medium", "high", "xhigh", "max"],
            "permission_modes": ["acceptEdits", "auto", "bypassPermissions", "default", "plan"],
            "tunable_flags": {
                "model": "--model {model}",
                "effort": "--effort {effort}",
                "permission_mode": "--permission-mode {permission_mode}",
                "allowed_tools": "--allowedTools {allowed_tools}",
                "add_dir": "--add-dir {artifact_dir}",
                "stream": "--verbose --output-format stream-json",
                "resume": "--resume {session_id}",
                "prompt_separator": "--",
            },
        },
    },
    "codex": {
        "base_command": "codex exec",
        "default_catalog": {
            "models": ["default"],
            "reasoning_efforts": ["low", "medium", "high", "xhigh"],
            "sandbox_modes": ["workspace-write", "read-only", "danger-full-access"],
            "tunable_flags": {
                "workspace": "-C {workspace_dir}",
                "add_dir": "--add-dir {artifact_dir}",
                "model": "-m {model}",
                "effort": "-c model_reasoning_effort={effort}",
                "sandbox": "-s {sandbox}",
                "approval": "--approve-for-me",
                "profile": "-p {profile}",
                "skip_git_repo_check": "--skip-git-repo-check",
                "respect_system_proxy": "-c features.respect_system_proxy=true",
                "json_stream": "--json",
                "resume_subcommand": "cd {workspace_dir} && codex exec resume {thread_id} --skip-git-repo-check --json",
            },
        },
    },
    "gemini": {
        "base_command": "gemini -p",
        "default_catalog": {
            "models": ["gemini-2.5-pro", "gemini-2.5-flash"],
            "approval_modes": ["default", "auto_edit", "yolo"],
            "tunable_flags": {
                "model": "-m {model}",
                "approval": "--approval-mode {approval_mode}",
            },
        },
    },
    "custom": {
        "base_command": "",
        "default_catalog": {
            "models": [],
            "tunable_flags": {},
        },
    },
}

ROLE_DEFINITIONS = (
    ("requirement_officer", "筹谋司", "req", "roles/requirement-officer.md"),
    ("tech_officer", "工造司", "tech", "roles/tech-officer.md"),
    ("qa_officer", "督察司", "qa", "roles/qa-officer.md"),
)


def load_base_config() -> Dict[str, Any]:
    """Load config/roles.example.json as the base configuration."""
    if not EXAMPLE_CONFIG_PATH.is_file():
        raise FileNotFoundError(f"Missing template config: {EXAMPLE_CONFIG_PATH}")
    with EXAMPLE_CONFIG_PATH.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def prompt_value(label: str, default: str = "", required: bool = False) -> str:
    """Prompt the user for a value with optional default and required check."""
    while True:
        suffix = f" [{default}]" if default else ""
        answer = input(f"  {label}{suffix}: ").strip()
        value = answer if answer else default
        if required and not value:
            print("    该项不能为空，请重新输入。")
            continue
        return value


def prompt_binding_type(role_title: str, default_type: str) -> str:
    """Prompt the user to choose a binding type (1/2/3 or name)."""
    options = {
        "1": "custom_agent",
        "2": "cli_tool",
        "3": "prompt_role",
    }
    print(f"  请选择 [{role_title}] 的绑定方式:")
    print("    1) custom_agent - 已有 Antigravity 自定义 Agent 名称")
    print("    2) cli_tool     - 外部 CLI 工具 (claude / codex / gemini / custom)")
    print("    3) prompt_role  - 独立 Prompt 角色定义")
    default_num = {v: k for k, v in options.items()}.get(default_type, "3")
    while True:
        choice = prompt_value("输入编号或模式名", default_num)
        if choice in options:
            return options[choice]
        if choice in BINDING_TYPES:
            return choice
        print("    无效选择，请输入 1/2/3 或 custom_agent/cli_tool/prompt_role。")


def parse_models_csv(raw: str | None, fallback: list[str]) -> list[str]:
    """Parse a comma-separated list of model names with fallback."""
    if not raw:
        return list(fallback)
    items = [part.strip() for part in raw.split(",") if part.strip()]
    return items if items else list(fallback)


def build_role_entry(
    args: argparse.Namespace,
    role_key: str,
    role_title: str,
    prefix: str,
    default_prompt: str,
    existing_cfg: Dict[str, Any],
) -> Dict[str, Any]:
    """Build a single role entry according to its selected binding_type."""
    cli_type = getattr(args, f"{prefix}_type")
    cli_agent = getattr(args, f"{prefix}_agent")
    cli_preset = getattr(args, f"{prefix}_cli")
    cli_cmd = getattr(args, f"{prefix}_cmd")
    cli_prompt = getattr(args, f"{prefix}_prompt")
    cli_model = getattr(args, f"{prefix}_model")
    cli_models = getattr(args, f"{prefix}_models")
    cli_profile = getattr(args, f"{prefix}_profile")

    default_type = str(existing_cfg.get("binding_type", "prompt_role"))
    if args.non_interactive:
        if cli_type:
            binding_type = cli_type
        elif cli_agent:
            binding_type = "custom_agent"
        elif cli_preset or cli_cmd:
            binding_type = "cli_tool"
        else:
            binding_type = default_type
    else:
        print(f"[{role_title} ({role_key})]")
        binding_type = cli_type or prompt_binding_type(role_title, default_type)

    entry: Dict[str, Any] = {
        "title": role_title,
        "binding_type": binding_type,
    }

    if binding_type == "custom_agent":
        if args.non_interactive:
            agent_name = cli_agent or ""
            if not agent_name:
                raise ValueError(
                    f"[{role_title}] 使用 custom_agent 模式时必须通过 --{prefix}-agent 指定 Agent 名称。"
                )
            model_choice = cli_model or "auto"
            models_pool = parse_models_csv(cli_models, SUBAGENT_DEFAULT_MODELS)
        else:
            agent_name = cli_agent or prompt_value("自定义 Agent 名称 (agent_name)", required=True)
            models_raw = cli_models or prompt_value(
                "可选模型池 (逗号分隔，供筹谋司按难度选择)", ",".join(SUBAGENT_DEFAULT_MODELS)
            )
            models_pool = parse_models_csv(models_raw, SUBAGENT_DEFAULT_MODELS)
            model_choice = cli_model or prompt_value(
                "默认模型 (输入 auto 由筹谋司按需求难度决断)", "auto"
            )

        entry["agent_name"] = agent_name
        entry["selection_mode"] = "auto_by_requirement_officer" if model_choice == "auto" else "fixed"
        entry["default_model"] = "inherit" if model_choice == "auto" else model_choice
        entry["parameter_catalog"] = {"models": models_pool}
        entry["role_contract"] = default_prompt

    elif binding_type == "cli_tool":
        if args.non_interactive:
            preset = cli_preset or ("custom" if cli_cmd else "claude")
            preset_info = CLI_PRESETS.get(preset, CLI_PRESETS["custom"])
            base_cmd = cli_cmd or preset_info["base_command"]
            if not base_cmd:
                raise ValueError(
                    f"[{role_title}] 使用 cli_tool(custom) 时必须通过 --{prefix}-cmd 指定基础命令。"
                )
            catalog = copy.deepcopy(preset_info["default_catalog"])
            catalog["models"] = parse_models_csv(cli_models, catalog.get("models", []))
            model_choice = cli_model or "auto"
        else:
            preset = cli_preset or prompt_value(
                "CLI 工具预设 (claude / codex / gemini / custom)", "claude"
            )
            if preset not in CLI_PRESETS:
                print(f"    未识别预设 '{preset}'，将按 custom 处理。")
                preset = "custom"
            preset_info = CLI_PRESETS[preset]
            base_cmd = cli_cmd or prompt_value(
                "基础执行命令 (base_command)",
                preset_info["base_command"],
                required=(preset == "custom" or not preset_info["base_command"]),
            )
            catalog = copy.deepcopy(preset_info["default_catalog"])
            default_models_str = ",".join(catalog.get("models", []))
            models_raw = cli_models or prompt_value(
                "可用模型列表 (逗号分隔，供筹谋司按难度选择)", default_models_str
            )
            catalog["models"] = parse_models_csv(models_raw, catalog.get("models", []))
            model_choice = cli_model or prompt_value(
                "默认模型 (输入 auto 由筹谋司按需求难度决断)", "auto"
            )

        entry["cli_preset"] = preset
        entry["base_command"] = base_cmd
        entry["selection_mode"] = "auto_by_requirement_officer" if model_choice == "auto" else "fixed"
        if model_choice != "auto":
            entry["fixed_model"] = model_choice
        if args.non_interactive:
            profile_choice = (cli_profile or "").strip()
        else:
            profile_choice = (
                cli_profile
                if cli_profile is not None
                else prompt_value("轻量 CLI Profile 名称 (可选，如仅 CLI 使用的精简配置，留空默认)", "")
            ).strip()
        if profile_choice:
            entry["default_profile"] = profile_choice
        entry["parameter_catalog"] = catalog
        entry["role_contract"] = default_prompt

    elif binding_type == "prompt_role":
        if args.non_interactive:
            prompt_file = cli_prompt or default_prompt
            model_choice = cli_model or "auto"
            models_pool = parse_models_csv(cli_models, SUBAGENT_DEFAULT_MODELS)
        else:
            prompt_file = cli_prompt or prompt_value("角色 Prompt 文件路径", default_prompt)
            models_raw = cli_models or prompt_value(
                "可选模型池 (逗号分隔，供筹谋司按难度选择)", ",".join(SUBAGENT_DEFAULT_MODELS)
            )
            models_pool = parse_models_csv(models_raw, SUBAGENT_DEFAULT_MODELS)
            model_choice = cli_model or prompt_value(
                "默认模型 (输入 auto 由筹谋司按需求难度决断)", "auto"
            )

        entry["prompt_file"] = prompt_file
        entry["selection_mode"] = "auto_by_requirement_officer" if model_choice == "auto" else "fixed"
        entry["default_model"] = "inherit" if model_choice == "auto" else model_choice
        entry["parameter_catalog"] = {"models": models_pool}

    else:
        raise ValueError(f"Unsupported binding_type: {binding_type}")

    if role_key == "requirement_officer":
        cli_doc_skill = getattr(args, "req_doc_skill", None)
        if args.non_interactive:
            doc_skill_raw = cli_doc_skill or ""
        else:
            doc_skill_raw = (
                cli_doc_skill
                if cli_doc_skill is not None
                else prompt_value("外挂需求文档输出 Skill 路径 (可选，留空用内置模板)", "")
            )
        entry["doc_output_skill"] = (
            str(Path(doc_skill_raw).expanduser()) if doc_skill_raw.strip() else ""
        )
    elif role_key == "qa_officer":
        cli_device_skill = getattr(args, "qa_device_skill", None)
        if args.non_interactive:
            device_skill_raw = cli_device_skill or ""
        else:
            device_skill_raw = (
                cli_device_skill
                if cli_device_skill is not None
                else prompt_value("外挂真机自动化测试 Skill 路径 (可选，留空用内置矩阵)", "")
            )
        entry["device_qa_skill"] = (
            str(Path(device_skill_raw).expanduser()) if device_skill_raw.strip() else ""
        )

    entry["notes"] = ""
    if not args.non_interactive:
        print()
    return entry


def build_config(args: argparse.Namespace, base_config: Dict[str, Any]) -> Dict[str, Any]:
    """Build the final roles.json payload from CLI flags or interactive prompts."""
    config = copy.deepcopy(base_config)
    base_roles = config.get("roles", {})
    new_roles: Dict[str, Any] = {}

    if not args.non_interactive:
        print("=== requirement-delivery 三角色安装配置 ===")
        print("每位角色均可独立选择：1) 自定义 Agent  2) 外部 CLI 工具  3) 独立 Prompt 角色")
        print("默认允许筹谋司在运行时根据需求难度自动为各司选择模型与参数（也可指定固定模型）。\n")

    for role_key, role_title, prefix, default_prompt in ROLE_DEFINITIONS:
        existing_cfg = base_roles.get(role_key, {})
        new_roles[role_key] = build_role_entry(
            args=args,
            role_key=role_key,
            role_title=role_title,
            prefix=prefix,
            default_prompt=default_prompt,
            existing_cfg=existing_cfg,
        )

    config["roles"] = new_roles
    return config


def should_ignore(_src: str, names: list[str]) -> set[str]:
    """Filter out VCS metadata, Python caches, and existing local roles.json during copy."""
    ignored = {name for name in names if name in {".git", "__pycache__", ".DS_Store"}}
    if "roles.json" in names:
        ignored.add("roles.json")
    return ignored


def copy_skill_bundle(target: Path, force: bool) -> None:
    """Copy skill files into target directory."""
    if target.exists():
        if not force:
            raise FileExistsError(
                f"Target directory already exists: {target}. Use --force to overwrite."
            )
        if target.resolve() == SKILL_ROOT.resolve():
            raise ValueError("Refusing to overwrite the source skill directory in place.")
        shutil.rmtree(target)

    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(SKILL_ROOT, target, ignore=should_ignore)


def add_role_args(parser: argparse.ArgumentParser, prefix: str, role_title: str) -> None:
    """Register CLI flags for one role."""
    group = parser.add_argument_group(f"{role_title} ({prefix}) options")
    group.add_argument(
        f"--{prefix}-type",
        choices=BINDING_TYPES,
        help=f"Binding type for {role_title}: custom_agent | cli_tool | prompt_role.",
    )
    group.add_argument(
        f"--{prefix}-agent",
        f"--{prefix}-officer",
        dest=f"{prefix}_agent",
        help=f"Custom agent name for {role_title} (when binding_type=custom_agent).",
    )
    group.add_argument(
        f"--{prefix}-cli",
        choices=tuple(CLI_PRESETS.keys()),
        help=f"CLI tool preset for {role_title} (when binding_type=cli_tool).",
    )
    group.add_argument(
        f"--{prefix}-cmd",
        help=f"Base command for {role_title} (when binding_type=cli_tool).",
    )
    group.add_argument(
        f"--{prefix}-prompt",
        help=f"Prompt file path for {role_title} (when binding_type=prompt_role).",
    )
    group.add_argument(
        f"--{prefix}-model",
        help=f"Fixed model override for {role_title} (omit or 'auto' for dynamic selection).",
    )
    group.add_argument(
        f"--{prefix}-models",
        help=f"Comma-separated candidate models for {role_title}'s parameter_catalog.",
    )
    group.add_argument(
        f"--{prefix}-profile",
        help=f"Optional CLI profile name for {role_title} (when binding_type=cli_tool).",
    )
    if prefix == "req":
        group.add_argument(
            "--req-doc-skill",
            help="Optional path to an external requirement-doc output SKILL.md for 筹谋司.",
        )
    elif prefix == "qa":
        group.add_argument(
            "--qa-device-skill",
            help="Optional path to an external real-device QA SKILL.md for 督察司.",
        )


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Install the requirement-delivery skill and bind 筹谋司 / 工造司 / 督察司 "
            "via custom_agent, cli_tool, or prompt_role with parameter catalogs."
        )
    )
    parser.add_argument(
        "--target",
        type=Path,
        default=DEFAULT_TARGET,
        help=f"Target skill install directory (default: {DEFAULT_TARGET})",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Skip interactive prompts and use CLI flags or defaults.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview target directory and generated config/roles.json without writing files.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite target directory if it already exists.",
    )

    for _key, title, prefix, _prompt in ROLE_DEFINITIONS:
        add_role_args(parser, prefix, title)

    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    """Entry point for skill installation."""
    args = parse_args(argv)
    target = args.target.expanduser()

    if not args.non_interactive and not args.dry_run:
        target = Path(prompt_value("安装目标目录", str(target))).expanduser()
        print()

    base_config = load_base_config()
    final_config = build_config(args, base_config)
    rendered_json = json.dumps(final_config, ensure_ascii=False, indent=2) + "\n"

    if args.dry_run:
        print(f"[DRY-RUN] Source: {SKILL_ROOT}")
        print(f"[DRY-RUN] Target: {target}")
        print("[DRY-RUN] Generated config/roles.json preview:")
        print(rendered_json, end="")
        return 0

    copy_skill_bundle(target, force=args.force)
    roles_output = target / "config" / "roles.json"
    roles_output.parent.mkdir(parents=True, exist_ok=True)
    roles_output.write_text(rendered_json, encoding="utf-8")

    print(f"Installed requirement-delivery to: {target}")
    print(f"Role configuration written to:   {roles_output}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except (FileExistsError, FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
