# FDE 落地手册（Discovery / 轻量计划 / 签字哈希链 / 巡检）

> 相关任务组：`fde-business-view`（T-1376～T-1385）、`fde-v02`（T-1386～T-1414）。
> 实现真源：`hive_fde.py`（字段/解析/签字哈希链）、`hive_discovery.py`（Discovery CLI）、
> `hive_plan.py`（计划解析与变更登记）、`hive.py`（门禁/status/doctor）、
> `scripts/fde_check.py`（只读巡检）、`scripts/fde_digest.py`（周报摘要）。

## 1. 为什么文档放在协调仓

Discovery、签字记录与轻量计划放在**协调仓（hive 仓根）**的 `discovery/`、`plans/` 下：
看板（HiveTeam）与巡检脚本只读读取协调仓文档与任务卡，不依赖任何写接口；
文档与卡片在同一仓库里版本对齐，不需要额外同步。

## 2. 文档与记录分工

| 文件 | 作用 |
|---|---|
| `discovery/_template.md` | Discovery 模板：8 个最小字段 + 三行机读行 + v0.2 可选节 |
| `discovery/<组>.md` | 某个任务组的真实 Discovery（如 `discovery/internal-light.md`） |
| `discovery/<组>.sign.json` | 签字记录（`fde.sign/v1` 哈希链，`hive discovery sign/expire` 写入） |
| `plans/<组>-plan.md` | 该任务组的轻量计划（如 `plans/internal-light-plan.md`） |
| `docs/FDE落地.md` | 本手册：字段、状态枚举、门禁、哈希链与巡检纪律 |
| `examples/fde-pilot/` | 离线演练样例卡 + README（不写入 `tasks/`、不参与调度） |
| `docs/FDE落地验收-20261228.md` | v0.1 系列验收记录（T1–T12 / 业务视图三步走） |
| `docs/FDE-v02落地验收.md` | v0.2 系列验收记录（T-1386～T-1414 对照 + 实测输出） |

轻量计划模板在 `plans/_template.md`，固定 5 节：`## 当前假设`、`## 本阶段目标`、
`## 验证路径`、`## 明确不做`、`## 变更记录`（表头固定 `| 日期 | 变化 | 原因 | 影响 |`）。

## 3. Discovery 8 个最小字段

1. 客户原始诉求（原话，不加工）
2. 真实问题假设（谁、什么场景、被什么卡住、可量化损失）
3. 伪需求 / 排除项（至少 1 条）
4. 最小验证实验（1–2 周内可产出可演示结果）
5. 成功标准（业务方可感知）
6. 业务负责人签字（姓名 + 角色）
7. 当前状态（待访谈 / 假设待验证 / 已签字 / 已转 Build）
8. 关联任务组（与 Hive 卡 `series` 字段一致）

机读行固定为（不改字段名、不改冒号）：

```markdown
> 当前状态：<待访谈 / 假设待验证 / 已签字 / 已转 Build / 已过期>
> 关联任务组：<series 名>
> 业务负责人签字：<姓名>（<角色>）
```

模板 v0.2（T-1395）追加 4 个**可选**二级节：`## 业务术语表`（`| 术语 | 含义 | 业务方说法 |`）、
`## 组织与干系人`（`| 姓名 | 角色 | 关注点 |`）、`## 合规红线`、`## 数据 quirks`；
缺失不影响门禁/巡检/解析，老文档零迁移。

## 4. 状态枚举（中文 ↔ 英文）

| 中文 | 英文枚举 | 含义 |
|---|---|---|
| 待访谈 / 假设待验证 | `pending` | 问题尚未确认，FDE 卡阻塞 |
| 已签字 / 已转 Build | `signed` | 业务负责人已确认问题，可进入 Build |
| 已过期 | `expired` | 签字过期需重新确认（`hive discovery expire`），FDE 卡阻塞 |
| 未引用 | `unreferenced` | FDE 卡没有引用有效 Discovery |
| （卡面不存在 / 无） | `expired` | Discovery 已过期，需重新确认 |

卡面枚举取值固定为 `unreferenced`、`pending`、`signed`、`expired`（中文标签：未引用 / 待验证 / 已签字 / 已过期）。

## 5. 签字、哈希链与门禁规则（v0.2）

- `hive discovery sign <组> --by <姓名> --role <角色> [--note "…"]`：把机读行与 8 字段表格改为已签字，
  按改后文档**字节**算 `doc_sha256`（LF 行尾；`.gitattributes` 已对 `discovery/`、`plans/` 设 `text eol=lf`），
  在 `discovery/<组>.sign.json` 追加 `fde.sign/v1` 事件；`expire` 把文档置「已过期」并追加 `action: expire` 事件。
- 事件字段：`seq`、`action`（sign/expire）、`signer`、`role`、`at`、`note`、`doc_sha256`、`prev_hash`、`hash`；
  `hash = sha256(json.dumps(event_without_hash, ensure_ascii=False, sort_keys=True, separators=(",", ":")))`，
  `prev_hash` 为上一条 `hash`（首条空串）；`fde_check` 逐条重算并校验连续性、最新事件 `doc_sha256` 与当前字节一致。
- **仍是哈希链留痕，不是电子签名**（不接 CA、不验证签署人身份）；过期后需重新 `sign`。
- 只有 `discovery_ref` 非空 **且** `discovery_status == "signed"` 的 FDE 卡才放行领取/派发；未签字
  （未引用 / `pending` / `expired` / 引用为空）一律阻塞，原因固定 **`等待 Discovery 签字`**，不产生任何领取副作用。
- 老卡（没有任何 FDE 字段）不受影响，行为不变。

## 6. 卡片分组口径

- **不新增卡片类型**；只在现有任务卡上增加可选 FDE 字段（`discovery_ref` / `discovery_status` / `business_outcome` / `demo_ref`）。
- **任务分组统一复用已有 `series` 字段**：Discovery 的 `关联任务组` 就是卡面 `series` 名。
- `project` 仍是可见性 / 派发边界，不混用、**不新造 `group` 字段**。老卡一个键都不补齐，零迁移。

## 7. 轻量计划与变更记录纪律

- 轻量计划允许边开发边改，但**每次变化**必须在 `## 变更记录` 表格补一行。
- 登记用 `hive plan append-change <组> --change "…" --reason "…" --impact "…" [--date YYYY-MM-DD]`（`--dry-run` 只打印）；
  `hive plan show <组> [--json]` 只读查看各节与变更记录。
- 影响范围的变化（新增排除项、改变成功标准）必须回写 Discovery 的「伪需求 / 排除项」或「成功标准」。
- 变更记录保持时间倒序或正序一致即可，看板只展示最近 5 条。

## 8. 命令速查（v0.2）

```sh
python3 hive.py discovery list [--json]                  # 各组一览：状态/签字人/FDE 卡/计划/签字记录
python3 hive.py discovery show <组> [--json]             # 单组详情：机读行/8 字段/签字记录
python3 hive.py discovery new <组> --scenario "业务场景"  # 从模板建档（不覆盖已有）
python3 hive.py discovery sign <组> --by 姓名 --role 角色 [--note "…"]
python3 hive.py discovery expire <组> --reason "…" [--by 操作人]
python3 hive.py plan show <组> [--json]
python3 hive.py plan append-change <组> --change "…" --reason "…" --impact "…" [--dry-run]
python3 hive.py task new --title "…" --repo <仓> --from-discovery <组> --business-outcome "…" [--demo-ref …]
python3 hive.py doctor                                   # 末尾追加 [FDE] 摘要（FDE 卡/阻塞/ERROR/WARN）
python3 scripts/fde_check.py --dir . [--strict|--json|--md] [--stale-days N]
python3 scripts/fde_digest.py --dir . [--group <组>] [--json|--md] [--out FILE]
```

- `--from-discovery <组>`：按 Discovery 机读行推导 `series`、`discovery_ref`、`discovery_status`
  （`signed` → `discovery/<组>.md#signed` + `signed`；否则 `discovery/<组>.md` + `pending`），
  必须同时给 `--business-outcome`；与显式 `--series/--discovery-ref/--discovery-status` 冲突即报错。
- `--demo-ref` 形状：`http(s)://` URL 或仓库内相对路径；不允许空白、反斜杠、`..`、盘符、`javascript:`。
- 上述命令在协调仓根目录执行；其它目录加 `--dir <协调仓>`。详细操作示例见 `docs/操作手册.md` §17。

## 9. 巡检与 CI（fde_check / fde_digest / doctor）

`python scripts/fde_check.py --dir .` 只读校验 Discovery 文档 ↔ 卡片 ↔ series 关联；
ERROR 阻断，WARN 提示，`--strict` 时 WARN 也失败；`--stale-days N`（默认 30，0 关闭）对签字超期给 WARN。

| 级别 | code（v0.1 + v0.2） | 触发 |
|---|---|---|
| ERROR | `invalid_discovery_ref` / `missing_discovery_doc` / `missing_doc_status` / `status_mismatch` / `missing_doc_series` / `series_mismatch` | 引用非法/缺失、机读行缺失或与卡面不一致 |
| ERROR | `missing_business_outcome` / `signed_without_ref` | FDE 卡缺业务结果、`signed` 无 ref |
| ERROR | `incomplete_discovery_doc` | 被引用文档 8 字段缺失/占位符（`<…>`）/排除项为空（T-1391） |
| ERROR | `missing_sign_record` / `sign_chain_broken` / `signed_doc_tampered` / `sign_not_active` | `signed` 卡缺签字记录、链断/JSON 非法、签字后文档被改、签字已 expire 但卡仍 signed（T-1388） |
| WARN | `missing_plan` / `plan_missing_change_log` / `discovery_signed_stale` | 缺计划或变更记录表；签字超过 N 天 |

- 非 FDE 卡、`*_template.md`、`tasks/archive/` 不参与。
- `hive doctor` 末尾追加 `[FDE]` 摘要（FDE 卡 N 张 · 被阻塞 M 张 · 巡检 ERROR x / WARN y），失败降级不影响原判定（T-1392）。
- `scripts/fde_digest.py --group <组>` 输出 FDE 周报（组状态/签字/计划变更/卡统计/待补 demo/已可用；md 或 `--json`）（T-1393）。
- CI：`.github/workflows/fde-check.yml` 在 push/PR 上跑 `fde_check --dir . --strict` + FDE 测试清单（T-1394）。

## 10. 实现口径与数据流（T-1377～T-1414）

- 字段/CLI/门禁：`hive task new` 写 4 字段；`take/claim/accept` 锁前拦截（不建 worktree、不写租约），
  `dispatch`/worker 主循环跳过，原因固定 `等待 Discovery 签字`；`status --json` 附加 4 字段 + `discovery_ok`/`blocked_reason`（非 FDE 卡零新键）。
- 数据流：协调仓 `discovery/*.md` + `*.sign.json` + `plans/*-plan.md` + 卡面 FDE 字段 → `hive status --json` →
  HiveTeam 投影白名单 → `/api/summary` → `GET /api/business`（含 `?share=` 外部只读投影、`overview=1`、`/report`）→
  看板 `?view=business` 一屏三问；LightMem `fde.memory/v1` 业务记忆快照供术语表；业务视图只读，不写回卡片或文档。
- 演练样例：`examples/fde-pilot/tasks/`（3–5 张离线样例卡）；真实试点：`discovery/fde-v02.md`（已签字）+ `fde-v02` 系列 29 张卡。
- 详细验收记录见 `docs/FDE-v02落地验收.md`；命令操作见 `docs/操作手册.md` §17 与 `docs/使用指南.md` §11.5。
