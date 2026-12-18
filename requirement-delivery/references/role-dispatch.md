# Role Dispatch, Dynamic Routing & Handoff Contract (`v1.1.1`)

本文件为**后端无关的通用调度契约**（绑定方式、核心 5+1 司动态选型与实战升降档、固定前缀 Handoff、重周期熔断与三段式接力）的唯一权威（SSOT）。
- 当启用角色含 `cli_tool` 时，**按需再读** [cli-runtime.md](./cli-runtime.md)；
- 当启用角色含 `custom_agent` / `prompt_role` 时，**按需再读** [session-runtime.md](./session-runtime.md)。

## 1. 三种绑定模式速查

| `binding_type` | 运行渠道 | 核心机制 |
| :--- | :--- | :--- |
| **`cli_tool`** | `dispatch_officer.py` + `watch_milestone.py` | 支持 `claude`、`codex`、`agy`、`gemini`、`custom`，统一落盘 `<tag>.last.md`、`usage` 与 `dispatch-history.jsonl` |
| **`custom_agent`** | 宿主自带的子会话派发与追问接口（Claude Code：`Agent` + `SendMessage`） | 绑定宿主已有 Agent，以宿主会话 ID 复用会话 |
| **`prompt_role`** | 同上，以 `roles/*.md` 作系统提示或 Prompt 固定前缀 | 硬只读角色必须在宿主层剥夺写工具（Claude Code：工具白名单只给 `Read`/`Grep`/`Glob`） |

## 2. 精确模型路由：默认基线 + 运行期动态升降档

`config/roles.json` (`v1.0.0`) 保存各司零 Token 探测到的精确 **`available_models`** 与推荐基线 **`default_routing`**（`selection_mode: "auto_with_baseline"`，绝不写死）：

1. **开局自主确定（亮明精确模型 ID，异构分工 + 默认 `medium` 起步）**：Stage 1 由枢密/筹谋司以 `default_routing` 为起点，按各模型擅长分工选型并在 **Gate 1 显式亮牌**供用户确认或临时覆盖：
   - **工造司**：主力编码/重构/返工锁定 `claude-sonnet-5-5 (medium)`；`claude-opus-5-5 (high)` 仅留给 Stage 3A 复杂架构与跨端契约定型，或同根因 2 轮修不掉时的精准兜底。
   - **御史司 & Stage 1 只读排查（异构交叉审校 + 独立问题强制并行）**：常规/复杂改动与静态源码只读排查默认优先用 **Codex `gpt-6.2-sol (medium)`**（仅高危安全/并发升 `high`）；≤3 文件文案/配置极简审校走 `claude-haiku-5-5 (low)`（支持 `default_routing[tier].provider` 跨引擎路由）；**严禁给御史司或只读排查派 `claude-opus-5-5`**（实测极易过度深挖、耗时翻倍）。**凡 Stage 1 调研/只读排查包含 `>= 2` 个独立排查点或无关子系统（零写冲突），必须按问题拆成多个并行只读官署同步排查**（各自写独立切片报告如 `01a-*.md`/`01b-*.md`，主控汇总），并注入明确停止条件（查清即落盘，2~3 次检索无法直接定性的边缘猜想记 `待核项` 结束），严禁把多个无关排查点塞进单个官署串行一锅炖。
   - **督察司**：简单回归用 `gpt-6-luna (low)`；常规单测与清晰真机用例用 **`gpt-6.2-sol (medium)`**；仅多端疑难复现升 `high`。
2. **运行期自动升档（Escalation）**：遇以下情况自动向高配模型/高思考等级升档，并用 `--escalation-reason` 留痕：
   - 同根因返工 **≥ 2 轮**仍未收敛；
   - 御史司查出深层架构/并发漏洞；
   - 跨端或复杂排查触发稳态切棒接力。
3. **运行期自动降档（Downgrade）**：核心设计/难点单测已通过，仅剩收尾 Lint、文案微调、补文档或简单回归验证时，主动降至中轻配模型省 Token 提速。
4. **固定锁死例外**：仅当角色配置了 `"selection_mode": "fixed"` 时严格锁定 `fixed_model` 不升降。
5. **主引擎额度触顶异构兜底与失效模型剔除**：若任一引擎触发额度/周限上限或持续服务不可用，主控须将受限角色切往剩余可用家族（含已验证可用的低成本第三备份家族），同时**保持工造司 ↔ 御史司/督察司跨家族异构交叉**（例如 Codex 额度耗尽时改为 AGY/Gemini 与 Claude 或其他可用异家族交叉，Gemini 受限时改为 Codex 与 Claude 交叉；严禁降级为同家族自写自审），并在 `meta.json` 留痕切换原因。已实测失效/下线的模型 ID（如 `gemini-pro-orchestrator-argon`）由适配器自动过滤，严禁手工强传。

## 3. 固定前缀 Handoff 与「准 · 快 · 省」铁律

1. **最小上下文铁律**：**严禁各司（CLI 或子会话）读取主控 `SKILL.md`、`workflow-state-machine.md`、`role-dispatch.md`、`scenario-profiles.md` 或无关模板**。
2. **固定前缀排序（最大化 Prefix Cache 命中）**：所有派发 Prompt 严格按**「不变在前、变化在后」**排列：
   1. 1 页角色卡（`roles/*.md`）
   2. 需求简报（`01-delivery-brief.md`，含 Stage 1 **30–50 行预消化代码签名与数据结构**）+ 冻结契约（`02b`/`02d`）
   3. **最末尾**才放本路专属 `Stage/Task/Target Files/git diff --stat/增量缺陷 ID`（确保同仓多路分片与续跑吃满前缀缓存）。
3. **Diff 优先、报告辅助**：派发 Stage 4R（御史司）与 Stage 5（督察司）时，主控自动先附上最新 `git diff --stat`（或真实变更文件清单）作为第一入口，把 `04-impl` 报告作辅助。
4. **高风险断言左移**：Stage 3B 先落盘 `03-test-cases.md` 第一节（1–3 条高风险断言）并发 `[MILESTONE]`，经主控转交工造司在 Stage 4 交付前自测。

```markdown
# Handoff 末尾增量段模板
- Run/Artifacts: <artifact_dir>/requirement-delivery/<YYYYMMDD>-<feature-slug>/
- Workspace / Allowed Paths: <path> | 白名单: <allowed_paths_or_all_isolated> | 禁改: <readonly_deps>
- Task / Stage / Session: <TaskID/Stage> (<new|relay|resume: id>) | Model: <exact_model (effort)>
- Target Files & Diff: <路径与行号 / git diff --stat>
- Verification / Guardrails: <高风险断言、日志重定向 _tmp/*.log、禁 commit、仓外临时目录/mktemp 统一建于 /tmp/rd-scratch/<run_id>/ 并登记 temp_paths（严禁散落 /tmp/<随机名>）>
```

## 4. 统一「重周期计次 + 稳态点三段式负向知识接力」熔断线

按 `<role_id>.<scope>` 存入 `meta.json.role_sessions`（兼容 `cli_sessions`）：

CLI 派发以 `--cycle-kind heavy|light` 声明当轮类型。省略或历史无分类时记为未分类。仅成功结束的 heavy 派发累加；`turn_index` 只表示次数。

1. **区分轻交互与重周期（防止汇报打断热现场）**：
   - **轻交互（0 权重，不计入熔断配额）**：高风险上报、Gate 口径确认、转交 3 条高风险断言。保留热会话以同时保准、保速、省冷重读税。
   - **重周期（+1 权重）**：一次完整代码实现、一次构建排错循环、一次基于 QA/Review 缺陷单的集中返工。
2. **双模定量熔断阈值（按各自真实口径）**：
   - **重周期上限**：连续 **`heavy_cycles >= 3`** 后的**下一个稳态检查点**触发接力换新会话；
   - **CLI 单轮累加阈值（按 provider 分档）**：`claude` `cache_read_tokens >= 4,000,000`；`codex` 每轮会重读整段前缀（实测单次派发中位 ~9M、最大 35M），阈值为 `>= 20,000,000`，否则该信号几乎恒为真而失去意义。派发结果里的 `cache_read_threshold` 会回报本轮实际取值，`roles.json` 角色项可用 `cache_read_threshold` 覆盖；
   - **原生子会话单步窗口阈值**：`transcript.jsonl` 末步 `cache_read_tokens >= 160,000`；
   - **代理提前熔断信号**：跨仓/跨 `<scope>` 切换、吞入大段未裁剪长堆栈导致上下文污染、或出现连续重复报错/幻觉信号。
3. **三段式防失忆交接单（≤ 12 行，达到换会话条件并接力时填写）**：
   - **已验证基线（2–3 行）**：当前已改文件范围与已通过的自测命令；
   - **剩余缺陷与复现（2–3 行）**：待修 Defect/AC ID 与最小复现命令；
   - **已证伪假设 / 禁止重走路径（4–6 行）**：明确写清「已试过 X/Y 均非根因」，彻底杜绝新会话重踩旧坑。
