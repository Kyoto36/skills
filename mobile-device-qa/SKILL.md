---
name: mobile-device-qa
description: Build, install, and verify authorized mobile app and e-ink firmware candidates on Android, iPhone, HarmonyOS, and X4 Pro. Use for unattended physical-device testing, Release iPhone XCUITest, X4 Pro USB serial automation and framebuffer capture, multilingual visual regression, screenshot evidence, or restoring a device after an isolated fixture.
---

# 多端真机自动化

先确认平台、环境、构建模式、用例、设备和允许的业务动作。沿用用户授权的测试账号与普通业务入口。登录会话可复用时保持会话。需要系统弹窗、解锁或配对时先用现有自助能力处理已授权步骤，只在确实依赖设备操作者时停下。凭据从本机秘密存储或项目已有安全输入通道传入，不写到命令日志、结果附件和产物。接口验证走获授权的业务入口。

## 选择平台流程与标准工具脚手架

所有平台**优先调用本 Skill 内置脚本**（`scripts/`），严禁反复手拼裸 `adb shell input text` 输密码、盲猜硬编码坐标、或每次从零手搓临时 iOS `.pbxproj`：

- **全端上机前包体检与设备锁（抢锁前必跑）**：`python3 <skill_dir>/scripts/qa_preflight_pkg.py --platform <android|ios|ohos> --pkg <产物路径>`（iOS 原生支持 `.app` 与 `.ipa` 自动临时验签清理，禁止手动在 `/tmp` 解包留残留），确认离线包已产出、已签名非 unsigned、包名与待复用登录态匹配后再用 `python3 <skill_dir>/scripts/device_lock.py` 抢真机锁，消灭白占真机。
- **Android**：Gradle 变体、ADB 覆盖安装、`scripts/android_qa_helper.py`（`uiautomator` 精确焦点点击 + Keychain/stdin 无损防乱码输入 + 长度校验 + 登录单次失败即熔断）。见 [Android](references/android.md)。
- **iPhone**：签名 Release 主应用、**常驻预签名 `DeviceQARunner` + `scripts/ios_qa_helper.py`**（`preflight-worktree` 补齐 Pods/Flutter + JSON 计划驱动 `test-without-building` 秒级执行与命名 PNG 导出）。见 [iPhone](references/ios.md)。
- **HarmonyOS**：Flutter/DevEco 签名 HAP、`scripts/ohos_qa_helper.py`（`dumpLayout` 文本/ID 定位点击、安全输入、原子截图）、隔离夹具及恢复普通包。见 [HarmonyOS](references/harmony.md)。
- **X4 Pro（墨水屏固件）**：DEV + AUTOMATION 固件、USB Serial/JTAG 被动串口独占、`@FWTEST` 协议与 `run.py` 脚本、`fw dump 1` 帧缓冲抓图及设置恢复。见 [X4 Pro](references/x4-pro.md)。
- **跨端文字或卡片对齐**：用 [视觉验收](references/visual-evidence.md) 核对真实像素、末字、行数及卡片边界。

## 从候选包到证据

1. 固定当前候选源码、测试环境、包版本、签名和产物 SHA-256。记录本次执行的原用例及预期。已有测试基线只读。指定设备并记录其现有语言、显示设置、会话和应用安装状态中与任务有关的部分。
2. 优先用同身份和兼容签名覆盖安装。安装回执、当前前台应用、目标页到达和业务断言分别取证。通过深链进入时验证最终页面，留意登录或引导可能拦截。
3. 测真实业务数据。缺少能触发边界的样本时，使用同一生产视图和进程内隔离数据补一条。分别记录正式候选、隔离样本、模拟器、真机的结果，以及尚未覆盖的真实路径。
4. 保存原图、测试结果、必要的输出和候选身份。以失败断言、实际截图或原始结果验证状态。视觉问题至少核对真实文字或像素布局，有必要时同时看无障碍树。报告应给出可直接打开的截图链接；需长期留存的原图写入独立证据目录（如三司会审下的 `<run_dir>/evidence/`），不要放在会被收尾清理的临时目录（如 `_tmp/`）。
5. 恢复临时改过的设备语言、系统字号、显示密度及普通测试包，并回读启动和设置。按授权、设备占用和真实阻塞决定是否重试。常规测试异常先诊断和安全恢复。

## 虚拟机/模拟器复用与构建产物防膨胀铁律（必守）

- **严禁重复创建模拟器 / AVD 虚拟机**：本机已预置全套 Xcode iOS 模拟器与 Android AVD，**严禁调用 `xcrun simctl create` 或 `avdmanager create avd` 重复新建同类型虚拟机**；
  - iOS 模拟器测试必先调用 `scripts/ios_qa_helper.py sim-reuse --run-id <run_id>` 挑选已有模拟器，且 `xcodebuild test` 必带 **`-parallel-testing-enabled NO -maximum-concurrent-test-simulator-destinations 1`**（杜绝 Xcode 自动克隆出 GB 级 `XCTestDevices` 残留）；测完调用 `scripts/ios_qa_helper.py sim-clean --udid <sim_udid> --uninstall-bundle <bundle_id> --shutdown` 清理临时包并关机；
  - Android 模拟器测试必先调用 `scripts/android_qa_helper.py avds` 复用已有 AVD（如 `Pixel_4` / `Pixel_10_Pro_Fold`），测完卸载临时包并关机。
- **同任务同端复用唯一构建缓存目录（禁堆叠 `*-dd-vN`、禁删共享 `/tmp/rd-scratch` 根目录与 `/tmp` 越狱目录）**：
  - iOS 构建统一复用单一 `-derivedDataPath /tmp/rd-scratch/<run_id>/ios-dd`（重试/返工直接增量复用，**严禁每轮新建 `ios-dd-v5` / `ios-dd-v6` / `ios-prod-clean` 等多套 DerivedData，也严禁在 `/tmp` 根目录自建 `/tmp/*derived-data*` 越狱缓存**）；
  - **严禁执行 `rm -rf /tmp/rd-scratch` 删除共享根目录**（会瞬间炸毁其他并发需求的在途编译），所有解包、脚本与中间产物必须隔离在 `/tmp/rd-scratch/<run_id>/<subdir>/`，校验完成后**仅删除自身子目录**；严禁在 `/tmp` 根目录散落 `mktemp -d` 或 `.ipa`/`.apk`/`.hap` 解包临时目录（如 `finalipa.*`、`qa-ipa-*`）；覆盖更新候选包时原地覆盖或及时剪枝旧版。

## 并发占机与设备锁

多任务共用一套测试机时，按单台设备（`android` / `ios` / `ohos` / `x4_pro` / `ble`）互斥占机；编码、单测、模拟器和离线编包全并行，绝不在持锁期间做长耗时编译或代码分析。需要临时夹具时，先准备可回装的普通包再装夹具；只有实测环境和候选身份匹配时才沿用证据。

- 操作任何物理真机（安装、截屏、改系统语言/设置、UI 自动化、X4 Pro 串口控制）前，先通过 Skill 自包含脚本 `python3 <skill_dir>/scripts/device_lock.py` 抢对应平台锁（在支持原生设备会话锁的宿主，如 Kettu `device_open` / `device_close` 中，可配合宿主设备独占会话使用）：
  - `acquire --platform <android|ios|ohos|x4_pro|ble> --owner '<唯一标识>' --purpose '<本次用途>' --ttl 15`
  - 若返回 `2`（被占用）：**禁止覆盖装包或操作该设备**；先离线完成构建/单测/模拟器验证，并执行 `enqueue --platform <...> --owner '<唯一标识>' --priority <p0|short|normal> --purpose '<用途>'` 入队等待，待释放后再上机。
  - 若锁过期（`[EXPIRED]`），先核实原占用进程已结束再用 `--reclaim-expired` 回收，严禁盲目强抢仍在跑的任务。
- 无论通过或失败，结束真机操作并完成第 5 步设备状态恢复后，立即执行 `release --platform <...> --owner '<唯一标识>' --restored-note '<已恢复项>'` 释放锁；若输出包含 `next_waiter` 且具备 `chat`，及时通知下一位继续上机。
