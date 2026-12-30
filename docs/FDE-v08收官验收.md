# FDE v0.8 收官验收记录（系列 fde-v08，2026-12-31）

> 系列：`fde-v08`（T-1706 ~ T-1720，共 15 张）。范围：hive / hiveteam / lightmem / lightharness 四仓收官发布版（版本 patch +0.0.1、治理补齐、发布材料与发布工具、四仓最终 verify、文档收口）。
> 计划：`plans/fde-v08-plan.md`；Discovery：`discovery/fde-v08.md`（已签字，签字人 skywalk（项目负责人））。
> 本记录对应收口卡 T-1719（`series_role: docs`）；验收日期：2026-12-31。配套：[版本矩阵与发布说明-v0.8](版本矩阵与发布说明-v0.8.md)、[收官发布核对单](收官发布核对单.md)。

## 1. 结论

- **15/15 全部收口**：主线 A 4 张（T-1706~T-1709）+ 主线 B 5 张（T-1710~T-1714）+ 主线 C 4 张（T-1715~T-1718）+ 主线 D 2 张（T-1719~T-1720），全部 `state: done`。
- 四仓版本统一 patch +0.0.1：**hive `0.17.01`、hiveteam `0.8.1`、lightmem `0.2.1`、lightharness `0.7.1rc1`（展示 `0.7.1-rc1`）**；版本一致性测试全部通过。
- 治理终态：fde-v07 / fde-v08 合同、租户归属、local-hmac 外部凭证补齐；`hive fde checklist` 对 `fde-v02`~`fde-v08` 七组均「全部通过」（每组 8 项 PASS）；`fde-v02` 历史 cosigner 缺口如实保留未虚构。
- 四仓 verify：hive T-1715 **36 passed** + `fde_check --strict`/`--require-demo --strict` 0 error 0 warn；hiveteam T-1716 **45 passed** + `post_release_verify.py --selftest` 19/19 PASS；lightmem T-1717 **87 passed, 3 skipped**（无 Go skip）；lightharness T-1718 **81 passed** + `demo_manifest --strict` ok + `test_T0875_*` **10 passed**。
- 发布工具：`scripts/release_check.py --dir . --version 0.17.01 --json` 在干净 main 工作树全绿（`ok=true`，7/7 checklist、seed_audit checked=508 errors=0）；`scripts/release_pack.py --dir . --out <临时目录> --json` 产出 `hive-seed-0.17.01.zip`（sha256 `7213c143a16dbb15870386ad850f2a27fa819ae4fe7ec660275ffa11530b6a29`，size 3524794，file_count 508，seed_audit ok=true）。
- **收官声明**：FDE 系列首期开发在第十轮（v0.8 / R238）画上句号；后续只做真实外部凭据联调与运营，不再开新一轮 FDE 功能主线。

## 2. 主线 A–D 落地对照（计划 → 状态）

| 主线 | 交付 | 卡号 | 状态 |
|---|---|---|---|
| A. 四仓版本递增 | hive 0.17.01 / hiveteam 0.8.1 / lightmem 0.2.1 / lightharness 0.7.1rc1 + CHANGELOG + 版本一致性守卫 | T-1706 ~ T-1709（4 张） | 4/4 done |
| B. 收官治理与发布工程 | fde-v07/fde-v08 治理数据、版本矩阵与发布说明、`release_check.py`、`release_pack.py` | T-1710 ~ T-1714（5 张） | 5/5 done |
| C. 四仓收官 verify | hive / hiveteam / lightmem / lightharness 回归、版本证据与反证 | T-1715 ~ T-1718（4 张） | 4/4 done |
| D. 收官文档与核对单 | 本验收记录 + 操作手册/使用指南收口 + 收官发布核对单 | T-1719 ~ T-1720（2 张） | 2/2 done |

## 3. 四仓版本矩阵

| 仓 | 版本（canonical） | 展示写法 | 版本真源 |
|---|---|---|---|
| hive | `0.17.01` | `0.17.01` | `hive.py` `VERSION` / `pyproject.toml` / `CHANGELOG.md` / `release.json` |
| hiveteam | `0.8.1` | `0.8.1` | `bridge/hive_buzz_bridge.py` `VERSION` / `CHANGELOG.md` |
| lightmem | `0.2.1` | `0.2.1` | `kernel/mcp.go` / `kernel/mcp_transport.go` / `kernel/cmd/lightmem-mcp/main.go` / `sdk/python/lightmem_sdk.py` / `docs/api.openapi.yaml` |
| lightharness | `0.7.1rc1` | `0.7.1-rc1` | `pyproject.toml`（PEP 440）/ `src/设置引导.light` |

## 4. 四仓实测汇总

| 仓 | verify 卡 | 实测结果 | 证据摘要 |
|---|---|---|---|
| hive | T-1715 | **36 passed**；`fde_check --strict` / `--require-demo --strict` 均 0 error 0 warn（1115 卡 / FDE 250 卡） | `hive.py --version` → `0.17.01`；VERSION/pyproject/CHANGELOG 一致；release_pack sha256=`7213c143…`；反证：版本不符/坏 pyproject exit 1、坏 seed exit 1、坏 fde-v07 签字 hash → fde_check 2 error exit 1 |
| hiveteam | T-1716 | **45 passed**；`post_release_verify.py --selftest` **19/19 PASS** | `bridge/hive_buzz_bridge.py --version` → `0.8.1`；令牌哈希鉴权/任务 feed/提交包/admin 审核/网关安全/agent status/安全文档回归通过 |
| lightmem | T-1717 | **87 passed, 3 skipped**（29.54s） | `kernel/mcp.go` `MCPDefaultVersion="0.2.1"`、healthz version、`SetServerVersion("0.2.1")`、SDK `__version__="0.2.1"`、OpenAPI `0.2.1`；3 skipped 为无 Go 工具链的真实二进制 soak 用例（显式 skip） |
| lightharness | T-1718 | **81 passed**（28.67s）；`demo_manifest --strict --json` → `{"ok": true, "schema_version": 2, "errors": []}`；`test_T0875_*` **10 passed** | `pyproject.toml` `version = "0.7.1rc1"`；`src/设置引导.light` 展示 `0.7.1-rc1`；Demo v0.6 工具链回归全通过 |

### 4.1 fde-v02~fde-v08 checklist 终态（真实协调仓）

| 组 | 结论 | PASS 项 |
|---|---|---|
| fde-v02 | 全部通过 | 8/8（历史 cosigner 缺口如实保留，不虚构） |
| fde-v03 | 全部通过 | 8/8 |
| fde-v04 | 全部通过 | 8/8 |
| fde-v05 | 全部通过 | 8/8 |
| fde-v06 | 全部通过 | 8/8 |
| fde-v07 | 全部通过 | 8/8 |
| fde-v08 | 全部通过 | 8/8（含 `verify_cards_done`：4 张 verify 卡全部 done） |

### 4.2 本卡（T-1719）实测输出

- `python -m pytest -q tests/test_T1376_fde_templates.py tests/test_T1385_fde_examples.py tests/test_T1395_template_v2.py` → `22 passed in 5.72s`（exit 0，TMP/TEMP=G:\t）。
- `python scripts/fde_check.py --dir . --strict` → `卡片扫描 1116 张（FDE 卡 250 张）结果：全部通过（0 error，0 warn，strict）`（exit 0）。
- `python scripts/fde_check.py --dir . --require-demo --strict` → `卡片扫描 1116 张（FDE 卡 250 张）结果：全部通过（0 error，0 warn，strict）`（exit 0）。
- `hive fde checklist fde-v02`~`fde-v08` 逐组 → 均「结论：全部通过」、8 项 PASS、exit 0（fde-v08 `verify_cards_done` 4 张 verify 卡全部 done）。
- 发布工具复核：`release_check.py --dir . --version 0.17.01 --json` → `ok=true`（9 checks：版本 4 项 + fde_strict + fde_checklists 7/7 + seed_build + seed_audit + remotes）；`release_pack.py` sha256 `7213c143a16dbb15870386ad850f2a27fa819ae4fe7ec660275ffa11530b6a29`。

## 5. 逐卡对照（T-1706 ~ T-1720 → 状态与验收入口）

### T-1706

`hive 版本号 +0.0.1：0.17.00 → 0.17.01（VERSION/pyproject/CHANGELOG）`（hive）— done。`hive.py` `VERSION`、`pyproject.toml`、`CHANGELOG.md` 顶部同步 `0.17.01`；新增 `tests/test_T1706_version_bump.py`；版本一致性测试通过。

### T-1707

`hiveteam 版本号 +0.0.1：0.8.0 → 0.8.1（bridge VERSION + CHANGELOG）`（hiveteam）— done。`bridge/hive_buzz_bridge.py` `VERSION="0.8.1"`、CHANGELOG 顶部新增 0.8.1 段；新增 `tests/test_T1707_version_bump.py`；`--version` 输出 `0.8.1`。

### T-1708

`lightmem 版本号 +0.0.1：0.2.0 → 0.2.1（MCP/SDK/OpenAPI 统一）`（lightmem）— done。`kernel/mcp.go`、`kernel/mcp_transport.go`、`kernel/cmd/lightmem-mcp/main.go`、`sdk/python/lightmem_sdk.py`、`docs/api.openapi.yaml`、CHANGELOG 统一 `0.2.1`；新增 `tests/test_T1708_version_bump.py`。

### T-1709

`lightharness 版本号 +0.0.1：0.7.0rc1 → 0.7.1rc1（展示 0.7.1-rc1）`（lightharness）— done。`pyproject.toml` 写 PEP 440 `0.7.1rc1`，`src/设置引导.light`、`src/设置页.light`、示例测试展示 `0.7.1-rc1`；新增 `tests/test_T1709_version_bump.py`；`tests/test_T0875_首启与添加所选.py` 通过。

### T-1710

`fde-v07 治理数据补齐：合同/租户/外部凭证`（hive）— done。用既有 CLI 生成 `contracts/fde-v07.json`（HIVE-FDE-V07-PILOT-2026，active）、`tenants/default.json` 追加归属、`discovery/fde-v07.attest.json` + `proofs/fde-v07.hmac.json`（local-hmac 演示 key）；新增 `tests/test_T1710_pilot_governance_v07.py`（6 项）；`fde checklist fde-v07` 全部通过。

### T-1711

`fde-v08 收官治理数据补齐：合同/租户/外部凭证`（hive）— done。生成 `contracts/fde-v08.json`（HIVE-FDE-V08-PILOT-2026，active）、租户归属、`discovery/fde-v08.attest.json` + `proofs/fde-v08.hmac.json`；新增 `tests/test_T1711_pilot_governance_v08.py`（6 项）；收口后 `fde checklist fde-v08` 8 项全 PASS。

### T-1712

`版本矩阵与发布说明：docs/版本矩阵与发布说明-v0.8.md`（hive）— done（含重开修复）。新增一页版本矩阵（四仓版本）、FDE 九轮里程碑 v0.1~v0.8、能力索引、版本递增规则、发布/验证/回滚命令、已知边界与收官声明；新增 `tests/test_T1712_release_notes.py`（4 项）。T-1715 在 Windows 发现 CRLF 误报后重开修复：`_read()` 行尾归一化，四平台 4 passed。

### T-1713

`发布就绪总检：scripts/release_check.py`（hive）— done。新增 `--dir/--version/--json/--repo name=dir:version/--skip-fde/--skip-seed/--skip-remotes`，输出 `hive.release.check/v1`；覆盖版本/CHANGELOG/FDE 巡检+各组 checklist/seed/远端汇总，网络失败不误判，坏参数 exit 2、关键项失败 exit 1；新增 `tests/test_T1713_release_check.py`（8 项）。

### T-1714

`收官发布包：scripts/release_pack.py`（hive）— done。新增 `make_seed --format zip --verify` → 临时目录解压 `seed_audit --strict` → `RELEASE.json`（`hive.release.pack/v1`：tool_version/created_at/source_commit/seed_zip/sha256/size/file_count/seed_audit）；输出目录必须在仓库外，审计失败 exit 1 且清理产物；新增 `tests/test_T1714_release_pack.py`（5 项）。

### T-1715

`hive 收官 verify：版本/发布/治理判据 + fde_check strict/require-demo + 反证`（hive）— done。卡面 7 文件 `36 passed`；`fde_check --strict`/`--require-demo --strict` 全绿；版本 0.17.01；fde-v02~v07 checklist 全部通过；`release_check` 记录结果与 `release_pack` sha256/审计；反证（版本不符、坏 pyproject、坏 seed token、坏 fde-v07 签字 hash）均 exit 1。期间触发 T-1724 与 T-1712 重开修复。

### T-1716

`hiveteam 收官 verify：版本 0.8.1 + 网关/安全关键回归`（hiveteam）— done。卡面 8 文件 `45 passed`；`bridge/hive_buzz_bridge.py --version` → `0.8.1`；`post_release_verify.py --selftest` 19/19 PASS；无业务代码改动。

### T-1717

`lightmem 收官 verify：版本 0.2.1 + v0.6 业务记忆回归`（lightmem）— done。修复 T-1725（Windows SIGUSR 导入）后卡面 13 文件 `87 passed, 3 skipped`（无 Go skip）；0.2.1 版本常量五处一致；无业务代码改动。

### T-1718

`lightharness 收官 verify：版本 0.7.1rc1 + 设置/首启 + Demo v0.6 回归`（lightharness）— done。卡面 11 文件 `81 passed`；`demo_manifest --strict --json` ok schema_version 2；`test_T0875_首启与添加所选.py` `10 passed`；pyproject `0.7.1rc1` / 展示 `0.7.1-rc1`；无业务代码改动。

### T-1719

`FDE v0.8 收官文档 + 验收记录 docs/FDE-v08收官验收.md`（hive）— 本卡收口。更新 `docs/FDE落地.md`（142 行 ≤150，新增 §15 v0.8 收官与版本矩阵/核对单链接，保留全部既有断言关键词）；`docs/任务卡模板.md` 模板 F 增补 v0.8 收官速查；`docs/FDE-v07落地验收.md` 末尾指向 v0.8；新增本验收记录；本卡 verify `22 passed` + `fde_check --strict`/`--require-demo --strict` 全绿。

### T-1720

`收官发布核对单 + 操作手册/使用指南收口`（hive）— done。新增 `docs/收官发布核对单.md`（8 节 checkbox：版本递增/CHANGELOG/fde-v02~v08 checklist/release_check+release_pack/四仓 verify/多远端对齐/seed 边界/签收）；`docs/操作手册.md` 增 §19、`docs/使用指南.md` 增 §14「收官发布/版本递增/最终校验」并互相链接；新增 `tests/test_T1720_closeout_checklist.py`（4 项）；与既有 T1647 共 `7 passed`。

### 计划外补充（非 15 张计划卡）

- **T-1724**（hive）：T-1715 在 Windows 发现 `seed_audit --strict` 对 `test_output.txt` 与 `scripts/join-agent.ps1` 报 abs_path warning，清理维护者 home 绝对路径为占位；`seed_audit --strict` checked=508 errors=0 warnings=0。
- **T-1725**（lightmem）：T-1717 在 Windows 发现 `scripts/lightmem_bluegreen_soak.py` 模块级引用 `signal.SIGUSR2/SIGUSR1` 导入失败，改为按可用信号构造；`5 passed, 3 skipped`。

## 6. 已知边界与未做项

- **真实第三方 CA / 电子签名未接入**：外部签署凭证使用 `local-hmac` 演示 key（`proofs/pilot-demo.key`，非敏感、非真实密钥）。
- **真实 OpenAI 凭据未内置**：外部模型/接口测试使用本地替身或离线夹具，不写入真实 token/密钥。
- **真实 ECS 线上部署未开通**：部署与升级脚本就绪，线上环境待外部资源。
- **真实计费未接入**：配额/额度为本地模型与统计，不做真实结算。
- **`fde-v02` cosigner 历史缺口**：老签字事件无会签人，如实保留未虚构（不虚构历史会签人）。
- 不改光明编译器行尾治本方案；本轮不新增功能主线、不改 FDE 卡类型与老卡行为；seed zip/大文件/真实密钥不入 git。

## 7. 收官声明

FDE 系列首期开发在第十轮（`fde-v08` / R238 / T-1706~T-1720）画上句号：四仓版本统一 patch 递增至 hive `0.17.01` / hiveteam `0.8.1` / lightmem `0.2.1` / lightharness `0.7.1rc1`（展示 `0.7.1-rc1`）；`fde-v02`~`fde-v08` 治理数据、检查清单、版本矩阵与发布说明、发布总检、发布包、四仓 verify、收官验收记录与发布核对单全部齐备并验收通过。后续仅进行真实外部凭据联调（CA / OpenAI / ECS / 计费）与日常运营，不再开启新一轮 FDE 功能主线。
