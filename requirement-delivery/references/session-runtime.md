# Native Subagent Runtime Guide (`v1.1.0` · 按需加载)

仅当 `config/roles.json` 中存在 `binding_type` 为 `custom_agent` 或 `prompt_role` 的角色时由主控加载。纯会话模式**严禁调用 `dispatch_officer.py` 或 `watch_milestone.py`**，全部通过**当前宿主自带的子会话机制**执行，并利用宿主遥测实现与 CLI 模式同等级的精准治理。

> **宿主能力映射（先认能力，再找接口名）**：本文件描述的是「定义子智能体 / 派发 / 追问 / 限制写权限 / 分配独立工作区」五项能力，各宿主接口名不同，按实际可用的来：
> - **Claude Code（本机桌面与 CLI）**：用 `Agent` 工具派发（`subagent_type` 选已有 Agent，相当于 `custom_agent`），用 `SendMessage` 向已派发的子会话追问；角色卡放进派发 Prompt 的固定前缀；**硬只读靠 Agent 定义里的工具白名单（只给 `Read`/`Grep`/`Glob`，不给 `Edit`/`Write`/`Bash` 写命令）**，没有 `EnableWriteTools` 这种开关；独立工作区用 `isolation: "worktree"`；子会话完成后宿主自动回灌结果，**禁止空转轮询**。子会话记录在 `~/.claude/projects/<项目目录>/<sessionId>.jsonl`。
> - **其他宿主**：若提供 `define_subagent` / `invoke_subagent` / `send_message` 一类接口，则按同样的能力对应使用（动态系统提示、`EnableWriteTools=False`、`Workspace="branch"`）。
> - **宿主没有子会话能力时**：不要臆造接口名，改用 `cli_tool` 绑定走 `dispatch_officer.py`，或由枢密司在主会话内按角色卡顺序执行并显式亮牌。

## 1. 绑定与硬只读 / 分支隔离机制

- **`prompt_role`**：以对应 `roles/*.md` 作为子会话的系统提示或 Prompt 固定前缀：
  - **只读角色（如 `review_officer` 御史司）**或 Stage 1 咨询阶段，**必须在宿主层剥夺写能力**（Claude Code：工具白名单只给读类工具；其他宿主：`EnableWriteTools=False`）；
  - 编码开发角色（`tech_officer` / `design_officer`）保留写工具，并在 Prompt 声明允许修改的仓库与 `allowed_paths`。
- **`custom_agent`**：直接派发宿主已存在的 Agent，并显式指定本轮选定的精确模型。
- **同仓并发物理隔离**：同仓写入默认串行。仅在用户明确要求 worktree 时为子会话分配独立工作区，避免并行踩踏；单路通过御史司审查后再整合。
- **并行唤醒**：宿主在子会话完成或阻塞时自动回灌结果唤醒主控，**禁止空转轮询**。

## 2. 利用宿主实测遥测实现“双传感器治理”

1. **实时 Token 窗口传感器**：
   - 子会话的逐步用量落在宿主自己的会话记录里：**Claude Code 为 `~/.claude/projects/<项目目录>/<sessionId>.jsonl`**，每条 assistant 消息的 `message.usage` 含 `input_tokens`、`cache_read_input_tokens`（单步瞬时上下文体积）、`output_tokens`；其他宿主为其 `transcript.jsonl` 中的等价字段。先确认文件真实存在再据此判断，**路径与字段名拿不准时不要猜，直接看目录**。
   - **单步窗口熔断线**：当子会话返回或排查多轮后，若需核查是否膨胀，读末条 assistant 消息的 `cache_read_input_tokens`——若 **`>= 160,000`**（或连续重周期 `heavy_cycles >= 3` / 吞入全量编译长日志），在当前稳态节点携带三段式接力单重开新子会话。
2. **主控后置安全门禁（Post-Turn Fence）**：
   - 当子会话具备写权限（如 `tech_officer`、`qa_officer`）时，派发前后由枢密主控对**主仓 + 全部 `readonly_deps`** 留存并比较快照（直接复用 `scripts/workspace_audit.py` 的 `snapshot()` / `changed_paths()`，它同时记录脏文件内容、索引、`HEAD`、当前分支与 `refs/stash`），已有脏文件再次变化也须核查：
     - 核查未污染 `readonly_deps`、未越界修改 `allowed_paths`、未偷跑 `git commit/push/stash`（**只跑 `git status` 看不出已提交的改动，必须比对 `HEAD` 与分支**）；
     - 发现越界当场撤回或交用户裁决，绝不把污染留到 Stage 5/7。
3. **主控台账维护**：每次派发或追问后，主控将宿主会话 ID、`model`、`heavy_cycles` 与 `light_turns` 更新至 `meta.json.role_sessions.<role_id>.<scope>`。
