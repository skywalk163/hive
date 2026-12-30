"""T-1634：artifact push/pull --backend openi 与状态迁移。

钉住的口径：
1. push 成功后指针 state local→uploaded，写 remote_ref/remote_name/uploaded_at
   且 backend 变 openi；
2. 已 uploaded 且 remote_ref 存在时幂等跳过（skipped=true，--force 重传）；
3. push 失败（缺本地文件/本地被篡改/后端异常）保留 local 状态并输出可诊断原因；
4. push --dry-run 不上传、不改指针；model 走 upload_model，dataset/bundle 走
   upload_dataset；--dataset-name/--model-name 与 kind 不匹配报参数错误；
5. pull 下载到临时目录独立复核 sha256/size 后原子落盘，目标已存在不同内容拒绝；
   sha 不匹配（远端被篡改）拒绝且不留半截文件；缺 remote_ref 报校验错误。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "artifact_relay.py"
sys.path.insert(0, str(ROOT / "scripts"))
import artifact_relay as ar  # noqa: E402


def _env(store: Path, **extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("HIVE_OPENI") and not k.startswith("OPENI_")}
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    env.update({"HIVE_OPENI_BACKEND": "fake",
                "HIVE_OPENI_FAKE_STORE": str(store)})
    env.update(extra)
    return env


def _run(root: Path, store: Path, *args, env=None):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env or _env(store),
    )


def _make_root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    (root / "tasks").mkdir(parents=True)
    (root / "tasks" / "T-1634.md").write_text(
        "---\nid: T-1634\n---\n", encoding="utf-8")
    (root / "artifacts").mkdir()
    return root


def _make_file(tmp_path: Path, name="syn25.zip", size=200 * 1024) -> Path:
    p = tmp_path / name
    block = bytes(range(256))
    p.write_bytes((block * (size // len(block) + 1))[:size])
    return p


def _add(root: Path, f: Path, kind="dataset", name="syn25"):
    r = _run(root, root.parent / "store", "add", str(f), "--task", "T-1634",
             "--kind", kind, "--name", name, "--json")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)["pointer"]


def _ptr(root: Path, aid: str) -> dict:
    return json.loads((root / "artifacts" / f"{aid}.json").read_text(encoding="utf-8"))


def test_push_transitions_state_then_idempotent_and_force(tmp_path):
    root = _make_root(tmp_path)
    store = tmp_path / "store"
    f = _make_file(tmp_path)
    ptr = _add(root, f)
    aid = ptr["id"]
    assert ptr["state"] == "local" and ptr["backend"] == "local"
    r = _run(root, store, "push", aid, "--backend", "openi", "--json")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["ok"] is True and out["skipped"] is False
    assert out["state"] == "uploaded" and out["backend"] == "openi"
    assert out["remote_ref"] == f"openi://dataset/syn25/{f.name}"
    assert out["remote_name"] == "syn25" and out["uploaded_at"]
    on_disk = _ptr(root, aid)
    assert on_disk["state"] == "uploaded" and on_disk["backend"] == "openi"
    assert on_disk["remote_ref"] == out["remote_ref"]
    assert on_disk["remote_name"] == "syn25"
    assert on_disk["uploaded_at"] == out["uploaded_at"]
    assert on_disk["sha256"] == ptr["sha256"] and on_disk["size"] == ptr["size"]
    # 幂等跳过
    r2 = _run(root, store, "push", aid, "--backend", "openi", "--json")
    assert r2.returncode == 0
    out2 = json.loads(r2.stdout)
    assert out2["skipped"] is True and out2["remote_ref"] == out["remote_ref"]
    assert out2["uploaded_at"] == out["uploaded_at"]
    # --force 重传
    r3 = _run(root, store, "push", aid, "--backend", "openi", "--force", "--json")
    assert r3.returncode == 0, r3.stderr
    out3 = json.loads(r3.stdout)
    assert out3["skipped"] is False and out3["state"] == "uploaded"


def test_push_model_and_bundle_kind_routing(tmp_path):
    root = _make_root(tmp_path)
    store = tmp_path / "store"
    mf = _make_file(tmp_path, "model_SYN.pt", 64 * 1024)
    mptr = _add(root, mf, kind="model", name="light-prism")
    r = _run(root, store, "push", mptr["id"], "--backend", "openi",
             "--model-name", "skywalk163/light-prism-30", "--json")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["remote_ref"] == "openi://model/skywalk163/light-prism-30/model_SYN.pt"
    assert out["remote_name"] == "skywalk163/light-prism-30"
    # model 用 --dataset-name → 参数错误 exit 2
    mptr2 = _add(root, mf, kind="model", name="other-model")
    bad = _run(root, store, "push", mptr2["id"], "--dataset-name", "x")
    assert bad.returncode == 2
    # bundle 走 dataset 通道
    bf = _make_file(tmp_path, "bundle.zip", 32 * 1024)
    bptr = _add(root, bf, kind="bundle", name="bundle-kit")
    rb = _run(root, store, "push", bptr["id"], "--json")
    assert rb.returncode == 0, rb.stderr
    assert json.loads(rb.stdout)["remote_ref"] == "openi://dataset/bundle-kit/bundle.zip"
    # push --backend local 拒绝
    rl = _run(root, store, "push", bptr["id"], "--backend", "local")
    assert rl.returncode == 2


def test_push_dry_run_does_not_upload_or_mutate_pointer(tmp_path):
    root = _make_root(tmp_path)
    store = tmp_path / "store"
    f = _make_file(tmp_path)
    ptr = _add(root, f)
    r = _run(root, store, "push", ptr["id"], "--backend", "openi",
             "--dry-run", "--json")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["ok"] is True and out["dry_run"] is True
    assert out["state"] == "local"
    assert out["remote_ref"] == f"openi://dataset/syn25/{f.name}"
    assert out["plan"]["action"] == "upload_dataset"
    # 指针完全没被改
    assert _ptr(root, ptr["id"]) == ptr
    # fake store 里没有落任何对象
    assert not store.exists() or not any(store.rglob("*.zip"))


def test_push_missing_or_tampered_local_keeps_local_state(tmp_path):
    root = _make_root(tmp_path)
    store = tmp_path / "store"
    f = _make_file(tmp_path)
    ptr = _add(root, f)
    # 本地文件被篡改 → 校验失败 exit 1，指针保持 local
    f.write_bytes(b"tampered content")
    r = _run(root, store, "push", ptr["id"], "--json")
    assert r.returncode == 1
    out = json.loads(r.stdout)
    assert out["ok"] is False and out["state"] == "local"
    assert "校验失败" in out["error"]
    assert _ptr(root, ptr["id"])["state"] == "local"
    assert _ptr(root, ptr["id"])["remote_ref"] is None
    # 本地文件缺失 → exit 1 可诊断
    f.unlink()
    r2 = _run(root, store, "push", ptr["id"], "--json")
    assert r2.returncode == 1
    out2 = json.loads(r2.stdout)
    assert out2["ok"] is False and "本地文件不存在" in out2["error"]
    assert _ptr(root, ptr["id"])["state"] == "local"


class _FailBackend:
    class _Err(Exception):
        exit_code = 3
        code = "transport"

    def upload_dataset(self, *a, **k):
        raise self._Err("boom: 远端 503")

    def upload_model(self, *a, **k):
        raise self._Err("boom: 远端 503")


def test_push_backend_error_keeps_local_and_reports_diagnostic(tmp_path, monkeypatch,
                                                              capsys):
    root = _make_root(tmp_path)
    store = tmp_path / "store"
    f = _make_file(tmp_path)
    ptr = _add(root, f)
    monkeypatch.setattr(ar, "_load_openi_backend",
                        lambda **kw: _FailBackend())
    rc = ar.main(["--root", str(root), "push", ptr["id"], "--backend", "openi",
                  "--json"])
    assert rc == 3
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["state"] == "local"
    assert "boom: 远端 503" in out["error"]
    assert out["error_code"] == "transport"
    assert _ptr(root, ptr["id"])["state"] == "local"
    assert _ptr(root, ptr["id"])["remote_ref"] is None


def test_pull_downloads_verifies_and_atomic_lands(tmp_path):
    root = _make_root(tmp_path)
    store = tmp_path / "store"
    f = _make_file(tmp_path)
    ptr = _add(root, f)
    assert _run(root, store, "push", ptr["id"], "--json").returncode == 0
    dest = tmp_path / "downloads"
    r = _run(root, store, "pull", ptr["id"], "--dest", str(dest), "--json")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["ok"] is True and out["verified"] is True and out["already"] is False
    assert out["sha256"] == ptr["sha256"] and out["bytes"] == ptr["size"]
    landed = Path(out["path"])
    assert landed == (dest / f.name)
    assert landed.read_bytes() == f.read_bytes()
    # 没有残留临时目录/半截文件
    staging = dest / ".staging"
    assert not staging.exists() or list(staging.iterdir()) == []
    # 再次 pull 同目录 → 幂等 already=true
    r2 = _run(root, store, "pull", ptr["id"], "--dest", str(dest), "--json")
    assert r2.returncode == 0
    assert json.loads(r2.stdout)["already"] is True
    # 目标已存在不同内容 → 拒绝覆盖
    dest3 = tmp_path / "dl3"
    dest3.mkdir()
    (dest3 / f.name).write_bytes(b"different")
    r3 = _run(root, store, "pull", ptr["id"], "--dest", str(dest3), "--json")
    assert r3.returncode == 1
    assert "拒绝覆盖" in r3.stderr
    assert (dest3 / f.name).read_bytes() == b"different"


def test_pull_checksum_mismatch_rejected_no_half_file(tmp_path):
    root = _make_root(tmp_path)
    store = tmp_path / "store"
    f = _make_file(tmp_path)
    ptr = _add(root, f)
    assert _run(root, store, "push", ptr["id"], "--json").returncode == 0
    # 篡改远端（fake store）对象 → pull 校验失败、不落盘
    blobs = list(store.rglob("*.zip"))
    assert len(blobs) == 1
    data = bytearray(blobs[0].read_bytes())
    data[10] ^= 0xFF
    blobs[0].write_bytes(bytes(data))
    dest = tmp_path / "dl-bad"
    r = _run(root, store, "pull", ptr["id"], "--dest", str(dest), "--json")
    assert r.returncode == 1
    out = json.loads(r.stdout)
    assert out["ok"] is False and "校验" in out["error"] or "sha256" in out["error"]
    assert not (dest / f.name).exists()
    staging = dest / ".staging"
    assert not staging.exists() or list(staging.iterdir()) == []


def test_pull_without_remote_ref_and_local_backend_rejected(tmp_path):
    root = _make_root(tmp_path)
    store = tmp_path / "store"
    f = _make_file(tmp_path)
    ptr = _add(root, f)
    r = _run(root, store, "pull", ptr["id"], "--dest", str(tmp_path / "d"))
    assert r.returncode == 1
    assert "remote_ref" in r.stderr
    r2 = _run(root, store, "pull", ptr["id"], "--dest", str(tmp_path / "d"),
              "--backend", "local")
    assert r2.returncode == 2


class _RecordingBackend:
    instances = []

    def __init__(self, data: bytes):
        self.data = data
        self.calls = []
        self.last_plan = None
        _RecordingBackend.instances.append(self)

    def upload_dataset(self, local_path, name, meta=None):
        self.calls.append(("upload_dataset", local_path, name))
        return f"openi://dataset/{name}/{Path(local_path).name}"

    def upload_model(self, local_path, name, meta=None):
        self.calls.append(("upload_model", local_path, name))
        return f"openi://model/{name}/{Path(local_path).name}"

    def _download(self, kind, ref, dest, expected_sha256, expected_size):
        self.calls.append((f"download_{kind}", ref, dest))
        d = Path(dest)
        d.mkdir(parents=True, exist_ok=True)
        out = d / ref.rsplit("/", 1)[-1]
        out.write_bytes(self.data)
        return {"ok": True, "path": str(out), "bytes": len(self.data),
                "sha256": hashlib.sha256(self.data).hexdigest(),
                "verified": True, "cache_hit": False}

    def download_dataset(self, ref, dest, expected_sha256=None, expected_size=None):
        return self._download("dataset", ref, dest, expected_sha256, expected_size)

    def download_model(self, ref, dest, expected_sha256=None, expected_size=None):
        return self._download("model", ref, dest, expected_sha256, expected_size)


def test_push_pull_dispatch_by_kind_with_injected_backend(tmp_path, monkeypatch,
                                                          capsys):
    root = _make_root(tmp_path)
    store = tmp_path / "store"
    mf = _make_file(tmp_path, "weights.pt", 16 * 1024)
    ptr = _add(root, mf, kind="model", name="mm")
    be = _RecordingBackend(mf.read_bytes())
    monkeypatch.setattr(ar, "_load_openi_backend", lambda **kw: be)
    assert ar.main(["--root", str(root), "push", ptr["id"],
                    "--model-name", "u/p", "--json"]) == 0
    assert be.calls[-1][0] == "upload_model"
    capsys.readouterr()
    dest = tmp_path / "d"
    assert ar.main(["--root", str(root), "pull", ptr["id"], "--dest", str(dest),
                    "--json"]) == 0
    assert be.calls[-1][0] == "download_model"
    out = json.loads(capsys.readouterr().out)
    assert out["path"] == str(dest / "weights.pt") and out["verified"] is True

    # pull 后端异常（not_found）→ exit 3 且 JSON 可诊断，不落盘
    class _NF(_RecordingBackend):
        class _Err(Exception):
            exit_code = 3
            code = "not_found"

        def download_model(self, *a, **k):
            raise self._Err("远端对象不存在")

    monkeypatch.setattr(ar, "_load_openi_backend", lambda **kw: _NF(b""))
    rc = ar.main(["--root", str(root), "pull", ptr["id"],
                  "--dest", str(tmp_path / "d2"), "--json"])
    assert rc == 3
    o = json.loads(capsys.readouterr().out)
    assert o["ok"] is False and o["error_code"] == "not_found"
    assert not (tmp_path / "d2" / "weights.pt").exists()
