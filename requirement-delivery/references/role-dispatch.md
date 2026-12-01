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
  "title": "测试官",
  "binding_type": "cli_tool",
  "cli_preset": "claude",
  "base_command": "claude -p",
  "selection_mode": "auto_by_requirement_officer",
  "parameter_catalog": {
    "models": ["sonnet", "opus", "fable", "haiku"],
    "effort_levels": ["low", "medium", "high", "xhigh", "max"],
    "permission_modes": ["acceptEdits", "auto", "default", "plan"],
    "tunable_flags": {
      "model": "--model {model}",
      "effort": "--effort {effort}",
      "permission_mode": "--permission-mode {permission_mode}",
      "add_dir": "--add-dir {artifact_dir}",
      "stream": "--verbose --output-format stream-json",
      "prompt_separator": "--"
    }
  },
  "role_contract": "roles/qa-officer.md",
  "notes": ""
}
```

**2) `codex`（Codex CLI）**

```json
{
  "title": "技术官",
  "binding_type": "cli_tool",
  "cli_preset": "codex",
  "base_command": "codex exec",
  "selection_mode": "auto_by_requirement_officer",
  "parameter_catalog": {
    "models": ["gpt-5.4", "gpt-5.4-mini", "o3"],
    "reasoning_efforts": ["low", "medium", "high", "xhigh"],
    "sandbox_modes": ["workspace-write", "read-only", "danger-full-access"],
    "tunable_flags": {
      "workspace": "-C {workspace_dir}",
      "add_dir": "--add-dir {artifact_dir}",
      "model": "-m {model}",
      "effort": "-c model_reasoning_effort={effort}",
      "sandbox": "-s {sandbox}",
      "approval": "--approve-for-me",
      "skip_git_repo_check": "--skip-git-repo-check",
      "json_stream": "--json"
    }
  },
  "role_contract": "roles/tech-officer.md",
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

## 2. 需求官按任务难度动态决断参数

当角色配置 `selection_mode = "auto_by_requirement_officer"` 时，**需求官在 Stage 1 末尾**结合当前需求的复杂度、涉及模块数量、跨端/架构风险与外部依赖，评定需求难度并从对应官员的 `parameter_catalog` 中选定当次执行参数（若安装时用户设为 `fixed`，则尊重用户固定配置）：

| 需求难度 | 典型特征 | 技术官参数倾向 | 测试官参数倾向 |
| :--- | :--- | :--- | :--- |
| **`simple`** | 单模块小改、文案/样式微调、明确的单接口改动 | 轻量模型 + `low`/`medium` effort | 轻量模型 + `low`/`medium` effort |
| **`standard`** | 常规业务功能、跨 2–4 个模块、前后端联调、常规 UI 还原 | 均衡主力模型 + `medium`/`high` effort | 均衡主力模型 + `medium` effort |
| **`complex`** | 核心架构重构、多端联动、复杂状态机/并发/数据迁移、高风险变更 | 高能力旗舰模型 + `high`/`xhigh` effort | 高能力模型 + `high` effort（强化边界与真机全量回归） |

- **透明记录**：需求官必须将最终选定的**难度评级、每位官员的模型/CLI 参数及理由**写入 `01-delivery-brief.md`（或 `01-requirement-spec.md`）与 `meta.json`，并在 Gate 1 一并接受用户审查。
- **模型标识透明原则**：当使用 CLI 别名（如 `claude` 的 `sonnet` / `opus` / `haiku`）或因账号限制回退至本机配置文件默认模型（如 `~/.codex/config.toml`）时，需求官应在 Gate 1 向用户清晰说明该别名/配置对应的来源与回退原因（或在 `roles.json` 中直接指定完整模型 ID）。

---

## 3. CLI 流式输出、节点播报与超时兜底

为避免外部 CLI（`claude -p` / `codex exec`）静默盲跑或高频固定轮询刷屏，遵循 `workflow.progress_reporting`（`mode: "milestone_with_timeout"`、`milestone_prefix: "[MILESTONE]"`、`silence_timeout_seconds: 600`）：

1. **强制开启流式输出（禁止静默盲跑）**
   - **`claude -p`**：默认附加 `--verbose --output-format stream-json`，实时输出工具调用与步骤事件；并且由于 `--add-dir` 为可变参数，**必须在 `--add-dir <dir>` 之后使用 `--` 分隔符**再传 prompt，防止 prompt 被误解析为目录参数。
   - **`codex exec`**：在多仓库组合父目录执行时默认附加 `--skip-git-repo-check`；需要实时结构化事件时附加 `--json`。若当前账号不支持目录中的 `-m {model}`，省略 `-m` 沿用本机 `~/.codex/config.toml` 默认模型，并在 `01-delivery-brief.md` / `01-requirement-spec.md` 与 Gate 1 如实记录。
2. **官员节点输出 + 10 分钟无响应超时兜底**
   - 调度 `claude -p` / `codex exec` 时，在 prompt 中要求官员仅在关键阶段切换或重要里程碑完成时（如：完成源码排查、完成生产代码修复、完成单测编写、完成全量/真机验证），单独输出一行：
     `[MILESTONE] <阶段>: <一句话客观进展>`
     （不要每次读文件或小编辑都输出，保持高信噪比）。
   - 启动后台 CLI 任务后，主协调器在后台启动 [watch_milestone.py](../scripts/watch_milestone.py)（不设短间隔定时刷屏）：
     ```bash
     python3 <skill_dir>/scripts/watch_milestone.py \
       --log "<task_log_path>" \
       --offset <current_byte_offset> \
       --timeout 600
     ```
   - 主协调器结束当前工具调用后等待：
     - 若**主任务完成**，或监控返回 `{"event": "completed"}`：结束监控，直接验收产物并推进下一阶段；
     - 若监控返回 **`{"event": "milestone"}`**：向用户简洁播报该里程碑（1–2 行），立即用返回的 `next_offset` 续挂 `watch_milestone.py`；
     - 若监控返回 **`{"event": "timeout"}`**（超过 10 分钟 / `silence_timeout_seconds` 既未上报新节点也未结束）：主协调器结合 `recent_activity`、日志尾部与目标仓 `git status --short` 摘要向用户播报实际卡点或当前位置，判断是异常卡死（可处理/上报）还是大任务仍在正常推进（续挂 `watch_milestone.py`）。

---

## 4. 需求官可选外挂文档输出技能 (`doc_output_skill`)

- `roles.requirement_officer.doc_output_skill` 可配置为本机任意外部需求文档输出 Skill 的 `SKILL.md` 绝对路径（安装时通过 `--req-doc-skill` 指定，也可留空）。
- **生效机制**：配置非空时，需求官在 Stage 1 先读取该 `SKILL.md` 并严格按其规范生成纯业务文档及交互原型；同时把对内工作区、多仓隔离、动态调参与风险信息单独写入 `01-delivery-brief.md`，保持对外业务文档纯净、公有 Skill 仓库通用脱敏。
