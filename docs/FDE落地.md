# FDE 落地手册（Discovery / 轻量计划 / 签字门禁）

> 相关任务组：`fde-business-view`（T-1376～T-1385）。
> 实现真源：`hive_fde.py`（字段判定与文档解析）、`scripts/fde_check.py`（只读巡检）。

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
