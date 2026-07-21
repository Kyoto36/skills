#!/usr/bin/env python3
"""Read-only validation for the self-contained routing-development-changes Skill."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = {"需求文档.md", "方案设计文档.md", "整体实现图谱.md", "验收文档.md"}


def main() -> int:
    errors: list[str] = []
    templates = ROOT / "assets" / "templates"
    actual_files = {path.name for path in templates.iterdir() if path.is_file()} if templates.is_dir() else set()
    actual_dirs = [path.name for path in templates.iterdir() if path.is_dir()] if templates.is_dir() else []
    if actual_files != EXPECTED:
        errors.append(f"template file set is {sorted(actual_files)!r}, expected {sorted(EXPECTED)!r}")
    if actual_dirs:
        errors.append(f"template subdirectories are forbidden: {actual_dirs!r}")

    contract = ROOT / "references" / "workflow-contract.md"
    contract_text = contract.read_text(encoding="utf-8") if contract.is_file() else ""
    if "# 通用开发 Task 工作流合同" not in contract_text:
        errors.append("missing or invalid workflow contract")
    for marker in (
        "## 5. 用户执行的验收与确认",
        "前置准备指令",
        "逐步操作指令",
        "证据采集指令",
        "文件命名",
        "失败处理",
        "用户确认（资料已豁免）",
        "不得自行扩大确认范围",
        "用户验收用例",
        "开发验证用例（无需用户操作）",
        "资料豁免不等于步骤豁免",
        "准备动作不能销毁待验证数据",
        "打包命令及打包后的绝对路径",
        "不得保留需要用户自行猜测的占位符",
    ):
        if marker not in contract_text:
            errors.append(f"workflow contract missing user evidence handoff marker: {marker}")

    skill = ROOT / "SKILL.md"
    skill_text = skill.read_text(encoding="utf-8") if skill.is_file() else ""
    if "AGENTS.md 和工作流文档是最终权威" in skill_text:
        errors.append("Skill delegates normative authority to a project")
    for marker in (
        "本 Skill 是通用分流、四文档、阶段与验收规则的唯一规范源",
        "活跃 Task 连续性检查",
        "人类可读原则",
        "当前状态只维护在 `验收文档.md` 第一节",
        "不计算文档校验值",
        "只读取项目适配配置",
        "assets/templates",
    ):
        if marker not in skill_text:
            errors.append(f"SKILL.md missing required marker: {marker}")

    required_sections = {
        "需求文档.md": ("## 1. 需求摘要", "## 2. 范围与约束", "## 3. 验收条件"),
        "方案设计文档.md": ("## 1. 方案摘要", "## 2. 改动边界", "## 3. 主要风险与验证策略"),
        "整体实现图谱.md": ("## 1. 阶段计划", "## 2. 验收覆盖", "## 3. 实现要点"),
        "验收文档.md": (
            "## 1. 当前状态卡",
            "## 2. 验收测试用例",
            "### 2.1 用户验收用例",
            "### 2.2 开发验证用例（无需用户操作）",
            "执行方",
            "前置条件",
            "测试数据保持条件",
            "前置准备指令",
            "测试数据/环境",
            "逐步操作指令",
            "预期结果",
            "验收依据",
            "证据采集指令",
            "文件命名与回传",
            "失败处理",
            "复刻说明",
            "用户确认（资料已豁免）",
            "命令或检查步骤",
            "## 3. 实际执行记录",
        ),
    }

    for name in sorted(EXPECTED):
        path = templates / name
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        for section in required_sections[name]:
            if section not in text:
                errors.append(f"template missing required human-readable section ({section}): {name}")
        for forbidden in (
            "REQ-",
            "DESIGN-",
            "MAP-",
            "INTERNAL STEP",
            "ISTEP-",
            "PHASE-",
            "CASE-",
            "V0",
            "V1",
            "V2",
            "V3",
            "V4",
            "V5",
            "VALID",
            "INVALID",
            "AI_AUTO",
            "AI_DEVICE",
            "USER_",
            "FULL_TASK",
            "内容 SHA-256",
            "SHA",
            "self hash",
            "SELF_HASH_EXCLUDED",
            "Source Snapshot",
            "Snapshot",
            "Run Identity",
            "Task Baseline",
            "delivery payload",
            "hash/version",
            "冻结",
            "定版",
            "合同/哈希链",
        ):
            if forbidden in text:
                errors.append(f"template keeps machine/process-heavy wording ({forbidden}): {name}")
    acceptance_template = templates / "验收文档.md"
    acceptance_text = acceptance_template.read_text(encoding="utf-8") if acceptance_template.is_file() else ""
    if "用户验收资料交接" in acceptance_text:
        errors.append("acceptance template separates user evidence handoff from its test case")
    if "### 2.1 用户验收用例" in acceptance_text and "### 2.2 开发验证用例（无需用户操作）" in acceptance_text:
        user_case_text = acceptance_text.split("### 2.1 用户验收用例", 1)[1].split(
            "### 2.2 开发验证用例（无需用户操作）",
            1,
        )[0]
        for internal_step in ("调用解析器", "调用统一名称解析器", "检查调用链", "运行内部函数"):
            if internal_step in user_case_text:
                errors.append(f"user acceptance case contains developer-only step: {internal_step}")
    all_text = "\n".join(
        path.read_text(encoding="utf-8")
        for path in [skill, contract, *sorted(templates.glob("*.md"))]
        if path.is_file()
    )
    for forbidden in ("Source Snapshot", "Snapshot", "Run Identity", "Task Baseline", "delivery payload", "hash/version", "SHA", "冻结", "定版"):
        if forbidden in all_text:
            errors.append(f"Skill resources keep audit-heavy wording: {forbidden}")

    if errors:
        print("SKILL_ASSETS=FAIL")
        for error in errors:
            print(f"- {error}")
        return 1
    print("SKILL_ASSETS=PASS templates=4 contract=PASS source=SKILL")
    return 0


if __name__ == "__main__":
    sys.exit(main())
