# FDE v0.4 落地验收记录（系列 fde-v04，2026-12-29）

> 系列：`fde-v04`（T-1450 ~ T-1483，共 34 张）。范围：hive / hiveteam / lightmem / lightharness 四仓 + 试点补齐 + 四张 verify + 文档收口。
> 计划：`plans/fde-v04-plan.md`；Discovery：`discovery/fde-v04.md`（已签字，签字人 skywalk（项目负责人））。
> 本记录对应收口卡 T-1483（`series_role: docs`）；验收日期：2026-12-29。

## 1. 结论

- **34/34 全部完成**：主线 A 7 张（T-1450~T-1456）+ 主线 B 11 张（T-1457~T-1467）+ 主线 C 5 张（T-1468~T-1472）
  + 主线 D 4 张（T-1473~T-1476）+ 主线 E 7 张（T-1477~T-1483，含 4 张 verify 与本 docs 卡）。
- 真实协调仓 `python scripts/fde_check.py --dir . --strict`：**938 张卡（FDE 卡 98 张）→ 全部通过（0 error，0 warn，strict）exit 0**。
- 全仓 demo 覆盖 `python scripts/fde_check.py --dir . --require-demo --strict`：**0 error，0 warn，strict，exit 0**（`missing_demo_ref` 55 → 0；98 张 FDE 卡 demo 覆盖率 100%）。
- 本卡验收命令全绿：3 个 FDE 模板/样例/模板 v0.2 测试文件 **22 passed**；`fde_check --strict` exit 0。
- 四条项目线 verify 卡全绿：hive T-1479 **229 passed**、hiveteam T-1480 **386 passed**、lightmem T-1481 **120 passed**、
  lightharness T-1482 **91 passed**；试点补齐 T-1477 **5 passed** + T-1478 **4 passed**。

## 2. 主线 A–E 落地对照（计划 → 状态）

| 主线 | 交付 | 卡号 | 状态 |
|---|---|---|---|
| A. Hive FDE v0.4 治理与周报 | local-hmac 凭证签发/验签 `fde.attest.hmac/v1`、`discovery history/verify` 事件史与验链、`contract renew/end/expiring` 合同生命周期、`tenant assign/remove` + `status --tenant` 按租户看板、`fde brief --all` 多组简报、`fde_digest --record/--trend` 指标台账趋势、`scripts/fde_weekly.py` 周流程编排 | T-1450 ~ T-1456（7 张） | 7/7 done |
| B. HiveTeam 业务视图 v0.4 | 全接口统一 `tenant=`、通知 v2（飞书/邮件模板 + 重试/死信）、周报历史归档 `/api/business/history`、审计 from/to + `/audit/export` + prune、健康检查 `/api/business/health`、`/api/tenants` + 租户下拉、卡片详情 `/api/business/card`、分享统计 `/share/stats`、E2E v2、部署与发布核验 v0.4、文档收口 | T-1457 ~ T-1467（11 张） | 11/11 done |
| C. LightMem 业务记忆 v0.4 | 快照历史 `history save/list/restore`、发布 `publish --to`、合并策略 `--merge --strategy`、内置脱敏规则 `rules list` + `redact --builtin`、v0.4 文档与样例 | T-1468 ~ T-1472（5 张） | 5/5 done |
| D. LightHarness Demo v0.4 | `demo_hub.py` 多 root 静态总览、`demo_serve.py --index` 目录首页、`demo_smoke.py --jobs/--junit-xml` 并行+JUnit、Demo v0.4 文档 | T-1473 ~ T-1476（4 张） | 4/4 done |
| E. 试点补齐与收口 | fde-v03 演示索引 + 31 卡 `demo_ref`（T-1477）、试点治理数据（T-1478）、四仓 verify（T-1479~T-1482）、文档收口 + 本验收记录（T-1483） | T-1477 ~ T-1483（7 张） | 7/7（T-1483 随本卡合入 done） |

## 3. 四仓实测汇总（2026-12-29）

| 仓 | verify 卡 | 测试结果 | 端到端走查 / 反证摘要 |
|---|---|---|---|
| hive | T-1479 | **229 passed**（33 个测试文件） | 临时协调仓 e2e：`attest verify` 正常 ok/mac_ok=true；篡改 proof → exit 1 ok=false；错 key → mac_ok=false；无 key → mac_checked=false ok=true；`discovery history` 事件 1 行 + `verify` ok/chain_ok/doc_sha_match=true，改文档后 exit 1 doc_sha_match=false；`contract expiring` days_left=12 → `renew` 成功 → `end` 成功 → end 后 `renew` exit 1 拒绝；`tenant assign` 冲突 exit 1 且文件字节不变、`status --tenant t1` 仅返回 T-9101/T-9102；`fde_digest --metrics --record` 连续两行 + `--trend` 输出 `fde.trend/v1` 含 `done_delta/blocked_delta/avg_done_seconds_delta/demo_coverage_delta`；`fde_weekly.py` 坏数据 exit 1 仍产出 `2026-W53.md`（含未通过）且 `ok=false`；`fde brief --all --json` schema `fde.brief.all/v1` 含 fde-v02/v03/v04。真实仓 `fde_digest --metrics`：cards_total 98 / done 91（E 线关闭前）/ demo_coverage 1.0。 |
| hiveteam | T-1480 | **386 passed**（40 个测试文件） | 临时目录 e2e：`overview?tenant=t1` 200 仅 alpha/alpha2；`tenant=ghost` 404 `tenant_not_found`；`diff?series=beta&tenant=t1` 403 `tenant_scope_denied`；share 跨租户 403 `share_scope_denied`；`metrics/report/audit` 合法租户 200、幽灵 404；`/api/tenants` 200（t1=2,t2=1 不泄漏 series），share 403；`card` 200 字段集合 8 项且无 `blocked_reason/card_title/doubao-mac/"state"`，share 跨组 403；`health?series=alpha` 200 status=ok 3 项全 true，`series=beta` warn（snapshot_recent/signed_not_stale=false），缺 series 400；`share/stats` 200 total=9，带 share 403 `audit_forbidden`；`audit/export?format=csv` 200 `text/csv` + 表头 `at,jti,series,ok,reason`；`audit/prune --apply` 2 → keep 1 / delete 1；notify format feishu/email 结构正确，stub `[500,200] --retries 1` → sent_ok attempts=2，`[500,503,502] --retries 2` → exit 1 dead_letter attempts=3；`run --week 2026-W53` archive written → `history` 列表/单周 200/缺失周 404；`business_browser_e2e.py --allow-skip --json` ok/skipped=true；`post_release_verify.py --selftest` 12/12 全过（含 health 缺失红/warn 绿）。 |
| lightmem | T-1481 | **120 passed**（13 个测试文件） | 临时目录 e2e：`history save` 两版 → `history list` 2 条按时间升序（snap/at/bytes/sha256/path）；`restore` dry-run 不创建文件，`--apply` 还原旧版，无 `--force` 冲突 exit 2、`--force` 覆盖；`publish --to` written → unchanged → 改内容无 `--force` exit 1 → `--force` 覆盖 → `--dry-run` 字节不变；`from-discovery --merge --strategy` keep-existing 保留手工 MOU 含义、prefer-draft 覆盖 MOU 且保留手工术语、report-only + `--force` 字节不变并输出 added/overwritten/conflicts；`rules list` 6 条内置规则；`redact --builtin phone_cn,email` 命中 2（email 1 + phone_cn 1），输出副本手机号/邮箱已移除，基础样例 0 误报，未知规则 exit 2；样例 `internal-light.memory.json` 及复制为规范名后的 v03/v04 均 `check --strict` ok=true。 |
| lightharness | T-1482 | **91 passed**（10 个测试文件） | `demo_hub.py --root examples --json` schema `demo.hub/v1` 含 fde-business-view-demo ok=true；HTML 1361 bytes 含 demo 名、无外链、无注入脚本；`demo_serve.py --index --check --json` ok=true（/healthz 200、/ 200）；`demo_smoke.py examples/fde_demo` ok=true；`--all --jobs 2 --junit-xml` total=1 passed=1 failed=0，JUnit `<testsuite tests="1" failures="0">`；`--jobs 0` exit 2；坏/缺 description 清单 hub 标 ok=false；失败 demo JUnit 含 `<failure>`；`--index` 路径穿越 `/../README.md` 与 `/%2e%2e/README.md` 均 404。 |

## 4. 逐卡对照（T-1450 ~ T-1483 → 状态与验收入口）

### T-1450

`hive discovery attest sign/verify --key-file`（local-hmac，`fde.attest.hmac/v1`，HMAC-SHA256）；验签 test：`tests/test_T1450_discovery_attest_hmac.py`。

### T-1451

`hive discovery history <组>` 事件史 + `hive discovery verify <组>` 一键验链（`fde.verify/v1`）；test：`tests/test_T1451_discovery_history_verify.py`。

### T-1452

合同生命周期与到期提醒：`hive contract renew / end / expiring`；test：`tests/test_T1452_contract_lifecycle.py`。

### T-1453

租户维护与按租户看板：`hive tenant assign/remove` + `hive status --tenant <t>`；test：`tests/test_T1453_tenant_assign_status.py`。

### T-1454

多组简报：`hive fde brief --all [--out FILE]`（`fde.brief.all/v1`）；test：`tests/test_T1454_fde_brief_all.py`。

### T-1455

指标快照台账与环比趋势：`scripts/fde_digest.py --metrics --record / --trend`（`fde.trend/v1`）；test：`tests/test_T1455_fde_digest_trend.py`。

### T-1456

周流程编排：`scripts/fde_weekly.py`（巡检 + 指标 + 多组简报 → 周报）；test：`tests/test_T1456_fde_weekly.py`。

### T-1457

业务视图全接口统一 `tenant=`（diff / metrics / audit / report / overview）；test：`tests/test_T1457_business_tenant_all_apis.py`。

### T-1458

通知 v2：`business_notify.py format`（飞书/邮件模板）+ `send` 重试/退避/死信；test：`tests/test_T1458_business_notify_v2.py`。

### T-1459

周报历史归档 + `GET /api/business/history` + 页面历史周报区；test：`tests/test_T1459_business_history.py`。

### T-1460

审计增强：from/to 过滤 + `/api/business/audit/export` + `business_audit_prune.py`；test：`tests/test_T1460_business_audit_export.py`。

### T-1461

业务健康检查：`GET /api/business/health` + 页面顶栏告警条；test：`tests/test_T1461_business_health.py`。

### T-1462

`GET /api/tenants` + 业务视图租户切换下拉 UI；test：`tests/test_T1462_tenant_switch_ui.py`。

### T-1463

卡片详情接口 + 只读抽屉：`GET /api/business/card` + 业务视图点击卡片；test：`tests/test_T1463_business_card_detail.py`。

### T-1464

分享访问统计：`GET /api/business/share/stats` + 审计区展示；test：`tests/test_T1464_share_stats.py`。

### T-1465

真实浏览器 E2E v2：租户下拉 / 健康告警条 / 历史周报区 / 卡片详情抽屉；test：`tests/test_T1465_business_browser_e2e_v2.py`。

### T-1466

部署与发布核验 v0.4：`hiveteam/deploy/incremental.sh` + `scripts/post_release_verify.py` `business_health` + 上线清单；test：`hiveteam/tests/test_T1466_deploy_v04.py`。

### T-1467

业务视图 v0.4 文档收口：`hiveteam/docs/业务视图-v0.4.md` + 更新 `业务视图.md` 等；test：`hiveteam/tests/test_T1467_business_docs_v04.py`。

### T-1468

快照版本历史：`fde_memory history save / list / restore`；test：`tests/test_T1468_fde_memory_history.py`。

### T-1469

发布到业务视图目录：`fde_memory publish <file> --to <dir>`；test：`tests/test_T1469_fde_memory_publish.py`。

### T-1470

合并策略：`from-discovery --merge --strategy keep-existing|prefer-draft|report-only`；test：`tests/test_T1470_fde_memory_merge_strategy.py`。

### T-1471

内置脱敏规则库 + `fde_memory rules list` + `redact --builtin`；test：`tests/test_T1471_fde_memory_rules_lib.py`。

### T-1472

LightMem 业务记忆 v0.4 文档 + 样例 + 静态测试；test：`tests/test_T1472_fde_memory_docs_v04.py`。

### T-1473

`scripts/demo_hub.py`：多 root Demo 静态总览页（HTML/JSON）；test：`tests/test_T1473_demo_hub.py`。

### T-1474

`demo_serve.py --index`：本地托管目录首页（列出所有 demo）；test：`tests/test_T1474_demo_serve_index.py`。

### T-1475

`demo_smoke.py --all` 并行 `--jobs` + `--junit-xml`；test：`tests/test_T1475_demo_smoke_jobs_junit.py`。

### T-1476

Demo v0.4 文档更新（hub / `--index` / `--jobs` / `--junit-xml`）；test：`tests/test_T1476_demo_docs_v04.py`。

### T-1477

fde-v03 试点组 demo 补齐：`docs/FDE演示索引-v03.md` + 31 张卡 `demo_ref`（顺带为 v0.4 缺 `demo_ref` 卡补 `docs/FDE-v04落地验收.md#t-xxxx`）+ `tests/test_T1477_demo_coverage_v03.py` **5 passed**；`fde_check --require-demo --strict` 55 warn → 0。

### T-1478

试点治理数据补齐：`contracts/fde-v03.json` + `tenants/default.json` + `discovery/fde-v03.attest.json` / `proofs/fde-v03.hmac.json` / `proofs/pilot-demo.key`（非敏感演示 key）+ `tests/test_T1478_pilot_governance.py` **4 passed**；`attest verify --key-file` ok=true。

### T-1479

hive 侧 FDE v0.4 收尾核验：全量 **229 passed** + `fde_check --strict` / `--require-demo --strict` 0 error 0 warn exit 0 + 临时协调仓端到端反证通过（见 §3）。

### T-1480

hiveteam 侧业务视图 v0.4 收尾核验：全量 **386 passed** + 临时目录 API/CLI 走查与反证通过（见 §3）。

### T-1481

lightmem 业务记忆 v0.4 收尾核验：全量 **120 passed** + 临时目录 history/publish/merge/redact 走查与反证通过（见 §3）。

### T-1482

lightharness Demo v0.4 收尾核验：全量 **91 passed** + hub/serve/smoke/junit/穿越反证通过（见 §3）。

### T-1483

FDE v0.4 文档收口：本记录 + `docs/FDE落地.md`（145 行，补 v0.4 指引与链接）+ `docs/操作手册.md` §17.3 + `docs/使用指南.md` §11.5 + `docs/任务卡模板.md` 模板 F 补充 + `docs/FDE-v03落地验收.md` 追加复验段；模板守卫 **22 passed**、`fde_check --strict` exit 0。

## 5. 实测输出摘录

```
$ python3 scripts/fde_check.py --dir . --strict
卡片扫描 938 张（FDE 卡 98 张）
结果：全部通过（0 error，0 warn，strict）   exit 0

$ python3 scripts/fde_check.py --dir . --require-demo --strict
卡片扫描 938 张（FDE 卡 98 张）
结果：全部通过（0 error，0 warn，strict）   exit 0

$ python3 scripts/fde_digest.py --dir . --metrics --record --json   # 真实仓，record 前 2 次
{"cards_total": 98, "done": 91, "running": 0, "blocked": 0, "demo_covered_done": 91, "demo_coverage": 1.0, "avg_done_seconds": 335.44}
$ python3 scripts/fde_digest.py --dir . --trend --json
fde.trend/v1 points 2 last {"cards_total": 98, "done": 91, "done_delta": 0, "blocked_delta": 0, "avg_done_seconds_delta": 0.0, "demo_coverage_delta": 0.0}

$ python3 hive.py fde brief --all     # schema=fde.brief.all/v1，组 = fde-v02 / fde-v03 / fde-v04
$ python3 hive.py discovery attest verify fde-v03 --key-file proofs/pilot-demo.key --json
{"ok": true, "series": "fde-v03", "proof_ok": true, "doc_sha_ok": true, "mac_checked": true, "mac_ok": true}
```

## 6. 未做项与下一步

- **未做**：真实第三方 CA / 电子签名服务对接（`local-hmac` 仅为本地演示验签，`fde.sign/v1` 仍只做哈希链留痕）。
- **未做**：真实外网通知发送（webhook 仅本地 stub 验证，默认 dry-run / 只落本地 outbox）。
- **未做**：真实计费/合同结算对接；合同、租户、凭证为试点数据（`contracts/fde-v03.json`、`tenants/default.json`）。
- **未做**：真实线上 ECS 部署联调与真实浏览器交互测试（E2E 缺 playwright 时如实 skip；部署以静态防漏 + `--selftest` 覆盖）。
- **下一步**：真实项目按 `discovery/_template.md` 建组 → `discovery sign [--cosigner]` → `attest sign/verify` →
  `contract new` → `tenant new` → `task new --from-discovery` 建卡 → 日常 `fde_check --strict --require-demo`、
  `fde_digest --record/--trend`、`fde_weekly.py` 与 `fde-check.yml` 门禁。

> 后续版本（2026-12-30，T-1530 收口）：FDE v0.5 已完成交付前体检与离线交付，四仓收尾 verify 与逐卡对照见 [FDE-v05落地验收](FDE-v05落地验收.md)。
