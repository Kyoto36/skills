# Collaboration, Workspace & Risk Protocol

## 1. 工作区供应与 Git 生命周期协议（Owner：需求官，支持多仓库组合目录）

1. **扫描识别仓库拓扑（单仓 / 多仓）**：
   - 默认直接使用 **需求官当前所在的项目目录**（该目录既可能是单个 Git 仓库，也可能是包含多个子 Git 仓库的组合工作区，例如 Flutter + Android + iOS + 鸿蒙 + 后端）。
   - 需求官先扫描目录下所有 Git 仓库（跳过 `node_modules`、`build`、`.dart_tool` 等构建/依赖目录），逐个检查分支与 `git status`。
2. **脏改动上报与多仓隔离确认（严禁擅自只隔离单个仓库）**：
   - 若发现任意仓库**已有未提交的脏改动**，必须**先上报用户决定**是否新建隔离区。
   - 无论因“用户明确要求”还是“脏改动上报后用户决定新建隔离区”，**绝不自行只挑某一个仓库建隔离区**：需求官必须列出扫描到的所有仓库（当前分支、是否干净、初步关联性），**让用户确认本次隔离区需要纳入哪些仓库**。
3. **保持相对路径结构建隔离区**：
   - 根据用户确认的仓库列表，在独立隔离根目录 `<isolated_root>` 下按原相对路径逐仓创建 `git worktree`（例如 `<isolated_root>/app-flutter`、`<isolated_root>/backend-api`），确保多仓之间的相对路径引用保持兼容；未纳入隔离的同级仓库保持只读、不得修改。
4. **严禁中途自动提交**：开发（Stage 4）、测试验收（Stage 5）、需求验收（Stage 6）全过程保持所有相关仓库未提交状态，方便用户核查完整 diff。
5. **终验后按仓提交与三层完整清理**：仅在 **Gate 4 用户终验确认无误** 后，按用户确认对改动仓库逐仓执行 `git commit`（若使用了隔离区则合入目标分支），并执行三层清理：
   - 清理全部新建 `git worktree`、临时分支与 `<isolated_root>`；
   - 清理 `meta.json.temp_paths` 登记的全部外部临时目录/文件（`/tmp/...`、`scratch/`、临时构建副本/APK/截图/prompt）；
   - 清理过程性文档（`01-delivery-brief.md`、`02`–`06` 及临时子目录），保留最终业务需求文档/Demo（如配置保留）与标记为 `completed` 的 `meta.json`。

## 2. 动态多源输入与设备申请协议

1. **不限制需求输入源**：支持文本、本地文件、飞书文档/多维表格、网页、Figma 等；缺权限、缺登录态或信息不全时，由需求官主动向用户申请。
2. **Figma 规则**：优先使用环境变量 `FIGMA_TOKEN` 调用 Figma REST API 获取节点尺寸、布局、间距、颜色、描边与资源元数据（**严禁打印、复制或持久化 `FIGMA_TOKEN`**）；仅在 REST API 无法满足时使用浏览器只读兜底并注明原因。
3. **测试设备/环境申请**：若测试官或需求官按 [verification-matrix.md](./verification-matrix.md) 需要真机/模拟器或测试账号而当前环境不具备，立即向用户申请连接或授权。

## 3. Stage 1 跨角色问答、外挂文档技能、`/grill-me` 与动态调参

1. **外挂 `doc_output_skill` 优先与基于 Demo 的人话分层输出**：若 `roles.requirement_officer.doc_output_skill` 已配置（且场景非 `bugfix`/`tech_refactor`），需求官先读取该 `SKILL.md` 及其 `examples/` 示例；涉及界面/交互变化时**先定稿交互 Demo，再直接基于 Demo 生成面向产品/业务方的纯人话文档**（严格禁止色值、HTTP 状态码、算法/接口术语与工程态真值表），同时把工作区、多仓隔离、动态调参、走查记录与前置风险写入 `01-delivery-brief.md`（或 `*-走查记录.md`）与 `meta.json`；若开发/真机阶段规则有微调，闭环前先更新 Demo 再重新定稿业务文档。
2. **按需跨角色问答（禁止走形式必问）**：需求官仅在确实存在架构不确定性、跨仓耦合风险或复杂边界歧义时，才并发或串行咨询技术官与测试官（简单明了的需求直接跳过 Stage 1 外部咨询）；发生咨询时负责语义停滞熔断。
3. **`/grill-me` 可跳过与 `Qn` 联动**：需求已足够清晰时直接跳过；存在业务歧义或待确认项 `Qn` 时，由需求官决定通过 `/grill-me` 逐题拍板（一次一问 + 推荐选项），或保留 `Qn` 交由 Gate 1 / 产品同学确认。
4. **动态调参**：需求官在 Stage 1 末尾依据任务难度（`simple` / `standard` / `complex`）与 `config/roles.json` 中技术官/测试官的 `parameter_catalog`，选定具体模型与 CLI 参数并写入 `01-delivery-brief.md`（或 `01-requirement-spec.md`）与 `meta.json`（详见 [role-dispatch.md](./role-dispatch.md)）。

## 4. 风险前置暴露与执行期上报协议

- **前置暴露**：技术官在 Stage 1 尽可能把架构、迁移、兼容性等重大风险前置写入 `01-requirement-spec.md`，在 Gate 1 随需求一并由用户确认。
- **直接执行与上报链**：`02-tech-design.md` 出具后直接进入编码实现；若设计或编码阶段发现 Stage 1 未预见的重大新风险，技术官立即暂停受影响改动，经 **`技术官 -> 需求官 -> 用户`** 上报决策。

## 5. 角色间标准交接载荷与精简/增量原则 (Handoff Contract)

为避免每次启动 CLI 官员重复扫描全仓与重读大量无关文件导致耗时激增，交接遵循：
1. **首轮 / 新会话精简载荷（复用 Stage 1 定位结果）**：直接传入 Stage 1 已查明的目标文件路径与关键行号、必读规范子集与禁止扫描的无关同级仓库，避免下游 CLI 重复全仓搜索；多仓库独立改动优先按仓拆分并按 `<repo>` 分键保存 `session_id` / `thread_id`。
2. **续跑（`--resume` / `resume`）增量载荷**：同阶段或同仓返工时复用 `meta.json.cli_sessions` 中的 `session_id` / `thread_id`，prompt **仅传本轮新增 diff、具体缺陷 ID 或待重测用例 ID**，禁止要求官员重读历史全套文档。
3. **临时路径强制登记**：任何角色或主协调器在任务过程中于目标仓库外创建的临时文件/目录（`/tmp/...` 构建副本、APK、日志、`<artifact_dir>/scratch/` prompt 文件、过程截图等），必须在交付报告或返回结果中显式列出，由主协调器/需求官写入 `meta.json.temp_paths` 供 Stage 7 闭环清理。
4. **续轮反越权铁律**：只要当前会话存在未闭环（`current_stage` 非 `completed`/`aborted`）的 `meta.json`，用户后续发来的任何审批、纠偏、追改或补充测试消息，**严禁主协调器或需求官跳过状态机直接改业务代码**，必须按当前阶段路由给对应官员执行并走完验收。

```markdown
- Run ID / Artifacts 目录: <artifact_dir>/requirement-delivery/<YYYYMMDD>-<feature-slug>/
- 指定工作区路径与模式: <workspace_path> (default | isolated)
- 当前 Stage / 调度方式: <Stage X> (<new_session | resume: session_or_thread_id>)
- 本次调度参数: <selected model / effort / permission / flags>
- 精确目标范围: <仅限修改/核查的仓库与关键文件路径，禁止全仓盲扫>
- 关联上游产物（绝对路径）: <首轮列出必读路径；续跑仅列本轮增量文件>
- 本次目标与约束: <明确动作、构建/测试命令放行范围、禁止自动 commit、DoD>
- 返工 / 升级上下文（如有）: <上轮 FAIL 原因或僵局说明>
```
