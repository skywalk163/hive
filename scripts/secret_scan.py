#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工作区密钥扫描：scripts/secret_scan.py（T-1644）。

用法：
    python scripts/secret_scan.py [--path DIR|FILE] [--json] [--strict]

在交付、构建 seed、提交外部包之前扫描工作区文本，发现 token / 私钥 / 明显
密码赋值等凭据泄漏风险。输出脱敏（只显示前 4 后 4 或 sha256 短哈希），
绝不回显命中明文。

输出 schema ``hive.secret.scan/v1``：
    {"schema": "hive.secret.scan/v1", "ok": bool, "strict": bool,
     "checked": int, "errors": int, "warnings": int,
     "skipped_demo_key": ["proofs/pilot-demo.key"],
     "issues": [{"path", "line", "code", "severity", "preview", "detail"}]}

退出码：有 error → 1；``--strict`` 下 warning 也算失败 → 1；路径不存在 → 2。
明确排除 ``proofs/pilot-demo.key`` 等演示非敏感 key，仅记入 ``skipped_demo_key``。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

SCHEMA = "hive.secret.scan/v1"

SKIP_DIRS = {
    ".git", ".hg", ".svn", ".hive", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".idea", ".vscode", "node_modules",
    ".box-agent-scratch", "temp", ".venv", "venv", "dist", "build",
    ".tox", ".eggs",
}
SKIP_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".pdf",
    ".zip", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".tar", ".bundle",
    ".pyc", ".pyo", ".so", ".dll", ".dylib", ".exe", ".bin", ".o", ".a",
    ".whl", ".egg", ".class", ".jar", ".mp3", ".mp4", ".mov", ".woff",
    ".woff2", ".ttf", ".otf", ".eot", ".sqlite", ".db",
}
MAX_FILE_BYTES = 1024 * 1024
TEXT_HEAD_BYTES = 4096

DEMO_KEY_REL = "proofs/pilot-demo.key"
SECRET_FILE_RE = re.compile(
    r"^(?:\.env(?:\..+)?|id_rsa.*|id_ed25519.*|.*\.(?:key|pem|p12|pfx|keystore))$",
    re.I)

# 明确泄漏的硬凭据（error）
HARD_PATTERNS = [
    ("private_key_block",
     re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("github_token",
     re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("github_pat",
     re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("openai_sk",
     re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("openi_token",
     re.compile(r"(?i)\b(?:openi|scnet)[_-]?(?:token|key|secret)\s*[:=]\s*"
                r"[\"']?([A-Za-z0-9._\-]{16,})")),
    ("aws_akid", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
]

# 可疑凭据赋值（warning；--strict 才失败）
SUSPICIOUS_PATTERNS = [
    ("password_assignment",
     re.compile(r"(?i)[A-Za-z0-9_]*?(?:password|passwd|db_pass|secret|"
                r"api[_-]?key|access[_-]?token|auth[_-]?token|private[_-]?key|"
                r"client[_-]?secret|(?:^|[^A-Za-z0-9_])pwd)"
                r"\s*[:=]\s*[\"']?([^\s\"'#;,]{6,})")),
]

PLACEHOLDER_VALUES = {
    "password", "passwd", "secret", "token", "changeme", "change-me",
    "example", "dummy", "test", "testing", "none", "null", "nil", "true",
    "false", "required", "optional", "redacted", "***", "${", "$(",
}


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _is_demo_key(rel: str) -> bool:
    norm = rel.replace("\\", "/")
    if norm == DEMO_KEY_REL or norm.endswith("/" + DEMO_KEY_REL):
        return True
    name = norm.rsplit("/", 1)[-1].lower()
    return name == "pilot-demo.key" and (norm.startswith("proofs/") or "/proofs/" in norm)


def _redact_value(value: str) -> str:
    text = str(value or "")
    if len(text) >= 10:
        return text[:4] + "…" + text[-4:]
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _looks_placeholder(value: str) -> bool:
    low = value.strip().strip("\"'").lower()
    if not low or low in PLACEHOLDER_VALUES:
        return True
    if low.startswith(("$", "${", "os.environ", "os.getenv", "env.")):
        return True
    if any(tok in low for tok in ("your_", "your-", "<", ">", "xxx", "***",
                                   "placeholder", "env.", "getenv", "example")):
        return True
    if re.fullmatch(r"[*.\-_x]+", low):
        return True
    return False


def _iter_files(target: Path):
    if target.is_file():
        yield target
        return
    for dirpath, dirnames, filenames in os.walk(target):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            yield Path(dirpath) / name


def _read_text(path: Path):
    """返回文本；跳过二进制/过大文件。"""
    try:
        st = path.stat()
    except OSError:
        return None
    if st.st_size > MAX_FILE_BYTES:
        return None
    if path.suffix.lower() in SKIP_SUFFIXES:
        return None
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw[:TEXT_HEAD_BYTES]:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return raw.decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            return None


def scan_path(target) -> dict:
    target_path = Path(target).expanduser()
    if not target_path.exists():
        raise FileNotFoundError(f"path not found: {target}")
    root = target_path if target_path.is_dir() else target_path.parent
    issues = []
    checked = 0
    skipped_demo = []
    seen_demo = set()
    for path in _iter_files(target_path):
        rel = _rel_posix(path, root)
        if _is_demo_key(rel):
            if rel not in seen_demo:
                seen_demo.add(rel)
                skipped_demo.append(rel)
            continue
        # 明确的密钥文件名（error）；内容仍继续扫描
        if SECRET_FILE_RE.match(path.name):
            issues.append({
                "path": rel, "line": 0, "code": "secret_file",
                "severity": "error",
                "preview": _redact_value(path.name),
                "detail": "疑似密钥/token 文件名",
            })
        text = _read_text(path)
        if text is None:
            continue
        checked += 1
        for lineno, line in enumerate(text.splitlines(), start=1):
            if len(line) > 20000:
                line = line[:20000]
            for code, pat in HARD_PATTERNS:
                for m in pat.finditer(line):
                    val = m.group(1) if m.groups() else m.group(0)
                    if code == "private_key_block":
                        preview = "sha256:" + hashlib.sha256(
                            val.encode("utf-8")).hexdigest()[:12]
                    else:
                        preview = _redact_value(val)
                    issues.append({
                        "path": rel, "line": lineno, "code": code,
                        "severity": "error", "preview": preview,
                        "detail": "疑似硬编码凭据",
                    })
            for code, pat in SUSPICIOUS_PATTERNS:
                for m in pat.finditer(line):
                    val = m.group(1) if m.groups() else m.group(0)
                    if _looks_placeholder(val):
                        continue
                    issues.append({
                        "path": rel, "line": lineno, "code": code,
                        "severity": "warning", "preview": _redact_value(val),
                        "detail": "疑似硬编码密码/密钥赋值",
                    })
    errors = sum(1 for i in issues if i["severity"] == "error")
    warnings = sum(1 for i in issues if i["severity"] == "warning")
    return {
        "schema": SCHEMA,
        "ok": errors == 0,
        "strict": False,
        "path": str(target),
        "checked": checked,
        "errors": errors,
        "warnings": warnings,
        "skipped_demo_key": sorted(skipped_demo),
        "issues": issues,
    }


def _print_text(res: dict, strict: bool) -> None:
    for i in res.get("issues") or []:
        loc = f"{i['path']}:{i['line']}" if i.get("line") else str(i["path"])
        print(f"[{i['severity']}] {loc} {i['code']} {i.get('preview', '')}")
    print(
        "secret_scan: scanned={checked} errors={errors} warnings={warnings} "
        "ok={ok} strict={strict} skipped_demo_key={skipped}".format(
            checked=res.get("checked", 0), errors=res.get("errors", 0),
            warnings=res.get("warnings", 0),
            ok=str(bool(res.get("ok"))).lower(), strict=str(bool(strict)).lower(),
            skipped=",".join(res.get("skipped_demo_key") or []) or "-"))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="工作区密钥扫描（脱敏输出）")
    parser.add_argument("--path", default=".", help="要扫描的目录或文件（默认当前目录）")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument("--strict", action="store_true",
                        help="可疑项（warning）也判失败")
    args = parser.parse_args(argv)
    try:
        res = scan_path(args.path)
    except FileNotFoundError as exc:
        if args.json:
            print(json.dumps({
                "schema": SCHEMA, "ok": False, "strict": bool(args.strict),
                "path": str(args.path), "checked": 0, "errors": 0,
                "warnings": 0, "skipped_demo_key": [], "issues": [],
                "error": str(exc),
            }, ensure_ascii=False, indent=2))
        else:
            print(f"错误: {exc}", file=sys.stderr)
        return 2
    res["strict"] = bool(args.strict)
    failed = res["errors"] > 0 or (args.strict and res["warnings"] > 0)
    res["ok"] = not failed
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        _print_text(res, args.strict)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
