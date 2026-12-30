# FDE 落地手册（Discovery / 轻量计划 / 签字哈希链 / 会签·凭证·台账·租户 / 巡检）

> 任务组：`fde-business-view`（T-1376～T-1385）、`fde-v02`（T-1386～T-1414）、`fde-v03`（T-1415～T-1449）、`fde-v04`（T-1450～T-1483）、`fde-v05`（T-1491～T-1530）、`fde-v06`（T-1547～T-1592）、`fde-v07`（T-1606～T-1656）、`fde-v08`（T-1706～T-1720）。
> 实现真源：`hive_fde.py`（字段/解析/签字哈希链）、`hive_discovery.py`（Discovery CLI + 续签/会签/凭证/历史/验链）、
> `hive_fde_brief.py`（多组简报）、`hive_plan.py`、`hive_contract.py`、`hive_tenant.py`、`scripts/fde_check.py`、`scripts/fde_digest.py`、`scripts/fde_weekly.py`。
## 1. 为什么文档放在协调仓

Discovery、签字记录、轻量计划、合同台账与租户声明放在**协调仓（hive 仓根）**的 `discovery/`、`plans/`、
`contracts/`、`tenants/` 下：看板（HiveTeam）与巡检脚本只读读取，不依赖任何写接口；文档与卡片同仓版本对齐。
## 2. 文档与记录分工

| 文件 | 作用 |
|---|---|
| `discovery/_template.md` | Discovery 模板：8 个最小字段 + 三行机读行 + v0.2 可选节 |
| `discovery/<组>.md` | 某个任务组的真实 Discovery（如 `discovery/internal-light.md`、`discovery/fde-v03.md`） |
| `discovery/<组>.sign.json` | 签字记录（`fde.sign/v1` 哈希链，含 `cosigners`/`field_digests`，`sign/renew/expire` 追加） |
| `discovery/<组>.attest.json` | 外部签署凭证登记（`fde.attest/v1`，`discovery attest add/show` 维护） |
| `plans/<组>-plan.md` | 该任务组的轻量计划（如 `plans/internal-light-plan.md`） |
| `contracts/<组>.json` | 签约台账（`fde.contract/v1`，`hive contract new/status` 维护） |
| `tenants/<tenant>.json` | 租户声明（`fde.tenant/v1`，一个 series 只能归属一个租户） |
| `docs/FDE落地.md` | 本手册：字段、状态枚举、门禁、哈希链、会签/凭证/台账/租户与巡检纪律 |
| `docs/FDE-v02落地验收.md` / `docs/FDE-v03落地验收.md` / `docs/FDE-v04落地验收.md` / `docs/FDE-v05落地验收.md` / `docs/FDE-v06落地验收.md` | v0.2 / v0.3 / v0.4 / v0.5 / v0.6 系列验收记录与逐卡对照 |
| `docs/FDE演示索引.md` / `docs/FDE演示索引-v03.md` | v0.2 / v0.3 试点组可演示索引（卡面 `demo_ref` 锚点入口） |

轻量计划模板在 `plans/_template.md`，固定 5 节：`## 当前假设`、`## 本阶段目标`、`## 验证路径`、
`## 明确不做`、`## 变更记录`（表头固定 `| 日期 | 变化 | 原因 | 影响 |`）。
## 3. Discovery 8 个最小字段

1. 客户原始诉求（原话，不加工） 2. 真实问题假设（谁/场景/卡点/量化损失） 3. 伪需求 / 排除项（至少 1 条）
4. 最小验证实验（1–2 周可演示） 5. 成功标准（业务方可感知） 6. 业务负责人签字（姓名 + 角色）
7. 当前状态（待访谈 / 假设待验证 / 已签字 / 已转 Build） 8. 关联任务组（与 Hive 卡 `series` 一致）

机读行固定（不改字段名、不改冒号）：`> 当前状态：<…>`、`> 关联任务组：<series>`、`> 业务负责人签字：<姓名>（<角色>）`。
模板 v0.2（T-1395）追加 4 个**可选**二级节：`## 业务术语表`、`## 组织与干系人`、`## 合规红线`、`## 数据 quirks`；
缺失不影响门禁/巡检/解析，老文档零迁移。
## 4. 状态枚举（中文 ↔ 英文）

| 中文 | 英文枚举 | 含义 |
|---|---|---|
| 待访谈 / 假设待验证 | `pending` | 问题尚未确认，FDE 卡阻塞 |
| 已签字 / 已转 Build | `signed` | 业务负责人已确认问题，可进入 Build |
| 已过期 | `expired` | 签字过期需重新确认（`discovery expire`），FDE 卡阻塞 |
| 未引用 | `unreferenced` | FDE 卡没有引用有效 Discovery |

卡面枚举取值固定为 `unreferenced`、`pending`、`signed`、`expired`（中文标签：未引用 / 待验证 / 已签字 / 已过期）。
## 5. 签字、续签、会签、外部凭证与门禁（v0.2/v0.3）

- `discovery sign <组> --by <姓名> --role <角色> [--note "…"] [--cosigner "姓名:角色" ...]`：改写机读行/表格为已签字，
  按改后文档**字节**算 `doc_sha256`（LF 行尾，`.gitattributes` 约束 `discovery/`、`plans/`），追加 `fde.sign/v1` 事件；
  `renew` 追加 `action: renew`（续签并重算 `field_digests`）；`expire` 置「已过期」并追加 `action: expire`。
- 事件字段：`seq`、`action`（sign/renew/expire）、`signer`、`role`、`at`、`note`、`doc_sha256`、`prev_hash`、`hash`；
  v0.3 增 `cosigners`（会签人数组 `{name, role, at}`）与 `field_digests`（8 字段内容 sha256，唯一权威算法在 `hive_fde.py`）；
  `hash = sha256(json.dumps(event_without_hash, ensure_ascii=False, sort_keys=True, separators=(",", ":")))`，`prev_hash` 为上一条 `hash`。
- `discovery diff <组>` 按 `field_digests` 报哪些字段改了；不可比时返回 `field_digests: null`；`discovery renew` 后
  `diff` 应一致（`changed=false`）。`fde_check --require-cosign`：最新有效签字事件 `cosigners` 为空 → WARN `missing_cosigner`。
- 外部凭证：`discovery attest add <组> --provider <方> --signer <人> --file <凭证文件> [--note …]` 写 `fde.attest/v1`
  （记录 `proof_sha256`、`doc_sha256`、`attest_id`、登记人/时间），`discovery attest show <组>` 只读查看；`fde_check` 校验
  JSON/字段/文件存在与 sha 一致、凭证 `doc_sha256` 与签字文档一致（`attest_invalid`/`attest_proof_missing`/`attest_proof_mismatch`/`attest_doc_mismatch`）；
  **仍是哈希链留痕，不是电子签名**（不接 CA、不验证签署人身份），过期后需重新 `sign`。
- 只有 `discovery_ref` 非空 **且** `discovery_status == "signed"` 的 FDE 卡才放行领取/派发；未签字一律阻塞，
  原因固定 **`等待 Discovery 签字`**，不产生任何领取副作用；老卡（无 FDE 字段）行为不变。
## 6. 卡片分组口径

- **不新增卡片类型**；只在现有任务卡上增加可选 FDE 字段（`discovery_ref`/`discovery_status`/`business_outcome`/`demo_ref`）。
- **任务分组统一复用已有 `series` 字段**：Discovery 的 `关联任务组` 就是卡面 `series` 名；`tenants/` 按 series 声明归属。
- `project` 仍是可见性 / 派发边界，不混用、**不新造 `group` 字段**。老卡一个键都不补齐，零迁移。
## 7. 轻量计划、台账与租户纪律

- 轻量计划允许边开发边改，但**每次变化**必须在 `## 变更记录` 补一行：`hive plan append-change <组> --change "…" --reason "…" --impact "…"`。
- 影响范围变化（新增排除项/改成功标准）必须回写 Discovery 对应字段；`plan show <组>` 只读查看。
- 签约台账：`hive contract new <组> --customer … --contract-no … --scope … --start YYYY-MM-DD --end YYYY-MM-DD [--deliverables …]`
  写 `contracts/<组>.json`（`fde.contract/v1`），`hive contract status <组> <draft|active|expired|terminated>` 改状态；
  `list/show` 只读；JSON/字段非法或日期非法 → `contract_invalid`。
- 多租户：`hive tenant new <tenant> --name … --series <series> [...]` 写 `tenants/<tenant>.json`（`fde.tenant/v1`）；
  `tenant list/show/check`；同一 series 被多个租户声明 → `tenant_conflict`，JSON/字段非法 → `tenant_invalid`。
- `hive fde brief <组>`：一页只读合并简报（Discovery+签字/会签+外部凭证+台账+租户+计划+卡统计），
  对应 T12 评估结论——**不合并 Discovery 与计划文档**，只提供合并且只读的视图。
## 8. 命令速查（v0.2 + v0.3）

```sh
python3 hive.py discovery list|show|new|sign|expire|renew|diff [--json]
python3 hive.py discovery sign <组> --by 姓名 --role 角色 [--cosigner "姓名:角色"]...
python3 hive.py discovery attest add <组> --provider P --signer S --file proofs/x.pdf ; discovery attest show <组>
python3 hive.py plan show|append-change <组> ...
python3 hive.py contract new|status|list|show <组> ...
python3 hive.py tenant new|list|show|check <tenant> ...
python3 hive.py fde brief <组>
python3 hive.py task new --from-discovery <组> --business-outcome "…" [--demo-ref …]
python3 scripts/fde_check.py --dir . [--strict] [--require-cosign] [--require-attest] [--require-contract] [--require-demo]
python3 scripts/fde_digest.py --dir . --group <组> [--metrics] [--json|--md]
python3 hive.py doctor
```

- `--from-discovery <组>`：按机读行推导 `series`/`discovery_ref`/`discovery_status`；必须同时给 `--business-outcome`；
  与显式 `--series/--discovery-ref/--discovery-status` 冲突即报错。
- `--demo-ref` 形状：`http(s)://` URL 或仓库内相对路径；不允许空白、反斜杠、`..`、盘符、`javascript:`。
- `--metrics`：输出 `fde.metrics/v1`（签字到建卡时长、平均完成时长、demo 覆盖率、卡统计等），`--json` 为合法 JSON。
- 上述命令在协调仓根执行，其它目录加 `--dir <协调仓>`；详细示例见 `docs/操作手册.md` §17 与 `docs/使用指南.md` §11.5。
## 9. 巡检与 CI（fde_check / fde_digest / doctor）
`fde_check` 只读校验 Discovery ↔ 卡片 ↔ series ↔ 签字记录 ↔ 会签 ↔ 外部凭证 ↔ 合同台账 ↔ 租户；ERROR 阻断，WARN 提示，
`--strict` 时 WARN 也失败；`--stale-days N`（默认 30，0 关闭）对签字超期给 WARN；`--test-crlf` 校验测试夹具 LF。
| 级别 | code | 触发 |
|---|---|---|
| ERROR | `invalid_discovery_ref`/`missing_discovery_doc`/`missing_doc_status`/`status_mismatch`/`missing_doc_series`/`series_mismatch` | 引用或机读行缺失/不一致 |
| ERROR | `missing_business_outcome`/`signed_without_ref`/`incomplete_discovery_doc` | 缺业务结果/无 ref 却 signed/8 字段缺失、占位符、排除项空 |
| ERROR | `missing_sign_record`/`sign_chain_broken`/`signed_doc_tampered`/`sign_not_active` | 缺签字记录、链断、签字后改文档、expire 后卡仍 signed |
| ERROR | `attest_invalid`/`attest_proof_missing`/`attest_proof_mismatch`/`attest_doc_mismatch` | 外部凭证 JSON/字段/文件/sha/文档不一致（v0.3） |
| ERROR | `contract_invalid` / `tenant_invalid` / `tenant_conflict` | 台账/租户 JSON 或字段非法；同 series 多租户冲突（v0.3） |
| WARN | `missing_plan`/`plan_missing_change_log`/`discovery_signed_stale` | 缺计划或变更记录表；签字超期 |
- 开关：`--require-cosign` → `missing_cosigner`；`--require-attest` → `missing_attest`；`--require-contract` → `missing_contract`；
  `--require-demo` → `missing_demo_ref`（state=done 的 FDE 卡缺 `demo_ref`）。
- 非 FDE 卡、`*_template.md`、`tasks/archive/` 不参与；`hive doctor` 末尾追加 `[FDE]` 摘要（失败降级不影响原判定）。
- CI：`.github/workflows/fde-check.yml` 在 push/PR 上跑 `fde_check --dir . --strict` + FDE 测试清单（T-1394）。
## 10. 实现口径与数据流（T-1377～T-1483）
- `hive task new` 写 4 字段；`take/claim/accept` 锁前拦截（不建 worktree、不写租约），`dispatch`/worker 跳过，原因固定 `等待 Discovery 签字`；
  `status --json` 附加 4 字段 + `discovery_ok`/`blocked_reason`（非 FDE 卡零新键）。
- 数据流：协调仓 `discovery/*.md` + `*.sign.json` + `*.attest.json` + `plans/` + `contracts/` + `tenants/` + 卡面 FDE 字段 →
  `hive status --json` → HiveTeam 投影白名单 → `GET /api/business`（含 `?share=`、`overview=1`、`/report`、`/audit`、`/diff`、`/metrics`）→
  看板 `?view=business` 三问；LightMem `fde.memory/v1` 业务记忆快照（diff/merge/query/redact）供术语表；业务视图只读。
- 跨平台：Windows 下 FDE 测试夹具统一 LF（写 bytes 或 `newline="\n"`），`--test-crlf` 防止 CRLF 假失败（T-1423）。
- 真实试点：`discovery/fde-v02.md`（29 张卡）+ `discovery/fde-v03.md`（35 张卡）+ `discovery/fde-v04.md`（34 张卡）+ `discovery/fde-v05.md`（40 张卡）；详细验收见 `docs/FDE-v02落地验收.md`、`docs/FDE-v03落地验收.md`、`docs/FDE-v04落地验收.md`、`docs/FDE-v05落地验收.md`。
## 11. V0.4 治理数据与四仓收口（T-1450～T-1483）
- 新增命令：`discovery attest sign|verify --key-file`（local-hmac 演示凭证 `fde.attest.hmac/v1`）、`discovery history|verify`（事件史 + 一键验链）、
  `contract renew|end|expiring`、`tenant assign|remove` + `hive status --tenant <t>`、`fde brief --all [--out FILE]`、
  `fde_digest --record|--trend`、`scripts/fde_weekly.py`（巡检 + 指标 + 多组简报 → 周报）；完整速查见 `docs/操作手册.md` §17.3。
- 治理数据样例：`contracts/fde-v03.json` / `fde-v04.json`、`tenants/default.json`（覆盖 fde-v02/v03/v04）、`discovery/fde-v03.attest.json` / `fde-v04.attest.json` + `proofs/fde-v03.hmac.json` / `fde-v04.hmac.json`（本地演示 key `proofs/pilot-demo.key`，**非敏感、非真实凭证**）；fde-v05 已于 v0.6（T-1586）补齐合同/租户/外部凭证。
- **四仓口径**：hive（治理数据/巡检/简报/周报）、hiveteam（业务视图 v0.4 接口/通知/健康/历史/详情）、lightmem（业务记忆历史/发布/合并策略/内置脱敏）、lightharness（demo hub / serve --index / smoke --jobs/--junit-xml）。
- **边界**：不接真实第三方 CA / 电子签名服务，不发真实外网通知（webhook 仅本地 stub），不计费；`local-hmac` 仅演示验签。
- 全仓口径：`fde_check --require-demo --strict` 要求全部 done FDE 卡（v0.2/v0.3/v0.4）`demo_ref` 非空；无 `missing_demo_ref`，详见 `docs/FDE-v04落地验收.md`。
## 12. V0.5 交付前体检与离线交付（T-1491～T-1530）
- 新增命令：`fde_check --max-sign-age-days N`、`discovery attest revoke`、`contract milestone`、`tenant audit`、`fde risk`、`fde checklist`、`fde export`、`fde bundle`/`bundle verify`、`scripts/fde_trend_report.py`、`doctor --fde`；四仓 v0.5 补业务视图接口治理（OpenAPI/审计链/令牌/限流/通知签名/订阅/健康历史/搜索）、LightMem 快照清理/合并/签名验签/规则导入导出/检索、Demo 统计/严格清单/CSV/冒烟重试/报告；速查见 `docs/操作手册.md` §17.4。
- 治理现状：fde-v03/fde-v04 已有合同、租户与 local-hmac 外部凭证样例；fde-v05 已于 v0.6（T-1586）补齐合同/租户/外部凭证，`fde checklist fde-v05` 全部通过；v0.5 验收与逐卡对照见 `docs/FDE-v05落地验收.md`，演示总览见 `docs/FDE演示总览.md`。
## 13. V0.6 运营保障与发布工程化（T-1547～T-1592）
- 新增命令：`discovery renewal-due`、`discovery attest verify --all`、`fde bundle sign|verify`、`fde backup`/`restore [--force]`、`fde events`、`fde export --format md`、`fde release-notes`、`fde portfolio`、`scripts/fde_migrate.py --check`、`fde_check --profile pilot|release`、`fde_weekly`（checklist/risk/trend）、`fde_memory report/diff/history verify/bundle/query --min-score/--limit/rules lint/scan`、`demo_report compare`、`demo_smoke --fail-fast/--shard`、`demo_lint`、`demo_manifest --migrate-v1`、`demo_index --format md`；速查见 `docs/操作手册.md` §17.5，四仓验收见 `docs/FDE-v06落地验收.md`。
## 14. V0.7 干净分发、外网 Agent 接入与大文件中转（T-1606～T-1656）
- 新增命令：`hive init --fresh`、`scripts/make_seed.py`/`seed_audit.py`/`publish_seed_branch.py`/`upgrade_from_seed.py`/`install-hive.*`、`hive workspace status`、`hive clone-fresh`、`hiveteam scripts/agent_gateway.py`（`/api/agent/*` 网关）+ `agent_gateway_cli.py` + `agent_demo_client.py`、`hive external pull|import|trial`、`scripts/artifact_relay.py`（add/list/show/verify/stage/fetch/push/pull/prune/gc/relay/audit）+ `scripts/openi_backend.py`、`scripts/secret_scan.py`、`hive remotes status|sync`；速查见 `docs/操作手册.md` §18，验收见 `docs/FDE-v07落地验收.md`。
- 治理现状：fde-v06 与 fde-v02 已于 v0.7（T-1650/T-1651）补齐合同/租户/local-hmac 外部凭证（fde-v02 诚实保留 cosigner 缺项），`hive fde checklist fde-v05|fde-v06` 均「全部通过」；四仓 verify 见 T-1652~T-1655；边界仍为外网 Agent 不直连 hive/gitea、大文件与真实密钥不进 git/seed。

## 15. V0.8 收官发布与四仓版本矩阵（T-1706～T-1720）
- 四仓 patch +0.0.1：hive `0.17.01` / hiveteam `0.8.1` / lightmem `0.2.1` / lightharness `0.7.1rc1`（展示 `0.7.1-rc1`）；fde-v07/fde-v08 治理补齐，`fde-v02`～`fde-v08` checklist 均「全部通过」。
- 发布材料：[版本矩阵与发布说明-v0.8](版本矩阵与发布说明-v0.8.md)、[收官发布核对单](收官发布核对单.md)、[FDE-v08收官验收](FDE-v08收官验收.md)；总检 `python scripts/release_check.py --dir . --version 0.17.01 --json`，发布包 `python scripts/release_pack.py --dir . --out <仓库外目录> --json`。
- 边界：不接真实 CA / OpenAI 凭据 / ECS / 计费；fde-v02 cosigner 历史缺口如实保留；FDE 系列首期于第十轮收官，后续仅外部凭据联调与运营。
