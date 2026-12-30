# 大文件中转与 OpenI 手册（`hive.artifact/v1` + `scripts/artifact_relay.py`）

> 适用：SCNet / 云脑任务里生成的大数据集、模型权重、交付包不适合进 git，但需要登记、
> 校验并传到 OpenI 供推理/训练环境取用。软件实现见 `scripts/artifact_relay.py`、
> `scripts/openi_backend.py`；接口细节见 `docs/OpenI-数据集模型接口.md`。

## 1. 什么时候不进 git（阈值口径）

| 对象 | 是否进 git | 做法 |
|---|---|---|
| 文本/代码/配置/测试，单文件 ≤ 1 MiB | 进 git | 正常提交 |
| 任意二进制（`.bin/.pt/.zip/.tar.gz/.parquet...`） | **不进 git** | `artifact_relay.py add` 登记 `artifacts/<id>.json` 指针 |
| 数据集压缩包、模型权重、交付包，单文件 > 1 MiB | **不进 git** | 指针 + 本地分片 `stage` 或 `relay` 上 OpenI |
| 实测阈值建议 | 1 MiB 为界 | 超过 1 MiB 或任何二进制一律走大文件指针；指针 JSON 本身只有 ~500 字节 |
| 密钥/凭据（`*.key/*.pem/.env`/含 `PRIVATE KEY` 的文件） | **永远不进 git，也不允许登记** | `add/stage/relay` 直接拒绝（exit 2） |

原则：**仓库里只保存指针与小 manifest，不保存二进制本体**；远端数据在 OpenI 数据集/模型库，
本地副本留在源机器磁盘。指针记录 `id,task,kind,name,sha256,size,backend,local_path,
remote_ref,remote_name,state,created_at,expires_at,note`（schema `hive.artifact/v1`）。

## 2. artifact 指针生命周期

```
             add                stage               push                     pull
  文件 ───────────▶ artifacts/<id>.json ───▶ DIR/.staging 分片 ───▶ 状态 local → uploaded ──▶ 目标目录
                   (state=local)            (断点 .part/.meta)     (backend=openi,remote_ref)
                                                                       │
                                       prune --apply ──▶ state=expired ┘（不删记录/不删远端）
```

子命令速查（都支持 `--json`；全局 `--root <协调仓>` 缺省当前目录或 `HIVE_ARTIFACT_ROOT`）：

| 子命令 | 作用 | 关键参数 |
|---|---|---|
| `add <file> --task T-xxxx --kind dataset\|model\|bundle --name <名>` | 登记指针（算 sha256/size/mtime；幂等，同 id 不同内容需 `--force`） | `--backend local\|openi` `--note` `--expire-days N` |
| `stage <id\|file> --dest DIR` | 本地分片中转（`.staging/<id>.part` + `.meta.json`，断点续传，校验后原子改名） | `--chunk-size N` `--resume` |
| `fetch <id> --dest DIR --backend local` | 从登记 `local_path` 校验后分片复制 | `--chunk-size N` |
| `push <id> --backend openi` | 调 `openi_backend.py` 上传；成功 `state=uploaded` 写 `remote_ref/remote_name/uploaded_at`；已 uploaded 幂等跳过 | `--dataset-name` `--model-name` `--dry-run` `--force` `--chunk-size N` |
| `pull <id> --dest DIR --backend openi` | 下载到 `DIR/.staging/.pull-*`，独立复核 sha256/size 后原子改名；目标已存在不同内容拒绝 | `--chunk-size N` |
| `verify [<id>]` | 校验 pointer schema + 本地文件（存在时）sha256/size + 过期标记；坏指针 exit 1 | — |
| `relay <file> --task ... --kind dataset\|model --name ... --to openi` | 一键 `add→stage→push→verify`，产出交接 JSON `hive.artifact.handoff/v1` | `--staging` `--dry-run` `--resume` `--out handoff.json` `--dataset-name/--model-name` |
| `prune [--expired] [--keep-days N] [--dry-run\|--apply]` | 标记过期/超龄指针为 `expired`（默认 dry-run，不删记录不删远端） | `--apply` 才写 `expired_at/expire_reason` |
| `gc --dir DIR [--max-age-days N] [--dry-run\|--apply]` | 清 `.staging` 超龄临时件 + 缓存中无指针引用的条目；拒绝仓库根 | `--apply` 才删 |

退出码：`0` 成功；exit 1 校验失败（sha/size 不一致、坏指针、目标内容冲突）；exit 2 参数/输入/配置错误
（含缺 `OPENI_TOKEN`）；exit 3 传输失败（网络/后端 5xx/超时）。

## 3. SCNet → OpenI 完整剧本

### 3.1 SCNet agent 侧：生成数据集并一键中转

```bash
# 0) 凭据只走环境变量（绝不写进仓库/脚本/日志）
export OPENI_TOKEN='<启智访问令牌，个人设置→应用令牌>'
export OPENI_API_BASE='https://openi.pcl.ac.cn'      # 可选，缺省即此
export OPENI_DATASET_REPO='skywalk163/hive-artifacts' # 数据集目标项目（user/project）
export OPENI_MODEL_REPO='skywalk163/light-prism-30'   # 模型仓库（user/project 或 user/project/model）

# 1) 检查环境（probe 不回显令牌；缺 token 时 token_present=false）
python scripts/openi_backend.py probe --json

# 2) 先 dry-run 看计划（零副作用：不写指针/不落盘/不上传）
python scripts/artifact_relay.py --root /path/to/hive relay \
  /tmp/output/syn25.zip --task T-1637 --kind dataset --name syn25 \
  --to openi --staging /tmp/relay --dry-run --json

# 3) 正式一键中转：add → stage(local 分片) → push(OpenI) → verify
python scripts/artifact_relay.py --root /path/to/hive relay \
  /tmp/output/syn25.zip --task T-1637 --kind dataset --name syn25 \
  --to openi --staging /tmp/relay --chunk-size 4194304 \
  --out /tmp/output/handoff.json --json

# 4) 也可分步执行（便于中途排障 / 断点续传）
python scripts/artifact_relay.py --root /path/to/hive add /tmp/output/syn25.zip \
  --task T-1637 --kind dataset --name syn25 --expire-days 30 --json
python scripts/artifact_relay.py --root /path/to/hive stage t-1637-dataset-syn25 \
  --dest /tmp/relay --chunk-size 4194304 --resume --json
python scripts/artifact_relay.py --root /path/to/hive push t-1637-dataset-syn25 \
  --backend openi --dataset-name skywalk163/hive-artifacts --json
python scripts/artifact_relay.py --root /path/to/hive verify t-1637-dataset-syn25 --json

# 5) 只用 openi_backend.py 直接上传/下载（不经 relay）
python scripts/openi_backend.py upload-dataset /tmp/output/syn25.zip \
  --name skywalk163/hive-artifacts --chunk-size 4194304 --max-retries 3 --timeout 60 --json
python scripts/openi_backend.py upload-model /tmp/output/model_SYN.pt \
  --name skywalk163/light-prism-30 --json
```

`handoff.json`（schema `hive.artifact.handoff/v1`）包含：`artifact_id, task, kind, name,
sha256, size, backend, remote_ref, download_cmd, openi_url_info, status, steps`。
把 `handoff.json` 交给下游（OpenI 推理环境）即可照着 `download_cmd` 取数，**不需要也不包含 token**。

### 3.2 OpenI 推理环境（C500 等）侧：下载并校验

```bash
export OPENI_TOKEN='<推理环境里注入的启智令牌>'
export OPENI_API_BASE='https://openi.pcl.ac.cn'
export HIVE_OPENI_CACHE="$HOME/.hive/openi_cache"   # 可选：下载缓存（缺省即此）

# 方式 A：按交接 JSON 的 artifact_id 拉回（需要协调仓 artifacts/<id>.json）
python scripts/artifact_relay.py --root /path/to/hive pull t-1637-dataset-syn25 \
  --dest /tmp/dataset --backend openi --json

# 方式 B：直接按 remote_ref 下载并指定 sha256/size 强校验
python scripts/openi_backend.py download-dataset \
  openi://dataset/skywalk163/hive-artifacts/syn25.zip \
  --dest /tmp/dataset --sha256 <handoff.sha256> --size <handoff.size> --json
python scripts/openi_backend.py download-model \
  openi://model/skywalk163/light-prism-30/model_SYN.pt \
  --dest /tmp/model --sha256 <handoff.sha256> --json
```

- 下载按 HTTP Range 分块续传，中途超时从已收字节继续；失败/校验不通过会清理半截 `.part`；
- 第二次下载同一 (backend, remote_ref, sha256) 命中本地缓存 → 返回 `"cache_hit": true` 不发网络请求；
- 缓存被篡改/坏 meta 自动失效重下，远端版本变化（sha 变）旧缓存自动清除。

### 3.3 OpenI API / MCP / CLI 入口

- **接口契约与样例**：见 `docs/OpenI-数据集模型接口.md`（MCP 工具、`openi` CLI、HTTP 分片协议、
  环境变量与字段映射、错误码与重试建议，以所在环境版本为准）。
- **openi CLI**（`pip install openi-beta`）：`openi dataset upload -f <file> -r <user/project> -c gpu`、
  `openi dataset download -f <file> -r <user/project> -c gpu -p <dir>`；设置 `OPENI_TRANSPORT=cli`
  或本机无注入 HTTP client 且检测到 `openi` 时自动走 CLI。
- **HTTP 分片协议**：`OPENI_TRANSPORT=http`（缺省 fallback），`init → chunk PUT(X-Chunk-SHA256) → complete`，
  下载 `GET files/<name>` + `Range`；断点文件 `<本地文件>.part.json`，失败重试指数退避
  （`--max-retries`/`--timeout`/`--backoff`）。
- **openi-bridge MCP**：`probe --json` 的 `cli.openi_bridge` 如实报告是否可用；推理环境里也可直接
  用其 MCP 工具上传/下载，remote_ref 规则与本手册一致。

## 4. 安全与清理

安全红线：

- **令牌只走环境变量 `OPENI_TOKEN`**：不落盘、不进 git、不进日志/错误/交接 JSON/probe 输出；
  错误信息统一打码为 `***`。（任何文档、脚本、卡片都不得写入真实令牌。）
- 外网 Agent 不直连 hive / 内网 gitea；只通过 hiveteam 网关与指针/交接 JSON 协作。
- 不把大文件二进制、密钥、客户敏感数据入 git：`.key/.pem/.env/PRIVATE KEY` 文件被 `add/stage/relay` 拒绝。
- 大文件指针只登记普通文件，拒绝目录、`.git` 内文件；`gc` 拒绝清理仓库根/协调仓根。
- Windows 跑 pytest 需短路径 `TMP/TEMP`（如 `G:\t`）；文档/JSON 统一 UTF-8 + LF。

清理与 GC（先 dry-run 再 `--apply`）：

```bash
# 过期指针只标记不删除（state=expired，保留 remote_ref 与本地文件）
python scripts/artifact_relay.py --root /path/to/hive prune --expired --json
python scripts/artifact_relay.py --root /path/to/hive prune --expired --apply --json
python scripts/artifact_relay.py --root /path/to/hive prune --keep-days 30 --apply --json

# 清理中转目录里超龄（缺省 7 天）的 .staging 临时件；非本工具标记文件不动
python scripts/artifact_relay.py --root /path/to/hive gc --dir /tmp/relay --max-age-days 7 --json
python scripts/artifact_relay.py --root /path/to/hive gc --dir /tmp/relay --max-age-days 7 --apply --json

# 清理无指针引用的 OpenI 下载缓存（也可用 openi_backend.py cache-gc）
python scripts/artifact_relay.py --root /path/to/hive gc --dir "$HOME/.hive/openi_cache" --json
python scripts/openi_backend.py cache-gc --max-age-days 30 --apply --json
```

## 5. 常见错误与排障

| 现象 | 退出码 | 原因 | 处置 |
|---|---|---|---|
| `缺少环境变量 OPENI_TOKEN` | 2 | 未设置令牌 | `export OPENI_TOKEN=...`；先 `probe --json` 看 `token_present` |
| `任务不存在：T-xxxx（缺 tasks/T-xxxx.md）` | 2 | 协调仓里没有该卡 | 核对 `--root` 与任务号 |
| `拒绝登记疑似密钥/凭据文件` / `拒绝登记目录` | 2 | 命中安全规则或传了目录 | 传单个普通文件，密钥不入库 |
| `同名 artifact 已存在且内容不同` | 1 | 同 id 不同内容重复 add | 换 `--name` 或确认后 `add --force` |
| `校验失败：本地文件与指针不一致` | 1 | 登记后本地文件被改 | 重新 `add --force` 或找回原文件 |
| `校验失败：下载文件与指针不一致` / sha 不匹配 | 1 | 远端内容被篡改/传输损坏 | 自动清理半截文件；重试 pull；核对 sha256 |
| `目标已存在且内容不同，拒绝覆盖` | 1 | 目标目录已有同名不同内容文件 | 换 `--dest` 或先手动处理旧文件 |
| `... 失败（已尝试 N 次）` / `已收 X 字节，尝试 N 次` | 3 | 网络超时/HTTP 5xx 重试耗尽 | 检查网络后重跑：上传自动跳过 `.part.json` 里已完成分片，下载 Range 续传 |
| `HTTP 4xx` | 3/2 | 令牌失效/无权限/参数错 | 4xx 不重试，已清理远端会话与断点；核对目标项目名与令牌 |
| `openi CLI 下载/上传失败` | 3 | CLI 未登录或目标不存在 | `openi login` 或改用 `OPENI_TRANSPORT=http` |
| 重复下载很慢 | 0 | 缓存被禁用或未命中 | 设置 `HIVE_OPENI_CACHE=<dir>`；看结果 `cache_hit` 字段 |
| Windows 下 pytest 报 `WinError 206` | — | 临时目录路径过长 | 设置 `TMP`/`TEMP` 为短路径（如 `G:\t`） |

排障顺序：`verify` → `show <id>` → `openi_backend.py probe --json` → 检查 `artifacts/<id>.json`
的 `state/backend/remote_ref/uploaded_at` → 看 `.part.json` 断点文件（上传）与缓存目录 meta。
