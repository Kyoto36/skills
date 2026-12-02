# Artifact Directory Layout (Conversation Artifacts)

每次执行 `requirement-delivery`，所有交付文档与流程元数据统一保存在 **Conversation Artifacts 目录** 下，不污染目标代码仓库。

## 目录结构

```text
<artifact_dir>/
└── requirement-delivery/
    └── <YYYYMMDD>-<feature-slug>/
        ├── meta.json                      # 工作区、调度参数、阶段状态与返工记录
        ├── 01-requirement-spec.md         # [默认模式] 需求官：需求方案文档（Gate 1）
        ├── <需求名称>.md                   # [外挂 doc_output_skill 模式] 纯业务需求文档
        ├── <需求名称>-demo.html            # [外挂 doc_output_skill 模式，有界面变化时] 交互 Demo
        ├── 01-delivery-brief.md           # [外挂 doc_output_skill 模式] 对内研发调度简报（Gate 1）
        ├── 02-tech-design.md              # 技术官：技术设计文档
        ├── 03-test-cases.md               # 测试官：官方真机/自动化测试用例文档
        ├── 04-implementation-report.md    # 技术官：实现与自测报告（uncommitted 状态）
        ├── 05-qa-acceptance-report.md     # 测试官：官方验收报告（Gate 2）
        └── 06-requirement-acceptance.md   # 需求官：需求功能验收报告与收尾清单（Gate 3）
```

## `meta.json` 结构示例

```json
{
  "run_id": "20261201-example-feature",
  "feature_name": "示例需求名称",
  "current_stage": "stage_1_analysis",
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
      "session_id": null,
      "scope": "",
      "turn_count": 0
    },
    "qa_officer": {
      "thread_id": null,
      "scope": "",
      "turn_count": 0
    }
  },
  "rework_history": [],
  "escalations": []
}
```
