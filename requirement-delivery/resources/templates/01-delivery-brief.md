# 01 研发调度简报 (Delivery Brief)

> 当启用外挂 `doc_output_skill` 或【绘卷司】时，对外业务需求与原型 Demo 单独成档；本简报专门承载对内工程口径、精确模型路由与调度参数，Stage 7 闭环后自动清理。

- **Run ID**: `<run_id>` | **场景**: `<scenario_type>` | **难度**: `simple` / `standard` / `complex`
- **关联业务需求文档**: `<business_doc_path>`
- **关联原型 / Tokens（如有）**: `<demo_or_design_preview_path>` · `<02b-design-tokens.json>`

## 1. 工作区与多仓隔离清单

- **工作区根目录**: `<workspace_root>`（模式：`默认目录` / `用户确认多仓隔离区`；隔离根目录：`<isolated_root_or_none>`）

| 仓库名 | 实际工作路径 | 是否纳入隔离 | 基线分支 / 隔离分支 | 只读依赖仓 (`readonly_deps`) |
| :--- | :--- | :--- | :--- | :--- |
| | | 是 / 否（只读） | | |

## 2. 核心 5+1 司动态选型与精确模型路由（显式亮牌）

> 按 `config/roles.json` `default_routing` 起步并允许运行期实战升降档（`auto_with_baseline`）；严禁仅写模糊别名，必须写明具体模型全名与思考等级。

- **【筹谋司】**: `<binding_type>` | 模型 `<model_id>` | 职责：需求 / Demo 文档 / Stage 6 业务验收
- **【绘卷司】** *(按需)*: `<binding_type / provider>` | 模型 `<model_id (effort)>` | 理由：
- **【工造司】**: `<binding_type / provider>` | 规划模型 `<model_id (effort)>` → 实现/收尾模型 `<model_id (effort)>` | 理由：
- **【御史司】** *(按需)*: `<binding_type / provider>` | 模型 `<model_id (effort)>` | 沙箱：`readonly=true`
- **【督察司】**: `<binding_type / provider>` | 模型 `<model_id (effort)>` | 沙箱：`<sandbox_by_scope>` | 理由：

## 3. 精确工程执行口径 & 预消化代码包（禁外发）

- **视觉与状态精确约束**（Tokens / 色值 / 尺寸 / 六态真值表）:
- **校验顺序与异常边界**（先后顺序 / HTTP 状态码 / 错误码映射 / 短路条件）:
- **跨端契约与真源对齐**（字段 / 多语言 Key / 端侧差异）:
- **Stage 1 预消化代码包**（已查明路径、行号 + 30–50 行核心函数签名与关键结构体，替下游省去冷探索）:

## 4. 前置技术风险（工造司 Stage 1 评估）

- **关联模块与约束**:
- **前置识别风险（Gate 1 同步用户确认）**:

## 5. 边界与可测性补充（督察司 Stage 1 评估）

- **高风险边界 / 回归范围**:
- **Gate 1 实测前置条件**：设备、可安装构建、测试环境、账号与数据（标就绪状态与缺项提供方）。
- **测试执行范围与已确认沙箱**：按端或仓记录，供首轮与续跑使用。

## 6. 待确认项 (`Qn`) 与 `/grill-me` 决策追踪

| 编号 | 待确认问题 | 来源 | 当前状态（待确认 / 已拍板） | 结论摘要 |
| :--- | :--- | :--- | :--- | :--- |
| Q1 | | | | |
