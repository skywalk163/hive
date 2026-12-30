"""T-1635：OpenI 传输韧性（分片重试 / 超时 / 断点续传 / 半截文件清理）。

钉住的口径：
1. 网络抖动（HTTP 5xx）按指数退避重试：第 1/2 次失败、第 3 次成功 → 上传成功，
   sleep 序列 = [backoff, backoff*2]；
2. 超时（client 抛 TimeoutError）重试耗尽后报可诊断错误（含尝试次数），
   错误信息不含 OPENI_TOKEN；
3. 分片上传断点文件 `<file>.part.json`（hive.openi.upload_checkpoint/v1）记录
   completed_chunks：失败后保留断点（含 last_error），重跑跳过已完成分片、
   复用 upload_id，成功后删除断点；
4. 下载按 Range 分块续传：中途超时从已收字节继续（下一次 Range 起点 = 已收
   字节数），最终 sha256/size 校验通过；
5. 重试耗尽/校验失败清理半截临时文件（不留毒缓存/半截文件）；
6. 非重试错误（4xx）不重试，尽力 DELETE 远端上传会话并删除断点。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "openi_backend.py"
sys.path.insert(0, str(ROOT / "scripts"))
import openi_backend as ob  # noqa: E402

TOKEN = "openi-SECRET-retry-token-0123456789"


def _env(**extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("OPENI_") and not k.startswith("HIVE_OPENI")}
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    env.update(extra)
    return env


def _env_token(**extra):
    return _env(OPENI_TOKEN=TOKEN, OPENI_API_BASE="https://openi.example",
                OPENI_TRANSPORT="http", **extra)


def _file(tmp_path: Path, name="data.bin", size=128 * 1024) -> Path:
    p = tmp_path / name
    block = bytes(range(256))
    p.write_bytes((block * (size // len(block) + 1))[:size])
    return p


class BaseStub:
    def __init__(self):
        self.calls = []

    def request(self, method, url, headers=None, data=None, timeout=None):
        self.calls.append({"method": method, "url": url,
                           "headers": dict(headers or {}), "data": data,
                           "timeout": timeout})
        return self.handle(method, url, headers or {}, data)

    def handle(self, method, url, headers, data):
        raise NotImplementedError

    def calls_of(self, method=None, substr=""):
        return [c for c in self.calls
                if (method is None or c["method"] == method) and substr in c["url"]]


class UploadStub(BaseStub):
    """可编程上传 stub：fail_chunks={idx: 剩余失败次数} / always_fail / 4xx。"""

    def __init__(self, fail_chunks=None, status=503, fail_always_chunk=None,
                 fail_status=503, bad_request_chunk=None, timeout_chunks=None):
        super().__init__()
        self.fail_chunks = dict(fail_chunks or {})  # idx -> 剩余失败次数
        self.status = status
        self.fail_always_chunk = fail_always_chunk
        self.fail_status = fail_status
        self.bad_request_chunk = bad_request_chunk
        self.timeout_chunks = dict(timeout_chunks or {})  # idx -> 剩余超时次数
        self.chunks = {}
        self.completed_payload = None
        self.init_count = 0
        self.aborted = []

    def handle(self, method, url, headers, data):
        if method == "DELETE":
            self.aborted.append(url)
            return ob.HttpResponse(200, {}, b"{}")
        if url.endswith("/upload/init"):
            self.init_count += 1
            return ob.HttpResponse(200, {}, json.dumps(
                {"upload_id": "up-1"}).encode())
        if "/chunk/" in url:
            idx = int(url.rsplit("/", 1)[-1])
            if self.bad_request_chunk == idx:
                return ob.HttpResponse(400, {}, b"invalid chunk")
            if self.timeout_chunks.get(idx, 0) > 0:
                self.timeout_chunks[idx] -= 1
                raise TimeoutError("read timed out")
            if self.fail_always_chunk == idx:
                return ob.HttpResponse(self.fail_status, {}, b"busy")
            if self.fail_chunks.get(idx, 0) > 0:
                self.fail_chunks[idx] -= 1
                return ob.HttpResponse(self.status, {}, b"busy")
            self.chunks[idx] = bytes(data)
            return ob.HttpResponse(200, {}, b"{}")
        if url.endswith("/upload/up-1/complete"):
            self.completed_payload = b"".join(
                self.chunks[i] for i in sorted(self.chunks))
            return ob.HttpResponse(200, {}, b"{}")
        return ob.HttpResponse(404, {}, b"?")


def test_flaky_upload_retries_with_exponential_backoff(tmp_path):
    f = _file(tmp_path, "f.bin", 128 * 1024)  # 2 chunks @64KB
    stub = UploadStub(fail_chunks={0: 2})  # 第 1/2 次失败，第 3 次成功
    sleeps = []
    be = ob.OpenIBackend(env=_env_token(), http_client=stub,
                         chunk_size=64 * 1024, max_retries=3, timeout=5.0,
                         backoff=0.5, sleep=sleeps.append)
    ref = be.upload_dataset(str(f), "u/p")
    assert ref == "openi://dataset/u/p/f.bin"
    assert stub.completed_payload == f.read_bytes()
    chunk0 = stub.calls_of("PUT", "/chunk/0")
    assert len(chunk0) == 3
    assert sleeps == [0.5, 1.0]  # 指数退避 0.5 × 2^n
    # 成功清理断点文件
    assert not (tmp_path / "f.bin.part.json").exists()
    # 所有请求都带 timeout 与令牌头
    assert all(c["timeout"] == 5.0 for c in stub.calls)
    assert all(c["headers"].get("Authorization") == f"Bearer {TOKEN}"
               for c in stub.calls)


def test_timeout_retries_exhausted_error_no_token_leak(tmp_path):
    f = _file(tmp_path, "t.bin", 64 * 1024)
    stub = UploadStub(timeout_chunks={0: 99})
    sleeps = []
    be = ob.OpenIBackend(env=_env_token(), http_client=stub,
                         chunk_size=64 * 1024, max_retries=2, timeout=3.0,
                         backoff=1.0, sleep=sleeps.append)
    with pytest.raises(ob.OpenIBackendError) as ei:
        be.upload_dataset(str(f), "u/p")
    msg = str(ei.value)
    assert "已尝试 3 次" in msg and "超时" in msg or "timed out" in msg
    assert "已尝试 3 次" in msg
    assert TOKEN not in msg
    assert ei.value.retryable is True
    assert sleeps == [1.0, 2.0]
    assert len(stub.calls_of("PUT", "/chunk/0")) == 3
    # 断点保留（标记断点，含 last_error）
    ck = json.loads((tmp_path / "t.bin.part.json").read_text(encoding="utf-8"))
    assert ck["schema"] == "hive.openi.upload_checkpoint/v1"
    assert ck["completed_chunks"] == []
    assert TOKEN not in ck["last_error"]


def test_upload_checkpoint_skips_completed_chunks_on_rerun(tmp_path):
    f = _file(tmp_path, "big.bin", 256 * 1024)  # 4 chunks @64KB
    stub = UploadStub(fail_always_chunk=1)  # chunk0 成功，chunk1 一直 503
    sleeps = []
    be = ob.OpenIBackend(env=_env_token(), http_client=stub,
                         chunk_size=64 * 1024, max_retries=1, timeout=5.0,
                         backoff=0.0, sleep=sleeps.append)
    with pytest.raises(ob.OpenIBackendError):
        be.upload_dataset(str(f), "u/p")
    ck_path = tmp_path / "big.bin.part.json"
    ck = json.loads(ck_path.read_text(encoding="utf-8"))
    assert ck["upload_id"] == "up-1"
    assert ck["completed_chunks"] == [0]
    assert ck["last_error"] and ck["size"] == 256 * 1024
    assert len(stub.calls_of("PUT", "/chunk/1")) == 2  # 1 次 + 1 次重试
    # 重跑：chunk1 恢复，跳过已完成 chunk0，复用 upload_id（不再 init）
    stub.fail_always_chunk = None
    stub.calls.clear()
    ref = be.upload_dataset(str(f), "u/p")
    assert ref == "openi://dataset/u/p/big.bin"
    assert stub.init_count == 1  # 没重新 init
    assert stub.calls_of("PUT", "/chunk/0") == []  # 跳过已完成分片
    assert [c["url"].rsplit("/", 1)[-1] for c in stub.calls_of("PUT", "/chunk/")] \
        == ["1", "2", "3"]
    assert stub.completed_payload == f.read_bytes()
    assert not ck_path.exists()  # 成功后清理断点


def test_4xx_non_retryable_aborts_session_and_cleans_checkpoint(tmp_path):
    f = _file(tmp_path, "bad.bin", 64 * 1024)
    stub = UploadStub(bad_request_chunk=0)
    be = ob.OpenIBackend(env=_env_token(), http_client=stub,
                         chunk_size=64 * 1024, max_retries=3, timeout=5.0,
                         backoff=0.0)
    with pytest.raises(ob.OpenIBackendError) as ei:
        be.upload_dataset(str(f), "u/p")
    assert ei.value.retryable is False
    assert len(stub.calls_of("PUT", "/chunk/0")) == 1  # 4xx 不重试
    assert stub.aborted and stub.aborted[0].endswith("/upload/up-1")
    assert not (tmp_path / "bad.bin.part.json").exists()


class RangeStub(BaseStub):
    """按 Range 头返回 payload 片段；可编程短读/超时。"""

    def __init__(self, payload: bytes, short_first=None, timeouts_after=None,
                 always_timeout_after=None):
        super().__init__()
        self.payload = payload
        self.short_first = short_first  # 第一次响应只给 N 字节（短读）
        self.timeouts_after = dict(timeouts_after or {})  # 第 k 次 GET 抛超时
        self.always_timeout_after = always_timeout_after  # 收到该字节后一直超时
        self.get_count = 0
        self.ranges = []

    def handle(self, method, url, headers, data):
        assert method == "GET"
        self.get_count += 1
        rng = headers.get("Range", "")
        self.ranges.append(rng)
        start, end = 0, len(self.payload) - 1
        if rng.startswith("bytes="):
            a, b = rng[len("bytes="):].split("-", 1)
            start = int(a)
            end = int(b) if b else len(self.payload) - 1
        if self.always_timeout_after is not None and start >= self.always_timeout_after:
            raise TimeoutError("read timed out")
        if self.timeouts_after.get(self.get_count, 0) > 0:
            self.timeouts_after[self.get_count] -= 1
            raise TimeoutError("read timed out")
        end = min(end, len(self.payload) - 1)
        body = self.payload[start:end + 1]
        if self.short_first and self.get_count == 1:
            body = body[:self.short_first]
        return ob.HttpResponse(206, {}, body)


def test_download_range_resume_after_short_read_and_timeout(tmp_path):
    payload = bytes(range(256)) * 800  # 204800 bytes
    sha = hashlib.sha256(payload).hexdigest()
    stub = RangeStub(payload, short_first=20000, timeouts_after={2: 1})
    sleeps = []
    be = ob.OpenIBackend(env=_env_token(), http_client=stub,
                         chunk_size=64 * 1024, max_retries=3, timeout=5.0,
                         backoff=0.25, sleep=sleeps.append)
    dest = tmp_path / "dl"
    res = be.download_dataset("openi://dataset/u/p/data.bin", str(dest),
                              expected_sha256=sha, expected_size=len(payload))
    assert res["ok"] is True and res["verified"] is True
    assert res["bytes"] == len(payload) and res["sha256"] == sha
    assert (dest / "data.bin").read_bytes() == payload
    # 第 1 次 Range 从 0 起；短读后第 2 次从 20000 续传；超时后仍从 20000 续传
    assert stub.ranges[0] == f"bytes=0-{64 * 1024 - 1}"
    assert stub.ranges[1].startswith("bytes=20000-")
    assert stub.ranges[2].startswith("bytes=20000-")
    assert sleeps == [0.25]
    # 无残留半截临时文件
    leftovers = [p.name for p in dest.iterdir() if p.name != "data.bin"]
    assert leftovers == []


def test_download_retries_exhausted_cleans_half_file(tmp_path):
    payload = bytes(range(256)) * 400  # 102400 bytes
    stub = RangeStub(payload, short_first=10000, always_timeout_after=10000)
    sleeps = []
    be = ob.OpenIBackend(env=_env_token(), http_client=stub,
                         chunk_size=64 * 1024, max_retries=2, timeout=5.0,
                         backoff=0.5, sleep=sleeps.append)
    dest = tmp_path / "dl-fail"
    with pytest.raises(ob.OpenIBackendError) as ei:
        be.download_dataset("openi://dataset/u/p/data.bin", str(dest),
                            expected_sha256=hashlib.sha256(payload).hexdigest(),
                            expected_size=len(payload))
    assert "已收 10000 字节" in str(ei.value)
    assert "已尝试 3 次" in str(ei.value) or "尝试 3 次" in str(ei.value)
    assert sleeps == [0.5, 1.0]
    assert not (dest / "data.bin").exists()
    assert list(dest.iterdir()) == []  # 半截 .part 被清理，不留毒缓存


def test_download_checksum_failure_cleans_temp(tmp_path):
    payload = b"real-content" * 100
    stub = RangeStub(payload)
    be = ob.OpenIBackend(env=_env_token(), http_client=stub,
                         chunk_size=256, max_retries=1, timeout=5.0)
    dest = tmp_path / "dl-bad"
    with pytest.raises(ob.OpenIBackendError) as ei:
        be.download_dataset("openi://dataset/u/p/data.bin", str(dest),
                            expected_sha256="0" * 64,
                            expected_size=len(payload))
    assert ei.value.code == "checksum_mismatch"
    assert not (dest / "data.bin").exists()
    assert list(dest.iterdir()) == []


def test_cli_accepts_resilience_options_with_fake_backend(tmp_path):
    f = _file(tmp_path, "cli.bin", 16 * 1024)
    store = tmp_path / "fake-store"
    env = _env(HIVE_OPENI_BACKEND="fake", HIVE_OPENI_FAKE_STORE=str(store))
    r = subprocess.run(
        [sys.executable, str(SCRIPT), "upload-dataset", str(f),
         "--name", "demo/datasets", "--chunk-size", "4096",
         "--max-retries", "1", "--timeout", "5", "--backoff", "0.1",
         "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["ok"] is True
    assert out["remote_ref"] == "openi://dataset/demo/datasets/cli.bin"
    rp = subprocess.run(
        [sys.executable, str(SCRIPT), "probe", "--json", "--max-retries", "1",
         "--timeout", "5"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env)
    assert rp.returncode == 0
    assert json.loads(rp.stdout)["dry_run"] is False
