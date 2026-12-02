# Artifact Directory Layout (Conversation Artifacts)

每次执行 `requirement-delivery`，所有交付文档与流程元数据统一保存在 **Conversation Artifacts 目录** 下，不污染目标代码仓库。

## 目录结构

```text
<artifact_dir>/
└── requirement-delivery/
    └── <YYYYMMDD>-<feature-slug>/
        ├── meta.json                      # 工作区、调度参数、阶段状态与返工记录
        ├── 01-requirement-spec.md         # [默认模式] 需求官：需求方案文档（Gate 1）
        ├── <需求名称>.md                   # [外挂 doc_output_skill 模式] 基于定稿 Demo 生成的人话业务文档
        ├── <需求名称>-demo/                # [外挂 doc_output_skill 模式，有界面变化时] 交互 Demo（或单文件 <需求名称>-demo.html）
        ├── 01-delivery-brief.md           # [外挂 doc_output_skill 模式] 对内研发调度简报（Gate 1）
        ├── 02-tech-design.md              # 技术官：技术设计文档
        ├── 03-test-cases.md               # 测试官：官方真机/自动化测试用例文档
        ├── 04-implementation-report.md    # 技术官：实现与自测报告（uncommitted 状态）
        ├── 05-qa-acceptance-report.md     # 测试官：官方验收报告（Gate 2）
        └── 06-requirement-acceptance.md   # 需求官：需求功能验收报告与收尾清单（Gate 3）
```

## 产物生命周期与闭环三层清理（Gate 4 `git commit` 确认后执行）

| 层级 | 清理范围 | 终验提交后动作 (`cleanup_policy`) |
| :--- | :--- | :--- |
| **Layer 1：隔离工作区** | 全部新建的 `git worktree`、合入后的临时隔离分支、`<isolated_root>` | **自动清理**（`cleanup_isolated_workspace: true`） |
| **Layer 2：外部临时路径** | 登记在 `meta.json.temp_paths` 中的 `/tmp/...`（构建副本/APK/日志）、`<artifact_dir>/scratch/` prompt/脚本、过程截图 | **自动清理**（`cleanup_temp_paths: true`） |
| **Layer 3：过程性文档** | `<run_dir>/` 内的 `01-delivery-brief.md`、`02`–`06` 报告、`*-走查记录.md`、`*-问题清单.md` 及临时子目录（`prompts/`、`logs/`、`screenshots/`） | **自动清理**（`cleanup_process_docs: true`） |
| **保留产物（默认）** | 外挂模式产出的最终业务需求文档 `<需求名称>.md` + `<需求名称>-demo/`（或 `<需求名称>-demo.html`）（或按需保留 `01-requirement-spec.md`），以及标记 `current_stage: "completed"` 的 `meta.json` | **保留**（`meta.json` 作为解锁会话状态哨兵；`keep_final_business_docs: true`） |
| **异常中止 (`aborted`)** | 任一阶段取消流程时，按用户确认丢弃未提交改动后，同样清理 Layer 1–3，并将 `meta.json` 置为 `"aborted"` | **闭环清理并解锁会话** |

## `meta.json` 结构示例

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
    "tech_officer": {
      "binding_type": "cli_tool",
      "selected_model": "gpt-5.4",
      "selected_params": {
        "reasoning_effort": "high",
        "sandbox": "workspace-write"
      },
      "rationale": "涉及跨模块状态改造，需较高推理深度"
    },
    "qa_officer": {
      "binding_type": "cli_tool",
      "selected_model": "sonnet",
      "selected_params": {
        "effort": "medium",
        "permission_mode": "acceptEdits"
      },
      "rationale": "常规前后端联调及真机回归"
    }
  },
  "gates": {
    "gate_1_user_spec_review": "pending",
    "gate_2_qa_acceptance": "pending",
    "gate_3_requirement_acceptance": "pending",
    "gate_4_user_final_acceptance": "pending"
  },
  "inputs": {
    "sources": [],
    "figma_urls": [],
    "doc_output_skill": ""
  },
  "cli_sessions": {
    "tech_officer": {
      "default": {
        "session_id": null,
        "turn_count": 0
      }
    },
    "qa_officer": {
      "default": {
        "thread_id": null,
        "turn_count": 0
      }
    }
  },
  "rework_history": [],
  "escalations": [],
  "temp_paths": [],
  "cleanup_summary": null
}
```
