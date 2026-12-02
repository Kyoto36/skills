# Scenario Routing Profiles, Paused State & Phased Delivery

在保持 7 阶段主骨架不变的前提下，Stage 0 先判定本次任务的 **`scenario_type`**，自动裁剪不必要的外挂业务文档、Demo 或咨询步骤；运行期可叠加 **`paused` 挂起态** 与 **分 Phase 交付**。

## 1. 五种正交场景路由 (`scenario_type`)

| `scenario_type` | 适用任务 | 是否启用 `doc_output_skill` / HTML Demo | Stage 1 主导与特殊产出 | Stage 3–6 差异化执行 |
| :--- | :--- | :--- | :--- | :--- |
| **`feature`**（默认） | 新功能开发、界面/交互改版 | **启用**（若已配置） | 需求官主导业务方案；`simple` 难度可在 Gate 1 启用 Fast-Track | 完整三官流程（或 `simple` 快车道） |
| **`bugfix`** | 线上缺陷修复、热修、异常回归 | **自动跳过** | **技术官**前置复现与定位根因 + **测试官**明确复现步骤，输出极简「根因与最小修复方案」 | 要求先补/必跑复现回归用例，严禁夹带无关重构；Stage 6 需求官仅核对业务表现恢复 |
| **`tech_refactor`** | 纯技术重构、性能优化、依赖/SDK 升级 | **自动跳过** | **技术官**主导范围、量化指标与回滚策略；**测试官**列「零行为回归清单」；需求官仅守业务红线 | 重点验证性能/架构目标与全量零行为回归 |
| **`cross_platform_sync`** | 多端协议/字段/错误码/文案同步对齐 | 按需（有界面/文案变化启用） | 强制锁定 **Source of Truth（真源端）**，产出「跨端契约对齐矩阵」（字段/错误码/文案/各端行为） | Stage 3/4 默认按仓库并行派发技术官（分键 `cli_sessions`）；Stage 5/6 逐端对照矩阵核验 |
| **`spec_only`** | 仅出需求文档与原型 Demo、或纯方案调研（暂不开发） | **启用**（若已配置） | 完整跑完 Stage 0–1（含源码核实、可选 `/grill-me` 与 HTML Demo） | **Gate 1 确认交付即闭环**：清理 Stage 1 临时路径，保留业务文档/Demo，置 `meta.json` 为 `completed` 解锁会话；日后确认开发时可基于该目录直入 Stage 3 |

## 2. 运行期修饰状态

### A. `paused` 挂起态（等待外部确认时临时解锁）

- **触发时机**：例如 Gate 1 已产出业务文档与 HTML Demo 发给产品/业务方评审，等待外部回复期间用户需要在同一对话处理其他无关事情。
- **挂起动作**：在 `meta.json` 记录 `paused_from_stage`（如 `"stage_2_gate_1_review"`），并将 `current_stage` 设为 `"paused"`，**临时解除对无关消息的流程锁定**。
- **恢复动作**：当用户明确表示“继续刚才的需求 / 产品确认通过了，继续走流程”时，主协调器重读该 `meta.json`，将 `current_stage` 恢复为 `paused_from_stage` 继续推进（恢复后重新进入受控锁定态）。

### B. 分 Phase 交付（`phases`，超大跨仓任务适用）

- 涉及 4–6+ 个仓库的超大改造，可在 Stage 1 / Gate 1 协商拆分为多个独立 Phase（例如 `Phase 1: 共享层 + 后端`、`Phase 2: 移动端各原生宿主`）。
- 每个 Phase 各自独立闭环 **Stage 3 -> 4 -> 5 -> 6 -> Gate 4 确认与阶段交付**，控制单轮 diff 体积、避免长任务上下文膨胀与验收过载；全部 Phase 完成后再执行最终全量清理并标记 `completed`。
