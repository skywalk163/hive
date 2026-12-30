# FDE v0.7 落地验收记录（系列 fde-v07，2026-12-30）

> 系列：`fde-v07`（T-1606 ~ T-1656，共 51 张）。范围：hive / hiveteam / lightmem / lightharness 四仓 + E 线治理数据补齐 + 四张 verify + 文档收口。
> 计划：`plans/fde-v07-plan.md`；Discovery：`discovery/fde-v07.md`（已签字，签字人 skywalk（项目负责人））。
> 本记录对应收口卡 T-1656（`series_role: docs`）；验收日期：2026-12-30。

## 1. 结论

- **51/51 全部收口**：主线 A 10 张（T-1606~T-1615）+ 主线 B 15 张（T-1616~T-1630）+ 主线 C 12 张（T-1631~T-1642）+ 主线 D 7 张（T-1643~T-1649）+ 主线 E 7 张（T-1650~T-1656，含治理补齐、4 张 verify 与本 docs 卡）。
- 四仓 verify：hive T-1652 **202 passed, 1 skipped** + `fde_check --strict` / `--require-demo --strict` 0 error 0 warn；hiveteam T-1653 **164 passed** + 本地端到端走查 26 项全 PASS；lightmem T-1654 **91 passed**；lightharness T-1655 **76 passed** + `demo_manifest --strict` schema_version 2。
- 治理现状：fde-v06（T-1650）与 fde-v02（T-1651）已补齐 `contracts/<组>.json`、`tenants/default.json` 归属与 `discovery/<组>.attest.json` + `proofs/<组>.hmac.json`（local-hmac，演示 key 非敏感；fde-v02 诚实保留 cosigner 缺项），`hive fde checklist fde-v05` / `fde-v06` 均「全部通过」。
- 收口过程发现并修复 1 个集成假阳性：T-1652 首轮 verify 发现 T-1631/T-1644 测试夹具含 PEM 字面量被 seed_audit 拦截，按流程建最小修复卡 T-1705（仅改测试夹具为运行期拼接）合入后 T-1652 重跑全绿。
- 本卡实测：见 §5（verify pytest 3 文件、`fde_check --strict` 与 `--require-demo --strict` 全绿）。

## 2. 主线 A–E 落地对照（计划 → 状态）

| 主线 | 交付 | 卡号 | 状态 |
|---|---|---|---|
| A. Hive 干净分发 | `init --fresh`、`make_seed.py`、`publish_seed_branch.py`、workspace 标记/status、`upgrade_from_seed.py`、`install-hive.sh/ps1`、`seed_audit.py`、新用户安装文档、`clone-fresh`、`seed-check.yml` | T-1606 ~ T-1615（10 张） | 10/10 done |
| B. Hiveteam 外网 Agent 网关与 Hive external 桥 | 令牌哈希鉴权/限流/审计、任务 feed、预留、提交包上传/查询/取消、artifact 指针 API、admin 审核、CLI、`hive external pull/import/trial`、示例客户端、审核面板、部署核验、接入文档、安全加固 | T-1616 ~ T-1630（15 张） | 15/15 done |
| C. 大文件中转与 OpenI 桥 | artifact 指针登记、本地分片/断点续传、OpenI backend、push/pull、重试超时、prune/gc、一键 relay、FDE bundle/backup/migrate 集成、OpenI 接口文档、中转手册、演练脚本、下载缓存 | T-1631 ~ T-1642（12 张） | 12/12 done |
| D. 安全与运维加固 | hive external 提交安全、`secret_scan.py`、hiveteam `agent status`/quota、artifact 审计、操作文档 v0.7、hiveteam 安全文档、多远端 `remotes status/sync` | T-1643 ~ T-1649（7 张） | 7/7 done |
| E. 治理补齐、四仓 verify 与文档收口 | fde-v06/fde-v02 治理数据补齐（T-1650/T-1651）；hive/hiveteam/lightmem/lightharness verify（T-1652~T-1655）；文档收口+本验收记录（T-1656） | T-1650 ~ T-1656（7 张） | 7/7 收口 |

## 3. 四仓实测汇总（2026-12-30）

| 仓 | verify 卡 | 测试结果 | 端到端走查 / 反证摘要 |
|---|---|---|---|
| hive | T-1652 | **202 passed, 1 skipped**（31 文件，226.79s）；`fde_check --strict` / `--require-demo --strict` 均 0 error 0 warn（1096 卡 / FDE 235 卡） | 真实协调仓：`make_seed --format dir --verify` ok=true total_files=496；`seed_audit --strict` checked=497 errors=0 ok=true；seed `workspace status` clean=true total_live=0；`fde checklist fde-v05`/`fde-v06` 均全部通过 8 项 PASS；`remotes status --json` ok=true（origin aligned，gitcode/github ahead 17）。反证：假 token seed_audit exit 1 `secret_content:github_token` 且不打印明文；external_relay 拒绝 `../evil.patch` 与 `/etc/passwd`；artifact 篡改 sha verify exit 1、过期指针 `audit --strict` exit 1（`expired`）；OpenI fake 后端 push/pull exit 0，flaky/timeout 重试用例 2 passed。过程中的 seed_audit 假阳性已由 T-1705 修复。 |
| hiveteam | T-1653 | **164 passed**（19 文件，153.18s） | 临时目录起本地 `dashboard_api.make_server` 端到端 26 项全 PASS：无 token 401；普通 token 查 admin 403 `insufficient_scope`；任务列表安全投影不含 owner/agent/lease/internal_path；预约 201、冲突 409 `already_reserved`；正常 zip 提交 201 `pending_review`；坏 sha 400 `sha_mismatch`；超限 413 `body_too_large`；路径穿越 400 `path_traversal`；zip bomb 400 `zip_bomb`；admin accept 200、重复审 409 `not_pending`、reject 200；artifact 登记 201、agent 隔离（a=1/b=0）、`content_base64` 400；`/api/agent/status` quota=50 且不含 token 明文/哈希；CLI `token-hash` exit 0 无明文；demo client tasks/reserve/submit/status 全流程 exit 0；`post_release_verify.py --selftest` exit 0「selftest 全过」。 |
| lightmem | T-1654 | **91 passed**（13 文件，7.71s） | 临时目录抽查：report md 62 行 / html 单文件无外链；diff v05→v06 md 30 行、同文件「无变化」exit 0；history verify 正常 exit 0 / 篡改 exit 1；bundle verify 正常 exit 0 / 追加未登记文件 exit 1；query `--any --min-score 1 --limit 2` total=1 limit=2 exit 0、`--limit -1` exit 2；rules lint 合法 ok=true、坏 regex exit 1；scan 干净 exit 0、含假手机号/邮箱命中 2 条 exit 1 且原文出现 0 次。 |
| lightharness | T-1655 | **76 passed**（10 文件，26.42s）；`demo_manifest --strict --json examples/fde_demo/demo.json` → `{"ok": true, "schema_version": 2, "errors": []}` exit 0 | 临时目录反证：fail-fast 第 2 个失败即停（exit 1、stopped_early=true、total=2）；shard 1/2 exit 0、`--shard 3/2` exit 2；`demo_lint --root examples --strict` exit 0 ok=true；migrate-v1 schema_version=2、expected_files=['expected.txt','run.py'] 且 strict exit 0；index `--format md --out` exit 0、`--format md --json` 冲突 exit 2；compare before/after new_failures=['a']、坏输入 exit 2。 |

## 4. 逐卡对照（T-1606 ~ T-1656 → 状态与验收入口）

### T-1606

`干净初始化：hive init --fresh [--dry-run] 清理维护者工作区并生成新用户系统`（hive）— 状态：done。

- 交付要点：新增 `hive_init.py`：扫描/清理运行数据目录（tasks/results/inbox/drafts/discovery/plans/contracts/tenants/proofs/agents 及 `.hive` 缓存），保留 `_template.md`/`.gitkeep` 与系…
- `hive.py init` 接入 `--fresh/--dry-run/--force`：非空工作区不带 `--force` 只打印用法并退出 1（不删任何东西）；`--dry-run` 列出将删除/保留清单（未写任何文件）；已干净工作区幂等（保留原 created_at）；清理后若有 git 仓…
- 判据：`pytest tests/test_T1606_init_fresh.py`；实测 `7 passed in 28.95s`。

### T-1607

`干净种子构建：scripts/make_seed.py 生成无 live 数据的 seed 目录/zip 与 manifest`（hive）— 状态：done。

- 交付要点：新增 `scripts/make_seed.py --out <dir|zip> [--format dir|zip] [--verify] [--json]`：从系统仓收集文件，排除 tasks/results/inbox/drafts/discovery/plans/contracts/tena…
- 生成 `seed-manifest.json`（schema=hive.seed.manifest/v1，文件列表+sha256+大小+hive/python 工具版本，按路径排序、无墙钟时间）；zip 成员时间固定 1980-01-01，重复构建字节一致。
- 判据：`pytest tests/test_T1607_make_seed.py`；实测 `6 passed in 2.12s`。

### T-1608

`干净 seed 分支发布：scripts/publish_seed_branch.py 构建/校验孤儿 seed 分支`（hive）— 状态：done。

- 交付要点：新增 `scripts/publish_seed_branch.py [--repo .] [--branch seed] [--out-worktree DIR] [--dry-run] [--json]`：复用 `make_seed.build_seed(verify=True)` 产物，在隔离…
- 树审计：断言 `rev-list --parents` 仅 1 个提交（无父）、`ls-tree` 文件清单与 `seed-manifest.json` 一致、无 live 任务卡/results/inbox/.hive/密钥文件名；`core.quotepath=false` 处理中文路径。重复运…
- 判据：`pytest tests/test_T1608_publish_seed_branch.py`；实测 `6 passed in 45.83s`。

### T-1609

`工作区身份与体检：hive workspace status + .hive/workspace.json + doctor 提示`（hive）— 状态：done。

- 交付要点：新增 `hive_workspace.py`：`detect(root)` 输出 schema `hive.workspace/v1`（kind=seed|live|unknown、clean、total_live、counts、marker、hints、root）；`count_live` 统计…
- 判定：marker kind=seed|live 直接采用；无 marker 且存在运行数据（tasks/results 等）推断 live；空目录无 marker → unknown；`init --fresh` 写 kind=seed（与 hive_init 写入格式一致）。
- 判据：`pytest tests/test_T1609_workspace_status.py`；实测 `7 passed in 11.62s`。

### T-1610

`安全升级：scripts/upgrade_from_seed.py 用 seed 更新系统代码但不覆盖工作区数据`（hive）— 状态：done。

- 交付要点：新增 `scripts/upgrade_from_seed.py <seed-dir|zip> --target <workspace> [--dry-run|--apply] [--force] [--json]`：默认 dry-run 列新增/更新清单不写盘；`--apply` 只写系统代码/d…
- 安全校验：加载 seed 时按 manifest 逐文件校验 sha256+size（损坏/二进制异常拒绝）、拒绝未登记夹带文件、拒绝 manifest/zip 路径穿越与 zip 符号链接（安全解压，不调用 extractall）。
- 判据：`pytest tests/test_T1610_upgrade_from_seed.py`；实测 `8 passed in 1.57s`。

### T-1611

`跨平台安装脚本：scripts/install-hive.sh + install-hive.ps1 一键克隆并干净初始化`（hive）— 状态：done。

- 交付要点：新增 `scripts/install-hive.sh`（POSIX sh）与 `scripts/install-hive.ps1`（Windows PowerShell）：支持目标目录（`-d/--target`；ps1 `-Target/-d`）、`--remote`、`--branch`（默认…
- 安全：目标路径存在且非空时直接拒绝并退出非零（不删/不覆盖任何已有文件、不调用 git）；clone 失败给出明确错误恢复提示；HIVE_GIT/HIVE_PYTHON 环境变量便于测试注入假 git。
- 判据：`pytest tests/test_T1611_install_scripts.py`；实测 `6 passed, 1 skipped in 3.08s`。

### T-1612

`Seed 泄漏审计：scripts/seed_audit.py 检查 live 卡/结果/密钥与 token 泄漏`（hive）— 状态：done。

- 交付要点：新增 `scripts/seed_audit.py --dir <seed-dir> [--strict] [--json]`：输出 `hive.seed.audit/v1` `{schema, ok, strict, checked, errors, warnings, issues:[{path…
- 检查项：live 任务卡 `T-\d{4,}.md`（examples/docs/tests 示例区豁免）；results/inbox/drafts 非空（`live_results`/`live_inbox`/`live_drafts`）；其他数据目录非模板残留 `live_data`（`proo…
- 判据：`pytest tests/test_T1612_seed_audit.py`；实测 `6 passed in 1.12s`。

### T-1613

`新用户安装文档：README 快速开始 + docs/新用户安装.md（clean clone 口径）`（hive）— 状态：done。

- 交付要点：README §1 改为「协调仓库」：开头点明维护者 main 带 live 数据直接 clone 不是干净系统；新增 §1.1 新用户干净安装三选一（A: `init --fresh --dry-run`→`--fresh --force`；B: `git clone -b seed` / `cl…
- 新增 `docs/新用户安装.md`：前置依赖（Python≥3.9 标准库+git，无需 token）、三种干净安装方式、平台差异表、验证（workspace status kind=seed/doctor/status --json）、升级（upgrade_from_seed.py --appl…
- 判据：`pytest tests/test_T1613_docs_fresh.py`；实测 `2 passed in 0.44s`。

### T-1614

`一条命令干净克隆：hive clone-fresh <dest> 克隆系统并自动 fresh 初始化`（hive）— 状态：done。

- 交付要点：hive.py 新增 `clone-fresh <dest> [--remote URL] [--branch seed|main] [--dry-run] [--json]`（默认远端 https://github.com/skywalk163/hive.git、branch=main）：目标非空…
- 失败处理：clone 失败、缺 hive.py 或 init --fresh 失败时清理本次创建的目标内容（原本为空目录的保持为空，原本不存在的删除）并给出恢复提示；不自动 push、不读 token。
- 判据：`pytest tests/test_T1614_clone_fresh.py`；实测 `5 passed in 11.77s`。

### T-1615

`Seed 防回归 CI：.github/workflows/seed-check.yml 校验 seed 构建与审计`（hive）— 状态：done。

- 交付要点：新增 `.github/workflows/seed-check.yml`：push main / pull_request / workflow_dispatch 触发，`permissions: contents: read`，matrix 覆盖 `ubuntu-latest`、`windows…
- 步骤依次为：checkout + setup-python 3.12 → `scripts/make_seed.py --out ... --format dir --verify` → `scripts/seed_audit.py --dir ... --strict` → 本地 bare ori…
- 判据：`pytest tests/test_T1615_seed_ci.py`；实测 `5 passed in 3.58s`。

### T-1616

`外网 Agent 网关核心：令牌哈希鉴权 + 限流 + 审计（scripts/agent_gateway.py）`（hiveteam）— 状态：done。

- 交付要点：新增 `scripts/agent_gateway.py`：读取 `HIVE_AGENT_TOKENS_FILE`（`agent_id:sha256(token):scope:quota_per_min[:expires_at]`），缺省/缺失全部拒绝（fail-closed）。
- 鉴权：`verify_token(header, scopes)` 支持 Bearer、`sha256:` 前缀、`agent`/`admin` 与逗号分隔 scope、可选过期时间；`hmac.compare_digest` 恒定时间比摘要；缺/坏/过期 401，scope 不足 403。
- 判据：`pytest tests/test_T1616_agent_gateway_auth.py`；实测 `9 passed in 0.20s`。

### T-1617

`外网任务发现：GET /api/agent/tasks 与 /api/agent/tasks/<id>（外部安全字段）`（hiveteam）— 状态：done。

- 交付要点：在 `scripts/dashboard_api.py` 增加外网网关公共鉴权：Bearer 校验（401）、scope 校验（403）、每 agent 限流（429 + Retry-After），拒绝与成功访问都写脱敏审计 JSONL。
- 新增 `GET /api/agent/tasks?state=ready|all&series=&limit=&offset=`：只投影外部安全字段 `id/title/series/business_outcome/paths/verify/needs/complexity/state_label…
- 判据：`pytest tests/test_T1617_agent_tasks_api.py tests/test_dashboard_api.py`；实测 `65 passed in 5.01s`。

### T-1618

`外网任务预留：POST /api/agent/tasks/<id>/reserve + list/cancel（TTL 预约账本）`（hiveteam）— 状态：done。

- 交付要点：`scripts/agent_gateway.py` 增加 TTL 预约账本：`reserve_task` / `list_reservations` / `cancel_reservation`，落 `runtime/external_agent/reservations.json`，记录 sch…
- 同卡存在未过期预约时返回 409 `already_reserved`；过期记录自动置 `expired` 并释放；列表只返回本 token agent 的有效预约；取消仅限本人（他人 403、无有效预约 404），动作全部写脱敏审计。
- 判据：`pytest tests/test_T1618_agent_reservations.py`；实测 `6 passed in 0.95s`。

### T-1619

`外网提交包上传：POST /api/agent/submissions（zip/git bundle + manifest 校验）`（hiveteam）— 状态：done。

- 交付要点：`scripts/agent_gateway.py` 增加提交包校验与存储：`validate_sha256`、`validate_zip_bytes`、`check_submission_card`、`create_submission`；落 `runtime/external_inbox/<su…
- `scripts/dashboard_api.py` 注册 `POST /api/agent/submissions`：支持原始二进制 body 与 base64 JSON；必填头 `X-Hive-Card/X-Hive-Agent/X-Hive-Base/X-Hive-Sha256/X-Hive-…
- 判据：`pytest tests/test_T1619_agent_submissions.py`；实测 `7 passed in 0.67s`。

### T-1620

`外网提交查询与取消：GET /api/agent/submissions[/<id>] + cancel`（hiveteam）— 状态：done。

- 交付要点：`scripts/agent_gateway.py` 增加：`submission_public_view`（白名单字段 submission_id/card_id/status/created_at/sha256/size/message/review_note/base/bundle_type）…
- `scripts/dashboard_api.py` 注册 `GET /api/agent/submissions`、`GET /api/agent/submissions/<id>`、`POST /api/agent/submissions/<id>/cancel`；均需 Bearer + 对应…
- 判据：`pytest tests/test_T1620_agent_submissions_query.py`；实测 `3 passed in 0.53s`。

### T-1621

`外网大文件指针登记：POST/GET /api/agent/artifacts（不传二进制）`（hiveteam）— 状态：done。

- 交付要点：`scripts/agent_gateway.py` 增加制品元数据账本：`validate_artifact_payload` / `create_artifact` / `list_artifacts`，落 `runtime/external_agent/artifacts.json`，记录 s…
- 严格白名单校验：kind 仅 dataset/model、backend 仅 openi、sha256 64 位 hex、size 1..50GiB（负数/0/超大 400）、remote_ref 拒绝本地路径/`..`/file: 等本地敏感路径、拒绝 token/secret/authoriza…
- 判据：`pytest tests/test_T1621_agent_artifacts_api.py`；实测 `3 passed in 0.45s`。

### T-1622

`内部审核 API：admin 审核外部提交 accept/reject + 审计留痕`（hiveteam）— 状态：done。

- 交付要点：`scripts/agent_gateway.py` 增加 admin 审核：`admin_list_submissions`（支持 status 过滤/未知 400）、`review_submission`（仅 pending_review → accepted/rejected，终态/重复 40…
- `scripts/dashboard_api.py` 注册 `GET /api/agent/admin/submissions`、`POST /api/agent/admin/submissions/<id>/accept|reject`、`GET /api/agent/admin/submissi…
- 判据：`pytest tests/test_T1622_agent_admin_review.py`；实测 `4 passed in 0.55s`。

### T-1623

`网关运维 CLI：scripts/agent_gateway_cli.py（token 哈希、收件箱查看、导出/审核辅助）`（hiveteam）— 状态：done。

- 交付要点：新增 `scripts/agent_gateway_cli.py`（纯标准库）：`token-hash` 从 stdin 读明文 token 输出 `agent:sha256:scope:quota[:expires]` 行（支持 `--append` 写 tokens 文件并 chmod 600…
- 新增 `tests/test_T1623_agent_gateway_cli.py`：覆盖 token-hash 行格式/不回显/文件权限/可用 verify_token 校验、tokens list 隐藏明文与完整摘要、submissions list/show/export 正常与 sha 篡改…
- 判据：`pytest tests/test_T1623_agent_gateway_cli.py`；实测 `5 passed in 3.41s`。

### T-1624

`Hive 外部提交桥：hive.py external pull/import/list（从 hiveteam 或目录导入待审提交）`（hive）— 状态：done。

- 交付要点：新增 `scripts/external_relay.py`：校验 manifest 必填项（submission_id/card_id/agent_id/base/sha256/size/message/status）、只导入 pending_review、校验 sha256/size/zip 安…
- 支持两种来源：`--from-dir` 目录（`<id>.zip+<id>.json`、`<id>/submission.zip+metadata.json`、根目录 `submission.zip+metadata.json`，可 `--submission` 过滤）与 `--url --toke…
- 判据：`pytest tests/test_T1624_external_relay_import.py`；实测 `6 passed in 7.70s`。

### T-1625

`Hive 外部提交隔离试跑：external trial 在临时 worktree 应用补丁并跑卡面 verify`（hive）— 状态：done。

- 交付要点：在 `scripts/external_relay.py` 新增 `trial_submission()`（输出 `external.trial/v1`）：校验导入提交完整性，解析 zip 内 git bundle 或 unified patch，拒绝路径穿越/符号链接/超大单文件（>20MB）及非…
- 在临时目录 clone 主仓并 checkout 到提交声明 base（base 不存在、与卡面 base 不匹配均拒绝）；bundle 需满足 base 为其祖先，patch 先 `git apply --check` 校验冲突，再校验实际改动全部落在卡面 `paths` 内。
- 判据：`pytest tests/test_T1625_external_trial.py`；实测 `7 passed in 18.32s`。

### T-1626

`外网 Agent 示例客户端：scripts/agent_demo_client.py（stdlib，无 hive/gitea 依赖）`（hiveteam）— 状态：done。

- 交付要点：新增 `scripts/agent_demo_client.py`（仅标准库，无 hive/gitea 依赖），支持 `tasks` / `reserve`（含 `--cancel`）/ `submit --card (--bundle|--patch) --message [--base]` /…
- 配置仅读环境变量 `HIVE_AGENT_URL` / `HIVE_AGENT_TOKEN`（`HIVE_AGENT_ID` 可覆盖，均支持命令行 `--url/--agent`）；脚本不含任何硬编码密钥，打印与报错对 token、Bearer 头做脱敏。
- 判据：`pytest tests/test_T1626_agent_demo_client.py`；实测 `6 passed in 1.02s`。

### T-1627

`业务视图审核面板：dashboard.html 外部提交待审列表与状态（只读）`（hiveteam）— 状态：done。

- 交付要点：在 `web/dashboard.html` 业务视图 `#businessApp` 内新增只读「外网提交」区块 `#bizExtSubmissionsWrap`：显示 `submission_id / card / agent / status / 大小 / 时间`，无外链、无外部库、无表单/写操…
- 新增管理员令牌输入框 `#bizExtAdminToken`（password、autocomplete=off、仅本页内存不落盘），回车/变更时调用 `GET /api/agent/admin/submissions`（Authorization Bearer + cache:no-store）…
- 判据：`pytest tests/test_T1627_agent_review_ui.py tests/test_T1383_business_ui.py`；实测 `14 passed in 0.67s`。

### T-1628

`部署与发布核验 v0.7：agent_gateway 闭包 + post_release_verify 外部接口检查`（hiveteam）— 状态：done。

- 交付要点：`deploy/incremental.sh`：`FILES` 与 `targets_for()` 补齐 `scripts/agent_gateway.py`（dashboard_api `/api/agent/*` lazy import 依赖）、`scripts/agent_gateway_cl…
- `scripts/post_release_verify.py`：新增 `check_agent_gateway(base)` 并接入 `evaluate()` 的 `agent_gateway` 检查——无令牌 `GET /api/agent/tasks` 必须 401 且 JSON 错误 sch…
- 判据：`pytest tests/test_T1628_deploy_v07.py tests/test_T1511_deploy_v05.py`；实测 `15 passed in 146.16s (0:02:26)`。

### T-1629

`外网 Agent 接入文档：docs/外网Agent接入-v0.1.md + for-agents.md 联动`（hiveteam）— 状态：done。

- 交付要点：新增 `docs/外网Agent接入-v0.1.md`：架构图（外网 Agent ↔ hiveteam 网关 ↔ 内部 admin / `hive external trial`，明确无 hive/gitea 直连）、令牌申请与 sha256 哈希配置（tokens 行格式、全部 scope、tok…
- 文档中的令牌/摘要/链接均为占位符，不含任何 64 位十六进制摘要、真实 token 或密钥前缀；`agent_gateway_cli.py token-hash` 用法与已有 CLI 参数一致。
- 判据：`pytest tests/test_T1629_agent_docs.py`；实测 `7 passed in 0.37s`。

### T-1630

`外网网关安全加固：路径穿越/zip bomb/大小/令牌/限流负例测试`（hiveteam）— 状态：done。

- 交付要点：加固 `scripts/agent_gateway.py`：`redact_text` 新增 Unix/Windows/UNC/`file://` 绝对路径脱敏（保留 `/api/...` 路由）；扩展 `api_key`/`access_key`/`credential` 的键/值脱敏与制品文本敏…
- 复核既有安全基线有效：zip 路径穿越（`..`/绝对路径/盘符/UNC）/符号链接/加密 zip/解压前总大小与条目数限制、sha256 严格长度字符校验、提前 Content-Length 413 与 JSON base64 解码后 413、同 agent+card+sha+base 重放幂等…
- 判据：`pytest tests/test_T1630_agent_gateway_security.py`；实测 `9 passed in 1.03s`。

### T-1631

`Artifact 指针登记：scripts/artifact_relay.py add/list/show/verify（artifacts/*.json）`（hive）— 状态：done。

- 交付要点：新增 `scripts/artifact_relay.py`：`add/list/show/verify` 四个子命令，写 `artifacts/<id>.json`（schema `hive.artifact/v1`，含 id/task/kind/name/sha256/size/backend/…
- id 稳定可读：`<task>-<kind>-<slug(name)>`（如 `t-1631-dataset-mnist-train`），非 ASCII 名称退回 `art-<hash8>`，不含空格/路径分隔符。
- 判据：`pytest tests/test_T1631_artifact_registry.py`；实测 `8 passed in 51.42s`。

### T-1632

`本地分片中转：artifact stage/fetch --backend local（断点续传与 sha256 校验）`（hive）— 状态：done。

- 交付要点：扩展 `scripts/artifact_relay.py`：新增 `stage <id|file> --dest DIR [--chunk-size N] [--resume] [--json]` 与 `fetch <id> --dest DIR --backend local [--json]`…
- stage 流式分块写入 `DIR/.staging/<id>.part` + `<id>.meta.json`（schema `hive.artifact.staging/v1`，逐块落盘 bytes_written），完成后按分块重算 sha256/size 校验，通过才 `os.replace…
- 判据：`pytest tests/test_T1632_artifact_local_staging.py`；实测 `8 passed in 9.90s`。

### T-1633

`OpenI 后端适配：scripts/openi_backend.py（数据集/模型上传下载 MCP/API 适配）`（hive）— 状态：done。

- 交付要点：新增 `scripts/openi_backend.py`：统一接口 `upload_dataset/download_dataset/upload_model/download_model/probe`，remote_ref 形态 `openi://<dataset|model>/<target>…
- 凭据与配置全来自环境变量：`OPENI_TOKEN`（只在内存，绝不落盘/打印/进错误，错误统一 `redact_secret` 打码为 `*`）、`OPENI_API_BASE`、`OPENI_DATASET_REPO/CLUSTER/NAME`、`OPENI_MODEL_REPO/NAME`、`…
- 判据：`pytest tests/test_T1633_openi_backend.py`；实测 `10 passed in 4.34s`。

### T-1634

`Artifact push/pull OpenI：artifact_relay.py push/pull --backend openi 与状态迁移`（hive）— 状态：done。

- 交付要点：扩展 `scripts/artifact_relay.py`：新增 `push <id> --backend openi [--dataset-name|--model-name] [--dry-run] [--force] [--json]` 与 `pull <id> --dest DIR --b…
- push：先校验本地文件存在且 sha256/size 与指针一致；成功后指针 `state: local→uploaded`、`backend=openi`，写 `remote_ref/remote_name/uploaded_at` 原子落盘；已 uploaded 且有 remote_ref 时…
- 判据：`pytest tests/test_T1634_artifact_openi_push_pull.py`；实测 `9 passed in 44.12s`。

### T-1635

`OpenI 传输韧性：分片重试/超时/部分文件清理（openi_backend.py）`（hive）— 状态：done。

- 交付要点：扩展 `scripts/openi_backend.py`：新增 `--chunk-size/--max-retries/--timeout/--backoff`（也可从构造参数传入），网络异常/HTTP 5xx/429 指数退避重试（base × 2^(n-1)），sleep 可注入。
- 上传：分片 PUT 经 `_request_retry` 重试；断点文件 `<local_path>.part.json`（schema `hive.openi.upload_checkpoint/v1`，含 upload_id/completed_chunks/last_error），重跑自动跳过…
- 判据：`pytest tests/test_T1635_openi_resume_retry.py`；实测 `8 passed in 2.09s`。

### T-1636

`Artifact 清理与缓存 GC：artifact_relay.py prune/gc（过期与 staging 清理）`（hive）— 状态：done。

- 交付要点：扩展 `scripts/artifact_relay.py`：新增 `prune [--expired] [--keep-days N] [--dry-run|--apply] [--json]` 与 `gc --dir DIR [--max-age-days N] [--dry-run|--app…
- prune：默认 dry-run 只列候选不改文件；`--apply` 把命中指针 `state` 置 `expired` 并写 `expired_at/expire_reason`，保留记录、不删远端引用与本地文件；缺省按 `expires_at` 过期规则，`--keep-days N` 选 `…
- 判据：`pytest tests/test_T1636_artifact_prune_gc.py`；实测 `5 passed in 8.00s`。

### T-1637

`SCNet→OpenI 一键中转：artifact_relay.py relay <file> --to openi 编排与交接 JSON`（hive）— 状态：done。

- 交付要点：扩展 `scripts/artifact_relay.py`：`cmd_add` 拆出可复用的 `_do_add()`；新增 `relay <file> --task T-xxxx --kind dataset|model --name <名> --to openi [--staging DIR]…
- 编排链路：`add`（登记指针，同 id 同内容幂等）→ `stage`（分片复制到 `<staging>`，缺省 `<root>/.hive/staging`，可选 `--resume`）→ `push`（openi_backend 上传并迁移指针 `state=uploaded/backend=…
- 判据：`pytest tests/test_T1637_artifact_relay_orchestrator.py`；实测 `6 passed in 3.64s`。

### T-1638

`FDE 集成：fde bundle/backup 包含 artifact 指针，fde_migrate --check 校验 pointer schema`（hive）— 状态：done。

- 交付要点：`hive_fde.py` 新增 artifact 指针集成：`artifact_pointer_errors()`（校验 `hive.artifact/v1` 关键字段与 sha256 形状）、`collect_artifact_pointers()`（只收 artifacts/*.json 合法…
- `backup_governance` 打包治理目录时一并打包合法指针 JSON（manifest 记 `artifact_pointers`，结果带 `artifacts`/`excluded_pointers`），二进制/坏指针不入包；`_safe_backup_rel` 放行 `artifac…
- 判据：`pytest tests/test_T1638_artifact_fde_integration.py`；实测 `9 passed in 4.30s`。

### T-1639

`OpenI 接口调研契约：docs/OpenI-数据集模型接口.md + examples/openi 样例`（hive）— 状态：done。

- 交付要点：新增 `docs/OpenI-数据集模型接口.md`：入口总览表（openi CLI / openi-bridge MCP / openmind_hub / 云脑 SDK / HTTP 分片协议 / artifact_relay）、openi CLI 上传下载命令与参数、openmind_hub 启…
- 新增 `examples/openi/README.md`：全假数据样例——`hive.artifact/v1` 数据集指针与模型指针、`hive.artifact.handoff/v1` 交接 JSON、`openi_backend.py --dry-run` 计划片段（Authorization…
- 判据：`pytest tests/test_T1639_openi_docs.py`；实测 `5 passed in 1.07s`。

### T-1640

`大文件中转手册：docs/大文件中转与OpenI.md（SCNet→OpenI 剧本与阈值口径）`（hive）— 状态：done。

- 交付要点：新增 `docs/大文件中转与OpenI.md`：何时不进 git（>1 MiB / 任何二进制 / 数据集 / 模型权重 / 交付包走指针；密钥永不登记）、artifact 指针生命周期（add/stage/fetch/push/pull/verify/relay/prune/gc 速查表 + 退…
- 静态测试 `tests/test_T1640_transfer_docs.py` 断言关键章节、阈值口径、全部子命令与实现一致、剧本命令齐备、安全口径与无真实密钥形态串。
- 判据：`pytest tests/test_T1640_transfer_docs.py`；实测 `6 passed in 0.85s`。

### T-1641

`中转演练脚本：scripts/artifact_relay_demo.py 合成数据端到端演示 + 跨平台大文件测试`（hive）— 状态：done。

- 交付要点：新增 `scripts/artifact_relay_demo.py [--tmp DIR] [--size MB] [--chunk-size N] [--json]`：合成数据（缺省 1 MiB，randbytes 固定种子）+ 本地 fake OpenI 后端（`HIVE_OPENI_BACK…
- 清理：先对 staging 跑 `gc --dir staging --max-age-days 0 --apply` 记录清理结果；未显式给 `--tmp` 时自动临时目录结束后整体删除（`temp_removed=true`），显式 `--tmp` 保留现场（输入/下载/指针/末次校验）。
- 判据：`pytest tests/test_T1641_artifact_relay_demo.py`；实测 `5 passed in 15.62s`。

### T-1642

`OpenI 下载缓存：openi_backend.py 本地缓存命中复用与校验失效`（hive）— 状态：done。

- 交付要点：扩展 `scripts/openi_backend.py`：缓存目录 `HIVE_OPENI_CACHE`（缺省 `~/.hive/openi_cache`，自动创建；`off/none/0/false/disabled` 或 pytest 下未显式指定时自动禁用，避免测试共享 home 缓存脏命中…
- 键=`sha256(backend+remote_ref+sha256)[:32]`，布局 `<cache>/<key>.bin` + `<key>.meta.json`（schema `hive.openi.cache/v1`，记 backend/remote_ref/sha256/size/cr…
- 判据：`pytest tests/test_T1642_openi_cache.py`；实测 `6 passed in 2.30s`。

### T-1643

`Hive external 提交安全：zip 路径穿越/zip bomb/恶意 bundle/错误 base 隔离`（hive）— 状态：done。

- 交付要点：`scripts/external_relay.py`：zip 阈值改为环境变量可配（`HIVE_EXTERNAL_MAX_ENTRIES` 缺省 2000、`HIVE_EXTERNAL_MAX_UNCOMPRESSED` 缺省 20MB），条目数/单文件/总解压大小全检，且有界流式解压校验 CRC…
- zip 条目拒绝绝对路径/`..`/符号链接/设备与特殊文件/重复路径（含大小写不敏感重复），失败不落任何 inbox 文件。
- 判据：`pytest tests/test_T1643_external_relay_security.py`；实测 `17 passed in 19.50s`。

### T-1644

`工作区密钥扫描：scripts/secret_scan.py（防 token/私钥进 git、seed 与提交包）`（hive）— 状态：done。

- 交付要点：新增 `scripts/secret_scan.py`：CLI `--path DIR|FILE` / `--json` / `--strict`，输出 schema `hive.secret.scan/v1`（ok/checked/errors/warnings/issues/skipped_de…
- 识别 GitHub token/pat、OpenAI `sk-`、OpenI/SCNet token 赋值、PEM 私钥、AWS/Slack token（error）；明显密码/secret/api_key 赋值（warning，`--strict` 才失败）；密钥文件名 `.env`/`*.key…
- 判据：`pytest tests/test_T1644_secret_scan.py`；实测 `6 passed in 2.53s`。

### T-1645

`外网网关配额与状态：GET /api/agent/status + admin quota 查看`（hiveteam）— 状态：done。

- 交付要点：`scripts/agent_gateway.py`：新增 `STATUS_SCHEMA=hiveteam.agent.status/v1`、`ADMIN_STATUS_SCHEMA=hiveteam.agent.admin.status/v1`；`rate_limit` 记录每 agent 限流命…
- `scripts/dashboard_api.py`：新增 `GET /api/agent/status`（有效 token 即可查自己，含本次请求消耗的窗口额度；审计 `agent.status.get`）与 `GET /api/agent/admin/status`（需 admin scope…
- 判据：`pytest tests/test_T1645_agent_status_api.py`；实测 `4 passed in 0.47s`。

### T-1646

`Artifact 指针审计：artifact_relay.py audit/check（sha/过期/缺失/远端状态汇总）`（hive）— 状态：done。

- 交付要点：扩展 `scripts/artifact_relay.py`：新增 `audit [--strict] [--json]` 子命令与 `audit_artifacts()`，只读扫描 `artifacts/*.json`，输出 schema `hive.artifact.audit/v1`：`{ok…
- summary 统计：total、by_state(local/uploaded/expired)、expired+expired_ids、local_missing、sha_mismatch(含 size_mismatch)、missing_remote_ref、invalid、errors、wa…
- 判据：`pytest tests/test_T1646_artifact_audit.py`；实测 `5 passed in 3.93s`。

### T-1647

`Hive 操作文档 v0.7：操作手册 §18 + 使用指南 §13（干净安装/外网接入/大文件中转）`（hive）— 状态：done。

- 交付要点：`docs/操作手册.md` 新增 §18（位于 FAQ 前）：18.1 干净分发与安装（init --fresh/make_seed/publish_seed_branch/workspace/clone-fresh/upgrade_from_seed/seed_audit/install-hiv…
- `docs/使用指南.md` 新增 §13：首次干净安装三条路径、外部 Agent 接入与 external 命令速查、OpenI 大文件流转速查，并链接 [新用户安装]/[大文件中转与OpenI]/[OpenI-数据集模型接口] 与 hiveteam 外网 Agent 接入文档。
- 判据：`pytest tests/test_T1647_docs_v07.py`；实测 `3 passed in 0.35s`。

### T-1648

`Hiveteam 安全文档更新：外网 Gateway 威胁模型与凭据/上传安全边界`（hiveteam）— 状态：done。

- 交付要点：`docs/安全模型.md` 新增 §9：9.1 信任边界（不直连 hive/gitea、无 main 写权限、pending_review、人工审核+hive external pull/trial 隔离试跑）、9.2 令牌与最小 scope（只存 sha256、恒定时间比对、scope 列表、6…
- `docs/安全说明.md` 新增 §8 对外红线（信任边界/权限限流上传限制/脱敏与密钥/滥用处置与审核）。
- 判据：`pytest tests/test_T1648_security_docs.py`；实测 `3 passed in 0.13s`。

### T-1649

`多远端 main 对齐：hive remotes status/sync（检测并快进推送所有已配置远端）`（hive）— 状态：done。

- 交付要点：新增 `hive_remotes.py`：读取 git remote 列表，`ls-remote` 获取各远端 main，必要时 fetch 对象，用 `rev-list --left-right --count` + `merge-base --is-ancestor` 比较本地 main 与各远…
- `hive.py` 新增 `remotes status [--repo NAME|--dir PATH] [--json]` 与 `remotes sync [...][--apply][--json]`；`--repo` 支持 hive/hiveteam/lightmem/lightharnes…
- 判据：`pytest tests/test_T1649_remote_sync.py`；实测 `3 passed in 23.33s`。

### T-1650

`fde-v06 治理数据补齐：合同/租户/外部凭证`（hive）— 状态：done。

- 交付要点：用既有 CLI 新建 `contracts/fde-v06.json`（fde.contract/v1，内部试点合同，status=active）。
- `hive tenant assign default fde-v06`：`tenants/default.json` 追加 fde-v06 归属（history 记录 assign）。
- 判据：`pytest tests/test_T1650_pilot_governance_v06.py`；`python scripts/fde_check.py --dir . --strict`；实测 `6 passed in 1.01s / 结果：全部通过（0 error，0 warn，strict）`。

### T-1651

`fde-v02 治理数据补齐：合同/租户/外部凭证（诚实保留 cosigner 缺项）`（hive）— 状态：done。

- 交付要点：用既有 CLI 新建 `contracts/fde-v02.json`（fde.contract/v1，内部试点合同，status=active）。
- `tenants/default.json` 已含 fde-v02 归属（`hive tenant assign default fde-v02` 输出已存在跳过，未重复写 history）。
- 判据：`pytest tests/test_T1651_pilot_governance_v02.py`；`python scripts/fde_check.py --dir . --strict`；实测 `6 passed in 1.43s / 结果：全部通过（0 error，0 warn，strict）`。

### T-1652

`hive 侧 FDE v0.7 收尾核验：全量新判据 + fde_check strict/require-demo + 端到端反证`（hive）— 状态：done。

- 卡面 31 个 v0.7 判据文件全量复跑：**202 passed, 1 skipped in 226.79s**（skip 为既有环境条件跳过）；`fde_check --strict` 与 `--require-demo --strict` 均 0 error 0 warn（1096 卡 / FDE 235 卡）。
- 首轮发现真实回归：`test_T1615_seed_ci.py::test_workflow_commands_pass_on_repo` 失败（seed_audit 对 T-1631/T-1644 测试假 PEM 字面量报 `secret_content:private_key_block`）；按流程建 T-1705 最小修复卡（测试夹具改运行期拼接）并合入 main 后重跑全绿。
- 真实协调仓：`make_seed --format dir --verify` ok=true、total_files=496；`seed_audit --strict` checked=497 errors=0 ok=true；`workspace status` clean=true total_live=0（seed）；`remotes status --json` ok=true（origin aligned，gitcode/github ahead 17）；`fde checklist fde-v05`/`fde-v06` 均「全部通过」8 项 PASS。
- 临时目录反证：假 token seed_audit exit 1（`secret_content:github_token`，不打印明文）；external_relay 拒绝 `../evil.patch` 与 `/etc/passwd`；artifact 篡改 sha verify exit 1、过期指针 `audit --strict` exit 1（`expired`）；OpenI fake 后端 push/pull exit 0，flaky/timeout 重试用例 2 passed。
- 判据：`python -m pytest -q <31 个 v0.7 测试文件>`；`python scripts/fde_check.py --dir . --strict`；`--require-demo --strict`。

### T-1653

`hiveteam 侧外网 Agent 网关收尾核验：全量判据 + 端到端走查 + 反证`（hiveteam）— 状态：done。

- 卡面 19 个 verify 文件全量复跑：**164 passed in 153.18s**（含 T-1645/T-1648/T-1383/T-1508/T-1511/T-1628 等）。
- 临时目录起本地 `dashboard_api.make_server`（真实网关逻辑，tokens/runtime/audit 全在临时目录）端到端 26 项全 PASS：无 token 401；普通 token 查 admin 403（`insufficient_scope`）；任务列表安全投影（无 owner/agent/lease/internal_path）；预约 201 + 冲突 409；提交 201 + 坏 sha 400 `sha_mismatch` + 超限 413 `body_too_large` + 路径穿越 400 `path_traversal` + zip bomb 400 `zip_bomb`；admin accept 200 / 重复审 409 `not_pending` / reject 200；artifact 登记 201 + 隔离（agent-a 1 条、agent-b 0 条）+ `content_base64` 400 拒绝；agent status schema/quota=50 且无 token 明文/sha256 哈希；CLI `token-hash` exit 0 无明文；demo client tasks/reserve/submit/status 全流程 exit 0；`post_release_verify.py --selftest` exit 0「selftest 全过」。
- 判据：`python -m pytest -q <19 个 verify 文件>`；端到端走查脚本 `ALL PASS (26 checks)`。

### T-1654

`lightmem 业务记忆回归核验：v0.6 判据全量复跑（无 v0.7 代码改动）`（lightmem）— 状态：done。

- 卡面 13 个 v0.6 判据文件全量复跑：**91 passed in 7.71s**。
- 临时目录抽查：report md 62 行 / html 单文件无外链；diff v05→v06 md 30 行、同文件「无变化」exit 0；history save+sign 后 `history verify --key-file` ok=true、篡改快照 exit 1（sha256 不一致）；bundle 打包 exit 0、`bundle verify` ok=true checked=3、追加未登记文件 exit 1；`query MOU --any --min-score 1 --limit 2` total=1 limit=2 exit 0、`--limit -1` exit 2；`rules lint` 合法 ok=true、坏 regex exit 1；`scan` 干净 exit 0、含假手机号/邮箱命中 2 条 exit 1 且 snippet 掩码输出（原文出现 0 次）。
- 判据：`python -m pytest -q tests/test_T1572_fde_memory_report.py … tests/test_T1517_fde_memory_query_adv.py`（13 文件）。

### T-1655

`lightharness Demo 回归核验：v0.6 判据全量复跑 + demo v2 strict`（lightharness）— 状态：done。

- 卡面 10 个 v0.6 判据文件全量复跑：**76 passed in 26.42s**；`demo_manifest.py --strict --json examples/fde_demo/demo.json` → `{"ok": true, "schema_version": 2, "errors": []}` exit 0。
- 临时目录反证：fail-fast 3 个 demo 第 2 个失败 → exit 1、stopped_early=true、total=2；shard `--filter ok --shard 1/2` exit 0、`--shard 3/2` exit 2；`demo_lint --root examples --strict` exit 0 ok=true；migrate-v1 后 schema_version=2、expected_files=['expected.txt','run.py'] 且 strict exit 0；index `--format md --out` 生成 md；`--format md --json` 冲突 exit 2；compare before/after new_failures=['a']、坏输入 exit 2。
- 判据：`python -m pytest -q <10 个 v0.6 测试文件>` + `python scripts/demo_manifest.py --strict --json examples/fde_demo/demo.json`。

### T-1656

`FDE v0.7 文档收口 + 验收记录 docs/FDE-v07落地验收.md（hive 仓）`（hive）— 状态：done。

- 更新 `docs/FDE落地.md`（保持 ≤150 行，新增 §14 v0.7 口径/链接）、`docs/任务卡模板.md` 模板 F 增补 v0.7 速查，新增本验收记录并在 `docs/FDE-v06落地验收.md` 末尾追加一行指向 v0.7；未改 discovery/plans 正文与签字记录、未改代码/测试。
- 判据：本卡 verify 实测见 §5。


## 5. 本卡（T-1656）实测输出

```text
python -m pytest -q tests/test_T1376_fde_templates.py tests/test_T1385_fde_examples.py tests/test_T1395_template_v2.py
22 passed in 2.97s
python scripts/fde_check.py --dir .
卡片扫描 1096 张（FDE 卡 235 张）
结果：全部通过（0 error，0 warn，strict）
python scripts/fde_check.py --dir . --require-demo --strict
卡片扫描 1096 张（FDE 卡 235 张）
结果：全部通过（0 error，0 warn，strict）
```

- 四仓 verify 摘要引用：T-1652（hive 202 passed, 1 skipped）、T-1653（hiveteam 164 passed + 端到端 26 项全 PASS）、T-1654（lightmem 91 passed）、T-1655（lightharness 76 passed + demo strict），详见 §3 与各卡 `.hive/summary.md`。
- 治理数据终态：`hive fde checklist fde-v05` 与 `fde-v06` 均「全部通过」8 项 PASS；fde-v06/fde-v02 的合同/租户/local-hmac 外部凭证在 T-1650/T-1651 补齐（fde-v02 诚实保留 cosigner 缺项）。
- 文档口径：`docs/FDE落地.md` 保持 150 行（新增 §14 v0.7）；`docs/任务卡模板.md` 模板 F 增补 v0.7 速查；`docs/FDE-v06落地验收.md` 末尾追加一行指向本记录；未改 discovery/plans 正文与签字记录、未改代码/测试。

## 6. 未做项与下一步

- **未做（按计划边界）**：不接真实第三方 CA/电子签名（继续 local-hmac 本地验签）、不接真实 OpenI 线上凭据与线上存储（仅 fake/本地 mock 与文档契约）、不发真实外网通知、外网 Agent 不直连 hive/gitea、不做真实客户计费/结算；不改光明编译器行尾治本方案。
- **治理诚实缺口**：fde-v02 老签字事件无会签人，T-1651 如实保留未虚构；如需 `fde_check --profile release` 全绿，另开卡补会签人（`missing_cosigner`）。
- **计划外补充**：T-1705（seed_audit 假阳性最小修复：两处测试夹具 PEM 字面量改运行期拼接）由 T-1652 核对发现触发，未计入 R237 的 51 张计划卡。
- **环境事实**：T-1652 全量判据 1 skipped 为测试自身环境条件跳过；T-1652 时 `remotes status` 显示 gitcode/github 落后 17 个提交（可安全快进），发布对齐时执行 `hive remotes sync --apply` 将三远端 main 推齐。
- **下一步**：按 `docs/操作手册.md` §18 与 `docs/使用指南.md` §13 执行 v0.7 干净分发/外网接入/大文件中转命令；真实 OpenI 凭据联调、真实部署机发布核验另开卡按试点推进。

> 后继版本：FDE v0.8 收官发布与验收记录见 `docs/FDE-v08收官验收.md`，版本矩阵与发布核对单见 `docs/版本矩阵与发布说明-v0.8.md`、`docs/收官发布核对单.md`。
