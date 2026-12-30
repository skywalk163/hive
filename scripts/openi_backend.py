#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OpenI 数据集/模型上传下载后端适配（FDE v0.7，T-1633 起）。

统一接口（artifact_relay.py 的 push/pull 通过这里搬运大文件）：
    upload_dataset(local_path, dataset_name, meta=None) -> remote_ref
    download_dataset(remote_ref, dest, expected_sha256=None, expected_size=None) -> dict
    upload_model(local_path, model_name, meta=None) -> remote_ref
    download_model(remote_ref, dest, expected_sha256=None, expected_size=None) -> dict
    probe() -> dict

凭据与配置（全部来自环境变量，令牌绝不落盘/进日志/进错误信息）：
    OPENI_TOKEN            启智访问令牌（必须；缺失时报可诊断错误）
    OPENI_API_BASE         平台地址，缺省 https://openi.pcl.ac.cn
    OPENI_DATASET_REPO     数据集目标（项目 user/project 或逻辑名）
    OPENI_DATASET_CLUSTER  openi CLI 用算力集群（缺省 gpu）
    OPENI_DATASET_NAME     缺省数据集名（dataset_name 未给时）
    OPENI_MODEL_REPO       模型仓库（如 user/project 或 user/project/model）
    OPENI_MODEL_NAME       缺省模型名（model_name 未给时）
    OPENI_TRANSPORT        auto|http|cli（缺省 auto：注入 client 用 http；有 openi CLI 用 cli；否则 http）
    HIVE_OPENI_BACKEND     fake 时改用本地假 OpenI 存储（演练/测试，无需真实凭据）
    HIVE_OPENI_FAKE_STORE  fake 后端的本地仓库目录

remote_ref 形态：openi://<dataset|model>/<target>/<filename>

下载缓存（T-1642）：
    - 缓存目录由 HIVE_OPENI_CACHE 指定，缺省 ~/.hive/openi_cache（自动创建）；
      HIVE_OPENI_CACHE=off/none/0/false 可禁用；pytest 下未显式指定时自动禁用
      （避免测试共享 ~/.hive 缓存产生脏命中）；
    - 键 = sha256(backend + remote_ref + sha256)[:32]，布局
      <cache>/<key>.bin + <cache>/<key>.meta.json（schema hive.openi.cache/v1）；
    - 命中且 .bin 的 sha256/size 与 meta 一致 → 直接流式复制落盘并返回
      cache_hit=true（不请求远端）；缓存被篡改/坏 meta → 自动失效重下；
      远端版本变（同 remote_ref 但 sha256 变）→ 新键未命中重下并让旧条目失效；
    - `cache-gc [--max-age-days N] [--apply]` 清理超过 N 天（缺省 30）未使用
      的缓存条目（默认 dry-run，--apply 才真删）。

传输韧性（T-1635）：
    - 分片上传写断点文件 `<local_path>.part.json`（schema
      hive.openi.upload_checkpoint/v1，completed_chunks 记录已完成分片）；
      重试/重跑自动跳过已完成分片，成功后删除断点；非重试错误（4xx）会尽力
      清理远端上传会话并删除断点，不留毒断点；
    - 下载按 Range 分块续传（bytes=offset-end），单次调用内失败从已收字节
      继续，重试耗尽/校验失败清理半截临时文件；
    - 网络异常/HTTP 5xx/429 指数退避重试（base 0.5s × 2^n），--max-retries
      控制重试次数、--timeout 控制单次请求超时（秒）、--chunk-size 控制分片；
    - 所有错误文本统一经令牌脱敏（绝不出现 OPENI_TOKEN 原文）。

CLI：
    python scripts/openi_backend.py probe [--json]
    python scripts/openi_backend.py upload-dataset <file> [--name 名] [--dry-run] [--json]
    python scripts/openi_backend.py download-dataset <remote_ref> --dest DIR [--dry-run] [--json]
    python scripts/openi_backend.py upload-model <file> [--name 名] [--dry-run] [--json]
    python scripts/openi_backend.py download-model <remote_ref> --dest DIR [--dry-run] [--json]
    （通用选项：--chunk-size N / --max-retries N / --timeout 秒 / --backoff 秒）

退出码：0 成功 / 1 校验失败 / 2 参数或配置错误（含缺 token）/ 3 传输失败。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

EXIT_OK = 0
EXIT_CHECK = 1
EXIT_USAGE = 2
EXIT_TRANSFER = 3

BACKEND_NAME = "openi"
DEFAULT_API_BASE = "https://openi.pcl.ac.cn"
DEFAULT_CLUSTER = "gpu"
DEFAULT_CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB
DEFAULT_MAX_RETRIES = 3
DEFAULT_TIMEOUT = 60.0
DEFAULT_BACKOFF = 0.5

UPLOAD_CHECKPOINT_SCHEMA = "hive.openi.upload_checkpoint/v1"

OPENI_CACHE_SCHEMA = "hive.openi.cache/v1"
CACHE_GC_SCHEMA = "hive.openi.cache_gc/v1"
DEFAULT_CACHE_MAX_AGE_DAYS = 30.0

HASH_CHUNK = 1024 * 1024


class OpenIBackendError(Exception):
    """OpenI 后端错误：带机器可读 code、是否可重试与建议退出码。"""

    def __init__(self, message: str, code: str = "error",
                 retryable: bool = False):
        super().__init__(str(message))
        self.code = str(code)
        self.retryable = bool(retryable)

    @property
    def exit_code(self) -> int:
        if self.code in ("missing_token", "missing_config", "bad_args",
                         "unsupported"):
            return EXIT_USAGE
        if self.code in ("checksum_mismatch", "verify_failed"):
            return EXIT_CHECK
        return EXIT_TRANSFER


class HttpTransportError(OpenIBackendError):
    """底层网络异常（超时/连接失败等）统一成可重试的传输错误。"""

    def __init__(self, message: str):
        super().__init__(message, code="transport", retryable=True)


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_file(path, chunk_size: int = HASH_CHUNK) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(chunk_size)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def _dump_json(data, indent: int = 2) -> str:
    return json.dumps(data, ensure_ascii=False, indent=indent) + "\n"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _unlink_quiet(path) -> None:
    try:
        Path(path).unlink()
    except OSError:
        pass


def redact_secret(text, *secrets) -> str:
    """把错误文本里的令牌/敏感串替换成 ***（绝不回显凭据）。"""
    out = str(text)
    for sec in secrets:
        s = str(sec or "")
        if len(s) >= 4 and s in out:
            out = out.replace(s, "***")
    return out


def _env_first(env, names, default=""):
    for n in names:
        v = env.get(n)
        if v is not None and str(v).strip() != "":
            return str(v).strip()
    return default


def _safe_filename(name: str) -> str:
    raw = str(name or "").replace("\\", "/")
    base = raw.rsplit("/", 1)[-1].strip()
    if not base or base in (".", "..") or ":" in base or "\x00" in base:
        return "download.bin"
    return base


def _parse_remote_ref(remote_ref: str):
    """openi://<kind>/<target...>/<filename> → (kind, target, filename)。"""
    raw = str(remote_ref or "").strip()
    if not raw.startswith("openi://"):
        raise OpenIBackendError(
            f"remote_ref 非法（应以 openi:// 开头）：{raw!r}", code="bad_args")
    rest = raw[len("openi://"):].split("?", 1)[0].strip("/")
    parts = [p for p in rest.split("/") if p]
    if len(parts) < 3 or parts[0] not in ("dataset", "model"):
        raise OpenIBackendError(
            f"remote_ref 非法（应形如 openi://dataset/<目标>/<文件名>）：{raw!r}",
            code="bad_args")
    kind = parts[0]
    filename = parts[-1]
    target = "/".join(parts[1:-1])
    return kind, target, filename


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
class OpenIConfig:
    """从环境变量读取的 OpenI 配置（令牌只在内存，不落盘不打印）。"""

    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.token = str(env.get("OPENI_TOKEN") or "").strip()
        self.api_base = str(
            env.get("OPENI_API_BASE") or DEFAULT_API_BASE).strip().rstrip("/")
        self.dataset_repo = _env_first(env, ("OPENI_DATASET_REPO", "OPENI_DATASET_ID"))
        self.dataset_name = _env_first(env, ("OPENI_DATASET_NAME",))
        self.dataset_cluster = _env_first(
            env, ("OPENI_DATASET_CLUSTER",), DEFAULT_CLUSTER)
        self.model_repo = _env_first(env, ("OPENI_MODEL_REPO", "OPENI_MODEL_ID"))
        self.model_name = _env_first(env, ("OPENI_MODEL_NAME",))
        self.transport = str(env.get("OPENI_TRANSPORT") or "").strip().lower()
        self.cache_dir = default_cache_dir(env)

    @property
    def token_present(self) -> bool:
        return bool(self.token)

    def redact(self, text) -> str:
        return redact_secret(text, self.token)

    def public_summary(self) -> dict:
        """可安全打印/落盘的配置摘要（不含令牌原文）。"""
        return {
            "api_base": self.api_base,
            "token_present": self.token_present,
            "dataset_repo": self.dataset_repo,
            "dataset_name": self.dataset_name,
            "dataset_cluster": self.dataset_cluster,
            "model_repo": self.model_repo,
            "model_name": self.model_name,
            "transport": self.transport or "auto",
            "cache_dir": self.cache_dir,
        }


# --------------------------------------------------------------------------- #
# HTTP 传输（可注入 stub client）
# --------------------------------------------------------------------------- #
class HttpResponse:
    __slots__ = ("status", "headers", "body")

    def __init__(self, status: int, headers=None, body: bytes = b""):
        self.status = int(status)
        self.headers = {str(k).lower(): v for k, v in (headers or {}).items()}
        self.body = bytes(body or b"")


class UrllibHttpClient:
    """默认 HTTP client：标准库 urllib，不引入第三方依赖。"""

    def request(self, method, url, headers=None, data=None, timeout=None):
        req = urllib.request.Request(url, data=data, method=method.upper())
        for k, v in (headers or {}).items():
            req.add_header(str(k), str(v))
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return HttpResponse(getattr(resp, "status", 200), hdrs, body)
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read()
            except Exception:  # noqa: BLE001
                body = b""
            hdrs = {}
            try:
                hdrs = {k.lower(): v for k, v in (exc.headers or {}).items()}
            except Exception:  # noqa: BLE001
                hdrs = {}
            return HttpResponse(exc.code, hdrs, body)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise HttpTransportError(f"HTTP 请求失败：{exc}") from exc


def _json_body(resp: HttpResponse, what: str):
    try:
        return json.loads(resp.body.decode("utf-8")) if resp.body else {}
    except (UnicodeDecodeError, ValueError) as exc:
        raise OpenIBackendError(
            f"{what} 响应不是合法 JSON：{exc}", code="bad_response") from exc


# --------------------------------------------------------------------------- #
# 下载缓存（T-1642，hive.openi.cache/v1）
# --------------------------------------------------------------------------- #
def default_cache_dir(env=None) -> str:
    """缓存目录：HIVE_OPENI_CACHE，缺省 ~/.hive/openi_cache。

    返回空串 = 禁用缓存：
      - 显式 HIVE_OPENI_CACHE=off/none/0/false/disabled；
      - 在 pytest 里且没有显式指定 HIVE_OPENI_CACHE（避免测试共享 ~/.hive
        缓存产生脏命中/污染用户 home，生产环境不受影响）。
    """
    env = os.environ if env is None else env
    raw = str(env.get("HIVE_OPENI_CACHE") or "").strip()
    if raw.lower() in ("off", "none", "0", "false", "disabled"):
        return ""
    if raw:
        return str(Path(raw).expanduser())
    if str(env.get("PYTEST_CURRENT_TEST") or "").strip():
        return ""
    return str(Path.home() / ".hive" / "openi_cache")


def _parse_ts(value):
    s = str(value or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def cache_key(backend: str, remote_ref: str, sha256) -> str:
    """缓存键 = sha256(backend + remote_ref + sha256)[:32]（稳定、文件名安全）。"""
    material = f"{backend}\x00{remote_ref}\x00{str(sha256 or '').lower()}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def cache_entry_paths(cache_dir, key: str):
    d = Path(cache_dir)
    return d / f"{key}.bin", d / f"{key}.meta.json"


def _cache_read_meta(meta_path: Path):
    try:
        data = json.loads(Path(meta_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != OPENI_CACHE_SCHEMA:
        return None
    return data


def cache_invalidate(cache_dir, key: str) -> None:
    bin_p, meta_p = cache_entry_paths(cache_dir, key)
    _unlink_quiet(bin_p)
    _unlink_quiet(meta_p)


def _iter_cache_entries(cache_dir):
    """列出缓存目录里带合法 meta 的条目：[(key, bin路径, meta路径, meta)]。"""
    d = Path(cache_dir)
    if not d.is_dir():
        return []
    out = []
    for meta_p in sorted(d.glob("*.meta.json")):
        meta = _cache_read_meta(meta_p)
        if meta is None:
            continue
        key = meta_p.name[:-len(".meta.json")]
        out.append((key, d / f"{key}.bin", meta_p, meta))
    return out


def cache_lookup(cache_dir, backend: str, remote_ref: str, sha256=None):
    """命中且 sha256/size 校验通过 → {key, bin, meta}；坏缓存自动失效删除返回 None。"""
    d = Path(cache_dir)
    candidates = []
    if sha256:
        key = cache_key(backend, remote_ref, sha256)
        bin_p, meta_p = cache_entry_paths(d, key)
        if meta_p.is_file():
            candidates.append((key, bin_p, meta_p))
    else:
        for key, bin_p, meta_p, meta in _iter_cache_entries(d):
            if meta.get("backend") == backend \
                    and meta.get("remote_ref") == remote_ref:
                candidates.append((key, bin_p, meta_p))
    for key, bin_p, meta_p in candidates:
        meta = _cache_read_meta(meta_p)
        if meta is None:
            cache_invalidate(d, key)
            continue
        if str(meta.get("backend") or "") != backend \
                or str(meta.get("remote_ref") or "") != remote_ref:
            cache_invalidate(d, key)
            continue
        want_sha = str(meta.get("sha256") or "")
        if not want_sha or (sha256 and want_sha != str(sha256).lower()):
            cache_invalidate(d, key)
            continue
        if not bin_p.is_file():
            cache_invalidate(d, key)
            continue
        try:
            actual = sha256_file(bin_p)
            actual_size = bin_p.stat().st_size
        except OSError:
            cache_invalidate(d, key)
            continue
        if actual != want_sha or (
                meta.get("size") is not None
                and actual_size != int(meta.get("size"))):
            cache_invalidate(d, key)  # 缓存被篡改/损坏 → 失效重下
            continue
        meta["last_used_at"] = _now_iso()
        meta["last_verified_at"] = meta["last_used_at"]
        try:
            _atomic_write_text(meta_p, _dump_json(meta))
        except OSError:
            pass
        return {"key": key, "bin": bin_p, "meta": meta}
    return None


def cache_store(cache_dir, backend: str, remote_ref: str, expected_sha256,
                actual_sha256: str, size: int, src_path) -> dict:
    """把已校验文件写入缓存；同 (backend, remote_ref) 的旧版本条目自动失效。"""
    d = Path(cache_dir)
    d.mkdir(parents=True, exist_ok=True)
    key = cache_key(backend, remote_ref, expected_sha256 or actual_sha256)
    bin_p, meta_p = cache_entry_paths(d, key)
    for old_key, _b, _m, old_meta in _iter_cache_entries(d):
        if old_key == key:
            continue
        if old_meta.get("backend") == backend \
                and old_meta.get("remote_ref") == remote_ref:
            cache_invalidate(d, old_key)  # 远端版本变 → 旧缓存自动失效
    tmp = d / f".{key}.bin.tmp.{os.getpid()}"
    try:
        with open(src_path, "rb") as fin, open(tmp, "wb") as fout:
            while True:
                block = fin.read(HASH_CHUNK)
                if not block:
                    break
                fout.write(block)
        os.replace(tmp, bin_p)
    finally:
        _unlink_quiet(tmp)
    now = _now_iso()
    prev = _cache_read_meta(meta_p) or {}
    meta = {
        "schema": OPENI_CACHE_SCHEMA, "key": key, "backend": backend,
        "remote_ref": remote_ref, "sha256": actual_sha256, "size": int(size),
        "expected_sha256": expected_sha256 or None,
        "created_at": prev.get("created_at") or now,
        "last_used_at": now, "last_verified_at": now,
    }
    _atomic_write_text(meta_p, _dump_json(meta))
    return {"key": key, "bin": bin_p, "meta": meta}


def cleanup_cache(cache_dir=None, max_age_days=DEFAULT_CACHE_MAX_AGE_DAYS,
                  apply: bool = True, now=None) -> dict:
    """清理超过 max_age_days 未使用的缓存条目（默认只报告，apply=True 才删）。"""
    d = Path(cache_dir).expanduser() if cache_dir else default_cache_dir()
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    candidates = []
    kept = 0
    freed = 0
    for key, bin_p, meta_p, meta in _iter_cache_entries(d):
        ts = _parse_ts(meta.get("last_used_at")) or _parse_ts(meta.get("created_at"))
        age_days = None if ts is None else (now_dt - ts).total_seconds() / 86400.0
        expired = age_days is None or age_days > float(max_age_days)
        if not expired:
            kept += 1
            continue
        size = bin_p.stat().st_size if bin_p.is_file() else 0
        candidates.append({
            "key": key, "remote_ref": meta.get("remote_ref"),
            "sha256": meta.get("sha256"), "size": size,
            "age_days": None if age_days is None else round(age_days, 2),
        })
        freed += size
    removed = []
    if apply:
        for c in candidates:
            cache_invalidate(d, c["key"])
            removed.append(c)
    return {
        "schema": CACHE_GC_SCHEMA, "cache_dir": str(d),
        "max_age_days": float(max_age_days),
        "mode": "apply" if apply else "dry-run",
        "candidates": candidates, "removed": removed,
        "removed_count": len(removed) if apply else 0,
        "kept": kept,
        "freed_bytes": freed if apply else 0,
        "would_free_bytes": freed,
    }


# --------------------------------------------------------------------------- #
# OpenI 后端
# --------------------------------------------------------------------------- #
class OpenIBackend:
    """OpenI 数据集/模型后端适配（HTTP 分片协议 / openi CLI 两种传输）。"""

    backend_name = BACKEND_NAME

    def __init__(self, config=None, env=None, http_client=None,
                 cli_runner=None, which=None, dry_run=False,
                 chunk_size=DEFAULT_CHUNK_SIZE, sleep=None,
                 max_retries=DEFAULT_MAX_RETRIES, timeout=DEFAULT_TIMEOUT,
                 backoff=DEFAULT_BACKOFF):
        self.cfg = config if config is not None else OpenIConfig(env)
        self.http = http_client if http_client is not None else UrllibHttpClient()
        self._injected_http = http_client is not None
        self._cli_runner = cli_runner
        self._which = which or shutil.which
        self.dry_run = bool(dry_run)
        self.chunk_size = int(chunk_size)
        if self.chunk_size <= 0:
            raise OpenIBackendError(
                f"chunk_size 必须为正整数：{chunk_size}", code="bad_args")
        self.max_retries = int(max_retries)
        if self.max_retries < 0:
            raise OpenIBackendError(
                f"max_retries 不能为负：{max_retries}", code="bad_args")
        self.timeout = float(timeout)
        if self.timeout <= 0:
            raise OpenIBackendError(
                f"timeout 必须为正数：{timeout}", code="bad_args")
        self.backoff = float(backoff)
        if self.backoff < 0:
            raise OpenIBackendError(
                f"backoff 不能为负：{backoff}", code="bad_args")
        self._sleep = sleep or time.sleep
        self.last_plan = None

    # ---- 传输选择与凭据 ----
    def _find_cli(self, name: str) -> str:
        try:
            found = self._which(name)
        except Exception:  # noqa: BLE001
            found = None
        return str(found) if found else ""

    @property
    def transport(self) -> str:
        t = self.cfg.transport
        if t in ("http", "cli"):
            return t
        if self._injected_http:
            return "http"
        if self._find_cli("openi"):
            return "cli"
        return "http"

    def _require_token(self) -> str:
        if not self.cfg.token_present:
            raise OpenIBackendError(
                "缺少环境变量 OPENI_TOKEN：请先在当前环境设置启智访问令牌"
                "（export OPENI_TOKEN=...，只在内存使用，本工具不落盘不打印）；"
                "也可加 --dry-run 仅查看传输计划",
                code="missing_token")
        return self.cfg.token

    def _auth_headers(self) -> dict:
        return {"Authorization": f"Bearer {self._require_token()}"}

    def _request(self, method, url, headers=None, data=None, timeout=None):
        """统一 HTTP 出口：异常统一成 OpenIBackendError 并对令牌脱敏。"""
        try:
            return self.http.request(method, url, headers=headers, data=data,
                                     timeout=timeout)
        except OpenIBackendError as exc:
            raise OpenIBackendError(self.cfg.redact(str(exc)), code=exc.code,
                                    retryable=exc.retryable) from exc
        except Exception as exc:  # noqa: BLE001 - 第三方 client 的异常也脱敏
            raise HttpTransportError(
                self.cfg.redact(f"HTTP 请求异常：{exc}")) from exc

    def _redact_plan(self, headers: dict) -> dict:
        out = {}
        for k, v in headers.items():
            if k.lower() in ("authorization", "token", "x-token"):
                out[k] = "Bearer ***" if str(v).lower().startswith("bearer") else "***"
            else:
                out[k] = v
        return out

    # ---- 重试 / 断点辅助（T-1635） ----
    def _backoff_delay(self, attempt: int) -> float:
        """第 attempt 次失败后的指数退避秒数（base × 2^(attempt-1)）。"""
        return float(self.backoff) * (2 ** max(0, int(attempt) - 1))

    def _request_retry(self, method, url, what, headers=None, data=None,
                       timeout=None, ok_statuses=None):
        """带指数退避重试的请求：网络异常/HTTP 5xx/429 重试 max_retries 次。"""
        attempts = 0
        last_exc = None
        while True:
            attempts += 1
            try:
                resp = self._request(
                    method, url, headers=headers, data=data,
                    timeout=(self.timeout if timeout is None else timeout))
                status = int(getattr(resp, "status", 0) or 0)
                if ok_statuses is not None:
                    if status in ok_statuses or (200 <= status < 300):
                        return resp
                elif 200 <= status < 300:
                    return resp
                self._raise_for_status(resp, what)  # 非 2xx：按 retryable 决定
            except OpenIBackendError as exc:
                last_exc = exc
                if not exc.retryable or attempts > self.max_retries:
                    break
            if attempts <= self.max_retries:
                delay = self._backoff_delay(attempts)
                if delay > 0:
                    self._sleep(delay)
        raise OpenIBackendError(
            self.cfg.redact(f"{what} 失败（已尝试 {attempts} 次）：{last_exc}"),
            code=str(getattr(last_exc, "code", "transport")),
            retryable=bool(getattr(last_exc, "retryable", False)))

    @staticmethod
    def _checkpoint_path(src: Path) -> Path:
        return src.with_name(src.name + ".part.json")

    @staticmethod
    def _load_checkpoint(path: Path, expects: dict):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or \
                data.get("schema") != UPLOAD_CHECKPOINT_SCHEMA:
            return None
        for key, value in expects.items():
            if data.get(key) != value:
                return None
        return data

    @staticmethod
    def _save_checkpoint(path: Path, data: dict) -> None:
        data["updated_at"] = _now_iso()
        try:
            _atomic_write_text(path, _dump_json(data))
        except OSError:
            pass

    def _abort_remote_upload(self, kind: str, target: str, upload_id: str) -> None:
        """尽力清理远端未完成的上传会话（DELETE），失败不影响主错误。"""
        try:
            url = self._api_url(kind, target, "upload", upload_id)
            self._request("DELETE", url, headers=self._auth_headers(),
                          timeout=min(self.timeout, 10.0))
        except Exception:  # noqa: BLE001 - best-effort
            pass

    # ---- probe ----
    def probe(self) -> dict:
        cli = self._find_cli("openi")
        bridge = self._find_cli("openi-bridge")
        transport = self.transport
        ok = self.cfg.token_present or (transport == "cli" and bool(cli))
        return {
            "schema": "hive.openi.probe/v1",
            "backend": self.backend_name,
            "ok": bool(ok),
            "transport": transport,
            "token_present": self.cfg.token_present,
            "api_base": self.cfg.api_base,
            "cli": {"openi": bool(cli), "openi_bridge": bool(bridge)},
            "datasets": {
                "repo": self.cfg.dataset_repo,
                "name": self.cfg.dataset_name,
                "cluster": self.cfg.dataset_cluster,
            },
            "models": {
                "repo": self.cfg.model_repo,
                "name": self.cfg.model_name,
            },
            "dry_run": self.dry_run,
        }

    # ---- 公共接口 ----
    def upload_dataset(self, local_path, dataset_name=None, meta=None) -> str:
        return self._upload("dataset", local_path, dataset_name, meta)

    def download_dataset(self, remote_ref, dest, expected_sha256=None,
                         expected_size=None) -> dict:
        return self._download("dataset", remote_ref, dest, expected_sha256,
                              expected_size)

    def upload_model(self, local_path, model_name=None, meta=None) -> str:
        return self._upload("model", local_path, model_name, meta)

    def download_model(self, remote_ref, dest, expected_sha256=None,
                       expected_size=None) -> dict:
        return self._download("model", remote_ref, dest, expected_sha256,
                              expected_size)

    # ---- 内部：目标解析 ----
    def _resolve_target(self, kind: str, name):
        if kind == "dataset":
            target = str(name or "").strip() or self.cfg.dataset_repo \
                or self.cfg.dataset_name
            if not target:
                raise OpenIBackendError(
                    "缺少数据集目标：请传 --name/--dataset-name，或设置环境变量 "
                    "OPENI_DATASET_REPO（形如 user/project）", code="missing_config")
            return target
        target = str(name or "").strip() or self.cfg.model_repo \
            or self.cfg.model_name
        if not target:
            raise OpenIBackendError(
                "缺少模型目标：请传 --name/--model-name，或设置环境变量 "
                "OPENI_MODEL_REPO（形如 user/project 或 user/project/model）",
                code="missing_config")
        return target

    def _resolve_local(self, local_path) -> Path:
        raw = str(local_path or "").strip()
        if not raw:
            raise OpenIBackendError("缺少本地文件路径", code="bad_args")
        p = Path(raw).expanduser()
        if not p.exists():
            raise OpenIBackendError(f"本地文件不存在：{raw}", code="missing_file")
        if not p.is_file():
            raise OpenIBackendError(f"不是普通文件：{raw}", code="bad_args")
        return p.resolve()

    @staticmethod
    def make_remote_ref(kind: str, target: str, filename: str) -> str:
        return f"openi://{kind}/{target.strip('/')}/{filename}"

    # ---- 内部：上传（HTTP 分片 / CLI） ----
    def _upload(self, kind: str, local_path, name, meta) -> str:
        src = self._resolve_local(local_path)
        target = self._resolve_target(kind, name)
        size = src.stat().st_size
        sha = sha256_file(src)
        remote_ref = self.make_remote_ref(kind, target, src.name)
        plan = {
            "action": f"upload_{kind}",
            "transport": self.transport,
            "local_path": str(src),
            "filename": src.name,
            "target": target,
            "remote_ref": remote_ref,
            "size": size,
            "sha256": sha,
            "chunk_size": self.chunk_size,
            "api_base": self.cfg.api_base,
            "meta": dict(meta or {}),
            "headers": {"Authorization": "Bearer ***"},
            "token_present": self.cfg.token_present,
        }
        if self.dry_run:
            self.last_plan = plan
            return remote_ref
        if self.transport == "cli" and kind == "dataset":
            return self._upload_dataset_cli(src, target, meta, remote_ref)
        return self._upload_http(kind, src, target, remote_ref, sha, size, meta)

    def _upload_dataset_cli(self, src: Path, target: str, meta, remote_ref: str) -> str:
        self._require_token()
        exe = self._find_cli("openi")
        if not exe:
            raise OpenIBackendError("找不到 openi CLI（pip install openi-beta）",
                                    code="missing_config")
        cmd = [exe, "dataset", "upload", "-f", str(src), "-r", target,
               "-c", self.cfg.dataset_cluster]
        env = {**os.environ}
        env.setdefault("OPENI_TOKEN", self.cfg.token)
        runner = self._cli_runner or self._default_cli_runner
        try:
            cp = runner(cmd, env=env)
        except OSError as exc:
            raise OpenIBackendError(
                self.cfg.redact(f"调用 openi CLI 失败：{exc}"), code="transport") from exc
        rc = getattr(cp, "returncode", 0)
        out = (getattr(cp, "stdout", "") or "") + (getattr(cp, "stderr", "") or "")
        if rc != 0:
            raise OpenIBackendError(
                self.cfg.redact(f"openi CLI 上传失败（exit {rc}）：{out.strip()[:400]}"),
                code="transport")
        return remote_ref

    @staticmethod
    def _default_cli_runner(cmd, env=None):
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", env=env)

    def _api_url(self, kind: str, target: str, *suffix) -> str:
        parts = [self.cfg.api_base.rstrip("/"), "api", "v1", f"{kind}s",
                 target.strip("/"), *[str(s).strip("/") for s in suffix if str(s)]]
        return "/".join(parts)

    def _upload_http(self, kind: str, src: Path, target: str, remote_ref: str,
                     sha: str, size: int, meta) -> str:
        headers_json = {**self._auth_headers(), "Content-Type": "application/json"}
        chunk_bytes = self.chunk_size
        total_chunks = max(1, (size + chunk_bytes - 1) // chunk_bytes)
        ck_path = self._checkpoint_path(src)
        expects = {"kind": kind, "target": target, "filename": src.name,
                   "size": size, "sha256": sha, "chunk_size": chunk_bytes}
        ck = self._load_checkpoint(ck_path, expects)
        upload_id = str(ck.get("upload_id") or "") if ck else ""
        completed = set()
        if ck and upload_id:
            for i in ck.get("completed_chunks") or []:
                if isinstance(i, int) and 0 <= i < total_chunks:
                    completed.add(i)
        if not upload_id:
            resp = self._request_retry(
                "POST", self._api_url(kind, target, "upload", "init"),
                f"{kind} 上传初始化", headers=headers_json,
                data=json.dumps({
                    "filename": src.name, "size": size, "sha256": sha,
                    "chunk_size": chunk_bytes, "meta": dict(meta or {}),
                }, ensure_ascii=False).encode("utf-8"))
            upload_id = str(_json_body(resp, "上传初始化").get("upload_id") or "")
            if not upload_id:
                raise OpenIBackendError("上传初始化响应缺 upload_id",
                                        code="bad_response")
            completed = set()
            ck = {**expects, "schema": UPLOAD_CHECKPOINT_SCHEMA,
                  "upload_id": upload_id, "completed_chunks": [],
                  "created_at": _now_iso()}
            self._save_checkpoint(ck_path, ck)

        def _on_failure(exc: OpenIBackendError) -> None:
            if exc.retryable:
                # 标记断点：保留已完成分片与 last_error，重跑时跳过已完成块
                ck["completed_chunks"] = sorted(completed)
                ck["last_error"] = self.cfg.redact(str(exc))
                ck["last_error_at"] = _now_iso()
                self._save_checkpoint(ck_path, ck)
            else:
                # 非重试错误：清理远端临时会话与本地断点（不留毒断点）
                self._abort_remote_upload(kind, target, upload_id)
                _unlink_quiet(ck_path)

        with open(src, "rb") as fh:
            for idx in range(total_chunks):
                block = fh.read(chunk_bytes)
                if idx in completed:
                    continue  # 断点续传：已完成分片直接跳过
                if not block and size > 0:
                    raise OpenIBackendError(
                        f"读取分片 {idx} 时提前到达文件尾（{src}）", code="bad_args")
                hdrs = {**self._auth_headers(),
                        "Content-Type": "application/octet-stream",
                        "X-Chunk-SHA256": hashlib.sha256(block).hexdigest()}
                try:
                    self._request_retry(
                        "PUT",
                        self._api_url(kind, target, "upload", upload_id,
                                      "chunk", str(idx)),
                        f"{kind} 分片 {idx} 上传", headers=hdrs, data=block)
                except OpenIBackendError as exc:
                    _on_failure(exc)
                    raise
                completed.add(idx)
                ck["completed_chunks"] = sorted(completed)
                self._save_checkpoint(ck_path, ck)
        try:
            done = self._request_retry(
                "POST", self._api_url(kind, target, "upload", upload_id, "complete"),
                f"{kind} 上传完成确认", headers=headers_json,
                data=json.dumps({"sha256": sha, "size": size,
                                 "chunks": total_chunks,
                                 "completed_chunks": sorted(completed)}
                                ).encode("utf-8"))
        except OpenIBackendError as exc:
            _on_failure(exc)
            raise
        body = _json_body(done, "上传完成")
        _unlink_quiet(ck_path)  # 上传成功：清理断点文件
        return str(body.get("remote_ref") or remote_ref)

    # ---- 内部：下载（HTTP / CLI） ----
    def _download(self, kind: str, remote_ref, dest, expected_sha256,
                  expected_size) -> dict:
        ref = str(remote_ref or "").strip()
        ref_kind, target, filename = _parse_remote_ref(ref)
        if ref_kind != kind:
            raise OpenIBackendError(
                f"remote_ref 类型不匹配：{ref!r} 不是 {kind}", code="bad_args")
        dest_raw = str(dest or "").strip()
        if not dest_raw:
            raise OpenIBackendError("缺少 --dest DIR", code="bad_args")
        dest_dir = Path(dest_raw).expanduser()
        if dest_dir.exists() and not dest_dir.is_dir():
            raise OpenIBackendError(f"--dest 不是目录：{dest_raw}", code="bad_args")
        out_path = dest_dir / _safe_filename(filename)
        plan = {
            "action": f"download_{kind}",
            "transport": self.transport,
            "remote_ref": ref,
            "filename": filename,
            "target": target,
            "dest": str(out_path),
            "api_base": self.cfg.api_base,
            "expected_sha256": expected_sha256,
            "expected_size": expected_size,
            "token_present": self.cfg.token_present,
            "headers": {"Authorization": "Bearer ***"},
        }
        if self.dry_run:
            self.last_plan = plan
            return {"ok": True, "dry_run": True, "backend": self.backend_name,
                    "remote_ref": ref, "path": str(out_path), "plan": plan}
        if self.transport == "cli" and kind == "dataset":
            return self._download_dataset_cli(target, filename, dest_dir,
                                              out_path, ref, expected_sha256,
                                              expected_size)
        return self._download_http(kind, target, filename, dest_dir, out_path,
                                   ref, expected_sha256, expected_size)

    def _download_dataset_cli(self, target, filename, dest_dir: Path,
                              out_path: Path, ref, expected_sha256,
                              expected_size) -> dict:
        self._require_token()
        cache_dir = self.cfg.cache_dir
        if cache_dir:
            hit = cache_lookup(cache_dir, self.backend_name, ref,
                               expected_sha256)
            if hit is not None and (
                    expected_size is None
                    or int(hit["meta"].get("size", -1)) == int(expected_size)):
                try:
                    self._land_from_cache(hit, dest_dir, out_path, ref)
                    return {
                        "ok": True, "backend": self.backend_name,
                        "remote_ref": ref, "path": str(out_path),
                        "bytes": int(hit["meta"]["size"]),
                        "sha256": str(hit["meta"]["sha256"]), "verified": True,
                        "cache_hit": True,
                    }
                except OSError:
                    cache_invalidate(cache_dir, hit["key"])
        exe = self._find_cli("openi")
        if not exe:
            raise OpenIBackendError("找不到 openi CLI（pip install openi-beta）",
                                    code="missing_config")
        dest_dir.mkdir(parents=True, exist_ok=True)
        cmd = [exe, "dataset", "download", "-f", filename, "-r", target,
               "-c", self.cfg.dataset_cluster, "-p", str(dest_dir)]
        env = {**os.environ}
        env.setdefault("OPENI_TOKEN", self.cfg.token)
        runner = self._cli_runner or self._default_cli_runner
        try:
            cp = runner(cmd, env=env)
        except OSError as exc:
            raise OpenIBackendError(
                self.cfg.redact(f"调用 openi CLI 失败：{exc}"), code="transport") from exc
        rc = getattr(cp, "returncode", 0)
        out = (getattr(cp, "stdout", "") or "") + (getattr(cp, "stderr", "") or "")
        if rc != 0 or not out_path.is_file():
            raise OpenIBackendError(
                self.cfg.redact(
                    f"openi CLI 下载失败（exit {rc}）：{out.strip()[:400]}"),
                code="transport")
        result = self._finalize_download_file(out_path, ref, expected_sha256,
                                              expected_size, cache_hit=False)
        if cache_dir:
            try:
                cache_store(cache_dir, self.backend_name, ref, expected_sha256,
                            result["sha256"], result["bytes"], out_path)
            except OSError:
                pass
        return result

    def _land_from_cache(self, cached: dict, dest_dir: Path, out_path: Path,
                         ref: str) -> dict:
        """把缓存命中的 .bin 流式复制到目标（临时件 + 原子重命名）。"""
        dest_dir.mkdir(parents=True, exist_ok=True)
        tmp = dest_dir / f".{_safe_filename(out_path.name)}.cache.{os.getpid()}.part"
        try:
            with open(cached["bin"], "rb") as fin, open(tmp, "wb") as fout:
                while True:
                    block = fin.read(HASH_CHUNK)
                    if not block:
                        break
                    fout.write(block)
            os.replace(tmp, out_path)
        finally:
            _unlink_quiet(tmp)
        return cached["meta"]

    def _download_http(self, kind, target, filename, dest_dir: Path,
                       out_path: Path, ref, expected_sha256,
                       expected_size) -> dict:
        cache_dir = self.cfg.cache_dir
        if cache_dir:
            hit = cache_lookup(cache_dir, self.backend_name, ref, expected_sha256)
            if hit is not None:
                meta = hit["meta"]
                if expected_size is not None and \
                        int(meta.get("size", -1)) != int(expected_size):
                    cache_invalidate(cache_dir, hit["key"])
                else:
                    try:
                        self._land_from_cache(hit, dest_dir, out_path, ref)
                        return {
                            "ok": True, "backend": self.backend_name,
                            "remote_ref": ref, "path": str(out_path),
                            "bytes": int(meta["size"]),
                            "sha256": str(meta["sha256"]), "verified": True,
                            "cache_hit": True,
                        }
                    except OSError:
                        cache_invalidate(cache_dir, hit["key"])  # 坏缓存失效重下
        url = self._api_url(kind, target, "files", filename)
        dest_dir.mkdir(parents=True, exist_ok=True)
        tmp = dest_dir / f".{_safe_filename(filename)}.download.{os.getpid()}.part"
        _unlink_quiet(tmp)
        offset = 0
        total = int(expected_size) if expected_size is not None else None
        attempts = 0
        max_attempts = self.max_retries + 1
        try:
            while True:
                if total is not None and offset >= total:
                    break
                if total is not None:
                    end = min(offset + self.chunk_size - 1, total - 1)
                    range_hdr = f"bytes={offset}-{end}"
                else:
                    range_hdr = f"bytes={offset}-"
                headers = {**self._auth_headers(), "Range": range_hdr}
                try:
                    resp = self._request("GET", url, headers=headers, data=None,
                                         timeout=self.timeout)
                except OpenIBackendError as exc:
                    attempts += 1
                    if exc.retryable and attempts < max_attempts:
                        delay = self._backoff_delay(attempts)
                        if delay > 0:
                            self._sleep(delay)
                        continue  # 从当前 offset 继续 Range 续传
                    raise OpenIBackendError(
                        self.cfg.redact(
                            f"{kind} 下载 {filename} 失败（已收 {offset} 字节，"
                            f"尝试 {attempts} 次）：{exc}"),
                        code=exc.code, retryable=exc.retryable) from exc
                status = int(getattr(resp, "status", 0) or 0)
                if status == 416:
                    break  # 已到文件尾
                if 200 <= status < 300:
                    body = bytes(getattr(resp, "body", b"") or b"")
                    if status == 200 and offset > 0:
                        # 服务端忽略 Range 返回整文件：从头重写
                        with open(tmp, "wb") as fh:
                            fh.write(body)
                        offset = len(body)
                        if total is not None and offset < total:
                            raise OpenIBackendError(
                                self.cfg.redact(
                                    f"{kind} 下载 {filename} 服务端不支持 Range "
                                    f"续传且内容不完整（{offset}/{total} 字节）"),
                                code="transport")
                        attempts = 0
                        continue
                    mode = "r+b" if tmp.exists() else "wb"
                    with open(tmp, mode) as fh:
                        fh.seek(offset)
                        fh.truncate(offset)
                        fh.write(body)
                    offset += len(body)
                    attempts = 0  # 有进展：重试计数清零
                    if total is not None and offset > total:
                        raise OpenIBackendError(
                            self.cfg.redact(
                                f"{kind} 下载 {filename} 收到超过预期大小的数据"
                                f"（{offset} > {total}）"),
                            code="checksum_mismatch")
                    if body == b"":
                        break
                    if total is None and status == 200:
                        break  # 无预期大小时 200 即整文件
                    continue
                snippet = ""
                try:
                    snippet = resp.body[:300].decode("utf-8", errors="replace")
                except Exception:  # noqa: BLE001
                    snippet = ""
                err = OpenIBackendError(
                    self.cfg.redact(
                        f"{kind} 下载 {filename} 失败：HTTP {status} {snippet}".strip()),
                    code="http_error",
                    retryable=(status >= 500 or status == 429))
                attempts += 1
                if err.retryable and attempts < max_attempts:
                    delay = self._backoff_delay(attempts)
                    if delay > 0:
                        self._sleep(delay)
                    continue
                raise err
            actual_size = tmp.stat().st_size if tmp.exists() else 0
            if total is not None and actual_size != total:
                raise OpenIBackendError(
                    self.cfg.redact(
                        f"{kind} 下载 {filename} 不完整：已收 {actual_size}/"
                        f"{total} 字节"),
                    code="transport", retryable=True)
            result = self._finalize_download_file(
                tmp, ref, expected_sha256, expected_size, cache_hit=False)
            if cache_dir:
                try:
                    cache_store(cache_dir, self.backend_name, ref,
                                expected_sha256, result["sha256"],
                                result["bytes"], tmp)
                except OSError:
                    pass  # 缓存写失败不影响本次下载成功
            result["path"] = str(out_path)
            os.replace(tmp, out_path)
            return result
        except OpenIBackendError:
            _unlink_quiet(tmp)  # 失败清理半截文件，不留毒缓存
            raise
        except Exception:
            _unlink_quiet(tmp)
            raise

    def _finalize_download_file(self, path: Path, ref, expected_sha256,
                                expected_size, cache_hit: bool = False) -> dict:
        """校验下载文件的 sha256/size；不一致抛出校验失败错误。"""
        actual_size = path.stat().st_size
        actual_sha = sha256_file(path)
        if expected_sha256 and actual_sha != str(expected_sha256):
            _unlink_quiet(path)
            raise OpenIBackendError(
                f"下载校验失败：期望 sha256={str(expected_sha256)[:16]}… "
                f"实际 {actual_sha[:16]}…", code="checksum_mismatch")
        if expected_size is not None and actual_size != int(expected_size):
            _unlink_quiet(path)
            raise OpenIBackendError(
                f"下载校验失败：期望 size={expected_size} 实际 {actual_size}",
                code="checksum_mismatch")
        return {
            "ok": True, "backend": self.backend_name, "remote_ref": ref,
            "path": str(path), "bytes": actual_size, "sha256": actual_sha,
            "verified": bool(expected_sha256 or expected_size is not None),
            "cache_hit": bool(cache_hit),
        }

    def _raise_for_status(self, resp: HttpResponse, what: str) -> None:
        status = int(getattr(resp, "status", 0) or 0)
        if 200 <= status < 300:
            return
        snippet = ""
        try:
            snippet = resp.body[:300].decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            snippet = ""
        raise OpenIBackendError(
            self.cfg.redact(f"{what} 失败：HTTP {status} {snippet}".strip()),
            code="http_error", retryable=(status >= 500 or status == 429))


# --------------------------------------------------------------------------- #
# 本地假 OpenI 后端（演练/测试：无需真实凭据，不联网）
# --------------------------------------------------------------------------- #
class FakeOpenIBackend:
    """把「远端」放进本地目录的假 OpenI：接口与 OpenIBackend 一致。"""

    backend_name = "fake-openi"

    def __init__(self, store_dir=None, env=None, dry_run=False,
                 chunk_size=DEFAULT_CHUNK_SIZE, **kwargs):
        env = os.environ if env is None else env
        base = store_dir or env.get("HIVE_OPENI_FAKE_STORE") or str(
            Path.home() / ".hive" / "openi_fake_store")
        self.store = Path(base).expanduser().resolve()
        self.cfg = OpenIConfig(env)
        self.dry_run = bool(dry_run)
        self.chunk_size = int(chunk_size)
        self.last_plan = None

    def probe(self) -> dict:
        return {"schema": "hive.openi.probe/v1", "backend": self.backend_name,
                "ok": True, "transport": "fake", "token_present": False,
                "api_base": "file://" + str(self.store),
                "cli": {"openi": False, "openi_bridge": False},
                "datasets": {"repo": self.cfg.dataset_repo, "name": self.cfg.dataset_name,
                             "cluster": self.cfg.dataset_cluster},
                "models": {"repo": self.cfg.model_repo, "name": self.cfg.model_name},
                "dry_run": self.dry_run, "store": str(self.store)}

    def _slug(self, kind: str, target: str) -> str:
        h = hashlib.sha1(f"{kind}|{target}".encode("utf-8")).hexdigest()[:12]
        return f"{kind}-{h}"

    def upload_dataset(self, local_path, dataset_name=None, meta=None) -> str:
        return self._upload("dataset", local_path, dataset_name, meta)

    def download_dataset(self, remote_ref, dest, expected_sha256=None,
                         expected_size=None) -> dict:
        return self._download("dataset", remote_ref, dest, expected_sha256,
                              expected_size)

    def upload_model(self, local_path, model_name=None, meta=None) -> str:
        return self._upload("model", local_path, model_name, meta)

    def download_model(self, remote_ref, dest, expected_sha256=None,
                       expected_size=None) -> dict:
        return self._download("model", remote_ref, dest, expected_sha256,
                              expected_size)

    def _upload(self, kind, local_path, name, meta) -> str:
        raw = str(local_path or "").strip()
        if not raw:
            raise OpenIBackendError("缺少本地文件路径", code="bad_args")
        src = Path(raw).expanduser()
        if not src.exists():
            raise OpenIBackendError(f"本地文件不存在：{raw}", code="missing_file")
        if not src.is_file():
            raise OpenIBackendError(f"不是普通文件：{raw}", code="bad_args")
        src = src.resolve()
        target = str(name or "").strip() or (
            self.cfg.dataset_repo if kind == "dataset" else self.cfg.model_repo)
        if not target:
            raise OpenIBackendError(
                f"缺少 {kind} 目标：请传 --name 或设置环境变量 "
                f"OPENI_{kind.upper()}_REPO", code="missing_config")
        remote_ref = OpenIBackend.make_remote_ref(kind, target, src.name)
        if self.dry_run:
            self.last_plan = {"action": f"upload_{kind}", "transport": "fake",
                              "local_path": str(src), "target": target,
                              "remote_ref": remote_ref,
                              "size": src.stat().st_size,
                              "sha256": sha256_file(src)}
            return remote_ref
        bucket = self.store / self._slug(kind, target)
        bucket.mkdir(parents=True, exist_ok=True)
        blob = bucket / src.name
        tmp = bucket / (src.name + f".tmp.{os.getpid()}")
        sha = hashlib.sha256()
        size = 0
        try:
            with open(src, "rb") as fin, open(tmp, "wb") as fout:
                while True:
                    block = fin.read(self.chunk_size)
                    if not block:
                        break
                    fout.write(block)
                    sha.update(block)
                    size += len(block)
            os.replace(tmp, blob)
        finally:
            _unlink_quiet(tmp)
        digest = sha.hexdigest()
        meta_doc = {
            "schema": "hive.openi.fake_blob/v1",
            "remote_ref": remote_ref,
            "kind": kind,
            "target": target,
            "filename": src.name,
            "sha256": digest,
            "size": size,
            "meta": dict(meta or {}),
            "uploaded_at": _now_iso(),
        }
        _atomic_write_text(bucket / (src.name + ".meta.json"), _dump_json(meta_doc))
        return remote_ref

    def _download(self, kind, remote_ref, dest, expected_sha256,
                  expected_size) -> dict:
        ref_kind, target, filename = _parse_remote_ref(remote_ref)
        if ref_kind != kind:
            raise OpenIBackendError(
                f"remote_ref 类型不匹配：{remote_ref!r} 不是 {kind}",
                code="bad_args")
        dest_raw = str(dest or "").strip()
        if not dest_raw:
            raise OpenIBackendError("缺少 --dest DIR", code="bad_args")
        dest_dir = Path(dest_raw).expanduser()
        if dest_dir.exists() and not dest_dir.is_dir():
            raise OpenIBackendError(f"--dest 不是目录：{dest_raw}", code="bad_args")
        out_path = dest_dir / _safe_filename(filename)
        if self.dry_run:
            plan = {"action": f"download_{kind}", "transport": "fake",
                    "remote_ref": remote_ref, "dest": str(out_path)}
            self.last_plan = plan
            return {"ok": True, "dry_run": True, "backend": self.backend_name,
                    "remote_ref": remote_ref, "path": str(out_path),
                    "plan": plan}
        bucket = self.store / self._slug(kind, target)
        blob = bucket / filename
        if not blob.is_file():
            raise OpenIBackendError(
                f"远端对象不存在：{remote_ref}（{blob}）", code="not_found")
        dest_dir.mkdir(parents=True, exist_ok=True)
        tmp = dest_dir / f".{_safe_filename(filename)}.download.{os.getpid()}.part"
        try:
            with open(blob, "rb") as fin, open(tmp, "wb") as fout:
                while True:
                    block = fin.read(self.chunk_size)
                    if not block:
                        break
                    fout.write(block)
            actual_size = tmp.stat().st_size
            actual_sha = sha256_file(tmp)
            if expected_sha256 and actual_sha != str(expected_sha256):
                raise OpenIBackendError(
                    f"下载校验失败：期望 sha256={str(expected_sha256)[:16]}… "
                    f"实际 {actual_sha[:16]}…", code="checksum_mismatch")
            if expected_size is not None and actual_size != int(expected_size):
                raise OpenIBackendError(
                    f"下载校验失败：期望 size={expected_size} 实际 {actual_size}",
                    code="checksum_mismatch")
            os.replace(tmp, out_path)
        finally:
            _unlink_quiet(tmp)
        return {
            "ok": True, "backend": self.backend_name, "remote_ref": remote_ref,
            "path": str(out_path), "bytes": actual_size, "sha256": actual_sha,
            "verified": bool(expected_sha256 or expected_size is not None),
            "cache_hit": False,
        }


# --------------------------------------------------------------------------- #
# 工厂
# --------------------------------------------------------------------------- #
def create_backend(env=None, dry_run=False, chunk_size=DEFAULT_CHUNK_SIZE,
                   max_retries=DEFAULT_MAX_RETRIES, timeout=DEFAULT_TIMEOUT,
                   backoff=DEFAULT_BACKOFF, **kwargs):
    """按环境选择后端：HIVE_OPENI_BACKEND=fake → FakeOpenIBackend；否则 OpenIBackend。"""
    env = os.environ if env is None else env
    kind = str(env.get("HIVE_OPENI_BACKEND") or "").strip().lower()
    if kind in ("fake", "fake-openi", "local-fake"):
        return FakeOpenIBackend(env=env, dry_run=dry_run,
                                chunk_size=chunk_size, **kwargs)
    return OpenIBackend(env=env, dry_run=dry_run, chunk_size=chunk_size,
                        max_retries=max_retries, timeout=timeout,
                        backoff=backoff, **kwargs)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _add_common_args(p, suppress: bool = True) -> None:
    """通用选项（--json/--dry-run/--chunk-size/--max-retries/--timeout/--backoff）
    既可放子命令前也可放子命令后。"""
    default = argparse.SUPPRESS if suppress else None
    p.add_argument("--json", action="store_true", default=default,
                   help="输出 JSON")
    p.add_argument("--dry-run", action="store_true", default=default,
                   help="只打印传输计划，不传数据")
    p.add_argument("--chunk-size", type=int,
                   default=(argparse.SUPPRESS if suppress else DEFAULT_CHUNK_SIZE))
    p.add_argument("--max-retries", type=int,
                   default=(argparse.SUPPRESS if suppress else DEFAULT_MAX_RETRIES),
                   help=f"可重试错误的最大重试次数（缺省 {DEFAULT_MAX_RETRIES}）")
    p.add_argument("--timeout", type=float,
                   default=(argparse.SUPPRESS if suppress else DEFAULT_TIMEOUT),
                   help=f"单次请求超时秒数（缺省 {DEFAULT_TIMEOUT}）")
    p.add_argument("--backoff", type=float,
                   default=(argparse.SUPPRESS if suppress else DEFAULT_BACKOFF),
                   help=f"指数退避基数秒（缺省 {DEFAULT_BACKOFF}）")
    p.add_argument("--max-age-days", type=float,
                   default=(argparse.SUPPRESS if suppress
                            else DEFAULT_CACHE_MAX_AGE_DAYS),
                   help=f"缓存清理阈值天数（缺省 {DEFAULT_CACHE_MAX_AGE_DAYS:g}）")


def _normalize_common(args):
    if not hasattr(args, "json"):
        args.json = False
    if not hasattr(args, "dry_run"):
        args.dry_run = False
    if not hasattr(args, "chunk_size"):
        args.chunk_size = DEFAULT_CHUNK_SIZE
    if not hasattr(args, "max_retries"):
        args.max_retries = DEFAULT_MAX_RETRIES
    if not hasattr(args, "timeout"):
        args.timeout = DEFAULT_TIMEOUT
    if not hasattr(args, "backoff"):
        args.backoff = DEFAULT_BACKOFF
    if not hasattr(args, "max_age_days"):
        args.max_age_days = DEFAULT_CACHE_MAX_AGE_DAYS
    if not hasattr(args, "apply"):
        args.apply = False
    return args


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="openi_backend.py",
        description="OpenI 数据集/模型上传下载适配（T-1633）")
    _add_common_args(ap)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_probe = sub.add_parser("probe", help="体检：配置/凭据/CLI 是否就绪（不回显令牌）")
    _add_common_args(p_probe)

    for name, kind in (("upload-dataset", "dataset"), ("upload-model", "model")):
        p = sub.add_parser(name, help=f"上传{kind}")
        _add_common_args(p)
        p.add_argument("file")
        p.add_argument("--name", default="", help=f"{kind} 目标名")
        p.add_argument("--note", default="")
        p.set_defaults(op="upload", kind=kind)

    for name, kind in (("download-dataset", "dataset"),
                       ("download-model", "model")):
        p = sub.add_parser(name, help=f"下载{kind}")
        _add_common_args(p)
        p.add_argument("remote_ref")
        p.add_argument("--dest", required=True)
        p.add_argument("--sha256", default="", help="期望 sha256（可选）")
        p.add_argument("--size", type=int, default=None, help="期望字节数（可选）")
        p.set_defaults(op="download", kind=kind)

    p_gc = sub.add_parser(
        "cache-gc", help="清理超过 --max-age-days 未使用的下载缓存（缺省 dry-run）")
    _add_common_args(p_gc)
    p_gc.add_argument("--apply", action="store_true",
                      help="真删除（默认只列候选不删）")
    p_gc.set_defaults(op="cache-gc")
    return ap


def cmd_cache_gc(args) -> int:
    cache_dir = default_cache_dir(os.environ)
    res = cleanup_cache(cache_dir, max_age_days=args.max_age_days,
                        apply=bool(args.apply))
    if args.json:
        print(_dump_json(res).rstrip("\n"))
    else:
        verb = "已清理" if args.apply else "将清理（dry-run）"
        print(f"{verb} OpenI 下载缓存：{res['cache_dir']}，候选 "
              f"{len(res['candidates'])} 个，保留 {res['kept']} 个，"
              f"可释放 {res['would_free_bytes']} 字节"
              f"（阈值 {res['max_age_days']:g} 天）")
    return EXIT_OK


def _backend_from_args(args):
    return create_backend(dry_run=args.dry_run, chunk_size=args.chunk_size,
                          max_retries=args.max_retries, timeout=args.timeout,
                          backoff=args.backoff)


def cmd_probe(args) -> int:
    backend = _backend_from_args(args)
    info = backend.probe()
    if args.json:
        print(_dump_json(info).rstrip("\n"))
    else:
        print(f"OpenI 后端：{info['backend']} transport={info['transport']} "
              f"ok={info['ok']} token_present={info['token_present']} "
              f"api_base={info['api_base']}")
        print(f"CLI：openi={info['cli']['openi']} "
              f"openi-bridge={info['cli']['openi_bridge']}")
    return EXIT_OK


def _run_with_errors(fn) -> int:
    try:
        return int(fn())
    except OpenIBackendError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return exc.exit_code


def main(argv=None) -> int:
    ap = build_parser()
    args = _normalize_common(ap.parse_args(argv))

    def _do() -> int:
        if args.cmd == "probe":
            return cmd_probe(args)
        if args.cmd == "cache-gc":
            return cmd_cache_gc(args)
        backend = _backend_from_args(args)
        if args.op == "upload":
            meta = {"note": args.note} if args.note else {}
            if args.kind == "dataset":
                ref = backend.upload_dataset(args.file, args.name or None, meta)
            else:
                ref = backend.upload_model(args.file, args.name or None, meta)
            out = {"ok": True, "dry_run": bool(args.dry_run),
                   "backend": backend.backend_name, "action": f"upload_{args.kind}",
                   "remote_ref": ref, "plan": backend.last_plan}
            if args.json:
                print(_dump_json(out).rstrip("\n"))
            else:
                print(("上传计划（dry-run）：" if args.dry_run else "已上传：")
                      + str(ref))
            return EXIT_OK
        if args.kind == "dataset":
            res = backend.download_dataset(args.remote_ref, args.dest,
                                           expected_sha256=args.sha256 or None,
                                           expected_size=args.size)
        else:
            res = backend.download_model(args.remote_ref, args.dest,
                                         expected_sha256=args.sha256 or None,
                                         expected_size=args.size)
        res = {**res, "dry_run": bool(args.dry_run)}
        if args.json:
            print(_dump_json(res).rstrip("\n"))
        else:
            verb = "下载计划（dry-run）" if args.dry_run else "已下载并校验"
            print(f"{verb}：{res.get('remote_ref')} → {res.get('path')}")
        return EXIT_OK

    return _run_with_errors(_do)


if __name__ == "__main__":
    sys.exit(main())
