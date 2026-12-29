# 轻量计划：fde-v05

> 配套 Discovery：`discovery/fde-v05.md`（已签字）。
> 本计划允许边开发边改，每次变化在「变更记录」补一行。

## 当前假设

FDE v0.4 已完成多租户实战、外部凭证本地签发与周报闭环（四条项目线 + 4 张 verify + docs 全部验收通过）；第六轮验收实查发现 T-1460 prune 判据日期硬编码与 fde-v04 治理数据未建档，同时交付运营与访问治理仍有可用性缺口（检查清单/风险清单/离线门户与交付包/凭证吊销/合同里程碑/租户体检/趋势报告/签字新鲜度门禁/OpenAPI/审计哈希链/分享令牌治理与限流/通知签名/订阅清单/健康历史/卡片搜索分页/记忆版本清理与合并签名/规则导入导出/demo hub 统计筛选与报告）。补齐后 FDE 可进入「交付运营闭环、访问治理、演练自愈」。

## 本阶段目标

1. hive：`fde_check --max-sign-age-days`、`discovery attest revoke`、`contract milestone`、`tenant audit`、`fde risk`、`fde checklist`、`fde export`、`fde bundle`、`scripts/fde_trend_report.py`、`doctor --fde`、fde-v04 治理数据补齐、跨组演示总览。
2. hiveteam：修 T-1460 prune 判据日期硬编码、OpenAPI 导出、审计哈希链、分享令牌过期/吊销与限流、通知 webhook HMAC 签名、订阅清单、健康历史趋势、卡片搜索/筛选/分页、E2E v3、部署与发布核验 v0.5、v0.5 文档。
3. lightmem：`history prune/diff`、`fde_memory merge`、`sign/verify`、`rules export/import/test`、`query` 增强、v0.5 文档与样例。
4. lightharness：`demo_hub` 统计条与筛选、`demo_manifest --strict` + `demo_index --format csv`、`demo_smoke --filter/--retries/--timeout`、`demo_report.py` 单文件 HTML 报告、v0.5 文档。
5. 收口：四条项目线 verify 卡 + FDE v0.5 文档收口与验收记录。

## 验证路径

1. 本轮 40 张卡全部作为 FDE 卡（series: fde-v05、discovery_ref: discovery/fde-v05.md#signed、discovery_status: signed、business_outcome、demo_ref）用 `--from-discovery fde-v05` 发布并推进。
2. 各仓卡面 verify 命令（pytest）+ `python scripts/fde_check.py --dir . --strict` + `python scripts/fde_check.py --dir . --require-demo --strict` + `hive fde checklist/risk/export/bundle` 实测；hiveteam 确认 T-1460 判据在任意日期全绿。
3. 真实协调仓 `hive discovery attest verify fde-v03/fde-v04` 通过；fde-v02~v05 四组 demo 覆盖率 100%；四仓三远端对齐。

## 明确不做

- 不接真实第三方 CA/电子签名服务（local-hmac 本地验签）；不发真实外网通知（webhook 默认 dry-run，本地 stub 验签）。
- 不接真实线上 ECS 部署联调、不接真实在线 LLM、不烧 token；不做真实客户计费。
- 不新增卡片类型、不新造 group 字段、不改老卡行为；不虚构会签人；不合并 Discovery 与轻量计划文档。

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-30 | 首版计划建立（40 张卡，试点组 fde-v05） | R235 规划：第六轮 34/34 验收通过，第七轮按「交付运营闭环·访问治理·演练自愈·演示与记忆增强」升级，工作量较第六轮 +18% | 基线冻结：本组 40 张卡即 v0.5 试点 Build 卡 |