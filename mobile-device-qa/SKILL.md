---
name: mobile-device-qa
description: Build, install, and verify authorized mobile app candidates on Android, iPhone, and HarmonyOS. Use for unattended physical-device testing, Release iPhone XCUITest, multilingual visual regression, screenshot evidence, or restoring a device after an isolated fixture.
---

# 三端真机自动化

先确认平台、环境、构建模式、用例、设备和允许的业务动作。沿用用户授权的测试账号与普通业务入口。登录会话可复用时保持会话。需要系统弹窗、解锁或配对时先用现有自助能力处理已授权步骤，只在确实依赖设备操作者时停下。凭据从本机秘密存储或项目已有安全输入通道传入，不写到命令日志、结果附件和产物。接口验证走获授权的业务入口。

## 选择平台流程

- Android：Gradle 变体、ADB 覆盖安装、无障碍树和原图、临时密度与字号。见 [Android](references/android.md)。
- iPhone：签名 Release 主应用、独立 USB XCUITest Runner、截图断言与普通启动恢复。见 [iPhone](references/ios.md)。
- HarmonyOS：Flutter/DevEco 签名 HAP、HDC 截图、隔离夹具及恢复普通包。见 [HarmonyOS](references/harmony.md)。
- 跨端文字或卡片对齐：用 [视觉验收](references/visual-evidence.md) 核对真实像素、末字、行数及卡片边界。

## 从候选包到证据

1. 固定当前候选源码、测试环境、包版本、签名和产物 SHA-256。记录本次执行的原用例及预期。已有测试基线只读。指定设备并记录其现有语言、显示设置、会话和应用安装状态中与任务有关的部分。
2. 优先用同身份和兼容签名覆盖安装。安装回执、当前前台应用、目标页到达和业务断言分别取证。通过深链进入时验证最终页面，留意登录或引导可能拦截。
3. 测真实业务数据。缺少能触发边界的样本时，使用同一生产视图和进程内隔离数据补一条。分别记录正式候选、隔离样本、模拟器、真机的结果，以及尚未覆盖的真实路径。
4. 保存原图、测试结果、必要的输出和候选身份。以失败断言、实际截图或原始结果验证状态。视觉问题至少核对真实文字或像素布局，有必要时同时看无障碍树。报告应给出可直接打开的截图链接；需长期留存的原图写入独立证据目录（如三司会审下的 `<run_dir>/evidence/`），不要放在会被收尾清理的临时目录（如 `_tmp/`）。
5. 恢复临时改过的设备语言、系统字号、显示密度及普通测试包，并回读启动和设置。按授权、设备占用和真实阻塞决定是否重试。常规测试异常先诊断和安全恢复。

多手机并行时，每台手机有一个操作者，构建与验收可并行。需要临时夹具时，准备可回装的普通包再装夹具。只有实测环境和候选身份匹配时才沿用证据。
