# CLI 与 MCP 对照：同一件事该敲哪条命令

> 背景（T-0707）：卡面写「调用 MCP 工具 `hive_claim`」，但 agent 侧 `tool_search`
> 查不到任何 hive 工具 —— 只能退化成 CLI；而 CLI 的 `claim` 与 MCP 的 `hive_claim`
> 语义并不完全一样，`submit` 还依赖 `HIVE_WORKTREES`。这一页把两边钉在一张表上。

## 一、先自检：本机到底有没有 MCP 工具面

```bash
python hive.py mcp --selftest          # 人看：工具清单 + 可粘贴配置
python hive.py mcp --selftest --json   # 机器读：{ok, tools[], missing[], config}
```

- 退出码 `0` = 工具面完整（含 `hive_claim` / `hive_submit` / `hive_result`）；
- 退出码 `1` = 缺工具或 `mcp_server.py` 不在同目录，输出里带修复指引；
- 输出末尾那段 `mcpServers` JSON 可直接粘进 MCP 客户端（`command` = 当前
  Python，`args` = `hive.py --dir <协调仓> mcp --agent <名字>`）。

## 二、对照表

| 事情 | MCP 工具 | CLI | 差异要知道 |
| --- | --- | --- | --- |
| 我是谁 / 能领什么 | `hive_whoami`、`hive_next`、`hive_list_pending` | `hive agent show <name>`、`hive task list --json` | CLI 没有「推荐排序」，要自己看状态与依赖 |
| 领卡 | `hive_claim` | `hive claim <tid>` **+** `hive assign <tid> <agent>` | **MCP 一次完成抢占 + 指派**；CLI 的 `claim` 只抢锁不写 owner（T-0147 之后 MCP 已合并，CLI 没跟） |
| 看一张卡 | `hive_get_task` | `hive card <tid>` / `hive task show <tid>` | 等价 |
| 交活 | `hive_submit` | `hive submit <tid>` | 两边都靠 worktree；CLI 还要能解析到**本机**根（见第三节） |
| 看结果 | `hive_result` | `hive result <tid>` | 等价 |
| 进度上报 | `hive_progress` | `hive lease show` 只能看，不能报 | 进度是 MCP/worker 专用 |
| 总控动作 | `hive_land/close/retry/assign/dispatch/gc/watchdog` | 同名子命令 | 需要 `controller` 角色 |

**结论**：抢卡走 MCP 一次到位；退化成 CLI 时必须 `claim` + `assign` 两步，否则
卡面 `owner` 还是空，别处看到的仍是「无人持有」。

## 三、worktree 根怎么推导（`submit` 找不到树的根治）

`worktree_root()` 的优先级（T-0707 起）：

1. `HIVE_WORKTREES` 环境变量（本机当场指定，最高优先）；
2. **当前目录在某棵 worktree 里**（`…/worktrees/<agent>/T-xxxx`）→ 取它的上一级；
3. agent 登记里的 `worktrees`（只有本机存在才用）；
4. `HIVE_STATE/agents/<agent>/wt` 兜底。

第 2 条是这轮补的：共享 `agents/<name>.json` 是全集群一份，里面写的是**登记那台
机器**的绝对路径。别的机器照着用它，就会「claim 建在 A、submit 找 B」或者直接报
`worktree 不存在: G:\...\scnet-win`（T-0575）。站在自己的树里跑命令，现在会按
当前目录推导，不再看别人的盘符。

拿不准时：

```bash
cd <worktree 根>/T-0123 && python hive.py submit T-0123   # 直接站在树里
# 或显式指定
export HIVE_WORKTREES=<本机 worktree 根>   # PowerShell: $env:HIVE_WORKTREES=...
```

## 四、报错怎么读

`worktree 不存在` 现在会打印三条修复路径：`hive take <tid>` 重建、核对
`HIVE_WORKTREES`（或 cd 进树里）、覆盖共享 agent 登记的 `--worktrees`。
按顺序试，不用先猜环境。
