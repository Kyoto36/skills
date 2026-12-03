---
name: requirement-delivery
description: >-
  EXPLICIT INVOCATION ONLY for new runs — do NOT auto-trigger for normal
  coding, feature requests, doc reading, or Figma tasks. Activate ONLY when the
  user explicitly asks to use `requirement-delivery` (or the 需求官/技术官/测试官
  tri-role workflow), OR automatically continue whenever the current
  conversation already has an active (non-`completed`, non-`aborted`, non-`paused`)
  `requirement-delivery/*/meta.json` in Conversation Artifacts (or when resuming a `paused` run).
  Orchestrates end-to-end tri-role requirement analysis, dynamic model/CLI
  selection, user spec review, implementation, real-device QA & product
  acceptance, and post-approval git commit + cleanup.
---

# Requirement Delivery (`requirement-delivery`)

> **Trigger**: Do NOT auto-start unless explicitly requested. Once started, stay locked inside this workflow until Stage 7 sets `meta.json` `completed` or user cancels (`aborted`).

Coordinate 7-stage delivery across **需求官** (`requirement_officer`), **技术官** (`tech_officer`), and **测试官** (`qa_officer`).

## 0. Iron Laws

1. **Sticky Lock**: Before any follow-up turn, check `<artifact_dir>/requirement-delivery/*/meta.json`. While `current_stage` is active (not `completed`/`aborted`/`paused`), route via [workflow-state-machine.md](./references/workflow-state-machine.md) — never let orchestrator/需求官 edit code or skip 技术官/测试官 (even after `/compact`). `"paused"` unlocks unrelated turns until resumed via `paused_from_stage`.
2. **Officer Minimal Context**: Never ask external CLI officers to read `SKILL.md`, `workflow-state-machine.md`, `role-dispatch.md`, or unrelated templates. Pass only their 1-page role card + `01-delivery-brief.md` (or incremental diff/IDs on resume) per [role-dispatch.md](./references/role-dispatch.md).
3. **No Auto-Commit**: Keep repos uncommitted through Stage 4–6; commit only after Gate 4 approval.
4. **Figma**: Prioritize `FIGMA_TOKEN` + REST API (never print/log/persist token); browser fallback read-only.

## 1. Config & Artifacts

- **Config**: Read [roles.json](./config/roles.json) (install via [install.sh](./scripts/install.sh) if missing; schema: [roles.example.json](./config/roles.example.json)).
- **Artifacts**: `<artifact_dir>/requirement-delivery/<YYYYMMDD>-<feature-slug>/` ([artifact-layout.md](./references/artifact-layout.md)).

## 2. Seven-Stage Lazy Router

Load ONLY what the active stage needs:

| Stage | Owner | Action | Load On Demand |
| :--- | :--- | :--- | :--- |
| **0** | 主协调 / 需求官 | Classify `scenario_type`, scan multi-repo `git status`, check tools (ask user to install if missing), intake, init `meta.json`. | [workflow-state-machine.md](./references/workflow-state-machine.md) · [scenario-profiles.md](./references/scenario-profiles.md) · [artifact-layout.md](./references/artifact-layout.md) |
| **1** | 需求官 (or 技术官 for fix/refactor) | Analyze; `bugfix`/`tech_refactor` skip `requirement-officer.md` & `01-delivery-brief.md` (single-repo `bugfix` <=1 tech consult, no Stage 1 QA consult); otherwise `doc_output_skill` + Demo-first -> `01-delivery-brief.md`; set params/Fast-Track. | [role-dispatch.md](./references/role-dispatch.md) · [requirement-officer.md](./roles/requirement-officer.md) · [01-delivery-brief.md](./resources/templates/01-delivery-brief.md) / [01-requirement-spec.md](./resources/templates/01-requirement-spec.md) |
| **2** | **User (Gate 1)** | Review docs, workspace, execution scope and test prerequisites. Approve -> 3 (`spec_only` closes; PM wait -> `paused`); Reject -> 1. | [workflow-state-machine.md](./references/workflow-state-machine.md) · [scenario-profiles.md](./references/scenario-profiles.md) |
| **3** | 技术官 & 测试官 | Design and test planning proceed in parallel. Send 1–3 high-risk assertions to 技术官 early, then complete `03-test-cases.md` (folded in `simple`); save `cli_sessions`. | [role-dispatch.md](./references/role-dispatch.md) · [tech-officer.md](./roles/tech-officer.md) · [qa-officer.md](./roles/qa-officer.md) · [02](./resources/templates/02-tech-design.md) / [03](./resources/templates/03-test-cases.md) |
| **4** | 技术官 | Implement & pass build/tests (require build permission; no commit); `04-implementation-report.md`; log `temp_paths`. | [tech-officer.md](./roles/tech-officer.md) · [04-implementation-report.md](./resources/templates/04-implementation-report.md) |
| **5** | 测试官 **(Gate 2)** | Official real-device/auto tests (`resume` for regression); `05-qa-acceptance-report.md`; rework or stall fuse. | [qa-officer.md](./roles/qa-officer.md) · [verification-matrix.md](./references/verification-matrix.md) · [05-qa-acceptance-report.md](./resources/templates/05-qa-acceptance-report.md) |
| **6** | 需求官 **(Gate 3)** | Verify AC & Figma/Demo; sync Demo + regen doc if changed; `06-requirement-acceptance.md`. | [requirement-officer.md](./roles/requirement-officer.md) · [06-requirement-acceptance.md](./resources/templates/06-requirement-acceptance.md) |
| **7** | **User (Gate 4)** -> 需求官 | Present `01`–`06`, diffs & cleanup list. After confirm: `git commit`, 3-Layer Cleanup (`completed` / `aborted`). | [workflow-state-machine.md](./references/workflow-state-machine.md) |
