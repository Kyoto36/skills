# CLI Runtime Guide (`v1.2.0` · 按需加载)

仅当 `config/roles.json` 中存在 `binding_type == "cli_tool"` 的角色时由主控加载。**严禁手拼裸 `claude -p`、`codex exec` 或 `agy -p` 命令**，也严禁用 `schedule` 定时轮询。

## 1. 引擎适配与实测避坑（由 `scripts/adapters/` 自动封装）

| Provider | 默认加速与省流策略 | 只读角色 (`readonly=true`) 硬隔离 | 关键实测语法与坑点 |
| :--- | :--- | :--- | :--- |
| **`claude`** | 有 Token 时 `--bare --system-prompt-snapshot on`（跳过 Hook/LSP/插件；**工具集被钉死为 `Bash,Edit,Read`，`--tools` 只能收窄不能扩展**，故无 `Write/Grep/Glob`，新建文件用 `cat > <path> <<'EOF'`、搜索用 `rg`）；无 Token 回退标准模式并用 `--tools Bash,Edit,Read,Write,Grep,Glob` 裁掉 `Task/Cron*/Workflow` 等无关工具；`--max-steps > 0` 时透传 `--max-turns <max_steps>` 作软上限，同时将进程组 `SIGTERM` 兜底硬刹放宽到 `max(max_steps+20, int(max_steps*1.25))`（让 Claude 优先借 `--max-turns` 优雅输出 `result` 与真实 `usage`，强杀时仍从 `assistant.message.usage` 兜底恢复 `usage_partial: true`） | `--restricted --permission-prompts none --tools Read,Grep,Glob,Bash` + 只读 `--allowedTools`（`git diff/show/status/log/branch/blame`、`rg`、`grep`、`cat`、`head`、`tail`、`ls`、`cmp`、`diff`、`jq`、`stat` 等；**不含 `find`**，`-delete`/`-exec` 会让它变成写工具，用 `Glob` 代替）+ `--disallowedTools Edit,Write,...`；`readonly_deps` 必须随 `--add-dir` 带入，否则读不到 | 实测 2.1.332：① `--bare` 鉴权**只认真实环境变量或 `apiKeyHelper`**，`--settings` 的 `env` 块无效，故由派发器导出 Token；② 宿主注入的 `CLAUDECODE`/`CLAUDE_CODE_*` 会让子进程报 `Not logged in`，派发器统一清洗；③ `--bare` 不读 `CLAUDE.md`，两种模式都不读 `AGENTS.md`，由 `--append-system-prompt-file` 显式注入；④ `Bash(git commit *)` 式禁令可被 `git -C`/`git -c` 绕过，须用通配前缀全覆盖；但**通配不能吃掉只读形式**——`git branch --show-current`、`git stash list`、`git worktree list`、`git tag -l` 必须放行（实测曾因此整条复合命令被拒、白费一轮），故只拦写子命令与写 flag，`git merge*` 也会误伤只读的 `git merge-base`；⑤ 官署禁读主控 `SKILL.md` 与 `references/`，靠 `Read(//<skill_dir>/**)` 与 `Bash(cat *<skill>/SKILL.md*)` 机制性拦截（仅提示拦不住，实测曾被读 20 次），同级的设备 QA 等别的 skill 不受影响；⑥ 网关 `ANTHROPIC_BASE_URL` 若以 `/v1` 结尾，`--bare` 能跑但 `--restricted` 会报「模型不存在」，派发器统一去掉该后缀；⑦ Prompt 走 stdin（避免 ARG_MAX 与 `ps` 泄露）；⑧ 禁传 `--no-session-persistence`（`stream-json` 挂起 Bug）；⑨ 收尾读 `modelUsage.canonicalModel` 与 `permission_denials` |
| **`codex`** | 新建和续跑都选用本轮明确的 workspace、sandbox、profile 与模型；Stage 0 `probe_env.py` 会零 Token 校检 `~/.codex/auth.json` 内 `access_token` JWT 是否过期并提前预警；**凡涉及 `flutter test` / `./gradlew` / `xcodebuild` / `hvigor`（需外部 SDK 缓存或 Dart VM loopback socket）或真机命令（`adb`/`hdc`/`xcrun`），Gate 1 一步到位授权 `--sandbox danger-full-access`（业务仓仍由派发器 Git 审计强保只读）且 Flutter 必带 `--no-pub`，严禁用 `workspace-write` 试错连撞沙箱墙** | 只读使用 `-s read-only`；只读依赖和设备测试 skill 仅作为读取输入 | `-C`、`-s`、`-p`、额外可写目录置于 `exec` 后、`resume` 前。续跑核对本次记录的角色、scope、工作区及可写目录。找不到指定 profile 时停止派发。无法核实旧线程时重新派发；曾使用全权限的线程须显式选择本轮沙箱。 |
| **`agy`** | `--output-format stream-json --disable-slash-commands`；通过 `agy models` 秒级获取全量精确模型；仅 `DONE` 状态计步（流式 `ACTIVE` 分片不计步） | `--mode plan --sandbox` | **`-p` 必须写作 `-p=<prompt>`**（`-p <prompt>` 会误吃掉后续 Flag 报 `rc=2`）；`ui_prototype` 角色允许在非 Git 输出目录写原型，不触发非 Git 审计误杀 |
| **`custom`** | 安装期通过 `--help` + 15s 空目录冒烟固化 `invocation_template` | 提示并靠收尾 `git status` 审计兜底 | 缺失 JSON 流时按进程退出唤醒并捕获 stdout 至 `<tag>.last.md` |

## 2. 统一派发、Path Fence、Worktree 分片与零 Token 监听

```bash
# 1. 派发 1~N 路外部 CLI（后台并发启动，不阻塞主控）
python3 <skill_dir>/scripts/dispatch_officer.py \
  --role <role_id> --tag <tag> --scope <scope> --tier <simple|standard|complex_plan|complex_impl|rework_polish> \
  [--cycle-kind <heavy|light>] [--task-id <T-01>] [--max-steps 80] [--repo-readonly] [--allowed-paths "lib/foo/**,test/foo/**"] [--isolate-shard] \
  [--model <exact_override>] [--effort <level>] [--escalation-reason "<why>"] \
  --workspace "<ws>" --run-dir "<run_dir>" --prompt-file "<run_dir>/_tmp/p.txt"

# 2. 同轮并行挂载 1 个零 Token 事件驱动监听器（running_count>0 时原样续挂）
python3 <skill_dir>/scripts/watch_milestone.py --run-dir "<run_dir>" [--log-warn-mb 1.5]

# 3. Stage 4 结束、进 Stage 4R 前必跑 0-Token 确定性预检门禁（拦截 TODO/魔法延时/长注释/未授权工具脚本）
python3 <skill_dir>/scripts/preflight_gate.py --repo "<ws>" [--run-checks] [--max-files-warn 5]

# 4. 跨仓联动并发任务自动构建/核查/安全清理「组合 Worktree 工作区」（无需用户手动指定 worktree）
python3 <skill_dir>/scripts/combo_workspace.py create \
  --run-dir "<run_dir>" --name "<combo_name>" --source-root "<parent_dir>" --writable-repos "repoA,repoB"
python3 <skill_dir>/scripts/combo_workspace.py status --run-dir "<run_dir>" --name "<combo_name>"
python3 <skill_dir>/scripts/combo_workspace.py cleanup --run-dir "<run_dir>" --name "<combo_name>"
```

- **双防线收尾审计与读写锁零互斥（`--repo-readonly`）**：
  - 凡仅读代码仓、只写 `<run_dir>` 文档的任务（**Stage 1 调研、Stage 3A 纯设计、Stage 3B 写用例**），派发时**必须传 `--repo-readonly`**：派发器自动在 `<run_dir>/_tmp/ro-views/<tag>` 秒级创建临时 detached worktree（不建分支、退出自动清理），与主仓 Stage 4 写锁（`LOCK_EX`）彻底解耦零排队，同时保留 `<run_dir>` 可写并审计业务仓零修改。
  - 仅真正改代码的 Stage 4 持有主仓 `LOCK_EX`；需要审查未提交 diff 的 Stage 4R（御史司 `--readonly`）在主仓持 `LOCK_SH`。
  - `dispatch_officer.py` 退出时自动核查**主仓 + 全部 `readonly_deps`** 的文件内容、Git 索引，**以及 `HEAD` / 当前分支 / `refs/stash`**；若 `readonly_deps` 被改、`readonly`/`repo_readonly` 角色改了业务仓、官署偷跑提交或切分支（`git_state_mutated`）、或超出 `--allowed-paths` 白名单，将原因记入 `violations` 并以非零派发退出码拦截。**提交留在 Gate 4 由用户授权，官署一律不提交。**
- **静默拦截可见化**：`--permission-prompts none` 下被拒的工具调用不会报错，派发结果的 `permission_denials` 会列出被拦的工具与命令；看到非预期条目（如御史司想跑 `git diff` 被拦）说明参数配错，别把它当成干净通过。
- **自动 Worktree 分片与组合工作区隔离（枢密司自主决策，无需用户手动指定）**：
  - 优先自动分配空闲且干净的预热工作区；当独立并行任务超过空闲热工作区数，或同仓内拆出互不冲突的多模块需并行写码时，枢密司自动建隔离 Worktree（强耦合改同一批核心文件的任务自动串行）：
    - **单仓独立模块**：直接加 `--isolate-shard`，在 `<run_dir>/_tmp/shards/<tag>` 建独立 `git worktree`，防 Gradle/Xcode/锁文件踩踏；
    - **跨仓相对路径联动模块**：先跑 `combo_workspace.py create` 在 `<run_dir>/_tmp/combo-workspaces/<name>/` 建组合 Worktree（将涉及改动的子仓分别 `git worktree add` 到同一父目录，未改动兄弟仓自动挂软链保住 `../` 相对路径），再对其中各子仓派发 `dispatch_officer.py`；
  - 所有分片经御史司微门禁后再整合回目标分支，收尾经 `combo_workspace.py cleanup` 核对无未整合成果后安全回收。
- **Prompt 体积、落盘防竞态与路径围栏实测铁律**：
  - 并发派发多路 `dispatch_officer.py` 前，先完成 `<run_dir>/_tmp/*.txt` prompt 落盘再启动派发命令；脚本层亦内置最多 3s 文件落盘短等待，防止同轮并发写文件触发 `rc=2 Missing workspace or prompt`。
  - 保留固定前缀（角色卡 + `01-delivery-brief.md`）以命中 Prefix Cache，但 **Stage 4 Prompt 严禁全文拷贝大篇幅 `02d-interface-contract.md` / `02-tech-design.md`**（避免 50KB+ 膨胀）；改为写清本端任务切片与 `<run_dir>/02d-interface-contract.md`、`<run_dir>/02-tech-design.md` 文件路径指针，由官署按需读取相关章节。
  - 若目标仓存在文档/注册表治理校验脚本（如 `docs/00-governance/module_doc_registry.json`），设置 `--allowed-paths` 时一并放行该注册表文件，避免官署合规更新被误拦成 `out_of_scope_write`（目录前缀以 `/` 结尾如 `lib/foo/` 现已自动按目录递归匹配）。
  - **跨仓依赖写锁防串扰**：严禁在同一时段并发运行「写仓库 B 的官署」与「把仓库 B 列入 `readonly_deps` 的仓库 A 官署」，否则 A 收尾快照会把 B 的合法并发改动误判为 `readonly_dep_mutated`。
- **Watcher 智能预警、极端步数熔断与结构化进度播报**：
  - `dispatch_officer.py` 将 `--max-steps` 定位为**极端失控熔断线**而非日常紧箍咒：默认对**只读审校（`review_officer` / `--readonly`）设 `60` 步**防发散，对**编码/设计/真机 QA 统一放宽至 `160` 步**避免误杀正常长任务（`0` 关闭，显式传参优先；Claude 同时透传 `--max-turns <max_steps>` 并将进程组 `SIGTERM` 兜底硬刹设在 `max(max_steps+20, int(max_steps*1.25))`，优先让 `--max-turns` 优雅结束）。日常收敛依靠明确的「停止条件」而非低步数硬掐，**严禁传 `12/15/20` 等极小微预算导致连环 `error_max_turns` 爆红**（小返工或热续收尾也不得低于 **`40`**）。触达硬刹置 `stopped_by_step_cap: true`（`rc=125`），**但不再仅因撞步数强置 `recommend_fresh_session: true`**——当 `cache_read < relay_threshold` 且 `heavy_cycles < 3` 时优先 `--resume` 顺手收尾；**Codex 单条线程最多续跑至第 2 轮（`turn_index >= 3` 自动置 `recommend_fresh_session: true`）**，防止第 3 轮以上重读 20M~30M 缓存雪球。多端真机/Mock 验收按端拆独立短会话，严禁把多端合塞进同一条线程。续跑未显式传 `--model`/`--tier` 时自动继承同线程上一轮的 `model_applied` 与 `effort`，严禁静默掉回 `config.toml` 默认模型。
  - `watch_milestone.py` 自动合并 1.8s 并发窗口唤醒主控，**`officers` 快照仅回传仍在运行及本轮触发事件的官署**（历史已完成官署仅计入 `completed_officers_count`，避免长流程每次唤醒倾倒数十条历史状态撑爆主控上下文）；默认静默跳过细碎的 `auto_node`（必要时可加 `--emit-auto-nodes`），过滤 Claude 瞬时 `api_retry`（`attempt < 3` 不唤醒）；仅在显式 `[MILESTONE]`、**完整命令哈希去重后的**重复命令死循环预警（`loop_warning`）、按 `max(45, 75% * max_steps)` 动态缩放的步数膨胀告警（`bloat_warning`，`--step-warn` 可覆盖）、单派发 JSONL 日志超 `1.5 MB` 膨胀预警（`log_bloat_warning`，`--log-warn-mb` 可调）、官署结束及静默检查时唤醒（**所有活跃官署都在正常推进且 `idle < 180s` 时，自动延后至 `2x timeout` 心跳，不再每 300s 误报 `stall_check`**；有活跃 `gradle`/`xcodebuild`/`flutter`/`hvigor` 时报 `busy_building`）。
  - **主控强制硬指标播报**：每次被 watcher 唤醒时，**严禁仅回“仍在执行，继续监听”类空话**，必须输出 **`【官署】(模型) · 已耗时 XmYs / 第 N 步 · 最近动作: <last_action> · 事件: <milestone|loop_warning|bloat_warning|log_bloat_warning>`**；收到 `loop_warning` / `bloat_warning` / `log_bloat_warning` / `stopped_by_step_cap` 时须立刻说明卡点并决策止损或切换策略。
- **收尾事件**：watcher 按派发 ID 发出一次 `officer_finished` / `officer_failed`。审计结束后才发布最终状态。分别读取 `process_exit_code`、`audit_status`、Codex 的 `turn_status` 和角色的 `business_verdict`。验收角色在最终回复独立一行写 `[VERDICT] PASS`、`FAIL`、`ESCALATED` 或 `CHANGES_REQUESTED`（均带 `[VERDICT] ` 前缀）。缺结论时由主控核对完整验收报告。
- **结论直读**：直接读取 `dispatch_officer.py` 返回的 `last_message_preview` 或 `<run_dir>/_tmp/<tag>.last.md`，严禁手写脚本解析 `.jsonl`。
