# Discovery：FDE v0.7 · 干净分发 · 外网 Agent 接入 · 大文件中转与 OpenI 桥（fde-v07）

> 本文件是 R237 试点组的 Discovery（内部试点，狗粮）：本轮 51 张任务卡即本组的 Build 卡。
> 业务视图与巡检脚本按下列机读行只读解析。

> 当前状态：已签字
> 关联任务组：fde-v07
> 业务负责人签字：skywalk（项目负责人）

## 字段说明

| 字段 | 内容 | 填写要求 |
|---|---|---|
| 客户原始诉求 | 「现在咱们迎来了第9轮的开发工作！你准备创立哪些开发任务呢？我建议加上如下部分：1 在一台新机器git clone安装hive后，发现附带上了当前咱们这套hive系统的任务卡。我认为新用户应该拿到新的hive系统啊，这个你处理一下。2 咱们一直在用hive进行任务管理，hiveteam并没有关联的很好。现在有一种需求，就是如果我外网（比如openi的推理环境，它会用国产计算卡+opence）有ai agent，能否通过hiveteam，参与到咱们整个项目的开发中。当然外网ai agent无法直接连hive，也无法连内网gitea。3 传大文件，需要临时中转或其它技术。比如在scnet agent环境中，它生成了较大的数据集文件，这个文件不适合传git，但是又需要上传到openi的环境中。当前咱们找到openi有一些mcp（api）可以上传、下载数据集和模型文件，这个可以在文档和软件中体现一下。」（2026-12-30） | 客户/业务方原话照抄，不改写成方案 |
| 真实问题假设 | 新用户 clone hive 拿到维护者工作区（1400+ 任务卡/1300+ results/inbox 等）无法获得干净系统；外网 AI Agent（OpenI 国产计算卡 + opencode/推理环境）不能直连 hive 与内网 gitea，hiveteam 缺面向外部 Agent 的任务获取/预留/提交/审核网关与 hive 侧导入试跑桥；SCNet Agent 生成的大数据集不适入 git，缺少不落 git 的指针登记、分片重试/校验、OpenI 数据集/模型 MCP/API 上传下载适配与操作手册；此外第八轮验收发现 `hive land` 只推 origin 导致多远端 main 漂移、fde-v06/fde-v02 治理数据缺项 | 谁、什么场景、被什么卡住、可量化损失 |
| 伪需求 / 排除项 | 1. 不引入真实第三方 CA/电子签名；2. 不真实外发通知（继续本地 stub）；3. 不接真实计费结算；4. 外网 Agent 不直接访问 hive/gitea，不授予 main 写权限，所有外部提交仅进入待审核队列；5. 不把大文件/二进制/密钥/token 写入 git 仓库，仓库只保存指针与小 manifest；6. 不虚构会签人、不修改既有签字链历史；7. 不改变 FDE 卡类型与老卡行为 | 至少 1 条，防止范围蔓延 |
| 最小验证实验 | 把 R237 本组 51 张卡作为试点：签字并 `--from-discovery fde-v07` 建卡，跑通「fresh init / seed 构建与 seed 分支 / 安全升级 / 新用户安装 / seed 审计 → hiveteam 外部 Agent 鉴权·任务拉取·预留·zip 提交·审核 API·管理面板·hive external 导入与隔离试跑·示例客户端 → artifact 指针登记·本地分片中转·OpenI 适配器·push/pull/resume/缓存·一键 relay·FDE bundle/backup 集成·文档 → 外部提交安全/secret scan/配额/artifact 审计/多远端同步 → fde-v06/fde-v02 治理补齐 → 四仓 verify + 文档收口」全链路，`fde_check --dir . --strict` 与 `--require-demo --strict` 0 error 0 warn | 1–2 周内可产出可演示结果 |
| 成功标准 | 新机器执行 `git clone` + 一条 `init --fresh`（或 `clone-fresh` / `seed` 分支）即可获得**不含维护者任务卡/结果/inbox** 的干净 hive，且 seed 产物通过无泄漏审计；外网 Agent 仅凭 hiveteam 颁发的受限 token 可拉取外部安全任务、预留、上传 git bundle/patch zip 提交，内部 admin 可在 hiveteam 审核并由 hive `external pull/import/trial` 隔离试跑，外网全程无需访问 hive 或内网 gitea；SCNet→OpenI 数据集/模型传输可一条命令登记指针、分片上传/断点续传/校验/下载缓存，并可在文档中照抄 OpenI MCP/API 配置与操作步骤；`fde checklist fde-v06`/fde-v02 治理数据补齐；多远端 main 对齐可一条命令检测与快进同步；四仓 verify 与 FDE v0.7 文档验收全绿 | 业务方可感知 |
| 业务负责人签字 | skywalk（项目负责人） | 与机读行一致 |
| 当前状态 | 已签字 | 四选一，与机读行 `当前状态` 一致 |
| 关联任务组 | fde-v07 | 与卡面 `series` 一致，不新造 group 字段 |

## 状态枚举

- `待访谈` → `pending`（当前待业务负责人签字）
- `已签字` → `signed`（签字后可进入 Build）

## 业务术语表

> 可选：缺失不影响签字门禁与巡检。

| 术语 | 含义 | 业务方说法 |
|---|---|---|
| 干净种子（seed） | 只含 hive 系统代码/模板/测试、不含维护者 live tasks/results/inbox 的可分发目录/分支/zip | 「新用户拿到的清爽安装包」 |
| 外网 Agent 网关 | hiveteam 上面向外部 Agent 的任务发现、预留、提交与审核 API；外网不直连 hive/gitea | 「外网 Agent 的报名与交卷窗口」 |
| 记忆/数据集指针 | `artifacts/` 下记录 sha256/大小/后端/远程名的 JSON，不存二进制 | 「大文件的身份证」 |
| OpenI 桥 | 调用 OpenI 数据集/模型上传下载 MCP/API 的后端适配层，支持缓存/断点/校验 | 「数据集模型上云下云的搬运工」 |

## 组织与干系人

> 可选：缺失不影响签字门禁与巡检。

| 姓名 | 角色 | 关注点 |
|---|---|---|
| skywalk | 项目负责人（业务负责人） | 新用户干净安装、外网 Agent 协作闭环、SCNet→OpenI 大文件流转与多远端同步 |

## 合规红线

> 可选：缺失不影响签字门禁与巡检。

- 不把真实密钥、token、客户敏感信息或大文件二进制写入仓库/seed 产物/外部提交包；外部网关 token 只保存哈希，日志与错误信息中不出现明文 token 或 OpenI 凭据。
- 外网 Agent 永远无 hive/gitea main 写权限；所有外部提交只进入待审核队列，必须经内部 admin 审阅与 `external trial` 验证后方可由人工决定是否合入。

## 数据 quirks

> 可选：缺失不影响签字门禁与巡检。

- 签字记录按 LF 文档字节算 sha256；`discovery/*.md`、`plans/*.md`、`contracts/*.json`、`tenants/*.json`、`proofs/*` 已在 `.gitattributes` 固定 `eol=lf`；Windows 夹具需用 LF。
- `seed` 构建/审计需跨平台（Windows PowerShell 与 POSIX）；Git bundle/zip/JSON 指针一律显式 UTF-8 + LF；大文件测试用稀疏/小块合成文件避免占满磁盘。
