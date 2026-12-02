# Role Dispatch & Dynamic Parameter Selection

`requirement-delivery` 在安装时允许用户为 **需求官**（`requirement_officer`）、**技术官**（`tech_officer`）、**测试官**（`qa_officer`）独立选择绑定方式（`binding_type`），并为每位官员提供可调参数清单（`parameter_catalog`）。

## 1. 三种绑定模式

### A. `custom_agent` — 已有 Antigravity 自定义 Agent

```json
{
  "title": "需求官",
  "binding_type": "custom_agent",
  "agent_name": "my-pm-agent",
  "selection_mode": "auto_by_requirement_officer",
  "default_model": "inherit",
  "parameter_catalog": {
    "models": ["flash_lite", "flash", "inherit", "pro"]
  },
  "role_contract": "roles/requirement-officer.md",
  "notes": ""
}
```

- **调度方式**：通过 `invoke_subagent`（`TypeName = agent_name`，`Model = 选定模型`）启动，同一交付流程内通过 `send_message` 复用 `conversationId`。

---

### B. `cli_tool` — 外部 CLI 工具（`claude` / `codex` / `gemini` / `custom`）

**1) `claude`（Claude Code CLI）**

```json
{
  "title": "技术官",
  "binding_type": "cli_tool",
  "cli_preset": "claude",
  "base_command": "claude -p",
  "selection_mode": "auto_by_requirement_officer",
  "parameter_catalog": {
    "models": ["sonnet", "opus", "fable", "haiku"],
    "effort_levels": ["low", "medium", "high", "xhigh", "max"],
    "permission_modes": ["acceptEdits", "auto", "bypassPermissions", "default", "plan"],
    "tunable_flags": {
      "model": "--model {model}",
      "effort": "--effort {effort}",
      "permission_mode": "--permission-mode {permission_mode}",
      "allowed_tools": "--allowedTools {allowed_tools}",
      "add_dir": "--add-dir {artifact_dir}",
      "stream": "--verbose --output-format stream-json",
      "resume": "--resume {session_id}",
      "prompt_separator": "--"
    }
  },
  "role_contract": "roles/tech-officer.md",
  "notes": ""
}
```

**2) `codex`（Codex CLI）**

```json
{
  "title": "测试官",
  "binding_type": "cli_tool",
  "cli_preset": "codex",
  "base_command": "codex exec",
  "selection_mode": "auto_by_requirement_officer",
  "parameter_catalog": {
    "models": ["default"],
    "reasoning_efforts": ["low", "medium", "high", "xhigh"],
    "sandbox_modes": ["workspace-write", "read-only", "danger-full-access"],
    "tunable_flags": {
      "workspace": "-C {workspace_dir}",
      "add_dir": "--add-dir {artifact_dir}",
      "model": "-m {model}",
      "effort": "-c model_reasoning_effort={effort}",
      "sandbox": "-s {sandbox}",
      "approval": "--approve-for-me",
      "profile": "-p {profile}",
      "skip_git_repo_check": "--skip-git-repo-check",
      "respect_system_proxy": "-c features.respect_system_proxy=true",
      "json_stream": "--json",
      "resume_subcommand": "cd {workspace_dir} && codex exec resume {thread_id} --skip-git-repo-check --json"
    }
  },
  "role_contract": "roles/qa-officer.md",
  "notes": ""
}
```

**3) `gemini` / `custom`**

- `gemini`: `base_command = "gemini -p"`，可调 `--model` 与 `--approval-mode`。
- `custom`: 由安装时指定的自定义命令模板与 `parameter_catalog` 驱动。

- **调度方式**：由主协调器根据选定参数拼装命令，在**需求官指定的工作区目录**下通过 `run_command` 调用（并把 Conversation Artifacts 目录通过 `--add-dir` 或提示词绝对路径授权给 CLI 读写）。命令结束后核验目标产物文件是否落盘且结构完整。

---

### C. `prompt_role` — 独立 Prompt 角色定义

```json
{
  "title": "测试官",
  "binding_type": "prompt_role",
  "prompt_file": "roles/qa-officer.md",
  "selection_mode": "auto_by_requirement_officer",
  "default_model": "inherit",
  "parameter_catalog": {
    "models": ["flash_lite", "flash", "inherit", "pro"]
  },
  "notes": ""
}
```

- **调度方式**：读取 `prompt_file` 作为 `SystemPrompt`，首次通过 `define_subagent` 注册角色并按契约配置权限，再调用 `invoke_subagent` 与 `send_message` 复用会话。

---

## 2. 需求官按阶段 × 难度精细调参

当角色配置 `selection_mode = "auto_by_requirement_officer"` 时，**需求官在 Stage 1 末尾**结合当前需求的复杂度、涉及模块数量与风险，按**“阶段 + 难度”**为对应官员选定参数（避免轻量阶段全程高配高推理造成严重耗时，同时防止权限拦截构建引发盲改返工）：

| 需求难度 | Stage 1 咨询 / Stage 3B 用例 / 局部小修 | Stage 3A+4 核心编码（技术官） | Stage 5 验收（测试官） |
| :--- | :--- | :--- | :--- |
| **`simple`** | `sonnet` + `low`/`medium` effort；Codex `low` | `sonnet` + `medium` effort | Codex `low`/`medium` effort |
| **`standard`** | `sonnet` + `medium` effort；Codex `medium` | `sonnet` + `medium`/`high` effort（单仓或按仓拆分子任务） | Codex `medium` effort |
| **`complex`** | `sonnet` + `high` effort；Codex `medium` | `opus`/`fable` + `high` effort（多仓无写冲突时**按仓拆分并行**，避免单次巨型调用） | Codex `high` effort（疑难跨端根因排查） |

- **Claude 非交互构建/测试权限铁律**：Stage 4 编码实现**严禁在会拦截构建/单测命令**（如 `./gradlew`、`xcodebuild`、`flutter`、`npm test`、`pytest`）的权限下盲改。必须使用 `--allowedTools` 显式放行当前仓库的构建、测试及只读 git 命令，或在已隔离工作区使用 `--permission-mode auto` / `bypassPermissions`（同时在 prompt 中重申严禁 `git commit` / `git push`）。
- **Codex 参数、Profile 与 `resume` 兼容性铁律**：
  1. 当 `parameter_catalog.models` 为 `["default"]` 时**省略 `-m`**，直接使用本机 `~/.codex/config.toml` 当前有效模型，避免传不支持的模型名导致 `exit=1` 失败重试；
  2. **每次调用必须显式传入 `-c model_reasoning_effort=<low|medium|high|xhigh>`**，防止继承全局 `ultra` 导致轻量/常规任务耗时翻倍；
  3. 若角色配置了 `default_profile`（如通过轻量 Profile 屏蔽桌面端重型 MCP/插件以缩短冷启动），首次 `codex exec` 自动附加 `-p <default_profile>`；
  4. 若本机 `~/.codex/config.toml` 未开启 `features.respect_system_proxy = true`，附加 `-c features.respect_system_proxy=true`，避免 WebSocket 直连失败重连 5 次；
  5. **`codex exec resume` 参数差异**：`resume` 子命令**不支持** `-C`、`--add-dir`、`-s`、`--approve-for-me` 或 `-p`！续跑时必须切换到工作目录执行：`cd <workspace_dir> && codex exec resume <thread_id> --skip-git-repo-check --json -c model_reasoning_effort=<effort> "<incremental_prompt>"`。
- **透明记录**：需求官必须将最终选定的**难度评级、每位官员的模型/CLI 参数及理由**写入 `01-delivery-brief.md`（或 `01-requirement-spec.md`）与 `meta.json`，并在 Gate 1 一并接受用户审查。
- **模型标识透明原则**：当使用 CLI 别名（如 `claude` 的 `sonnet` / `opus` / `fable` / `haiku`）或沿用本机配置文件默认模型（如 `~/.codex/config.toml`）时，需求官应在 Gate 1 向用户清晰说明该别名/配置对应的来源（或在 `roles.json` 中直接指定完整模型 ID）。

---

## 3. 分阶段 CLI 会话复用（Phased Session Reuse，按仓库/作用域分键）

为兼顾**执行速度（命中 Prompt Cache、免除重复读仓）**与**判断准确度（避免超长上下文污染与偏见）**，采用**分阶段混合复用策略**，并按仓库/作用域（`<scope>`，如 `android`、`ios`、`default`）分别存入 `meta.json.cli_sessions`，确保多仓库并行开发时不会互相覆盖：

| 阶段范围 | 官员 | 会话策略 | 触发重置新会话的边界 |
| :--- | :--- | :--- | :--- |
| **Stage 1（只读咨询）** | 技术官 / 测试官 | **独立短会话**，用完即弃（仅在需求存在架构/边界不确定性时按需发起） | 不把咨询探索噪音带入 Stage 3/4 编码 |
| **Stage 3A + 4 + 同端返工** | 技术官（`claude -p`） | 按 `<repo>` 捕获首轮 `session_id` 存 `cli_sessions.tech_officer[repo]`；同端返工用 `claude -p --resume <session_id> ...` 续跑 | 切换另一独立大仓库、或上下文明显膨胀时重置新会话 |
| **Stage 3B + Stage 5 同轮回归** | 测试官（`codex exec`） | 按 `<scope>` 捕获首轮 `thread_id` 存 `cli_sessions.qa_officer[scope]`；同轮小修后用 `cd <workspace_dir> && codex exec resume <thread_id> --skip-git-repo-check --json ...` 续跑 | 经历大范围重构后的终验、或上下文过长出现漏检倾向时新开干净会话 |

- **续跑 Handoff 铁律**：使用 `--resume` / `resume` 续跑时，prompt **只传增量信息**（本轮修复 diff、具体缺陷 ID 或待重测用例 ID），**禁止**让官员重新通读 `SKILL.md`、模板和无关仓库。

---

## 4. CLI 流式输出、节点播报与超时兜底

为避免外部 CLI（`claude -p` / `codex exec`）静默盲跑或高频固定轮询刷屏，遵循 `workflow.progress_reporting`（`mode: "milestone_with_timeout"`、`milestone_prefix: "[MILESTONE]"`、`silence_timeout_seconds: 600`）：

1. **强制开启流式输出（禁止静默盲跑）**
   - **`claude -p`**：默认附加 `--verbose --output-format stream-json`，实时输出工具调用与步骤事件；并且由于 `--add-dir` 为可变参数，**必须在 `--add-dir <dir>` 之后使用 `--` 分隔符**再传 prompt，防止 prompt 被误解析为目录参数。
   - **`codex exec`**：在多仓库组合父目录执行时默认附加 `--skip-git-repo-check`；需要实时结构化事件时附加 `--json`。若当前账号不支持目录中的 `-m {model}`，省略 `-m` 沿用本机 `~/.codex/config.toml` 默认模型，并在 `01-delivery-brief.md` / `01-requirement-spec.md` 与 Gate 1 如实记录。
2. **官员节点输出 + 10 分钟无响应超时兜底**
   - 调度 `claude -p` / `codex exec` 时，在 prompt 中要求官员仅在关键阶段切换或重要里程碑完成时（如：完成源码排查、完成生产代码修复、完成单测编写、完成全量/真机验证），单独输出一行：
     `[MILESTONE] <阶段>: <一句话客观进展>`
     （不要每次读文件或小编辑都输出，保持高信噪比）。
   - 启动后台 CLI 任务后，主协调器记下后台 CLI 进程 PID，并在后台启动 [watch_milestone.py](../scripts/watch_milestone.py)（不设短间隔定时刷屏）：
     ```bash
     python3 <skill_dir>/scripts/watch_milestone.py \
       --log "<task_log_path>" \
       --offset <current_byte_offset> \
       --pid <cli_pid> \
       --timeout 600
     ```
   - 主协调器结束当前工具调用后等待：
     - 若**主任务完成**，或监控返回 `{"event": "completed"}`：若 watcher 仍在运行则用 `manage_task(kill)` 停止之，直接验收产物并推进下一阶段；
     - 若监控返回 **`{"event": "process_exited"}`**：后台 CLI 进程已异常/提前退出（如参数错误或断网），立即读取任务日志尾部报错并处理或上报，无需干等 10 分钟；
     - 若监控返回 **`{"event": "milestone"}`**：向用户简洁播报该里程碑（1–2 行），立即用返回的 `next_offset` 续挂 `watch_milestone.py`（继续带 `--pid`）；
     - 若监控返回 **`{"event": "timeout"}`**（超过 10 分钟 / `silence_timeout_seconds` 既未上报新节点也未结束）：主协调器结合 `recent_activity`、日志尾部与目标仓 `git status --short` 摘要向用户播报实际卡点或当前位置，判断是异常卡死（可处理/上报）还是大任务仍在正常推进（续挂 `watch_milestone.py`）。

---

## 5. 需求官可选外挂文档输出技能 (`doc_output_skill`)

- `roles.requirement_officer.doc_output_skill` 可配置为本机任意外部需求文档输出 Skill 的 `SKILL.md` 绝对路径（安装时通过 `--req-doc-skill` 指定，也可留空）。
- **生效机制**：配置非空时，需求官在 Stage 1 先读取该 `SKILL.md` 并严格按其规范生成纯业务文档及交互原型；同时把对内工作区、多仓隔离、动态调参与风险信息单独写入 `01-delivery-brief.md`，保持对外业务文档纯净、公有 Skill 仓库通用脱敏。
