# FDE 落地手册（Discovery / 轻量计划 / 签字门禁）

> 相关任务组：`fde-business-view`（T-1376～T-1385）。
> 实现真源：`hive_fde.py`（字段判定与文档解析）、`hive.py`（门禁与 status 字段）、
> `scripts/fde_check.py`（只读巡检）。

## 1. 为什么文档放在协调仓

Discovery 与轻量计划放在**协调仓（hive 仓根）**的 `discovery/`、`plans/` 下：
看板（HiveTeam）与巡检脚本只读读取协调仓文档与任务卡，不依赖任何写接口；
文档与卡片在同一仓库里版本对齐，不需要额外同步。

## 2. 四文档分工

| 文件 | 作用 |
|---|---|
| `discovery/_template.md` | Discovery 模板：8 个最小字段 + 三行机读行 |
| `discovery/<组>.md` | 某个任务组的真实 Discovery（如 `discovery/internal-light.md`） |
| `plans/<组>-plan.md` | 该任务组的轻量计划（如 `plans/internal-light-plan.md`） |
| `docs/FDE落地.md` | 本手册：字段、状态枚举、门禁与纪律 |
| `examples/fde-pilot/` | 离线演练样例卡 + README（不写入 `tasks/`、不参与调度） |
| `docs/FDE落地验收-20261228.md` | 系列验收记录（T1–T12 / 业务视图三步走对照） |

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
> 当前状态：<待访谈 / 假设待验证 / 已签字 / 已转 Build>
> 关联任务组：<series 名>
> 业务负责人签字：<姓名>（<角色>）
```

## 4. 状态枚举（中文 ↔ 英文）

| 中文 | 英文枚举 | 含义 |
|---|---|---|
| 待访谈 / 假设待验证 | `pending` | 问题尚未确认，FDE 卡阻塞 |
| 已签字 / 已转 Build | `signed` | 业务负责人已确认问题，可进入 Build |
| 未引用 | `unreferenced` | FDE 卡没有引用有效 Discovery |
| （卡面不存在 / 无） | `expired` | Discovery 已过期，需重新确认 |

卡面枚举取值固定为 `unreferenced`、`pending`、`signed`、`expired`（中文标签：未引用 / 待验证 / 已签字 / 已过期）。

## 5. 签字与门禁规则

- **v0.1 只做状态字段校验，不做签名校验**（不验证电子签名、不检查文档内容）。
- 只有 `discovery_ref` 非空 **且** `discovery_status == "signed"` 的 FDE 卡才放行领取/派发。
- 未签字（未引用 / `pending` / `expired` / 引用为空）的 FDE 卡一律阻塞，阻塞原因固定为
  **`等待 Discovery 签字`**，不产生任何领取副作用。
- 老卡（没有任何 FDE 字段）不受影响，行为不变。

## 6. 卡片分组口径

- **不新增卡片类型**；只在现有任务卡上增加可选 FDE 字段。
- **任务分组统一复用已有 `series` 字段**：Discovery 的 `关联任务组` 就是卡面 `series` 名。
- `project` 仍是可见性 / 派发边界，不混用、**不新造 `group` 字段**。
- 老卡一个键都不补齐，零迁移。

## 7. 变更记录纪律

- 轻量计划允许边开发边改，但**每次变化**必须在 `## 变更记录` 表格补一行。
- 影响范围的变化（新增排除项、改变成功标准）必须回写 Discovery 的「伪需求 / 排除项」或「成功标准」。
- 变更记录保持时间倒序或正序一致即可，看板只展示最近 5 条。

## 8. 巡检

```sh
python scripts/fde_check.py --dir .
```

只读校验文档↔卡片↔series 关联、`business_outcome` 必填与 `discovery_status` 一致性；
ERROR 阻断，WARN 提示，`--strict` 时 WARN 也失败。真实协调仓当前无 FDE 卡时 exit 0。

## 9. 实现口径（T-1377～T-1385）

### 9.1 字段与 CLI（T-1377）

- 真源 `hive_fde.py`：`FDE_FIELDS`、`DISCOVERY_STATUSES`、`is_fde_card` / `discovery_ok` /
  `fde_block_reason` / `parse_discovery_doc` / `validate_discovery_ref`。
- `hive task new --discovery-ref <discovery/<名>.md[#锚点]> --discovery-status <枚举>
  --business-outcome <文本> --demo-ref <链接/路径>`：只显式提供才写卡面；只给 ref
  默认 `pending`；`signed` 无 ref 拒绝；非法枚举或路径报错。老卡零迁移。

### 9.2 门禁拦截点（T-1378）

| 入口 | 行为 |
|---|---|
| `hive take` / `hive claim` / `hive accept` | `Worker.claim` 锁前拦截（不 push claim、不建 worktree、不写租约），报错含卡号与 `等待 Discovery 签字` |
| `hive dispatch` | 跳过未签字 FDE 卡，`skipped` 原因 `等待 Discovery 签字`（不推送、不算失败、不占租约） |
| worker 主循环 `work` | `Worker.pending`（store / git inbox 两路）与 `preflight_pending` 跳过阻塞卡 |
| 已签字 FDE 卡 / 老卡 | 正常领取与派发 |

### 9.3 status / task list 计算字段（T-1377）

`hive status --json` 与 `hive task list --json` 对 FDE 卡附加 4 字段（有值才写）+
`discovery_ok`（bool）与 `blocked_reason`（阻塞时 `等待 Discovery 签字`，否则空串）；
**非 FDE 卡一个键都不加**。

### 9.4 巡检用法（T-1379）

```sh
python scripts/fde_check.py --dir .          # 默认文本；--json / --md 可选
python scripts/fde_check.py --dir . --strict # WARN 也返回 1
```

ERROR：引用文档缺失 / `discovery_status` 与文档机读行不一致 / `关联任务组` 与 `series`
缺失或不一致 / 缺 `business_outcome` / `signed` 无 `discovery_ref`。
WARN：有 FDE 卡关联的组缺 `plans/<组>-plan.md` 或缺 `## 变更记录` 表。
非 FDE 卡、`*_template.md`、`tasks/archive/` 不参与。

### 9.5 与业务视图的数据流（T-1380～T-1383）

协调仓 `discovery/*.md` + `plans/*-plan.md` + 卡片 FDE 字段 → `hive status --json` →
HiveTeam 投影白名单（`discovery_status` / `business_outcome` / `demo_ref` /
`blocked_reason`）→ `/api/summary`（`series[].blocked`）→ `GET /api/business?series=<组>`
→ 看板 `?view=business` 一屏三问（正在验证什么 / 已经能用什么 / 卡在等谁 + 明确不做常驻）。
业务视图只读，不写回卡片或文档。

### 9.6 演练样例（T-1385）

`examples/fde-pilot/tasks/` 提供 3–5 张离线样例卡（不写入 `tasks/`、不参与调度），
配合 `discovery/internal-light.md` 与 `plans/internal-light-plan.md` 演示；验收记录见
`docs/FDE落地验收-20261228.md`。
