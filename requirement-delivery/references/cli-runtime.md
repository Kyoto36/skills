# CLI Runtime Guide (`v1.0.0` · 按需加载)

仅当 `config/roles.json` 中存在 `binding_type == "cli_tool"` 的角色时由主控加载。**严禁手拼裸 `claude -p`、`codex exec` 或 `agy -p` 命令**，也严禁用 `schedule` 定时轮询。

## 1. 引擎适配与实测避坑（由 `scripts/adapters/` 自动封装）

| Provider | 默认加速与省流策略 | 只读角色 (`readonly=true`) 硬隔离 | 关键实测语法与坑点 |
| :--- | :--- | :--- | :--- |
| **`claude`** | 存在 API Token 时默认开启 `--bare --settings ~/.claude/settings.json --system-prompt-snapshot on`（实测冷启动降 **87.8%** 并跳过桌面 Hook）；OAuth 机自动回退 `--safe-mode` | `--restricted --permission-prompts none --disallowedTools Edit,Write,NotebookEdit,EnterWorktree,ExitWorktree`（剥离 `Bash/Edit/Write`） | 禁传 `--no-session-persistence`（`stream-json` 挂起 Bug）；收尾提取 `modelUsage.canonicalModel` 核验真实计费模型 |
| **`codex`** | `-c model_reasoning_effort=<effort>` + Profile v2 (`-p <profile>`) + 代理探测；支持 `ultra`/`max` | `-s read-only`；`exec resume` 续跑强制传 `-c 'sandbox_mode="read-only"'` | `exec resume` 禁传 `-C`/`--add-dir`/`-s`/`--approve-for-me`/`-p`；沙箱为 `danger-full-access` 时续跑须显式重传 `--sandbox` |
| **`agy`** | `--output-format stream-json --disable-slash-commands`；通过 `agy models` 秒级获取全量精确模型 | `--mode plan --sandbox` | **`-p` 必须写作 `-p=<prompt>`**（`-p <prompt>` 会误吃掉后续 Flag 报 `rc=2`） |
| **`custom`** | 安装期通过 `--help` + 15s 空目录冒烟固化 `invocation_template` | 提示并靠收尾 `git status` 审计兜底 | 缺失 JSON 流时按进程退出唤醒并捕获 stdout 至 `<tag>.last.md` |

## 2. 统一派发、Path Fence、Worktree 分片与零 Token 监听

```bash
# 1. 派发 1~N 路外部 CLI（WaitMsBeforeAsync=500）
python3 <skill_dir>/scripts/dispatch_officer.py \
  --role <role_id> --tag <tag> --scope <scope> --tier <simple|standard|complex_plan|complex_impl|rework_polish> \
  [--task-id <T-01>] [--allowed-paths "lib/foo/**,test/foo/**"] [--isolate-shard] \
  [--model <exact_override>] [--effort <level>] [--escalation-reason "<why>"] \
  --workspace "<ws>" --run-dir "<run_dir>" --prompt-file "<run_dir>/_tmp/p.txt"

# 2. 同轮并行挂载 1 个零 Token 事件驱动监听器（running_count>0 时原样续挂）
python3 <skill_dir>/scripts/watch_milestone.py --run-dir "<run_dir>"
```

- **双防线收尾审计**：`dispatch_officer.py` 退出时自动核查**主仓 + 全部 `readonly_deps`** 的新增脏文件；若 `readonly_deps` 被改、`readonly` 角色改了文件、或超出 `--allowed-paths` 白名单，直接在返回 JSON 的 `violations` 标红拦截。
- **同仓并发分片隔离**：同一仓库需拆 2–4 路并行写码时必加 `--isolate-shard`，在 `<run_dir>/_tmp/shards/<tag>` 建独立 `git worktree`，防 Gradle/Xcode/锁文件踩踏；经御史司微门禁后再合并。
- **Watcher 智能预警与防误报**：`watch_milestone.py` 自动合并 1.8s 并发窗口唤醒主控，支持重复命令死循环预警（`loop_warning`）、步数膨胀告警（`bloat_warning`），并在 300s 静默前检查编译子进程树（有活跃 `gradle`/`xcodebuild`/`flutter`/`hvigor` 时报 `busy_building` 而非误报假死）。
- **结论直读**：直接读取 `dispatch_officer.py` 返回的 `last_message_preview` 或 `<run_dir>/_tmp/<tag>.last.md`，严禁手写脚本解析 `.jsonl`。
