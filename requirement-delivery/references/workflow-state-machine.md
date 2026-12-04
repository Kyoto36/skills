# Workflow State Machine, Workspace & Cleanup Lifecycle

本文件为 **7 阶段状态机、工作区多仓隔离、执行期风险上报、`simple` 快车道、会话锁定与三层清理** 的唯一权威定义（SSOT）。

## 1. 阶段状态表（7 Stages & 4 Gates）

| Stage | Owner | Entry Gate | 核心动作与产物 | PASS 流转 | FAIL / ESCALATE |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **0** 预检与供应 | 主协调器 / 筹谋司 | `config/roles.json` 存在 | 判定 `scenario_type`（[scenario-profiles.md](./scenario-profiles.md)）、扫描单/多仓并建工作区、获取输入、初始化 `meta.json` | Stage 1 | 缺 `roles.json` -> 引导安装；有脏改动 -> 先上报用户；建隔离区 -> 先让用户选仓；缺权限 -> 申请 |
| **1** 需求与调参 | 筹谋司（`bugfix`/`tech_refactor`: 工造司） | Stage 0 完成 | 输出 `01-requirement-spec.md` 或外挂人话业务文档/Demo + `01-delivery-brief.md`，定难度/参数/快车道/Phases | Stage 2 | 存在架构/边界疑问 -> 按需咨询工造司/督察司；业务待拍板 -> `/grill-me` 或留 `Qn` |
| **2** **Gate 1 审查** | **User** | Stage 1 产物就绪 | 审查方案、工作区方式、参数和实测前置条件 | Stage 3A & 3B（`spec_only` 直接闭环） | 需改方案 -> 退回 Stage 1；等外部 PM 评审 -> 置 `paused` |
| **3A** 技术设计 | 工造司 | Gate 1 通过 | 写 `02-tech-design.md`（不设前置审批，直接进 Stage 4） | Stage 4 | 发现重大新风险 -> 暂停受影响改动，经 `筹谋司 -> 用户` 上报 |
| **3B** 用例编写 | 督察司 | Gate 1 通过 | 先把 1–3 条本次高风险断言交给工造司，再按 [verification-matrix.md](./verification-matrix.md) 完成 `03-test-cases.md` | 等待 Stage 4 | AC 不可测或缺真机/账号 -> 反馈筹谋司或向用户申请 |
| **4** 开发与自测 | 工造司 | `02-tech-design.md` 完成 | 在指定工作区编码，跑通构建、静态检查和自测（含已交接的高风险断言），写 `04-implementation-report.md`，保持未提交 | Stage 5 | 自测未过 -> 内部修通；需改未隔离仓库或遇新风险 -> `筹谋司 -> 用户` |
| **5** **Gate 2 验收** | 督察司 | Stage 3B & 4 完成 | 执行官方真机/自动化测试，写 `05-qa-acceptance-report.md` | Stage 6 | `FAIL` -> 退回 Stage 4；触发语义熔断/缺设备 -> 升级用户 |
| **6** **Gate 3 验收** | 筹谋司 | Gate 2 `PASS`，或其余必验项已通过且用户明确接受所有待验的必验项 | 核验业务闭环与真机/Figma/Demo 还原（规则微调则先改 Demo 再定稿业务文档），写 `06-requirement-acceptance.md` | Stage 7 | `FAIL` -> 退回 Stage 4（漏测补入 `03-test-cases.md`）并重走 Gate 2->3 |
| **7** **Gate 4 收尾** | **User** -> 筹谋司 | Gate 3 验收通过，已记录 Gate 2 结果和用户接受的待验项（如有） | 呈报 `01`–`06`、分仓 diff 与清理清单；用户确认后逐仓 `git commit` + 三层清理，置 `meta.json` `completed` | `COMPLETED` | 需微调 -> 按性质退回 Stage 1 或 Stage 4 |

## 2. 工作区供应、动态输入与风险上报（SSOT）

1. **多仓拓扑与脏工作区规则**：
   - 默认复用 **筹谋司当前项目目录**（支持单仓或包含多个子 Git 仓的组合目录）。先跳过 `node_modules`、`build`、`.dart_tool` 等依赖/构建目录扫描全部 Git 仓与 `git status`。
   - 若任一仓库**已有未提交改动**，**必须先上报用户**决定是否隔离；若用户确认原位继续且保留无关既有脏改动，在 `meta.json.workspace.baseline_dirty_files` 记录开局脏文件快照，Stage 4/5 源码防误改校验**仅比对相对该基线的新增改动**，避免把既有脏文件误判为越界修改而白返工。
   - 无论用户要求还是脏改动确认后新建隔离区，**严禁擅自只隔离单仓**：列出全部发现的仓库（分支、脏状态、关联度），由**用户确认纳入哪些仓库**，再在 `<isolated_root>` 下按原相对路径逐仓建 `git worktree`；未纳入的同级仓保持只读。
   - Stage 4–6 全程保持未提交；Gate 4 确认提交若合入隔离区遇到冲突，**先暂停上报用户解决，解决前严禁删隔离区**。
2. **动态输入**：支持文本、本地文件、飞书、网页、Figma 等；缺权限/登录/测试设备时主动向用户申请。Figma 优先 `FIGMA_TOKEN` REST API（严禁打印/持久化 Token），仅不足时浏览器只读兜底并说明原因。
3. **执行期风险上报链**：Stage 1 前置重大风险入 `01-delivery-brief.md`（或 `01-requirement-spec.md`）；Stage 3/4 发现未预见重大风险时，工造司暂停受影响改动，经 **`工造司 -> 筹谋司 -> 用户`** 裁决，严禁私自降级或裁剪 AC。
4. **依赖工具与在线真机主动探测（防长期降级与漏测）**：
   - Stage 0 预检可执行 `python3 <skill_dir>/scripts/dispatch_officer.py --check-env --check-devices [--extra-tools <当前平台工具>]` 同步检测已绑定的各司 CLI、`git`、`rg`、当前仓库所需平台工具（如 `adb`/`hdc`/`flutter`/`xcrun`/`node`）以及已连接的物理真机，并将探测到的在线真机写入 `meta.json`。
   - 任一阶段遇到必需或高频辅助工具未安装时，**不要静默长期回落降级**：向用户说明缺失工具、用途与官方推荐安装方式（优先官方校验二进制落 `~/.local/bin` 或现有包管理器，复用本机代理），**询问用户是否现在安装**；用户确认后直接安装并实测可用再继续，用户拒绝时才按降级方案执行。
   - **前后端范围边界、多端排查矩阵与测试账号前置**：① 若工作区同时存在多个客户端宿主仓（如 Android / iOS / Harmony / Flutter），`01-requirement-spec.md` 顶部须列各端影响排查矩阵（显式标“涉及 / 不涉及”），防漏端返工；② 若需求含服务端事件/接口但后端仓无同类基建，Gate 1 显式确认是否纳入后端；③ 涉及真机验收时，Gate 1 一次性问清测试账号与敏感账号保护约束（如设备名额上限），避免 Stage 5 反复中断。
5. **Gate 1 实测前置条件**：用同一次审查确认适用的设备、可安装构建、指定测试环境、测试账号和业务数据，以及各执行范围的工具权限或沙箱。记录每项就绪状态及缺项的提供方、受影响的用例，凭证留在原授权渠道。条件缺失时先推进可验证项，受影响的用例标记待验。真实业务数据的准备和核验走用户授权环境的业务接口。
6. **版本变更**：若新方案替换旧验收条件，Gate 1 确认后在 `meta.json.inputs.approved_spec` 记录当前生效的需求文档、版本和被替换的 AC。后续派发引用该版本及本轮增量，清理前确保该引用指向保留的最终文档。
7. **Gate 2 记录**：`meta.json.verification` 分别记录自动化、真机和真实接口的状态与证据。用户明确接受某个待验范围时，另记其决定和覆盖的用例，保留原实测状态。

## 3. `simple` 轻量快车道（Fast-Track）

当 Stage 1 评定难度为 `simple` 且 Gate 1 同意启用（`workflow.fast_track_for_simple`）时：
1. **按需免咨询**：源码清晰且无架构风险时跳过 Stage 1 外部咨询，直接输出方案与精准文件行号；
2. **Stage 3A+4 合并**：免写独立 `02-tech-design.md`，在 `04-implementation-report.md` 附 5 行简述后直接编码自测；
3. **Stage 3B+5 合并**：筹谋司把已确认的关键失败场景放进工造司现有交接，工造司交付前自测。Stage 4 完成后调用督察司补齐用例、独立实测并产出 `05-qa-acceptance-report.md`。

## 4. 会话粘性、`paused`、`aborted` 与三层清理（SSOT）

1. **状态锁定与续轮路由**：`<run_dir>/meta.json` 的 `current_stage` 非 `completed`/`aborted`/`paused` 时，对话处于**受控交付态**（即使未再提技能名或经过 `/compact`）：
   - 严禁主协调器或筹谋司越过工造司改源码，或跳过督察司验收；
   - Gate 1 通过 -> Stage 3（`spec_only` 清理临时路径后置 `completed`）；改方案 -> Stage 1；改缺陷/追改 -> Stage 4（`--resume`）-> Stage 5（`resume`）-> Stage 6；
   - **`paused` 挂起**：等待外部确认时，记录 `paused_from_stage` 并置 `current_stage = "paused"` 解锁无关对话；用户说恢复时还原 `paused_from_stage`。
2. **三层清理（Gate 4 `git commit` 确认后执行；`aborted` 取消流程在确认丢弃未提交改动后同理执行）**：
   - **Layer 1（隔离工作区）**：移除全部新建 `git worktree`、合入后的临时分支与 `<isolated_root>`；
   - **Layer 2（外部临时路径）**：清理 `meta.json.temp_paths` 登记的 `<run_dir>` **外部**路径（`/tmp/...` 副本/APK、`scratch/` 等）；
   - **Layer 3（过程性文档）**：先把需长期保留的验收结论和证据摘要写入 `meta.json.verification`，再删除 `<run_dir>/` 下 `01-delivery-brief.md`、`02`–`06` 报告、`*-走查记录.md`、`*-问题清单.md` 和统一临时目录 `_tmp/`（含旧 `prompts/`/`logs/`/`screenshots/`）。保留最终业务文档/Demo（`keep_final_business_docs: true`）、终态留存截图目录 `evidence/`（如有）、标记 `completed`/`aborted` 的 `meta.json` 和 `dispatch-history.jsonl`。**严禁将终态报告需长期引用的截图放在 `_tmp/` 内**。
3. **语义停滞熔断**：Stage 1 / 5 / 6 均不设固定轮次上限，但遇**连续两轮零进展同根因**、**修 A 坏 B 双向震荡**、**缺设备/权限物理阻塞**或**需求前提自相矛盾**时，立即熔断升级用户。
