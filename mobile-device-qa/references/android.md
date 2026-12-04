# Android 真机自动化

## 构建并标识候选包

- 先确认获授权的设备、Android 用户或工作资料、应用变体、测试环境与验收步骤。用 `adb devices -l` 识别目标设备，每条设备命令均带 `adb -s "$QA_SERIAL"`。设备调试授权与 App 登录相互独立；若 ADB 显示 `unauthorized` 或需要解锁 PIN，请设备操作者完成。设备序列号仅留内部记录，勿公开泄露。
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
- 设置已确认的 `QA_ANDROID_USER` 与候选包名 `QA_PACKAGE`，安装后通过 `pm path` 核对已装 `base.apk` 路径，拉取至受控本地目录 `QA_PRIVATE_DIR` 与候选包比对字节（若设备限制读取 APK 则记录包版本证据并标明字节比对未验证；Split APK 需逐个分片核验）。

```sh
adb -s "$QA_SERIAL" install --user "$QA_ANDROID_USER" -r "$QA_APK" &&
  adb -s "$QA_SERIAL" shell pm path --user "$QA_ANDROID_USER" "$QA_PACKAGE"
# 从上一步输出去掉 package: 前缀赋值 QA_INSTALLED_BASE 后执行字节核验：
adb -s "$QA_SERIAL" pull "$QA_INSTALLED_BASE" "$QA_PRIVATE_DIR/installed-base.apk" &&
  cmp "$QA_APK" "$QA_PRIVATE_DIR/installed-base.apk"
```

从正常入口启动目标用户下的 App，核实当前前台包名与候选包一致（防同桌标多变体混淆）。安装成功仅代表装包完成，必须到达目标业务页才开始功能验收。

## 会话、业务数据与界面证据

- 优先复用获授权测试会话；若未登录且登录在范围内，通过正常 App 登录流用测试账号登录，或请操作者完成凭据/MFA。严禁将密码、Token 写入命令参数、脚本、剪贴板、UI 树、截图或报告，也不得复制他人会话或篡改鉴权状态绕过登录。
- 业务造数走隔离测试账号或获批测试数据集，通过 App 或指定测试环境业务接口创建、核验并清理，留存记录 ID 以便恢复。禁止污染生产数据或个人内容。
- 从可见入口操作并核对前后状态，优先使用稳定选择器（`resource-id`、无障碍描述或文案）；控件树缺失或涉视觉渲染时结合截图定位与核验，必要时同时抓取过渡前后的稳态图。本地 OCR 仅作辅助，裁切、换行与遮挡以原图为准。

```sh
adb -s "$QA_SERIAL" exec-out screencap -p > "$QA_PRIVATE_DIR/acceptance-state.png"
```

对外分享截图与 UI 树前先脱敏（裁剪或遮盖账号、个人内容、系统通知等无关信息），避开登录输入页与受保护页面。每条用例记录机型、系统版本、构建信息、环境、语言、会话状态、实操步骤、结果与安全证据路径；区分加载骨架、正常空态与异常报错；将真机、模拟器与宿主机单测结果分列。

## 恢复临时改动

改动系统语言、字号、显示密度、旋转或网络前先记录原值，仅改本次所需项；无论通过、失败或中断均须恢复原值并回读确认。无法自动核验的恢复项须明确报告。

## 官方文档

[Gradle 命令行构建](https://developer.android.com/build/building-cmdline) · [ADB](https://developer.android.com/tools/adb) · [APK Analyzer](https://developer.android.com/tools/apkanalyzer) · [APK 签名校验](https://developer.android.com/tools/apksigner) · [UI Automator](https://developer.android.com/training/testing/other-components/ui-automator)
