# FDE v0.6 落地验收记录（系列 fde-v06，2026-12-30）

> 系列：`fde-v06`（T-1547 ~ T-1592，共 46 张）。范围：hive / hiveteam / lightmem / lightharness 四仓 + E 线治理数据补齐 + 四张 verify + 文档收口。
> 计划：`plans/fde-v06-plan.md`；Discovery：`discovery/fde-v06.md`（已签字，签字人 skywalk（项目负责人））。
> 本记录对应收口卡 T-1592（`series_role: docs`）；验收日期：2026-12-30。

## 1. 结论

- **46/46 全部收口**：主线 A 11 张（T-1547~T-1557）+ 主线 B 14 张（T-1558~T-1571）+ 主线 C 8 张（T-1572~T-1579）+ 主线 D 6 张（T-1580~T-1585）+ 主线 E 7 张（T-1586~T-1592，含治理补齐、4 张 verify 与本 docs 卡）。
- 四仓 verify：hive T-1588 **86 passed** + `fde_check --strict` / `--require-demo --strict` 0 error 0 warn；hiveteam T-1589 **117 passed**；lightmem T-1590 **91 passed**；lightharness T-1591 **76 passed**（含 T-1440 共 110 passed）。
- 治理现状：fde-v05 已补齐 `contracts/fde-v05.json`、`tenants/default.json` 归属与 `discovery/fde-v05.attest.json` + `proofs/fde-v05.hmac.json`，`hive fde checklist fde-v05` 由 2 fail+1 warn 转为**全部通过**；lightharness `examples/fde_demo/demo.json` 已升 schema v2 且 `demo_manifest --strict` 通过。
- 本卡实测：见 §5（verify pytest 3 文件、`fde_check --strict` 与 `--require-demo --strict` 全绿）。

## 2. 主线 A–E 落地对照（计划 → 状态）

| 主线 | 交付 | 卡号 | 状态 |
|---|---|---|---|
| A. Hive 运营保障与发布工程化 | `discovery renewal-due`、`attest verify --all`、`fde bundle sign/verify`、`fde backup/restore`、`fde events`、`fde_check --profile`、`fde export --format md`、周报 v0.6、`fde release-notes`、`fde portfolio`、`fde_migrate --check` | T-1547 ~ T-1557（11 张） | 11/11 done |
| B. HiveTeam 业务视图 v0.6 | 修 T-1383 旧断言、`/api/business/ops`、审计 JSONL 链导出与归档、分享令牌管理、订阅筛选、健康趋势 SVG、卡片 CSV 导出、周报历史 diff、死信重投、审计统计、真实浏览器 E2E v4、部署核验 v0.6、文档+OpenAPI v0.6 | T-1558 ~ T-1571（14 张） | 14/14 done |
| C. LightMem 业务记忆 v0.6 | 快照 md/html 报告、diff 报告、历史验签、记忆离线包、query 阈值/limit、rules lint、敏感扫描、文档+样例 | T-1572 ~ T-1579（8 张） | 8/8 done |
| D. LightHarness Demo v0.6 | `demo_report compare`、`demo_smoke --fail-fast/--shard`、`demo_lint`、`demo_manifest --migrate-v1`、`demo_index --format md`、文档+静态测试 | T-1580 ~ T-1585（6 张） | 6/6 done |
| E. 治理补齐、四仓 verify 与文档收口 | fde-v05 治理数据补齐（T-1586）；fde_demo demo.json v2（T-1587）；四仓 verify（T-1588/T-1589/T-1590/T-1591）；文档收口+本验收记录（T-1592） | T-1586 ~ T-1592（7 张） | 7/7 收口 |

## 3. 四仓实测汇总（2026-12-30）

| 仓 | verify 卡 | 测试结果 | 端到端走查 / 反证摘要 |
|---|---|---|---|
| hive | T-1588 | **86 passed**（22 文件，292.41s）；`fde_check --strict` / `--require-demo --strict` 均 0 error 0 warn（1037 卡 / FDE 184 卡） | 真实协调仓 `fde checklist fde-v05` 全部通过（8 项 PASS）；`discovery renewal-due --days 30` 五组 OK；`discovery attest verify --all --key-file proofs/pilot-demo.key` ok:true checked=3 passed=3；`fde bundle fde-v05`（8 文件）+ `bundle sign`（fde.bundle.sig/v1）+ `bundle verify` 通过；`fde backup`（29 文件，跳过密钥类 1 个）+ `restore` dry-run exit 0；`fde events`/`fde export --format md`（10359 字节）/`fde release-notes`/`fde portfolio` exit 0；`fde_migrate --check` 通过；`doctor --fde` 如实报 internal-light 历史 fail+warn、fde-v06 治理未补 exit 1。反证：篡改交付包签名失败、restore 无 --force 拒绝、checklist 缺项 exit 1、profile release 缺项 10 warn exit 1、坏 schema JSON exit 1、造旧签字 renewal-due `[DUE] fde-v02 已 728.73 天` exit 1。 |
| hiveteam | T-1589 | **117 passed**（27 文件，113.91s）；T-1383 与 T-1508 同时通过 | 临时目录走查：`/api/business/ops` 200/share 403、audit export jsonl include_chain 含 prev_hash/entry_hash、`business_audit_prune.py --archive --apply` 归档后裁剪、share tokens jti 脱敏且 share 403、subscriptions 筛选与 target 脱敏、健康趋势内联 SVG 无外链、cards/export CSV 仅外部安全字段且跨组 share 403、history diff 缺周 404、dead-letter retry 一成一败、audit stats 统计；`post_release_verify.py --selftest` 17/17 全过；E2E v4 4 passed（本机已有 playwright，未 skip）。 |
| lightmem | T-1590 | **91 passed**（13 文件，11.18s） | 临时目录走查：report html 转义且无外链（md 无外链，按 T-1572 口径不转义 HTML）、diff 增删准确、history verify 正常 exit 0/篡改 exit 1/缺签名 exit 1、bundle verify 正常 exit 0/篡改 zip 内 snapshot.json exit 1、query `--min-score 2 --limit 1` count=1/total=2/limit=1、rules lint 坏正则 exit 1、scan 命中 phone_cn/email 且输出不含原文 exit 1。 |
| lightharness | T-1591 | **76 passed**（10 文件，30.46s；含 T-1440 共 11 文件 110 passed） | 临时目录走查：demo_report compare 回归/修复准确且坏输入 exit 2、smoke --fail-fast 首败即停（stopped_early=true）、--shard 1/2+2/2 合集完整、非法分片 exit 2、demo_lint 坏清单 strict exit 1（真实 examples --strict ok=true）、migrate-v1 dry-run 不写且二次迁移幂等、demo_index --format md 转义竖线无外链；同步 T-1520/T-1583/T-1440 旧 v1 断言为 v2 口径。 |

## 4. 逐卡对照（T-1547 ~ T-1592 → 状态与验收入口）

### T-1547

`续签提醒聚合：hive discovery renewal-due --days N [--json]`（hive）— 状态：done。
- 交付要点：`hive_discovery.py`：新增 `renewal_due(root, days=30, now=None)` + `format_renewal_due`（`fde.renewal/v1`：schema/days/groups[{series,signer,signed_at,age_days,due
- 判据：`python -m pytest -q tests/test_T1547_renewal_due.py tests/test_T1491_fde_check_sign_age.py`；实测 `8 passed in 28.14s`。

### T-1548

`批量凭证验签：hive discovery attest verify --all --key-file <key> [--json]`（hive）— 状态：done。
- 交付要点：`hive_discovery.py`：新增 `attest_verify_all(root, key_file=None)` + `format_attest_verify_all` + `_attest_fail_reason`（schema `fde.attest.verify.all/v1`：`ok/che
- 判据：`python -m pytest -q tests/test_T1548_attest_verify_all.py tests/test_T1492_discovery_attest_revoke.py`；实测 `8 passed in 129.61s (0:02:09)`。

### T-1549

`交付包签名：hive fde bundle sign <zip> --key-file + bundle verify --key-file`（hive）— 状态：done。
- 交付要点：`hive_fde.py`：新增 `fde.bundle.sig/v1` 旁路签名族——`sign_bundle`（写 `<zip>.sig.json`：zip 名/sha256/algorithm=HMAC-SHA256/at/mac；canonical=JSON{schema,zip_sha256,at} 紧凑
- 判据：`python -m pytest -q tests/test_T1549_fde_bundle_sign.py tests/test_T1498_fde_bundle.py`；实测 `8 passed in 126.58s (0:02:06)`。

### T-1550

`治理备份与恢复：hive fde backup --out <zip> + fde restore <zip> [--dry-run|--apply]`（hive）— 状态：done。
- 交付要点：`hive_fde.py`：新增 `fde.backup/v1` / `fde.restore/v1` 备份恢复族——`backup_governance` 递归打包 discovery/plans/contracts/tenants/proofs（跳过 `*.key/*.pem/*.p12/*.pfx/*.sec
- 判据：`python -m pytest -q tests/test_T1550_fde_backup_restore.py tests/test_T1498_fde_bundle.py`；实测 `8 passed in 91.73s (0:01:31)`。

### T-1551

`治理事件流：hive fde events [--group|--all] [--json]（fde.events/v1）`（hive）— 状态：done。
- 交付要点：`hive_fde.py`：新增 `build_events(root, group=None, all_groups=False)` + `format_events`（schema `fde.events/v1`：`{schema,group,events:[{at,group,kind,action,acto
- 判据：`python -m pytest -q tests/test_T1551_fde_events.py tests/test_T1451_discovery_history_verify.py tests/test_T1452_contract_lifecycle.py`；实测 `19 passed in 291.02s (0:04:51)`。

### T-1552

`发布档体检：fde_check --profile pilot|release + --require-tenant`（hive）— 状态：done。
- 交付要点：`hive_fde.py`：新增 `CHECK_PROFILES`（pilot = `strict+require_demo`；release = `strict+require_demo+require_cosign+require_attest+require_contract+max_sign_age_day
- 判据：`python -m pytest -q tests/test_T1552_fde_check_profile.py tests/test_T1379_fde_check.py`；实测 `17 passed in 55.42s`。

### T-1553

`Markdown 离线门户：hive fde export --format md [--out FILE]`（hive）— 状态：done。
- 交付要点：`hive_fde.py`：新增 `render_export_md(data)` + `_md_cell`：直接复用 `hive_fde_export.build_export` 的 `fde.export/v1` 数据结构，按组输出「摘要 / 风险清单 / 交付前检查清单 / 演示入口」四张 Markdown 
- 判据：`python -m pytest -q tests/test_T1553_fde_export_md.py tests/test_T1497_fde_export.py`；实测 `7 passed in 74.96s (0:01:14)`。

### T-1554

`周报 v0.6：fde_weekly.py 集成 checklist/risk/trend 与 --profile`（hive）— 状态：done。
- 交付要点：`scripts/fde_weekly.py`：新增 `run_checklist`（对各组 `hive_fde_checklist.build_checklist` 汇总成 `fde.checklist.all/v1`，坏组标 ok=False+fail≥1+error）、`run_risk`（复用 `hive_
- 判据：`python -m pytest -q tests/test_T1554_fde_weekly_v06.py tests/test_T1456_fde_weekly.py`；实测 `8 passed in 121.66s (0:02:01)`。

### T-1555

`发布说明：hive fde release-notes <组> [--out FILE] [--json]`（hive）— 状态：done。
- 交付要点：`hive_fde.py`：新增 `build_release_notes(root, group)` + `format_release_notes`（schema `fde.release_notes/v1`：`{schema,group,generated_at,total,groups:[{repo,ser
- 判据：`python -m pytest -q tests/test_T1555_fde_release_notes.py`；实测 `3 passed in 38.26s`。

### T-1556

`组合总览：hive fde portfolio [--json] [--out FILE]（fde.portfolio/v1）`（hive）— 状态：done。
- 交付要点：`hive_fde.py`：新增 `build_portfolio(root)` + `format_portfolio`（schema `fde.portfolio/v1`：`{schema,generated_at,summary,groups}`）：枚举 `discovery/` 下所有 `^fde-v[0-
- 判据：`python -m pytest -q tests/test_T1556_fde_portfolio.py tests/test_T1420_fde_brief.py`；实测 `6 passed in 68.26s (0:01:08)`。

### T-1557

`治理 schema 体检：scripts/fde_migrate.py --check [--json]`（hive）— 状态：done。
- 交付要点：新增 `scripts/fde_migrate.py`（仅 --check 只读模式）：扫描 `discovery/*.sign.json`（fde.sign/v1：series/doc/events 关键字段 + `hive_fde.verify_sign_chain` 哈希链）、`discovery/*.att
- 判据：`python -m pytest -q tests/test_T1557_fde_migrate_check.py`；实测 `4 passed in 55.28s`。

### T-1558

`修 T-1383 旧只读断言：收敛为除健康台账 POST 外不放行 /api/business 写路由`（hiveteam）— 状态：done。
- 判据：`python -m pytest -q tests/test_T1558_fix_t1383_guard.py tests/test_T1383_business_ui.py tests/test_T1508_business_health_history.py`；实测 `14 passed in 1.22s`。

### T-1559

`运营总览 API：GET /api/business/ops + scripts/business_ops.py`（hiveteam）— 状态：done。
- 判据：`python -m pytest -q tests/test_T1559_business_ops.py tests/test_dashboard_api.py`；实测 `2 passed in 1.23s`。

### T-1560

`审计 JSONL 链导出：GET /api/business/audit/export?format=jsonl&include_chain=1`（hiveteam）— 状态：done。
- 判据：`python -m pytest -q tests/test_T1560_business_audit_jsonl.py tests/test_T1503_business_audit_chain.py`；实测 `3 passed in 0.95s`。

### T-1561

`审计归档：business_audit_prune.py --archive <path>`（hiveteam）— 状态：done。
- 判据：`python -m pytest -q tests/test_T1561_business_audit_archive.py tests/test_T1460_business_audit_export.py tests/test_T1501_prune_now.py`；实测 `3 passed in 2.26s`。

### T-1562

`分享令牌管理：GET /api/business/share/tokens + 页面状态区`（hiveteam）— 状态：done。
- 判据：`python -m pytest -q tests/test_T1562_business_share_tokens.py tests/test_T1504_share_token_governance.py`；实测 `3 passed in 0.89s`。

### T-1563

`订阅筛选：GET /api/business/subscriptions 支持 channel/week/q 与 total`（hiveteam）— 状态：done。
- 判据：`python -m pytest -q tests/test_T1563_business_subscriptions_filter.py tests/test_T1507_business_subscriptions.py`；实测 `2 passed in 0.91s`。

### T-1564

`健康趋势内联 SVG：业务视图展示 /health/history 迷你图`（hiveteam）— 状态：done。
- 判据：`python -m pytest -q tests/test_T1564_business_health_svg.py tests/test_T1508_business_health_history.py tests/test_T1383_business_ui.py`；实测 `3 passed in 0.13s`。

### T-1565

`卡片 CSV 导出：GET /api/business/cards/export?format=csv`（hiveteam）— 状态：done。
- 判据：`python -m pytest -q tests/test_T1565_business_cards_export.py tests/test_T1509_business_cards_search.py`；实测 `1 passed in 0.81s`。

### T-1566

`周报历史 diff：GET /api/business/history/diff?from=&to=[&series=]`（hiveteam）— 状态：done。
- 判据：`python -m pytest -q tests/test_T1566_business_history_diff.py tests/test_T1459_business_history.py`；实测 `3 passed in 0.78s`。

### T-1567

`通知死信重投：business_notify.py dead-letter list/retry`（hiveteam）— 状态：done。
- 判据：`python -m pytest -q tests/test_T1567_business_dead_letter.py tests/test_T1458_business_notify_v2.py`；实测 `2 passed in 2.84s`。

### T-1568

`审计访问统计：GET /api/business/audit/stats?series=&days=7`（hiveteam）— 状态：done。
- 判据：`python -m pytest -q tests/test_T1568_business_audit_stats.py tests/test_T1503_business_audit_chain.py`；实测 `2 passed in 0.81s`。

### T-1569

`真实浏览器 E2E v4：运营总览/分享令牌区/健康 SVG/卡片导出入口`（hiveteam）— 状态：done。
- 判据：`python -m pytest -q tests/test_T1569_business_browser_e2e_v4.py tests/test_T1510_business_browser_e2e_v3.py`；实测 `42 passed in 9.34s`。

### T-1570

`部署与发布核验 v0.6：incremental.sh 闭包 + post_release_verify 新检查 + 上线清单`（hiveteam）— 状态：done。
- 判据：`python -m pytest -q tests/test_T1570_deploy_v06.py tests/test_T1511_deploy_v05.py`；实测 `46 passed in 78.37s (0:01:18)`。

### T-1571

`业务视图 v0.6 文档 + OpenAPI v0.6`（hiveteam）— 状态：done。
- 判据：`python -m pytest -q tests/test_T1571_business_docs_v06.py tests/test_T1502_business_openapi.py`；实测 `49 passed in 77.61s (0:01:17)`。

### T-1572

`快照报告：fde_memory report <file> --format md|html [--out FILE]`（lightmem）— 状态：done。
- 交付要点：`scripts/fde_memory.py` 新增 `report <file> [--format md|html] [--out FILE] [--redact-builtin phone_cn,email] [--json]`：输出业务术语/干系人/合规红线/数据 quirks/历史摘要，报告 schema
- 判据：`python -m pytest -q tests/test_T1572_fde_memory_report.py`；实测 `5 passed in 0.52s`。

### T-1573

`diff 报告：fde_memory diff <file1> <file2> --format md|html`（lightmem）— 状态：done。
- 交付要点：`scripts/fde_memory.py` 扩展 `diff <a> <b> [--format md|html] [--out FILE] [--json]`：复用既有 diff 语义（added/removed/changed）输出报告。
- 判据：`python -m pytest -q tests/test_T1573_fde_memory_diff_report.py tests/test_T1435_fde_memory_diff.py`；实测 `12 passed in 0.49s`。

### T-1574

`历史验签：fde_memory history verify <组> [--key-file] [--json]`（lightmem）— 状态：done。
- 交付要点：`scripts/fde_memory.py` 新增 `history verify <组> [--key-file KEY] [--history-dir DIR] [--json]`：遍历历史快照及 `<snap>.json.sig.json`，输出 `fde.memory.history.verify/v1`
- 判据：`python -m pytest -q tests/test_T1574_fde_memory_history_verify.py tests/test_T1515_fde_memory_sign_verify.py tests/test_T1468_fde_memory_history.py`；实测 `22 passed in 1.29s`。

### T-1575

`记忆离线包：fde_memory bundle <file> --out zip + bundle verify`（lightmem）— 状态：done。
- 交付要点：`scripts/fde_memory.py` 新增 `bundle <file> [--history-group G] [--rules FILE] [--out zip] [--history-dir DIR] [--json]`：打包 `snapshot.json`（若同目录有 `.sig.json` 一并
- 判据：`python -m pytest -q tests/test_T1575_fde_memory_bundle.py tests/test_T1515_fde_memory_sign_verify.py`；实测 `12 passed in 1.17s`。

### T-1576

`检索阈值/条数：fde_memory query --min-score N --limit N`（lightmem）— 状态：done。
- 交付要点：`scripts/fde_memory.py` 扩展 `query` 增加 `--min-score N`（缺省 1）与 `--limit N`（缺省不限）：结果按 score 降序后筛阈值再截断；负值/非整数 `拒绝：…` exit 2。
- 判据：`python -m pytest -q tests/test_T1576_fde_memory_query_limit.py tests/test_T1517_fde_memory_query_adv.py`；实测 `13 passed in 1.08s`。

### T-1577

`规则库体检：fde_memory rules lint FILE [--json]`（lightmem）— 状态：done。
- 交付要点：`scripts/fde_memory.py` 在 `rules` 下新增 `lint <FILE> [--json]`：校验规则名/正则编译/替换串（`replacement`/`replace`）/重复名等，输出 `fde.redact.rules.lint/v1` `{schema,ok,errors,war
- 判据：`python -m pytest -q tests/test_T1577_fde_memory_rules_lint.py tests/test_T1516_fde_memory_rules_io.py`；实测 `22 passed in 1.99s`。

### T-1578

`敏感扫描：fde_memory scan <file> [--rules FILE] [--builtin ...] [--json]`（lightmem）— 状态：done。
- 交付要点：`scripts/fde_memory.py` 新增 `scan <file> [--rules FILE] [--builtin phone_cn,email] [--json]`：递归扫描快照字符串字段，输出 `fde.memory.scan/v1` `{schema,file,ok,count,hits:[{
- 判据：`python -m pytest -q tests/test_T1578_fde_memory_scan.py tests/test_T1516_fde_memory_rules_io.py`；实测 `22 passed in 1.34s`。

### T-1579

`LightMem 业务记忆 v0.6 文档 + 样例 + 静态测试`（lightmem）— 状态：done。
- 交付要点：`docs/fde-memory.md` 追加 §9 v0.6 新增能力（report/diff 报告/history verify/bundle/query 边界/rules lint/scan），写明各输出 schema、exit 0/1/2 与默认行为不变、离线不外发边界，保留全部 v0.5 内容。
- 判据：`python -m pytest -q tests/test_T1579_fde_memory_docs_v06.py tests/test_T1518_fde_memory_docs_v05.py`；实测 `12 passed in 0.33s`。

### T-1580

`Demo 报告对比：demo_report.py compare --before/--after`（lightharness）— 状态：done。
- 交付要点：在 `scripts/demo_report.py` 增加 `compare --before JSON --after JSON [--format md|html] [--out FILE] [--json]`，保留原 `--smoke/--out` 报告模式兼容。
- 判据：`python -m pytest -q tests/test_T1580_demo_report_compare.py tests/test_T1522_demo_report.py`；实测 `16 passed in 7.02s`。

### T-1581

`冒烟增强：demo_smoke.py --fail-fast / --shard i/n`（lightharness）— 状态：done。
- 交付要点：`scripts/demo_smoke.py --all` 新增 `--fail-fast`：首个失败（含重试后仍失败）后停止剩余 demo，汇总 JSON 附 `stopped_early`（真提前停 true，全跑完 false）。
- 判据：`python -m pytest -q tests/test_T1581_demo_smoke_fail_fast_shard.py tests/test_T1521_demo_smoke_filter_retries_timeout.py`；实测 `18 passed in 9.94s`。

### T-1582

`Demo 清单体检：scripts/demo_lint.py --root examples [--strict]`（lightharness）— 状态：done。
- 交付要点：新增 `scripts/demo_lint.py`：递归扫描 `--root` 下所有 `demo.json`，输出 `demo.lint/v1` `{schema,ok,checked,issues:[{demo,level,code,detail}]}`；`--strict` 有 warn 也 exit 1，坏
- 判据：`python -m pytest -q tests/test_T1582_demo_lint.py tests/test_T1520_demo_manifest_strict.py`；实测 `19 passed in 6.83s`。

### T-1583

`清单迁移：demo_manifest.py --migrate-v1 <demo.json> [--out] [--dry-run]`（lightharness）— 状态：done。
- 交付要点：扩展 `scripts/demo_manifest.py` 新增 `--migrate-v1 <demo.json> [--out FILE] [--dry-run] [--json]`：v1 升 `schema_version: 2` 并据目录实际文件补 `expected_files`（递归排序，排除 demo
- 判据：`python -m pytest -q tests/test_T1583_demo_manifest_migrate.py tests/test_T1520_demo_manifest_strict.py`；实测 `17 passed in 8.82s`。

### T-1584

`Markdown 索引：demo_index.py --format md [--out FILE]`（lightharness）— 状态：done。
- 交付要点：`scripts/demo_index.py` 新增 `--format md`：输出紧凑 Markdown 表格，列为 `name/dir/description/ok`；`|` 转义为 `\|`，`\r\n/\r/\n` 统一转成 `<br>`，空值占位 `-`。
- 判据：`python -m pytest -q tests/test_T1584_demo_index_md.py tests/test_T1520_demo_manifest_strict.py`；实测 `15 passed in 5.54s`。

### T-1585

`Demo v0.6 文档更新 + 静态测试`（lightharness）— 状态：done。
- 交付要点：`docs/可演示Demo约定.md` 新增第 6 节「Demo v0.6 工具链」：覆盖 demo_report compare（--before/--after/--format md|html/--out，demo.report.compare/v1）、demo_smoke --fail-fast（stopp
- 判据：`python -m pytest -q tests/test_T1585_demo_docs_v06.py tests/test_T1523_demo_docs_v05.py`；实测 `9 passed in 3.18s`。

### T-1586

`fde-v05 治理数据补齐：合同/租户/外部凭证`（hive）— 状态：done。
- 交付要点：用既有 CLI 补齐 fde-v05 治理数据（不改 discovery/fde-v05.md 与 sign.json）：
- 判据：`python -m pytest -q tests/test_T1586_pilot_governance_v05.py`；实测 `6 passed in 1.03s`。

### T-1587

`既有 Demo 清单升 v2：examples/fde_demo/demo.json`（lightharness）— 状态：done。
- 交付要点：用 T-1583 的 `scripts/demo_manifest.py --migrate-v1 examples/fde_demo/demo.json`（先 --dry-run 预演）将清单升级为 `schema_version: 2`，自动补实际 `expected_files: [business_view
- 判据：`python -m pytest -q tests/test_T1587_fde_demo_manifest_v2.py`；实测 `4 passed in 2.49s`。

### T-1588

`hive 侧 FDE v0.6 收尾核验：全量判据 + fde_check strict/require-demo + 反证`（hive）— 状态：done。

- 卡面 22 个判据文件 **86 passed in 292.41s**；`fde_check --strict` 与 `--require-demo --strict` 均 0 error 0 warn（1037 卡 / FDE 184 卡）；真实协调仓走查 checklist fde-v05 全过、renewal-due/attest verify --all/bundle sign+verify/backup+restore/events/export md/release-notes/portfolio/fde_migrate --check 均 exit 0；反证：篡改交付包签名失败、restore 无 --force 拒绝、checklist 缺项 exit 1、profile release 缺项报错、坏 schema JSON exit 1、旧签字 renewal-due exit 1。

### T-1589

`hiveteam 侧业务视图 v0.6 收尾核验：全量回归 + 端到端走查 + 反证`（hiveteam）— 状态：done。

- 卡面 27 个判据文件 **117 passed in 113.91s**（T-1383 与 T-1508 同时通过）；临时目录走查 ops 200/share 403、audit jsonl include_chain 含 prev_hash/entry_hash、audit prune --archive、share tokens 脱敏且 share 403、subscriptions 筛选脱敏、健康 SVG 内联无外链、cards/export CSV 安全字段与跨组 403、history diff 缺周 404、dead-letter retry 一成一败、audit stats；`post_release_verify --selftest` 17/17 全过；E2E v4 4 passed（本机有 playwright 未 skip）。

### T-1590

`lightmem 业务记忆 v0.6 收尾核验：全量判据 + 临时目录走查 + 反证`（lightmem）— 状态：done。

- 卡面 13 个判据文件 **91 passed in 11.18s**；临时目录走查 report html 转义无外链、diff 新增准确、history verify 正常 exit 0/篡改与缺签名 exit 1、bundle verify 正常 exit 0/篡改 zip exit 1、query --min-score/--limit 的 count/total/limit 正确、rules lint 坏正则 exit 1、scan 命中脱敏不含原文 exit 1。

### T-1591

`lightharness Demo v0.6 收尾核验：全量判据 + demo v2 strict + 反证`（lightharness）— 状态：done。

- 卡面 10 个判据文件 **76 passed in 30.46s**（含 T-1440 共 11 文件 110 passed）；同步 T-1520/T-1583/T-1440 三处旧 v1 断言为 v2 口径（未改业务代码）；`demo_manifest --strict examples/fde_demo/demo.json` ok=true schema_version 2 exit 0；临时目录反证：demo_report compare 回归/修复准确且坏输入 exit 2、smoke fail-fast 首败即停、shard 1/2+2/2 合集完整、非法分片 exit 2、demo_lint 坏清单 strict exit 1、migrate-v1 dry-run 不写且幂等、demo_index md 转义正确无外链。

### T-1592

`FDE v0.6 文档收口 + 验收记录 docs/FDE-v06落地验收.md（hive 仓）`（hive）— 状态：done。

- 本卡更新 `docs/FDE落地.md`（保持 150 行内，新增 §13 v0.6 口径与链接）、`docs/操作手册.md` §17.5、`docs/使用指南.md` §11.5、`docs/任务卡模板.md` 模板 F v0.6 速查，新增本验收记录并在 `docs/FDE-v05落地验收.md` 末尾指向 v0.6；未改 discovery/plans 与代码/测试。

## 5. 本卡（T-1592）实测输出

```text
python -m pytest -q tests/test_T1376_fde_templates.py tests/test_T1385_fde_examples.py tests/test_T1395_template_v2.py
22 passed in 4.52s
python scripts/fde_check.py --dir . --strict
卡片扫描 1037 张（FDE 卡 184 张）
结果：全部通过（0 error，0 warn，strict）
python scripts/fde_check.py --dir . --require-demo --strict
卡片扫描 1037 张（FDE 卡 184 张）
结果：全部通过（0 error，0 warn，strict）
```

- 四仓 verify 摘要引用：T-1588（hive 86 passed）、T-1589（hiveteam 117 passed）、T-1590（lightmem 91 passed）、T-1591（lightharness 76 passed），详见 §3 与各卡 `.hive/summary.md`。
- 治理数据终态：`hive fde checklist fde-v05` → 结论「全部通过」，8 项 PASS（discovery_signed / plan_exists / contract_exists / tenant_assigned / attest_valid / demo_coverage / verify_cards_done / sign_fresh）。

## 6. 未做项与下一步

- **未做（按计划边界）**：不接真实第三方 CA/电子签名（继续 local-hmac 本地验签）、不发真实外网通知（本地 stub/验签）、不接真实线上 ECS 部署与真实在线 LLM、不做真实客户计费/结算；不改光明编译器行尾治本方案。
- **未覆盖治理缺口**：`fde_check --profile release` 在真实协调仓对 fde-v02/fde-v06 仍报缺 cosigner/attest/contract 共 10 条 warn（本系列只为 fde-v05 补齐治理数据，fde-v06 自身治理数据未纳入）；`doctor --fde` 对 internal-light 历史 fail 仍如实报出。
- **已清零的 v0.5 遗留**：fde-v05 合同/租户/外部凭证（T-1586）与 `examples/fde_demo/demo.json` v1（T-1587）；hiveteam T-1383 旧只读断言冲突（T-1558）已收敛且 T-1589 回归确认。
- **下一步**：按 `docs/操作手册.md` §17.5 与 `docs/使用指南.md` §11.5 执行 v0.6 运营保障/发布工程化命令；如需 `--profile release` 全绿，另开卡补齐 fde-v02/fde-v06 的 cosigner/attest/contract 与 fde-v06 治理数据。

> 后续版本：v0.7（T-1606～T-1656）验收记录见 `docs/FDE-v07落地验收.md`（已补齐 fde-v06/fde-v02 治理数据）。
