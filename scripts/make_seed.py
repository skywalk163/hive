#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""干净种子构建：scripts/make_seed.py（T-1607）。

把当前 hive 系统仓收集成一个「只含系统代码/模板/测试、不含维护者 live 运行数据」
的干净 seed 目录或 zip，并生成 seed-manifest.json（文件列表 + sha256 + 大小 + 工具版本）。

用法：
    python scripts/make_seed.py --out <dir|zip> [--format dir|zip] [--verify] [--json]

排除口径：
* ``tasks/results/inbox/drafts/discovery/plans/contracts/tenants/proofs/agents``
  下只保留模板（``_template.md`` / ``*_template.md``）与 ``.gitkeep``，其余 live 文件全部排除；
* ``.git``、``.hive``、``__pycache__``、``.pytest_cache``、``node_modules`` 等缓存/运行目录；
* 常见密钥/token 文件：``.env``、``.env.*``、``*.key``、``*.pem``、``*.p12``、``id_rsa*``、
  ``config.json``；
* 输出可复现：文件按 posix 路径排序，manifest 不含墙钟时间，zip 成员时间固定为 1980-01-01。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

MANIFEST_NAME = "seed-manifest.json"
MANIFEST_SCHEMA = "hive.seed.manifest/v1"

LIVE_DATA_DIRS = (
    "tasks",
    "results",
    "inbox",
    "drafts",
    "discovery",
    "plans",
    "contracts",
    "tenants",
    "proofs",
    "agents",
)

EXCLUDE_DIR_NAMES = {
    ".git", ".hive", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", "node_modules", ".idea", ".vscode", "temp",
    ".box-agent-scratch",
}

EXCLUDE_FILE_NAMES = {
    ".DS_Store", "Thumbs.db", "config.json", "id_rsa", "id_ed25519", ".git",
}

EXCLUDE_FILE_SUFFIXES = (
    ".pyc", ".pyo", ".log", ".pem", ".key", ".p12", ".pfx",
)

SECRET_NAME_RE = re.compile(
    r"^(?:\.env(?:\..+)?|id_rsa.*|id_ed25519.*|.*\.(?:key|pem|p12|pfx))$", re.I)

SECRET_CONTENT_PATTERNS = [
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("openai_sk", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("aws_akid", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
]

LIVE_CARD_RE = re.compile(r"^T-\d{4,}\.md$")

TEXT_SUFFIXES = {
    ".py", ".md", ".txt", ".json", ".yml", ".yaml", ".sh", ".ps1", ".psm1",
    ".cmd", ".bat", ".toml", ".cfg", ".ini", ".js", ".ts", ".html", ".css",
    ".csv", ".xml", ".service", ".conf", ".example", "",
}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_excluded_name(name: str) -> bool:
    if name in EXCLUDE_FILE_NAMES:
        return True
    if name.startswith(".env"):
        return True
    if name.startswith("id_rsa") or name.startswith("id_ed25519"):
        return True
    if SECRET_NAME_RE.match(name):
        return True
    return name.endswith(EXCLUDE_FILE_SUFFIXES)


def _is_preserved_in_live_dir(name: str) -> bool:
    return name == ".gitkeep" or name == "_template.md" or name.endswith("_template.md")


def _hive_version(repo: Path) -> str:
    try:
        text = (repo / "hive.py").read_text(encoding="utf-8", errors="replace")
        m = re.search(r'^VERSION\s*=\s*"([^"]+)"', text, re.M)
        if m:
            return m.group(1)
    except OSError:
        pass
    return "unknown"


def iter_seed_files(repo: Path) -> list[Path]:
    """返回要收进 seed 的文件（相对 repo 的 posix 路径，已排序）。"""
    repo = Path(repo).resolve()
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(repo, followlinks=False):
        dp = Path(dirpath)
        rel_dir = dp.relative_to(repo)
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in EXCLUDE_DIR_NAMES and not d.startswith(".hive")
        )
        in_live_dir = bool(rel_dir.parts) and rel_dir.parts[0] in LIVE_DATA_DIRS
        for fn in sorted(filenames):
            p = dp / fn
            if p.is_symlink():
                continue
            if _is_excluded_name(fn):
                continue
            if in_live_dir and not _is_preserved_in_live_dir(fn):
                continue
            out.append(p.relative_to(repo).as_posix())
    out.sort()
    return [Path(x) for x in out]


def build_manifest(repo: Path, files: list[Path], version: str) -> dict:
    entries = []
    total = 0
    for rel in files:
        data = (repo / rel).read_bytes()
        total += len(data)
        entries.append({
            "path": rel.as_posix(),
            "sha256": _sha256_bytes(data),
            "size": len(data),
        })
    return {
        "schema": MANIFEST_SCHEMA,
        "tool": "scripts/make_seed.py",
        "hive_version": version,
        "python_version": platform.python_version(),
        "total_files": len(entries),
        "total_bytes": total,
        "files": entries,
    }


def _safe_clear_dir(d: Path) -> None:
    if d.exists():
        shutil.rmtree(d)


def _looks_like_seed_dir(d: Path) -> bool:
    return d.is_dir() and (d / MANIFEST_NAME).is_file()


def _stage_seed(repo: Path, stage: Path) -> tuple[dict, list[str]]:
    repo = Path(repo).resolve()
    version = _hive_version(repo)
    files = iter_seed_files(repo)
    stage.mkdir(parents=True, exist_ok=True)
    for rel in files:
        dst = stage / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repo / rel, dst)
    # 确保空的数据目录存在（带 .gitkeep），新用户 init 后结构完整
    for dname in LIVE_DATA_DIRS:
        d = stage / dname
        d.mkdir(parents=True, exist_ok=True)
        gk = d / ".gitkeep"
        if not gk.exists():
            gk.write_text("", encoding="utf-8")
    manifest = build_manifest(stage, files, version)
    # 把自动补的 .gitkeep 也纳入 manifest（如果原本不在 files 中）
    manifest_files = [e["path"] for e in manifest["files"]]
    changed = False
    for dname in LIVE_DATA_DIRS:
        rel = f"{dname}/.gitkeep"
        if (stage / rel).exists() and rel not in manifest_files:
            data = (stage / rel).read_bytes()
            manifest["files"].append({
                "path": rel, "sha256": _sha256_bytes(data), "size": len(data)})
            manifest["total_files"] += 1
            manifest["total_bytes"] += len(data)
            changed = True
    if changed:
        manifest["files"].sort(key=lambda e: e["path"])
    (stage / MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8", newline="\n")
    return manifest, [e["path"] for e in manifest["files"]]


def verify_seed(seed_dir: Path) -> list[dict]:
    """递归校验 seed 目录：manifest 完整、无 live 任务卡/运行数据、无密钥泄漏。

    返回 issues 列表（空 = 通过）；issue 不回显命中明文。
    """
    seed_dir = Path(seed_dir)
    issues: list[dict] = []
    manifest_p = seed_dir / MANIFEST_NAME
    if not manifest_p.is_file():
        issues.append({"path": MANIFEST_NAME, "code": "manifest_missing",
                       "detail": "seed-manifest.json 不存在"})
        return issues
    try:
        manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        issues.append({"path": MANIFEST_NAME, "code": "manifest_invalid",
                       "detail": f"manifest 无法解析: {exc.__class__.__name__}"})
        return issues

    listed: dict[str, dict] = {}
    for e in manifest.get("files") or []:
        if isinstance(e, dict) and e.get("path"):
            listed[e["path"]] = e
    actual: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(seed_dir, followlinks=False):
        dp = Path(dirpath)
        for fn in filenames:
            rel = (dp / fn).relative_to(seed_dir).as_posix()
            if rel == MANIFEST_NAME:
                continue
            actual.add(rel)
    # 1) manifest 与磁盘一致
    for rel, e in listed.items():
        p = seed_dir / rel
        if not p.is_file():
            issues.append({"path": rel, "code": "manifest_missing_file",
                           "detail": "manifest 列出的文件缺失"})
            continue
        data = p.read_bytes()
        if _sha256_bytes(data) != e.get("sha256"):
            issues.append({"path": rel, "code": "manifest_sha_mismatch",
                           "detail": "sha256 与 manifest 不一致"})
    for rel in sorted(actual - set(listed)):
        issues.append({"path": rel, "code": "unlisted_file",
                       "detail": "seed 中存在 manifest 未登记的文件"})

    # 2) 文件级检查：live 任务卡 / 数据目录残留 / 密钥文件名 / 内容模式
    for rel in sorted(actual):
        p = seed_dir / rel
        name = p.name
        parts = Path(rel).parts
        # examples/ docs/ tests/ 下的 T-xxxx.md 是文档示例（如 examples/fde-pilot），不算 live 卡
        is_example_area = bool(parts) and parts[0] in ("examples", "docs", "tests")
        if LIVE_CARD_RE.match(name) and not is_example_area:
            issues.append({"path": rel, "code": "live_task_card",
                           "detail": f"发现 live 任务卡文件名（{name}）"})
        if parts and parts[0] in LIVE_DATA_DIRS and not _is_preserved_in_live_dir(name):
            issues.append({"path": rel, "code": "live_data_file",
                           "detail": f"数据目录 {parts[0]}/ 中存在非模板文件"})
        if SECRET_NAME_RE.match(name):
            issues.append({"path": rel, "code": "secret_filename",
                           "detail": f"疑似密钥/token 文件名（{name}）"})
            continue
        suf = p.suffix.lower()
        if suf not in TEXT_SUFFIXES and len(parts) > 1:
            continue
        try:
            if p.stat().st_size > 1_000_000:
                continue
            text = p.read_text(encoding="utf-8", errors="strict")
        except (OSError, UnicodeDecodeError):
            continue
        for code, pat in SECRET_CONTENT_PATTERNS:
            m = pat.search(text)
            if m:
                issues.append({"path": rel, "code": f"secret_content:{code}",
                               "detail": "正文疑似密钥/token（已隐藏命中值）"})
                break
    return issues


def _zip_seed(stage: Path, zip_path: Path) -> None:
    zip_path = Path(zip_path)
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    if zip_path.exists():
        zip_path.unlink()
    items = sorted(
        p for p in stage.rglob("*") if p.is_file()
    )
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in items:
            rel = p.relative_to(stage).as_posix()
            zi = zipfile.ZipInfo(rel, date_time=(1980, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = 0o644 << 16
            zf.writestr(zi, p.read_bytes())


def _finalize_dir(stage: Path, out: Path) -> None:
    out = Path(out)
    if out.exists():
        if out.is_file():
            raise SystemExit(f"错误: 输出路径是文件：{out}")
        if _looks_like_seed_dir(out):
            shutil.rmtree(out)
        elif any(out.iterdir()):
            raise SystemExit(
                f"错误: 输出目录非空且不是旧 seed 产物（无 {MANIFEST_NAME}），拒绝覆盖：{out}")
        else:
            out.rmdir()
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(stage), str(out))


def build_seed(repo: Path, out: Path, fmt: str = "dir", verify: bool = True) -> dict:
    repo = Path(repo).resolve()
    out = Path(out).resolve()
    tmp = Path(tempfile.mkdtemp(prefix="hive-seed-"))
    stage = tmp / "stage"
    try:
        manifest, paths = _stage_seed(repo, stage)
        issues = verify_seed(stage) if verify else []
        result = {
            "ok": not issues,
            "out": str(out),
            "format": fmt,
            "hive_version": manifest.get("hive_version"),
            "total_files": manifest.get("total_files"),
            "total_bytes": manifest.get("total_bytes"),
            "verify": {"ran": bool(verify), "ok": not issues, "issues": issues},
            "manifest": f"{out / MANIFEST_NAME if fmt == 'dir' else MANIFEST_NAME}",
        }
        if verify and issues:
            result["ok"] = False
            return result
        if fmt == "zip":
            _zip_seed(stage, out)
        else:
            _finalize_dir(stage, out)
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="构建干净 hive seed（目录或 zip）")
    ap.add_argument("--repo", default=str(Path(__file__).resolve().parents[1]),
                    help="hive 系统仓根目录（默认脚本所在仓）")
    ap.add_argument("--out", required=True, help="输出目录或 zip 路径")
    ap.add_argument("--format", choices=["dir", "zip"], default=None,
                    help="输出形态（默认按 --out 后缀：.zip → zip，否则 dir）")
    ap.add_argument("--verify", action="store_true",
                    help="构建后递归校验：manifest 一致、无 live 任务卡、无密钥泄漏")
    ap.add_argument("--json", action="store_true", help="输出 JSON 摘要")
    args = ap.parse_args(argv)
    out = Path(args.out)
    fmt = args.format or ("zip" if out.suffix.lower() == ".zip" else "dir")
    result = build_seed(Path(args.repo), out, fmt=fmt, verify=args.verify)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"seed 构建{'成功' if result['ok'] else '失败'}: {result['out']} "
              f"({result['format']}, files={result['total_files']}, bytes={result['total_bytes']})")
        v = result.get("verify") or {}
        if v.get("ran"):
            print(f"verify: {'OK' if v['ok'] else 'FAIL'}（issues={len(v.get('issues') or [])}）")
        for it in (v.get("issues") or []):
            print(f"  [{it['code']}] {it['path']}: {it['detail']}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
