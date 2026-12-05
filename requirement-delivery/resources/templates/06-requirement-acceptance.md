# 06 需求功能与视觉验收报告

- **Run ID**: `<run_id>` | **筹谋司**: `<requirement_officer>` | **绘卷司** *(如有 UI)*: `<design_officer_or_na>`
- **验收结论**: `PASS` / `FAIL` / `ESCALATED`

## 1. 验收标准 (AC) 逐条核验

| AC | 需求描述 | 核验方式 | 实测表现与证据 | 结论 |
| :--- | :--- | :--- | :--- | :--- |
| AC-01 | | | | PASS / FAIL |

## 2. 业务闭环与视觉还原走查（06b Design QA）

- **业务场景闭环**:
- **设计还原度**（对照 `design-preview/` / `02b-design-tokens.json` / Figma 与 `evidence/` 真机截图；含六态与多语言长文案检查）:
- **Demo / 业务文档同步状态**（如有中途微调，确认已先改 Demo 并重新生成干净业务文档）:

## 3. 发现偏差与路由（FAIL 时必填）

| 问题 ID | 关联 AC | 偏差描述 | 路由（工造司修复 / 督察司补用例） |
| :--- | :--- | :--- | :--- |
| REQ-GAP-01 | | | |

## 4. 交付用户终验与收尾清理清单

- **全链路产物目录**: `<run_dir>`
- **待用户终验确认后执行的收尾动作**:
  - [ ] 仅按明确的提交授权逐仓执行 `git commit`（列出仓库、目标分支与提交范围：`<repo -> branch: files>`）
  - [ ] 在 `meta.json.verification.items` 中逐项核对工单/用例、结论、保留证据、实际提交或未提交状态、接受待验的范围与确认。打开证据，确认清理后仍可访问。
  - [ ] **Layer 1 清理隔离工作区**：核对分片成果已整合或已获丢弃授权，再移除本次新建 `git worktree`、临时隔离分支及隔离根目录（`<isolated_root_or_none>`）
  - [ ] **Layer 2 清理外部临时文件**：删除 `meta.json.temp_paths` 中的 `/tmp/...`、`scratch/` 等路径（`<paths_or_none>`）
  - [ ] **Layer 3 清理过程性文档**：删除 `<run_dir>/` 下过程文件（`01-delivery-brief.md`、`02`–`06`、`04r`、`task-graph.json` 及 `_tmp/`）
  - [ ] **保留归档并解锁会话**：保留最终业务文档/原型（`<kept_docs>`）、`evidence/`、`meta.json` (`completed`) 与 `dispatch-history.jsonl`
