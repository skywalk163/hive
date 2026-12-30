# 轻量计划：fde-v06

> 配套 Discovery：`discovery/fde-v06.md`。
> 本计划允许边开发边改，但每次变化必须在「## 变更记录」补一行；影响范围变化回写 Discovery。

## 当前假设

FDE v0.5 已具备交付前体检、离线交付与访问治理基础，但真实试点运营仍需要可备份恢复、可签名校验、可统一追溯的治理运营能力，业务视图/业务记忆/Demo 工具链需要面向日常运营与发布复盘的体验增强，同时必须清零 v0.5 遗留（T-1527 旧断言冲突、fde-v05 治理数据缺项、既有 demo.json v1）。

## 本阶段目标

1. Hive 侧新增运营保障与发布工程化能力：续签提醒聚合、批量凭证验签、交付包 HMAC 签名、治理备份/恢复、统一治理事件流、`fde_check --profile release`、Markdown 离线门户、周报 v0.6、发布说明、组合总览、治理 schema 体检（T-1547~T-1557）。
2. HiveTeam 业务视图 v0.6：修 T-1383 旧断言冲突，新增运营总览 API、审计链 JSONL 导出与归档、分享令牌管理 API/UI、订阅筛选、健康 SVG 趋势、卡片 CSV 导出、周报历史 diff、通知死信重投、审计统计、E2E v4、部署核验与文档（T-1558~T-1571）。
3. LightMem 业务记忆 v0.6：快照 MD/HTML 报告、diff 报告、历史验签、记忆离线包、检索阈值/limit、rules lint、敏感扫描与文档（T-1572~T-1579）。
4. LightHarness Demo v0.6：报告 compare、smoke fail-fast/分片、demo_lint、manifest v1→v2 migrate、Markdown 索引与文档（T-1580~T-1585）。
5. E 线补齐 fde-v05 治理数据（合同/租户/外部凭证）与既有 `examples/fde_demo/demo.json` v2，完成四仓 verify 与 FDE v0.6 文档/验收记录（T-1586~T-1592）。

## 验证路径

1. 在协调仓完成 Discovery 签字与轻量计划，`hive task new --from-discovery fde-v06` 批量创建 46 张卡（main 39 / verify 4 / docs 1，E 线另含 2 张数据修复卡）。
2. 各仓按仓内依赖链串行实现并跑各自新判据 + 关联回归；E 线四张 verify 在真实仓全量判据 + 端到端反证。
3. 真实协调仓 `python scripts/fde_check.py --dir . --strict` 与 `--require-demo --strict` 0 error 0 warn；T-1592 产出 `docs/FDE-v06落地验收.md` 逐卡对照并合入，推送 origin/gitcode/github 对齐。

## 明确不做

- 不接真实第三方 CA/电子签名服务、不发真实外网通知、不接真实线上 ECS 部署与真实在线 LLM、不做真实客户计费/结算。
- 不新增卡片类型、不新造 group 字段、不改老卡行为；不虚构会签人；不改 Discovery/计划分离与只读视图口径。
- 不在本阶段修改光明编译器行尾治本方案。

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-30 | 首版 R236 计划：46 张卡（A11/B14/C8/D6/E7），T-1547~T-1592 | 第八轮启动，接续 v0.5 遗留并补齐运营保障与发布工程化 | 建立 v0.6 基线，范围不含真实 CA/外网通知/线上 ECS/计费 |