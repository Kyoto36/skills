# Official Real-Device & Automated Verification Matrix

督察司（Gate 2）与筹谋司（Gate 3）在完成代码静态检查与单元测试后，应优先依据项目技术栈采用**官方推荐的真机 / 自动化验收方式**进行实测，而非仅凭静态阅读代码下结论。

## 1. 平台自动识别与官方验收方式

| 项目类型 | 自动识别信号 | 督察司（Gate 2）官方验收手段 | 筹谋司（Gate 3）业务与还原核验重点 |
| :--- | :--- | :--- | :--- |
| **Web / 前端** | `package.json`（React/Vue/Next/Vite 等）、`index.html` | 启动本地服务并使用浏览器自动化（Browser subagent / Chrome DevTools / Playwright）实操主路径、边界态与控制台错误检查 | 浏览器实操交互闭环、空态/错误态提示、对照 Figma 设计稿（布局/间距/颜色/响应式）核对还原度 |
| **Android** | `build.gradle(.kts)`、`AndroidManifest.xml` | 优先使用官方 UI 自动化框架（Espresso / UI Automator / AndroidX Test）在已连接真机或模拟器执行（如 `adb devices` + `./gradlew connectedAndroidTest`） | 真机/模拟器实际录屏或截图核验界面还原度、手势/返回/权限弹窗与业务路径闭环 |
| **iOS** | `*.xcodeproj` / `*.xcworkspace`、`Package.swift` | 优先使用官方 XCTest / XCUITest 在真机或模拟器执行（`xcodebuild test -scheme ... -destination ...`） | 真机/模拟器界面交互、安全区/暗黑模式/系统权限流与 Figma 还原核对 |
| **HarmonyOS / Flutter** | `pubspec.yaml`、`ohos/` / `hvigorfile.ts` | 优先复用仓库已有的 Flutter 测试套件（`flutter test`、`integration_test`、或仓库自带的鸿蒙真机 `hdc` 测试脚本） | 端到端功能走查、核心页面视觉与 Figma 对比、跨端行为一致性 |
| **后端 / CLI / 库** | `go.mod`、`pyproject.toml`、`Cargo.toml`、`package.json`（纯服务端/CLI） | 单元测试 + 集成测试 + 本地真实进程/接口/CLI 命令实测与回归验证 | 接口契约、错误码/文案与业务验收标准（AC）逐条对照 |

## 2. 环境与设备前置检查规则

1. **先探测再执行**：督察司在编写 `03-test-cases.md` 与执行 Gate 2 前，先检查当前环境可用设备与工具（如 `adb devices`、`xcrun simctl list`、`hdc list targets`、`flutter devices`、本地服务端口等）。
2. **缺失即申请，严禁虚假 PASS**：若目标要求真机/模拟器或签名环境但当前环境未连接设备、缺少测试账号或权限未授予，**立即向用户申请连接设备/授权或确认降级范围**，不得跳过实测直接标记 `PASS`；若缺必需命令行工具（如 `adb`/`hdc`/`flutter`/`rg`），先询问用户是否安装并实测后再继续，避免反复回落。
3. **证据留存**：`05-qa-acceptance-report.md` 与 `06-requirement-acceptance.md` 中需明确记录实测平台、设备/浏览器信息、执行命令及关键结果（截图路径可暂存于当前 run 的 Conversation Artifacts 子目录中）。
4. **真机权限、外挂真机 Skill、模拟器复用与证据复用**：涉及真机/模拟器/本地端口探测与实测时，外部 CLI 各司按 [role-dispatch.md](./role-dispatch.md) 启用对应设备访问权限（如 Codex 首轮 `-s danger-full-access`，Gate 1 透明确认），避免沙箱阻断设备连接；若 `config/roles.json` 已为督察司配置外挂 `device_qa_skill`（安装时通过 `--qa-device-skill` 指定），真机构建、包预检（`qa_preflight_pkg.py`）、iOS 常驻 Runner（`ios_qa_helper.py`）、Android 安全输入与防锁号熔断（`android_qa_helper.py`）、鸿蒙布局定位（`ohos_qa_helper.py`）及设备恢复直接遵循该 Skill（仅按需读取对应当前平台的参考文档，终态原图写入 `<run_dir>/evidence/`，勿放 `_tmp/`，不留原始 `.xcresult`）。**模拟器/虚拟机复用铁律**：优先通过 `xcrun simctl list devices`（`ios_qa_helper.py sim-reuse`）或 `android_qa_helper.py avds` 复用已有同类型模拟器/AVD，**严禁重复创建新虚拟机/模拟器**；iOS 模拟器测试必带 `-parallel-testing-enabled NO -maximum-concurrent-test-simulator-destinations 1` 防止衍生 `XCTestDevices` 克隆垃圾；同任务同端复用单一构建缓存目录（如 `/tmp/rd-scratch/<run_id>/ios-dd`，禁每轮新建 `*-dd-vN` 或在 `/tmp` 根目录解包 IPA），测完即时清理测试应用与临时解包目录。Stage 6 筹谋司优先复用督察司 Stage 5 留存的真机截屏/录屏证据核验视觉与业务闭环，仅对存疑页面补拍或定向复测，避免重复装包。
