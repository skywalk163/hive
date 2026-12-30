"""T-1640：大文件中转手册 docs/大文件中转与OpenI.md 静态口径检查。

钉住：
1. 何时不进 git（阈值 1 MiB + 二进制/数据集/模型权重 + 密钥永不登记）；
2. 指针生命周期覆盖 add/stage/relay/push/pull/verify/prune/gc 命令；
3. SCNet→OpenI 完整剧本：SCNet 生成→relay/push→交接 JSON→OpenI 推理环境 pull/download；
4. 引用 docs/OpenI-数据集模型接口.md（MCP/API/CLI 入口）；
5. 安全与清理章节（OPENI_TOKEN 只走环境变量、不落盘、不直连 gitea）、常见错误排障表；
6. 不含真实密钥/令牌形态串；文档命令与 scripts/artifact_relay.py 实际子命令一致。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "大文件中转与OpenI.md"
RELAY = ROOT / "scripts" / "artifact_relay.py"
OPENI = ROOT / "scripts" / "openi_backend.py"


def _doc() -> str:
    return DOC.read_text(encoding="utf-8")


def test_doc_exists_and_has_required_sections():
    assert DOC.is_file()
    s = _doc()
    assert len(s) > 2500
    for heading in ("什么时候不进 git", "artifact 指针生命周期",
                    "SCNet → OpenI 完整剧本", "安全与清理", "常见错误与排障"):
        assert heading in s, heading
    assert s.count("```") >= 8  # 至少 4 段可照抄的命令块


def test_threshold_and_not_in_git_rules():
    s = _doc()
    for kw in ("不进 git", "1 MiB", "二进制", "数据集", "模型权重", "指针",
               "hive.artifact/v1", "永远不进 git", "密钥"):
        assert kw in s, kw


def test_lifecycle_commands_cover_all_subcommands():
    s = _doc()
    for kw in ("add ", "stage ", "fetch ", "push ", "pull ", "verify",
               "relay ", "prune ", "gc --dir", "--resume", "--dry-run",
               "--apply", "--max-age-days", "--chunk-size",
               "hive.artifact.handoff/v1"):
        assert kw in s, kw
    # 文档提到的子命令在实现里真实存在
    impl = RELAY.read_text(encoding="utf-8")
    for sub in ("add", "list", "show", "verify", "stage", "fetch", "push",
                "pull", "prune", "gc", "relay"):
        assert f'"{sub}"' in impl, sub


def test_scnet_to_openi_playbook_complete():
    s = _doc()
    for kw in ("SCNet", "OpenI 推理环境", "OPENI_TOKEN",
               "OPENI_API_BASE", "OPENI_DATASET_REPO", "OPENI_MODEL_REPO",
               "OPENI_TRANSPORT", "openi_backend.py probe",
               "openi_backend.py upload-dataset", "openi_backend.py upload-model",
               "openi_backend.py download-dataset", "openi_backend.py download-model",
               "--out /tmp/output/handoff.json", "download_cmd",
               "cache_hit", "openi://dataset/", "openi://model/"):
        assert kw in s, kw
    # 重试/超时/断点/缓存口径
    for kw in ("--max-retries", "--timeout", "--backoff", ".part.json",
               "Range", "--chunk-size 4194304"):
        assert kw in s, kw


def test_openi_interface_doc_reference_and_security_section():
    s = _doc()
    assert "docs/OpenI-数据集模型接口.md" in s
    for kw in ("只走环境变量", "不落盘", "不直连 hive / 内网 gitea",
               "打码为 `***`", "非本工具标记文件不动", "拒绝清理仓库根",
               "TMP/TEMP"):
        assert kw in s, kw
    # 常见错误排障表：退出码与关键报错
    for kw in ("退出码", "exit 1", "exit 2", "exit 3", "缺少环境变量 OPENI_TOKEN",
               "校验失败", "WinError 206"):
        assert kw in s, kw


def test_doc_secret_hygiene():
    s = _doc()
    for pat in (r"ghp_[A-Za-z0-9]{20,}", r"sk-[A-Za-z0-9]{20,}",
                r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
                r"OPENI_TOKEN\s*=\s*['\"]?[A-Za-z0-9_-]{16,}"):
        assert not re.search(pat, s), pat
    # 文档中的凭据示例必须写成占位符
    assert "OPENI_TOKEN='<" in s
