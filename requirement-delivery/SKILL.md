---
name: requirement-delivery
description: >-
  【三司会审】EXPLICIT INVOCATION ONLY for new runs — do NOT auto-trigger for
  normal coding, feature requests, doc reading, or Figma tasks. Activate ONLY
  when the user explicitly says 「三司会审」, 「三官会审」, `requirement-delivery`,
  or the 筹谋司/工造司/督察司 tri-role workflow, OR automatically continue whenever
  the current conversation already has an active (non-`completed`,
  non-`aborted`, non-`paused`) `requirement-delivery/*/meta.json` in
  Conversation Artifacts (or when resuming a `paused` run). Orchestrates
  end-to-end tri-role requirement analysis, dynamic model/CLI selection, user
  spec review, implementation, real-device QA & product acceptance, and
  post-approval git commit + cleanup.
---

# 三司会审 (`requirement-delivery`)

> **Trigger**: Do NOT auto-start unless explicitly requested. Once started, stay locked inside this workflow until Stage 7 sets `meta.json` `completed` or user cancels (`aborted`).

Coordinate 7-stage delivery across **筹谋司** (`requirement_officer`), **工造司** (`tech_officer`), and **督察司** (`qa_officer`).
> **对外称谓与显式亮牌**：面向用户播报、阶段交接、`update_steps`/`update_focus` 及产物结论统一称呼并显式署名 **`【筹谋司】`**、**`【工造司】`**、**`【督察司】`**（不用「XX官」）。当某司为 `prompt_role` 由主代理兼任时（如筹谋司主导 Stage 0/1/6/7），必须在阶段开始与交付总结时显式以 **`【筹谋司】Stage X：...`** 亮牌呈现其工作过程，与派发给 `【工造司】`/`【督察司】` 保持同等可见度。

## 0. Iron Laws

1. **Sticky Lock**: Before any follow-up turn, check `<artifact_dir>/requirement-delivery/*/meta.json`. While `current_stage` is active (not `completed`/`aborted`/`paused`), route via [workflow-state-machine.md](./references/workflow-state-machine.md) — never let orchestrator/筹谋司 edit code or skip 工造司/督察司 (even after `/compact`). `"paused"` unlocks unrelated turns until resumed via `paused_from_stage`.
2. **Mandatory Launcher, Session Cap & 2-Min Active Heartbeat**:
   - **Never run raw `claude -p` or `codex exec` directly** (even when resuming or refreshing this skill inside an existing conversation — plain `claude -p` buffers stdout to 0 bytes until exit and bypasses all fuses). Every external CLI officer call MUST go through `python3 <skill_dir>/scripts/dispatch_officer.py` per [role-dispatch.md](./references/role-dispatch.md), and Never `--resume` past **3 turns** or **4M cached tokens** (`recommend_fresh_session: true` -> start a fresh session with <=10-line incremental context).
   - **Officer Minimal Context**: Never ask external CLI officers to read `SKILL.md`, `workflow-state-machine.md`, `role-dispatch.md`, or unrelated templates. Pass only their 1-page role card + `01-delivery-brief.md` (or incremental diff/IDs on resume).
   - **Zero-Token Event-Driven Node Push (`watch_milestone.py --run-dir`)**: Do **NOT** use periodic `schedule` heartbeat timers (which waste tokens polling) AND do **NOT** rely on `dispatch_officer.py` stdout alone (a running background task never wakes the host until a process exits!). Whenever launching 1..N background `dispatch_officer.py` tasks, ALWAYS launch **one** companion watcher `python3 <skill_dir>/scripts/watch_milestone.py --run-dir "<run_dir>"` (`WaitMsBeforeAsync=500`). It sleeps at **0 LLM tokens** in OS space and **exits (`rc=0`) immediately** when any officer emits `[MILESTONE]` or hits an automatic phase transition (`开始修改代码` / `进入编译测试验证`) -> waking you via Reactive Wakeup to post a 1–2 line visible progress update and re-arm `watch_milestone.py --run-dir "<run_dir>"` while `running_count > 0`.
3. **No Auto-Commit**: Keep repos uncommitted through Stage 4–6; commit only after Gate 4 approval.
4. **Figma**: Prioritize `FIGMA_TOKEN` + REST API (never print/log/persist token); browser fallback read-only.

## 1. Config & Artifacts

- **Config**: Read [roles.json](./config/roles.json) (install via [install.sh](./scripts/install.sh) if missing; schema: [roles.example.json](./config/roles.example.json)).
- **Artifacts**: `<artifact_dir>/requirement-delivery/<YYYYMMDD>-<feature-slug>/` ([artifact-layout.md](./references/artifact-layout.md)).

## 2. Seven-Stage Lazy Router

Load ONLY what the active stage needs:

| Stage | Owner | Action | Load On Demand |
| :--- | :--- | :--- | :--- |
| **0** | 主协调 / 筹谋司 | Classify `scenario_type`, scan multi-repo `git status`, check tools (ask user to install if missing), intake, init `meta.json`. | [workflow-state-machine.md](./references/workflow-state-machine.md) · [scenario-profiles.md](./references/scenario-profiles.md) · [artifact-layout.md](./references/artifact-layout.md) |
| **1** | 筹谋司 (or 工造司 for fix/refactor) | Analyze; `bugfix` (incl. multi-bug batches) uses local `rg` directly (<=1 `--ephemeral` 工造司 consult only if root-cause unclear, **no Stage 1 督察司 scan**) and skips `requirement-officer.md` & `01-delivery-brief.md`; otherwise `doc_output_skill` + Demo-first -> `01-delivery-brief.md`; shard >3-module repos; set params/Fast-Track. | [role-dispatch.md](./references/role-dispatch.md) · [requirement-officer.md](./roles/requirement-officer.md) · [01-delivery-brief.md](./resources/templates/01-delivery-brief.md) / [01-requirement-spec.md](./resources/templates/01-requirement-spec.md) |
| **2** | **User (Gate 1)** | Review docs, workspace, execution scope and test prerequisites. Approve -> 3 (`spec_only` closes; PM wait -> `paused`); Reject -> 1. | [workflow-state-machine.md](./references/workflow-state-machine.md) · [scenario-profiles.md](./references/scenario-profiles.md) |
| **3** | 工造司 & 督察司 | Design and test planning proceed in parallel. Send 1–3 high-risk assertions to 工造司 early, then complete `03-test-cases.md` (folded in `simple`); save `cli_sessions`. | [role-dispatch.md](./references/role-dispatch.md) · [tech-officer.md](./roles/tech-officer.md) · [qa-officer.md](./roles/qa-officer.md) · [02](./resources/templates/02-tech-design.md) / [03](./resources/templates/03-test-cases.md) |
| **4** | 工造司 | Implement & pass build/tests (require build permission; no commit); `04-implementation-report.md` (or `04-impl-<scope>.md`); log `temp_paths`. | [role-dispatch.md](./references/role-dispatch.md) · [tech-officer.md](./roles/tech-officer.md) · [04-implementation-report.md](./resources/templates/04-implementation-report.md) |
| **5** | 督察司 **(Gate 2)** | Official real-device/auto tests (`resume` <=3 turns for regression); `05-qa-acceptance-report.md`; rework or stall fuse. | [role-dispatch.md](./references/role-dispatch.md) · [qa-officer.md](./roles/qa-officer.md) · [verification-matrix.md](./references/verification-matrix.md) · [05-qa-acceptance-report.md](./resources/templates/05-qa-acceptance-report.md) |
| **6** | 筹谋司 **(Gate 3)** | Verify AC & Figma/Demo; sync Demo + regen doc if changed; `06-requirement-acceptance.md`. | [requirement-officer.md](./roles/requirement-officer.md) · [06-requirement-acceptance.md](./resources/templates/06-requirement-acceptance.md) |
| **7** | **User (Gate 4)** -> 筹谋司 | Present `01`–`06`, diffs & cleanup list. After confirm: `git commit`, 3-Layer Cleanup (`completed` / `aborted`). | [workflow-state-machine.md](./references/workflow-state-machine.md) |
