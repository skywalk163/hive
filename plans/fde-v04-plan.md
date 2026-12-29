# 轻量计划：fde-v04

> 配套 Discovery：`discovery/fde-v04.md`（已签字）。
> 本计划允许边开发边改，每次变化在「变更记录」补一行。

## 当前假设

FDE v0.3 已能签约、上线核验与对外只读分享（四条项目线 + 4 张 verify + docs 全部验收通过）；把试点自身缺口（demo 覆盖、治理数据建档）与运营可用性（真实凭证签发/验签、事件史、合同到期提醒、租户分配、多组简报与趋势周报、业务视图全接口租户化、通知模板/重试/死信、周报历史、审计导出、健康告警、租户切换、卡片详情、分享统计、业务记忆版本历史/发布/合并策略/规则库、demo hub/并行冒烟/JUnit）补齐后，FDE 可以进入「多租户实战、可上线运营」。

## 本阶段目标

1. hive：attest sign/verify（local-hmac）、discovery history/verify、contract renew/end/expiring、tenant assign/remove 与 status --tenant、fde brief --all/--out、fde_digest --record/--trend、scripts/fde_weekly.py、fde-v03 demo 补齐、试点治理数据补齐。
2. hiveteam：全接口 tenant、通知模板+重试/死信、周报历史归档与查询、审计过滤/导出/prune、健康检查、租户切换 UI、卡片详情、分享访问统计、E2E v2、部署与发布核验 v0.4、v0.4 文档。
3. lightmem：快照版本历史、publish 到业务视图、merge 策略、内置脱敏规则库与 rules list、v0.4 文档与样例。
4. lightharness：demo_hub 总览页、demo_serve --index 目录首页、demo_smoke --all 并行与 JUnit XML、v0.4 文档。
5. 收口：四条项目线 verify 卡 + FDE v0.4 文档收口与验收记录。

## 验证路径

1. 本轮 34 张卡全部作为 FDE 卡（series: fde-v04、discovery_ref: discovery/fde-v04.md#signed、discovery_status: signed、business_outcome）用 --from-discovery fde-v04 发布并推进。
2. 各仓卡面 verify 命令（pytest）+ `python scripts/fde_check.py --dir . --strict` + `python scripts/fde_check.py --dir . --require-demo --strict` + `hive fde brief --all` + `scripts/fde_weekly.py` 实测。
3. 真实协调仓 `hive discovery verify fde-v03`（含 local-hmac attest verify）通过；fde-v02 与 fde-v03 两组 demo 覆盖率均 100%；四仓远端对齐。

## 明确不做

- 不接真实第三方 CA、不发真实外网通知（webhook 默认 dry-run，本地 stub 验证）。
- 不接真实线上 ECS 部署、不接真实在线 LLM、不烧 token；不做真实客户计费。
- 不新增卡片类型、不新造 group 字段、不改老卡行为；不虚构会签人；不合并 Discovery 与轻量计划文档。

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-29 | 首版计划建立（34 张卡，试点组 fde-v04） | R234 规划：v0.3 全部完成，第六轮按「可上线运行·多租户实战·外部对接可插拔」升级 | 基线冻结：本组 34 张卡即 v0.4 试点 Build 卡 |