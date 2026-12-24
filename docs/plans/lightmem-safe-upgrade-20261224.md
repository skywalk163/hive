# lightmem 安全升级与蓝绿热替换实施计划（2026-12-24）

> 目标仓：`skywalk163/lightmem` · 协调仓：`skywalk163/hive` · 系列：`lightmem-safe-upgrade`
> 设计基线：lightmem `origin/main` = `6a2229944b8ac7e571cf2fa5a1de39429c645834`（2026-12-24）。
> 用户决定：**先做第一层（一键安全重启升级），再做第二层（零停机蓝绿热替换）**。当前只有计划与任务卡；实现、真机验收、上线均未完成。

## 0. 一页结论与顺序

把“备份 → 构建 → 安装 → 调参数 → 重启 → 验证 → 回滚”收口成一个运维命令，默认只做无数据变更的安全升级。**安全重启不等于清空记忆**：Family 记忆在 PostgreSQL `lims_dsh`，Solo 在 SQLite 文件；只要前后连同一持久库，进程退出再启动不会丢库。真正要防的是错库、坏配置、半替换、误迁移与误恢复。

| 层 | 交付 | 对用户的承诺 | 明确不承诺 |
|---|---|---|---|
| **第一层：一键安全重启升级** | 一个可预演、可审计、可自动回滚的升级命令，覆盖 0.88 的 FreeBSD rc.d；Linux systemd 也复用同一状态机，按真机范围验收 | 一条命令完成构建/安装/重启/验证；升级前有经校验的备份；失败回旧程序/旧配置并重启；记忆经哨兵校验仍在；默认**不改数据 schema、不自动启用新能力** | 不是零停机；不替部署方决定生产发布窗口；不会把破坏性恢复当自动回滚；不是跨档迁移器 |
| **第二层：蓝绿热替换** | 可选本地稳定入口 + 内核双槽；新实例先通过就绪/鉴权/数据检查，再切流；旧实例排空在途请求后退出；失败切回 | 对 **PostgreSQL Family**，入口接管后，**只换内核二进制或应用层配置**可在持续请求下完成，入口不断开，连接与 MCP 不必重启；读旧数据仍可回退 | 首次部署/启用网关仍要一次受控重启；网关自身或 MCP 二进制升级仍有一次重启；不承诺 Solo SQLite 严格零中断，不重写存储、不把热替换当集群高可用 |

**硬门槛：** T-1261～T-1267 是第一层；第二层首卡以第一层的 FreeBSD 真机验收 `T-1267` 为前置。第一层未通过真机验收前，第二层保持 `ready` 仅表示已写卡、**不可开工**。第二层切换依赖可回退的持久化兼容边界；没有证据就不宣称达标。

## 1. 现状依据（只读核对，不是本轮实测）

- `kernel/cmd/lightmem-kernel/main.go`：flags/profile/env 与后台任务在启动时装配；仅监听 SIGTERM/SIGINT，`http.Server.Shutdown` → 取消后台 → 有界排空 → 关后端；没有 SIGHUP reload 或进程内热更新。`/healthz`、`/livez`、`/readyz` 已有；`version` 只在构建注入了 BuildVersion 时输出。
- `kernel/cmd/lightmem-mcp/main.go` 与 `kernel/mcp_transport.go`：MCP 经 `-rest-base` 调内核；有 `/healthz`（自身存活）与 `/readyz`（探上游），`/mcp` 是工具入口。MCP 与 kernel 可分别重启，但不能假定换二进制会自动生效。
- `integrations/lims-088-rc.d/install_lims_rc_d.sh` / `install_lims_mcp_rc_d.sh`：已支持重复执行和停止后重启，但会覆盖二进制/profile/部分 rc.conf，不创建可校验备份、无自动回滚、不验证版本/鉴权/哨兵；MCP 未传 `--require-auth` 时会把开关写回 `NO`。不能直接当零风险的一键升级。
- `integrations/lims-088-rc.d/lightmem` / `lightmem_mcp`：FreeBSD 用 `daemon -R/-C/-H` 监督。`-H` 是重开日志，不是应用 reload。停止应先 TERM supervisor 而非直接杀子进程；rc.conf 可覆盖 profile、端口、PG 参数、token 路径、日志与 pidfile；`lightmem_env` 变量存在但当前 start 调用没有把它作为通用注入通道。需要新增显式且向后兼容的环境/参数传递方式，不能猜或重置用户设置。
- `kernel/profile.go`、`kernel/backend_sqlite.go`、`kernel/backend_pg.go`：PG 可由 `LIMS_PG_*` 覆盖 profile；SQLite 无文件路径会落 `:memory:`（不跨进程持久化）。Family profile 的 `archive.backend: minio`，而 `kernel/refstore.go` 的 `NewLocalRefStore` 只实现 local，不能把 profile 里的 MinIO 声明当成已有可用的 MinIO 备份实现。
- 现有 `scripts/zfs_backup.sh` 是 ZFS 快照/发送/人工回滚，`manuals/linux-setup.md` §14.1 仍是手换二进制；`.github/workflows/release.yml` 的预编译矩阵不含 FreeBSD，生成的安装脚本也不安装 rc.d 服务。因此第一层必须在目标机用已锁定的源码/Go 工具链可靠构建，不能依赖不存在的 FreeBSD Release 包。
- 既有 T-1233～T-1241 交付的是上下文/资产/预算能力，不是升级或零停机。上一轮新能力的 PG/Qdrant 真机边界仍未验证，不能把 Solo 验收当作 0.88 全量通过。

## 2. 第一层：一键安全重启升级

### 2.1 用户体验与命令面（目标契约）

统一入口名 `lightmem-upgrade`，Go 实现为 `kernel/cmd/lightmem-upgrade`（复用现有 module 与依赖，不引入第三方包）；`--help` 给出用法。建议在仓库以 `go run ./cmd/lightmem-upgrade ...` 或构建独立二进制调用；**预演无需 root 且不写生产**，真正 `--apply`/`--rollback` 必须由管理员明确执行、校验 root 与目标（不接受用测试开关绕过生产权限检查）。

```text
lightmem-upgrade plan --source <git工作树> [--root <root>]  # 只读预演：识别目标、列出动作与所需备份
lightmem-upgrade apply --source <git工作树> [--ref <已解析commit>] [--root <root>]
                      [--profile <目标profile>] [--enable task-canvas,loadout-budget]
                      [--backup-dir <root/var/backups/lightmem>]
lightmem-upgrade rollback <操作ID> [--root <root>]
```

- `plan` 不写生产配置、不重启；`apply` 先完成全部前置检查并记录可审计备份，任一前置不满足时在改二进制前退出。默认安全策略：只升级**已安装且已运行**的 kernel；仅在 MCP 已安装、当前运行且需要二进制更新时纳入 MCP，否则如实跳过。不默认安装新服务或重置 MCP 鉴权。测试通过内部依赖注入/临时 root 运行，不另设能对生产绕过检查的公开 `--test-only` 后门。
- `--enable` 只允许白名单能力名（`task-canvas`、`loadout-budget`），映射到实际启动参数/环境；默认空即保持现有 profile/flags。未知项、无法识别的 rc.conf/profile 布局、root/端口/数据身份不一致必须拒绝，不静默猜测。预演会列出将变与不变项。
- 参数/环境文件只做最小结构修改，不覆盖整个文件；保留原权限/属主与注释。新能力值写到明确的专用 env 或受支持的 rc.conf 项，由 rc.d 显式传递；不使用任意字符串拼接。PG 口令/token 不写日志、不出现在命令行、不写进升级报告。
- 每次 apply 生成本地不可变操作目录 `root/var/upgrade/<operation_id>/`：manifest（旧/新版本、二进制 sha256、旧配置哈希、服务/端口/profile/数据身份、能力差异、执行/验证结果）、备份、日志与回滚所需元数据；同机并发锁防两个升级同时执行。失败/回滚保留证据，不覆盖上一个成功操作。

### 2.2 构建与安装

- 读取真实运行配置（优先 rc.conf 的覆盖与启动 env 语义；受控测试 fixture 复刻实际启动链）解析 binary/profile/listen/backend/db/archive/token 来源。PG 身份取 env 覆盖后的 host/port/db/user；不能仅凭仓库样例 profile。
- 用服务用户可用、锁定的 Go 1.25 工具链与 module cache 在暂存目录构建；不要 sudo 后丢失用户 GOPATH。若 `--source` 是 git 工作树，`--ref` 只解析明确提交并在**隔离 checkout/归档**构建，不 reset/clean/checkout 用户的脏工作树；拒绝含糊 ref 或改变已选 commit。离线依赖缺失要明确失败并给可操作提示，不回退到未知源码。构建注入 `kernel.BuildVersion`，新二进制放同一文件系统暂存并检查可执行、sha256 与目标 arch。
- 仅替换发生变化的文件；旧二进制先复制到操作目录并校验。先 fsync/rename 到位并保留 `.prev` 或版本化副本，再重启相应服务。配置/rc.d 变更按 rc.d 的服务管理语义原子写入并保留可回退快照；回退时恢复字节与原权限，不改无关用户文件。升级前后都记录二进制、配置、能力差异与运行版本证据。
- 发布物签名/FreeBSD release 打包不是第一层前置；本层可从源码可靠重建。若以后接入预编译发布，须额外有校验与同口径真机验收，不能降低本计划门槛。

### 2.3 备份与恢复边界

- 备份操作目录归属 root、权限 0700，禁止服务用户或记忆 API 改写；备份里的 token/口令副本不落日志、不输出到报告。保留足够空间检查，磁盘不足在变更前失败。记录 SHA256/大小与每份备份用途。旧程序和旧配置是快照副本，不靠运行中的文件 inode 或单一 `.bak` 覆盖。
- **PostgreSQL Family**：用 `pg_dump` 对真实 `LIMS_PG_*` 目标做一致逻辑备份（格式与恢复命令由实现确定并写文档；避免只靠文件拷贝不一致快照）。口令走临时受保护的权限文件/环境，不走 argv/日志。恢复演练仅在隔离 scratch DB/目录执行，并核对哨兵与关键表/行数，不触碰生产库；若实际运行是 MinIO/非本地归档，明确要求具备相应备份能力或阻塞，不能当 local 目录 tar 掉。
- **Solo SQLite**：在停写/安全快照边界对真实文件做一致性备份（使用 SQLite 在线备份/VACUUM INTO 或确保 WAL 已纳入的停写副本，不能只 cp 主 DB 忽略 WAL），含配置与明确可解析的本地归档路径；`:memory:` 拒绝保证持久化。恢复演练在临时目录/库，默认不改生产数据。
- **默认自动回滚只回退程序、配置与启动参数**并重启；**默认不恢复/覆盖数据库或归档数据**。升级前必须过同库哨兵、已有记忆只读验证与鉴权检查；任何失败不得把旧备份自动导入正在接收写入的库。若某次发布真要做不可逆 schema 迁移，必须显式数据备份/隔离演练/单独维护窗口与恢复批准；本系列第一层默认不允许破坏性 schema 迁移。
- `rollback <操作ID>` 是显式运维动作：核对操作 manifest/校验和/当前安装状态，按记录恢复旧程序与配置、重启并验证；不因回滚而改写数据库。备份保留策略/空间清理必须只清本工具产生的已完成操作，默认不删仍可回滚的副本。

### 2.4 重启、验证与失败回滚

- kernel 重启走现有 `service lightmem stop/start` 或经真实 rc.d 同语义的受控调用，先停监督者避免被 `-R` 拉起抢端口；确认旧 pid/端口退出再启动。MCP 只在需要且原本在跑时重启，保持 rest-base 指向 kernel；不能把 MCP 自身 `/healthz` 200 当作上游已可用。
- 版本证据：升级前后读取构建注入的 `/healthz.version`（或经明确同源兼容只读接口），不能仅凭时间戳或“进程活着”判新版本。健康、就绪、鉴权缺一不可：`/livez`、`/readyz`、`/healthz`；对受保护接口的未授权请求应被拒、授权请求正常；MCP `/readyz` 与工具列表（若纳入）检查。使用临时生成的哨兵/只读查询验证旧记忆，不打印真实记忆正文/凭据；检查升级前/后记录与新增哨兵能在同库读回，不把测试垃圾留在生产。
- 若启动失败、版本不匹配、就绪/鉴权失败或哨兵验证失败，自动停止新实例、恢复已保存的旧二进制/配置并重启旧版本；回滚也验证旧版本/健康/哨兵，记录回滚成败并返回非零。不得因一个失败验证把服务留在半安装态；不得用 `|| true` 吞错误。MCP 是否被回滚要与其是否发生替换一致。
- 退出码/结构化报告给清阶段与状态：预演成功、升级并验证成功、仅回滚成功（升级失败）、回滚也失败（需人工），后者保持失败证据并给出人工恢复命令。所有步骤支持幂等/重试：重复运行不叠旧备份覆盖、不把未验证的中间态标成功。实现阶段发现当前 rc.d/MCP 健康或版本接口不足，只做最小、默认兼容的补充（需在相应卡列出路径与测试），不能用伪造版本/只查 200 代替。

### 2.5 第一层文件域与可测性

- 新增 `kernel/cmd/lightmem-upgrade/` 及同包测试（Go 1.25，POSIX）；建议内部可测试的纯 Go 子包 `kernel/cmd/lightmem-upgrade/internal/...` 用于参数/计划/manifest/校验/回滚状态机。可在 `kernel/cmd/lightmem-upgrade/upgrade_unix.go`/`upgrade_test.go` 处理信号/进程；需要依赖注入而非在生产测试里真实杀系统服务。
- 修改现有 FreeBSD 启动脚本、MCP 脚本与 installer 时只做显式、向后兼容的环境/能力传递与必要接线；保持旧默认完全一致。允许更新 `deploy/platform.sh` 以新增函数，不改已冻结的六个接口；systemd 接线可放独立部署测试。
- 测试全部在临时 root、假二进制/假 service/PG scratch 上可重复运行，不读取真实凭据。至少覆盖：只读 plan/dry-run 无副作用、从错误 cwd 运行、非 root/未知布局拒绝、错误/缺依赖构建失败、备份校验和/缺空间、PG 与 SQLite 成功路径、半安装/启动失败/健康失败/鉴权失败/哨兵失败触发回滚、回滚不恢复数据、并发锁、重复 apply、默认不换 profile/不启新能力、--enable 白名单和拒绝非法值、日志脱敏、已有 MCP 鉴权开关不被改回 NO、无变化时不多重启、版本证据。
- 实机验收由 `T-1248` 在 0.88（FreeBSD）完成；先备份和预演，再在批准窗口升级，并以真实运行版本、鉴权、旧记忆、新增哨兵、失败回滚/恢复演练和未变数据身份证据收口。Windows 仅编辑与本地 Python 校验，不把未跑 Go 当 PASS。

## 3. 第二层：PostgreSQL Family 的可选蓝绿热替换

### 3.1 入口、状态和流量

- 在 `kernel/cmd/` 新增独立网关可执行文件（计划名 `lightmem-gateway`，最终名在首卡定稿）；默认不部署、不改现有直接监听。由用户批准的第二层切换流程显式启用/接管公网或既有对外入口，避免与当前 kernel 直接监听冲突。Solo 默认不启用。
- 对外稳定端口（0.88 默认 18443）由轻量本地网关持有；蓝/绿两个内核监听各自仅回环的内部端口，共用同一 PostgreSQL 数据源与既有权限/模型。网关只做必要 HTTP 代理、连接排空、健康/版本/数据检查与切换控制，不复制业务路由、不缓存记忆/权限、不修改召回排序。普通直连/单进程部署语义保持可选、默认不变。
- 流量用短生命周期、可取消的 upstream 连接：禁用自动跟随重定向、限定允许的本机 upstream 地址、转发必要认证/租户头、保留请求方法/流式响应/错误语义；设置合理 header/请求/响应超时，不能把 kill 旧进程当作排空。切换先保证新请求只进新 upstream，旧 upstream 的在途请求继续完成后才 TERM 旧实例；正常 keep-alive 旧连接不得永久拖住排空（有界超时+安全重试边界，非幂等写不自动重放）。
- 热替换控制面仅本机受保护接口/CLI，强鉴权、CSRF/权限边界、固定操作 ID、同机锁；不暴露公网任意切换/下载。切换结果/状态包含当前 active slot、generation、两侧版本/健康、drain 状态、失败原因、回滚点；敏感 token 不入日志。读/写控制接口的鉴权测试包含未授权/跨租户/错误 generation。

### 3.2 单写者与数据兼容（上生产前的硬约束）

- **两个内核不能同时跑会写库的后台任务**：包括 `consolidate`、access-flush、生命周期/维护、drift/flush 等现有循环。候选实例在接管前必须是明确的只读/不启动后台任务模式，或由显式、可验证的维护租约保证全库同一时刻只有一个写者；切换完成前旧实例仍负责后台任务，接管/排空按明确所有权顺序转移，不能两边都跑。不得为热替换删除原有持久化/整合能力。
- 不重写 SQLite 引擎、不新增外部数据库或队列、不自动做 schema 迁移。新版本若需要改变旧数据格式或不可逆迁移，此零停机路径必须拒绝/退回维护窗口；兼容的新/旧内核读同一 PG schema 才能蓝绿回退。已有新能力仅显式启用且必须先做 PG 真机验证；预算/治理/画布不因蓝绿部署自动开启。
- 网关切换用明确 ready 判据：新实例已完成启动、连到同一 PG、版本正确、`/livez` 与 `/readyz` 通过、鉴权/关键路由验证、只读哨兵/原记忆可读，且后台任务所有权符合单写者；仅 `/healthz` 200 不能切流。切换前验证旧 active 仍正常，若旧实例已异常则进入显式故障恢复路径而不是宣称零停机。
- 首次接管：需要在批准窗口部署并启动网关，现有直连内核改到内部端口/由受控切换建立稳定入口。这是一次性中断/维护步骤，由首卡/操作文档量化，不冒称首装零停机。此后仅换内核二进制或应用层配置的 routine 升级才走蓝绿；网关/MCP 本身二进制升级需独立滚动/短暂重启计划，不承诺零中断。

### 3.3 文件域、验证与实施边界

- 独立网关与切换器只在 `kernel/cmd/lightmem-gateway/` 及必要的、明确列出的内核共享代码中实现；若要给现有内核加只读/不启后台或版本查询，必须首卡记录最小改动和兼容测试，不改旧默认。控制/排空/版本机制尽量抽为纯 Go 可测模块；可新增 `tests/test_lightmem_hot_upgrade*.py` 做黑盒验收，不借升级重写既有业务域。
- 本机 Go 测试 + 0.88 真机黑盒必须同时有：并发持续请求（读写混合、流式/慢请求、keep-alive）跨一次真实二进制替换零失败；新旧版本/进程/端口有可观察证据；在途旧请求完成而新请求进新版本；慢/坏/未就绪候选不切流；切换后鉴权/权限、旧记忆、新写记忆、重启/故障恢复；后台任务单写者反证（并发两个候选必须被阻止或明确只读）；回滚到旧程序仍能读旧库；不泄漏 token/记忆正文。
- 指标至少记录切换耗时、请求成功/失败、p95/p99、在途排空、旧实例退出/资源、后台任务冲突；不预设“零失败”结果，先写实测阈值：常规切换期间客户端无 5xx/断流/错误路由，正常在途请求被排空；如遇真实故障恢复需明确标记非 routine 零停机窗口。未达标不得宣称支持生产热更新。

## 4. 任务地图（同一系列 `lightmem-safe-upgrade`）

| 卡 | 层 | 目标 | 前置 | 主要路径 / 验收 |
|---|---|---|---|---|
| T-1261 | 1 | 升级规划、状态机、清单/校验与回滚单元骨架；统一 CLI `plan/apply/rollback` 契约、manifest、锁与脱敏报告 | 无 | `kernel/cmd/lightmem-upgrade/`；`cd kernel && go test ./cmd/lightmem-upgrade/... -count=1` |
| T-1262 | 1 | 真实部署识别与备份/恢复演练适配：rc.d/env/profile 解析、PG `pg_dump` 与 SQLite 一致性备份、隔离恢复验证、归档后端边界 | T-1261 | `kernel/cmd/lightmem-upgrade/`、`tests/test_lightmem_upgrade_backup.py`；同一 Go 包测试 + Python 备份契约 |
| T-1263 | 1 | 安全构建与原子安装/回退：服务用户 Go 构建、锁定提交隔离树、版本注入、fsync/rename、旧二进制/配置/rc.d 恢复 | T-1262 | `kernel/cmd/lightmem-upgrade/`；`go test` 含假根/失败注入 |
| T-1264 | 1 | FreeBSD rc.d 与 MCP 的可选能力/环境接线：显式 `--enable` 白名单、最小配置改写、保留 token/auth 设置；旧默认不变 | T-1263 | `integrations/lims-088-rc.d/lightmem`、`integrations/lims-088-rc.d/lightmem_mcp`、`integrations/lims-088-rc.d/install_lims_rc_d.sh`、`integrations/lims-088-rc.d/install_lims_mcp_rc_d.sh`、`deploy/platform.sh`、`tests/test_lightmem_upgrade_rc.py`；Go 包测试 + POSIX 契约 |
| T-1265 | 1 | 重启编排与故障自动回滚闭环：受控 service stop/start、版本/就绪/鉴权/哨兵、失败切回旧程序配置且不恢复生产库、`plan/rollback` | T-1264 | `kernel/cmd/lightmem-upgrade/`、`tests/test_lightmem_upgrade_recovery.py`；`go test` 和隔离集成测试 |
| T-1266 | 1 | 一键升级用户文档与发布契约：命令、权限、备份保留/恢复、升级窗口、已知限制、0.88 操作手册；release 说明（若改 CI 另列最小路径） | T-1265 | `docs/upgrade.md`、`GETTING_STARTED.md`、`manuals/linux-setup.md`、`integrations/lims-088-rc.d/README.md`、`tests/test_lightmem_upgrade_docs.py`；pytest 文档守卫 |
| T-1267 | 1 | 0.88 FreeBSD 真机安全升级验收：先预演/备份/隔离恢复演练；真实升级到新二进制、验证版本/鉴权/旧记忆/新哨兵；故障注入后自动回滚，记录证据与未测边界 | T-1266 | `tests/test_lightmem_upgrade_family.py`、`docs/plans/lightmem-safe-upgrade-results.md`；真机 pytest 验证（缺环境明确 SKIP 而非伪 PASS） |
| T-1268 | 2 | 蓝绿热替换首卡：稳定本地网关与受保护切换控制面/状态机；双槽内部端口、固定入口、单操作锁、失败回滚接口；先支持只读/显式未接管模式，不改默认部署 | T-1267 | `kernel/cmd/lightmem-gateway/`、`docs/plans/lightmem-bluegreen-20261224.md`；`cd kernel && go test ./cmd/lightmem-gateway/... -count=1` |
| T-1269 | 2 | 单写者与双实例兼容边界：候选只读/不启后台、PG 共享数据兼容/写者所有权交接；新旧版本都能读同库，不改变默认单进程 | T-1268 | `kernel/cmd/lightmem-gateway/`、`kernel/cmd/lightmem-kernel/`（只列必要的显式模式接线）、`docs/plans/lightmem-bluegreen-20261224.md`；`go test` 与单写者反证 |
| T-1270 | 2 | 接管、切流、排空与回滚闭环：把新内核验证通过后切流、旧请求排空、失败不切/切回、后台所有权与网关/MCP 边界；接入第一层命令作为可选热替换路径 | T-1269 | `kernel/cmd/lightmem-gateway/`、`kernel/cmd/lightmem-upgrade/`（只改网关/热替换接线）、`tests/test_lightmem_hot_upgrade.py`；Go + 隔离集成/故障注入 |
| T-1271 | 2 | 0.88 Family PG 蓝绿真机验收与文档：首次接管窗口说明、真实持续请求跨版本替换、单写者/鉴权/旧记忆/回滚、性能与失败证据，发布操作说明和未测边界 | T-1270 | `docs/plans/lightmem-bluegreen-results.md`、`docs/upgrade.md`、`tests/test_lightmem_bluegreen_acceptance.py`；0.88 真机 pytest 与实测报告 |

> T-1261～T-1271 是待实现任务，初始状态 `ready`（有依赖的卡在 Hive 中不可领取）。T-1261～T-1267 全部 done 且 T-1267 真机 GO 后，第二层 T-1268 才可开始；T-1271 真机通过前不声称 0.88 已支持生产热替换。

## 5. 非目标、风险与发布门禁

- 不重写 lightmem 为多活集群，不引入 Redis/RabbitMQ/Kafka、外部负载均衡器、容器编排或第三方 Go 依赖作为默认入场券。网关是第二层可选轻量组件，第一层不需要它。
- 不把重启伪装成热更新，不把热替换等同于数据备份/容灾，不把热替换的 schema 兼容说成全版本可回退。不做进程内代码注入或内存迁移。
- 不自动修改生产、不自动重启当前 0.88 服务；本计划的实现/验收需在各自授权窗口与合适机器完成。Windows 可编辑和跑 Python 文档守卫，Go/真实 FreeBSD 证据需 POSIX worker 真跑，缺环境/未真测必须显式写明。
- 安全与运维红线：备份不含明文 token 进日志；旧/新实例不双写后台；升级失败自动回到已验证的旧程序与旧配置并保证服务可用；默认不触碰数据库 schema/数据；每次操作有可审计 manifest、校验和与回滚记录。若第一层真机验收未过，只修第一层，不启动第二层；若蓝绿在某后端/配置无法满足单写者或数据兼容，明确回退第一层并写清限制，不伪造通过。

## 6. 权威入口与交付证据

- 权威协调计划：本文件位于 `skywalk163/hive` 的 `origin/main` 的 `docs/plans/lightmem-safe-upgrade-20261224.md`；卡片位于该仓 `tasks/T-1261.md`～`tasks/T-1271.md`，系列 `lightmem-safe-upgrade`。
- 系列查看：`hive series show lightmem-safe-upgrade --brief`；领取按 `depends_on`，首卡 T-1261。状态 `ready` 只表示已建卡，不是已实现或已验收。
- 仓库基线：lightmem `origin/main` = `6a2229944b8ac7e571cf2fa5a1de39429c645834`（2026-12-24）。实现时以当前 main 为准，不覆盖并发更新；先读本计划和对应卡。
