#!/usr/bin/env python3
"""Installer & configurator for `requirement-delivery` v1.2.0.

Key v1.2.0 capabilities:
- Zero-token pre-scan via `probe_env.py` before asking questions (shows exact
  installed CLIs, readiness, exact model IDs, efforts, and profiles).
- Supports `--preset standard` (core 5+1 officers) and `--preset classic` (3 officers).
- Three upgrade modes when `<target>/config/roles.json` already exists:
  1. Full re-selection with old values prefilled (default for 0.3.0 -> 1.0.0).
  2. `--upgrade-keep-existing`: migrate existing roles to the current schema and only prompt new ones.
  3. `--keep-config`: keep existing roles.json untouched while refreshing scripts & docs.
- Custom CLI onboarding by binary name only (`probe_custom_binary` --help + 15s smoke test).
"""

from __future__ import annotations

import argparse
import copy
import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from adapters.custom import probe_custom_binary
from probe_env import detect_host_environment, probe_all_providers


SKILL_ROOT = SCRIPT_DIR.parent
EXAMPLE_CONFIG_PATH = SKILL_ROOT / "config" / "roles.example.json"
DEFAULT_TARGET = Path.home() / ".agents" / "skills" / "requirement-delivery"
BINDING_TYPES = ("custom_agent", "cli_tool", "prompt_role")
SUBAGENT_DEFAULT_MODELS = [
    {"id": "flash_lite", "tier": "fast"},
    {"id": "flash", "tier": "fast"},
    {"id": "inherit", "tier": "balanced"},
    {"id": "pro", "tier": "flagship"},
]

ROLE_DEFINITIONS_ALL: Tuple[Tuple[str, str, str, str, bool], ...] = (
    ("requirement_officer", "筹谋司", "req", "roles/requirement-officer.md", False),
    ("design_officer", "绘卷司", "design", "roles/design-officer.md", False),
    ("tech_officer", "工造司", "tech", "roles/tech-officer.md", False),
    ("review_officer", "御史司", "review", "roles/review-officer.md", True),
    ("qa_officer", "督察司", "qa", "roles/qa-officer.md", False),
)

CLASSIC_ROLE_KEYS = {"requirement_officer", "tech_officer", "qa_officer"}


def load_base_config() -> Dict[str, Any]:
    if not EXAMPLE_CONFIG_PATH.is_file():
        raise FileNotFoundError(f"Missing template config: {EXAMPLE_CONFIG_PATH}")
    return json.loads(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))


def load_existing_target_config(target: Path) -> Optional[Dict[str, Any]]:
    cfg_path = target / "config" / "roles.json"
    if not cfg_path.is_file():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def prompt_value(label: str, default: str = "", required: bool = False) -> str:
    while True:
        suffix = f" [{default}]" if default else ""
        answer = input(f"  {label}{suffix}: ").strip()
        value = answer if answer else default
        if required and not value:
            print("    该项不能为空，请重新输入。")
            continue
        return value


def _recommend_routing_from_probe(
    provider: str,
    probe_info: Dict[str, Any],
    role_key: str,
    readonly: bool,
    all_providers: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, str]]]:
    """Build exact available_models and baseline default_routing from zero-token probe output."""
    models = list(probe_info.get("available_models") or [])
    if not models:
        models = [{"id": probe_info.get("default_model") or "default", "tier": "balanced", "efforts": ["low", "medium", "high"]}]

    def _pick(prefer_tiers: Tuple[str, ...]) -> str:
        for t in prefer_tiers:
            for m in models:
                if m.get("tier") == t:
                    return str(m["id"])
        return str(probe_info.get("default_model") or models[0]["id"])

    def _pick_agy_balanced() -> str:
        for pref in ("gemini-4-neon-medium", "gemini-4-carbon-medium", "claude-sonnet-5-5-medium"):
            if any(m.get("id") == pref for m in models):
                return pref
        return _pick(("balanced", "fast"))

    def _pick_agy_fast() -> str:
        for pref in ("gemini-4-hydrogen-medium", "gemini-4-hydrogen-low"):
            if any(m.get("id") == pref for m in models):
                return pref
        return _pick(("fast", "balanced"))

    fast_m = _pick_agy_fast() if provider == "agy" else _pick(("fast", "balanced"))
    bal_m = _pick_agy_balanced() if provider == "agy" else _pick(("balanced", "flagship"))
    flag_m = _pick(("flagship", "balanced"))

    efforts = set(probe_info.get("supported_efforts") or [])
    has_eff = bool(efforts)

    def _node(m_id: str, eff: str) -> Dict[str, str]:
        d: Dict[str, str] = {"model": m_id}
        if has_eff:
            d["effort"] = eff if eff in efforts else ("high" if "high" in efforts else sorted(efforts)[0])
        return d

    # Cost-conscious defaults: avoid putting expensive flagship models (gpt-6.2-astra / gemini-4-carbon / opus)
    # on routine tiers; keep them in available_models for runtime escalation when truly needed.
    # For review_officer, keep standard/complex at balanced+medium (never Opus) and prefer lightweight
    # claude-haiku on `simple` when Claude is also ready for fast non-divergent micro-reviews.
    if readonly or role_key == "review_officer":
        simple_node = _node(fast_m, "low")
        if provider == "codex" and isinstance(all_providers, dict):
            claude_info = all_providers.get("claude") or {}
            if claude_info.get("installed") and claude_info.get("ready"):
                claude_models = claude_info.get("available_models") or []
                claude_fast = next(
                    (
                        str(m["id"])
                        for m in claude_models
                        if m.get("tier") == "fast" and m.get("source") != "alias_fallback"
                    ),
                    None,
                )
                if claude_fast:
                    simple_node = {"provider": "claude", "model": claude_fast, "effort": "low"}
        routing = {
            "simple": simple_node,
            "standard": _node(bal_m, "medium"),
            "complex_plan": _node(bal_m, "medium"),
        }
    elif role_key == "qa_officer":
        routing = {
            "simple": _node(fast_m, "low"),
            "standard": _node(bal_m, "medium"),
            "complex_plan": _node(bal_m, "high"),
            "rework_polish": _node(bal_m, "medium"),
        }
    elif role_key == "design_officer":
        routing = {
            "simple": _node(fast_m, "medium"),
            "standard": _node(bal_m, "medium"),
            "complex_plan": _node(bal_m, "high"),
        }
    else:
        routing = {
            "simple": _node(bal_m, "medium"),
            "standard": _node(bal_m, "medium"),
            "complex_plan": _node(flag_m, "high"),
            "complex_impl": _node(bal_m, "medium"),
            "rework_polish": _node(bal_m, "medium"),
        }
    return models, routing


def _migrate_v03_role(role_key: str, old_cfg: Dict[str, Any], template_cfg: Dict[str, Any], providers: Dict[str, Any]) -> Dict[str, Any]:
    """Upgrade a v0.3.0 role entry cleanly into v1.1.1 schema while preserving user choices."""
    merged = copy.deepcopy(template_cfg)
    btype = str(old_cfg.get("binding_type") or merged.get("binding_type") or "prompt_role")
    merged["binding_type"] = btype
    merged["enabled"] = True

    if role_key == "requirement_officer" and "doc_output_skill" in old_cfg:
        merged["doc_output_skill"] = old_cfg.get("doc_output_skill") or ""
    if role_key == "qa_officer" and "device_qa_skill" in old_cfg:
        merged["device_qa_skill"] = old_cfg.get("device_qa_skill") or ""

    if btype == "cli_tool":
        prov = str(old_cfg.get("provider") or old_cfg.get("cli_preset") or "claude").lower()
        merged["provider"] = prov
        merged["cli_preset"] = prov
        merged.pop("default_model", None)
        if prov == "claude":
            merged["slim_bare_mode"] = old_cfg.get("slim_bare_mode", True)
        if old_cfg.get("default_profile"):
            merged["default_profile"] = old_cfg["default_profile"]
        if old_cfg.get("invocation_template"):
            merged["invocation_template"] = old_cfg["invocation_template"]
        pinfo = providers.get(prov) or {}
        avail, routing = _recommend_routing_from_probe(
            prov, pinfo, role_key, bool(merged.get("readonly")), all_providers=providers
        )
        merged["available_models"] = avail
        merged["default_routing"] = old_cfg.get("default_routing") or routing
        if old_cfg.get("fixed_model"):
            merged["selection_mode"] = "fixed"
            merged["fixed_model"] = old_cfg["fixed_model"]
        else:
            merged["selection_mode"] = "auto_with_baseline"
    elif btype == "custom_agent":
        merged["agent_name"] = old_cfg.get("agent_name") or ""
        merged["default_model"] = old_cfg.get("default_model") or "inherit"
    return merged


def _print_probe_summary(providers: Dict[str, Dict[str, Any]], host: Dict[str, Any]) -> None:
    print("=== 本机环境探测报告 (零 Token) ===")
    host_tag = "就绪 (支持原生子会话)" if host.get("supports_native_subagents") else "未检测到宿主 LS 环境 (建议优先 CLI)"
    print(f"  宿主原生子会话: {host_tag}")
    for name, info in providers.items():
        if not info.get("installed"):
            print(f"  - {name:<8}: 未安装")
            continue
        status = "就绪" if info.get("ready") else "已安装(待检查认证)"
        ver = info.get("version") or "unknown"
        models = [m.get("id") for m in (info.get("available_models") or [])]
        preview = ", ".join(models[:4]) + (f" ... 共{len(models)}个" if len(models) > 4 else "")
        profs = f" | Profiles: {','.join(info['profiles'])}" if info.get("profiles") else ""
        print(f"  - {name:<8}: {status} ({ver}) | 默认={info.get('default_model')} | 模型=[{preview}]{profs}")
    print()


def _prompt_binding_interactive(role_title: str, default_type: str, providers: Dict[str, Any]) -> str:
    ready_clis = [k for k, v in providers.items() if v.get("installed")]
    cli_hint = f"已检测到: {', '.join(ready_clis)}" if ready_clis else "未检测到内置 CLI，可选 custom"
    options = {"1": "cli_tool", "2": "custom_agent", "3": "prompt_role"}
    default_num = {v: k for k, v in options.items()}.get(default_type, "3")
    print(f"  请选择 [{role_title}] 的绑定方式:")
    print(f"    1) cli_tool     - 外部 CLI 工具 ({cli_hint})")
    print("    2) custom_agent - 宿主已有自定义 Agent")
    print("    3) prompt_role  - 宿主原生动态子会话 (零外部 CLI 依赖)")
    while True:
        choice = prompt_value("输入编号或模式名", default_num)
        if choice in options:
            return options[choice]
        if choice in BINDING_TYPES:
            return choice
        print("    无效选择，请输入 1/2/3。")


def _prompt_cli_provider_interactive(role_title: str, default_prov: str, providers: Dict[str, Any]) -> Tuple[str, Optional[Dict[str, Any]]]:
    installed_list = [(k, v) for k, v in providers.items() if v.get("installed")]
    print(f"  为 [{role_title}] 选择 CLI 工具:")
    idx_map: Dict[str, str] = {}
    idx = 1
    for k, v in installed_list:
        m_cnt = len(v.get("available_models") or [])
        print(f"    {idx}) {k:<8} (已安装, {v.get('version')}, {m_cnt} 个可用模型, {v.get('readiness_reason')})")
        idx_map[str(idx)] = k
        idx += 1
    custom_num = str(idx)
    print(f"    {custom_num}) custom   (只需输入命令名，安装器自动解析 --help 并 15s 冒烟验证)")
    idx_map[custom_num] = "custom"

    default_num = next((num for num, p in idx_map.items() if p == default_prov), "1")
    while True:
        ans = prompt_value("输入编号或工具名", default_num).strip()
        prov = idx_map.get(ans, ans.lower())
        if prov == "custom":
            bin_name = prompt_value("请输入终端可直接运行的命令名 (如 opencode / qwen)", required=True)
            print(f"    正在探测 '{bin_name}' (--help + 15s 无头冒烟测试)...")
            probe_res = probe_custom_binary(bin_name)
            if probe_res.get("ok"):
                print(f"    冒烟通过! 推断模板: {' '.join(probe_res['invocation_template'])}")
                return "custom", probe_res
            print(f"    探测失败: {probe_res.get('error')}")
            continue
        if prov in providers or prov in ("claude", "codex", "agy", "gemini"):
            return prov, None
        print("    未识别选项，请重新输入。")


def _build_role_entry(
    args: argparse.Namespace,
    role_key: str,
    role_title: str,
    prefix: str,
    default_prompt: str,
    readonly: bool,
    template_cfg: Dict[str, Any],
    old_cfg: Optional[Dict[str, Any]],
    providers: Dict[str, Any],
) -> Dict[str, Any]:
    cli_type = getattr(args, f"{prefix}_type")
    cli_agent = getattr(args, f"{prefix}_agent")
    cli_preset = getattr(args, f"{prefix}_cli")
    cli_cmd = getattr(args, f"{prefix}_cmd")
    cli_prompt = getattr(args, f"{prefix}_prompt")
    cli_model = getattr(args, f"{prefix}_model")
    cli_models = getattr(args, f"{prefix}_models")
    cli_profile = getattr(args, f"{prefix}_profile")

    old_btype = (old_cfg or {}).get("binding_type")
    default_btype = str(old_btype or template_cfg.get("binding_type") or "prompt_role")

    if args.non_interactive:
        if cli_type:
            binding_type = cli_type
        elif cli_agent:
            binding_type = "custom_agent"
        elif cli_preset or cli_cmd:
            binding_type = "cli_tool"
        else:
            binding_type = default_btype
    else:
        print(f"--- [{role_title} ({role_key})]{' [硬只读]' if readonly else ''} ---")
        binding_type = cli_type or _prompt_binding_interactive(role_title, default_btype, providers)

    entry: Dict[str, Any] = {
        "title": role_title,
        "binding_type": binding_type,
        "enabled": True,
        "readonly": readonly,
        "capabilities": list(template_cfg.get("capabilities") or []),
        "role_contract": default_prompt,
    }

    custom_probe_res: Optional[Dict[str, Any]] = None
    if binding_type == "cli_tool":
        if role_key in {"qa_officer", "review_officer"}:
            fallback_prov = "codex" if (providers.get("codex") or {}).get("installed") else "claude"
        else:
            fallback_prov = "claude"
        default_prov = str((old_cfg or {}).get("provider") or (old_cfg or {}).get("cli_preset") or fallback_prov)
        if args.non_interactive:
            prov = (cli_preset or ("custom" if cli_cmd else default_prov)).lower()
            if prov == "custom" and cli_cmd:
                custom_probe_res = probe_custom_binary(cli_cmd)
                if not custom_probe_res.get("ok"):
                    raise ValueError(f"[{role_title}] custom CLI '{cli_cmd}' probe failed: {custom_probe_res.get('error')}")
        else:
            prov, custom_probe_res = _prompt_cli_provider_interactive(role_title, default_prov, providers)

        entry["provider"] = prov
        entry["cli_preset"] = prov
        if prov == "claude":
            entry["slim_bare_mode"] = True if args.non_interactive else (
                prompt_value("启用默认 --bare 极速省流模式? (yes/no)", "yes").lower() in {"y", "yes", "true", "1"}
            )
        if custom_probe_res:
            entry["base_command"] = custom_probe_res["binary"]
            entry["invocation_template"] = custom_probe_res["invocation_template"]
            entry["supports_json_stream"] = custom_probe_res.get("supports_json_stream", False)
            entry["supports_resume"] = custom_probe_res.get("supports_resume", False)
            avail = [{"id": "default", "tier": "balanced"}]
            routing = {"simple": {"model": "default"}, "standard": {"model": "default"}, "complex_plan": {"model": "default"}}
        else:
            pinfo = providers.get(prov) or {}
            avail, routing = _recommend_routing_from_probe(prov, pinfo, role_key, readonly, all_providers=providers)
            if cli_models:
                custom_ids = [x.strip() for x in cli_models.split(",") if x.strip()]
                avail = [{"id": m, "tier": "balanced", "efforts": pinfo.get("supported_efforts") or []} for m in custom_ids]

        entry["available_models"] = avail
        entry["default_routing"] = routing
        if prov != "claude" and any(isinstance(v, dict) and v.get("provider") == "claude" for v in routing.values()):
            entry["slim_bare_mode"] = True

        if prov == "codex":
            profs = (providers.get("codex") or {}).get("profiles") or []
            old_prof = str((old_cfg or {}).get("default_profile") or (profs[0] if profs else ""))
            chosen_prof = cli_profile if cli_profile is not None else (
                old_prof if args.non_interactive else prompt_value(f"Codex Profile (探测到: {', '.join(profs) or '无'})", old_prof)
            )
            if chosen_prof.strip():
                entry["default_profile"] = chosen_prof.strip()

        if args.non_interactive:
            model_mode = cli_model or "auto"
        else:
            print("    已根据本机探测生成精确基线路由:")
            for k, v in routing.items():
                p_prefix = f"{v['provider']}:" if v.get("provider") and v.get("provider") != prov else ""
                print(f"      {k:<14} -> {p_prefix}{v.get('model')} ({v.get('effort', 'default')})")
            model_mode = cli_model or prompt_value("运行期模型模式 (auto=按基线并支持实战升降档 / 或输入固定模型名)", "auto")

        if model_mode == "auto":
            entry["selection_mode"] = "auto_with_baseline"
        else:
            entry["selection_mode"] = "fixed"
            entry["fixed_model"] = model_mode

    elif binding_type == "custom_agent":
        old_agent = str((old_cfg or {}).get("agent_name") or "")
        agent_name = cli_agent or (old_agent if args.non_interactive else prompt_value("自定义 Agent 名称", old_agent, required=True))
        if not agent_name:
            raise ValueError(f"[{role_title}] custom_agent 模式必须指定 agent_name")
        entry["agent_name"] = agent_name
        entry["selection_mode"] = "fixed" if (cli_model and cli_model != "auto") else "auto_with_baseline"
        entry["default_model"] = "inherit" if (not cli_model or cli_model == "auto") else cli_model
        entry["available_models"] = copy.deepcopy(SUBAGENT_DEFAULT_MODELS)
        entry["default_routing"] = copy.deepcopy(template_cfg.get("default_routing") or {})
    else:
        entry["prompt_file"] = cli_prompt or default_prompt
        entry["selection_mode"] = "fixed" if (cli_model and cli_model != "auto") else "auto_with_baseline"
        entry["default_model"] = "inherit" if (not cli_model or cli_model == "auto") else cli_model
        entry["available_models"] = copy.deepcopy(SUBAGENT_DEFAULT_MODELS)
        entry["default_routing"] = copy.deepcopy(template_cfg.get("default_routing") or {})

    if role_key == "requirement_officer":
        cli_doc = getattr(args, "req_doc_skill", None)
        old_doc = str((old_cfg or {}).get("doc_output_skill") or "")
        raw_doc = cli_doc if cli_doc is not None else (old_doc if args.non_interactive else prompt_value("外挂需求文档 Skill 路径 (可选)", old_doc))
        entry["doc_output_skill"] = str(Path(raw_doc).expanduser()) if raw_doc.strip() else ""
    elif role_key == "qa_officer":
        cli_qa = getattr(args, "qa_device_skill", None)
        old_qa = str((old_cfg or {}).get("device_qa_skill") or "")
        raw_qa = cli_qa if cli_qa is not None else (old_qa if args.non_interactive else prompt_value("外挂真机验收 Skill 路径 (可选)", old_qa))
        entry["device_qa_skill"] = str(Path(raw_qa).expanduser()) if raw_qa.strip() else ""

    entry["notes"] = str(template_cfg.get("notes") or "")
    if not args.non_interactive:
        print()
    return entry


def build_config(
    args: argparse.Namespace,
    base_config: Dict[str, Any],
    existing_config: Optional[Dict[str, Any]],
    providers: Dict[str, Any],
) -> Dict[str, Any]:
    if existing_config and args.keep_config:
        return copy.deepcopy(existing_config)

    config = copy.deepcopy(base_config)
    config["schema_version"] = "1.0.0"
    config["preset"] = "classic_3" if args.preset == "classic" else "standard_5_plus_1"
    old_roles = (existing_config or {}).get("roles") or {}
    tmpl_roles = base_config.get("roles") or {}
    new_roles: Dict[str, Any] = {}

    for role_key, role_title, prefix, default_prompt, readonly in ROLE_DEFINITIONS_ALL:
        if args.preset == "classic" and role_key not in CLASSIC_ROLE_KEYS:
            continue
        old_cfg = old_roles.get(role_key)
        tmpl_cfg = tmpl_roles.get(role_key, {})

        if args.upgrade_keep_existing and isinstance(old_cfg, dict):
            new_roles[role_key] = _migrate_v03_role(role_key, old_cfg, tmpl_cfg, providers)
            continue

        new_roles[role_key] = _build_role_entry(
            args=args,
            role_key=role_key,
            role_title=role_title,
            prefix=prefix,
            default_prompt=default_prompt,
            readonly=readonly,
            template_cfg=tmpl_cfg,
            old_cfg=old_cfg if isinstance(old_cfg, dict) else None,
            providers=providers,
        )

    config["roles"] = new_roles
    return config


def should_ignore(_src: str, names: List[str]) -> set[str]:
    ignored = {name for name in names if name in {".git", "__pycache__", ".DS_Store"}}
    if "roles.json" in names:
        ignored.add("roles.json")
    return ignored


def copy_skill_bundle(target: Path, force: bool) -> None:
    if target.exists():
        if not force:
            raise FileExistsError(f"Target directory already exists: {target}. Use --force to overwrite.")
        if target.resolve() == SKILL_ROOT.resolve():
            raise ValueError("Refusing to overwrite the source skill directory in place.")
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(SKILL_ROOT, target, ignore=should_ignore)


def add_role_args(parser: argparse.ArgumentParser, prefix: str, role_title: str) -> None:
    group = parser.add_argument_group(f"{role_title} ({prefix}) options")
    group.add_argument(f"--{prefix}-type", choices=BINDING_TYPES)
    group.add_argument(f"--{prefix}-agent", f"--{prefix}-officer", dest=f"{prefix}_agent")
    group.add_argument(f"--{prefix}-cli", choices=("claude", "codex", "agy", "gemini", "custom"))
    group.add_argument(f"--{prefix}-cmd", help=f"Binary name or base command for custom CLI ({role_title}).")
    group.add_argument(f"--{prefix}-prompt")
    group.add_argument(f"--{prefix}-model")
    group.add_argument(f"--{prefix}-models")
    group.add_argument(f"--{prefix}-profile")
    if prefix == "req":
        group.add_argument("--req-doc-skill")
    elif prefix == "qa":
        group.add_argument("--qa-device-skill")


def parse_args(argv: List[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Install requirement-delivery v1.1.1 with zero-token environment probing.")
    parser.add_argument("--target", type=Path, default=DEFAULT_TARGET)
    parser.add_argument("--preset", choices=("standard", "classic"), default="standard", help="standard (5+1 司) or classic (3 司).")
    parser.add_argument("--non-interactive", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--keep-config", action="store_true", help="Keep existing target roles.json untouched while upgrading files.")
    parser.add_argument("--upgrade-keep-existing", action="store_true", help="Migrate existing roles to v1.1.1 and only configure newly added roles.")
    for _key, title, prefix, _prompt, _ro in ROLE_DEFINITIONS_ALL:
        add_role_args(parser, prefix, title)
    return parser.parse_args(argv)


def main(argv: List[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    target = args.target.expanduser()

    if not args.non_interactive and not args.dry_run:
        target = Path(prompt_value("安装目标目录", str(target))).expanduser()
        print()

    existing_cfg = load_existing_target_config(target)
    if existing_cfg and not args.non_interactive and not args.keep_config and not args.upgrade_keep_existing:
        old_ver = existing_cfg.get("schema_version", "unknown")
        print(f"检测到已有配置 (schema_version={old_ver}): {target / 'config' / 'roles.json'}")
        print("  1) 全量升级重选 (以旧配置作默认值，完整过一遍 5+1 司与精确模型路由)")
        print("  2) 增量补选 (继承旧版已选三司，仅补选新增的【绘卷司】【御史司】)")
        print("  3) 仅更新代码与文档 (保留原 roles.json 不变)")
        mode = prompt_value("请选择升级方式", "1")
        if mode == "2":
            args.upgrade_keep_existing = True
        elif mode == "3":
            args.keep_config = True
        print()

    host = detect_host_environment()
    providers = probe_all_providers()
    if not args.non_interactive:
        _print_probe_summary(providers, host)

    base_config = load_base_config()
    final_config = build_config(args, base_config, existing_cfg, providers)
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

    print(f"Installed requirement-delivery v1.2.0 to: {target}")
    print(f"Role configuration written to:         {roles_output}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (FileExistsError, FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
