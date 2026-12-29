# FDE v0.3 试点组演示索引

> 适用组：`series: fde-v03`（35 张 FDE 卡，全部 `state: done`）。
> 每节一句话给出该卡**可打开 / 可运行的验收入口**（仓库内真实路径或命令）。
> 卡面 `demo_ref` 统一指向本文件对应锚点 `docs/FDE演示索引-v03.md#t-xxxx`。
> 路径约定：未标仓名的路径在 `hive` 仓；`hiveteam/`、`lightmem/`、`lightharness/` 前缀表示对应仓库根下路径。

## T-1415

`hive discovery renew` 续签与 `hive discovery diff` 字段级变更对比：`python3 hive.py --dir . discovery diff fde-v03` 可看字段级差异，实现在 `hive_discovery.py`，判据 `tests/test_T1415_discovery_renew_diff.py`。

## T-1416

多角色会签：`python3 hive.py --dir . discovery show fde-v03` 可看 `fde.sign/v1` 事件与会签人，能力由 `sign|renew --cosigner` 提供，判据 `tests/test_T1416_discovery_cosign.py`。

## T-1417

外部签署凭证登记与查看：`python3 hive.py --dir . discovery attest show fde-v03`（`fde.attest/v1`、`discovery/<组>.attest.json`），判据 `tests/test_T1417_discovery_attest.py`。

## T-1418

签约台账：`python3 hive.py --dir . contract list` / `contract show fde-v03`（`contracts/<组>.json`、`fde.contract/v1`），判据 `tests/test_T1418_contract_ledger.py`。

## T-1419

多租户模型：`python3 hive.py --dir . tenant list` / `tenant check`（`tenants/<租户>.json`、`fde.tenant/v1`），判据 `tests/test_T1419_tenant_model.py`。

## T-1420

一页 FDE 简报：`python3 hive.py --dir . fde brief fde-v03` 输出 Discovery / 凭证 / 台账 / 租户 / 计划合并只读视图，判据 `tests/test_T1420_fde_brief.py`。

## T-1421

`fde_check` v0.3 巡检与 `--require-cosign/attest/contract/demo`：`python3 scripts/fde_check.py --dir . --strict` 为真实协调仓入口，判据 `tests/test_T1421_fde_check_v03.py`。

## T-1422

FDE 周期度量：`python3 scripts/fde_digest.py --dir . --group fde-v03 --metrics` 输出签字到建卡/平均完成/demo 覆盖率，判据 `tests/test_T1422_fde_metrics.py`。

## T-1423

Windows 夹具 LF 行尾兼容修复：FDE 签字/巡检相关测试夹具统一 LF 写盘（见 `tests/test_T1379_fde_check.py`、`tests/test_T1393_fde_digest.py` 中 T-1423 注释），跨平台基线见 `check.sh` 与 `compat_baseline_T0608.py`。

## T-1424

业务视图多租户过滤：`config/tenants.json` + `GET /api/business?tenant=`（未知租户 404），实现见 `hiveteam/scripts/dashboard_api.py`，判据 `hiveteam/tests/test_T1424_business_tenant.py`。

## T-1425

业务审计查询：`GET /api/business/audit`（过滤/分页，share 调用 403），实现见 `hiveteam/scripts/dashboard_api.py`，判据 `hiveteam/tests/test_T1425_business_audit_api.py`。

## T-1426

业务快照与周对比：`hiveteam/scripts/business_snapshot.py` + `GET /api/business/diff`，判据 `hiveteam/tests/test_T1426_business_diff.py`。

## T-1427

业务周报订阅与 outbox：`hiveteam/scripts/business_notify.py`（`subscribe/list/run`，按周去重），判据 `hiveteam/tests/test_T1427_business_notify.py`。

## T-1428

通知发送适配器：`hiveteam/scripts/business_notify.py send`（默认 dry-run，失败落 outbox），判据 `hiveteam/tests/test_T1428_business_notify_send.py`。

## T-1429

业务健康度指标：`GET /api/business/metrics` 与看板指标条，实现见 `hiveteam/scripts/dashboard_api.py`，判据 `hiveteam/tests/test_T1429_business_metrics.py`。

## T-1430

客户只读页增强：打印样式 / 一键复制摘要 / 术语 tooltip，入口 `hiveteam/web/dashboard.html?view=business`，判据 `hiveteam/tests/test_T1430_business_share_polish.py`。

## T-1431

试测反馈汇总报告：`python3 hiveteam/scripts/business_trial_report.py`（台账汇总 md/json，空态如实），判据 `hiveteam/tests/test_T1431_trial_report.py`。

## T-1432

真实浏览器 E2E 走查：`python3 hiveteam/scripts/business_browser_e2e.py --allow-skip --json`（缺 playwright 如实 skip），判据 `hiveteam/tests/test_T1432_business_browser_e2e.py`。

## T-1433

部署与发布核验 v0.3：`hiveteam/deploy/incremental.sh` 与 `hiveteam/scripts/post_release_verify.py`（含 `--selftest`），判据 `hiveteam/tests/test_T1433_deploy_v03.py`。

## T-1434

业务视图 v0.3 文档收口：`hiveteam/docs/业务视图-v0.3.md`（另有 `业务视图.md`、`业务视图-客户只读链接.md` 同步更新），判据 `hiveteam/tests/test_T1434_business_docs_v03.py`。

## T-1435

业务记忆快照差异：`python3 lightmem/scripts/fde_memory.py diff <a> <b>`（md/json），判据 `lightmem/tests/test_T1435_fde_memory_diff.py`。

## T-1436

增量合并业务记忆：`python3 lightmem/scripts/fde_memory.py from-discovery --merge`（保留手工条目、按自然键去重），判据 `lightmem/tests/test_T1436_fde_memory_merge.py`。

## T-1437

业务记忆跨类检索：`python3 lightmem/scripts/fde_memory.py query <关键词> --json`，判据 `lightmem/tests/test_T1437_fde_memory_query.py`。

## T-1438

可配置脱敏规则：`python3 lightmem/scripts/fde_memory.py redact --rules <规则>` + `check --summary`，判据 `lightmem/tests/test_T1438_fde_memory_rules.py`。

## T-1439

LightMem 业务记忆 v0.3 文档与样例：`lightmem/docs/fde-memory.md` + `lightmem/examples/fde-memory/`，判据 `lightmem/tests/test_T1439_fde_memory_docs.py`。

## T-1440

可演示 Demo 约定与清单校验：`lightharness/scripts/demo_manifest.py examples/fde_demo --json`、`lightharness/docs/可演示Demo约定.md`，判据 `lightharness/tests/test_T1440_demo_manifest_v2.py`。

## T-1441

演示件索引扫描：`python3 lightharness/scripts/demo_index.py --root lightharness/examples --json`，判据 `lightharness/tests/test_T1441_demo_index.py`。

## T-1442

本地只读 Demo 静态托管：`python3 lightharness/scripts/demo_serve.py --root lightharness/examples --check --json`（越界路径 404），判据 `lightharness/tests/test_T1442_demo_serve.py`。

## T-1443

批量 Demo 冒烟校验：`python3 lightharness/scripts/demo_smoke.py --all --root lightharness/examples --json`，判据 `lightharness/tests/test_T1443_demo_smoke_all.py`。

## T-1444

fde-v02 试点组 demo 补齐：`docs/FDE演示索引.md`（29 卡入口）+ 25 张卡 `demo_ref`，判据 `tests/test_T1444_demo_coverage.py`。

## T-1445

hive 侧 FDE v0.3 收尾核验：核验记录见 `results/T-1445.json`，复跑入口为 `python3 scripts/fde_check.py --dir . --strict` 与卡面 verify 的 pytest 全量回归。

## T-1446

hiveteam 侧业务视图 v0.3 收尾核验：核验记录见 `results/T-1446.json`，复跑入口为卡面 verify 列出的 hiveteam 测试全量回归与端到端走查。

## T-1447

lightmem 业务记忆 v0.3 收尾核验：核验记录见 `results/T-1447.json`，复跑入口为卡面 verify 列出的 lightmem 测试全量回归。

## T-1448

lightharness Demo v0.3 收尾核验：核验记录见 `results/T-1448.json`，复跑入口为卡面 verify 列出的 lightharness 测试全量回归与 `demo_smoke.py --all`。

## T-1449

FDE v0.3 文档收口与验收记录：`docs/FDE-v03落地验收.md`（主线 A–E 对照 + 逐卡对照 + 实测输出），文档守卫判据见 `tests/test_T1376_fde_templates.py` 等。