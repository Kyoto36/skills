# Scenario Routing Profiles (`v1.1.1`), `paused` & Phased Delivery

Stage 0 先判定 `scenario_type` 与 `difficulty`，**处理组织严格与问题等级挂钩**，并在 Gate 1 第一行显式亮牌定性；运行期可叠加 `paused` 与分 `phases` 交付。

## 0. 按问题等级挂钩激活组织（防小需求拉重组织）

| 问题等级 (`difficulty`) | 判定条件 | 激活处理组织 | Stage 5 (Gate 2) 验收方式 |
| :--- | :--- | :--- | :--- |
| **`simple`（极简无真机）** | 单仓、改动 ≤ 3 文件、无真机/跨端诉求、有自动化单测覆盖 | **仅 2 司：枢密司 + 工造司**（跳过绘卷、御史与外部督察司 CLI） | 工造司改码自测后，**由枢密司本地核对 `git diff` 并独立复跑自动化单测**直接完成 Gate 2/3（全程 2–4 分钟） |
| **`simple`（需真机）** | 局部小改但需真机/模拟器实测 | **3 司：枢密司 + 工造司 + 督察司**（跳过绘卷、御史） | 合并 Stage 3B+5，由督察司直接真机实测 |
| **`standard`** | 常规功能、多文件或多端改动 | **4–5 司：枢密 + 筹谋 + 工造 + 御史 + 督察**（无 Figma 大 UI 加绘卷） | 完整 Stage 4R 御史只读审校 -> Stage 5 督察司验收 |
| **`complex`** | 复杂跨仓、架构改造或大型新界面 | **5+1 司全员 + `task-graph.json` DAG** | 契约锁 -> 按仓并行 -> 御史微门禁 -> 按端拆路督察验收 -> 业务+视觉双验 |

## 1. 九大标准场景路由 (`scenario_type`)

| `scenario_type` | 适用任务 | 激活官署（核心 5+1 司裁剪） | 特殊产物与差异化链路 |
| :--- | :--- | :--- | :--- |
| **`feature`** *(默认)* | 完整新功能、含新页面或大交互改版 | 枢密 + 筹谋 + **绘卷** *(无 Figma 时)* + 工造 + **御史** + 督察 | 绘卷出原型/Tokens -> Gate 1.5 -> 筹谋反推人话文档 -> Gate 1 -> Task DAG -> 御史审校 -> 真机 QA -> 业务+视觉双验 |
| **`feature_lite`** *(原 `simple`)* | 局部微调、小型单端需求 | 枢密 + 筹谋 + 工造 + 督察（自动跳过绘卷与御史） | 启用快车道：免 Stage 1 外部咨询、免独立 `02` 设计、合并 Stage 3B+5 |
| **`ui_design_only`** *(新增)* | 仅出设计稿、交互原型与视觉规范 | 枢密 + 筹谋 + **绘卷** | 绘卷产出 `design-baseline.json`、`design-preview/`、`02b-design-tokens.json` -> Gate 1.5 用户定稿即登记最终设计产物与确认，置 `completed`。Gate 1、2、3、4 记为 `not_applicable` |
| **`bugfix`** | 缺陷定位与热修回归 | 枢密 + 工造 + 督察（高风险改动加 **御史**） | 跳过 `doc_output_skill` / Demo / 绘卷；Stage 1 本地 `rg` 复现；必跑复现回归用例 |
| **`tech_refactor`** | 纯技术重构、性能优化、升级 | 枢密 + 工造 + **御史** + 督察 | 跳过 `doc_output_skill` / Demo；强制量化前后指标、回滚策略与零行为回归清单 |
| **`cross_platform_sync`** | 多端字段/错误码/文案对齐、双三端不一致 | 枢密 + 筹谋 + **绘卷** *(UI 变更)* + 多端工造 + **御史** + 督察 | 先冻结 `02d-interface-contract.md` 契约锁，再按仓并行派发与逐端验收 |
| **`api_data_migration`** *(新增)* | 后端接口扩展、Schema/数据迁移 | 枢密 + 工造 + **御史** + 督察 | 强契约锁 + 迁移脚本幂等/回滚核查 + 御史重点审计边界与并发 |
| **`security_perf_audit`** *(新增)* | 专项安全审计、性能压测与治理 | 枢密 + **御史**(主责) + 工造 + 督察 | 御史硬只读产出审计清单 -> 确认后工造修复 -> 督察压测/回归对比 |
| **`spec_only`** | 纯方案/PRD/调研定稿 | 枢密 + 筹谋（+ **绘卷** 按需） | **Gate 1 确认即闭环**：清理 `_tmp/`、保留业务文档/原型、置 `meta.json` `completed` |

## 2. 【绘卷司】按输入形态的 3 档参与度（防重复画 Demo / 防重画 Figma）

- **一句话需求（无 UI 或单按钮/改文案小改）**：**0% 跳过绘卷司**，筹谋司直接按 `doc_output_skill` 出短文档。
- **一句话需求（明显 UI / 多页交互变化，无 Figma）**：**100% 接管唯一 Demo**（筹谋司先走查代码并聊完问题 → 绘卷司产出唯一原型 + `02b-design-tokens.json` → Gate 1.5 定稿 → 筹谋司反推人话文档 → Stage 6 绘卷司做 Design QA）。
- **已提供 Figma 稿的需求**：**轻量参与、严禁重画 Demo**（开发任务的单页简单 Figma 可跳过出稿。仅设计任务在 Gate 1.5 确认原稿及约定补充；复杂多页仅由绘卷司按需通过 REST API 转译 `02b-design-tokens.json` 并补齐空/错/加载/多语言缺态；**Stage 6 由绘卷司对照原 Figma 与真机 `evidence/` 执行 Design QA**）。

## 3. 运行期修饰状态

- **`paused` 挂起态**：等待外部 PM 审 Demo 或接口联调期间需聊无关任务时，在 `meta.json` 记 `paused_from_stage` 并置 `current_stage = "paused"` 解锁当前会话；用户要求恢复时还原 `paused_from_stage`。
- **分 `phases` 交付与唯一工单台账**：4–6+ 仓超大改造拆为独立 Phase，每 Phase 走完 `Stage 3 -> 4 -> 5 -> 6 -> Gate 4`；多工单批处理须在 `01` 顶部维护唯一工单台账，终验前回查防遗漏。
