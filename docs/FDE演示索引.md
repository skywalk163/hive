# FDE v0.2 试点组演示索引

> 适用组：`series: fde-v02`（29 张 FDE 卡，全部 `state: done`）。
> 每节一句话给出该卡**可打开 / 可运行的验收入口**（仓库内真实路径或命令）。
> 卡面 `demo_ref` 统一指向本文件对应锚点 `docs/FDE演示索引.md#t-xxxx`。
> 路径约定：未标仓名的路径在 `hive` 仓；`lightmem/`、`lightharness/`、`hiveteam/` 前缀表示对应仓库根下路径。

## T-1386

`hive discovery list / show / new` 生命周期入口：`python3 hive.py --dir . discovery list` 可列出 `discovery/` 下全部文档（如 `discovery/fde-v02.md`），实现在 `hive_discovery.py`，判据 `tests/test_T1386_discovery_cli.py`。

## T-1387

Discovery 签字/过期与审计链：`python3 hive.py --dir . discovery show fde-v02` 可看到签字记录 `discovery/fde-v02.sign.json`（`fde.sign/v1`），判据 `tests/test_T1387_discovery_sign.py`。

## T-1388

签字记录校验接入巡检：运行 `python3 scripts/fde_check.py --dir . --strict` 可对 `discovery/fde-v02.sign.json` 做缺记录/篡改/链断裂/过期一致性校验，判据 `tests/test_T1388_fde_check_sign.py`。

## T-1389

轻量计划变更登记：`python3 hive.py --dir . plan show fde-v02` 读出 `plans/fde-v02-plan.md` 的变更记录表，实现在 `hive_plan.py`，判据 `tests/test_T1389_plan_change.py`。

## T-1390

建卡联动：`python3 hive.py --dir . task new --from-discovery fde-v03 ...` 可由已签字 Discovery 推导 FDE 字段（本组 v0.3 的 T-1415 等卡即由此建出），判据 `tests/test_T1390_task_from_discovery.py`。

## T-1391

Discovery 文档内容完整性巡检：`python3 scripts/fde_check.py --dir . --strict` 校验 8 字段/占位符/签字过期，真实文档 `discovery/fde-v02.md` 当前通过，判据 `tests/test_T1391_fde_check_content.py`。

## T-1392

`hive doctor` 集成 FDE 巡检摘要：运行 `python3 hive.py --dir . doctor` 可在体检输出中看到 FDE 卡数/阻塞/ERROR/WARN 摘要，判据 `tests/test_T1392_doctor_fde.py`。

## T-1393

FDE 周报/进展摘要 CLI：`python3 scripts/fde_digest.py --dir . --group fde-v02` 输出该组进展摘要（支持 `--json`），判据 `tests/test_T1393_fde_digest.py`。

## T-1394

CI 门禁工作流：文件 `.github/workflows/fde-check.yml` 在 push/PR 时跑 `fde_check --strict` 与 FDE 测试，判据 `tests/test_T1394_fde_ci_workflow.py`。

## T-1395

Discovery 模板 v0.2：`discovery/_template.md` 含业务术语表、组织与干系人、合规红线、数据 quirks 可选节，真实文档 `discovery/fde-v03.md` 为沿用样例，判据 `tests/test_T1395_template_v2.py`。

## T-1396

按组只读分享令牌 CLI：`python3 scripts/business_share.py --help`（`mint / verify / revoke / list`），实现 `hiveteam/scripts/business_share.py`，判据 `hiveteam/tests/test_T1396_business_share.py`。

## T-1397

分享令牌接口 `GET /api/business?share=<token>`：实现见 `hiveteam/scripts/dashboard_api.py` 与 `hiveteam/scripts/business_view.py`，外部分享投影说明见 `hiveteam/docs/业务视图-客户只读链接.md`，判据 `hiveteam/tests/test_T1397_business_share_api.py`。

## T-1398

客户只读页面入口：`hiveteam/web/dashboard.html?view=business&share=<token>`（单组锁定、隐藏工程入口），使用说明 `hiveteam/docs/业务视图-客户只读链接.md`，判据 `hiveteam/tests/test_T1398_business_share_ui.py`。

## T-1399

多组总览与数据新鲜度：`hiveteam/web/dashboard.html` 的 `?view=business&overview=1` 入口及 `/api/business` 新鲜度/手动刷新，判据 `hiveteam/tests/test_T1399_business_overview.py`。

## T-1400

业务周报导出：`GET /api/business/report?series=<组>&format=md`（页面「导出周报」按钮同源），口径见 `hiveteam/docs/业务视图.md`，判据 `hiveteam/tests/test_T1400_business_report.py`。

## T-1401

业务状态映射表覆盖检查：`python3 scripts/business_status_map_check.py --hive-dir <协调仓> --check`（读 `hiveteam/config/business-status-map.json`），判据 `hiveteam/tests/test_T1401_status_map_check.py`。

## T-1402

`demo_ref` 可用性标注 + 离线检查：`python3 scripts/business_demo_check.py --hive-dir <协调仓> --root <仓库根> --check`，判据 `hiveteam/tests/test_T1402_business_demo.py`。

## T-1403

业务视图术语表：`/api/business` 与 `hiveteam/web/dashboard.html` 折叠区读取 `discovery/<组>.memory.json`（`fde.memory/v1`），说明见 `hiveteam/docs/业务视图-术语表.md`，判据 `hiveteam/tests/test_T1403_business_glossary.py`。

## T-1404

部署对齐：`hiveteam/deploy/incremental.sh` 已补齐看板运行时依赖，静态防漏断言见 `hiveteam/tests/test_T1404_deploy_files.py`。

## T-1405

业务视图试测包与反馈台账：`hiveteam/docs/业务视图-试测包.md` + `python3 scripts/business_view_trial.py summary`（如实空态），判据 `hiveteam/tests/test_T1405_business_trial.py`。

## T-1406

发布后核验扩展：`python3 scripts/post_release_verify.py --selftest` 覆盖 `/api/business` 与 `?view=business` 检查，上线清单 `hiveteam/docs/业务视图-上线清单.md`，判据 `hiveteam/tests/test_T1406_post_release_business.py`。

## T-1407

业务记忆快照 CLI：`python3 scripts/fde_memory.py --help`（`init/add-term/export/check/...`），实现 `lightmem/scripts/fde_memory.py`，文档 `lightmem/docs/fde-memory.md`，判据 `lightmem/tests/test_fde_memory.py`。

## T-1408

从 Discovery 抽业务记忆草稿：`python3 scripts/fde_memory.py from-discovery discovery/<组>.md --out <快照>`（只抽不编），判据 `lightmem/tests/test_fde_memory_from_discovery.py`。

## T-1409

业务记忆隐私脱敏校验 + 样例：`python3 scripts/fde_memory.py check lightmem/examples/fde-memory/internal-light.memory.json --strict` 实测 `[OK]`，判据 `lightmem/tests/test_fde_memory_privacy.py`。

## T-1410

可演示 Demo 约定与离线标准件：`lightharness/docs/可演示Demo约定.md` + `lightharness/examples/fde_demo/README.md`（`demo.json` 清单），判据 `lightharness/tests/test_T1410_fde_demo_doc.py`。

## T-1411

Demo 冒烟校验 CLI：`python3 scripts/demo_smoke.py examples/fde_demo --json` 输出 `"ok": true` 且含 `DEMO_OK`，判据 `lightharness/tests/test_T1411_demo_smoke.py`。

## T-1412

hive 侧 FDE v0.2 收尾核验：验收记录见 `docs/FDE-v02落地验收.md`（含全量 pytest 汇总、`scripts/fde_check.py --dir . --strict` 输出与端到端反证）。

## T-1413

hiveteam 侧业务视图 v0.2 收尾核验：核验记录见 `results/T-1413.json`（18 个判据文件 229 passed + 端到端走查 24/24），复跑命令为卡面 verify 的 pytest 全量回归。

## T-1414

FDE v0.2 文档收口与验收记录：`docs/FDE-v02落地验收.md`（含主线 A–E 对照与实测命令输出）。