# 三司会审 (`requirement-delivery` v1.0.0)

多角色、双模运行时（外部 CLI 与宿主原生子会话全打通）工程级研发交付 Skill：**核心 5+1 司**协同（**枢密司总控 × 筹谋司 × 绘卷司 × 工造司 × 御史司 × 督察司**），支持零 Token 环境自省探测、精确模型全名透明选型与实战动态升降档、自主出高保真交互设计稿、任务级 DAG 与路径围栏、硬只读前置 Diff 审校、官方三端真机验收及终验提交三层清理。

> **触发方式**：仅支持显式手动触发（不会在日常编码或提需求时自动激活）；在对话中说 **「三司会审，帮我做 xxx」**（或「三官会审」/`requirement-delivery`）即可启动。

## 核心 5+1 司与按需裁剪

| 官署 | Role ID | 职责定位 | 裁剪与激活 |
| :--- | :--- | :--- | :--- |
| **【枢密司】** | `orchestrator` | 主控兼任：工作区多仓隔离、环境/真机探测、`task-graph.json` 调度、路径围栏与终态提交清理 | 全局常驻 |
| **【筹谋司】** | `requirement_officer` | 业务分析、`/grill-me`、外挂 `doc_output_skill`（基于 Demo 的 5 禁 4 必人话文档）、Stage 6 业务验收 | 除纯重构/纯审计外必选 |
| **【绘卷司】** | `design_officer` | 自主设计四步闭环：视觉基线提取 → `design-preview/`（屏内纯净 + 6 态 + 多语言）+ `02b-design-tokens.json` → Stage 6 Design QA | 无现成 Figma 的 UI/交互改动或 `ui_design_only` 激活（安装时自选引擎） |
| **【工造司】** | `tech_officer` | 技术设计、跨端接口契约锁（`02d`）、按 `allowed_paths` 编码、日志落盘采样与自测（CLI 默认 `--bare` 省 87.8% 冷启动） | 涉及代码改动必选（支持分仓并行 Worktree） |
| **【御史司】** | `review_officer` | 真机 QA 前置**硬只读**审查 `git diff`（契约/Tokens/旧单测/并发安全/越界写入），拦阻低级缺陷 | `standard`/`complex`、重构或高风险必选 |
| **【督察司】** | `qa_officer` | 前置高风险断言、**Diff 优先**官方三端真机/自动化验收（无缝外挂 `mobile-device-qa`）、缺陷归因与语义熔断 | 涉及代码改动必选 |

> **防臃肿原则**：`bugfix` 与 `feature_lite` 自动折叠为「枢密 + 工造 + 督察」（或筹谋+工造+督察）快车道，绝不为小改动拉起全套官署。

## 安装与升级（零 Token 本机扫描）

```bash
# 交互式安装 / 跨大版本升级（先自动探测 claude/codex/agy/自定义CLI 与精确模型池）
./scripts/install.sh

# 非交互预设示例（核心 5+1 司标准预设 / classic 经典三司预设）
./scripts/install.sh --dry-run --non-interactive --preset standard \
  --req-type prompt_role --req-doc-skill ~/.agents/skills/product-requirement-output/SKILL.md \
  --design-type cli_tool --design-cli agy \
  --tech-type cli_tool --tech-cli claude \
  --review-type cli_tool --review-cli claude \
  --qa-type cli_tool --qa-cli codex --qa-profile qa_cli --qa-device-skill ~/.agents/skills/mobile-device-qa/SKILL.md
```

- **重装升级三模式**：检测到目标目录已有旧 `roles.json` 时，自动提供：① **全量升级重选**（旧配置作预填默认值，补齐 5+1 司与精确模型路由）；② **增量补选**（`--upgrade-keep-existing`，自动迁移旧三司并仅配置新增司）；③ **仅更新脚本文档**（`--keep-config`）。
- **自定义 CLI 免手写模板**：选择 `custom` 后只需提供命令名（如 `opencode`），安装器自动解析 `--help` 并执行 15 秒空目录无头冒烟，通过即固化为可复用配置。

## `v1.0.0` 核心升级特性

- **双模统一运行时内核**：彻底剥离“CLI 默认化”硬编码，将通用调度契约（[role-dispatch.md](./references/role-dispatch.md)）与 [cli-runtime.md](./references/cli-runtime.md) / [session-runtime.md](./references/session-runtime.md) 解耦；CLI（`claude`/`codex`/`agy`/`gemini`/`custom`）、宿主原生子会话与混合部署均享同等级观测与护栏。
- **精确模型透明化 & 动态升降档**：通过 [probe_env.py](./scripts/probe_env.py) 零 Token 捞出本机真实模型 ID（如 `claude-opus-5-5`、`gpt-6.2-sol`、`gemini-4-neon-high`），在 `roles.json` 配置 `default_routing` 基线，运行期支持按实战返工/收尾自动升降档并在 Gate 1 与历史记录显式亮牌。
- **准 · 快 · 省工程防线**：
  - Claude 后台默认 `--bare`（省 87.8% 冷启动并跳过桌面 Hook），御史司硬封 `--restricted` / `read-only` / `EnableWriteTools=False`；
  - [dispatch_officer.py](./scripts/dispatch_officer.py) 收尾自动校验主仓 + `readonly_deps` 依赖仓污染与 `allowed_paths` 白名单，支持同仓 `--isolate-shard` Worktree 分片；
  - [watch_milestone.py](./scripts/watch_milestone.py) 全适配流式监听 + `loop_warning` 死循环预警 + `busy_building` 编译子进程树防误报；
  - 统一「重周期计次 + 稳态点三段式负向知识接力」替换机械消息计数熔断。
