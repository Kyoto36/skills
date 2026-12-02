---
name: requirement-delivery
description: >-
  EXPLICIT INVOCATION ONLY for new runs — do NOT auto-trigger for normal
  coding, feature requests, doc reading, or Figma tasks. Activate ONLY when the
  user explicitly asks to use `requirement-delivery` (or the 需求官/技术官/测试官
  tri-role workflow), OR automatically continue whenever the current
  conversation already has an active (non-`completed`, non-`aborted`, non-`paused`)
  `<artifact_dir>/requirement-delivery/*/meta.json` (or when resuming a `paused` run).
  Orchestrates end-to-end tri-role requirement analysis, dynamic model/CLI
  selection, user spec review, implementation, real-device QA & product
  acceptance, and post-approval git commit + cleanup.
---

# Requirement Delivery (`requirement-delivery`)

> **Trigger Rule**: Do NOT auto-start a new run unless explicitly requested. **However, once a run has started in this conversation, stay locked inside this workflow until Stage 7 marks `meta.json` `completed` or the user explicitly cancels (`aborted`).**

Coordinate a 7-stage delivery pipeline across three user-designated roles:
**需求官** (`requirement_officer`), **技术官** (`tech_officer`), and **测试官** (`qa_officer`).

## 0. Sticky Active Session & Anti-Bypass Iron Law

Before handling ANY follow-up user message in a conversation:
1. **Check active run state**: Look for `<artifact_dir>/requirement-delivery/*/meta.json` whose `current_stage` is NOT `"completed"`, NOT `"aborted"`, and NOT `"paused"`.
2. **Enforce workflow lock**: While an active run exists (even if the user does not repeat `requirement-delivery`, or after `/compact`):
   - **NEVER** drop out of the tri-role workflow to "just edit code directly".
   - **NEVER** let the main orchestrator or **需求官** directly write/modify business source code or bypass **技术官** / **测试官**.
   - Route the user's message strictly through the state machine (`Gate 1` approval -> Stage 3 or close if `spec_only`; revision -> Stage 1; bugfix/follow-up code change -> Stage 4 via **技术官** + Stage 5 via **测试官**; user asks to pause while waiting externally -> set `paused_from_stage` & `current_stage = "paused"`; explicit cancellation -> confirm discard & run 3-layer cleanup -> set `current_stage = "aborted"`).
   - If a run is `"paused"`, unrelated turns stay unlocked; when the user asks to resume it, restore `paused_from_stage` and continue inside the workflow.
   - Reuse recorded `cli_sessions` (`claude --resume` / `codex exec resume`) where appropriate instead of skipping officers.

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

Full transitions, scenario profiles, stall detection, risk escalation, and official verification matrix:
[scenario-profiles.md](./references/scenario-profiles.md) | [workflow-state-machine.md](./references/workflow-state-machine.md) | [collaboration-protocol.md](./references/collaboration-protocol.md) | [verification-matrix.md](./references/verification-matrix.md)

1. **Stage 0 — Preflight, Scenario Classification, Workspace & Intake**: Load `config/roles.json`, classify `scenario_type` (`feature` | `bugfix` | `tech_refactor` | `cross_platform_sync` | `spec_only`) per [scenario-profiles.md](./references/scenario-profiles.md), provision workspace (checking dirty state), acquire inputs, initialize `<run_dir>/meta.json`.
2. **Stage 1 — Requirement Analysis & Parameter Decision** (Owner: **需求官** / **技术官** for `bugfix` & `tech_refactor`):
   - **Scenario-aware `doc_output_skill` & Demo-driven human-readable final doc**: For `bugfix` and `tech_refactor`, **auto-skip `doc_output_skill` & HTML Demo** and produce a concise root-cause/fix or refactor brief instead. For `feature` / `spec_only` (and `cross_platform_sync` when UI/copy changes), if `roles.requirement_officer.doc_output_skill` is configured, read both its `SKILL.md` and `examples/` first. Whenever UI/interaction changes exist, **finalize the interactive Demo first and generate the human-readable business doc directly from the Demo** (strictly matching `doc_output_skill` format: conclusion-first, exact copy diffs, visually verifiable AC, **zero hex color codes / pixel specs / HTTP codes / algorithm jargon / verbose state truth tables**). Preserve 100% of the stripped engineering execution specs (exact colors/layout, validation order, HTTP/error codes, edge truth tables, cross-platform contracts, target code file/line numbers) alongside `workspace`, parameters, and upfront risks inside `<run_dir>/01-delivery-brief.md` ([template](./resources/templates/01-delivery-brief.md)) + `meta.json` so 技术官 & 测试官 lose zero precision. Otherwise use `<run_dir>/01-requirement-spec.md` ([template](./resources/templates/01-requirement-spec.md)).
   - For `cross_platform_sync`, designate a **Source of Truth** and output a **Cross-Platform Contract Alignment Matrix**.
   - Consult **技术官** / **测试官** **only when genuine architectural uncertainty or complex boundary ambiguity exists** (except `bugfix`/`tech_refactor` where **技术官** leads root-cause/refactor scoping upfront).
   - **Optional `/grill-me`**: Skip if already clear; otherwise decide granularity autonomously and ask one unresolved business question (including prioritized `Qn` open questions from `doc_output_skill`) at a time with a recommendation — or keep unresolved `Qn` items for Gate 1 / PM sign-off.
   - **Dynamic parameter, Fast-Track & Phases decision**: Rate requirement difficulty (`simple` / `standard` / `complex`). If `simple` and `workflow.fast_track_for_simple.enabled` is true, propose **Fast-Track** at Gate 1. For huge 4–6+ repo tasks, propose splitting into independent `phases`. Select concrete models & CLI parameters for 技术官 and 测试官 from `parameter_catalog`s.
   - Update `meta.json` with Stage 1 output paths, `scenario_type`, optional `phases`, and dispatch decisions.
3. **Stage 2 — Gate 1: User Spec Review** (Owner: **User**):
   - Review Stage 1 outputs (`01-requirement-spec.md`, or `<business_doc>.md` + optional Demo + `01-delivery-brief.md`, including `scenario_type`, workspace mode, Fast-Track / Phases if applicable, parameter choices, and surfaced technical risks). Loop back to Stage 1 on rejection; if `spec_only`, clean Stage 1 temp paths, retain business doc/Demo, and mark `meta.json` `completed` on approval; otherwise proceed (or pause to `"paused"` if waiting on external PM sign-off).
4. **Stage 3 — Parallel Design & Test Authoring** (Owners: **技术官** & **测试官**):
   - Dispatch officers using stage-and-difficulty-matched parameters in 需求官's workspace, passing `01-delivery-brief.md` (carrying full engineering execution specs + **exact file paths + line numbers already located in Stage 1**) and the approved business spec outputs (`01-requirement-spec.md` or `<business_doc>.md`), so 技术官 (`02-tech-design.md`) and 测试官 (`03-test-cases.md`) operate at full engineering precision without re-scanning repos. Split independent multi-repo edits per repo when safe.
   - **Phased Session Reuse (keyed per repo/scope)**: Record technical officer `session_id` and QA officer `thread_id` per scope inside `meta.json.cli_sessions`. Reuse `claude --resume` across Stage 3A -> 4 -> same-repo rework, and `cd <workspace_dir> && codex exec resume <thread_id> --skip-git-repo-check --json` across Stage 3B -> Stage 5 incremental regression (sending incremental diffs/IDs only; reset cleanly when switching large repos or after major refactors).
   - **技术官** writes `<run_dir>/02-tech-design.md` ([template](./resources/templates/02-tech-design.md)) (or inlines a 5-line design note into `04-implementation-report.md` under `simple` Fast-Track) and proceeds directly to coding with build/test commands explicitly permitted (`--allowedTools` or `auto`/`bypassPermissions` in isolated workspaces — never blind-edit without compile/test capability).
   - **测试官** concurrently writes `<run_dir>/03-test-cases.md` ([template](./resources/templates/03-test-cases.md)) (or merges with Stage 5 under `simple` Fast-Track), selecting official real-device/automated test methods per [verification-matrix.md](./references/verification-matrix.md).
   - **Risk Escalation**: If **技术官** discovers new significant risks during design/coding, pause affected changes and escalate `技术官 -> 需求官 -> User`.
5. **Stage 4 — Implementation & Self-Check** (Owner: **技术官**):
   - Complete implementation in the designated workspace (**never auto-commit**), run local build/lint/unit checks, and write `<run_dir>/04-implementation-report.md` ([template](./resources/templates/04-implementation-report.md)).
6. **Stage 5 — Gate 2: QA Test Acceptance** (Owner: **测试官**):
   - Execute `<run_dir>/03-test-cases.md` using official real-device / automated verification methods ([verification-matrix.md](./references/verification-matrix.md)) and write `<run_dir>/05-qa-acceptance-report.md` ([template](./resources/templates/05-qa-acceptance-report.md)).
   - Target-driven rework until tests pass (no fixed cap; escalate to user on semantic stall/oscillation/blocker/missing device).
7. **Stage 6 — Gate 3: Requirement & Functional Acceptance** (Owner: **需求官**):
   - Verify implemented behavior, business closure, and Figma/UI/Demo fidelity against the approved Stage 1 spec (`01-requirement-spec.md` or `<business_doc>.md` + Demo); write `<run_dir>/06-requirement-acceptance.md` ([template](./resources/templates/06-requirement-acceptance.md)).
   - **Sync Demo & regenerate final doc on rule changes**: If dev/device review altered UI rules or copy, update the Demo first and regenerate the clean, human-readable business doc from the finalized Demo before Gate 4 retention.
   - On `FAIL`, route gaps back to 技术官 (syncing 测试官 if cases were missed) and re-verify via Gate 2 -> Gate 3.
8. **Stage 7 — Gate 4: Final User Acceptance, Commit & 3-Layer Cleanup** (Owner: **User** -> **需求官**):
   - Present all Conversation Artifacts (`01`–`06`), per-repo code diffs, and the explicit 3-layer cleanup checklist in `06-requirement-acceptance.md` to the user.
   - **Only after user confirms everything is good**:
     1. Execute `git commit` per modified repository (if merging an isolated branch hits a conflict, pause and ask user to resolve before deleting any isolated worktree).
     2. Execute **3-Layer Cleanup** per `workflow.cleanup_policy` (same cleanup applies on user-confirmed `aborted` cancellation after confirming discard of uncommitted edits):
        - **Layer 1 (Isolated workspaces)**: Remove all newly created `git worktree`s, temporary isolated branches (after merge), and `<isolated_root>`.
        - **Layer 2 (Temp/scratch paths)**: Remove all paths registered in `meta.json.temp_paths` (e.g., `/tmp/...` build copies/APKs/logs, `<artifact_dir>/scratch/` prompt files, intermediate screenshots/scripts).
        - **Layer 3 (Process-only docs)**: Remove intermediate process files inside `<run_dir>/` (`01-delivery-brief.md`, `02-tech-design.md`, `03-test-cases.md`, `04-implementation-report.md`, `05-qa-acceptance-report.md`, `06-requirement-acceptance.md`, `*-走查记录.md`, `*-问题清单.md`, and temp subdirs `prompts/`/`logs/`/`screenshots/`), while retaining final business deliverables (`<需求名称>.md` + optional `<需求名称>-demo/` or `<需求名称>-demo.html` when `keep_final_business_docs: true`, or `01-requirement-spec.md` unless user wants it removed too).
     3. Verify clean `git status` across all touched repos, record `cleanup_summary` in `meta.json`, and set `meta.json.current_stage = "completed"` to unlock the conversation session.
