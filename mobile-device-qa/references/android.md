# Android 真机自动化

## 构建并标识候选包

- 先确认获授权的设备、Android 用户或工作资料、应用变体、测试环境与验收步骤。用 `adb devices -l` 识别目标设备，每条设备命令均带 `adb -s "$QA_SERIAL"`。设备调试授权与 App 登录相互独立；若 ADB 显示 `unauthorized` 或需要解锁 PIN，请设备操作者完成。设备序列号仅留内部记录，勿公开泄露。
- **模拟器（AVD）复用与防垃圾铁律**：使用 Android 模拟器初验时，先执行 `python3 ~/.agents/skills/mobile-device-qa/scripts/android_qa_helper.py avds` 查询并**直接复用本机已有 AVD**，**严禁调用 `avdmanager create avd` 重复新建同类型虚拟机**；测试完成后卸载临时测试包并关闭模拟器，不在 `/tmp` 根目录遗留 APK 解包或构建副本。
- 使用仓库自带的 Gradle Wrapper 与文档记录的任务构建指定 flavor 与 build type。通过构建配置或 App 环境指示确认测试后端，不可仅凭 `debug`/`release` 推断环境。记录源码 commit、是否含未提交改动、变体、包名、`versionName`、`versionCode`，并从本次构建输出解析实际 APK 路径。
- 运行匹配改动的用例：宿主机 Gradle 单测提供回归证据；仪器化测试（`connectedAndroidTest`）可能覆盖安装 App 与 Runner，执行前先核实其数据清理逻辑。非交互 CLI 执行 `./gradlew` 时默认附 `--no-daemon`，避免守护进程占住管道导致外层假挂起。

按项目配置设置 `QA_BUILD_TASK`、`QA_UNIT_TEST_TASK`、`QA_TEST_FILTER` 及实际产物路径 `QA_APK`：

```sh
./gradlew --no-daemon "$QA_UNIT_TEST_TASK" --tests "$QA_TEST_FILTER"
./gradlew --no-daemon "$QA_BUILD_TASK"
apkanalyzer apk summary "$QA_APK"
apksigner verify --verbose --print-certs "$QA_APK"
shasum -a 256 "$QA_APK"
```

使用获批测试签名并核对证书指纹；签名密钥与口令仅走项目受控配置，不写入日志与报告。`shasum -a 256`（Linux 可用 `sha256sum`）用于锁定候选 APK 字节身份。

## 覆盖安装并核验运行包

- 获授权安装时，先核对目标包名、签名兼容性、Android 用户与版本。若替换会影响个人或共享环境，改用专用测试机或测试包名（同一包名在不同工作资料间共享 APK 版本，数据各自隔离）。[Android 工作资料说明](https://developer.android.com/work/guide)
- 兼容单包统一用 `adb install -r` 原位覆盖安装以保留本地数据（注意升级后 App 自身可能迁移数据或令会话失效）。遇签名不匹配、需降级或包名不一致时立即停下上报，**严禁在普通重试中自动卸载或清数据**（卸载/清数据需单独授权）。
- **国产 ROM（ColorOS 等）无人值守防弹窗纪律**：首次安装新包名变体（如 `.redesign`）或 `connectedAndroidTest` 的无桌面图标 `*.test` APK 会弹出系统安全确认页（如 `InstallGuideActivity`）并挂起 `adb` 队列。操作者不在手机前时严禁运行 `connectedAndroidTest` 或临时切换新包名；应复用机上已安装包名与同签名证书，加限时（如 25s）执行 `adb -s "$QA_SERIAL" install -r` 免弹窗原位覆盖。自动化 UI/功能回归优先跑宿主机 Robolectric + Compose UI Test；无桌面图标快照辅助包（如 `Agent Device Snapshot Helper`）仅在操作者在手机前时一次性放行安装。
- 设置已确认的 `QA_ANDROID_USER` 与候选包名 `QA_PACKAGE`，安装后通过 `pm path` 核对已装 `base.apk` 路径，拉取至受控本地目录 `QA_PRIVATE_DIR` 与候选包比对字节（若设备限制读取 APK 则记录包版本证据并标明字节比对未验证；Split APK 需逐个分片核验）。

```sh
adb -s "$QA_SERIAL" install --user "$QA_ANDROID_USER" -r "$QA_APK" &&
  adb -s "$QA_SERIAL" shell pm path --user "$QA_ANDROID_USER" "$QA_PACKAGE"
# 从上一步输出去掉 package: 前缀赋值 QA_INSTALLED_BASE 后执行字节核验：
adb -s "$QA_SERIAL" pull "$QA_INSTALLED_BASE" "$QA_PRIVATE_DIR/installed-base.apk" &&
  cmp "$QA_APK" "$QA_PRIVATE_DIR/installed-base.apk"
```

从正常入口启动目标用户下的 App，核实当前前台包名与候选包一致（防同桌标多变体混淆）。安装成功仅代表装包完成，必须到达目标业务页才开始功能验收。

## 会话、安全输入与防锁号纪律（必守）

- **上机前先过包体检与登录态复用检查**：抢 `android` 锁前先执行：
  ```sh
  python3 ~/.agents/skills/mobile-device-qa/scripts/qa_preflight_pkg.py \
    --platform android --pkg "$QA_APK" --serial "$QA_SERIAL"
  python3 ~/.agents/skills/mobile-device-qa/scripts/android_qa_helper.py \
    --serial "$QA_SERIAL" installed-packages --filter xteink
  ```
  优先复用手机上**已登录的既有包名**做 `install -r` 原位覆盖；切勿无故装入全新包名的空白变体导致被迫重新登录。
- **严禁盲点硬编码坐标、严禁裸用 `adb shell input text` 输密码或特殊字符**：
  - 裸 `adb shell input text "$pw"` 会被 Android 端 `/system/bin/sh` 二次解析截断特殊符号（如 `!@#$&*()`），还会被 `PinyinIME` 中文输入法吞字；同时禁止写 `for i in $(seq 1 40)` 逐个发 `keyevent 67` 或用 `keyevent 59; keyevent 8` 伪造组合键。
  - 统一使用 `scripts/android_qa_helper.py`（自动 `uiautomator` 解析精确 `bounds`、校验 `focused="true"`、单次批量清空、自动暂切中文输入法并恢复、可选 `ADBKeyBoard` Base64 无损 UTF-8 注入、并**在点击登录前先校验输入长度**）：
    ```sh
    # 1. 定位元素并点击（严禁盲猜坐标）
    python3 ~/.agents/skills/mobile-device-qa/scripts/android_qa_helper.py \
      --serial "$QA_SERIAL" tap --id etPhoneNumber --expect-focus

    # 2. 输入账号（普通文本）
    python3 ~/.agents/skills/mobile-device-qa/scripts/android_qa_helper.py \
      --serial "$QA_SERIAL" input --id etPhoneNumber --value "<account>"

    # 3. 从 macOS Keychain 内存直读输入密码（严禁明文上命令行/日志；提交前自动校验长度）
    python3 ~/.agents/skills/mobile-device-qa/scripts/android_qa_helper.py \
      --serial "$QA_SERIAL" input --id etPassword \
      --keychain-service xteink-qa-account-cn --keychain-account 18772570449
    ```
- **防锁号熔断纪律**：
  - 严格区分环境与账号：国内服仅允许使用 `xteink-qa-account-cn`，海外服仅允许使用 `xteink-qa-account-intl`，**严禁跨区混试**。
  - `android_qa_helper.py input` 若回报 `ok: false`（如 `password_length_mismatch` 或 `target_failed_to_focus`），**禁止点击登录按钮**，先排查焦点或输入法。
  - **登录一旦返回 1 次 HTTP 400 / 密码错误，立刻停手**检查 `logcat` 请求环境与报错码，**严禁连试 2~3 次触发风控临时锁号**。
- 业务造数走隔离测试账号或获批测试数据集，通过 App 或指定测试环境业务接口创建、核验并清理，留存记录 ID 以便恢复。禁止污染生产数据或个人内容。
- 截图统一走 `android_qa_helper.py --serial "$QA_SERIAL" screenshot --out "$QA_PRIVATE_DIR/acceptance-state.png"`（或 `adb -s "$QA_SERIAL" exec-out screencap -p`）；本地 OCR 仅作辅助，裁切、换行与遮挡以原图为准。

对外分享截图与 UI 树前先脱敏（裁剪或遮盖账号、个人内容、系统通知等无关信息），避开登录输入页与受保护页面。每条用例记录机型、系统版本、构建信息、环境、语言、会话状态、实操步骤、结果与安全证据路径；区分加载骨架、正常空态与异常报错；将真机、模拟器与宿主机单测结果分列。

## 恢复临时改动

改动系统语言、字号、显示密度、旋转或网络前先记录原值，仅改本次所需项；无论通过、失败或中断均须恢复原值并回读确认。无法自动核验的恢复项须明确报告。

## 官方文档

[Gradle 命令行构建](https://developer.android.com/build/building-cmdline) · [ADB](https://developer.android.com/tools/adb) · [APK Analyzer](https://developer.android.com/tools/apkanalyzer) · [APK 签名校验](https://developer.android.com/tools/apksigner) · [UI Automator](https://developer.android.com/training/testing/other-components/ui-automator)
