# 轻量计划：fde-v07

> 配套 Discovery：`discovery/fde-v07.md`。
> 本计划允许边开发边改，但每次变化必须在「## 变更记录」补一行；影响范围变化回写 Discovery。

## 当前假设

新用户 clone hive 不能拿到维护者工作区数据；外网 AI Agent 需要经 hiveteam 的受限网关参与任务而无需直连 hive/gitea；SCNet 生成的大数据集需通过 OpenI 数据集/模型 MCP/API 中转而不入 git；第八轮验收还暴露 fde-v06/fde-v02 治理数据缺项与多远端 main 漂移。第九轮同时解决这三项产品化需求并完成治理/同步收口。

## 本阶段目标

1. Hive 干净分发：`init --fresh`、`make_seed.py`、`publish_seed_branch.py`、workspace 标记/status、`upgrade_from_seed.py`、跨平台安装脚本、`clone-fresh`、seed 泄漏审计与 CI 门禁（T-1606~T-1615）。
2. Hiveteam 外网 Agent 网关 + Hive external 桥：令牌鉴权/限流、任务 feed、预留、提交包上传、查询/取消、artifact 指针 API、admin 审核、CLI、hive external pull/import/trial、示例客户端、审核面板、部署核验、接入文档、安全加固（T-1616~T-1630）。
3. 大文件中转与 OpenI 桥：artifact 指针登记、本地分片/断点续传、OpenI backend 适配、push/pull、重试超时、prune/gc、一键 relay、FDE bundle/backup/migrate 集成、接口文档、操作手册、演示脚本/缓存（T-1631~T-1642）。
4. 安全与运维加固：hive 侧 external 提交安全、secret_scan、hiveteam agent status/quota、artifact 审计、文档更新、安全模型文档、多远端同步命令（T-1643~T-1649）。
5. 治理补齐与收口：fde-v06 / fde-v02 治理数据补齐；hive/hiveteam/lightmem/lightharness 四仓 verify；FDE v0.7 文档与验收记录（T-1650~T-1656）。

## 验证路径

1. 完成 fde-v07 Discovery 签字与轻量计划，`hive task new --from-discovery fde-v07` 创建 51 张卡（T-1606~T-1656）。
2. 四仓按依赖链实现并跑各自新判据 + 关联回归；E 线 verify 在真实仓全量判据 + 端到端反证（外部 Agent 全链路、artifact/OpenI mock 全链路、fresh seed 安装链路）。
3. 真实协调仓 `fde_check --dir . --strict` / `--require-demo --strict` 0 error 0 warn；`fde checklist fde-v05`/`fde-v06` 全通过；四仓多远端 main 对齐；T-1656 产出 `docs/FDE-v07落地验收.md` 并推齐 origin/gitcode/github。

## 明确不做

- 不接真实第三方 CA/电子签名、不发真实外网通知、不做真实客户计费。
- 外网 Agent 不直接访问 hive/gitea，不授予 main 写权限；外部提交只入审核队列。
- 不把大文件二进制、真实密钥或 token 写入 git/seed；演示 key 仅 `proofs/pilot-demo.key` 非敏感文件。
- 不改 FDE 卡类型/老卡行为，不虚构会签人。

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-30 | 首版 R237 计划：51 张卡（A10/B15/C12/D7/E7），T-1606~T-1656 | 第九轮启动：干净分发 + 外网 Agent 经 hiveteam 接入 + SCNet→OpenI 大文件中转，兼清第八轮治理/远端同步遗留 | 建立 v0.7 产品化基线，明确外网无 hive/gitea 直连与不落大文件边界 |