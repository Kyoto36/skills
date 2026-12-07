# 三司会审 (`requirement-delivery` v1.1.1)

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

## `v1.1.1` 修复（基于 6 次真实运行 / 115 次派发的日志复盘）

- **只读 `git` 不再被误杀**：上一版的 `Bash(git branch *)` / `Bash(git stash *)` 式通配会把 `git branch --show-current`、`git stash list`、`git worktree list`、`git merge-base` 一并拒掉。现改为按「写动词 + 写子命令 + 写标志」精确列举，实测 13 条只读命令全部放行、27 条写命令全部拦截。
- **御史司白名单补齐**：只读审查常用的 `grep`/`cat`/`head`/`tail`/`ls`/`wc`/`cmp`/`diff`/`jq`/`stat`/`git blame`/`git branch`/`git merge-base` 等纳入白名单，不再把审查轮次浪费在被拒的取证命令上。
- **官署不再翻主控文档**：真实日志里官署共读了 20 次主控 `SKILL.md` / `references/`。现在这些路径对子官署直接硬拦（含符号链接别名），`mobile-device-qa` 等外挂 Skill 不受影响。
- **熔断阈值按 provider 分档**：`codex` 每轮重读整段前缀（实测单次派发中位 ~9M、最大 35M 缓存读），统一的 4M 阈值几乎恒为真。`claude` 维持 4M，`codex` 提到 20M，`roles.json` 可按角色覆盖，派发结果回报本轮实际取值。
- **Codex 成本可见**：Codex 只报 Token 不报价，现按模型档位估算 `cost_usd_estimated`（区分新鲜输入 / 缓存读 / 输出）。
- **网关 `BASE_URL` 自愈**：`ANTHROPIC_BASE_URL` 带 `/v1` 后缀时 `--restricted` 模式会间歇性报「模型不存在」（`--bare` 不受影响），派发器统一归一化掉尾部 `/v1`。

## `v1.1.0` 修复（基于 `claude` 2.1.332 实测校准）

本轮逐条实测了 Claude CLI 的真实行为，修掉按文档推断导致的失效护栏：

- **御史司能真正审 Diff**：`--restricted` 会连 `Bash` 一起剥离，导致只读审查官跑不了 `git diff`。现改为 `--tools Read,Grep,Glob,Bash` + 只读命令白名单（`git diff/show/status/log`、`rg`），并把 `readonly_deps` 随 `--add-dir` 带入；写文件与 `git commit` 仍被自动拒绝。
- **仓库规则真正送达**：`--bare` 不读 `CLAUDE.md`，两种模式都不读 `AGENTS.md`；现由 `--append-system-prompt-file` 显式注入当前仓库的规则文件。
- **嵌套调用不再「未登录」**：宿主注入的 `CLAUDECODE` / `CLAUDE_CODE_*` 会让子进程鉴权失败；派发器统一清洗，并把 Token 导出为真实环境变量（`--bare` 不认 `--settings` 的 `env` 块）。
- **不再误带用户 Hook**：除非配置了 `apiKeyHelper`，否则不再传入用户 `settings.json`（整份传入会把全部 Hook 重新激活，只读模式尤甚）。
- **偷跑提交拦得住**：旧审计只比对脏文件，官署 `commit` 后工作区变干净反而「审计通过」。快照新增 `HEAD` / 当前分支 / `refs/stash`，越权提交记为 `git_state_mutated` 并以非零码拦截。
- **`git` 禁令补洞**：`Bash(git commit *)` 式规则可被 `git -C`、`git -c` 绕过，现对 17 个写动词全部补齐通配形式。
- **静默拦截可见**：`--permission-prompts none` 下被拒的工具调用会记入派发结果 `permission_denials`。
- **Prompt 走 stdin**：避免大 Diff handoff 触顶 `ARG_MAX`，也不再在 `ps` 中泄露。
- **工具集如实告知**：`--bare` 工具集被钉死为 `Bash,Edit,Read`（`--tools` 只能收窄），角色卡据此说明用 `cat >` 建文件、用 `rg` 搜索；标准模式则裁掉 `Task/Cron*/Workflow` 等无关工具。
- **其他**：模型探测按最近使用而非字母序、补齐 `xhigh`/`max` 思考档、移除未经核实的写死单价；Stage 0 只扫本次涉及的仓库；子会话文档改为「先认宿主能力再找接口名」，并给出 Claude Code 的实际对应。

## `v1.0.0` 核心升级特性

- **双模统一运行时内核**：彻底剥离“CLI 默认化”硬编码，将通用调度契约（[role-dispatch.md](./references/role-dispatch.md)）与 [cli-runtime.md](./references/cli-runtime.md) / [session-runtime.md](./references/session-runtime.md) 解耦；CLI（`claude`/`codex`/`agy`/`gemini`/`custom`）、宿主原生子会话与混合部署均享同等级观测与护栏。
- **精确模型透明化 & 动态升降档**：通过 [probe_env.py](./scripts/probe_env.py) 零 Token 捞出本机真实模型 ID（如 `claude-opus-5-5`、`gpt-6.2-sol`、`gemini-4-neon-high`），在 `roles.json` 配置 `default_routing` 基线，运行期支持按实战返工/收尾自动升降档并在 Gate 1 与历史记录显式亮牌。
- **准 · 快 · 省工程防线**：
  - Claude 后台默认 `--bare`（跳过 Hook/LSP/插件，工具集为 `Bash,Edit,Read`），御史司硬封 `--restricted` + 只读工具白名单（Codex `read-only`；原生子会话则在宿主层剥夺写工具）；
  - [dispatch_officer.py](./scripts/dispatch_officer.py) 收尾自动校验主仓 + `readonly_deps` 依赖仓污染与 `allowed_paths` 白名单，支持同仓 `--isolate-shard` Worktree 分片；
  - [watch_milestone.py](./scripts/watch_milestone.py) 全适配流式监听 + `loop_warning` 死循环预警 + `busy_building` 编译子进程树防误报；
  - 统一「重周期计次 + 稳态点三段式负向知识接力」替换机械消息计数熔断。
