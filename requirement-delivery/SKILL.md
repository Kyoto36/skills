---
name: requirement-delivery
description: >-
  【三司会审 v1.2.0】EXPLICIT INVOCATION ONLY for new runs — do NOT auto-trigger
  for normal coding, feature requests, doc reading, or Figma tasks. Activate ONLY
  when the user explicitly says 「三司会审」, 「三官会审」, `requirement-delivery`,
  or the 筹谋司/绘卷司/工造司/御史司/督察司 workflow, OR automatically continue
  whenever the current conversation already has an active (non-`completed`,
  non-`aborted`, non-`paused`) `requirement-delivery/*/meta.json` in Conversation
  Artifacts (or when resuming a `paused` run).
---

# 三司会审 (`requirement-delivery` v1.2.0)

> **Trigger**: Do NOT auto-start unless explicitly requested. Once started, stay locked inside this workflow until the applicable final gate sets `meta.json` `completed` or user cancels (`aborted`).

Coordinate multi-role delivery across the **Core 5+1 Officers** (auto-folded for `bugfix`/`feature_lite`):
**【枢密司】** (`orchestrator`, host PMO/DAG/fences) · **【筹谋司】** (`requirement_officer`) · **【绘卷司】** (`design_officer`, autonomous design & Design QA) · **【工造司】** (`tech_officer`) · **【御史司】** (`review_officer`, strict `readonly=true` pre-QA Diff gate) · **【督察司】** (`qa_officer`).

> **对外称谓与显式亮牌**：播报、宿主任务清单/进度更新与产物必须显式署名 **`【枢密司】`**、**`【筹谋司】`**、**`【绘卷司】`**、**`【工造司】`**、**`【御史司】`**、**`【督察司】`**；派发外部官署时必须亮明实际生效的**精确模型全名 + 思考等级**（严禁仅报模糊别名）。**Gate 1 顶部强制置顶双卡片**：第 1 块 `【定性】场景: <scenario_type> | 难度: <simple/standard/complex> | 激活组织: <官署与模型> | 跳过: <列表>`；第 2 块 `【我的理解】`（用自己的话复述，严禁抄原话或堆代码——免文档/直接改场景必给 4 要素：现状问题 / 目标效果 / 不改什么 / 怎么算过；有 PRD/Demo 场景给 3 行核心复述）。

## 0. Iron Laws

1. **Sticky Lock**: Before any follow-up turn, check `<artifact_dir>/requirement-delivery/*/meta.json` (or an explicitly supplied external `<run_dir>/meta.json`, e.g., resolved from an Orca Item on cross-session resume). While `current_stage` is active (not `completed`/`aborted`/`paused`), route via [workflow-state-machine.md](./references/workflow-state-machine.md) — never let orchestrator/筹谋司 edit code, skip 御史司/督察司, or re-dispatch already-completed steps.
2. **Dual-Runtime Discipline & Minimal Context**:
   - **Never run raw `claude -p`, `codex exec`, or `agy -p` directly**; for `cli_tool` roles, ALWAYS invoke `python3 <skill_dir>/scripts/dispatch_officer.py` (extreme runaway fuse: default `--max-steps 160` for coding/design/QA and `60` for readonly `review_officer`; rely on clear Stop Criteria rather than tight caps, and never pass micro-budgets like `12`/`15`/`20` — keep rework/resume `>= 40`) paired with 1 instance of `watch_milestone.py --run-dir "<run_dir>"` per [cli-runtime.md](./references/cli-runtime.md). On every watcher wakeup, report **elapsed time, step count, `last_action`, and event type** (never vague "still running" filler). Never poll with `schedule`.
   - **Single-Session Scale Guardrail & Phase Relay**: Never cram an epic spanning **>1 phase or >3 independent feature modules** (e.g. full-version cross-platform parity) into one marathon orchestrator session (causes 250+ master steps / >50M host cache burn). At Gate 1, split into **independent per-module deliveries/chats** (using parallel workspaces/worktrees when available); even when multi-phase work shares one isolated branch/worktree, relay to a clean session at every Phase boundary via `meta.json` (`stage_summary`) instead of snowballing 2+ phases inside one context. Prefer `workspace_audit.py snapshot/verify --repos "r1,r2,..."` batch mode for multi-repo audits to cut orchestrator turns, and read only report verdict/summary headers instead of re-reading full source files or 200+ line reports.
   - For `custom_agent`/`prompt_role`, use whatever subagent mechanism THIS host actually provides per [session-runtime.md](./references/session-runtime.md) (never invent API names; in Claude Code that is the `Agent` tool plus `SendMessage`). Strip write tools from readonly roles at the host layer, watch the host transcript's last-step `cache_read_input_tokens >= 160K`, and run the post-turn audit with `workspace_audit.py` across `readonly_deps` (plain `git status` cannot see a commit).
   - **Officer Minimal Context & Fixed Prefix**: Never let officers read `SKILL.md` or workflow docs; place `roles/*.md` + `01-delivery-brief.md` first and put Task/Diff/Target Lines at the very end to maximize Prefix Cache.
   - **Heavy-Cycle Relay (Not Blind Message Counting)**: Light clarifications (`0` weight) do not consume session budget; after **`3` heavy cycles** (or CLI `4M` / subagent `160K` cache thresholds), relay at a steady checkpoint with a 3-part handoff **including falsified paths (negative knowledge)**.
3. **Path Fence, Auto Worktree Scheduling, `readonly_deps` & No Auto-Commit**: Never force the user to manually request worktrees — the orchestrator automatically selects workspace isolation by parallelism & file coupling (Tier 1: reuse idle pre-warmed workspaces; Tier 2: auto-create single-repo `--isolate-shard` or multi-repo `combo_workspace.py` worktrees for independent parallel tasks exceeding warm workspaces or sharing a repo; Tier 3: serialize strongly coupled tasks touching the same core files) and presents the resolved plan at Gate 1. Keep repos uncommitted through Stage 6; commit only after Gate 4 approval.
4. **Figma**: Prioritize `FIGMA_TOKEN` + REST API (never print/log/persist token); browser fallback read-only.

## 1. Config & Artifacts

- **Config**: Read [roles.json](./config/roles.json) (install/upgrade via `install.sh` with zero-token `probe_env.py`; schema: [roles.example.json](./config/roles.example.json)).
- **Artifacts & Heavy Scratch Separation**: Single-session runs default to `<artifact_dir>/requirement-delivery/<YYYYMMDD>-<feature-slug>/`. Cross-session orchestrated runs should use a session-independent stable root such as `~/.local/state/requirement-delivery/<YYYYMMDD>-<feature-slug>/` — **never place `run_dir` inside a bot's home directory** (`~/.orca/bots/<bot>/`), because `--repo-readonly`, `--isolate-shard`, and `combo_workspace.py` create ephemeral git worktrees under `<run_dir>/_tmp/`. Keep `<run_dir>/_tmp/` lightweight (specs/snaps/logs/small scripts only); heavy build caches, Python `venv`, and Flutter/Gradle scratch directories MUST go to `/tmp/rd-scratch/<run_id>/` (registered in `temp_paths` and removed at Stage 7) ([artifact-layout.md](./references/artifact-layout.md)).

## 2. Lazy Stage Router (Load ONLY What the Active Stage Needs)

| Stage | Owner | Action | Load On Demand |
| :--- | :--- | :--- | :--- |
| **0** | 枢密司 | `probe_env.py --devices`, classify `scenario_type`, scan multi-repo `git status`, init `meta.json`. | [workflow-state-machine.md](./references/workflow-state-machine.md) · [scenario-profiles.md](./references/scenario-profiles.md) · [artifact-layout.md](./references/artifact-layout.md) |
| **1 / 1.5** | 筹谋司 & 绘卷司 | `bugfix`/`tech_refactor` skip `doc_output_skill` & Demo; one-liner w/ major UI (no Figma) delegates sole Demo + Tokens to **绘卷司** -> Gate 1.5 (close `ui_design_only` here) -> 筹谋司 generates PRD for continuing runs; Figma inputs **never redraw Demo** (optional Tokens/edge-state supplement only). | [role-dispatch.md](./references/role-dispatch.md) · [requirement-officer.md](./roles/requirement-officer.md) · [design-officer.md](./roles/design-officer.md) |
| **2** | **User (Gate 1)** | **Top MUST show `【定性】` + `【我的理解】` teach-back card** (4-point plain-language echo for no-PRD direct fixes: current issue / target behavior / non-goals / pass criteria; 3-line summary for PRD flows); approve scope, workspace & test prerequisites (`spec_only` closes here; PM wait -> `paused`). | [workflow-state-machine.md](./references/workflow-state-machine.md) · [scenario-profiles.md](./references/scenario-profiles.md) |
| **3** | 工造司 & 督察司 | Freeze `02d-interface-contract.md` if cross-end; build `task-graph.json` (`task_graph.py`) for multi-module work; pass `--repo-readonly` for Stage 3A pure design & Stage 3B test-case authoring so both run in full parallel without blocking Stage 4 writers; 督察司 delivers 1–3 high-risk assertions first, then `03-test-cases.md`. | [role-dispatch.md](./references/role-dispatch.md) · [cli-runtime.md](./references/cli-runtime.md) / [session-runtime.md](./references/session-runtime.md) |
| **4 / 4R** | 工造司 -> `preflight_gate.py` -> **御史司** | 工造司 implements narrow tasks within `allowed_paths` (No-Slop, one-off scripts only in `_tmp/`, logs to `_tmp/*.log`), passes `verify_cmd`; **枢密司 runs 0-Token `preflight_gate.py`** to catch slop/unapproved scripts; **御史司 (`readonly=true`)** audits `git diff` -> `04r-code-review.md` before slow device QA. | [tech-officer.md](./roles/tech-officer.md) · [review-officer.md](./roles/review-officer.md) |
| **5** | 督察司 *(或 `simple` 极简由枢密司直验)* **(Gate 2)** | `simple` single-repo ≤3-file non-device tasks: **枢密司** directly audits `git diff` + re-runs unit tests locally (skipping external QA CLI cold start); otherwise **督察司** runs diff-first official/device QA (`05-qa-acceptance-report.md`). | [qa-officer.md](./roles/qa-officer.md) · [verification-matrix.md](./references/verification-matrix.md) |
| **6** | 筹谋司 & 绘卷司 **(Gate 3)** | Verify AC (`06-requirement-acceptance.md`) + Design QA against `evidence/` & Tokens; sync Demo + regen doc if changed. | [requirement-officer.md](./roles/requirement-officer.md) · [design-officer.md](./roles/design-officer.md) |
| **7** | **User (Gate 4)** -> 枢密司 | Present `01`–`06`, diffs, **3-bucket tooling script list**, optional **1-item Error->Harness** rule & cleanup list; record authorized commits and per-item evidence in `meta.json.verification.items` before 3-Layer Cleanup (`completed` / `aborted`). | [workflow-state-machine.md](./references/workflow-state-machine.md) |
