# HarmonyOS 真机验收

## 定位设备与构建制品

1. 用 `hdc -v` 确认使用当前 SDK 的 HDC，用 `hdc list targets` 识别获准测试的设备。每个设备命令都带 `-t "$DEVICE"`。未出现目标时先检查 USB、开发者选项和设备上的调试授权。设备锁屏或等待信任时，请操作者在设备上完成。
2. 从工程的产品配置和模块清单确认测试环境、构建类型、bundleName、模块和入口 UIAbility。构建类型与 API 环境分别核对，Release 也可以是测试环境。使用 DevEco Studio 或工程记录的 Hvigor 任务生成可安装的签名 HAP。Flutter 工程使用仓库指定并支持 HarmonyOS 的 Flutter SDK，核对 flavor、运行模式、入口和环境参数。工程已有构建或安装 helper 时，优先复用可明确选择设备、环境和签名的入口，并确认它如何处理已有安装、临时签名配置与退出清理。
3. 记录制品 SHA-256、版本、构建类型及环境标记。同版本同签名的 HAP 可能有不同内容，安装后的 bundle 版本只能证明所见版本，制品哈希用于关联本次选择的包和安装回执。多模块应用按工程的安装清单准备完整制品。

## 覆盖安装与启动

优先使用与已安装包兼容的 bundle 身份、签名和版本，以覆盖安装保留本地数据。用工程正常签名流程生成测试包，并把证书、私钥、配置口令和签名日志留在受控环境。签名、授权描述文件或版本不兼容时，保存安装错误并重新选包或重建。需要保留数据时，先核实 DevEco Run 或 Flutter Run 是否会在失败后卸载重装。无法确认时，用构建产物走显式覆盖安装。卸载或清数据需要该操作的单独授权。

以下命令在主机 Shell 运行。变量由当前验收提供，`EVIDENCE` 为本地证据目录。

```sh
mkdir -p "$EVIDENCE"
hdc -t "$DEVICE" shell bm dump -n "$BUNDLE" > "$EVIDENCE/bundle-before.log" 2>&1
hdc -t "$DEVICE" install -r "$HAP" > "$EVIDENCE/install.log" 2>&1
```

确认安装回执确实成功再启动。首次安装时，安装前查询可能返回未安装，保留该结果。安装成功后核对设备记录中的版本和模块。

```sh
hdc -t "$DEVICE" shell bm dump -n "$BUNDLE" > "$EVIDENCE/bundle-after.log" 2>&1
hdc -t "$DEVICE" shell aa start -b "$BUNDLE" -m "$MODULE" -a "$ABILITY"   > "$EVIDENCE/start.log" 2>&1
hdc -t "$DEVICE" shell "hidumper -s WindowManagerService -a '-a'"   > "$EVIDENCE/windows.log" 2>&1
```

自动化启动后，在短时限内轮询窗口状态或已知页面控件。用 `Focus window` 对应的窗口 ID 和进程身份确认目标应用获得前台焦点，再在布局树或截图中确认预期页面。安装成功、`aa start` 返回成功、进程存在和应用界面真正可见是不同的证据。遇到启动崩溃、锁屏、权限弹窗或仍在加载时，保存当前画面和目标应用相关日志，按实际状态处理。可用的 SDK 上，`aa start -W` 可辅助诊断启动耗时。 [Ability Assistant](https://developer.huawei.com/consumer/en/doc/HarmonyOS-Guides/aa-tool/) · [窗口诊断](https://developer.huawei.com/consumer/en/doc/harmonyos-guides/window-log-faqs/)

## 实际屏幕与交互证据（优先用 `ohos_qa_helper.py` 布局定位）

抢 `ohos` 锁前先跑包体检，确认 HAP 已签名（非 `unsigned`）且 `bundleName` 正确：
```sh
python3 ~/.agents/skills/mobile-device-qa/scripts/qa_preflight_pkg.py --platform ohos --pkg "$HAP"
```

真机交互优先调用 `scripts/ohos_qa_helper.py`（自动拉取 `dumpLayout` JSON 按 `text`/`id`/`description` 解析精确中心坐标点击、自动清理设备端 `/data/local/tmp` 临时文件，告别手拼易点歪的硬编码坐标）：
```sh
# 查前台焦点窗口
python3 ~/.agents/skills/mobile-device-qa/scripts/ohos_qa_helper.py --target "$DEVICE" window
# 按文本/ID 定位并点击
python3 ~/.agents/skills/mobile-device-qa/scripts/ohos_qa_helper.py --target "$DEVICE" tap --text "设备"
# 安全输入（支持 --stdin / --keychain-service，零密码上命令行）
python3 ~/.agents/skills/mobile-device-qa/scripts/ohos_qa_helper.py --target "$DEVICE" input --type TextInput --keychain-service xteink-qa-account-cn --keychain-account 18772570449
# 原子截图并清理远端临时图
python3 ~/.agents/skills/mobile-device-qa/scripts/ohos_qa_helper.py --target "$DEVICE" screenshot --out "$EVIDENCE/screen.png"
```

以下底层 `uitest` 命令作自定义排查兜底：为每轮设置唯一的 `RUN_TAG`，只使用字母、数字、点、下划线和短横线。截图和树在同一可见页面、同一状态采集。若工具版本不支持相应参数，以目标设备的 `uitest help` 为准。

```sh
REMOTE_SCREEN="/data/local/tmp/qa-${RUN_TAG}.png"
REMOTE_LAYOUT="/data/local/tmp/qa-${RUN_TAG}.json"

hdc -t "$DEVICE" shell uitest screenCap -p "$REMOTE_SCREEN"
hdc -t "$DEVICE" file recv "$REMOTE_SCREEN" "$EVIDENCE/screen.png"
hdc -t "$DEVICE" shell uitest dumpLayout -p "$REMOTE_LAYOUT"
hdc -t "$DEVICE" file recv "$REMOTE_LAYOUT" "$EVIDENCE/layout.json"
hdc -t "$DEVICE" shell rm -f "$REMOTE_SCREEN" "$REMOTE_LAYOUT"
```

在 `screenCap` 不可用时，可检查目标系统是否支持 `snapshot_display`，用其帮助确认输出参数，按返回的实际路径拉取。每次打开本地截图核对尺寸、前台页面和目标视觉细节；节点文本可用于定位和操作，不能证明末字没有裁切、两个链接都能点击或内容没有被覆盖。点击优先用当前树识别目标，坐标从当前屏幕实测取得，并在点击后验证页面变化。树缺节点时可用真实截图确认位置。对外只分享验收所需、已经脱敏的证据。 [HDC](https://developer.huawei.com/consumer/en/doc/HarmonyOS-Guides/hdc/) · [UI 测试命令](https://developer.huawei.com/consumer/cn/doc/HarmonyOS-Guides/uitest-guidelines/)

## 隔离数据与恢复普通包

需构造特定账号状态、延迟响应或罕见数据时，优先用隔离测试包标识、模拟器或专用测试设备，并使用可复现的本地 fixture 或指定测试环境的业务接口。若工程已具备测试入口，可采用该入口验证，但先确认开关如何启用、清除以及它是否可能走到真实服务。证据注明哪些交互使用了 fixture，哪些在普通测试包和实际服务上复验。

同一个包标识运行测试 fixture 前，准备好签名和版本均兼容的普通测试包，确认 fixture 能通过已有测试入口撤销。验收结束后关闭 fixture，覆盖装回获准的普通包，正常启动并确认已退出测试入口、预期页面可用、原有会话可用。复原本轮临时改动过的语言或显示设置。覆盖安装不会回滚 fixture 已写入的数据，数据回滚需单独按该 fixture 的方式验证。若签名或版本阻止安全恢复，保留安装和启动证据，明确报告设备当前状态与剩余复原步骤。
