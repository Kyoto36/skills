---
name: requirement-delivery
description: >-
  EXPLICIT INVOCATION ONLY — do NOT auto-trigger for normal coding,
  feature requests, doc reading, or Figma tasks. Activate ONLY when the
  user explicitly asks to use the `requirement-delivery` skill or
  explicitly requests the 需求官/技术官/测试官 tri-role delivery workflow.
  Orchestrates end-to-end tri-role requirement analysis, dynamic model/CLI
  selection, user spec review, implementation, real-device QA & product
  acceptance, and post-approval git commit.
---

# Requirement Delivery (`requirement-delivery`)

> **Trigger Rule**: Activate **only when explicitly requested by the user** (do not auto-trigger on general requirement or coding prompts).

Coordinate a 7-stage delivery pipeline across three user-designated roles:
**需求官** (`requirement_officer`), **技术官** (`tech_officer`), and **测试官** (`qa_officer`).

## 1. Preflight: Role Config, Workspace Provisioning & Intake

1. **Load role bindings**: Read [roles.json](./config/roles.json) relative to this skill directory.
   - If missing, instruct the user to run [install.sh](./scripts/install.sh) (or `python3 scripts/install.py`) to designate each role's `binding_type` (`custom_agent`, `cli_tool`, or `prompt_role`) and `parameter_catalog`.
   - Dispatch, dynamic parameter, CLI streaming output & milestone progress rules: [role-dispatch.md](./references/role-dispatch.md). When dispatching external CLI officers (`claude` / `codex`), enable streaming output (`stream` / `--json`), instruct officers to emit `[MILESTONE] <stage>: <summary>` at major phase completions, and run [watch_milestone.py](./scripts/watch_milestone.py) (with `--timeout 600`) in background for milestone-driven updates with a 10-minute silence fallback.
2. **Initialize Conversation Artifacts directory**:
   - Store all run artifacts in `<artifact_dir>/requirement-delivery/<YYYYMMDD>-<feature-slug>/`. See [artifact-layout.md](./references/artifact-layout.md).
3. **Provision workspace (Owner: 需求官)**:
   - Default to **需求官's current project directory** (which may be a single Git repo or a composite directory containing multiple Git repos).
   - Scan all Git repositories under the workspace (excluding build/dependency folders like `node_modules`, `build`, `.dart_tool`) and check `git status` per repo:
     - If any repo **already has uncommitted changes**, **escalate to the user first** before deciding whether to isolate.
     - Whenever creating an isolated workspace (either requested by user or confirmed after dirty-tree escalation), **never silently isolate only one repo**: present all discovered repos (branch, dirty state, preliminary relevance) and **let the user confirm exactly which repos to include** in this isolated workspace.
     - Create `git worktree` per user-selected repo under a dedicated isolated root preserving relative directory layout, so cross-repo relative paths continue working.
     - Keep un-isolated sibling repos read-only; no repo may be auto-committed before Gate 4.
4. **Dynamic Input Intake (Open-Ended Sources)**:
   - Accept any source (text, local file, Lark doc/Base, web link, Figma, etc.). If access/login/context is missing, **需求官 proactively asks the user**.
   - **Figma rule**: Prioritize `FIGMA_TOKEN` + Figma REST API for dimensions, layout, spacing, colors, strokes, and asset metadata (**never** print, log, or persist `FIGMA_TOKEN`); fall back to read-only browser only if REST API is insufficient or unavailable, stating the reason explicitly.

## 2. Role Contracts

- 需求官 (`requirement_officer`): [requirement-officer.md](./roles/requirement-officer.md)
- 技术官 (`tech_officer`): [tech-officer.md](./roles/tech-officer.md)
- 测试官 (`qa_officer`): [qa-officer.md](./roles/qa-officer.md)

## 3. Seven-Stage Workflow

Full transitions, stall detection, risk escalation, and official verification matrix:
[workflow-state-machine.md](./references/workflow-state-machine.md) | [collaboration-protocol.md](./references/collaboration-protocol.md) | [verification-matrix.md](./references/verification-matrix.md)

1. **Stage 0 — Preflight, Workspace & Intake**: Load `config/roles.json`, provision workspace (checking dirty state), acquire inputs, initialize `<run_dir>/meta.json`.
2. **Stage 1 — Requirement Analysis & Parameter Decision** (Owner: **需求官**):
   - **Check pluggable `doc_output_skill`**: If `roles.requirement_officer.doc_output_skill` is configured in `config/roles.json`, read that `SKILL.md` first and follow its rules for analyzing the codebase and producing the pure business requirement document (+ optional interactive HTML Demo) in `<run_dir>/`. Place internal delivery metadata (workspace, multi-repo table, difficulty & dynamic parameter selection, upfront risks, QA boundaries) in `<run_dir>/01-delivery-brief.md` ([template](./resources/templates/01-delivery-brief.md)) + `meta.json` so business docs remain clean for stakeholder/PM review. If `doc_output_skill` is empty, use bundled `<run_dir>/01-requirement-spec.md` ([template](./resources/templates/01-requirement-spec.md)).
   - Autonomously consult **技术官** (feasibility, impact, upfront technical risks) and **测试官** (boundaries, testability) — concurrently or sequentially — until spec is clear (with semantic stall detection).
   - **Optional `/grill-me`**: Skip if already clear; otherwise decide granularity autonomously and ask one unresolved business question (including prioritized `Qn` open questions from `doc_output_skill`) at a time with a recommendation — or keep unresolved `Qn` items for Gate 1 / PM sign-off.
   - **Dynamic parameter selection**: Rate requirement difficulty (`simple` / `standard` / `complex`) and select concrete models & CLI parameters for 技术官 and 测试官 from their `parameter_catalog`s in `config/roles.json` (unless `selection_mode` is `fixed`).
   - Update `meta.json` with Stage 1 output paths and dispatch decisions.
3. **Stage 2 — Gate 1: User Spec Review** (Owner: **User**):
   - Review Stage 1 outputs (`01-requirement-spec.md`, or `<business_doc>.md` + optional Demo + `01-delivery-brief.md`, including workspace mode, parameter choices, and surfaced technical risks). Loop back to Stage 1 on rejection; proceed on approval.
4. **Stage 3 — Parallel Design & Test Authoring** (Owners: **技术官** & **测试官**):
   - Dispatch both officers using stage-and-difficulty-matched parameters in 需求官's workspace, passing **minimal targeted file lists** and the approved Stage 1 spec outputs (`01-requirement-spec.md` or `<business_doc>.md` + `01-delivery-brief.md`). Split independent multi-repo edits per repo when safe to avoid monolithic long turns.
   - **Phased Session Reuse**: Record technical officer `session_id` and QA officer `thread_id` in `meta.json.cli_sessions`. Reuse `claude --resume` across Stage 3A -> 4 -> same-repo rework, and `codex exec resume` across Stage 3B -> Stage 5 incremental regression (sending incremental diffs/IDs only; reset cleanly when switching large repos or after major refactors).
   - **技术官** writes `<run_dir>/02-tech-design.md` ([template](./resources/templates/02-tech-design.md)) and proceeds directly to coding with build/test commands explicitly permitted (`--allowedTools` or `auto`/`bypassPermissions` in isolated workspaces — never blind-edit without compile/test capability).
   - **测试官** concurrently writes `<run_dir>/03-test-cases.md` ([template](./resources/templates/03-test-cases.md)), selecting official real-device/automated test methods per [verification-matrix.md](./references/verification-matrix.md).
   - **Risk Escalation**: If **技术官** discovers new significant risks during design/coding, pause affected changes and escalate `技术官 -> 需求官 -> User`.
5. **Stage 4 — Implementation & Self-Check** (Owner: **技术官**):
   - Complete implementation in the designated workspace (**never auto-commit**), run local build/lint/unit checks, and write `<run_dir>/04-implementation-report.md` ([template](./resources/templates/04-implementation-report.md)).
6. **Stage 5 — Gate 2: QA Test Acceptance** (Owner: **测试官**):
   - Execute `<run_dir>/03-test-cases.md` using official real-device / automated verification methods ([verification-matrix.md](./references/verification-matrix.md)) and write `<run_dir>/05-qa-acceptance-report.md` ([template](./resources/templates/05-qa-acceptance-report.md)).
   - Target-driven rework until tests pass (no fixed cap; escalate to user on semantic stall/oscillation/blocker/missing device).
7. **Stage 6 — Gate 3: Requirement & Functional Acceptance** (Owner: **需求官**):
   - Verify implemented behavior, business closure, and Figma/UI/Demo fidelity against the approved Stage 1 spec (`01-requirement-spec.md` or `<business_doc>.md` + Demo); write `<run_dir>/06-requirement-acceptance.md` ([template](./resources/templates/06-requirement-acceptance.md)).
   - On `FAIL`, route gaps back to 技术官 (syncing 测试官 if cases were missed) and re-verify via Gate 2 -> Gate 3.
8. **Stage 7 — Gate 4: Final User Acceptance, Commit & Cleanup** (Owner: **User** -> **需求官**):
   - Present all Conversation Artifacts (`01`–`06`) and per-repo code diffs to the user.
   - **Only after user confirms everything is good**: execute `git commit` per modified repository (merging/applying from isolated worktrees if used) and **clean up all newly created `git worktree`s and the isolated root directory**.
