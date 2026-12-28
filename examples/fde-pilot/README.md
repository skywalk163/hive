# FDE 演练样例（examples/fde-pilot）

本目录是 `fde-business-view` 系列的**离线演练样例**：3–5 张样例卡 + 一个可演示页面，
用于验证「Discovery 签字 → 卡面 FDE 字段 → 业务视图三问」的完整链路。

> **本目录不写入 `tasks/`、不参与调度**：卡号 `T-9101`～`T-9104` 仅作样例，
> 不会被 `hive dispatch` / `work` 领取，也不会出现在真实看板卡池里。
> Discovery 与计划口径直接引用协调仓现有文档，不另抄一份：
> - `discovery/internal-light.md`（已签字，`关联任务组：internal-light`）
> - `plans/internal-light-plan.md`（含 5 节 + 变更记录）

## 样例卡一览

| 卡号 | 状态 | `discovery_status` | `demo_ref` | 业务视图预期归类 |
|---|---|---|---|---|
| `T-9101` | `done` | `signed` | `examples/fde-pilot/demo/weekly-summary.html` | 「已经能用什么」→ **已验证可用**（可点击 demo） |
| `T-9102` | `running` | `signed` | — | 进行中（正在验证 / 搭建中） |
| `T-9103` | `ready` | `pending` | — | 「卡在等谁」→ blocked，`blocked_reason=等待 Discovery 签字`，`needs_you=true` |
| `T-9104` | `done` | `signed` | 缺（无 `demo_ref`） | 不进「已经能用什么」→ `pending_demo`（待补 demo） |

所有样例卡都带 `series: internal-light` 与 `business_outcome`，并引用
`discovery/internal-light.md`（`T-9103` 为未签字 pending，用于验证阻塞）。

## 怎么演示

### 1. 本地离线校验（不启服务）

```sh
python -m pytest -q tests/test_T1385_fde_examples.py
```

测试读取本目录的每张样例卡，调用 `hive_fde` 的 `is_fde_card` / `discovery_ok` /
`fde_block_reason` 验证字段与规则一致，并校验 Discovery 的 `关联任务组` 为
`internal-light`。

### 2. 配合 HiveTeam 看板（可选）

把样例卡目录作为测试夹具 / 临时协调仓的 `tasks/` 输入，启动 HiveTeam 看板后访问：

```text
http://127.0.0.1:8787/?view=business&series=internal-light
```

页面一屏三问：正在验证什么 / 已经能用什么 / 卡在等谁 + 常驻「本阶段明确不做」。
看板侧实现见 HiveTeam 仓 `docs/业务视图.md`（T-1382 / T-1383）；本目录只是离线样例数据。

### 3. 真实协调仓巡检

真实协调仓（hive 仓根）当前没有 FDE 卡，样例不会污染巡检：

```sh
python scripts/fde_check.py --dir .
```

## 文件

- `tasks/T-9101.md`：signed + done + demo（可演示）
- `tasks/T-9102.md`：signed + 进行中
- `tasks/T-9103.md`：pending 被阻塞（`blocked_reason=等待 Discovery 签字`）
- `tasks/T-9104.md`：done 但缺 demo（不进「已验证可用」）
- `demo/weekly-summary.html`：`T-9101` 的可演示结果页面（演示用占位数据）
