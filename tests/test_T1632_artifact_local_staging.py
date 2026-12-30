"""T-1632：本地分片中转 artifact stage/fetch --backend local。

钉住的口径：
1. stage 流式分块复制到 DIR/.staging/<id>.part + <id>.meta.json，
   完成后校验 sha256/size 并原子重命名到 DIR/<原文件名>，清理临时件；
2. 中断后 --resume 从已写偏移继续（resumed_from=已写字节），不重写前缀；
   不加 --resume 则从头重来；
3. 校验失败（源被篡改）→ exit 1，清理毒临时文件，不落最终文件；
4. fetch --id --backend local 校验 local_path 后复制，同样走分片与校验；
5. 目标已存在：内容相同幂等（already=true），内容不同拒绝（exit 1 不覆盖）；
6. 路径穿越/非法 staging id 被拒；
7. 不整文件读入内存：1MB 文件 64KB 分块复制峰值 Python 内存远小于文件大小。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tracemalloc
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "artifact_relay.py"
sys.path.insert(0, str(ROOT / "scripts"))
import artifact_relay as ar  # noqa: E402

MB = 1024 * 1024


def _env():
    env = {**os.environ}
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    env.pop("HIVE_ARTIFACT_ROOT", None)
    return env


def _run(root: Path, *args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=_env(),
    )


def _make_root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    (root / "tasks").mkdir(parents=True)
    (root / "tasks" / "T-1632.md").write_text(
        "---\nid: T-1632\n---\n", encoding="utf-8")
    (root / "artifacts").mkdir()
    return root


def _synthetic(size: int) -> bytes:
    block = bytes(range(256))
    return (block * (size // len(block) + 1))[:size]


def _make_file(tmp_path: Path, name="big.bin", size=MB) -> Path:
    p = tmp_path / name
    p.write_bytes(_synthetic(size))
    return p


def _register(root: Path, f: Path, name="big", kind="dataset"):
    r = _run(root, "add", str(f), "--task", "T-1632", "--kind", kind,
             "--name", name, "--json")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)["pointer"]


def _staging_files(dest: Path):
    st = dest / ".staging"
    return sorted(p.name for p in st.iterdir()) if st.is_dir() else []


def test_stage_1mb_chunked_verifies_and_atomic_renames(tmp_path):
    root = _make_root(tmp_path)
    f = _make_file(tmp_path, "big file.bin", MB)
    ptr = _register(root, f)
    dest = tmp_path / "dest"
    r = _run(root, "stage", ptr["id"], "--dest", str(dest),
             "--chunk-size", str(64 * 1024), "--json")
    assert r.returncode == 0, r.stderr
    res = json.loads(r.stdout)
    assert res["ok"] is True and res["schema"] == "hive.artifact.stage/v1"
    assert res["verified"] is True and res["already"] is False
    assert res["bytes"] == MB and res["chunks"] == 16
    assert res["resumed_from"] == 0
    target = dest / "big file.bin"
    assert Path(res["dest"]) == target.resolve()
    assert target.read_bytes() == f.read_bytes()
    assert hashlib.sha256(target.read_bytes()).hexdigest() == ptr["sha256"]
    # 临时件清理干净
    assert _staging_files(dest) == []


def test_interrupt_then_resume_continues_from_offset(tmp_path):
    root = _make_root(tmp_path)
    f = _make_file(tmp_path, "big.bin", MB)
    ptr = _register(root, f)
    dest = tmp_path / "dest"
    chunk = 64 * 1024
    # 直接调内部函数模拟写到第 3 块后中断
    with pytest.raises(ar._StageInterrupted):
        ar._stage_copy(key=ptr["id"], source=f.resolve(), dest_root=dest,
                       expected_sha=ptr["sha256"], expected_size=MB,
                       chunk_size=chunk, resume=False, orig_name=f.name,
                       stop_after_chunks=3)
    part = dest / ".staging" / f"{ptr['id']}.part"
    meta = dest / ".staging" / f"{ptr['id']}.meta.json"
    assert part.is_file() and meta.is_file()
    assert part.stat().st_size == 3 * chunk
    m = json.loads(meta.read_text(encoding="utf-8"))
    assert m["schema"] == "hive.artifact.staging/v1" and m["bytes_written"] == 3 * chunk
    assert not (dest / "big.bin").exists()
    # --resume 从 196608 字节继续
    r = _run(root, "stage", ptr["id"], "--dest", str(dest),
             "--chunk-size", str(chunk), "--resume", "--json")
    assert r.returncode == 0, r.stderr
    res = json.loads(r.stdout)
    assert res["resumed_from"] == 3 * chunk
    assert res["verified"] is True and res["already"] is False
    assert (dest / "big.bin").read_bytes() == f.read_bytes()
    assert _staging_files(dest) == []


def test_without_resume_restarts_from_zero(tmp_path):
    root = _make_root(tmp_path)
    f = _make_file(tmp_path, "big.bin", 256 * 1024)
    ptr = _register(root, f)
    dest = tmp_path / "dest"
    with pytest.raises(ar._StageInterrupted):
        ar._stage_copy(key=ptr["id"], source=f.resolve(), dest_root=dest,
                       expected_sha=ptr["sha256"], expected_size=256 * 1024,
                       chunk_size=64 * 1024, resume=False, orig_name=f.name,
                       stop_after_chunks=2)
    r = _run(root, "stage", ptr["id"], "--dest", str(dest),
             "--chunk-size", str(64 * 1024), "--json")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["resumed_from"] == 0
    assert (dest / "big.bin").read_bytes() == f.read_bytes()


def test_tampered_source_fails_verification_and_cleans_temp(tmp_path):
    root = _make_root(tmp_path)
    f = _make_file(tmp_path, "big.bin", 256 * 1024)
    ptr = _register(root, f)
    # 登记后篡改源文件 → stage 按指针预期 sha 校验失败
    data = bytearray(f.read_bytes())
    data[1000] ^= 0xFF
    f.write_bytes(bytes(data))
    dest = tmp_path / "dest"
    r = _run(root, "stage", ptr["id"], "--dest", str(dest),
             "--chunk-size", str(64 * 1024), "--json")
    assert r.returncode == 1
    assert "校验失败" in r.stderr
    assert not (dest / "big.bin").exists()
    assert _staging_files(dest) == []


def test_target_exists_same_ok_different_refused(tmp_path):
    root = _make_root(tmp_path)
    f = _make_file(tmp_path, "big.bin", 128 * 1024)
    ptr = _register(root, f)
    dest = tmp_path / "dest"
    dest.mkdir()
    # 不同内容：拒绝覆盖，原文件不动
    (dest / "big.bin").write_bytes(b"other content")
    r = _run(root, "stage", ptr["id"], "--dest", str(dest),
             "--chunk-size", str(32 * 1024), "--json")
    assert r.returncode == 1
    assert "拒绝覆盖" in r.stderr
    assert (dest / "big.bin").read_bytes() == b"other content"
    assert _staging_files(dest) == []
    # 相同内容：幂等 already=true
    (dest / "big.bin").write_bytes(f.read_bytes())
    r2 = _run(root, "stage", ptr["id"], "--dest", str(dest), "--json")
    assert r2.returncode == 0, r2.stderr
    out = json.loads(r2.stdout)
    assert out["already"] is True and out["verified"] is True
    assert _staging_files(dest) == []


def test_fetch_local_backend_verifies_and_copies(tmp_path):
    root = _make_root(tmp_path)
    f = _make_file(tmp_path, "model.bin", 512 * 1024)
    ptr = _register(root, f, name="llm", kind="model")
    dest = tmp_path / "out"
    r = _run(root, "fetch", ptr["id"], "--dest", str(dest),
             "--backend", "local", "--chunk-size", str(64 * 1024), "--json")
    assert r.returncode == 0, r.stderr
    res = json.loads(r.stdout)
    assert res["ok"] is True and res["schema"] == "hive.artifact.fetch/v1"
    assert res["backend"] == "local" and res["verified"] is True
    assert res["chunks"] == 8
    assert (dest / "model.bin").read_bytes() == f.read_bytes()
    # 本地源被篡改 → 拒绝（exit 1）
    f.write_bytes(b"tampered")
    r2 = _run(root, "fetch", ptr["id"], "--dest", str(tmp_path / "out2"),
              "--backend", "local", "--json")
    assert r2.returncode == 1
    assert "校验失败" in r2.stderr
    # fetch 只支持 local 后端
    r3 = _run(root, "fetch", ptr["id"], "--dest", str(tmp_path / "out3"),
              "--backend", "openi", "--json")
    assert r3.returncode == 2


def test_path_traversal_and_bad_keys_rejected(tmp_path):
    root = _make_root(tmp_path)
    # 目标参数带穿越：不存在 → 拒绝（不落任何文件）
    r = _run(root, "stage", "../escape.bin", "--dest", str(tmp_path / "d"))
    assert r.returncode in (1, 2)
    assert not (tmp_path / "escape.bin").exists()
    # 非法 staging id 直接拒绝
    f = _make_file(tmp_path, "x.bin", 1024)
    with pytest.raises(ar.RelayError):
        ar._stage_copy(key="../evil", source=f.resolve(),
                       dest_root=tmp_path / "d",
                       expected_sha=hashlib.sha256(f.read_bytes()).hexdigest(),
                       expected_size=1024, chunk_size=512, resume=False,
                       orig_name="x.bin")
    assert not (tmp_path / "evil.part").exists()
    assert not (tmp_path / "d" / "evil.part").exists()
    # stage 未登记的普通文件也能分片复制（自动 file-<slug> key）
    r2 = _run(root, "stage", str(f), "--dest", str(tmp_path / "d2"),
              "--chunk-size", "512", "--json")
    assert r2.returncode == 0, r2.stderr
    res = json.loads(r2.stdout)
    assert res["id"].startswith("file-")
    assert (tmp_path / "d2" / "x.bin").read_bytes() == f.read_bytes()
    # chunk-size 非法
    r3 = _run(root, "stage", str(f), "--dest", str(tmp_path / "d3"),
              "--chunk-size", "0")
    assert r3.returncode == 2


def test_chunked_copy_peak_memory_bounded(tmp_path):
    root = _make_root(tmp_path)
    f = _make_file(tmp_path, "big.bin", MB)
    ptr = _register(root, f)
    dest = tmp_path / "dest"
    tracemalloc.start()
    try:
        res = ar._stage_copy(
            key=ptr["id"], source=f.resolve(), dest_root=dest,
            expected_sha=ptr["sha256"], expected_size=MB,
            chunk_size=64 * 1024, resume=False, orig_name=f.name)
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert res["verified"] is True
    # 64KB 分块流式复制：Python 侧峰值远小于 1MB 文件本身
    assert peak < 512 * 1024, f"peak={peak}"
