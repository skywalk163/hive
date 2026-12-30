"""T-1637：SCNet→OpenI 一键中转 relay 编排与交接 JSON。

钉住的口径：
1. relay 全链路 add→stage→push→verify 成功：退出 0，输出/落盘交接 JSON
   schema=hive.artifact.handoff/v1（artifact_id,task,kind,name,sha256,size,
   backend,remote_ref,download_cmd,openi_url_info,status=uploaded）；指针
   变 uploaded+remote_ref；staging 目录留下已中转文件、无 .part 残留；
2. 失败即停且退出码区分：参数/输入错误 exit 2（不写指针），stage 校验失败
   exit 1，push 传输失败 exit 3（指针保持 local，已 staging 文件保留为断点），
   verify 失败 exit 1；交接 JSON 带 status=failed / failed_step / error；
3. --dry-run 零副作用：不写指针、不建 staging、不上传（factory 收到 dry_run=True，
   fake store 无对象），status=dry_run 且带 remote_ref 预览与 plan；
4. --out 把交接 JSON 落盘文件。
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
SCRIPT = ROOT / "scripts" / "artifact_relay.py"
sys.path.insert(0, str(ROOT / "scripts"))
import artifact_relay as ar  # noqa: E402


def _env(store: Path, **extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("HIVE_OPENI") and not k.startswith("OPENI_")}
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    env.update({"HIVE_OPENI_BACKEND": "fake",
                "HIVE_OPENI_FAKE_STORE": str(store),
                "HIVE_OPENI_CACHE": "off"})
    env.update(extra)
    return env


def _run(root: Path, store: Path, *args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=_env(store))


def _make_root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    (root / "tasks").mkdir(parents=True)
    (root / "tasks" / "T-1637.md").write_text("---\nid: T-1637\n---\n",
                                               encoding="utf-8")
    (root / "artifacts").mkdir()
    return root


def _make_file(tmp_path: Path, name="syn25.bin", size=200 * 1024) -> Path:
    p = tmp_path / name
    block = bytes(range(256))
    p.write_bytes((block * (size // len(block) + 1))[:size])
    return p


HANDOFF_KEYS = ("schema", "artifact_id", "task", "kind", "name", "sha256",
                "size", "backend", "remote_ref", "download_cmd",
                "openi_url_info", "status")


def test_relay_full_chain_fake_openi_end_to_end(tmp_path):
    root = _make_root(tmp_path)
    store = tmp_path / "store"
    staging = tmp_path / "staging"
    f = _make_file(tmp_path)
    r = _run(root, store, "relay", str(f), "--task", "T-1637",
             "--kind", "dataset", "--name", "syn25", "--to", "openi",
             "--staging", str(staging), "--chunk-size", "65536", "--json")
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    for k in HANDOFF_KEYS:
        assert k in doc, k
    assert doc["schema"] == "hive.artifact.handoff/v1"
    assert doc["artifact_id"] == "t-1637-dataset-syn25"
    assert doc["task"] == "T-1637" and doc["kind"] == "dataset"
    assert doc["name"] == "syn25"
    assert doc["sha256"] == hashlib.sha256(f.read_bytes()).hexdigest()
    assert doc["size"] == f.stat().st_size
    assert doc["backend"] == "openi" and doc["status"] == "uploaded"
    assert doc["remote_ref"] == "openi://dataset/syn25/syn25.bin"
    assert "pull t-1637-dataset-syn25" in doc["download_cmd"]
    assert "--backend openi" in doc["download_cmd"]
    assert doc["openi_url_info"]["remote_ref"] == doc["remote_ref"]
    assert doc["openi_url_info"]["kind"] == "dataset"
    assert doc["openi_url_info"]["remote_name"] == "syn25"
    assert [s["step"] for s in doc["steps"]] == ["add", "stage", "push", "verify"]
    assert all(s["ok"] for s in doc["steps"])
    # 指针迁移为 uploaded + remote_ref，verify 通过
    aid = doc["artifact_id"]
    ptr = json.loads((root / "artifacts" / f"{aid}.json").read_text(encoding="utf-8"))
    assert ptr["state"] == "uploaded" and ptr["backend"] == "openi"
    assert ptr["remote_ref"] == doc["remote_ref"]
    assert ptr["remote_name"] == "syn25" and ptr["uploaded_at"]
    vr = _run(root, store, "verify", aid, "--json")
    assert vr.returncode == 0, vr.stdout
    # staging 目录有已 staging 的完整文件，无 .part/meta 残留
    assert (staging / "syn25.bin").read_bytes() == f.read_bytes()
    st = staging / ".staging"
    assert not st.exists() or list(st.iterdir()) == []
    # fake 远端有对象，pull 能拉回校验
    assert list(store.rglob("syn25.bin"))
    pull_dest = tmp_path / "pulled"
    rp = _run(root, store, "pull", aid, "--dest", str(pull_dest), "--json")
    assert rp.returncode == 0, rp.stderr
    assert (pull_dest / "syn25.bin").read_bytes() == f.read_bytes()


def test_relay_model_kind_uses_model_channel_and_out_file(tmp_path):
    root = _make_root(tmp_path)
    store = tmp_path / "store"
    staging = tmp_path / "stg"
    f = _make_file(tmp_path, "weights.pt", 64 * 1024)
    out_file = tmp_path / "handoff.json"
    r = _run(root, store, "relay", str(f), "--task", "T-1637",
             "--kind", "model", "--name", "light-prism", "--to", "openi",
             "--model-name", "skywalk163/light-prism-30",
             "--staging", str(staging), "--out", str(out_file), "--json")
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert doc["remote_ref"] == "openi://model/skywalk163/light-prism-30/weights.pt"
    assert doc["remote_name"] == "skywalk163/light-prism-30"
    assert doc["artifact_id"] == "t-1637-model-light-prism"
    on_disk = json.loads(out_file.read_text(encoding="utf-8"))
    assert on_disk == doc


def test_relay_push_failure_stops_keeps_local_and_staging_checkpoint(
        tmp_path, monkeypatch, capsys):
    root = _make_root(tmp_path)
    staging = tmp_path / "stg"
    f = _make_file(tmp_path, "m.bin", 128 * 1024)

    class _FailBackend:
        class _Err(Exception):
            exit_code = 3
            code = "transport"

        def upload_model(self, *a, **k):
            raise self._Err("boom: 远端 503")

    monkeypatch.setattr(ar, "_load_openi_backend", lambda **kw: _FailBackend())
    rc = ar.main(["--root", str(root), "relay", str(f), "--task", "T-1637",
                  "--kind", "model", "--name", "mm", "--to", "openi",
                  "--staging", str(staging), "--json"])
    assert rc == 3
    doc = json.loads(capsys.readouterr().out)
    assert doc["status"] == "failed" and doc["failed_step"] == "push"
    assert "boom: 远端 503" in doc["error"]
    assert [s["step"] for s in doc["steps"]] == ["add", "stage", "push"]
    assert [s["ok"] for s in doc["steps"]] == [True, True, False]
    assert doc["remote_ref"] is None
    aid = doc["artifact_id"]
    ptr = json.loads((root / "artifacts" / f"{aid}.json").read_text(encoding="utf-8"))
    assert ptr["state"] == "local" and ptr["remote_ref"] is None
    # 已 staging 的完整文件保留为断点（不删）
    assert (staging / "m.bin").read_bytes() == f.read_bytes()


def test_relay_stage_failure_exit1_and_param_error_exit2(tmp_path, monkeypatch,
                                                         capsys):
    root = _make_root(tmp_path)
    staging = tmp_path / "stg"
    f = _make_file(tmp_path, "s.bin", 64 * 1024)
    # 参数错误（--kind bundle 不支持）：exit 2，不写指针、不落盘
    rc = ar.main(["--root", str(root), "relay", str(f), "--task", "T-1637",
                  "--kind", "bundle", "--name", "x", "--to", "openi",
                  "--staging", str(staging), "--json"])
    assert rc == 2
    doc = json.loads(capsys.readouterr().out)
    assert doc["status"] == "failed" and doc["failed_step"] == "add"
    assert list((root / "artifacts").iterdir()) == []
    assert not staging.exists()
    # 任务不存在：exit 2
    rc2 = ar.main(["--root", str(root), "relay", str(f), "--task", "T-9999",
                   "--kind", "dataset", "--name", "x", "--to", "openi",
                   "--staging", str(staging), "--json"])
    assert rc2 == 2
    capsys.readouterr()
    # stage 校验失败：exit 1，failed_step=stage，不进入 push
    def _boom_stage(**kw):
        raise ar.RelayError("校验失败：模拟分片校验失败", ar.EXIT_CHECK)

    monkeypatch.setattr(ar, "_stage_copy", _boom_stage)
    rc3 = ar.main(["--root", str(root), "relay", str(f), "--task", "T-1637",
                   "--kind", "dataset", "--name", "st", "--to", "openi",
                   "--staging", str(staging), "--json"])
    assert rc3 == 1
    doc3 = json.loads(capsys.readouterr().out)
    assert doc3["status"] == "failed" and doc3["failed_step"] == "stage"
    assert [s["step"] for s in doc3["steps"]] == ["add", "stage"]
    ptr = json.loads((root / "artifacts" / "t-1637-dataset-st.json"
                      ).read_text(encoding="utf-8"))
    assert ptr["state"] == "local" and ptr["remote_ref"] is None


def test_relay_verify_failure_exit1(tmp_path, monkeypatch, capsys):
    root = _make_root(tmp_path)
    stash = root.parent / "stg"
    f = _make_file(tmp_path, "v.bin", 64 * 1024)
    fake = {"upload_dataset_calls": 0}

    class _OkBackend:
        cfg = type("C", (), {"api_base": "https://openi.example"})()

        def upload_dataset(self, local_path, name, meta=None):
            fake["upload_dataset_calls"] += 1
            return f"openi://dataset/{name}/{Path(local_path).name}"

    monkeypatch.setattr(ar, "_load_openi_backend", lambda **kw: _OkBackend())
    monkeypatch.setattr(ar, "verify_one", lambda p, d: {
        "id": d.get("id"), "ok": False, "problems": ["模拟坏指针"],
        "expired": False, "file_exists": True, "state": d.get("state"),
        "detail": "模拟坏指针"})
    rc = ar.main(["--root", str(root), "relay", str(f), "--task", "T-1637",
                  "--kind", "dataset", "--name", "vf", "--to", "openi",
                  "--staging", str(stash), "--json"])
    assert rc == 1
    doc = json.loads(capsys.readouterr().out)
    assert doc["status"] == "failed" and doc["failed_step"] == "verify"
    assert "模拟坏指针" in doc["error"]
    assert [s["step"] for s in doc["steps"]] == ["add", "stage", "push", "verify"]
    assert [s["ok"] for s in doc["steps"]] == [True, True, True, False]
    assert fake["upload_dataset_calls"] == 1


def test_relay_dry_run_zero_side_effects(tmp_path, monkeypatch, capsys):
    root = _make_root(tmp_path)
    store = tmp_path / "store"
    staging = tmp_path / "staging"
    f = _make_file(tmp_path, "dry.bin", 32 * 1024)
    # 子进程 fake 后端：store 不出现对象、不建 staging、不写指针
    r = _run(root, store, "relay", str(f), "--task", "T-1637",
             "--kind", "dataset", "--name", "dry", "--to", "openi",
             "--staging", str(staging), "--dry-run", "--json")
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert doc["status"] == "dry_run" and doc["dry_run"] is True
    assert doc["remote_ref"] == "openi://dataset/dry/dry.bin"
    assert doc["plan"]["local_path"] == str(f.resolve())
    assert all(s["ok"] for s in doc["steps"])
    assert list((root / "artifacts").iterdir()) == []
    assert not staging.exists()
    assert not store.exists() or not any(store.rglob("*"))
    # 进程内：工厂必须收到 dry_run=True（真实后端据此短路不发起上传）
    flags = []

    class _Recorder:
        cfg = type("C", (), {"api_base": "https://openi.example"})()

        def upload_dataset(self, local_path, name, meta=None):
            flags.append(("upload_dataset", name))
            return f"openi://dataset/{name}/{Path(local_path).name}"

    def _factory(**kw):
        flags.append(("dry_run", kw.get("dry_run")))
        return _Recorder()

    monkeypatch.setattr(ar, "_load_openi_backend", _factory)
    rc = ar.main(["--root", str(root), "relay", str(f), "--task", "T-1637",
                  "--kind", "dataset", "--name", "dry", "--to", "openi",
                  "--staging", str(staging), "--dry-run", "--json"])
    assert rc == 0
    capsys.readouterr()
    assert ("dry_run", True) in flags
    assert list((root / "artifacts").iterdir()) == []
