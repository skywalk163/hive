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

import fnmatch
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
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
DEFAULT_MAX_ENTRIES = 2000
DEFAULT_MAX_UNCOMPRESSED = 20 * 1024 * 1024
# 兼容旧引用；实际阈值每次经 _zip_limits() 从环境变量读取
MAX_ENTRIES = DEFAULT_MAX_ENTRIES
MAX_UNCOMPRESSED = DEFAULT_MAX_UNCOMPRESSED
TRIAL_SCHEMA = "external.trial/v1"
MAX_TRIAL_FILE_BYTES = 20 * 1024 * 1024
DEFAULT_VERIFY_TIMEOUT = 600

_SECRET_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[^\s'\"`,;]+"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"(?i)((?:access[_-]?token|token|password|passwd|secret|api[_-]?key)\s*[=:]\s*)[^\s'\"&]+"),
)
_ABS_PATH_RE = re.compile(r"(?<![\w:/])(?:[A-Za-z]:[\\/]|/)[^\s'\"`,;()\[\]]+")


def _redact(text) -> str:
    """脱敏错误信息：去掉 token/密码样式与绝对路径，避免泄露本机/仓库路径。"""
    out = str(text if text is not None else "")
    for pat in _SECRET_PATTERNS:
        if pat.groups:
            out = pat.sub(lambda m: m.group(1) + "***", out)
        else:
            out = pat.sub("***", out)
    out = _ABS_PATH_RE.sub("<path>", out)
    return out


class RelayError(Exception):
    def __init__(self, message=""):
        super().__init__(_redact(message))


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = int(str(raw).strip())
    except ValueError:
        return default
    return val if val >= minimum else default


def _zip_limits():
    """返回 (max_entries, max_uncompressed_bytes)；环境变量可覆盖，缺省 2000 项 / 20MB。"""
    return (
        _env_int("HIVE_EXTERNAL_MAX_ENTRIES", DEFAULT_MAX_ENTRIES),
        _env_int("HIVE_EXTERNAL_MAX_UNCOMPRESSED", DEFAULT_MAX_UNCOMPRESSED),
    )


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


def _norm_zip_name(name: str) -> str:
    norm = str(name or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    return "/".join(parts)


def _unsafe_zip_name(name: str) -> bool:
    if not name or "\x00" in name:
        return True
    norm = str(name).replace("\\", "/")
    if norm.startswith("/"):
        return True
    if re.match(r"^[A-Za-z]:", norm):
        return True
    parts = norm.split("/")
    if any(part == ".." for part in parts):
        return True
    return False


def validate_zip(data: bytes, *, max_file_bytes=None) -> dict:
    max_entries, max_uncompressed = _zip_limits()
    if not data:
        raise RelayError("提交包为空")
    # 压缩包本身大于「解压上限*2」时必然超限，提前拒绝
    if len(data) > max_uncompressed * 2:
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
        if len(infos) > max_entries:
            raise RelayError("zip 条目数超过上限")
        seen_paths = set()
        for info in infos:
            if _unsafe_zip_name(info.filename):
                raise RelayError("zip 含路径穿越或绝对路径")
            norm = _norm_zip_name(info.filename)
            key = norm.rstrip("/").casefold()
            if not key:
                raise RelayError("zip 条目路径不合法")
            if key in seen_paths:
                raise RelayError("zip 含重复路径")
            seen_paths.add(key)
            mode = (info.external_attr >> 16) & 0xFFFF
            fmt = stat.S_IFMT(mode)
            if fmt == stat.S_IFLNK:
                raise RelayError("zip 不允许符号链接")
            if fmt not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise RelayError("zip 不允许设备或特殊文件")
            if info.flag_bits & 0x1:
                raise RelayError("zip 不支持加密")
            size = int(info.file_size or 0)
            if size < 0 or size > max_uncompressed:
                raise RelayError("zip 单文件解压大小过大（超限）")
            if max_file_bytes is not None and size > int(max_file_bytes):
                raise RelayError("提交包单文件过大")
            total += size
            if total > max_uncompressed:
                raise RelayError("zip 解压总大小超限")
            if not info.is_dir():
                has_file = True
        if not has_file:
            raise RelayError("zip 内没有文件")
        # 有界解压校验 CRC：任何时刻实际解压字节不超过上限，防伪造头部 zip bomb
        actual_total = 0
        for info in infos:
            if info.is_dir():
                continue
            try:
                with zf.open(info) as fh:
                    while True:
                        chunk = fh.read(64 * 1024)
                        if not chunk:
                            break
                        actual_total += len(chunk)
                        if actual_total > max_uncompressed:
                            raise RelayError("zip 解压总大小超限")
            except RelayError:
                raise
            except (zipfile.BadZipFile, OSError, ValueError, RuntimeError, EOFError):
                raise RelayError("zip 损坏")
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


# --------------------------------------------------------------------------- #
# T-1625：external trial —— 临时 clone 到声明 base，应用 bundle/patch 并跑卡面 verify
# --------------------------------------------------------------------------- #
def _tail_text(text, lines=30):
    rows = str(text or "").replace("\r\n", "\n").splitlines()
    return "\n".join(rows[-int(lines):])


def _run_git(args, cwd, timeout=120):
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(["git"] + list(args), cwd=str(cwd), env=env,
                          capture_output=True, text=True, timeout=timeout)


def _git_err(proc):
    return _redact(_tail_text((proc.stderr or "") + "\n" + (proc.stdout or ""), 12).strip())


def _resolve_commit(repo, ref):
    proc = _run_git(["rev-parse", "--verify", str(ref) + "^{commit}"], repo)
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _resolve_branch_tip(repo, branch):
    for ref in ("refs/heads/" + branch, "refs/remotes/origin/" + branch, branch):
        sha = _resolve_commit(repo, ref)
        if sha:
            return sha
    return ""


def _validate_repo_relpath(raw: str) -> str:
    """校验并规范化仓库内相对路径：拒绝绝对路径/../.git/ADS 冒号。"""
    val = str(raw or "").strip()
    if not val:
        raise RelayError("补丁包含空路径")
    norm = val.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if (not norm or norm.startswith("/") or re.match(r"^[A-Za-z]:", norm)
            or "\x00" in norm):
        raise RelayError("路径越界或为绝对路径: " + val[:80])
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise RelayError("路径越界或为绝对路径: " + val[:80])
    if any(p.casefold() == ".git" for p in parts):
        raise RelayError("不允许修改 .git 或仓库外路径: " + val[:80])
    if any(":" in p for p in parts):
        raise RelayError("路径不合法: " + val[:80])
    return "/".join(parts)


def _ensure_in_worktree(clone, rel: str):
    """拒绝经符号链接或 .. 逃出临时工作树的路径。"""
    cur = Path(clone)
    for part in rel.split("/"):
        cur = cur / part
        try:
            if cur.is_symlink():
                raise RelayError("改动路径经符号链接越出工作树: " + rel[:80])
        except OSError:
            raise RelayError("改动路径不可检查: " + rel[:80])
    try:
        root = Path(clone).resolve()
        resolved = (Path(clone) / rel).resolve()
    except OSError:
        raise RelayError("改动路径无法解析: " + rel[:80])
    if resolved != root and root not in resolved.parents:
        raise RelayError("改动路径越出工作树: " + rel[:80])


def _bundle_changed_files(clone, base_sha, tip_sha):
    proc = _run_git(["diff", "--raw", "-z", "--no-renames", base_sha, tip_sha], clone)
    if proc.returncode != 0:
        raise RelayError("计算改动文件失败: " + _git_err(proc))
    tokens = (proc.stdout or "").split("\x00")
    changed = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if not tok:
            i += 1
            continue
        if not tok.startswith(":"):
            raise RelayError("无法解析 bundle 改动列表")
        fields = tok[1:].split()
        if len(fields) < 5:
            raise RelayError("无法解析 bundle 改动列表")
        new_mode = fields[1]
        path_tok = tokens[i + 1] if i + 1 < len(tokens) else ""
        i += 2
        rel = _validate_repo_relpath(path_tok)
        if new_mode == "120000":
            raise RelayError("bundle 不允许符号链接改动: " + rel[:80])
        if new_mode == "160000":
            raise RelayError("bundle 不允许子模块改动: " + rel[:80])
        _ensure_in_worktree(clone, rel)
        changed.append(rel)
    return changed


def _normalize_allowed(paths):
    out = []
    for raw in paths or []:
        text = str(raw or "").strip().replace("\\", "/")
        while text.startswith("./"):
            text = text[2:]
        if text:
            out.append(text)
    return out


def _path_allowed(path, allowed):
    p = str(path or "").replace("\\", "/")
    for pat in allowed:
        if p == pat or fnmatch.fnmatch(p, pat):
            return True
        if pat.endswith("/") and p.startswith(pat):
            return True
        if not any(ch in pat for ch in "*?[") and p.startswith(pat.rstrip("/") + "/"):
            return True
    return False


def _parse_patch_paths(text: str) -> set:
    paths = set()
    for line in text.splitlines():
        if re.match(r"^(?:new file mode|old mode|new mode) 120000\b", line.strip()):
            raise RelayError("补丁不允许符号链接改动")
        m = re.match(r"^diff --git a/(.+) b/(.+)$", line)
        if m:
            paths.add(m.group(1).strip())
            paths.add(m.group(2).strip())
            continue
        m = re.match(r"^--- (?:a/)?([^\t]+)", line)
        if m:
            val = m.group(1).strip()
            if val not in ("/dev/null", "dev/null"):
                paths.add(val)
            continue
        m = re.match(r"^\+\+\+ (?:b/)?([^\t]+)", line)
        if m:
            val = m.group(1).strip()
            if val not in ("/dev/null", "dev/null"):
                paths.add(val)
            continue
        m = re.match(r"^(?:rename from|rename to|copy from|copy to) (.+)$", line)
        if m:
            paths.add(m.group(1).strip())
    clean = set()
    for raw in paths:
        val = raw.strip().strip('"')
        if not val:
            continue
        clean.add(_validate_repo_relpath(val))
    return clean


def _extract_trial_payload(data: bytes):
    """校验 zip 并取出 bundle 或 unified patch 条目，返回 (kind, [(name, bytes)])。"""
    validate_zip(data, max_file_bytes=MAX_TRIAL_FILE_BYTES)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        files = [i for i in zf.infolist() if not i.is_dir()]
        bundles = [i for i in files if i.filename.lower().endswith(".bundle")]
        patches = [i for i in sorted(files, key=lambda x: x.filename)
                   if i.filename.lower().endswith((".patch", ".diff"))]
        if bundles and patches:
            raise RelayError("提交包同时包含 bundle 与 patch，拒绝")
        if len(bundles) > 1:
            raise RelayError("提交包包含多个 git bundle，拒绝")
        if bundles:
            b = zf.read(bundles[0])
            if not (b.startswith(b"# v2 git bundle") or b.startswith(b"# v3 git bundle")):
                raise RelayError("bundle 文件头非法")
            return "bundle", [(bundles[0].filename, b)]
        if patches:
            return "patch", [(p.filename, zf.read(p)) for p in patches]
        if len(files) == 1:
            b = zf.read(files[0])
            head = b[:4096]
            if b"GIT binary patch" in head or b"\x00" in head:
                raise RelayError("只支持文本 unified patch")
            if b"diff --git " in head or (head.startswith(b"--- ") and b"\n+++ " in head):
                return "patch", [(files[0].filename, b)]
    raise RelayError("提交包内未找到 git bundle 或 unified patch")


def _default_verify_runner(cmd, cwd, timeout):
    try:
        proc = subprocess.run(cmd, shell=True, cwd=str(cwd), capture_output=True,
                              text=True, timeout=timeout)
        return proc.returncode, _tail_text((proc.stdout or "") + (proc.stderr or ""))
    except subprocess.TimeoutExpired:
        return 124, f"timeout after {timeout}s"
    except OSError as exc:
        return 1, str(exc)


def trial_submission(hive_dir, submission_id, *, repo_path, card, verify_runner=None,
                     keep=False, verify_timeout=DEFAULT_VERIFY_TIMEOUT) -> dict:
    """隔离试跑：clone 到提交声明 base → 应用 bundle/patch → 跑卡面 verify。

    成功/verify 失败都返回 `external.trial/v1` 结果（ok 区分）；前置/安全/
    冲突校验失败抛 RelayError。绝不写主仓 main。无论成败清理临时目录（keep 除外）。
    """
    sid = str(submission_id or "").strip()
    if not SUBMISSION_ID_RE.fullmatch(sid):
        raise RelayError("submission_id 不合法")
    meta = load_imported(hive_dir, sid)
    if not meta:
        raise RelayError(f"未找到已导入提交: {sid}")
    target = submission_dir(hive_dir, sid)
    try:
        data = (target / "submission.zip").read_bytes()
    except OSError:
        raise RelayError(f"提交包文件缺失: {sid}")
    if int(meta.get("size") or -1) != len(data) or not hmac.compare_digest(
            _sha256_hex(data), str(meta.get("sha256") or "")):
        raise RelayError("提交包与 metadata sha256/size 不一致")
    base = str(meta.get("base") or "").strip()
    if not base:
        raise RelayError("提交未声明 base")
    card = dict(card or {})
    card_base = str(card.get("base") or "").strip()
    card_id = str(card.get("id") or meta.get("card_id") or "").strip()
    src_repo = Path(repo_path).expanduser().resolve()
    if not (src_repo / ".git").exists():
        raise RelayError(f"代码仓不是 git 仓库: {src_repo}")
    base_sha = _resolve_commit(src_repo, base)
    if not base_sha:
        if card_base and base != card_base:
            raise RelayError(f"base 不匹配（base 不存在）: 声明 base 不在卡面允许的 base 分支（卡面={card_base}）")
        raise RelayError(f"base 不存在: {base}")
    if card_base:
        tip_sha = _resolve_branch_tip(src_repo, card_base)
        if not tip_sha:
            raise RelayError(f"base 不匹配: 卡面 base 分支不存在: {card_base}")
        anc = _run_git(["merge-base", "--is-ancestor", base_sha, tip_sha], src_repo)
        if anc.returncode != 0:
            raise RelayError(f"base 不匹配: 提交 base 不是卡面 base 分支 {card_base} 的祖先")
    kind, parts = _extract_trial_payload(data)
    allowed = _normalize_allowed(card.get("paths") or [])
    runner = verify_runner or _default_verify_runner
    tmp_root = Path(tempfile.mkdtemp(prefix="hive-external-trial-" + sid[-8:] + "-"))
    clone = tmp_root / "repo"
    try:
        proc = _run_git(["clone", "-q", "--no-hardlinks", str(src_repo), str(clone)],
                        tmp_root, timeout=180)
        if proc.returncode != 0:
            raise RelayError("临时 clone 失败: " + _git_err(proc))
        proc = _run_git(["checkout", "-q", "--detach", base_sha], clone)
        if proc.returncode != 0:
            _run_git(["fetch", "-q", str(src_repo),
                      "refs/heads/*:refs/remotes/src/*", base_sha], clone)
            proc = _run_git(["checkout", "-q", "--detach", base_sha], clone)
            if proc.returncode != 0:
                raise RelayError("临时仓切换到 base 失败: " + _git_err(proc))
        if kind == "bundle":
            bname, bdata = parts[0]
            bundle_path = tmp_root / "submission.bundle"
            bundle_path.write_bytes(bdata)
            proc = _run_git(["bundle", "list-heads", str(bundle_path)], tmp_root)
            if proc.returncode != 0:
                raise RelayError("git bundle 无法解析: " + _git_err(proc))
            heads = [ln.split() for ln in proc.stdout.splitlines() if ln.strip()]
            if not heads or len(heads[0]) < 2:
                raise RelayError("git bundle 没有可用 ref")
            ref = heads[0][1]
            proc = _run_git(["fetch", "-q", str(bundle_path), ref], clone)
            if proc.returncode != 0:
                raise RelayError("bundle 应用失败（可能缺 prereq 或 base 不匹配）: "
                                 + _git_err(proc))
            proc = _run_git(["rev-parse", "FETCH_HEAD"], clone)
            if proc.returncode != 0:
                raise RelayError("bundle 解析 FETCH_HEAD 失败")
            tip_sha = proc.stdout.strip()
            proc = _run_git(["merge-base", "--is-ancestor", base_sha, tip_sha], clone)
            if proc.returncode != 0:
                raise RelayError("bundle 与声明 base 不匹配（base 不是其祖先）")
            changed = _bundle_changed_files(clone, base_sha, tip_sha)
            outside = sorted(p for p in changed if not _path_allowed(p, allowed))
            if outside:
                raise RelayError("改动越界（不在卡面 paths）: " + ", ".join(outside))
            proc = _run_git(["checkout", "-q", "--detach", tip_sha], clone)
            if proc.returncode != 0:
                raise RelayError("bundle 切换到结果提交失败: " + _git_err(proc))
        else:
            for idx, (fname, pdata) in enumerate(parts):
                if b"\x00" in pdata or b"GIT binary patch" in pdata:
                    raise RelayError("只支持文本 unified patch")
                try:
                    text = pdata.decode("utf-8")
                except UnicodeDecodeError:
                    raise RelayError("patch 必须是 UTF-8 文本")
                touched = _parse_patch_paths(text)
                outside = sorted(p for p in touched if not _path_allowed(p, allowed))
                if outside:
                    raise RelayError("补丁改动越界（不在卡面 paths）: " + ", ".join(outside))
                for rel in sorted(touched):
                    _ensure_in_worktree(clone, rel)
                ppath = tmp_root / f"input_{idx}.patch"
                ppath.write_text(text, encoding="utf-8")
                proc = _run_git(["apply", "--check", "--whitespace=nowarn", str(ppath)], clone)
                if proc.returncode != 0:
                    raise RelayError("补丁无法应用（冲突或格式错误）: " + _git_err(proc))
                proc = _run_git(["apply", "--whitespace=nowarn", str(ppath)], clone)
                if proc.returncode != 0:
                    raise RelayError("补丁应用失败: " + _git_err(proc))
            _run_git(["add", "-A"], clone)
            proc = _run_git(["diff", "--cached", "--name-only", "-z", base_sha], clone)
            if proc.returncode != 0:
                raise RelayError("计算改动文件失败: " + _git_err(proc))
            changed = []
            for raw in (proc.stdout or "").split("\x00"):
                if not raw.strip():
                    continue
                rel = _validate_repo_relpath(raw)
                changed.append(rel)
        outside = sorted(p for p in changed if not _path_allowed(p, allowed))
        if outside:
            raise RelayError("改动越界（不在卡面 paths）: " + ", ".join(outside))
        verify_cmds = [str(c) for c in (card.get("verify") or []) if str(c).strip()]
        results = []
        all_ok = True
        for cmd in verify_cmds:
            try:
                res = runner(cmd, clone, int(verify_timeout))
                if isinstance(res, dict):
                    code = int(res.get("code", 1))
                    tail = str(res.get("tail") or "")
                elif isinstance(res, tuple):
                    code, tail = int(res[0]), str(res[1] or "")
                else:
                    code = int(getattr(res, "returncode", 1))
                    tail = _tail_text((getattr(res, "stdout", "") or "")
                                      + (getattr(res, "stderr", "") or ""))
            except Exception as exc:  # noqa: BLE001
                if "TimeoutExpired" in type(exc).__name__:
                    code, tail = 124, f"timeout after {int(verify_timeout)}s"
                else:
                    code, tail = 1, str(exc)[:500]
            if code != 0:
                all_ok = False
            results.append({"cmd": cmd, "code": code, "tail": _redact(tail)[-4000:]})
        return {
            "schema": TRIAL_SCHEMA,
            "ok": bool(all_ok),
            "submission_id": sid,
            "card": card_id,
            "base": base,
            "changed_files": sorted(set(changed)),
            "verify": results,
            "worktree": str(clone) if keep else "",
        }
    finally:
        if not keep:
            shutil.rmtree(tmp_root, ignore_errors=True)


__all__ = [
    "SCHEMA", "RelayError", "validate_zip", "validate_manifest",
    "external_inbox_root", "submission_dir", "load_imported", "list_imported",
    "import_submission", "pull_from_dir", "pull_from_url",
    "TRIAL_SCHEMA", "trial_submission",
]
