# OpenI 数据集/模型接口契约（调研笔记，T-1639）

> 本文档记录启智（OpenI，`openi.pcl.ac.cn`）数据集与模型**上传 / 下载 / 查询远程引用**
> 的可用路径（MCP 工具、`openi` CLI、SDK、HTTP API）及其参数、限制与排障口径，
> 并给出与 `scripts/openi_backend.py` 适配层的字段映射。
>
> **重要提示**：平台接口与工具版本会迭代，所有端点/参数/大小限制**以所在环境版本为准**；
> 本文与 `openi_backend.py` 的 HTTP 端点均可通过 `OPENI_API_BASE` 等环境变量覆盖，上线前请先
> `python scripts/openi_backend.py probe --json` 并用 `--dry-run` 核对计划。
> 样例数据见 `examples/openi/README.md`（全部为假数据，不含真实令牌）。

## 1. 入口总览

| 通道 | 适用 | 数据集 | 模型 | 说明 |
|---|---|---|---|---|
| `openi` CLI（PyPI `openi-beta`） | 本机 / 云脑任务 | 上传、下载 | —（仅登录/whoami） | `openi dataset upload/download -f -r -c [-p]` |
| `openi-bridge` MCP（环境已安装时） | 推理环境里的 Agent | 上传、下载 | 上传、下载 | MCP 工具调用，参数以环境版本为准；`probe --json` 的 `cli.openi_bridge` 报告可用性 |
| `openmind_hub` Client（`pip install openmind_hub[openi]`） | 本机 Python | 上传目录/下载 zip | 创建仓库/上传/下载 | 启智社区适配 `repo_id="user/project"` 或 `"user/project/model"`，数据集 `repo_type="dataset"` |
| 云脑任务内 SDK（`openi` / `c2net`） | 训练/推理任务容器内 | 取数据集路径 | 取预训练模型路径 | `openi.path.get_data_path()`、`c2net.context.prepare()`、`upload_output()` 等 |
| HTTP API（本仓 `openi_backend.py` 适配协议） | 任何有 `OPENI_TOKEN` 的环境 | 分片 init/chunk/complete + Range 下载 | 同左（`/models/...`） | `OPENI_TRANSPORT=http`；`init → chunk PUT → complete`、`GET files/<name>` + `Range` |
| `scripts/artifact_relay.py` | 协调仓指针登记 + 搬运 | `add/stage/push/pull/verify/relay/gc` | 同左（`--kind model`） | remote_ref 统一 `openi://<dataset|model>/<target>/<filename>` |

## 2. `openi` CLI（openi-beta）

安装：`pip install openi-beta`（Python ≥ 3.6）；登录：`openi login`（从
`https://openi.pcl.ac.cn/user/settings/applications` 复制令牌；`openi whoami` 查看当前用户；
`openi logout` 退出并删除本机令牌文件）。

```bash
# 数据集上传（-f 文件 / -r 项目 user/project / -c 算力集群 gpu|npu|...）
openi dataset upload -f local_dir/my_data.zip -r user1/repo1 -c gpu

# 数据集下载（-f 数据集文件名 / -r 项目 / -c 集群 / -p 落盘目录）
openi dataset download -f my_data.zip -r user1/repo -c gpu -p local_dir/
```

- 本仓适配：`OPENI_TRANSPORT=cli`（或 `auto` 且本机检测到 `openi` 且未注入 HTTP client）时，
  `openi_backend.py` 用上表命令上传/下载数据集；`OPENI_DATASET_CLUSTER` 映射 `-c`（缺省 `gpu`）。
- CLI 的模型支持有限：模型上传/下载走 HTTP 或 `openmind_hub`（见 §3/§4）。
- 共享/外网环境安全提示：`openi login` 会把令牌持久化到本机用户目录；在共享机器或外网推理环境里
  优先使用环境变量 `OPENI_TOKEN` + HTTP 传输，避免落盘令牌。

## 3. `openmind_hub` Client（启智社区适配）

```bash
pip install openmind_hub[openi]
```

- 模型：`repo_id="user/project"` 指向该项目下名为 `project` 的模型仓库；`repo_id="user/project/model"`
  指向该项目下 `model` 仓库。支持 `create_repo` / `create_commit` / `create_branch` /
  `upload_folder` / `om_hub_download` / `snapshot_download` / `http_get`。
- 数据集：数据集是项目下的一个个压缩包；上传/下载需 `repo_type="dataset"`，
  `repo_id="user/project", filename="test.zip"`；`upload_folder` 到数据集会自动压缩成 zip；
  下载需指定 `cluster="gpu"` 或 `"npu"`（缺省 `npu`），且不支持整仓下载数据集。

## 4. 云脑 / 推理任务内 SDK

```python
# 训练/推理容器内取路径（GPU/GCU 任务）
from openi.path import (get_code_path, get_data_path, get_pretrain_model_path,
                        get_output_path, push_output_to_openi)
# 智算/NPU 任务（把平台数据集/预训练模型拷进容器、把输出回传）
from openi.cloudbrain import (openi_multidataset_to_env, c2net_multidataset_to_env,
                              pretrain_to_env, env_to_openi)
# 云脑二 / 智算集群
from c2net.context import prepare, upload_output
ctx = prepare()          # ctx.code_path / ctx.dataset_path / ctx.pretrain_model_path / ctx.output_path
upload_output()          # 仅训练任务可回传
```

推理环境（如 C500）要拉取外部生成的大文件，除了任务内挂载，也可以用 §5 的 HTTP/CLI 方式下载到
本地缓存再喂给评测脚本（见 `docs/大文件中转与OpenI.md`）。

## 5. HTTP API（`openi_backend.py` 适配协议）

认证：所有请求带 `Authorization: Bearer $OPENI_TOKEN`（令牌只在内存，不落盘/不打印）。
基地址：`OPENI_API_BASE`（缺省 `https://openi.pcl.ac.cn`）。`<kind>` = `datasets` | `models`。

| 步骤 | 方法与路径 | 请求要点 | 响应要点 |
|---|---|---|---|
| 上传初始化 | `POST /api/v1/<kind>/<target>/upload/init` | JSON `{filename, size, sha256, chunk_size, meta}` | `{upload_id}` |
| 上传分片 | `PUT /api/v1/<kind>/<target>/upload/<upload_id>/chunk/<idx>` | 原始字节流（每片 ≤ chunk_size），头 `X-Chunk-SHA256` | 2xx 即成功 |
| 完成确认 | `POST /api/v1/<kind>/<target>/upload/<upload_id>/complete` | JSON `{sha256, size, chunks, completed_chunks}` | `{remote_ref}`（缺省用 `openi://` 规则生成） |
| 中止会话 | `DELETE /api/v1/<kind>/<target>/upload/<upload_id>` | 非重试 4xx 失败时尽力清理 | 2xx |
| 列/查文件信息 | `GET /api/v1/<kind>/<target>/files/<filename>/meta`（如平台提供） | — | `{sha256, size}`（以环境版本为准） |
| 下载 | `GET /api/v1/<kind>/<target>/files/<filename>` + `Range: bytes=<start>-<end>` | 期望 sha256/size 由调用方给出并强校验 | `206` 部分内容 / `200` 整文件 / `416` 已到尾部 |

**remote_ref 规则**：`openi://<dataset|model>/<target>/<filename>`
（如 `openi://dataset/skywalk163/hive-artifacts/syn25.zip`、
`openi://model/skywalk163/light-prism-30/model_SYN.pt`）。

> 若所在环境的平台 REST 路径与上表不同：端点集中由 `OpenIBackend._api_url()` 生成，基地址用
> `OPENI_API_BASE` 覆盖；或改用 `OPENI_TRANSPORT=cli`（`openi` CLI）/ `openi-bridge` MCP 上传下载。
> 适配层不硬编码任何真实令牌与私有地址。

## 6. 环境变量与凭据管理（绝不入 git）

| 变量 | 作用 | 缺省 |
|---|---|---|
| `OPENI_TOKEN` | 启智访问令牌（**唯一凭据来源**，只在内存） | 无（缺失报 exit 2 并提示变量名） |
| `OPENI_API_BASE` | 平台地址 | `https://openi.pcl.ac.cn` |
| `OPENI_DATASET_REPO`（别名 `OPENI_DATASET_ID`） | 数据集目标项目 `user/project` | 空（可在 `--dataset-name` 给） |
| `OPENI_DATASET_NAME` | 缺省数据集名 | 空 |
| `OPENI_DATASET_CLUSTER` | openi CLI `-c` 集群 | `gpu` |
| `OPENI_MODEL_REPO`（别名 `OPENI_MODEL_ID`） | 模型仓库 `user/project` 或 `user/project/model` | 空 |
| `OPENI_MODEL_NAME` | 缺省模型名 | 空 |
| `OPENI_TRANSPORT` | `auto` / `http` / `cli` | `auto` |
| `HIVE_OPENI_BACKEND` | `fake` 时走本地假 OpenI（演练/测试，无凭据） | 空（真实 OpenI） |
| `HIVE_OPENI_FAKE_STORE` | fake 后端本地仓库目录 | `~/.hive/openi_fake_store` |
| `HIVE_OPENI_CACHE` | 下载缓存目录；`off/none/0/false/disabled` 禁用 | `~/.hive/openi_cache`（pytest 未显式指定时自动禁用） |

凭据管理红线：

- 令牌只从 `OPENI_TOKEN` 读取，**绝不写入 git、文档、脚本、日志、错误信息、交接 JSON、缓存 meta**；
  错误/HTTP 响应文本统一经 `redact_secret` 打码为 `***`；`probe` 只报 `token_present: true/false`。
- 文档/示例中的令牌一律写成占位符（`<启智访问令牌>`），`.env*` 不入库（见 `.gitignore`）。
- 不把令牌放进命令行参数或 URL query；不在共享机器 `openi login` 持久化令牌。
- 外网 Agent 不直连 hive / 内网 gitea，只经 hiveteam 网关交指针与交接 JSON。

## 7. 大小 / 分片 / 断点 / 限速 / 错误码 / 重试建议

- **分片**：HTTP 上传按 `--chunk-size` 分片（缺省 4 MiB，可调小便于弱网重试）；每片带 `X-Chunk-SHA256`。
- **断点（上传）**：`<本地文件>.part.json`（schema `hive.openi.upload_checkpoint/v1`，含
  `upload_id/completed_chunks/last_error`）；可重试失败保留断点、重跑跳过已完成分片并复用
  `upload_id`；非重试 4xx 不重试并尽力 `DELETE` 远端会话、删除断点。
- **断点（下载）**：`Range: bytes=offset-end` 分块续传，短读/超时从已收字节继续；重试耗尽或
  sha256/size 校验失败会清理半截 `.part` 临时文件。
- **缓存**：下载写 `HIVE_OPENI_CACHE`（键 `sha256(backend+remote_ref+sha256)[:32]`，
  `<key>.bin` + `<key>.meta.json` schema `hive.openi.cache/v1`）；命中校验通过直接复制并返回
  `cache_hit=true`；篡改/坏 meta 失效重下；远端版本变（sha 变）旧条目自动清除；
  `openi_backend.py cache-gc --max-age-days 30 --apply` 清理超龄缓存。
- **限速与退避**：HTTP 5xx / 429 与网络超时按指数退避重试：`delay = backoff × 2^(n-1)`，
  缺省 `--max-retries 3`、`--timeout 60`、`--backoff 0.5`；避免多线程并发上传同一账号。
- **大小限制**：平台对单数据集 zip/模型文件可能有大小与配额限制（以页面/报错为准）；超限时
  拆分数据集压缩包或按片上传；本工具内存占用受 `--chunk-size` 约束（流式分块读写）。
- **错误码与建议**（`openi_backend.py` / `artifact_relay.py`）：

| 情形 | 错误码/退出码 | 是否重试 | 建议 |
|---|---|---|---|
| 缺 `OPENI_TOKEN` | `missing_token` / exit 2 | 否 | `export OPENI_TOKEN=...` 后重跑；先 `probe --json` |
| 参数/配置错（缺目标、非法 chunk 等） | `bad_args`/`missing_config` / exit 2 | 否 | 核对命令、`OPENI_DATASET_REPO`/`OPENI_MODEL_REPO` |
| 校验不一致（sha256/size） | `checksum_mismatch` / exit 1 | 否（需重下/修源） | 清理坏缓存/半截文件后重试，核对指针 sha256 |
| HTTP 400 / 401 / 403 / 404 / 409 | `http_error` | 否（4xx 不重试） | 检查令牌有效性、权限、目标名与文件名 |
| HTTP 413（文件过大） | `http_error` | 否 | 拆分数据集/模型文件，或改用平台支持的大文件上传 |
| HTTP 429（限流） | `http_error`(retryable) | 是（指数退避） | 降低并发、增大 `--backoff` |
| HTTP 5xx / 网络超时 | `transport`/`http_error`(retryable) / exit 3 | 是 | 重跑自动续传（上传跳过已完成分片、下载 Range 续传） |
| 远端对象不存在（fake/404） | `not_found` / exit 3 | 否 | 核对 remote_ref 与目标项目 |

## 8. 与 `scripts/openi_backend.py` 的字段映射

| 概念 | `openi_backend.py` 字段/签名 | `hive.artifact/v1` 指针字段 | `hive.artifact.handoff/v1` 字段 |
|---|---|---|---|
| 令牌 | `OpenIConfig.token`（仅内存，`token_present` 暴露布尔） | —（不落盘） | —（不出现） |
| 平台地址 | `OpenIConfig.api_base` | — | `openi_url_info.api_base` |
| 数据集目标 | `upload_dataset(local_path, dataset_name, meta)` / `OPENI_DATASET_REPO` | `name`（或 `remote_name`） | `openi_url_info.remote_name` |
| 模型目标 | `upload_model(local_path, model_name, meta)` / `OPENI_MODEL_REPO` | `name`（或 `remote_name`） | `openi_url_info.remote_name` |
| 远端引用 | 返回值 `remote_ref`（`openi://<dataset|model>/<target>/<filename>`） | `remote_ref` | `remote_ref` |
| 远端文件名 | 取自 `local_path` 的 basename 或 remote_ref 末段 | `remote_name` | `openi_url_info.remote_name` |
| 内容校验 | `expected_sha256`、`expected_size` 入参 / `download_*` 返回 `sha256,bytes,verified` | `sha256`、`size` | `sha256`、`size` |
| 下载缓存 | `cache_hit`（`HIVE_OPENI_CACHE`） | — | —（`pull` 结果里体现） |
| 传输通道 | `OpenIConfig.transport`（`auto|http|cli`）、`HIVE_OPENI_BACKEND=fake` | `backend: local|openi`、`state: local|uploaded|expired` | `backend`（`openi`）、`status`（`uploaded|dry_run|failed`） |
| 交接命令 | `download_dataset/download_model` | — | `download_cmd`（`artifact_relay.py pull <id> --dest <DIR> --backend openi`） |

函数签名（`scripts/openi_backend.py`）：

```python
upload_dataset(local_path, dataset_name=None, meta=None) -> remote_ref
download_dataset(remote_ref, dest, expected_sha256=None, expected_size=None) -> dict
upload_model(local_path, model_name=None, meta=None) -> remote_ref
download_model(remote_ref, dest, expected_sha256=None, expected_size=None) -> dict
probe() -> dict   # {schema, backend, ok, transport, token_present, api_base, cli:{openi,openi_bridge}, datasets, models}
```

CLI：

```bash
python scripts/openi_backend.py probe [--json]
python scripts/openi_backend.py upload-dataset <file> [--name skywalk163/hive-artifacts] [--dry-run] [--json]
python scripts/openi_backend.py download-dataset <remote_ref> --dest DIR [--sha256 ...] [--size N] [--json]
python scripts/openi_backend.py upload-model <file> [--name skywalk163/light-prism-30] [--dry-run] [--json]
python scripts/openi_backend.py download-model <remote_ref> --dest DIR [--sha256 ...] [--json]
python scripts/openi_backend.py cache-gc [--max-age-days 30] [--apply] [--json]
# 通用：--chunk-size N --max-retries N --timeout SEC --backoff SEC --dry-run --json
```
