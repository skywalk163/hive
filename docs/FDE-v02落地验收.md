# FDE v0.2 落地验收记录（系列 fde-v02，2026-12-29）

> 系列：`fde-v02`（T-1386 ~ T-1414，共 29 张）。范围：hive / hiveteam / lightmem / lightharness 四仓 + 文档收口。
> 计划：`plans/fde-v02-plan.md`（变更记录 3 条）；Discovery：`discovery/fde-v02.md`（已签字，签字人 skywalk（项目负责人））。
> 本记录对应收口卡 T-1414（`series_role: docs`）；验收日期：2026-12-29。

## 1. 结论

- **29/29 全部完成**：hive 10 张 + hiveteam 11 张 + lightmem 3 张 + lightharness 2 张 + 收口 3 张（含 T-1412 / T-1413 两张 verify 卡与 T-1414 本 docs 卡）。
- 真实协调仓 `python scripts/fde_check.py --dir . --strict`：**864 张卡（FDE 卡 29 张）→ 全部通过（0 error，0 warn，strict）exit 0**。
- 本卡验收命令全绿：3 个 FDE 模板/样例/模板 v0.2 测试文件 **22 passed**；`fde_check --strict` exit 0。
- 本轮 29 张卡本身就是试点组 `fde-v02` 的真实 Build 卡（全部已签字、带 `business_outcome`），业务视图 `?view=business&series=fde-v02` 可直接出三问。

## 2. 主线 A–E 落地对照（计划 → 状态）

| 主线 | 交付 | 卡号 | 状态 |
|---|---|---|---|
| A. Hive FDE 工具链 | `hive discovery` 生命周期、`fde.sign/v1` 哈希链、计划变更、`--from-discovery`、巡检扩展、doctor、周报、CI、模板 v0.2 | T-1386 ~ T-1395（10 张） | 10/10 done |
| B. HiveTeam 业务视图 v0.2 | 只读分享令牌/客户只读页、多组总览+新鲜度、业务周报导出、映射表覆盖检查、`demo_ref` 校验、业务术语表、部署对齐、试测包、发布后核验 | T-1396 ~ T-1406（11 张） | 11/11 done |
| C. LightMem 业务记忆 | 业务记忆快照 `fde.memory/v1` CLI、从 Discovery 生成草稿、隐私脱敏校验与样例（已合入 lightmem main `4eae4ef`，三远端对齐） | T-1407 ~ T-1409（3 张） | 3/3 done |
| D. LightHarness 可运行 demo | 可演示 Demo 约定 + `examples/fde_demo/` 离线标准件（模拟大模型）、`scripts/demo_smoke.py` 冒烟校验 | T-1410 ~ T-1411（2 张） | 2/2 done |
| E. 试点与收口 | hive verify（T-1412，strong-pass）、hiveteam verify（T-1413，strong-pass）、文档收口 + 本验收记录（T-1414） | T-1412 ~ T-1414（3 张） | 3/3（T-1414 随本卡合入 done） |

## 3. 逐卡对照（T-1386 ~ T-1414 → 状态）

| 卡 | 仓 / 角色 | 一句话交付 | 状态 |
|---|---|---|---|
| T-1386 | hive / main | `hive discovery` 子命令：list / show / new（从模板生成，不覆盖已有） | done |
| T-1387 | hive / main | `hive discovery sign / expire` + `discovery/<组>.sign.json` 哈希链留痕（`fde.sign/v1`） | done |
| T-1388 | hive / main | `fde_check` 接入签字记录校验：缺记录 / 篡改 / 链断裂 / 过期一致性 | done |
| T-1389 | hive / main | `hive plan show / append-change` 规范登记计划变更 | done |
| T-1390 | hive / main | `task new --from-discovery <组>` 自动带组/引用/状态 + `--demo-ref` 形状校验 | done |
| T-1391 | hive / main | `fde_check` 文档 8 字段完整性 + 占位符 + 签字过期 WARN（`--stale-days`） | done |
| T-1392 | hive / main | `hive doctor` 输出 `[FDE]` 巡检摘要（卡数/阻塞/ERROR/WARN） | done |
| T-1393 | hive / main | `scripts/fde_digest.py` FDE 周报（md/json） | done |
| T-1394 | hive / main | `.github/workflows/fde-check.yml` CI 门禁（`fde_check --strict` + FDE 测试） | done |
| T-1395 | hive / main | Discovery 模板 v0.2：业务术语表/干系人/合规红线/数据 quirks 可选节（向后兼容） | done |
| T-1396 | hiveteam / main | `scripts/business_share.py`：按组只读分享令牌（mint/verify/revoke/list/审计） | done |
| T-1397 | hiveteam / main | `/api/business?share=` 令牌校验 + 外部投影裁剪 + 访问审计 | done |
| T-1398 | hiveteam / main | `?view=business&share=<token>` 客户只读页（单组锁定、隐藏工程入口） | done |
| T-1399 | hiveteam / main | 多组总览 `overview=1` + 数据新鲜度/手动刷新 | done |
| T-1400 | hiveteam / main | 业务周报导出 `GET /api/business/report`（md）+ 页面导出按钮 | done |
| T-1401 | hiveteam / main | `business_status_map_check.py` 映射表覆盖检查 | done |
| T-1402 | hiveteam / main | `demo_ref` 形状校验与可用性标注 + `business_demo_check.py` | done |
| T-1403 | hiveteam / main | 业务术语表：读 `discovery/<组>.memory.json` → `/api/business` + 页面折叠区 | done |
| T-1404 | hiveteam / main | `deploy/incremental.sh` 补齐运行时依赖文件 + 静态防漏测试 | done |
| T-1405 | hiveteam / main | 业务视图试测包（30 秒三问自测）+ 反馈台账脚本（如实空态） | done |
| T-1406 | hiveteam / main | `post_release_verify.py` 增加 `/api/business` 与 `?view=business` 检查 + 上线清单 | done |
| T-1407 | lightmem / main | `scripts/fde_memory.py` 业务记忆快照 `fde.memory/v1` CLI + 文档 | done |
| T-1408 | lightmem / main | `fde_memory.py from-discovery` 从 Discovery 文档生成业务记忆草稿 | done |
| T-1409 | lightmem / main | 快照隐私脱敏校验 + 样例 `examples/fde-memory/internal-light.memory.json` | done |
| T-1410 | lightharness / main | 可演示 Demo 约定 + `examples/fde_demo/` 离线标准件（模拟大模型，不烧 token） | done |
| T-1411 | lightharness / main | `scripts/demo_smoke.py` demo 冒烟校验（离线、超时、JSON 结果） | done |
| T-1412 | hive / **verify** | hive 侧 FDE v0.2 收尾核验（全量 15 文件 123 passed + `fde_check --strict` + 反证） | done |
| T-1413 | hiveteam / **verify** | hiveteam 侧业务视图 v0.2 收尾核验（18 文件 229 passed + 端到端 24/24 + 反证） | done |
| T-1414 | hive / **docs** | 文档收口 + 本验收记录 `docs/FDE-v02落地验收.md` | 本卡（随合入 done） |

## 4. 实测命令输出

### 4.1 本卡验收命令（2026-12-29 在 hive 协调仓实测）

```text
$ python -m pytest -q tests/test_T1376_fde_templates.py tests/test_T1385_fde_examples.py tests/test_T1395_template_v2.py
......................                                                   [100%]
22 passed in 5.34s

$ python scripts/fde_check.py --dir . --strict
FDE 一致性巡检：<协调仓>
卡片扫描 864 张（FDE 卡 29 张）
结果：全部通过（0 error，0 warn，strict）
exit=0
```

### 4.2 Discovery / 计划 / 周报（协调仓真实数据）

```text
$ python hive.py --dir . discovery list
组	状态	关联任务组	签字人	FDE卡	计划	签字记录
fde-v02	已签字（signed）	fde-v02	skywalk（项目负责人）	29	有	有
internal-light	已签字（signed）	internal-light	周明（内部研发负责人）	0	有	无

$ python hive.py --dir . discovery show fde-v02
当前状态：已签字（signed）｜关联任务组：fde-v02｜业务负责人签字：skywalk（项目负责人）
FDE 卡：29 张（T-1386 … T-1414）
计划：plans/fde-v02-plan.md，变更记录 3 条
签字记录：discovery/fde-v02.sign.json，events=1，最近 sign @2026-12-28T23:03:22+08:00 by skywalk

$ python scripts/fde_digest.py --dir . --group fde-v02
# FDE 进展摘要（摘要）
- 组：fde-v02｜Discovery 已签字｜签字记录：有（events=1）｜计划：有（变更记录 3 条）
- 卡统计：total 29 · done 28（T-1414 收口时为 29）· blocked 0
- 待补 demo：25 张；已可用（带有效 demo_ref）：3 张（T-1398、T-1405、T-1410）
exit=0
```

### 4.3 其它仓验收引用（各卡 verify 结果）

- hive 全量 FDE 测试（T-1412 verify，POSIX）：15 个文件 **123 passed**；`fde_check --dir . --strict` exit 0。
- hiveteam 业务视图 v0.2 全量回归（T-1413 verify）：18 个文件 **229 passed**；端到端走查 24/24。
- lightmem 业务记忆（T-1407~T-1409 合入 main `4eae4ef` 后快照）：`tests/test_fde_memory*.py` **47 passed**。
- lightharness `demo_smoke.py` 冒烟 `examples/fde_demo`：exit 0，JSON `ok:true`。

> 说明：T-1414 在 Windows 本机复跑 hive 全量 15 个 FDE 文件时，109 passed / 14 failed，失败均为
> 测试夹具在 Windows 写文件产生 CRLF 导致 `signed_doc_tampered`（签字按 LF 字节算 sha256）；
> 非本卡验收集（本卡只需 3 个文件 22 passed）；POSIX 侧 T-1412 全量 123 passed。已记入「未做项」。

## 5. 试点组 `fde-v02` 真实数据说明

- **Discovery**：`discovery/fde-v02.md` 已签字——`> 当前状态：已签字`、`> 关联任务组：fde-v02`、
  `> 业务负责人签字：skywalk（项目负责人）`；8 字段完整（含 5 条排除项）。
- **签字记录**：`discovery/fde-v02.sign.json`，`schema: fde.sign/v1`，`events=1`：
  `seq=1, action=sign, signer=skywalk, role=项目负责人, at=2026-12-28T23:03:22+08:00`，
  `doc_sha256=3170d7af…`、`hash=deab85b1…`，哈希链校验通过且与当前文档字节一致。
- **轻量计划**：`plans/fde-v02-plan.md` 固定 5 节 + `## 变更记录` 3 条（首版建组、按项目依次、按项目并行）。
- **29 张真实 FDE 卡**：全部 `series: fde-v02`、`discovery_ref: discovery/fde-v02.md#signed`、
  `discovery_status: signed`、带 `business_outcome`；其中 3 张 done 卡带有效 `demo_ref` 进入业务视图「已可用」。
- **巡检**：`fde_check --strict` → 864 卡 / FDE 29 / 0 error / 0 warn / exit 0（本组 0 告警）。

## 6. 未做项与下一步

- **未做**：真实客户签约与付费外链（本阶段仅按组只读分享令牌 + 客户只读页，离线验证）。
- **未做**：多租户账号权限系统（仍为单团队 + 按组只读令牌）。
- **未做**：电子签名 / CA 签署（`fde.sign/v1` 仅哈希链留痕与篡改检测，不验证签署人身份）。
- **未做**：T12「合并 Discovery 与计划文档」评估——本阶段维持两文档分离（`docs/FDE落地验收-20261228.md` 结论延续）。
- **未做**：真实线上环境联调、真实浏览器交互测试、真实在线 LLM（全部离线 stub / 模拟大模型验证）。
- **未做（平台兼容）**：Windows 下测试夹具写文件 CRLF 导致签字 sha 校验的平台相关失败（14 例，见 §4 说明）；
  业务口径要求 LF 行尾（`.gitattributes` 已约束 `discovery/`、`plans/`），后续可统一夹具 `newline="\n"` / 写 bytes。
- **下一步**：真实项目按 `discovery/_template.md` 建组 → `discovery sign` → `task new --from-discovery` 建卡 →
  日常跑 `fde_check --strict` / `fde_digest` / `doctor`，并把 `fde-check.yml` 作为合并门禁。

> v0.3 衔接（T-1444 / T-1449）：本组 25 张缺 `demo_ref` 的 done 卡已补齐为 `docs/FDE演示索引.md#t-xxxx`
> 锚点（29/29 全部有 `demo_ref`，索引覆盖全部 29 卡）；v0.3 验收记录见 [`docs/FDE-v03落地验收.md`](FDE-v03落地验收.md)。