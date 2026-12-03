# Role Dispatch, Parameter Selection & Officer Handoff

本文件为 **绑定调度、阶段×难度动态调参、CLI 铁律、会话复用与 Handoff 最小上下文** 的唯一权威（SSOT）。Schema 样例见 [roles.example.json](../config/roles.example.json)。

## 1. 绑定模式速查

| `binding_type` | 调度与会话复用 |
| :--- | :--- |
| **`custom_agent`** | `invoke_subagent`（`TypeName = agent_name`, `Model = 选定模型`），同流程用 `send_message` 复用 `conversationId` |
| **`cli_tool`** (`claude`/`codex`/`gemini`/`custom`) | 在**需求官指定工作区**用 `run_command` 调用，通过 `--add-dir` 或绝对路径授权 Artifacts 目录；结束后核验产物落盘 |
| **`prompt_role`** | 首次读 `prompt_file` 作 `SystemPrompt` 调用 `define_subagent`，再 `invoke_subagent` / `send_message` 复用 |

## 2. 按阶段 × 难度动态调参（`auto_by_requirement_officer`）

Stage 1 末尾需求官依难度与 `config/roles.json` `parameter_catalog` 选参并写入 `01-delivery-brief.md`（或 `01-requirement-spec.md`）和 `meta.json`（向用户说明别名或本机默认模型来源）：

| 难度 | Stage 1 咨询 / 3B 用例 / 小修 | Stage 3A+4 核心编码（技术官） | Stage 5 验收（测试官） |
| :--- | :--- | :--- | :--- |
| **`simple`** | Claude `sonnet` (`low`/`medium`); Codex `low` | `sonnet` + `medium` | Codex `low`/`medium` |
| **`standard`** | Claude `sonnet` (`medium`); Codex `medium` | `sonnet` + `medium`/`high`（按仓拆分） | Codex `medium` |
| **`complex`** | Claude `sonnet` (`high`); Codex `medium` | `opus`/`fable` + `high`（无写冲突时**按仓并行**） | Codex `high`（疑难跨端排查） |

- **Claude (`claude -p`)**：Stage 4 **禁在拦截构建/测试的权限下盲改**，须用 `--allowedTools` 放行构建/单测/只读 git（遇真机 `bugfix` 或 Stage 5 打回真机联调时一并放行 `adb`/`hdc`/`xcrun`/`xcodebuild`/`flutter`）或在隔离区用 `--permission-mode auto`/`bypassPermissions`（prompt 重申禁 `commit`/`push`）；附 `--verbose --output-format stream-json`，**`--add-dir` 后必加 `--`** 再传 prompt。
- **Codex (`codex exec`)**：`models` 为 `["default"]` 时**省略 `-m`**（沿用 `~/.codex/config.toml`）；必显式传 `-c model_reasoning_effort=<low|medium|high|xhigh>`、多仓加 `--skip-git-repo-check`、流式加 `--json`；配了 `default_profile` 时 `-p <profile>` 加载 `$CODEX_HOME/<profile>.config.toml`（Profile v2，勿误因 `config.toml` 无 `[profiles.*]` 就丢弃 `-p`）；未全局启用代理时加 `-c features.respect_system_proxy=true`。
  - **真机与移动/跨端工具链沙箱分级（决策前移 Stage 3B + 续跑保权）**：纯静态审查或无外部缓存的纯脚本单测保持 `workspace-write`；凡需运行移动/跨端工具链（`flutter`/`./gradlew`/`xcodebuild`/`hvigor`，需写 SDK/Gradle/DerivedData 缓存或起本地测试端口）或连接真机/模拟器/本地服务端口（`adb`/`hdc`/`xcrun`/Web），经 Gate 1 透明确认后，**从 Stage 3B 首轮起即用 `-s danger-full-access`，且每次 `resume` 必须同步传 `-c sandbox_mode="danger-full-access"`**（由 `dispatch_officer.py --sandbox danger-full-access --resume <id>` 自动透传，避免 `resume` 默默回落为 `read-only` 导致被迫重开）。Stage 5 结束后主协调器核对 `git status`/`git diff --stat` 确保零误改源码。
  - **`codex exec resume` 禁传 `-C`/`--add-dir`/`-s`/`--approve-for-me`/`-p`**，须写作：`cd <workspace_dir> && codex exec resume <thread_id> --skip-git-repo-check --json -c model_reasoning_effort=<effort> -c 'sandbox_mode="<sandbox>"' "<prompt>"`。

## 3. 分阶段会话复用与最小上下文 Handoff

按 `<scope>`（如 `android`/`ios`/`default`）存入 `meta.json.cli_sessions`，多仓并行互不覆盖：

| 阶段 | 官员 | 会话策略与重置边界 |
| :--- | :--- | :--- |
| **Stage 1** | 按需咨询 | 独立短会话，用完即弃 |
| **Stage 3A+4+同端返工** | 技术官 (`claude`) | 按 `<repo>` 存 `session_id` 用 `--resume`；换独立大仓或上下文膨胀时重置 |
| **Stage 3B+5 回归** | 测试官 (`codex`) | 按 `<scope>` 存 `thread_id` 用 `resume`；大重构终验或有漏检倾向时重置 |

- **最小上下文铁律**：① **严禁外部 CLI 官员读 `SKILL.md`、`workflow-state-machine.md`、`role-dispatch.md`、`scenario-profiles.md` 或无关模板**；② 首轮仅传 1 页角色卡（`roles/tech-officer.md` 或 `qa-officer.md`）+ `01-delivery-brief.md` + 已查明文件路径与行号 + 禁扫无关仓 + 测试官所需那 1 行 [verification-matrix.md](./verification-matrix.md)；③ 续跑仅传增量 diff / 缺陷 ID / 用例 ID，**零文件重读**；④ 仓外临时文件必须报告以便登记 `meta.json.temp_paths`。

```markdown
- Run/Artifacts: <artifact_dir>/requirement-delivery/<YYYYMMDD>-<feature-slug>/
- Workspace: <path> (default|isolated; 禁扫无关仓: <list>)
- Stage/Session: <Stage X> (<new|resume: id>) | Params: <model/effort/flags>
- Target Files & Lines: <Stage 1 已定位路径与行号>
- Read List: <首轮仅传角色卡+01简报+目标模板；续跑仅传增量diff/ID>
- Guardrails: <允许的构建/测试命令、禁 commit、登记 temp_paths、DoD>
```

## 4. `[MILESTONE]`、统一调度脚本与超时监控

prompt 要求 CLI 仅在关键节点单行输出 `[MILESTONE] <阶段>: <一句话进展>`。推荐用 [dispatch_officer.py](../scripts/dispatch_officer.py) 后台启动外部 CLI（自动按 `config/roles.json` 拼合法参数、统一写入 `<run_dir>/_tmp/`、首行即时输出 `started` 含 `pid` 与 `log_path`，结束输出 `session_id`/`thread_id`），并用 [watch_milestone.py](../scripts/watch_milestone.py) 监听：
```bash
python3 <skill_dir>/scripts/dispatch_officer.py --role tech_officer|qa_officer --tag <tag> --workspace "<ws>" --run-dir "<run_dir>" --prompt-file "<run_dir>/_tmp/p.txt" --effort low|medium|high [--permission-mode acceptEdits --allowed-tools "..."] [--sandbox workspace-write|danger-full-access] [--resume <id>]
python3 <skill_dir>/scripts/watch_milestone.py --log "<run_dir>/_tmp/<tag>.jsonl" --offset <offset> --pid <cli_pid> --timeout 600
```
- `completed`/主任务完：必要时 `manage_task(kill)` 停 watcher 并验收；`process_exited`：CLI 提前退出，立刻读日志尾部排障；`milestone`：播报 1–2 行并用 `next_offset` 续挂 watcher；`timeout`：结合 `recent_activity`、日志尾部与 `git status --short` 播报卡点决定排障或续挂。
