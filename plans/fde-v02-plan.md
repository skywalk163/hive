# 轻量计划：fde-v02

> 配套 Discovery：`discovery/fde-v02.md`（已签字）。
> 本计划允许边开发边改，每次变化在「变更记录」补一行。

## 当前假设

FDE v0.1 的模板、字段、门禁、巡检、业务视图已可用（T-1376～T-1385 半天完成）；把生命周期工具链、客户只读分享、业务记忆与可运行 demo 补齐后，FDE 可以从「能跑」进入「可日常运营、可对外只读交付」。

## 本阶段目标

1. hive：Discovery 生命周期 CLI（list/show/new/sign/expire）、签字哈希链与巡检、计划变更工具、建卡联动、doctor 集成、FDE 周报、CI 门禁、模板 v0.2。
2. hiveteam：按组只读分享令牌与客户只读页、多组总览与新鲜度、业务周报导出、映射表覆盖检查、demo_ref 标注、业务术语表、部署文件对齐与发布后核验、试测包。
3. lightmem：业务记忆快照（术语/干系人/合规红线/数据 quirks）CLI、从 Discovery 生成草稿、隐私脱敏校验。
4. lightharness：可演示 demo 约定与标准件、demo 冒烟校验。
5. 收口：hive / hiveteam 两张 verify 卡 + 文档收口与验收记录。

## 验证路径

1. 本轮 29 张卡全部作为 FDE 卡（`series: fde-v02`、`discovery_ref: discovery/fde-v02.md#signed`、`discovery_status: signed`、`business_outcome`）发布并推进。
2. 各仓卡面 verify 命令（pytest）+ `python scripts/fde_check.py --dir . --strict` + `python scripts/fde_digest.py --dir .` 实测。
3. 真实协调仓上 `?view=business&series=fde-v02` 三问自检；分享令牌/导出/总览用临时夹具走查。

## 明确不做

- 不做真实客户签约与付费外链；不做多租户账号权限系统。
- 不新增任务卡片类型、不新造 group 字段（分组统一复用 `series`）。
- 不改老卡、不改既有默认行为、不接真实在线 LLM、不烧 token。

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-28 | 首版计划建立（29 张卡，试点组 fde-v02） | R232 规划：v0.1 已半天交付，下一阶段工作量加大 2–3 倍 | 基线冻结：本组 29 张卡即试点 Build 卡 |
| 2026-12-28 | 执行顺序改为按项目依次：hive → hiveteam → lightmem → lightharness → 收口 docs；用 depends_on 门控跨组入口卡 | 主控要求「先完成一个项目的一组任务，再完成下一个项目的一组任务」 | 跨组根卡新增依赖：T-1396/1401/1404/1405←T-1412、T-1407←T-1413、T-1410←T-1409、T-1414←T-1412/T-1413/T-1411；组内依赖链不变 |
| 2026-12-29 | 执行顺序改为按项目并行：每个项目一条开发线（hive / hiveteam / lightmem / lightharness 各自独立起步），移除跨组串行门控依赖 | 主控确认按项目并行，一个项目一条开发线，天然并行；组内依赖链不变 | 删除 T-1396/1401/1404/1405←T-1412、T-1407←T-1413、T-1410←T-1409；T-1412/T-1413 仍为组内 verify，T-1414 仍依赖 T-1412/T-1413/T-1411 |
