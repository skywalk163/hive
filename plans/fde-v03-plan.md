# 轻量计划：fde-v03

> 配套 Discovery：`discovery/fde-v03.md`（已签字）。
> 本计划允许边开发边改，每次变化在「变更记录」补一行。

## 当前假设

FDE v0.2 已能日常运营（Discovery 生命周期、签字哈希链、业务视图只读分享/总览/导出/术语表、业务记忆快照、可运行 demo 均已验收）；把签约治理、多租户、对外运营（周对比/审计/订阅/指标）与演示工具链补齐后，FDE 可以从「内部可运营」跨到「可签约、可上线、可对外运营」。

## 本阶段目标

1. hive：discovery renew/diff、多角色会签、外部签署凭证 fde.attest/v1、签约台账 fde.contract/v1、多租户 fde.tenant/v1、hive fde brief（T12 落地）、fde_check v0.3、fde_digest --metrics、Windows 夹具 LF 归一、fde-v02 试点 demo 补齐。
2. hiveteam：多租户过滤、审计查询 API、快照与周对比、订阅与通知 outbox/webhook 桩、业务健康度 metrics、客户只读页打印/复制/术语提示、试测反馈汇总、真实浏览器 E2E、部署与发布核验 v0.3、v0.3 文档。
3. lightmem：快照 diff、from-discovery 增量 merge、关键词 query、可配置脱敏规则 + 脱敏摘要、v0.3 文档与样例。
4. lightharness：demo.json schema v2 与 manifest 校验、demo 索引、本地只读 demo 托管、demo_smoke --all 批量冒烟。
5. 收口：四条项目线 verify 卡 + FDE v0.3 文档收口与验收记录。

## 验证路径

1. 本轮 35 张卡全部作为 FDE 卡（`series: fde-v03`、`discovery_ref: discovery/fde-v03.md#signed`、`discovery_status: signed`、`business_outcome`）用 `--from-discovery fde-v03` 发布并推进。
2. 各仓卡面 verify 命令（pytest）+ `python scripts/fde_check.py --dir . --strict` + `hive fde brief fde-v03` + `fde_digest --group fde-v03 --metrics` 实测。
3. 真实协调仓 fde-v02 组 `fde_check --dir . --require-demo` 无 `missing_demo_ref`；Windows 与 POSIX FDE 全量测试全绿。

## 明确不做

- 不接真实第三方 CA / 不发真实外网通知（离线插件与本地 stub 验证）。
- 不接真实线上 ECS 部署、不接真实在线 LLM、不烧 token。
- 不做真实客户付费结算与计费；不新增卡片类型、不新造 group 字段、不改老卡行为。
- 不合并 Discovery 与轻量计划文档（T12 结论：仅提供只读合并简报视图）。

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-29 | 首版计划建立（35 张卡，试点组 fde-v03） | R233 规划：v0.2 同日完成，第五轮按「可签约·可上线·可运营」升级 | 基线冻结：本组 35 张卡即 v0.3 试点 Build 卡 |
