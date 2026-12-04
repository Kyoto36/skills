# Role Dispatch, Parameter Selection & Officer Handoff

本文件为 **绑定调度、阶段×难度动态调参、CLI 铁律、会话复用与 Handoff 最小上下文** 的唯一权威（SSOT）。Schema 样例见 [roles.example.json](../config/roles.example.json)。

## 1. 绑定模式速查

| `binding_type` | 调度与会话复用 |
| :--- | :--- |
| **`custom_agent`** | `invoke_subagent`（`TypeName = agent_name`, `Model = 选定模型`），同流程用 `send_message` 复用 `conversationId` |
| **`cli_tool`** (`claude`/`codex`/`gemini`/`custom`) | 在**筹谋司指定工作区**用 `run_command` 调用，通过 `--add-dir` 或绝对路径授权 Artifacts 目录；结束后核验产物落盘 |
| **`prompt_role`** | 首次读 `prompt_file` 作 `SystemPrompt` 调用 `define_subagent`，再 `invoke_subagent` / `send_message` 复用 |

## 2. 按阶段 × 难度动态调参（`auto_by_requirement_officer`）

Stage 1 末尾筹谋司依难度与 `config/roles.json` `parameter_catalog` 选参并写入 `01-delivery-brief.md`（或 `01-requirement-spec.md`）和 `meta.json`（向用户说明别名或本机默认模型来源）：

| 难度 | Stage 1 咨询 / 3B 用例 / 小修 | Stage 3A+4 核心编码（工造司） | Stage 5 验收（督察司） |
| :--- | :--- | :--- | :--- |
| **`simple`** | Claude `sonnet` (`low`/`medium`); Codex `low` | `sonnet` + `medium` | Codex `low`/`medium` |
| **`standard`** | Claude `sonnet` (`medium`); Codex `medium` | `sonnet` + `medium`/`high`（按仓拆分） | Codex `medium` |
| **`complex`** | Claude `sonnet` (`high`); Codex `medium` | `opus`/`fable` + `high`（无写冲突时**按仓并行**） | Codex `high`（疑难跨端排查） |

- **Claude (`claude -p`)**：`dispatch_officer.py` 默认开启轻量高缓存模式（`--disable-slash-commands --no-chrome --exclude-dynamic-system-prompt-sections --autocompact auto`），默认采用 `--permission-mode bypassPermissions` **搭配 `--disallowedTools` 底层硬封死危险 Git 写操作**（`git commit/push/stash/reset/checkout --/restore/clean -f`），从而 100% 放行 `| rg`、`| tail` 与 `> _tmp/*.log` 复合管道命令、杜绝 `acceptEdits` 复合命令审批死墙（Stage 1 一次性咨询仍可统一传 `--ephemeral`，启动器对 Codex 传 `--ephemeral`、对 Claude 自动忽略 `--no-session-persistence` 以规避 `stream-json` 挂起 Bug；如需用 `--allowedTools` 限定范围，通配符须用空格如 `Bash(git log *)`）。
- **Codex (`codex exec`)**：`models` 为 `["default"]` 时**省略 `-m`**（沿用 `~/.codex/config.toml`）；必显式传 `-c model_reasoning_effort=<low|medium|high|xhigh>`、多仓加 `--skip-git-repo-check`、流式加 `--json`；配了 `default_profile` 时 `-p <profile>` 加载 `$CODEX_HOME/<profile>.config.toml`（Profile v2，勿误因 `config.toml` 无 `[profiles.*]` 就丢弃 `-p`）；未全局启用代理时加 `-c features.respect_system_proxy=true`。
  - **真机与移动/跨端工具链沙箱**：只需返回文字的静态审查可用 `read-only`，需落地用例、报告或运行无外部缓存的脚本单测用 `workspace-write`。若 `flutter`/`./gradlew`/`xcodebuild`/`hvigor` 需要写范围外缓存，或者 `adb`/`hdc`/`xcrun` 等真机、模拟器、本地端口操作需要 `danger-full-access`，在 Gate 1 按 `scope` 明确授权并记入 `meta.json.dispatch_decisions.qa_officer.selected_params.sandbox_by_scope`。主协调器在首轮及每次续跑传同一 `--scope` 和已批准的 `--sandbox`；同一授权无需反复确认。Stage 5 结束后主协调器核对 `git status` 与 `git diff --stat`。
  - **省略 `--sandbox` 的续跑行为**：调度器根据同一会审、同一线程和执行范围的记录恢复 `read-only` 或 `workspace-write`。线程已登记但执行范围不匹配，或沙箱记录为 `danger-full-access` 时，主协调器须显式传入目标范围已批准的 `--sandbox` 才能派发。旧线程未登记时沿用原有 `workspace-write` 默认值。
  - **`codex exec resume` 禁传 `-C`/`--add-dir`/`-s`/`--approve-for-me`/`-p`**，须写作：`cd <workspace_dir> && codex exec resume <thread_id> --skip-git-repo-check --json -c model_reasoning_effort=<effort> -c 'sandbox_mode="<sandbox>"' "<prompt>"`。

## 3. 分阶段会话复用与最小上下文 Handoff

按 `<scope>`（如 `android`/`ios`/`default`）存入 `meta.json.cli_sessions`，多仓并行互不覆盖：

| 阶段 | 各司 | 会话策略与重置边界 |
| :--- | :--- | :--- |
| **Stage 1** | 按需咨询 | 独立短会话，用完即弃 |
| **Stage 3A+4+同端返工** | 工造司 (`claude`) | 按 `<repo>` 存 `session_id` 用 `--resume`（**最多连续复用 3 轮**；`recommend_fresh_session: true` 或换大仓时带 ≤10 行摘要开新会话） |
| **Stage 3B+5 回归** | 督察司 (`codex`) | 按 `<scope>` 存 `thread_id` 用 `resume`（**3 轮黄金窗口**：第 4 轮返工或 `cache_read >= 4M` 时带 ≤10 行剩余缺陷摘要开干净新会话，防长历史幻觉与复利计费） |

- **大仓子目录分片、按端报告隔离与跨仓 DAG 铁律**：① **切断 $O(N^2)$ 雪球**：单仓库涉及 **> 3 个独立缺陷或 ≥ 3 个无冲突子目录**时，拆成 2–4 路并发派发（单路 ≤ 50 轮）；② **多端报告按 `<scope>` 隔离**：多端并行开发时工造司分写 `<run_dir>/04-impl-<scope>.md`，督察司仅读本端 `04-impl-<scope>.md` 与 `03` 本端章节（杜绝每端重读 40KB 四端合集）；③ 子仓只读依赖在 `meta.json.workspace.repos[].readonly_deps` 声明，`dispatch_officer.py` 自动展开 `--add-dir`；④ 跨仓返工时共享库改对外接口签名须先落盘，再派发下游宿主仓。
- **最小上下文铁律**：① **严禁外部 CLI 各司读 `SKILL.md`、`workflow-state-machine.md`、`role-dispatch.md`、`scenario-profiles.md` 或无关模板**；② 首轮仅传 1 页角色卡（`roles/tech-officer.md` 或 `qa-officer.md`）+ `01-delivery-brief.md` + 已查明文件路径与行号 + 禁扫无关仓 + 督察司所需那 1 行 [verification-matrix.md](./verification-matrix.md)（若 `roles.qa_officer.device_qa_skill` 已配置且涉及真机验收，一并传入其路径，且 `dispatch_officer.py` 会自动将其目录加入 `--add-dir`）；③ 续跑仅传增量 diff / 缺陷 ID / 用例 ID，**零文件重读**；④ 仓外临时文件必须报告以便登记 `meta.json.temp_paths`。
- **高风险断言交接**：Stage 3B 先写 `03-test-cases.md` 的断言小节并发送 `[MILESTONE] Stage 3B: 高风险断言已就绪`，随后继续写完整用例。主协调器在现有会话转交断言，或在 Stage 4 提示工造司交付前只读上述小节。若实现早于断言就绪，Gate 2 前在同一工造司会话补跑。快车道直接从已确认口径摘取关键断言，沿用现有交接。

```markdown
- Run/Artifacts: <artifact_dir>/requirement-delivery/<YYYYMMDD>-<feature-slug>/
- Workspace: <path> (default|isolated; 禁扫无关仓: <list>)
- Stage/Session: <Stage X> (<new|resume: id>) | Params: <model/effort/flags>
- Target Files & Lines: <Stage 1 已定位路径与行号>
- Read List: <首轮仅传角色卡+01简报+目标模板；续跑仅传增量diff/ID>
- Verification: <适用的 Gate 1 前置条件与待验项；工造司交付前自测的高风险断言或其小节位置>
- Guardrails: <允许的构建/测试命令、禁 commit、登记 temp_paths、DoD>
```

## 4. 零 Token 事件驱动节点上报与结论直读（免心跳轮询、杜绝静默黑洞）

**严禁手拼裸 `claude -p` 或 `codex exec` 命令**（裸 `claude -p` 默认全缓冲 0 字节直到退出，且绕过 3 轮/4M 熔断）；**严禁用 `schedule` 定时心跳轮询烧 Token**。统一采用 **`dispatch_officer.py` + 单实例 `watch_milestone.py --run-dir` 进程退出事件唤醒架构**：
- **为什么必须配对单实例 `watch_milestone.py --run-dir`？**
  宿主（如 Antigravity）中，未结束的后台进程向 stdout 打字只会写入后台 `task.log`，**不会唤醒主控向用户发消息**；只有**某个后台进程退出（exit）**才会触发宿主的 Reactive Wakeup 零成本唤醒主控！
- **零 Token 阻塞 + 自动阶段节点兜底（哪怕模型忘记写 `[MILESTONE]` 也必报！）**：
  1. 派发 1～N 路后台 `dispatch_officer.py`（`WaitMsBeforeAsync=500`）的**同一轮并行工具调用中**，固定附带启动 **1 个**统一监听器：`python3 <skill_dir>/scripts/watch_milestone.py --run-dir "<run_dir>"`（`WaitMsBeforeAsync=500`，游标自动持久化在 `_tmp/watch-cursor.json`，无需手传 `--offset` 或 `--pid`，多路并发也只需挂 **1 个** watcher）。
  2. `watch_milestone.py` 在操作系统层休眠（**等待期间消耗 0 LLM Token**），同时监听全部在跑官署的 `.jsonl`：一旦任一官署输出显式 `[MILESTONE]`，**或**自动跨入确定性阶段节点（首次改码 `[AUTO-NODE] 开始修改代码` / 首次构建或单测 `[AUTO-NODE] 进入编译/测试验证`），**或**遇到 `503/Reconnecting` 重试告警，合并 1.8 秒并发窗口后**立即退出（`rc=0`）**并返回 `triggers` + 全员实时快照（`step_count`、`elapsed_seconds`、`idle_seconds`、`last_action`）！
  3. 宿主因 watcher 进程退出被**即时唤醒**：主控向用户输出 1–2 句可见节点简报并更新 `update_focus`；若返回 `running_count > 0`，立即续挂下一棒 `python3 <skill_dir>/scripts/watch_milestone.py --run-dir "<run_dir>"`（若所有官署已结束，watcher 会自动返回 `all_finished` 退出，绝不残留）。只有当整整 300 秒没有任何新阶段节点推进时，才会触发一次 `stall_check` 兜底检查是否单测假死（`idle_seconds >= 240`）。
- **结论直读**：`dispatch_officer.py` 结束自动将末条回复落盘至 `<run_dir>/_tmp/<tag>.last.md` 并在 `finished` 返回 `last_message_preview`、`usage`、`turn_index` 与 `recommend_fresh_session`；**主控直接读 `last_message_preview` 或 `<tag>.last.md`，严禁手写脚本解析 `.jsonl`**。

```bash
# 1. 启动 1~N 路外部官署（WaitMsBeforeAsync=500）
python3 <skill_dir>/scripts/dispatch_officer.py --role tech_officer|qa_officer --tag <tag> --scope <scope> --workspace "<ws>" --run-dir "<run_dir>" --prompt-file "<run_dir>/_tmp/p.txt" --effort low|medium|high [--sandbox read-only|workspace-write|danger-full-access] [--resume <id>] [--reason-code <缺陷ID>]

# 2. 同轮并行挂载 1 个零 Token 事件驱动节点监听器（触发节点自动退出唤醒主控；running_count>0 时原样续挂）
python3 <skill_dir>/scripts/watch_milestone.py --run-dir "<run_dir>"
```
- 并发派发使用不同的 `--tag`，同一端续跑沿用 `--scope`。调度器在 `<run_dir>/dispatch-history.jsonl` 留下启动和结束事件，按派发 ID 配对，记录执行范围、时间、耗时、退出码、会话、执行参数和可选原因代码。返工用脱敏的缺陷 ID 或简短代码，例如 `QA-02`，记录预期外部阻塞时同样可用简短代码。轮次和耗时以该记录为准。完整 prompt 和 CLI 日志仍按 `_tmp/` 生命周期清理。
