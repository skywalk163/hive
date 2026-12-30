#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外网提交导入中继（FDE v0.7 / T-1624，hive 侧）。

从 hiveteam admin API 或手动导出的目录拉取 pending 外网提交，校验 manifest
必填项、sha256、size 与 zip 安全基线后，原子落盘到::

    <hive_dir>/inbox/external/<submission_id>/submission.zip
    <hive_dir>/inbox/external/<submission_id>/metadata.json

metadata.json schema 为 ``hive.external.submission/v1``。失败不落半成品；
重复导入同 submission_id 且 sha 一致时幂等跳过；不自动合入、不打印 token。
纯标准库，跨平台。
"""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import stat
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "hive.external.submission/v1"
SUBMISSION_ID_RE = re.compile(r"^sub_[A-Za-z0-9]{8,64}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
REQUIRED_FIELDS = (
    "submission_id", "card_id", "agent_id", "base", "sha256", "size",
    "message", "status",
)
MAX_ENTRIES = 1000
MAX_UNCOMPRESSED = 50 * 1024 * 1024


class RelayError(Exception):
    pass


# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #
def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _manifest_text(manifest: dict, field: str, *, max_len=1000) -> str:
    val = manifest.get(field)
    if not isinstance(val, str) or not val.strip():
        raise RelayError(f"manifest 缺字段或类型错误: {field}")
    text = val.strip()
    if len(text) > max_len:
        raise RelayError(f"manifest 字段过长: {field}")
    if any(ord(ch) < 32 and ch != "\t" for ch in text):
        raise RelayError(f"manifest 字段含控制字符: {field}")
    return text


def _unsafe_zip_name(name: str) -> bool:
    if not name or "\x00" in name:
        return True
    norm = name.replace("\\", "/")
    if norm.startswith("/"):
        return True
    if re.match(r"^[A-Za-z]:", norm):
        return True
    return any(part == ".." for part in norm.split("/"))


def validate_zip(data: bytes) -> dict:
    if not data:
        raise RelayError("提交包为空")
    if len(data) > MAX_UNCOMPRESSED * 2:
        raise RelayError("提交包过大")
    if not zipfile.is_zipfile(io.BytesIO(data)):
        raise RelayError("提交包不是合法 zip")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError, ValueError):
        raise RelayError("zip 无法解析")
    total = 0
    has_file = False
    with zf:
        infos = zf.infolist()
        if not infos:
            raise RelayError("zip 是空包")
        if len(infos) > MAX_ENTRIES:
            raise RelayError("zip 条目数超过上限")
        for info in infos:
            if _unsafe_zip_name(info.filename):
                raise RelayError("zip 含路径穿越或绝对路径")
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise RelayError("zip 不允许符号链接")
            if info.flag_bits & 0x1:
                raise RelayError("zip 不支持加密")
            size = int(info.file_size or 0)
            if size < 0 or size > MAX_UNCOMPRESSED:
                raise RelayError("zip 单文件解压大小超限")
            total += size
            if total > MAX_UNCOMPRESSED:
                raise RelayError("zip 解压总大小超限")
            if not info.is_dir():
                has_file = True
        if not has_file:
            raise RelayError("zip 内没有文件")
        try:
            bad = zf.testzip()
        except (zipfile.BadZipFile, OSError, ValueError, RuntimeError):
            raise RelayError("zip 损坏")
        if bad is not None:
            raise RelayError("zip CRC 校验失败")
    return {"entries": len(infos), "uncompressed_size": total}


def validate_manifest(manifest: dict, data: bytes) -> dict:
    """校验 manifest 必填项 + sha256/size + zip 基线，返回规范化 manifest。"""
    if not isinstance(manifest, dict):
        raise RelayError("manifest 必须是 JSON 对象")
    for field in REQUIRED_FIELDS:
        if field not in manifest or manifest.get(field) in (None, ""):
            raise RelayError(f"manifest 缺字段: {field}")
    sid = _manifest_text(manifest, "submission_id", max_len=80)
    if not SUBMISSION_ID_RE.fullmatch(sid):
        raise RelayError("manifest submission_id 不合法")
    card_id = _manifest_text(manifest, "card_id", max_len=64)
    if not ID_RE.fullmatch(card_id):
        raise RelayError("manifest card_id 不合法")
    agent_id = _manifest_text(manifest, "agent_id", max_len=64)
    if not ID_RE.fullmatch(agent_id):
        raise RelayError("manifest agent_id 不合法")
    base = _manifest_text(manifest, "base", max_len=128)
    message = _manifest_text(manifest, "message", max_len=1000)
    status = _manifest_text(manifest, "status", max_len=32)
    if status != "pending_review":
        raise RelayError("只导入 pending_review 状态的提交")
    sha_raw = str(manifest.get("sha256") or "").strip().lower()
    if sha_raw.startswith("sha256:"):
        sha_raw = sha_raw[len("sha256:"):]
    if not SHA256_RE.fullmatch(sha_raw):
        raise RelayError("manifest sha256 不合法")
    raw_size = manifest.get("size")
    if isinstance(raw_size, bool):
        raise RelayError("manifest size 不合法")
    try:
        size = int(raw_size)
    except (TypeError, ValueError):
        raise RelayError("manifest size 不合法")
    if size < 1 or size != len(data):
        raise RelayError("manifest size 与提交包大小不一致")
    if not hmac.compare_digest(_sha256_hex(data), sha_raw):
        raise RelayError("manifest sha256 与提交包不一致")
    validate_zip(data)
    out = {
        "submission_id": sid,
        "card_id": card_id,
        "agent_id": agent_id,
        "base": base,
        "sha256": sha_raw,
        "size": size,
        "message": message,
        "status": status,
    }
    for opt in ("bundle_type", "review_note", "review_by", "review_at", "created_at"):
        val = manifest.get(opt)
        if isinstance(val, str):
            out[opt] = val.strip()[:200]
    return out


# --------------------------------------------------------------------------- #
# 本地 inbox 读写
# --------------------------------------------------------------------------- #
def external_inbox_root(hive_dir) -> Path:
    return Path(hive_dir) / "inbox" / "external"


def submission_dir(hive_dir, submission_id) -> Path:
    sid = str(submission_id or "")
    if not SUBMISSION_ID_RE.fullmatch(sid):
        raise RelayError("submission_id 不合法")
    return external_inbox_root(hive_dir) / sid


def load_imported(hive_dir, submission_id):
    try:
        d = submission_dir(hive_dir, submission_id)
    except RelayError:
        return None
    mp = d / "metadata.json"
    try:
        data = json.loads(mp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        return None
    if str(data.get("submission_id") or "") != str(submission_id or ""):
        return None
    return data


def list_imported(hive_dir) -> list:
    root = external_inbox_root(hive_dir)
    rows = []
    try:
        dirs = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        return []
    for d in dirs:
        if d.name.startswith("."):
            continue
        meta = load_imported(hive_dir, d.name)
        if meta:
            rows.append(meta)
    rows.sort(key=lambda r: (str(r.get("imported_at") or ""),
                             str(r.get("submission_id") or "")))
    return rows


def import_submission(hive_dir, manifest: dict, data: bytes, *, source: str = "dir") -> dict:
    """校验并原子导入一个提交；同 id 同 sha 幂等跳过，同 id 异 sha 报错。"""
    clean = validate_manifest(manifest, data)
    sid = clean["submission_id"]
    target = submission_dir(hive_dir, sid)
    existing = load_imported(hive_dir, sid)
    if existing is not None:
        old_zip = target / "submission.zip"
        try:
            old_data = old_zip.read_bytes()
        except OSError:
            raise RelayError(f"已存在 {sid} 但 submission.zip 缺失，拒绝覆盖")
        if (str(existing.get("sha256") or "") == clean["sha256"]
                and _sha256_hex(old_data) == clean["sha256"]
                and int(existing.get("size") or -1) == clean["size"]):
            return {"status": "already", "submission_id": sid, "path": str(target)}
        raise RelayError(f"已存在 {sid} 且 sha256 不同，拒绝覆盖")
    if target.exists():
        raise RelayError(f"目标目录已存在但不是完整导入: {sid}")
    root = external_inbox_root(hive_dir)
    root.mkdir(parents=True, exist_ok=True)
    tmp_dir = root / (".tmp-" + sid + "-" + secrets.token_hex(4))
    try:
        tmp_dir.mkdir(parents=True, exist_ok=False)
        (tmp_dir / "submission.zip").write_bytes(data)
        meta = {
            "schema": SCHEMA,
            **clean,
            "source": str(source or "dir")[:300],
            "imported_at": _utc_now(),
        }
        (tmp_dir / "metadata.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            os.rename(tmp_dir, target)
        except OSError:
            # 并发/已有目标：按幂等语义重新判定
            if target.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)
                return import_submission(hive_dir, manifest, data, source=source)
            raise
    except RelayError:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    except OSError as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise RelayError(f"落盘失败: {exc}")
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    return {"status": "imported", "submission_id": sid, "path": str(target),
            "metadata": meta}


# --------------------------------------------------------------------------- #
# 目录来源
# --------------------------------------------------------------------------- #
def _discover_dir_pairs(src: Path) -> list:
    """发现目录内的 (manifest_path, zip_path) 对，支持三种布局。"""
    pairs = []
    seen = set()

    def add(meta_path, zip_path, name_hint=""):
        key = (str(meta_path.resolve()), str(zip_path.resolve()))
        if key in seen:
            return
        seen.add(key)
        pairs.append((meta_path, zip_path, name_hint))

    if (src / "submission.zip").is_file() and (src / "metadata.json").is_file():
        add(src / "metadata.json", src / "submission.zip", "")
    for zp in sorted(src.glob("*.zip")):
        if zp.name == "submission.zip":
            continue
        mp = zp.with_suffix(".json")
        if mp.is_file():
            stem = zp.stem
            add(mp, zp, stem if SUBMISSION_ID_RE.fullmatch(stem) else "")
    try:
        children = sorted(p for p in src.iterdir() if p.is_dir())
    except OSError:
        children = []
    for sub in children:
        if sub.name.startswith("."):
            continue
        zp = None
        for zname in ("submission.zip", sub.name + ".zip"):
            cand = sub / zname
            if cand.is_file():
                zp = cand
                break
        if zp is None:
            continue
        for mname in ("metadata.json", sub.name + ".json", "manifest.json"):
            cand = sub / mname
            if cand.is_file():
                add(cand, zp, sub.name if SUBMISSION_ID_RE.fullmatch(sub.name) else "")
                break
    return pairs


def pull_from_dir(hive_dir, src_dir, submission_id: str = "") -> list:
    src = Path(src_dir)
    if not src.is_dir():
        raise RelayError(f"来源目录不存在: {src}")
    want = str(submission_id or "").strip()
    pairs = _discover_dir_pairs(src)
    if not pairs:
        raise RelayError("来源目录中没有可导入的提交（需要 <id>.zip+<id>.json 或 <id>/submission.zip+metadata.json）")
    prepared = []
    for mp, zp, hint in pairs:
        try:
            manifest = json.loads(mp.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RelayError(f"manifest 读取/解析失败 {mp.name}: {exc}")
        if not isinstance(manifest, dict):
            raise RelayError(f"manifest 不是 JSON 对象: {mp.name}")
        sid = str(manifest.get("submission_id") or "")
        if want and sid != want:
            continue
        if hint and sid and hint != sid:
            raise RelayError(f"文件名与 manifest submission_id 不一致: {mp.name}")
        try:
            data = zp.read_bytes()
        except OSError as exc:
            raise RelayError(f"提交包读取失败 {zp.name}: {exc}")
        # 先整批校验，任何一个坏条目都不会写入 inbox
        clean = validate_manifest(manifest, data)
        prepared.append((manifest, data, clean))
    if want and not prepared:
        raise RelayError(f"来源目录中未找到提交: {want}")
    if not prepared:
        raise RelayError("来源目录中没有可导入的提交")
    results = []
    for manifest, data, clean in prepared:
        results.append(import_submission(
            hive_dir, manifest, data, source="dir:" + str(src)))
    return results


# --------------------------------------------------------------------------- #
# HTTP 来源（hiveteam admin API）
# --------------------------------------------------------------------------- #
def _read_token_file(token_file) -> str:
    if not token_file:
        raise RelayError("URL 模式需要 --token-file")
    try:
        text = Path(token_file).read_text(encoding="utf-8")
    except OSError:
        raise RelayError("无法读取 token 文件")
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line[7:].strip() if line.lower().startswith("bearer ") else line
    raise RelayError("token 文件为空")


def _http_get(url: str, token: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, method="GET",
                                 headers={"Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise RelayError(f"HTTP {exc.code} 请求失败: {urllib.parse.urlparse(url).path}")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        raise RelayError("无法连接网关: " + _redact(str(reason)))


def _redact(text: str) -> str:
    return re.sub(r"(?i)(bearer\s+)\S+", r"\1***", str(text))


def pull_from_url(hive_dir, url: str, token_file: str, submission_id: str = "") -> list:
    base = str(url or "").strip().rstrip("/")
    if not base:
        raise RelayError("--url 不能为空")
    token = _read_token_file(token_file)
    want = str(submission_id or "").strip()
    list_url = base + "/api/agent/admin/submissions?status=pending_review"
    try:
        raw = _http_get(list_url, token)
        payload = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise RelayError("admin 列表响应不是合法 JSON")
    if not isinstance(payload, dict) or not isinstance(payload.get("submissions"), list):
        raise RelayError("admin 列表响应格式不正确")
    metas = payload["submissions"]
    if want:
        metas = [m for m in metas if isinstance(m, dict)
                 and str(m.get("submission_id") or "") == want]
    if not metas:
        if want:
            raise RelayError(f"未找到 pending 提交: {want}")
        return []
    prepared = []
    for meta in metas:
        if not isinstance(meta, dict):
            raise RelayError("admin 列表条目不是对象")
        sid = str(meta.get("submission_id") or "")
        if not SUBMISSION_ID_RE.fullmatch(sid):
            raise RelayError("admin 列表包含非法 submission_id")
        dl_url = base + "/api/agent/admin/submissions/" + sid + "/download"
        data = _http_get(dl_url, token)
        clean = validate_manifest(meta, data)
        prepared.append((meta, data, clean))
    results = []
    for meta, data, clean in prepared:
        results.append(import_submission(
            hive_dir, meta, data, source="url:" + base))
    return results


__all__ = [
    "SCHEMA", "RelayError", "validate_zip", "validate_manifest",
    "external_inbox_root", "submission_dir", "load_imported", "list_imported",
    "import_submission", "pull_from_dir", "pull_from_url",
]
