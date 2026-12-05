# Native Subagent Runtime Guide (`v1.0.0` · 按需加载)

仅当 `config/roles.json` 中存在 `binding_type` 为 `custom_agent` 或 `prompt_role` 的角色时由主控加载。纯会话模式**严禁调用 `dispatch_officer.py` 或 `watch_milestone.py`**，全部通过宿主原生 `define_subagent` / `invoke_subagent` / `send_message` 执行，并利用宿主遥测实现与 CLI 模式同等级的精准治理。

## 1. 绑定与硬只读 / 分支隔离机制

- **`prompt_role`**：首次按对应 `roles/*.md` 作为 `SystemPrompt` 调用 `define_subagent`：
  - **只读角色（如 `review_officer` 御史司）**或 Stage 1 咨询阶段，**强制设置 `EnableWriteTools=False`**，在宿主层实现硬只读封锁；
  - 编码开发角色（`tech_officer` / `design_officer`）设 `EnableWriteTools=True`，并在 Prompt 声明允许修改的仓库与 `allowed_paths`。
- **`custom_agent`**：直接调用 `invoke_subagent(TypeName=<agent_name>, Model=<selected_model>)`。
- **同仓并发物理隔离**：若原生子会话需对同一仓库拆 2–4 路并发修改，通过 `invoke_subagent(..., Workspace="branch")`（或 `"share"`）分配独立工作区，避免并行踩踏；单路通过御史司审查后再整合。
- **并行唤醒**：宿主原生会在子会话完成或阻塞时通过 Reactive Wakeup 自动唤醒主控，**禁止空转轮询**。

## 2. 利用宿主实测遥测实现“双传感器治理”

1. **实时 Token 窗口传感器（推翻“原生会话无用量读数”旧假设）**：
   - 每个子会话的 `<appDataDir>/brain/<conversationId>/.system_generated/logs/transcript.jsonl` 中，每一条 `PLANNER_RESPONSE` 均记录实时 `model`、`input_tokens`、`cache_read_tokens`（单步瞬时上下文体积）、`output_tokens` 与 `tool_calls`。
   - **单步窗口熔断线**：当子会话返回或排查多轮后，若需核查是否膨胀，检查末条 `PLANNER_RESPONSE` 的 `cache_read_tokens`——若 **`>= 160,000`**（或连续重周期 `heavy_cycles >= 3` / 吞入全量编译长日志），在当前稳态节点携带三段式接力单重开新子会话。
2. **主控后置安全门禁（Post-Turn Fence）**：
   - 当子会话具备写权限（如 `tech_officer`、`qa_officer`）时，每轮重周期返回后由枢密主控立即跑一次覆盖**主仓 + 全部 `readonly_deps`** 的 `git status --porcelain` 与 `git diff --stat`（扣除 `baseline_dirty_files`）：
     - 核查未污染 `readonly_deps`、未越界修改 `allowed_paths`、未偷跑 `git commit/push/stash`；
     - 发现越界当场撤回或交用户裁决，绝不把污染留到 Stage 5/7。
3. **主控台账维护**：每次 `invoke_subagent` / `send_message` 后，主控将 `conversationId`、`model`、`heavy_cycles` 与 `light_turns` 更新至 `meta.json.role_sessions.<role_id>.<scope>`。
