#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Seed 泄漏审计：scripts/seed_audit.py（T-1612）。

用法：
    python scripts/seed_audit.py --dir <seed-dir> [--strict] [--json]

输出 schema ``hive.seed.audit/v1``：
    {"schema": "hive.seed.audit/v1", "ok": bool, "strict": bool,
     "checked": int, "issues": [{"path", "code", "detail", "severity"}]}

检查项：
* live 任务卡：任意位置 ``T-\\d{4,}.md``（``examples/``/``docs/``/``tests/`` 下的示例文档豁免）；
* results/inbox/drafts 非空（除 ``.gitkeep`` / ``*_template.md``）；
* 其他数据目录（tasks/discovery/plans/contracts/tenants/proofs/agents）非模板残留
  （``proofs/pilot-demo.key`` 明确标注非敏感，豁免）；
* ``.hive`` 运行数据（任何文件）；
* 常见密钥/token 文件名（``.env*``/``*.key``/``*.pem``/``*.p12``/``*.pfx``/``id_rsa*``）
  与正文模式（PRIVATE KEY / ghp_ / sk- / AKIA / xox）；
* 绝对路径泄漏（warning）：非 docs/tests/examples 文件里出现本机 home/temp 绝对路径。

有问题（error）→ exit 1；``--strict`` 对 warning 也判失败；**不打印命中明文**。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

SCHEMA = "hive.seed.audit/v1"

LIVE_DATA_DIRS = (
    "tasks", "results", "inbox", "drafts", "discovery", "plans",
    "contracts", "tenants", "proofs", "agents",
)
EXAMPLE_AREAS = ("examples", "docs", "tests")

LIVE_CARD_RE = re.compile(r"^T-\d{4,}\.md$")
SECRET_NAME_RE = re.compile(
    r"^(?:\.env(?:\..+)?|id_rsa.*|id_ed25519.*|.*\.(?:key|pem|p12|pfx))$", re.I)

SECRET_CONTENT_PATTERNS = [
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("openai_sk", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("aws_akid", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
]

TEXT_SUFFIXES = {
    ".py", ".md", ".txt", ".json", ".yml", ".yaml", ".sh", ".ps1", ".psm1",
    ".cmd", ".bat", ".toml", ".cfg", ".ini", ".js", ".ts", ".html", ".css",
    ".csv", ".xml", ".service", ".conf", ".example", ".env", "",
}

# 明确的「非敏感」白名单（任务卡口径）
ALLOWLIST_REL = {"proofs/pilot-demo.key"}


def _is_template(name: str) -> bool:
    return name == ".gitkeep" or name == "_template.md" or name.endswith("_template.md")


def _add(issues: list[dict], seen: set, path: str, code: str, detail: str,
         severity: str = "error") -> None:
    key = (path, code)
    if key in seen:
        return
    seen.add(key)
    issues.append({"path": path, "code": code, "detail": detail,
                   "severity": severity})


def _abs_path_patterns() -> list[tuple[str, re.Pattern]]:
    pats: list[tuple[str, re.Pattern]] = []
    try:
        home = str(Path.home())
    except Exception:  # noqa: BLE001
        home = ""
    if home and len(home) > 3 and home not in ("/", "\\"):
        pats.append(("home", re.compile(re.escape(home) + r"(?:[/\\]|$)")))
    try:
        tmp = str(Path(tempfile.gettempdir()))
    except Exception:  # noqa: BLE001
        tmp = ""
    # 只对足够具体的临时目录（带 PID/随机段）报警，避免 /tmp 这种通用路径误报
    if tmp and len(tmp) > 8 and tmp not in ("/tmp", "/var/tmp", "C:\\Temp"):
        pats.append(("temp", re.compile(re.escape(tmp) + r"(?:[/\\]|$)")))
    return pats


def audit(root, strict: bool = False) -> dict:
    root = Path(root)
    issues: list[dict] = []
    seen: set = set()
    checked = 0

    if not root.is_dir():
        _add(issues, seen, str(root), "dir_missing", "seed 目录不存在")
        return {"schema": SCHEMA, "ok": False, "strict": bool(strict),
                "checked": 0, "issues": issues,
                "errors": 1, "warnings": 0}

    abs_pats = _abs_path_patterns()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        dirnames.sort()
        for fn in sorted(filenames):
            p = dp / fn
            rel = p.relative_to(root).as_posix()
            parts = Path(rel).parts
            checked += 1
            is_example_area = bool(parts) and parts[0] in EXAMPLE_AREAS
            in_allowlist = rel in ALLOWLIST_REL

            # 1) live 任务卡
            if LIVE_CARD_RE.match(fn) and not is_example_area:
                _add(issues, seen, rel, "live_task_card",
                     f"发现 live 任务卡文件名（{fn}）")

            # 2) 数据目录残留
            if parts and parts[0] in LIVE_DATA_DIRS and not _is_template(fn):
                if parts[0] in ("results", "inbox", "drafts"):
                    _add(issues, seen, rel, f"live_{parts[0]}",
                         f"{parts[0]}/ 非空：含非模板文件")
                elif not in_allowlist:
                    _add(issues, seen, rel, "live_data",
                         f"数据目录 {parts[0]}/ 含非模板文件")

            # 3) .hive 运行数据
            if parts and parts[0] == ".hive":
                _add(issues, seen, rel, "hive_runtime", ".hive 运行数据不应进入 seed")

            # 4) 密钥/token 文件名
            if SECRET_NAME_RE.match(fn) and not in_allowlist:
                _add(issues, seen, rel, "secret_file",
                     f"疑似密钥/token 文件名（{fn}）")

            # 5) 正文扫描（密钥模式 + 绝对路径）
            if p.is_symlink():
                continue
            want_text = p.suffix.lower() in TEXT_SUFFIXES or parts[0] in ("scripts",) \
                or p.suffix.lower() in (".md",)
            if not want_text:
                continue
            try:
                if p.stat().st_size > 1_000_000:
                    continue
                text = p.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for code, pat in SECRET_CONTENT_PATTERNS:
                if pat.search(text):
                    _add(issues, seen, rel, f"secret_content:{code}",
                         "正文疑似密钥/token（已隐藏命中值）")
            if not is_example_area:
                for kind, pat in abs_pats:
                    if pat.search(text):
                        _add(issues, seen, rel, "abs_path",
                             f"疑似本机绝对路径泄漏（{kind}，已隐藏具体路径）",
                             severity="warning")
                        break

    errors = sum(1 for i in issues if i.get("severity") != "warning")
    warnings = sum(1 for i in issues if i.get("severity") == "warning")
    ok = errors == 0 and (not strict or warnings == 0)
    return {
        "schema": SCHEMA,
        "ok": ok,
        "strict": bool(strict),
        "checked": checked,
        "issues": issues,
        "errors": errors,
        "warnings": warnings,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="审计 hive seed 目录是否泄漏 live 数据/密钥")
    ap.add_argument("--dir", required=True, help="seed 目录")
    ap.add_argument("--strict", action="store_true", help="warning 也判失败")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)
    res = audit(Path(args.dir), strict=bool(args.strict))
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        for it in res["issues"]:
            tag = "WARN" if it.get("severity") == "warning" else "ERROR"
            print(f"[{tag}] {it['path']} ({it['code']}): {it['detail']}")
        print(f"seed_audit: checked={res['checked']} errors={res['errors']} "
              f"warnings={res['warnings']} strict={res['strict']} "
              f"ok={str(res['ok']).lower()}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
