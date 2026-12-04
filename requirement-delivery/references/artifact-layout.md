# Artifact Directory Layout (`<artifact_dir>/requirement-delivery/`)

所有交付产物与状态元数据均存放在 Conversation Artifacts 目录下，不污染目标代码仓库。

## 目录结构

```text
<artifact_dir>/requirement-delivery/<YYYYMMDD>-<feature-slug>/
├── meta.json                      # 状态哨兵、工作区、参数、cli_sessions 与临时路径登记
├── dispatch-history.jsonl         # 调度器留存每次 CLI 调用的轻量元数据
├── 01-requirement-spec.md         # [默认模式] 需求方案文档（Gate 1）
├── <需求名称>.md                   # [外挂模式] 基于定稿 Demo 生成的人话业务文档
├── <需求名称>-demo/                # [外挂模式且有 UI 变化] 交互 Demo（或单文件 .html）
├── 01-delivery-brief.md           # [外挂模式] 对内研发调度与工程执行口径简报（Gate 1）
├── 02-tech-design.md              # 工造司：技术设计（simple 快车道并入 04）
├── 03-test-cases.md               # 督察司：官方测试用例（simple 快车道并入 05）
├── 04-implementation-report.md    # 工造司：实现与自测报告（多端并行时分写 04-impl-<scope>.md）
├── 05-qa-acceptance-report.md     # 督察司：官方验收报告（Gate 2）
├── 06-requirement-acceptance.md   # 筹谋司：业务/视觉验收报告与清理清单（Gate 3）
├── evidence/                      # [按需] 需随终态留存的验收截图（终态报告链接不得指向 _tmp/）
└── _tmp/                          # 统一临时目录（prompt/jsonl日志/PID/过程截图，Layer 3 一并清）
```

## 产物生命周期矩阵

三层清理与 `aborted` 执行细则见 [workflow-state-machine.md](./workflow-state-machine.md#4-会话粘性pausedaborted-与三层清理ssot)。

| 类别 | 包含内容 | Gate 4 提交后 / `aborted` 动作 |
| :--- | :--- | :--- |
| **Layer 1 隔离工作区** | 新建 `git worktree`、临时分支、`<isolated_root>` | 自动清理 |
| **Layer 2 外部临时路径** | `meta.json.temp_paths` 仅记 `<run_dir>` **外部**路径（`/tmp/...`、`scratch/` 等） | 自动清理 |
| **Layer 3 过程性文档** | `<run_dir>/` 下 `01-delivery-brief.md`、`02`–`06`、`*-走查记录.md`、`*-问题清单.md` 与 `_tmp/`（含旧 `prompts/`/`logs/`/`screenshots/`） | 自动清理 |
| **终态保留产物** | 最终业务文档 `<需求名称>.md` + Demo（或 `01-requirement-spec.md`）、终态 `meta.json`、`dispatch-history.jsonl` | 保留（哨兵解锁会话） |

## `meta.json` Schema 示例

```json
{
  "run_id": "20261201-example-feature",
  "feature_name": "示例需求名称",
  "scenario_type": "feature",
  "current_stage": "stage_1_analysis",
  "paused_from_stage": null,
  "phases": [],
  "workspace": {
    "layout_type": "multi_repo",
    "root_path": "/path/to/workspace",
    "mode": "default",
    "isolated_root_path": null,
    "needs_cleanup": false,
    "repos": [
      {
        "name": "app-client",
        "original_path": "/path/to/workspace/app-client",
        "isolated_path": null,
        "base_branch": "main",
        "isolated_branch": null,
        "dirty_detected_at_start": false,
        "included_in_isolation": false
      }
    ]
  },
  "dispatch_decisions": {
    "difficulty": "standard",
    "tech_officer": { "binding_type": "cli_tool", "selected_model": "sonnet", "selected_params": {}, "rationale": "" },
    "qa_officer": { "binding_type": "cli_tool", "selected_model": "default", "selected_params": { "sandbox_by_scope": { "android": "workspace-write" } }, "rationale": "" }
  },
  "gates": {
    "gate_1_user_spec_review": "pending",
    "gate_2_qa_acceptance": "pending",
    "gate_3_requirement_acceptance": "pending",
    "gate_4_user_final_acceptance": "pending"
  },
  "inputs": { "sources": [], "figma_urls": [], "doc_output_skill": "", "approved_spec": null },
  "verification": {
    "automation": { "status": "pending", "evidence": [] },
    "device": { "status": "pending", "evidence": [] },
    "live_api": { "status": "not_applicable", "evidence": [] },
    "user_acceptance": []
  },
  "cli_sessions": {
    "tech_officer": { "default": { "session_id": null, "turn_count": 0 } },
    "qa_officer": { "default": { "thread_id": null, "turn_count": 0 } }
  },
  "rework_history": [],
  "escalations": [],
  "temp_paths": [],
  "cleanup_summary": null
}
```

仅在修订替换旧 AC 时填写 `inputs.approved_spec`，包含生效文件、版本及被替换的 AC ID。验收证据摘要保留用例 ID、环境、结果和必要的测量值，便于清除临时日志后复盘。流程终态 `current_stage` 与分项实测状态分别读取。
