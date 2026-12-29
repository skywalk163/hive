# FDE v0.3 落地验收记录（系列 fde-v03，2026-12-29）

> 系列：`fde-v03`（T-1415 ~ T-1449，共 35 张）。范围：hive / hiveteam / lightmem / lightharness 四仓 + 试点补齐 + 四张 verify + 文档收口。
> 计划：`plans/fde-v03-plan.md`（变更记录 1 条）；Discovery：`discovery/fde-v03.md`（已签字，签字人 skywalk（项目负责人））。
> 本记录对应收口卡 T-1449（`series_role: docs`）；验收日期：2026-12-29。

## 1. 结论

- **35/35 全部完成**：主线 A 9 张（T-1415~T-1423）+ 主线 B 11 张（T-1424~T-1434）+ 主线 C 5 张（T-1435~T-1439）
  + 主线 D 4 张（T-1440~T-1443）+ 主线 E 6 张（T-1444~T-1449，含 4 张 verify 与本 docs 卡）。
- 真实协调仓 `python scripts/fde_check.py --dir . --strict`：**899 张卡（FDE 卡 64 张）→ 全部通过（0 error，0 warn，strict）exit 0**。
- 本卡验收命令全绿：3 个 FDE 模板/样例/模板 v0.2 测试文件 **22 passed**；`fde_check --strict` exit 0。
- 四条项目线 verify 卡全绿：hive T-1445 **181 passed**、hiveteam T-1446 **319 passed**、lightmem T-1447 **86 passed**、
  lightharness T-1448 **73 passed**；试点补齐 T-1444 新增覆盖测试 **4 passed** 且 fde-v02 `missing_demo_ref` 25 → 0。
- 本轮 35 张卡本身就是试点组 `fde-v03` 的真实 Build 卡（全部已签字、带 `business_outcome`），`hive fde brief fde-v03` 可一页讲清全组进展。

## 2. 主线 A–E 落地对照（计划 → 状态）

| 主线 | 交付 | 卡号 | 状态 |
|---|---|---|---|
| A. Hive FDE v0.3 治理与度量 | `discovery renew/diff`（`field_digests`）、`--cosigner` 多角色会签、外部凭证 `fde.attest/v1`（attest add/show）、签约台账 `fde.contract/v1`（contract CLI）、多租户 `fde.tenant/v1`（tenant CLI）、`hive fde brief`（T12 结论落地）、`fde_check` v0.3 校验+4 个 `--require-*` 开关、`fde_digest --metrics`、Windows 夹具 LF 归一 | T-1415 ~ T-1423（9 张） | 9/9 done |
| B. HiveTeam 业务视图 v0.3 | 多租户过滤 `?tenant=`、业务审计查询 `/api/business/audit`（share 403）、快照与周对比 `/api/business/diff`、周报订阅与 outbox + webhook 发送桩、健康度 `/api/business/metrics`、只读页打印/复制摘要/术语 tooltip、试测反馈汇总报告、真实浏览器 E2E（缺依赖如实 skip）、部署与发布核验 v0.3、v0.3 文档收口 | T-1424 ~ T-1434（11 张） | 11/11 done |
| C. LightMem 业务记忆 v0.3 | `fde_memory diff`、`from-discovery --merge` 增量合并、`query` 跨类检索、可配置脱敏规则 `redact --rules` + `check --summary` 脱敏摘要、v0.3 文档与样例 | T-1435 ~ T-1439（5 张） | 5/5 done |
| D. LightHarness Demo v0.3 | `demo.json` schema v2 + `demo_manifest.py` 校验、`demo_index.py` 索引扫描、`demo_serve.py` 本地只读托管（回环/端口 0/越界 404）、`demo_smoke.py --all` 批量冒烟与退出码 | T-1440 ~ T-1443（4 张） | 4/4 done |
| E. 试点补齐与收口 | fde-v02 demo 补齐（`docs/FDE演示索引.md` + 25 卡 `demo_ref`）、hive verify（T-1445）、hiveteam verify（T-1446）、lightmem verify（T-1447）、lightharness verify（T-1448）、文档收口 + 本验收记录（T-1449） | T-1444 ~ T-1449（6 张） | 6/6（T-1449 随本卡合入 done） |

## 3. 逐卡对照（T-1415 ~ T-1449 → 状态）

| 卡 | 仓 / 角色 | 一句话交付 | 状态 |
|---|---|---|---|
| T-1415 | hive | `discovery renew` 续签 + `discovery diff` 字段级变更对比（`field_digests`） | done |
| T-1416 | hive | 多角色会签：`sign\|renew --cosigner` + 事件 `cosigners` | done |
| T-1417 | hive | 外部签署凭证：`discovery attest add/show` + `fde.attest/v1` 校验 | done |
| T-1418 | hive | 签约台账：`contracts/<组>.json`（`fde.contract/v1`）+ `hive contract` CLI | done |
| T-1419 | hive | 多租户模型：`tenants/<tenant>.json`（`fde.tenant/v1`）+ `hive tenant` CLI | done |
| T-1420 | hive | `hive fde brief <组>` 一页简报（T12 结论：文档不合并、视图合并） | done |
| T-1421 | hive | `fde_check` v0.3：会签/凭证/台账/租户校验 + `--require-*` 开关 | done |
| T-1422 | hive | `fde_digest.py --metrics`：FDE 周期度量（签字到建卡/平均完成/demo 覆盖率） | done |
| T-1423 | hive | Windows 兼容：FDE 测试夹具 LF 归一（修复 14 例 CRLF 假失败）+ `--test-crlf` | done |
| T-1424 | hiveteam | 多租户过滤：`config/tenants.json` + `GET /api/business?tenant=`（未知 404） | done |
| T-1425 | hiveteam | 业务审计查询：`GET /api/business/audit`（过滤/分页，share 调用 403） | done |
| T-1426 | hiveteam | 业务快照与周对比：`business_snapshot.py` + `GET /api/business/diff` | done |
| T-1427 | hiveteam | 业务周报订阅与 outbox：`business_notify.py subscribe/run`（默认只落本地） | done |
| T-1428 | hiveteam | 通知发送适配器：`business_notify.py send` webhook 桩（默认 dry-run） | done |
| T-1429 | hiveteam | 业务健康度指标：`GET /api/business/metrics` | done |
| T-1430 | hiveteam | 客户只读页增强：打印样式 / 一键复制摘要 / 术语 tooltip | done |
| T-1431 | hiveteam | 试测反馈汇总报告：`business_trial_report.py`（台账汇总 md/json） | done |
| T-1432 | hiveteam | 真实浏览器 E2E：`business_browser_e2e.py`（缺 playwright 如实 skip） | done |
| T-1433 | hiveteam | 部署与发布核验 v0.3：`deploy/incremental.sh` 补齐 + `post_release_verify.py` 扩展 | done |
| T-1434 | hiveteam | 业务视图 v0.3 文档收口：`docs/业务视图-v0.3.md` + 配套文档更新 | done |
| T-1435 | lightmem | `fde_memory diff <a> <b>` 业务记忆快照差异（md/json） | done |
| T-1436 | lightmem | `fde_memory from-discovery --merge` 增量合并（保留手工条目） | done |
| T-1437 | lightmem | `fde_memory query <关键词>` 跨类检索（`--json`） | done |
| T-1438 | lightmem | 可配置脱敏规则 `redact --rules` + `check --summary` 脱敏摘要 | done |
| T-1439 | lightmem | lightmem 业务记忆 v0.3 文档 + 样例 + 静态测试 | done |
| T-1440 | lightharness | `demo.json` schema v2 + `demo_manifest.py` 校验 | done |
| T-1441 | lightharness | `demo_index.py` 演示件索引扫描（md/json） | done |
| T-1442 | lightharness | `demo_serve.py` 本地只读 demo 静态托管（回环/端口 0/越界 404） | done |
| T-1443 | lightharness | `demo_smoke.py --all` 批量冒烟（汇总 JSON + 退出码） | done |
| T-1444 | hive | fde-v02 demo 补齐：`docs/FDE演示索引.md`（29 卡）+ 25 张卡 `demo_ref` + 覆盖测试 | done |
| T-1445 | hive / **verify** | hive 侧 FDE v0.3 收尾核验（181 passed + 巡检/CLI/反证） | done |
| T-1446 | hiveteam / **verify** | hiveteam 业务视图 v0.3 收尾核验（319 passed + 端到端走查 + 反证） | done |
| T-1447 | lightmem / **verify** | lightmem 业务记忆 v0.3 收尾核验（86 passed + CLI 走查 + 反证） | done |
| T-1448 | lightharness / **verify** | lightharness Demo v0.3 收尾核验（73 passed + CLI 走查 + 反证） | done |
| T-1449 | hive / **docs** | 文档收口（FDE落地/操作手册/使用指南/任务卡模板）+ 本验收记录 `docs/FDE-v03落地验收.md` | 本卡（随合入 done） |

## 4. 实测命令输出

### 4.1 本卡验收命令（2026-12-29 在 hive 协调仓实测）

```
$ python -m pytest -q tests/test_T1376_fde_templates.py tests/test_T1385_fde_examples.py tests/test_T1395_template_v2.py
22 passed in 3.25s

$ python scripts/fde_check.py --dir . --strict
FDE 一致性巡检：<协调仓根>
卡片扫描 899 张（FDE 卡 64 张）
结果：全部通过（0 error，0 warn，strict）
exit=0
```

### 4.2 `hive discovery list` / `show fde-v03`

```
组          状态               关联任务组      签字人               FDE卡  计划  签字记录
fde-v02     已签字（signed）    fde-v02         skywalk（项目负责人） 29     有    有
fde-v03     已签字（signed）    fde-v03         skywalk（项目负责人） 35     有    有
internal-light 已签字（signed） internal-light 周明（内部研发负责人） 0      有    无

Discovery 文档：discovery/fde-v03.md（组 fde-v03）
当前状态：已签字（signed）
关联任务组：fde-v03
业务负责人签字：skywalk（项目负责人）
会签人：无
FDE 卡：35 张（T-1415 ~ T-1449）
计划：plans/fde-v03-plan.md，变更记录 1 条
签字记录：discovery/fde-v03.sign.json，events=1，最近 sign @2026-12-29T11:21:21+08:00 by skywalk
```

### 4.3 `hive fde brief fde-v03` 摘要

```
# FDE 简报：fde-v03
## Discovery
- 文档：discovery/fde-v03.md；状态：已签字（signed）；业务负责人签字：skywalk（项目负责人）
- 会签人：无；最新事件：sign（seq=1） @2026-12-29T11:21:21+08:00 by skywalk
## 外部签署凭证
- 无（未登记外部签署凭证）
## 签约台账
- 未建档
## 所属租户
- 未归属
## 轻量计划
- 计划：plans/fde-v03-plan.md（变更记录 1 条）；当前假设/本阶段目标/验证路径/明确不做/变更记录均可读
```

### 4.4 `fde_digest.py --group fde-v03 --metrics` 摘要

```
# FDE 周期度量
- 组：fde-v03
- 卡统计：total 35 · done 34 · running 0 · blocked 0
- demo 覆盖率：8.8%（3/34）
- 平均完成时长：216.41 秒
- 签字到建卡：0.07 小时
- 签字距今：0 天
```

`--metrics --json` 输出合法 JSON（`fde.metrics/v1`）。

### 4.5 其它仓验收引用（各 verify 卡结果）

- hive T-1445：24 个判据文件 **181 passed**；`fde_check --strict` exit 0；`--require-demo` 对 fde-v02 无 `missing_demo_ref`；
  6 组端到端反证（续签/会签/凭证/台账/租户/require-demo）全通过。
- hiveteam T-1446：29 个判据文件 **319 passed**；端到端走查（多租户/审计/周对比/订阅通知/指标/只读页/试测/E2E skip/发布核验）
  与反证（share 403、坏数据不崩、部署防漏）通过。
- lightmem T-1447：8 个判据文件 **86 passed**；diff/merge/query/redact 规则/真实样例/坏输入反证通过。
- lightharness T-1448：6 个判据文件 **73 passed**；manifest/index/serve/smoke --all 走查与坏 manifest/目录穿越/失败退出码反证通过。
- T-1444：`tests/test_T1444_demo_coverage.py` **4 passed**；fde-v02 25 张缺 `demo_ref` 的 done 卡补齐（29/29 有 `demo_ref`）。

## 5. 试点组 `fde-v03` 真实数据说明

- **Discovery**：`discovery/fde-v03.md` 已签字——`> 当前状态：已签字`、`> 关联任务组：fde-v03`、
  `> 业务负责人签字：skywalk（项目负责人）`；8 字段完整（含 5 条排除项）与业务术语表/干系人/红线/quirks 可选节。
- **签字记录**：`discovery/fde-v03.sign.json`，`schema: fde.sign/v1`，`events=1`：
  `seq=1, action=sign, signer=skywalk, role=项目负责人, at=2026-12-29T11:21:21+08:00`，
  `doc_sha256=41e3c97b…`、`hash=3d676d03…`，哈希链校验通过且与当前文档字节一致。
  **会签人：无**（未登记 cosigner，`--require-cosign` 会报 `missing_cosigner`）。
- **外部签署凭证**：未登记（`fde.attest/v1` 无记录；`--require-attest` 会报 `missing_attest`）。
- **签约台账**：未建档（`contracts/` 无记录；`--require-contract` 会报 `missing_contract`）。
- **租户**：未归属（`tenants/` 无记录）。
- **轻量计划**：`plans/fde-v03-plan.md` 固定 5 节 + `## 变更记录` 1 条（首版计划建立）。
- **35 张真实 FDE 卡**：全部 `series: fde-v03`、`discovery_ref: discovery/fde-v03.md#signed`、`discovery_status: signed`、
  带 `business_outcome`；当前 done 34 张 + 本卡 T-1449（随合入 done）。demo 覆盖率 3/34（v0.3 卡面多数未填 `demo_ref`，
  未开启 `--require-demo` 时仅统计度量，不阻塞）。
- **巡检**：`fde_check --strict` → 899 卡 / FDE 64 / 0 error / 0 warn / exit 0（本组 0 告警）。

## 6. 未做项与下一步

- **未做**：真实第三方 CA / 电子签名服务对接（`fde.sign/v1` 仅哈希链留痕 + `fde.attest/v1` 仅凭证哈希登记，不验证签署人身份）。
- **未做**：真实外网通知发送（webhook 仅本地 stub 验证，默认 dry-run / 只落本地 outbox）。
- **未做**：真实线上 ECS 部署联调与真实浏览器交互测试（E2E 缺 playwright 时如实 skip；部署仅静态防漏与 `--selftest`）。
- **未做**：真实在线 LLM / 真实 token 消耗（demo 用离线模拟大模型），以及真实客户付费结算与计费。
- **未做**：真实客户合同/租户/凭证建档（试点组当前会签/attest/合同/租户均为空态，能力已通过临时目录反证）。
- **未做**：T12「合并 Discovery 与计划文档」——结论为**不合并**，由 `hive fde brief` 提供合并只读视图。
- **下一步**：真实项目按 `discovery/_template.md` 建组 → `discovery sign [--cosigner]` → `attest add` → `contract new` →
  `tenant new` → `task new --from-discovery` 建卡 → 日常 `fde_check --strict`（团队就绪后逐步启用 `--require-cosign/attest/contract/demo`）、
  `fde_digest --metrics`、`fde brief` 与 `fde-check.yml` 门禁。
## 7. 试点治理数据补齐与复验（T-1477/T-1478，2026-12-29）

- **T-1477**：新增 `docs/FDE演示索引-v03.md`（35 张卡逐卡入口）；31 张缺 `demo_ref` 的 done 卡补 `docs/FDE演示索引-v03.md#t-xxxx`（另为 v0.4 缺 `demo_ref` 卡补 `docs/FDE-v04落地验收.md#t-xxxx`，满足全仓 `--require-demo`）；新增 `tests/test_T1477_demo_coverage_v03.py` **5 passed**。
- **T-1478**：新建 `contracts/fde-v03.json`（`fde.contract/v1`）、`tenants/default.json`（`fde.tenant/v1`，fde-v02 + fde-v03）、`discovery/fde-v03.attest.json` + `proofs/fde-v03.hmac.json`（local-hmac 演示凭证，key 为 `proofs/pilot-demo.key` 非敏感演示文件）；新增 `tests/test_T1478_pilot_governance.py` **4 passed**；`hive fde brief fde-v03` 已显示合同/租户/凭证三节文字。
- **复验**：`python scripts/fde_check.py --dir . --require-demo --strict`：`missing_demo_ref` 55 → **0**（0 error，0 warn，strict，exit 0）；`--strict` exit 0；hive 侧 v0.4 全量回归 T-1479 **229 passed**；详细收口见 `docs/FDE-v04落地验收.md`。
