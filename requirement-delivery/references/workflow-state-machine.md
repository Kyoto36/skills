# Workflow State Machine (7 Stages & 4 Gates)

本状态机定义 `requirement-delivery` 的全流程状态流转、工作区管控、动态调参、官方真机验收及防死循环熔断规则。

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
| **Stage 7** | **Gate 4: 用户终验、提交与清理** | **User** -> 需求官 | Gate 2 & Gate 3 均 `PASS` | 汇总 Artifacts（`01`–`06`）与分仓库 diff；用户确认无误后逐仓 `git commit` 并清理新建的全部隔离 `worktree` 与根目录 | 流程结束 (`COMPLETED`) | 用户提出调整 -> 按性质路由至 Stage 1 或 Stage 4 |

## 收敛与防死循环熔断机制

本流程**不设固定死板的数字轮次上限**，而以“满足需求澄清 / 通过测试验收”为收敛目标，由各阶段 Owner 执行**语义停滞检测（Semantic Stall Detection）**：

1. **Stage 1（Owner：需求官）**：持续交互直到足以写出可执行方案；若连续问答无增量信息或出现不可调和冲突，停止内耗并升级用户。
2. **Stage 5（Owner：测试官）**：不设固定返工上限，直到所有必过测试用例 `PASS`；但若出现以下任一情况立即熔断并升级用户：
   - **零进展重复**：连续两轮出现完全相同的失败用例与根因；
   - **双向震荡**：修 A 坏 B、修 B 坏 A；
   - **环境/设备阻塞**：缺少真机、模拟器、测试账号或权限，代码无法绕过；
   - **需求矛盾**：实现测试时暴露 `01-requirement-spec.md` 内部自相矛盾。
3. **Stage 6（Owner：需求官）**：同理，需求验收打回若陷入零进展、震荡或需求前提冲突，立即升级用户裁决。
