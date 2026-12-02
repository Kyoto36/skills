# 06 需求功能验收报告

- **Run ID**: `<run_id>` | **需求官**: `<requirement_officer>` | **验收轮次**: `1`
- **验收结论**: `PASS` / `FAIL` / `ESCALATED`

## 1. 验收标准 (AC) 逐条核验

| AC | 需求描述 | 核验方式 | 实测表现与证据 | 结论 |
| :--- | :--- | :--- | :--- | :--- |
| AC-01 | | | | PASS / FAIL |

## 2. 业务闭环与真机 / Figma 还原核对

- **业务场景闭环**:
- **视觉与交互还原度（对照 Figma / 真机实测）**:

## 3. 发现偏差与路由（FAIL 时必填）

| 问题 ID | 关联 AC | 偏差描述 | 路由（技术官修复 / 测试官补用例） |
| :--- | :--- | :--- | :--- |
| REQ-GAP-01 | | | |

## 4. 交付用户终验与收尾清理清单

- **全链路产物目录**: `<run_dir>`
- **待用户终验确认后执行的收尾动作**:
  - [ ] 逐仓执行 `git commit`（列出仓库、目标分支与提交范围：`<repo -> branch: files>`）
  - [ ] **Layer 1 清理隔离工作区**：移除全部新建 `git worktree`、临时隔离分支及隔离根目录（`<isolated_root_or_none>`）
  - [ ] **Layer 2 清理外部临时文件**：删除 `meta.json.temp_paths` 中的 `/tmp/...`、`scratch/`、prompt/截图/构建副本（列出实际路径：`<paths_or_none>`）
  - [ ] **Layer 3 清理过程性文档**：删除 `<run_dir>/` 内的过程文件（`01-delivery-brief.md`、`02`–`06` 及 `prompts/`、`logs/`、`screenshots/` 等临时子目录）
  - [ ] **保留归档并解锁会话**：保留最终业务需求文档/Demo（`<kept_docs>`），并将 `meta.json` 标记为 `current_stage: "completed"`
