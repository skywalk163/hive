"""T-1633：OpenI 后端适配 scripts/openi_backend.py。

钉住的口径：
1. 接口齐备：upload_dataset / download_dataset / upload_model / download_model / probe；
2. HTTP 传输（注入 stub client）：上传 init→分片 PUT→complete 的 payload/headers
   （Authorization: Bearer <token>、X-Chunk-SHA256、sha256/size/meta），返回
   openi://<kind>/<target>/<filename>；下载写盘并校验 sha256/size；
3. 缺 OPENI_TOKEN 报可诊断错误（exit 2，提示 OPENI_TOKEN），不发起任何请求；
4. 令牌绝不泄露：错误信息/输出/probe/dry-run 计划都不含令牌原文（只出现 ***）；
5. --dry-run 只打印计划不传数据（stub 断言 0 次调用）；
6. openi CLI 传输（注入 cli_runner/which）：dataset upload/download 命令行拼装正确；
7. 假 OpenI 后端（HIVE_OPENI_BACKEND=fake）可无凭据端到端上传下载校验。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "openi_backend.py"
sys.path.insert(0, str(ROOT / "scripts"))
import openi_backend as ob  # noqa: E402

TOKEN = "openi-SECRET-token-9f8e7d6c5b4a"


def _env(**extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("OPENI_") and not k.startswith("HIVE_OPENI")}
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    env.update(extra)
    return env


def _run_cli(*args, env=None):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env or _env(),
    )


def _file(tmp_path: Path, name="data.bin", size=300 * 1024) -> Path:
    p = tmp_path / name
    block = bytes(range(256))
    p.write_bytes((block * (size // len(block) + 1))[:size])
    return p


class StubClient:
    """内存里的假 OpenI HTTP API：记录每次请求并按协议应答。"""

    def __init__(self, blobs=None, error_status=None, error_body=b"",
                 raise_exc=None):
        self.calls = []
        self.blobs = dict(blobs or {})  # filename -> bytes
        self.chunks = {}
        self.error_status = error_status
        self.error_body = error_body
        self.raise_exc = raise_exc

    def request(self, method, url, headers=None, data=None, timeout=None):
        self.calls.append({"method": method, "url": url,
                           "headers": dict(headers or {}), "data": data,
                           "timeout": timeout})
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.error_status:
            return ob.HttpResponse(self.error_status, {}, self.error_body)
        if url.endswith("/upload/init"):
            body = json.loads(data.decode("utf-8"))
            self._init = body
            self.chunks = {}
            return ob.HttpResponse(200, {}, json.dumps(
                {"upload_id": "up-1"}).encode("utf-8"))
        if "/upload/up-1/chunk/" in url:
            idx = int(url.rsplit("/", 1)[-1])
            self.chunks[idx] = bytes(data)
            return ob.HttpResponse(200, {}, b"{}")
        if url.endswith("/upload/up-1/complete"):
            name = self._init["filename"]
            parts = [self.chunks[i] for i in sorted(self.chunks)]
            self.blobs[name] = b"".join(parts)
            body = json.loads(data.decode("utf-8"))
            self._complete = body
            return ob.HttpResponse(200, {}, json.dumps(
                {"remote_ref": None}).encode("utf-8"))
        if method == "GET" and "/files/" in url:
            name = url.rsplit("/files/", 1)[-1]
            if name in self.blobs:
                return ob.HttpResponse(200, {}, self.blobs[name])
            return ob.HttpResponse(404, {}, b"not found")
        return ob.HttpResponse(400, {}, b"unexpected")


def test_upload_dataset_http_payload_headers_and_ref(tmp_path):
    f = _file(tmp_path, "syn25.zip")
    stub = StubClient()
    env = _env(OPENI_TOKEN=TOKEN, OPENI_API_BASE="https://openi.example",
               OPENI_TRANSPORT="http")
    be = ob.OpenIBackend(env=env, http_client=stub, chunk_size=64 * 1024)
    ref = be.upload_dataset(str(f), "skywalk163/hive-artifacts",
                            meta={"task": "T-1633"})
    assert ref == "openi://dataset/skywalk163/hive-artifacts/syn25.zip"
    # init
    init = stub.calls[0]
    assert init["method"] == "POST"
    assert init["url"] == ("https://openi.example/api/v1/datasets/"
                           "skywalk163/hive-artifacts/upload/init")
    assert init["headers"]["Authorization"] == f"Bearer {TOKEN}"
    ibody = json.loads(init["data"].decode("utf-8"))
    assert ibody["filename"] == "syn25.zip"
    assert ibody["size"] == f.stat().st_size
    assert ibody["sha256"] == hashlib.sha256(f.read_bytes()).hexdigest()
    assert ibody["chunk_size"] == 64 * 1024
    assert ibody["meta"] == {"task": "T-1633"}
    # chunks：5 块（300KB / 64KB），内容与文件切片一致，带 X-Chunk-SHA256
    chunk_calls = [c for c in stub.calls if "/chunk/" in c["url"]]
    assert len(chunk_calls) == 5
    content = f.read_bytes()
    for i, c in enumerate(chunk_calls):
        assert c["method"] == "PUT"
        assert c["url"].endswith(f"/upload/up-1/chunk/{i}")
        expect = content[i * 65536:(i + 1) * 65536]
        assert c["data"] == expect
        assert c["headers"]["X-Chunk-SHA256"] == hashlib.sha256(expect).hexdigest()
        assert c["headers"]["Authorization"] == f"Bearer {TOKEN}"
    # complete + 服务端重组一致
    assert stub.calls[-1]["url"].endswith("/upload/up-1/complete")
    assert stub._complete["sha256"] == ibody["sha256"]
    assert stub._complete["chunks"] == 5
    assert stub.blobs["syn25.zip"] == content
    # 返回值/任何调用参数都不外漏令牌到结果对象
    assert TOKEN not in ref


def test_upload_model_http_uses_models_endpoint(tmp_path):
    f = _file(tmp_path, "model_SYN.pt", 128 * 1024)
    stub = StubClient()
    env = _env(OPENI_TOKEN=TOKEN, OPENI_API_BASE="https://openi.example",
               OPENI_TRANSPORT="http")
    be = ob.OpenIBackend(env=env, http_client=stub, chunk_size=64 * 1024)
    ref = be.upload_model(str(f), "skywalk163/light-prism-30")
    assert ref == "openi://model/skywalk163/light-prism-30/model_SYN.pt"
    assert stub.calls[0]["url"] == ("https://openi.example/api/v1/models/"
                                    "skywalk163/light-prism-30/upload/init")
    assert stub.blobs["model_SYN.pt"] == f.read_bytes()


def test_download_dataset_http_verifies_sha_and_size(tmp_path):
    payload = b"downloaded-dataset-bytes" * 100
    sha = hashlib.sha256(payload).hexdigest()
    stub = StubClient(blobs={"syn25.zip": payload})
    env = _env(OPENI_TOKEN=TOKEN, OPENI_API_BASE="https://openi.example",
               OPENI_TRANSPORT="http")
    be = ob.OpenIBackend(env=env, http_client=stub)
    dest = tmp_path / "out"
    res = be.download_dataset("openi://dataset/skywalk163/hive-artifacts/syn25.zip",
                              str(dest), expected_sha256=sha,
                              expected_size=len(payload))
    assert res["ok"] is True and res["verified"] is True
    assert res["bytes"] == len(payload) and res["sha256"] == sha
    assert res["cache_hit"] is False
    out = dest / "syn25.zip"
    assert out.read_bytes() == payload and Path(res["path"]) == out
    get = stub.calls[0]
    assert get["method"] == "GET"
    assert get["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert get["url"] == ("https://openi.example/api/v1/datasets/"
                          "skywalk163/hive-artifacts/files/syn25.zip")


def test_download_model_and_checksum_mismatch_rejected(tmp_path):
    payload = b"weights-v1"
    stub = StubClient(blobs={"model.pt": payload})
    env = _env(OPENI_TOKEN=TOKEN, OPENI_API_BASE="https://openi.example",
               OPENI_TRANSPORT="http")
    be = ob.OpenIBackend(env=env, http_client=stub)
    dest = tmp_path / "m"
    res = be.download_model("openi://model/u/p/model.pt", str(dest),
                            expected_sha256=hashlib.sha256(payload).hexdigest())
    assert res["ok"] is True and (dest / "model.pt").read_bytes() == payload
    # sha 不匹配 → 拒绝，不落最终文件
    dest2 = tmp_path / "bad"
    with pytest.raises(ob.OpenIBackendError) as ei:
        be.download_model("openi://model/u/p/model.pt", str(dest2),
                          expected_sha256="0" * 64)
    assert ei.value.code == "checksum_mismatch"
    assert not (dest2 / "model.pt").exists()
    assert not list(dest2.glob("*.part")) if dest2.is_dir() else True
    # remote_ref 类型不匹配
    with pytest.raises(ob.OpenIBackendError):
        be.download_dataset("openi://model/u/p/model.pt", str(tmp_path / "x"))


def test_missing_token_diagnosable_no_request(tmp_path):
    f = _file(tmp_path, "d.bin", 1024)
    stub = StubClient()
    env = _env(OPENI_API_BASE="https://openi.example", OPENI_TRANSPORT="http")
    be = ob.OpenIBackend(env=env, http_client=stub)
    with pytest.raises(ob.OpenIBackendError) as ei:
        be.upload_dataset(str(f), "u/p")
    assert ei.value.code == "missing_token"
    assert "OPENI_TOKEN" in str(ei.value)
    assert ei.value.exit_code == 2
    assert stub.calls == []
    # CLI：缺 token 上传报错 exit 2，提示 OPENI_TOKEN
    r = _run_cli("--json", "upload-dataset", str(f), "--name", "u/p", env=env)
    assert r.returncode == 2
    assert "OPENI_TOKEN" in r.stderr
    # probe 不受缺 token 影响，如实报告 token_present=false
    rp = _run_cli("probe", "--json", env=env)
    assert rp.returncode == 0
    info = json.loads(rp.stdout)
    assert info["token_present"] is False and info["ok"] is False


def test_errors_and_outputs_never_leak_token(tmp_path):
    payload = b"abc"
    # 1) 服务端 500 且 body 回显了令牌 → 异常文本必须脱敏
    stub = StubClient(error_status=500, error_body=f"bad token {TOKEN}".encode())
    env = _env(OPENI_TOKEN=TOKEN, OPENI_API_BASE="https://openi.example",
               OPENI_TRANSPORT="http")
    be = ob.OpenIBackend(env=env, http_client=stub)
    with pytest.raises(ob.OpenIBackendError) as ei:
        be.upload_dataset(str(_file(tmp_path, "x.bin", 2048)), "u/p")
    assert TOKEN not in str(ei.value)
    assert "***" in str(ei.value)
    # 2) 传输异常消息里带令牌 → 同样脱敏
    stub2 = StubClient(raise_exc=RuntimeError(f"boom {TOKEN}"))
    be2 = ob.OpenIBackend(env=env, http_client=stub2)
    with pytest.raises(ob.OpenIBackendError) as ei2:
        be2.download_dataset("openi://dataset/u/p/x.bin", str(tmp_path / "o"))
    assert TOKEN not in str(ei2.value)
    # 3) probe / dry-run 输出也不含令牌原文
    rp = _run_cli("probe", "--json", env=env)
    assert rp.returncode == 0
    assert TOKEN not in rp.stdout and TOKEN not in rp.stderr
    assert json.loads(rp.stdout)["token_present"] is True
    rd = _run_cli("--dry-run", "--json", "upload-dataset",
                  str(_file(tmp_path, "y.bin", 4096)), "--name", "u/p", env=env)
    assert rd.returncode == 0
    assert TOKEN not in rd.stdout and TOKEN not in rd.stderr
    plan = json.loads(rd.stdout)["plan"]
    assert plan["headers"]["Authorization"] == "Bearer ***"
    assert plan["token_present"] is True


def test_dry_run_makes_zero_requests(tmp_path):
    f = _file(tmp_path, "d.bin", 4096)
    stub = StubClient(raise_exc=AssertionError("dry-run 不应发出请求"))
    env = _env(OPENI_TOKEN=TOKEN, OPENI_API_BASE="https://openi.example",
               OPENI_TRANSPORT="http")
    be = ob.OpenIBackend(env=env, http_client=stub, dry_run=True)
    ref = be.upload_dataset(str(f), "u/p", meta={"k": "v"})
    assert ref == "openi://dataset/u/p/d.bin"
    assert stub.calls == []
    assert be.last_plan["action"] == "upload_dataset"
    assert be.last_plan["sha256"] == hashlib.sha256(f.read_bytes()).hexdigest()
    res = be.download_dataset("openi://dataset/u/p/d.bin", str(tmp_path / "o"))
    assert res["dry_run"] is True and stub.calls == []


def test_cli_transport_dataset_upload_download(tmp_path):
    f = _file(tmp_path, "cli-data.zip", 2048)
    calls = []

    def runner(cmd, env=None):
        calls.append({"cmd": list(cmd), "env": dict(env or {})})
        if "download" in cmd:
            p = Path(cmd[cmd.index("-p") + 1])
            (p / cmd[cmd.index("-f") + 1]).write_bytes(f.read_bytes())
        return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")

    env = _env(OPENI_TOKEN=TOKEN, OPENI_TRANSPORT="cli",
               OPENI_DATASET_CLUSTER="gpu")
    be = ob.OpenIBackend(
        env=env, cli_runner=runner,
        which=lambda name: "/usr/bin/openi" if name == "openi" else None)
    assert be.transport == "cli"
    ref = be.upload_dataset(str(f), "skywalk163/hive-artifacts")
    assert ref == "openi://dataset/skywalk163/hive-artifacts/cli-data.zip"
    cmd = calls[0]["cmd"]
    assert cmd[:3] == ["/usr/bin/openi", "dataset", "upload"]
    assert cmd[cmd.index("-f") + 1] == str(f.resolve())
    assert cmd[cmd.index("-r") + 1] == "skywalk163/hive-artifacts"
    assert cmd[cmd.index("-c") + 1] == "gpu"
    assert calls[0]["env"]["OPENI_TOKEN"] == TOKEN
    dest = tmp_path / "dl"
    res = be.download_dataset(ref, str(dest),
                              expected_sha256=hashlib.sha256(f.read_bytes()).hexdigest())
    assert res["ok"] is True and (dest / "cli-data.zip").read_bytes() == f.read_bytes()
    cmd2 = calls[1]["cmd"]
    assert cmd2[:3] == ["/usr/bin/openi", "dataset", "download"]
    assert cmd2[cmd2.index("-f") + 1] == "cli-data.zip"
    assert cmd2[cmd2.index("-p") + 1] == str(dest)


def test_fake_backend_end_to_end(tmp_path):
    store = tmp_path / "fake-store"
    env = _env(HIVE_OPENI_BACKEND="fake", HIVE_OPENI_FAKE_STORE=str(store))
    be = ob.create_backend(env=env, chunk_size=64 * 1024)
    assert isinstance(be, ob.FakeOpenIBackend)
    f = _file(tmp_path, "fake-data.bin", 200 * 1024)
    dst = []
    assert be.probe()["ok"] is True
    ref = be.upload_dataset(str(f), "demo/datasets")
    assert ref == "openi://dataset/demo/datasets/fake-data.bin"
    sha = hashlib.sha256(f.read_bytes()).hexdigest()
    res = be.download_dataset(ref, str(tmp_path / "out"), expected_sha256=sha,
                              expected_size=f.stat().st_size)
    assert res["ok"] is True and res["verified"] is True
    assert (tmp_path / "out" / "fake-data.bin").read_bytes() == f.read_bytes()
    # 模型同样可用
    mref = be.upload_model(str(f), "demo/models")
    assert mref == "openi://model/demo/models/fake-data.bin"
    mres = be.download_model(mref, str(tmp_path / "out2"), expected_sha256=sha)
    assert mres["ok"] is True
    # 远端不存在 → 报错
    with pytest.raises(ob.OpenIBackendError):
        be.download_dataset("openi://dataset/demo/datasets/nope.bin",
                            str(tmp_path / "out3"))


def test_bad_args_and_probe_fields(tmp_path):
    env = _env(OPENI_TOKEN=TOKEN, OPENI_API_BASE="https://openi.example")
    be = ob.OpenIBackend(env=env, http_client=StubClient(),
                         which=lambda n: None)
    info = be.probe()
    assert info["schema"] == "hive.openi.probe/v1"
    assert info["ok"] is True and info["token_present"] is True
    assert info["cli"] == {"openi": False, "openi_bridge": False}
    assert info["api_base"] == "https://openi.example"
    with pytest.raises(ob.OpenIBackendError) as ei:
        be.upload_dataset(str(tmp_path / "missing.bin"), "u/p")
    assert ei.value.code == "missing_file"
    with pytest.raises(ob.OpenIBackendError) as ei2:
        be.upload_dataset(str(_file(tmp_path, "a.bin", 10)), "")
    assert ei2.value.code == "missing_config"
    with pytest.raises(ob.OpenIBackendError):
        be.download_dataset("not-a-ref", str(tmp_path / "o"))
    with pytest.raises(ob.OpenIBackendError):
        ob.OpenIBackend(env=env, http_client=StubClient(), chunk_size=0)
