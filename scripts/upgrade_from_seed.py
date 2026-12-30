#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""安全升级：scripts/upgrade_from_seed.py（T-1610）。

用新的 seed（目录或 zip）更新已部署工作区的 hive 系统代码，永不覆盖/删除
目标工作区的 live 运行数据（tasks/results/inbox/drafts/discovery/plans/
contracts/tenants/proofs/agents 里的非模板文件）。

用法：
    python scripts/upgrade_from_seed.py <seed-dir|zip> --target <workspace>
        [--dry-run | --apply] [--force] [--json]

口径：
* 默认 dry-run：只列出将新增/更新的文件，不写任何东西；
* 应用前按 seed-manifest.json 逐个校验 sha256 + size（损坏/二进制异常直接拒绝）；
* 拒绝路径穿越（绝对路径 / ``..`` / 盘符）、zip 符号链接与非法成员；
* 模板文件（``*_template.md`` / ``.gitkeep``）算系统文件可更新；数据目录里的
  非模板 live 文件永不动、永不删；
* 若上次升级记录（``.hive/upgrade.json``）里的系统文件被本地改过，默认报冲突、
  不覆盖，需显式 ``--force``；
* 完成后写 ``.hive/upgrade.json``（升级记录 + 已管理文件 hash 基线）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

MANIFEST_NAME = "seed-manifest.json"
RECORD_REL = Path(".hive") / "upgrade.json"
RECORD_SCHEMA = "hive.upgrade/v1"

LIVE_DATA_DIRS = (
    "tasks", "results", "inbox", "drafts", "discovery", "plans",
    "contracts", "tenants", "proofs", "agents",
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_template_name(name: str) -> bool:
    return name == ".gitkeep" or name == "_template.md" or name.endswith("_template.md")


def _is_live_path(rel: str) -> bool:
    parts = PurePosixPath(rel).parts
    if not parts or parts[0] not in LIVE_DATA_DIRS:
        return False
    return not _is_template_name(parts[-1])


def _validate_rel_path(rel: str) -> str | None:
    """返回错误原因；None = 合法。"""
    if not rel or rel.startswith("/") or rel.startswith("\\"):
        return "绝对路径"
    if "\\" in rel:
        return "反斜杠路径（非规范 posix 相对路径）"
    pp = PurePosixPath(rel)
    if pp.is_absolute():
        return "绝对路径"
    for part in pp.parts:
        if part in ("", ".", ".."):
            return "包含 . / .. 路径穿越段"
        if ":" in part:
            return "包含盘符/冒号"
    return None


def _safe_zip_extract(zip_path: Path, dest: Path) -> list[str]:
    """安全解压 zip 到 dest；拒绝路径穿越 / 符号链接 / 重复成员。返回成员名。"""
    names: list[str] = []
    seen: set[str] = set()
    with zipfile.ZipFile(zip_path) as zf:
        for zi in zf.infolist():
            rel = zi.filename.replace("\\", "/")
            err = _validate_rel_path(rel)
            if err:
                raise ValueError(f"zip 成员非法（{err}）: {zi.filename}")
            mode = (zi.external_attr >> 16) & 0o170000
            if mode == 0o120000:  # S_IFLNK
                raise ValueError(f"zip 含符号链接成员，拒绝: {zi.filename}")
            if rel in seen:
                raise ValueError(f"zip 含重复成员: {zi.filename}")
            seen.add(rel)
            out = dest / Path(*PurePosixPath(rel).parts)
            if zi.is_dir():
                out.mkdir(parents=True, exist_ok=True)
                continue
            out.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(zi) as src, open(out, "wb") as dst:
                shutil.copyfileobj(src, dst)
            names.append(rel)
    return names


def load_seed(seed_path: Path, tmp_root: Path) -> tuple[Path, dict]:
    """读 seed（dir/zip），校验 manifest 与每个文件的 sha256/size。"""
    seed_path = Path(seed_path).expanduser().resolve()
    if seed_path.is_dir():
        seed_dir = seed_path
    elif seed_path.is_file() and seed_path.suffix.lower() == ".zip":
        seed_dir = tmp_root / "seed_extracted"
        seed_dir.mkdir(parents=True, exist_ok=True)
        _safe_zip_extract(seed_path, seed_dir)
    else:
        raise FileNotFoundError(f"seed 既不是目录也不是 zip: {seed_path}")
    manifest_p = seed_dir / MANIFEST_NAME
    if not manifest_p.is_file():
        raise ValueError(f"seed 缺少 {MANIFEST_NAME}")
    try:
        manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"seed-manifest.json 无法解析: {exc}") from exc
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise ValueError("seed-manifest.json 缺 files 列表")
    for e in files:
        rel = str(e.get("path") or "")
        err = _validate_rel_path(rel)
        if err:
            raise ValueError(f"manifest 路径非法（{err}）: {rel!r}")
        p = seed_dir / Path(*PurePosixPath(rel).parts)
        if not p.is_file() or p.is_symlink():
            raise ValueError(f"manifest 列出的文件缺失或为符号链接: {rel}")
        data = p.read_bytes()
        if len(data) != int(e.get("size", -1)):
            raise ValueError(f"size 与 manifest 不一致（损坏/二进制异常）: {rel}")
        if _sha256_bytes(data) != e.get("sha256"):
            raise ValueError(f"sha256 与 manifest 不一致（损坏/二进制异常）: {rel}")
    # 拒绝 manifest 之外夹带的未登记文件
    listed = {str(e["path"]).replace("\\", "/") for e in files} | {MANIFEST_NAME}
    for p in seed_dir.rglob("*"):
        if p.is_file() and p.relative_to(seed_dir).as_posix() not in listed:
            raise ValueError(
                f"seed 含 manifest 未登记文件: {p.relative_to(seed_dir).as_posix()}")
    return seed_dir, manifest


def _read_record(target: Path) -> dict:
    p = target / RECORD_REL
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def plan_upgrade(seed_dir: Path, manifest: dict, target: Path) -> dict:
    """对比 seed 与 target：返回 added/updated/unchanged/live_skipped/conflicts。"""
    prev_files = (_read_record(target).get("files") or {})
    added: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []
    live_skipped: list[str] = []
    conflicts: list[dict] = []
    entries = []
    for e in manifest.get("files") or []:
        rel = str(e["path"]).replace("\\", "/")
        if _is_live_path(rel):
            live_skipped.append(rel)
            continue
        dst = target / Path(*PurePosixPath(rel).parts)
        entries.append(rel)
        if dst.is_symlink():
            conflicts.append({"path": rel, "code": "target_symlink",
                              "detail": "目标是符号链接，拒绝覆盖"})
            continue
        if dst.exists() and dst.is_dir():
            conflicts.append({"path": rel, "code": "target_is_dir",
                              "detail": "目标路径是目录，seed 是同名文件"})
            continue
        if not dst.exists():
            added.append(rel)
            continue
        cur_sha = _sha256_bytes(dst.read_bytes())
        if cur_sha == e.get("sha256"):
            unchanged.append(rel)
            continue
        prev_sha = prev_files.get(rel)
        if prev_sha and cur_sha != prev_sha:
            conflicts.append({
                "path": rel, "code": "local_modified",
                "detail": "上次升级后该文件被本地修改，覆盖需 --force"})
        else:
            updated.append(rel)
    return {
        "added": added, "updated": updated, "unchanged": unchanged,
        "live_skipped": live_skipped, "conflicts": conflicts,
        "seed_files": entries,
    }


def apply_upgrade(seed_dir: Path, manifest: dict, target: Path, plan: dict,
                  force: bool) -> dict:
    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    seed_sha = {str(e["path"]).replace("\\", "/"): e for e in manifest.get("files") or []}
    applied: list[str] = []
    for rel in plan["added"] + plan["updated"]:
        e = seed_sha[rel]
        src = seed_dir / Path(*PurePosixPath(rel).parts)
        dst = target / Path(*PurePosixPath(rel).parts)
        dst.parent.mkdir(parents=True, exist_ok=True)
        data = src.read_bytes()
        if _sha256_bytes(data) != e.get("sha256"):
            raise ValueError(f"应用前复核 sha256 失败: {rel}")
        dst.write_bytes(data)
        try:
            if os.access(src, os.X_OK) and rel.endswith((".sh", ".py")):
                os.chmod(dst, 0o755)
        except OSError:
            pass
        applied.append(rel)
    # 冲突里若 force=True，也覆盖这些系统文件
    forced: list[str] = []
    if force:
        for c in plan["conflicts"]:
            if c["code"] != "local_modified":
                continue
            rel = c["path"]
            e = seed_sha.get(rel)
            if not e:
                continue
            dst = target / Path(*PurePosixPath(rel).parts)
            data = (seed_dir / Path(*PurePosixPath(rel).parts)).read_bytes()
            if _sha256_bytes(data) != e.get("sha256"):
                raise ValueError(f"应用前复核 sha256 失败: {rel}")
            dst.write_bytes(data)
            forced.append(rel)
    record = _read_record(target)
    files_map = dict(record.get("files") or {})
    for rel in plan["seed_files"]:
        files_map[rel] = seed_sha[rel].get("sha256")
    history = list(record.get("history") or [])
    entry = {
        "at": now,
        "seed_hive_version": manifest.get("hive_version"),
        "added": len(plan["added"]),
        "updated": len(plan["updated"]),
        "forced": len(forced),
        "unchanged": len(plan["unchanged"]),
    }
    history.append(entry)
    new_record = {
        "schema": RECORD_SCHEMA,
        "updated_at": now,
        "last": entry,
        "files": files_map,
        "history": history[-20:],
    }
    rp = target / RECORD_REL
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(json.dumps(new_record, ensure_ascii=False, indent=2) + "\n",
                  encoding="utf-8")
    return {"applied": applied, "forced": forced, "record": str(rp)}


def upgrade(seed_path: Path, target: Path, apply: bool = False,
            force: bool = False, dry_run: bool | None = None) -> dict:
    target = Path(target).expanduser().resolve()
    do_apply = bool(apply) and dry_run is not True
    tmp_root = Path(tempfile.mkdtemp(prefix="hive-upgrade-"))
    try:
        try:
            seed_dir, manifest = load_seed(Path(seed_path), tmp_root)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc), "stage": "load_seed",
                    "target": str(target), "seed": str(Path(seed_path).resolve())}
        target.mkdir(parents=True, exist_ok=True)
        plan = plan_upgrade(seed_dir, manifest, target)
        blockers = [c for c in plan["conflicts"] if c["code"] != "local_modified"]
        local_mods = [c for c in plan["conflicts"] if c["code"] == "local_modified"]
        result = {
            "ok": True,
            "mode": "apply" if do_apply else "dry-run",
            "target": str(target),
            "seed": str(Path(seed_path).resolve()),
            "seed_hive_version": manifest.get("hive_version"),
            "added": plan["added"],
            "updated": plan["updated"],
            "unchanged": len(plan["unchanged"]),
            "live_skipped": len(plan["live_skipped"]),
            "conflicts": plan["conflicts"],
            "force": bool(force),
        }
        if blockers:
            result["ok"] = False
            result["error"] = f"{len(blockers)} 个目标路径冲突（目录/符号链接），无法升级"
            return result
        if local_mods and not force:
            result["ok"] = False
            result["error"] = (f"{len(local_mods)} 个系统文件在上次升级后被本地修改；"
                               "确认覆盖请加 --force（dry-run 仍可查看清单）")
            if do_apply:
                return result
        if not do_apply:
            result["would_apply"] = len(plan["added"]) + len(plan["updated"]) + (
                len(local_mods) if force else 0)
            return result
        info = apply_upgrade(seed_dir, manifest, target, plan, force=force)
        result["applied"] = len(info["applied"])
        result["forced"] = info["forced"]
        result["record"] = info["record"]
        return result
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="用 seed 安全升级 hive 系统代码，保留工作区 live 数据")
    ap.add_argument("seed", help="seed 目录或 zip")
    ap.add_argument("--target", required=True, help="目标工作区目录")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", dest="dry_run", action="store_true",
                   help="只列新增/更新（默认行为）")
    g.add_argument("--apply", action="store_true", help="执行升级并写 .hive/upgrade.json")
    ap.add_argument("--force", action="store_true",
                    help="覆盖上次升级后被本地修改的系统文件（需显式确认）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)
    res = upgrade(Path(args.seed), Path(args.target),
                  apply=bool(args.apply), force=bool(args.force),
                  dry_run=True if args.dry_run else None)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        if not res.get("ok"):
            print(f"[upgrade] 失败: {res.get('error')}")
            for c in res.get("conflicts") or []:
                print(f"  [{c['code']}] {c['path']}: {c['detail']}")
        else:
            print(f"[upgrade] mode={res['mode']} seed_version={res.get('seed_hive_version')} "
                  f"added={len(res['added'])} updated={len(res['updated'])} "
                  f"unchanged={res['unchanged']} live_skipped={res['live_skipped']}")
            for rel in res["added"]:
                print(f"  + {rel}")
            for rel in res["updated"]:
                print(f"  ~ {rel}")
            for c in res.get("conflicts") or []:
                print(f"  ! [{c['code']}] {c['path']}: {c['detail']}")
            if res["mode"] == "dry-run":
                print("[upgrade] dry-run：未写任何文件；确认执行加 --apply")
            else:
                print(f"[upgrade] 已应用 {res.get('applied', 0)} 个文件，"
                      f"记录写入 {res.get('record')}")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
