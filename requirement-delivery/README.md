# 三司会审 (`requirement-delivery`)

三角色协同研发交付 Skill（**筹谋司 × 工造司 × 督察司**）：支持任意需求来源（文字、文档、飞书、Figma 等）、工作区安全管控与按需隔离、筹谋司按难度动态调配模型与 CLI 参数、官方真机/自动化双验收，以及终验确认后提交并清理隔离区。

> **触发方式**：仅支持显式手动触发（不会在日常编码、提需求或看文档时自动激活）；需要走该流程时，直接在对话中说 **「三司会审，帮我做 xxx」**（或「三官会审」/`requirement-delivery`）即可启动。

## 流程总览

```mermaid
flowchart TD
    S0["Stage 0: 预检、输入获取与单仓/多仓扫描"] --> DIRTY{"有脏改动或用户要求隔离?"}
    DIRTY -->|是| ISO["上报用户决定并确认隔离区纳入哪些仓库"]
    DIRTY -->|否| S1["Stage 1: 筹谋司分析源码与业务"]
    ISO --> S1
    S1 -->|按需并发或串行| TECH_Q["咨询 工造司 (含提前识别风险)"]
    S1 -->|按需并发或串行| QA_Q["咨询 督察司 (边界与可测性)"]
    S1 -.->|仅业务不清时| GRILL["/grill-me 追问用户"]
    TECH_Q --> S1
    QA_Q --> S1
    GRILL -.-> S1
    S1 --> PARAM["筹谋司评定难度并选择工造司/督察司模型与参数"]
    PARAM --> S2{"Stage 2 (Gate 1): 用户审查需求方案"}
    S2 -->|不满意返工| S1
    S2 -->|审查通过| S3A["Stage 3A: 工造司出技术文档并直接实现 (不commit)"]
    S2 -->|审查通过| S3B["Stage 3B: 督察司编写官方真机/自动化用例"]
    S3A -.->|执行期发现新风险| RISK["工造司 -> 筹谋司 -> 上报用户决策"]
    RISK -.->|用户确认后| S3A
    S3A --> S4["Stage 4: 工造司完成开发与自测"]
    S4 --> S5{"Stage 5 (Gate 2): 督察司官方真机/自动化验收"}
    S3B --> S5
    S5 -->|未通过: 返工修复| S4
    S5 -->|陷入僵局/缺设备| ESC["升级用户裁决"]
    S5 -->|通过| S6{"Stage 6 (Gate 3): 筹谋司功能与视觉验收"}
    S6 -->|未通过: 返工修复| S4
    S6 -->|陷入僵局/阻断| ESC
    S6 -->|通过| S7{"Stage 7 (Gate 4): 用户终验确认"}
    S7 -->|确认无误| COMMIT["执行 git commit 并清理新建隔离区"]
```

## 目录结构

```text
requirement-delivery/
├── SKILL.md                          # 主编排精简路由入口（SSOT 索引 + 会话锁定 + 最小上下文铁律）
├── README.md                         # 说明文档与架构总览
├── config/
│   └── roles.example.json            # 三角色绑定与工作流策略模板 (schema 0.3.0)
├── roles/
│   ├── requirement-officer.md        # 筹谋司契约（Stage 1/6 外挂文档、基于 Demo 人话定稿、双层工程保真）
│   ├── tech-officer.md               # 工造司契约（独立 1 页 CLI 卡片：工作区红线、直接执行、禁自动 commit）
│   └── qa-officer.md                 # 督察司契约（独立 1 页 CLI 卡片：官方真机/自动化测试、目标驱动熔断）
├── references/
│   ├── scenario-profiles.md          # 5 大场景路由、paused 挂起态与分 Phase 交付
│   ├── role-dispatch.md              # 三种绑定、按难度动态调参、CLI 会话复用、最小 Handoff 与监控 (SSOT)
│   ├── verification-matrix.md        # 各端官方真机与自动化验收矩阵
│   ├── workflow-state-machine.md     # 7 阶段状态机、工作区多仓隔离、风险上报与三层清理 (SSOT)
│   └── artifact-layout.md            # Conversation Artifacts 目录、生命周期与 meta.json Schema
├── resources/
│   └── templates/                    # 精简高信噪比的标准产物模板
│       ├── 01-requirement-spec.md    # 默认需求方案模板
│       ├── 01-delivery-brief.md      # 外挂 doc_output_skill 时的研发调度简报模板
│       ├── 02-tech-design.md
│       ├── 03-test-cases.md
│       ├── 04-implementation-report.md
│       ├── 05-qa-acceptance-report.md
│       └── 06-requirement-acceptance.md
└── scripts/
    ├── dispatch_officer.py           # CLI 各司统一启动器（参数构造/_tmp 收口/PID 与 session 提取）
    ├── install.py                    # 交互式 / CLI 安装脚本（三角色多模式与参数目录）
    ├── install.sh                    # Shell 入口包装
    └── watch_milestone.py            # 流式日志节点监听与 10 分钟静音超时兜底脚本
```

## 安装与角色指定

安装时每位角色均可独立选择 `custom_agent`、`cli_tool`（`claude` / `codex` / `gemini` / `custom`）或 `prompt_role`，并保留模型与参数目录供筹谋司在运行时按需求难度自动选型：

```bash
# 交互式安装（推荐）
./scripts/install.sh

# 混合模式预览示例（含给筹谋司外挂文档 Skill、给督察司外挂真机验收 Skill）
./scripts/install.sh --dry-run --non-interactive \
  --req-type custom_agent --req-agent my-pm-agent \
  --req-doc-skill /path/to/your-doc-output-skill/SKILL.md \
  --tech-type cli_tool --tech-cli claude \
  --qa-type cli_tool --qa-cli codex \
  --qa-device-skill /path/to/your-device-qa-skill/SKILL.md
```

## 已完成架构设计 (`v0.3.0`)

- [x] **角色绑定与参数目录**：支持 `custom_agent` / `cli_tool` / `prompt_role`，并内置 `claude` / `codex` 真实非交互参数集；筹谋司支持可选外挂 `doc_output_skill`（与 `01-delivery-brief.md` 分层解耦）。
- [x] **动态按难度调参**：默认由筹谋司在 Stage 1 根据需求复杂度与目标司参数目录决定当次模型与参数。
- [x] **工作区与 Git 生命周期**：支持单仓与多仓库组合目录；默认复用筹谋司目录；有脏改动先上报用户，新建隔离区前先让用户确认纳入哪些仓库；全程不自动 commit；终验确认后逐仓 commit 并清理全部新建隔离区。
- [x] **收敛式咨询与防死循环**：Stage 1 问答与 Stage 5/6 返工均不设固定上限，基于语义停滞检测熔断升级。
- [x] **开放输入与 `/grill-me` 可跳过**：缺少权限或资料时主动向用户申请；Figma 优先 `FIGMA_TOKEN` REST API。
- [x] **技术方案直接执行 + 执行期风险上报**：`02-tech-design.md` 不设前置审批；新发现风险经 `工造司 -> 筹谋司 -> 用户` 上报。
- [x] **官方真机与自动化双验收**：内置 Web 浏览器、Android UI 自动化、iOS XCTest/XCUITest、鸿蒙/Flutter 测试套件验收规范。
- [x] **产物隔离存放与模板精简**：统一输出至 Conversation Artifacts 目录，完成 `01`–`06` 模板精简。
- [x] **CLI 流式进度与节点+超时兜底**：调度 `claude`/`codex` 时开启流式输出，要求各司按关键节点输出 `[MILESTONE]`，并通过 `scripts/watch_milestone.py` 实现节点触发播报 + 10 分钟（`600s`）无响应超时兜底。
- [x] **分阶段会话复用与提速优化**：Stage 3–5 支持 `claude --resume` / `codex exec resume` 增量续跑、阶段×难度精细调参、构建权限前置放行及 Codex 代理零重连兜底。
- [x] **会话粘性与闭环三层清理**：进行中的交付流程自动锁定三司协同（不跳过各司直接改代码）；终验 `git commit` 后自动清理隔离工作区、`temp_paths` 临时文件及过程性文档，保留最终业务文档与 `completed` 状态哨兵（异常中止 `aborted` 同理清理）。
- [x] **闭环加固与 `simple` 快车道**：支持 `simple` 需求快车道（跳过不必要咨询、合入简化设计、合并 QA 编写与实测）、多仓库分键 `cli_sessions`、轻量 CLI Profile 加速、`codex exec resume` 参数兼容与 `watch_milestone.py --pid` 崩溃秒级感知。
- [x] **五场景路由、`paused` 挂起态与分 Phase 交付**：按 `feature` / `bugfix` / `tech_refactor` / `cross_platform_sync` / `spec_only` 自动裁剪外挂业务文档与步骤；支持等待外部评审时挂起恢复及超大跨仓需求分 Phase 闭环。
- [x] **基于 Demo 的人话定稿文档规范**：涉及界面/交互变化时先定稿 Demo，再直接基于 Demo 生成无色值、无 HTTP 状态码、无算法/接口术语的人话业务定稿文档；开发期规则微调须先同步 Demo 再重新定稿业务文档。
- [x] **SSOT 去重与外部各司最小上下文**：各规则保持单一事实来源（SSOT），主协调器按 Stage 懒加载参考文档，外部 CLI 各司（`claude` / `codex`）仅加载各自 1 页角色卡与精准上下文，大幅降低冷启动与续跑 Token 消耗并消除规则漂移。
