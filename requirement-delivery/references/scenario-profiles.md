# Scenario Routing Profiles, `paused` & Phased Delivery

Stage 0 先判定 `scenario_type` 裁剪流程；运行期可叠加 `paused` 与分 `phases` 交付。

## 1. 五种正交场景路由 (`scenario_type`)

| `scenario_type` | 适用任务 | `doc_output_skill` / Demo | Stage 1 主导与特殊产出 | Stage 3–6 差异化执行 |
| :--- | :--- | :--- | :--- | :--- |
| **`feature`**（默认） | 新功能开发、UI/交互改版 | 启用（若已配置） | 筹谋司主导方案；`simple` 可在 Gate 1 启用快车道 | 完整三司流程（或 `simple` 快车道） |
| **`bugfix`** | 缺陷修复、热修、异常回归 | **自动跳过** | 工造司复现定位 + 督察司明确复现步骤，出极简根因/修复方案 | 先补并必跑复现回归用例，禁夹带无关重构；Stage 6 仅核业务恢复 |
| **`tech_refactor`** | 纯技术重构、性能优化、升级 | **自动跳过** | 工造司主导范围、量化指标与回滚；督察司列零行为回归清单 | 重点核验性能/架构指标与全量零行为回归 |
| **`cross_platform_sync`** | 多端协议/字段/错误码/文案对齐、或含「双端/三端不一致」的缺陷 | 有 UI/文案变化启用 | 强制锁定 **Source of Truth**，先产出「字段 + 交互 + 既有 UI 保留边界」跨端契约对齐矩阵再派发 | Stage 3/4 默认按仓并行派发（分键 `cli_sessions`）；Stage 5/6 逐端对照矩阵核验 |
| **`spec_only`** | 仅出需求文档与 Demo / 纯调研 | 启用（若已配置） | 跑完 Stage 0–1（含源码核实、可选 `/grill-me` 与 Demo） | **Gate 1 确认即闭环**：清理临时路径、保留业务文档/Demo、置 `meta.json` `completed`；日后开发可从该目录直入 Stage 3 |

## 2. 运行期修饰状态

- **`paused` 挂起态**：等待外部评审（如产品审 Demo）期间需聊无关任务时，在 `meta.json` 记 `paused_from_stage` 并置 `current_stage = "paused"` 临时解锁；用户要求恢复时还原 `paused_from_stage` 重新锁定推进。
- **分 `phases` 交付与多工单批次台账**：涉及 4–6+ 仓的超大改造可在 Stage 1 / Gate 1 拆为独立 Phase，每个 Phase 独立走完 `Stage 3 -> 4 -> 5 -> 6 -> Gate 4`，全部完成后再终态清理并标记 `completed`。若单次合并处理多张独立工单，必须在 `01-requirement-spec.md` 顶部维护唯一工单台账（ID / 纳入范围 / 最新状态），交付前回查防遗漏。
