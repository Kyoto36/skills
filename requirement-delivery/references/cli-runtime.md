# CLI Runtime Guide (`v1.0.0` · 按需加载)

仅当 `config/roles.json` 中存在 `binding_type == "cli_tool"` 的角色时由主控加载。**严禁手拼裸 `claude -p`、`codex exec` 或 `agy -p` 命令**，也严禁用 `schedule` 定时轮询。

## 1. 引擎适配与实测避坑（由 `scripts/adapters/` 自动封装）

| Provider | 默认加速与省流策略 | 只读角色 (`readonly=true`) 硬隔离 | 关键实测语法与坑点 |
| :--- | :--- | :--- | :--- |
| **`claude`** | 存在 API Token 时默认开启 `--bare --settings ~/.claude/settings.json --system-prompt-snapshot on`（实测冷启动降 **87.8%** 并跳过桌面 Hook）；OAuth 机自动回退 `--safe-mode` | `--restricted --permission-prompts none --disallowedTools Edit,Write,NotebookEdit,EnterWorktree,ExitWorktree`（剥离 `Bash/Edit/Write`） | 禁传 `--no-session-persistence`（`stream-json` 挂起 Bug）；收尾提取 `modelUsage.canonicalModel` 核验真实计费模型 |
| **`codex`** | 新建和续跑都选用本轮明确的 workspace、sandbox、profile 与模型 | 只读使用 `-s read-only`；只读依赖和设备测试 skill 仅作为读取输入 | `-C`、`-s`、`-p`、额外可写目录置于 `exec` 后、`resume` 前。续跑核对本次记录的角色、scope、工作区及可写目录。找不到指定 profile 时停止派发。无法核实旧线程时重新派发；曾使用全权限的线程须显式选择本轮沙箱。 |
| **`agy`** | `--output-format stream-json --disable-slash-commands`；通过 `agy models` 秒级获取全量精确模型 | `--mode plan --sandbox` | **`-p` 必须写作 `-p=<prompt>`**（`-p <prompt>` 会误吃掉后续 Flag 报 `rc=2`） |
| **`custom`** | 安装期通过 `--help` + 15s 空目录冒烟固化 `invocation_template` | 提示并靠收尾 `git status` 审计兜底 | 缺失 JSON 流时按进程退出唤醒并捕获 stdout 至 `<tag>.last.md` |

## 2. 统一派发、Path Fence、Worktree 分片与零 Token 监听

```bash
# 1. 派发 1~N 路外部 CLI（WaitMsBeforeAsync=500）
python3 <skill_dir>/scripts/dispatch_officer.py \
  --role <role_id> --tag <tag> --scope <scope> --tier <simple|standard|complex_plan|complex_impl|rework_polish> \
  [--cycle-kind <heavy|light>] [--task-id <T-01>] [--allowed-paths "lib/foo/**,test/foo/**"] [--isolate-shard] \
  [--model <exact_override>] [--effort <level>] [--escalation-reason "<why>"] \
  --workspace "<ws>" --run-dir "<run_dir>" --prompt-file "<run_dir>/_tmp/p.txt"

# 2. 同轮并行挂载 1 个零 Token 事件驱动监听器（running_count>0 时原样续挂）
python3 <skill_dir>/scripts/watch_milestone.py --run-dir "<run_dir>"
```

- **双防线收尾审计**：`dispatch_officer.py` 退出时自动核查**主仓 + 全部 `readonly_deps`** 的文件内容与 Git 索引变化；若 `readonly_deps` 被改、`readonly` 角色改了文件、或超出 `--allowed-paths` 白名单，将原因记入 `violations` 并以非零派发退出码拦截。
- **同仓并发分片隔离**：默认在原仓串行写入。仅用户明确要求 worktree 时可加 `--isolate-shard`，在 `<run_dir>/_tmp/shards/<tag>` 建独立 `git worktree`，防 Gradle/Xcode/锁文件踩踏；经御史司微门禁后再合并。
- **Watcher 智能预警与防误报**：`watch_milestone.py` 自动合并 1.8s 并发窗口唤醒主控，支持重复命令死循环预警（`loop_warning`）、步数膨胀告警（`bloat_warning`），并在 300s 静默前检查编译子进程树（有活跃 `gradle`/`xcodebuild`/`flutter`/`hvigor` 时报 `busy_building` 而非误报假死）。
- **收尾事件**：watcher 按派发 ID 发出一次 `officer_finished` / `officer_failed`。审计结束后才发布最终状态。分别读取 `process_exit_code`、`audit_status`、Codex 的 `turn_status` 和角色的 `business_verdict`。验收角色在最终回复独立一行写 `[VERDICT] PASS`、`FAIL`、`ESCALATED` 或 `CHANGES_REQUESTED`（均带 `[VERDICT] ` 前缀）。缺结论时由主控核对完整验收报告。
- **结论直读**：直接读取 `dispatch_officer.py` 返回的 `last_message_preview` 或 `<run_dir>/_tmp/<tag>.last.md`，严禁手写脚本解析 `.jsonl`。
