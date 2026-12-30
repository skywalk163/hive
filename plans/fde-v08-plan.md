# 轻量计划：fde-v08

> 配套 Discovery：`discovery/fde-v08.md`。
> 本计划允许边开发边改，但每次变化必须在「## 变更记录」补一行；影响范围变化回写 Discovery。

## 当前假设

前九轮 FDE v0.1~v0.7 已完成体系闭环；第十轮作为收官发布版，只需做四仓 patch 版本递增、补齐 fde-v07/fde-v08 治理数据、发布材料与发布检查工具、四仓最终 verify 与收官文档，即可宣布 FDE 系列首期开发收官（后续仅外部凭据联调与运营）。

## 本阶段目标

1. 四仓版本号 +0.0.1 并更新 CHANGELOG/版本一致性测试：hive 0.17.00→0.17.01、hiveteam 0.8.0→0.8.1、lightmem 0.2.0→0.2.1、lightharness 0.7.0rc1→0.7.1rc1（展示 `0.7.1-rc1`）。
2. 补齐 fde-v07/fde-v08 治理数据，使 `fde checklist` 对 fde-v02~fde-v08 全部通过。
3. 产出收官发布材料：`docs/版本矩阵与发布说明-v0.8.md`、`scripts/release_check.py`、`scripts/release_pack.py`（seed 打包+审计）。
4. 四仓最终 verify、`docs/FDE-v08收官验收.md`、`docs/收官发布核对单.md` 与操作文档收口，明确 FDE 系列在第十轮画上句号与后续边界。

## 验证路径

1. 完成 Discovery 签字与轻量计划，`hive task new --from-discovery fde-v08` 创建 15 张卡（T-1706~T-1720）。
2. 四仓按卡递增版本、跑各自版本一致性测试；hive 补治理与发布工具，四仓 verify 全量通过。
3. 真实协调仓 `fde_check --strict` / `--require-demo --strict` 0 error 0 warn；`fde checklist` fde-v02~v08 全部通过；`release_check` 就绪；`release_pack` 产出 seed zip 且 `seed_audit --strict` 0 error；四仓远端 main 对齐；T-1719 产出收官验收记录并推齐 origin/gitcode/github。

## 明确不做

- 不新增功能主线；不接真实 CA/电子签名、真实 OpenI 线上凭据/远端存储、真实 ECS 部署、真实外网通知与计费。
- 不虚构 fde-v02 历史会签人；不把大文件/种子二进制/密钥/token 入 git。
- 不改 FDE 卡类型与老卡行为，不改光明编译器行尾治本方案。

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-30 | 首版 R238 收官计划：15 张卡（A4/B5/C4/D2），T-1706~T-1720 | 第十轮收尾：四仓版本号 +0.0.1、治理补齐、发布材料与最终验收 | 明确第十轮为 FDE 系列首期收官轮，后续仅运营与真实凭据联调 |