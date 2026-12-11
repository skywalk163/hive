# worker 浅拉配置指南（协调仓 clone/fetch 降本）

> **文档卡：本文只给建议，没有改任何代码，也没有对任何在线 worker 实际执行迁移。** 要生效，需人工在各自机器上按本文操作。

## 0. 先说结论

- 现有 worker **不支持浅拉**：`Hive.fetch()`（hive.py:4331）固定执行
  `git fetch --prune origin +refs/heads/*:refs/remotes/origin/*`（T-0604 之后按项目收窄成组内 refspec），
  既没有 `--depth`，也没有 `--filter`。clone 侧走 `hive init --remote` + 普通 `git clone`，同样是全历史全 blob。
- **不改 hive.py 的前提下，能拿到的是「部分克隆 + 一次性浅克隆」的收益**，不是持续浅拉：
  Gitea 支持 `--filter=blob:none`；本地实测协调仓 clone 后 `.git` 从 16.86MB 降到 **5.3MB**，
  把全部远端分支 fetch 回来也只有 **6.77MB**（fetch 耗时 40s）。
- **代价**：浅仓里 `merge-base --is-ancestor` 会误判。实测已合并的 `origin/task/T-0739` 在浅仓里检查返回 1（非 0），
  也就是说 `prune` / `land` / `audit` 这类依赖祖先链的子命令**会给出错误结论**。详见第 3 节。

## 1. 新 worker 接入：浅拉 clone

```bash
# 1) 只拉 main、只拉一个分支、不要 blob（需要服务端开 uploadpack.allowFilter）
git clone --filter=blob:none --depth 1 --single-branch --branch main \
  http://<gitea-host>:3000/<org>/hive.git ~/hive

# 2) 保持 promisor 远端：blob 缺了会按需回源拉，不要在离线机器上做
cd ~/hive && git config remote.origin.promisor true && git config remote.origin.partialclonefilter blob:none

# 3) 登记 worker（与今天完全一样）
python3 hive.py agent register <name> --host <host> --repo hive=~/hive ...

# 4) 开始干活（hive 自己会 fetch，浅边界会保留，见下）
python3 hive.py work --agent <name>
```

要点：

- `--single-branch` 只是让 `clone` 那一步不拉别的分支；hive 随后自己的 `git fetch --prune origin +refs/heads/*:...` 仍会把分支引用拉进来（实测 271 个引用，`.git` 6.77MB）。
- **实测浅边界不会被 hive 的 fetch 冲掉**：跑完一次全 refspec fetch 后 `git rev-parse --is-shallow-repository` 仍是 `true`，`git rev-list --count HEAD` 仍是 `1`。也就是说「浅」是稳定的，「部分」也稳定；不稳定的是依赖历史的功能。
- 服务端不支持 filter 时，clone 会退化成普通全量（不报错，只是没省），可以用 `git rev-parse --is-shallow-repository` 和 `.git` 体积确认是否真的生效。

## 2. 已有 worker 原地迁移

不建议直接对在跑的工作区 `--unshallow`/重建，按下面顺序做，任一步失败就停在原地、不要硬切：

```bash
# 0) 先确认没有在飞卡占用这个工作区
python3 hive.py --dir ~/hive status | grep -i in-flight

# 1) 记录当前 HEAD 与体积，便于回滚对比
git -C ~/hive rev-parse HEAD
du -sh ~/hive/.git

# 2) 打开部分克隆（只对以后的 fetch 生效，不用重建工作区）
git -C ~/hive config remote.origin.promisor true
git -C ~/hive config remote.origin.partialclonefilter blob:none

# 3) 若还想把历史压浅：这一步会改写本地对象库，先确保干净、没有未推送提交
git -C ~/hive fetch --depth=1 origin main
git -C ~/hive reset --hard origin/main     # 只对「干净且与远端一致」的 worker 做

# 4) 验证
git -C ~/hive rev-parse --is-shallow-repository   # true = 生效
du -sh ~/hive/.git
```

替代方案（更稳，推荐）：**不动现有工作区**，按第 1 节新 clone 一份浅仓到新目录，改 agent 配置里的 `repos.hive` 指向新目录，老的留着当回滚点。配置是每台机器各自的 `agents/<name>.json`，改它属于「人工在各机器执行」，不在本文档范围。

## 3. 浅拉的边界：哪些子命令会坏

按代码路径逐条对照（`hive.py`）：

| 子命令 / 能力 | 依赖什么 | 浅仓下的表现 |
| --- | --- | --- |
| `worker` 领卡、`claim`、写卡、`submit` | 只需卡面文件 + 目标分支 tip | **正常**。实测 `origin/task/T-0767` 能解析、能正常 fetch 到 |
| `prune`（`_merged_into`） | `merge-base --is-ancestor` 或 `diff --quiet` | **会误判为「未合并」**。实测已合并分支返回 1，结果是「全部保留」——方向安全（不误删），但等于 prune 失效 |
| `land`（`land_one`） | 在临时 worktree 里真 merge，需要 base 到分支 tip 的完整祖先链 | **可能失败或合出错误结果**。合入前必须先 `git fetch --unshallow`（或至少 `--depth=<足够深>`） |
| `audit` | 分支与 base 的 diff / 提交对比 | 缺历史时对比不完整，**结论不可信**；审计前先 `--unshallow` |
| `digest` / `stats` | 读结果与卡面，不做 git 祖先判断 | 正常 |
| `doctor` / `repair` | 读引用与 store 状态 | 基本正常；发现「引用在、对象缺」时会报得比较含糊 |

一句话：**浅仓适合「只干活、不合入、不审计」的 worker；总控/合入机/审计机不要用浅仓。**

## 4. 什么时候不要用浅拉（告警）

- **要跑 `hive land`、`hive audit`、`hive prune --apply` 的机器**：不要浅拉。这三个都要祖先链，浅仓下要么报错要么误判。
- **要做全历史 `git log` / blame / 考古的排查**：浅仓只能看到 depth 以内的提交，`git log` 会静默截断，容易得出「这段代码没有历史」的错误结论。
- **离线或服务端不稳定时**：`--filter=blob:none` 是「按需回源」，checkout 老提交、diff、merge 都可能触发网络拉 blob，离线会直接失败；不要在没有回源能力的环境里用部分克隆。
- **需要保留完整备份/镜像的机器**：浅仓不能当备份源，`git clone` 自它会得到更浅的仓。
- **判断标准**：这台机器如果只 `claim → 改代码 → submit`，可以用；只要它还兼着 land/audit/prune/备份中的任何一项，就保持全量。

## 5. 落地状态

- 本文是**文档卡产出**，只写在 `docs/`，**未改 `hive.py` / `hive_*.py` / `agents/*.json`**。
- **未对任何在线 worker 执行迁移**；上面的命令都需要人工在各机器按第 2 节自行执行。
- 想让「浅拉」变成 worker 的默认行为，需要在 `Hive.fetch()` 里加 `--depth` / `--filter` 参数（属于改代码的卡，不在本卡范围）。
