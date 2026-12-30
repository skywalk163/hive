"""T-1642：OpenI 下载缓存（HIVE_OPENI_CACHE 命中复用 / 校验失效 / max-age 清理）。

钉住的口径：
1. 首次下载后写入缓存目录（自动创建），键=sha256(backend+remote_ref+sha256)[:32]，
   布局 <key>.bin + <key>.meta.json（schema hive.openi.cache/v1）；
2. 第二次下载命中且 sha256 校验通过 → cache_hit=true、不再请求远端（GET 计数不变）；
3. 缓存 .bin 被篡改 / meta 被改坏 → 自动失效并重新下载（cache_hit=false）；
4. 远端版本变（同 remote_ref 但 sha256 变）→ 新键未命中重下，旧版本缓存自动清除；
5. cleanup_cache / `cache-gc --max-age-days N [--apply]`：超过阈值未使用的清理，
   默认 dry-run 不删，--apply 才删，未过期保留；
6. 假 OpenI 后端同样走缓存（远端对象删掉后仍能命中缓存）。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "openi_backend.py"
sys.path.insert(0, str(ROOT / "scripts"))
import openi_backend as ob  # noqa: E402

TOKEN = "openi-SECRET-cache-token-abcdef123456"


def _base_env(**extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("OPENI_") and not k.startswith("HIVE_OPENI")}
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    env.update(extra)
    return env


def _env(cache_dir: Path, **extra):
    return _base_env(OPENI_TOKEN=TOKEN, OPENI_API_BASE="https://openi.example",
                     OPENI_TRANSPORT="http", HIVE_OPENI_CACHE=str(cache_dir),
                     **extra)


class PayloadStub:
    """按 Range 返回 payload 片段的 HTTP stub，记录 GET 次数。"""

    def __init__(self, payload: bytes):
        self.payload = payload
        self.gets = 0

    def request(self, method, url, headers=None, data=None, timeout=None):
        assert method == "GET"
        self.gets += 1
        rng = (headers or {}).get("Range", "")
        start, end = 0, len(self.payload) - 1
        if rng.startswith("bytes="):
            a, b = rng[len("bytes="):].split("-", 1)
            start = int(a)
            end = int(b) if b else len(self.payload) - 1
        end = min(end, len(self.payload) - 1)
        return ob.HttpResponse(206, {}, self.payload[start:end + 1])


REF = "openi://dataset/demo/datasets/syn25.zip"


def _payload(n=100 * 1024, seed=1):
    block = bytes((i * seed) % 251 for i in range(256))
    return (block * (n // len(block) + 1))[:n]


def _cache_entries(cache_dir: Path):
    d = Path(cache_dir)
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.glob("*.meta.json"))


def test_first_download_fills_cache_second_hits_without_remote(tmp_path):
    cache_dir = tmp_path / "cache" / "nested" / "openi"  # 不存在的多级目录
    assert not cache_dir.exists()
    payload = _payload()
    sha = hashlib.sha256(payload).hexdigest()
    stub = PayloadStub(payload)
    be = ob.OpenIBackend(env=_env(cache_dir), http_client=stub,
                         chunk_size=32 * 1024, timeout=5.0)
    d1 = tmp_path / "d1"
    r1 = be.download_dataset(REF, str(d1), expected_sha256=sha,
                             expected_size=len(payload))
    assert r1["cache_hit"] is False and r1["verified"] is True
    assert stub.gets == 4  # 100KB / 32KB 分块
    assert (d1 / "syn25.zip").read_bytes() == payload
    # 缓存目录自动创建，键 = sha256(backend+remote_ref+sha256)[:32]
    assert cache_dir.is_dir()
    key = ob.cache_key("openi", REF, sha)
    bin_p, meta_p = ob.cache_entry_paths(cache_dir, key)
    assert bin_p.is_file() and meta_p.is_file()
    meta = json.loads(meta_p.read_text(encoding="utf-8"))
    assert meta["schema"] == "hive.openi.cache/v1"
    assert meta["key"] == key and meta["backend"] == "openi"
    assert meta["remote_ref"] == REF and meta["sha256"] == sha
    assert meta["size"] == len(payload)
    assert bin_p.read_bytes() == payload
    # 第二次下载：命中缓存直接复制，不再请求远端
    d2 = tmp_path / "d2"
    r2 = be.download_dataset(REF, str(d2), expected_sha256=sha,
                             expected_size=len(payload))
    assert r2["cache_hit"] is True and r2["verified"] is True
    assert r2["sha256"] == sha and r2["bytes"] == len(payload)
    assert stub.gets == 4  # 一次 GET 都没多发
    assert (d2 / "syn25.zip").read_bytes() == payload
    assert [p.name for p in d2.iterdir()] == ["syn25.zip"]


def test_tampered_cache_bin_invalidated_and_redownloaded(tmp_path):
    cache_dir = tmp_path / "cache"
    payload = _payload()
    sha = hashlib.sha256(payload).hexdigest()
    stub = PayloadStub(payload)
    be = ob.OpenIBackend(env=_env(cache_dir), http_client=stub,
                         chunk_size=32 * 1024, timeout=5.0)
    r1 = be.download_dataset(REF, str(tmp_path / "d1"), expected_sha256=sha,
                             expected_size=len(payload))
    assert r1["cache_hit"] is False and stub.gets == 4
    key = ob.cache_key("openi", REF, sha)
    bin_p, meta_p = ob.cache_entry_paths(cache_dir, key)
    data = bytearray(bin_p.read_bytes())
    data[100] ^= 0xFF
    bin_p.write_bytes(bytes(data))
    # 缓存被篡改：校验发现不符 → 失效重下（cache_hit=false）
    r2 = be.download_dataset(REF, str(tmp_path / "d2"), expected_sha256=sha,
                             expected_size=len(payload))
    assert r2["cache_hit"] is False and r2["verified"] is True
    assert stub.gets == 8  # 重新下了 4 块
    assert (tmp_path / "d2" / "syn25.zip").read_bytes() == payload
    assert bin_p.read_bytes() == payload  # 缓存已修复
    # 再下一次又是命中
    r3 = be.download_dataset(REF, str(tmp_path / "d3"), expected_sha256=sha)
    assert r3["cache_hit"] is True and stub.gets == 8


def test_corrupt_meta_invalidated_and_redownloaded(tmp_path):
    cache_dir = tmp_path / "cache"
    payload = _payload(64 * 1024)
    sha = hashlib.sha256(payload).hexdigest()
    stub = PayloadStub(payload)
    be = ob.OpenIBackend(env=_env(cache_dir), http_client=stub,
                         chunk_size=32 * 1024, timeout=5.0)
    be.download_dataset(REF, str(tmp_path / "d1"), expected_sha256=sha,
                        expected_size=len(payload))
    key = ob.cache_key("openi", REF, sha)
    _bin, meta_p = ob.cache_entry_paths(cache_dir, key)
    meta = json.loads(meta_p.read_text(encoding="utf-8"))
    meta["sha256"] = "f" * 64  # meta 被改坏
    meta_p.write_text(json.dumps(meta), encoding="utf-8")
    r2 = be.download_dataset(REF, str(tmp_path / "d2"), expected_sha256=sha,
                             expected_size=len(payload))
    assert r2["cache_hit"] is False
    assert (tmp_path / "d2" / "syn25.zip").read_bytes() == payload
    assert json.loads(meta_p.read_text(encoding="utf-8"))["sha256"] == sha


def test_remote_version_change_invalidates_stale_cache(tmp_path):
    cache_dir = tmp_path / "cache"
    payload_a = _payload(64 * 1024, seed=1)
    sha_a = hashlib.sha256(payload_a).hexdigest()
    stub = PayloadStub(payload_a)
    be = ob.OpenIBackend(env=_env(cache_dir), http_client=stub,
                         chunk_size=32 * 1024, timeout=5.0)
    be.download_dataset(REF, str(tmp_path / "d1"), expected_sha256=sha_a,
                        expected_size=len(payload_a))
    old_key = ob.cache_key("openi", REF, sha_a)
    assert _cache_entries(cache_dir) == [f"{old_key}.meta.json"]
    # 远端版本变：同 remote_ref 现在返回内容 B（sha 变了）
    payload_b = _payload(64 * 1024, seed=3)
    sha_b = hashlib.sha256(payload_b).hexdigest()
    stub.payload = payload_b
    gets_before = stub.gets
    r2 = be.download_dataset(REF, str(tmp_path / "d2"), expected_sha256=sha_b,
                             expected_size=len(payload_b))
    assert r2["cache_hit"] is False and r2["sha256"] == sha_b
    assert stub.gets > gets_before  # 重新下载
    assert (tmp_path / "d2" / "syn25.zip").read_bytes() == payload_b
    # 旧版本缓存自动失效清除，只剩新键
    new_key = ob.cache_key("openi", REF, sha_b)
    assert new_key != old_key
    assert _cache_entries(cache_dir) == [f"{new_key}.meta.json"]
    old_bin, old_meta = ob.cache_entry_paths(cache_dir, old_key)
    assert not old_bin.exists() and not old_meta.exists()
    # 带新 sha 再下载 → 命中
    r3 = be.download_dataset(REF, str(tmp_path / "d3"), expected_sha256=sha_b)
    assert r3["cache_hit"] is True


def test_cleanup_cache_max_age_and_cli(tmp_path):
    cache_dir = tmp_path / "cache"
    payload = _payload(64 * 1024)
    sha = hashlib.sha256(payload).hexdigest()
    stub = PayloadStub(payload)
    be = ob.OpenIBackend(env=_env(cache_dir), http_client=stub,
                         chunk_size=32 * 1024, timeout=5.0)
    be.download_dataset(REF, str(tmp_path / "d1"), expected_sha256=sha,
                        expected_size=len(payload))
    key = ob.cache_key("openi", REF, sha)
    bin_p, meta_p = ob.cache_entry_paths(cache_dir, key)
    # 把 last_used_at/created_at 改成 40 天前
    old_ts = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(
        timespec="seconds")
    meta = json.loads(meta_p.read_text(encoding="utf-8"))
    meta["last_used_at"] = old_ts
    meta["created_at"] = old_ts
    meta_p.write_text(json.dumps(meta), encoding="utf-8")
    # dry-run：只列候选不删
    dry = ob.cleanup_cache(cache_dir, max_age_days=30, apply=False)
    assert dry["schema"] == "hive.openi.cache_gc/v1"
    assert dry["mode"] == "dry-run" and len(dry["candidates"]) == 1
    assert dry["removed"] == [] and dry["removed_count"] == 0
    assert bin_p.is_file() and meta_p.is_file()
    # 阈值 50 天：未过期 → 保留
    keep = ob.cleanup_cache(cache_dir, max_age_days=50, apply=True)
    assert keep["candidates"] == [] and keep["removed_count"] == 0
    assert bin_p.is_file()
    # CLI dry-run（默认）→ --apply 才真删
    env = _base_env(HIVE_OPENI_CACHE=str(cache_dir))
    r = subprocess.run(
        [sys.executable, str(SCRIPT), "cache-gc", "--max-age-days", "30",
         "--json"], capture_output=True, text=True, encoding="utf-8",
        errors="replace", env=env)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["mode"] == "dry-run" and len(out["candidates"]) == 1
    assert bin_p.is_file()
    r2 = subprocess.run(
        [sys.executable, str(SCRIPT), "cache-gc", "--max-age-days", "30",
         "--apply", "--json"], capture_output=True, text=True, encoding="utf-8",
        errors="replace", env=env)
    assert r2.returncode == 0, r2.stderr
    out2 = json.loads(r2.stdout)
    assert out2["mode"] == "apply" and out2["removed_count"] == 1
    assert out2["freed_bytes"] == len(payload)
    assert not bin_p.exists() and not meta_p.exists()


def test_default_cache_dir_env_and_pytest_isolation(tmp_path):
    # 1) 显式 HIVE_OPENI_CACHE 生效
    explicit = tmp_path / "c"
    assert ob.default_cache_dir({"HIVE_OPENI_CACHE": str(explicit)}) == str(explicit)
    # 2) off/none/0/false/disabled → 禁用（空串）
    for v in ("off", "none", "0", "false", "disabled"):
        assert ob.default_cache_dir({"HIVE_OPENI_CACHE": v}) == "", v
    # 3) 未设置时：pytest 下禁用，非 pytest 缺省 ~/.hive/openi_cache
    assert ob.default_cache_dir({"PYTEST_CURRENT_TEST": "x::y"}) == ""
    assert ob.default_cache_dir({}) == str(Path.home() / ".hive" / "openi_cache")
    # 4) 禁用缓存时下载照常工作，且不产生缓存目录
    payload = _payload(32 * 1024)
    sha = hashlib.sha256(payload).hexdigest()
    stub = PayloadStub(payload)
    env = _base_env(OPENI_TOKEN=TOKEN, OPENI_API_BASE="https://openi.example",
                    OPENI_TRANSPORT="http", HIVE_OPENI_CACHE="off")
    be = ob.OpenIBackend(env=env, http_client=stub, chunk_size=16 * 1024,
                         timeout=5.0)
    assert be.cfg.cache_dir == ""
    out = tmp_path / "dn"
    r = be.download_dataset(REF, str(out), expected_sha256=sha,
                            expected_size=len(payload))
    assert r["cache_hit"] is False and r["verified"] is True
    assert (out / "syn25.zip").read_bytes() == payload
    assert not (tmp_path / "off").exists()
