# Discovery：FDE v0.8 · 收官发布版 · 版本号递增 · 全套验收收口（fde-v08）

> 本文件是 R238 收官试点组的 Discovery（内部试点，狗粮）：本轮 15 张任务卡即本组的 Build 卡。
> 业务视图与巡检脚本按下列机读行只读解析。

> 当前状态：已签字
> 关联任务组：fde-v08
> 业务负责人签字：skywalk（项目负责人）

## 字段说明

| 字段 | 内容 | 填写要求 |
|---|---|---|
| 客户原始诉求 | 「第九轮 共 51 张卡（T-1606 ~ T-1656），全部完成并合入，请查收。你看本次这九轮的一系列开发，能否在第10轮画上句号？建议第十轮收尾，各相关仓版本号增加0.0.1。发布第十轮任务到hive。」（2026-12-30） | 客户/业务方原话照抄，不改写成方案 |
| 真实问题假设 | 前九轮 FDE v0.1~v0.7 已形成发现/计划/签字/凭证/合同/租户/业务视图/记忆/Demo/巡检/干净分发/外网 Agent 网关/大文件中转完整体系，但四仓版本号尚未统一 patch 递增、fde-v07/fde-v08 自身治理数据未补齐、缺最终版本矩阵与发布说明、缺一键 release_check/release_pack 与收官文档；需一个明确的收官轮次冻结范围、发布版本、通过最终验收并画上句号 | 谁、什么场景、被什么卡住、可量化损失 |
| 伪需求 / 排除项 | 1. 不新增功能主线（收官轮只做版本递增、治理补齐、发布材料、发布检查与最终验收）；2. 不接真实第三方 CA/电子签名、真实 OpenI 线上凭据/远端存储、真实线上 ECS 部署、真实外网通知与计费；3. 不虚构 fde-v02 历史会签人；4. 不改变 FDE 卡类型与老卡行为；5. 不把种子 zip/大文件/密钥/token 入 git | 至少 1 条，防止范围蔓延 |
| 最小验证实验 | 把 R238 本组 15 张卡作为收官试点：签字并 `--from-discovery fde-v08` 建卡，跑通「四仓版本号 +0.0.1 与版本一致性测试 → fde-v07/fde-v08 治理数据补齐 → 版本矩阵/发布说明/核对单 → release_check 与 release_pack → 四仓收官 verify → `docs/FDE-v08收官验收.md` 收口」全链路；真实协调仓 `fde_check --strict`/`--require-demo --strict` 0 error 0 warn，所有 `fde-v*` 组 `fde checklist` 全部通过，四仓版本与远端 main 对齐 | 1–2 周内可产出可演示结果 |
| 成功标准 | 四个相关仓版本号均按 patch +0.0.1 递增且一致性测试通过：hive 0.17.00→**0.17.01**、hiveteam 0.8.0→**0.8.1**、lightmem 0.2.0→**0.2.1**、lightharness 0.7.0rc1→**0.7.1rc1**（展示 `0.7.1-rc1`）；`fde checklist` 对 fde-v02~fde-v08 全部通过；版本矩阵、发布说明、核对单与收官验收记录齐备；`scripts/release_check.py` 与 `release_pack.py` 可一键检查/打包 seed 并审计；四仓 verify 全绿；团队可明确宣布 FDE 系列在第十轮收官，后续仅做真实外部凭据联调与运营 | 业务方可感知 |
| 业务负责人签字 | skywalk（项目负责人） | 与机读行一致 |
| 当前状态 | 已签字 | 四选一，与机读行 `当前状态` 一致 |
| 关联任务组 | fde-v08 | 与卡面 `series` 一致，不新造 group 字段 |

## 状态枚举

- `待访谈` → `pending`（当前待业务负责人签字）
- `已签字` → `signed`（签字后可进入 Build）

## 业务术语表

> 可选：缺失不影响签字门禁与巡检。

| 术语 | 含义 | 业务方说法 |
|---|---|---|
| 版本号 +0.0.1 | 四仓 patch 版本递增：hive 0.17.01 / hiveteam 0.8.1 / lightmem 0.2.1 / lightharness 0.7.1rc1 | 「收官小版本号」 |
| 收官发布检查 | `scripts/release_check.py` 汇总版本/CHANGELOG/治理/种子/远端等发布就绪项 | 「发版前一键总检」 |
| 收官发布包 | `scripts/release_pack.py` 调 seed 构建+审计产出可交付 seed zip 与 manifest | 「干净的收官安装包」 |

## 组织与干系人

> 可选：缺失不影响签字门禁与巡检。

| 姓名 | 角色 | 关注点 |
|---|---|---|
| skywalk | 项目负责人（业务负责人） | 第十轮收官、四仓版本递增、发布材料与全套验收；后续仅外部凭据联调与运营 |

## 合规红线

> 可选：缺失不影响签字门禁与巡检。

- 不写入真实 token/密钥或客户敏感数据；演示 key 仅 `proofs/pilot-demo.key` 非敏感文件；不把 seed zip/大文件二进制提交进 git。
- 不虚构 fde-v02 历史会签人；所有治理数据用既有 CLI 真实补齐并保留审计链。

## 数据 quirks

> 可选：缺失不影响签字门禁与巡检。

- hive 版本号格式固定 `MAJOR.MINOR.PATCH` PATCH 两位（`0.17.01`），`pyproject.toml` 与 `hive.py VERSION` 必须一致；lightharness `pyproject.toml` 用 PEP 440 `0.7.1rc1`，界面/示例展示写法 `0.7.1-rc1`；hiveteam canonical bridge VERSION `0.8.1`；lightmem MCP/SDK/OpenAPI 版本统一 `0.2.1`。
- 签字文档按 LF 字节算 sha256；Windows 下写文档/夹具需 newline LF 或 bytes；行尾 `eol=lf` 已固定。
