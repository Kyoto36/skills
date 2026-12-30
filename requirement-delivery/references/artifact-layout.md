# Artifact Directory Layout (`<run_dir>` · `v1.2.0`)

单会话默认将交付产物与状态元数据存放在 `<artifact_dir>/requirement-delivery/<YYYYMMDD>-<feature-slug>/`；跨会话编排模式（如 Orca Bot 换会话接力）使用与单次会话解耦的稳定根目录 **`~/.local/state/requirement-delivery/<YYYYMMDD>-<feature-slug>/`**，均不污染目标代码仓库，且严禁将 `<run_dir>` 建在受限 bot home 目录（`~/.orca/bots/<bot>/`）下，避免 `_tmp/ro-views/` 或 `_tmp/shards/` 临时 git worktree 触发 bot home 边界违规。

## 目录结构

```text
<artifact_dir>/requirement-delivery/<YYYYMMDD>-<feature-slug>/
├── meta.json                      # 状态哨兵、工作区、模型决策、role_sessions 与临时路径登记
├── dispatch-history.jsonl         # 每次派发/升降档/违规审计留痕
├── task-graph.json                # [standard/complex] 任务级 DAG（由 scripts/task_graph.py 管理）
├── 01-requirement-spec.md         # [默认模式] 需求方案文档（Gate 1）
├── <需求名称>.md                   # [外挂模式] 基于定稿原型生成的人话业务文档
├── design-baseline.json           # [绘卷司] 既有项目视觉基线提取
├── design-preview/                # [绘卷司 / 外挂 Demo] 屏内纯净可交互原型（含 6 态 + 多语言切换壳）
├── 02a-design-spec.md             # [绘卷司] 交互与六态规范
├── 02b-design-tokens.json         # [绘卷司] 机器可读 Design Tokens 真源
├── 01-delivery-brief.md           # [外挂模式] 对内调度、精确模型与预消化代码包（Stage 7 清理）
├── 02-tech-design.md              # 工造司：技术设计（simple/feature_lite 并入 04）
├── 02d-interface-contract.md      # [跨端/前后端] 冻结接口契约锁
├── 03-test-cases.md               # 督察司：官方测试用例
├── 04-implementation-report.md    # 工造司：实现报告（多端分写 04-impl-<scope>.md）
├── 04r-code-review.md             # [御史司] 硬只读 Diff 审查报告
├── 05-qa-acceptance-report.md     # 督察司：官方验收报告（Gate 2）
├── 06-requirement-acceptance.md   # 筹谋司 & 绘卷司：业务与视觉走查验收报告（Gate 3）
├── evidence/                      # 随终态留存的真机/自动化验收截图（严禁指向 _tmp/）
└── _tmp/                          # 轻量临时目录（prompt / jsonl / snap / status / logs，Layer 3 清理）
```

> **重型缓存与候选包外置红线**：Python `venv`、Flutter/Gradle scratch、离线预构建候选包/拉取的设备 APK（`.apk` / `.ipa` / `.hap` / 固件 `.bin`）、raw `xcresult`/全量原始抓帧、设备恢复备份大包及大体积性能采样（`.pftrace` / `.pftrace.gz`）**严禁放入 `<run_dir>/_tmp/`、平铺在 `<run_dir>/` 根目录或建于 `/tmp/<随机目录>` / `/tmp/*derived-data*` 越狱路径**（避免状态目录膨胀至数 GB / 十万碎片文件或逃逸清理沙箱），一律落盘到 `/tmp/rd-scratch/<run_id>/` 并登记进 `meta.json.temp_paths`（`<run_dir>/_tmp/` 仅保留轻量路径、spec、审计快照 `*.snap.json` / `*-audit.json` 与 SHA-256 文本记录，禁止将 spec/快照/原始日志散落于 `<run_dir>/` 根目录）；**严禁任何会话或 Worker 执行 `rm -rf /tmp/rd-scratch`（删除共享根目录会瞬间炸毁其他并发需求的在途编译与 `DerivedData`）**，所有临时工具/包/缓存必须隔离在 `/tmp/rd-scratch/<run_id>/<subdir>/`，且仅允许删除自身子目录或由 `cleanup_run.py --run-dir <run_dir>` 定点回收；同一需求多轮离线打候选包时，优先原地复用同一构建副本目录与固定 iOS `-derivedDataPath`（如 `/tmp/rd-scratch/<run_id>/ios-dd`，严禁每轮新建 `ios-dd-v2`/`v5`/`v6` 堆出数十 GB，严禁在 `/tmp` 根目录散落 `finalipa.*` 等解包目录，解包校验完立即删除），或新轮验包通过后即回收上一轮整仓副本与复用目录内历史叠加候选包（`.apk`/`.ipa`/`.hap` 及 `.app` 目录包，至多保留最新 1 份）；任务进入 **`paused` 或 Phase 切换**前亦须运行 `cleanup_run.py --run-dir <run_dir> --prune-scratch-keep 1 --apply` 安全剪枝历史重型副本、冗余 DerivedData 与旧候选包（自动保护最新 1 份、`meta.json` 引用的当前包、增量编译缓存与轻量 QA 日志，不触碰进行中需求的 `_tmp/`）。Stage 7 收尾（含仅调查/纯真机测速结案）统一先将 `meta.json.current_stage` 置为规范字符串 `"completed"` / `"aborted"`，再调用 `python3 <skill_dir>/scripts/cleanup_run.py --run-dir <run_dir> --stage7 --apply` 执行安全清理（自动跳过非空 worktree、清理根目录过程文档/Stage 1 调研与子报告 `01-stage1-investigation.md` & `01-impact-analysis.md` & `01a-*.md` & `01-*-plan.md` & 多模块 `03a-*-merge/build.md` & `04a/04ra-*.md`/遗留审计与预检快照、`*.start`/`*.receipt` 及 `.pftrace`/`.pftrace.gz`/`.log` 抓包日志，仅回收 `/tmp/rd-scratch/` 内路径与超 24h 根目录游离散落文件，并在 `evidence/` 已有同级提取截图时全量回收误放的冗余 `.xcresult` 原始包、`attention_runs` 量化暴露越狱 `out_of_jail_temp_paths`、`stray_tmp_derived_data` 与大体积证据日志/原始包，严格保留 `meta.json`、`evidence/` 截图、`06-summary.md`、`07-final-delivery-report.md`、`01-requirement-spec.md` 与定稿方案文档）；当长期保留的 combo/shard Worktree 内产生 GB 级可再生构建缓存（`build`/`.gradle`/`.dart_tool`/`DerivedData`/`target`）且无活跃编译进程时，可显式追加 `--clean-build-caches --apply` 安全清缓存（自动校验零 Git 跟踪文件，不动源码）。`combo_workspace.py create` 默认自动透传宿主仓已存在且被 `.gitignore` 忽略的本地构建配置与软链（`local.properties` / `keystore.properties` / `key.properties` / `ohos/local.properties` / `.flutter-sdk`，可用 `--copy-ignored` 追加），避免重复手工拷贝或重建构建脚手架。

## `meta.json` Schema (`v1.0.0`)

```json
{
  "schema_version": "1.0.0",
  "run_id": "20261205-example-feature",
  "feature_name": "示例需求名称",
  "scenario_type": "feature",
  "current_stage": "stage_1_analysis",
  "paused_from_stage": null,
  "paused_reason": null,
  "orchestration": {
    "orca_item_number": null,
    "active_chat_id": null,
    "handed_off_from_chat_id": null
  },
  "stage_summary": {
    "completed_items": [],
    "confirmed_decisions": [],
    "pending_confirmations": [],
    "next_action_after_resume": ""
  },
  "phases": [],
  "workspace": {
    "layout_type": "multi_repo",
    "root_path": "/path/to/workspace",
    "mode": "default",
    "isolated_root_path": null,
    "needs_cleanup": false,
    "baseline_dirty_files": [],
    "repos": [
      {
        "name": "app-client",
        "original_path": "/path/to/workspace/app-client",
        "isolated_path": null,
        "base_branch": "main",
        "isolated_branch": null,
        "readonly_deps": [],
        "dirty_detected_at_start": false,
        "included_in_isolation": false
      }
    ]
  },
  "dispatch_decisions": {
    "difficulty": "standard",
    "design_officer": { "binding_type": "cli_tool", "provider": "agy", "selected_model": "gemini-4-neon-high", "effort": "high", "rationale": "" },
    "tech_officer":   { "binding_type": "cli_tool", "provider": "claude", "selected_model": "claude-sonnet-5-5", "effort": "high", "rationale": "" },
    "review_officer": { "binding_type": "cli_tool", "provider": "claude", "selected_model": "claude-sonnet-5-5", "effort": "medium", "readonly": true, "rationale": "" },
    "qa_officer":     { "binding_type": "cli_tool", "provider": "codex", "selected_model": "gpt-6.2-sol", "effort": "medium", "sandbox_by_scope": { "android": "workspace-write" }, "rationale": "" }
  },
  "gates": {
    "gate_1_user_spec_review": "pending",
    "gate_1_5_design_review": "not_applicable",
    "gate_2_qa_acceptance": "pending",
    "gate_3_requirement_acceptance": "pending",
    "gate_4_user_final_acceptance": "pending"
  },
  "inputs": { "sources": [], "figma_urls": [], "doc_output_skill": "", "approved_spec": null },
  "verification": {
    "automation": { "status": "pending", "evidence": [] },
    "device": { "status": "pending", "evidence": [] },
    "live_api": { "status": "not_applicable", "evidence": [] },
    "items": [],
    "user_acceptance": []
  },
  "role_sessions": {
    "tech_officer": {
      "default": {
        "binding_type": "cli_tool",
        "provider": "claude",
        "session_ref": null,
        "heavy_cycles": 0,
        "light_turns": 0,
        "peak_context_tokens": 0,
        "cumulative_cache_read": 0
      }
    }
  },
  "rework_history": [],
  "escalations": [],
  "temp_paths": [],
  "cleanup_summary": null
}
```

### 终验索引

枢密司在清理前把每个交付工单、AC 或用例登记到 `verification.items`，与 `05`、`06` 及本次清单逐项核对。例：

```json
{"id":"AC-01","result":"PASS","evidence":["evidence/android/AC-01.png"],"revisions":[{"repo":"android","commit":"<实际提交 SHA>"}],"accepted_pending":null}
```

未提交时以 `{"repo":"android","state":"local_uncommitted"}` 登记。仍待验的条目保留 `PENDING`，在 `accepted_pending` 中写明用户确认的具体范围和确认依据。纯文档或设计交付的 `revisions` 可为空，证据引用实际保留的定稿文档、设计产物或已确认的原稿链接。清理后索引中的每个本地相对路径仍应可打开。

### 跨会话接力字段说明（可选，向下兼容 `v1.0.0`）

- `orchestration`：跨会话编排宿主使用。`orca_item_number` 关联主交付事项；`active_chat_id` 作为当前唯一写者会话租约；`handed_off_from_chat_id` 记录上一棒会话 ID。
- `paused_reason` & `stage_summary`：在 Gate 暂停或换会话接力前写入精简已完成项、已确认决策、待确认项与下一步动作，确保新会话无需通读全部历史报告即可精准恢复。
- **`meta.json` 规范字段与轻量指针红线（防主控唤醒反复烧 Token）**：所有 `meta.json` 必须写入规范**字符串**字段 `current_stage`（如 `"completed"` / `"aborted"`；严禁用整数如 `6` 或 `stage` / `status` 替代，否则触发 `cleanup_run.py` 的 `meta_schema_drift` 告警且无法被终态 GC 识别）；体积目标保持 **`< 12 KB`**（`cleanup_run.py` 超过 `16 KB` 自动告警并定位 `meta_top_keys`）。多 Phase/多小轮交付在每完成 1 个 Phase 切棒或完成子轮次验证后，将已完成轮次的中间 `dispatch` / `snapshot` / 过程检查与历史 `role_sessions` 折叠归档至 `<run_dir>/phase-history/<phase>.json`，`meta.json` 仅保留当前活跃 Phase 索引、1 行结论摘要与归档指针，严禁把数十条过程检查记录永久内联在 `meta.json` 中。
- `role_sessions` 中 `binding_type = "prompt_role"` 的 `session_ref` 仅在原宿主会话内有效；跨会话接力若需继续调用该角色，直接新开子代理并注入固定前缀 + `stage_summary`，不尝试跨会话 `send_message`。
