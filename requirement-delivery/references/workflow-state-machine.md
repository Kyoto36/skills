# Workflow State Machine, Workspace & Cleanup Lifecycle (`v1.2.0`)

本文件为 **全流程阶段状态机、工作区多仓隔离与围栏、执行期风险上报、快车道、会话粘性与三层清理** 的唯一权威（SSOT）。

## 1. 阶段状态表（Core Stages & Gates，按 `scenario_type` 自动裁剪）

| Stage | Owner | Entry Gate | 核心动作与产物 | PASS 流转 | FAIL / ESCALATE |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **0** 预检与路由 | **枢密司**（主控） | `config/roles.json` 存在 | `probe_env.py` 探测 CLI/精确模型/在线真机；判定 `scenario_type`；扫描单/多仓并建工作区；初始化 `meta.json` | Stage 1 | 缺 `roles.json` -> 引导安装；有脏改动 -> 先上报；建隔离区 -> 先让用户选仓 |
| **1** 需求与选型 | 筹谋司（`bugfix`/`tech_refactor`: 工造司） | Stage 0 完成 | 输出 `01` 简报（含**预消化代码包**）与业务方案；按 `default_routing` 选定各司**真实模型全名** | 有自出设计 -> Stage 1.5；否则 -> Gate 1 | 架构/边界疑问 -> 按需咨询；业务待拍板 -> `/grill-me` |
| **1.5** 自主设计 *(按需)* | **绘卷司** | Stage 1 需要出设计稿 | 提取 `design-baseline.json`，产出 `design-preview/`（屏内纯净 + 6 态 + 多语言）+ `02b-design-tokens.json` + `02a-design-spec.md` | **Gate 1.5** 用户定稿。仅设计（`ui_design_only`）记录确认和交付物，立即置 `completed`。其余需业务文档的场景由筹谋反推文档后进 Gate 1 | 不满意 -> 退回绘卷司低成本返工 |
| **2** **Gate 1 审查** | **User** | Stage 1（及 1.5）就绪 | **顶部强制输出 `【定性】` + `【我的理解】`（人话复述对齐）双卡片**：免需求文档/直接改场景（`bugfix`/`tech_refactor`/`simple`/`feature_lite`）必用 ≤8 行人话讲清「现状问题 / 目标效果 / 不改什么 / 怎么算过」，有 PRD/Demo 场景给 3 行核心摘要；用户确认后的复述原样写入 `01-delivery-brief.md` 顶部作为工造司与督察司锚点；同次审查工作区与实测前置条件。**单会话规模护栏**：若需求跨 **>1 期或 >3 个独立功能模块**，Gate 1 必须优先建议按独立模块拆成多个并行会话/交付单（而非单会话连跑多期 50+ 轮派发把主控上下文滚到上亿缓存） | Stage 3（仅 `spec_only` 在此闭环） | 退回 Stage 1 / 1.5；等外部确认 -> `paused` |
| **3** 设计/DAG/用例 | 工造司 & 督察司 | Gate 1 通过 | 跨端先冻结 `02d-interface-contract.md`；复杂多模块建 `task-graph.json`（用 `task_graph.py` 校验）；督察司前置 1–3 条高风险断言再写 `03-test-cases.md` | Stage 4 | 发现重大新风险 -> 暂停受影响部分经 `筹谋/枢密 -> 用户` 上报 |
| **4** 开发与自测 | 工造司 | 契约/设计就绪 | 在 `allowed_paths` 与枢密自动分配的工作区/Worktree 分片（`--isolate-shard` 单仓分片或 `combo_workspace.py` 多仓组合 Worktree）内编码，遵守 Narrow Task（≤5 文件目标）与 No-Slop 红线，日志重定向采样、同步旧断言、跑通 `verify_cmd`，写 `04` 报告；**收尾先跑 0-Token `preflight_gate.py`（多仓用 `--repos` 单命令批量预检）** | `preflight` 过且 `standard`/`complex` -> **Stage 4R**；`feature_lite` -> Stage 5 | `preflight` 命中 No-Slop/未授权脚本或自测未过 -> 直接退回工造司修正；越界/依赖仓污染 -> 拦截修正 |
| **4R** **微门禁审校** *(按需)* | **御史司** (`readonly=true`) | `preflight_gate.py` 通过 | **硬只读**结合 `preflight` 摘要审查 `git diff`（架构/契约/Tokens/旧单测/并发安全/新增工具脚本归属），产出 `04r-code-review.md` | `PASS` -> Stage 5 | `CHANGES_REQUESTED` -> 退回 Stage 4 修 `BLOCKER` |
| **5** **Gate 2 验收** | 督察司 *(`simple` 无真机小改: 枢密司)* | Stage 3B & 4/4R 完成 | `simple` 单仓 ≤3 文件且无真机需求时，由**枢密司直接核 `git diff` + 本地独立复跑自动化单测**完成 Gate 2；其余由督察司 **Diff 优先** + 官方真机/自动化实测，产出 `05-qa-acceptance-report.md` | Stage 6 | `FAIL` -> 退回 Stage 4（按需自动升档模型）；触发熔断 -> 升级用户 |
| **6** **Gate 3 验收** | 筹谋司 & **绘卷司** | Gate 2 `PASS`（或用户接受待验项） | 筹谋核 AC 与业务闭环；有 UI 时绘卷对照 `evidence/` 与 Tokens 产出 `06b-design-qa.md`；合写 `06-requirement-acceptance.md` | Stage 7 | `FAIL` -> 退回 Stage 4（先改 Demo 再重出文档）并重走 Gate 2->3 |
| **7** **Gate 4 收尾** | **User** -> 枢密司 | Gate 3 通过 | 呈报 `01`–`06`、分仓 diff、**新增工具脚本三桶清单**（确认随仓保留 vs `_tmp/` 清理）与 **Error -> Harness 复盘（若发生返工/漏测，提炼 1 条可沉淀护栏供拍板）**；按用户明确授权逐仓提交，登记实际版本与逐项证据后清理，置 `meta.json` `completed` | `COMPLETED` | 微调 -> 按性质退回 Stage 1 / 4 |

## 2. 工作区供应、只读依赖防污染与风险上报（SSOT）

1. **多仓拓扑、脏基线与隔离分片**：
   - **只扫本次任务实际涉及的仓库**：以用户指定或 `meta.json.workspace.repos` 登记的仓库为准逐仓执行，工作区根目录下的其他目录一律不扫、不列举、不检索（部分工作区的 `AGENTS.md` 明令禁止越界扫描）；仓内跳过 `node_modules`、`build`、`.dart_tool`。已有未提交改动必须先上报用户；原位继续则记录 `meta.json.workspace.baseline_dirty_files`，按派发前后的文件内容和索引状态校验，启动时已脏的文件也在核对范围内。
   - **全自动三级工作区与 Worktree 调度（绝不把「要不要建 Worktree」甩回用户指定）**：由枢密司在 Stage 1/3 分析完任务模块边界与文件耦合度后自动决定，并在 Gate 1 直接呈现排布方案供用户一眼确认：
     1. **Tier 1（热工作区优先）**：多路并行任务优先自动分配空闲且干净的预热完整工作区（免冷构建与依赖重装）；
     2. **Tier 2（自动建 Worktree 扩容）**：当独立并行任务超过空闲热工作区数量，或同一子仓拆出互不冲突的多模块需并行写码时，枢密司自动建临时 Git Worktree 隔离——单仓独立模块自动传 `--isolate-shard`（`<run_dir>/_tmp/shards/<tag>`，重试自动复用）；涉及同级相对路径联动的多仓模块自动调用 `python3 <skill_dir>/scripts/combo_workspace.py create` 在 `<run_dir>/_tmp/combo-workspaces/<name>/` 建组合 Worktree（涉及改动的子仓各自 `git worktree add`，未改动的兄弟仓自动挂只读软链保住 `../` 相对路径）；
     3. **Tier 3（强耦合串行）**：改动同一批核心文件的强耦合任务自动排为串行依赖，不强行并发制造合并冲突。
2. **依赖仓防污染与路径白名单**：`readonly_deps` 在调度结束（CLI 自动 / 会话由枢密跑 `git status`）必检；任何新增修改均属违规拦截。
3. **依赖工具与在线真机探测**：Stage 0 执行 `python3 <skill_dir>/scripts/probe_env.py --devices [--extra-tools ...]` 并写入 `meta.json`。缺工具时先问用户是否安装，不静默长期降级。
4. **Gate 1 实测前置与动态升降档授权**：同一次审查确认设备、构建、测试账号、数据、沙箱及各司精确模型；`meta.json.verification` 分别记录自动化、真机与真实接口状态。

## 3. 会话粘性、`paused`、`aborted` 与三层清理（SSOT）

1. **状态锁定与跨会话防双写**：
   - `meta.json.current_stage` 非 `completed`/`aborted`/`paused` 时严禁绕过工造司改码或跳过御史/督察验收（`paused` 解锁无关对话，恢复时还原 `paused_from_stage`）。
   - **跨会话接力**：当用户或宿主（如 Orca 事项）显式指明外部 `<run_dir>/meta.json` 恢复路径时，以 `meta.json` 作为唯一阶段真相源（外部事项静态描述仅作索引，不作为阶段依据），核对已完成步骤与活跃派发后再继续，严禁重复派发已完成任务。
   - **单写者会话租约**：新会话正式接管时更新 `meta.json.orchestration.active_chat_id`（并在支持归属转移的宿主同步转移事项所属会话，如 `orca bot item reassign <n> --to bot:<name> --chat <new_chat_id>`）。若旧会话后续仍被延迟的审批回调（如 `ORCA:ITEMS`）唤醒，必须先核对 `meta.json.orchestration.active_chat_id`；发现已切给新会话时**严禁继续执行或写回产物**，仅将回调内容转交 `active_chat_id` 后静默结束。
2. **三层清理（Gate 4 用户确认清理且已记录实际提交或本地未提交状态后，或 `aborted` 确认丢弃改动后执行）**：
   - **Layer 1（隔离工作区）**：整合推送统一调用 `python3 <skill_dir>/scripts/safe_integrate.py --worktree <wt> --target-branch <branch> [--main-workspace <main>]`（严禁从子 worktree 硬拨主仓分支指针，仅在主仓干净时快进同步）；核对 `_tmp/shards/` 与 `combo_workspace.py status` 均已整合或获明确丢弃授权后，调用 `combo_workspace.py cleanup`（及 `git worktree remove`）回收本次创建的 worktree、软链与临时分支，绝不触碰原兄弟仓实体。
   - **Layer 2 & 3（外部临时路径与过程性文档）**：先按交付工单/AC/用例填写 `meta.json.verification.items`，逐个核对证据可打开（指向临时路径的先转存至 `evidence/`），并将 `meta.json.current_stage` 置为 `completed`/`aborted`。随后执行 `python3 <skill_dir>/scripts/cleanup_run.py --run-dir <run_dir> --stage7 --apply`（默认 dry-run，自动清理 `/tmp/rd-scratch/` 沙箱内的 `meta.json.temp_paths`、`_tmp/` 过程文件及 `01-delivery-brief.md`、`02`–`06`、`04r`、`06b`、`task-graph.json`、`design-baseline.json`，严格保留最终业务文档、`design-preview/`、`02b-design-tokens.json`、`evidence/`、`meta.json`、`dispatch-history.jsonl` 以及任何未回收的非空 worktree）。定期巡检可用 `cleanup_run.py --state-root <root> --older-than-days 3` 零 Token 审计碎片膨胀。
3. **语义停滞熔断**：遇连续两轮同根因零进展、双向震荡、物理阻塞或前提自相矛盾立即升级用户。
