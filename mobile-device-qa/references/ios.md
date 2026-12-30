# iOS 真机自动化

## 选路径与准备（常驻预签名底座优先）

- **唯一默认驱动路径（USB + 常驻预签名 `DeviceQARunner`）**：iPhone 真机自动化一律优先走 **USB + `scripts/ios_qa_helper.py` 托管的常驻预签名 `DeviceQARunner`**（位于 `~/.local/state/mobile-device-qa/ios-runner/`），**严禁每轮在 `/tmp` 从零手搓临时 `.pbxproj` 踩签名和语法坑**，也**严禁依赖需要 Wi-Fi 的 iPhone 镜像（iPhone Mirroring）**。
- **Worktree 构包前必跑预检（防 `Pods/` 与 `Flutter.h` 缺失）**：在 Orca `new-child` 隔离 Worktree 构建或跑 iOS 单测前，先执行：
  ```bash
  python3 ~/.agents/skills/mobile-device-qa/scripts/ios_qa_helper.py preflight-worktree \
    --project-dir "$QA_IOS_DIR" --fix-pods
  ```
  自动校验 `../flutter_module` 连通性、被 `.gitignore` 忽略的 `.flutter-sdk` 软链（拦截 `Pods/Pods.xcodeproj` 引用 `$(PODS_ROOT)/../.flutter-sdk/.../Flutter.xcframework` 缺失导致的新建 Worktree 编译失败，加 `--fix-pods` 自动从基准仓补齐软链）、`.ios/Flutter/Generated.xcconfig` 与 `.ios/.symlinks/plugins/` 插件符号链接（拦截 `sqflite_darwin` / `'Flutter/Flutter.h' file not found` 缺链编译失败），并从基准目录秒级复用匹配的 `Pods/`（或执行 `pod install --no-repo-update`），同时输出已连接真机的 `core_id` / `udid` 与具体可用的模拟器 UDID（**严禁传 `Any iOS Simulator Device` 执行 `xcodebuild test`**）。
- **抢 `ios` 锁前先过包体检（原生支持 `.app` 与 `.ipa`，严禁在 `/tmp` 手动 `mktemp/ditto` 遗留解包目录）**：
  ```bash
  python3 ~/.agents/skills/mobile-device-qa/scripts/qa_preflight_pkg.py \
    --platform ios --pkg "$qa_app_or_ipa" --udid "$qa_device_xcode_id"
  ```
  确认 `codesign --verify --deep --strict` 通过且 `embedded.mobileprovision` 已包含目标真机 UDID，再抢锁安装；传入 `.ipa` 时脚本会自动在临时目录解压验签并在退出时自动销毁，零 `/tmp` 残留。
- **90% 场景免写 Swift，直接用 JSON 计划走 `test-without-building` 秒级执行**：
  ```bash
  # 仅首次或 Runner 源码更新时预构一次（离线可做，不占真机）
  python3 ~/.agents/skills/mobile-device-qa/scripts/ios_qa_helper.py init-runner

  # 持锁上机：直接按 JSON 动作清单驱动（支持 launch/activate/wait/tap_element/tap_norm/swipe_norm/type_text/screenshot/dump_tree/assert_exists）
  # 密码通过 --secret1-keychain 'service:account' 经临时 0600 xctestrun 内存注入 QA_SECRET_1，零明文落盘
  python3 ~/.agents/skills/mobile-device-qa/scripts/ios_qa_helper.py run \
    --plan "$qa_artifacts/plan.json" \
    --out-dir "$EVIDENCE_DIR/ios" \
    --bundle-id "$qa_app_id" \
    --restore-relaunch
  ```
  脚本自动按附件名导出人类可读 PNG/TXT 与 `device-test-summary.json`，执行时强制复用常驻 runner 内的 `-derivedDataPath`（不污染全局 `~/Library/Developer/Xcode/DerivedData`），**默认跳过 Xcode 失败自动录屏 `.mp4/.mov` 并自动删除臃肿的原始 `.xcresult` 包**（需排障留存视频或结果包时显式传 `--export-videos` 或 `--xcresult-dir /tmp/rd-scratch/<run_id>/xcresult`，**严禁把 `.xcresult` 或失败录屏塞进 `evidence/`**）。遇极复杂自定义断言，仅需编辑 `~/.local/state/mobile-device-qa/ios-runner/DeviceQARunnerUITests/CustomQATests.swift` 后加 `--rebuild --only-testing DeviceQARunnerUITests/CustomQATests/<method>`，**严禁手改 `.pbxproj`**。
- **模拟器复用与防克隆铁律（禁 `simctl create` 与 `XCTestDevices` 膨胀）**：跑模拟器单测或 UI 验证时，**严禁新建同类型模拟器**，先通过 `ios_qa_helper.py sim-reuse` 挑选本机已有模拟器，并强制携带防并发克隆参数：
  ```bash
  python3 ~/.agents/skills/mobile-device-qa/scripts/ios_qa_helper.py sim-reuse \
    --os-major 26 --device-hint "iPhone 17" --run-id "$QA_RUN_ID"
  # 跑 xcodebuild test 时务必带上脚本输出的：
  # -destination "platform=iOS Simulator,id=<EXISTING_UDID>" \
  # -derivedDataPath "/tmp/rd-scratch/$QA_RUN_ID/ios-dd" \
  # -parallel-testing-enabled NO -maximum-concurrent-test-simulator-destinations 1
  ```
  模拟器测试结束后立即清理测试包、关闭模拟器并核查无 `XCTestDevices` 克隆残留：
  ```bash
  python3 ~/.agents/skills/mobile-device-qa/scripts/ios_qa_helper.py sim-clean \
    --udid "$QA_SIM_UDID" --uninstall-bundle "$qa_app_id" --shutdown
  ```
- 准备有权使用的测试会话。验证账号内页面时优先保留当前登录，不卸载候选 App；正常覆盖要求兼容的签名和应用身份。签名、配对或启动前置条件缺失时，按实际错误定位，避免把结果归为产品失败。

## 构建并覆盖安装 Release 候选

在 Bash 或 Zsh 中用实际值替换示例。`Release` 只代表编译配置，应另外从项目已认可的配置确认测试环境。已有可安装的签名 `.app` 时可跳过构建，直接验证、记录和安装。独立测试产物应放在项目工作区之外；**同一需求多轮构建必须原地复用固定 `-derivedDataPath`（如 `/tmp/rd-scratch/<run_id>/ios-dd`），严禁每轮新建 `ios-dd-v2`/`v5`/`v6`/`v7` 堆积数十 GB 重复构建缓存**。

```bash
qa_workspace='/path/to/App.xcworkspace'
qa_app_scheme='App'
qa_product='App'
qa_device_core_id='<devicectl-device-identifier>'
qa_device_xcode_id='<xcode-device-udid>'
qa_artifacts="/tmp/rd-scratch/${QA_RUN_ID:-ios-qa}"
qa_app_derived="$qa_artifacts/ios-dd"
mkdir -p "$qa_artifacts"

xcodebuild -workspace "$qa_workspace" -scheme "$qa_app_scheme" \
  -configuration Release -destination 'generic/platform=iOS' \
  -derivedDataPath "$qa_app_derived" build \
  > "$qa_artifacts/release-build.log" 2>&1
```

构建退出码为 0 后再执行以下步骤。若项目自定义构建目录或产物名，使用项目实际输出路径。签名校验成功后，再安装；签名校验本身不能确认设备接受其描述文件。

```bash
qa_app="$qa_app_derived/Build/Products/Release-iphoneos/$qa_product.app"
qa_app_id=$(plutil -extract CFBundleIdentifier raw -o - "$qa_app/Info.plist")
(
  set -e
  test -n "$qa_app_id"
  qa_executable=$(plutil -extract CFBundleExecutable raw -o - "$qa_app/Info.plist")
  codesign --verify --deep --strict "$qa_app"
  shasum -a 256 "$qa_app/$qa_executable" > "$qa_artifacts/app-executable.sha256"
  for qa_key in CFBundleShortVersionString CFBundleVersion; do
    plutil -extract "$qa_key" raw -o - "$qa_app/Info.plist"
  done > "$qa_artifacts/app-version.txt"

  xcrun devicectl device install app --device "$qa_device_core_id" "$qa_app" \
    --json-output "$qa_artifacts/install.json" > "$qa_artifacts/install.log" 2>&1
  xcrun devicectl device process launch --device "$qa_device_core_id" \
    --terminate-existing "$qa_app_id" > "$qa_artifacts/launch.log" 2>&1
)
```

安装失败就停止依赖此次安装的测试，避免误测手机上的旧包。排查时先核对 device、bundle ID、签名和描述文件。无须附上签名身份、描述文件内容或设备标识。

## 用独立签名 runner 操作现有安装

复用可用的 UI runner，或在临时 Xcode 项目新建 **iOS UI Testing Bundle**，加入共享 scheme 的 Test action。独立 runner 使用自己的 bundle ID 和能安装到该设备的开发签名。用 Xcode 的 **Signing & Capabilities** 选已有获准团队或本地配置。外部候选 App 只通过 `XCUIApplication(bundleIdentifier:)` 指定，在 runner 的 **Target Application** 选 **None**，确保 Test scheme 的依赖、Build action 和 runner 构建产品目录里没有相同 bundle ID 的 App。否则 XCTest 可能先把搜索到的匹配构建装到手机上。 [Apple 的构建匹配规则](https://developer.apple.com/documentation/xcuiautomation/xcuiapplication/init(bundleidentifier:))

下列最小用例使用稳定的无障碍标识定位，并用控件截图验证实际渲染。替换 bundle ID、标识和预期文案，再接上该任务的正常 UI 导航。涉及裁切或布局时，再附一张页面全图，并按控件范围核对完整文本、行数或像素。OCR 读取失败时先看原图，避免把识别误差判成产品问题。 [XCTest 截图和附件](https://developer.apple.com/documentation/xcuiautomation/xcuiscreenshot)

```swift
import XCTest
import Vision

final class InstalledAppSmokeTests: XCTestCase {
    @MainActor
    func testVisibleTitle() throws {
        let app = XCUIApplication(bundleIdentifier: "com.example.app")
        app.launch()

        let title = app.staticTexts["screen-title"]
        guard title.waitForExistence(timeout: 10), title.isHittable else {
            keep(XCTAttachment(screenshot: app.screenshot()), named: "screen-unavailable")
            XCTFail("Expected title is not visible")
            return
        }

        let screenshot = title.screenshot()
        keep(XCTAttachment(screenshot: screenshot), named: "visible-title")

        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.recognitionLanguages = ["en-US"]
        try VNImageRequestHandler(data: screenshot.pngRepresentation, options: [:]).perform([request])
        let lines = (request.results ?? [])
            .sorted { $0.boundingBox.midY > $1.boundingBox.midY }
            .compactMap { $0.topCandidates(1).first?.string }
        keep(XCTAttachment(string: lines.joined(separator: "\n")), named: "visible-title-ocr")
        XCTAssertEqual(lines, ["Welcome"])
    }

    private func keep(_ attachment: XCTAttachment, named name: String) {
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }
}
```

Runner 配置可以是 Debug，候选 App 仍是前面安装的 Release。构建和执行使用同一 runner、configuration、destination 与 DerivedData，结果包路径每次用新的名字。同一台手机只运行一个独立流程。 [Apple 的命令行测试说明](https://developer.apple.com/library/archive/technotes/tn2339/_index.html)

```bash
qa_runner_project='/path/to/DeviceQARunner.xcodeproj'
qa_runner_scheme='DeviceQARunner'
qa_test='DeviceQARunner/InstalledAppSmokeTests/testVisibleTitle'
qa_result="$qa_artifacts/device-test.xcresult"
qa_runner_args=(
  -project "$qa_runner_project" -scheme "$qa_runner_scheme"
  -configuration Debug -destination "platform=iOS,id=$qa_device_xcode_id"
  -derivedDataPath "$qa_artifacts/runner-derived"
)

xcodebuild "${qa_runner_args[@]}" build-for-testing \
  > "$qa_artifacts/runner-build.log" 2>&1
```

上一步成功后执行。记录测试状态及普通重启状态，测试失败时也执行恢复并保留输出。如仅对当前启动做语言覆盖，先确认 App 支持对应 `launchArguments`，并在测试截图中查验语言确实生效。不同语言可按独立测试进程运行，中间普通重启一次；不要把实际语言不符计为目标语言通过。

```bash
qa_test_status=0
xcodebuild "${qa_runner_args[@]}" -parallel-testing-enabled NO \
  -resultBundlePath "$qa_result" -only-testing:"$qa_test" test-without-building \
  > "$qa_artifacts/device-test.log" 2>&1 || qa_test_status=$?

qa_restore_status=0
xcrun devicectl device process launch --device "$qa_device_core_id" \
  --terminate-existing "$qa_app_id" \
  > "$qa_artifacts/restore.log" 2>&1 || qa_restore_status=$?
printf 'test status=%s, relaunch status=%s\n' "$qa_test_status" "$qa_restore_status"
```

普通重启只去掉进程级启动参数。若测试确实改过持久设置，用相同 UI 恢复记录的原值并读回；不要靠卸载或清数据恢复。若 runner 成功但通过数为零，检查 scheme、Test Plan、目标名、类名和 `-only-testing` 路径，修正后重跑该用例。

## 导出并核验证据

```bash
xcrun xcresulttool get test-results summary --path "$qa_result" \
  > "$qa_artifacts/device-test-summary.json"
xcrun xcresulttool export attachments --path "$qa_result" \
  --output-path "$qa_artifacts/attachments"
```

- 对照 summary 核实平台是真机 iOS、确实执行了目标用例、通过／失败／跳过数量符合预期；打开 `attachments/manifest.json` 按附件名称找到 PNG 和 OCR 文本，再对照实际截图。对视觉问题同时核对裁切、换行或对齐，别把无障碍树里的完整标题当成肉眼可见的证据。
- 若真实测试数据无法触发边界，可在与正式候选分开的本地夹具用代表性样本测同一组件，明确记录样本、真机或模拟器环境，以及正式 App 未覆盖的条件。
- 交付记录至少包括构建配置、测试环境、版本或哈希、运行结果、截图和恢复结果。公开报告只放经确认可分享的截图与摘录；完整 `.xcresult`、签名日志、安装回执与原图可能含设备、账号、应用标识或其他私密数据，应保存在获准的本地路径。
