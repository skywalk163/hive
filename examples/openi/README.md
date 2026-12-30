# examples/openi —— OpenI 数据集/模型 manifest 样例（全为假数据）

> 本目录**只有示例与占位符**：令牌/项目名/哈希均为假数据，不含任何真实凭据或真实用户数据。
> 接口说明见 `docs/OpenI-数据集模型接口.md`，操作手册见 `docs/大文件中转与OpenI.md`。

## 1. 环境变量（占位符，令牌绝不入 git）

```bash
export OPENI_TOKEN='<启智访问令牌，个人设置→应用令牌，只在内存使用>'
export OPENI_API_BASE='https://openi.pcl.ac.cn'
export OPENI_DATASET_REPO='demo-user/demo-datasets'     # 假项目名
export OPENI_MODEL_REPO='demo-user/demo-models'         # 假项目名
export HIVE_OPENI_CACHE="$HOME/.hive/openi_cache"       # 下载缓存（可设 off 禁用）
```

本地演练（无需任何真实凭据）：

```bash
export HIVE_OPENI_BACKEND=fake
export HIVE_OPENI_FAKE_STORE=/tmp/fake-openi-store
python scripts/artifact_relay_demo.py --size 1 --json
```

## 2. 假数据 manifest：数据集指针（`artifacts/t-1641-dataset-synthetic-demo.json`）

schema `hive.artifact/v1`（由 `artifact_relay.py add` 生成，字段含义见手册）：

```json
{
  "schema": "hive.artifact/v1",
  "id": "t-1641-dataset-synthetic-demo",
  "task": "T-1641",
  "kind": "dataset",
  "name": "synthetic-demo",
  "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "size": 1048576,
  "backend": "openi",
  "local_path": "/tmp/output/synthetic-demo.bin",
  "remote_ref": "openi://dataset/demo/datasets/synthetic-demo.bin",
  "remote_name": "demo/datasets",
  "state": "uploaded",
  "created_at": "2026-12-30T20:00:00+08:00",
  "expires_at": "2027-01-29T20:00:00+08:00",
  "mtime": "2026-12-30T19:59:00+08:00",
  "note": "假数据样例，非真实产物",
  "uploaded_at": "2026-12-30T20:01:00+08:00"
}
```

## 3. 假数据 manifest：模型指针（`artifacts/t-1637-model-demo-weights.json`）

```json
{
  "schema": "hive.artifact/v1",
  "id": "t-1637-model-demo-weights",
  "task": "T-1637",
  "kind": "model",
  "name": "demo-weights",
  "sha256": "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210",
  "size": 3145728,
  "backend": "openi",
  "local_path": "/tmp/output/model_SYN.pt",
  "remote_ref": "openi://model/demo-user/demo-models/model_SYN.pt",
  "remote_name": "demo-user/demo-models",
  "state": "uploaded",
  "created_at": "2026-12-30T20:00:00+08:00",
  "expires_at": null,
  "mtime": "2026-12-30T19:59:00+08:00",
  "note": "假数据样例，非真实权重",
  "uploaded_at": "2026-12-30T20:02:00+08:00"
}
```

## 4. 假数据交接 JSON（`hive.artifact.handoff/v1`，`relay --out handoff.json` 产物）

```json
{
  "schema": "hive.artifact.handoff/v1",
  "artifact_id": "t-1641-dataset-synthetic-demo",
  "task": "T-1641",
  "kind": "dataset",
  "name": "synthetic-demo",
  "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "size": 1048576,
  "backend": "openi",
  "remote_ref": "openi://dataset/demo/datasets/synthetic-demo.bin",
  "remote_name": "demo/datasets",
  "download_cmd": "python scripts/artifact_relay.py pull t-1641-dataset-synthetic-demo --dest <DIR> --backend openi",
  "openi_url_info": {
    "api_base": "https://openi.pcl.ac.cn",
    "kind": "dataset",
    "remote_name": "demo/datasets",
    "remote_ref": "openi://dataset/demo/datasets/synthetic-demo.bin"
  },
  "status": "uploaded",
  "steps": [
    {"step": "add", "ok": true, "detail": "..."},
    {"step": "stage", "ok": true, "detail": "..."},
    {"step": "push", "ok": true, "detail": "..."},
    {"step": "verify", "ok": true, "detail": "..."}
  ],
  "staging_dir": "/tmp/relay",
  "dry_run": false
}
```

## 5. 假数据上传计划（`openi_backend.py --dry-run --json` 的 plan 片段）

```json
{
  "action": "upload_dataset",
  "transport": "http",
  "local_path": "/tmp/output/synthetic-demo.bin",
  "filename": "synthetic-demo.bin",
  "target": "demo/datasets",
  "remote_ref": "openi://dataset/demo/datasets/synthetic-demo.bin",
  "size": 1048576,
  "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "chunk_size": 4194304,
  "api_base": "https://openi.pcl.ac.cn",
  "meta": {"note": "假数据样例"},
  "headers": {"Authorization": "Bearer ***"},
  "token_present": true
}
```

## 6. 下载示例（推理环境侧）

```bash
# 按 remote_ref 直接下载并强校验（sha256/size 取自上面 manifest）
python scripts/openi_backend.py download-dataset \
  openi://dataset/demo/datasets/synthetic-demo.bin \
  --dest /tmp/dataset \
  --sha256 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef \
  --size 1048576 --json

python scripts/openi_backend.py download-model \
  openi://model/demo-user/demo-models/model_SYN.pt \
  --dest /tmp/model --sha256 fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210 --json

# 或按交接 JSON 的 artifact_id 拉回（协调仓里存在对应 artifacts/<id>.json）
python scripts/artifact_relay.py --root /path/to/hive pull t-1641-dataset-synthetic-demo \
  --dest /tmp/dataset --backend openi --json
```

> 提醒：上面所有哈希都是为演示拼出来的假哈希，对应文件不存在于任何真实平台；
> 真实使用时请以 `add/relay` 现场计算出的 sha256 与自己的 placeholder 令牌为准。
