#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""收官发布包：scripts/release_pack.py（T-1714）。

一条命令产出干净的收官 seed 安装包、审计结果与可归档 RELEASE.json：
    1. 调用 scripts/make_seed.py 构建 seed zip（文件名 hive-seed-<version>.zip）；
    2. 解压到临时目录并调用 scripts/seed_audit.py（等价 --strict）审计；
    3. 审计通过后写 RELEASE.json（schema hive.release.pack/v1）。

用法：
    python scripts/release_pack.py --out DIR [--dir .] [--json]

* 输出目录必须在仓库外（避免把 seed zip / 大文件提交进 git）；
* 审计失败 exit 1，清理本次产物且不写/不声称成功 RELEASE.json；
* 跨平台：Windows / FreeBSD / Linux / macOS 可用，纯标准库。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

SCHEMA = "hive.release.pack/v1"
VERSION_RE = re.compile(r'^VERSION\s*=\s*["\']([^"\']+)["\']', re.M)


def _read_version(repo: Path) -> str:
    p = repo / "hive.py"
    if not p.is_file():
        return ""
    m = VERSION_RE.search(p.read_text(encoding="utf-8", errors="replace"))
    return m.group(1).strip() if m else ""


def _script_for(repo: Path, name: str) -> Path:
    target = repo / "scripts" / name
    if target.is_file():
        return target
    return Path(__file__).resolve().parent / name


def _run(cmd: list[str], cwd: Path | None = None,
         timeout: float = 300.0) -> tuple[int, str, str]:
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd) if cwd else None, env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout:g}s"
    except OSError as exc:
        return 127, "", str(exc)


def _tail(text: str, limit: int = 300) -> str:
    rows = [ln.strip() for ln in str(text or "").replace("\r\n", "\n").splitlines()
            if ln.strip()]
    out = " | ".join(rows[-3:]) if rows else ""
    return out if len(out) <= limit else out[-limit:]


def _source_commit(repo: Path) -> str:
    rc, out, _err = _run(["git", "-C", str(repo), "rev-parse", "HEAD"], timeout=30.0)
    sha = out.strip().splitlines()[0].strip() if out.strip() else ""
    return sha if rc == 0 and re.fullmatch(r"[0-9a-fA-F]{7,64}", sha) else "unknown"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def build_pack(repo: Path, out_dir: Path) -> tuple[bool, dict, str]:
    """返回 (ok, release_or_error_info, error_message)。"""
    repo = repo.resolve()
    out_dir = out_dir.resolve()
    version = _read_version(repo)
    if not version:
        return False, {}, "无法从 hive.py 读取版本号"
    if out_dir == repo or _is_within(out_dir, repo):
        return False, {}, f"输出目录必须在仓库外：{out_dir}（仓库：{repo}）"
    if out_dir.exists() and not out_dir.is_dir():
        return False, {}, f"--out 不是目录：{out_dir}"

    make_seed = _script_for(repo, "make_seed.py")
    seed_audit = _script_for(repo, "seed_audit.py")
    if not make_seed.is_file():
        return False, {}, "找不到 scripts/make_seed.py"
    if not seed_audit.is_file():
        return False, {}, "找不到 scripts/seed_audit.py"

    out_dir.mkdir(parents=True, exist_ok=True)
    zip_name = f"hive-seed-{version}.zip"
    zip_path = out_dir / zip_name
    release_path = out_dir / "RELEASE.json"
    # 清理旧的成功清单，避免本次失败时残留旧 RELEASE.json 造成误判
    try:
        if release_path.exists():
            release_path.unlink()
    except OSError:
        pass

    rc, out, err = _run(
        [sys.executable, str(make_seed), "--repo", str(repo), "--out", str(zip_path),
         "--format", "zip", "--verify", "--json"], cwd=repo, timeout=300.0)
    build_info: dict = {}
    if "{" in out:
        try:
            build_info = json.loads(out[out.find("{"):])
        except Exception:  # noqa: BLE001
            build_info = {}
    ok_build = rc == 0 and build_info.get("ok", True) is not False and zip_path.is_file()
    if not ok_build:
        try:
            if zip_path.exists():
                zip_path.unlink()
        except OSError:
            pass
        err_msg = f"make_seed 构建失败（exit={rc}）：{_tail(out) or _tail(err)}"
        return False, {"seed_audit": {"ok": False, "checked": 0}}, err_msg

    # 解压到隔离临时目录，用 seed_audit 审计实际交付的 zip 内容
    audit_data: dict = {}
    with tempfile.TemporaryDirectory(prefix="hive-release-pack-audit-") as td:
        extract_dir = Path(td) / "seed"
        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                names = [n for n in zf.namelist() if not n.endswith("/")]
                zf.extractall(extract_dir)
        except (OSError, zipfile.BadZipFile) as exc:
            return False, {"seed_audit": {"ok": False, "checked": 0}}, \
                f"seed zip 无法解压：{exc.__class__.__name__}: {exc}"
        rc2, out2, err2 = _run(
            [sys.executable, str(seed_audit), "--dir", str(extract_dir),
             "--strict", "--json"], cwd=repo, timeout=180.0)
        if "{" in out2:
            try:
                audit_data = json.loads(out2[out2.find("{"):])
            except Exception:  # noqa: BLE001
                audit_data = {}
        ok_audit = rc2 == 0 and bool(audit_data.get("ok") is True)
        if not ok_audit:
            try:
                zip_path.unlink()
            except OSError:
                pass
            info = {"seed_audit": {
                "ok": False,
                "checked": int(audit_data.get("checked") or 0),
            }}
            err_msg = (f"seed_audit 审计失败（exit={rc2}，checked="
                       f"{audit_data.get('checked', '?')}）：{_tail(out2) or _tail(err2)}")
            return False, info, err_msg

    release = {
        "schema": SCHEMA,
        "tool_version": version,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source_commit": _source_commit(repo),
        "seed_zip": zip_name,
        "sha256": _sha256_file(zip_path),
        "size": zip_path.stat().st_size,
        "file_count": len(names),
        "seed_audit": {
            "ok": bool(audit_data.get("ok") is True),
            "checked": int(audit_data.get("checked") or 0),
        },
    }
    release_path.write_bytes(
        (json.dumps(release, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return True, release, ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="release_pack.py",
        description="收官发布包：seed zip + seed_audit + RELEASE.json（hive.release.pack/v1）")
    ap.add_argument("--out", required=True, help="输出目录（必须在仓库外）")
    ap.add_argument("--dir", default=".", help="hive 仓库/协调仓目录（默认 .）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)

    repo = Path(args.dir).expanduser().resolve()
    if not repo.is_dir():
        ap.error(f"--dir 不是目录：{args.dir}")
    out_dir = Path(args.out).expanduser().resolve()
    if out_dir == repo or _is_within(out_dir, repo):
        ap.error(f"--out 必须在仓库外（拒绝把 seed zip 写进仓库）：{out_dir}")

    ok, data, err_msg = build_pack(repo, out_dir)
    if ok:
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(f"发布包构建成功：{out_dir / data['seed_zip']}")
            print(f"  version={data['tool_version']} files={data['file_count']} "
                  f"size={data['size']} sha256={data['sha256']}")
            print(f"  seed_audit: ok={str(data['seed_audit']['ok']).lower()} "
                  f"checked={data['seed_audit']['checked']}")
            print(f"  清单：{out_dir / 'RELEASE.json'}")
        return 0
    if args.json:
        payload = {"schema": SCHEMA, "ok": False, "error": err_msg}
        payload.update(data or {})
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"发布包构建失败：{err_msg}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
