# Workflow State Machine (7 Stages & 4 Gates)

本状态机定义 `requirement-delivery` 的全流程状态流转、场景路由（见 [scenario-profiles.md](./scenario-profiles.md)）、工作区管控、动态调参、官方真机验收及防死循环熔断规则。

## 阶段状态表

| Stage | 名称 | Owner | 准入条件 (Entry Gate) | 核心产物 / 动作 | 通过流转 (PASS) | 打回/异常处理 (FAIL / ESCALATE) |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Stage 0** | 预检、工作区配置与输入获取 | 主协调器 / 需求官 | `config/roles.json` 存在 | 扫描单仓/多仓并核查 `git status`、确定工作区（或按用户确认建多仓隔离区）、初始化 `meta.json` | 进入 Stage 1 | 缺少 `roles.json` -> 引导安装；有脏改动 -> **先上报用户**；需要建隔离区 -> **先让用户确认纳入哪些仓库**；缺输入权限 -> 向用户申请 |
| **Stage 1** | 需求分析与参数决断 | 需求官 | Stage 0 完成 | `01-requirement-spec.md`（或外挂 `doc_output_skill` 业务文档/Demo + `01-delivery-brief.md`）+ 难度评级与参数选择 | 进入 Stage 2 | 技术/边界不清 -> 并发或串行问技术官/测试官；业务待定 -> 可选 `/grill-me` 问用户或列待确认项 `Qn` |
| **Stage 2** | **Gate 1: 用户方案审查** | **User** | Stage 1 方案与简报已生成（含前置风险、工作区方案与调参决定） | 用户/产品审批意见 | 同步进入 Stage 3A & 3B | 不满意或需调整 -> 回到 Stage 1 返工 |
| **Stage 3A** | 技术方案与直接执行 | 技术官 | Gate 1 通过 | `02-tech-design.md` | 不设前置审批，直接进入 Stage 4 实现（在需求官指定工作区、使用选定参数） | 执行期发现新重大风险 -> 暂停受影响改动，经 `需求官 -> 用户` 上报确认 |
| **Stage 3B** | 测试用例编写 | 测试官 | Gate 1 通过 | `03-test-cases.md`（含 [verification-matrix.md](./verification-matrix.md) 选定的官方测试方式） | 就绪，等待 Stage 4 完成 | 发现 AC 不可测或缺少真机/环境 -> 反馈需求官或向用户申请 |
| **Stage 4** | 功能开发与自测 | 技术官 | `02-tech-design.md` 完成 | 仅在用户确认的工作区/隔离仓库内修改代码（**全仓库禁止自动 commit**）+ `04-implementation-report.md` | 进入 Stage 5 | 自测未过 -> 内部修复至构建/自测通过；发现新风险或需改动未纳入隔离的仓库 -> 经 `需求官 -> 用户` 上报 |
| **Stage 5** | **Gate 2: 测试官官方验收** | 测试官 | Stage 3B & Stage 4 均完成 | 按官方真机/自动化矩阵实测，产出 `05-qa-acceptance-report.md` | 进入 Stage 6 | `FAIL` -> 退回 Stage 4 修复并重新验收，直至满足测试；陷入僵局/缺设备则熔断升级用户 |
| **Stage 6** | **Gate 3: 需求官功能验收** | 需求官 | Gate 2 (`PASS`) | 业务闭环与真机/Figma 还原核验，产出 `06-requirement-acceptance.md` | 进入 Stage 7 | `FAIL` -> 退回 Stage 4 修复（若用例遗漏同步补入 `03-test-cases.md`），重走 Gate 2 -> Gate 3 |
| **Stage 7** | **Gate 4: 用户终验、提交与三层清理** | **User** -> 需求官 | Gate 2 & Gate 3 均 `PASS` | 汇总产物与分仓 diff；用户确认后逐仓 `git commit`（若合入隔离区遇到冲突先暂停上报用户解决，解决前不删隔离区）、执行三层清理（隔离 `worktree` + `temp_paths` + 过程性文档），并将 `meta.json` 置为 `completed` | 流程结束 (`COMPLETED`) | 用户提出调整 -> 按性质路由至 Stage 1 或 Stage 4（由对应官员处理） |

## `simple` 轻量快车道（Fast-Track）

当需求官在 Stage 1 评定难度为 `simple` 且经 Gate 1 用户同意启用快车道（`workflow.fast_track_for_simple`）时，允许精简外部 CLI 冷启动次数：
1. **Stage 1 按需咨询**：需求官已通过源码确认清楚且无架构风险时，**跳过**外部技术官/测试官咨询，直接出方案与精准文件/行号列表；
2. **Stage 3A+4 合并**：免写独立 `02-tech-design.md`，技术官直接在 `04-implementation-report.md` 附 5 行简述并编码自测；
3. **Stage 3B+5 合并**：免单独提前起 Codex 写用例，等技术官开发完成后**单次**调用测试官补齐验收项、执行实测并输出 `05-qa-acceptance-report.md`。

## 会话粘性、反越权与异常中止闭环

1. **状态锁定**：一旦在当前对话创建 `<artifact_dir>/requirement-delivery/<run_id>/meta.json` 且 `current_stage` 既非 `completed`、`aborted`，也非 `paused`，本对话进入**受控交付态**。
2. **续轮自动路由**：用户后续发出的任何消息（即使未再提及 `requirement-delivery`、或经过 `/compact`），主协调器必须先读取该 `meta.json` 并继续按状态机执行：
   - 审批通过 -> 进入下一阶段（若 `scenario_type == "spec_only"` 则在 Gate 1 后即完成闭环）；
   - 修改需求/方案 -> 回到 Stage 1（需求官）；
   - 缺陷修复/补充改动 -> 回到 Stage 4（技术官 `--resume`）并重走 Stage 5（测试官 `resume`）与 Stage 6；
   - **`paused` 挂起与恢复**：当等待外部确认（如产品审业务文档/Demo）需要同一对话先聊别的时，记录 `paused_from_stage` 并将 `current_stage` 设为 `"paused"` 临时解锁；待用户说恢复时，还原 `paused_from_stage` 继续推进；
   - **异常中止 (`aborted`) 清理闭环**：用户在任一阶段明确取消流程时，先向用户确认是否丢弃未提交改动，随后统一清理已建隔离 `git worktree` / `<isolated_root>`、`meta.json.temp_paths` 与过程性文档，最后将 `meta.json.current_stage` 设为 `"aborted"` 解锁会话。
3. **禁止绕过**：锁定期间**严禁**主协调器或需求官直接修改业务源码，也**严禁**跳过技术官编码或测试官验收。

## 收敛与防死循环熔断机制

本流程**不设固定死板的数字轮次上限**，而以“满足需求澄清 / 通过测试验收”为收敛目标，由各阶段 Owner 执行**语义停滞检测（Semantic Stall Detection）**：

1. **Stage 1（Owner：需求官）**：持续交互直到足以写出可执行方案；若连续问答无增量信息或出现不可调和冲突，停止内耗并升级用户。
2. **Stage 5（Owner：测试官）**：不设固定返工上限，直到所有必过测试用例 `PASS`；但若出现以下任一情况立即熔断并升级用户：
   - **零进展重复**：连续两轮出现完全相同的失败用例与根因；
   - **双向震荡**：修 A 坏 B、修 B 坏 A；
   - **环境/设备阻塞**：缺少真机、模拟器、测试账号或权限，代码无法绕过；
   - **需求矛盾**：实现测试时暴露 `01-requirement-spec.md` 内部自相矛盾。
3. **Stage 6（Owner：需求官）**：同理，需求验收打回若陷入零进展、震荡或需求前提冲突，立即升级用户裁决。
