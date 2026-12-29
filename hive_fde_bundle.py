#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线交付包（T-1498）：hive fde bundle <组> --out <zip> / bundle verify <zip>。"""

from __future__ import annotations

import hashlib
import json
import zipfile
from datetime import datetime
from pathlib import Path

MANIFEST_NAME = "manifest.json"
MANIFEST_SCHEMA = "fde.bundle.manifest/v1"
VERIFY_SCHEMA = "fde.bundle.verify/v1"


class BundleError(ValueError):
    """打包/校验输入不合法或压缩包损坏。"""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _collect_files(root: Path, group: str) -> dict:
    """返回 {相对路径: bytes}（存在即打）。"""
    out: dict = {}
    candidates = [
        f"discovery/{group}.md",
        f"discovery/{group}.sign.json",
        f"plans/{group}-plan.md",
        f"contracts/{group}.json",
        f"discovery/{group}.attest.json",
    ]
    for rel in candidates:
        p = root / rel
        if p.is_file():
            out[rel] = p.read_bytes()
    # tenants/*.json 中声明了该组的
    tdir = root / "tenants"
    if tdir.is_dir():
        for tp in sorted(tdir.glob("*.json")):
            if not tp.is_file():
                continue
            try:
                data = json.loads(tp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            series = data.get("series") if isinstance(data, dict) else None
            if isinstance(series, list) and group in [str(x) for x in series]:
                out[f"tenants/{tp.name}"] = tp.read_bytes()
    # proofs/<组>.*
    pdir = root / "proofs"
    if pdir.is_dir():
        for pp in sorted(pdir.glob(f"{group}.*")):
            if pp.is_file():
                out[f"proofs/{pp.name}"] = pp.read_bytes()
    return out


def build_bundle(root, group, out_zip) -> dict:
    group_s = str(group or "").strip()
    if not group_s:
        raise BundleError("缺少组名")
    root_p = Path(root).expanduser().resolve()
    doc = root_p / "discovery" / f"{group_s}.md"
    if not doc.is_file():
        raise BundleError(f"没有 Discovery 文档：discovery/{group_s}.md")
    out_path = Path(out_zip).expanduser()
    if not str(out_zip or "").strip():
        raise BundleError("缺少 --out <zip>")
    try:
        import hive_fde_brief
        brief = hive_fde_brief.build_brief(root_p, group_s)
    except Exception as exc:
        raise BundleError(f"生成 fde brief 失败：{exc}") from exc
    files = _collect_files(root_p, group_s)
    files["fde-brief.json"] = (
        json.dumps(brief, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    generated_at = datetime.now().astimezone().isoformat(timespec="seconds")
    entries = []
    for rel in sorted(files):
        data = files[rel]
        entries.append({
            "path": rel,
            "sha256": _sha256_bytes(data),
            "bytes": len(data),
        })
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "series": group_s,
        "generated_at": generated_at,
        "files": entries,
    }
    try:
        if out_path.parent and not out_path.parent.exists():
            out_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel in sorted(files):
                zf.writestr(rel, files[rel])
            zf.writestr(MANIFEST_NAME,
                        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    except OSError as exc:
        raise BundleError(f"写入压缩包失败：{exc}") from exc
    return {
        "out": str(out_path),
        "series": group_s,
        "files": len(entries),
        "generated_at": generated_at,
    }


def verify_bundle(zip_path) -> dict:
    zp = Path(zip_path).expanduser()
    if not zp.is_file():
        raise BundleError(f"压缩包不存在：{zp}")
    try:
        with zipfile.ZipFile(zp, "r") as zf:
            names = set(zf.namelist())
            if MANIFEST_NAME not in names:
                raise BundleError(f"压缩包缺 {MANIFEST_NAME}，不是合法交付包")
            try:
                manifest = json.loads(zf.read(MANIFEST_NAME).decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise BundleError(f"{MANIFEST_NAME} 不是合法 JSON：{exc}") from exc
            entries = manifest.get("files") if isinstance(manifest, dict) else None
            if not isinstance(entries, list):
                raise BundleError(f"{MANIFEST_NAME} 缺 files 列表")
            mismatch = []
            missing = []
            checked = 0
            for ent in entries:
                if not isinstance(ent, dict):
                    raise BundleError(f"{MANIFEST_NAME} 存在非法条目")
                rel = str(ent.get("path") or "")
                want_sha = str(ent.get("sha256") or "")
                want_bytes = ent.get("bytes")
                checked += 1
                if rel not in names:
                    missing.append(rel)
                    continue
                try:
                    data = zf.read(rel)
                except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
                    raise BundleError(f"读取压缩包内文件失败：{exc}") from exc
                if _sha256_bytes(data) != want_sha or (
                        want_bytes is not None and len(data) != int(want_bytes)):
                    mismatch.append(rel)
    except zipfile.BadZipFile as exc:
        raise BundleError(f"压缩包损坏：{exc}") from exc
    except OSError as exc:
        raise BundleError(f"读取压缩包失败：{exc}") from exc
    return {
        "schema": VERIFY_SCHEMA,
        "ok": not mismatch and not missing,
        "files": checked,
        "mismatch": mismatch,
        "missing": missing,
    }


def format_bundle_result(r: dict) -> str:
    return (f"已打包交付包：{r.get('out')}（组 {r.get('series')}，"
            f"{r.get('files')} 个文件，生成于 {r.get('generated_at')}）")


def format_verify_result(r: dict) -> str:
    lines = [
        f"交付包校验：{'通过' if r.get('ok') else '未通过'}"
        f"（检查 {r.get('files', 0)} 个文件）",
    ]
    if r.get("missing"):
        lines.append("缺失：" + "、".join(r["missing"]))
    if r.get("mismatch"):
        lines.append("哈希/字节不符：" + "、".join(r["mismatch"]))
    return "\n".join(lines)