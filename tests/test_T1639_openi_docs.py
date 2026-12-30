"""T-1639：OpenI 数据集/模型接口文档 + examples/openi 样例静态检查。

钉住：
1. docs/OpenI-数据集模型接口.md 覆盖 数据集+模型、上传+下载、MCP/API/SDK/CLI 入口、
   环境变量与凭据管理（绝不入 git）、大小/分片/断点/限速/错误码/重试、与
   openi_backend.py 的字段映射，并标注“以所在环境版本为准”；
2. examples/openi/README.md 给假数据 manifest（hive.artifact/v1 数据集/模型指针、
   hive.artifact.handoff/v1 交接 JSON、dry-run plan），全部为假数据/占位符；
3. 两份文档均不含真实密钥/令牌形态串，示例 JSON 块可被 json.loads 解析且 schema 正确。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "OpenI-数据集模型接口.md"
EXAMPLES = ROOT / "examples" / "openi" / "README.md"

SECRET_PATTERNS = (
    r"ghp_[A-Za-z0-9]{20,}",
    r"sk-[A-Za-z0-9]{20,}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    r"OPENI_TOKEN\s*=\s*['\"]?[A-Za-z0-9_-]{16,}",
)


def _json_blocks(text: str) -> list:
    return re.findall(r"```json\s*\n(.*?)```", text, flags=re.S)


def test_openi_api_doc_covers_dataset_and_model_upload_download():
    assert DOC.is_file()
    s = DOC.read_text(encoding="utf-8")
    # 数据集 + 模型、上传 + 下载
    for kw in ("数据集", "模型", "上传", "下载", "datasets", "models",
               "upload-dataset", "download-dataset", "upload-model",
               "download-model", "openi://dataset/", "openi://model/",
               "remote_ref", "Range", "init", "chunk", "complete"):
        assert kw in s, kw
    # MCP / API / SDK / CLI 实际路径与参数
    for kw in ("MCP", "openi-bridge", "HTTP API", "SDK", "openi CLI",
               "openi dataset upload -f", "openi dataset download -f",
               "openi-beta", "openmind_hub", "repo_type=\"dataset\"",
               "get_data_path", "c2net.context"):
        assert kw in s, kw
    # 版本免责声明
    assert "以所在环境版本为准" in s


def test_openi_api_doc_env_credentials_and_security():
    s = DOC.read_text(encoding="utf-8")
    for kw in ("OPENI_TOKEN", "OPENI_API_BASE", "OPENI_DATASET_REPO",
               "OPENI_DATASET_CLUSTER", "OPENI_MODEL_REPO", "OPENI_TRANSPORT",
               "HIVE_OPENI_BACKEND", "HIVE_OPENI_FAKE_STORE",
               "HIVE_OPENI_CACHE", "绝不入 git", "绝不写入", "打码为 `***`",
               "token_present", "不落盘", "占位符"):
        assert kw in s, kw
    assert "实例令牌" not in s
    for pat in SECRET_PATTERNS:
        assert not re.search(pat, s), pat


def test_openi_api_doc_limits_errors_retry_and_field_mapping():
    s = DOC.read_text(encoding="utf-8")
    for kw in ("分片", "断点", ".part.json", "hive.openi.upload_checkpoint/v1",
               "hive.openi.cache/v1", "cache_hit", "限速", "退避",
               "--max-retries", "--timeout", "--backoff", "429", "413",
               "错误码", "重试", "checksum_mismatch", "missing_token",
               "http_error", "transport", "字段映射", "openi_backend.py",
               "upload_dataset", "download_dataset", "upload_model",
               "download_model", "probe()"):
        assert kw in s, kw
    assert "examples/openi/README.md" in s


def test_examples_readme_fake_manifests_are_valid_json():
    assert EXAMPLES.is_file()
    s = EXAMPLES.read_text(encoding="utf-8")
    for kw in ("假数据", "非真实", "OPENI_TOKEN", "OPENI_DATASET_REPO",
               "OPENI_MODEL_REPO", "HIVE_OPENI_BACKEND=fake",
               "artifact_relay_demo.py", "download-dataset", "download-model",
               "pull t-1641-dataset-synthetic-demo", "Bearer ***"):
        assert kw in s, kw
    for pat in SECRET_PATTERNS:
        assert not re.search(pat, s), pat
    blocks = [json.loads(b) for b in _json_blocks(s)]
    assert len(blocks) >= 4
    schemas = [b.get("schema") for b in blocks if isinstance(b, dict)]
    assert "hive.artifact/v1" in schemas
    assert "hive.artifact.handoff/v1" in schemas
    # 数据集 + 模型两种指针样例都存在
    kinds = [b.get("kind") for b in blocks
             if isinstance(b, dict) and b.get("schema") == "hive.artifact/v1"]
    assert "dataset" in kinds and "model" in kinds
    handoff = [b for b in blocks if isinstance(b, dict)
               and b.get("schema") == "hive.artifact.handoff/v1"][0]
    for key in ("artifact_id", "task", "kind", "name", "sha256", "size",
                "backend", "remote_ref", "download_cmd", "openi_url_info",
                "status"):
        assert key in handoff, key
    plan = [b for b in blocks if isinstance(b, dict)
            and b.get("action") == "upload_dataset"][0]
    assert plan["headers"]["Authorization"] == "Bearer ***"
    assert plan["token_present"] is True


def test_docs_consistent_with_backend_cli_names():
    s = (ROOT / "scripts" / "openi_backend.py").read_text(encoding="utf-8")
    for sub in ("probe", "upload-dataset", "download-dataset", "upload-model",
                "download-model", "cache-gc"):
        assert f'"{sub}"' in s, sub
    doc = DOC.read_text(encoding="utf-8")
    for sub in ("upload-dataset", "download-dataset", "upload-model",
                "download-model", "cache-gc"):
        assert f"openi_backend.py {sub}" in doc, sub
