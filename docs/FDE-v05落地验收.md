# FDE v0.5 落地验收记录（系列 fde-v05，2026-12-30）

> 系列：`fde-v05`（T-1491 ~ T-1530，共 40 张）。范围：hive / hiveteam / lightmem / lightharness 四仓 + 试点补齐 + 四张 verify + 文档收口。
> 计划：`plans/fde-v05-plan.md`；Discovery：`discovery/fde-v05.md`（已签字，签字人 skywalk（项目负责人））。
> 本记录对应收口卡 T-1530（`series_role: docs`）；验收日期：2026-12-30。

## 1. 结论

- **40/40 全部收口**：主线 A 10 张（T-1491~T-1500）+ 主线 B 12 张（T-1501~T-1512）+ 主线 C 6 张（T-1513~T-1518）+ 主线 D 5 张（T-1519~T-1523）+ 主线 E 7 张（T-1524~T-1530，含 4 张 verify 与本 docs 卡）。
- 四仓 verify 结果：hive T-1526 **272 passed** + `fde_check --strict` / `--require-demo --strict` 0 error 0 warn；lightmem T-1528 **178 passed**；lightharness T-1529 **124 passed**；hiveteam T-1527 **442 passed / 1 failed**（唯一红灯为既有 `test_T1383_business_ui.py` 旧断言与 T-1508 新增 `POST /api/business/health/record` 冲突，v0.5 重点 42 tests 全绿，详见 §3、§5、§6）。
- 真实协调仓本卡 verify：3 个 FDE 模板/样例/模板 v0.2 测试文件 **22 passed in 6.52s**；`python scripts/fde_check.py --dir . --strict` 与 `--require-demo --strict` 均 **987 张卡（FDE 卡 138 张）→ 全部通过（0 error，0 warn，strict）exit 0**。
- 治理数据现状：fde-v04 已补合同/租户/local-hmac 外部凭证（T-1524）；fde-v05 目前仅有 Discovery、计划与 40 张卡，**尚未补合同/租户/外部凭证**，`fde checklist fde-v05` 如实报 2 fail + 1 warn（详见 §5）。

## 2. 主线 A–E 落地对照（计划 → 状态）

| 主线 | 交付 | 卡号 | 状态 |
|---|---|---|---|
| A. Hive FDE v0.5 交付前体检与离线交付 | `fde_check --max-sign-age-days`；`discovery attest revoke`；`contract milestone add/list/done`；`tenant audit`；`fde risk`；`fde checklist`；`fde export`；`fde bundle`/`bundle verify`；`scripts/fde_trend_report.py`；`doctor --fde` | T-1491 ~ T-1500（10 张） | 10/10 done |
| B. HiveTeam 业务视图 v0.5 | 修复 prune 判据日期硬编码；OpenAPI 导出；审计哈希链与 verify；分享令牌 ttl/expire/revoke/list；分享限流 429；通知 webhook HMAC 签名；只读订阅清单；健康历史趋势；卡片搜索/筛选/分页；真实浏览器 E2E v3；部署与发布核验；v0.5 文档收口 | T-1501 ~ T-1512（12 张） | 12/12 done |
| C. LightMem 业务记忆 v0.5 | `history prune --keep` + `history diff`；快照 `merge`；`sign`/`verify`；规则库 `export/import/test`；检索增强 `query --field/--any/--json`；v0.5 文档样例 | T-1513 ~ T-1518（6 张） | 6/6 done |
| D. LightHarness Demo v0.5 | `demo_hub.py` 统计/筛选/搜索/`--title`；`demo_manifest --strict` + `demo_index --format csv`；`demo_smoke --filter/--retries/--timeout`；`demo_report.py` HTML 汇总；v0.5 文档 | T-1519 ~ T-1523（5 张） | 5/5 done |
| E. 试点补齐与收口 | fde-v04 治理数据补齐（T-1524）；跨组 FDE 演示总览（T-1525）；四仓 verify（T-1526~T-1529）；文档收口 + 本验收记录（T-1530） | T-1524 ~ T-1530（7 张） | 7/7 收口（T-1530 随本卡合入 done） |

## 3. 四仓实测汇总（2026-12-30）

| 仓 | verify 卡 | 测试结果 | 端到端走查 / 反证摘要 |
|---|---|---|---|
| hive | T-1526 | **272 passed**（44 个判据文件，1182.99s） | 真实协调仓 `fde_check --strict` / `--require-demo --strict` 0 error 0 warn（985 卡 / FDE 138 卡）；`fde risk --all --json` exit 0（fde-v05 risk=ok）；`fde export --all --format html` exit 0（10786 字节、0 外链）；`fde bundle fde-v05 --out ...`（4 文件）+ `bundle verify --json` ok:true；`doctor --fde --json` 输出 `fde.doctor/v1`（exit 1：fde-v03/v04 checklist=ok，fde-v05 缺项 fail，internal-light 历史 fail+warn）；`attest verify fde-v04 --key-file` ok:true/proof_ok/doc_sha_ok/mac_ok；`discovery verify fde-v04 --json` ok:true/chain_ok/doc_sha_match；`fde_trend_report.py --json` schema `fde.trend.report/v1`（台账空 points=[]）。反证由 T1491~T1500 等判据覆盖：篡改 bundle 失败、吊销 revoked:true/exit1、旧签字 stale_discovery warn、tenant audit 冲突/孤儿、milestone ended 拒绝、checklist 缺项 exit1、risk high exit1。 |
| hiveteam | T-1527 | **442 passed / 1 failed**（52 文件，483.70s）；重点 42 tests **passed in 19.55s** | 卡面 52 文件唯一红灯为既有 `tests/test_T1383_business_ui.py::test_business_view_block_has_no_write_action_controls`（旧断言禁止 `do_POST` 出现 `/api/business`，与 T-1508 新增 `POST /api/business/health/record` 冲突，基线测试未随新接口更新）。v0.5 重点 `test_T1460/T1501/T1502~T1509` 42 passed（含 `--now`/相对日期、openapi 200/share 403、审计链 verify→篡改 ok:false、token ttl/过期 403 share_expired/revoke 403 share_revoked、限流 429+Retry-After+审计行、notify 验签无密钥泄露、subscriptions 脱敏、health history、cards 搜索分页及跨组 share 403）；`post_release_verify.py --selftest` 14/14 全过；E2E 缺 playwright 时如实 skip。按卡面「不改代码/测试/卡面，发现缺陷如实记录」，人工收口并留待后续收敛该旧断言。 |
| lightmem | T-1528 | **178 passed**（19 个判据文件，13.99s） | 临时目录 `G:\t\lm_e2e_1528`：`history save` 3 版；`history prune g --keep 1` 默认 dry-run 3→3，`--apply` 后 3→1（deleted_count=2，freed_bytes=665）；`sign`（`fde.memory.sig/v1`，HMAC-SHA256）→ `verify` ok:true/sha_ok/mac_checked/mac_ok exit 0，篡改快照后 verify exit 1（sha_ok/mac_ok=false）；`query "回款" --file --json` 命中 1 条 glossary；`rules list --json` 正常；merge/diff/rules export-import-test/query AND/--any/--field 由 T1514/T1516/T1517 覆盖通过。 |
| lightharness | T-1529 | **124 passed**（15 个判据文件，34.93s） | `demo_smoke.py examples/fde_demo --json` exit 0 ok:true；`demo_hub.py --root examples --json --title "Smoke Hub"` schema demo.hub/v1、count=1、stats ok=1/failed=0/unknown=0、HTML 3876 字节无外链；`demo_index.py --format csv` 表头 `name,dir,manifest,description,ok`；`demo_smoke --all --filter fde --retries 1 --json` ok:true total=1/passed=1；`demo_report.py --out report.html --json` exit 0 无外链、坏输入 exit 2；`demo_manifest --strict` 对既有 v1 样例报错 exit 1，临时目录补 `schema_version:2`+`expected_files` 后 strict exit 0（strict 逻辑正确，既有样例非阻塞遗留）。 |

## 4. 逐卡对照（T-1491 ~ T-1530 → 状态与验收入口）

### T-1491

`fde_check 签字新鲜度门禁：--max-sign-age-days N（warn stale_discovery）`；test：`tests/test_T1491_fde_check_sign_age.py`。

### T-1492

外部凭证吊销：`hive discovery attest revoke` + `attest verify` 识别已吊销；test：`tests/test_T1492_discovery_attest_revoke.py`。

### T-1493

合同里程碑：`hive contract milestone add/list/done`（`contract show` 输出进度）；test：`tests/test_T1493_contract_milestone.py`。

### T-1494

租户一致性体检：`hive tenant audit`（`fde.tenant.audit/v1`）；test：`tests/test_T1494_tenant_audit.py`。

### T-1495

跨组风险清单：`hive fde risk [--group|--all] [--json] [--out]`（`fde.risk/v1`）；test：`tests/test_T1495_fde_risk.py`。

### T-1496

交付前检查清单：`hive fde checklist <组> [--json]`（`fde.checklist/v1`）；test：`tests/test_T1496_fde_checklist.py`。

### T-1497

离线门户导出：`hive fde export [<组>|--all] --format html|json [--out]`（`fde.export/v1`，无外链）；test：`tests/test_T1497_fde_export.py`。

### T-1498

离线交付包：`hive fde bundle <组> --out <zip>` + `hive fde bundle verify <zip>`；test：`tests/test_T1498_fde_bundle.py`。

### T-1499

趋势报告：`scripts/fde_trend_report.py`（环比表 + 阈值告警，`fde.trend.report/v1`）；test：`tests/test_T1499_fde_trend_report.py`。

### T-1500

doctor FDE 摘要：`hive doctor --fde [--json]`（`fde.doctor/v1`）；test：`tests/test_T1500_doctor_fde.py`。

### T-1501

修 T-1460 prune 判据日期硬编码：CLI 增加 `--now ISO8601` + 判据改相对日期；test：`tests/test_T1501_prune_now.py`。

### T-1502

OpenAPI 导出：`scripts/business_openapi.py` + `GET /api/business/openapi`；test：`tests/test_T1502_business_openapi.py`。

### T-1503

审计哈希链：写入带 `prev_hash`/`entry_hash` + `GET /api/business/audit/verify`；test：`tests/test_T1503_business_audit_chain.py`。

### T-1504

分享令牌治理：`--ttl`/`--expires-at` 过期 + revoke/list 吊销清单；test：`tests/test_T1504_share_token_governance.py`。

### T-1505

分享访问限流：每 jti 每分钟 N 次（429 `rate_limited` + `Retry-After`）；test：`tests/test_T1505_share_rate_limit.py`。

### T-1506

通知 webhook 签名：`send --secret-file` → `X-Hive-Signature`（HMAC-SHA256）；test：`tests/test_T1506_business_notify_sign.py`。

### T-1507

只读订阅清单：`GET /api/business/subscriptions` + 页面订阅区；test：`tests/test_T1507_business_subscriptions.py`。

### T-1508

健康检查历史趋势：台账 `HIVE_BUSINESS_HEALTH_LEDGER` + `GET /api/business/health/history`；test：`tests/test_T1508_business_health_history.py`。

### T-1509

卡片搜索/筛选/分页：`GET /api/business/cards`（外部安全字段）；test：`tests/test_T1509_business_cards_search.py`。

### T-1510

真实浏览器 E2E v3：卡片搜索 / 订阅区 / 健康趋势 / 过期吊销提示页；test：`tests/test_T1510_business_browser_e2e_v3.py`。

### T-1511

部署与发布核验 v0.5：`incremental.sh` 补齐 + `post_release_verify` 新检查 + 上线清单；test：`tests/test_T1511_deploy_v05.py`。

### T-1512

业务视图 v0.5 文档收口：`hiveteam/docs/业务视图-v0.5.md` + 更新业务视图文档；test：`tests/test_T1512_business_docs_v05.py`。

### T-1513

版本清理与版本对比：`fde_memory history prune --keep N` + `history diff <ts1> <ts2>`；test：`tests/test_T1513_fde_memory_history_prune_diff.py`。

### T-1514

快照合并：`fde_memory merge <base> <theirs> --out FILE [--prefer base|theirs] [--force]`；test：`tests/test_T1514_fde_memory_merge_snapshots.py`。

### T-1515

快照签名与验签：`fde_memory sign / verify`（`fde.memory.sig/v1`，HMAC-SHA256）；test：`tests/test_T1515_fde_memory_sign_verify.py`。

### T-1516

规则库导入导出与试跑：`fde_memory rules export/import/test`；test：`tests/test_T1516_fde_memory_rules_io.py`。

### T-1517

检索增强：`fde_memory query --field/--any/--json`；test：`tests/test_T1517_fde_memory_query_adv.py`。

### T-1518

LightMem 业务记忆 v0.5 文档 + 样例 + 静态测试；test：`tests/test_T1518_fde_memory_docs_v05.py`。

### T-1519

`demo_hub.py` 增强：统计条 + 状态筛选/搜索 + `--title`；test：`tests/test_T1519_demo_hub_enhance.py`。

### T-1520

`demo_manifest --strict` + `demo_index --format csv`；test：`tests/test_T1520_demo_manifest_strict.py`。

### T-1521

`demo_smoke.py` 增强：`--filter` / `--retries` / `--timeout`；test：`tests/test_T1521_demo_smoke_filter_retries_timeout.py`。

### T-1522

HTML 汇总报告：`scripts/demo_report.py`（单文件无外链）；test：`tests/test_T1522_demo_report.py`。

### T-1523

Demo v0.5 文档更新 + 静态测试；test：`tests/test_T1523_demo_docs_v05.py`。

### T-1524

fde-v04 试点治理数据补齐：`contracts/fde-v04.json`、`tenants/default.json`（fde-v04 归属）、`discovery/fde-v04.attest.json` + `proofs/fde-v04.hmac.json`；test：`tests/test_T1524_pilot_governance_v04.py`。

### T-1525

跨组 FDE 演示总览：`docs/FDE演示总览.md` + `scripts/fde_demo_overview.py`（生成/校验）；test：`tests/test_T1525_fde_demo_overview.py`；`fde_demo_overview.py --check` 通过。

### T-1526

hive 侧 FDE v0.5 收尾核验：**272 passed**（44 文件）+ `fde_check --strict`/`--require-demo --strict` 0 error 0 warn + 真实仓 CLI 与反证通过（见 §3、§5）；零改动 verify 卡人工判绿收口。

### T-1527

hiveteam 侧业务视图 v0.5 收尾核验：**442 passed / 1 failed**（唯一红灯既有 T1383 旧断言与 T1508 健康台账 POST 路由冲突）+ 重点 42 tests 全绿 + `post_release_verify --selftest` 14/14；按卡面如实记录、不改测试，人工收口，旧断言待后续收敛（见 §3、§6）。

### T-1528

lightmem 业务记忆 v0.5 收尾核验：**178 passed**（19 文件）+ 临时目录 history prune/sign/verify/query/rules 走查与篡改反证通过（见 §3）。

### T-1529

lightharness Demo v0.5 收尾核验：**124 passed**（15 文件）+ `demo_smoke`/`demo_hub`/`demo_index --format csv`/`demo_report`/`demo_manifest --strict` 走查通过；既有 `examples/fde_demo/demo.json` 仍为 v1（strict 报错 exit 1，非阻塞遗留，见 §6）。

### T-1530

FDE v0.5 文档收口：本记录 + `docs/FDE落地.md`（**150 行**，补 v0.5 节点、治理现状与 §12）+ `docs/操作手册.md` §17.4 + `docs/使用指南.md` §11.5 + `docs/任务卡模板.md` 模板 F 补充 + `docs/FDE-v04落地验收.md` 末尾追加一行；本卡 verify：模板守卫 **22 passed in 6.52s**、`fde_check --strict` 与 `--require-demo --strict` 987 卡 / FDE 138 卡 0 error 0 warn exit 0。

## 5. 实测输出摘录

```
# T-1526（hive）
272 passed in 1182.99s (0:19:42)
卡片扫描 985 张（FDE 卡 138 张）
结果：全部通过（0 error，0 warn，strict）   # --strict 与 --require-demo --strict 均 exit 0
fde bundle verify G:\t\T1526_fde-v05.zip --json -> {"schema":"fde.bundle.verify/v1","ok":true,...}
discovery attest verify fde-v04 --key-file proofs/pilot-demo.key --json -> ok:true proof_ok:true doc_sha_ok:true mac_checked:true mac_ok:true
discovery verify fde-v04 --json -> ok:true chain_ok:true doc_sha_match:true

# T-1527（hiveteam）
442 passed, 1 failed in 483.70s（fail: test_T1383_business_ui.py::test_business_view_block_has_no_write_action_controls）
重点 10 文件：42 passed in 19.55s
post_release_verify.py --selftest -> selftest 全过（14 例）

# T-1528（lightmem）
178 passed in 13.99s
history prune g --keep 1（dry-run 3→3；--apply 3→1，deleted_count=2 freed_bytes=665）
sign -> fde.memory.sig/v1 -> verify ok:true sha_ok:true mac_checked:true mac_ok:true；篡改后 verify exit 1

# T-1529（lightharness）
124 passed in 34.93s
demo_smoke.py examples/fde_demo --json -> ok:true
demo_hub.py --root examples --json --title "Smoke Hub" -> count=1 stats.ok=1/failed=0/unknown=0；HTML 3876 bytes 0 外链

# T-1530（本卡，hive）
22 passed in 6.52s
卡片扫描 987 张（FDE 卡 138 张）
结果：全部通过（0 error，0 warn，strict）   # --strict 与 --require-demo --strict 均 exit 0
--max-sign-age-days 1 --strict -> 0 error, 2 warn（fde-v02/fde-v03 stale_discovery），exit 1（反证）
```

治理数据现状（`hive fde checklist fde-v05 --json`，截至 T-1530 收口）：`discovery_signed/plan_exists/demo_coverage(39/40 done 卡，本卡完成后为 40)/verify_cards_done(4=4)/sign_fresh` 通过；`contract_exists`（缺 `contracts/fde-v05.json`）、`tenant_assigned`（无租户认领 fde-v05）为 **fail**；`attest_valid`（无 `discovery/fde-v05.attest.json`）为 **warn**；整体 `ok:false` exit 1。fde-v04 已具备合同、租户与 local-hmac 外部凭证。

## 6. 未做项与下一步

- **遗留缺陷**：hiveteam `tests/test_T1383_business_ui.py` 的只读断言把 `do_POST` 出现任意 `/api/business` 判红，T-1508 新增 `POST /api/business/health/record` 后形成基线冲突；本系列 verify 卡禁止改测试/代码，已人工收口并留痕，下一步单独开卡把断言收敛为「除 `/api/business/health/record` 外 `/api/business` 不在 do_POST」并复跑 T-1527 的 52 文件。
- **治理数据缺口**：fde-v05 尚未补 `contracts/fde-v05.json`、租户认领与 `discovery/fde-v05.attest.json`，因此 `fde checklist fde-v05`/`doctor --fde` 仍报 fail；需按 T-1524 同口径补齐后再复跑 checklist。
- **既有样例**：`lightharness/examples/fde_demo/demo.json` 仍为 schema v1，`demo_manifest --strict` 会如实报错 exit 1；strict 逻辑正确，待样例升级 v2。
- **未做**：真实第三方 CA/电子签名、真实外网通知、计费结算、真实 ECS 部署联调与真实浏览器 E2E（缺 playwright 时如实 skip）。
- **下一步**：按 `docs/FDE落地.md` §12 与 `docs/操作手册.md` §17.4 使用交付前体检（`fde_check --max-sign-age-days`、`fde risk`、`fde checklist`、`fde export`、`fde bundle`/`bundle verify`、`fde_trend_report.py`、`doctor --fde`），补齐 fde-v05 治理数据并收敛上述旧测试断言。

> 后续：FDE v0.6（fde-v06，T-1547～T-1592）已补齐本系列遗留的 fde-v05 治理数据（合同/租户/外部凭证）与 fde_demo v2，见 [FDE-v06落地验收](FDE-v06落地验收.md)。
